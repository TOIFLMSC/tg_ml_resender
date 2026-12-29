"""Delivery startup and Telegram catalogue rate limits."""

import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

from telethon.errors import FloodWaitError

from app.store import Store
from app.telegram import Reader
from deploy import adapter


def test_unit_provides_private_config_without_controller_credentials(tmp_path, monkeypatch):
    monkeypatch.setenv("PULL_CD_DATA", str(tmp_path))
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    monkeypatch.setenv("RESENDER_CONFIG", "/run/credentials/example/app-config")
    monkeypatch.chdir(tmp_path)
    execute = Mock()
    monkeypatch.setattr(adapter.os, "execv", execute)
    adapter.main(["start", str(tmp_path)])
    assert adapter.os.environ["RESENDER_CONFIG"] == "/run/credentials/example/app-config"
    execute.assert_called_once()


async def test_continue_dialogs_on_same_page(tmp_path, monkeypatch):
    s = Store(tmp_path)
    rd = Reader.__new__(Reader)
    rd.s = s
    rd.cfg = {"owner": 1}
    rd.client = AsyncMock(return_value=NS(filters=[]))
    rd.client.get_me.return_value = NS(id=1)

    def dialog(i):
        return NS(id=i, archived=False, name="Test", entity=NS(broadcast=True, username=None))

    pages = AsyncMock()
    pages.__aiter__.return_value = []
    pages.__anext__.side_effect = [
        dialog(-1),
        FloodWaitError(request=None, capture=7),
        dialog(-2),
        StopAsyncIteration(),
    ]
    archive = AsyncMock()
    archive.__anext__.side_effect = [StopAsyncIteration()]
    rd.client.iter_dialogs = Mock(side_effect=[pages, archive])
    now = 1_800_000_000
    monkeypatch.setattr("app.telegram.time.time", lambda: now)

    def advance(seconds):
        nonlocal now
        now += seconds

    sleep = AsyncMock(side_effect=advance)
    monkeypatch.setattr(asyncio, "sleep", sleep)
    await rd.refresh()
    assert rd.allowed == {"-1", "-2"}
    assert any(call.args[0] >= 7 for call in sleep.await_args_list)
    assert rd.client.iter_dialogs.call_count == 2
    assert not s.get("reader_retry_at")
