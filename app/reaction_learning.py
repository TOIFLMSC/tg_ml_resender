"""Weighted personal reaction preferences. Inputs are local, admitted feature vectors."""

from collections import Counter

import numpy as np

ORIGIN_WEIGHT = {"manual": 1.5, "confirmed": 0.7, "history": 0.5}
HALF_LIVES = (0, 30, 90)
MIN_TRAIN = 10


def origin(row):
    return row.get("origin") or ("manual" if "prediction" in row else "history")


def split(records):
    """Keep only the latest decision per media set and isolate the newest 20%."""
    latest = {}
    for row in sorted(records, key=lambda r: r["stamp"]):
        latest[frozenset(row["keys"])] = row
    ordered = sorted(latest.values(), key=lambda r: r["stamp"])
    cut = int(0.8 * len(ordered))
    # Equal timestamps do not establish an ordering between decisions.
    while cut and ordered[cut - 1]["stamp"] == ordered[cut]["stamp"]:
        cut -= 1
    test = ordered[cut:]
    keys = {k for row in test for k in row["keys"]}
    posts = {row["post"] for row in test}
    train = [
        row
        for row in ordered[:cut]
        if row["post"] not in posts and not keys.intersection(row["keys"])
    ]
    return train, test


def weights(rows, days):
    newest = max(row["stamp"] for row in rows)
    values = np.array([ORIGIN_WEIGHT[origin(row)] for row in rows])
    if days:
        ages = np.array([newest - row["stamp"] for row in rows])
        values *= np.exp2(-ages / (days * 86400))
    return values


def targets(rows, vocab):
    """Fit primary, companion, no reaction and pair decisions in one solve."""
    size = len(vocab)
    ids = {icon: i for i, icon in enumerate(vocab)}
    y = np.zeros((len(rows), 2 * size + 2))
    for i, row in enumerate(rows):
        icons = row["icons"]
        y[i, -2] = not icons
        y[i, -1] = len(icons) >= 2
        if icons:
            y[i, ids[icons[0]]] = 1
        # A manual triple shares the single companion slot before class balancing.
        for icon in icons[1:]:
            y[i, size + ids[icon]] = 1 / (len(icons) - 1)

    # A replacement constrains the difference between the two scores. Apply
    # equal and opposite adjustments only to the changed positions.
    for i, row in enumerate(rows):
        if origin(row) != "manual" or row.get("predicted") is not True:
            continue
        prediction = row.get("prediction") or []
        old = set(prediction) & ids.keys()
        chosen = set(row["icons"])
        removed, added = old - chosen, chosen - old
        if not removed or not added:
            continue
        for icon in removed:
            offset = size if icon in prediction[1:] else 0
            y[i, offset + ids[icon]] -= 0.5 / len(removed)
        for icon in added:
            offset = size if icon in row["icons"][1:] else 0
            y[i, offset + ids[icon]] += 0.5 / len(added)

    # Bound the rare-class boost so a single decision cannot dominate a head.
    counts = Counter(icon for row in rows for icon in row["icons"])
    support = np.array([counts[k] for k in vocab])
    boost = np.minimum(2, np.sqrt(max(1, support.max(initial=0)) / np.maximum(support, 1)))
    y[:, :size] *= boost
    y[:, size : 2 * size] *= boost
    return y, support


def fit(x, y, weight):
    """Weighted ridge with an unpenalized intercept, solving in the smaller space."""
    x = np.asarray(x, dtype=np.float64)
    mean = np.average(x, axis=0, weights=weight)
    bias = np.average(y, axis=0, weights=weight)
    root = np.sqrt(weight / weight.mean())[:, None]
    z = (x - mean) * root
    targets = (y - bias) * root
    scale = max(0.01, float(np.mean((z * z).sum(axis=1))))
    if len(x) < x.shape[1]:
        kernel = z @ z.T
        kernel.flat[:: len(kernel) + 1] += scale * 0.35
        w = z.T @ np.linalg.solve(kernel, targets)
    else:
        kernel = z.T @ z
        kernel.flat[:: len(kernel) + 1] += scale * 0.35
        w = np.linalg.solve(kernel, z.T @ targets)
    return {"w": w, "b": bias - mean @ w}


def learn(samples, vocab, days):
    x, rows = zip(*samples, strict=True)
    weight = weights(rows, days)
    y, support = targets(rows, vocab)
    ids = {icon: i for i, icon in enumerate(vocab)}
    pairs = np.zeros((len(vocab), len(vocab)))
    for row, value in zip(rows, weight, strict=True):
        icons = row["icons"]
        if len(icons) < 2:
            continue
        a = ids[icons[0]]
        share = value / (len(icons) - 1)
        for icon in icons[1:]:
            b = ids[icon]
            pairs[a, b] += share
            pairs[b, a] += share
    # Shrink compatibility estimates for pairs seen only once.
    compatibility = pairs / (1 + pairs.sum(axis=1, keepdims=True))
    return {
        **fit(x, y, weight),
        "support": support.tolist(),
        "compatibility": compatibility.tolist(),
    }


def recommend(head, scores, vocab, cap):
    size = len(vocab)
    primary, secondary = scores[:size], scores[size : 2 * size]
    available = np.flatnonzero(head["support"])
    if not len(available):
        return [], []
    first = max(available, key=primary.__getitem__)
    compatibility = np.asarray(head["compatibility"][first])
    companion = secondary + primary * 0.25 + compatibility
    others = sorted(
        (i for i in available if i != first),
        key=lambda i: max(primary[i], companion[i]),
        reverse=True,
    )
    top = [first, *others[:2]]
    selected = []
    if scores[-2] < 0.5:
        selected.append(first)
        if cap >= 2 and scores[-1] >= 0.5 and compatibility.any():
            second = int(np.argmax(np.where(compatibility > 0, companion, -np.inf)))
            selected.append(second)
            top = [first, second, *[i for i in others if i != second][:1]]
    return [vocab[i] for i in selected], [vocab[i] for i in top]


def metrics(results, vocab):
    n = len(results)

    def percent(num, den):
        return round(100 * num / den, 1) if den else None

    def f1(k):
        den = sum((k in a) + (k in b) for a, b, _ in results)
        return 2 * sum(k in a and k in b for a, b, _ in results) / den if den else 0

    custom = {k for k in vocab if k.startswith("custom:")}
    custom_results = [
        (set(a) & custom, set(b) & custom)
        for a, b, _ in results
        if custom.intersection(a) or custom.intersection(b)
    ]
    return {
        "n": n,
        "top1": percent(sum(bool(b) and b[0] in a for a, b, _ in results), n),
        "top3": percent(
            sum(bool(set(a).intersection(top)) for a, _, top in results),
            sum(bool(a) for a, _, _ in results),
        ),
        "exact": percent(sum(set(a) == set(b) for a, b, _ in results), n),
        "coverage": percent(sum(bool(b) for _, b, _ in results), n),
        "recall": percent(
            sum(len(set(a) & set(b)) for a, b, _ in results), sum(len(a) for a, _, _ in results)
        ),
        "macro": percent(sum(f1(k) for k in vocab), len(vocab)) if n else None,
        "second": percent(
            sum(len(b) > 1 and b[1] in a for a, b, _ in results),
            sum(len(b) > 1 for _, b, _ in results),
        ),
        "custom_n": len(custom_results),
        "custom_exact": percent(sum(a == b for a, b in custom_results), len(custom_results)),
    }


def evaluate(head, samples, vocab, cap):
    if not samples:
        return metrics([], vocab)
    x, rows = zip(*samples, strict=True)
    scores = np.asarray(x) @ head["w"] + head["b"]
    return metrics(
        [
            (row["icons"], *recommend(head, score, vocab, cap))
            for row, score in zip(rows, scores, strict=True)
        ],
        vocab,
    )


def choose_decay(past, validation, vocab, cap, check):
    if len(past) < MIN_TRAIN or not validation:
        return 0, {}
    comparison = {}
    for days in HALF_LIVES:
        check()
        head = learn(past, vocab, days)
        comparison[str(days)] = evaluate(head, validation, vocab, cap)

    # Prefer the simpler baseline on ties. Only the inner validation period
    # determines the recipe. The outer test is evaluated once afterwards.
    def accuracy(days):
        result = comparison[str(days)]
        return result["exact"], result["top3"] or 0

    return max(HALF_LIVES, key=accuracy), comparison
