"""The human approval survives an interrupted Telegram keyboard update."""

import json
from datetime import datetime
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramBadRequest

from app import publishing, reactions
from app.store import MOSCOW
from app.telegram import Publisher

from .test_flow import CFG
from .test_series_delivery import setup


def ready(tmp_path, monkeypatch):
    s = setup(tmp_path)
    now = int(datetime(2026, 12, 28, 17, 37, tzinfo=MOSCOW).timestamp())
    monkeypatch.setattr(publishing.time, "time", lambda: now)
    with s.db:
        publishing.schedule(s, dict(publishing.DEFAULT, scheduled=True, reactions=True))
        s.put("reaction_icons", [{"id": "😍"}, {"id": "🔥"}])
        s.put("reaction_cap", 2)
    batch = publishing.batch(s, 1)
    publishing.release(s, 1, batch["tag"])
    oid = s.claim()["id"]
    with s.db:
        s.db.execute("UPDATE offers SET state='pending',control=11")
    s.compose(oid, 11, "palette", "0")
    s.compose(oid, 11, reactions.token("😍"), "1")
    msg = NS(chat=NS(id=-1001), message_id=11, edit_reply_markup=AsyncMock())
    q = NS(message=msg, from_user=NS(id=23), answer=AsyncMock(), data=f"queueyes:{oid}:2")
    bot = NS(edit_message_reply_markup=AsyncMock())
    return Publisher(s, {**CFG, "delivery_enabled": True}, bot), q, oid


def snapshot(s):
    return (
        list(map(tuple, s.db.execute("SELECT * FROM offers"))),
        list(map(tuple, s.db.execute("SELECT * FROM events"))),
        publishing.due(s),
    )


@pytest.mark.parametrize("stale", ["palette", "queueyes", "queuepublish", "now", "status", "no"])
async def test_restore_after_interrupted_edit(tmp_path, monkeypatch, stale):
    pub, q, oid = ready(tmp_path, monkeypatch)
    q.message.edit_reply_markup.side_effect = OSError("lost reply")
    with pytest.raises(OSError):
        await pub.callback(q)
    before = snapshot(pub.s)
    assert list(before[2]) == [oid]
    q.message.edit_reply_markup = AsyncMock()
    q.data = f"{stale}:{oid}:1"
    await pub.callback(q)
    text = q.answer.await_args.args[0]
    assert "Уже в очереди" in text and "28.12 19:12" in text and "МСК" in text
    mark = q.message.edit_reply_markup.await_args.kwargs["reply_markup"].inline_keyboard
    assert "😍" in mark[0][0].text and "19:12" not in mark[0][0].text
    assert "Позиция 1 из 1" in text
    assert [b.callback_data for row in mark for b in row] == [
        f"status:{oid}", f"qreact:{oid}:2", f"qedit:{oid}:2", f"unsend:{oid}:2"
    ]
    assert snapshot(pub.s) == before
    assert not pub.s.claim()


async def test_status_checks_binding_and_terminal_states(tmp_path, monkeypatch):
    pub, q, oid = ready(tmp_path, monkeypatch)
    await pub.callback(q)
    q.message.edit_reply_markup.reset_mock()
    q.data = f"status:{oid}"
    q.message.message_id = 22
    await pub.callback(q)
    assert "19:12" not in q.answer.await_args.args[0]
    q.message.message_id = 11
    q.from_user.id = 24
    await pub.callback(q)
    q.from_user.id = 23
    with pub.s.db:
        publishing.cancel(pub.s, oid)
    await pub.callback(q)
    q.message.edit_reply_markup.assert_not_awaited()


async def test_existing_cards_stay_static_on_schedule_change(tmp_path, monkeypatch):
    pub, q, oid = ready(tmp_path, monkeypatch)
    s = pub.s
    s.compose(oid, 11, reactions.token("🔥"), "2")
    s.compose(oid, 11, "yes", "3")
    before = snapshot(s)
    edit = pub.bot.edit_message_reply_markup
    await pub.sync_queue_card()
    first = edit.await_args.kwargs
    assert (first["chat_id"], first["message_id"]) == (-1001, 11)
    assert "😍 🔥" in first["reply_markup"].inline_keyboard[0][0].text
    assert snapshot(s) == before
    await pub.sync_queue_card()
    assert edit.await_count == 1
    with s.db:
        publishing.schedule(s, dict(publishing.config(s), pause=True))
    await pub.sync_queue_card()
    assert edit.await_count == 1
    q.data = f"status:{oid}"
    await pub.callback(q)
    assert "Пауза" in q.answer.await_args.args[0]
    q.message.edit_reply_markup.assert_not_awaited()
    with s.db:
        publishing.schedule(s, dict(publishing.config(s), pause=False))
    await pub.sync_queue_card()
    assert edit.await_count == 1
    with s.db:
        s.put("queue_cards", {})
    pub.pace = type(pub.pace)()
    edit.side_effect = TelegramBadRequest(method=None, message="message is not modified")
    await pub.sync_queue_card()
    await pub.sync_queue_card()
    assert edit.await_count == 2
    q.data = f"unsend:{oid}"
    await pub.callback(q)
    assert list(publishing.due(s)) == [oid]
    q.data = f"unsend:{oid}:3"
    await pub.callback(q)
    assert not publishing.due(s)
    assert not s.claim()


async def test_no_reaction_and_claim_during_answer(tmp_path, monkeypatch):
    pub, q, oid = ready(tmp_path, monkeypatch)
    pub.s.compose(oid, 11, "clear", "2")
    q.data = f"queueyes:{oid}:3"
    await pub.callback(q)
    mark = q.message.edit_reply_markup.await_args.kwargs["reply_markup"]
    assert "Без реакции" in mark.inline_keyboard[0][0].text
    q.message.edit_reply_markup.reset_mock()

    async def claim(*args, **kwargs):
        with pub.s.db:
            pub.s.db.execute("UPDATE offers SET state='publishing'")

    q.answer.side_effect = claim
    await pub.callback(q)
    q.message.edit_reply_markup.assert_not_awaited()
    assert not json.loads(pub.s.db.execute("SELECT payload FROM offers").fetchone()[0])["choice"]["icons"]


async def test_retry_after_applies_to_callback_and_background(tmp_path, monkeypatch):
    from aiogram.exceptions import TelegramRetryAfter

    pub, q, oid = ready(tmp_path, monkeypatch)
    q.message.edit_reply_markup.side_effect = TelegramRetryAfter(
        method=None, message="Too many requests", retry_after=30
    )
    await pub.callback(q)
    await pub.callback(q)
    await pub.sync_queue_card()
    assert q.message.edit_reply_markup.await_count == 1
    assert list(publishing.due(pub.s)) == [oid]
    pub.bot.edit_message_reply_markup.assert_not_awaited()
    assert not publishing.queue(pub.s)[0]["card_synced"]
    pub.pace = type(pub.pace)()
    await pub.sync_queue_card()
    assert publishing.queue(pub.s)[0]["card_synced"]


async def test_catalog_renumbering_and_schedule_hold(tmp_path, monkeypatch):
    pub, q, oid = ready(tmp_path, monkeypatch)
    s = pub.s
    with s.db:
        s.put("reaction_icons", [{"id": "😍"}, {"id": "custom:42"}])
    s.compose(oid, 11, "clear", "2")
    s.compose(oid, 11, reactions.token("custom:42"), "3")
    s.compose(oid, 11, "yes", "4")
    await pub.sync_queue_card()
    assert publishing.queue(s)[0]["card_synced"]
    with s.db:
        s.put("reaction_icons", [{"id": "custom:42"}])
    assert not publishing.queue(s)[0]["card_synced"]
    pub.pace = type(pub.pace)()
    await pub.sync_queue_card()
    edit = pub.bot.edit_message_reply_markup
    assert "№ 1" in edit.await_args.kwargs["reply_markup"].inline_keyboard[0][0].text
    with s.db:
        publishing.schedule(s, dict(publishing.config(s), scheduled=False))
    await pub.callback(q)
    assert "Пауза" in q.answer.await_args.args[0]
    assert not s.claim()
