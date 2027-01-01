from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from telethon import functions
from telethon.errors import FloodWaitError
from telethon.tl.types import PeerChat

from .test_round_robin import order, setup
from .test_source_modes import message


def dialog(peer, after, count=1, top=999):
    return NS(peer=PeerChat(-peer), unread_count=count, read_inbox_max_id=after, top_message=top)


def live_reader(tmp_path, pages):
    rd = setup(tmp_path, pages)
    with rd.s.db:
        rd.s.put("live_unread", True)
    rd.boundaries = {int(src): dialog(int(src), 0) for src in pages}

    async def call(request):
        assert isinstance(request, functions.messages.GetPeerDialogsRequest)
        return NS(dialogs=[rd.boundaries[peer] for peer in request.peers])

    async def fetch(peer, *, limit, min_id=0, max_id=0, reverse, **kwargs):
        page = pages[str(peer)]
        if reverse:
            return [m for m in page if m.id > min_id][:limit]
        return [m for m in reversed(page) if m.id < max_id][:limit]

    rd.client.side_effect = call
    rd.client.get_messages = AsyncMock(side_effect=fetch)
    return rd


async def test_read_after_page_and_after_yield_to_other_source(tmp_path):
    rd = live_reader(tmp_path, {
        "-1": [message(1), message(2), message(3)],
        "-2": [message(1)],
    })
    fetch = rd.client.get_messages.side_effect

    async def read_during_fetch(peer, **options):
        page = await fetch(peer, **options)
        rd.boundaries[-1] = dialog(-1, 1 if peer == -1 else 3)
        return page

    rd.client.get_messages.side_effect = read_during_fetch
    await rd.collect_sources()
    assert order(rd.s) == ["-1", "-2"]
    assert rd.s.get("cursor:-1") == 3
    assert rd.s.db.execute("SELECT post FROM parts WHERE source='-1'").fetchone()[0].endswith(":2")
    assert rd.client.await_count == 4
    assert not rd.client.send_read_acknowledge.called


async def test_empty_and_fully_read_sources_are_scheduled(tmp_path, monkeypatch):
    monkeypatch.setattr("app.telegram.monotonic", lambda: 0)
    rd = live_reader(tmp_path, {"-1": [message(i) for i in range(1, 21)], "-2": []})
    rd.boundaries[-1] = dialog(-1, 0, count=0, top=20)
    await rd.collect_sources()
    await rd.collect_sources()
    assert not order(rd.s) and rd.s.get("cursor:-1") == 20
    assert rd.client.await_count == 1 and rd.client.get_messages.await_count == 2
    with rd.s.db:
        rd.s.put("live_unread", False)
        rd.s.put("rev", 2)
    await rd.collect_sources()
    assert rd.s.get("cursor:-1") == 20 and not order(rd.s)
    assert rd.client.await_count == 1 and rd.client.get_messages.await_count == 4


@pytest.mark.parametrize("bad", [None, dialog(-1, None), dialog(-1, 0, count=None),
                                 dialog(-1, 0, top=0), OSError("offline")])
async def test_missing_boundary_never_advances_or_blocks_other_sources(tmp_path, bad):
    rd = live_reader(tmp_path, {"-1": [message(1)], "-2": [message(1)]})
    call = rd.client.side_effect

    async def failing(request):
        if request.peers == [-1]:
            if isinstance(bad, Exception):
                raise bad
            return NS(dialogs=[bad] if bad else [])
        return await call(request)

    rd.client.side_effect = failing
    await rd.collect_sources()
    assert order(rd.s) == ["-2"] and rd.s.get("cursor:-1") is None
    assert rd.s.get("issue:-1")
    rd.client.side_effect = call
    await rd.collect_sources()
    assert order(rd.s) == ["-2", "-1"] and not rd.s.get("issue:-1")


@pytest.mark.parametrize("change", ["mode", "flag", "source", "flood", "cursor"])
async def test_state_changes_during_boundary_request(tmp_path, change):
    rd = live_reader(tmp_path, {"-1": [message(1)]})
    s = rd.s

    async def request(query):
        if change == "mode":
            s.flow.control("paused", {})
        elif change == "source":
            s.sources([], 1, rd.allowed)
            s.sources(["-1"], 2, rd.allowed, "date", "2026-07-16")
        elif change == "flood":
            rd.note_flood(FloodWaitError(request=None, capture=60))
        elif change == "cursor":
            with s.db:
                s.put("cursor:-1", 2)
        else:
            with s.db:
                s.put("live_unread", False)
                s.put("rev", 2)
        return NS(dialogs=[dialog(-1, 0)])

    rd.client.side_effect = request
    await rd.collect_sources()
    assert not order(s) and s.get("cursor:-1") == (2 if change == "cursor" else None)


async def test_boundary_flood_wait_propagates_without_advancing(tmp_path):
    rd = live_reader(tmp_path, {"-1": [message(1)], "-2": [message(1)]})
    rd.client.side_effect = FloodWaitError(request=None, capture=60)
    with pytest.raises(FloodWaitError):
        await rd.collect_sources()
    assert not order(rd.s) and rd.s.get("cursor:-1") is None
    assert rd.client.get_messages.await_count == 1


async def test_saved_cursor_inside_album_with_sparse_ids(tmp_path):
    rd = live_reader(tmp_path, {"-1": [message(1, 4), message(30, 4), message(31)]})
    s = rd.s
    with s.db:
        s.put("cursor:-1", 15)
    rd.boundaries[-1] = dialog(-1, 15)
    await rd.collect_sources()
    assert order(s) == ["-1"] and s.get("cursor:-1") == 31
    assert s.db.execute("SELECT post FROM parts").fetchone()[0].endswith(":31")
    assert rd.client.await_count == 1


async def test_cursor_advanced_during_previous_album_lookup_never_rewinds(tmp_path):
    rd = live_reader(tmp_path, {"-1": [message(1, 4), message(30, 4)]})
    s = rd.s
    with s.db:
        s.put("cursor:-1", 15)
    fetch = rd.client.get_messages.side_effect

    async def advance(peer, **options):
        page = await fetch(peer, **options)
        if "max_id" in options:
            with s.db:
                s.put("cursor:-1", 40)
        return page

    rd.client.get_messages.side_effect = advance
    await rd.collect_sources()
    assert s.get("cursor:-1") == 40
    assert not order(s) and not rd.client.called


async def test_page_boundary_and_live_boundary_skip_whole_album(tmp_path):
    page = [message(i) for i in range(1, 110)] + [message(110, 22), message(111, 22), message(112)]
    rd = live_reader(tmp_path, {"-1": page})
    rd.boundaries[-1] = dialog(-1, 110)
    await rd.collect_sources()
    assert rd.s.get("cursor:-1") == 109 and not order(rd.s)
    await rd.collect_sources()
    assert order(rd.s) == ["-1"] and rd.s.get("cursor:-1") == 112
    assert rd.s.db.execute("SELECT post FROM parts").fetchone()[0].endswith(":112")
    assert rd.client.get_messages.await_count == 3
    assert rd.client.await_count == 3


async def test_history_and_inbox_do_not_check_dialogs(tmp_path):
    rd = live_reader(tmp_path, {"-1": [message(1)], "-2": [message(1)]})
    s = rd.s
    s.sources(["-1"], 1, rd.allowed)
    s.training(["-2"], 0, rd.allowed)
    with s.db:
        s.put("inbox", {"source": "-1"})
        s.put("history_end:1:-2", 2_000_000_000)
    rd.cfg = {**rd.cfg, "history_since": 1}
    await rd.collect_sources()
    assert not rd.client.called
    assert [tuple(r) for r in s.db.execute(
        "SELECT source,history FROM parts ORDER BY id"
    )] == [("-1", 0), ("-2", 1)]
