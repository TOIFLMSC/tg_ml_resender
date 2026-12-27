"""Exercise the reader with Telegram-shaped messages and no network or model calls."""

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from telethon.tl.types import (
    Document,
    Message,
    MessageMediaWebPage,
    PeerChannel,
    Photo,
    PhotoSize,
    WebPage,
)

from app.store import Store, dump
from app.telegram import Reader, fingerprint, kind


def setup(tmp_path):
    reader = Reader.__new__(Reader)
    reader.s = s = Store(tmp_path)
    reader.allowed = {"-1"}
    reader.cfg = {}
    s.sources(["-1"], 0, reader.allowed)
    s.flow.control("running", {})
    return reader


def photo(n=7):
    return NS(
        id=n,
        grouped_id=None,
        photo=NS(id=10 + n),
        file=NS(size=3, mime_type="image/jpeg"),
        date=datetime.now(UTC),
        edit_date=None,
        message="",
        entities=[],
        download_media=AsyncMock(side_effect=download),
    )


async def download(file, progress_callback):
    Path(file).write_bytes(b"abc")
    await progress_callback(3, 3)
    return file


def link(mime="video/mp4"):
    now = datetime.now(UTC)
    pic = Photo(11, 0, b"", now, [PhotoSize("x", 20, 20, 1)], 1)
    video = Document(22, 0, b"", now, mime, 3, 1, [])
    page = WebPage(1, "https://example.com", "example.com", 0, photo=pic, document=video)
    m = Message(7, PeerChannel(1), date=now, media=MessageMediaWebPage(page))
    m.download_media = AsyncMock(side_effect=download)
    return m


async def test_document_and_cover(tmp_path):
    rd = setup(tmp_path)
    m = link()
    assert kind(m) == "video" and m.file.size == 1
    assert kind(link("application/pdf")) is None
    assert await rd.ingest("-1", [m], False)
    item = json.loads(rd.s.flow.batch()[0]["doc"])["item"]
    assert (item["kind"], item["bytes"], item["mime"]) == ("video", 3, "video/mp4")
    before = fingerprint([m])
    m.document.id += 1
    assert before != fingerprint([m])


async def test_old_cover_replanned_and_retried_by_id(tmp_path):
    rd = setup(tmp_path)
    s = rd.s
    m = link()
    rd.client = NS(get_messages=AsyncMock(return_value=[m]))
    await rd.ingest("-1", [m], False)
    r = s.flow.batch()[0]
    doc = json.loads(r["doc"])
    doc["item"].update(kind="photo", bytes=1, mime="image/jpeg")
    with s.db:
        s.db.execute(
            "UPDATE parts SET size=1,doc=?,stage='failed',tries=5,issue='fetch:ValueError'",
            (dump(doc),),
        )
    s.flow.control("retry", {"id": r["id"]})
    await rd.drain()
    m.download_media.assert_not_called()
    refreshed = s.flow.batch()[0]
    assert refreshed["size"] == 3 and refreshed["id"] == r["id"]
    info = s.flow.part_status(r["id"])
    assert info["refresh"]["from_bytes"] == 1 and info["kind"] == "video"
    assert info["tries"] == 0 and "doc" not in info
    await rd.drain()
    job = s.flow.jobs()[0]
    assert job["item"]["kind"] == "video" and job["size"] == 3
    assert s.post(r["post"])["items"][0]["transfer"] == r["id"]
    assert not s.flow.status()["issues"]


async def test_edit_replans_album_once(tmp_path):
    rd = setup(tmp_path)
    s = rd.s
    part = [photo(), photo(8)]
    for m in part:
        m.grouped_id = 123
    await rd.ingest("-1", part, False)
    rows = s.flow.batch()
    rd.client = NS(get_messages=AsyncMock(return_value=part))
    part[1].message = "Updated"
    part[1].edit_date = datetime.now(UTC)
    await rd.drain()
    assert all(not m.download_media.called for m in part)
    assert [r["id"] for r in s.flow.batch()] == [r["id"] for r in rows]
    assert s.get("cursor:-1") == 8
    await rd.drain()
    assert s.post(rows[0]["post"])["caption"] == "Updated"
    assert all(m.download_media.await_count == 1 for m in part)


async def test_changed_limit_and_protection(tmp_path):
    rd = setup(tmp_path)
    m = photo()
    await rd.ingest("-1", [m], False)
    rd.client = NS(get_messages=AsyncMock(return_value=[m]))
    m.file.size = 2_000_000_001
    m.photo.id += 1
    await rd.drain()
    assert rd.s.flow.status()["issues"][0]["stage"] == "oversize"
    m.download_media.assert_not_called()


@pytest.mark.parametrize("problem", ["deleted", "protected", "wrong_id", "overshoot", "unknown"])
async def test_reasons_are_specific_and_redacted(tmp_path, problem):
    rd = setup(tmp_path)
    m = photo()
    await rd.ingest("-1", [m], False)
    rd.client = NS(get_messages=AsyncMock(return_value=[m]))
    if problem == "deleted":
        rd.client.get_messages.return_value = [None]
    elif problem == "protected":
        m.noforwards = True
    elif problem == "wrong_id":
        m.id += 1
    elif problem == "overshoot":

        async def too_large(file, progress_callback):
            Path(file).write_bytes(b"abcd")
            await progress_callback(4, 3)

        m.download_media.side_effect = too_large
    else:
        m.download_media.side_effect = ValueError("SECRET")
    await rd.drain()
    issue = rd.s.flow.status()["issues"][0]
    assert issue["stage"] == "retry" and issue["tries"] == 1
    assert issue["issue"].startswith("fetch:") and "SECRET" not in issue["issue"]
    expected = {
        "deleted": "недоступ",
        "protected": "защищ",
        "wrong_id": "состав",
        "overshoot": "размер",
        "unknown": "скачиван",
    }
    assert expected[problem] in issue["issue"].lower()
    assert not list(rd.s.media.iterdir())


async def test_pinned_attachment_is_not_replaced(tmp_path):
    rd = setup(tmp_path)
    part = [photo(), photo(8)]
    await rd.ingest("-1", part, False)
    first, second = rd.s.flow.batch()
    rd.s.flow.downloaded(first, "a" * 64)
    rd.client = NS(get_messages=AsyncMock(return_value=part))
    part[0].photo.id += 1
    await rd.drain()
    assert "уже скачанный" in rd.s.flow.part_status(second["id"])["issue"]
    assert rd.s.flow.part_status(first["id"])["refresh"] is None
    part[1].download_media.assert_not_called()


async def test_refresh_last_oversize_does_not_strand_remaining_photo(tmp_path):
    rd = setup(tmp_path)
    part = [photo(), photo(8)]
    await rd.ingest("-1", part, False)
    first, second = rd.s.flow.batch()
    rd.s.flow.downloaded(first, "a" * 64)
    rd.client = NS(get_messages=AsyncMock(return_value=part))
    part[1].file.size = 2_000_000_001
    await rd.drain()
    assert rd.s.flow.part_status(second["id"])["stage"] == "oversize"
    assert [i["transfer"] for i in rd.s.post(first["post"])["items"]] == [first["id"]]


async def test_owner_only_part_status(tmp_path):
    from aiohttp.test_utils import TestClient, TestServer

    from app.server import make_app

    from .test_flow import CFG

    rd = setup(tmp_path)
    await rd.ingest("-1", [photo()], False)
    path = "/api/pipeline?part=" + str(rd.s.flow.batch()[0]["id"])
    rd.s.db.close()
    async with TestClient(TestServer(make_app(tmp_path, CFG))) as client:
        assert (await client.get(path)).status == 401
        headers = {"Authorization": "Bearer " + CFG["ui_key"]}
        result = await (await client.get(path, headers=headers)).json()
        assert result["kind"] == "photo" and "doc" not in result
        assert (await client.get(path + "99", headers=headers)).status == 409
        assert (await client.get(path + "0" * 20, headers=headers)).status == 409


@pytest.mark.parametrize("state", ["failed", "retry", "waiting"])
async def test_album_refresh_preserves_sibling_state(tmp_path, state):
    rd = setup(tmp_path)
    flow = rd.s.flow
    part = [photo(), photo(8)]
    part[0].file.size = 4
    await rd.ingest("-1", part, False)
    first, second = flow.batch()
    rd.client = NS(get_messages=AsyncMock(return_value=part))
    if state == "waiting":
        flow.control("limits", {"values": {"file": 3}})
    else:
        with rd.s.db:
            rd.s.db.execute(
                "UPDATE parts SET stage=?,tries=2,issue='fetch:error',retry=4102444800 WHERE id=?",
                (state, first["id"]),
            )
    before = flow.part_status(first["id"])
    part[1].message = "updated"
    await rd.drain()
    after = flow.part_status(first["id"])
    assert {k: v for k, v in after.items() if k != "refresh"} == {
        k: v for k, v in before.items() if k != "refresh"
    }
    if state == "waiting":
        await rd.drain()
        assert flow.part_status(second["id"])["stage"] == "downloaded"
        assert not rd.s.db.execute("SELECT 1 FROM posts").fetchone()
        flow.control("limits", {"values": {"file": 4}})
        assert flow.batch()[0]["id"] == first["id"]

        async def four(file, progress_callback):
            Path(file).write_bytes(b"abcd")
            await progress_callback(4, 4)
            return file

        part[0].download_media.side_effect = four
        await rd.drain()
        assert len(rd.s.post(first["post"])["items"]) == 2


async def test_changed_failed_sibling_cannot_be_retried_above_limit(tmp_path):
    rd = setup(tmp_path)
    flow = rd.s.flow
    part = [photo(), photo(8)]
    await rd.ingest("-1", part, False)
    first, second = flow.batch()
    with rd.s.db:
        rd.s.db.execute(
            "UPDATE parts SET stage='failed',tries=5,issue='fetch:error' WHERE id=?", (first["id"],)
        )
    rd.client = NS(get_messages=AsyncMock(return_value=part))
    part[0].file.size = 2_000_000_001
    await rd.drain()
    flow.control("retry", {"id": first["id"]})
    assert flow.part_status(first["id"])["stage"] == "oversize"
    await rd.drain()
    assert [i["transfer"] for i in rd.s.post(first["post"])["items"]] == [second["id"]]
