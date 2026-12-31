"""Selection policy for new posts. No path from here to a publication approval."""

import hashlib
import json
from collections import defaultdict, deque

from .selection import moving, suggested


def options(s):
    return {
        "hybrid": False,
        "mini": 15,
        "video": s.get("threshold", 70),
        "diverse": False,
        **s.get("automation", {}),
    }


def round_limit(s):
    if s.get("mode") == "auto":
        return options(s)["mini"]
    return s.flow.limits["round_posts"]


def policy(s):
    return {"model": s.get("model"), "threshold": s.get("threshold", 70), **options(s)}


def gate(items, scores, cfg):
    if cfg["hybrid"] and any(map(moving, items)):
        return None
    return suggested(items, scores, cfg["threshold"], cfg["video"])


def eligible(s, post):
    since = s.get("auto_since", 0)
    sources = s.get("sources", {})
    source = post["source"]
    return (
        source in sources
        and post["created"] > since
        and (
            source not in s.get("source_starts", {}) or post["stamp"] >= max(since, sources[source])
        )
    )


def audit(s):
    """Queue all hybrid video and a reproducible sample of otherwise discarded posts."""
    cfg = policy(s)
    limits = s.flow.limits
    with s.db:
        for row in s.db.execute(
            """SELECT p.id,p.source,p.created,p.stamp,p.items,m.scores
               FROM posts p LEFT JOIN predictions m ON p.id=m.post AND m.version=?
               WHERE p.history=0 AND p.invalid=0 AND p.review IS NULL
               AND p.created>? AND NOT EXISTS(SELECT 1 FROM offers WHERE post=p.id)
               AND NOT EXISTS(SELECT 1 FROM settings WHERE key='audit:'||p.id)""",
            (cfg["model"], s.get("auto_since", 0)),
        ).fetchall():
            if not eligible(s, row):
                continue
            items = json.loads(row["items"])
            if cfg["hybrid"] and any(map(moving, items)):
                s.put("audit:" + row["id"], True)
                continue
            if row["scores"] is None:
                continue
            scores = json.loads(row["scores"])
            proposal = gate(items, scores, cfg)
            chosen = proposal is None
            if proposal is not None and not any(proposal):
                distance = min(
                    (cfg["video"] if moving(item) else cfg["threshold"]) - score * 100
                    for item, score in zip(items, scores, strict=True)
                )
                rate = limits["audit_border" if distance <= 10 else "audit_low"]
                digest = hashlib.sha256((row["id"] + cfg["model"]).encode()).digest()
                chosen = int.from_bytes(digest[:4], "big") % 100 < rate
            s.put("audit:" + row["id"], chosen)


def rotate(rows, sources, last):
    """Round robin between sources without dropping or splitting suggestions."""
    groups = defaultdict(deque)
    for row in rows:
        groups[sources[row["post"]]].append(row)
    # The previous source may now have run out of posts.
    order = deque(sorted(groups, key=lambda source: (source <= (last or ""), source)))
    while order:
        channel = order.popleft()
        yield groups[channel].popleft()
        if groups[channel]:
            order.append(channel)


def remaining(s, rows):
    """A previously issued card owns its entire scope, including hidden members."""
    issued = defaultdict(list)
    for post, raw in s.db.execute("SELECT post,payload FROM offers"):
        payload = json.loads(raw)
        issued[post].append((payload.get("series"), set(payload.get("scope") or ())))
    for row in rows:
        scope = set(row.get("scope") or ())
        if not any(
            not scope or not occupied or series == row.get("series") or scope & occupied
            for series, occupied in issued.get(row["post"], [])
        ):
            yield row


def audit_summary(s):
    number = s.get("last_audit")
    if not number:
        return None
    cfg = s.get(f"audit_round:{number}")
    if not cfg or cfg.get("epoch") != s.get("epoch", 0):
        return None
    missing, reviewed, videos = [], 0, 0
    for post, raw, decision in s.db.execute(
        "SELECT id,items,review FROM posts WHERE round=? AND invalid=0 AND review IS NOT NULL",
        (number,),
    ):
        items = json.loads(raw)
        if cfg["hybrid"] and any(map(moving, items)):
            videos += 1
            continue
        reviewed += 1
        positions = [
            item["pos"]
            for item, vote in zip(items, json.loads(decision)["votes"], strict=True)
            if vote > 0
        ]
        if positions:
            missing.append({"id": post, "positions": positions})
    return {
        "round": number,
        "checked": reviewed,
        "videos": videos,
        "misses": missing,
        "policy": cfg,
    }
