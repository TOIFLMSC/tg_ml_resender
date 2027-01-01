"""Persistent publication queue. Caller owns each write transaction."""

import hashlib
import json
import math
import secrets
import time
from datetime import datetime

from . import reaction_feedback
from .store import MOSCOW, Conflict, dump, series_rows, upload_limit

START_RATE = 15
MAX_RATE = 20
MAX_CHANGE = 3
MAX_BATCH = 50
INBOX_WAIT = 15 * 60
QUEUED_ORDER = "coalesce(json_extract(o.payload,'$.origin')='inbox',0) DESC,p.stamp,p.id,o.rowid"

DEFAULT = {
    "refill": False,
    "stock": 10,
    "scheduled": False,
    "daily": 10,
    "adaptive": False,
    "reactions": False,
    "views": 5,
    "delay": 20,
    "pause": False,
}


def validate(cfg):
    if (
        not isinstance(cfg, dict)
        or cfg.keys() != DEFAULT.keys()
        or any(type(cfg[k]) is not type(v) for k, v in DEFAULT.items())
    ):
        raise Conflict("Проверьте параметры выдачи")
    if not (
        1 <= cfg["stock"] <= 50
        and 1 <= cfg["daily"] <= 100
        and 1 <= cfg["views"] <= 1000000
        and 0 <= cfg["delay"] < 1440
    ):
        raise Conflict("Проверьте лимиты и параметры реакций")


def current_fields(cfg):
    # Previous releases stored a manual window and interval, including in open tabs.
    if isinstance(cfg, dict):
        return {k: v for k, v in cfg.items() if k not in ("start", "end", "interval")}
    return cfg


def midnight(t):
    return int(
        datetime.fromtimestamp(t, MOSCOW)
        .replace(hour=0, minute=0, second=0, microsecond=0)
        .timestamp()
    )


def slots(c, t):
    n = c["daily"]
    day = midnight(t)
    return [day + round(i * 86400 / n) for i in range(n)]


def config(s):
    return {**DEFAULT, **current_fields(s.get("publication", {}))}


def fingerprint(value):
    return hashlib.sha256(dump(value).encode()).hexdigest()


def signature(items):
    return fingerprint([i["key"] for i in items])


def queued_filter(s):
    """The budget check and the claim must see the same next album."""
    if s.flow.mode == "running":
        return "o.state='queued'"
    return "o.state='queued' AND json_extract(o.payload,'$.origin') IS NOT 'inbox'"


def _inbox_ready(s, post, items):
    """Return whether the whole album is available and whether the PC has its features."""
    parts = s.db.execute(
        "SELECT * FROM parts WHERE post=? ORDER BY slot", (post["id"],)
    ).fetchall()
    if parts and len(parts) != len(items):
        return False, False
    extracted = True
    for index, item in enumerate(items):
        if (item["kind"] not in ("photo", "video", "animation")
                or not 0 < item["bytes"] <= upload_limit(item)):
            return False, False
        path = s.media / item["key"]
        if path.parent != s.media:
            return False, False
        if parts:
            part = parts[index]
            if (part["id"] != item.get("transfer") or part["slot"] != item["pos"]
                    or part["key"] != item["key"] or part["size"] != item["bytes"]
                    or part["source"] != post["source"] or not s.flow.current(part)):
                return False, False
            if part["stage"] in ("extracted", "completed"):
                # The reader can restore an extracted original after normal cleanup.
                if not path.exists() and item.get("origin") and item.get("fingerprint"):
                    continue
            elif part["stage"] in ("downloaded", "verified") and part["hold"]:
                # The hold survives a Resend receipt until the PC extracts features.
                extracted = False
            else:
                return False, False
        elif item.get("transfer"):
            return False, False
        try:
            if not path.is_file() or path.stat().st_size != item["bytes"]:
                return False, False
        except OSError:
            return False, False
    return True, extracted


def inbox_rows(s):
    source = s.inbox_source
    if (not source or source not in s.get("sources", {}) or s.flow.mode != "running"
            or s.get("mode", "closed") == "closed" or config(s)["pause"]):
        return
    pending = s.db.execute(
        """SELECT id,source,items,revision,review FROM posts p
           WHERE source=? AND history=0 AND invalid=0 AND round IS NULL
           AND json_extract(review,'$.inbox')=1
           AND NOT EXISTS (SELECT 1 FROM offers WHERE post=p.id)
           ORDER BY stamp,id""", (source,)
    ).fetchall()
    if not pending:
        return
    reserved = s.reserved_keys()
    for post in pending:
        items = json.loads(post["items"])
        review = json.loads(post["review"])
        if not items or review.get("votes") != [1] * len(items):
            continue
        ready, extracted = _inbox_ready(s, post, items)
        if not ready:
            continue
        # Never let a partial match silently turn an album into a shorter proposal.
        seen = reserved.copy()
        if len(s.photos.unique(items, seen)) != len(items):
            continue
        reserved = seen
        yield {
            "post": post["id"], "items": items, "revision": post["revision"],
            "inbox_ref": fingerprint([post["id"], source, post["revision"], items]),
            "extracted": extracted,
        }


def archive(s):
    reserved = s.reserved_keys()
    sources = s.get("sources", {})
    inbox = s.inbox_source
    panel = {}
    for r in s.db.execute(
        """SELECT id,round,review,items,revision,source,stamp FROM posts
        WHERE invalid=0 AND history=0 AND review IS NOT NULL AND round<?
        ORDER BY stamp ASC,id""",
        (s.get("round", 1),),
    ):
        if r["source"] not in sources or r["source"] == inbox:
            continue
        review = json.loads(r["review"])
        if review.get("pending") or 1 not in review["votes"]:
            continue
        items = json.loads(r["items"])
        selected = [
            it
            for it, v in zip(items, review["votes"], strict=True)
            if v == 1 and it["key"] not in reserved
        ]
        selected = s.photos.unique(selected, reserved)
        if not selected:
            continue
        groups = review["groups"]
        number = r["round"]
        if "?" in groups:
            if number not in panel:
                panel[number] = s.get(f"panel:{number}", [])
            preds = dict(
                s.db.execute(
                    "SELECT version,series FROM predictions WHERE post=? AND blind=1", (r["id"],)
                )
            )
            groups = next((json.loads(preds[v]) for v in panel[number] if v in preds), groups)
        post = {**r, "items": items, "review": review}
        for row in series_rows(post, selected, groups):
            yield {**row, "round": number, "stamp": r["stamp"]}


def choices(s, items):
    return s.get("choice:" + signature(items), {"rev": 0, "icons": [], "origin": "empty"})


def batch(s, limit, auto=False, *, count_all=True):
    if type(limit) is not int or not 1 <= limit <= MAX_BATCH:
        raise Conflict(f"Размер партии от 1 до {MAX_BATCH}")
    source = s.preview(s.get("model"), s.get("threshold", 70), auto=True) if auto else archive(s)
    waiting = set()
    for candidate in inbox_rows(s):
        for item in candidate["items"]:
            s.photos.reserve(waiting, item["key"])
    rows = []
    count = 0
    for row in source:
        if waiting and any(item["key"] in waiting for item in row["items"]):
            continue
        count += 1
        if len(rows) < limit:
            rows.append({**row, "choice": choices(s, row["items"]), "ref": signature(row["items"])})
            if not count_all and len(rows) == limit:
                break
    tag = fingerprint([s.get("epoch", 0), s.get("mode"), s.get("footer_only"), auto, rows])
    return {"rows": rows, "count": count, "tag": tag}


def release(s, limit, tag, auto=False):
    with s.db:
        mode = s.get("mode", "closed")
        if mode == "closed" or (auto and mode != "auto") or config(s)["pause"]:
            raise Conflict("Выдача закрыта")
        b = batch(s, limit, auto)
        if tag != b["tag"]:
            raise Conflict("Состав изменился. Обновите отбор.")
        return _enqueue(s, b, auto)


def _enqueue(s, b, auto):
    """Insert only selections built locally inside the same transaction."""
    for row in b["rows"]:
        # Auto batches can include reviewed archive rows from a completed audit round.
        model_proposal = auto and "round" not in row
        payload = {
            "route": s.route,
            "epoch": s.get("epoch", 0),
            "version": s.get("model") if model_proposal else "archive",
            "scope": row.get("scope"),
            "series": row.get("series"),
            "footer_only": s.get("footer_only", True),
            "origin": "auto" if model_proposal else "archive",
            "choice": row["choice"],
        }
        if "inbox_ref" in row:
            payload.update(origin="inbox", footer_only=True, version="inbox",
                           inbox_fallback=row["choice"]["origin"] == "fallback")
        s.db.execute(
            """INSERT INTO offers(id,post,items,state,payload,updated)
            VALUES(?,?,?,'queued',?,?)""",
            (
                secrets.token_hex(10),
                row["post"],
                dump(row["items"]),
                dump(payload),
                int(time.time()),
            ),
        )
        s.event(row["post"], "offer", row)
    return len(b["rows"])


def limits(s):
    """Effective limits are frozen until the next Moscow day."""
    c = config(s)
    if c["adaptive"] and c["scheduled"]:
        pace = s.get("pace") or {}
        c["daily"] = pace.get("daily", START_RATE)
        c["stock"] = max(START_RATE, c["daily"])
    return c


def supply(s, start, day):
    """Count distinct eligible publications (including split series), not attachments."""
    if s.get("mode") == "auto":
        available = s.preview(s.get("model"), s.get("threshold", 70), auto=True)
        dates = (s.post(row["post"])["stamp"] for row in available)
    else:
        dates = (row["stamp"] for row in archive(s))
    backlog = incoming = 0
    for stamp in dates:
        backlog += 1
        incoming += start <= stamp < day

    sources = s.get("sources", {})
    # Moving a post to Resend or publishing it must not erase its arrival.
    for stamp, state, source in s.db.execute(
        """SELECT p.stamp,o.state,p.source FROM offers o JOIN posts p ON p.id=o.post
           WHERE p.invalid=0 AND p.history=0 AND
           (o.state IN ('queued','sending','pending','approved')
            OR (o.state IN ('publishing','sent') AND p.stamp>=? AND p.stamp<?))""",
        (start, day),
    ):
        if source in sources:
            backlog += state not in ("publishing", "sent")
            incoming += start <= stamp < day
    return backlog, incoming


def refresh_pace(s, now=None):
    c = config(s)
    if not (c["scheduled"] and c["adaptive"]) or c["pause"] or s.get("mode") == "closed":
        return
    day = midnight(time.time() if now is None else now)
    prev = s.get("pace")
    if prev and prev["day"] >= day:
        return
    # Use only complete days after activation. Prior inventory is backlog, not inflow.
    start = max(s.get("pace_start", day + 86400), day - 14 * 86400)
    days = max(0, (day - start) // 86400)
    backlog, incoming = supply(s, start, day)
    # Replace one day of the initial estimate with observations each midnight.
    mean = (incoming + (14 - days) * START_RATE) / 14
    target = round(mean + (backlog - 2 * mean) / 14)
    rate = START_RATE
    if prev:
        last = prev["daily"]
        rate = max(last - MAX_CHANGE, min(last + MAX_CHANGE, max(5, min(MAX_RATE, target))))
    with s.db:
        s.put("pace", {
            "day": day, "daily": rate, "backlog": backlog, "days": days,
            "inflow": round(incoming / days, 2) if days else None,
            "estimate": round(mean, 2), "reserve": round(2 * mean),
        })


def _refill_inbox(s):
    from . import reactions

    now = int(time.time())
    stamps = {}
    with s.db:
        for row in inbox_rows(s):
            key = "inbox_ready:" + row["post"]
            ready = s.get(key)
            if not ready or ready["ref"] != row["inbox_ref"]:
                ready = {"ref": row["inbox_ref"], "since": now}
                s.put(key, ready)
            choice = reactions.inbox_choice(s, row, stamps)
            if choice is None:
                if now - ready["since"] < INBOX_WAIT:
                    continue
                choice = {"origin": "fallback", "icons": []}
            _enqueue(s, {"rows": [{**row, "choice": choice}]}, False)
            s.db.execute("DELETE FROM settings WHERE key=?", (key,))


def refill(s):
    refresh_pace(s)
    c = limits(s)
    if c["pause"] or s.get("mode", "closed") == "closed":
        return
    if s.inbox_source:
        _refill_inbox(s)
    if not c["refill"]:
        return
    free = (
        c["stock"]
        - s.db.execute(
            """SELECT count(*) FROM offers WHERE state IN ('sending','pending','queued','uncertain')
               AND json_extract(payload,'$.origin') IS NOT 'inbox'"""
        ).fetchone()[0]
    )
    if free > 0:
        auto = s.get("mode") == "auto"
        # No external preview/tag round trip. Stop when the available slots are full.
        with s.db:
            _enqueue(s, batch(s, free, auto, count_all=False), auto)


def usage(s, t):
    return s.db.execute(
        """SELECT count(CASE WHEN ts>=? THEN 1 END),coalesce(max(ts),0),
            coalesce(max(CASE WHEN immediate THEN ts END),0)
        FROM (SELECT json_extract(payload,'$.immediate') AS immediate,
              CASE WHEN state='sent' THEN updated ELSE json_extract(payload,'$.reserved') END ts
        FROM offers WHERE state IN ('sent','uncertain','publishing'))""",
        (midnight(t),),
    ).fetchone()


def due(s, t=None):
    t = int(time.time()) if t is None else t
    c = limits(s)
    count, last, manual = usage(s, t)
    spacing = math.ceil(86400 / c["daily"])
    result = {}
    rows = s.db.execute("""SELECT o.id,o.updated,o.payload FROM offers o JOIN posts p ON p.id=o.post
        WHERE o.state='approved' AND o.vote=1
        AND json_type(o.payload,'$.queue_edit') IS NULL
        ORDER BY coalesce(json_extract(o.payload,'$.immediate'),0) DESC, p.stamp,p.id,o.rowid""").fetchall()
    day = midnight(t)
    times = slots(c, day)
    for oid, approved, raw in rows:
        payload = json.loads(raw)
        if c["pause"] or s.get("mode", "closed") == "closed":
            continue
        if payload.get("immediate") or not c["scheduled"]:
            if count < c["daily"] and not payload.get("hold_schedule"):
                result[oid] = t
                count += 1
                last = manual = t
            continue
        # Anchor every slot to Moscow midnight. A delayed delivery must not drift
        # through the day. A manual release skips slots closer than one period.
        earliest = max(approved, s.get("calendar_start", 0), t - 60, last + 1, manual + spacing)
        while True:
            if count >= c["daily"] or not times:
                day += 86400
                times = slots(c, day)
                count = 0
                continue
            slot = times.pop(0)
            if slot < earliest:
                continue
            result[oid] = slot
            count += 1
            last = slot
            break
    return result


def schedule(s, c):
    c = current_fields(c)
    old = config(s)
    if isinstance(c, dict):
        c = {"adaptive": old["adaptive"], **c}
    validate(c)
    if old != c:
        if (c["adaptive"] and c["scheduled"]) != (old["adaptive"] and old["scheduled"]):
            now = int(time.time())
            s.put("pace", None)
            s.put("pace_start", midnight(now + 86399))
        if old["scheduled"] != c["scheduled"]:
            s.db.execute(
                """UPDATE offers SET payload=json_set(payload,'$.hold_schedule',?)
              WHERE state='approved' AND NOT coalesce(json_extract(payload,'$.immediate'),0)""",
                (int(not c["scheduled"]),),
            )
        s.put("publication", c)
        s.put("calendar_start", int(time.time()))


def claim(s):
    if s.get("mode", "closed") == "closed" or config(s)["pause"]:
        return None
    now = int(time.time())
    refresh_pace(s, now)
    plan = due(s, now)
    selected = next((k for k, v in plan.items() if v <= now), None)
    with s.db:
        row = s.db.execute(
            f"""UPDATE offers SET
          state=CASE state WHEN 'approved' THEN 'publishing' ELSE 'sending' END,
          payload=CASE state WHEN 'approved' THEN json_set(payload,'$.reserved',?) ELSE payload END
          WHERE id=(SELECT o.id FROM offers o JOIN posts p ON p.id=o.post
          WHERE (({queued_filter(s)}) OR (state='approved' AND o.id=? AND vote=1
                 AND json_type(o.payload,'$.queue_edit') IS NULL))
          AND invalid=0 AND history=0 ORDER BY state='approved' DESC,{QUEUED_ORDER} LIMIT 1)
          RETURNING *""",
            (now, selected),
        ).fetchone()
        return dict(row) if row else None


def status(s, coverage=False):
    from . import dedup, palette, target_history
    t = int(time.time())
    plan = due(s, t)
    counts = dict(s.db.execute("SELECT state,count(*) FROM offers GROUP BY state"))
    return {
        "config": config(s),
        "limits": limits(s),
        "pace": s.get("pace") if config(s)["adaptive"] else None,
        "counts": counts,
        "buttons": {"last_poll": getattr(s, "last_bot_poll", None),
                    "retry_seconds": max(0, math.ceil(s.get("telegram_retry_until", 0) - time.time())),
                    "error": getattr(s, "last_button_error", None)},
        "target_history": target_history.status(s),
        "video_index": {"indexed": len(s.photos.video.known),
                        "pairs": sum(len(s.photos.links.get(k, ())) for k in s.photos.video.known) // 2},
        "photo_index": {"indexed": len(s.photos.known),
                        "pairs": sum(len(s.photos.links.get(k, ())) for k in s.photos.known) // 2,
                        "missing": sum(len(todo) for _, todo in dedup.missing(s)) if coverage else None,
                        "live_missing": sum(len(todo) for _, todo in dedup.missing(s, True)),
                        "marked": sum(bool(v.get("duplicate")) for v in s.get("queue_cards", {}).values())},
        "today": usage(s, t)[0],
        "plan": plan,
        "model": s.get("reaction_model", "Hybrid"),
        "inventory": s.get("reaction_inventory", {}),
        "report": s.get("reaction_report", {}),
        "feedback": reaction_feedback.status(s),
        **palette.snapshot(s),
    }


def edit_choice(s, data):
    from . import reactions

    with s.db:
        row = next((r for r in archive(s) if signature(r["items"]) == data["ref"]), None)
        if not row:
            raise Conflict("Состав уже отправлен или изменился")
        items = row["items"]
        value = reactions.save(s, items, data["rev"], data["icons"])
        label(s, row["post"], items, value)
        return value


def label(s, post, items, choice):
    reaction_feedback.record(s, post, items, choice)


def cancel(s, oid, control=None):
    changed = s.db.execute(
        """UPDATE offers SET state='cancelled',updated=?,payload=json_set(payload,'$.clear_buttons',1) WHERE id=?
        AND state='approved' AND json_type(payload,'$.queue_edit') IS NULL
        AND (? IS NULL OR control=?)""",
        (int(time.time()), oid, control, control),
    )
    if not changed.rowcount:
        if s.db.execute(
            """SELECT 1 FROM offers WHERE id=? AND state='approved'
               AND (? IS NULL OR control=?) AND json_type(payload,'$.queue_edit') IS NOT NULL""",
            (oid, control, control),
        ).fetchone():
            raise Conflict("Сначала сохраните или отмените изменения в карточке Resend.")
        raise Conflict("Отмена недоступна. Обновите очередь.")


def restore(s, oid):
    row = s.db.execute("SELECT * FROM offers WHERE id=? AND state='cancelled'", (oid,)).fetchone()
    if not row or json.loads(row["payload"]).get("origin") != "archive":
        raise Conflict("Возврат недоступен")
    s.post(row["post"])
    reaction_feedback.recover(s, returning=oid)
    s.event(row["post"], "return", {"offer": oid})
    s.db.execute("DELETE FROM offers WHERE id=?", (oid,))


def reaction_caption(v, icons):
    if not v.startswith("custom:"):
        return v
    entry = getattr(icons, "metadata", {}).get(v, {})
    if entry.get("number"):
        return f"{entry.get('alt', '')} №{entry['number']}".strip()
    return f"№ {icons.index(v)+1}" if v in icons else "Недоступна"


def queue_cards(s, oid=None):
    """Only live scheduled approvals have a Telegram status keyboard."""
    if s.get("mode", "closed") == "closed":
        return {}
    c = config(s)
    epoch = s.get("epoch", 0)
    sources = s.get("sources", {})
    from .reactions import catalog_ids
    icons = catalog_ids(s)
    cards = {}
    rows = s.db.execute(
        """SELECT o.id,o.control,o.payload,p.source,o.state,o.error,o.items,json_array_length(p.items)
           FROM offers o JOIN posts p ON p.id=o.post
           WHERE ((o.state='approved' AND o.vote=1) OR o.state='duplicate'
                  OR (o.state='pending' AND o.error='overlap')) AND o.control IS NOT NULL
           AND p.invalid=0 AND p.history=0 AND (? IS NULL OR o.id=?)""", (oid, oid)
    )
    for key, control, raw, source, state, error, items, total in rows:
        payload = json.loads(raw)
        if state in ("duplicate", "pending"):
            if (payload.get("route") == s.route and payload.get("epoch") == epoch
                    and (state == "duplicate" or "draft" not in payload)):
                cards[key] = {"control": control, "duplicate": error,
                              "rev": payload.get("edit_rev", 0)}
            continue
        if (
            payload.get("route") != s.route
            or payload.get("epoch") != epoch
            or source not in sources
            or payload.get("immediate")
            or not (c["scheduled"] or payload.get("hold_schedule"))
        ):
            continue
        chosen = payload.get("choice", {}).get("icons", [])
        album = (len(payload["scope"]) if payload.get("scope") else total) > 1
        cards[key] = {
            "control": control,
            "editable": "reserved" not in payload,
            "rev": payload.get("edit_rev", 0),
            "editing": "queue_edit" in payload,
            "album": album,
            "selected": [i["pos"] for i in json.loads(items)] if album else [],
            "icons": [reaction_caption(v, icons) for v in chosen],
            "enabled": c["reactions"],
        }
    return cards


def control_status(payload):
    from .card_actions import stamp
    return {"revision": payload.get("edit_rev", 0), "draft": "draft" in payload,
            "palette": bool(payload.get("palette")),
            "synced": not payload.get("needs_caption") and (
                ("edit_rev" not in payload and "palette" not in payload)
                or payload.get("ui_ack") == stamp(payload))}


def queue(s):
    cards = queue_cards(s)
    known = s.get("queue_cards", {})
    return [
        {
            "id": r["id"],
            "state": r["state"],
            "updated": r["updated"],
            "post": r["post"],
            "stamp": r["source_stamp"],
            "series": json.loads(r["payload"]).get("series"),
            "items": json.loads(r["items"]),
            "controls": control_status(json.loads(r["payload"])) if r["state"] == "pending" else None,
            "card_synced": r["id"] in cards and known.get(r["id"]) == cards[r["id"]],
            "reaction": s.get("react:" + r["id"], {}).get("state"),
            "origin": json.loads(r["payload"]).get("origin"),
            "inbox_fallback": json.loads(r["payload"]).get("inbox_fallback", False),
            "choice": json.loads(r["payload"]).get("choice"),
        }
        for r in s.db.execute("""SELECT o.*,p.stamp AS source_stamp FROM offers o JOIN posts p ON p.id=o.post WHERE state IN
           ('queued','sending','pending','approved','publishing','sent','cancelled','uncertain')
           ORDER BY updated DESC LIMIT 500""")
    ]
