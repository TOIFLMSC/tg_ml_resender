"""Exercise callbacks across two clients with an isolated Store and Telegram doubles."""
import asyncio
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from app import card_actions, publishing, reactions
from app.outbound import Outbound
from app.store import dump

from .test_composition import find, offer, press


async def prepared(tmp_path):
    pub, q = await offer(tmp_path)
    pub.pace.at -= 5  # The reviewer opens an already delivered card.
    s = pub.s
    with s.db:
        s.put("reaction_icons", [{"id": "❤"}, {"id": "🔥"}])
        s.put("reaction_cap", 2)
        publishing.schedule(s, dict(publishing.DEFAULT, scheduled=True))
    pub.bot.edit_message_reply_markup = AsyncMock()
    pub.reader.album_thumbs = AsyncMock()
    oid = s.db.execute("SELECT id FROM offers").fetchone()[0]
    q.mark = card_actions.controls(oid, *s.pending_offer(oid, 7), reactions.catalog_ids(s), True)
    return pub, q, oid


def update(q, action, i=1, control=7):
    msg = NS(chat=q.message.chat, message_id=control, photo=None, edit_reply_markup=AsyncMock())
    return NS(update_id=i, callback_query=NS(data=action, answer=AsyncMock(), message=msg, from_user=q.from_user))


async def test_rapid_distinct_choices_stale_approval_and_reopen(tmp_path):
    pub, q, oid = await prepared(tmp_path)
    s = pub.s
    await press(pub, q, "openrx")
    old_yes = find(q, "queueyes")
    first, second = [find(q, reactions.token(x) + "+") for x in ["❤", "🔥"]]
    await pub.dispatch([update(q, first), update(q, second, 2), update(q, first, 3)])
    await asyncio.gather(*list(pub.inflight))
    assert s.get("offset") == 4
    state = s.pending_offer(oid, 7)[2]
    assert state["choice"]["icons"] == ["❤", "🔥"]
    assert state["choice"]["prediction"] == []
    assert state["edit_rev"] == 2
    assert not await pub.repair_pending()
    q.data = old_yes
    await pub.callback(q)
    assert not publishing.due(s)
    q.data = f"palette:{oid}"
    await pub.callback(q)
    assert not q.answer.await_args.args[0]
    assert s.pending_offer(oid, 7)[2]["palette"]
    q.message.edit_media.assert_not_awaited()
    pub.reader.album_thumbs.assert_not_awaited()
    q.mark = q.message.edit_reply_markup.await_args.kwargs["reply_markup"]
    await press(pub, q, "donerx")
    await press(pub, q, "queueyes")
    assert list(publishing.due(s)) == [oid]
    assert pub.refill_requested.is_set()
    assert s.db.execute("SELECT COUNT(*) FROM events WHERE kind='reaction-label'").fetchone()[0] == 1


async def test_stale_button_cannot_change_new_draft(tmp_path):
    pub, q, oid = await prepared(tmp_path)
    await press(pub, q, "openrx")
    add = find(q, reactions.token("❤") + "+")
    pub.reader.album_thumbs.return_value = {}
    await press(pub, q, "edit")
    q.data = add
    await pub.callback(q)
    payload = pub.s.pending_offer(oid, 7)[2]
    assert "draft" in payload and not payload.get("choice", {}).get("icons")
    assert not publishing.due(pub.s)


async def test_failed_answer_and_repair_after_lost_edit(tmp_path):
    pub, q, oid = await prepared(tmp_path)
    q.data = find(q, "openrx")
    q.answer.side_effect = OSError()
    await pub.callback(q)
    q.message.edit_reply_markup.assert_awaited_once()
    q.answer.side_effect = None
    q.mark = q.message.edit_reply_markup.await_args.kwargs["reply_markup"]
    q.data = find(q, reactions.token("❤") + "+")
    q.message.edit_reply_markup.side_effect = OSError()
    with pytest.raises(OSError):
        await pub.callback(q)
    assert await pub.pace.acquire(Outbound.CARD)  # Another click uses the last credit.
    assert not await pub.repair_pending()
    pub.pace.at -= 1  # One credit is enough for a pending interactive edit.
    assert await pub.repair_pending()
    assert not await pub.repair_pending()
    msg = pub.bot.edit_message_reply_markup.await_args.kwargs
    assert msg["message_id"] == 7
    assert msg["chat_id"] == pub.cfg["review"]
    assert pub.s.pending_offer(oid, 7)[2]["choice"]["icons"] == ["❤"]


async def test_second_batch_does_not_wait_for_first_keyboard(tmp_path):
    pub, q, oid = await prepared(tmp_path)
    s = pub.s
    payload = s.pending_offer(oid, 7)[2]
    with s.db:
        s.db.execute("""INSERT INTO offers(id,post,items,state,control,payload)
            SELECT 'other',post,items,'pending',8,? FROM offers WHERE id=?""",
            (dump(dict(payload, series="other")), oid))
    gate = asyncio.Event()
    first = update(q, find(q, "openrx"))

    async def slow(**kw):
        await gate.wait()

    first.callback_query.message.edit_reply_markup.side_effect = slow
    try:
        await asyncio.wait_for(pub.dispatch([first]), 1)
        assert pub.inflight
        second = update(q, "openrx:other", 2, 8)
        await asyncio.wait_for(pub.dispatch([second]), 1)
        await asyncio.sleep(0)
        assert s.pending_offer("other", 8)[2]["palette"]
        second.callback_query.message.edit_reply_markup.assert_awaited_once()
        assert s.get("offset") == 3
    finally:
        gate.set()
        await asyncio.gather(*list(pub.inflight))


@pytest.mark.parametrize("state,word", [("sent","опубликован"), ("rejected","отклонили"), ("cancelled","отменена")])
async def test_reason_only_for_bound_control(tmp_path, state, word):
    pub, q, _oid = await prepared(tmp_path)
    with pub.s.db:
        pub.s.db.execute("UPDATE offers SET state=?", (state,))
    q.data = find(q, "openrx")
    await pub.callback(q)
    assert word in q.answer.await_args.args[0]
    q.message.message_id += 1
    await pub.callback(q)
    assert word not in q.answer.await_args.args[0]
    assert not json.loads(pub.s.db.execute("SELECT payload FROM offers").fetchone()[0]).get("palette")


async def test_lost_album_caption_never_exposes_mismatched_approval(tmp_path):
    pub, q, oid = await prepared(tmp_path)
    pub.reader.album_thumbs.return_value = {}
    await press(pub, q, "edit")
    open_rx = find(q, "openrx")
    q.message.edit_caption.side_effect = OSError()
    with pytest.raises(OSError):
        await press(pub, q, "pick1")
    q.message.edit_caption.side_effect = None
    q.message.edit_caption.reset_mock()
    q.data = open_rx
    await pub.callback(q)
    q.message.edit_reply_markup.assert_not_awaited()
    assert "№ 3, 6, 9" in q.message.edit_caption.await_args.kwargs["caption"]
    q.mark = q.message.edit_caption.await_args.kwargs["reply_markup"]
    assert not pub.s.pending_offer(oid, 7)[2].get("needs_caption")
    q.message.edit_caption.side_effect = OSError()
    with pytest.raises(OSError):
        await press(pub, q, "cancel")
    assert not await pub.repair_pending()
    q.message.edit_caption.side_effect = None
    q.data = open_rx
    await pub.callback(q)
    assert "№ 1, 3, 6, 9" in q.message.edit_caption.await_args.kwargs["caption"]


async def test_repeat_answer_does_not_hold_next_poll(tmp_path):
    pub, q, oid = await prepared(tmp_path)
    await press(pub, q, "queueyes")
    status = update(q, f"status:{oid}")
    gate = asyncio.Event()

    async def slow(*args):
        await gate.wait()

    status.callback_query.answer.side_effect = slow
    try:
        await asyncio.wait_for(pub.dispatch([status]), 1)
        assert pub.inflight
    finally:
        gate.set()
        await asyncio.gather(*list(pub.inflight))


def test_refill_stops_when_full(tmp_path, monkeypatch):
    from .test_series_delivery import setup

    s = setup(tmp_path)
    with s.db:
        s.put("panel:1", ["cpu"])
        publishing.schedule(s, dict(publishing.DEFAULT, stock=1, refill=True))
    seen = []
    archive = publishing.archive

    def track(store):
        for row in archive(store):
            seen.append(row)
            yield row

    monkeypatch.setattr(publishing, "archive", track)
    publishing.refill(s)
    assert len(seen) == 1 and len(publishing.queue(s)) == 1
    assert publishing.batch(s, 1)["count"] == 2


async def test_pending_retry_after_defers_new_edits(tmp_path):
    from aiogram.exceptions import TelegramRetryAfter

    pub, q, oid = await prepared(tmp_path)
    event = update(q, find(q, "openrx"))
    edit = event.callback_query.message.edit_reply_markup
    edit.side_effect = TelegramRetryAfter(method=None, message="Too many requests", retry_after=20)
    await pub.dispatch([event])
    await asyncio.gather(*list(pub.inflight))
    event.update_id = 2
    await pub.dispatch([event])
    await asyncio.gather(*list(pub.inflight))
    assert edit.await_count == 1
    assert not await pub.repair_pending()
    pub.pace = type(pub.pace)()
    assert await pub.repair_pending()
    assert publishing.queue(pub.s)[0]["controls"]["synced"]
    assert pub.s.pending_offer(oid, 7)[2]["palette"]


async def test_real_aiogram_dispatch_reactions_and_replayed_tap(tmp_path):
    """Keep aiogram method objects real. Stub only the HTTP transport."""
    from aiogram import Bot
    from aiogram.methods import AnswerCallbackQuery, EditMessageReplyMarkup
    from aiogram.types import Update

    pub, q, oid = await prepared(tmp_path)
    bot = Bot("123456:test")
    pub.bot = bot
    bot.session.make_request = AsyncMock(return_value=True)

    async def tap(n, data):
        event = Update.model_validate({
            "update_id": n, "callback_query": {
                "id": str(n), "chat_instance": "test", "data": data,
                "from": {"id": 23, "is_bot": False, "first_name": "Test"},
                "message": {"message_id": 7, "date": 123456, "text": "Вложений · 2",
                            "chat": {"id": -1001, "type": "channel"}},
            },
        }, context={"bot": bot})
        bot.session.make_request.reset_mock()
        await pub.dispatch([event])
        await asyncio.gather(*list(pub.inflight))
        methods = [call.args[1] for call in bot.session.make_request.await_args_list]
        assert sum(isinstance(m, AnswerCallbackQuery) for m in methods) == 1
        edits = [m for m in methods if isinstance(m, EditMessageReplyMarkup)]
        assert len(edits) == 1 and edits[0].message_id == 7
        q.mark = edits[0].reply_markup
        assert pub.s.get("offset") == n + 1

    try:
        await tap(10, find(q, "openrx"))
        await tap(11, find(q, reactions.token("❤") + "+"))
        second = find(q, reactions.token("🔥") + "+")
        await tap(12, second)
        await tap(13, second)
        payload = pub.s.pending_offer(oid, 7)[2]
        assert payload["choice"]["icons"] == ["❤", "🔥"]
        assert payload["ui_ack"] == [2, True]
        assert publishing.queue(pub.s)[0]["controls"]["synced"]
        await tap(14, find(q, reactions.token("❤") + "-"))
        await tap(15, find(q, "donerx"))
        assert pub.s.pending_offer(oid, 7)[2]["choice"]["icons"] == ["🔥"]
        assert not publishing.due(pub.s)
    finally:
        await bot.session.close()


async def test_bad_callback_does_not_stop_next_update(tmp_path):
    pub, q, oid = await prepared(tmp_path)
    broken = update(q, find(q, "openrx"))
    broken.callback_query.answer.side_effect = TypeError("bad method object")
    broken.callback_query.data = "status:" + oid
    await pub.dispatch([broken])
    await asyncio.gather(*list(pub.inflight))
    assert pub.s.get("callback_error") == "TypeError"
    await pub.dispatch([update(q, find(q, "openrx"), 2)])
    await asyncio.gather(*list(pub.inflight))
    assert pub.s.get("offset") == 3
    assert pub.s.pending_offer(oid, 7)[2]["palette"]


async def test_failure_before_commit_notifies_owner_without_approval(tmp_path, monkeypatch):
    import sqlite3

    pub, q, _ = await prepared(tmp_path)
    broken = update(q, find(q, "queueyes"))

    def fail(*args):
        raise sqlite3.OperationalError("busy")

    with monkeypatch.context() as scoped:
        scoped.setattr(pub.s, "compose", fail)
        await pub.dispatch([broken])
        await asyncio.gather(*list(pub.inflight))
    response = broken.callback_query.answer.await_args
    assert "Повторите" in response.args[0] and response.kwargs["show_alert"]
    assert not publishing.due(pub.s)
    assert pub.s.get("offset") == 2
    await pub.dispatch([update(q, find(q, "queueyes"), 2)])
    await asyncio.gather(*list(pub.inflight))
    assert len(publishing.due(pub.s)) == 1
