"""Resend flood control and recovery, without Telegram traffic."""
import json
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramRetryAfter

from app import publishing
from app.outbound import Outbound
from app.store import dump
from app.telegram import Publisher

from .test_card_actions import prepared
from .test_composition import find
from .test_flow import CFG, fixture, open_offer


@pytest.mark.parametrize("start", [None, 28.019])
async def test_open_during_send_pause_gets_first_credit(tmp_path, start):
    pub, q, oid = await prepared(tmp_path)
    tick = [time.monotonic() if start is None else start]
    pub.pace = Outbound(lambda: tick[0])
    pub.record_error(TelegramRetryAfter(method=None, message="slow", retry_after=35))
    q.data = find(q, "openrx")
    await pub.callback(q)
    notice = q.answer.await_args.args[0]
    assert "Меню" in notice and "36" in notice and "сохран" not in notice
    assert "choice" not in pub.s.pending_offer(oid, 7)[2]
    q.message.edit_reply_markup.assert_not_awaited()
    tick[0] += 35
    assert not await pub.repair_pending()
    tick[0] += 1
    assert pub.pace.delay(Outbound.REFILL) > 0
    assert await pub.repair_pending()
    pub.bot.edit_message_reply_markup.assert_awaited_once()
    assert "Готово" in str(pub.bot.edit_message_reply_markup.await_args)
    assert publishing.queue(pub.s)[0]["controls"]["synced"]
    assert not await pub.repair_pending()


async def test_reopen_stale_keyboard_during_pause(tmp_path):
    pub, q, oid = await prepared(tmp_path)
    q.data = find(q, "openrx")
    await pub.callback(q)
    assert publishing.queue(pub.s)[0]["controls"]["synced"]
    pub.pace.throttle(10)
    await pub.callback(q)
    assert not publishing.queue(pub.s)[0]["controls"]["synced"]
    pub.pace = Outbound()
    assert await pub.repair_pending()
    assert pub.s.pending_offer(oid, 7)[2]["palette"]


async def test_decision_holds_only_new_refills(tmp_path):
    pub, q, _ = await prepared(tmp_path)
    tick = [0.]
    pub.pace = Outbound(lambda: tick[0])
    q.data = find(q, "queueyes")
    await pub.callback(q)
    assert not pub.pace.can_start_refill(4)
    assert pub.pace.delay(Outbound.PUBLICATION) == 0
    tick[0] = 13
    assert pub.pace.can_start_refill(4)
    # Three groups and their keyboards have a higher cost than six requests.
    for _ in range(3):
        assert await pub.pace.acquire(Outbound.REFILL, weight=4)
        tick[0] += 2
        assert await pub.pace.acquire(Outbound.REFILL)
        tick[0] += 2
    assert not pub.pace.can_start_refill(4)
    assert pub.pace.delay(Outbound.CARD) == 0
    tick[0] += 61
    assert pub.pace.can_start_refill(4)


async def interrupted_album(tmp_path):
    s = fixture(tmp_path)
    row = open_offer(s)
    bot = NS(send_media_group=AsyncMock(return_value=[
        NS(message_id=i, photo=[NS(file_id=str(i))], video=NS(file_id=str(i))) for i in range(100, 104)
    ]), send_message=AsyncMock(side_effect=TelegramRetryAfter(
        method=None, message="slow", retry_after=35)))
    reader = NS(verify=AsyncMock(return_value=True))
    pub = Publisher(s, dict(CFG, delivery_enabled=True), bot, reader)
    with pytest.raises(TelegramRetryAfter):
        await pub.send(row)
    with s.db:
        s.db.execute("UPDATE offers SET state='uncertain',error='TelegramRetryAfter'")
    bot.send_message = AsyncMock(return_value=NS(message_id=105))
    pub.pace = Outbound()
    return pub


async def test_confirmed_album_resumes_only_missing_controls(tmp_path):
    pub = await interrupted_album(tmp_path)
    row = pub.claim_controls()
    assert row and not pub.claim_controls()
    await pub.send(row)
    pub.bot.send_media_group.assert_awaited_once()
    pub.bot.send_message.assert_awaited_once()
    sent = pub.bot.send_message.await_args
    assert sent.args[0] == pub.cfg["review"]
    assert sent.kwargs["reply_parameters"].message_id == 100
    assert "Изменить состав" in str(sent.kwargs["reply_markup"])
    result = pub.s.db.execute("SELECT * FROM offers").fetchone()
    assert result["state"] == "pending" and result["control"] == 105
    assert json.loads(result["log"])["sending0"] == [100, 101, 102, 103]
    assert not pub.claim_controls()


@pytest.mark.parametrize("issue", ["partial", "null_receipt", "ambiguous", "wrong_epoch", "wrong_route", "sent", "voted", "paused"])
async def test_no_retry_without_unambiguous_receipt(tmp_path, issue):
    pub = await interrupted_album(tmp_path)
    s = pub.s
    with s.db:
        if issue == "partial":
            s.db.execute("UPDATE offers SET log=?", (dump({"sending0": [100]}),))
        elif issue == "null_receipt":
            s.db.execute("UPDATE offers SET log=?", (dump({"sending0": None}),))
        elif issue == "ambiguous":
            s.db.execute("UPDATE offers SET error='TimeoutError'")
        elif issue == "wrong_epoch":
            s.put("epoch", 9)
        elif issue == "wrong_route":
            pub.route = [99, 98, 97]
        elif issue == "sent":
            s.db.execute("UPDATE offers SET log=json_set(log,'$.sendingtext',json('[105]'))")
        elif issue == "voted":
            s.db.execute("UPDATE offers SET vote=1")
        else:
            s.put("publication", dict(publishing.DEFAULT, pause=True))
    assert not pub.claim_controls()
    pub.bot.send_message.assert_not_awaited()


async def test_recovery_never_requeues_delivered_media_on_new_match(tmp_path):
    pub = await interrupted_album(tmp_path)
    row = pub.claim_controls()
    first, second = json.loads(row["items"])[:2]
    pub.s.photos.links[second["key"]] = {first["key"]}
    await pub.send(row)
    assert not pub.s.claim()
    pub.bot.send_media_group.assert_awaited_once()
    assert pub.s.db.execute("SELECT items FROM offers").fetchone()[0] == row["items"]


async def test_publication_keeps_its_slot_during_review(tmp_path, monkeypatch):
    pub, q, oid = await prepared(tmp_path)
    q.data = find(q, "queueyes")
    await pub.callback(q)
    due = publishing.due(pub.s)[oid]
    monkeypatch.setattr(time, "time", lambda: due)
    assert not pub.pace.can_start_refill(2)
    assert pub.claim_next()["state"] == "publishing"


async def test_maintenance_does_not_starve_scheduled_sender(tmp_path):
    pub, q, _ = await prepared(tmp_path)
    pub.pace.throttle(10)
    q.data = find(q, "openrx")
    await pub.callback(q)
    pub.pace = Outbound()
    pub.pace.credit = 1
    pub.pace.waiting[Outbound.PUBLICATION] = 1
    assert not await pub.repair_pending()
    pub.pace.waiting[Outbound.PUBLICATION] = 0
    assert await pub.repair_pending()


async def test_recovery_source_change_leaves_other_votes_alone(tmp_path):
    pub = await interrupted_album(tmp_path)
    s = pub.s
    row = pub.claim_controls()
    with s.db:
        s.db.execute("""INSERT INTO offers(id,post,items,state,control,vote,payload)
            SELECT 'other',post,items,'approved',12,1,json_set(payload,'$.series','B')
            FROM offers WHERE id=?""", (row["id"],))
    pub.reader.verify.return_value = False
    with pytest.raises(ValueError):
        await pub.send(row)
    assert s.get("mode") == "review"
    assert s.db.execute("SELECT state FROM offers WHERE id='other'").fetchone()[0] == "approved"
    pub.bot.send_message.assert_not_awaited()
