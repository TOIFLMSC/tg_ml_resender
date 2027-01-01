"""Telegram reactions: immutable history, editable recommendations, deferred delivery."""

import asyncio
import io
import json
import time

from PIL import Image, ImageStat
from telethon import functions, types, utils
from telethon.errors import FloodWaitError, RPCError

from . import publishing as pub
from . import reaction_feedback
from .store import Conflict

MAX_REACTIONS = 3
VIEW_INTERVAL = 20 * 60
REACTION_TTL = 24 * 60 * 60


def token(value):
    return "rx" + pub.fingerprint(value)[:16]


def code(r):
    if isinstance(r, types.ReactionEmoji):
        return r.emoticon
    if isinstance(r, types.ReactionCustomEmoji):
        return "custom:" + str(r.document_id)


def own(m):
    entries = getattr(getattr(m, "reactions", None), "results", []) or []
    return [
        code(r.reaction)
        for r in sorted(
            (r for r in entries if r.chosen_order is not None and code(r.reaction)),
            key=lambda r: r.chosen_order,
        )
    ]


def color(m):
    medium = getattr(m, "document", None) or m.photo
    thumbs = getattr(medium, "sizes", None) or getattr(medium, "thumbs", None) or []
    for thumb in thumbs:
        if isinstance(thumb, types.PhotoStrippedSize):
            try:
                with Image.open(io.BytesIO(utils.stripped_photo_to_jpg(thumb.bytes))) as img:
                    stat = ImageStat.Stat(img.convert("RGB"))
                    return [round(v / 255, 4) for v in stat.mean + stat.stddev]
            except (OSError, ValueError):
                return []


def channel(s, cfg):
    # Before the publisher is configured only the explicitly selected history channel qualifies.
    for ch in s.get("catalog", {}).get("channels", []):
        if (
            ch["user"].lower() == "edginghub"
            and ch["id"] in s.get("training", {})
            and cfg.get("target") in (None, int(ch["id"]))
        ):
            return int(ch["id"])
    raise Conflict("Для истории выберите Edging Hub в обучении")


def start(s, cfg):
    target = channel(s, cfg)
    if s.get("reaction_inventory", {}).get("state") == "running":
        raise Conflict("Сбор уже идёт")
    s.put("reaction_inventory", {"state": "running", "target": target, "stamp": int(time.time())})


async def catalogue(s, client, target):
    from .palette import read
    return await read(s, client, target)


async def max_choices(client, me):
    if not me.premium:
        return 1
    config = await client(functions.help.GetAppConfigRequest(hash=0))
    for entry in config.config.value:
        if entry.key == "reactions_user_max_premium":
            return max(1, min(MAX_REACTIONS, int(entry.value.value)))
    return 1


async def inventory(s, reader, cfg):
    status = s.get("reaction_inventory")
    client = reader.client
    target = channel(s, cfg)
    if status["target"] != target or (await client.get_me()).id != reader.cfg["owner"]:
        raise Conflict("Смена аккаунта или канала")
    rows = s.db.execute(
        """SELECT id,items,stamp FROM posts WHERE invalid=0 AND history=1
        AND source=? AND stamp>=? AND stamp<=? ORDER BY stamp""",
        (str(target), 1784149200, status["stamp"]),
    ).fetchall()
    generated = {
        json.loads(raw)["msg"]
        for (raw,) in s.db.execute("SELECT value FROM settings WHERE key LIKE 'react:%'")
        if json.loads(raw)["route"] == s.route
    }

    def active():
        current = s.get("reaction_inventory", {})
        return (
            current.get("state") == "running"
            and current.get("stamp") == status["stamp"]
            and current.get("target") == target
            and reader.cfg["owner"] == (cfg.get("owner") or s.get("telegram_owner"))
        )

    # Persist a snapshot cursor with the labels so Telegram throttling cannot rewind progress.
    snapshot = pub.fingerprint([(r["id"], r["stamp"]) for r in rows])
    chunk = s.get("reaction_partial", {})
    if chunk.get("snapshot") != snapshot or chunk.get("stamp") != status["stamp"]:
        chunk = {"snapshot": snapshot, "stamp": status["stamp"]}
    samples = chunk.setdefault("samples", [])
    colors = chunk.setdefault("colors", {})
    skipped = chunk.get("skipped", 0)
    offset = chunk.get("checked", 0)
    while offset < len(rows):
        if s.flow.mode != "running" or not active():
            return
        # Only message metadata. No original media transfer or worker slot.
        group, ids = [], []
        for row in rows[offset : offset + 30]:
            origin = json.loads(row["items"])[0]["origin"]
            if group and len(ids) + len(origin) > 90:
                break
            ids.extend(origin)
            group.append(row)
        messages = await client.get_messages(target, ids=ids)
        if not active():
            return
        by_id = {m.id: m for m in messages if m}
        for r in group:
            from .telegram import fingerprint

            items = json.loads(r["items"])
            part = [by_id.get(i) for i in items[0]["origin"]]
            if (
                not all(part)
                or generated.intersection(items[0]["origin"])
                or any(m.noforwards for m in part)
                or fingerprint(part) != items[0]["fingerprint"]
            ):
                skipped += 1
                continue
            for it in items:
                rgb = color(part[it["pos"] - 1])
                if rgb:
                    colors[it["key"]] = rgb
            sets = {tuple(own(m)) for m in part if own(m)}
            if len(sets) != 1 or len(next(iter(sets))) > MAX_REACTIONS:
                skipped += 1
                continue
            samples.append(
                {
                    "keys": [i["key"] for i in items],
                    "icons": list(next(iter(sets))),
                    "stamp": r["stamp"],
                    "post": r["id"],
                }
            )
        offset += len(group)
        chunk.update(checked=offset, skipped=skipped)
        status.update(
            total=len(rows),
            checked=offset,
            retry=0,
            matched=len(samples),
            skipped=skipped,
        )
        with s.db:
            s.put("reaction_partial", chunk)
            s.put("reaction_inventory", status)
        await asyncio.sleep(1.1)
    vocab = sorted({v for row in samples for v in row["icons"]})
    icons = await catalogue(s, client, target) if not s.get("reaction_palette") else None
    cap = await max_choices(client, await client.get_me())
    if not active():
        return
    status.update(
        state="done",
        matched=len(samples),
        total=len(rows),
        checked=len(rows),
        skipped=skipped,
        retry=0,
        colors=len(colors),
        pairs=sum(len(r["icons"]) == 2 for r in samples),
        vocabulary=vocab,
        custom=sum(v.startswith("custom:") for v in vocab),
    )
    with s.db:
        s.put("reaction_partial", {})
        s.put("reaction_history", samples)
        s.put("reaction_colors", colors)
        s.put("reaction_inventory", status)
        if icons is not None and not s.get("reaction_palette"):
            from .palette import install
            install(s, icons, cap)


def allowed(s, values):
    if (
        not isinstance(values, list)
        or len(values) > min(MAX_REACTIONS, s.get("reaction_cap", 1))
        or any(v not in [i["id"] for i in s.get("reaction_icons", [])] for v in values)
        or len(values) != len(set(values))
    ):
        raise Conflict("Проверьте доступность и число реакций")


def save(s, items, rev, values, origin="manual"):
    allowed(s, values)
    before = pub.choices(s, items)
    if before["rev"] != rev:
        raise Conflict("Реакции изменились. Обновите отбор.")
    choice = {"rev": rev + 1, "origin": origin, "icons": values}
    ref = pub.signature(items)
    if origin == "manual":
        choice.update(reaction_feedback.manual(before, values))
    s.put("choice:" + ref, choice)
    return choice


class KeyboardIcons(list):
    """Ordered IDs with stable labels for custom reactions."""
    def __init__(self, s):
        self.metadata = {i["id"]: i for i in s.get("reaction_icons", [])}
        super().__init__(self.metadata)



def catalog_ids(s):
    return KeyboardIcons(s)


def samples(s, *, legacy=False):
    history = s.get("reaction_history", [])
    if legacy:
        # Preserve the exact v1 snapshot, including the original sequence of edits.
        corrections = [
            json.loads(raw)
            for (raw,) in s.db.execute(
                """SELECT e.data FROM events e JOIN posts p ON e.post=p.id
                WHERE e.kind='reaction-label' AND p.invalid=0 ORDER BY e.id"""
            )
        ]
        return history + [
            {k: v for k, v in row.items() if k not in ("origin", "model", "version", "top3")}
            for row in corrections
        ]
    rows = {frozenset(r["keys"]): {**r, "origin": "history"} for r in history}
    for row in reaction_feedback.decisions(s):
        rows[frozenset(row["keys"])] = row
    return list(rows.values())


def tasks(s, *, priority=None):
    inbox = set()
    for row in pub.inbox_rows(s):
        if row["extracted"]:
            inbox.add(pub.signature(row["items"]))
            if priority is not None:
                priority[tuple(i["key"] for i in row["items"])] = row["inbox_ref"]
            yield row["items"]
    for row in pub.archive(s):
        if not inbox or pub.signature(row["items"]) not in inbox:
            yield row["items"]
    if s.get("mode") == "auto":
        for row in s.preview(s.get("model"), s.get("threshold", 70), auto=True)[:50]:
            if not inbox or pub.signature(row["items"]) not in inbox:
                yield row["items"]


def label_colors(s, labels):
    """Decision attachments can leave the work queue before the worker reads them."""
    colors = s.get("reaction_colors", {})
    by_post = {}
    for row in labels:
        if row["origin"] != "history":
            by_post.setdefault(row["post"], set()).update(row["keys"])
    if not by_post:
        return colors
    for post, raw in s.db.execute(
        """SELECT id,items FROM posts WHERE invalid=0
        AND id IN (SELECT value FROM json_each(?))""",
        (json.dumps(list(by_post)),),
    ):
        for item in json.loads(raw):
            rgb = item.get("rgb")
            if (
                item["key"] in by_post[post] and isinstance(rgb, list) and len(rgb) == 6
                and all(type(v) in (int, float) for v in rgb)
            ):
                colors[item["key"]] = rgb
    return colors


def result_metadata(row, report, model, v2, vocab):
    metadata = {"model": model}
    version = report.get("version")
    if isinstance(version, str) and version:
        metadata["version"] = version
    top3 = row.get("top3")
    if (
        v2 and isinstance(top3, list) and 1 <= len(top3) <= 3
        and all(isinstance(v, str) and v in vocab for v in top3)
        and len(set(top3)) == len(top3)
        and top3[:len(row["icons"])] == row["icons"]
    ):
        metadata["top3"] = top3
    return metadata


def pending_work(s, after, version, stamp):
    """Scan each current composition once, including a cursor just ranked."""
    first, following = [], []
    priority = {}
    issued = set(s.get("inbox_reaction_issued", [])) if s.inbox_source else set()
    fresh = []
    page = first
    for items in tasks(s, priority=priority):
        keys = [i["key"] for i in items]
        if keys == after:
            page = following
            continue
        prev = pub.choices(s, items)
        if prev["origin"] not in ("empty", "model"):
            continue
        if prev.get("stamp") == stamp and (not version or prev.get("version") == version):
            continue
        task = (items, {"keys": keys, "rev": prev["rev"]})
        if tuple(keys) in priority and priority[tuple(keys)] not in issued and len(fresh) < 5:
            fresh.append(task)
        if len(page) < 5:
            page.append(task)
        if len(following) == 5 or (after is None and len(first) == 5):
            break
    work = following or first
    if after is not None and tuple(after) not in priority and fresh:
        # Interrupt an ordinary cursor once per new inbox composition. A worker
        # missing vectors must still advance through ordinary pages on its next scan.
        work = fresh
    if priority or issued:
        current = issued.intersection(priority.values())
        current.update(priority[tuple(task["keys"])] for _, task in work
                       if tuple(task["keys"]) in priority)
        if issued != current:
            with s.db:
                s.put("inbox_reaction_issued", sorted(current))
    return work


def _inputs(s, v2):
    labels = samples(s, legacy=not v2)
    model = s.get("reaction_model", "Hybrid")
    colors = label_colors(s, labels) if v2 else s.get("reaction_colors", {})
    dataset = pub.fingerprint([labels, colors] if v2 else labels)
    active = catalog_ids(s)
    observed = {v for row in labels if set(row["icons"]).issubset(active) for v in row["icons"]}
    vocab = [v for v in active if v in observed]
    inputs = [dataset, model, vocab, s.get("reaction_cap")]
    stamp = pub.fingerprint([*inputs, 2] if v2 else inputs)
    return labels, model, colors, dataset, vocab, stamp


def inbox_choice(s, row, stamps):
    """Only a current forecast or an explicit owner decision may skip the wait."""
    choice = pub.choices(s, row["items"])
    if choice["origin"] not in ("manual", "confirmed", "model"):
        return None
    try:
        allowed(s, choice["icons"])
    except Conflict:
        return None
    if choice["origin"] != "model":
        return choice
    if not row["extracted"] or s.get("reaction_inventory", {}).get("state") != "done":
        return None
    version = s.get("reaction_report", {}).get("version")
    if version and choice.get("version") != version:
        return None
    for v2 in (True, False):
        if v2 not in stamps:
            stamps[v2] = _inputs(s, v2)[-1]
        if choice.get("stamp") == stamps[v2]:
            return choice
    return None


def exchange(s, data):
    v2 = type(data.get("protocol")) is int and data["protocol"] == 2
    protocol = {"protocol": 2} if v2 else {}
    if s.get("reaction_inventory", {}).get("state") != "done":
        return protocol
    labels, model, colors, dataset, vocab, stamp = _inputs(s, v2)
    if data.get("save"):
        if data.get("stamp") != stamp:
            raise Conflict("Изменилась разметка реакций")
        with s.db:
            report = data.get("report", {})
            if "report" in data:
                s.put("reaction_report", report)
            results = data.get("results", [])
            eligible = {tuple(i["key"] for i in items): items for items in tasks(s)} if results else {}
            for row in results:
                keys = row.get("keys")
                if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
                    continue
                items = eligible.get(tuple(keys))
                if items is None:
                    continue
                before = pub.choices(s, items)
                if (
                    before["origin"] not in ("empty", "model") or before["rev"] != row.get("rev")
                    or not isinstance(row.get("icons"), list)
                    or len(row["icons"]) > 2  # Only the owner can select a third reaction.
                    or not all(isinstance(v, str) and v in vocab for v in row["icons"])
                ):
                    continue
                try:
                    allowed(s, row["icons"])
                except Conflict:
                    continue
                value = save(s, items, row["rev"], row["icons"], "model")
                value.update(stamp=stamp, **result_metadata(row, report, model, v2, vocab))
                s.put("choice:" + pub.signature(items), value)
        return {"ok": True, **protocol}
    work = []
    recent_colors = {}
    after = data.get("after") if v2 else None
    if not isinstance(after, list) or not all(isinstance(k, str) for k in after):
        after = None
    version = data.get("version") if v2 else None
    for items, task in pending_work(s, after, version, stamp):
        recent_colors.update({it["key"]: it["rgb"] for it in items if it.get("rgb")})
        work.append(task)
    return dict(
        **protocol,
        stamp=stamp,
        dataset=dataset,
        recent_colors=recent_colors,
        work=work,
        model=model,
        icons=vocab,
        cap=s.get("reaction_cap", 1),
        **(
            {"labels": labels, "colors": colors}
            if data.get("dataset") != dataset
            else {}
        ),
    )


def enqueue(s, oid, payload, msg_id, cfg):
    choice = payload.get("choice", {})
    config = pub.config(s)
    if not config["reactions"] or not choice.get("icons"):
        return
    try:
        allowed(s, choice["icons"])
    except Conflict:
        return
    now = int(time.time())
    job = {
        "route": payload["route"],
        "msg": msg_id,
        "time": now,
        "icons": choice["icons"],
        "state": "waiting",
        "next": now + config["delay"] * 60,
        "last_check": None,
    }
    s.put("react:" + oid, job)


async def apply(s, reader, cfg, key, job):
    now = int(time.time())
    c = pub.config(s)
    if now - job["time"] >= REACTION_TTL:
        job["state"] = "expired"
        return
    if now - job["time"] < c["delay"] * 60:
        return
    client = reader.client
    target = cfg["target"]
    if job["route"] != s.route or reader.cfg["owner"] != cfg["owner"]:
        job["state"] = "changed"
        return
    views = await client(
        functions.messages.GetMessagesViewsRequest(peer=target, id=[job["msg"]], increment=False)
    )
    if (views.views[0].views or 0) < c["views"]:
        return
    m = await client.get_messages(target, ids=job["msg"])
    if not m or own(m):
        job["state"] = (
            "manual" if m and set(own(m)) != set(job["icons"]) else "done" if m else "missing"
        )
        return
    if job["state"] == "checking":
        job["state"] = "uncertain"
        return
    allowed(s, job["icons"])
    permissions = (
        await client(functions.channels.GetFullChannelRequest(target))
    ).full_chat.available_reactions
    if isinstance(permissions, types.ChatReactionsAll):
        permitted = permissions.allow_custom or all(
            not v.startswith("custom:") for v in job["icons"]
        )
    else:
        permitted = set(job["icons"]) <= {code(r) for r in getattr(permissions, "reactions", [])}
    if not permitted:
        job["state"] = "changed"
        return
    me = await client.get_me()
    count = len(job["icons"])
    if me.id != cfg["owner"] or (count > 1 and count > await max_choices(client, me)):
        job["state"] = "changed"
        return
    values = [
        types.ReactionCustomEmoji(int(v[7:])) if v.startswith("custom:") else types.ReactionEmoji(v)
        for v in job["icons"]
    ]
    if c != pub.config(s) or s.get("mode", "closed") == "closed":
        return
    if s.get(key, {}).get("state") == "changed":
        job["state"] = "changed"
        return
    allowed(s, job["icons"])
    job["state"] = "checking"
    with s.db:
        s.put(key, job)
    await client(
        functions.messages.SendReactionRequest(peer=target, msg_id=job["msg"], reaction=values)
    )
    job["state"] = "done"


async def run(s, connection, cfg):
    while True:
        await asyncio.sleep(3)
        if not connection.ready:
            continue
        status = s.get("reaction_inventory", {})
        if (
            status.get("state") == "running"
            and s.flow.mode == "running"
            and status.get("retry", 0) <= time.time()
        ):
            try:
                await inventory(s, connection.reader, cfg)
            except FloodWaitError as exc:
                with s.db:
                    current = s.get("reaction_inventory", {})
                    if current.get("state") == "running":
                        s.put(
                            "reaction_inventory",
                            {**current, "retry": int(time.time()) + exc.seconds + 1},
                        )
                await asyncio.sleep(exc.seconds + 1)
            except (
                RPCError,
                OSError,
                ValueError,
                TypeError,
                AttributeError,
                IndexError,
                KeyError,
            ) as exc:
                with s.db:
                    s.put(
                        "reaction_inventory",
                        {**status, "state": "error", "error": type(exc).__name__},
                    )
            continue
        await poll_due(s, connection, cfg)


async def poll_due(s, connection, cfg):
    """Check only posts due for Telegram I/O. The outer loop checks SQLite locally."""
    c = pub.config(s)
    if (
        not connection.ready
        or s.get("reader_retry_at", 0) > time.time()
        or not cfg.get("delivery_enabled")
        or s.get("mode", "closed") == "closed"
        or c["pause"]
        or not c["reactions"]
    ):
        return
    now = int(time.time())
    for key, raw in s.db.execute(
        """SELECT key,value FROM settings WHERE key LIKE 'react:%'
        AND json_extract(value,'$.state') IN ('waiting','checking')
        AND (json_extract(value,'$.next')<=? OR json_extract(value,'$.time')<=?
             OR (json_type(value,'$.last_check')='null' AND json_extract(value,'$.time')<=?))
        ORDER BY json_extract(value,'$.next') LIMIT 10""",
        (now, now - REACTION_TTL, now - c["delay"] * 60),
    ).fetchall():
        if c != pub.config(s) or not connection.ready or s.get("mode", "closed") == "closed":
            break
        job = s.get(key)
        if job["state"] not in ("waiting", "checking"):
            continue
        now = int(time.time())
        expires = job["time"] + REACTION_TTL
        if now >= expires:
            job["state"] = "expired"
            with s.db:
                s.put(key, job)
            continue
        earliest = job["time"] + c["delay"] * 60
        if "last_check" not in job:
            # Legacy workers also advanced next during local-only preflight ticks.
            previous = job["next"] - 60
            job["last_check"] = previous if previous >= earliest else None
        if job["last_check"] is not None:
            earliest = max(earliest, job["last_check"] + VIEW_INTERVAL)
        if now < earliest:
            job["next"] = min(earliest, expires)
            with s.db:
                s.put(key, job)
            continue
        # Persist before I/O so restarting during a request cannot double-poll.
        previous_state = job["state"]
        job.update(last_check=now, next=min(now + VIEW_INTERVAL, expires))
        with s.db:
            s.put(key, job)
        try:
            await apply(s, connection.reader, cfg, key, job)
        except FloodWaitError as exc:
            # A retry of an uncertain send may check the result, never send again.
            job.update(state=previous_state, next=max(job["next"], int(time.time()) + exc.seconds + 1))
            with s.db:
                if s.get(key)["state"] != "changed":
                    s.put(key, job)
            await asyncio.sleep(exc.seconds + 1)
            break
        except (
            RPCError,
            OSError,
            ValueError,
            TypeError,
            AttributeError,
            IndexError,
            KeyError,
        ) as exc:
            job["error"] = type(exc).__name__
            if isinstance(exc, Conflict):
                job["state"] = "changed"
        with s.db:
            if s.get(key)["state"] != "changed":
                s.put(key, job)
