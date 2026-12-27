"""No live sessions, real models or external sends in these scenarios."""

import asyncio
import base64
import hashlib
import io
from datetime import UTC, datetime
from types import SimpleNamespace as NS
from typing import ClassVar
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

from app import transport
from app.flow import GB, LIMITS, plan
from app.server import make_app
from app.store import Conflict, Store
from app.telegram import Publisher, Reader
from app.worker import PROFILES, Replica
from deploy.adapter import snapshot, verify

from .test_flow import CFG, fixture, open_offer


@pytest.fixture(autouse=True)
def fixture_disk(monkeypatch):
    monkeypatch.setattr("shutil.disk_usage", lambda _: NS(free=100 * GB))


def generate():
    out = io.BytesIO()
    Image.new("RGB", (36, 48), "red").save(out, format="JPEG")
    return out.getvalue()


def source(tmp_path, history=True, n=1):
    s = Store(tmp_path)
    if history:
        s.training(["-1"], 0, {"-1"})
    else:
        s.sources(["-1"], 0, {"-1"})
    version = 1 if history else s.get("sources")["-1"]
    items = [
        {
            "origin": list(range(n)),
            "pos": i + 1,
            "fingerprint": "f",
            "kind": "photo",
            "bytes": len(generate()),
        }
        for i in range(n)
    ]
    with s.db:
        s.flow.register(
            "album", "-1", version, history, {"stamp": 123, "caption": "", "entities": []}, items
        )
    s.flow.control("running", {})
    return s


def put(s, raw):
    row = s.flow.batch()[0]
    key = hashlib.sha256(raw).hexdigest()
    (s.media / key).write_bytes(raw)
    s.flow.downloaded(row, key)
    return {"id": row["id"], "key": key}


def test_sizes():
    def jobs(size, album=False):
        return [{"post": "album" if album else str(i), "size": size} for i in range(20)]

    assert len(plan(jobs(2 * GB), 10 * GB, LIMITS)) == 5
    assert len(plan(jobs(2 * GB, True), 3 * GB, LIMITS)) == 1
    assert len(plan(jobs(1000), 10 * GB, LIMITS)) == 15
    assert not plan(jobs(2 * GB), 1 * GB, LIMITS)
    for pair in transport.schedule(["motion-gpu", "clip-cpu", "dino-gpu", "dino-cpu"], PROFILES):
        assert sum(PROFILES[n]["resources"]["ram_mib"] for n in pair) <= 16384
        assert len(pair) == len({PROFILES[n]["route"]["device"] for n in pair})
    assert list(transport.schedule(["clip-cpu", "dino-gpu"], PROFILES)) == [
        ["clip-cpu", "dino-gpu"]
    ]


def test_album_restarts_between_parts(tmp_path):
    s = source(tmp_path, n=10)
    for i in range(10):
        job = put(s, bytes([i]))
        with pytest.raises(Conflict):
            s.flow.ack(dict(job, key="a" * 64, op="verified"))
        assert (s.media / job["key"]).exists()
        s.flow.ack(dict(job, op="verified"))
        assert not (s.media / job["key"]).exists()
        s.flow.ack(dict(job, op="extracted"))
        s.db.close()
        s = Store(tmp_path)
    assert [i["pos"] for i in s.post("album")["items"]] == list(range(1, 11))
    folder = tmp_path / "restore"
    folder.mkdir()
    snapshot(tmp_path, folder)
    verify(folder)
    assert not list((folder / "media").iterdir())
    s.db.close()


def test_duplicate_holds_and_failed(tmp_path):
    s = source(tmp_path, n=2)
    one = put(s, b"a")
    two = put(s, b"a")
    s.flow.ack(dict(one, op="verified"))
    assert (s.media / one["key"]).exists()
    for _ in range(5):
        s.flow.ack(dict(two, op="error", error="network"))
    assert s.flow.status()["issues"][0]["stage"] == "failed"
    s.flow.control("retry", {"id": two["id"]})
    s.flow.ack(dict(two, op="verified"))
    assert not (s.media / one["key"]).exists()
    s.db.close()


def test_obsolete_speed_settings(tmp_path):
    s = source(tmp_path)
    with s.db:
        s.put("limits", {"telegram_mbps": 1, "pc_mbps": 2, "uploads": 1})
    for field in ("limits", "maxima"):
        assert {"telegram_mbps", "pc_mbps"}.isdisjoint(s.flow.status()[field])
    assert s.flow.limits["uploads"] == 1
    s.db.close()


def test_resume(tmp_path, monkeypatch):
    delay = Mock()
    monkeypatch.setattr(transport, "time", Mock(wraps=transport.time, sleep=delay))
    data = b"01234567890"
    key = hashlib.sha256(data).hexdigest()

    class Stream(io.BytesIO):
        status = 206
        headers: ClassVar = {"Content-Range": "bytes 4-10/11"}

    def fetch(path, span):
        assert span == (4, 10)
        return Stream(data[4:])

    job = {"key": key, "size": 11, "hold": True}
    (tmp_path / (key + ".part")).write_bytes(data[:4])
    assert transport.receive(NS(root=tmp_path, fetch=fetch), job, LIMITS)
    assert (tmp_path / key).read_bytes() == data
    delay.assert_not_called()


def test_worker_cleanup_requires_all_features(tmp_path, monkeypatch):
    s = source(tmp_path / "server")
    job = put(s, generate())
    r = Replica(
        tmp_path / "pc", {"recipes": [{"id": "pair", "encoders": ["clip-cpu", "dino-cpu"]}]}
    )
    p = transport.Pipeline(r)

    class Stream(io.BytesIO):
        status = 206
        headers: ClassVar = {"Content-Range": f"bytes 0-{len(generate()) - 1}/{len(generate())}"}

    r.fetch = lambda path, span: Stream(generate())
    p.api = lambda op, **data: s.flow.transfer(dict(data, op=op))
    monkeypatch.setattr(transport, "run_encoders", lambda *a: {})
    assert not p.transfer()
    assert not (s.media / job["key"]).exists()
    assert (r.root / job["key"]).exists()
    for i, name in enumerate(["clip-cpu", "dino-cpu"]):
        with r.db:
            r.db.execute("INSERT INTO features VALUES(?,?,?)", (job["key"], name, b"1234"))
        assert p.transfer() == bool(i)
    assert not (r.root / job["key"]).exists()
    assert list((r.root / "snapshots").glob("*.sqlite3"))
    assert s.flow.status()["rows"][0]["stage"] == "completed"
    s.db.close()
    r.db.close()


async def test_external_preview_and_range(tmp_path):
    s = source(tmp_path, False)
    job = put(s, generate())
    s.db.close()
    h = {"Authorization": "Bearer " + CFG["worker_key"]}
    owner = {"Authorization": "Bearer " + CFG["ui_key"]}
    async with TestClient(TestServer(make_app(tmp_path, CFG))) as c:
        path = "/api/worker/media/" + job["key"]
        assert (await c.get(path, headers=owner)).status == 401
        resp = await c.get(path, headers={**h, "Range": "bytes=5-12"})
        assert resp.status == 206 and await resp.read() == generate()[5:13]

        async def ack(op, **data):
            return await c.post("/api/worker/transfer", headers=h, json=dict(job, op=op, **data))

        path = tmp_path / "media" / job["key"]
        assert (await ack("verified")).status == 200 and path.exists()
        pic = transport.preview(path, "photo")
        assert (await ack("extracted", preview=pic)).status == 200
        assert not path.exists()
        res = await c.get("/api/media/" + job["key"], headers=owner)
        assert res.content_type == "image/webp" and await res.read() == base64.b64decode(pic)
        assert (await c.post("/api/pipeline", headers=owner, json={"op": "running"})).status == 409


async def test_bot_reuses_ids_only_after_approval(tmp_path):
    s = fixture(tmp_path)
    row = open_offer(s)
    msgs = [
        NS(message_id=i, photo=[NS(file_id=str(i))], video=NS(file_id=str(i))) for i in range(4)
    ]
    bot = NS(
        send_media_group=AsyncMock(return_value=msgs),
        send_message=AsyncMock(return_value=NS(message_id=10)),
    )
    pub = Publisher(
        s, {**CFG, "delivery_enabled": True}, bot, NS(verify=AsyncMock(return_value=True))
    )
    await pub.send(row)
    assert s.claim() is None
    assert s.vote(row["id"], 10, True)
    await pub.send(s.claim())
    assert [m.media for m in bot.send_media_group.await_args.kwargs["media"]] == [
        "0",
        "1",
        "2",
        "3",
    ]
    s.db.close()


async def test_inventory_only(tmp_path):
    s = Store(tmp_path)
    s.training(["-1"], 0, {"-1"})
    s.flow.control("inventory", {})
    rd = Reader.__new__(Reader)
    rd.s = s
    rd.allowed = {"-1"}
    rd.cfg = {"history_since": 1}
    m = NS(
        id=12,
        date=datetime.now(UTC).replace(microsecond=0),
        grouped_id=None,
        photo=NS(id=23),
        edit_date=None,
        message="",
        entities=[],
        file=NS(size=2 * GB + 1, mime_type="image/jpeg"),
        download_media=AsyncMock(),
    )
    rd.client = NS(get_messages=AsyncMock(return_value=[m]))
    await rd.collect("-1", True)
    assert s.flow.status()["issues"][0]["stage"] == "oversize"
    assert not s.flow.jobs()
    m.download_media.assert_not_called()
    s.db.close()


def test_finalization_only_after_transfer(tmp_path):
    s = source(tmp_path, n=2)
    s.complete_history("-1", 1)
    assert not s.flow.history_settled()
    for i in range(2):
        j = put(s, bytes([i]))
        s.flow.ack(dict(j, op="verified"))
        assert not s.flow.history_settled()
        s.flow.ack(dict(j, op="extracted"))
    assert s.flow.history_settled()
    s.db.close()


def test_snapshot_and_restore(tmp_path):
    s = source(tmp_path)
    job = put(s, b"image")
    folder = tmp_path / "copy"
    folder.mkdir()
    snapshot(tmp_path, folder)
    candidate = Store(folder)
    assert candidate.flow.jobs()[0]["stage"] == "downloaded"
    candidate.flow.recover()
    assert not candidate.flow.jobs() and candidate.flow.batch()[0]["key"] == job["key"]
    candidate.flow.failed(candidate.flow.batch()[0], "network")
    with candidate.db:
        candidate.db.execute("UPDATE parts SET retry=0")
    assert not candidate.flow.jobs() and candidate.flow.batch()[0]["key"] == job["key"]
    assert s.flow.jobs()[0]["stage"] == "downloaded"
    candidate.db.close()
    s.db.close()


async def test_server_pause_guard(tmp_path):
    s = source(tmp_path)
    put(s, b"foo")
    s.db.close()
    async with TestClient(TestServer(make_app(tmp_path, CFG))) as c:
        result = await c.post(
            "/api/worker/transfer",
            json={"op": "poll", "status": {}},
            headers={"Authorization": "Bearer " + CFG["worker_key"]},
        )
        body = await result.json()
        assert body["mode"] == "paused" and not body["jobs"]


def test_calibration_cutoff():
    from app.worker import evaluate

    scores = {
        "a": [[0.9, 1, "photo"], [0.6, 1, "video"], [0.35, -1, "video"]],
        "b": [[0.91, 1, "photo"]],
    }
    summary, cuts = evaluate({"scores": scores, "threshold": 80, "calibrate": True}, lambda _: None)
    assert cuts == {"a": 60}
    assert summary["a"] == {"seen": 3, "hits": 1, "selected": 1, "positive": 2}


def test_missing_file_recovery_and_cancel(tmp_path):
    s = source(tmp_path)
    job = put(s, b"test")
    s.flow.ack(dict(job, op="verified"))
    s.flow.ack(dict(job, op="missing"))
    assert s.flow.batch()[0]["key"] == job["key"]
    s.training([], 1, {"-1"})
    pair = [job["id"], job["key"]]
    data = s.flow.transfer({"op": "poll", "receipts": [pair], "status": {}})
    assert data["cancelled"] == [pair] and not data["jobs"]
    s.db.close()


async def test_ingest_pipeline(tmp_path, monkeypatch):
    s = source(tmp_path)
    s.db.execute("DELETE FROM parts")
    photo = generate()

    async def download(file, progress_callback):
        from pathlib import Path

        Path(file).write_bytes(photo)
        await progress_callback(len(photo), len(photo))
        return file

    m = NS(
        id=7,
        date=datetime.now(UTC).replace(microsecond=0),
        grouped_id=None,
        photo=NS(id=33),
        edit_date=None,
        message="",
        entities=[],
        file=NS(size=len(photo), mime_type="image/jpeg"),
        download_media=download,
    )
    rd = Reader.__new__(Reader)
    rd.s = s
    rd.allowed = {"-1"}
    rd.cfg = {"history_since": 1}
    rd.client = NS(get_messages=AsyncMock(return_value=[m]))
    await rd.collect("-1", True)
    assert len(s.flow.batch()) == 1
    s.flow.control("paused", {})
    await rd.drain()
    assert not list(s.media.iterdir())
    s.flow.control("running", {})
    delay = AsyncMock()
    with monkeypatch.context() as patch:
        patch.setattr(asyncio, "sleep", delay)
        await rd.drain()
    delay.assert_not_awaited()
    assert s.get("server_speed") > 0
    assert s.post("history:1:-1:7")["items"][0]["key"] == hashlib.sha256(photo).hexdigest()
    assert s.flow.jobs()[0]["size"] == len(photo)
    s.db.close()


async def test_oversized_bot_delivery_is_not_replayed(tmp_path):
    s = fixture(tmp_path)
    row = open_offer(s)
    import json

    items = json.loads(row["items"])
    items[0]["bytes"] = 51 * 1024 * 1024
    row["items"] = json.dumps(items)
    pub = Publisher(
        s, {**CFG, "delivery_enabled": True}, NS(), NS(verify=AsyncMock(return_value=True))
    )
    await pub.send(row)
    assert not s.claim()
    assert s.db.execute("SELECT state FROM offers").fetchone()[0] == "unsupported"
    s.db.close()


def test_oversize_preserves_other_slots(tmp_path):
    s = source(tmp_path, n=2)
    with s.db:
        s.db.execute("UPDATE parts SET stage='oversize' WHERE slot=1")
    put(s, generate())
    (item,) = s.post("album")["items"]
    assert item["pos"] == 2 and item["origin"] == [0, 1]
    assert s.flow.status()["issues"][0]["stage"] == "oversize"
    s.db.close()


async def test_resumed_http_transfer(tmp_path):
    s = source(tmp_path / "server")
    data = b"t" * (transport.CHUNK + 128)
    with s.db:
        s.db.execute("UPDATE parts SET size=?", (len(data),))
    job = put(s, data)
    s.db.close()
    async with TestServer(
        make_app(tmp_path / "server", {**CFG, "collection_allowed": True})
    ) as srv:

        def run():
            r = Replica(
                tmp_path / "pc", {**CFG, "url": str(srv.make_url("/")).rstrip("/"), "recipes": []}
            )
            try:
                p = transport.Pipeline(r)
                (j,) = p.poll("test")["jobs"]
                part = r.root / (job["key"] + ".part")
                part.write_bytes(data[:100])
                assert transport.receive(r, j, LIMITS)
                assert (r.root / job["key"]).read_bytes() == data
                p.ack(j, "verified")
                assert not part.exists()
            finally:
                r.db.close()

        await asyncio.to_thread(run)
        assert not (tmp_path / "server" / "media" / job["key"]).exists()


def test_deferred_partner_keeps_successful_result(tmp_path, monkeypatch):
    rep = Replica(tmp_path, {"recipes": [{"encoders": ["dino-cpu", "siglip-gpu"]}]})
    calls = []
    key = "f" * 64

    def stub(root, cfg, name, items):
        calls.append(name)
        if name == "dino-cpu" and calls.count(name) == 1:
            return {}, {}, True
        return {key: b"vector"}, {}, False

    monkeypatch.setattr(transport, "ProcessPoolExecutor", transport.ThreadPoolExecutor)
    monkeypatch.setattr(transport, "encode", stub)
    job = {"key": key, "item": {"kind": "photo"}}
    try:
        for _ in range(2):
            assert transport.run_encoders(rep, [job], lambda _: True) == {}
        assert calls.count("dino-cpu") == 2
        assert calls.count("siglip-gpu") == 1
        assert rep.db.execute("SELECT count(*) FROM features").fetchone()[0] == 2
    finally:
        rep.db.close()


def test_blocked_tail_is_fair_and_durable(tmp_path, monkeypatch):
    clock = [100000]
    monkeypatch.setattr("app.flow.now", lambda: clock[0])
    s = source(tmp_path)
    try:
        with s.db:
            for i in range(152):
                s.flow.register(
                    str(i),
                    "-1",
                    1,
                    True,
                    {"stamp": 123, "caption": "", "entities": []},
                    [{"origin": [i], "pos": 1, "fingerprint": "f", "kind": "photo", "bytes": 10}],
                )
        for i in range(152):
            job = put(s, str(i).encode())
            s.flow.ack(dict(job, op="verified"))
            s.flow.ack(dict(job, op="deferred"))
        fresh = put(s, b"fresh")
        assert [x["id"] for x in s.flow.jobs()] == [fresh["id"]]
        assert s.flow.status()["delayed"] == 152
        assert not s.flow.status()["issues"]
        clock[0] += 120
        jobs = s.flow.jobs()
        assert jobs[0]["stage"] == "verified"
        assert not jobs[0]["hold"]
        assert jobs[1]["id"] == fresh["id"]
        assert s.flow.jobs(room=0)[0]["stage"] == "verified"
        assert not s.db.execute("SELECT sum(tries) FROM parts").fetchone()[0]
        s.flow.control("paused", {})
        assert not s.flow.jobs()
    finally:
        s.db.close()


def test_wait_for_video_does_not_prevent_photo(tmp_path, monkeypatch):
    r = Replica(tmp_path, {"recipes": [{"encoders": ["audio-gpu", "clip-cpu", "siglip-gpu"]}]})
    calls = []

    def stub(root, cfg, name, items):
        calls.append(name)
        if name == "audio-gpu":
            return {}, {}, "ram"
        return dict.fromkeys(items, b"vector"), {}, False

    monkeypatch.setattr(transport, "ProcessPoolExecutor", transport.ThreadPoolExecutor)
    monkeypatch.setattr(transport, "encode", stub)
    jobs = [{"key": kind, "item": {"kind": kind}} for kind in ("video", "photo")]
    try:
        waits = {}
        assert transport.run_encoders(r, jobs, lambda _: True, waits) == {}
        assert waits["audio-gpu"]["reason"] == "ram"
        assert r.db.execute("SELECT count(*) FROM features").fetchone()[0] == 4
        transport.run_encoders(r, jobs, lambda _: True, waits)
        assert len(calls) == 3
        waits["audio-gpu"]["retry"] = 0
        transport.run_encoders(r, jobs, lambda _: False, waits)
        assert len(calls) == 3
        transport.run_encoders(r, jobs, lambda _: True, waits)
        assert calls.count("audio-gpu") == 2
    finally:
        r.db.close()


def test_partial_batch_recovers_on_both_hosts(tmp_path, monkeypatch):
    s = source(tmp_path / "vps")
    raw = generate()
    job = put(s, raw)
    cfg = {"recipes": [{"id": "test", "encoders": ["clip-cpu", "siglip-gpu"]}]}
    calls = []
    clock = [200000]
    monkeypatch.setattr("app.flow.now", lambda: clock[0])
    monkeypatch.setattr(transport, "now", lambda: clock[0])

    def stub(root, cfg, name, items):
        calls.append(name)
        if name == "siglip-gpu" and calls.count(name) == 1:
            return {}, {}, "ram"
        return dict.fromkeys(items, b"feature"), {}, False

    monkeypatch.setattr(transport, "ProcessPoolExecutor", transport.ThreadPoolExecutor)
    monkeypatch.setattr(transport, "encode", stub)

    class Stream(io.BytesIO):
        status = 206
        headers: ClassVar = {"Content-Range": f"bytes 0-{len(raw) - 1}/{len(raw)}"}

    path = tmp_path / "pc" / job["key"]

    def start():
        rep = Replica(tmp_path / "pc", cfg)
        p = transport.Pipeline(rep)
        p.api = lambda op, **data: s.flow.transfer(dict(data, op=op))
        return p

    p = start()
    p.rep.fetch = lambda path, span: Stream(raw)
    assert not p.transfer()
    assert path.exists() and not (s.media / job["key"]).exists()
    assert s.flow.status()["delayed"] == 1
    assert p.db.execute("SELECT ready FROM receipts").fetchone()[0] == 0
    p.db.close()
    s.db.close()
    s = Store(tmp_path / "vps")
    s.flow.recover()
    p = start()
    try:
        assert not p.transfer()
        clock[0] += 61
        assert p.transfer()
        assert not path.exists()
        assert calls.count("clip-cpu") == 1 and calls.count("siglip-gpu") == 2
        assert s.flow.status()["last_completed"] == clock[0]
        assert s.flow.status()["delayed"] == 0
        assert not p.db.execute("SELECT 1 FROM receipts").fetchone()
        s.flow.control("paused", {})
        assert not p.transfer()
        assert p.rep.pipeline_mode == "paused"
    finally:
        p.db.close()
        s.db.close()


def test_small_photo_can_pass_full_pc_batch(tmp_path):
    s = source(tmp_path)
    try:
        with s.db:
            for i in range(160):
                s.flow.register(
                    str(i),
                    "-1",
                    1,
                    True,
                    {"stamp": 1, "caption": "", "entities": []},
                    [
                        {
                            "origin": [i],
                            "pos": 1,
                            "fingerprint": "f",
                            "kind": "video",
                            "bytes": 600_000_000,
                        }
                    ],
                )
            s.db.execute(
                "UPDATE parts SET stage='downloaded',key=?,hold=1,size=600000000", ("a" * 64,)
            )
            s.db.execute("UPDATE parts SET size=1000000,key=? WHERE post='159'", ("b" * 64,))
        assert not any(x["post"] == "159" for x in s.flow.jobs())
        assert [x["post"] for x in s.flow.jobs(room=100_000_000)] == ["159"]
    finally:
        s.db.close()


def test_wait_codes_do_not_leak_private_details():
    assert transport.wait_code(Exception("ram")) == "ram"
    assert transport.wait_code(Exception("private data")) == "unknown"
    assert transport.wait_code(InterruptedError()) == "paused"


def test_resource_calibration():
    assert {
        k: p["resources"]["ram_mib"]
        for k, p in PROFILES.items()
        if k.startswith(("clip", "dino", "motion", "siglip", "audio"))
    } == {
        "clip-cpu": 2048,
        "dino-cpu": 2048,
        "dino-gpu": 4096,
        "motion-cpu": 4096,
        "motion-gpu": 6144,
        "audio-gpu": 6144,
        "siglip-gpu": 8192,
    }


def test_cpu_refusal_in_pair_retries_once_alone(tmp_path, monkeypatch):
    rep = Replica(tmp_path, {"recipes": [{"encoders": ["clip-cpu", "dino-gpu"]}]})
    calls = []
    phases = []

    def stub(root, cfg, name, items):
        calls.append(name)
        if name == "clip-cpu" and calls.count(name) != 2:
            return {}, {}, "cpu"
        return dict.fromkeys(items, b"vector"), {}, False

    monkeypatch.setattr(transport, "ProcessPoolExecutor", transport.ThreadPoolExecutor)
    monkeypatch.setattr(transport, "encode", stub)
    try:
        waits = {}

        def process(key):
            jobs = [{"key": key, "item": {"kind": "photo"}}]
            return transport.run_encoders(rep, jobs, lambda s: phases.append(s) or True, waits)

        assert process("one") == {}
        assert not waits and phases == ["clip-cpu · dino-gpu", "clip-cpu"]
        assert calls.count("dino-gpu") == 1
        assert process("two") == {}
        assert calls.count("clip-cpu") == 4
        assert waits["clip-cpu"]["reason"] == "cpu"
        assert rep.db.execute("SELECT count(*) FROM features").fetchone()[0] == 3
    finally:
        rep.db.close()


def test_rated_receipt_after_reset(tmp_path):
    s = source(tmp_path, history=False)
    j = put(s, generate())
    s.flow.ack({**j, "op": "verified"})
    s.predict("album", "v1", [0.7], ["-"])
    s.review("album", 0, [1], ["-"])
    with s.db:
        s.reset_learning()
    pic = transport.preview(s.media / j["key"], "photo")
    s.flow.ack({**j, "op": "extracted", "preview": pic})
    receipts = [[j["id"], j["key"]]]
    status = s.flow.transfer({"op": "poll", "status": {}, "receipts": receipts})
    assert status["done"] == receipts
    s.db.close()
