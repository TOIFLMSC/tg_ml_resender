"""Personal reaction heads. Called only under the local Hub CPU admissions."""

import json
import time

import numpy as np

from .publishing import fingerprint
from .store import dump

FEATURES = {
    "Color": ["color"],
    "CLIP": ["clip-cpu"],
    "SigLIP": ["siglip-gpu"],
    "Hybrid": ["color", "clip-cpu", "siglip-gpu", "motion-gpu", "audio-gpu"],
}


def build(db, records, colors):
    keys = {k for r in records for k in r["keys"]}
    blocks = {"color": {k: np.array(v, dtype="f") for k, v in colors.items() if k in keys and v}}
    for name in FEATURES["Hybrid"][1:]:
        blocks[name] = {
            k: np.frombuffer(v, dtype="<f4")
            for k, v in db.execute("SELECT key,vec FROM features WHERE encoder=?", (name,))
            if k in keys
        }
    return blocks


def vector(blocks, keys, layout):
    parts = []
    for name, dim in sorted(layout.items()):
        have = [blocks[name][k] for k in keys if k in blocks[name] and len(blocks[name][k]) == dim]
        if have:
            a = np.mean(have, axis=0)
            if not np.isfinite(a).all():
                return None
            if name != "color":
                a = a / max(float(np.linalg.norm(a)), 1e-6)
            parts.append(a)
        elif name.startswith(("motion", "audio")) or (name == "color" and len(layout) > 1):
            parts.append(np.zeros(dim, dtype="f"))
        else:
            return None
    return np.concatenate(parts) if parts else None


def fit(x, y):
    # Multi-label linear heads with a separate target for selecting a pair.
    x = np.asarray(x, dtype=np.float32)
    y = np.asarray(y, dtype=np.float32)
    mean = x.mean(axis=0)
    z = x - mean
    scale = max(0.01, float(np.mean((z * z).sum(axis=1))))
    # Solve in the smaller space. Centering keeps the intercept unpenalized.
    bias = y.mean(axis=0)
    if len(x) < x.shape[1]:
        kernel = z @ z.T
        kernel.flat[:: len(kernel) + 1] += scale * 0.35
        w = z.T @ np.linalg.solve(kernel, y - bias)
    else:
        kernel = z.T @ z
        kernel.flat[:: len(kernel) + 1] += scale * 0.35
        w = np.linalg.solve(kernel, z.T @ (y - bias))
    return {"w": w.tolist(), "b": (bias - mean @ w).tolist(), "pairs": int(y[:, -1].sum()) >= 5}


def predict(head, x, vocab, cap=2):
    if x is None or not head:
        return []
    scores = x @ np.asarray(head["w"], dtype="f") + head["b"]
    idx = np.argsort(-scores[:-1])
    if scores[idx[0]] < 0.15:
        return []
    count = 2 if cap == 2 and head["pairs"] and scores[-1] >= 0.55 else 1
    return [vocab[i] for i in idx[:count] if scores[i] >= 0.15]


def metrics(pairs, vocab):
    n = len(pairs)

    def f1(k):
        den = sum((k in a) + (k in b) for a, b in pairs)
        return 2 * sum(k in a and k in b for a, b in pairs) / den if den else 0

    def percent(num, den):
        return round(100 * num / den, 1) if den else None

    return {
        "n": n,
        "top1": percent(sum(bool(b) and b[0] in a for a, b in pairs), n),
        "exact": percent(sum(set(a) == set(b) for a, b in pairs), n),
        "coverage": percent(sum(bool(b) for _, b in pairs), n),
        "recall": percent(
            sum(len(set(a) & set(b)) for a, b in pairs), sum(len(a) for a, _ in pairs)
        ),
        "macro": percent(sum(f1(k) for k in vocab), len(vocab)),
        "second": percent(
            sum(len(b) > 1 and b[1] in a for a, b in pairs), sum(len(b) > 1 for a, b in pairs)
        ),
    }


def split(records):
    # A post corrected later belongs wholly to the newer period.
    latest = {tuple(r["keys"]): r for r in records}
    ordered = sorted(latest.values(), key=lambda r: r["stamp"])
    test = ordered[int(0.8 * len(ordered)) :]
    keys = {k for r in test for k in r["keys"]}
    posts = {r["post"] for r in test}
    train = [
        r
        for r in ordered[: len(ordered) - len(test)]
        if r["post"] not in posts and not keys.intersection(r["keys"])
    ]
    return train, test


def train(rep, work, check):
    train_rows, test = split(work["labels"])
    blocks = build(rep.db, train_rows + test, work["colors"])
    vocab = work["icons"]
    heads = {}
    report = {}
    for index, (name, names) in enumerate(FEATURES.items()):
        check(index)
        layout = {n: len(next(iter(blocks[n].values()))) for n in names if blocks[n]}
        if any(n not in layout for n in names if n in ("clip-cpu", "siglip-gpu")):
            continue

        def examples(rows, layout=layout):
            for r in rows:
                a = vector(blocks, r["keys"], layout)
                if a is not None and set(r["icons"]) <= set(vocab):
                    yield a, r["icons"]

        samples = list(examples(train_rows))
        if len(samples) < 10 or len({tuple(a) for _, a in samples}) < 2:
            report[name] = {"n": 0, "train": len(samples)}
            continue
        head = fit(
            [x for x, _ in samples], [[k in a for k in vocab] + [len(a) > 1] for _, a in samples]
        )
        pairs = [(a, predict(head, x, vocab, work["cap"])) for x, a in examples(test)]
        report[name] = {"train": len(samples), **metrics(pairs, vocab)}
        samples.extend(examples(test))
        final = fit(
            [x for x, _ in samples], [[k in a for k in vocab] + [len(a) > 1] for _, a in samples]
        )
        heads[name] = {**final, "layout": layout}
    return {"heads": heads, "report": report}


def rank(rep, work, head, check):
    blocks = build(rep.db, work["work"], work["colors"])
    results = []
    for i, r in enumerate(work["work"]):
        check(i)
        x = vector(blocks, r["keys"], head["layout"])
        values = predict(head, x, work["icons"], work["cap"])
        results.append({"keys": r["keys"], "rev": r["rev"], "icons": values})
    return results


def cycle(rep, gate, hub):
    if getattr(rep, "next_reaction", 0) > time.monotonic():
        return
    rep.next_reaction = time.monotonic() + 30
    pending = hub.get("pending", [])
    if hub.get("reason") or "reaction-fit" in pending or "reaction-rank" in pending:
        return
    cache = getattr(rep, "reaction_data", {})

    def exchange(body):
        with rep.fetch("reactions", body) as response:
            return json.load(response)

    work = exchange({"dataset": cache.get("dataset")})
    if not work or not work.get("icons"):
        return
    if "labels" in work:
        cache = rep.reaction_data = {k: work[k] for k in ("dataset", "labels", "colors")}
    work = {**cache, **work}
    work["colors"] = {**cache["colors"], **work.get("recent_colors", {})}
    revision = fingerprint(["reaction-v1", work["dataset"], work["icons"], work["cap"]])
    db = rep.db
    db.execute("CREATE TABLE IF NOT EXISTS reaction_runs(rev TEXT PRIMARY KEY,weights TEXT)")
    row = db.execute("SELECT weights FROM reaction_runs WHERE rev=?", (revision,)).fetchone()
    if not row:
        with gate.job("reaction-fit", 4) as check:
            result = train(rep, work, check)
            check(4)
            with db:
                db.execute(
                    "INSERT OR REPLACE INTO reaction_runs VALUES(?,?)", (revision, dump(result))
                )
    else:
        result = json.loads(row[0])
    head = result["heads"].get(work["model"])
    publish = {
        "save": True,
        "stamp": work["stamp"],
        "report": {**result["report"], "version": revision[:12]},
    }
    if head and work["work"]:
        with gate.job("reaction-rank", len(work["work"])) as check:
            publish["results"] = rank(rep, work, head, check)
            check(len(work["work"]))
        rep.next_reaction = time.monotonic() + 1
    if "results" in publish or getattr(rep, "reported", None) != revision:
        exchange(publish)
        rep.reported = revision
