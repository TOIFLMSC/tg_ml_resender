import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp.test_utils import TestClient, TestServer
from telethon import functions, types, utils
from telethon.client.dialogs import DialogMethods
from telethon.errors import ChannelPrivateError, FloodWaitError, UnauthorizedError
from telethon.tl.types import ChannelForbidden, InputPeerEmpty, InputPeerSelf

from app.server import make_app
from app.store import Store
from app.telegram import Reader, channels

from .test_flow import CFG, items

AUTH = {"Authorization": "Bearer " + CFG["ui_key"]}


def test_catalog_skips_forbidden_broadcasts_only(caplog):
    dialogs = [
        NS(id=-1, name="hidden", entity=ChannelForbidden(1, 1, "hidden", broadcast=True)),
        NS(id=-2, name="group", entity=ChannelForbidden(2, 2, "group", megagroup=True)),
        NS(id=-3, name="private", entity=NS(broadcast=True, username=None)),
        NS(id=-4, name="protected", entity=NS(broadcast=True, noforwards=True)),
    ]
    rows = channels(dialogs, [], set())["channels"]
    assert [(row["id"], row["user"]) for row in rows] == [("-3", "")]
    assert caplog.messages == ["Telegram catalog skipped ChannelForbidden broadcasts: 1"]


def test_folder_skips_non_channel_placeholders(caplog):
    dialogs = [
        NS(id=i, name="private", entity=NS(broadcast=True, username=None)) for i in (-1, -2, -3)
    ]
    folders = [
        NS(id=1, title="folder", include_peers=[InputPeerEmpty(), -1],
           pinned_peers=[InputPeerSelf(), -2]),
        NS(id=2, title="other", include_peers=[], pinned_peers=[], broadcasts=True,
           exclude_peers=[InputPeerEmpty(), InputPeerSelf(), -2]),
    ]
    rows = channels(dialogs, folders, set())["channels"]
    assert [row["folders"] for row in rows] == [["1", "2"], ["1"], ["2"]]
    assert caplog.messages == ["Telegram catalog skipped InputPeerEmpty/InputPeerSelf links: 4"]


@pytest.fixture
def reader(tmp_path):
    rd = Reader.__new__(Reader)
    rd.s = Store(tmp_path)
    rd.cfg = CFG
    rd.ready = False
    rd.client = AsyncMock()
    rd.client.is_connected = Mock(return_value=True)
    rd.client.get_me.return_value = NS(id=CFG["owner"])
    rd.client.iter_dialogs = Mock(side_effect=lambda folder: NS(
        __anext__=AsyncMock(side_effect=StopAsyncIteration)
    ))
    rd.client.return_value = NS(filters=[])
    yield rd
    rd.s.db.close()


async def test_reader_recovers_catalog_after_unexpected_error(reader, monkeypatch, caplog):
    reader.ready = True
    attempts = 0
    waits = []

    def build_catalog(*args):
        nonlocal attempts
        attempts += 1
        if attempts <= 5:
            raise AttributeError("private data")
        return channels(*args)

    async def sleep(delay):
        waits.append(delay)
        if reader.ready:
            assert reader.s.get("reader") == "online"
            raise asyncio.CancelledError
        assert reader.s.get("reader") == "AttributeError"
        assert not reader.s.get("catalog_time")
        reader.request_catalog()
        assert reader.catalog_task is None

    monkeypatch.setattr("app.telegram.channels", build_catalog)
    monkeypatch.setattr(asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        await reader.run()
    assert waits == [10, 20, 40, 60, 60, 10]
    assert reader.client.get_me.await_count == 6
    assert reader.s.get("catalog_time") and not reader.ready
    assert "private data" not in caplog.text
    assert all("catalog" in msg and "AttributeError" in msg and "build_catalog" in msg
               for msg in caplog.messages)
    assert len(caplog.messages) == 5
    reader.client.disconnect.assert_awaited_once()


@pytest.mark.parametrize("expired", [True, False])
async def test_reader_expired_session(reader, expired):
    if expired:
        reader.client.get_me.side_effect = UnauthorizedError(request=None, message="expired")
    else:
        reader.client.get_me.return_value = NS(id=CFG["owner"] + 1)
    await reader.run()
    assert not reader.ready and reader.s.get("reader") == "expired"
    assert reader.s.get("catalog") == {"folders": [], "channels": []}
    reader.client.get_me.assert_awaited_once()
    reader.client.disconnect.assert_awaited_once()


@pytest.mark.parametrize("mismatch", [False, True])
async def test_collection_error_during_manual_refresh(reader, monkeypatch, mismatch):
    with reader.s.db:
        reader.s.put("collection", "inventory")
    owner = NS(id=CFG["owner"])
    started = asyncio.Event()

    async def manual_verification():
        started.set()
        if mismatch:
            return NS(id=CFG["owner"] + 1)
        await asyncio.Future()

    reader.client.get_me.side_effect = [owner, owner]

    async def collect():
        reader.client.get_me.side_effect = manual_verification
        reader.request_catalog()
        await started.wait()
        raise RuntimeError("private data")

    async def sleep(delay):
        assert not mismatch and delay == 10
        assert not reader.ready and reader.catalog_task is None
        reader.client.get_me.side_effect = None
        reader.collect_sources = AsyncMock(side_effect=asyncio.CancelledError)

    reader.collect_sources = collect
    monkeypatch.setattr(asyncio, "sleep", sleep)
    if mismatch:
        await reader.run()
        assert reader.s.get("reader") == "expired"
        assert reader.client.get_me.await_count == 2
    else:
        with pytest.raises(asyncio.CancelledError):
            await reader.run()
        assert reader.client.get_me.await_count == 3
        assert reader.s.get("catalog_time")
    assert not reader.ready and reader.catalog_task is None
    reader.client.disconnect.assert_awaited_once()


async def test_collection_error_preserves_manual_refresh_flood_wait(reader, monkeypatch):
    with reader.s.db:
        reader.s.put("collection", "inventory")
    now = 10_000
    deadline = now + 61
    waiting = asyncio.Event()
    checks = []

    async def get_me():
        checks.append(now)
        if len(checks) == 2:
            raise FloodWaitError(request=None, capture=60)
        return NS(id=CFG["owner"])

    async def collect():
        if waiting.is_set():
            raise asyncio.CancelledError
        reader.request_catalog()
        await waiting.wait()
        raise RuntimeError("collection failed")

    async def sleep(delay):
        nonlocal now
        if asyncio.current_task() is reader.catalog_task:
            assert delay == 61
            waiting.set()
            await asyncio.Future()
        assert reader.catalog_task is None and not reader.ready
        assert reader.s.get("reader_retry_at") == deadline
        assert checks == [10_000, 10_000]
        assert delay == (10 if now == 10_000 else 51)
        now += delay

    reader.client.get_me.side_effect = get_me
    reader.collect_sources = collect
    monkeypatch.setattr("app.telegram.time", NS(time=lambda: now))
    monkeypatch.setattr(asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        await reader.run()
    assert checks == [10_000, 10_000, deadline]
    assert reader.s.get("catalog_time") == deadline


async def test_reader_cancellation_during_catalog(reader):
    started = asyncio.Event()

    async def get_me():
        started.set()
        await asyncio.Future()

    reader.client.get_me.side_effect = get_me
    task = asyncio.create_task(reader.run())
    await asyncio.wait_for(started.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not reader.ready and reader.catalog_task is None
    reader.client.disconnect.assert_awaited_once()


@pytest.mark.parametrize(
    "case", ["main", "archive", "end", "empty", "repeat", "unrelated", "pinned_only",
             "pinned_empty", "wrong_peer", "wrong_folder", "missing_message", "no_message_after"]
)
async def test_forbidden_dialog_page_boundary(reader, monkeypatch, case):
    folder = int(case == "archive")
    date = datetime(2026, 1, 1, tzinfo=UTC)
    calls = []

    def page(ids, *, full=False):
        dialogs, messages, chats = [], [], []
        for i in ids:
            peer = types.PeerChannel(i)
            dialogs.append(types.Dialog(
                peer, i * 2, 0, 0, 0, 0, 0, 0, types.PeerNotifySettings(),
                folder_id=folder or None, pinned=i == 1 or (case.startswith("pinned") and i < 100),
            ))
            if (i, case) not in ((99, "missing_message"), (101, "no_message_after")):
                messages.append(types.Message(i * 2, peer, date=date))
            if i == 100 and case != "unrelated":
                chats.append(ChannelForbidden(i, i, "hidden", broadcast=True))
            else:
                chats.append(types.Channel(
                    i, "channel", types.ChatPhotoEmpty(), date, access_hash=i, broadcast=True,
                ))
        return types.messages.DialogsSlice(101, dialogs, messages, chats, []) if full else (
            types.messages.Dialogs(dialogs, messages, chats, [])
        )

    async def request(req):
        if isinstance(req, functions.messages.GetDialogFiltersRequest):
            return NS(filters=[])
        assert isinstance(req, functions.messages.GetDialogsRequest)
        if req.folder_id != folder:
            assert isinstance(req.offset_peer, InputPeerEmpty)
            return page([])
        offset = getattr(req.offset_peer, "channel_id", 0)
        calls.append(offset)
        if not offset:
            if req.exclude_pinned:
                assert case.startswith("pinned")
                assert not req.offset_id and req.offset_date is None
                return page([] if case == "pinned_empty" else [100, 101])
            assert not req.exclude_pinned and req.limit == 100
            return page(range(1, 101), full=True)
        if offset == 100:
            if case == "wrong_peer":
                req.offset_peer = types.InputPeerChannel(98, 98)
            if case == "wrong_folder":
                req.folder_id = 1
            raise ChannelPrivateError(req)
        assert offset == (98 if case == "missing_message" else 99) and req.exclude_pinned
        assert req.offset_id == offset * 2 and req.offset_date is None
        if case == "empty":
            return page([])
        if case == "repeat":
            return page(range(1, 101), full=True)
        if case == "missing_message":
            return page([99, 100, 101])
        return page([100] if case == "end" else [100, 101])

    reader.client._mb_entity_cache = Mock()
    reader.client.iter_dialogs = lambda **kw: DialogMethods.iter_dialogs(reader.client, **kw)
    reader.client.side_effect = request
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)
    if case in ("empty", "repeat", "unrelated", "pinned_empty", "wrong_peer", "wrong_folder"):
        with pytest.raises(ChannelPrivateError):
            await reader.refresh()
        assert not reader.ready and not reader.s.get("catalog_time")
        assert calls == {"empty": [0, 100, 99], "repeat": [0, 100, 99, 100],
                         "pinned_empty": [0, 100, 0]}.get(case, [0, 100])
        return
    await reader.refresh()
    sleep.assert_any_await(1.5)
    assert calls == [0, 100, {"missing_message": 98, "pinned_only": 0}.get(case, 99)]
    expected = list(range(1, 100)) + ([] if case == "end" else [101])
    rows = reader.s.get("catalog")["channels"]
    assert [r["id"] for r in rows] == [str(utils.get_peer_id(types.PeerChannel(i))) for i in expected]
    assert reader.ready and reader.s.get("catalog_time")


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
