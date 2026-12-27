from aiohttp.test_utils import TestClient, TestServer

from app.server import make_app

from .test_flow import CFG, fixture, items


async def test_same_examples_and_versions(tmp_path):
    fixture(tmp_path).db.close()
    async with TestClient(TestServer(make_app(tmp_path, {**CFG, "processing_enabled": True}))) as c:
        ui = {"Authorization": "Bearer " + CFG["ui_key"]}
        worker = {"Authorization": "Bearer " + CFG["worker_key"]}

        async def sync(**data):
            response = await c.post(
                "/api/worker/sync", json={"round": 1, "epoch": 0, **data}, headers=worker
            )
            assert response.status == 200
            return await response.json()

        async def state():
            return await (await c.get("/api/state", headers=ui)).json()

        assert (await state())["current"] is None
        assert (await sync(ready=["cpu", "gpu"]))["panel"] == ["cpu", "gpu"]
        assert (await state())["current"] is None
        assert (await sync(ready=["cpu"]))["panel"] == ["cpu", "gpu"]
        data = {
            "round": 1,
            "id": "p",
            "revision": 0,
            "votes": [1, -1, 1, 1, 1, 1, 1, 1, 1],
            "groups": ["?"] * 9,
        }
        assert (await c.post("/api/review", headers=ui, json=data)).status == 409
        pred = {"post": "p", "scores": [0.7] * 9, "groups": ["-"] * 9, "version": "gpu"}
        await sync(predictions=[pred, {**pred, "version": "extra"}])
        assert (await state())["current"]["id"] == "p"
        assert (await c.post("/api/review", headers=ui, json=data)).status == 200
        assert not (await state())["metrics"]
        assert (await c.post("/api/close", headers=ui, json={"round": 1})).status == 200
        st = await state()
        assert set(st["metrics"]) == {"cpu", "gpu"}
        assert len(st["metrics"]["cpu"]) == len(st["metrics"]["gpu"]) == 9
        assert not (await sync(ready=["extra"]))["panel"]
        await sync(predictions=[{**pred, "version": "stale"}])
        assert "stale" not in (await state())["versions"]


async def test_automatic_finish_and_replay(tmp_path):
    s = fixture(tmp_path)
    s.flow.control("limits", {"values": {"round_posts": 1}})
    with s.db:
        s.put("panel", ["cpu"])
    s.db.close()
    ui = {"Authorization": "Bearer " + CFG["ui_key"]}
    async with TestClient(TestServer(make_app(tmp_path, CFG)), headers=ui) as c:
        vote = {
            "round": 1,
            "id": "p",
            "revision": 0,
            "votes": [1, -1, 0] * 3,
            "groups": ["?"] * 9,
        }
        assert (await c.post("/api/review", json=vote)).status == 200
        state = await (await c.get("/api/state")).json()
        assert (state["round"], state["reviewed"], state["panel"]) == (2, 0, [])
        assert state["last_result"]["summary"] == {
            "round": 1,
            "posts": 1,
            "yes": 3,
            "no": 3,
            "skip": 3,
        }
        assert len(state["last_result"]["metrics"]["cpu"]) == 6
        assert (await c.post("/api/review", json=vote)).status == 409
        assert (await c.post("/api/close", json={"round": 1})).status == 409
    async with TestClient(TestServer(make_app(tmp_path, CFG)), headers=ui) as c:
        assert (await (await c.get("/api/state")).json())["round"] == 2


async def test_full_legacy_round_and_reduced_limit(tmp_path):
    s = fixture(tmp_path)
    s.review("p", 0, [1] * 9, ["?"] * 9)
    assert s.get("round", 1) == 1
    with s.db:
        s.put("limits", {"round_posts": 1})  # pre-upgrade, waiting for the old close button
    s.db.close()
    ui = {"Authorization": "Bearer " + CFG["ui_key"]}
    async with TestClient(TestServer(make_app(tmp_path, CFG)), headers=ui) as c:
        state = await (await c.get("/api/state")).json()
        assert state["round"] == 2 and state["last_result"]["summary"]["yes"] == 9


def test_limit_change_closes_only_full_round(tmp_path):
    s = fixture(tmp_path)
    s.review("p", 0, [-1] * 9, ["?"] * 9)
    s.flow.control("limits", {"values": {"round_posts": 2}})
    assert s.reviewed() == 1
    s.flow.control("limits", {"values": {"round_posts": 1}})
    assert s.get("round") == 2 and s.reviewed() == 0
    s.db.close()


def test_removed_post_does_not_finish_round(tmp_path):
    s = fixture(tmp_path)
    s.flow.control("limits", {"values": {"round_posts": 2}})
    s.review("p", 0, [1] * 9, ["?"] * 9)
    s.invalidate("p")
    s.add("q", "a", 124, False, items(1))
    s.review("q", 0, [1], ["-"])
    assert (s.get("round", 1), s.reviewed()) == (1, 1)
    s.db.close()


def test_latest_metrics_exclude_earlier_rounds(tmp_path):
    s = fixture(tmp_path)
    s.flow.control("limits", {"values": {"round_posts": 1}})
    with s.db:
        s.put("panel", ["cpu"])
    s.review("p", 0, [1] * 9, ["?"] * 9)
    with s.db:
        s.put("panel", ["gpu"])
    s.add("q", "a", 124, False, [{**items(1)[0], "key": "f" * 64}])
    s.predict("q", "gpu", [0.3], ["-"])
    s.review("q", 0, [-1], ["-"])
    assert set(s.metrics()) == {"cpu", "gpu"}
    assert s.metrics(latest=True) == {"gpu": [(0.3, -1, "photo")]}
    s.db.close()
