"""Synthetic Telegram channels only, including the real loopback authentication gate."""

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from aiohttp.test_utils import TestClient, TestServer
from telethon import TelegramClient, errors, functions, types, utils
from telethon.sessions import MemorySession

from app import inbox_channel as inbox
from app import read_receipts
from app.server import make_app
from app.store import Conflict, Store

from .test_flow import CFG

CREATE = {"op": "create", "title": inbox.TITLE}
ENABLED = {**CFG, "delivery_enabled": True}


def setup(tmp_path):
    s = Store(tmp_path, [23, -1001, -1002])
    s.sources(["ordinary"], 0, {"ordinary"})
    channel = types.Channel(
        777,
        inbox.TITLE,
        types.ChatPhotoEmpty(),
        datetime.now(UTC),
        creator=True,
        broadcast=True,
    )
    client = TelegramClient(MemorySession(), 12345, "fake", receive_updates=False)
    client._sender.send = AsyncMock(return_value=NS(chats=[channel]))
    reader = NS(
        s=s,
        cfg=ENABLED,
        checked_owner=23,
        allowed={"ordinary"},
        client=client,
        flood_delay=lambda: 0,
    )
    return s, NS(reader=reader, ready=True), str(utils.get_peer_id(channel))


async def test_create_private_once_keep_out_of_catalog_and_normal_edits(tmp_path):
    s, conn, source = setup(tmp_path)
    result = await inbox.provision(s, conn, ENABLED, CREATE)
    assert result["linked"] and result["ready"] and result["collected"] == 0
    sender = conn.reader.client._sender.send
    (wrapped,) = sender.await_args.args
    assert isinstance(wrapped, functions.InvokeWithoutUpdatesRequest)
    request = wrapped.query
    assert isinstance(request, functions.channels.CreateChannelRequest)
    assert request.broadcast and not request.megagroup and request.title == inbox.TITLE
    assert not read_receipts.eligible(conn.reader, source, s.get("sources")[source])
    with s.db:
        s.put("catalog", {"channels": [{"id": source}, {"id": "ordinary"}], "folders": []})
    assert inbox.catalog(s)["channels"] == [{"id": "ordinary"}]
    s.sources(["other"], s.get("rev"), {"other"})
    assert set(s.get("sources")) == {source, "other"}
    assert s.get("cursor:" + source) == 0
    s.db.close()
    s = Store(tmp_path, [23, -1001, -1002])
    assert await inbox.provision(s, conn, ENABLED, CREATE) == result
    sender.assert_awaited_once()


async def test_inbox_arrival_after_render_rejects_stale_http_vote(tmp_path):
    from app import parallel

    from .test_flow import items

    s, conn, source = setup(tmp_path)
    await inbox.provision(s, conn, ENABLED, CREATE)
    media = items(2)
    with s.db:
        s.put("parallel", True)
        s.put("history_done", True)
        s.put("mode", "review")
        s.put("panel", ["pinned"])
    for n, item in enumerate(media):
        s.add(str(n), "ordinary", n, False, [dict(item, transfer=n + 1)])
        (s.flow.preview / item["key"]).write_bytes(b"RIFF")
    with s.db:
        parallel.refresh(s)
    assert s.get("lineup")[0] == "0"
    s.db.close()
    ui = {"Authorization": "Bearer " + CFG["ui_key"]}
    async with TestClient(TestServer(make_app(tmp_path, CFG))) as client:
        assert (await (await client.get("/api/state", headers=ui)).json())["current"]["id"] == "0"
        writer = Store(tmp_path, [23, -1001, -1002])
        writer.add("copy", source, 3, False, [media[0]])
        writer.db.close()
        data = {"round": 1, "id": "0", "revision": 0, "votes": [1], "groups": ["-"]}
        res = await client.post("/api/review", headers=ui, json=data)
        assert res.status == 409 and "Inbox" in await res.text()
        state = await (await client.get("/api/state", headers=ui)).json()
        assert state["reviewed"] == 0 and state["current"]["id"] == "1"


async def test_channel_activation_during_legacy_sealed_vote(tmp_path):
    from .test_flow import items

    s, conn, source = setup(tmp_path)
    s.add("existing", "ordinary", 1, False, items(1))
    with s.db:
        s.put("mode", "review")
        s.put("panel", ["pinned"])
        s.db.execute(
            """UPDATE posts SET round=1,review='{"votes":[1],"pending":true,"groups":["-"]}'"""
        )
    await inbox.provision(s, conn, ENABLED, CREATE)
    s.add("later", source, 2, False, items(1))
    assert s.predict("existing", "pinned", [0.85], ["-"])
    assert s.db.execute("SELECT blind FROM predictions").fetchone()[0] == 1


@pytest.mark.parametrize("case", ["offline", "disabled", "other", "existing", "override"])
async def test_invalid_request_never_creates_a_chat(tmp_path, case):
    s, conn, _ = setup(tmp_path)
    data = dict(CREATE)
    if case == "offline":
        conn.ready = False
    if case == "other":
        conn.reader.checked_owner = 24
    if case == "existing":
        with s.db:
            s.put("catalog", {"channels": [{"id": "other", "name": inbox.TITLE}]})
    if case == "override":
        data["target"] = -1009
    with pytest.raises(Conflict):
        await inbox.provision(s, conn, CFG if case == "disabled" else ENABLED, data)
    conn.reader.client._sender.send.assert_not_awaited()
    assert not s.get("inbox")


async def test_concurrent_create_and_lost_response_never_repeat_rpc(tmp_path):
    s, conn, _ = setup(tmp_path)
    waiting = asyncio.Event()
    release = asyncio.Event()

    async def disconnect(_):
        waiting.set()
        await release.wait()
        raise TimeoutError()

    conn.reader.client._sender.send.side_effect = disconnect
    task = asyncio.create_task(inbox.provision(s, conn, ENABLED, CREATE))
    await asyncio.wait_for(waiting.wait(), 2)
    with pytest.raises(Conflict):
        await inbox.provision(s, conn, ENABLED, CREATE)
    release.set()
    with pytest.raises(Conflict):
        await task
    s.db.close()
    s = Store(tmp_path, [23, -1001, -1002])
    with pytest.raises(Conflict):
        await inbox.provision(s, conn, ENABLED, CREATE)
    conn.reader.client._sender.send.assert_awaited_once()
    assert inbox.status(s, conn)["pending"] and not s.get("inbox")


@pytest.mark.parametrize("cancel", [False, True])
async def test_reconnect_replays_reads_only_even_after_client_cancels(tmp_path, cancel):
    s, conn, _ = setup(tmp_path)
    sender = conn.reader.client._sender
    del sender.send  # Use the pinned library's real request queue, never connect.
    sender._user_connected = True
    sender._connect = AsyncMock()
    sender._auto_reconnect_callback = None
    queue = sender._send_queue
    original = queue.extend
    task = asyncio.create_task(inbox.provision(s, conn, ENABLED, CREATE))
    await asyncio.sleep(0)
    reading = sender.send(functions.help.GetConfigRequest())
    creation = queue._deque.popleft()
    read = queue._deque.popleft()
    sender._pending_state.update({1: creation, 2: read})
    if cancel:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    await sender._reconnect(OSError("lost reply"))
    await asyncio.sleep(0)
    if not cancel:
        with pytest.raises(Conflict):
            await task
    assert list(queue._deque) == [read]
    assert queue.extend == original
    assert s.get("inbox_creation") and not s.get("inbox")
    reading.cancel()
    sender._user_connected = False


async def test_telethon_server_error_cannot_retry_create(tmp_path):
    s, conn, _ = setup(tmp_path)
    client = conn.reader.client
    retries = client._request_retries
    client._sender.send.side_effect = errors.TimedOutError(request=None, message="TIMEOUT")
    with pytest.raises(Conflict):
        await inbox.provision(s, conn, ENABLED, CREATE)
    assert client._request_retries == retries > 0
    client._sender.send.assert_awaited_once()
    assert s.get("inbox_creation") and not s.get("inbox")


async def test_token_required_and_no_creation_on_startup(tmp_path):
    async with TestClient(TestServer(make_app(tmp_path, CFG))) as client:
        for key in ("", CFG["worker_key"]):
            r = await client.post(
                "/api/inbox", json=CREATE, headers={"Authorization": "Bearer " + key}
            )
            assert r.status == 401
        owner = {"Authorization": "Bearer " + CFG["ui_key"]}
        r = await client.post("/api/inbox", json={"op": "status"}, headers=owner)
        assert r.status == 200 and not (await r.json())["linked"]
        r = await client.post("/api/inbox", json=CREATE, headers=owner)
        assert r.status == 409


async def test_inbox_to_resend_to_saved_album_has_one_approval_and_all_likes(tmp_path):
    from app import publishing, queue_edit, reactions
    from app.album import keyboard, publication_buttons

    from .test_flow import items

    s, conn, source = setup(tmp_path)
    await inbox.provision(s, conn, ENABLED, CREATE)
    s.flow.control("running", {})
    with s.db:
        s.put("mode", "review")
        s.put("reaction_icons", [{"id": "🔥"}])
        s.put("reaction_cap", 1)
        s.put("reaction_inventory", {"state": "done"})
        s.put("reaction_history", [{"keys": ["prior"], "icons": ["🔥"]}])
        publishing.schedule(s, dict(publishing.DEFAULT, scheduled=True, reactions=True))
    album = items(3)
    for item in album:
        (s.media / item["key"]).write_bytes(b"ok")
    s.add("manual", source, 1000, False, album, "Never include this text")
    publishing.refill(s)
    assert not s.claim()
    work = reactions.exchange(s, {"protocol": 2})
    (task,) = work["work"]
    assert task["keys"] == [i["key"] for i in album]
    reactions.exchange(
        s,
        {
            "protocol": 2,
            "save": True,
            "stamp": work["stamp"],
            "results": [{**task, "icons": ["🔥"], "top3": ["🔥"]}],
        },
    )
    publishing.refill(s)
    offer = s.claim()
    assert offer["state"] == "sending" and offer["vote"] is None
    assert s.post("manual")["caption"] == "" and not publishing.due(s)
    oid = offer["id"]
    with s.db:
        s.db.execute("UPDATE offers SET state='pending',control=71 WHERE id=?", (oid,))
    _, _, payload = s.pending_offer(oid, 71)
    assert payload["choice"]["icons"] == ["🔥"] and payload["footer_only"]
    mark = publication_buttons(keyboard(oid, True), oid, payload, ["🔥"], True)
    assert any("Inbox" in b.text for row in mark.inline_keyboard for b in row)
    s.compose(oid, 71, "yes", "0")
    for n, action in enumerate(("qedit", "qpick1", "qsave")):
        queue_edit.apply(s, oid, 71, action, str(n))
    assert publishing.queue_cards(s)[oid]["selected"] == [2, 3]
    assert s.post("manual")["review"]["votes"] == [1, 1, 1] and s.reviewed() == 0
    assert not s.db.execute("SELECT 1 FROM events WHERE kind='telegram'").fetchone()
    assert s.db.execute("SELECT count(*) FROM events WHERE kind='publication'").fetchone()[0] == 1
    publishing.refill(s)
    assert list(publishing.due(s)) == [oid]
    assert s.db.execute("SELECT count(*) FROM offers").fetchone()[0] == 1
