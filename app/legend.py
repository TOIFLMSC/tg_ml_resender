"""Native samples on the original Resend control, isolated from publication data."""

import asyncio
import re
import time

from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter
from telethon import types
from telethon.errors import FloodWaitError, RPCError

from . import publishing
from .outbound import Outbound
from .store import dump
from .utils.entities import utf16_len

LABEL = "\nОсобые реакции"
OLD_CAPTION = "Особые реакции Edging Hub · номера на кнопках соответствуют образцам."
KEY = "resend_samples"


def samples(s):
    return sorted(
        (i["number"], i["id"][7:], i.get("alt") or "⭐")
        for i in s.get("reaction_icons", [])
        if i["id"].startswith("custom:") and i.get("number")
    )


def decorate(message, items):
    text = message.raw_text or ""
    entities = list(message.entities or [])
    prefix, marker, _ = text.rpartition(LABEL)
    if marker:
        # Never strip unrelated text or an entity crossing the boundary.
        offset = utf16_len(prefix)
        previous = [e for e in entities if e.offset >= offset]
        if not previous or any(not isinstance(e, types.MessageEntityCustomEmoji) for e in previous):
            raise ValueError("Unknown sample suffix")
        raw = text.encode("utf-16-le")
        cursor = utf16_len(prefix + marker)
        for e in previous:
            number = raw[2 * cursor : 2 * e.offset].decode("utf-16-le")
            if not re.fullmatch(r"   №[0-9]+ ", number):
                raise ValueError("Unrelated text")
            cursor = e.offset + e.length
        if cursor != utf16_len(text) or any(
            e.offset < offset < e.offset + e.length for e in entities
        ):
            raise ValueError("Unrelated suffix")
        text = prefix
        entities = [e for e in entities if e.offset < offset]
    if items:
        text += LABEL
        for number, document, alt in items:
            text += f"   №{number} "
            entities.append(
                types.MessageEntityCustomEmoji(utf16_len(text), utf16_len(alt), int(document))
            )
            text += alt
    if utf16_len(text) > (1024 if message.media else 4096) or len(entities) > 100:
        raise ValueError("Sample overflow")
    return text, entities


def active(s, key=None):
    sources = s.get("sources", {})
    return [
        (oid, mid, state)
        for oid, mid, state, source in s.db.execute(
            """SELECT o.id,o.control,o.state,p.source
            FROM offers o JOIN posts p ON p.id=o.post
            WHERE (o.state='pending' OR (o.state='approved' AND o.vote=1))
              AND o.control IS NOT NULL AND p.history=0 AND p.invalid=0
              AND (o.error IS NULL OR o.state='approved'
                   OR (o.error='overlap' AND json_type(o.payload,'$.draft')='array'))
              AND json_extract(o.payload,'$.route')=json(?) AND json_extract(o.payload,'$.epoch')=?
              AND NOT coalesce(json_extract(o.payload,'$.immediate'),0)
              AND NOT coalesce(json_extract(o.payload,'$.clear_buttons'),0)
              AND (? IS NULL OR o.id=?)
            ORDER BY o.state='pending' DESC, o.control DESC""",
            (dump(s.route), s.get("epoch", 0), key, key),
        )
        if source in sources
    ]


def invalidate(s, oid):
    # The album editor may replace either the caption or its entire thumbnail sheet.
    done = s.get(KEY, {})
    if oid in done:
        done[oid] = None
        with s.db:
            s.put(KEY, done)


def status(s):
    done = s.get(KEY, {})
    version = publishing.fingerprint(samples(s))
    cards = active(s)
    verified = [state for oid, mid, state in cards if done.get(oid) == [mid, version]]
    old = s.get("reaction_legend", {})
    return {
        "active": len(cards),
        "verified": len(verified),
        "pending": verified.count("pending"),
        "approved": verified.count("approved"),
        "errors": sorted({err for _, err in getattr(s, "sample_retry", {}).values()}),
        "legacy": bool(old.get("message") and old.get("route") == s.route),
    }


def bound(message, channel, mid, oid):
    if not message or message.id != mid or message.chat_id != channel:
        return False
    for row in getattr(message.reply_markup, "rows", ()):
        for button in row.buttons:
            data = getattr(getattr(button, "type", button), "data", b"")
            if data and data.split(b":")[1:2] == [oid.encode()]:
                return True
    return False


def enabled(pub, reader):
    s, cfg = pub.s, pub.cfg
    return (
        pub.reader.ready
        and pub.reader.reader is reader
        and reader.cfg.get("owner") == cfg.get("owner")
        and pub.route == s.route == [cfg["owner"], cfg["review"], cfg["target"]]
        and cfg.get("delivery_enabled")
        and str(cfg["review"]).startswith("-100")
        and cfg["review"] != cfg["target"]
        and s.get("mode", "closed") != "closed"
        and s.get("reader_retry_at", 0) <= time.time()
        and not publishing.config(s)["pause"]
    )


def recover_keyboard(s):
    # A lost edit receipt, including a restart after sending, must not strand a card.
    editing = s.get("resend_edit")
    if not editing:
        return False
    oid, mid = editing
    with s.db:
        for _, control, state in active(s, oid):
            if control != mid:
                continue
            if state == "approved":
                known = s.get("queue_cards", {})
                known.pop(oid, None)
                s.put("queue_cards", known)
            else:
                s.db.execute(
                    """UPDATE offers SET payload=json_remove(
                    json_set(payload,'$.refresh_icons',json('true')),'$.ui_ack') WHERE id=?""",
                    (oid,),
                )
        s.put("resend_edit", None)
    return True


async def update(pub, reader, card, items):
    oid, mid, _ = card
    s, channel = pub.s, pub.cfg["review"]
    client = reader.client

    def payload():
        row = s.db.execute("SELECT payload FROM offers WHERE id=?", (oid,)).fetchone()
        return row[0] if row else None

    before = payload()

    def current():
        return (
            enabled(pub, reader)
            and active(s, oid) == [card]
            and payload() == before
            and samples(s) == items
        )

    # Slow reads never hold up a tap. Drop the result if an editor moved on.
    msg = await client.get_messages(channel, ids=mid)
    lock = pub.card_lock(mid)
    if lock.locked() or not current():
        return
    if not bound(msg, channel, mid, oid):
        raise ValueError("Unbound control")
    text, entities = decorate(msg, items)
    if text != msg.raw_text or entities != list(msg.entities or []):
        markup = msg.reply_markup
        with s.db:
            s.put("resend_edit", [oid, mid])
        # Omit buttons so Telegram preserves the bot's callback keyboard.
        async with lock, asyncio.timeout(3):
            await client.edit_message(
                channel, mid, text, formatting_entities=entities, parse_mode=None
            )
        msg = await client.get_messages(channel, ids=mid)
        # If the decision or session changed, keep the recovery marker. The
        # next pass will restore the current keyboard, never the stale snapshot.
        if lock.locked() or not current():
            return
        if not bound(msg, channel, mid, oid) or msg.reply_markup != markup:
            raise ValueError("Keyboard verification failed")
        with s.db:
            s.put("resend_edit", None)
        if not msg or msg.raw_text != text or list(msg.entities or []) != entities:
            raise ValueError("Sample verification failed")
    if not lock.locked() and current():
        with s.db:
            done = s.get(KEY, {})
            done[oid] = [mid, publishing.fingerprint(items)]
            s.put(KEY, done)


async def retire(pub, reader, old):
    s, channel, mid = pub.s, pub.cfg["review"], old["message"]
    msg = await reader.client.get_messages(channel, ids=mid)
    if (
        not enabled(pub, reader)
        or s.get("reaction_legend") != old
        or s.db.execute("SELECT 1 FROM offers WHERE control=?", (mid,)).fetchone()
    ):
        return
    if msg:
        if msg.chat_id != channel or msg.id != mid or not msg.photo or msg.raw_text != OLD_CAPTION:
            raise ValueError("Unknown legacy message")
        if not await pub.bot.delete_message(chat_id=channel, message_id=mid):
            return
    with s.db:
        s.put("reaction_legend", {})


async def sync(pub):
    """One low-priority repair. Never send or forward a message."""
    s = pub.s
    if not pub.reader or not pub.reader.ready or not s.get("reaction_palette"):
        return False
    reader = pub.reader.reader
    if not enabled(pub, reader):
        return False
    if recover_keyboard(s):
        return True
    old = s.get("reaction_legend", {})
    if old.get("route") != s.route:
        old = {}
    if old and not old.get("migrated"):
        # Drop old URL keyboards, including open album drafts, without changing decisions.
        with s.db:
            for oid, _, state in active(s):
                if state == "pending":
                    s.db.execute(
                        """UPDATE offers SET payload=json_remove(
                        json_set(payload,'$.refresh_icons',json('true')),'$.ui_ack','$.rx_page')
                        WHERE id=? AND json_extract(payload,'$.palette')=1""",
                        (oid,),
                    )
            s.put("reaction_legend", {**old, "migrated": True})
        return True

    items = samples(s)
    version = publishing.fingerprint(items)
    cards = active(s)
    done = s.get(KEY, {})
    live = {oid for oid, _, _ in cards}
    if done.keys() - live:
        done = {oid: ack for oid, ack in done.items() if oid in live}
        with s.db:
            s.put(KEY, done)
    retries = getattr(s, "sample_retry", {})
    s.sample_retry = {k: v for k, v in retries.items() if k is None or k in live}
    todo = [c for c in cards if (items or c[0] in done) and done.get(c[0]) != [c[1], version]]
    card = next(
        (
            c
            for c in todo
            if s.sample_retry.get(c[0], (0,))[0] <= time.monotonic()
            and not pub.card_lock(c[1]).locked()
        ),
        None,
    )
    if not card and (
        todo
        or not old.get("message")
        or s.sample_retry.get(None, (0,))[0] > time.monotonic()
        or any(
            oid in live
            for (oid,) in s.db.execute("""SELECT id FROM offers
                        WHERE state='pending' AND json_extract(payload,'$.refresh_icons')=1
                          AND json_extract(payload,'$.palette')=1""")
        )
    ):
        return False
    if not await pub.pace.acquire(Outbound.REPAIR):
        return False
    oid = card[0] if card else None
    try:
        async with asyncio.timeout(15):
            if card:
                await update(pub, reader, card, items)
            else:
                await retire(pub, reader, old)
        s.sample_retry.pop(oid, None)
    except (TelegramAPIError, RPCError, OSError, ValueError, TypeError, AttributeError) as exc:
        recover_keyboard(s)
        if isinstance(exc, FloodWaitError):
            reader.note_flood(exc)
        elif isinstance(exc, TelegramRetryAfter):
            pub.record_error(exc)
        s.sample_retry[oid] = (time.monotonic() + 120, type(exc).__name__)
    return True
