"""Bounded read receipts for successfully collected external channel posts."""

import asyncio
import json
import time

from telethon import functions, types, utils
from telethon.errors import AuthKeyError, FloodWaitError, RPCError, UnauthorizedError

BATCH = 8
RETRY = 120


def enabled(reader):
    owner = reader.cfg.get("owner")
    return (
        reader.ready
        and reader.s.route
        and owner
        and getattr(reader, "checked_owner", None) == owner
        and (reader.s.route[0] or reader.s.get("telegram_owner")) == owner
        and reader.s.flow.mode == "running"
        and not reader.flood_delay()
    )


def eligible(reader, source, version):
    return (
        source in reader.allowed
        and source != reader.s.get("inbox", {}).get("source")
        and source.startswith("-100")
        and source not in {str(reader.cfg.get(k)) for k in ("target", "review")}
        and reader.s.get("sources", {}).get(source) == version
    )


def collected(s, source, version, post=None):
    """A stored post alone can be partial: assemble omits oversize and merges duplicates."""
    cursor = s.get("cursor:" + source)
    if type(cursor) is not int or cursor <= 0:
        return {}
    rows = s.db.execute(
        """SELECT r.post, json_extract(r.doc,'$.item.origin'), count(*)
           FROM parts r JOIN posts p ON p.id=r.post AND p.source=r.source
           WHERE r.source=? AND r.version=? AND r.history=0 AND p.history=0 AND p.invalid=0
             AND (? IS NULL OR r.post=?)
           GROUP BY r.post
           HAVING min(r.slot)=1 AND max(r.slot)=count(*)
             AND count(DISTINCT json_extract(r.doc,'$.item.origin'))=1
             AND count(json_extract(r.doc,'$.item.origin'))=count(*)
             AND min(CASE WHEN length(r.key)=64 AND (
                       r.stage IN ('downloaded','verified','extracted','completed')
                       OR (r.stage IN ('retry','failed') AND r.issue NOT LIKE 'fetch:%'
                           AND (json_extract(r.doc,'$.download_order')>0 OR r.hold=1))
                     ) THEN 1 ELSE 0 END)=1""",
        (source, version, post, post),
    )
    result = {}
    for key, raw, count in rows:
        if not isinstance(raw, str) or not raw.startswith("["):
            continue
        ids = json.loads(raw)
        if (
            len(ids) == count
            and all(type(i) is int and 0 < i <= cursor for i in ids)
            and ids == sorted(set(ids))
            and key.endswith(f"{source}:{ids[0]}")
        ):
            result[key] = ids[-1]
    return result


async def positions(client, keys):
    response = await client(functions.messages.GetPeerDialogsRequest([int(k) for k in keys]))
    return {
        str(utils.get_peer_id(d.peer)): d
        for d in response.dialogs
        if isinstance(d.peer, types.PeerChannel)
    }


def reached(dialog, boundary):
    return (
        dialog is not None
        and type(dialog.read_inbox_max_id) is int
        and dialog.read_inbox_max_id >= boundary
    )


async def sync(reader):
    """Run after the download batch, even with a full review round or no new inventory."""
    if not enabled(reader):
        return
    s = reader.s
    now = time.monotonic()
    change = (s.get("rev", 0), s.get("last_download", {}).get("sequence"))
    if change == getattr(reader, "read_change", None) and now < reader.read_due:
        return
    owner = reader.cfg["owner"]
    sources = s.get("sources", {})
    receipts = s.get("source_reads", {})
    retry = getattr(reader, "read_retry", {})
    posts = {}
    todo = {}
    for source, version in sources.items():
        if not eligible(reader, source, version):
            continue
        if receipts.get(source, {}).get("binding") != [owner, version]:
            receipts[source] = {"binding": [owner, version], "upto": 0}
            retry.pop(source, None)
        items = collected(s, source, version)
        if not items:
            continue
        posts[source] = items
        latest = max(items, key=items.get)
        if items[latest] > receipts[source]["upto"] and retry.get(source, (0,))[0] <= now:
            todo[source] = (latest, items[latest])

    def current(src):
        key, boundary = todo[src]
        return (
            enabled(reader)
            and eligible(reader, src, sources[src])
            and collected(s, src, sources[src], key).get(key) == boundary
        )

    def confirm(src, advanced):
        entry = receipts[src]
        entry["upto"] = todo[src][1]
        entry["advanced"] = advanced or entry.get("advanced", False)
        retry.pop(src, None)

    # A single stale peer can break resolution of the whole dialog request.
    # Retry those sources individually so healthy peers keep making progress.
    separate = [src for src in todo if src in retry]
    fresh = [src for src in todo if src not in retry]
    # A long download can outlast the retry interval. Alternate with new work
    # and serve the oldest deadline first, even if every peer is due again.
    reader.read_retried = bool(separate) and (
        not fresh or not getattr(reader, "read_retried", False)
    )
    batch = [min(separate, key=lambda src: retry[src][0])] if reader.read_retried else fresh[:BATCH]
    written = []
    try:
        if batch:
            async with asyncio.timeout(15):
                before = await positions(reader.client, batch)
                for src in batch:
                    if not current(src):
                        continue
                    d = before.get(src)
                    _, mid = todo[src]
                    if reached(d, mid):
                        confirm(src, False)
                        continue
                    if d is None or d.top_message < mid:
                        retry[src] = (now + RETRY, "MissingBoundary")
                        continue
                    try:
                        ok = await reader.client(
                            functions.channels.ReadHistoryRequest(channel=int(src), max_id=mid)
                        )
                    except (FloodWaitError, UnauthorizedError, AuthKeyError):
                        raise
                    except (RPCError, OSError, ValueError) as exc:
                        retry[src] = (now + RETRY, type(exc).__name__)
                        continue
                    if ok:
                        written.append(src)
                    else:
                        retry[src] = (now + RETRY, "NotAccepted")
                if written and enabled(reader):
                    after = await positions(reader.client, written)
                    for src in written:
                        if reached(after.get(src), todo[src][1]):
                            confirm(src, True)
                        else:
                            retry[src] = (now + RETRY, "NotConfirmed")
    except (UnauthorizedError, AuthKeyError):
        raise
    except FloodWaitError as exc:
        reader.note_flood(exc)
    except (RPCError, OSError, ValueError, TypeError) as exc:
        isolate = len(batch) > 1 and isinstance(exc, (ValueError, RPCError, TypeError))
        for src in batch:
            if receipts[src]["upto"] < todo[src][1]:
                retry[src] = (now if isolate else now + RETRY, type(exc).__name__)

    # A removal or reconnection during an RPC invalidates the entire old binding.
    if s.get("sources", {}) != sources:
        return
    receipts = {k: v for k, v in receipts.items() if k in sources}
    covered = {
        src: sum(mid <= receipts[src]["upto"] for mid in items.values())
        for src, items in posts.items()
    }
    report = {
        "channels": len(posts),
        "confirmed": sum(covered[src] == len(items) for src, items in posts.items()),
        "advanced": sum(bool(receipts[src].get("advanced")) for src in posts),
        "collected": sum(map(len, posts.values())),
        "covered": sum(covered.values()),
        "errors": {src: err for src, (_, err) in retry.items() if src in posts},
    }
    with s.db:
        if receipts != s.get("source_reads", {}):
            s.put("source_reads", receipts)
        if report != s.get("read_report"):
            s.put("read_report", report)
    reader.read_retry = retry
    reader.read_change = change
    # Check remaining candidates on the next normal reader tick.
    pending = any(src in retry and retry[src][0] <= now for src in batch)
    reader.read_due = now + (0 if pending or len(todo) > len(batch) or reader.flood_delay() else 60)
