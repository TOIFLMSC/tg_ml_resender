"""Closed, synthetic reviews and card decisions. No worker, ML Hub or Telegram calls."""

import time

import pytest

from app import selection_quality as quality
from app.store import Store, dump

from .test_flow import items


def post(s, name, votes, *, source="a", key=None, scores=None, panel=()):
    media = [
        dict(item, key=key or f"{name}-{i}")
        for i, item in enumerate(items(len(votes)))
    ]
    s.add(name, source, 1, False, media)
    for version in panel:
        s.predict(name, version, scores, ["-"] * len(votes))
    s.review(name, 0, votes, ["-"] * len(votes))
    return media


def test_sources_and_independent_decisions(tmp_path):
    s = Store(tmp_path)
    with s.db:
        media = post(s, "p", [1, -1])
        post(s, "q", [1])
        post(s, "r", [1], source="b")
        post(s, "s", [-1], source="b")
        post(s, "t", [0], source="b")
        post(s, "dup", [1], source="b", key=media[0]["key"])
        s.photos.link("q-0", "near")
        post(s, "near-duplicate", [1], source="c", key="near")
        post(s, "invalid", [1], source="c")
        s.db.execute("UPDATE posts SET invalid=1 WHERE id='invalid'")
        assert s.finish_round(early=True)
        s.put("active:2", {"active": "control"})
        post(s, "active", [1], source="b")
        assert s.finish_round(early=True)
        s.put("audit_round:3", {"mini": 10})
        post(s, "audit", [1], source="b")
        assert s.finish_round(early=True)
        s.put("audit:legacy", True)
        post(s, "legacy", [1], source="b")
        assert s.finish_round(early=True)
        post(s, "current", [1], source="b")
        for number, (pid, state, vote, chosen) in enumerate([
            ("p", "sent", 1, media[:1]), ("p", "rejected", -1, media[1:]),
            ("dup", "approved", 1, media[:1]), ("invalid", "approved", 1, media),
            ("r", "pending", None, s.post("r")["items"]),
            ("active", "approved", 1, s.post("active")["items"]),
        ]):
            s.db.execute(
                "INSERT INTO offers(id,post,items,state,payload,updated,vote) VALUES(?,?,?,?,?,?,?)",
                (str(number), pid, dump(chosen), state, dump({"series": str(number)}), number, vote),
            )
    changes = s.db.total_changes
    report = quality.status(s)
    assert s.db.total_changes == changes
    assert report["sources"] == [
        {"source": "a", "posts": 2, "useful": 2, "useful_pct": 100, "contribution_pct": 66.67,
         "approved": 1, "rejected": 1, "approval_pct": 50},
        {"source": "b", "posts": 2, "useful": 1, "useful_pct": 50, "contribution_pct": 33.33,
         "approved": 1, "rejected": 0, "approval_pct": 100},
    ]
    assert report["diversity"] == {
        "sources": 2, "useful_sources": 2, "top_share_pct": 66.67, "effective_sources": 1.8
    }
    s.db.close()


def test_overlap_does_not_consume_an_unseen_photo(tmp_path):
    s = Store(tmp_path)
    with s.db:
        post(s, "original", [1], key="same")
        mixed = [dict(item, key=key) for item, key in zip(items(2), ["same", "new"], strict=True)]
        s.add("overlap", "b", 2, False, mixed)
        s.review("overlap", 0, [1, 1], ["-", "-"])
        post(s, "unique", [1], key="new")
        assert s.finish_round(early=True)
        s.put("pc_status", {"versions": [{"version": "old"}]})
        s.put("retired_milestones", ["old"])
    report = quality.status(s)
    assert report["sources"][0]["posts"] == 2
    assert report["diversity"]["effective_sources"] == 1
    assert not report["compute"]["models"]
    s.db.close()


def round_of(s, hits, *, likes=10, name="clip-cpu", complete=True):
    n = s.get("round", 1)
    version = f"{name}-{n:012x}"
    panel = [version, "other"]
    with s.db:
        s.put("panel", panel)
        votes = [1] * likes + [-1] * (10 - likes)
        scores = [0.7] * hits + [0.69] * (10 - hits)
        post(s, f"{n}a", votes, panel=panel, scores=scores)
        if complete:
            post(s, f"{n}b", [-1], panel=panel, scores=[0.1])
        else:
            assert s.finish_round(early=True)
    return version


@pytest.mark.parametrize("recent,expected,warning", [(45, -10, True), (47, -6, True),
                                                     (48, -4, False), (50, 0, False)])
def test_family_drift_and_source_of_work(tmp_path, recent, expected, warning):
    s = Store(tmp_path)
    with s.db:
        s.put("limits", {"round_posts": 2})
        for _ in range(5):
            round_of(s, 10)
        for i in range(5):
            version = round_of(s, 10 if i < 4 else recent - 40)
        s.put("pc_status", {"models": {"clip-cpu": 40}, "speed": 9999,
                            "versions": [{"recipe": "clip-cpu", "version": version}]})
        s.put("pc_reported", int(time.time()))
        s.put("panel", [version])
        s.add("open", "a", 1, False, [dict(items(1)[0], key="open")])
        s.predict("open", version, [0.8], ["-"])
        s.predict("open", "stale", [0.8], ["-"])
    report = quality.status(s)
    row = report["drift"][0]
    assert row["family"] == "clip-cpu"
    assert row["previous"] == {
        "rounds": [1, 2, 3, 4, 5], "likes": 50, "hits": 50, "recall_pct": 100
    }
    assert row["recent"]["rounds"] == [6, 7, 8, 9, 10]
    assert row["recent"]["likes"] == 50 and row["recent"]["hits"] == recent
    assert row["delta_pp"] == expected and row["warning"] is warning
    assert report["compute"]["fresh"] and report["compute"]["encoders"] == {"clip-cpu": 40}
    model, = report["compute"]["models"]
    assert model["version"] == version and model["forecasts"] == 3
    assert model["items"] == 12 and model["compute_ms"] is None
    assert model["recall_pct"] == (recent - 40) * 10
    s.db.close()


def test_excludes_nonblind_unlisted_partial_active_and_dependent_rounds(tmp_path):
    s = Store(tmp_path)
    with s.db:
        s.put("limits", {"round_posts": 2})
        for _ in range(10):
            round_of(s, 9)
        s.put("active:11", {"11a": "control"})
        round_of(s, 0)
        s.put("audit_round:12", {"mini": 2})
        round_of(s, 0)
        s.put("ranked:0", {"13b": 11})
        round_of(s, 0)
        round_of(s, 0, complete=False)
        round_of(s, 0)
        s.db.execute("UPDATE predictions SET blind=0 WHERE post='15a' AND version='other'")
        round_of(s, 0)
        s.put("panel:16", ["absent"])
        round_of(s, 0)
        s.db.execute("UPDATE posts SET invalid=1 WHERE id='17b'")
        round_of(s, 0)
        s.db.execute("UPDATE posts SET review=json_set(review,'$.votes[0]',0) WHERE id='18a'")
        s.put("pc_status", {"versions": [{"version": "other"}], "speed": 1})
    report = quality.status(s)
    # Ten ordinary pairs plus 1+2+2+1+2 valid rated posts in rounds 14–18.
    assert report["sources"][0]["posts"] == 28
    assert not report["compute"]["fresh"]
    for row in report["drift"]:
        assert row["recent"]["rounds"] == [6, 7, 8, 9, 10]
        assert row["delta_pp"] == 0 and not row["warning"]
    s.db.close()


def test_warning_at_exactly_five_points(tmp_path):
    s = Store(tmp_path)
    with s.db:
        s.put("limits", {"round_posts": 2})
        for _ in range(10):
            round_of(s, 8, likes=8)
        # Sixty liked attachments per window, with three misses in the last five rounds.
        for n in range(1, 11):
            pid = f"{n}b"
            media = [dict(item, key=f"{pid}-{i}") for i, item in enumerate(items(4))]
            s.db.execute("UPDATE posts SET items=?,review=? WHERE id=?",
                         (dump(media), dump({"votes": [1] * 4, "groups": ["-"] * 4}), pid))
            s.db.execute("UPDATE predictions SET scores=? WHERE post=?",
                         (dump([0.7, 0.7, 0.7, 0.69 if n in (8, 9, 10) else 0.7]), pid))
    for row in quality.status(s)["drift"]:
        assert row["delta_pp"] == -5 and row["warning"]
    s.db.close()


def test_null_baselines_and_insufficient_comparisons(tmp_path):
    s = Store(tmp_path)
    report = quality.status(s)
    assert report["sources"] == report["drift"] == report["compute"]["models"] == []
    assert report["diversity"]["top_share_pct"] is None
    with s.db:
        s.put("limits", {"round_posts": 2})
        for n in range(10):
            round_of(s, 0 if n >= 5 else 8, likes=9, name="different" if n == 9 else "old")
    for row in quality.status(s)["drift"]:
        assert row["delta_pp"] is None and not row["warning"]
    s.db.close()
