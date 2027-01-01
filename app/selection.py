"""Reproducible post gates over stored, blind scores. No model or delivery calls."""

import json
from collections import Counter, defaultdict

SIG = "siglip-cuda-v1"
DINO = "dino-cpu"
MEAN = "siglip-dino"
TOP = "top20"
HYBRID = "hybrid"
STRATEGIES = (SIG, DINO, MEAN, TOP, HYBRID)
DEFAULTS = {SIG: 47, DINO: 41, MEAN: 46, TOP: 46, HYBRID: 47}


def family(version):
    name, _, suffix = version.rpartition("-")
    return name if len(suffix) == 12 and all(c in "0123456789abcdef" for c in suffix) else version


def scores_for(predictions, strategy):
    if strategy == HYBRID:
        strategy = SIG
    if strategy not in (MEAN, TOP):
        return predictions.get(strategy)
    if not {SIG, DINO} <= predictions.keys():
        return None
    return [(s + d) / 2 for s, d in zip(predictions[SIG], predictions[DINO], strict=True)]


def moving(item):
    return item["kind"] != "photo"


def suggested(items, scores, photo, video):
    return [
        score * 100 >= (video if moving(item) else photo)
        for item, score in zip(items, scores, strict=True)
    ]


def closed_posts(store, number):
    """One row per reviewed post. Missing scores exclude a post from paired comparisons."""
    panel = set(store.get(f"panel:{number}", []))
    posts = {}
    visible = {}
    for post, raw, review, version, scores in store.db.execute(
        """SELECT p.id,p.items,p.review,m.version,m.scores
        FROM posts p LEFT JOIN predictions m ON m.post=p.id AND m.blind=1
        WHERE p.invalid=0 AND p.history=0 AND p.round=? AND p.review IS NOT NULL
        ORDER BY p.rowid,m.version""",
        (number,),
    ):
        if post not in posts:
            decision = json.loads(review)
            items = json.loads(raw)
            visible[post] = [i for i in range(len(items)) if i not in decision.get("hidden", ())]
            posts[post] = ([items[i] for i in visible[post]],
                           [decision["votes"][i] for i in visible[post]], {})
        if version and version in panel:
            values = json.loads(scores)
            posts[post][2][family(version)] = [values[i] for i in visible[post]]
    return posts


def measure(posts, strategy, photo, video):
    """Count retained likes separately from preliminary attachment choices."""
    counts = Counter(
        dict.fromkeys(
            [
                "posts",
                "shown",
                "manual",
                "liked_posts",
                "found_posts",
                "skips",
                "albums",
                "exact_albums",
                "photo",
                "video",
                "views",
                "liked_photo",
                "liked_video",
                "found_photo",
                "found_video",
                "selected",
                "hits",
            ],
            0,
        )
    )
    misses, extras = [], []
    scores = {pid: scores_for(row[2], strategy) for pid, row in posts.items()}
    ranked = sorted(scores, key=lambda p: -max(scores[p]))
    top = set(ranked[: (len(ranked) * 2 + 4) // 5])
    for pid, (items, votes, _) in posts.items():
        proposal = suggested(items, scores[pid], photo, video)
        manual = strategy == HYBRID and any(map(moving, items))
        opened = manual or (pid in top if strategy == TOP else any(proposal))
        known = [(i, v) for i, v in enumerate(votes) if v]
        liked = [i for i, v in known if v > 0]
        counts["posts"] += 1
        counts["shown"] += opened
        counts["manual"] += manual
        counts["liked_posts"] += bool(liked)
        counts["found_posts"] += opened and bool(liked)
        counts["skips"] += len(votes) - len(known)
        if liked and not opened:
            misses.append({"id": pid, "positions": [items[i]["pos"] for i in liked]})
        if opened and not liked and len(known) == len(items):
            extras.append(pid)
        if len(items) > 1 and len(known) == len(items) and opened:
            counts["albums"] += 1
            counts["exact_albums"] += all(proposal[i] == (v > 0) for i, v in known)
        for i, vote in known:
            kind = "video" if moving(items[i]) else "photo"
            counts[kind] += 1
            counts["liked_" + kind] += vote > 0
            counts["found_" + kind] += opened and vote > 0
            counts["selected"] += opened and proposal[i]
            counts["hits"] += opened and proposal[i] and vote > 0
        if opened:
            counts["views"] += len(items)
    return {"counts": dict(counts), "misses": misses, "extras": extras}


def capture(store, number):
    """Called in the round-closing transaction. Never make partial panels look complete."""
    posts = closed_posts(store, number)
    paired = {p: row for p, row in posts.items() if {SIG, DINO} <= row[2].keys()}
    cohort = store.get(f"active:{number}", {})
    ranked = store.get(f"ranked:{store.get('epoch', 0)}", {})
    dependent = sum(ranked.get(p, number) < number for p in posts)
    controls = {p: row for p, row in paired.items() if cohort.get(p) == "control"}
    cfg = store.get("selection", {})
    limits = {s: cfg.get("cuts", {}).get(s, DEFAULTS[s]) for s in STRATEGIES}
    video = cfg.get("video", 70)
    rows = {s: measure(paired, s, cut, video) for s, cut in limits.items()}
    report = {
        "round": number,
        "panel": store.get(f"panel:{number}", []),
        "total": len(posts),
        "paired": len(paired),
        "dependent": dependent,
        "limits": limits,
        "video": video,
        "complete": not cohort
        and not dependent
        and len(posts) >= 50
        and len(paired) == len(posts) == store.flow.limits["round_posts"]
        and all(all(row[1]) for row in paired.values()),
        "strategies": rows,
        "control": {s: measure(controls, s, cut, video)["counts"] for s, cut in limits.items()},
        "active": bool(cohort),
    }
    report["calibration"] = calibration(store, number + 1)
    report["epoch"] = store.get("epoch", 0)
    store.put(f"shadow:{number}", report)
    store.put("shadow_last", number)
    return report


def calibration(store, before, limit=10):
    """Highest integer cutoff retaining at least 95% of held likes per media type."""
    buckets = defaultdict(lambda: defaultdict(list))
    ranked = store.get(f"ranked:{store.get('epoch') or 0}") or {}
    for r in range(max(1, before - limit), before):
        if store.get(f"active:{r}") or store.get(f"audit_round:{r}"):
            continue
        for post, (items, votes, predictions) in closed_posts(store, r).items():
            if ranked.get(post, r) < r:
                continue
            combined = scores_for(predictions, MEAN)
            if combined is not None:
                predictions[MEAN] = combined
            for recipe, scores in predictions.items():
                for item, vote, score in zip(items, votes, scores, strict=True):
                    if vote:
                        buckets[recipe]["video" if moving(item) else "photo"].append(
                            (score * 100, vote > 0)
                        )
    result = {}
    for recipe, kinds in buckets.items():
        result[recipe] = {}
        for kind, pairs in kinds.items():
            positives = sorted(x for x, y in pairs if y)
            cut = None
            if 10 <= len(positives) < len(pairs):
                cut = int(positives[len(positives) // 20])
            result[recipe][kind] = {
                "cut": cut,
                "likes": len(positives),
                "seen": len(pairs),
                "selected": sum(x >= cut for x, _ in pairs) if cut is not None else None,
                "missed": sum(x < cut for x in positives) if cut is not None else None,
            }
    return result


def status(store):
    cfg = store.get("selection", {})
    last = store.get("shadow_last")
    report = store.get(f"shadow:{last}") if last else None
    if report and report["epoch"] != store.get("epoch", 0):
        report = None
    trials = []
    if (
        report
        and report["limits"] == {s: cfg.get("cuts", {}).get(s, DEFAULTS[s]) for s in STRATEGIES}
        and report["video"] == cfg.get("video", 70)
    ):
        for number in range(last, max(last - 10, 0), -1):
            trial = store.get(f"shadow:{number}")
            if not trial or any(trial[k] != report[k] for k in ("epoch", "limits", "video")):
                break
            if not trial["complete"]:
                break
            trials.append(trial)
    totals = {}
    for key in STRATEGIES:
        total = Counter()
        for trial in trials:
            total.update(trial["strategies"][key]["counts"])
        totals[key] = dict(total)
    return {"config": cfg, "latest": report, "rounds": len(trials), "totals": totals}
