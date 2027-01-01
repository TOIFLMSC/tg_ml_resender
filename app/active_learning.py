"""Opt-in parallel review. The worker sees requests for forecasts, never votes or strata.

Integration contract:
* Use active_learning on the server only. Change it between rounds, before issuing a deck.
  Call parallel.refresh inside the caller's transaction after a panel, preview or forecast
  changes and on owner state polls (the deadline must work even when the PC stops polling).
* The existing lineup is the only authorized review deck. Do not publish labels or close
  a short round automatically. For an explicit early close, use finish_round(early=True)
  after verifying the round, that the deck is exhausted and that all votes are sealed.
* Read active:<round> after closure for the control report. It maps post IDs to strata,
  including "control". Intersect with valid reviewed posts and the archived panel.
  active_pool:<round> is transient scheduling state, not a report or a training input.
* ranked:<epoch> maps every candidate considered by select to its first ranking round.
  A later ordinary round containing any of those posts is not an independent trial.
"""

import json
import random
import time
from collections import Counter

# Reserve the unbiased sample before ranking the remaining posts.
SHARES = {"control": 10, "disagreement": 15, "border": 10, "video": 10, "album": 5}
WAIT_SECONDS = 30


def quotas(size):
    """Largest remainder apportionment, with ties in the declared order."""
    total = sum(SHARES.values())
    counts = {name: size * share // total for name, share in SHARES.items()}
    order = sorted(SHARES, key=lambda name: -(size * SHARES[name] % total))
    for name in order[: size - sum(counts.values())]:
        counts[name] += 1
    return counts


def select(ready, size, threshold, seed, previous, *, ranked=()):
    """Choose each post once. Score only panel predictions, never prior ratings."""
    seats = min(size - len(previous), len(ready))
    counts = quotas(len(previous) + seats)
    used = Counter(previous.values())
    order = list(ready)
    rng = random.Random(seed)
    rng.shuffle(order)
    chosen = {}

    def take(category, candidates):
        required = max(0, counts[category] - used[category])
        for post in candidates:
            if not required or len(chosen) >= seats:
                break
            if post not in chosen:
                chosen[post] = category
                required -= 1

    take("control", (post for post in order if post not in ranked))
    spread, border, potential = {}, {}, {}
    moving = []
    for post in order:
        items, predictions = ready[post]
        columns = list(zip(*predictions, strict=True))
        means = [sum(scores) / len(scores) for scores in columns]
        spread[post] = max(max(scores) - min(scores) for scores in columns)
        border[post] = min(abs(score - threshold) for score in means)
        if any(item["kind"] != "photo" for item in items):
            moving.append(post)
        elif len(items) > 1 and max(means) >= threshold:
            potential[post] = max(means)

    # Reserve scarce formats before the unrestricted score-based strata.
    take("video", moving)
    take("album", sorted(potential, key=potential.get, reverse=True))
    take("disagreement", sorted((p for p in order if spread[p] > 0),
                                key=spread.get, reverse=True))
    take("border", sorted(order, key=border.get))
    for post in order:
        if len(chosen) >= seats:
            break
        chosen.setdefault(post, "extra")
    order = list(chosen)
    rng.shuffle(order)
    return {post: chosen[post] for post in order}


def pool_key(store):
    return f"active_pool:{store.get('round', 1)}"


def forecasts(store, pool, panel, items):
    """A missing, non-blind or malformed forecast cannot count towards completeness."""
    forecasts = {post: {} for post in pool}
    for post, version, raw in store.db.execute(
        """SELECT post,version,scores FROM predictions WHERE blind=1
           AND post IN (SELECT value FROM json_each(?))
           AND version IN (SELECT value FROM json_each(?))""",
        (json.dumps(pool), json.dumps(panel)),
    ):
        scores = json.loads(raw)
        if len(scores) == len(items[post]):
            forecasts[post][version] = scores
    return {
        post: (items[post], [scores[v] for v in panel])
        for post, scores in forecasts.items()
        if len(scores) == len(panel)
    }


def deck(store, order, items, remaining, positions=None):
    """Keep issued cards immutable. Freeze the pool until a cohort can be drawn."""
    number = store.get("round", 1)
    key = f"active:{number}"
    panel = store.get("panel", [])
    saved = store.get(pool_key(store), {})
    chosen = store.get(key, {})
    lineup = [p for p in store.get("lineup", []) if p in order][:remaining]
    for post in lineup:
        # A deck already issued by an older server must remain reviewable.
        chosen.setdefault(post, "issued")
    if not panel or len(set(panel)) != len(panel):
        if saved:
            store.put(pool_key(store), {})
        return []

    previous = saved
    if saved.get("panel") != panel or saved.get("epoch") != store.get("epoch", 0):
        saved = {}
    size = store.flow.limits["round_posts"]
    # A lost preview or invalidated post must not permanently consume a seat.
    held = {row[0] for row in store.db.execute(
        "SELECT id FROM posts WHERE round=? AND invalid=0 AND review IS NOT NULL", (number,)
    )}
    chosen = {post: category for post, category in chosen.items()
              if post in held or post in lineup}
    for post in held:
        chosen.setdefault(post, "issued")
    slots = remaining - len(lineup)
    # window() puts the previous pool first and removes duplicate media.
    limit = max(size, min(200, size * 3))
    pool = [p for p in order if p not in chosen][:limit] if slots else []
    ready = forecasts(store, pool, panel, items)
    if positions:
        ready = {
            post: ([album[i] for i in positions[post]],
                   [[scores[i] for i in positions[post]] for scores in predictions])
            for post, (album, predictions) in ready.items()
        }
    now = int(time.time())
    deadline = saved.get("deadline", now + WAIT_SECONDS)
    if slots and ready and (len(ready) == len(pool) or now >= deadline):
        ranked_key = f"ranked:{store.get('epoch', 0)}"
        ranked = store.get(ranked_key, {})
        additions = select(ready, size, store.get("threshold", 70) / 100,
                           f"{store.get('epoch', 0)}:{number}:{len(chosen)}", chosen,
                           ranked=ranked)
        if not ready.keys() <= ranked.keys():
            for post in ready:
                ranked.setdefault(post, number)
            store.put(ranked_key, ranked)
        chosen.update(additions)
        lineup.extend(additions)
        pool = [p for p in pool if p not in additions] if len(lineup) < remaining else []
        ready.clear()
    state = {
        "panel": panel, "epoch": store.get("epoch", 0), "pool": pool,
        "ready": len(ready),
        "deadline": deadline,
    }
    if pool and state != previous:
        store.put(pool_key(store), state)
    elif not pool and previous:
        store.put(pool_key(store), {})
    if chosen != store.get(key, {}):
        store.put(key, chosen)
    return lineup
