from aiohttp.test_utils import TestClient, TestServer

from app.server import make_app
from app.store import Store

from .test_flow import CFG, items


async def test_blind_round_waits_and_recovers(tmp_path):
    s = Store(tmp_path, [23, -1001, -1002])
    it = items(1)[0]
    s.add("p", "1", 1, False, [dict(it, transfer=1)], "", [])
    (s.flow.preview / it["key"]).write_bytes(b"RIFF")
    with s.db:
        s.put("sources", {"1": 1})
        s.put("history_done", True)
        s.put("panel", ["cpu", "gpu"])
        s.put("limits", {"round_posts": 1})
    s.db.close()
    ui = {"Authorization": "Bearer " + CFG["ui_key"]}
    worker = {"Authorization": "Bearer " + CFG["worker_key"]}
    cfg = {**CFG, "processing_enabled": True}
    data = {"round": 1, "id": "p", "revision": 0, "votes": [1], "groups": ["?"]}

    async def sync(**kw):
        res = await c.post(
            "/api/worker/sync", headers=worker, json={"round": 1, "epoch": 0, "parallel": 1, **kw}
        )
        assert res.status == 200
        return await res.json()

    async def state():
        return await (await c.get("/api/state", headers=ui)).json()

    async with TestClient(TestServer(make_app(tmp_path, cfg))) as c:
        await sync()
        assert (await state())["current"]["id"] == "p"
        assert (await c.post("/api/review", headers=ui, json=data)).status == 200
        assert (await c.post("/api/review", headers=ui, json=data)).status == 409
        assert (await state())["reviewed"] == 1
        assert (await state())["waiting"]
        assert (await c.post("/api/close", headers=ui, json={"round": 1})).status == 409
        assert not (await state())["metrics"]
    async with TestClient(TestServer(make_app(tmp_path, cfg))) as c:
        pred = {"post": "p", "scores": [0.75], "groups": ["-"], "version": "cpu"}
        r = await sync(predictions=[pred, pred])
        assert r["round"] == 1 and not r["events"] and not r["posts"][0]["review"]
        assert r["work"] == {"p": ["gpu"]}
        assert (await state())["progress"]["done"] == 1
        await sync(epoch=2, predictions=[dict(pred, version="gpu")])
        assert (await sync())["round"] == 1
        await sync(predictions=[dict(pred, version="gpu")])
        r = await sync()
        assert r["round"] == 2 and len(r["events"]) == 1 and not r["panel"]
        assert set((await state())["metrics"]) == {"cpu", "gpu"}
        assert (await state())["current"] is None
        assert not (await sync(round=2, ready=["cpu", "gpu"]))["panel"]
        fits = [
            {"recipe": x, "version": x + "-new", "labels": 1, "complete": 1} for x in ("cpu", "gpu")
        ]
        versions = [v["version"] for v in fits]
        for count in [1, 2]:
            status = {"recipes": ["cpu", "gpu"], "versions": fits[:count]}
            res = await c.post(
                "/api/worker/transfer",
                headers=worker,
                json={"op": "poll", "status": status, "receipts": []},
            )
            assert res.status == 200
            assert (await state())["waiting"]["trained"] == count
            expected = versions if count == 2 else []
            assert (await sync(round=2, ready=versions))["panel"] == expected


def test_preview_before_features_and_cleanup(tmp_path, monkeypatch):
    import io
    from typing import ClassVar

    from app import parallel, transport
    from app.worker import Replica

    from .test_pipeline import generate, put, source

    s = source(tmp_path / "server", history=False)
    with s.db:
        s.put("parallel", True)
        s.put("panel", ["test"])
    assert s.flow.round_room() == 199
    job = put(s, generate())
    r = Replica(tmp_path / "pc", {"recipes": [{"id": "pair", "encoders": ["clip-cpu"]}]})
    p = transport.Pipeline(r)

    class Stream(io.BytesIO):
        status = 206
        headers: ClassVar = {"Content-Range": f"bytes 0-{len(generate()) - 1}/{len(generate())}"}

    r.fetch = lambda path, span: Stream(generate())
    p.api = lambda op, **data: s.flow.transfer(dict(data, op=op))
    p.hub = {"reason": "busy"}
    monkeypatch.setattr(transport, "run_encoders", lambda *a: 1 / 0)
    assert p.transfer(previews=True)
    assert not p.transfer(previews=True)
    assert s.get("lineup") == ["album"]
    assert parallel.jobs(s) == {"album": ["test"]}
    assert (r.root / job["key"]).exists()
    assert not s.ready("album")
    with s.db:
        s.put("supports", ["video"])
        parallel.refresh(s)
    assert not s.get("lineup")
    with s.db:
        s.put("supports", ["photo"])
        parallel.refresh(s)
    assert s.get("lineup") == ["album"]
    monkeypatch.setattr(transport, "run_encoders", lambda *a: {})
    p.hub = {}
    with r.db:
        r.db.execute("INSERT INTO features VALUES(?,?,?)", (job["key"], "clip-cpu", b"1234"))
    assert p.transfer()
    assert not (r.root / job["key"]).exists()
    assert not (s.media / job["key"]).exists()
    assert (s.flow.preview / job["key"]).exists()
    r.db.close()
    s.db.close()


def test_forecast_only_requested_and_reuse_complete_fit(tmp_path, monkeypatch):
    from .test_prediction_batches import replica, run

    rep, sent, labels, reply = replica(tmp_path, monkeypatch)
    rep.work = {}
    rep.history_done = False
    rep.request = 1
    version = run(rep)
    assert not sent and labels == [1, 0, 1]
    rep.history_done = True
    rep.request = 2
    assert run(rep) == version and labels == [1, 0, 1]
    row = rep.db.execute("SELECT * FROM milestones").fetchone()
    assert row["complete"] and row["request"] == 2
    assert rep.supported([version]) == ["photo"]
    rep.work = {"4": [version]}
    rep.panel = [version]
    reply.update(panel=rep.panel, work={})
    run(rep)
    assert [[p["post"] for p in b] for b in sent] == [["4"]]
    rep.db.close()


def test_freeze_order_and_suspend_source_removal(tmp_path):
    import pytest

    from app import parallel
    from app.store import Conflict

    s = Store(tmp_path)
    with s.db:
        s.put("parallel", True)
        s.put("limits", {"round_posts": 2})
        s.put("sources", {"1": 1})
        s.put("panel", ["v1"])
    for i, it in enumerate(items(3)):
        (s.flow.preview / it["key"]).write_bytes(b"RIFF")
        s.add(str(i), "1", (2, 3, 1)[i], False, [dict(it, kind="photo")], "", [])
        with s.db:
            parallel.refresh(s)
    assert s.get("lineup") == ["0", "1"]
    s.review("0", 0, [1], ["-"], pending=True)
    with s.db:
        parallel.refresh(s)
    assert s.get("lineup") == ["1"]
    with pytest.raises(Conflict):
        s.sources([], 0, set())
    with pytest.raises(Conflict):
        s.training(["2"], 0, {"2"})
    assert s.post("0")["review"]["pending"]
    s.db.close()


def test_capacity_and_recover_evicted_photo(tmp_path):
    from app import parallel

    from .test_pipeline import generate, put, source

    s = source(tmp_path, history=False)
    job = put(s, generate())
    with s.db:
        s.put("parallel", True)
        s.put("pc_status", {"free": 50_000_000_001})
        s.db.execute("UPDATE parts SET stage='completed',hold=0")
    assert s.flow.round_room() == 49
    s.flow.refresh_clips()
    assert s.db.execute("SELECT stage FROM parts").fetchone()[0] == "waiting"
    with s.db:
        s.db.execute("UPDATE parts SET stage='completed'")
        s.put("pc_status", {})
    (s.flow.preview / job["key"]).write_bytes(b"RIFF")
    with s.db:
        parallel.refresh(s)
    assert s.get("lineup") == ["album"] and s.flow.round_room() == 199
    s.db.close()


def test_full_size_round_with_future_reserve(tmp_path):
    from app import parallel

    s = Store(tmp_path)
    panel = [f"m{i}" for i in range(7)]
    with s.db:
        s.put("parallel", True)
        s.put("panel", panel)
        s.put("sources", {"1": 1, "2": 1, "3": 1})
    for i in range(200):
        key = f"{i:064x}"
        (s.flow.preview / key).write_bytes(b"RIFF")
        s.add(str(i), str(i % 3 + 1), i, False, [dict(items(1)[0], key=key)], "", [])
    with s.db:
        parallel.refresh(s)
    assert s.flow.round_room() == 0
    assert parallel.progress(s) == {
        "done": 0,
        "total": 350,
        "prepared": 50,
        "ahead": 150,
        "target": 150,
    }
    order = s.get("lineup")
    assert order == list(map(str, range(50)))
    for i, post in enumerate(order):
        s.review(post, 0, [1], ["-"], pending=True)
        with s.db:
            parallel.refresh(s)
            for v in panel[:-1] if i == 49 else panel:
                assert s.record_prediction(post, v, [0.2], ["-"])
    assert parallel.progress(s)["done"] == 349
    assert s.get("round", 1) == 1 and not s.metrics()
    assert not s.db.execute("SELECT 1 FROM events WHERE kind='review'").fetchone()
    with s.db:
        assert not s.finish_round()
        assert s.record_prediction("49", panel[-1], [0.2], ["-"])
        assert s.finish_round()
        parallel.refresh(s)
    assert s.get("round") == 2
    assert s.get("lineup")[0] == "50"
    assert len(s.metrics()) == 7 and all(len(r) == 50 for r in s.metrics().values())
    assert not s.predict("49", "other", [0.1], ["-"])
    s.db.close()
