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
BASE = Path(__file__).resolve().parent.parent
PROFILES = {
    p["profile_id"].split(".")[-1]: p
    for p in json.loads((BASE / "ml-hub/manifest.json").read_text())["profiles"]
}


def file_hash(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


class Replica:
    def __init__(self, root, cfg):
        self.root = Path(root)
        self.root.mkdir(exist_ok=True, parents=True)
        self.cfg = cfg
        self.round = 1
        self.epoch = None
        self.model = None
        self.history_done = False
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

    def fetch(self, path, data=None):
        url = self.cfg["url"]
        if urlsplit(url).hostname not in ["127.0.0.1", "localhost"]:
            raise ValueError("Use a loopback SSH tunnel")
        req = urllib.request.Request(
            url + "/api/worker/" + path,
            data=dump(data).encode() if data is not None else None,
            headers={"Content-Type": "application/json"},
        )
        req.add_unredirected_header("Authorization", "Bearer " + self.cfg["worker_key"])
        return urllib.request.urlopen(req, timeout=90)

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
                "epoch": self.epoch,
                "round": self.round,
            },
        ) as r:
            res = json.load(r)
        epoch = res.get("epoch", 0)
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
            for item in [] if stale else predictions:
                d.execute("INSERT OR IGNORE INTO sent VALUES(?,?)", (item["version"], item["post"]))
        self.panel = res.get("panel", [])
        self.round = res["round"]
        self.model = res.get("model")
        self.history_done = res.get("history_done", False)
        self.epoch = epoch
        if stale:
            raise Conflict("Dataset changed")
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
                p[e["kind"]] = json.loads(e["data"])
        for p in posts.values():
            review = p.get("review")
            if review and (review.get("round") or p.get("round") or self.round) >= self.round:
                p["review"] = None
        return list(posts.values())


class Gate:
    def __init__(self, hub):
        sys.path.insert(0, str(Path(hub).resolve()))
        from mlhub.sdk import Client

        self.client = Client(PROJECT, home=Path(hub) / ".local")

    @contextmanager
    def job(self, key, n):
        p = PROFILES[key]
        with self.client.job(
            p["profile_id"], p["operation"], p["version"], count=n, wait=False
        ) as attempt:
            start = time.monotonic()

            def check(done):
                attempt.progress = {"done": done, "total": n, "unit": "items"}
                if attempt.stop.is_set():
                    attempt.suspended = True
                    raise InterruptedError("ML Hub paused this batch")

            try:
                check(0)
                yield check
                attempt.report()
                check(n)
                attempt.metrics = {
                    "compute_ms": (time.monotonic() - start) * 1000,
                    "calls": 1,
                    "items": n,
                }
            finally:
                if attempt.stop.is_set():
                    attempt.suspended = True


def fit_head(x, y, w, device, check):
    import numpy as np

    if len(set(y)) < 2:
        return {"likes": x[np.array(y) == 1].tolist()}
    y = np.asarray(y, dtype="float32")
    w = np.asarray(w, dtype="float32")
    w /= np.where(y, w[y > 0].sum(), w[y == 0].sum())
    data = np.column_stack((x, np.ones(len(x), dtype="float32")))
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


def train_series(posts, features):
    pos = []
    neg = []
    for p in posts:
        labels = (p.get("review") or {}).get("groups", [])
        for i, g in enumerate(labels):
            for j, h in enumerate(labels[:i]):
                if "?" in (g, h):
                    continue
                a, b = [features[p["items"][k]["key"]] for k in [i, j]]
                (pos if g == h and g != "-" else neg).append(float(a @ b))
    if not pos or not neg:
        return 0.82
    return min(
        [i / 100 for i in range(40, 100)],
        key=lambda t: sum(x < t for x in pos) / len(pos) + sum(x >= t for x in neg) / len(neg),
    )


def samples(posts, features, kind):
    import numpy as np

    x = []
    y = []
    w = []
    used = set()
    newest = max(p["stamp"] for p in posts if p["history"] or p.get("review") or p.get("telegram"))
    for p in posts:
        votes = (p.get("review") or {}).get("votes", [])
        tg = p.get("telegram", {})
        for i, item in enumerate(p["items"]):
            if ("photo" if item["kind"] == "photo" else "video") != kind:
                continue
            key = item["key"]
            label = 1 if p["history"] else votes[i] if votes else 0
            weight = (1.15 if newest - p["stamp"] < 30 * 86400 else 1) / len(p["items"])
            if key in tg.get("keys", []) and (len(tg["keys"]) == 1 or not label):
                label = tg["vote"]
                weight /= len(tg["keys"])
            if not label or key in used:
                continue
            used.add(key)
            x.append(features[key])
            y.append(int(label > 0))
            w.append(weight)
    return np.asarray(x), y, w


def cycle(rep, gate, recipe, extract):
    import numpy as np

    posts = rep.snapshot()
    if not posts or not rep.history_done or not rep.synced:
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
            if k not in vec[name]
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
    version = (
        recipe["id"]
        + "-"
        + hashlib.sha256(dump([recipe, rep.epoch, snapshot]).encode()).hexdigest()[:12]
    )
    record = db.execute("SELECT weights FROM runs WHERE version=?", (version,)).fetchone()
    if not record:
        with gate.job("series-fit", 1):
            threshold = train_series(posts, base)
        with gate.job("fit-" + device, 2) as check:
            heads = {}
            for j, k in enumerate(("photo", "video")):
                check(j)
                x, y, w = samples(posts, features, k)
                if any(y):
                    heads[k] = fit_head(x, y, w, device, check)
        weights = {"heads": heads, "threshold": threshold}
        with db:
            db.execute("INSERT INTO runs VALUES(?,?,?)", (version, dump(recipe), dump(weights)))
    for ver, raw in db.execute(
        "SELECT version,weights FROM runs WHERE recipe=? ORDER BY rowid DESC", (dump(recipe),)
    ).fetchall():
        if ver not in {version, rep.model, *rep.panel}:
            continue
        weights = json.loads(raw)
        for p in posts:
            if (
                p["history"]
                or db.execute(
                    "SELECT 1 FROM sent WHERE version=? AND post=?", (ver, p["id"])
                ).fetchone()
            ):
                continue
            keys = [i["key"] for i in p["items"]]
            with gate.job("series-rank", len(keys)):
                groups = partition([base[k] for k in keys], weights["threshold"])
            scores = []
            with gate.job("rank-" + device, len(keys)) as check:
                for i, item in enumerate(p["items"]):
                    check(i)
                    head = weights["heads"].get("photo" if item["kind"] == "photo" else "video")
                    if not head:
                        break
                    scores.append(min(1, max(0, score_head(head, features[item["key"]], device))))
            if len(scores) == len(keys):
                rep.sync([{"post": p["id"], "version": ver, "scores": scores, "groups": groups}])

    return version


def main():
    from .vision import extract

    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default=".local/worker.json")
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    cfg = json.loads(Path(args.config).read_text(encoding="utf-8-sig"))
    gate = Gate(cfg["hub"])
    rep = Replica(cfg["archive"], cfg)
    while True:
        try:
            while True:
                snap = rep.sync()
                if len(snap["posts"]) < 100 and len(snap["events"]) < 300:
                    break
            round_id = (rep.round, rep.epoch)
            ready = []
            for recipe in cfg["recipes"]:
                try:
                    version = cycle(rep, gate, recipe, extract)
                    if version:
                        ready.append(version)
                except Exception as e:
                    if args.once or not rep.synced:
                        raise
                    print(recipe["id"], type(e).__name__, flush=True)
            if (
                ready
                and len(ready) == len(cfg["recipes"])
                and round_id == (rep.round, rep.epoch)
                and not rep.panel
            ):
                rep.sync(ready=ready)
        except Exception as e:
            if args.once:
                raise
            print("sync", type(e).__name__, flush=True)
        if args.once:
            return
        time.sleep(30)


if __name__ == "__main__":
    for k in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS"):
        os.environ[k] = "4"
    main()
