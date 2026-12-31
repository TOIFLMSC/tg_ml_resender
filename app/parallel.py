"""Bounded review window. Only the owner sees votes while forecasts are outstanding."""

import json
from collections import deque

from . import active_learning, clips


def enabled(store):
    return store.get("parallel", False) and store.get("mode", "closed") != "auto"


def active(store):
    return enabled(store) and store.get("active_learning", False)


def targets(store):
    size = store.flow.limits["round_posts"]
    return min(100, size * 2), min(150, size * 3)


def available(store, items):
    flow = store.flow
    return all(
        (flow.preview / it["key"]).is_file()
        and (it["kind"] != "video" or clips.clip_info(flow, it["key"]))
        for it in items
    )


def window(store):
    """Preserve the already issued order while new channels or previews arrive."""
    learning = active(store)
    used = {
        r[0]
        for r in store.db.execute("""
        SELECT json_extract(i.value,'$.key') FROM posts p,json_each(p.items) i
        WHERE p.invalid=0 AND (p.history OR p.review IS NOT NULL
            OR EXISTS(SELECT 1 FROM offers WHERE post=p.id))
    """)
    }
    supports = store.get("supports", ["photo", "video"])
    channels = {}
    by_id = {}
    media = {}
    excluded = set()
    if learning:
        # A prior Telegram decision also disqualifies an otherwise unrated duplicate.
        used.update(r[0] for r in store.db.execute("""
            SELECT json_extract(i.value,'$.key') FROM posts p,json_each(p.items) i
            WHERE EXISTS(SELECT 1 FROM events WHERE post=p.id AND kind='telegram')
        """))
        excluded.update(r[0] for r in store.db.execute("""
            SELECT post FROM events WHERE kind='telegram'
            UNION SELECT post FROM predictions WHERE blind=0
            AND version IN (SELECT value FROM json_each(?))
        """, (json.dumps(store.get("panel", [])),)))
    for post, source, raw in store.db.execute("""
        SELECT id,source,items FROM posts p WHERE history=0 AND invalid=0 AND review IS NULL
        AND NOT EXISTS(SELECT 1 FROM offers WHERE post=p.id)
        AND NOT EXISTS(SELECT 1 FROM parts WHERE post=p.id AND stage='failed')
        ORDER BY source,stamp,rowid
    """):
        items = json.loads(raw)
        keys = {it["key"] for it in items}
        if post in excluded:
            continue
        if any(("photo" if i["kind"] == "photo" else "video") not in supports for i in items):
            excluded.add(post)
            continue
        if used & keys:
            excluded.add(post)
            continue
        if not available(store, items):
            continue
        by_id[post] = (source, keys)
        if learning:
            media[post] = items
        channels.setdefault(source, deque()).append(post)

    order = []
    chosen = set()
    last = store.get("last_reviewed_source", "")
    remaining = max(0, store.flow.limits["round_posts"] - store.reviewed())

    def take(post):
        nonlocal last
        if post not in by_id or post in chosen:
            return
        source, keys = by_id[post]
        if keys & used:
            excluded.add(post)
            return
        chosen.add(post)
        used.update(keys)
        order.append(post)
        if len(order) <= remaining:
            last = source

    for post in store.get("lineup", []):
        if len(order) >= remaining:
            break
        take(post)
    if learning:
        # Keep a pending forecast request ahead of later duplicates.
        for post in store.get(active_learning.pool_key(store), {}).get("pool", []):
            take(post)
    turns = deque(sorted(channels, key=lambda s: (s <= last, s)))
    while turns:
        source = turns.popleft()
        q = channels[source]
        before = len(order)
        while q and len(order) == before:
            take(q.popleft())
        if q:
            turns.append(source)
    if learning:
        return active_learning.deck(store, order, media, remaining), len(order), excluded
    return order[:remaining], len(order), excluded


def refresh(store):
    if not enabled(store):
        return
    lineup, count, excluded = window(store)
    values = {"lineup": lineup, "prepared": count, "duplicates": sorted(excluded)}
    for name, value in values.items():
        if store.get(name) != value:
            store.put(name, value)


def jobs(store):
    panel = store.get("panel", [])
    if not panel:
        return {}
    posts = [
        r[0]
        for r in store.db.execute(
            "SELECT id FROM posts WHERE invalid=0 AND round=? AND json_extract(review,'$.pending')=1",
            (store.get("round", 1),),
        )
    ]
    queued = store.get("lineup", [])
    if active(store):
        pool = store.get(active_learning.pool_key(store), {})
        if pool.get("panel") == panel:
            queued += pool["pool"]
    requested = posts + queued
    done = {post: set() for post in requested}
    for post, version in store.db.execute(
        """SELECT post,version FROM predictions WHERE blind=1
           AND post IN (SELECT value FROM json_each(?))""",
        (json.dumps(requested),),
    ):
        done[post].add(version)
    work = {}
    for post in requested:
        missing = [v for v in panel if v not in done[post]]
        if missing:
            work[post] = missing
    return work


def progress(store):
    panel = store.get("panel", [])
    size = store.flow.limits["round_posts"]
    remaining = max(0, size - store.reviewed())
    planned = min(remaining, len(store.get("lineup", [])))
    work = jobs(store)
    learning = active(store)
    pool = store.get(active_learning.pool_key(store), {}) if learning else {}
    if pool.get("panel") != panel:
        pool = {}
    candidates = set(pool.get("pool", ()))
    missing = sum(len(group) for post, group in work.items() if post not in candidates)
    result = {
        "done": (size - remaining + planned) * len(panel) - missing,
        "total": size * len(panel),
        "prepared": planned,
        "ahead": max(0, store.get("prepared", 0) - remaining),
        "target": targets(store)[1],
    }
    if learning:
        result.update(
            active=True,
            pool=len(candidates),
            pool_ready=pool.get("ready", 0),
            can_shrink=bool(panel and 0 < size - remaining < size and not planned
                            and not missing and not pool.get("ready")),
        )
    return result
