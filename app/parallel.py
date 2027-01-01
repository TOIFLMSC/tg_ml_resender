"""Bounded review window. Only the owner sees votes while forecasts are outstanding."""

import json
from collections import deque

from . import active_learning, clips, dedup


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
    used = dedup.review_used(store)
    supports = store.get("supports", ["photo", "video"])
    masked = store.get("masked_review", False)
    channels = {}
    by_id = {}
    media = {}
    positions = {}
    failed = {}
    for post, key in store.db.execute("SELECT post,key FROM parts WHERE stage='failed'"):
        failed.setdefault(post, set()).add(key)
    excluded = {r[0] for r in store.db.execute("""
        SELECT post FROM predictions WHERE blind=0 AND version IN (SELECT value FROM json_each(?))
    """, (json.dumps(store.get("panel", [])),))}
    if learning:
        # A prior Telegram decision also disqualifies an otherwise unrated duplicate.
        used.update(r[0] for r in store.db.execute("""
            SELECT json_extract(i.value,'$.key') FROM posts p,json_each(p.items) i
            WHERE EXISTS(SELECT 1 FROM events WHERE post=p.id AND kind='telegram')
        """))
        excluded.update(r[0] for r in store.db.execute("SELECT post FROM events WHERE kind='telegram'"))
    for post, source, raw in store.db.execute("""
        SELECT id,source,items FROM posts p WHERE history=0 AND invalid=0 AND review IS NULL
        AND NOT EXISTS(SELECT 1 FROM offers WHERE post=p.id)
        ORDER BY source,stamp,rowid
    """):
        items = json.loads(raw)
        indices = dedup.visible(store, items, used)
        keys = {items[i]["key"] for i in indices}
        if post in excluded:
            continue
        if post in failed and (not masked or not failed[post].issubset(
                {item["key"] for i, item in enumerate(items) if i not in indices})):
            continue
        required = [items[i] for i in indices] if masked else items
        if any(("photo" if i["kind"] == "photo" else "video") not in supports for i in required):
            excluded.add(post)
            continue
        if not keys:
            excluded.add(post)
            continue
        if not available(store, [items[i] for i in indices]):
            continue
        by_id[post] = (source, keys)
        if learning:
            media[post] = items
            positions[post] = indices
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
        for key in keys:
            store.photos.reserve(used, key)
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
        return active_learning.deck(store, order, media, remaining, positions), len(order), excluded
    return order[:remaining], len(order), excluded


def refresh(store):
    invalidate_masks(store)
    if not enabled(store):
        return
    lineup, count, excluded = window(store)
    values = {"lineup": lineup, "prepared": count, "duplicates": sorted(excluded)}
    for name, value in values.items():
        if store.get(name) != value:
            store.put(name, value)


def invalidate_masks(store, post=None):
    """A newly visible position needs a real score, not the old placeholder."""
    rows = store.db.execute("""
        SELECT m.post,m.version,m.slots,p.items FROM prediction_masks m JOIN posts p ON p.id=m.post
        WHERE p.invalid=0 AND p.review IS NULL AND (? IS NULL OR p.id=?)
    """, (post, post)).fetchall()
    if not rows:
        return
    used = dedup.review_used(store)
    for pid, version, slots, raw in rows:
        if not set(json.loads(slots)).isdisjoint(dedup.visible(store, json.loads(raw), used)):
            for table in ("predictions", "prediction_masks"):
                store.db.execute(f"DELETE FROM {table} WHERE post=? AND version=?", (pid, version))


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


def work_hidden(store, requested):
    """Only already hidden positions may be omitted by a partial model."""
    if not requested or not store.get("masked_review"):
        return {}
    used = dedup.review_used(store)
    omitted = {}
    for post, raw, review in store.db.execute(
        """SELECT id,items,review FROM posts WHERE invalid=0
           AND id IN (SELECT value FROM json_each(?))""", (json.dumps(list(requested)),)
    ):
        if review:
            # Keep the sealed mask even if another copy arrived after the vote.
            hidden = json.loads(review).get("hidden", [])
        else:
            items = json.loads(raw)
            visible = dedup.visible(store, items, used)
            hidden = [i for i in range(len(items)) if i not in visible] if visible else []
        if hidden:
            omitted[post] = hidden
    return omitted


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
