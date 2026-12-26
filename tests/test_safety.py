"""Regression coverage with no network, user media or model invocation."""

import io
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from app.telegram import Publisher, Reader
from app.worker import Replica
from deploy.adapter import snapshot, verify

from .test_flow import CFG, fixture, items, open_offer


def test_backup_integrity(tmp_path):
    s = fixture(tmp_path)
    for i, it in enumerate(items(9)):
        (s.media / it["key"]).write_bytes(str(i).encode())
    folder = tmp_path / "backup"
    folder.mkdir()
    snapshot(tmp_path, folder)
    verify(folder)
    (folder / "media" / items(1)[0]["key"]).write_bytes(b"changed")
    with pytest.raises(ValueError):
        verify(folder)


def test_no_copy_as_new_blind_vote(tmp_path):
    s = fixture(tmp_path)
    s.review("p", 0, [1] * 9, ["?"] * 9)
    s.add("b", "a", 456, False, items(1))
    s.predict("b", "new", [0.9], ["-"])
    s.review("b", 0, [1], ["-"])
    with s.db:
        s.put("round", 2)
    assert "new" not in s.metrics()
    s.sources([], 1, set())
    assert s.get("mode") == "closed" and not s.get("model")
    assert not s.metrics() and s.get("epoch") == 1


def test_round_and_epoch(tmp_path):
    rep = Replica(tmp_path, {})
    data = {
        "posts": [{"id": "p", "seq": 1, "invalid": 0, "items": []}],
        "events": [
            {"id": 1, "kind": "review", "post": "p", "data": json.dumps({"round": 1, "votes": [1]})}
        ],
        "round": 1,
        "epoch": 0,
        "invalid": [],
    }
    rep.fetch = lambda *args: io.BytesIO(json.dumps(data).encode())
    rep.sync()
    assert rep.snapshot()[0]["review"] is None
    data["round"] = 2
    rep.sync()
    assert rep.snapshot()[0]["review"]["votes"] == [1]
    with rep.db:
        rep.db.execute("INSERT INTO runs VALUES('old','','')")
    data.update(invalid=["p"], epoch=1)
    data["posts"] = [{"id": "q", "seq": 2, "invalid": 0, "items": [{"key": "a" * 64}]}]
    with pytest.raises(OSError):
        rep.sync()
    assert rep.epoch == 0 and not rep.synced
    data["posts"] = []
    rep.sync()
    assert not rep.snapshot()
    assert not rep.db.execute("SELECT * FROM runs").fetchall()


async def test_close_during_album_stops_controls(tmp_path):
    s = fixture(tmp_path)

    async def send_album(*args, **kwargs):
        with s.db:
            s.put("mode", "closed")
        return [NS(message_id=1)]

    bot = NS(send_media_group=send_album, send_message=AsyncMock())
    pub = Publisher(
        s, {**CFG, "delivery_enabled": True}, bot, NS(verify=AsyncMock(return_value=True))
    )
    with pytest.raises(ValueError, match="Paused"):
        await pub.send(open_offer(s))
    bot.send_message.assert_not_called()


async def test_deleted_source_does_not_send(tmp_path):
    s = fixture(tmp_path)
    pub = Publisher(
        s, {**CFG, "delivery_enabled": True}, NS(), NS(verify=AsyncMock(return_value=False))
    )
    with pytest.raises(ValueError, match="Original changed"):
        await pub.send(open_offer(s))
    assert s.get("mode") == "closed"


async def test_large_file_skip_and_resume(tmp_path):
    from datetime import UTC, datetime

    s = fixture(tmp_path)
    m = NS(
        id=123,
        grouped_id=None,
        date=datetime.now(UTC).replace(microsecond=0),
        photo=True,
        file=NS(size=201_000_000),
    )
    reader = Reader.__new__(Reader)
    reader.client = NS(get_messages=AsyncMock(return_value=[m]))
    reader.cfg = {"history_since": 1, "max_bytes": 200_000_000}
    reader.s = s
    reader.allowed = {"-100"}
    s.training(["-100"], 0, reader.allowed)
    await reader.collect("-100", True)
    assert s.get("archive:1:-100") == 123
    assert s.db.execute("SELECT 1 FROM events WHERE kind='skip'").fetchone()
