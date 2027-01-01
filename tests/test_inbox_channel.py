"""Synthetic Telegram channels only, including the real loopback authentication gate."""

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from aiohttp.test_utils import TestClient, TestServer
from telethon import functions, types, utils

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
    reader = NS(
        s=s,
        cfg=ENABLED,
        checked_owner=23,
        allowed={"ordinary"},
        client=AsyncMock(return_value=NS(chats=[channel])),
        flood_delay=lambda: 0,
    )
    return s, NS(reader=reader, ready=True), str(utils.get_peer_id(channel))


async def test_create_private_once_keep_out_of_catalog_and_normal_edits(tmp_path):
    s, conn, source = setup(tmp_path)
    result = await inbox.provision(s, conn, ENABLED, CREATE)
    assert result["linked"] and result["ready"] and result["collected"] == 0
    client = conn.reader.client
    (request,) = client.await_args.args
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
    client.assert_awaited_once()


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
    conn.reader.client.assert_not_awaited()
    assert not s.get("inbox")


async def test_concurrent_create_and_lost_response_never_repeat_rpc(tmp_path):
    s, conn, _ = setup(tmp_path)
    waiting = asyncio.Event()
    release = asyncio.Event()

    async def disconnect(_):
        waiting.set()
        await release.wait()
        raise TimeoutError()

    conn.reader.client.side_effect = disconnect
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
    conn.reader.client.assert_awaited_once()
    assert inbox.status(s, conn)["pending"] and not s.get("inbox")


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
