"""Incremental duplicate protection for the owner's published channel media."""

import asyncio
import json
import shutil
import time
from datetime import UTC, datetime

from telethon import utils
from telethon.errors import FloodWaitError, RPCError

from . import dedup
from .telegram import digest, inbox_media, kind

PAGE = 50
OVERLAP = 12
RETRY = 120
DECODER_RETRY = 3600
INTERVAL = 30
SCHEMA = """
CREATE TABLE IF NOT EXISTS target_media (
    owner INTEGER, target INTEGER, message INTEGER, media INTEGER,
    key TEXT, state TEXT NOT NULL, retry INTEGER DEFAULT 0,
    PRIMARY KEY(owner,target,message,media)
)
"""


def _route(s):
    if not s.route:
        return None
    owner, review, target = s.route
    owner = owner or s.get("telegram_owner")
    if type(owner) is int and owner > 0 and type(target) is int and target < 0 and target != review:
        return owner, target


def _registered(s):
    return _route(s) and s.db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='target_media'"
    ).fetchone()


def keys(s):
    if not _registered(s):
        return set()
    return {row[0] for row in s.db.execute(
        "SELECT key FROM target_media WHERE owner=? AND target=? AND key IS NOT NULL", _route(s)
    )}


def status(s):
    route = _route(s)
    counts = {}
    registered = exact_only = 0
    if _registered(s):
        for name, count, keyed in s.db.execute(
            """SELECT state,count(*),count(key) FROM target_media
            WHERE owner=? AND target=? GROUP BY state""", route
        ):
            counts[name] = count
            registered += keyed
            if name in ("pending", "exact"):
                exact_only += keyed
    state = s.get(_setting(route), {}) if route else {}
    return {
        "checked_at": state.get("checked_at", 0),
        "registered": registered,
        "exact_only": exact_only,
        "pending": counts.get("pending", 0),
        "skipped": counts.get("skipped", 0),
        "error": state.get("error"),
    }


def _setting(route):
    return f"target_sync:{route[0]}:{route[1]}"


def _active(s, connection, cfg, reader, route, version):
    owner, target = route
    return (
        s.flow.mode == "running" and connection.ready and connection.reader is reader
        and reader.s is s and reader.ready and not reader.flood_delay()
        and _route(s) == route and cfg.get("target") == target
        and (cfg.get("owner") or s.get("telegram_owner")) == owner
        and reader.cfg.get("owner") == getattr(reader, "checked_owner", None) == owner
        and reader.cfg.get("target") == target and str(target) in reader.allowed
        and s.get("training", {}).get(str(target)) == version
    )


def _start(s, target, version):
    source = str(target)
    end = s.get(f"history_end:{version}:{source}")
    if type(end) is not int or end <= 0:
        end = s.db.execute(
            "SELECT max(stamp) FROM posts WHERE source=? AND history=1 AND invalid=0", (source,)
        ).fetchone()[0]
    # Old stores can have a last imported message but no recorded end time.
    anchor = s.get(f"archive:{version}:{source}")
    if type(end) is int and end > 0:
        return {"offset_date": datetime.fromtimestamp(max(0, end - 61), UTC)}
    if type(anchor) is int and anchor > 0:
        return {"min_id": max(0, anchor - OVERLAP)}
    return None


def _sent(s, ids):
    """Only final-channel receipts count. Resend's own message IDs can overlap."""
    known = {}
    for raw, receipt in s.db.execute(
        """SELECT items,log FROM offers WHERE state IN ('sent','uncertain','publishing')
        AND json_extract(payload,'$.route')=json(?)""", (json.dumps(s.route),)
    ):
        items, log = json.loads(raw), json.loads(receipt)
        positions = []
        for i in range(len(items)):
            group = log.get(f"publishing{i}")
            if not isinstance(group, list):
                break
            positions.extend(group)
        for mid, item in zip(positions, items):
            if type(mid) is int and mid in ids:
                known[mid] = item["key"]
    return known


def _media(message, target):
    if not message or not inbox_media(message) or getattr(message, "noforwards", False):
        return None
    if utils.get_peer_id(message.peer_id) != target:
        return None
    return (message.photo or message.document).id


def _record(s, route, message, media, key, state, retry=0):
    with s.db:
        s.db.execute(
            """INSERT OR REPLACE INTO target_media(owner,target,message,media,key,state,retry)
            VALUES(?,?,?,?,?,?,?)""", (*route, message, media, key, state, retry)
        )
    if key:
        s.dedup_dirty = True


async def _download(s, reader, message, active):
    flow = s.flow
    size = message.file.size
    path = s.media / "target-history.part"
    async with reader.download_lock:
        if not active() or size > flow.space()[2]:
            raise BufferError("Unavailable")
        flow.active.add("target-history")
        flow.reserved = size

        async def progress(done, total):
            flow.reserved = max(0, size - done)
            if done > size or not active() or shutil.disk_usage(path.parent).free < flow.limits[
                "server_reserve"
            ]:
                raise BufferError("Interrupted")

        try:
            if not await message.download_media(file=str(path), progress_callback=progress):
                raise OSError("Incomplete")
            if path.stat().st_size != size or not active():
                raise OSError("Incomplete")
            key = await asyncio.to_thread(digest, path)
            if not active():
                raise BufferError("Interrupted")
            try:
                indexed = await dedup.index_media(s, key, kind(message), path)
            except (OSError, ValueError):
                # A decoder error does not invalidate an otherwise complete file.
                indexed = False
            if indexed is None:
                return key, "pending"
            return key, "indexed" if indexed else "exact"
        finally:
            flow.active.discard("target-history")
            flow.reserved = 0
            path.unlink(missing_ok=True)


async def poll(s, connection, cfg):
    """Commit the page and its pending media together, then process bounded work."""
    route = _route(s)
    if not route:
        return False
    target = route[1]
    version = s.get("training", {}).get(str(target))
    reader = connection.reader

    def active():
        return _active(s, connection, cfg, reader, route, version)

    if version is None or not active():
        return False
    setting = _setting(route)
    state = s.get(setting, {})
    if state.get("version") != version:
        state = {"version": version}
    cursor = state.get("cursor", 0)
    options = {"min_id": max(0, cursor - OVERLAP)} if cursor else _start(s, target, version)
    if not options:
        return False
    if "offset_date" in options:
        state["since"] = int(options["offset_date"].timestamp())
    s.db.execute(SCHEMA)
    (s.media / "target-history.part").unlink(missing_ok=True)
    try:
        page = await reader.client.get_messages(target, limit=PAGE, reverse=True, **options)
        if not active():
            return False
        messages = {m.id: m for m in page if m and utils.get_peer_id(m.peer_id) == target}
        with s.db:
            for mid, message in messages.items():
                if message.date.timestamp() <= state.get("since", 0):
                    continue
                media = _media(message, target)
                if media is not None:
                    # A pre-existing receipt may have been matched by message ID alone.
                    if getattr(message, "edit_date", None) is not None:
                        s.db.execute(
                            """UPDATE target_media SET state='pending',key=NULL
                            WHERE owner=? AND target=? AND message=? AND media=? AND state='sent'""",
                            (*route, mid, media),
                        )
                    s.db.execute(
                        """INSERT OR IGNORE INTO target_media(owner,target,message,media,state)
                        VALUES(?,?,?,?,'pending')""", (*route, mid, media)
                    )
            state.update(cursor=max([cursor, *messages]), checked_at=int(time.time()), error=None)
            s.put(setting, state)
        pending = s.db.execute(
            """SELECT message,media,key,EXISTS (
                SELECT 1 FROM target_media old
                WHERE old.owner=p.owner AND old.target=p.target AND old.message=p.message
                AND old.media<>p.media
            ) AS replaced FROM target_media p WHERE owner=? AND target=?
            AND state='pending' AND retry<=? ORDER BY retry,message LIMIT 8""",
            (*route, int(time.time())),
        ).fetchall()
        ids = {r[0] for r in pending}
        missing = sorted(ids - messages.keys())
        if missing:
            fetched = await reader.client.get_messages(target, ids=missing)
            messages.update({m.id: m for m in fetched if m})
        known = _sent(s, ids) if ids else {}
        for mid, media, previous, replaced in pending:
            if not active():
                return False
            message = messages.get(mid)
            if _media(message, target) != media:
                _record(s, route, mid, media, previous, "exact" if previous else "skipped")
                continue
            # A receipt has no media identity. Even a caption edit requires checking
            # the actual file, since the owner could have replaced it before the first poll.
            if (not previous and mid in known and not replaced
                    and getattr(message, "edit_date", False) is None):
                _record(s, route, mid, media, known[mid], "sent")
                continue
            if (s.flow.size_issue(message.file.size)
                    or (reader.cfg.get("max_bytes") and message.file.size > reader.cfg["max_bytes"])):
                _record(s, route, mid, media, previous, "exact" if previous else "skipped")
                continue
            try:
                key, result = await _download(s, reader, message, active)
            except FloodWaitError:
                raise
            except (RPCError, OSError, ValueError, BufferError):
                _record(s, route, mid, media, previous, "pending", int(time.time()) + RETRY)
                continue
            if not active():
                return False
            retry = int(time.time()) + DECODER_RETRY if result == "pending" else 0
            _record(s, route, mid, media, key, result, retry)
        return len(page) == PAGE or len(pending) == 8
    except FloodWaitError as exc:
        reader.note_flood(exc)
    except (RPCError, OSError, ValueError) as exc:
        with s.db:
            s.put(setting, {**state, "error": type(exc).__name__})
    return False


async def run(s, connection, cfg):
    while True:
        try:
            more = await poll(s, connection, cfg)
        except Exception as exc:  # noqa: BLE001 - isolate this background index from the Reader
            route = _route(s)
            if route:
                setting = _setting(route)
                with s.db:
                    s.put(setting, {**s.get(setting, {}), "error": type(exc).__name__})
            more = False
        await asyncio.sleep(2 if more else INTERVAL)
