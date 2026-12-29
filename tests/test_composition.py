"""Telegram album controls against real SQLite and fake Telegram boundaries."""

import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from app.store import Store
from app.telegram import Publisher
from app.worker import samples

from .test_flow import CFG, fixture, open_offer


async def offer(tmp_path, one=False):
    s = fixture(tmp_path)
    row = open_offer(s)
    if one:
        row["items"] = json.dumps(json.loads(row["items"])[:1])
        with s.db:
            s.db.execute("UPDATE offers SET items=?", (row["items"],))
    msgs = [
        NS(message_id=i, photo=[NS(file_id=str(i))], video=NS(file_id=str(i))) for i in range(4)
    ]
    bot = NS(
        send_media_group=AsyncMock(return_value=msgs),
        send_photo=AsyncMock(return_value=msgs[0]),
        send_message=AsyncMock(return_value=NS(message_id=7)),
    )
    reader = NS(verify=AsyncMock(return_value=True))
    pub = Publisher(s, {**CFG, "delivery_enabled": True}, bot, reader)
    await pub.send(row)
    msg = NS(
        chat=NS(id=-1001),
        message_id=7,
        edit_reply_markup=AsyncMock(),
        edit_media=AsyncMock(),
        edit_caption=AsyncMock(),
        photo=None,
    )
    q = NS(message=msg, from_user=NS(id=23), answer=AsyncMock())
    q.mark = bot.send_message.await_args.kwargs["reply_markup"]
    return pub, q


def find(q, prefix):
    for row in q.mark.inline_keyboard:
        for b in row:
            if b.callback_data:
                assert len(b.callback_data.encode()) <= 64
                if b.callback_data.startswith(prefix + ":"):
                    return b.callback_data
    raise AssertionError(prefix)


async def press(pub, q, action):
    q.data = find(q, action)
    await pub.callback(q)
    for method in [q.message.edit_media, q.message.edit_caption, q.message.edit_reply_markup]:
        if method.await_count:
            if method is q.message.edit_media:
                q.message.photo = True
            q.mark = method.await_args.kwargs["reply_markup"]
            method.reset_mock()


async def test_change_and_publish_once(tmp_path):
    pub, q = await offer(tmp_path)
    s = pub.s
    await press(pub, q, "edit")
    await press(pub, q, "pick1")
    await press(pub, q, "pick2")
    assert not s.claim()
    assert not s.db.execute("SELECT 1 FROM events WHERE kind='telegram'").fetchone()
    s.db.close()
    pub.s = s = Store(tmp_path, pub.route)
    await press(pub, q, "publish")
    await pub.callback(q)
    final = s.claim()
    assert [x["pos"] for x in json.loads(final["items"])] == [2, 3, 6, 9]
    assert not s.claim()
    await pub.send(final)
    media = pub.bot.send_media_group.await_args.kwargs["media"]
    assert len(media) == 4 and [m.media for m in media[1:]] == ["1", "2", "3"]
    assert pub.bot.send_media_group.await_args.args[0] == CFG["target"]
    events = s.db.execute("SELECT data FROM events WHERE kind='telegram'").fetchall()
    assert len(events) == 1
    p = s.post("p")
    p["telegram"] = json.loads(events[0][0])
    keys = [x["key"] for x in p["items"]]
    assert p["telegram"]["votes"] == {keys[i]: (-1 if not i else 1) for i in (0, 1, 2, 5, 8)}
    assert p["review"]["votes"] == [1, -1, 1, -1, -1, 1, -1, -1, 1]
    # Explicit choices supersede an earlier web rating. Unseen omissions remain neutral.
    features = {k: [i] for i, k in enumerate(keys)}
    assert samples([p], features, "photo")[1] == [0, 1, 0, 0, 1, 0, 0, 1]
    p["review"] = None
    assert samples([p], features, "photo")[1] == [0, 1, 1, 1]
    assert samples([p], features, "video")[1] == [1]


async def test_single_pick_cancel_stale_and_wrong_owner(tmp_path):
    pub, q = await offer(tmp_path, one=True)
    s = pub.s
    original_yes = find(q, "yes")
    q.from_user.id = 999
    await press(pub, q, "edit")
    q.from_user.id = 23
    q.message.message_id = 99
    await press(pub, q, "edit")
    q.message.message_id = 7
    await press(pub, q, "edit")
    stale = find(q, "publish")
    await press(pub, q, "pick1")
    assert all(
        not (b.callback_data or "").startswith("publish:")
        for row in q.mark.inline_keyboard
        for b in row
    )
    for q.data in [stale, original_yes]:
        await pub.callback(q)
        assert not s.claim()
    await press(pub, q, "cancel")
    assert not s.db.execute("SELECT 1 FROM events WHERE kind='telegram'").fetchone()
    await press(pub, q, "yes")
    assert len(json.loads(s.claim()["items"])) == 1


@pytest.mark.parametrize("fail", [False, True])
async def test_restored_files_and_single_publish(tmp_path, fail):
    pub, q = await offer(tmp_path, one=True)
    s = pub.s
    items = s.post("p")["items"]
    items[1]["transfer"] = 1
    path = s.media / items[1]["key"]
    with s.db:
        s.db.execute("UPDATE posts SET items=?", (json.dumps(items),))

    async def restore(post, item, verified):
        assert verified is True
        assert item == items[1]
        path.write_bytes(b"ok")

    async def upload(chat, file, **kwargs):
        assert path.is_file() and file.path == path and chat == CFG["target"]
        assert kwargs["reply_markup"] is None
        if fail:
            raise OSError("connection lost")
        return NS(message_id=18)

    pub.reader.restore_item = AsyncMock(side_effect=restore)
    pub.bot.send_photo = AsyncMock(side_effect=upload)
    for action in ("edit", "pick1", "pick2", "publish"):
        await press(pub, q, action)
    assert not path.exists()
    if fail:
        with pytest.raises(OSError):
            await pub.send(s.claim())
    else:
        await pub.send(s.claim())
    assert not path.exists()
    assert pub.reader.restore_item.await_count == pub.bot.send_photo.await_count == 1
    assert not s.claim()


async def test_no_duplicates_and_invalid_routes(tmp_path):
    pub, q = await offer(tmp_path)
    s = pub.s
    await press(pub, q, "edit")
    await press(pub, q, "pick2")
    items = s.post("p")["items"]
    s.add("prior", "a", 99, True, [items[1]])
    await press(pub, q, "publish")
    assert not s.claim()
    assert "уже" in q.answer.await_args.args[0]
    await press(pub, q, "pick2")
    await press(pub, q, "pick1")
    await press(pub, q, "publish")
    assert s.claim()
    assert items[0]["key"] in s.reserved_keys()


async def test_cancel_without_feedback_and_revoke(tmp_path):
    pub, q = await offer(tmp_path)
    await press(pub, q, "edit")
    await press(pub, q, "pick1")
    pub.s.sources([], 1, set())
    await press(pub, q, "publish")
    assert not pub.s.claim()
    assert not pub.s.db.execute("SELECT 1 FROM events WHERE kind='telegram'").fetchone()


async def test_no_unseen_caption_after_restoring_everything(tmp_path):
    pub, q = await offer(tmp_path)
    await press(pub, q, "edit")
    for n in [2, 4, 5, 7, 8]:
        await press(pub, q, f"pick{n}")
    await press(pub, q, "publish")
    await pub.send(pub.s.claim())
    sent = pub.bot.send_media_group.await_args.kwargs["media"]
    assert len(sent) == 9 and "Test" not in sent[0].caption and "Channel" in sent[0].caption


async def test_oversized_and_failed_redraw(tmp_path):
    pub, q = await offer(tmp_path)
    s = pub.s
    items = s.post("p")["items"]
    items[1]["bytes"] = 11 * 1024 * 1024
    with s.db:
        s.db.execute("UPDATE posts SET items=?", (json.dumps(items),))
    q.message.edit_media.side_effect = OSError()
    with pytest.raises(OSError):
        await press(pub, q, "edit")
    q.message.edit_media.side_effect = None
    await press(pub, q, "yes")
    assert not s.claim()
    await press(pub, q, "pick2")
    assert "лимит" in q.answer.await_args.args[0]
    await press(pub, q, "publish")
    assert len(json.loads(s.claim()["items"])) == 4


def test_ten_items_and_keyboard(tmp_path):
    import io

    from PIL import Image

    from app.album import keyboard, picker, sheet

    from .test_flow import items

    assert len(keyboard("solo").inline_keyboard) == 1
    media = items(10)
    media[0]["origin"] = list(range(45, 55))
    original = [i["key"] for i in media[:3]]
    post = {"items": media, "source": "-100123"}
    _, markup = picker("z" * 20, post, original, {"edit_rev": 321, "draft": original})
    rows = markup.inline_keyboard
    assert [len(row) for row in rows] == [5, 5, 1, 2]
    assert rows[2][0].url == "https://t.me/c/123/45"
    assert rows[0][0].text == "✓ 1" and rows[1][4].text == "＋ 10"
    assert rows[-1][-1].text == "В канал · 3"
    png = io.BytesIO()
    Image.new("RGB", (64, 64), "#ff0000").save(png, format="PNG")
    (tmp_path / media[0]["key"]).write_bytes(png.getvalue())
    grid = Image.open(io.BytesIO(sheet(media, tmp_path, {10: png.getvalue()})))
    assert grid.size == (1500, 704)
    assert grid.getpixel((150, 176))[0] > 230 and grid.getpixel((1350, 528))[0] > 230


async def test_inaccessible_message_cannot_vote(tmp_path):
    from aiogram.types import InaccessibleMessage

    pub, q = await offer(tmp_path)
    q.message = InaccessibleMessage(chat={"id": -1001, "type": "channel"}, message_id=7, date=0)
    q.data = find(q, "yes")
    await pub.callback(q)
    assert q.answer.await_args.args == ("Недоступно",)
    assert not pub.s.claim()
    assert not pub.s.db.execute("SELECT 1 FROM events WHERE kind='telegram'").fetchone()


async def test_thumbnail_size_and_flood_wait(tmp_path, monkeypatch):
    from telethon.errors import FloodWaitError

    from app.telegram import Reader

    reader = Reader.__new__(Reader)
    reader.s = fixture(tmp_path)
    small = NS(w=320, h=180, size=8000)
    large = NS(w=4000, h=3000, size=2_000_000)
    msg = NS(photo=NS(sizes=[small, large]), download_media=AsyncMock(return_value=b"pic"))
    reader.client = NS(get_messages=AsyncMock(return_value=[msg]))
    monkeypatch.setattr("app.telegram.fingerprint", lambda part: "fp")
    post = {"source": "-100123", "items": [{"origin": [9], "fingerprint": "fp"}]}
    assert await reader.album_thumbs(post, [1]) == {1: b"pic"}
    msg.download_media.assert_awaited_once_with(file=bytes, thumb=small)
    reader.client.get_messages.side_effect = FloodWaitError(request=None, capture=60)
    assert await reader.album_thumbs(post, [1]) == {}
    assert await reader.album_thumbs(post, [1]) == {}
    assert reader.client.get_messages.await_count == 2
