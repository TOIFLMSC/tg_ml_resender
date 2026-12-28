"""Exercise callbacks across two clients with an isolated Store and Telegram doubles."""
import asyncio
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from app import card_actions, publishing, reactions
from app.store import dump

from .test_composition import find, offer, press


async def prepared(tmp_path):
    pub, q = await offer(tmp_path)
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
    pub.card_retry_until = 0
    assert await pub.repair_pending()
    assert publishing.queue(pub.s)[0]["controls"]["synced"]
    assert pub.s.pending_offer(oid, 7)[2]["palette"]
