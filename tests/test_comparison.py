from aiohttp.test_utils import TestClient, TestServer

from app.server import make_app

from .test_flow import CFG, fixture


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
