"""Isolated prediction transport. Fake heads and grants, no model or Telegram calls."""

import io
import json
from contextlib import contextmanager

import numpy as np
import pytest
from aiohttp.test_utils import TestClient, TestServer

from app import worker
from app.server import make_app
from app.store import dump
from app.transport import Pipeline

from .test_flow import CFG, fixture, items


class FakeGate:
    @contextmanager
    def job(self, key, n):
        yield lambda _: None


def replica(tmp_path, monkeypatch, count=23):
    rep = worker.Replica(tmp_path, {})
    Pipeline(rep)
    posts = []
    with rep.db:
        for i in range(count + 4):
            key = f"{i:064x}"
            item = {"key": key, "transfer": True, "kind": "photo"}
            posts.append(
                {
                    "id": str(i),
                    "history": i == 0,
                    "items": [item],
                    "stamp": 100,
                    "seq": i + 1,
                    "invalid": 0,
                }
            )
            rep.db.execute(
                "INSERT INTO features VALUES(?,?,?)",
                (key, "test", np.array([1], dtype="float32").tobytes()),
            )
    events = [
        {
            "id": 1,
            "post": "1",
            "kind": "review",
            "data": dump({"round": 1, "votes": [-1], "groups": ["-"]}),
        },
        {
            "id": 2,
            "post": "2",
            "kind": "review",
            "data": dump({"round": 2, "votes": [1], "groups": ["-"]}),
        },
        {
            "id": 3,
            "post": "3",
            "kind": "telegram",
            "data": dump({"keys": [posts[3]["items"][0]["key"]], "vote": 1}),
        },
    ]
    reply = {
        "posts": posts,
        "events": events,
        "round": 2,
        "epoch": 0,
        "invalid": [],
        "history_done": True,
        "pipeline": "running",
        "panel": [],
        "limits": {},
    }
    sent = []

    def fetch(path, data):
        sent.append(data["predictions"])
        return io.BytesIO(json.dumps(reply).encode())

    rep.fetch = fetch
    rep.sync()
    reply.update(posts=[], events=[])
    sent.clear()
    labels = []
    monkeypatch.setattr(worker, "fit_head", lambda x, y, *args: labels.extend(y) or {"fake": True})
    monkeypatch.setattr(worker, "train_series", lambda *args: 0.82)
    monkeypatch.setattr(worker, "score_head", lambda *args: 0.75)
    monkeypatch.setattr(worker, "partition", lambda vectors, _: ["-"] * len(vectors))
    return rep, sent, labels, reply


def run(rep, gate=None):
    recipe = {"id": "test-cpu", "encoders": ["test"], "device": "cpu"}
    return worker.cycle(rep, gate or FakeGate(), recipe, None)


def test_batch_only_unrated_but_fit_every_label(tmp_path, monkeypatch):
    rep, sent, labels, _ = replica(tmp_path, monkeypatch)
    version = run(rep)
    assert labels == [1, 0, 1]  # history, closed review, Telegram. Open round stays blind.
    assert [len(batch) for batch in sent] == [10, 10, 3]
    assert [p["post"] for batch in sent for p in batch] == list(map(str, range(4, 27)))
    assert all(p["version"] == version for batch in sent for p in batch)
    assert run(rep) == version and len(sent) == 3
    rep.db.close()


def test_batch_retry_and_round_change(tmp_path, monkeypatch):
    rep, sent, _, reply = replica(tmp_path, monkeypatch)
    fetch = rep.fetch

    def interrupted(path, data):
        if len(sent) == 1:
            raise OSError("lost reply")
        return fetch(path, data)

    rep.fetch = interrupted
    with pytest.raises(OSError):
        run(rep)
    assert rep.db.execute("SELECT count(*) FROM sent").fetchone()[0] == 10
    rep.fetch = fetch
    rep.sync()
    reply["round"] = 3
    with pytest.raises(worker.Conflict):
        run(rep)
    assert rep.db.execute("SELECT count(*) FROM sent").fetchone()[0] == 10
    rep.db.close()


async def test_atomic_batch_and_replay(tmp_path):
    s = fixture(tmp_path)
    s.add("q", "a", 124, False, items(1))
    s.db.close()
    headers = {"Authorization": "Bearer " + CFG["worker_key"]}
    async with TestClient(TestServer(make_app(tmp_path, CFG)), headers=headers) as c:
        first = {"post": "p", "version": "new", "scores": [0.7] * 9, "groups": ["-"] * 9}
        second = {"post": "q", "version": "new", "scores": [0.4], "groups": ["-"]}
        data = {"round": 1, "epoch": 0, "predictions": [first, {**second, "scores": []}]}
        assert (await c.post("/api/worker/sync", json=data)).status == 409

        async def versions():
            ui = {"Authorization": "Bearer " + CFG["ui_key"]}
            return (await (await c.get("/api/state", headers=ui)).json())["versions"]

        assert "new" not in await versions()
        data["predictions"] = [first, second]
        for _ in range(2):
            assert (await c.post("/api/worker/sync", json=data)).status == 200
        assert (await versions()).count("new") == 1


def test_partial_batch_survives_interruption(tmp_path, monkeypatch):
    rep, sent, _, _ = replica(tmp_path, monkeypatch)
    score = iter([0.7] * 4)

    def interrupted(*args):
        result = next(score, None)
        if result is None:
            raise InterruptedError()
        return result

    monkeypatch.setattr(worker, "score_head", interrupted)
    with pytest.raises(InterruptedError):
        run(rep)
    assert [len(batch) for batch in sent] == [4]
    monkeypatch.setattr(worker, "score_head", lambda *args: 0.7)
    run(rep)
    assert [len(batch) for batch in sent] == [4, 10, 9]
    rep.db.close()


def test_pause_and_late_vote(tmp_path, monkeypatch):
    rep, sent, _, reply = replica(tmp_path, monkeypatch)
    reply.update(
        pipeline="paused",
        rated=["6"],
        events=[
            {
                "id": 4,
                "post": "16",
                "kind": "review",
                "data": dump({"round": 2, "votes": [-1], "groups": ["-"]}),
            }
        ],
    )
    assert run(rep) is None
    assert len(sent) == 1 and len(sent[0]) == 10
    assert not rep.db.execute("SELECT 1 FROM sent WHERE post='6'").fetchone()
    reply.update(pipeline="running", rated=[], events=[])
    rep.sync()
    run(rep)
    assert len(sent) == 4  # includes an empty sync
    assert sum(map(len, sent)) == 22
    assert "16" not in [p["post"] for batch in sent for p in batch]
    rep.db.close()


async def test_review_while_sending(tmp_path):
    s = fixture(tmp_path)
    s.review("p", 0, [1] * 9, ["?"] * 9)
    s.add("q", "a", 124, False, items(1))
    s.db.close()
    headers = {"Authorization": "Bearer " + CFG["worker_key"]}
    async with TestClient(TestServer(make_app(tmp_path, CFG)), headers=headers) as c:
        p = {"post": "p", "version": "late", "scores": [0.8] * 9, "groups": ["?"] * 9}
        q = {"post": "q", "version": "ok", "scores": [0.8], "groups": ["-"]}
        data = {"round": 1, "epoch": 0, "predictions": [p, q]}
        result = await (await c.post("/api/worker/sync", json=data)).json()
        assert result["rated"] == ["p"]
        data["predictions"] = [q] * 11
        assert (await c.post("/api/worker/sync", json=data)).status == 409
        ui = {"Authorization": "Bearer " + CFG["ui_key"]}
        assert (await (await c.get("/api/state", headers=ui)).json())["versions"] == ["cpu", "ok"]


def test_no_grant_for_missing_head():
    post = {"items": [{"key": "a", "kind": "video"}]}
    assert worker.rank_post(post, "v", {"heads": {}}, {}, {}, "cpu", None) is None
