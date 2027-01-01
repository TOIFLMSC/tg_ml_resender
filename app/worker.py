"""PC replica and a gated, versioned local preference worker."""

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import time
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from .store import Conflict, dump

PROJECT = "tg-ml-resender"
PREDICTION_BATCH = 10
PAIR_RECIPE = "series-pairs-v2"
PAIR_WEIGHT = 0.25
BASE = Path(__file__).resolve().parent.parent
PROFILES = {
    p["profile_id"].split(".")[-1]: p
    for p in json.loads((BASE / "ml-hub/manifest.json").read_text())["profiles"]
}


def file_hash(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def merge_telegram(previous, data):
    """Keep the weak album vote for an unedited card and merge later decisions by key."""
    if not previous and "votes" not in data and "item_votes" not in data:
        return data
    votes = previous.get("votes", {})
    if "vote" in previous and "item_votes" not in data:
        votes.update(dict.fromkeys(previous["keys"], previous["vote"]))
    if "item_votes" in data:
        votes.update(data["item_votes"])
    elif "votes" in data:
        votes.update(data["votes"])
    else:
        votes.update(dict.fromkeys(data["keys"], data["vote"]))
    decisions = previous.get("decisions", int(bool(previous))) + 1
    return {"votes": votes, "decisions": decisions}


class Replica:
    def __init__(self, root, cfg):
        self.root = Path(root)
        self.root.mkdir(exist_ok=True, parents=True)
        self.cfg = cfg
        self.round = 1
        self.epoch = None
        self.rated = set()
        self.work = None
        self.work_hidden = {}
        self.failed_history = set()
        self.model = None
        self.history_done = False
        self.visual_pairs = ()
        self.db = sqlite3.connect(self.root / "worker.sqlite3")
        self.db.executescript("""
         CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value INTEGER);
         CREATE TABLE IF NOT EXISTS posts(seq INTEGER PRIMARY KEY,post TEXT UNIQUE,content TEXT);
         CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY,post TEXT,kind TEXT,data TEXT);
         CREATE TABLE IF NOT EXISTS features(key TEXT,encoder TEXT,vec BLOB,PRIMARY KEY(key,encoder));
         CREATE TABLE IF NOT EXISTS runs(version TEXT PRIMARY KEY, recipe TEXT, weights TEXT);
         CREATE TABLE IF NOT EXISTS sent(version TEXT,post TEXT,PRIMARY KEY(version,post));
        """)
        self.db.row_factory = sqlite3.Row

    def fetch(self, path, data=None, span=None):
        url = self.cfg["url"]
        if urlsplit(url).hostname not in ["127.0.0.1", "localhost"]:
            raise ValueError("Use a loopback SSH tunnel")
        req = urllib.request.Request(
            url + "/api/worker/" + path,
            data=dump(data).encode() if data is not None else None,
            headers={"Content-Type": "application/json"},
        )
        req.add_unredirected_header("Authorization", "Bearer " + self.cfg["worker_key"])
        if span:
            req.add_header("Range", f"bytes={span[0]}-{span[1]}")
        return urllib.request.urlopen(req, timeout=90)

    def supported(self, versions):
        kinds = {"photo", "video"}
        for version in versions:
            heads = self.db.execute(
                "SELECT j.key FROM runs,json_each(weights,'$.heads') j WHERE version=?",
                (version,),
            )
            kinds.intersection_update(row[0] for row in heads)
        return sorted(kinds)

    def sync(self, predictions=(), ready=()):
        d = self.db
        a = d.execute("SELECT COALESCE(max(seq),0) FROM posts").fetchone()[0]
        b = d.execute("SELECT COALESCE(max(id),0) FROM events").fetchone()[0]
        self.synced = False
        with self.fetch(
            "sync",
            {
                "after": a,
                "event": b,
                "predictions": predictions,
                "ready": ready,
                "parallel": 1,
                "masked_review": 1,
                "supports": self.supported(ready or getattr(self, "panel", [])),
                "pinned": ready or getattr(self, "panel", []),
                "epoch": self.epoch,
                "round": self.round,
            },
        ) as r:
            res = json.load(r)
        epoch = res.get("epoch", 0)
        # Each sync supplies the full set, independently of post/event cursors.
        visual_pairs = sorted({
            tuple(sorted((a, b))) for a, b in res.get("visual_pairs", ()) if a != b
        })
        stale = bool(predictions or ready) and (epoch != self.epoch or res["round"] != self.round)
        with d:
            last = d.execute("SELECT value FROM meta WHERE key='epoch'").fetchone()
            if last and last[0] != epoch:
                d.execute("DELETE FROM runs")
                d.execute("DELETE FROM sent")
            d.execute("INSERT OR REPLACE INTO meta VALUES('epoch',?)", (epoch,))
            for p in res["posts"]:
                if not p["invalid"]:
                    for it in p["items"]:
                        key = it["key"]
                        if len(key) != 64 or any(c not in "0123456789abcdef" for c in key):
                            raise ValueError("Bad ID")
                        if it.get("transfer"):
                            continue
                        path = self.root / key
                        if path.exists() and file_hash(path) == key:
                            continue
                        tmp = path.with_suffix(".part")
                        with self.fetch("media/" + key) as stream, tmp.open("wb") as out:
                            shutil.copyfileobj(stream, out)
                        if file_hash(tmp) != key:
                            raise OSError("Content mismatch")
                        tmp.replace(path)
                d.execute(
                    "INSERT OR REPLACE INTO posts VALUES(?,?,?)", (p["seq"], p["id"], dump(p))
                )
            for e in res["events"]:
                d.execute(
                    "INSERT OR IGNORE INTO events VALUES(?,?,?,?)",
                    (e["id"], e["post"], e["kind"], e["data"]),
                )
            for pid in res["invalid"]:
                d.execute("UPDATE posts SET content=NULL WHERE post=?", (pid,))
            rated = set(res.get("rated", []))
            for item in [] if stale else predictions:
                if item["post"] not in rated:
                    d.execute(
                        "INSERT OR IGNORE INTO sent VALUES(?,?)", (item["version"], item["post"])
                    )
        self.rated.update(rated)
        self.rated.update(e["post"] for e in res["events"] if e["kind"] in ("review", "telegram"))
        self.panel = res.get("panel", [])
        self.work = res.get("work")
        self.work_hidden = {
            post: indices for post, indices in res.get("work_hidden", {}).items()
            if self.work and post in self.work
        }
        self.failed_history = set(res.get("failed_history", []))
        self.round = res["round"]
        self.model = res.get("model")
        self.history_done = res.get("history_settled", res.get("history_done", False))
        self.epoch = epoch
        self.visual_pairs = visual_pairs
        if stale:
            raise Conflict("Dataset changed")
        self.evaluation = res.get("evaluation")
        self.pipeline_mode = res.get("pipeline", "paused")
        self.request = res.get("train_request", 0)
        self.limits = res.get("limits", {})
        self.synced = True
        return res

    def snapshot(self):
        posts = {
            r["post"]: json.loads(r["content"])
            for r in self.db.execute("SELECT * FROM posts WHERE content IS NOT NULL ORDER BY seq")
            if not json.loads(r["content"])["invalid"]
        }
        for e in self.db.execute("SELECT * FROM events ORDER BY id"):
            p = posts.get(e["post"])
            if p and e["kind"] in ("review", "telegram"):
                data = json.loads(e["data"])
                if e["kind"] == "telegram":
                    p["telegram"] = merge_telegram(p.get("telegram", {}), data)
                else:
                    p[e["kind"]] = data
        for p in posts.values():
            review = p.get("review")
            if review or p.get("telegram"):
                # Even an open round is already rated, but hidden from training below.
                self.rated.add(p["id"])
            if review and (review.get("round") or p.get("round") or self.round) >= self.round:
                p["review"] = None
        return list(posts.values())


class CoolingDown(Exception):
    """This profile has already been deferred in the current retry window."""


class Gate:
    waits = None

    def __init__(self, hub):
        sys.path.insert(0, str(Path(hub).resolve()))
        from mlhub.sdk import Client

        self.client = Client(PROJECT, home=Path(hub) / ".local")

    def status(self):
        from mlhub.sdk import Deferred

        try:
            snapshot = self.client.api("snapshot")
        except Deferred:
            return {"reason": "ML Hub недоступен", "managed": 0}
        rows = {r["id"]: r for r in snapshot["profiles"] if r["project"] == PROJECT}
        pending = [
            name
            for name, p in PROFILES.items()
            if rows.get(p["profile_id"], {}).get("control") not in ("managed", "adapter")
            or rows[p["profile_id"]]["policy"] != "enabled"
        ]
        ready = len(PROFILES) - len(pending)
        reason = ""
        mode = snapshot["mode"]
        if not ready:
            reason = "Нет разрешённых маршрутов ML Hub"
        if mode.get("desired_mode") != "normal" or mode.get("phase") in (
            "unknown",
            "draining",
            "paused",
        ):
            reason = (
                "ML Hub · игровой режим"
                if mode.get("desired_mode") == "game"
                else "ML Hub · вычисления приостановлены"
            )
        host, capacity = snapshot.get("host") or {}, snapshot.get("capacity") or {}
        return {
            "reason": reason,
            "managed": ready,
            "total": len(PROFILES),
            "pending": pending,
            "ram_free": host.get("ram_free"),
            "reserve": capacity.get("reserve_mib"),
            "vram_free": host.get("vram_free"),
            "vram_reserve": capacity.get("vram_reserve_mib"),
        }

    @contextmanager
    def job(self, key, n):
        if self.waits is not None and self.waits.get(key, {}).get("retry", 0) > time.time():
            raise CoolingDown(key)
        self.last_profile = key
        p = PROFILES[key]
        with self.client.job(
            p["profile_id"], p["operation"], p["version"], count=n, wait=False, adaptive_cpu=True
        ) as attempt:
            if self.waits is not None:
                self.waits.pop(key, None)
            start = time.monotonic()

            def check(done):
                attempt.progress = {"done": done, "total": n, "unit": "items"}
                if attempt.stop.is_set():
                    attempt.suspended = True
                    raise InterruptedError("ML Hub paused this batch")

            from threadpoolctl import threadpool_limits

            # One worker per grant. Restore BLAS/OpenMP pools before releasing the grant.
            limit = p["resources"]["cpu_threads"]
            check.threads = min(limit, getattr(attempt, "threads", None) or limit)
            try:
                check(0)
                with threadpool_limits(limits=check.threads):
                    yield check
                attempt.report()
                check(n)
                attempt.metrics = {
                    "compute_ms": (time.monotonic() - start) * 1000,
                    "calls": 1,
                    "items": n,
                }
            except InterruptedError:
                attempt.suspended = True
            finally:
                if attempt.stop.is_set():
                    attempt.suspended = True
        if attempt.suspended:
            raise InterruptedError("ML Hub paused this batch")


def _pair_rows(data, y, w, pairs):
    """Append preference differences with a fixed total weight and zero intercept."""
    import numpy as np

    positive, negative, mass = zip(*pairs, strict=True)
    extra = np.asarray(mass, dtype="float32")
    data = np.concatenate((data, data[list(positive)] - data[list(negative)]))
    y = np.concatenate((y, np.ones(len(pairs), dtype="float32")))
    w = np.concatenate((w, extra * (PAIR_WEIGHT / extra.sum())))
    return data, y, w


def fit_head(x, y, w, device, check, *, pairs=()):
    import numpy as np

    if len(set(y)) < 2:
        return {"likes": x[np.array(y) == 1].tolist()}
    y = np.asarray(y, dtype="float32")
    w = np.asarray(w, dtype="float32")
    w /= np.where(y, w[y > 0].sum(), w[y == 0].sum())
    data = np.column_stack((x, np.ones(len(x), dtype="float32")))
    if pairs:
        # Logistic loss on score differences. Subtracting the intercept cancels it.
        # The two ordinary classes each have weight 1, all pairs together have 0.25.
        data, y, w = _pair_rows(data, y, w, pairs)
    if device == "gpu":
        import torch

        X, Y, W = [torch.as_tensor(t, device="cuda") for t in (data, y, w)]
        b = torch.zeros(X.shape[1], device="cuda")
        for _ in range(100):
            check(0)
            b -= X.T @ ((torch.sigmoid(X @ b) - Y) * W) + 0.005 * b
        return {"coef": b.cpu().tolist()}
    b = np.zeros(data.shape[1])
    for _ in range(100):
        check(0)
        b -= data.T @ ((1 / (1 + np.exp(-data @ b)) - y) * w) + 0.005 * b
    return {"coef": b.tolist()}


def score_head(head, x, device):
    import numpy as np

    if device == "gpu":
        import torch

        a = torch.as_tensor(x, dtype=torch.float32, device="cuda")
        if "likes" in head:
            sim = a @ torch.tensor(head["likes"], device="cuda").T
            return float((sim.topk(min(5, sim.numel())).values.mean() + 1) / 2)
        b = torch.tensor(head["coef"], device="cuda")
        return torch.sigmoid(a @ b[:-1] + b[-1]).item()
    if "likes" in head:
        sim = np.asarray(head["likes"]) @ x
        return float((np.sort(sim)[-5:].mean() + 1) / 2)
    b = head["coef"]
    return float(1 / (1 + np.exp(-(x @ b[:-1] + b[-1]))))


def partition(vectors, t):
    sets = []
    for i, x in enumerate(vectors):
        match = next((s for s in sets if all(x @ vectors[j] >= t for j in s)), None)
        if match is None:
            sets.append([i])
        else:
            match.append(i)
    out = ["-"] * len(vectors)
    for i, s in enumerate(sets):
        if len(s) > 1:
            for j in s:
                out[j] = chr(65 + i)
    return out


def representatives(keys, visual_pairs):
    """Greedy direct matches in priority order. A skipped key never blocks a neighbour."""
    links = {}
    for a, b in visual_pairs:
        links.setdefault(a, []).append(b)
        links.setdefault(b, []).append(a)
    result = {}
    for key in keys:
        if key in result:
            continue
        result[key] = key
        for other in links.get(key, ()):
            result.setdefault(other, key)
    return result


def reviewed_groups(post):
    review = post.get("review") or {}
    hidden = set(review.get("hidden", ()))
    return [
        (item["key"], group)
        for i, (item, group) in enumerate(zip(post["items"], review.get("groups", ())))
        if i not in hidden and group != "?"
    ]


def train_series(posts, features, visual_pairs=()):
    pos = []
    neg = []
    seen = set()
    albums = [reviewed_groups(p) for p in posts]
    sources = {}
    if visual_pairs:
        keys = (key for album in albums for key, _ in album)
        sources = representatives(keys, visual_pairs)
    for album in albums:
        for i, (key, g) in enumerate(album):
            for other, h in album[:i]:
                left, right = key, other
                if sources:
                    left, right = sources[key], sources[other]
                    pair = frozenset((left, right))
                    if left == right or pair in seen:
                        continue
                    seen.add(pair)
                a, b = features[left], features[right]
                (pos if g == h and g != "-" else neg).append(float(a @ b))
    if not pos or not neg:
        return 0.82
    return min(
        [i / 100 for i in range(40, 100)],
        key=lambda t: sum(x < t for x in pos) / len(pos) + sum(x >= t for x in neg) / len(neg),
    )


def samples(posts, features, kind, *, pairs=None, visual_pairs=()):
    import numpy as np

    x = []
    y = []
    w = []
    rows = {}
    albums = []
    linked = {key for pair in visual_pairs for key in pair}
    # A confirmed edit overrides weaker labels for the same media, even on a prior post.
    edits = {
        key: (p["id"], vote)
        for p in posts
        for key, vote in p.get("telegram", {}).get("votes", {}).items()
    }
    newest = max(p["stamp"] for p in posts if p["history"] or p.get("review") or p.get("telegram"))
    for p in posts:
        review = p.get("review") or {}
        votes = review.get("votes", [])
        groups = review.get("groups", [])
        hidden = set(review.get("hidden", ()))
        series = []
        tg = p.get("telegram", {})
        for i, item in enumerate(p["items"]):
            if ("photo" if item["kind"] == "photo" else "video") != kind:
                continue
            key = item["key"]
            label = 1 if p["history"] else votes[i] if votes and i not in hidden else 0
            priority = 0 if p["history"] else 2
            weight = (1.15 if newest - p["stamp"] < 30 * 86400 else 1) / len(p["items"])
            if key in edits:
                source, label = edits[key]
                if p["id"] != source:
                    continue
                priority = 4
            elif key in tg.get("keys", []) and (len(tg["keys"]) == 1 or not label):
                label = tg["vote"]
                weight /= len(tg["keys"])
                priority = 3 if len(tg["keys"]) == 1 else 1
            if not label or key not in features:
                continue
            target = int(label > 0)
            if key in rows and (key not in linked or priority <= rows[key][0]):
                continue
            rows[key] = (priority, target, weight)
            if (pairs is not None and kind == "photo" and not p["history"] and i not in hidden
                    and not review.get("pending") and votes and votes[i] in (-1, 1)
                    and i < len(groups) and groups[i] in "ABCDEFGHIJ" and len(groups[i]) == 1):
                series.append((groups[i], key, target))
        if series:
            albums.append(series)
    ordered = sorted(rows, key=lambda key: -rows[key][0]) if visual_pairs else rows
    sources = representatives(ordered, visual_pairs)
    indices = {}
    for key, (_, target, weight) in rows.items():
        if sources[key] == key:
            indices[key] = len(x)
            x.append(features[key])
            y.append(target)
            w.append(weight)
    seen = set()
    for album in albums:
        series = {}
        for group, key, target in album:
            index = indices[sources[key]]
            if y[index] == target:
                series.setdefault(group, ([], []))[target].append(index)
        comparisons = []
        for negative, positive in series.values():
            for a in positive:
                for b in negative:
                    if (a, b) not in seen:
                        seen.add((a, b))
                        comparisons.append((a, b))
        # Album length and the number of split series must not multiply its weight.
        for a, b in comparisons:
            pairs.append((a, b, min(w[a], w[b]) / len(comparisons)))
    return np.asarray(x), y, w


def training_pairs(posts, visual_pairs):
    """Ignore unseen candidates and members skipped by both classification and grouping."""
    if not visual_pairs:
        return []
    labelled = set()
    for post in posts:
        items = post["items"]
        review = post.get("review") or {}
        telegram = post.get("telegram") or {}
        if post["history"]:
            labelled.update(i["key"] for i in items)
        labelled.update(telegram.get("votes", {}))
        labelled.update(telegram.get("keys", ()))
        hidden = set(review.get("hidden", ()))
        for i, vote in enumerate(review.get("votes", ())):
            if vote and i not in hidden:
                labelled.add(items[i]["key"])
        grouped = reviewed_groups(post)
        if len(grouped) > 1:
            labelled.update(key for key, _ in grouped)
    return [(a, b) for a, b in visual_pairs if a in labelled and b in labelled]


def cycle(rep, gate, recipe, extract):
    import numpy as np

    posts = [p for p in rep.snapshot() if p["id"] not in rep.failed_history]
    if not posts or not rep.synced:
        return
    db = rep.db
    items = {i["key"]: i for p in posts for i in p["items"]}
    vec = {}
    for name in recipe["encoders"]:
        vec[name] = {
            k: np.frombuffer(v, dtype="float32")
            for k, v in db.execute("SELECT key,vec FROM features WHERE encoder=?", (name,))
        }
        missing = [
            k
            for k, i in items.items()
            if not i.get("transfer")
            and k not in vec[name]
            and (not name.startswith(("motion", "audio")) or i["kind"] != "photo")
        ]
        for start in range(0, len(missing), 8):
            keys = missing[start : start + 8]
            with gate.job(name, len(keys)) as check:
                for j, (key, v) in enumerate(
                    zip(keys, extract(rep, name, keys, items, check), strict=True)
                ):
                    check(j)
                    v = np.asarray(v, dtype="float32").reshape(-1)
                    if not np.isfinite(v).all():
                        raise Conflict("Non-finite vector")
                    vec[name][key] = v
                    with db:
                        db.execute(
                            "INSERT OR REPLACE INTO features VALUES(?,?,?)",
                            (key, name, v.tobytes()),
                        )

    def complete(it):
        return all(
            it["key"] in vec[name]
            for name in recipe["encoders"]
            if it["kind"] != "photo" or not name.startswith(("motion", "audio"))
        )

    # The live mask expires when the round closes. The recorded review then
    # identifies the only positions that may lack features during training.
    rankable = []
    eligible = []
    for post in posts:
        hidden = set((post.get("review") or {}).get("hidden", ()))
        if all(complete(item) for i, item in enumerate(post["items"]) if i not in hidden):
            eligible.append(post)
            rankable.append(post)
        elif post["id"] in rep.work_hidden:
            rankable.append(post)
    posts = eligible
    if not posts:
        return
    items = {i["key"]: i for p in rankable for i in p["items"] if complete(i)}
    base = vec[recipe["encoders"][0]]
    features = {k: np.concatenate([d[k] for d in vec.values() if k in d]) for k in items}
    for k, v in features.items():
        features[k] = v / max(np.linalg.norm(v), 1e-8)
    device = recipe["device"]
    snapshot = [
        (p["id"], [i["key"] for i in p["items"]], p.get("review"), p.get("telegram"))
        for p in posts
        if p["history"] or p.get("review") or p.get("telegram")
    ]
    if not snapshot:
        return
    visual_pairs = [
        (a, b) for a, b in training_pairs(posts, rep.visual_pairs)
        if a in features and b in features
    ]
    visual = hashlib.sha256(dump(visual_pairs).encode()).hexdigest() if visual_pairs else None
    # An explicit Telegram vote can supersede a hidden review position.
    # The event count stays fixed when its features finally arrive.
    deferred = sorted({
        key for _, _, _, tg in snapshot if tg
        for key in tg.get("votes", tg.get("keys", ())) if key not in features
    })
    missing_votes = hashlib.sha256(dump(deferred).encode()).hexdigest() if deferred else None
    pairs = []
    photo = samples(posts, features, "photo", pairs=pairs, visual_pairs=visual_pairs)
    # Preserve the old recipe byte for byte when there is no usable comparison.
    # The server still sees the original family, with a distinct snapshot hash.
    fit_recipe = {**recipe, "preference": PAIR_RECIPE} if pairs else recipe
    if visual:
        fit_recipe = {**fit_recipe, "visual": visual}
    if missing_votes:
        fit_recipe = {**fit_recipe, "missing_votes": missing_votes}
    version = (
        recipe["id"]
        + "-"
        + hashlib.sha256(dump([fit_recipe, rep.epoch, snapshot]).encode()).hexdigest()[:12]
    )
    computed = version
    counted = sum(bool(p["history"]) for p in posts)
    labels = sum(
        p.get("telegram", {}).get("decisions", int(bool(p.get("telegram"))))
        + bool(p.get("review") and p["review"].get("round", 0) < rep.round)
        for p in posts
    )
    finished = rep.history_done and counted == sum(
        bool(p["history"]) for p in rep.snapshot() if p["id"] not in rep.failed_history
    )
    prev = db.execute("SELECT * FROM milestones WHERE recipe=?", (recipe["id"],)).fetchone()
    every = 1 if rep.work is not None else rep.limits.get("fit_every", 25)
    if (
        prev
        and counted - prev["history"] < 100
        and labels - prev["labels"] < every
        and not (finished and not prev["complete"])
        and rep.request == prev["request"]
        and db.execute(
            """SELECT 1 FROM runs WHERE version=? AND recipe=?
               AND json_extract(weights,'$.preference') IS ?
               AND json_extract(weights,'$.visual') IS ?
               AND json_extract(weights,'$.missing_votes') IS ?""",
            (prev["version"], dump(recipe), PAIR_RECIPE if pairs else None, visual, missing_votes),
        ).fetchone()
    ):
        version = prev["version"]
    elif not prev and not finished and counted < 100 and not rep.request:
        return
    record = db.execute("SELECT weights FROM runs WHERE version=?", (version,)).fetchone()
    if not record:
        with gate.job("series-fit", 1):
            threshold = train_series(posts, base, visual_pairs)
        with gate.job("fit-" + device, 2) as check:
            heads = {}
            for j, k in enumerate(("photo", "video")):
                check(j)
                x, y, w = photo if k == "photo" else samples(
                    posts, features, k, visual_pairs=visual_pairs
                )
                if any(y):
                    if k == "photo" and pairs:
                        heads[k] = fit_head(x, y, w, device, check, pairs=pairs)
                    else:
                        heads[k] = fit_head(x, y, w, device, check)
        weights = {"heads": heads, "threshold": threshold}
        if visual:
            weights["visual"] = visual
        if missing_votes:
            weights["missing_votes"] = missing_votes
        if pairs:
            # Keep the original recipe lookup for workers that can score this
            # coefficient vector but do not know the additional training loss.
            weights.update(preference=PAIR_RECIPE, pairs=len(pairs), pair_weight=PAIR_WEIGHT)
        with db:
            db.execute("INSERT INTO runs VALUES(?,?,?)", (version, dump(recipe), dump(weights)))
    milestone = (recipe["id"], counted, labels, rep.request, finished, version)
    if version == computed and (not prev or tuple(prev) != milestone):
        with db:
            db.execute("INSERT OR REPLACE INTO milestones VALUES(?,?,?,?,?,?)", milestone)
    for ver, raw in db.execute(
        "SELECT version,weights FROM runs WHERE recipe=? ORDER BY rowid DESC", (dump(recipe),)
    ).fetchall():
        if rep.work is not None and ver not in rep.panel:
            continue
        if ver not in {version, rep.model, *rep.panel}:
            continue
        weights = json.loads(raw)
        pending = []
        for p in rankable:
            if p["history"] or p["id"] in rep.rated:
                continue
            if rep.work is not None:
                if ver not in rep.work.get(p["id"], ()):
                    continue
            elif db.execute(
                "SELECT 1 FROM sent WHERE version=? AND post=?", (ver, p["id"])
            ).fetchone():
                continue
            try:
                prediction = rank_assignment(
                    p, ver, weights, base, features, device, gate, rep.work_hidden.get(p["id"])
                )
            except Exception:
                # Keep completed posts if the next ML Hub grant is deferred.
                if pending:
                    rep.sync(pending)
                raise
            if prediction:
                pending.append(prediction)
            if len(pending) == PREDICTION_BATCH:
                rep.sync(pending)
                pending = []
                if rep.pipeline_mode != "running":
                    return
        if pending:
            rep.sync(pending)
            if rep.pipeline_mode != "running":
                return

    return version


def rank_assignment(p, ver, weights, base, features, device, gate, hidden):
    """Only an assigned hidden slot may stand in for a missing head or vector."""
    items = p["items"]
    masked = [
        i for i, item in enumerate(items)
        if item["key"] not in features
        or not weights["heads"].get("photo" if item["kind"] == "photo" else "video")
    ]
    if not masked:
        return rank_post(p, ver, weights, base, features, device, gate)
    if not hidden or not set(masked).issubset(hidden) or len(masked) == len(items):
        return None
    visible = [item for i, item in enumerate(items) if i not in masked]
    prediction = rank_post({**p, "items": visible}, ver, weights, base, features, device, gate)
    if prediction:
        for index in masked:
            prediction["scores"].insert(index, 0)
            prediction["groups"].insert(index, "?")
        prediction["masked"] = masked
    return prediction


def rank_post(p, ver, weights, base, features, device, gate):
    heads = [weights["heads"].get("photo" if i["kind"] == "photo" else "video") for i in p["items"]]
    if not all(heads):
        return None
    keys = [i["key"] for i in p["items"]]
    with gate.job("series-rank", len(keys)):
        groups = partition([base[k] for k in keys], weights["threshold"])
    scores = []
    with gate.job("rank-" + device, len(keys)) as check:
        for i, (key, head) in enumerate(zip(keys, heads, strict=True)):
            check(i)
            scores.append(min(1, max(0, score_head(head, features[key], device))))
    return {"post": p["id"], "version": ver, "scores": scores, "groups": groups}


def now_for_backup(pipeline):
    return time.time() - pipeline.last_backup > 3600


def evaluate(work, check):
    """Blind rounds only. Recommend an F2 cutoff, never change the owner's threshold."""
    summary = {}
    thresholds = {}
    for i, (name, samples_) in enumerate(work["scores"].items()):
        check(i)
        labels = [(x * 100, y > 0) for x, y, _ in samples_ if y]
        positives = sum(y for _, y in labels)

        def counts(cut, labels=labels):
            chosen = [v for x, v in labels if x >= cut]
            return sum(chosen), len(chosen)

        tp, n = counts(work["threshold"])
        summary[name] = {"seen": len(labels), "hits": tp, "selected": n, "positive": positives}
        if work["calibrate"] and positives and positives < len(labels):
            # F2 = 5 TP / (4 positives + number selected).
            candidates = []
            for cut in range(101):
                tp, n = counts(cut)
                candidates.append((5 * tp / (4 * positives + n), cut))
            thresholds[name] = max(candidates)[1]
    return summary, thresholds


def main():
    from .vision import extract

    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default=".local/worker.json")
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    cfg = json.loads(Path(args.config).read_text(encoding="utf-8-sig"))
    gate = Gate(cfg["hub"])
    rep = Replica(cfg["archive"], cfg)
    from mlhub.sdk import Deferred

    from .transport import Pipeline, record_wait, wait_code

    pipeline = Pipeline(rep)
    pipeline.gate = gate
    gate.waits = pipeline.waits

    def delayed(exc):
        record_wait(pipeline.waits, gate.last_profile, wait_code(exc))
        pipeline.poll("Ожидание ML Hub")

    while True:
        busy = False
        try:
            while True:
                before = rep.epoch, rep.round
                snap = rep.sync()
                if "work" in snap and before != (rep.epoch, rep.round):
                    continue
                if len(snap["posts"]) < 100 and len(snap["events"]) < 300:
                    break
            pipeline.hub = gate.status()
            if rep.pipeline_mode != "running":
                pipeline.poll("Ожидание запуска")
                if args.once:
                    return
                time.sleep(10)
                continue
            if rep.work is not None:
                # Short preview bursts leave time for ML even under sustained ingestion.
                for _ in range(3 if rep.panel and not rep.work else 1):
                    if not pipeline.transfer(previews=True):
                        break
                    busy = True
                if busy:
                    synced = rep.sync()
                    if len(synced["posts"]) >= 100 or len(synced["events"]) >= 300:
                        continue
            if pipeline.hub["reason"]:
                pipeline.transfer()
                if args.once:
                    return
                time.sleep(15)
                continue
            if rep.evaluation:
                work = rep.evaluation
                try:
                    with gate.job("eval", max(1, len(work["scores"]))) as check:
                        summary, thresholds = evaluate(work, check)
                    pipeline.api(
                        "measurement",
                        count=work["count"],
                        epoch=rep.epoch,
                        summary=summary,
                        thresholds=thresholds,
                    )
                except CoolingDown:
                    pass
                except (Deferred, InterruptedError) as exc:
                    delayed(exc)
            pipeline.cleanup()
            # Between rounds fit the new heads before spending time on future media.
            fitting = rep.work is not None and not rep.panel
            if not fitting:
                busy = pipeline.transfer() or busy
            if rep.pipeline_mode != "running" or pipeline.hub["reason"]:
                if args.once:
                    return
                time.sleep(1)
                continue
            if not fitting and not busy:
                from . import reaction_ml
                try:
                    reaction_ml.cycle(rep,gate,pipeline.hub)
                except CoolingDown:
                    pass
                except (Deferred, InterruptedError) as exc:
                    delayed(exc)
                except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
                    print("reaction",type(exc).__name__,flush=True)
            round_id = (rep.round, rep.epoch, rep.visual_pairs)
            ready = []
            for recipe in cfg["recipes"]:
                if rep.pipeline_mode != "running":
                    break
                try:
                    version = cycle(rep, gate, recipe, extract)
                    if version:
                        ready.append(version)
                        if fitting:
                            pipeline.poll("Дообучение · " + recipe["id"])
                except CoolingDown:
                    continue
                except (Deferred, InterruptedError) as exc:
                    delayed(exc)
                except Exception as e:
                    if args.once or not rep.synced:
                        raise
                    print(recipe["id"], type(e).__name__, flush=True)
            if ready and (busy or now_for_backup(pipeline)):
                pipeline.backup()
            if (
                ready
                and len(ready) == len(cfg["recipes"])
                and round_id == (rep.round, rep.epoch, rep.visual_pairs)
                and not rep.panel
            ):
                rep.sync(ready=ready)
                busy = True
            if fitting and not rep.panel:
                busy = pipeline.transfer() or busy
        except Exception as e:
            if args.once:
                raise
            print("sync", type(e).__name__, flush=True)
        if args.once:
            return
        time.sleep(1 if busy else 5 if rep.work is not None else 15)


if __name__ == "__main__":
    for k in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS"):
        os.environ[k] = "4"
    main()
