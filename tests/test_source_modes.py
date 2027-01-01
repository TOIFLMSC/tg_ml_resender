from datetime import UTC, datetime
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from aiohttp.test_utils import TestClient, TestServer
from telethon.tl.types import PeerChat

from app.connection import TelegramConnection
from app.server import make_app
from app.store import Conflict, Store, history_start
from app.telegram import Reader

from .test_flow import CFG, items

HEADERS = {"Authorization": "Bearer " + CFG["ui_key"]}


def reader(store):
    rd = Reader.__new__(Reader)
    rd.allowed = {"-1", "-2", "-3"}
    rd.s = store
    rd.cfg = CFG
    rd.client = AsyncMock()
    rd.client.get_messages.return_value = []
    return rd


def message(i, group=None, size=10):
    return NS(
        id=i,
        date=datetime(2026, 8, 1, tzinfo=UTC),
        grouped_id=group,
        photo=NS(id=i),
        edit_date=None,
        message="",
        entities=[],
        file=NS(size=size, mime_type="image/jpeg"),
    )


async def test_unread_snapshot_at_save(tmp_path, monkeypatch):
    s = Store(tmp_path)
    with s.db:
        s.put("catalog", {"channels": [{"id": "-1"}, {"id": "-2"}], "folders": []})
    rd = reader(s)
    s.db.close()
    monkeypatch.setattr(TelegramConnection, "ready", property(lambda self: True))
    monkeypatch.setattr(TelegramConnection, "restore", lambda self: setattr(self, "reader", rd))
    request = {"ids": ["-1", "-2"], "rev": 0, "start": "unread"}
    async with TestClient(TestServer(make_app(tmp_path, CFG)), headers=HEADERS) as c:
        rd.client.return_value = NS(dialogs=[])
        assert (await c.post("/api/sources", json=request)).status == 409
        assert (await (await c.get("/api/state")).json())["sources"] == []
        rd.client.return_value = NS(
            dialogs=[
                NS(peer=PeerChat(2), unread_count=0, read_inbox_max_id=4, top_message=16),
                NS(peer=PeerChat(1), unread_count=2, read_inbox_max_id=0, top_message=7),
            ]
        )
        rd.client.get_messages.return_value = [message(6)]
        assert (await c.post("/api/sources", json=request)).status == 200
        state = await (await c.get("/api/state")).json()
        assert state["source_starts"]["-1"]["mode"] == "unread"
        assert state["round_limit"] == 50
        assert (await c.post("/api/sources", json=request)).status == 409
    rd.s = Store(tmp_path)
    rd.client.get_messages.return_value = [message(6), message(7)]
    await rd.collect("-1", False)
    assert rd.client.get_messages.await_args.kwargs["min_id"] == 0
    rd.client.get_messages.return_value = []
    await rd.collect("-1", False)
    assert rd.client.get_messages.await_args.kwargs["min_id"] == 7
    await rd.collect("-2", False)
    assert rd.client.get_messages.await_args.kwargs["min_id"] == 16
    assert rd.client.await_count == 2
    rd.s.db.close()


async def test_live_unread_switch_keeps_existing_subscriptions_and_progress(tmp_path):
    s = Store(tmp_path)
    ids = [f"-1008{i}" for i in range(1, 34)]
    with s.db:
        s.put("catalog", {"channels": [{"id": i} for i in ids], "folders": []})
    s.sources(ids, 0, set(ids), "unread", borders=dict.fromkeys(ids, (11, 10)))
    with s.db:
        s.put("cursor:" + ids[0], 99)
        s.put("source_reads", {ids[0]: {"upto": 91}})
        s.put("inbox", {"source": "-10099"})
        s.put("sources", {**s.get("sources"), "-10099": 101})
    sources, starts = s.get("sources"), s.get("source_starts")
    s.db.close()
    request = {"ids": ids, "rev": 1, "start": "unread", "live_unread": True}
    async with TestClient(TestServer(make_app(tmp_path, CFG)), headers=HEADERS) as c:
        assert (await (await c.get("/api/state")).json())["live_unread"] is False
        for bad in (1, "false", None, []):
            r = await c.post("/api/sources", json={**request, "live_unread": bad})
            assert r.status == 409
        response = await c.post("/api/sources", json=request)
        assert response.status == 200, await response.text()
        assert (await c.post("/api/sources", json={**request, "live_unread": False})).status == 409
        assert (await c.post("/api/sources", json={**request, "rev": 2})).status == 200
        state = await (await c.get("/api/state")).json()
        assert state["rev"] == 2 and state["live_unread"] is True
        assert set(state["sources"]) == set(ids)
    s = Store(tmp_path)
    assert s.get("live_unread") is True
    assert s.get("sources") == sources and s.get("source_starts") == starts
    assert s.get("cursor:" + ids[0]) == 99 and s.get("cursor:" + ids[1]) == 11
    assert s.get("source_reads")[ids[0]]["upto"] == 91
    # A temporary catalog gap must not force an unsubscribe to change just the filter.
    with s.db:
        s.put("catalog", {"channels": [], "folders": []})
    s.db.close()
    async with TestClient(TestServer(make_app(tmp_path, CFG)), headers=HEADERS) as c:
        disable = {**request, "rev": 2, "live_unread": False}
        for other in (ids + ["-100999"], ids[:-1], ids + ["-10099"]):
            assert (await c.post("/api/sources", json={**disable, "ids": other})).status == 409
        assert (await c.post("/api/sources", json=disable)).status == 200
        state = await (await c.get("/api/state")).json()
        assert state["live_unread"] is False and set(state["sources"]) == set(ids)


async def test_windows_and_round_budget(tmp_path):
    s = Store(tmp_path)
    rd = reader(s)
    s.sources(["-1"], 0, rd.allowed, "date", "2026-07-16")
    s.sources(["-1", "-2"], 1, rd.allowed, "date", "2026-07-17")
    s.sources(["-1", "-2", "-3"], 2, rd.allowed)
    for src, day in [("-1", "2026-07-16"), ("-2", "2026-07-17")]:
        await rd.collect(src, False)
        offset = rd.client.get_messages.await_args.kwargs["offset_date"]
        assert offset.timestamp() == history_start(day) - 1
    await rd.collect("-3", False)
    assert (
        rd.client.get_messages.await_args.kwargs["offset_date"].timestamp()
        == s.get("sources")["-3"] - 1
    )
    rd.client.get_messages.return_value = [message(1, 44), message(2, 44), message(3, size=0)]
    await rd.collect("-1", False)
    assert s.flow.round_room() == 49
    rd.client.get_messages.return_value = [message(i) for i in range(1, 60)]
    await rd.collect("-2", False)
    assert s.flow.round_room() == 0
    assert s.get("cursor:-2") == 49
    rd.client.get_messages.reset_mock()
    await rd.collect("-2", False)
    rd.client.get_messages.assert_not_awaited()
    with s.db:
        s.db.execute("UPDATE parts SET stage='failed' WHERE source='-2' AND slot=1")
    assert s.flow.round_room() == 49
    with s.db:
        s.put("mode", "auto")
    assert s.flow.round_room() is None


async def test_review_limit_and_resume(tmp_path):
    s = Store(tmp_path)
    s.sources(["-1"], 0, {"-1"})
    with s.db:
        s.put("panel", ["cpu"])
    for i in range(51):
        s.add(str(i), "-1", i, False, [{**items(1)[0], "key": f"{i:064x}"}])
        s.predict(str(i), "cpu", [0.5], ["-"])
        if i < 50:
            s.review(str(i), 0, [1], ["-"])
    s.db.close()
    async with TestClient(TestServer(make_app(tmp_path, CFG)), headers=HEADERS) as c:
        state = await (await c.get("/api/state")).json()
        assert state["reviewed"] == 0 and state["round"] == 2
        assert state["last_result"]["summary"]["posts"] == 50
        assert state["last_result"]["summary"]["yes"] == 50
        vote = {"id": "50", "revision": 0, "round": 1, "votes": [1], "groups": ["-"]}
        assert (await c.post("/api/review", json=vote)).status == 409
        assert (await c.post("/api/close", json={"round": 1})).status == 409
        state = await (await c.get("/api/state")).json()
        assert state["reviewed"] == 0 and state["current"]["id"] == "50"


def test_source_validation(tmp_path):
    s = Store(tmp_path)
    for start, day in [("date", "2099-01-01"), ("date", None), ("other", None), ("unread", None)]:
        with pytest.raises(Conflict):
            s.sources(["-1"], 0, {"-1"}, start, day)
        assert not s.get("sources")


async def test_reconnect_and_stale_fetch(tmp_path):
    s = Store(tmp_path)
    rd = reader(s)
    s.sources(["-1"], 0, rd.allowed, "date", "2026-07-16")
    rd.client.get_messages.return_value = [message(12)]
    await rd.collect("-1", False)
    previous = s.db.execute("SELECT * FROM parts").fetchone()

    async def changed(*args, **kwargs):
        s.sources([], 1, rd.allowed)
        s.sources(["-1"], 2, rd.allowed, "date", "2026-07-16")
        return [message(13)]

    rd.client.get_messages.side_effect = changed
    await rd.collect("-1", False)
    assert s.get("cursor:-1") is None
    assert not s.flow.current(previous)
    rd.client.get_messages.side_effect = None
    await rd.collect("-1", False)
    assert s.get("cursor:-1") == 12
    assert s.db.execute("SELECT count(DISTINCT post) FROM parts").fetchone()[0] == 2
    assert s.flow.round_room() == 49


async def test_unread_uses_id_even_if_clock_ahead(tmp_path):
    s = Store(tmp_path)
    rd = reader(s)
    s.sources(["-1"], 0, rd.allowed, "unread", borders={"-1": (16, history_start("2026-08-05"))})
    rd.client.get_messages.return_value = [message(17)]
    await rd.collect("-1", False)
    assert s.flow.round_room() == 49


@pytest.mark.parametrize("mode", ["unread", "date"])
async def test_history_floor(tmp_path, mode):
    s = Store(tmp_path)
    rd = reader(s)
    s.training(["-1"], 0, rd.allowed)
    end = history_start("2026-08-05")
    with s.db:
        s.put("history_end:1:-1", end)
    s.sources(["-1"], 0, rd.allowed, mode, "2026-07-16", {"-1": (16, history_start("2026-07-16"))})
    assert s.get("source_starts")["-1"]["after_history"]
    assert s.source_since("-1") == end + 1
    rd.client.get_messages.return_value = [message(17)]
    await rd.collect("-1", False)
    assert s.flow.round_room() == 50


def test_unsupported_and_nonblind_posts_do_not_block_round(tmp_path):
    s = Store(tmp_path)
    s.sources(["-1"], 0, {"-1"})
    with s.db:
        s.put("panel", ["cpu"])
        s.put("history_done", True)
    s.flow.control("limits", {"values": {"round_posts": 1}})
    s.add("training", "-3", 1, True, items(1))
    s.add("video", "-1", 2, False, [items(3)[2]])
    assert s.flow.round_room() == 1
    s.add("copy", "-1", 3, False, items(1))
    s.predict("copy", "cpu", [0.9], ["-"])
    assert s.flow.round_room() == 1
    s.add("photo", "-1", 4, False, [items(2)[1]])
    assert s.flow.round_room() == 0
    s.predict("photo", "cpu", [0.9], ["-"])
    s.review("photo", 0, [1], ["-"])
    assert s.get("round") == 2
    assert s.get("panel:1") == ["cpu"]
    assert not s.get("panel")
    with s.db:
        s.put("panel", ["cpu"])  # Worker confirms versions for the new round.
    assert s.flow.round_room() == 1


def test_backfill_kept_out_of_automatic_delivery(tmp_path):
    s = Store(tmp_path)
    s.sources(["-1"], 0, {"-1"}, "date", "2026-07-16")
    s.add("past", "-1", history_start("2026-07-16"), False, items(1))
    s.predict("past", "cpu", [1], ["-"])
    assert not s.batch("cpu", 70, auto=True)["rows"]


async def test_old_sources_and_offsets_are_preserved(tmp_path):
    s = Store(tmp_path)
    with s.db:
        s.put("sources", {"-1": 1234})
        s.put("cursor:-1", 77)
    rd = reader(s)
    s.sources(["-1", "-2"], 0, rd.allowed, "date", "2026-07-16")
    await rd.collect("-1", False)
    assert rd.client.get_messages.await_args.kwargs["min_id"] == 77
    assert s.source_since("-1") == 1234
    assert s.get("sources")["-1"] == 1234


async def test_first_round_waits_for_full_history_and_repairs_empty_panel(tmp_path):
    s = Store(tmp_path)
    s.training(["-3"], 0, {"-3"})
    s.add("history1", "-3", 1, True, items(1))
    with s.db:
        s.put("panel", ["partial"])
        s.put(
            "pc_status",
            {
                "recipes": ["cpu"],
                "versions": [{"recipe": "cpu", "version": "partial", "history": 1}],
            },
        )
    s.db.close()
    worker = {"Authorization": "Bearer " + CFG["worker_key"]}
    async with TestClient(TestServer(make_app(tmp_path, CFG)), headers=worker) as c:
        data = {"epoch": 1, "round": 1, "ready": ["partial"]}
        assert not (await (await c.post("/api/worker/sync", json=data)).json())["panel"]
    s = Store(tmp_path)
    s.add("history2", "-3", 2, True, [items(3)[2]])
    s.complete_history("-3", 1)
    with s.db:
        s.put("panel", ["partial"])
        s.put(
            "pc_status",
            {"recipes": ["cpu"], "versions": [{"recipe": "cpu", "version": "final", "history": 2}]},
        )
    s.db.close()
    async with TestClient(TestServer(make_app(tmp_path, CFG)), headers=worker) as c:
        assert not (await (await c.post("/api/worker/sync", json=data)).json())["panel"]
        data["ready"] = ["final"]
        assert (await (await c.post("/api/worker/sync", json=data)).json())["panel"] == ["final"]
