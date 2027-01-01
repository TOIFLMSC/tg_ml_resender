import asyncio
import json
from datetime import UTC, datetime
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from telethon.errors import FloodWaitError

from app.store import Conflict, Store

from .test_refetch import link, photo
from .test_round_robin import setup
from .test_source_modes import message

INBOX = "-10077"


def reader(tmp_path, pages):
    rd = setup(tmp_path, pages)
    with rd.s.db:
        rd.s.put("inbox", {"source": INBOX})
        rd.s.put("cursor:" + INBOX, 0)
    return rd


async def test_inbox_poll_bypasses_full_round_and_obeys_pause_and_flood(tmp_path, monkeypatch):
    clock = 0
    monkeypatch.setattr("app.telegram.monotonic", lambda: clock)
    pages = {"-1": [message(1), message(2)], INBOX: [message(1), message(2)]}
    rd = reader(tmp_path, pages)
    s = rd.s
    s.flow.control("limits", {"values": {"round_posts": 1}})
    await rd.collect_sources()
    assert s.flow.round_room() == 0
    assert len(list(s.flow.pending_posts())) == 1
    assert s.get("last_collected_source") == "-1"
    assert s.get("cursor:" + INBOX) == 2
    pages[INBOX].append(message(3))
    clock = 24
    await rd.collect_sources()
    assert rd.client.get_messages.await_count == 2
    clock = 25
    await rd.collect_sources()
    assert s.get("cursor:" + INBOX) == 3
    assert rd.client.get_messages.await_count == 3
    clock = 50
    s.flow.control("paused", {})
    await rd.collect_sources()
    s.flow.control("inventory", {})
    rd.note_flood(FloodWaitError(request=None, capture=60))
    await rd.collect_sources()
    assert rd.client.get_messages.await_count == 3
    assert not s.flow.jobs()


async def test_successful_empty_page_records_poll_only_in_memory(tmp_path):
    rd = reader(tmp_path, {INBOX: []})
    assert rd.inbox_polled_at == 0
    await rd.poll_inbox()
    assert rd.inbox_polled_at > 0
    assert not rd.s.get("inbox_polled_at")


async def test_watch_inbox_while_ordinary_request_is_waiting(tmp_path):
    rd = reader(tmp_path, {"-1": [], INBOX: []})
    rd.ready = True
    rd.client.is_connected = lambda: True
    waiting = asyncio.Event()
    arrived = asyncio.Event()

    async def fetch(peer, **options):
        if peer == -1:
            waiting.set()
            await arrived.wait()
            return []
        arrived.set()
        return [message(1)]

    rd.client.get_messages = AsyncMock(side_effect=fetch)
    rd.inbox_task = asyncio.create_task(rd.watch_inbox())
    try:
        await asyncio.wait_for(rd.collect_sources(), timeout=2)
        assert waiting.is_set() and rd.s.get("cursor:" + INBOX) == 1
    finally:
        rd.inbox_task.cancel()
        await asyncio.gather(rd.inbox_task, return_exceptions=True)


async def test_watch_inbox_recovers_after_unexpected_poll_failure(tmp_path, monkeypatch):
    rd = reader(tmp_path, {INBOX: []})
    rd.ready = True
    rd.client.is_connected = lambda: True
    rd.client.get_messages = AsyncMock(side_effect=[RuntimeError("unexpected"), [message(1)]])
    clock = 0
    monkeypatch.setattr("app.telegram.monotonic", lambda: clock)

    async def advance(delay):
        nonlocal clock
        clock += delay
        if clock > 25:
            raise asyncio.CancelledError

    monkeypatch.setattr("app.telegram.asyncio.sleep", advance)
    with pytest.raises(asyncio.CancelledError):
        await rd.watch_inbox()
    assert rd.s.get("cursor:" + INBOX) == 1
    assert rd.s.get("issue:" + INBOX) is None


async def test_private_album_keeps_only_media_and_ignores_caption_edits(tmp_path):
    rd = reader(tmp_path, {INBOX: []})
    s = rd.s
    album = [photo(1), photo(2), photo(3)]
    for m in album:
        m.grouped_id = 456
        m.message = "private caption"
        m.entities = [NS(url="https://private.example")]
    for m, mime in zip(album[1:], ["video/mp4", "image/gif"], strict=True):
        m.photo, m.document = None, NS(id=m.id)
        m.video, m.gif = mime.startswith("video"), mime == "image/gif"
        m.file.mime_type = mime
    assert await rd.ingest(INBOX, album, False)
    rows = s.flow.batch()
    assert [json.loads(r["doc"])["item"]["kind"] for r in rows] == ["photo", "video", "animation"]
    assert all("private" not in r["doc"] for r in rows)
    album[0].message = "another caption"
    album[0].edit_date = datetime.now(UTC)
    assert not rd.refresh_inventory(rows[0], album)
    for r in rows:
        s.flow.downloaded(r, f"{r['id']:064x}")
    post = s.post(rows[0]["post"])
    assert post["caption"] == "" and post["entities"] == []
    assert post["history"] == 0 and post["round"] is None
    assert post["review"] == {
        "votes": [1, 1, 1], "groups": ["A", "A", "A"], "round": -1, "inbox": True,
    }
    rd.client.get_messages = AsyncMock(return_value=album)
    rd.client.get_entity = AsyncMock(return_value=NS())
    assert await rd.verify(post)
    album[1].document.id = 100
    assert not await rd.verify(post)
    album[1].document.id = 2
    album[0].action = NS(photo=album[0].photo)
    assert not await rd.verify(post)
    album[0].action = None
    album[0].noforwards = True
    assert not await rd.verify(post)


async def test_text_previews_protected_posts_and_incomplete_albums(tmp_path, monkeypatch):
    clock = 0
    monkeypatch.setattr("app.telegram.monotonic", lambda: clock)
    plain = message(1)
    plain.photo = plain.gif = plain.video = None
    preview = link()
    protected = message(8)
    protected.noforwards = True
    service = message(9)
    service.action = NS(photo=service.photo)
    first = message(10, 123)
    first.date = datetime.now(UTC)
    pages = {INBOX: [plain, preview, protected, service, first]}
    rd = reader(tmp_path, pages)
    await rd.collect_sources()
    assert not rd.s.flow.batch()
    assert rd.s.get("cursor:" + INBOX) == 9
    first.date = message(10).date
    pages[INBOX].append(message(11, 123))
    clock = 25
    await rd.collect_sources()
    assert len(rd.s.flow.batch()) == 2
    assert rd.s.get("cursor:" + INBOX) == 11


async def test_refresh_oversize_never_assembles_a_partial_album(tmp_path):
    rd = reader(tmp_path, {INBOX: []})
    s = rd.s
    album = [message(1, 9), message(2, 9)]
    await rd.ingest(INBOX, album, False)
    first, second = s.flow.batch()
    key = "a" * 64
    (s.media / key).write_bytes(b"fake")
    s.flow.downloaded(first, key)
    album[1].file.size = s.flow.limits["file"] + 1
    assert rd.refresh_inventory(second, album)
    assert not (s.media / key).exists()
    assert not s.flow.batch() and not s.flow.jobs()
    s.db.close()
    s = Store(tmp_path)
    s.flow.recover()
    assert not s.db.execute("SELECT id FROM posts").fetchone()
    assert not s.flow.status()["sources"]
    assert s.get("cursor:" + INBOX) == 2


def test_hidden_source_survives_source_replacement_and_is_not_training(tmp_path):
    rd = reader(tmp_path, {"-1": [], INBOX: []})
    s = rd.s
    version = s.get("sources")[INBOX]
    start = s.get("source_starts")[INBOX]
    with pytest.raises(Conflict):
        s.training([INBOX], 0, rd.allowed)
    s.sources([], 1, set())
    assert s.get("sources") == {INBOX: version}
    assert s.get("source_starts")[INBOX] == start
    s.sources(["-2"], 2, {"-2"})
    assert s.get("sources")[INBOX] == version
    assert s.get("cursor:" + INBOX) == 0
