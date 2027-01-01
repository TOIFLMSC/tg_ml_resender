"""Exercise only synthetic labels, local SQLite and stand-in ML Hub grants."""
import numpy as np
import pytest

from app import worker
from app.store import dump

from .test_content_preferences import album
from .test_prediction_batches import replica, run


def training(posts, matches, kind="photo"):
    features = {item["key"]: [ord(item["key"])] for p in posts for item in p["items"]}
    pairs = []
    x, y, w = worker.samples(posts, features, kind, pairs=pairs, visual_pairs=matches)
    keys = [chr(v) for v in x[:, 0]]
    return keys, y, w, [(keys[a], keys[b]) for a, b, _ in pairs]


@pytest.mark.parametrize("kind", ["photo", "video", "animation"])
def test_direct_only_and_unlabelled_bridge(kind):
    posts = [album(k, k, [1], "-", kinds=[kind]) for k in "abc"]
    head = "photo" if kind == "photo" else "video"
    matches = [("a", "b"), ("b", "c")]
    keys, labels, weights, _ = training(posts, matches, head)
    assert keys == ["a", "c"] and labels == [1, 1]
    assert weights == [1.15, 1.15]
    posts[1]["review"] = None
    assert training(posts, matches, head)[0] == keys


def test_corrections_override_history_and_weak_votes():
    history = album("old", "a", [1], "-")
    history.update(review=None, history=True)
    weak = album("weak", "bc", [0, 0], "--")
    weak["telegram"] = {"keys": ["b", "c"], "vote": 1}
    review = album("review", "de", [1, -1], "AA")
    correction = album("correction", "f", [0], "-")
    correction["telegram"] = {"votes": {"f": -1}}
    keys, labels, _, pairs = training(
        [history, weak, review, correction], [("a", "f"), ("b", "d"), ("d", "f")]
    )
    assert keys == ["b", "c", "e", "f"] and labels == [1, 1, 0, 0]
    assert pairs == []


def test_preferences_preserve_unique_series_comparisons():
    posts = [album("a", "ab", [1, -1], "AA"), album("b", "cd", [1, -1], "AA"),
             album("c", "ef", [1, -1], "AA")]
    keys, labels, _, pairs = training(posts, [("a", "c"), ("b", "d"), ("a", "e")])
    assert keys == ["a", "b", "f"] and labels == [1, 0, 0]
    assert pairs == [("a", "b"), ("a", "f")]


def test_series_threshold_uses_one_direct_comparison_and_skips_hidden_media():
    posts = [album("first", "ab", [1, 1], "AA"), album("copy", "cd", [1, 1], "AA"),
             album("other", "ef", [1, -1], "--"), album("hidden", "gh", [0, 0], "??")]
    features = dict(zip("abcdefgh", np.array([
        [1, 0], [0.5, 0.8], [1, 0], [0.8, 0.6], [1, 0], [0.6, 0.8], [1, 0], [1, 0],
    ]), strict=True))
    matches = [("a", "c"), ("b", "d"), ("g", "h")]
    assert worker.training_pairs(posts, matches) == matches[:2]
    assert worker.train_series(posts, features, matches) == 0.4
    assert worker.train_series(posts, features) == 0.61


def test_direct_priority_keeps_single_owner_decision_and_repeated_key():
    posts = [album("first", "a", [1], "-"), album("copy", "b", [1], "-"),
             album("vote", "a", [0], "-")]
    posts[-1]["telegram"] = {"keys": ["a"], "vote": -1}
    keys, labels, _, _ = training(posts, [("a", "b")])
    assert keys == ["a"] and labels == [0]


def test_hidden_members_have_no_group_or_class_but_later_telegram_is_explicit():
    p = album("a", "abc", [1, 0, -1], "A-A")
    p["review"]["hidden"] = [1]
    assert worker.training_pairs([p], [("a", "b")]) == []
    keys, labels, _, pairs = training([p], [])
    assert keys == ["a", "c"] and labels == [1, 0] and pairs == [("a", "c")]
    features = {"a": np.array([1, 0]), "c": np.array([1, 0])}
    assert worker.train_series([p], features) == 0.82
    p["telegram"] = {"votes": {"b": 1}}
    assert worker.training_pairs([p], [("a", "b")]) == [("a", "b")]
    keys, labels, _, pairs = training([p], [])
    assert keys == ["a", "b", "c"] and labels == [1, 1, 0] and pairs == [("a", "c")]


def test_late_pairs_refit_without_new_labels_and_preserve_cursors(tmp_path, monkeypatch):
    rep, sent, labels, reply = replica(tmp_path, monkeypatch)
    old = run(rep)
    history, review, hidden, _, fresh = [p["items"][0]["key"] for p in rep.snapshot()[:5]]
    reply["visual_pairs"] = [[hidden, fresh]]
    rep.sync()
    assert run(rep) == old and labels == [1, 0, 1]
    reply["visual_pairs"] += [[history, review]]
    rep.sync()
    new = run(rep)
    assert new != old and labels == [1, 0, 1, 0, 1]
    assert len(sent) == 8
    assert rep.db.execute("SELECT count(*) FROM sent").fetchone()[0] == 46
    reply["visual_pairs"] = [[review, history], [hidden, fresh], [history, review]]
    rep.sync()
    assert run(rep) == new and len(labels) == 5
    reply.pop("visual_pairs")
    rep.sync()
    assert run(rep) == old and len(labels) == 5
    assert rep.db.execute("SELECT count(*) FROM runs").fetchone()[0] == 2
    rep.db.close()


@pytest.mark.parametrize("hidden,expected", [
    ([1, 2, 3], True), ([1], False), (None, False),
])
@pytest.mark.parametrize("complete", [False, True])
@pytest.mark.parametrize("video_head", [False, True])
def test_partial_assignment_requires_all_missing_heads_hidden(
    tmp_path, monkeypatch, hidden, expected, complete, video_head
):
    rep, sent, _, reply = replica(tmp_path, monkeypatch, count=2)
    version = run(rep)
    post = rep.snapshot()[4]
    post["items"] += [
        {"key": key * 64, "kind": kind, "transfer": True}
        for key, kind in [("a", "video"), ("b", "photo"), ("c", "animation"), ("d", "photo")]
    ]
    with rep.db:
        if video_head:
            rep.db.execute(
                "UPDATE runs SET weights=json_set(weights,'$.heads.video',json(?))",
                (dump({"fake": True}),),
            )
        rep.db.execute("UPDATE posts SET content=? WHERE post='4'", (dump(post),))
        for item in post["items"][1:]:
            if complete or item["kind"] == "photo":
                rep.db.execute("INSERT INTO features VALUES(?,?,?)", (
                    item["key"], "test", np.array([1], dtype="float32").tobytes()
                ))
    reply.update(work={"4": [version]}, panel=[version])
    if hidden is not None:
        reply["work_hidden"] = {"4": hidden}
    requests = []
    fetch = rep.fetch

    def capture(path, data):
        requests.append(data)
        return fetch(path, data)

    rep.fetch = capture
    rep.sync()
    sent.clear()
    ranked = []
    original = worker.rank_post

    def rank(p, *args):
        ranked.append([item["kind"] for item in p["items"]])
        return original(p, *args)

    monkeypatch.setattr(worker, "rank_post", rank)
    assert run(rep) == version
    assert all(data["masked_review"] == 1 for data in requests)
    if video_head and complete:
        assert ranked == [["photo", "video", "photo", "animation", "photo"]]
        assert sent == [[{
            "post": "4", "version": version, "scores": [0.75] * 5, "groups": ["-"] * 5,
        }]]
    elif expected:
        assert ranked == [["photo", "photo", "photo"]]
        assert sent == [[{
            "post": "4", "version": version, "masked": [1, 3],
            "scores": [0.75, 0, 0.75, 0, 0.75], "groups": ["-", "?", "-", "?", "-"],
        }]]
        assert rep.snapshot()[4]["items"] == post["items"]
    else:
        assert not sent
    reply.pop("work_hidden", None)
    rep.sync()
    assert rep.work_hidden == {}
    if expected and not complete:
        fitted = []

        def fit(x, y, *args, **kwargs):
            fitted.append(y)
            return {"fake": True}

        monkeypatch.setattr(worker, "fit_head", fit)
        reply.update(round=3, work={}, panel=[], events=[{
            "id": 4, "post": "4", "kind": "review",
            "data": dump({"round": 2, "votes": [1, 0, 0, 0, -1],
                          "groups": list("A???A"), "hidden": [1, 2, 3]}),
        }])
        rep.sync()
        closed = run(rep)
        assert closed != version
        assert fitted == [[1, 0, 1, 1, 1, 0]]
        assert rep.db.execute("SELECT labels FROM milestones").fetchone()[0] == 4
        key = post["items"][1]["key"]
        reply.update(events=[{
            "id": 5, "post": "4", "kind": "telegram", "data": dump({"votes": {key: 1}}),
        }])
        rep.sync()
        pending = run(rep)
        assert pending != closed
        assert rep.db.execute("SELECT labels FROM milestones").fetchone()[0] == 5
        assert fitted[-1] == fitted[0]
        with rep.db:
            rep.db.execute("INSERT INTO features VALUES(?,?,?)", (
                key, "test", np.array([1], dtype="float32").tobytes()
            ))
        restored = run(rep)
        assert restored != pending
        assert fitted[-1] == [1]
        assert run(rep) == restored
        assert rep.db.execute("SELECT labels FROM milestones").fetchone()[0] == 5
    rep.db.close()


def test_complete_heads_and_outside_assignments_never_insert_placeholders(tmp_path, monkeypatch):
    rep, sent, _, reply = replica(tmp_path, monkeypatch, count=1)
    version = run(rep)
    reply.update(work={"4": [version]}, panel=[version], work_hidden={"4": [0]})
    rep.sync()
    sent.clear()
    run(rep)
    assert sent == [[{"post": "4", "version": version, "groups": ["-"], "scores": [0.75]}]]
    reply.update(work=None)
    rep.sync()
    assert rep.work_hidden == {}
    rep.db.close()
