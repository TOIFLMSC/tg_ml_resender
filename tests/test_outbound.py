"""The cost of approval should not scale with queue length."""
import asyncio
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

from aiogram.exceptions import TelegramRetryAfter

from app import publishing, reactions
from app.outbound import Outbound
from app.store import Store, dump
from app.telegram import Publisher

from .test_card_actions import prepared, update
from .test_composition import find, press
from .test_flow import CFG


async def test_front_insertion_only_edits_one_card(tmp_path):
    s = Store(tmp_path, [23, -1001, -1002])
    s.sources(["a"], 0, {"a"})
    with s.db:
        s.put("mode", "review")
        s.put("publication", dict(publishing.DEFAULT, scheduled=True, daily=18))
    for k in range(20):
        key = str(k)
        items = [{"key": key, "kind": "photo", "pos": 1, "bytes": 1}]
        s.add(key, "a", 1000+k, False, items)
        with s.db:
            s.db.execute("""INSERT INTO offers(id,post,items,state,control,vote,updated,payload)
                VALUES(?,?,?,?,?,?,?,?)""", (
                key, key, dump(items), "approved" if k else "pending", k+1, 1 if k else None,
                int(time.time()) - 900, dump({"epoch": s.get("epoch", 0), "route": s.route, "origin": "archive"}),
            ))
    with s.db:
        s.put("queue_cards", publishing.queue_cards(s))
    bot = NS(edit_message_reply_markup=AsyncMock())
    msg = NS(chat=NS(id=-1001), message_id=1, edit_reply_markup=AsyncMock())
    q = NS(data="queueyes:0", from_user=NS(id=23), message=msg, answer=AsyncMock())
    p = Publisher(s, dict(CFG, delivery_enabled=True), bot)
    await p.callback(q)
    assert len(publishing.due(s)) == 20
    q.answer.assert_awaited_once()
    msg.edit_reply_markup.assert_awaited_once()
    assert all(r["card_synced"] for r in publishing.queue(s))
    assert not await p.sync_queue_card()
    bot.edit_message_reply_markup.assert_not_awaited()
    q.data = "status:1"
    msg.message_id = 2
    await p.callback(q)
    assert "Позиция 2 из 20" in q.answer.await_args.args[0]
    with s.db:
        publishing.cancel(s, "0")
    await p.callback(q)
    assert "Позиция 1 из 19" in q.answer.await_args.args[0]
    msg.edit_reply_markup.assert_awaited_once()


async def test_reaction_burst_across_polls(tmp_path):
    pub, q, oid = await prepared(tmp_path)
    await press(pub, q, "openrx")
    first, second = [find(q, reactions.token(icon) + "+") for icon in ["❤", "🔥"]]
    taps = [update(q, first), update(q, second, 2), update(q, first, 3)]
    for tap in taps:
        await pub.dispatch([tap])
    assert pub.s.pending_offer(oid, 7)[2]["choice"]["icons"] == ["❤", "🔥"]
    assert not await pub.repair_pending()
    await asyncio.gather(*list(pub.inflight))
    assert all(e.callback_query.answer.await_count == 1 for e in taps)
    edits = [e.callback_query.message.edit_reply_markup for e in taps]
    assert sum(edit.await_count for edit in edits) == 1
    mark = edits[-1].await_args.kwargs["reply_markup"]
    assert "❤ 🔥" in str(mark)
    assert publishing.queue(pub.s)[0]["controls"]["synced"]


async def test_approval_supersedes_deferred_render(tmp_path):
    pub, q, oid = await prepared(tmp_path)
    await press(pub, q, "openrx")
    tap = update(q, find(q, reactions.token("🔥") + "+"))
    await pub.dispatch([tap])
    approve = update(q, f"queueyes:{oid}:1", 2)
    await pub.dispatch([approve])
    await asyncio.gather(*list(pub.inflight))
    tap.callback_query.message.edit_reply_markup.assert_not_awaited()
    assert list(publishing.due(pub.s)) == [oid]
    assert publishing.queue(pub.s)[0]["card_synced"]


async def test_429_saves_choices_and_respects_longest_pause(tmp_path):
    pub, q, oid = await prepared(tmp_path)
    await press(pub, q, "openrx")
    pub.record_error(TelegramRetryAfter(method=None, message="slow", retry_after=40))
    deadline = pub.pace.retry_until
    pub.record_error(TelegramRetryAfter(method=None, message="slow", retry_after=2))
    assert pub.pace.retry_until >= deadline
    assert Publisher(pub.s, pub.cfg, pub.bot).cooldown() > 38
    tap = update(q, find(q, reactions.token("❤") + "+"))
    await pub.dispatch([tap])
    await asyncio.gather(*list(pub.inflight))
    assert "сохранён" in tap.callback_query.answer.await_args.args[0]
    tap.callback_query.message.edit_reply_markup.assert_not_awaited()
    assert not await pub.repair_pending()
    assert pub.s.pending_offer(oid, 7)[2]["choice"]["icons"] == ["❤"]
    await press(pub, q, "queueyes")
    assert not publishing.due(pub.s)  # Old approval must not approve an unseen edit.
    pub.pace = Outbound()
    assert await pub.repair_pending()
    assert publishing.queue(pub.s)[0]["controls"]["synced"]


async def test_priority_and_recovery():
    tick = [0.]
    pace = Outbound(lambda: tick[0])
    assert await pace.acquire(Outbound.REPAIR)
    assert not await pace.acquire(Outbound.REPAIR)
    assert await pace.acquire(Outbound.CARD)
    assert pace.delay(Outbound.PUBLICATION) < pace.delay(Outbound.REFILL)
    assert await pace.acquire(Outbound.CARD)
    assert pace.delay(Outbound.CARD) == 1
    pace.throttle(9)
    assert not await pace.acquire(Outbound.CARD)
    assert pace.delay(Outbound.PUBLICATION) >= 10
    tick[0] = 10
    gap = pace.interval
    assert await pace.acquire(Outbound.CARD)
    assert 1 < pace.interval < gap


async def test_obsolete_waiter_preserves_last_credit(tmp_path):
    pub, _q, oid = await prepared(tmp_path)
    tick = [0.]
    pub.pace = Outbound(lambda: tick[0])
    pub.pace.credit = 0
    pub.pace.interval = 4
    render = AsyncMock()
    pub.defer_render(oid, 7, pub.s.pending_offer(oid, 7)[2], render)
    await asyncio.sleep(.35)
    assert pub.pace.waiting[Outbound.CARD]
    pub.redraws.pop(oid)
    tick[0] = 4
    await asyncio.gather(*list(pub.inflight))
    render.assert_not_awaited()
    assert pub.pace.delay(Outbound.CARD) == 0


async def test_stale_cleanup_does_not_block_immediate_approval(tmp_path):
    pub, q, oid = await prepared(tmp_path)
    s = pub.s
    with s.db:
        s.db.execute("""INSERT INTO offers(id,post,items,state,control,payload)
            SELECT 'stale',post,items,'cancelled',8,json_set(payload,'$.epoch',-1,'$.series','old','$.clear_buttons',1)
            FROM offers WHERE id=?""", (oid,))
    pub.record_error(TelegramRetryAfter(method=None, message="slow", retry_after=10))
    q.data = f"now:{oid}"
    await pub.callback(q)
    assert s.db.execute("SELECT state FROM offers WHERE id=?", (oid,)).fetchone()[0] == "approved"
    q.message.edit_reply_markup.assert_not_awaited()
    await pub.callback(q)
    assert "очереди" in q.answer.await_args.args[0]
    with s.db:
        s.db.execute("UPDATE offers SET state='sent' WHERE id=?", (oid,))
    pub.pace = Outbound()
    assert await pub.repair_cleared()
    pub.bot.edit_message_reply_markup.assert_awaited_once_with(
        chat_id=pub.cfg["review"], message_id=7, reply_markup=None)
    assert not await pub.repair_cleared()


async def test_429_during_album_preparation(tmp_path, monkeypatch):
    pub, q, oid = await prepared(tmp_path)
    async def prepare(*args):
        pub.record_error(TelegramRetryAfter(method=None, message="slow", retry_after=10))
        return b"sheet"
    monkeypatch.setattr("app.album.asyncio", NS(to_thread=prepare))
    q.data = find(q, "edit")
    await pub.callback(q)
    q.message.edit_media.assert_not_awaited()
    assert pub.s.pending_offer(oid, 7)[2]["needs_caption"]


async def test_final_send_cannot_resurrect_acknowledged_cleanup(tmp_path):
    pub, _q, oid = await prepared(tmp_path)
    pub.s.compose(oid, 7, "now", "0")
    row = pub.s.claim()
    assert row["state"] == "publishing"
    assert await pub.clear_buttons(oid)
    await pub.send(row)
    assert pub.s.db.execute("SELECT state FROM offers WHERE id=?", (oid,)).fetchone()[0] == "sent"
    pub.pace = Outbound()
    assert not await pub.repair_cleared()
    pub.bot.edit_message_reply_markup.assert_awaited_once()
