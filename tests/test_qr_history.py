import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp.test_utils import TestClient, TestServer
from telethon.errors import PasswordHashInvalidError, SessionPasswordNeededError

from app import connection
from app.connection import TelegramConnection
from app.server import make_app
from app.store import Conflict, Store
from app.telegram import Reader

from .test_flow import CFG, items


def sample_qr(wait):
    return NS(
        url="tg://login?token=example", expires=datetime.now(UTC) + timedelta(seconds=30), wait=wait
    )


def telegram(tmp_path, monkeypatch):
    cfg = {
        **CFG,
        "api_id": 500,
        "api_hash": "not-a-live-credential",
        "qr_session": str(tmp_path / "private" / "account.session"),
    }
    client = NS(
        connect=AsyncMock(),
        disconnect=AsyncMock(),
        log_out=AsyncMock(),
        sign_in=AsyncMock(),
        qr_login=AsyncMock(),
        session=NS(save=Mock(return_value="fake")),
    )
    monkeypatch.setattr(connection, "TelegramClient", Mock(return_value=client))
    return TelegramConnection(Store(tmp_path), cfg), client


async def until(conn, phase):
    async with asyncio.timeout(3):
        while conn.state["phase"] != phase:
            await asyncio.sleep(0.01)


async def test_renew_cancel(tmp_path, monkeypatch):
    conn, client = telegram(tmp_path, monkeypatch)
    client.qr_login.side_effect = [
        sample_qr(AsyncMock(side_effect=TimeoutError)),
        sample_qr(asyncio.Event().wait),
    ]
    attempt = (await conn.action({"op": "start"}))["attempt"]
    await until(conn, "scanning")
    assert client.qr_login.await_count == 2
    assert conn.state["image"].startswith("data:image/png;base64,")
    assert "tg://" not in str(conn.state)
    with pytest.raises(Conflict):
        await conn.action({"op": "cancel", "attempt": "stale"})
    await conn.action({"op": "cancel", "attempt": attempt})
    client.disconnect.assert_awaited()
    assert "image" not in conn.state and not conn.path.exists()


async def test_two_factor_and_restore(tmp_path, monkeypatch):
    conn, client = telegram(tmp_path, monkeypatch)
    monkeypatch.setattr(connection, "StringSession", lambda value=None: value)
    monkeypatch.setattr(connection, "Reader", Mock(return_value=NS(run=asyncio.Event().wait)))
    client.qr_login.return_value = sample_qr(
        AsyncMock(side_effect=SessionPasswordNeededError(None))
    )
    client.sign_in.side_effect = [PasswordHashInvalidError(None), NS(id=23, bot=False)]
    attempt = (await conn.action({"op": "start"}))["attempt"]
    await until(conn, "password")
    assert "image" not in conn.state
    for value in ["wrong", "correct"]:
        await conn.action({"op": "password", "attempt": attempt, "password": value})
        if value == "wrong":
            await until(conn, "password")
            assert conn.state["retry"]
    await until(conn, "connected")
    assert conn.path.exists() and conn.s.get("telegram_owner") == 23
    assert "correct" not in str(conn.state)
    await conn.close()
    resumed = TelegramConnection(conn.s, conn.cfg)
    resumed.restore()
    assert resumed.connected
    await resumed.close()


async def test_wrong_account(tmp_path, monkeypatch):
    conn, client = telegram(tmp_path, monkeypatch)
    client.qr_login.return_value = sample_qr(AsyncMock(return_value=NS(id=34, bot=False)))
    await conn.login()
    assert conn.state["phase"] == "mismatch"
    client.log_out.assert_awaited_once()
    assert not conn.path.exists()


async def test_catalog_archive_and_targets(tmp_path):
    store = Store(tmp_path)

    def dialog(i, archived):
        return NS(
            id=i, archived=archived, name="Name", entity=NS(username="example", broadcast=True)
        )

    rd = Reader.__new__(Reader)
    rd.s = store
    rd.cfg = CFG
    rd.client = AsyncMock(return_value=NS(filters=[]))
    rd.client.get_me.return_value = NS(id=CFG["owner"])

    def page(rows):
        iterator = AsyncMock()
        iterator.__anext__.side_effect = [*rows, StopAsyncIteration()]
        return iterator

    rd.client.iter_dialogs = Mock(
        side_effect=[page([dialog(-1001, False), dialog(-1002, False)]), page([dialog(-15, True)])]
    )
    await rd.refresh()
    assert rd.allowed == {"-15", "-1002"}
    assert store.get("catalog")["channels"][-1]["archived"]
    store.db.close()
    async with TestClient(TestServer(make_app(tmp_path, CFG))) as c:
        headers = {"Authorization": "Bearer " + CFG["ui_key"]}
        req = {"ids": ["-1002", "-15"], "rev": 0}
        assert (await c.post("/api/telegram", json={"op": "start"})).status == 401
        assert (
            await c.post(
                "/api/telegram",
                headers={"Authorization": "Bearer " + CFG["worker_key"]},
                json={"op": "start"},
            )
        ).status == 401
        assert (await c.post("/api/sources", headers=headers, json=req)).status == 409
        assert (await c.post("/api/training", headers=headers, json=req)).status == 200
        assert (await c.post("/api/training", headers=headers, json=req)).status == 409
        result = await (await c.get("/api/state", headers=headers)).json()
        assert result["sources"] == [] and set(result["training"]) == set(req["ids"])
        assert not result["account"]
        assert (
            await c.post("/api/training", headers=headers, json={"ids": ["-1001"], "rev": 1})
        ).status == 409


async def test_selected_histories(tmp_path):
    s = Store(tmp_path)
    rd = Reader.__new__(Reader)
    rd.s = s
    rd.allowed = {"-1", "-2", "-3"}
    rd.cfg = {**CFG, "history_since": 1784149200}
    rd.client = NS(get_messages=AsyncMock(return_value=[]))
    await rd.collect("-1", True)
    rd.client.get_messages.assert_not_called()
    s.training(["-1", "-2"], 0, rd.allowed)
    await rd.collect("-1", True)
    assert not s.get("history_done")
    await rd.collect("-2", True)
    assert s.get("history_done")
    s.add("old", "-1", 111, True, items(1))
    s.training(["-2", "-3"], 1, rd.allowed)
    assert not s.get("history_done")
    with pytest.raises(Conflict):
        s.post("old")
    await rd.collect("-2", True)
    assert rd.client.get_messages.await_count == 2
    await rd.collect("-3", True)
    assert s.get("history_done")
    s.training([], 2, rd.allowed)
    assert not s.get("history_done")


def test_legacy_history_retired(tmp_path):
    s = Store(tmp_path)
    s.add("original", "old", 123, True, items(1))
    with s.db:
        s.db.execute("DELETE FROM settings WHERE key='training'")
        s.put("history_done", True)
    s.db.close()
    migrated = Store(tmp_path)
    assert migrated.get("training") == {} and not migrated.get("history_done")
    assert migrated.get("epoch") == 1
    with pytest.raises(Conflict):
        migrated.post("original")


async def test_overlap_boundaries(tmp_path):
    s = Store(tmp_path)
    rd = Reader.__new__(Reader)
    rd.s = s
    rd.allowed = {"-1", "-2"}
    rd.cfg = {**CFG, "history_since": 100}
    rd.client = NS(get_messages=AsyncMock(return_value=[]))
    s.sources(["-1"], 0, rd.allowed)
    s.training(["-1", "-2"], 0, rd.allowed)
    await rd.collect("-1", True)
    await rd.collect("-2", True)
    s.sources(["-1", "-2"], 1, rd.allowed)
    for source, since in s.get("sources").items():
        assert s.get(f"history_end:1:{source}") < since


async def test_invalid_session_keeps_panel_available(tmp_path, monkeypatch):
    conn, _ = telegram(tmp_path, monkeypatch)
    conn.path.parent.mkdir()
    conn.path.write_text("invalid")
    conn.restore()
    assert not conn.connected and not conn.ready
    assert conn.s.get("reader") == "expired"
