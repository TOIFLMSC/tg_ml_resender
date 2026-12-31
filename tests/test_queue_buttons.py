"""Owner callbacks for an approved Telegram post, with local SQLite and fake Telegram."""

import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramRetryAfter

from app import publishing, reactions
from app.outbound import Outbound
from app.store import Store
from app.telegram import Publisher

from .test_card_actions import prepared
from .test_composition import find, press
from .test_flow import CFG
from .test_queue_hold import approved


def offer(s, oid):
    row = s.db.execute("SELECT * FROM offers WHERE id=?", (oid,)).fetchone()
    return dict(row, payload=json.loads(row["payload"]), items=json.loads(row["items"]))


async def tap(pub, q, action):
    pub.pace.at -= 5
    await press(pub, q, action)


def actions(q):
    return {b.callback_data.split(":")[0] for row in q.mark.inline_keyboard for b in row if b.callback_data}


async def test_album_edit_on_text_control_and_stale_actions(tmp_path):
    pub, q, oid = await prepared(tmp_path)
    s = pub.s
    await tap(pub, q, "queueyes")
    original = offer(s, oid)
    old_cancel = find(q, "unsend")
    old_edit = find(q, "qedit")
    for obj, key, value in ((q.from_user, "id", 24), (q.message.chat, "id", -1003),
                            (q.message, "message_id", 8)):
        before = getattr(obj, key)
        setattr(obj, key, value)
        await tap(pub, q, "qedit")
        assert offer(s, oid) == original
        setattr(obj, key, before)
    await tap(pub, q, "qedit")
    assert q.message.photo
    assert offer(s, oid)["payload"]["queue_sheet"]
    assert {f"qpick{i}" for i in range(1, 10)} <= actions(q)
    assert "Публикация на паузе" in q.mark.inline_keyboard[0][0].text
    assert "unsend" not in actions(q)
    assert oid not in publishing.due(s)
    stale_save = find(q, "qsave")
    await tap(pub, q, "qpick1")
    before = offer(s, oid)
    assert before["items"] == original["items"]
    assert before["payload"].get("choice") == original["payload"].get("choice")
    for q.data in [old_cancel, old_edit, stale_save, f"queuepublish:{oid}:0"]:
        await pub.callback(q)
        assert offer(s, oid) == before
    await tap(pub, q, "qopenrx")
    await tap(pub, q, "q" + reactions.token("🔥") + "+")
    await tap(pub, q, "qsave")
    saved = offer(s, oid)
    assert [i["pos"] for i in saved["items"]] == [3, 6, 9]
    assert saved["payload"]["choice"]["icons"] == ["🔥"]
    assert "queue_edit" not in saved["payload"]
    assert [saved[k] for k in ("id", "state", "vote", "updated", "control")] == [
        original[k] for k in ("id", "state", "vote", "updated", "control")
    ]
    assert "№ 3, 6, 9" in q.mark.inline_keyboard[0][0].text
    assert oid in publishing.due(s)
    for q.data in [old_cancel, old_edit, stale_save]:
        await pub.callback(q)
        assert offer(s, oid) == saved
    q.message.edit_media.assert_not_awaited()
    q.message.edit_caption.assert_not_awaited()
    assert pub.bot.send_message.await_count == 1
    assert pub.bot.send_media_group.await_count == 1


async def test_numbered_sheet_caption_repaired_after_restart(tmp_path):
    pub, q, oid = await prepared(tmp_path)
    pub.bot.edit_message_caption = AsyncMock()
    await tap(pub, q, "edit")
    await tap(pub, q, "queuepublish")
    await tap(pub, q, "qedit")
    await tap(pub, q, "qpick1")
    q.message.edit_caption.side_effect = OSError("lost receipt")
    with pytest.raises(OSError):
        await tap(pub, q, "qsave")
    assert "queue_edit" not in offer(pub.s, oid)["payload"]
    assert not publishing.queue(pub.s)[0]["card_synced"]
    pub.s.db.close()
    pub = Publisher(Store(tmp_path, pub.route), pub.cfg, pub.bot)
    await pub.sync_queue_card()
    edit = pub.bot.edit_message_caption.await_args.kwargs
    assert "№ 3, 6, 9" in edit["caption"]
    assert edit["message_id"] == 7
    assert "№ 3, 6, 9" in edit["reply_markup"].inline_keyboard[0][0].text
    assert publishing.queue(pub.s)[0]["card_synced"]
    q.message.edit_media.assert_not_awaited()


async def test_first_sheet_receipt_lost_and_empty_draft(tmp_path):
    pub, q, oid = await prepared(tmp_path)
    pub.bot.edit_message_media = AsyncMock()
    await tap(pub, q, "queueyes")
    await tap(pub, q, "qreact")
    assert q.message.photo is None
    assert not offer(pub.s, oid)["payload"]["queue_sheet"]
    q.message.edit_media.side_effect = OSError("lost receipt")
    with pytest.raises(OSError):
        await tap(pub, q, "qedit")
    assert oid not in publishing.due(pub.s)
    assert not offer(pub.s, oid)["payload"]["queue_sheet"]
    pub.s.db.close()
    pub = Publisher(Store(tmp_path, pub.route), pub.cfg, pub.bot, pub.reader)
    await pub.sync_queue_card()
    assert offer(pub.s, oid)["payload"]["queue_sheet"]
    edit = pub.bot.edit_message_media.await_args.kwargs
    assert edit["message_id"] == 7 and "№ 1, 3, 6, 9" in edit["media"].caption
    q.mark = edit["reply_markup"]
    q.message.edit_media.reset_mock()
    for pos in (1, 3, 6, 9):
        await tap(pub, q, f"qpick{pos}")
    assert "qsave" not in actions(q)
    assert "Выберите вложения" in q.mark.inline_keyboard[0][0].text
    assert oid not in publishing.due(pub.s)
    await tap(pub, q, "qdiscard")
    assert oid in publishing.due(pub.s)
    assert "№ 1, 3, 6, 9" in q.mark.inline_keyboard[0][0].text
    q.message.edit_media.assert_not_awaited()
    pub.bot.edit_message_media.assert_awaited_once()


async def test_fast_reaction_taps_keep_current_revision_and_never_reapprove(tmp_path):
    pub, q, oid = await prepared(tmp_path)
    await tap(pub, q, "queueyes")
    await tap(pub, q, "qreact")
    first, second = [find(q, "q" + reactions.token(v) + "+") for v in ("❤", "🔥")]
    for q.data in (first, second, first):
        pub.pace.at -= 5
        await pub.callback(q)
    edit = offer(pub.s, oid)["payload"]["queue_edit"]
    assert edit["choice"]["icons"] == ["❤", "🔥"]
    q.mark = q.message.edit_reply_markup.await_args.kwargs["reply_markup"]
    await tap(pub, q, "qdonerx")
    await tap(pub, q, "qsave")
    saved = offer(pub.s, oid)
    assert saved["payload"]["choice"]["icons"] == ["❤", "🔥"]
    q.data = second
    await pub.callback(q)
    assert offer(pub.s, oid) == saved
    assert q.message.photo is None
    assert pub.s.db.execute("SELECT count(*) FROM events WHERE kind='telegram'").fetchone()[0] == 1


async def test_single_reaction_restart_discard_and_claim(tmp_path, monkeypatch):
    s, first, second = approved(tmp_path, monkeypatch)
    bot = NS(edit_message_reply_markup=AsyncMock())
    pub = Publisher(s, dict(CFG, delivery_enabled=True), bot)
    await pub.sync_queue_card()
    pub.pace = Outbound()
    await pub.sync_queue_card()
    msg = NS(chat=NS(id=-1001), message_id=11, edit_reply_markup=AsyncMock(),
             edit_media=AsyncMock(), edit_caption=AsyncMock())
    q = NS(message=msg, from_user=NS(id=23), answer=AsyncMock(),
           mark=bot.edit_message_reply_markup.await_args_list[0].kwargs["reply_markup"])
    assert actions(q) == {"qreact", "status", "unsend"}
    original = offer(s, first)
    q.data = find(q, "qreact")
    msg.edit_reply_markup.side_effect = TelegramRetryAfter(method=None, message="slow", retry_after=30)
    await pub.callback(q)
    assert list(publishing.due(s)) == [second]
    assert not await pub.sync_queue_card()
    s.db.close()
    pub = Publisher(Store(tmp_path, pub.route), pub.cfg, bot)
    assert pub.cooldown() > 0
    pub.pace = Outbound()
    await pub.sync_queue_card()
    q.mark = bot.edit_message_reply_markup.await_args.kwargs["reply_markup"]
    msg.edit_reply_markup.side_effect = None
    msg.edit_reply_markup.reset_mock()
    await tap(pub, q, "q" + reactions.token("A") + "+")
    await tap(pub, q, "qdiscard")
    assert offer(pub.s, first)["payload"]["choice"] == original["payload"]["choice"]
    assert list(publishing.due(pub.s)) == [first, second]
    q.data = find(q, "qreact")
    slot = publishing.due(pub.s)[first]
    monkeypatch.setattr(publishing.time, "time", lambda: slot)
    assert pub.s.claim()["id"] == first
    before = offer(pub.s, first)
    await pub.callback(q)
    assert offer(pub.s, first) == before
    assert "уже идёт" in q.answer.await_args.args[0]
    msg.edit_media.assert_not_awaited()
    msg.edit_caption.assert_not_awaited()
