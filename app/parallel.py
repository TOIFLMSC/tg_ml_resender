"""Bounded review window. Only the owner sees votes while forecasts are outstanding."""

import json
from collections import deque

from . import clips


def enabled(store):
    return store.get("parallel", False) and store.get("mode", "closed") == "closed"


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
    excluded = set()
    for post, source, raw in store.db.execute("""
        SELECT id,source,items FROM posts p WHERE history=0 AND invalid=0 AND review IS NULL
        AND NOT EXISTS(SELECT 1 FROM offers WHERE post=p.id)
        AND NOT EXISTS(SELECT 1 FROM parts WHERE post=p.id AND stage='failed')
        ORDER BY source,stamp,rowid
    """):
        items = json.loads(raw)
        keys = {it["key"] for it in items}
        if any(("photo" if i["kind"] == "photo" else "video") not in supports for i in items):
            excluded.add(post)
            continue
        if used & keys:
            excluded.add(post)
            continue
        if not available(store, items):
            continue
        by_id[post] = (source, keys)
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
    turns = deque(sorted(channels, key=lambda s: (s <= last, s)))
    while turns:
        source = turns.popleft()
        q = channels[source]
        before = len(order)
        while q and len(order) == before:
            take(q.popleft())
        if q:
            turns.append(source)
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
    work = {}
    for post in posts + store.get("lineup", []):
        done = {
            r[0]
            for r in store.db.execute(
                "SELECT version FROM predictions WHERE post=? AND blind=1", (post,)
            )
        }
        missing = [v for v in panel if v not in done]
        if missing:
            work[post] = missing
    return work


def progress(store):
    panel = store.get("panel", [])
    size = store.flow.limits["round_posts"]
    remaining = max(0, size - store.reviewed())
    planned = min(remaining, len(store.get("lineup", [])))
    missing = sum(len(group) for group in jobs(store).values())
    return {
        "done": (size - remaining + planned) * len(panel) - missing,
        "total": size * len(panel),
        "prepared": planned,
        "ahead": max(0, store.get("prepared", 0) - remaining),
        "target": targets(store)[1],
    }
