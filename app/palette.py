"""Channel permissions are authoritative. History and current delivery are separate."""

import asyncio
import base64
import json
import subprocess
import time

from telethon import functions, types
from telethon.errors import FloodWaitError, RPCError

from . import emoji_art, publishing, reaction_feedback, reactions
from .store import Conflict, dump


def check_pause(s):
    if s.get("reader_retry_at", 0) > time.time():
        raise Conflict("Пауза Telegram")


async def artwork(s, client, ids, standard=None):
    previous = {i["id"]: i for i in s.get("reaction_icons", [])}
    directory = s.root / "reaction-art"
    result = {}
    for value in ids:
        old = previous.get(value, {})
        if (
            old.get("image")
            and not old.get("fallback")
            and (
                not value.startswith("custom:")
                or (
                    (directory / (value[7:] + ".source")).is_file()
                    and (not old.get("animated") or (directory / (value[7:] + ".webp")).is_file())
                )
            )
        ):
            result[value] = old
    missing = [v for v in ids if v not in result]
    custom = [int(v[7:]) for v in missing if v.startswith("custom:")]
    docs = {}
    if standard is None and len(custom) < len(missing):
        check_pause(s)
        standard = (await client(functions.messages.GetAvailableReactionsRequest(hash=0))).reactions
    for r in standard or []:
        if not r.inactive:
            docs[r.reaction] = r.static_icon
    for i in range(0, len(custom), 100):
        check_pause(s)
        values = await client(
            functions.messages.GetCustomEmojiDocumentsRequest(custom[i : i + 100])
        )
        docs.update({"custom:" + str(d.id): d for d in values})
    for value in missing:
        is_custom = value.startswith("custom:")
        doc = docs.get(value)
        alt = next(
            (
                a.alt
                for a in getattr(doc, "attributes", ())
                if isinstance(a, types.DocumentAttributeCustomEmoji)
            ),
            "",
        )
        item = {"id": value, "alt": alt if is_custom else value}
        result[value] = item
        if not getattr(doc, "mime_type", None):
            item["fallback"] = True
            continue
        for thumb in (None, -1):
            check_pause(s)
            try:
                if thumb is None and getattr(doc, "size", 0) > 512000:
                    continue
                raw = await client.download_media(doc, file=bytes, thumb=thumb)
                if not raw or len(raw) > 512000:
                    continue
                if is_custom and thumb is None:
                    png, animated = await asyncio.to_thread(
                        emoji_art.render, directory, doc.id, raw, doc.mime_type
                    )
                    item["animated"] = animated
                else:
                    png, _ = await asyncio.to_thread(emoji_art.convert, raw, "static")
                item["image"] = base64.b64encode(png).decode("ascii")
                break
            except FloodWaitError:
                raise
            except (RPCError, OSError, ValueError, subprocess.SubprocessError):
                continue
        if not item.get("image") or thumb is not None:
            item["fallback"] = True
    return [result[v] for v in ids]


async def read(s, client, target, cap=None):
    check_pause(s)
    chat = (await client(functions.channels.GetFullChannelRequest(target))).full_chat
    permissions = chat.available_reactions
    standard = None
    if isinstance(permissions, types.ChatReactionsSome):
        values = [reactions.code(r) for r in permissions.reactions]
    elif isinstance(permissions, types.ChatReactionsAll):
        check_pause(s)
        standard = (await client(functions.messages.GetAvailableReactionsRequest(hash=0))).reactions
        values = [r.reaction for r in standard if not r.inactive]
        if permissions.allow_custom:
            known = [
                *reactions.catalog_ids(s),
                *s.get("reaction_inventory", {}).get("vocabulary", []),
            ]
            values.extend(v for v in known if v.startswith("custom:"))
    elif isinstance(permissions, types.ChatReactionsNone):
        return []
    else:
        raise Conflict("Нет сведений о доступных реакциях")
    ids = list(dict.fromkeys(v for v in values if v))
    if cap is not None:
        # Withdraw forbidden choices immediately even while new files are downloading.
        old = {i["id"]: i for i in s.get("reaction_icons", [])}
        if list(old) != ids or cap != s.get("reaction_cap"):
            install(s, [old.get(v, {"id": v, "fallback": True}) for v in ids], cap)
    return await artwork(s, client, ids, standard)


def revision(icons, cap):
    return publishing.fingerprint([cap, icons])


def install(s, icons, cap):
    if type(cap) is not int or not 1 <= cap <= reactions.MAX_REACTIONS:
        raise Conflict("Неизвестный лимит реакций")
    old = s.get("reaction_icons", [])
    old_cap = s.get("reaction_cap", 1)
    ids = {i["id"] for i in icons}
    numbers = s.get("custom_numbers", {})
    for item in icons:
        value = item["id"]
        if value.startswith("custom:"):
            item["number"] = numbers.setdefault(value, len(numbers) + 1)
    state = {"stamp": int(time.time()), "version": revision(icons, cap)}
    with s.db:
        s.put("reaction_palette", state)
        s.put("custom_numbers", numbers)
        if old == icons and old_cap == cap and s.get("reaction_cap") is not None:
            return
        s.put("reaction_icons", icons)
        s.put("reaction_cap", cap)

        def obsolete(choice):
            picked = choice.get("icons", [])
            return len(picked) > cap or not ids.issuperset(picked)

        def clear(choice):
            return {
                **reaction_feedback.manual(choice, []),
                "origin": "unavailable",
                "rev": choice.get("rev", 0) + 1,
                "previous": choice["icons"],
            }

        for key, raw in s.db.execute(
            "SELECT key,value FROM settings WHERE key LIKE 'choice:%'"
        ).fetchall():
            choice = json.loads(raw)
            if obsolete(choice):
                s.put(key, clear(choice))
        for key, raw in s.db.execute("""SELECT key,value FROM settings WHERE key LIKE 'react:%'
            AND json_extract(value,'$.state')='waiting'""").fetchall():
            job = json.loads(raw)
            if job["route"] == s.route and obsolete(job):
                s.put(key, {**job, "state": "changed"})
        for oid, status, raw in s.db.execute("""SELECT id,state,payload FROM offers
            WHERE state NOT IN ('sent','rejected')""").fetchall():
            info = json.loads(raw)
            if info.get("route") != s.route:
                continue
            choice = info.get("choice", {})
            removed = obsolete(choice)
            saved = obsolete(info.get("before_edit", {}))
            if saved:
                info["before_edit"] = clear(info["before_edit"])
            if removed:
                info["choice"] = clear(choice)
            visible = status in ("pending", "sending") and (
                removed
                or info.get("palette")
                or bool(icons) != bool(old)
                or any(v.startswith("custom:") for v in choice.get("icons", []))
            )
            if visible:
                invalidate(info)
            edit = info.get("queue_edit")
            if edit:
                if obsolete(edit["choice"]):
                    edit["choice"] = clear(edit["choice"])
                for key, cached in edit.get("choices", {}).items():
                    if obsolete(cached):
                        edit["choices"][key] = clear(cached)
                invalidate(edit)
                info["edit_rev"] = edit["edit_rev"]
            if removed or visible or saved or edit:
                s.db.execute("UPDATE offers SET payload=? WHERE id=?", (dump(info), oid))


def invalidate(info):
    from .card_actions import reset_choices

    info["edit_rev"] = info.get("edit_rev", 0) + 1
    reset_choices(info)
    info.pop("ui_ack", None)
    info.pop("rx_page", None)
    info["refresh_icons"] = True


def request(s):
    now = time.time()
    if (
        not getattr(s, "palette_busy", False)
        and now >= getattr(s, "palette_retry", 0)
        and now - s.get("reaction_palette", {}).get("stamp", 0) >= 30
    ):
        s.palette_due = 0


async def sync(s, connection, cfg):
    if (
        not connection.ready
        or not cfg.get("delivery_enabled")
        or max(
            getattr(s, "palette_due", 0),
            getattr(s, "palette_retry", 0),
            s.get("reader_retry_at", 0),
        )
        > time.time()
    ):
        return
    if getattr(s, "palette_busy", False):
        return
    s.palette_busy = True
    reader = connection.reader
    try:
        async with asyncio.timeout(100):
            me = await reader.client.get_me()
            if me.id != cfg["owner"] or reader.cfg["owner"] != me.id:
                raise Conflict("Смена аккаунта")
            check_pause(s)
            cap = await reactions.max_choices(reader.client, me)
            icons = await read(s, reader.client, cfg["target"], cap)
            if not connection.ready or connection.reader is not reader:
                return
            install(s, icons, cap)
            s.palette_due = time.time() + 3600
            s.palette_error = None
    except (RPCError, OSError, ValueError, TypeError, AttributeError, KeyError, IndexError) as exc:
        s.palette_error = type(exc).__name__
        s.palette_retry = time.time() + max(120, getattr(exc, "seconds", 0) + 1)
        s.palette_due = s.palette_retry
        if isinstance(exc, FloodWaitError):
            with s.db:
                s.put("reader_retry_at", max(s.get("reader_retry_at", 0), s.palette_retry))
    finally:
        s.palette_busy = False


async def run(s, connection, cfg):
    while True:
        if s.get("reaction_inventory", {}).get("state") != "running":
            await sync(s, connection, cfg)
        await asyncio.sleep(2)


def snapshot(s):
    icons = s.get("reaction_icons", [])
    custom = {i["id"] for i in icons if i["id"].startswith("custom:")}
    rows = reactions.samples(s) if custom else []
    from . import legend
    info = s.get("reaction_palette", {})
    active = {i["id"] for i in icons}
    examples = {v for r in rows if active.issuperset(r["icons"]) for v in r["icons"]}
    compared = [
        r
        for r in rows
        if reaction_feedback.reliable(r)
        and custom.intersection(r["icons"] + r["prediction"])
    ]
    hits = sum(set(r["icons"]) & custom == set(r["prediction"]) & custom for r in compared)
    return {
        "icons": icons,
        "maximum": s.get("reaction_cap", 1),
        "palette": {
            **info,
            "buttons": "inline" if custom else "standard",
            "resend": legend.status(s),
            "fallback": sum(bool(i.get("fallback")) for i in icons),
            "animated": sum(bool(i.get("animated")) for i in icons),
            "pending": getattr(s, "palette_busy", False) or getattr(s, "palette_due", None) == 0,
            "error": getattr(s, "palette_error", None),
            "manual": sorted(custom - examples),
            "custom": len(custom),
            "hits": hits,
            "compared": len(compared),
        },
    }
