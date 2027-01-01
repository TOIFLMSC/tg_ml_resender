"""Read-only selection analytics. Closed ordinary reviews and Resend votes have different bases."""

import json
import time
from collections import Counter, defaultdict

from .selection import family

WINDOW = 5
MIN_LIKES = 50
DROP_PP = 5


def percent(count, total):
    return round(100 * count / total, 2) if total else None


def _reviews(s):
    """Use the first assessment of a post's media. Never mix targeted samples into yield."""
    sources = defaultdict(Counter)
    rounds = defaultdict(dict)
    ranked = s.get(f"ranked:{s.get('epoch', 0)}", {})
    dependent = {row[0] for row in s.db.execute(
        """SELECT DISTINCT p.round FROM posts p JOIN json_each(?) r ON r.key=p.id
           WHERE p.invalid=0 AND p.history=0 AND p.round>=r.value""",
        (json.dumps(ranked),),
    )} if ranked else set()
    seen = set()
    for post, source, number, raw, review in s.db.execute(
        """SELECT p.id,p.source,p.round,p.items,p.review FROM posts p
        WHERE p.invalid=0 AND p.history=0 AND p.review IS NOT NULL AND p.round<?
        AND json_extract(p.review,'$.pending') IS NOT TRUE
        AND NOT EXISTS (SELECT 1 FROM settings t WHERE t.key='audit_round:'||p.round
            OR (t.key IN ('audit:'||p.id, 'active:'||p.round)
            AND t.value NOT IN ('false','null','0','{}','[]')))
        ORDER BY p.round,p.rowid""",
        (s.get("round", 1),),
    ):
        if number in dependent:
            continue
        decision = json.loads(review)
        votes = decision["votes"]
        items = json.loads(raw)
        if not any(votes) or len(votes) != len(items):
            continue
        size = len(items)
        indices = [i for i in range(size) if i not in decision.get("hidden", ())]
        items = [items[i] for i in indices]
        votes = [votes[i] for i in indices]
        # An excluded, partly overlapping album must not consume unseen media.
        if any(item["key"] in seen for item in items):
            continue
        keys = set()
        if len(s.photos.unique(items, keys)) != len(items):
            continue
        seen.update(keys)
        sources[source]["posts"] += 1
        sources[source]["useful"] += int(1 in votes)
        rounds[number][post] = votes, indices, size
    return sources, rounds


def _sources(s, counts):
    # A split album may have several independent decisions. Count each decided card once.
    seen = set()
    for source, vote, raw in s.db.execute(
        """SELECT p.source,o.vote,o.items FROM offers o JOIN posts p ON p.id=o.post
        WHERE p.invalid=0 AND p.history=0 AND o.vote IN (-1,1)
        AND o.state IN ('approved','publishing','sent','uncertain','rejected','cancelled')
        ORDER BY o.updated,o.rowid"""
    ):
        if s.photos.unique(json.loads(raw), seen):
            counts[source]["approved" if vote == 1 else "rejected"] += 1
    total = sum(row["useful"] for row in counts.values())
    rows = []
    for source, row in sorted(counts.items(), key=lambda item: (-item[1]["useful"], item[0])):
        approved, rejected = row["approved"], row["rejected"]
        rows.append({
            "source": source, "posts": row["posts"], "useful": row["useful"],
            "useful_pct": percent(row["useful"], row["posts"]),
            "contribution_pct": percent(row["useful"], total),
            "approved": approved, "rejected": rejected,
            "approval_pct": percent(approved, approved + rejected),
        })
    squares = sum(row["useful"] ** 2 for row in rows)
    diversity = {
        "sources": sum(row["posts"] > 0 for row in rows),
        "useful_sources": sum(row["useful"] > 0 for row in rows),
        "top_share_pct": rows[0]["contribution_pct"] if rows else None,
        "effective_sources": round(total ** 2 / squares, 2) if squares else None,
    }
    return rows, diversity


def _controls(s, rounds, threshold):
    """Take the latest complete rounds, with a complete archived panel for every post."""
    controls = []
    size = s.flow.limits["round_posts"]
    for number in sorted(rounds, reverse=True):
        reviewed = rounds[number]
        if len(reviewed) != size or any(not all(votes) for votes, _, _ in reviewed.values()):
            continue
        panel = s.get(f"panel:{number}", [])
        if not panel or len({family(v) for v in panel}) != len(panel):
            continue
        by_version = {version: Counter() for version in panel}
        for post, version, raw in s.db.execute(
            """SELECT m.post,m.version,m.scores FROM predictions m
            WHERE m.blind=1 AND m.post IN (SELECT value FROM json_each(?))
            AND m.version IN (SELECT value FROM json_each(?))""",
            (json.dumps(list(reviewed)), json.dumps(panel)),
        ):
            votes, indices, original_size = reviewed[post]
            scores = json.loads(raw)
            if len(scores) != original_size:
                continue
            scores = [scores[i] for i in indices]
            stats = by_version[version]
            stats["posts"] += 1
            stats["likes"] += votes.count(1)
            stats["hits"] += sum(vote == 1 and score * 100 >= threshold
                                 for vote, score in zip(votes, scores, strict=True))
        if any(stats["posts"] != size for stats in by_version.values()):
            continue
        controls.append((number, by_version))
        if len(controls) == 2 * WINDOW:
            break
    return controls


def _window(controls, name):
    numbers = []
    hits = likes = 0
    for number, by_version in controls:
        for version, stats in by_version.items():
            if family(version) == name:
                numbers.append(number)
                hits += stats["hits"]
                likes += stats["likes"]
    return {"rounds": sorted(numbers), "hits": hits, "likes": likes,
            "recall_pct": percent(hits, likes)}


def _drift(controls):
    rows = []
    names = {family(v) for _, by_version in controls for v in by_version}
    for name in sorted(names):
        recent = _window(controls[:WINDOW], name)
        previous = _window(controls[WINDOW:], name)
        enough = all(len(w["rounds"]) == WINDOW and w["likes"] >= MIN_LIKES
                     for w in (recent, previous))
        delta = None
        warning = False
        if enough:
            # Compare exact counts so rounding cannot create a threshold crossing.
            base = recent["likes"] * previous["likes"]
            diff = 100 * (recent["hits"] * previous["likes"]
                          - previous["hits"] * recent["likes"])
            delta = round(diff / base, 2)
            warning = diff <= -DROP_PP * base
        rows.append({"family": name, "recent": recent, "previous": previous,
                     "delta_pp": delta, "warning": warning})
    return rows


def _compute(s, controls):
    """PC speed is transfer throughput. Only ML Hub receives elapsed compute times."""
    pc = s.get("pc_status") or {}
    reported = s.get("pc_reported", 0)
    fresh = 0 <= time.time() - reported < 120
    retired = set(s.get("retired_milestones", []))
    versions = {r["version"] for r in pc.get("versions", [])
                if r.get("version") and r["version"] not in retired}
    versions.update(s.get("panel", []))
    volume = defaultdict(Counter)
    seen = defaultdict(set)
    for version, raw in s.db.execute(
        """SELECT m.version,p.items FROM predictions m JOIN posts p ON p.id=m.post
        WHERE p.history=0 AND p.invalid=0 AND m.blind=1
        AND m.version IN (SELECT value FROM json_each(?))
        ORDER BY p.rowid""",
        (json.dumps(sorted(versions)),),
    ):
        items = s.photos.unique(json.loads(raw), seen[version])
        if items:
            volume[version]["forecasts"] += 1
            volume[version]["items"] += len(items)
    models = []
    for version in sorted(versions):
        quality = sum((row.get(version, Counter()) for _, row in controls), Counter())
        models.append({
            "family": family(version), "version": version,
            "forecasts": volume[version]["forecasts"], "items": volume[version]["items"],
            "compute_ms": None, "likes": quality["likes"], "hits": quality["hits"],
            "recall_pct": percent(quality["hits"], quality["likes"]),
        })
    return {"reported_at": reported or None, "fresh": fresh,
            "encoders": pc.get("models", {}), "models": models}


def status(s):
    """Return a snapshot without changing settings, votes, forecasts or worker state."""
    counts, rounds = _reviews(s)
    sources, diversity = _sources(s, counts)
    threshold = s.get("threshold", 70)
    controls = _controls(s, rounds, threshold)
    return {"sources": sources, "diversity": diversity, "threshold": threshold,
            "drift": _drift(controls), "compute": _compute(s, controls)}
