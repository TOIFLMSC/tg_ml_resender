"""Personal reaction heads. Called only under the local Hub CPU admissions."""

import importlib
import json
import time

import numpy as np

from . import reaction_learning as learning
from .publishing import fingerprint
from .store import dump

RECIPE = "reaction-v2"
FEATURES = {
    "Color": ["color"],
    "CLIP": ["clip-cpu"],
    "SigLIP": ["siglip-gpu"],
    "Hybrid": ["color", "clip-cpu", "siglip-gpu", "motion-gpu", "audio-gpu"],
}


def gpu_hooks():
    try:
        return importlib.import_module(".gpu_resident", __package__)
    except ModuleNotFoundError as exc:
        if exc.name != f"{__package__}.gpu_resident":
            raise
        return None


def blocked_heads(db, cfg):
    gpu = gpu_hooks()
    blocked = set()
    if gpu is not None:
        for name in gpu.GPU_EMBED.intersection(FEATURES["Hybrid"]):
            try:
                gpu.cache_pin(db, cfg, name)
            except gpu.CacheConflict:
                blocked.update(head for head, inputs in FEATURES.items() if name in inputs)
    return blocked


def build(db, records, colors, cfg=None, *, names=None):
    gpu = gpu_hooks()
    keys = {k for r in records for k in r["keys"]}
    blocks = {"color": {k: np.array(v, dtype="f") for k, v in colors.items() if k in keys and v}}
    for name in FEATURES["Hybrid"][1:]:
        if names is not None and name not in names:
            continue
        if gpu is not None and name in gpu.GPU_EMBED:
            gpu.cache_pin(db, cfg or {}, name)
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
            if not np.isfinite(a).all() or not a.size:
                return None
            if name != "color":
                a = a / max(float(np.linalg.norm(a)), 1e-6)
            parts.append(a)
        elif name.startswith(("motion", "audio")) or (name == "color" and len(layout) > 1):
            parts.append(np.zeros(dim, dtype="f"))
        else:
            return None
    return np.concatenate(parts) if parts else None


def examples(blocks, rows, names):
    keys = {k for r in rows for k in r["keys"]}
    layout = {}
    for name in names:
        dim = next((len(v) for k, v in blocks[name].items() if k in keys and v.size), None)
        if dim:
            layout[name] = dim
        elif name in ("clip-cpu", "siglip-gpu"):
            return {}, []
    return layout, samples(blocks, rows, layout)


def samples(blocks, rows, layout):
    result = []
    for row in rows:
        x = vector(blocks, row["keys"], layout)
        if x is not None:
            result.append((x, row))
    return result


def train(rep, work, check, blocked=None):
    cfg = getattr(rep, "cfg", {})
    if blocked is None:
        blocked = blocked_heads(rep.db, cfg)
    inputs = {n for head, names in FEATURES.items() if head not in blocked for n in names}
    vocab = work["icons"]
    rows = [r for r in work["labels"] if r.get("keys") and "stamp" in r and "post" in r]
    train_rows, test = learning.split(rows)
    train_rows = [r for r in train_rows if set(r["icons"]).issubset(vocab)]
    test = [r for r in test if set(r["icons"]).issubset(vocab)]
    past, validation = learning.split(train_rows)
    blocks = build(rep.db, train_rows + test, work["colors"], cfg, names=inputs)
    heads, report = {}, {}
    for index, (name, names) in enumerate(FEATURES.items()):
        check(index)
        if name in blocked:
            continue
        layout, training = examples(blocks, train_rows, names)
        stats = report[name] = {"train": len(training), **learning.metrics([], vocab)}
        if len(training) < learning.MIN_TRAIN:
            continue
        inner_layout, inner = examples(blocks, past, names)
        days, comparison = learning.choose_decay(
            inner,
            samples(blocks, validation, inner_layout),
            vocab,
            work["cap"],
            lambda index=index: check(index),
        )
        check(index)
        head = learning.learn(training, vocab, days)
        held_out = samples(blocks, test, layout)
        stats.update(
            learning.evaluate(head, held_out, vocab, work["cap"]),
            decay_days=days,
            validation=comparison,
            support=dict(zip(vocab, head["support"], strict=True)),
        )
        check(index)
        final_layout, final = examples(blocks, train_rows + test, names)
        fitted = learning.learn(final, vocab, days)
        heads[name] = {
            **fitted,
            "w": fitted["w"].tolist(),
            "b": fitted["b"].tolist(),
            "layout": final_layout,
        }
    return {"recipe": RECIPE, "heads": heads, "report": report}


def rank(rep, work, head, check):
    blocks = build(
        rep.db, work["work"], work["colors"], getattr(rep, "cfg", {}), names=head["layout"]
    )
    results = []
    weights = np.asarray(head["w"])
    for i, r in enumerate(work["work"]):
        check(i)
        x = vector(blocks, r["keys"], head["layout"])
        if x is None:
            # v1 ignores the cursor and only advances after saving a stamp.
            # Omit top3 so a missing vector cannot count as a confirmed forecast.
            if work.get("protocol", 1) == 1:
                results.append({"keys": r["keys"], "rev": r["rev"], "icons": []})
            continue
        values, top = learning.recommend(head, x @ weights + head["b"], work["icons"], work["cap"])
        results.append({"keys": r["keys"], "rev": r["rev"], "icons": values, "top3": top})
    return results


def revision_for(db, work):
    # A label can arrive before its local embeddings. Only changes to features
    # used by this dataset should invalidate the cached fit.
    keys = {k for row in work["labels"] for k in row["keys"]}
    features = [
        (key, name, rowid)
        for rowid, key, name in db.execute("SELECT rowid,key,encoder FROM features ORDER BY rowid")
        if key in keys and name in FEATURES["Hybrid"]
    ]
    colors = {k: value for k, value in work["colors"].items() if k in keys}
    inputs = [RECIPE, work["dataset"], work["icons"], work["cap"], colors, features]
    # Older reaction-v2 fits ignored both companions on triples.
    if any(len(row.get("icons", ())) == 3 for row in work["labels"]):
        inputs.append("triple-companions-v1")
    return fingerprint(inputs)


def cycle(rep, gate, hub):
    if getattr(rep, "next_reaction", 0) > time.monotonic():
        return
    rep.next_reaction = time.monotonic() + 30
    pending = hub.get("pending", [])
    if hub.get("reason") or "reaction-fit" in pending or "reaction-rank" in pending:
        return
    cache = getattr(rep, "reaction_data", {})

    def exchange(body):
        with rep.fetch("reactions", {"protocol": 2, **body}) as response:
            return json.load(response)

    after, version = getattr(rep, "reaction_cursor", (None, None))
    work = exchange({"dataset": cache.get("dataset"), "after": after, "version": version})
    if not work or "icons" not in work:
        return
    changed = cache.get("dataset") != work["dataset"]
    if changed:
        rep.reaction_cursor = (None, None)
    if "labels" in work:
        cache = rep.reaction_data = {
            "dataset": work["dataset"],
            "labels": work["labels"],
            "colors": work.get("colors", {}),
        }
    if not cache or cache["dataset"] != work["dataset"]:
        rep.reaction_data = {}
        return
    work = {**cache, **work}
    db = rep.db
    blocked = blocked_heads(db, getattr(rep, "cfg", {}))
    revision = revision_for(db, work)
    signature = (revision, frozenset(blocked))
    partial = getattr(rep, "partial_reactions", None)
    if partial is not None and (not blocked or partial[0] != signature):
        rep.partial_reactions = partial = None
    db.execute("CREATE TABLE IF NOT EXISTS reaction_runs(rev TEXT PRIMARY KEY,weights TEXT)")
    row = db.execute("SELECT weights FROM reaction_runs WHERE rev=?", (revision,)).fetchone()
    result = json.loads(row[0]) if row else None
    if partial is not None:
        result = partial[1]
    elif not result or result.get("recipe") != RECIPE:
        with gate.job("reaction-fit", 4) as check:
            result = train(rep, work, check, blocked)
            check(4)
            if blocked:
                rep.partial_reactions = (signature, result)
            else:
                with db:
                    db.execute(
                        "INSERT OR REPLACE INTO reaction_runs VALUES(?,?)", (revision, dump(result))
                    )
    for name in blocked:
        result["heads"].pop(name, None)
        result["report"].pop(name, None)
    head = result["heads"].get(work["model"])
    publish = {
        "save": True,
        "stamp": work["stamp"],
        "report": {**result["report"], "version": revision[:12]},
    }
    cursor = None
    if head and work["work"]:
        work["colors"] = {**cache["colors"], **work.get("recent_colors", {})}
        with gate.job("reaction-rank", len(work["work"])) as check:
            results = rank(rep, work, head, check)
            check(len(work["work"]))
        # Advance past missing vectors as well. An empty batch keeps the normal
        # poll delay. Restart an old cursor on a new set of decisions.
        if not changed or after is None:
            cursor = work["work"][-1]["keys"]
        if results:
            publish["results"] = results
    if "results" in publish or getattr(rep, "reported", None) != signature:
        reply = exchange(publish)
        if not reply.get("ok"):
            return
        rep.reported = signature
    rep.reaction_cursor = (cursor, revision[:12] if head else None)
    if "results" in publish:
        rep.next_reaction = time.monotonic() + 1
