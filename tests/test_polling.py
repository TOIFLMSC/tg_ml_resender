"""Call counts and scheduling against local time and Telegram doubles."""
import asyncio
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from telethon import functions, types
from telethon.errors import FloodWaitError

from app import publishing, reactions, telegram
from app.connection import TelegramConnection
from app.store import Store

from .test_flow import CFG, fixture, open_offer
from .test_source_modes import message, reader


def scheduled(tmp_path, monkeypatch):
    s = Store(tmp_path, [23, -1001, -1002])
    cfg = {"target": -1002, "owner": 23, "delivery_enabled": True}
    tick = [100000]
    monkeypatch.setattr(reactions.time, "time", lambda: tick[0])
    with s.db:
        s.put("mode", "review")
        s.put("reaction_icons", [{"id": "❤"}])
        publishing.schedule(s, dict(publishing.DEFAULT, reactions=True))
        reactions.enqueue(s, "test", {"route": s.route, "choice": {"icons": ["❤"]}}, 20, cfg)
    client = AsyncMock()
    client.return_value = NS(views=[NS(views=4)], full_chat=NS(available_reactions=types.ChatReactionsAll()))
    client.get_me.return_value = NS(id=23, premium=True)
    client.get_messages.return_value = NS(reactions=None)
    con = NS(ready=True, reader=NS(client=client, cfg=cfg))
    return s, tick, con, cfg


async def test_views_cadence_and_expiry(tmp_path, monkeypatch):
    s, tick, con, cfg = scheduled(tmp_path, monkeypatch)
    client = con.reader.client
    assert s.get("react:test")["next"] == 101200
    for elapsed in [0, 1199, 1200, 1201, 2399, 2400]:
        tick[0] = 100000 + elapsed
        await reactions.poll_due(s, con, cfg)
        assert client.await_count == elapsed // 1200
    assert all(not call.args[0].increment for call in client.await_args_list)
    client.get_messages.assert_not_awaited()
    s.db.close()
    s = Store(tmp_path, [23, -1001, -1002])
    for minute in range(41, 1442):
        tick[0] = 100000 + minute * 60
        await reactions.poll_due(s, con, cfg)
    assert client.await_count == 71
    assert s.get("react:test")["state"] == "expired"


async def test_legacy_wait_and_flood_wait(tmp_path, monkeypatch):
    s, tick, con, cfg = scheduled(tmp_path, monkeypatch)
    client = con.reader.client
    key = "react:test"
    with s.db:
        s.put(key, {"msg": 20, "icons": ["❤"], "time": 100000, "route": s.route,
                    "state": "waiting", "next": 101860})
    tick[0] = 101860
    await reactions.poll_due(s, con, cfg)
    client.assert_not_awaited()
    tick[0] = 103000
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    client.side_effect = [FloodWaitError(None, 3), FloodWaitError(None, 1800)]
    await reactions.poll_due(s, con, cfg)
    assert s.get(key)["next"] == 104200
    tick[0] = 104200
    await reactions.poll_due(s, con, cfg)
    assert s.get(key)["next"] == 106001
    assert client.await_count == 2


async def test_single_reaction_uses_one_identity_check(tmp_path, monkeypatch):
    s, tick, con, cfg = scheduled(tmp_path, monkeypatch)
    client = con.reader.client
    client.return_value.views[0].views = 5
    tick[0] += 1200
    await reactions.poll_due(s, con, cfg)
    client.get_me.assert_awaited_once()
    assert [type(call.args[0]) for call in client.await_args_list] == [
        functions.messages.GetMessagesViewsRequest, functions.channels.GetFullChannelRequest,
        functions.messages.SendReactionRequest]
    assert s.get("react:test")["state"] == "done"


async def test_verified_album_is_read_once_per_send(tmp_path, monkeypatch):
    s = fixture(tmp_path)
    row = open_offer(s)
    rd = reader(s)
    rd.allowed = {"-1"}
    rd.ready = True
    rd.client.is_connected = lambda: True
    rd.client.get_entity.return_value = NS(left=False, noforwards=False)
    part = [message(i, group=1) for i in range(1, 10)]
    rd.client.get_messages.return_value = part
    connection = TelegramConnection(s, CFG)
    connection.reader = rd
    connection.listener = NS(done=lambda: False)
    monkeypatch.setattr(telegram, "fingerprint", lambda part: "same")
    bot = NS(send_media_group=AsyncMock(return_value=[
        NS(message_id=i, photo=[NS(file_id=str(i))], video=NS(file_id=str(i))) for i in range(1, 5)]),
        send_message=AsyncMock(return_value=NS(message_id=5)))
    pub = telegram.Publisher(s, dict(CFG, delivery_enabled=True), bot, connection)
    items = s.post("p")["items"]
    for it in items:
        it.update(transfer=1, origin=list(range(1, 10)), fingerprint="same")
    with s.db:
        s.put("sources", {"-1": 1})
        s.db.execute("UPDATE posts SET source='-1',items=?", (telegram.dump(items),))
    row["items"] = telegram.dump([items[i] for i in [0, 2, 5, 8]])
    row["payload"] = telegram.dump({"route": s.route, "epoch": s.get("epoch", 0), "footer_only": True})

    async def materialize(source, item, expected, part=None, *, verified_at=None):
        assert verified_at is not None
        if part is None:
            part = await rd.client.get_messages(int(source), ids=item["origin"])
        assert part is rd.client.get_messages.return_value
        Path(s.media / expected).write_bytes(b"ok")

    rd.materialize = AsyncMock(side_effect=materialize)
    await pub.send(row)
    assert rd.materialize.await_count == 4
    rd.client.get_messages.assert_awaited_once()
    rd.client.get_entity.assert_awaited_once()
    rd.client.get_entity.return_value.left = True
    assert not await connection.verify(s.post("p"))
    assert rd.client.get_entity.await_count == 2


async def test_legacy_local_tick_is_not_a_view_check(tmp_path, monkeypatch):
    s, tick, con, cfg = scheduled(tmp_path, monkeypatch)
    with s.db:
        s.put("react:test", {"msg": 20, "icons": ["❤"], "time": 100000, "route": s.route,
                             "state": "waiting", "next": 101200})
    tick[0] = 101200
    await reactions.poll_due(s, con, cfg)
    con.reader.client.assert_awaited_once()
    assert s.get("react:test")["next"] == 102400


async def test_two_reactions_keep_live_owner_and_premium_guards(tmp_path, monkeypatch):
    s, tick, con, cfg = scheduled(tmp_path, monkeypatch)
    client = con.reader.client
    client.return_value.views[0].views = 5
    client.return_value.config = NS(value=[NS(key="reactions_user_max_premium", value=NS(value=2))])
    with s.db:
        s.put("reaction_icons", [{"id": "❤"}, {"id": "🔥"}])
        s.put("reaction_cap", 2)
    for owner, premium, expected in [(99, True, "changed"), (23, False, "changed"), (23, True, "done")]:
        with s.db:
            reactions.enqueue(s, "test", {"route": s.route, "choice": {"icons": ["❤", "🔥"]}}, 20, cfg)
        tick[0] += 1200
        client.reset_mock()
        client.get_me.return_value = NS(id=owner, premium=premium)
        await reactions.poll_due(s, con, cfg)
        assert s.get("react:test")["state"] == expected
        client.get_me.assert_awaited_once()
        methods = [type(call.args[0]) for call in client.await_args_list]
        assert (functions.help.GetAppConfigRequest in methods) == (expected == "done")
        assert (functions.messages.SendReactionRequest in methods) == (expected == "done")


async def test_first_wait_tracks_current_setting(tmp_path, monkeypatch):
    s, tick, con, cfg = scheduled(tmp_path, monkeypatch)
    with s.db:
        publishing.schedule(s, dict(publishing.config(s), delay=60))
        reactions.enqueue(s, "test", {"route": s.route, "choice": {"icons": ["❤"]}}, 20, cfg)
        publishing.schedule(s, dict(publishing.config(s), delay=20))
    tick[0] = 101200
    await reactions.poll_due(s, con, cfg)
    con.reader.client.assert_awaited_once()


async def test_flood_during_ambiguous_check_never_replays_reaction(tmp_path, monkeypatch):
    s, tick, con, cfg = scheduled(tmp_path, monkeypatch)
    client = con.reader.client
    with s.db:
        s.put("react:test", dict(s.get("react:test"), state="checking"))
    tick[0] += 1200
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    client.side_effect = FloodWaitError(None, 3)
    await reactions.poll_due(s, con, cfg)
    assert s.get("react:test")["state"] == "checking"
    client.side_effect = None
    client.return_value.views[0].views = 5
    tick[0] += 1200
    await reactions.poll_due(s, con, cfg)
    assert s.get("react:test")["state"] == "uncertain"
    assert not any(isinstance(c.args[0], functions.messages.SendReactionRequest) for c in client.await_args_list)


async def test_snapshot_expires_while_waiting_for_download(tmp_path, monkeypatch):
    s = Store(tmp_path)
    rd = reader(s)
    rd.ready = True
    rd.client.is_connected = lambda: True
    rd.client.get_entity.return_value = NS(left=False, noforwards=False)
    rd.client.get_messages.side_effect = [[message(1)], [None]]
    monkeypatch.setattr(telegram, "fingerprint", lambda part: "same")
    con = TelegramConnection(s, CFG)
    con.reader = rd
    con.listener = NS(done=lambda: False)
    item = {"key": "abc", "origin": [1], "fingerprint": "same", "pos": 1, "bytes": 10}
    post = {"source": "-1", "items": [item]}
    verified = await con.verify(post)
    monkeypatch.setattr(s.flow, "space", lambda: (0, 0, 100))
    async with rd.download_lock:
        transfer = asyncio.create_task(con.restore_item(post, item, verified))
        await asyncio.sleep(0)
        monkeypatch.setattr(telegram, "time", NS(monotonic=lambda: verified.checked + 31))
    with pytest.raises(telegram.FetchError, match="удалено"):
        await transfer
    assert rd.client.get_messages.await_count == 2
