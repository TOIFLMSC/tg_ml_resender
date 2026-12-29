import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp.test_utils import TestClient, TestServer
from telethon.errors import FloodWaitError

from app.connection import TelegramConnection
from app.server import make_app
from app.telegram import Reader

from .test_flow import CFG
from .test_round_robin import order, setup
from .test_source_modes import HEADERS, message


async def test_per_channel_delays_and_activity_reset(tmp_path, monkeypatch):
    now = 0
    monkeypatch.setattr("app.telegram.monotonic", lambda: now)
    pages = {"-1": [message(1)], "-2": []}
    rd = setup(tmp_path, pages)

    async def poll(at, *peers):
        nonlocal now
        now = at
        rd.client.get_messages.reset_mock()
        await rd.collect_sources()
        assert [c.args[0] for c in rd.client.get_messages.await_args_list] == list(peers)

    await poll(0, -1, -2)
    await poll(99)
    pages["-1"].append(message(2))
    await poll(100, -1)
    await poll(199)
    await poll(200, -2, -1)
    await poll(400, -1)
    await poll(499)
    await poll(500, -2)
    await poll(700, -1)
    await poll(1099)
    await poll(1100, -2)
    await poll(1300, -1)
    pages["-2"].append(message(3))
    await poll(1699)
    await poll(1700, -2)
    await poll(1799)
    await poll(1800, -2)
    assert order(rd.s) == ["-1", "-1", "-2"]


async def test_reconnect_fresh_album_and_backlog_do_not_wait(tmp_path, monkeypatch):
    monkeypatch.setattr("app.telegram.monotonic", lambda: 0)
    fresh = message(2, 44)
    fresh.date = datetime.now(UTC)
    pages = {"-1": [message(1), fresh], "-2": []}
    rd = setup(tmp_path, pages)
    await rd.collect_sources()
    assert rd.s.get("cursor:-1") == 1
    pages["-1"] = [message(2, 44), message(3, 44)]
    pages["-2"] = [message(1)]
    rd.s.sources(["-1"], 1, rd.allowed)
    rd.s.sources(["-1", "-2"], 2, rd.allowed, "date", "2026-07-16")
    await rd.collect_sources()
    assert rd.s.get("cursor:-1") == 3
    assert rd.s.get("cursor:-2") == 1
    assert order(rd.s) == ["-1", "-2", "-1"]


async def test_catalog_flood_blocks_new_pages_and_downloads(tmp_path, monkeypatch):
    now = 1_800_000_000
    monkeypatch.setattr("app.telegram.time.time", lambda: now)
    rd = setup(tmp_path, {"-1": [message(1)], "-2": [message(1)]})
    await rd.ingest("-1", [message(1)], False)
    rd.note_flood(FloodWaitError(request=None, capture=70))
    await rd.collect_sources()
    await rd.drain()
    with pytest.raises(BufferError, match="Paused"):
        await rd.materialize("-1", {}, expected="known")
    rd.client.get_messages.assert_not_awaited()
    waits = []

    async def sleep(delay):
        nonlocal now
        waits.append(delay)
        now += delay
        if len(waits) == 1:
            rd.note_flood(FloodWaitError(request=None, capture=20))

    monkeypatch.setattr(asyncio, "sleep", sleep)
    await rd.wait_flood(FloodWaitError(request=None, capture=3))
    assert waits == [71, 21]
    assert not rd.s.get("reader_retry_at")
    await rd.collect_sources()
    assert rd.client.get_messages.await_count == 2


async def test_catalog_hourly_and_manual_single_flight(tmp_path, monkeypatch):
    instant = 10_000
    monkeypatch.setattr("app.telegram.time.time", lambda: instant)
    started, release = asyncio.Event(), asyncio.Event()

    def attach(conn):
        rd = Reader.__new__(Reader)
        rd.s, rd.ready = conn.s, True
        rd.client = Mock()
        rd.client.is_connected.return_value = True
        rd.client.disconnect = AsyncMock()
        conn.reader = rd

        async def refresh():
            started.set()
            await release.wait()
            with rd.s.db:
                rd.s.put("catalog", {"channels": [{"id": "new"}], "folders": []})
                rd.s.put("catalog_time", int(instant))

        rd.refresh = AsyncMock(side_effect=refresh)
        with rd.s.db:
            rd.s.put("catalog_time", int(instant) - 3599)
        assert not rd.catalog_due()
        conn.listener = asyncio.create_task(rd.run())
        connections.append(conn)

    connections = []
    monkeypatch.setattr(TelegramConnection, "restore", attach)
    async with TestClient(TestServer(make_app(tmp_path, CFG)), headers=HEADERS) as c:
        rd = connections[0].reader
        assert not started.is_set()
        assert (await c.post("/api/refresh", json={})).status == 200
        await asyncio.wait_for(started.wait(), 1)
        assert (await c.post("/api/refresh", json={})).status == 200
        status = await (await c.get("/api/state?scope=catalog")).json()
        assert not status.get("catalog_time") and "catalog" not in status
        release.set()
        await asyncio.sleep(0)
        status = await (await c.get("/api/state?scope=catalog")).json()
        assert status["catalog"]["channels"] == [{"id": "new"}]
        assert "current" not in status
        assert rd.refresh.await_count == 1
        instant += 3599
        assert not rd.catalog_due()
        instant += 1
        assert rd.catalog_due()
