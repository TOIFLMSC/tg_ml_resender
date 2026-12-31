"""Owner decisions, independent of the local worker's offline evaluation.

Exchange v2: protocol=2 on both requests. Each label has keys, post, stamp,
icons and origin (history/manual/confirmed). Decisions carry prediction and
predicted, plus model, version and top3 when known. An explicit manual []
is a target. Only the latest decision per set of attachments is exported.
Attachment order within a label is the order used for the actual decision.
Reading work accepts after (last ordered keys) and version (current head).
An empty v2 forecast is a decision only with both a valid top3 and version.

publishing.status.feedback: {all, "25", "50", "100"} in decision order.
Each window has n (reliable forecasts), manual, confirmed, legacy (unknown
provenance), unpredicted, top1, top3, exact, unchanged, second, top3_n,
second_n, custom {n, exact}, icons {id: {predicted, selected, kept}},
matrix {removed_id: {added_id: count}}. Rates are percentages or null.
Top1 requires a proposed icon, top3 requires a nonempty final selection.
Top1/3 count any selected hit, exact compares sets, unchanged counts
confirmations, second measures retention of the second proposed icon.
Custom exact compares only custom IDs on decisions involving custom icons.
The empty string denotes an addition or removal without a replacement.
"""

import json
import time
from collections import Counter, defaultdict
from itertools import zip_longest

from .store import Conflict, dump


def manual(before, icons):
    """Keep the first forecast through repeated edits, including an explicit clear."""
    choice = {"origin": "manual", "icons": icons}
    if before.get("origin") == "model":
        choice["prediction"] = before["icons"]
        choice["predicted"] = bool(before["icons"] or (before.get("version") and before.get("top3")))
    else:
        choice["prediction"] = before.get("prediction", [])
        if "predicted" in before or not choice["prediction"]:
            choice["predicted"] = before.get("predicted", False)
    for key in ("model", "version", "top3"):
        if key in before:
            choice[key] = before[key]
    return choice


def decision(post, items, choice, stamp):
    origin = choice.get("origin")
    if origin not in ("manual", "model", "confirmed") or not items:
        return None
    value = manual(choice, choice["icons"])
    if origin in ("model", "confirmed"):
        if not reliable(value):
            return None
        value["origin"] = "confirmed"
    return {**value, "keys": [i["key"] for i in items], "post": post, "stamp": stamp}


def decisions(s):
    """Events remain append-only. The latest decision wins per exact composition."""
    latest = {}
    for raw, stamp in s.db.execute(
        """SELECT e.data,e.stamp FROM events e JOIN posts p ON e.post=p.id
        WHERE e.kind IN ('reaction-label','reaction-confirmation','reaction-recovered')
        AND p.invalid=0
        ORDER BY e.id"""
    ):
        row = json.loads(raw)
        row.setdefault("origin", "manual")
        row.setdefault("stamp", stamp)
        keys = frozenset(row["keys"])
        previous = latest.get(keys)
        if previous is None or row["stamp"] >= previous["stamp"]:
            latest.pop(keys, None)
            latest[keys] = row
    return sorted(latest.values(), key=lambda row: row["stamp"])


def insert(s, kind, row):
    s.db.execute(
        "INSERT INTO events(post,kind,data,stamp) VALUES(?,?,?,?)",
        (row["post"], kind, dump(row), row["stamp"]),
    )


def pin(s, row, *, recovering=False):
    """Protect a returned composition even for the old worker, which rewrites model choices."""
    from . import publishing

    items = [{"key": key} for key in row["keys"]]
    current = publishing.choices(s, items)
    choice = {k: v for k, v in row.items() if k not in ("keys", "post", "stamp")}
    if recovering:
        from .reactions import allowed

        # A legacy card may have replaced the archived prediction before it was withdrawn.
        if current["origin"] == "unavailable":
            previous = current.get("previous")
            if previous is None or set(previous) == set(choice["icons"]):
                return False
        try:
            allowed(s, choice["icons"])
        except Conflict:
            choice = {
                **manual(choice, []),
                "origin": "unavailable",
                "previous": choice["icons"],
            }
    if current != {**choice, "rev": current["rev"]}:
        choice["rev"] = current["rev"] + 1
        s.put("choice:" + publishing.signature(items), choice)
    return choice["origin"] != "unavailable"


def record(s, post, items, choice):
    """A manual archive choice carried unchanged to Telegram counts once."""
    row = decision(post, items, choice, int(time.time()))
    if row is None:
        return
    pin(s, row)
    keys = frozenset(row["keys"])
    old = next((r for r in decisions(s) if frozenset(r["keys"]) == keys), None)
    if old and old == {**row, "stamp": old["stamp"]}:
        return
    kind = "reaction-confirmation" if row["origin"] == "confirmed" else "reaction-label"
    insert(s, kind, row)


def telegram_times(s):
    """A Telegram vote identifies a selection, not a particular offer."""
    times = defaultdict(list)
    for post, raw, stamp in s.db.execute(
        "SELECT post,data,stamp FROM events WHERE kind='telegram'"
    ):
        data = json.loads(raw)
        keys = [k for k, vote in data.get("votes", {}).items() if vote == 1]
        if data.get("vote") == 1:
            keys = data.get("keys", [])
        if keys:
            times[post, frozenset(keys)].append(stamp)
    return times


def recover(s, *, returning=None):
    """Recover only positive decisions from immutable offer selections, never current choices.

    Separate event kinds let a rolled-back server keep its original
    manual-only feed. No offer, receipt, queue or Telegram job is rewritten.
    """
    existing = decisions(s)
    previous = {frozenset(r["keys"]) for r in existing}
    for row in existing:
        pin(s, row, recovering=True)
    telegram = telegram_times(s)
    approved = {
        (post, oid): stamp
        for post, oid, stamp in s.db.execute(
            """SELECT post,json_extract(data,'$.offer'),stamp FROM events
            WHERE kind='publication' AND json_extract(data,'$.vote')=1 ORDER BY id"""
        )
    }
    for oid, post, items, raw, state, updated in s.db.execute(
        """SELECT o.id,o.post,o.items,o.payload,o.state,o.updated
        FROM offers o JOIN posts p ON p.id=o.post
        WHERE o.vote=1 AND p.invalid=0
        AND (o.state IN ('approved','sent') OR (o.state='cancelled' AND o.id=?))
        ORDER BY o.updated,o.rowid""",
        (returning,),
    ):
        payload = json.loads(raw)
        choice = payload.get("choice", {})
        if payload.get("route") != s.route:
            continue
        items = json.loads(items)
        keys = frozenset(i["key"] for i in items)
        if keys in previous:
            continue
        stamp = approved.get((post, oid))
        times = telegram.get((post, keys), [])
        if stamp is None and len(times) == 1:
            stamp = times[0]
        if stamp is None and not times and state == "approved":
            stamp = updated
        if type(stamp) is not int:
            continue
        row = decision(post, items, choice, stamp)
        if row and pin(s, row, recovering=True):
            insert(s, "reaction-recovered", row)
            previous.add(keys)


def reliable(row):
    return row.get("predicted") is True and bool(
        row.get("prediction") or (row.get("top3") and row.get("version"))
    )


def analytics(rows):
    forecasts = [r for r in rows if reliable(r)]
    n = len(forecasts)
    counts = Counter()
    icons = defaultdict(Counter)
    matrix = defaultdict(Counter)
    for row in forecasts:
        prediction, selected = row["prediction"], row["icons"]
        proposed, final = set(prediction), set(selected)
        if prediction:
            counts["top1_n"] += 1
            counts["top1"] += prediction[0] in final
        counts["exact"] += proposed == final
        counts["confirmed"] += row["origin"] == "confirmed"
        if row.get("top3") and final:
            counts["top3_n"] += 1
            counts["top3"] += not final.isdisjoint(row["top3"])
        if len(prediction) == 2:
            counts["second_n"] += 1
            counts["second"] += prediction[1] in final
        custom = {v for v in proposed | final if v.startswith("custom:")}
        if custom:
            counts["custom_n"] += 1
            counts["custom"] += proposed & custom == final & custom
        for icon in proposed | final:
            icons[icon]["predicted"] += icon in proposed
            icons[icon]["selected"] += icon in final
            icons[icon]["kept"] += icon in proposed & final
        removed = [v for v in prediction if v not in final]
        added = [v for v in selected if v not in proposed]
        for source, target in zip_longest(removed, added, fillvalue=""):
            matrix[source][target] += 1

    def percent(key, total):
        return round(100 * counts[key] / total, 1) if total else None

    legacy = sum("predicted" not in r for r in rows)
    return {
        "n": n,
        "manual": n - counts["confirmed"],
        "confirmed": counts["confirmed"],
        "legacy": legacy,
        "unpredicted": len(rows) - n - legacy,
        "top1": percent("top1", counts["top1_n"]),
        "top1_n": counts["top1_n"],
        "top3": percent("top3", counts["top3_n"]),
        "top3_n": counts["top3_n"],
        "exact": percent("exact", n),
        "unchanged": percent("confirmed", n),
        "second": percent("second", counts["second_n"]),
        "second_n": counts["second_n"],
        "custom": {"n": counts["custom_n"], "exact": percent("custom", counts["custom_n"])},
        "icons": dict(icons),
        "matrix": dict(matrix),
    }


def status(s):
    rows = decisions(s)
    return {"all": analytics(rows), **{str(n): analytics(rows[-n:]) for n in (25, 50, 100)}}
