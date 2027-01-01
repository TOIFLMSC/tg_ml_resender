"""Telegram boundary: verified owner session and separate owner-gated bot."""

import asyncio
import base64
import hashlib
import json
import logging
import math
import shutil
import time
import traceback
from bisect import bisect_right
from collections import deque
from datetime import UTC, datetime
from functools import cached_property
from itertools import groupby
from time import monotonic
from weakref import WeakValueDictionary

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramRetryAfter
from aiogram.types import (
    FSInputFile,
    InaccessibleMessage,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    InputMediaVideo,
    ReplyParameters,
)
from telethon import TelegramClient, functions, utils
from telethon.errors import (
    AuthKeyError,
    ChannelPrivateError,
    FloodWaitError,
    RPCError,
    UnauthorizedError,
)
from telethon.tl.types import ChannelForbidden, ChatForbidden, InputPeerEmpty, InputPeerSelf

from app import (
    card_actions,
    dedup,
    legend,
    parallel,
    publishing,
    queue_edit,
    reactions,
    read_receipts,
)
from app.album import (
    display,
    keyboard,
    publication_buttons,
    queue_status,
    queued_buttons,
    sheet_media,
)
from app.models.config_models import CleanerConfig
from app.models.domain import TextEntity
from app.outbound import Outbound
from app.services.text_cleaner import TextCleaner
from app.store import Conflict, dump, history_start, upload_limit
from app.utils.entities import domain_entities_to_aiogram, utf16_len

logger = logging.getLogger(__name__)


class AvatarCache:
    """Small channel portraits, isolated from candidate media and training."""

    def __init__(self, root):
        self.path = root / "avatars"
        self.lock = asyncio.Lock()
        self.entities = {}
        self.retry_at = 0

    def update(self, dialogs, allowed):
        self.entities = {
            (str(d.id), str(d.entity.photo.photo_id)): d.entity
            for d in dialogs
            if str(d.id) in allowed and getattr(getattr(d.entity, "photo", None), "photo_id", None)
        }
        keep = {f"{peer}_{photo}.jpg" for peer, photo in self.entities}
        for path in self.path.glob("*.jpg"):
            if path.name not in keep:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    continue

    async def get(self, client, peer, photo):
        if (peer, photo) not in self.entities:
            return None
        path = self.path / f"{peer}_{photo}.jpg"
        if path.is_file():
            return path
        async with self.lock:
            entity = self.entities.get((peer, photo))
            if entity is None:
                return None
            if path.is_file():
                return path
            if time.monotonic() < self.retry_at:
                return None
            try:
                async with asyncio.timeout(12):
                    raw = await client.download_profile_photo(
                        entity, file=bytes, download_big=False
                    )
                if (
                    not raw
                    or not raw.startswith(b"\xff\xd8\xff")
                    or (peer, photo) not in self.entities
                ):
                    return None
                self.path.mkdir(exist_ok=True)
                tmp = path.with_suffix(".part")
                tmp.write_bytes(raw)
                tmp.replace(path)
                return path
            except FloodWaitError as exc:
                self.retry_at = time.monotonic() + exc.seconds + 1
            except (RPCError, OSError, ValueError):
                return None
        return None


def channels(dialogs, filters, blocked):
    folders = []
    membership = []
    rows = []
    skipped_links = 0
    forbidden = 0

    def peer_ids(peers):
        nonlocal skipped_links
        ids = set()
        for peer in peers:
            if isinstance(peer, (InputPeerEmpty, InputPeerSelf)):
                skipped_links += 1
                continue
            ids.add(utils.get_peer_id(peer))
        return ids

    for f in filters:
        if not hasattr(f, "include_peers"):
            continue
        folders.append({"id": str(f.id), "title": getattr(f.title, "text", str(f.title))})
        include = peer_ids(f.include_peers + f.pinned_peers)
        ignore = peer_ids(getattr(f, "exclude_peers", []))
        membership.append((f, include, ignore))
    for d in dialogs:
        if isinstance(d.entity, ChannelForbidden) and d.entity.broadcast:
            forbidden += 1
            continue
        if (
            not getattr(d.entity, "broadcast", False)
            or d.id in blocked
            or getattr(d.entity, "noforwards", False)
        ):
            continue
        ids = []
        for f, include, ignore in membership:
            implicit = getattr(f, "broadcasts", False) and not (
                getattr(f, "exclude_read", False)
                and not d.unread_count
                and not getattr(d.dialog, "unread_mark", False)
                or getattr(f, "exclude_archived", False)
                and d.archived
                or getattr(f, "exclude_muted", False)
                and getattr(d.dialog.notify_settings, "mute_until", None)
                and d.dialog.notify_settings.mute_until > datetime.now(UTC)
            )
            if d.id in include or (implicit and d.id not in ignore):
                ids.append(str(f.id))
        photo = getattr(d.entity, "photo", None)
        thumb = getattr(photo, "stripped_thumb", None)
        rows.append(
            {
                "id": str(d.id),
                "photo": str(photo.photo_id) if getattr(photo, "photo_id", None) else None,
                "thumb": base64.b64encode(utils.stripped_photo_to_jpg(thumb)).decode("ascii")
                if thumb and len(thumb) > 3 and thumb[0] == 1
                else None,
                "name": d.name,
                "user": d.entity.username or "",
                "folders": ids,
                "archived": bool(getattr(d, "archived", False)),
            }
        )
    if forbidden:
        logger.warning("Telegram catalog skipped ChannelForbidden broadcasts: %d", forbidden)
    if skipped_links:
        logger.warning("Telegram catalog skipped InputPeerEmpty/InputPeerSelf links: %d", skipped_links)
    return {"folders": folders, "channels": rows}


class FetchError(ValueError):
    """Only fixed messages and numeric diagnostics may be shown in Agent Hub."""


def fetch_reason(exc, phase):
    if isinstance(exc, FetchError):
        return str(exc)
    if isinstance(exc, ValueError) and str(exc).startswith("Could not find the input entity"):
        return "Telegram не нашёл канал в текущей сессии"
    if isinstance(exc, OSError) and exc.errno:
        return f"{phase} · системная ошибка {exc.errno}"
    return f"{phase} · {type(exc).__name__}"


def web_document(m):
    # Telethon's Message.file prefers the cover, but download_media prefers the document.
    return getattr(getattr(m, "web_preview", None), "document", None)


def inbox_media(m):
    return (getattr(m, "action", None) is None
            and getattr(m, "web_preview", None) is None
            and kind(m) and m.file)


def kind(m):
    doc = web_document(m)
    if doc:
        mime = getattr(doc, "mime_type", "") or ""
        if m.gif or mime == "image/gif":
            return "animation"
        if m.video or mime.startswith("video/"):
            return "video"
        return None
    if m.photo:
        return "photo"
    if m.gif:
        return "animation"
    if m.video:
        return "video"


def check_origin(part, origin):
    if not part or not all(part):
        raise FetchError("Сообщение удалено или недоступно в Telegram")
    if any(getattr(m, "noforwards", False) for m in part):
        raise FetchError("Публикация защищена от копирования")
    if [m.id for m in part] != origin or len({m.grouped_id for m in part}) != 1:
        raise FetchError("Изменился состав или порядок сообщений альбома")


def entities(m):
    result = []
    for e in m.entities or []:
        name = type(e).__name__.removeprefix("MessageEntity")
        t = {"TextUrl": "text_link", "Strike": "strikethrough", "MentionName": "text_mention"}.get(
            name, name.lower()
        )
        if t in (
            "url",
            "text_link",
            "text_mention",
            "mention",
            "bold",
            "italic",
            "code",
            "pre",
            "underline",
            "strikethrough",
            "spoiler",
            "blockquote",
        ):
            result.append(
                {"type": t, "offset": e.offset, "length": e.length, "url": getattr(e, "url", None)}
            )
    return result


def digest(path):
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


class MediaSkipped(ValueError):
    pass


def fingerprint(part, *, inbox=False):
    if inbox:
        # Caption edits are irrelevant for a media-only import. Bind the entire
        # album, including the type and size used by the download planner.
        media = [
            [m.id, m.grouped_id, getattr(m.photo or m.document, "id", None),
             kind(m), m.file.size, m.file.mime_type]
            for m in part
        ]
        return hashlib.sha256(dump(media).encode()).hexdigest()
    return hashlib.sha256(
        dump(
            [
                [
                    m.id,
                    m.grouped_id,
                    getattr(web_document(m) or m.photo or m.document, "id", None),
                    str(m.edit_date),
                    m.message,
                    entities(m),
                ]
                for m in part
            ]
        ).encode()
    ).hexdigest()


class AccountMismatch(ValueError):
    pass


class Reader:
    catalog_task = None
    inbox_task = None
    inbox_polled_at = 0
    retrying = False
    poll_delays = (100, 200, 300, 600)

    def __init__(self, store, cfg):
        self.s = store
        self.cfg = cfg
        self.client = TelegramClient(
            cfg["session"],
            int(cfg["api_id"]),
            cfg["api_hash"],
            receive_updates=False,
            flood_sleep_threshold=0,
        )
        self.allowed = set()
        self.ready = False

    @cached_property
    def avatars(self):
        return AvatarCache(self.s.root)

    @cached_property
    def source_polls(self):
        # Only the live reader owns timers. Reconnecting a source changes its version.
        return {}

    def schedule_source(self, source, version, active):
        key = (source, version)
        previous = self.source_polls.get(key, (0, 0))[1]
        step = 0 if active else min(previous + 1, len(self.poll_delays) - 1)
        self.source_polls[key] = (monotonic() + self.poll_delays[step], step)

    def catalog_due(self):
        stamp = self.s.get("catalog_time", 0)
        return not self.ready or not stamp or time.time() - stamp >= 3600

    def flood_delay(self):
        return max(0, self.s.get("reader_retry_at", 0) - time.time())

    def request_catalog(self):
        # An owner can enter Sources during a large download. Share the same
        # background task with the reader and all other open tabs.
        if self.retrying:
            return
        if self.catalog_task is not None:
            if not self.catalog_task.done() or self.catalog_task.exception() is not None:
                return
            self.catalog_task = None
        with self.s.db:
            self.s.put("catalog_time", 0)
        if self.client.is_connected() and not self.flood_delay():
            with self.s.db:
                self.s.put("reader", "loading")
            self.catalog_task = asyncio.create_task(self.refresh())

    async def cancel_catalog(self):
        task = self.catalog_task
        if task is None:
            return None
        task.cancel()
        result, = await asyncio.gather(task, return_exceptions=True)
        self.catalog_task = None
        return result

    def expire(self):
        with self.s.db:
            self.s.put("reader", "expired")
            self.s.put("catalog", {"folders": [], "channels": []})

    def note_flood(self, exc):
        seconds = max(1, exc.seconds) + 1
        with self.s.db:
            until = max(self.s.get("reader_retry_at", 0), int(time.time()) + seconds)
            self.s.put("reader_retry_at", until)
            self.s.put("reader", "FloodWaitError")
        return seconds

    async def wait_flood(self, exc):
        self.note_flood(exc)
        # The catalog and a concurrent download can extend the same pause.
        while delay := self.flood_delay():
            await asyncio.sleep(delay)
        with self.s.db:
            self.s.put("reader_retry_at", 0)
            self.s.put("reader", "loading")

    async def catalog_call(self, call):
        while True:
            if delay := self.flood_delay():
                await asyncio.sleep(delay)
                continue
            try:
                return await call()
            except FloodWaitError as exc:
                await self.wait_flood(exc)

    async def refresh(self):
        me = await self.catalog_call(self.client.get_me)
        if not me or me.id != self.cfg["owner"]:
            raise AccountMismatch("Session mismatch")
        with self.s.db:
            self.s.put("verified_at", int(time.time()))
            self.s.put("reader", "loading")
        dialogs = {}
        for folder in (0, 1):
            # Keep Telethon's live offset across rate limits, including the archive.
            pages = self.client.iter_dialogs(folder=folder)
            pages.wait_time = 1.5
            last = anchor = retry_error = None
            only_pinned = True
            tried = set()
            while True:
                try:
                    dialog = await self.catalog_call(pages.__anext__)
                except StopAsyncIteration:
                    if last is None and retry_error is not None:
                        # Telethon can silently filter an entire page by offset_date.
                        raise retry_error
                    break
                except ChannelPrivateError as exc:
                    # A full page can end on a forbidden channel. Resume behind the
                    # preceding accessible dialog, keeping the peer and message together.
                    req = exc.request
                    if (
                        last is None
                        or not isinstance(last.entity, ChannelForbidden)
                        or not isinstance(req, functions.messages.GetDialogsRequest)
                        or req.folder_id != folder
                        or req.offset_peer != last.input_entity
                    ):
                        raise
                    if anchor is None:
                        # The first page contained only pins before the forbidden peer.
                        if not only_pinned or retry_error is not None:
                            raise
                        pages = self.client.iter_dialogs(folder=folder, ignore_pinned=True)
                    else:
                        if anchor.id in tried:
                            raise
                        tried.add(anchor.id)
                        # Telethon filters out dialogs without messages on every page
                        # when an initial offset_date is supplied.
                        pages = self.client.iter_dialogs(
                            folder=folder,
                            ignore_pinned=True,
                            offset_peer=anchor.input_entity,
                            offset_id=anchor.message.id,
                        )
                    pages.wait_time = 1.5
                    retry_error = exc
                    last = anchor = None
                    # A fresh iterator does not wait before its first request.
                    await asyncio.sleep(pages.wait_time)
                    continue
                only_pinned = only_pinned and (last is None or getattr(last, "pinned", False))
                last = dialog
                dialogs[last.id] = last
                if (
                    getattr(last, "message", None)
                    and last.date
                    and not last.pinned
                    and not isinstance(last.entity, (ChannelForbidden, ChatForbidden))
                ):
                    anchor = last
        filters = (
            await self.catalog_call(
                lambda: self.client(functions.messages.GetDialogFiltersRequest())
            )
        ).filters
        data = channels(list(dialogs.values()), filters, {self.cfg.get("review")})
        self.allowed = {r["id"] for r in data["channels"]}
        self.avatars.update(dialogs.values(), self.allowed)
        with self.s.db:
            self.s.put("catalog", data)
            self.s.put("catalog_time", int(time.time()))
        self.checked_owner = me.id
        self.ready = True

    async def unread_starts(self, sources):
        """Read fresh dialog positions without acknowledging messages or using cached folders."""
        borders = {}
        ids = sorted(sources)
        try:
            async with asyncio.timeout(25):
                for n in range(0, len(ids), 50):
                    peers = [int(x) for x in ids[n : n + 50]]
                    response = await self.client(functions.messages.GetPeerDialogsRequest(peers))
                    for d in response.dialogs:
                        source = str(utils.get_peer_id(d.peer))
                        if source not in sources:
                            continue
                        after = d.read_inbox_max_id if d.unread_count else d.top_message
                        if type(after) is not int or after < 0:
                            continue
                        # The ID is authoritative. A timestamp only separates training history.
                        first = int(time.time())
                        if d.unread_count:
                            page = await self.client.get_messages(
                                int(source), limit=1, min_id=after, reverse=True
                            )
                            if not page:
                                continue
                            first = int(page[0].date.timestamp())
                        borders[source] = (after, first)
        except FloodWaitError as exc:
            raise Conflict(
                f"Telegram просит подождать {exc.seconds + 1} с. Повторите сохранение."
            ) from exc
        except (RPCError, ValueError, OSError, TypeError) as exc:
            raise Conflict("Telegram не ответил. Повторите сохранение выбора.") from exc
        if set(borders) != sources:
            raise Conflict("Не все каналы вернули границу непрочитанных. Выбор не сохранён.")
        return borders

    def _collection_key(self):
        s = self.s
        return (
            s.get("rev", 0),
            s.flow.mode,
            s.get("mode", "closed"),
            s.get("round", 1),
            s.flow.limits["round_posts"],
            s.get("live_unread", False),
        )

    async def unread_boundary(self, source, last):
        """Read the current dialog immediately before committing a whole post."""
        request = functions.messages.GetPeerDialogsRequest([int(source)])
        async with asyncio.timeout(15):
            response = await self.client(request)
        for dialog in getattr(response, "dialogs", None) or ():
            if not getattr(dialog, "peer", None) or str(utils.get_peer_id(dialog.peer)) != source:
                continue
            count = getattr(dialog, "unread_count", None)
            top = getattr(dialog, "top_message", None)
            after = getattr(dialog, "read_inbox_max_id", None) if count else top
            if (type(count) is int and count >= 0 and type(top) is int and top >= last
                    and type(after) is int and 0 <= after <= top):
                return after
        raise FetchError("Нет подтверждённой границы непрочитанных")

    async def collect(self, source, history):
        """Consume a single source without multiplexing, including training history."""
        room = None if history or source == self.s.inbox_source else self.s.flow.round_room()
        if room == 0:
            return
        async for _ in self._posts(source, history):
            if room is not None:
                room -= 1
                if not room:
                    break

    async def _posts(self, source, history, cycle=None):
        """Keep one Telegram page in memory, yielding only after a usable post."""
        s = self.s
        inbox = source == s.inbox_source
        live = not history and not inbox and s.get("live_unread", False)
        if live and cycle is None:
            cycle = self._collection_key()
        if inbox and (history or s.flow.mode not in ("inventory", "running")):
            return
        if source not in self.allowed or source == str(self.cfg.get("review")):
            return
        version = s.get("training", {}).get(source) if history else None
        cursor_key = "cursor:" + source
        if history:
            if version is None or s.get(f"done:{version}:{source}"):
                return
            cursor_key = f"archive:{version}:{source}"
            day = s.get("training_dates", {}).get(source)
            since = history_start(day) if day else self.cfg["history_since"]
            end_key = f"history_end:{version}:{source}"
            if not s.get(end_key):
                with s.db:
                    now = int(time.time())
                    s.put(end_key, min(now, (s.source_since(source) or now + 1) - 1))
            end = s.get(end_key)
        else:
            version = s.get("sources", {}).get(source)
            start = s.get("source_starts", {}).get(source, {})
            since = start["floor"] if start.get("mode") == "unread" else s.source_since(source)
            if version is None or source == str(self.cfg.get("target")):
                return
        active = False
        read_through = 0
        while True:
            if self.flood_delay():
                return
            cursor = s.get(cursor_key)
            options = (
                {"min_id": cursor, "reverse": True}
                if cursor is not None
                else {"offset_date": datetime.fromtimestamp(since - 1, UTC), "reverse": True}
            )
            batch = await self.client.get_messages(int(source), limit=110, **options)
            if cycle is not None and cycle != self._collection_key():
                return
            if not history and (
                s.get("sources", {}).get(source) != version
                or (not inbox and s.flow.round_room() == 0)
            ):
                return
            if inbox and (s.flow.mode not in ("inventory", "running") or self.flood_delay()):
                return
            if inbox:
                self.inbox_polled_at = int(time.time())
            if not batch:
                if history:
                    s.complete_history(source, version)
                elif cycle is not None:
                    self.schedule_source(source, version, active)
                return
            active = True
            if cycle is not None:
                self.source_polls.pop((source, version), None)
            emitted = False
            for _, group in groupby(batch, lambda m: m.grouped_id or -m.id):
                if history and s.get("training", {}).get(source) != version:
                    return
                part = list(group)
                if live and (cycle != self._collection_key() or self.flood_delay()
                             or s.get("sources", {}).get(source) != version):
                    return
                if live and part[0].id <= (s.get(cursor_key) or 0):
                    # A stale page cannot replay a post or rewind the saved position.
                    if part[-1].id > s.get(cursor_key):
                        with s.db:
                            s.put(cursor_key, part[-1].id)
                    continue
                if history and part[0].date.timestamp() > end:
                    s.complete_history(source, version)
                    return
                if part[-1].grouped_id and (
                    len(batch) == 110
                    and part[-1] == batch[-1]
                    or time.time() - part[-1].date.timestamp() < 12
                ):
                    break
                accepted = False
                if (
                    part[0].date.timestamp() >= since
                    and (not history or part[-1].date.timestamp() <= end)
                    and not any(getattr(m, "noforwards", False) for m in part)
                    and (not live or part[0].id > read_through)
                ):
                    if live and part[0] is batch[0] and part[0].grouped_id:
                        # The saved cursor may fall inside an album with nonconsecutive IDs.
                        previous = await self.client.get_messages(
                            int(source), limit=1, max_id=part[0].id, reverse=False
                        )
                        if (self.flood_delay() or cycle != self._collection_key()
                                or s.get("sources", {}).get(source) != version
                                or part[0].id <= (s.get(cursor_key) or 0)):
                            return
                        if previous and not previous[0]:
                            raise FetchError("Нет предыдущего сообщения для проверки альбома")
                        if previous and previous[0].grouped_id == part[0].grouped_id:
                            read_through = part[-1].id
                    if live and part[0].id > read_through and any(kind(m) for m in part):
                        read_through = await self.unread_boundary(source, part[-1].id)
                        if (self.flood_delay() or cycle != self._collection_key()
                                or s.get("sources", {}).get(source) != version
                                or part[0].id <= (s.get(cursor_key) or 0)
                                or source not in self.allowed or s.flow.round_room() == 0):
                            return
                    if not live or part[0].id > read_through:
                        try:
                            accepted = await self.ingest(source, part, history, version)
                        except MediaSkipped as exc:
                            with s.db:
                                s.event(f"{source}:{part[0].id}", "skip", str(exc))
                if not history and s.get("sources", {}).get(source) != version:
                    return
                if history or not accepted:
                    with s.db:
                        s.put(cursor_key, part[-1].id)
                # Only a fully consumed short page proves we reached the live edge.
                # A partial album or a full round must not delay the next page.
                if cycle is not None and len(batch) < 110 and part[-1] is batch[-1]:
                    self.schedule_source(source, version, True)
                if accepted:
                    emitted = True
                    yield True
            if history and len(batch) < 110 and s.get(cursor_key) == batch[-1].id:
                s.complete_history(source, version)
            if cycle is None or len(batch) < 110 or s.get(cursor_key) == cursor:
                return
            if not emitted:
                # A full page of text is not the end. Let other sources go first.
                yield None

    async def _advance(self, source, iterator=None):
        if source not in self.allowed:
            issue = f"Нет доступа к каналу {source}. Проверьте или уберите его из списка."
        else:
            try:
                accepted = False
                if iterator is None:
                    await self.collect(source, source != self.s.inbox_source)
                else:
                    accepted = await anext(iterator, False)
                if self.s.get("issue:" + source):
                    with self.s.db:
                        self.s.put("issue:" + source, None)
                return accepted
            except (FloodWaitError, UnauthorizedError, AuthKeyError):
                raise
            except (RPCError, ValueError, OSError, TypeError) as exc:
                issue = type(exc).__name__
        with self.s.db:
            self.s.put("issue:" + source, issue)
        return False

    async def poll_inbox(self):
        """Read one page independently of the review window and normal channel backoff."""
        s = self.s
        source = s.inbox_source
        version = s.get("sources", {}).get(source)
        if (version is None or self.flood_delay()
                or s.flow.mode not in ("inventory", "running")):
            return
        key = (source, version)
        if self.source_polls.get(key, (0, 0))[0] > monotonic():
            return
        self.source_polls[key] = (monotonic() + 25, 0)
        await self._advance(source)

    async def watch_inbox(self):
        """A large history scan or a slow download must not delay fresh forwards."""
        while True:
            if self.ready and self.catalog_task is None and self.client.is_connected():
                try:
                    await self.poll_inbox()
                except FloodWaitError as exc:
                    self.note_flood(exc)
                except (UnauthorizedError, AuthKeyError):
                    self.ready = False
                    raise
                except Exception as exc:  # noqa: BLE001 - isolate a single failed source
                    logger.error("Telegram inbox poll error=%s", type(exc).__name__)
                    with self.s.db:
                        self.s.put("issue:" + self.s.inbox_source, type(exc).__name__)
            await asyncio.sleep(5)

    async def collect_sources(self):
        """One external post per source per turn, resuming after the last commit."""
        s = self.s
        if self.inbox_task is None:
            await self.poll_inbox()
        for source in s.get("training", {}):
            if source == s.inbox_source:
                continue
            if self.flood_delay() or s.flow.mode not in ("inventory", "running"):
                return
            await self._advance(source)
        versions = s.get("sources", {})
        live = s.get("live_unread", False)
        changed = live != getattr(self, "live_unread", False)
        self.live_unread = live
        for key in list(self.source_polls):
            if versions.get(key[0]) != key[1] or (changed and key[0] != s.inbox_source):
                del self.source_polls[key]
        if not versions or s.flow.mode not in ("inventory", "running"):
            return
        cycle = self._collection_key()
        room = s.flow.round_room()
        # Bound the working set even when automatic collection has no round quota.
        budget = min(110, room) if room is not None else 110
        if not budget:
            return
        now = monotonic()
        sources = sorted(
            src for src, version in versions.items()
            if src != s.inbox_source and self.source_polls.get((src, version), (0, 0))[0] <= now
        )
        offset = bisect_right(sources, s.get("last_collected_source", ""))
        queue = deque(
            (src, self._posts(src, False, cycle)) for src in sources[offset:] + sources[:offset]
        )
        empty = set()
        while queue and budget and not self.flood_delay() and cycle == self._collection_key():
            source, iterator = queue.popleft()
            if source in empty:
                break  # No usable posts in one complete pass. Resume at the next poll.
            result = await self._advance(source, iterator)
            if result is False:
                continue
            if result is None:
                empty.add(source)
            else:
                empty.clear()
                budget -= 1
            queue.append((source, iterator))

    def inventory(self, part, *, inbox=False):
        if len(part) > 10:
            raise MediaSkipped("Album too large")
        if inbox and not all(inbox_media(m) for m in part):
            raise MediaSkipped("Unsupported inbox media")
        if not all(kind(m) for m in part):
            raise MediaSkipped("Unsupported album item")
        files = [web_document(m) or m.file for m in part]
        if self.cfg.get("max_bytes") and any(
            (f.size or 0) > self.cfg["max_bytes"] for f in files
        ):
            raise MediaSkipped("Configured legacy limit")
        doc = {"stamp": int(part[0].date.timestamp()), "caption": "", "entities": []}
        if not inbox:
            caption = next((m for m in part if m.message), part[0])
            doc.update(caption=caption.message or "", entities=entities(caption))
        signature = fingerprint(part, inbox=True) if inbox else fingerprint(part)
        items = [
            {
                "kind": kind(m),
                "pos": i + 1,
                "origin": [a.id for a in part],
                "fingerprint": signature,
                "media_id": getattr(web_document(m) or m.photo or m.document, "id", None),
                "rgb": reactions.color(m),
                "bytes": f.size or 0,
                "mime": f.mime_type or "application/octet-stream",
                **({"inbox": True} if inbox else {}),
            }
            for i, (m, f) in enumerate(zip(part, files, strict=True))
        ]
        return doc, items

    async def ingest(self, source, part, history, version=None):
        s = self.s
        inbox = source == s.inbox_source
        if inbox and history:
            return
        if len(part) == 1 and not kind(part[0]):
            return
        if history and s.get("training", {}).get(source) != version:
            return
        if not history:
            version = s.get("sources", {}).get(source)
            if version is None:
                return
        doc, items = self.inventory(part, inbox=inbox)
        generation = s.get("source_starts", {}).get(source, {}).get("generation")
        prefix = f"history:{version}:" if history else (f"new:{generation}:" if generation else "")
        post = prefix + f"{source}:{part[0].id}"
        with s.db:
            accepted = s.flow.register(post, source, version, history, doc, items)
            if accepted and not history:
                s.put("cursor:" + source, part[-1].id)
                if not inbox:
                    s.put("last_collected_source", source)
        return accepted

    def refresh_inventory(self, r, part):
        """Refresh an unassembled post atomically, then let the planner budget it again."""
        flow = self.s.flow
        inbox = r["source"] == self.s.inbox_source
        try:
            doc, items = self.inventory(part, inbox=inbox)
        except MediaSkipped as exc:
            if str(exc) == "Configured legacy limit":
                raise FetchError("Обновлённый файл превышает лимит конфигурации") from exc
            raise FetchError("Тип вложения изменился и больше не поддерживается") from exc
        rows = self.s.db.execute(
            "SELECT * FROM parts WHERE post=? ORDER BY slot", (r["post"],)
        ).fetchall()
        if len(rows) != len(items) or any(
            old["slot"] != item["pos"] or not flow.current(old)
            for old, item in zip(rows, items)
        ):
            raise FetchError("Изменился состав альбома или источник отключён")
        docs = [json.loads(old["doc"]) for old in rows]
        changes = []
        for old, data, item in zip(rows, docs, items, strict=True):
            prior = data["item"]
            if prior["origin"] != item["origin"]:
                raise FetchError("Изменился состав исходного альбома")
            if any(prior[k] != item[k] for k in ("bytes", "kind", "mime")):
                changes.append("Изменились тип или размер файла")
            elif prior["fingerprint"] != item["fingerprint"]:
                changes.append("Изменились данные сообщения в Telegram")
        if not changes:
            return False
        if self.s.db.execute("SELECT 1 FROM posts WHERE id=?", (r["post"],)).fetchone():
            raise FetchError("Исходная публикация изменилась после обработки")
        if inbox and (issue := flow.inbox_issue(items)):
            flow.reject_inbox(r["post"], issue)
            return True
        for old, data, item in zip(rows, docs, items, strict=True):
            prior = data["item"]
            if (old["key"] or old["hold"]) and (
                not prior.get("media_id") or
                any(prior[k] != item[k] for k in ("media_id", "kind", "bytes", "mime"))
            ):
                raise FetchError("Изменился уже скачанный файл альбома")
        with self.s.db:
            for old, data, item in zip(rows, docs, items, strict=True):
                size = item["bytes"]
                stage, issue = old["stage"], old["issue"]
                if not old["key"] and size != old["size"] and stage in (
                    "waiting", "retry", "failed", "oversize"
                ):
                    if size_error := flow.size_issue(size):
                        stage, issue = "oversize", size_error
                    elif stage == "oversize":
                        stage, issue = "waiting", None
                refresh = {"reason": changes[0], "from_kind": data["item"]["kind"],
                           "from_bytes": old["size"], "at": int(time.time())}
                updated = {**data, **doc, "item": item, "refresh": refresh}
                self.s.db.execute(
                    "UPDATE parts SET doc=?,size=?,stage=?,issue=? WHERE id=?",
                    (dump(updated), size, stage, issue, old["id"]),
                )
        # The last outstanding item may have become oversize.
        flow.assemble(r["post"])
        return True

    @cached_property
    def download_lock(self):
        return asyncio.Lock()

    async def materialize(self, source, item, expected=None, part=None, *, verified_at=None,
                          index_only=False):
        async with self.download_lock:
            if verified_at is None and self.flood_delay():
                raise BufferError("Paused")
            flow = self.s.flow
            size = item["bytes"]
            if size <= 0 or size > flow.limits["file"]:
                raise FetchError("Недопустимый размер файла")
            if size > flow.space()[2]:
                raise BufferError("Buffer full")
            if source not in self.allowed:
                raise FetchError("Канал недоступен в текущей сессии")
            if part is None or (verified_at is not None and time.monotonic() - verified_at >= 30):
                part = await self.client.get_messages(int(source), ids=item["origin"])
                if verified_at is None and self.flood_delay():
                    raise BufferError("Paused")
            check_origin(part, item["origin"])
            if not self.matches(part, item):
                raise FetchError("Исходная публикация изменилась после обработки")
            m = part[item["pos"] - 1]
            tmp = self.s.media / "incoming.part"
            start = time.monotonic()
            marker = expected or "fetch"
            flow.active.add(marker)
            flow.reserved = size

            async def progress(done, total):
                flow.reserved = max(0, size - done)
                if done > size:
                    raise FetchError(f"Размер больше заявленного · получено {done} из {size} байт")
                if shutil.disk_usage(tmp.parent).free < flow.limits["server_reserve"]:
                    raise BufferError("Reserve")
                if (not expected or index_only) and flow.mode != "running":
                    raise BufferError("Paused")

            try:
                if (
                    not await m.download_media(file=str(tmp), progress_callback=progress)
                    or tmp.stat().st_size != size
                ):
                    raise FetchError("Telegram передал неполный файл")
                key = await asyncio.to_thread(digest, tmp)
                if expected and key != expected:
                    raise FetchError("Контрольная сумма отличается от сохранённой")
                await dedup.index_media(self.s, key, item.get("kind"), tmp)
                if index_only:
                    return key
                tmp.replace(self.s.media / key)
                with self.s.db:
                    self.s.put("server_speed", int(size / max(0.01, time.monotonic() - start)))
                return key
            finally:
                flow.active.discard(marker)
                flow.reserved = 0
                tmp.unlink(missing_ok=True)

    async def drain(self):
        flow = self.s.flow
        rows = flow.batch()
        if not rows:
            return
        with self.s.db:
            self.s.put(
                "last_batch",
                {
                    "posts": len({r["post"] for r in rows}),
                    "files": len(rows),
                    "size": sum(r["size"] for r in rows),
                },
            )
        part = None
        current = None
        replanned = set()
        for r in rows:
            if flow.mode != "running" or self.flood_delay():
                break
            if r["post"] in replanned or not flow.current(r):
                continue
            phase = "Чтение сообщения"
            item = json.loads(r["doc"])["item"]
            try:
                if r["post"] != current:
                    current = None
                    part = await self.client.get_messages(int(r["source"]), ids=item["origin"])
                    if not flow.current(r) or flow.mode != "running":
                        continue
                    check_origin(part, item["origin"])
                    phase = "Обновление метаданных"
                    if self.refresh_inventory(r, part):
                        replanned.add(r["post"])
                        continue
                    current = r["post"]
                phase = "Скачивание файла"
                with self.s.db:
                    self.s.put(
                        "active_download",
                        {"post": r["post"], "slot": r["slot"], "total": len(item["origin"])},
                    )
                key = await self.materialize(r["source"], item, r["key"], part)
                if flow.current(r):
                    flow.downloaded(r, key)
            except BufferError:
                break
            except (FloodWaitError, UnauthorizedError, AuthKeyError):
                raise
            except (RPCError, OSError, ValueError, IndexError) as exc:
                if flow.current(r):
                    flow.failed(r, fetch_reason(exc, phase))
                    if r["source"] == self.s.inbox_source:
                        # The batch is a snapshot. Do not download later slots after a failure.
                        replanned.add(r["post"])

    async def album_thumbs(self, post, positions):
        """Only small Telegram thumbnails for videos and expired photo previews."""
        result = {}
        try:
            async with asyncio.timeout(6), self.download_lock:
                if self.s.get("reader_retry_at", 0) > time.time():
                    return {}
                first = post["items"][0]
                part = await self.client.get_messages(int(post["source"]), ids=first["origin"])
                if (not all(part) or any(getattr(m, "noforwards", False) for m in part)
                        or not self.matches(part, first)):
                    return {}
                for position in positions:
                    m = part[position - 1]
                    sizes = m.photo.sizes if m.photo else getattr(m.document, "thumbs", None)
                    candidates = [
                        size for size in sizes or []
                        if 0 < getattr(size, "w", 0) <= 640 and 0 < getattr(size, "h", 0) <= 640
                        and 0 < getattr(size, "size", 0) <= 512_000
                    ]
                    if candidates:
                        thumb = max(candidates, key=lambda s: s.w * s.h)
                        data = await m.download_media(file=bytes, thumb=thumb)
                        if data and len(data) <= 512_000:
                            result[position] = data
        except FloodWaitError as exc:
            self.note_flood(exc)
        except (OSError, RPCError, ValueError, IndexError):
            pass  # Original album link remains available.
        return result

    @staticmethod
    def matches(part, item):
        if item.get("inbox"):
            if not all(inbox_media(m) for m in part):
                return False
            return fingerprint(part, inbox=True) == item["fingerprint"]
        return fingerprint(part) == item["fingerprint"]

    async def verify(self, post):
        source = int(post["source"])
        first = post["items"][0]
        channel = await self.client.get_entity(source)
        if getattr(channel, "noforwards", False) or getattr(channel, "left", False):
            return False
        part = await self.client.get_messages(source, ids=first["origin"])
        if (not part or not all(m and not getattr(m, "noforwards", False) for m in part)
                or not self.matches(part, first)):
            return False
        return part

    async def run(self):
        retry_delay = 10
        try:
            while True:
                stage = "connect"
                try:
                    if self.inbox_task is not None and self.inbox_task.done():
                        self.inbox_task.result()
                    if delay := self.flood_delay():
                        await asyncio.sleep(delay)
                        continue
                    if not self.client.is_connected():
                        await self.client.connect()
                        self.ready = False
                    stage = "catalog"
                    if self.catalog_task is None and self.catalog_due():
                        self.request_catalog()
                    if self.catalog_task is not None:
                        task = self.catalog_task
                        try:
                            await task
                        finally:
                            if self.catalog_task is task:
                                self.catalog_task = None
                    if not self.ready or self.flood_delay():
                        continue
                    if self.inbox_task is None and self.s.inbox_source:
                        self.inbox_task = asyncio.create_task(self.watch_inbox())
                    stage = "cleanup"
                    self.s.flow.clean()
                    if self.s.flow.mode in ("inventory", "running"):
                        stage = "collect"
                        await self.collect_sources()
                        if self.s.flow.mode == "running":
                            stage = "download"
                            await self.drain()
                            stage = "receipts"
                            await read_receipts.sync(self)
                    stage = "online"
                    if self.catalog_task is None and not self.flood_delay():
                        with self.s.db:
                            self.s.put("reader", "online")
                    retry_delay = 10
                except (UnauthorizedError, AuthKeyError, AccountMismatch):
                    self.expire()
                    return
                except FloodWaitError as exc:
                    await self.wait_flood(exc)
                except (RPCError, OSError, ValueError) as e:
                    self.ready = False
                    with self.s.db:
                        self.s.put("reader", type(e).__name__)
                    await asyncio.sleep(getattr(e, "seconds", 20))
                except Exception as exc:  # noqa: BLE001 - supervise the long-lived reader
                    self.ready = False
                    error = type(exc).__name__
                    origin = traceback.extract_tb(exc.__traceback__)[-1]
                    logger.error(
                        "Telegram reader stage=%s error=%s at=%s:%d retry=%ds",
                        stage, error, origin.name, origin.lineno, retry_delay,
                    )
                    with self.s.db:
                        self.s.put("reader", error)
                        self.s.put("catalog_time", 0)
                    self.retrying = True
                    try:
                        # A manual refresh may have started during collection or downloads.
                        result = await self.cancel_catalog()
                        if isinstance(result, (UnauthorizedError, AuthKeyError, AccountMismatch)):
                            self.expire()
                            return
                        if isinstance(result, FloodWaitError):
                            self.note_flood(result)
                        await asyncio.sleep(retry_delay)
                    finally:
                        self.retrying = False
                    retry_delay = min(retry_delay * 2, 60)
                    continue
                await asyncio.sleep(10)
        finally:
            self.ready = False
            if self.inbox_task is not None:
                self.inbox_task.cancel()
                await asyncio.gather(self.inbox_task, return_exceptions=True)
                self.inbox_task = None
            await self.cancel_catalog()
            await self.client.disconnect()


def format_post(post, items, footer, only):
    cleaner = TextCleaner(CleanerConfig())
    raw = "" if only or len(items) != len(post["items"]) else post["caption"]
    clean = cleaner.clean(raw, [TextEntity(**e) for e in post["entities"]])
    result = cleaner.with_footer(clean, footer)
    return result.text, domain_entities_to_aiogram(result.entities)


async def backfill_clips(s, connection):
    """Old videos may only have a review excerpt. Fingerprint verified originals only."""
    while True:
        for source, history, item in list(dedup.unindexed_clips(s)):
            while (s.flow.mode != "running" or not connection.ready
                   or s.get("reader_retry_at", 0) > time.time()
                   or connection.reader.download_lock.locked()):
                await asyncio.sleep(5)
            key = item["key"]
            reader = connection.reader
            if (key in s.photos.video.known or s.get("video_exact:" + key)
                    or source not in s.get("training" if history else "sources", {})):
                continue
            try:
                path = s.media / key
                if path.is_file():
                    await dedup.index_media(s, key, item["kind"], path)
                elif (item.get("origin") and source in reader.allowed
                      and item.get("bytes", 0) <= s.flow.limits["file"]):
                    await reader.materialize(source, item, key, index_only=True)
                else:
                    continue
            except FloodWaitError as exc:
                reader.note_flood(exc)
            except (RPCError, BufferError, OSError, ValueError, IndexError, KeyError) as exc:
                with s.db:
                    s.put("video_index_error", type(exc).__name__)
            await asyncio.sleep(15)
        await asyncio.sleep(3600)


class Publisher:
    def __init__(self, s, cfg, bot=None, reader=None):
        self.reader = reader
        self.route = [cfg.get(k) for k in ("owner", "review", "target")]
        self.s = s
        self.cfg = cfg
        self.bot = bot or Bot(cfg["token"])
        self.pending_retry = {}
        self.locks = WeakValueDictionary()
        self.slots = asyncio.Semaphore(4)
        self.inflight = set()
        self.refill_requested = asyncio.Event()
        self.send_requested = asyncio.Event()
        self.card_retry = {}
        self.pace = Outbound()
        self.redraws = {}
        remaining = s.get("telegram_retry_until", 0) - time.time()
        if remaining > 0:
            self.pace.throttle(remaining)

    def queue_card(self, oid, control):
        card = publishing.queue_cards(self.s, oid).get(oid)
        return card if card and card["control"] == control else None

    async def edit_queue_sheet(self, oid, card, msg, media, mark):
        legend.invalidate(self.s, oid)
        try:
            if msg is None:
                await self.bot.edit_message_media(
                    chat_id=self.cfg["review"], message_id=card["control"], media=media, reply_markup=mark
                )
            else:
                await msg.edit_media(media=media, reply_markup=mark)
            return True
        except TelegramBadRequest as exc:
            if "message is not modified" in str(exc).lower():
                return True
            # A rejected media conversion must still leave the owner a way to
            # discard the draft. Retry the sheet only in a new editing session.
            self.record_error(exc)
            with self.s.db:
                self.s.db.execute("""UPDATE offers
                    SET payload=json_set(payload,'$.queue_edit.sheet_unavailable',json('true'))
                    WHERE id=? AND control=? AND state='approved'
                    AND json_extract(payload,'$.queue_edit.edit_rev')=?""", (oid, card["control"], card["rev"]))
            return False

    async def update_card(self, oid, card, msg=None):
        if not await self.pace.acquire(Outbound.CARD if msg else Outbound.REPAIR):
            return
        if self.queue_card(oid, card["control"]) != card:
            return
        known = self.s.get("queue_cards", {})
        caption = None
        media = None
        remember_sheet = False
        if card.get("duplicate"):
            overlap = card["duplicate"] == "overlap"
            mark = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
                text="Есть повтор · изменить состав" if overlap else "Дубль · публикация заблокирована",
                callback_data=f"edit:{oid}:{card['rev']}" if overlap else f"status:{oid}"
            )]])
        else:
            post = edit = None
            if card["editable"] and (card["editing"] or card["album"]):
                post, _, payload = queue_edit.view(self.s, oid, card["control"])
                edit = payload.get("queue_edit")
                # An earlier picker approval already has a numbered sheet. A plain
                # control becomes one only when the owner opens the composition.
                sheet = payload.get("queue_sheet", "removed" in payload)
                # A picker cancelled before the initial approval also leaves a sheet,
                # but unlike a picker approval it has no "removed" field.
                photo = bool(getattr(msg, "photo", None))
                if card["album"] and photo and not sheet:
                    remember_sheet = bool(self.s.db.execute("""SELECT 1 FROM offers
                        WHERE id=? AND json_extract(log,'$.sendingtext[0]')=control""", (oid,)).fetchone())
                sheet = sheet or remember_sheet
                show_sheet = (edit and edit["composition"] and not edit.get("sheet_unavailable")
                              and not sheet and not photo)
                if show_sheet or (sheet and known.get(oid, {}).get("selected") != card["selected"]):
                    heading = f"{payload['series']} · " if payload.get("series") else ""
                    caption = heading + "В очереди на публикацию · № " + ", ".join(map(str, card["selected"]))
                    if show_sheet:
                        media = await sheet_media(post, self.s.flow.preview, self.reader, caption)
                        if self.cooldown() or self.queue_card(oid, card["control"]) != card:
                            return
            mark = queued_buttons(oid, card, post=post, edit=edit, icons=reactions.catalog_ids(self.s))
        try:
            if media is not None and not await self.edit_queue_sheet(oid, card, msg, media, mark):
                media = caption = None
                if self.queue_card(oid, card["control"]) != card:
                    return
            if media is not None:
                remember_sheet = True
            elif caption is not None:
                legend.invalidate(self.s, oid)
                if msg is None:
                    await self.bot.edit_message_caption(
                        chat_id=self.cfg["review"], message_id=card["control"], caption=caption, reply_markup=mark
                    )
                else:
                    await msg.edit_caption(caption=caption, reply_markup=mark)
            elif msg is None:
                await self.bot.edit_message_reply_markup(
                    chat_id=self.cfg["review"], message_id=card["control"], reply_markup=mark
                )
            elif getattr(msg, "reply_markup", None) != mark:
                await msg.edit_reply_markup(reply_markup=mark)
        except TelegramRetryAfter as exc:
            self.record_error(exc)
            return
        except TelegramBadRequest as exc:
            if "message is not modified" not in str(exc).lower():
                raise
        known = self.s.get("queue_cards", {})
        with self.s.db:
            if remember_sheet:
                self.s.db.execute("""UPDATE offers SET payload=json_set(payload,'$.queue_sheet',json('true'))
                    WHERE id=? AND control=? AND state='approved'""", (oid, card["control"]))
            if known.get(oid) != card:
                self.s.put("queue_cards", {**known, oid: card})
        self.card_retry.pop(oid, None)

    async def sync_queue_card(self):
        """Repair one missing or outdated keyboard between callback polls."""
        if self.route != self.s.route or not self.cfg.get("delivery_enabled"):
            return False
        if self.cooldown():
            return False
        cards = publishing.queue_cards(self.s)
        known = self.s.get("queue_cards", {})
        if known.keys() - cards.keys():
            with self.s.db:
                self.s.put("queue_cards", {k: v for k, v in known.items() if k in cards})
        now = time.monotonic()
        self.card_retry = {k: t for k, t in self.card_retry.items() if k in cards and t > now}
        # Fresh approvals outrank the one-time migration of timestamped keyboards.
        for oid in sorted(cards, key=lambda key: key in known):
            card = cards[oid]
            if known.get(oid) == card or oid in self.card_retry:
                continue
            try:
                lock = self.card_lock(card["control"])
                if lock.locked():
                    continue
                async with lock:
                    if self.queue_card(oid, card["control"]) == card:
                        await self.update_card(oid, card)
            except (TelegramAPIError, OSError, ValueError) as exc:
                self.card_retry[oid] = now + 60
                with self.s.db:
                    self.s.put("callback_error", type(exc).__name__)
            return True
        return False

    async def show_queue(self, q, oid, card, *, repeat):
        text = ("Уже в очереди · " if repeat else "В очереди · ")
        text += queue_status(card, oid, publishing.due(self.s))
        await self.answer_queue(q, oid, card, text)

    async def answer_queue(self, q, oid, card, text, *, alert=False):
        known = self.s.get("queue_cards", {}).get(oid)
        if self.cooldown() and known != card:
            text += " · Кнопки обновятся позже"
        try:
            await q.answer(text, show_alert=alert)
        finally:
            if card and known != card and self.queue_card(oid, q.message.message_id) == card:
                await self.update_card(oid, card, q.message)

    def cooldown(self):
        return max(0, self.pace.retry_until - self.pace.clock())

    def defer_render(self, oid, control, payload, render):
        """Only collapse redraws. Every tap already passed compose() and was saved."""
        token = object()
        self.redraws[oid] = token

        async def later():
            try:
                await asyncio.sleep(.25)
                if self.redraws.get(oid) is not token or self.cooldown():
                    return
                if not await self.pace.acquire(Outbound.CARD, valid=lambda: self.redraws.get(oid) is token):
                    return
                async with self.card_lock(control):
                    if self.redraws.get(oid) is not token or self.cooldown():
                        return
                    _, _, current = self.s.pending_offer(oid, control)
                    if (card_actions.stamp(current) != card_actions.stamp(payload)
                            or current.get("needs_caption")):
                        return
                    await render(reserved=True)
            except Conflict:
                pass  # The offer was resolved, invalidated or replaced.
            except (TelegramAPIError, OSError, ValueError) as exc:
                self.record_error(exc)
            finally:
                if self.redraws.get(oid) is token:
                    self.redraws.pop(oid, None)

        task = asyncio.create_task(later())
        self.inflight.add(task)
        task.add_done_callback(self.inflight.discard)

    async def clear_buttons(self, oid, msg=None):
        row = self.s.db.execute("""SELECT control,payload FROM offers
            WHERE id=? AND state IN ('cancelled','rejected','approved','publishing','sent')
            AND json_extract(payload,'$.clear_buttons')=1""", (oid,)).fetchone()
        if (not row or self.route != self.s.route or not self.cfg.get("delivery_enabled")
                or self.s.get("mode", "closed") == "closed" or not row["control"]
                or (msg and msg.message_id != row["control"]) or self.queue_card(oid, row["control"])):
            return False
        payload = json.loads(row["payload"])
        if payload.get("route") != self.route or payload.get("epoch") != self.s.get("epoch", 0):
            return False
        if not await self.pace.acquire(Outbound.CARD if msg else Outbound.REPAIR):
            return False
        try:
            if msg:
                await msg.edit_reply_markup(reply_markup=None)
            else:
                await self.bot.edit_message_reply_markup(
                    chat_id=self.cfg["review"], message_id=row["control"], reply_markup=None
                )
        except TelegramBadRequest as exc:
            if "message is not modified" not in str(exc).lower():
                raise
        self.acknowledge_clear(oid)
        return True

    def acknowledge_clear(self, oid):
        with self.s.db:
            self.s.db.execute("UPDATE offers SET payload=json_remove(payload,'$.clear_buttons') WHERE id=?", (oid,))

    async def repair_cleared(self):
        for oid, control in self.s.db.execute("""SELECT id,control FROM offers
                WHERE state IN ('cancelled','rejected','approved','publishing','sent')
                AND json_extract(payload,'$.clear_buttons')=1 AND control IS NOT NULL
                AND json_extract(payload,'$.epoch')=? AND json_extract(payload,'$.route')=json(?)""",
                (self.s.get("epoch", 0), dump(self.route))).fetchall():
            if self.pending_retry.get(oid, 0) > time.monotonic():
                continue
            lock = self.card_lock(control)
            if not lock.locked():
                async with lock:
                    try:
                        if await self.clear_buttons(oid):
                            return True
                    except (TelegramAPIError, OSError, ValueError) as exc:
                        self.record_error(exc)
                        self.pending_retry[oid] = time.monotonic() + 60
        return False

    def record_error(self, exc):
        self.s.last_button_error = {"at": int(time.time()), "type": type(exc).__name__}
        if isinstance(exc, TelegramRetryAfter):
            self.pace.throttle(exc.retry_after)
            self.s.last_button_error.update(seconds=exc.retry_after, method=type(exc.method).__name__)
            with self.s.db:
                self.s.put("telegram_retry_until", time.time() + self.cooldown())
        with self.s.db:
            self.s.put("callback_error", type(exc).__name__)

    def acknowledge(self, oid, payload):
        # SQLite json_set appends keys. Compare the contents, then CAS the exact
        # stored row so an intervening decision can never be acknowledged by mistake.
        with self.s.db:
            row = self.s.db.execute(
                "SELECT payload FROM offers WHERE id=? AND state='pending'", (oid,)
            ).fetchone()
            if not row or json.loads(row[0]) != payload:
                return
            ack = {**payload, "ui_ack": card_actions.stamp(payload)}
            ack.pop("needs_caption", None)
            ack.pop("refresh_icons", None)
            self.s.db.execute(
                "UPDATE offers SET payload=? WHERE id=? AND state='pending' AND payload=?",
                (dump(ack), oid, row[0]),
            )

    async def repair_pending(self):
        if (self.s.get("mode", "closed") == "closed" or self.route != self.s.route
                or not self.cfg.get("delivery_enabled") or self.cooldown()):
            return False
        for oid, control, raw in self.s.db.execute("""SELECT id,control,payload FROM offers
            WHERE state='pending' AND control IS NOT NULL
            AND (error IS NULL OR (error='overlap' AND json_type(payload,'$.draft')='array'))
            AND (json_type(payload,'$.draft') IS NULL OR json_extract(payload,'$.refresh_icons')=1)
            AND (json_type(payload,'$.needs_caption') IS NULL OR json_extract(payload,'$.refresh_icons')=1)
            AND (json_extract(payload,'$.edit_rev') IS NOT NULL
                 OR json_extract(payload,'$.palette') IS NOT NULL OR json_extract(payload,'$.refresh_icons')=1)""").fetchall():
            payload = json.loads(raw)
            if (oid in self.redraws or payload.get("ui_ack") == card_actions.stamp(payload)
                    or self.pending_retry.get(oid, 0) > time.monotonic()):
                continue
            lock = self.card_lock(control)
            if lock.locked():
                continue
            async with lock:
                try:
                    post, original, payload = self.s.pending_offer(oid, control)
                    # Catalog fan-out must leave the interactive budget available.
                    priority = Outbound.REPAIR if payload.get("refresh_icons") else Outbound.CARD
                    if self.pace.waiting[Outbound.PUBLICATION]:
                        return False
                    if self.pace.delay(priority) or not await self.pace.acquire(priority):
                        continue
                    if payload.get("needs_caption"):
                        # Never let a stale album sheet approve a changed selection.
                        mark = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
                            text="Обновить состав и реакции", callback_data=f"openrx:{oid}"
                        )]])
                    else:
                        mark = card_actions.controls(oid, post, original, payload,
                                                     reactions.catalog_ids(self.s),
                                                     publishing.config(self.s)["scheduled"])
                    try:
                        await self.bot.edit_message_reply_markup(
                            chat_id=self.cfg["review"], message_id=control, reply_markup=mark
                        )
                    except TelegramBadRequest as exc:
                        if "message is not modified" not in str(exc).lower():
                            raise
                    if payload.get("needs_caption"):
                        with self.s.db:
                            self.s.db.execute("""UPDATE offers SET payload=json_remove(payload,'$.refresh_icons')
                                WHERE id=? AND state='pending' AND payload=?""", (oid, raw))
                    else:
                        self.acknowledge(oid, payload)
                    self.pending_retry.pop(oid, None)
                except Conflict:
                    continue
                except (TelegramAPIError, OSError, ValueError) as exc:
                    self.record_error(exc)
                    if not isinstance(exc, TelegramRetryAfter):
                        self.pending_retry[oid] = time.monotonic() + 30
                return True
        return False

    async def maintenance(self):
        next_samples = 0
        while True:
            if (not self.pace.delay(Outbound.CARD) and not await self.repair_pending()
                    and not self.pace.delay(Outbound.REPAIR) and not await self.repair_cleared()
                    and not await self.sync_queue_card() and time.monotonic() >= next_samples):
                await legend.sync(self)
                next_samples = time.monotonic() + 3
            await asyncio.sleep(.5)

    def card_lock(self, control):
        return self.locks.setdefault(control, asyncio.Lock())

    async def callback(self, q, accepted=None):
        async with self.card_lock(getattr(q.message, "message_id", None)), self.slots:
            await self.handle_card(q, accepted)

    async def handle_card(self, q, accepted):
        def committed():
            if accepted:
                accepted.set()

        msg = q.message
        if (
            self.route != self.s.route
            or not msg
            or isinstance(msg, InaccessibleMessage)
            or q.from_user.id != self.cfg["owner"]
            or msg.chat.id != self.cfg["review"]
            or not self.cfg.get("delivery_enabled")
        ):
            committed()
            await q.answer("Недоступно")
            return
        self.pace.interaction()
        if q.data == "example":
            committed()
            await q.answer("Выбирайте реакцию в карточке поста по номеру образца")
            return
        action, _, ref = (q.data or "").partition(":")
        oid, sep, rev = ref.partition(":")
        try:
            terminal = card_actions.terminal(self.s, oid, msg.message_id)
            if terminal:
                committed()
                await q.answer(terminal)
                return
            card = self.queue_card(oid, msg.message_id)
            if action == "unsend" or (action.startswith("q") and not action.startswith("queue")):
                if not card or "editable" not in card:
                    raise Conflict("Карточка недоступна. Проверьте очередь.")
                if action == "unsend":
                    if rev != str(card["rev"]):
                        raise Conflict("Карточка обновлена. Проверьте выбор.")
                    with self.s.db:
                        publishing.cancel(self.s, oid, msg.message_id)
                    committed()
                    await q.answer("Публикация отменена")
                    await self.clear_buttons(oid, msg)
                else:
                    if not card["editable"]:
                        raise Conflict("Отправка уже началась. Изменение недоступно.")
                    notice = queue_edit.apply(self.s, oid, msg.message_id, action, rev)
                    committed()
                    await self.answer_queue(q, oid, self.queue_card(oid, msg.message_id), notice)
                return
            if card and card.get("duplicate") == "overlap" and action == "edit":
                card = None
            if card and card.get("duplicate"):
                committed()
                await q.answer("Измените состав, чтобы убрать повтор." if card["duplicate"] == "overlap"
                               else "Повтор. Карточка исключена из очереди.")
                await self.update_card(oid, card, msg)
                return
            if card:
                committed()
                await self.show_queue(q, oid, card, repeat=True)
                return
            if self.s.db.execute("""SELECT 1 FROM offers WHERE id=? AND control=? AND state='approved'
                    AND json_extract(payload,'$.epoch')=? AND json_extract(payload,'$.route')=json(?)
                    AND json_extract(payload,'$.clear_buttons')=1""",
                    (oid, msg.message_id, self.s.get("epoch", 0), dump(self.route))).fetchone() and self.s.get("mode") != "closed":
                committed()
                await q.answer("Уже в очереди на публикацию")
                return
            if action == "status":
                committed()
                await q.answer("Проверьте статус в панели")
                return
            if self.cooldown() and action not in ("yes", "queueyes", "publish", "queuepublish", "now", "no"):
                _, _, pending = self.s.pending_offer(oid, msg.message_id)
                if ("draft" in pending or pending.get("needs_caption") or
                        not (action.startswith("rx") or action in ("clear", "palette", "openrx", "donerx"))):
                    committed()
                    await q.answer(f"Telegram ограничил обновления. Повторите через {max(1, math.ceil(round(self.cooldown(), 6)))} с.")
                    return
            if action in ("queueyes","queuepublish") and not publishing.config(self.s)["scheduled"]:
                post,original,payload=self.s.pending_offer(oid,msg.message_id)
                view=post,original,payload,"Расписание отключено. Проверьте действие."
            else:
                action=action.removeprefix("queue")
                view = self.s.compose(oid, msg.message_id, action, rev if sep else "0")
        except Conflict as exc:
            committed()
            await self.answer_queue(q, oid, self.queue_card(oid, msg.message_id), str(exc), alert=True)
            return
        self.redraws.pop(oid, None)
        self.pending_retry.pop(oid, None)
        if not view:
            self.refill_requested.set()
        committed()  # Telegram rendering may still be in flight.
        if view:
            post, original, payload, notice = view
            icons = reactions.catalog_ids(self.s)
            timed = publishing.config(self.s)["scheduled"]

            async def render(reserved=False):
                if len(post["items"]) > 1 and (
                    payload.get("needs_caption") or action in ("edit", "cancel") or action.startswith("pick")
                    or ("draft" in payload and (notice or not getattr(msg, "photo", None)))
                ):
                    legend.invalidate(self.s, oid)
                    if not await display(msg, oid, post, original, payload, self.s.flow.preview, self.reader,
                                         permit=lambda: self.pace.acquire(Outbound.CARD), icons=icons, scheduled=timed):
                        return
                else:
                    if not reserved and not await self.pace.acquire(Outbound.CARD):
                        return
                    mark = card_actions.controls(oid, post, original, payload, icons, timed)
                    try:
                        await msg.edit_reply_markup(reply_markup=mark)
                    except TelegramBadRequest as exc:
                        if "message is not modified" not in str(exc).lower():
                            raise
                self.acknowledge(oid, payload)

            if self.cooldown():
                delay = max(1, math.ceil(round(self.cooldown(), 6)))
                if notice:
                    text = f"{notice} Пауза Telegram ещё {delay} с."
                elif action in ("openrx", "palette", "donerx"):
                    verb = "откроется" if payload.get("palette") else "закроется"
                    text = f"Меню {verb} после паузы Telegram · {delay} с"
                else:
                    selected = " ".join(publishing.reaction_caption(v, icons)
                                        for v in payload.get("choice", {}).get("icons", []))
                    text = f"Выбор сохранён · {selected or 'Без реакции'} · пауза Telegram {delay} с"
                await q.answer(text)
                return
            if (accepted is not None and (action.startswith("rx") or action == "clear")
                    and not payload.get("needs_caption") and "draft" not in payload):
                self.defer_render(oid, msg.message_id, payload, render)
                await q.answer(notice or None)
                return

            async def answer_query():
                # aiogram returns an unhashable TelegramMethod. gather indexes its inputs.
                await q.answer(notice or None)

            # An expired callback must never prevent the keyboard from being repaired.
            answer, edit = await asyncio.gather(answer_query(), render(), return_exceptions=True)
            if isinstance(answer, Exception):
                self.record_error(answer)
            if isinstance(edit, BaseException):
                raise edit
            return
        if action in ("yes", "publish"):
            card = self.queue_card(oid, msg.message_id)
            if card:
                await self.show_queue(q, oid, card, repeat=False)
                return
        await q.answer("Отклонено" if action == "no" else "В очереди")
        if action == "publish":
            if not await self.pace.acquire(Outbound.CARD):
                return
            row = self.s.db.execute("SELECT items FROM offers WHERE id=?", (oid,)).fetchone()
            positions = ", ".join(str(i["pos"]) for i in json.loads(row[0]))
            await msg.edit_caption(caption=f"В очереди на публикацию · № {positions}", reply_markup=None)
            self.acknowledge_clear(oid)
        else:
            await self.clear_buttons(oid, msg)

    async def dispatch(self, updates):
        """Fetch again after durable decisions, without waiting for unrelated redraws."""
        async def process(q, accepted):
            try:
                await self.callback(q, accepted)
            except Exception as exc:  # noqa: BLE001 - isolate a bad button, never replay an owner decision
                self.record_error(exc)
                if not accepted.is_set():
                    accepted.set()
                    try:
                        await q.answer("Не удалось сохранить действие. Повторите нажатие.", show_alert=True)
                    except (TelegramAPIError, OSError, ValueError) as notify_error:
                        self.record_error(notify_error)
            finally:
                accepted.set()

        waiting = []
        for update in updates:
            if update.callback_query:
                accepted = asyncio.Event()
                task = asyncio.create_task(process(update.callback_query, accepted))
                self.inflight.add(task)
                task.add_done_callback(self.inflight.discard)
                waiting.append((task, accepted))
        for task, accepted in waiting:
            await accepted.wait()
            if task.done():
                task.result()
        if updates:
            with self.s.db:
                self.s.put("offset", updates[-1].update_id + 1)

    async def poll(self):
        while True:
            try:
                updates = await self.bot.get_updates(
                    offset=self.s.get("offset"), limit=8, timeout=20, allowed_updates=["callback_query"]
                )
                self.s.last_bot_poll = int(time.time())
                await self.dispatch(updates)
            except (TelegramAPIError, OSError, ValueError) as e:
                with self.s.db:
                    self.s.put("poll_error", type(e).__name__)
                await asyncio.sleep(e.retry_after + 1 if isinstance(e, TelegramRetryAfter) else 2)

    def claim_controls(self):
        """A definite 429 after complete album receipts may retry only its keyboard."""
        s = self.s
        if (self.route != s.route or not self.cfg.get("delivery_enabled")
                or s.get("mode", "closed") == "closed" or publishing.config(s)["pause"]
                or not self.pace.can_start_refill(1)):
            return None
        rows = s.db.execute("""SELECT o.* FROM offers o JOIN posts p ON p.id=o.post
            WHERE o.state='uncertain' AND o.error='TelegramRetryAfter'
            AND o.vote IS NULL AND o.control IS NULL AND p.invalid=0 AND p.history=0
            ORDER BY o.rowid""").fetchall()
        for row in rows:
            payload = json.loads(row["payload"])
            items = json.loads(row["items"])
            log = json.loads(row["log"])
            if not isinstance(log, dict) or not isinstance(log.get("sending0"), list):
                continue
            receipts = log["sending0"]
            if (payload.get("route") != self.route or payload.get("epoch") != s.get("epoch", 0)
                    or s.post(row["post"])["source"] not in s.get("sources", {})
                    or set(log) != {"sending0"} or not 2 <= len(items) <= 10
                    or len(receipts) != len(items) or not all(type(i) is int and i > 0 for i in receipts)
                    or len(set(receipts)) != len(items)
                    or "caption" not in payload or utf16_len(payload["caption"]) > 1024
                    or not all(payload.get("file_ids", {}).get(i["key"]) for i in items)):
                continue
            with s.db:
                changed = s.db.execute("""UPDATE offers SET state='sending',error=NULL
                    WHERE id=? AND state='uncertain' AND error='TelegramRetryAfter'
                    AND vote IS NULL AND control IS NULL""", (row["id"],))
                if changed.rowcount:
                    return {**row, "state": "sending", "reply_to": receipts[0]}
        return None

    async def resume_controls(self, row):
        """Never pass a delivered album through upload, reindexing or reselection."""
        s = self.s
        payload = json.loads(row["payload"])
        items = json.loads(row["items"])
        post = s.post(row["post"])
        if (row["state"] != "sending" or row["vote"] is not None or payload.get("route") != self.route
                or post["source"] not in s.get("sources", {}) or not self.reader
                or not await self.reader.verify(post)):
            raise ValueError("Invalid control recovery")
        await self.pace.acquire(Outbound.REFILL)
        post = s.post(row["post"])
        if (self.route != s.route or not self.cfg.get("delivery_enabled")
                or s.get("mode", "closed") == "closed" or publishing.config(s)["pause"]
                or payload["epoch"] != s.get("epoch", 0) or post["source"] not in s.get("sources", {})):
            raise ValueError("Inactive")
        mark = publication_buttons(keyboard(row["id"], True), row["id"], payload,
                                   reactions.catalog_ids(s), publishing.config(s)["scheduled"])
        heading = f"{payload['series']} · " if payload.get("series") else ""
        message = await self.bot.send_message(
            self.cfg["review"], f"{heading}Вложений · {len(items)}", reply_markup=mark,
            reply_parameters=ReplyParameters(message_id=row["reply_to"], allow_sending_without_reply=False),
        )
        with s.db:
            s.db.execute("""UPDATE offers SET state='pending',control=?,updated=?,error=NULL,
                log=json_set(log,'$.sendingtext',json_array(?))
                WHERE id=? AND state='sending' AND vote IS NULL AND control IS NULL""",
                (message.message_id, int(time.time()), message.message_id, row["id"]))
        s.flow.decision(row["post"])
        for item in items:
            if item.get("transfer"):
                s.flow.drop(item["key"])

    def claim_next(self):
        due = min(publishing.due(self.s).values(), default=None)
        if self.cooldown():
            return None
        if due is not None and due <= time.time():
            return self.s.claim()
        if (self.pace.delay(Outbound.REFILL) or self.redraws
                or (due is not None and due - time.time() < 5)):
            return None
        recovery = self.claim_controls()
        if recovery:
            return recovery
        # Budget a whole group, including its control message, before claiming it.
        queued = self.s.db.execute(f"""SELECT json_array_length(o.items)
            FROM offers o JOIN posts p ON p.id=o.post
            WHERE {publishing.queued_filter(self.s)} AND p.invalid=0 AND p.history=0
            ORDER BY {publishing.QUEUED_ORDER} LIMIT 1""").fetchone()
        if queued and self.pace.can_start_refill(queued[0] + 1):
            return self.s.claim()
        return None

    async def send(self, row):
        if "reply_to" in row:
            await self.resume_controls(row)
            return
        restored = set()
        try:
            await self._send(row, restored)
        finally:
            for key in restored:
                self.s.flow.drop(key)

    async def _send(self, row, restored):
        final = row["state"] == "publishing"
        if final and row["vote"] != 1:
            raise ValueError("Missing owner vote")
        cfg = self.cfg
        oid = row["id"]
        post = self.s.post(row["post"])
        if post["source"] not in self.s.get("sources", {}):
            raise ValueError("Inactive")
        chat = cfg["target" if final else "review"]
        items = json.loads(row["items"])
        payload = json.loads(row["payload"])
        if payload.get("route") != self.route or not cfg.get("delivery_enabled"):
            raise ValueError("Route changed")
        verified = await self.reader.verify(post) if self.reader else None
        if not verified:
            if not payload.get("origin"):
                self.s.invalidate(row["post"])
            else:
                with self.s.db:
                    self.s.db.execute("UPDATE offers SET state='unsupported',error='Original changed' WHERE id=?",(oid,))
                self.s.flow.decision(row["post"])
                return
            raise ValueError("Original changed")
        log = json.loads(row["log"])
        if "caption" not in payload:
            text, ent = format_post(post, items, cfg["footer"], payload["footer_only"])
            payload.update(
                caption=text, entities=[e.model_dump(exclude_none=True) for e in ent or []]
            )
            with self.s.db:
                self.s.db.execute(
                    """UPDATE offers SET payload=json_set(payload,'$.caption',?,'$.entities',json(?))
                       WHERE id=?""", (text, dump(payload["entities"]), oid)
                )
        text = payload["caption"]
        ent = payload["entities"]
        if utf16_len(text) > 4096:
            raise ValueError("Caption too long")
        overflow = utf16_len(text) > 1024
        album = len(payload.get("scope") or post["items"]) > 1
        series = payload.get("series")
        heading = f"{series} · " if series else ""
        mark = None if final else publication_buttons(keyboard(oid,album),oid,payload,
                    reactions.catalog_ids(self.s),publishing.config(self.s)["scheduled"])

        def archive(step, msgs, group=None):
            if group and not final and len(msgs) == len(group):
                for item, message in zip(group, msgs, strict=True):
                    media = getattr(message, item["kind"], None)
                    if item["kind"] == "photo" and media:
                        media = media[-1]
                    if getattr(media, "file_id", None):
                        payload.setdefault("file_ids", {})[item["key"]] = media.file_id
            log[step] = [m.message_id for m in msgs]
            with self.s.db:
                # The callback can acknowledge a button edit while the publication is in flight.
                if final:
                    self.s.db.execute("UPDATE offers SET log=? WHERE id=?", (dump(log), oid))
                else:
                    self.s.db.execute(
                        """UPDATE offers SET log=?,payload=json_set(payload,'$.file_ids',json(?))
                           WHERE id=?""", (dump(log), dump(payload.get("file_ids", {})), oid)
                    )

        ids = payload.get("file_ids", {}) if final else {}
        for item in items:
            if item["key"] in ids:
                continue
            size = item["bytes"]
            if size > upload_limit(item):
                if not final:
                    with self.s.db:
                        self.s.db.execute(
                            "UPDATE offers SET state='unsupported',error='Telegram file limit' WHERE id=? AND state='sending'",
                            (oid,),
                        )
                    self.s.flow.decision(row["post"])
                    return
                raise ValueError("Telegram file limit")
            if item.get("transfer") and not (self.s.media / item["key"]).is_file():
                restored.add(item["key"])
                await self.reader.restore_item(post, item, verified)
        missing = [i for i in items if i["kind"] == "photo" and i["key"] not in self.s.photos.known]
        if missing:
            for key, sig in await asyncio.to_thread(dedup.index_files, self.s, missing):
                self.s.photos.add(key, sig)
        for item in items:
            key = item["key"]
            if (item["kind"] in ("animation", "video") and key not in self.s.photos.video.known
                    and not self.s.get("video_exact:" + key) and (self.s.media / key).is_file()):
                await dedup.index_media(self.s, key, item["kind"], self.s.media / key)
        if dedup.reconcile(self.s, oid):
            return
        parts = []
        for k, seq in groupby(items, lambda x: x["kind"] == "animation"):
            group = list(seq)
            parts.extend([[x] for x in group] if k else [group])
        single = not album and not overflow
        last = None

        def check_active():
            self.s.post(row["post"])
            if publishing.config(self.s)["pause"]:
                raise ValueError("Paused")
            if self.s.get("mode", "closed") == "closed" or payload["epoch"] != self.s.get(
                "epoch", 0
            ):
                raise ValueError("Paused")

        async def permit(weight=1):
            await self.pace.acquire(Outbound.PUBLICATION if final else Outbound.REFILL, weight=weight)
            check_active()

        for i, group in enumerate(parts):
            await permit(len(group))
            if not i and dedup.reconcile(self.s, oid):
                return

            def media(x):
                if x["key"] in ids:
                    return ids[x["key"]]
                suffix = {
                    "photo": ".jpg",
                    "video": ".mp4",
                    "animation": ".gif" if x.get("mime") == "image/gif" else ".mp4",
                }[x["kind"]]
                return FSInputFile(self.s.media / x["key"], filename="media" + suffix)

            attrs = {"caption": text, "caption_entities": ent} if i == 0 and not overflow else {}
            if len(group) == 1:
                item = group[0]
                method = getattr(self.bot, "send_" + item["kind"])
                last = await method(
                    chat, media(item), reply_markup=mark if single else None, **attrs
                )
                msgs = [last]
            else:
                objs = [
                    (InputMediaPhoto if x["kind"] == "photo" else InputMediaVideo)(
                        media=media(x), **(attrs if j == 0 else {})
                    )
                    for j, x in enumerate(group)
                ]
                msgs = await self.bot.send_media_group(chat, media=objs)
                last = msgs[-1]
            archive(row["state"] + str(i), msgs, group)
        if (
            not final
            and any(item.get("transfer") for item in items)
            and any(item["key"] not in payload.get("file_ids", {}) for item in items)
        ):
            raise ValueError("Missing Telegram media receipt")
        if overflow and not final and album:
            await permit()
            caption = await self.bot.send_message(chat, text, entities=ent)
            archive("sendingcaption", [caption])
            overflow = False
        if overflow or (not final and not single):
            await permit()
            last = await self.bot.send_message(
                chat,
                text if overflow else f"{heading}Вложений · {len(items)}",
                entities=ent if overflow else None,
                reply_markup=mark,
            )
            archive(row["state"] + "text", [last])
        with self.s.db:
            self.s.db.execute(
                "UPDATE offers SET state=?,control=COALESCE(control,?),updated=?,error=NULL WHERE id=? AND state=?",
                (
                    "sent" if final else "pending",
                    last.message_id,
                    int(time.time()),
                    oid,
                    row["state"],
                ),
            )

            if final:
                current = self.s.db.execute("SELECT payload FROM offers WHERE id=?", (oid,)).fetchone()
                reactions.enqueue(self.s,oid,json.loads(current[0]),log["publishing0"][0],cfg)
        self.s.flow.decision(row["post"])
        for item in items:
            if item.get("transfer") and item["key"] not in restored:
                self.s.flow.drop(item["key"])

    async def index_local(self, live=False):
        s = self.s
        for post, items in dedup.missing(s, live):
            for key, sig in await asyncio.to_thread(dedup.index_files, s, items):
                s.photos.add(key, sig)
        dedup.reconcile(s)
        with s.db:
            parallel.refresh(s)

    async def backfill_photos(self):
        """Use cached previews first. Only fetch missing, authorized Telegram thumbnails."""
        s = self.s
        while True:
            try:
                for post, items in dedup.missing(s):
                    if not items[0].get("origin"):
                        continue
                    while (s.flow.mode != "running" or not self.reader.ready
                           or s.get("reader_retry_at", 0) > time.time()
                           or self.reader.reader.download_lock.locked()):
                        await asyncio.sleep(5)
                    current = s.db.execute(
                        "SELECT history FROM posts WHERE id=? AND invalid=0", (post["id"],)
                    ).fetchone()
                    if not current or post["source"] not in s.get(
                        "training" if current[0] else "sources", {}
                    ):
                        continue
                    reader = self.reader.reader
                    if post["source"] not in reader.allowed:
                        continue
                    thumbs = await self.reader.album_thumbs(post, [i["pos"] for i in items])
                    before = len(s.photos.pairs())
                    for key, sig in await asyncio.to_thread(dedup.index_thumbs, items, thumbs):
                        s.photos.add(key, sig)
                    if len(s.photos.pairs()) != before:
                        s.dedup_dirty = True
                        dedup.reconcile(s)
                    await asyncio.sleep(2)
                await asyncio.sleep(3600)
            except (OSError, RPCError, ValueError, IndexError, KeyError) as exc:
                with s.db:
                    s.put("photo_index_error", type(exc).__name__)
                await asyncio.sleep(60)

    async def replenish(self):
        """Plan the next cards even while the ordered sender is uploading a previous album."""
        while True:
            self.refill_requested.clear()
            if self.reader and self.reader.ready:
                if getattr(self.s, "dedup_dirty", False):
                    with self.s.db:
                        parallel.refresh(self.s)
                    self.s.dedup_dirty = False
                dedup.reconcile(self.s)
                publishing.refill(self.s)
                self.send_requested.set()
            try:
                await asyncio.wait_for(self.refill_requested.wait(), 15)
            except TimeoutError:
                pass

    async def run(self):
        await self.index_local()
        tasks = [asyncio.create_task(job()) for job in
                 (self.backfill_photos, self.poll, self.maintenance, self.replenish)]
        try:
            while True:
                for task in tasks:
                    if task.done():
                        task.result()
                if not self.reader or not self.reader.ready:
                    await asyncio.sleep(1)
                    continue
                self.send_requested.clear()
                row = self.claim_next()
                if not row:
                    try:
                        await asyncio.wait_for(self.send_requested.wait(), 1)
                    except TimeoutError:
                        pass
                    continue
                try:
                    await self.send(row)
                except Exception as e:  # noqa: BLE001 - never replay an ambiguous external write
                    if isinstance(e, TelegramRetryAfter):
                        self.record_error(e)
                    retry = isinstance(e, TelegramRetryAfter) and not any(
                        x.startswith(row["state"])
                        for x in json.loads(
                            self.s.db.execute(
                                "SELECT log FROM offers WHERE id=?", (row["id"],)
                            ).fetchone()[0]
                        )
                    )
                    state = ("approved" if row["vote"] == 1 else "queued") if retry else "uncertain"
                    with self.s.db:
                        self.s.db.execute(
                            "UPDATE offers SET state=?,error=? WHERE id=?",
                            (state, type(e).__name__, row["id"]),
                        )
                    if retry:
                        await asyncio.sleep(e.retry_after)
        finally:
            tasks.extend(self.inflight)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await self.bot.session.close()
