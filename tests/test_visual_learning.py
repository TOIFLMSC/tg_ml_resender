"""Exercise only synthetic labels, local SQLite and stand-in ML Hub grants."""
import numpy as np
import pytest

from app import worker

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
