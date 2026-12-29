"""Exercise Telegram read boundaries against the real inventory and a fake session."""

from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from telethon import functions, types, utils
from telethon.errors import FloodWaitError

from app import read_receipts
from app.store import Store

from .test_source_modes import message, reader

SOURCE = str(utils.get_peer_id(types.PeerChannel(7001)))
OTHER = str(utils.get_peer_id(types.PeerChannel(7002)))


def setup(tmp_path, sources=(SOURCE,)):
    rd = reader(Store(tmp_path, [23, -1001, -1002]))
    rd.allowed = set(sources)
    rd.s.sources(list(sources), 0, rd.allowed, "unread", borders={v: (10, 1) for v in sources})
    rd.s.flow.control("running", {})
    rd.ready = True
    rd.checked_owner = 23
    rd.dialogs = {s: 10 for s in sources}
    rd.writes = []

    async def telegram(query):
        if isinstance(query, functions.messages.GetPeerDialogsRequest):
            return NS(
                dialogs=[
                    NS(
                        peer=types.PeerChannel(utils.resolve_id(peer)[0]),
                        top_message=999,
                        read_inbox_max_id=rd.dialogs[str(peer)],
                    )
                    for peer in query.peers
                ]
            )
        assert isinstance(query, functions.channels.ReadHistoryRequest)
        rd.writes.append((str(query.channel), query.max_id))
        rd.dialogs[str(query.channel)] = query.max_id
        return True

    rd.client = AsyncMock(side_effect=telegram)
    return rd


async def collect(rd, ids, *, source=SOURCE, count=None):
    batch = [message(i, 54 if len(ids) > 1 else None) for i in ids]
    assert await rd.ingest(source, batch, False)
    rows = rd.s.db.execute(
        "SELECT * FROM parts WHERE source=? AND stage='waiting' ORDER BY id", (source,)
    ).fetchall()[-len(ids) :]
    for r in rows[:count]:
        rd.s.flow.downloaded(r, f"{r['id']:064x}")
    return rows


async def test_coalesce_to_last_complete_album_and_backfill_once(tmp_path):
    rd = setup(tmp_path)
    await collect(rd, [11])
    failed = await collect(rd, [12], count=0)
    rd.s.flow.failed(failed[0], "test")
    await collect(rd, [15, 16, 17])
    tail = await collect(rd, [18, 19], count=1)
    await read_receipts.sync(rd)
    assert rd.writes == [(SOURCE, 17)]
    assert rd.s.get("cursor:" + SOURCE) == 19
    assert rd.s.flow.status()["reads"]["covered"] == 2
    rd.client.reset_mock()
    await read_receipts.sync(rd)
    rd.client.assert_not_awaited()
    rd.s.flow.downloaded(tail[1], "f" * 64)
    await read_receipts.sync(rd)
    assert rd.writes[-1] == (SOURCE, 19)
    rd.s.db.close()
    fresh = reader(Store(tmp_path, [23, -1001, -1002]))
    fresh.ready, fresh.checked_owner, fresh.allowed = True, 23, {SOURCE}
    entry = fresh.s.get("source_reads")[SOURCE]
    assert entry["binding"] == [23, fresh.s.get("sources")[SOURCE]] and entry["upto"] == 19
    await read_receipts.sync(fresh)
    fresh.client.assert_not_awaited()


@pytest.mark.parametrize("stage", ["failed", "retry", "waiting", "oversize", "retired"])
async def test_never_end_on_incomplete_post(tmp_path, stage):
    rd = setup(tmp_path)
    rows = await collect(rd, [20, 21])
    with rd.s.db:
        rd.s.db.execute("UPDATE parts SET stage=? WHERE id=?", (stage, rows[-1]["id"]))
    await read_receipts.sync(rd)
    rd.client.assert_not_awaited()


async def test_only_active_external_generation(tmp_path):
    rd = setup(tmp_path, (SOURCE, OTHER))
    await collect(rd, [13], source=SOURCE)
    await collect(rd, [25], source=OTHER)
    rd.s.sources([OTHER], 1, rd.allowed)
    rd.s.sources([SOURCE, OTHER], 2, rd.allowed)
    await read_receipts.sync(rd)
    assert rd.writes == [(OTHER, 25)]


@pytest.mark.parametrize(
    "blocked",
    ["paused", "inventory", "target", "review", "owner", "forbidden", "invalid", "history"],
)
async def test_guards(tmp_path, blocked):
    rd = setup(tmp_path)
    await collect(rd, [21])
    if blocked in ("paused", "inventory"):
        rd.s.flow.control(blocked, {})
    elif blocked in ("target", "review"):
        rd.cfg = {**rd.cfg, blocked: int(SOURCE)}
    elif blocked == "forbidden":
        rd.allowed.clear()
    elif blocked == "owner":
        rd.checked_owner = 99
    else:
        with rd.s.db:
            rd.s.db.execute(f"UPDATE posts SET {blocked}=1")
    await read_receipts.sync(rd)
    rd.client.assert_not_awaited()


async def test_manual_read_and_different_channels(tmp_path):
    rd = setup(tmp_path, (SOURCE, OTHER))
    await collect(rd, [30])
    await collect(rd, [20], source=OTHER)
    rd.dialogs[SOURCE] = 50
    await read_receipts.sync(rd)
    assert rd.writes == [(OTHER, 20)]
    assert rd.s.flow.status()["reads"]["confirmed"] == 2
    assert rd.s.flow.status()["reads"]["advanced"] == 1


async def test_telegram_pause_shared_and_error_does_not_change_collection(tmp_path):
    rd = setup(tmp_path)
    await collect(rd, [22])
    rd.client.side_effect = FloodWaitError(request=None, capture=45)
    await read_receipts.sync(rd)
    assert rd.flood_delay() >= 44
    await read_receipts.sync(rd)
    assert rd.client.await_count == 1
    assert rd.s.get("cursor:" + SOURCE) == 22
    assert rd.s.flow.status()["reads"]["confirmed"] == 0


async def test_removed_while_looking_up_dialogs(tmp_path):
    rd = setup(tmp_path)
    await collect(rd, [33])
    peer_lookup = rd.client.side_effect

    async def removed(query):
        result = await peer_lookup(query)
        rd.s.sources([], 1, rd.allowed)
        return result

    rd.client.side_effect = removed
    await read_receipts.sync(rd)
    assert not rd.writes and not rd.s.get("source_reads")


async def test_missing_ack_safely_rechecks_before_writing(tmp_path, monkeypatch):
    rd = setup(tmp_path)
    await collect(rd, [20, 21])
    normal = rd.client.side_effect
    tick = [0]
    monkeypatch.setattr(read_receipts, "time", NS(monotonic=lambda: tick[0]))

    async def lose_response(query):
        result = await normal(query)
        if rd.writes:
            raise OSError("lost read receipt")
        return result

    rd.client.side_effect = lose_response
    await read_receipts.sync(rd)
    assert rd.s.flow.status()["reads"]["confirmed"] == 0
    tick[0] += 61
    await read_receipts.sync(rd)
    assert rd.client.await_count == 2
    rd.client.side_effect = normal
    tick[0] += 61
    await read_receipts.sync(rd)
    assert rd.s.flow.status()["reads"]["confirmed"] == 1
    assert rd.writes == [(SOURCE, 21)]


async def test_backfill_drains_even_without_more_downloads(tmp_path, monkeypatch):
    monkeypatch.setattr(read_receipts, "BATCH", 1)
    rd = setup(tmp_path, (SOURCE, OTHER))
    await collect(rd, [30])
    await collect(rd, [38], source=OTHER)
    await read_receipts.sync(rd)
    assert len(rd.writes) == 1
    await read_receipts.sync(rd)
    assert sorted(rd.writes) == sorted([(SOURCE, 30), (OTHER, 38)])
    assert rd.s.flow.status()["reads"]["covered"] == 2


async def test_stage_rechecked_before_write_and_ack_verified(tmp_path):
    rd = setup(tmp_path, (SOURCE, OTHER))
    part = (await collect(rd, [30]))[0]
    await collect(rd, [38], source=OTHER)
    normal = rd.client.side_effect

    async def changed(query):
        if isinstance(query, functions.channels.ReadHistoryRequest):
            # Server acknowledges request but read boundary is not yet updated.
            assert query.channel == int(OTHER)
            return True
        with rd.s.db:
            rd.s.db.execute("UPDATE parts SET stage='waiting' WHERE id=?", (part["id"],))
        return await normal(query)

    rd.client.side_effect = changed
    await read_receipts.sync(rd)
    report = rd.s.flow.status()["reads"]
    assert report["confirmed"] == 0 and report["errors"] == {OTHER: "NotConfirmed"}


async def test_album_with_repeated_content_uses_all_original_messages(tmp_path):
    rd = setup(tmp_path)
    rows = await collect(rd, [100, 102], count=0)
    for row in rows:
        rd.s.flow.downloaded(row, "a" * 64)
    assert len(rd.s.post(rows[0]["post"])["items"]) == 1
    await read_receipts.sync(rd)
    assert rd.writes == [(SOURCE, 102)]


@pytest.mark.parametrize("terminal", [False, True])
async def test_download_remains_successful_if_pc_failed(tmp_path, terminal):
    rd = setup(tmp_path)
    part = (await collect(rd, [30]))[0]
    for _ in range(rd.s.flow.limits["attempts"] if terminal else 1):
        rd.s.flow.ack(
            {
                "id": part["id"],
                "key": f"{part['id']:064x}",
                "op": "error",
                "error": "InferenceError",
            }
        )
    await read_receipts.sync(rd)
    assert rd.writes == [(SOURCE, 30)]


async def test_real_download_failure_with_old_key_is_not_ready(tmp_path):
    rd = setup(tmp_path)
    part = (await collect(rd, [30]))[0]
    rd.s.flow.ack({"id": part["id"], "key": f"{part['id']:064x}", "op": "missing"})
    again = rd.s.db.execute("SELECT * FROM parts WHERE id=?", (part["id"],)).fetchone()
    rd.s.flow.failed(again, "DownloadError")
    await read_receipts.sync(rd)
    rd.client.assert_not_awaited()


@pytest.mark.parametrize("interval", [10, 121])
async def test_unresolvable_peer_cannot_block_other_channels(tmp_path, monkeypatch, interval):
    tick = [0]
    monkeypatch.setattr(read_receipts, "time", NS(monotonic=lambda: tick[0]))
    rd = setup(tmp_path, (SOURCE, OTHER))
    await collect(rd, [30])
    await collect(rd, [38], source=OTHER)
    normal = rd.client.side_effect

    async def missing_peer(query):
        if (
            isinstance(query, functions.messages.GetPeerDialogsRequest)
            and int(SOURCE) in query.peers
        ):
            raise ValueError("Unknown peer")
        return await normal(query)

    rd.client.side_effect = missing_peer
    for _ in range(3):
        await read_receipts.sync(rd)
        tick[0] += interval
    assert rd.writes == [(OTHER, 38)]
    assert rd.s.flow.status()["reads"]["errors"] == {SOURCE: "ValueError"}
