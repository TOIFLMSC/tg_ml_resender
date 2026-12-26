import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

from aiohttp.test_utils import TestClient, TestServer
from telethon.errors import FloodWaitError

from app.server import make_app
from app.store import Store
from app.telegram import Reader, channels

from .test_flow import CFG, items

AUTH = {"Authorization": "Bearer " + CFG["ui_key"]}


async def test_training_dates(tmp_path):
    s = Store(tmp_path)
    with s.db:
        s.put("catalog", {"channels": [{"id": "-1"}, {"id": "-2"}], "folders": []})
    s.db.close()
    cfg = {**CFG, "history_since": 1784149200}
    async with TestClient(TestServer(make_app(tmp_path, cfg))) as c:
        req = {"ids": ["-1", "-2"], "rev": 0, "dates": {"-1": "2026-07-16", "-2": "2026-08-02"}}
        for bad in [
            {"-1": "2026-07-01"},
            {"-1": "2026-02-30", "-2": "2026-01-01"},
            {"-1": "2999-01-01", "-2": "2026-01-01"},
            None,
        ]:
            assert (
                await c.post("/api/training", headers=AUTH, json={**req, "dates": bad})
            ).status == 409
        assert (await c.post("/api/training", headers=AUTH, json=req)).status == 200
        state = await (await c.get("/api/state", headers=AUTH)).json()
        assert state["training_dates"] == req["dates"]
        assert not state["sources"]
    s = Store(tmp_path)
    rd = Reader.__new__(Reader)
    rd.s = s
    rd.allowed = set(req["ids"])
    rd.cfg = cfg
    rd.client = NS(get_messages=AsyncMock(return_value=[]))
    await rd.collect("-2", True)
    assert rd.client.get_messages.call_args.kwargs["offset_date"] == datetime(
        2026, 8, 1, 20, 59, 59, tzinfo=UTC
    )
    await rd.collect("-1", True)
    assert s.get("history_done")
    s.add("old", "-2", 100, True, items(1))
    s.training(req["ids"], 1, rd.allowed, {"-1": "2026-07-16", "-2": "2026-08-01"})
    assert s.get("training") == {"-1": 1, "-2": 2}
    assert not s.get("history_done")
    assert s.db.execute("SELECT invalid FROM posts WHERE id='old'").fetchone()[0]
    await rd.collect("-1", True)
    assert rd.client.get_messages.call_count == 2
    await rd.collect("-2", True)
    assert s.get("history_done")
    s.db.close()


async def test_avatar(tmp_path):
    from app.telegram import AvatarCache

    photo = NS(photo_id=1234567890123456789, stripped_thumb=bytes([1, 22, 22, 42]))
    entity = NS(photo=photo, broadcast=True, username=None)
    d = NS(id=-1, name="Test", entity=entity)
    row = channels([d], [], set())["channels"][0]
    assert row["photo"] == str(photo.photo_id) and row["thumb"].startswith("/9j/")
    client = NS(download_profile_photo=AsyncMock(return_value=b"\xff\xd8\xffabc"))
    cache = AvatarCache(tmp_path)
    cache.update([d], {"-1"})
    args = client, "-1", row["photo"]
    results = await asyncio.gather(cache.get(*args), cache.get(*args))
    assert results[0] == results[1] and results[0].read_bytes() == b"\xff\xd8\xffabc"
    client.download_profile_photo.assert_awaited_once_with(entity, file=bytes, download_big=False)
    cache = AvatarCache(tmp_path)
    cache.update([d], {"-1"})
    assert await cache.get(*args) == results[0]
    assert client.download_profile_photo.await_count == 1
    assert await cache.get(client, "-3", row["photo"]) is None
    photo.photo_id = 42
    cache.update([d], {"-1"})
    assert await cache.get(*args) is None
    client.download_profile_photo.side_effect = FloodWaitError(request=None, capture=42)
    assert await cache.get(client, "-1", "42") is None
    assert await cache.get(client, "-1", "42") is None
    assert client.download_profile_photo.await_count == 2
    async with TestClient(TestServer(make_app(tmp_path, CFG))) as c:
        assert (await c.get("/api/avatar/-1/42")).status == 401
        assert (await c.get("/api/avatar/-1/42", headers=AUTH)).status == 404


def test_legacy_midday_cursor_is_not_reused(tmp_path):
    s = Store(tmp_path)
    s.training(["-1"], 0, {"-1"})
    s.complete_history("-1", 1)
    s.training(["-1"], 1, {"-1"}, {"-1": "2026-07-16"}, 1784149200 + 60)
    assert s.get("training") == {"-1": 2}
    assert not s.get("history_done")
    s.db.close()


async def test_midnight_included(tmp_path):
    s = Store(tmp_path)
    rd = Reader.__new__(Reader)
    rd.s = s
    rd.cfg = {}
    rd.allowed = {"-1"}
    s.training(["-1"], 0, rd.allowed, {"-1": "2026-07-16"})
    part = [
        NS(id=i + 1, grouped_id=None, date=datetime.fromtimestamp(stamp, UTC))
        for i, stamp in enumerate([1784149199, 1784149200])
    ]
    rd.client = NS(get_messages=AsyncMock(return_value=part))
    rd.ingest = AsyncMock()
    await rd.collect("-1", True)
    rd.ingest.assert_awaited_once_with("-1", [part[-1]], True, 1)
    s.db.close()


async def test_avatar_route(tmp_path, monkeypatch):
    from app.connection import TelegramConnection
    from app.telegram import AvatarCache

    raw = b"\xff\xd8\xffjpeg"
    client = NS(download_profile_photo=AsyncMock(return_value=raw))
    entity = NS(photo=NS(photo_id=42))
    cache = AvatarCache(tmp_path)
    cache.update([NS(id=-1, entity=entity)], {"-1"})

    def restore(self):
        self.reader = NS(avatars=cache, client=client)

    monkeypatch.setattr(TelegramConnection, "restore", restore)
    monkeypatch.setattr(TelegramConnection, "ready", property(lambda self: True))
    async with TestClient(TestServer(make_app(tmp_path, CFG))) as c:
        url = "/api/avatar/-1/42"
        r = await c.get(url, headers=AUTH)
        assert r.status == 200 and await r.read() == raw
        assert r.content_type == "image/jpeg"
        assert (
            await c.get(url, headers={"Authorization": "Bearer " + CFG["worker_key"]})
        ).status == 401
        assert (await c.get("/api/avatar/-1/43", headers=AUTH)).status == 404
        assert client.download_profile_photo.await_count == 1


def test_historical_moscow_offset():
    from app.store import history_start

    assert history_start("2014-05-01") == datetime(2014, 4, 30, 20, tzinfo=UTC).timestamp()
