import asyncio
import hashlib
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from telethon.errors import FloodWaitError
from telethon.tl.types import PeerChannel

from app import dedup
from app import target_history as sync
from app.store import Store, dump

from .test_flow import CFG, items
from .test_source_modes import reader

TARGET = -1000000000077
SOURCE = str(TARGET)
CONFIG = {**CFG, "target": TARGET}
ROUTE = [CFG["owner"], CFG["review"], TARGET]
END = 1_800_000_000


def media(mid, kind="photo", stamp=END + 1):
    content = str(mid).encode()

    async def download(file, progress_callback):
        Path(file).write_bytes(content)
        await progress_callback(len(content), len(content))
        return file

    return NS(
        id=mid, peer_id=PeerChannel(77), date=datetime.fromtimestamp(stamp, UTC),
        message="private", edit_date=None, photo=NS(id=mid) if kind == "photo" else None,
        document=NS(id=mid) if kind != "photo" else None,
        file=NS(size=len(content)), video=kind == "video", gif=kind == "animation",
        download_media=AsyncMock(side_effect=download),
    )


def setup(path, pages):
    s = Store(path, ROUTE)
    rd = reader(s)
    rd.cfg = CONFIG
    rd.checked_owner = CONFIG["owner"]
    rd.ready = True
    rd.allowed.add(SOURCE)
    if not s.get("training"):
        s.training([SOURCE], 0, rd.allowed)
        with s.db:
            s.put(f"history_end:1:{SOURCE}", END)
            s.put(f"archive:1:{SOURCE}", 12)
            s.put("cursor:" + SOURCE, 9)
        s.flow.control("running", {})

    async def fetch(peer, *, limit=None, min_id=0, reverse=False, offset_date=None, ids=None):
        assert peer == TARGET
        if ids is not None:
            return [next((m for m in pages if m.id == mid), None) for mid in ids]
        assert reverse
        return [m for m in pages if m.id > min_id and (
            offset_date is None or m.date > offset_date
        )][:limit]

    rd.client.get_messages = AsyncMock(side_effect=fetch)
    return s, NS(reader=rd, ready=True)


@pytest.fixture(autouse=True)
def index(monkeypatch):
    check = AsyncMock(return_value=True)
    monkeypatch.setattr(dedup, "index_media", check)
    return check


def key(mid):
    return hashlib.sha256(str(mid).encode()).hexdigest()


async def test_boundaries_restart_overlap_and_no_training_side_effects(tmp_path, index):
    pages = [media(1, stamp=END - 90), media(2, stamp=END), media(4, "video")]
    s, conn = setup(tmp_path, pages)
    assert not sync.keys(s) and sync.status(s)["registered"] == 0
    assert not s.db.execute("SELECT 1 FROM sqlite_master WHERE name='target_media'").fetchone()
    await sync.poll(s, conn, CONFIG)
    assert sync.keys(s) == {key(2), key(4)}
    assert s.dedup_dirty
    assert not s.db.execute("SELECT 1 FROM posts").fetchone()
    assert not s.db.execute("SELECT 1 FROM parts").fetchone()
    assert s.get(f"archive:1:{SOURCE}") == 12 and s.get("cursor:" + SOURCE) == 9
    assert not s.get("sources") and not list(s.media.iterdir())
    s.db.close()
    pages.insert(2, media(3, "animation"))
    s, conn = setup(tmp_path, pages)
    await sync.poll(s, conn, CONFIG)
    assert [c.args[2] for c in index.await_args_list] == ["photo", "video", "animation"]
    assert sync.keys(s) == {key(2), key(3), key(4)}
    assert sync.status(s)["registered"] == 3
    assert "private" not in dump(sync.status(s))
    assert all(m.download_media.await_count <= 1 for m in pages)
    assert not conn.reader.client.send_read_acknowledge.called
    s.route = [ROUTE[0] + 1, ROUTE[1], TARGET]
    assert not sync.keys(s) and not sync.status(s)["registered"]


async def test_pagination_interrupted_files_and_deleted_messages(tmp_path, monkeypatch, index):
    clock = END
    monkeypatch.setattr(sync, "time", NS(time=lambda: clock))
    pages = [media(i) for i in range(1, 61)]
    pages[0].download_media.return_value = None
    pages[0].download_media.side_effect = None
    pages[1].download_media.side_effect = OSError("private")
    pages[2].file.size = 2_000_000_001
    index.return_value = False
    s, conn = setup(tmp_path, pages)
    assert await sync.poll(s, conn, CONFIG)
    assert sync.status(s)["pending"] == 44
    assert sync.status(s)["skipped"] == 1
    assert sync.status(s)["exact_only"] == 5
    assert not list(s.media.iterdir())
    pages.pop(1)
    while await sync.poll(s, conn, CONFIG):
        pass
    assert len(sync.keys(s)) == 57
    assert sync.status(s)["pending"] == 2
    pages[0] = media(1)
    clock += sync.RETRY
    await sync.poll(s, conn, CONFIG)
    assert sync.status(s)["skipped"] == 2 and not sync.status(s)["pending"]
    assert len(sync.keys(s)) == 58 and key(1) in sync.keys(s)
    assert not list(s.media.iterdir())


@pytest.mark.parametrize("edited_before_poll", [True, False])
async def test_only_matching_final_receipts_are_reused(tmp_path, index, edited_before_poll):
    pages = [media(i) for i in range(1, 6)]
    s, conn = setup(tmp_path, pages)
    album = items(3)
    s.add("p", "-1", END, False, album)
    log = {"sending0": [4], "publishing0": [1, 2], "publishing1": [3]}
    with s.db:
        s.db.execute(
            """INSERT INTO offers(id,post,items,state,payload,log)
            VALUES('o','p',?,'sent',?,?)""", (dump(album), dump({"route": s.route}), dump(log))
        )
    if not edited_before_poll:
        await sync.poll(s, conn, CONFIG)
        assert sync.keys(s) == {it["key"] for it in album} | {key(4), key(5)}
        assert index.await_count == 2
        assert all(not m.download_media.called for m in pages[:3])
    pages[0] = media(100)
    pages[0].id = 1
    if edited_before_poll:
        pages[0].edit_date = datetime.fromtimestamp(END + 10, UTC)
    await sync.poll(s, conn, CONFIG)
    assert key(100) in sync.keys(s)
    assert key(100) in {call.args[1] for call in index.await_args_list}
    assert all(not m.download_media.called for m in pages[1:3])
    await sync.poll(s, conn, CONFIG)
    pages[0].download_media.assert_awaited_once()


async def test_transient_decoder_retry_keeps_exact_key(tmp_path, monkeypatch, index):
    clock = END
    monkeypatch.setattr(sync, "time", NS(time=lambda: clock))
    index.side_effect = [None, False, True]
    pages = [media(1, "video"), media(2, "animation")]
    s, conn = setup(tmp_path, pages)
    await sync.poll(s, conn, CONFIG)
    assert sync.keys(s) == {key(1), key(2)}
    assert sync.status(s)["pending"] == 1
    assert sync.status(s)["registered"] == 2
    s.db.close()
    s, conn = setup(tmp_path, pages)
    clock += 3599
    await sync.poll(s, conn, CONFIG)
    assert index.await_count == 2
    clock += 1
    await sync.poll(s, conn, CONFIG)
    assert index.await_count == 3
    assert sync.keys(s) == {key(1), key(2)}
    assert sync.status(s)["exact_only"] == 1 and not sync.status(s)["pending"]
    assert pages[0].download_media.await_count == 2
    pages[1].download_media.assert_awaited_once()
    assert not list(s.media.iterdir())


async def test_retry_download_error_does_not_forget_key(tmp_path, monkeypatch, index):
    clock = END
    monkeypatch.setattr(sync, "time", NS(time=lambda: clock))
    index.return_value = None
    pages = [media(1, "video")]
    s, conn = setup(tmp_path, pages)
    await sync.poll(s, conn, CONFIG)
    clock += 3600
    pages[0].download_media.side_effect = OSError("temporary")
    await sync.poll(s, conn, CONFIG)
    assert sync.keys(s) == {key(1)}
    assert sync.status(s)["pending"] == 1
    assert not list(s.media.iterdir())


async def test_only_real_target_media_and_safe_decoder_failure(tmp_path, index):
    pages = [media(i) for i in range(1, 7)]
    pages[0].action = NS(photo=pages[0].photo)
    pages[1].web_preview = NS(photo=pages[1].photo)
    pages[2].noforwards = True
    pages[3].peer_id = PeerChannel(123)
    pages[4].file.size = 0
    index.side_effect = ValueError("private")
    s, conn = setup(tmp_path, pages)
    await sync.poll(s, conn, CONFIG)
    assert sync.keys(s) == {key(6)}
    assert sync.status(s)["exact_only"] == 1
    assert sync.status(s)["skipped"] == 1
    assert not list(s.media.iterdir())
    assert all(not m.download_media.called for m in pages[:-1])


async def test_owner_change_during_fetch_discards_page(tmp_path):
    s, conn = setup(tmp_path, [media(1)])

    async def fetch(*args, **kwargs):
        conn.reader.checked_owner = 8
        return [media(1)]

    conn.reader.client.get_messages.side_effect = fetch
    await sync.poll(s, conn, CONFIG)
    assert not sync.keys(s) and not sync.status(s)["checked_at"]
    assert not sync.status(s)["pending"]


async def test_disabled_wrong_owner_and_flood_stop_requests(tmp_path):
    s, conn = setup(tmp_path, [media(1)])
    rd = conn.reader
    for mode in ("inventory", "paused"):
        s.flow.control(mode, {})
        assert not await sync.poll(s, conn, CONFIG)
    s.flow.control("running", {})
    rd.checked_owner = 11
    assert not await sync.poll(s, conn, CONFIG)
    rd.checked_owner = CFG["owner"]
    assert not await sync.poll(s, conn, {**CONFIG, "target": -111})
    rd.client.get_messages.assert_not_called()
    rd.client.get_messages.side_effect = FloodWaitError(request=None, capture=60)
    await sync.poll(s, conn, CONFIG)
    assert rd.flood_delay()
    await sync.poll(s, conn, CONFIG)
    rd.client.get_messages.assert_awaited_once()


async def test_lost_end_and_old_history_boundaries(tmp_path):
    s, conn = setup(tmp_path, [media(1, stamp=END - 100), media(2)])
    with s.db:
        s.put(f"history_end:1:{SOURCE}", None)
        s.put(f"archive:1:{SOURCE}", None)
    await sync.poll(s, conn, CONFIG)
    conn.reader.client.get_messages.assert_not_called()
    s.add("older", SOURCE, END, True, items(1))
    await sync.poll(s, conn, CONFIG)
    assert sync.keys(s) == {key(2)}


async def test_cancel_keeps_pending_and_clears_temporary_media(tmp_path):
    msg = media(1)
    s, conn = setup(tmp_path, [msg])

    async def interrupted(file, progress_callback):
        Path(file).write_bytes(b"partial")
        raise asyncio.CancelledError

    msg.download_media.side_effect = interrupted
    with pytest.raises(asyncio.CancelledError):
        await sync.poll(s, conn, CONFIG)
    assert sync.status(s)["pending"] == 1
    assert not s.flow.reserved and not s.flow.active and not list(s.media.iterdir())
    conn.ready = False
    await sync.poll(s, conn, CONFIG)
    assert msg.download_media.await_count == 1
