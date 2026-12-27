import hashlib
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from aiohttp.test_utils import TestClient, TestServer
from telethon.tl.types import InputPeerChannel

from app.server import make_app
from app.store import Conflict, Store
from app.telegram import Publisher, channels, format_post
from app.worker import Replica

CFG = {
    "ui_key": "U" * 36,
    "worker_key": "W" * 36,
    "owner": 23,
    "target": -1002,
    "review": -1001,
    "footer": "[Channel](https://example.org)",
    "processing_enabled": False,
    "delivery_enabled": False,
}


def items(n):
    return [
        {
            "key": hashlib.sha256(str(i).encode()).hexdigest(),
            "kind": "video" if i == 2 else "photo",
            "pos": i + 1,
            "bytes": 2,
            "mime": "video/mp4" if i == 2 else "image/jpeg",
        }
        for i in range(n)
    ]


def fixture(path):
    s = Store(path, [23, -1001, -1002])
    s.sources(["a"], 0, {"a", "b"})
    s.add("p", "a", 123, False, items(9), "Test")
    s.predict(
        "p",
        "cpu",
        [0.95, 0.1, 0.7, 0, 0, 0.8, 0.4, 0.3, 1],
        ["A", "-", "A", "-", "-", "-", "-", "-", "B"],
    )
    with s.db:
        s.put("model", "cpu")
    return s


def open_offer(s):
    if not s.post("p")["review"]:
        s.review("p", 0, [1, -1, 1, -1, -1, 1, -1, -1, 1], ["?"] * 9)
        with s.db:
            s.put("round", 2)
    with s.db:
        s.put("mode", "review")
    batch = s.batch("cpu", 70)
    assert [x["pos"] for x in batch["rows"][0]["items"]] == [1, 3, 6, 9]
    assert s.release("cpu", 70, batch["tag"]) == 1
    return s.claim()


def test_single_shoot_is_always_separate(tmp_path):
    s = Store(tmp_path)
    s.add("solo", "a", 125, False, items(1))
    with pytest.raises(Conflict):
        s.review("solo", 0, [1], [])
    s.review("solo", 0, [1], ["A"])
    assert s.post("solo")["review"] == {"votes": [1], "groups": ["-"]}


def test_gate_and_blind(tmp_path):
    s = fixture(tmp_path)
    before = s.batch("cpu", 70)
    assert not before["rows"]
    s.review("p", 0, [1, -1, 1, -1, -1, 1, -1, -1, 1], ["?"] * 9)
    assert not s.claim()
    s.predict("p", "late", [1] * 9, ["?"] * 9)
    assert not s.metrics()
    assert not s.batch("cpu", 0)["rows"]
    with s.db:
        s.put("round", 2)
    assert list(s.metrics()) == ["cpu"]
    with pytest.raises(Conflict):
        s.release("cpu", 70, before["tag"])
    with pytest.raises(Conflict):
        s.release("cpu", 70, s.batch("cpu", 70)["tag"])
    row = open_offer(s)
    assert row["state"] == "sending"
    assert not s.claim()
    assert not s.batch("cpu", 70)["rows"]
    s.db.close()
    s = Store(tmp_path)
    assert not s.claim()
    assert s.db.execute("SELECT state FROM offers").fetchone()[0] == "uncertain"


@pytest.mark.parametrize("yes", [True, False])
async def test_telegram(tmp_path, yes):
    s = fixture(tmp_path)
    row = open_offer(s)
    bot = NS(
        send_media_group=AsyncMock(return_value=[NS(message_id=4)] * 4),
        send_message=AsyncMock(return_value=NS(message_id=7)),
    )
    reader = NS(verify=AsyncMock(return_value=True))
    pub = Publisher(s, {**CFG, "delivery_enabled": True}, bot, reader)
    await pub.send(row)
    assert bot.send_media_group.call_args.args[0] == CFG["review"]
    assert len(bot.send_media_group.call_args.kwargs["media"]) == 4
    assert bot.send_message.await_count == 1
    q = NS(
        message=NS(chat=NS(id=-1001), message_id=7, edit_reply_markup=AsyncMock()),
        from_user=NS(id=42),
        answer=AsyncMock(),
        data=("yes:" if yes else "no:") + row["id"],
    )
    await pub.callback(q)
    assert not s.claim()
    q.from_user.id = 23
    q.message.message_id = 88
    await pub.callback(q)
    assert not s.claim()
    q.message.message_id = 7
    await pub.callback(q)
    await pub.callback(q)
    final = s.claim()
    if yes:
        changed = Publisher(s, {**CFG, "delivery_enabled": True, "target": -555}, bot, reader)
        with pytest.raises(ValueError):
            await changed.send(final)
        assert bot.send_media_group.await_count == 1
        await pub.send(final)
        assert bot.send_media_group.call_args.args[0] == CFG["target"]
        assert bot.send_message.await_count == 1
    else:
        assert not final
    assert not s.claim()
    assert s.db.execute("SELECT count(*) FROM events WHERE kind='telegram'").fetchone()[0] == 1


def test_revocation(tmp_path):
    s = fixture(tmp_path)
    row = open_offer(s)
    with s.db:
        s.db.execute("UPDATE offers SET state='pending',control=8")
    s.sources([], 1, set())
    assert not s.vote(row["id"], 8, True)
    assert not s.claim()
    with pytest.raises(Conflict):
        s.sources(["a"], 1, {"a"})
    with pytest.raises(Conflict):
        s.sources(["a"], 2, set())


def test_catalog():
    d = NS(entity=NS(broadcast=True, username="example"), name="Channel", id=-1000000000001)
    f = NS(id=4, title="Set", include_peers=[InputPeerChannel(1, 1)], pinned_peers=[])
    data = channels([d], [f], set())
    assert data["channels"][0]["folders"] == ["4"]
    assert not channels([d], [f], {d.id})["channels"]


async def test_api(tmp_path):
    s = fixture(tmp_path)
    s.db.close()
    async with TestClient(TestServer(make_app(tmp_path, CFG))) as c:
        ui = {"Authorization": "Bearer " + CFG["ui_key"]}
        worker = {"Authorization": "Bearer " + CFG["worker_key"]}
        assert (await c.get("/healthz")).status == 200
        assert (await c.get("/api/state")).status == 401
        assert (await c.get("/api/state", headers=worker)).status == 401
        assert (await c.post("/api/worker/sync", headers=ui, json={})).status == 401
        incoming = await (await c.post("/api/worker/sync", headers=worker, json={})).json()
        assert len(incoming["posts"]) == 1
        state = await (await c.get("/api/state", headers=ui)).json()
        assert "scores" not in state["current"]
        assert (
            await c.post(
                "/api/settings", headers=ui, json={"mode": "auto", "threshold": 1, "model": "cpu"}
            )
        ).status == 409
        assert (
            await c.post("/api/release", headers=ui, json={"tag": "", "threshold": 0})
        ).status == 409
        assert (await c.post("/api/vote", headers=ui, json={})).status == 404


def test_replica(tmp_path):
    import io

    r = Replica(tmp_path, {})
    key = hashlib.sha256(b"0").hexdigest()
    data = {
        "posts": [{"seq": 1, "id": "p", "items": [{"key": key}], "invalid": 0}],
        "events": [],
        "invalid": [],
        "round": 1,
    }
    r.fetch = lambda path, *a: io.BytesIO(json.dumps(data).encode() if path == "sync" else b"bad")
    with pytest.raises(OSError):
        r.sync()
    assert not r.snapshot()
    r.fetch = lambda path, *a: io.BytesIO(json.dumps(data).encode() if path == "sync" else b"0")
    r.sync()
    r.sync()
    assert len(r.snapshot()) == 1


def test_caption():
    post = {"items": items(2), "caption": "🎞\nhttps://example.org", "entities": []}
    text, ents = format_post(post, items(2), CFG["footer"], False)
    assert text == "🎞\n\nChannel" and ents[0].offset == 4
    assert format_post(post, items(1), CFG["footer"], False)[0] == "Channel"
