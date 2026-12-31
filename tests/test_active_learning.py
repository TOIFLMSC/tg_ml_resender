"""Synthetic parallel review, using isolated previews and in-memory forecasts."""

from collections import Counter

import pytest

from app import active_learning, parallel
from app.store import Store

from .test_flow import items

PANEL = ["one", "two"]


def review_store(path, size=50):
    s = Store(path)
    with s.db:
        s.put("parallel", True)
        s.put("active_learning", True)
        s.put("panel", PANEL)
        s.put("limits", {"round_posts": size})
    return s


def add(s, n, *, kind="photo", count=1, key=None):
    media = [
        dict(item, key=key or f"{n*10+i:064x}", kind=kind)
        for i, item in enumerate(items(count))
    ]
    for item in media:
        (s.flow.preview / item["key"]).write_bytes(b"synthetic")
    s.add(str(n), str(n % 3), n, False, media, "", [])
    return media


def score(s, n, first=0.71, second=0.8):
    post = str(n)
    count = len(s.post(post)["items"])
    for model, value in zip(PANEL, [first, second], strict=True):
        s.record_prediction(post, model, [value] * count, ["-"] * count)


@pytest.mark.parametrize("size", [10, 23, 50, 100])
def test_proportions(size):
    counts = active_learning.quotas(size)
    assert sum(counts.values()) == size
    for category, share in active_learning.SHARES.items():
        assert abs(counts[category] - size * share / 50) < 1


def test_bounded_pool_and_frozen_cohort(tmp_path, monkeypatch):
    s = review_store(tmp_path)
    monkeypatch.setattr(parallel.clips, "clip_info", lambda *args: True)
    with s.db:
        for n in range(220):
            if n % 5 in (0, 1):
                add(s, n, kind="animation" if n % 5 == 0 else "video")
            else:
                add(s, n, count=2 if n % 5 == 2 else 1)
        parallel.refresh(s)
        assert not s.get("lineup")
        work = parallel.jobs(s)
        assert len(work) == 150 and all(v == PANEL for v in work.values())
        for post in work:
            score(s, post, 0.1, 0.95) if int(post) % 5 == 3 else score(s, post)
        parallel.refresh(s)
    deck = s.get("lineup")
    cohort = s.get("active:1")
    assert len(deck) == len(set(deck)) == 50
    assert set(deck) == set(cohort)
    assert s.get("ranked:0") == dict.fromkeys(work, 1)
    assert Counter(cohort.values()) == active_learning.SHARES
    assert {s.post(p)["items"][0]["kind"] for p in deck if cohort[p] == "video"} <= {
        "video", "animation"
    }
    assert all(len(s.post(p)["items"]) == 2 for p in deck if cohort[p] == "album")
    assert not parallel.jobs(s)
    assert parallel.progress(s)["done"] == 100
    s.db.close()
    s = Store(tmp_path)
    with s.db:
        add(s, 221)
        score(s, 221, 0, 1)
        parallel.refresh(s)
        assert s.get("lineup") == deck
        assert s.get("active:1") == cohort
        for p in deck:
            count = len(s.post(p)["items"])
            s.review(p, 0, [1] * count, ["-"] * count, pending=True)
            parallel.refresh(s)
    assert s.get("round") == 2
    assert s.get("active:1") == cohort and s.get("panel:1") == PANEL
    assert not s.get("lineup") and not s.get("active:2")
    assert not s.db.execute("SELECT 1 FROM offers").fetchone()
    assert not s.get("model") and s.get("mode", "closed") == "closed"
    s.db.close()


def test_stalled_worker_short_round_and_recovery(tmp_path, monkeypatch):
    s = review_store(tmp_path, 5)
    now = [100]
    monkeypatch.setattr(active_learning.time, "time", lambda: now[0])
    with s.db:
        for n in range(5):
            add(s, n)
        s.put("panel", [])
        parallel.refresh(s)
        assert not s.get("lineup") and not parallel.jobs(s)
        s.put("panel", PANEL)
        parallel.refresh(s)
        score(s, 0)
        s.record_prediction("1", PANEL[0], [0.8], ["-"])
        s.record_prediction("1", "stale", [0.8], ["-"])
        parallel.refresh(s)
        assert not s.get("lineup") and parallel.progress(s)["pool_ready"] == 1
        assert parallel.jobs(s)["1"] == [PANEL[1]]
        now[0] += active_learning.WAIT_SECONDS
        parallel.refresh(s)
        assert s.get("lineup") == ["0"]
        assert parallel.progress(s)["done"] == 2
        s.review("0", 0, [1], ["-"], pending=True)
        parallel.refresh(s)
        assert parallel.progress(s)["can_shrink"]
        assert not s.db.execute("SELECT 1 FROM events WHERE kind='review'").fetchone()
        assert not s.finish_round()
        score(s, 1)
        parallel.refresh(s)
        assert s.get("lineup") == ["1"]
        assert not parallel.progress(s)["can_shrink"]
        s.review("1", 0, [-1], ["-"], pending=True)
        parallel.refresh(s)
        assert s.finish_round(early=True)
        assert s.get("round") == 2 and len(s.get("active:1")) == 2
    s.db.close()


def test_depleted_media_and_duplicates_never_leak_votes(tmp_path):
    s = review_store(tmp_path, 10)
    with s.db:
        key = add(s, 0)[0]["key"]
        add(s, 1, key=key)
        for n in range(2, 16):
            add(s, n)
        for n in range(16):
            score(s, n)
        s.db.execute("UPDATE predictions SET blind=0 WHERE post='2' AND version='one'")
        s.event("3", "telegram", {"vote": 1})
        s.review("4", 0, [-1], ["-"], pending=True)
        parallel.refresh(s)
        assert not {"2", "3", "4"} & set(s.get("lineup"))
        assert len(set(s.get("lineup")) & {"0", "1"}) <= 1
        assert len(s.get("lineup")) == 9
        assert "extra" in s.get("active:1").values()
        assert not parallel.jobs(s)
        assert not s.db.execute("SELECT 1 FROM events WHERE kind='review'").fetchone()
    s.db.close()


def test_ranked_candidates_do_not_return_as_controls(tmp_path):
    s = review_store(tmp_path, 5)
    with s.db:
        for n in range(12):
            add(s, n)
            score(s, n)
        parallel.refresh(s)
        ranked = s.get("ranked:0")
        assert len(ranked) == 12
        control = next(p for p, category in s.get("active:1").items() if category == "control")
        (s.flow.preview / s.post(control)["items"][0]["key"]).unlink()
        parallel.refresh(s)
        assert len(s.get("lineup")) == 5
        assert "control" not in s.get("active:1").values()
        for post in s.get("lineup"):
            s.review(post, 0, [1], ["-"], pending=True)
        assert s.get("round") == 2
        s.put("panel", PANEL)
        for n in range(12, 15):
            add(s, n)
            score(s, n)
        parallel.refresh(s)
        cohort = s.get("active:2")
        assert len(cohort) == 5 and set(cohort) & ranked.keys()
        assert {p for p, category in cohort.items() if category == "control"} <= {"12", "13", "14"}
        assert "control" in cohort.values()
        assert s.get("ranked:0") == {**ranked, "12": 2, "13": 2, "14": 2}
    s.db.close()


def test_off_and_auto_are_unaffected(tmp_path):
    s = review_store(tmp_path, 2)
    with s.db:
        for n in range(3):
            add(s, n)
        s.put("active_learning", False)
        parallel.refresh(s)
        assert s.get("lineup") == ["0", "1"] and not s.get("active:1")
        assert parallel.jobs(s) == {"0": PANEL, "1": PANEL}
        s.put("active_learning", True)
        s.put("mode", "auto")
        parallel.refresh(s)
        assert not parallel.active(s) and not s.get("active:1")
    s.db.close()
