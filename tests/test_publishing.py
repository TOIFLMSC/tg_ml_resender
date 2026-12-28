import json
from datetime import datetime

import pytest

from app import publishing as pub
from app.store import MOSCOW, Conflict

from .test_series_delivery import setup


def stamp(h, m=0):
    return int(datetime(2026, 12, 28, h, m, tzinfo=MOSCOW).timestamp())


def test_schedule():
    start = stamp(0)
    assert pub.slots(dict(pub.DEFAULT, daily=15), stamp(9)) == [start + i * 96 * 60 for i in range(15)]
    for n in range(1, 101):
        c = dict(pub.DEFAULT, daily=n)
        pub.validate(c)
        times = pub.slots(c, stamp(23, 59))
        assert len(set(times)) == len(times) == n and times[0] == start
        gaps = [b-a for a, b in zip(times, times[1:] + [start + 86400])]
        assert min(gaps) > 0 and max(gaps) - min(gaps) <= 1
    for n in (0, 101, True):
        with pytest.raises(Conflict):
            pub.validate(dict(pub.DEFAULT, daily=n))


def test_legacy_window_ignored(tmp_path):
    s = setup(tmp_path)
    assert pub.config(s)["daily"] == 10  # Existing databases with no stored overrides.
    legacy = dict(pub.DEFAULT, scheduled=True, daily=20, start=600, end=1380, interval=60)
    with s.db:
        s.put("publication", legacy)
    assert pub.config(s) == dict(pub.DEFAULT, scheduled=True, daily=20)
    with s.db:
        pub.schedule(s, dict(legacy, daily=15))
    assert s.get("publication") == dict(pub.DEFAULT, scheduled=True, daily=15)


def scheduled_queue(tmp_path, monkeypatch, now):
    s = setup(tmp_path)
    monkeypatch.setattr(pub.time, "time", lambda: now)
    with s.db:
        pub.schedule(s, dict(pub.DEFAULT, scheduled=True, daily=15))
        s.put("panel:1", ["cpu"])
    batch = pub.batch(s, 3)
    assert pub.release(s, 3, batch["tag"]) == 3
    with s.db:
        s.db.execute("UPDATE offers SET state='approved',vote=1")
    return s


def test_overnight_slots_and_no_drift(tmp_path, monkeypatch):
    s = scheduled_queue(tmp_path, monkeypatch, stamp(22, 20))
    tomorrow = stamp(0) + 86400
    plan = pub.due(s)
    assert list(plan.values()) == [stamp(22, 24), tomorrow, tomorrow + 5760]
    with s.db:
        s.db.execute("UPDATE offers SET state='sent',updated=? WHERE id=?",
                     (stamp(22, 24) + 7, next(iter(plan))))
    assert list(pub.due(s, stamp(22, 25)).values()) == [tomorrow, tomorrow + 5760]
    assert list(pub.due(s, tomorrow + 61).values()) == [tomorrow + 5760, tomorrow + 11520]


def test_immediate_counts_and_skips_close_slot(tmp_path, monkeypatch):
    s = scheduled_queue(tmp_path, monkeypatch, stamp(19, 10))
    first = next(iter(pub.due(s)))
    with s.db:
        s.db.execute("UPDATE offers SET payload=json_set(payload,'$.immediate',1) WHERE id=?", (first,))
    assert list(pub.due(s).values()) == [stamp(19, 10), stamp(20, 48), stamp(22, 24)]
    with s.db:
        s.db.execute("UPDATE offers SET state='sent' WHERE id=?", (first,))
    assert pub.usage(s, stamp(19, 11))[0] == 1
    assert list(pub.due(s, stamp(19, 11)).values()) == [stamp(20, 48), stamp(22, 24)]


def test_fractional_day_after_manual_release(tmp_path, monkeypatch):
    s = scheduled_queue(tmp_path, monkeypatch, stamp(0) + 1)
    with s.db:
        pub.schedule(s, dict(pub.config(s), daily=7))
        first = next(iter(pub.due(s)))
        s.db.execute("UPDATE offers SET state='sent',payload=json_set(payload,'$.immediate',1) "
                     "WHERE id=?", (first,))
    assert min(pub.due(s).values()) == stamp(0) + round(2 * 86400 / 7)


def test_archive_no_version_or_training_side_effect(tmp_path):
    s = setup(tmp_path)
    with s.db:
        s.put("model", None)
        s.put("panel:1", ["cpu"])
        s.put("parallel", True)
    b = pub.batch(s, 1)
    assert b["count"] == 3 and len(b["rows"]) == 1
    assert pub.release(s, 1, b["tag"]) == 1
    with pytest.raises(Conflict):
        pub.release(s, 1, b["tag"])
    assert pub.batch(s, 10)["count"] == 2
    row = s.claim()
    with s.db:
        s.db.execute("UPDATE offers SET state='pending',control=11")
    assert s.vote(row["id"], 11, False)
    assert not s.db.execute("SELECT 1 FROM events WHERE kind='telegram'").fetchall()
    assert json.loads(s.db.execute("SELECT review FROM posts").fetchone()[0])["votes"][0] == 1


def test_timed_claim(tmp_path, monkeypatch):
    s = setup(tmp_path)
    monkeypatch.setattr(pub.time, "time", lambda: stamp(9))
    with s.db:
        s.put("publication", dict(pub.DEFAULT, scheduled=True))
    b = pub.batch(s, 1)
    pub.release(s, 1, b["tag"])
    row = s.claim()
    with s.db:
        s.db.execute("UPDATE offers SET state='pending',control=11")
    assert s.vote(row["id"], 11, True)
    assert not s.claim()
    monkeypatch.setattr(pub.time, "time", lambda: stamp(9, 36))
    assert s.claim()["state"] == "publishing"
    assert not s.claim()


def test_refill_keeps_other_shoots(tmp_path):
    s = setup(tmp_path, auto=True)
    with s.db:
        pub.schedule(s, dict(pub.DEFAULT, refill=True, stock=1))
    for i in range(3):
        pub.refill(s)
        pub.refill(s)
        assert len(pub.queue(s)) == 1
        with s.db:
            s.db.execute("UPDATE offers SET state='rejected' WHERE state='queued'")
    pub.refill(s)
    assert not pub.queue(s)
    assert s.db.execute("SELECT count(*) FROM offers").fetchone()[0] == 3


def test_archive_pick_and_schedule_pause(tmp_path):
    from app import reactions
    from app.album import keyboard, publication_buttons

    s = setup(tmp_path)
    with s.db:
        s.put("reaction_icons", [{"id": "❤"}, {"id": "🔥"}])
        pub.schedule(s, dict(pub.DEFAULT, scheduled=True))
    b = pub.batch(s, 1)
    ref = b["rows"][0]["ref"]
    pub.edit_choice(s, {"ref": ref, "rev": 0, "icons": ["❤"]})
    with pytest.raises(Conflict):
        pub.edit_choice(s, {"ref": ref, "rev": 0, "icons": ["🔥"]})
    with pytest.raises(Conflict):
        pub.release(s, 1, b["tag"])
    b = pub.batch(s, 1)
    pub.release(s, 1, b["tag"])
    r = s.claim()
    oid = r["id"]
    mark = publication_buttons(keyboard(oid), oid, json.loads(r["payload"]), ["❤"], True)
    assert mark.inline_keyboard[0][0].callback_data.startswith("queueyes:")
    with s.db:
        s.db.execute("UPDATE offers SET state='pending',control=22")
        s.put("reaction_icons", [{"id": "🔥"}, {"id": "❤"}])
    s.compose(oid, 22, reactions.token("❤"), "0")
    assert pub.queue(s)[0]["choice"]["icons"] == []
    s.compose(oid, 22, "yes", "1")
    with s.db:
        pub.schedule(s, pub.DEFAULT)
    assert s.claim() is None
    with s.db:
        pub.cancel(s, oid)
        pub.restore(s, oid)
    assert pub.batch(s, 1)["rows"][0]["ref"] == ref


def test_reaction_contract_and_boundaries(tmp_path, monkeypatch):
    import asyncio
    from types import SimpleNamespace as NS
    from unittest.mock import AsyncMock

    from telethon import functions, types

    from app import reactions

    s = setup(tmp_path)
    m = NS(
        reactions=NS(
            results=[
                NS(chosen_order=None, reaction=types.ReactionEmoji("🔥")),
                NS(chosen_order=0, reaction=types.ReactionEmoji("❤")),
            ]
        )
    )
    assert reactions.own(m) == ["❤"]
    with s.db:
        s.put("reaction_icons", [{"id": "❤"}, {"id": "🔥"}])
        pub.schedule(s, dict(pub.DEFAULT, reactions=True))
    client = AsyncMock()
    client.get_me.return_value = NS(premium=False, id=23)
    reader = NS(client=client, cfg={"owner": 23})
    cfg = {"owner": 23, "target": -1002}
    monkeypatch.setattr(reactions.time, "time", lambda: 1000)
    with s.db:
        reactions.enqueue(s, "example", {"route": s.route, "choice": {"icons": ["❤"]}}, 20, cfg)
    j = s.get("react:example")

    def run():
        asyncio.run(reactions.apply(s, reader, cfg, "react:example", j))

    monkeypatch.setattr(reactions.time, "time", lambda: 1179)
    run()
    client.assert_not_called()
    monkeypatch.setattr(reactions.time, "time", lambda: 1180)
    client.return_value = NS(
        views=[NS(views=4)], full_chat=NS(available_reactions=types.ChatReactionsAll())
    )
    run()
    assert not client.call_args.args[0].increment
    client.get_messages.assert_not_called()
    client.return_value.views[0].views = 5
    client.get_messages.return_value = m
    run()
    assert j["state"] == "done"
    m.reactions.results[1].reaction = types.ReactionEmoji("🔥")
    j["state"] = "waiting"
    run()
    assert j["state"] == "manual"
    m.reactions.results = []
    j["state"] = "checking"
    run()
    assert j["state"] == "uncertain"
    j["state"] = "waiting"
    client.return_value.full_chat.available_reactions = types.ChatReactionsNone()
    run()
    assert j["state"] == "changed"
    j["state"] = "waiting"
    client.return_value.full_chat.available_reactions = types.ChatReactionsAll()
    run()
    assert isinstance(client.call_args.args[0], functions.messages.SendReactionRequest)
    assert j["state"] == "done"


@pytest.mark.asyncio
async def test_reaction_import_resume_after_flood(tmp_path, monkeypatch):
    from types import SimpleNamespace as NS
    from unittest.mock import AsyncMock

    from telethon.errors import FloodWaitError

    from app import reactions, telegram
    from app.store import Store

    s = Store(tmp_path)
    with s.db:
        s.put("training", {"-1002": 1})
        s.put("telegram_owner", 23)
        s.put("catalog", {"channels": [{"id": "-1002", "user": "edginghub"}]})
        s.put("collection", "running")
        reactions.start(s, {})
    for i in range(1, 32):
        s.add(
            str(i),
            "-1002",
            1784149200 + i,
            True,
            [{"key": str(i), "origin": [i], "pos": 1, "fingerprint": "ok"}],
        )
    client = AsyncMock()
    client.get_me.return_value = NS(id=23, premium=False)
    reader = NS(client=client, cfg={"owner": 23})
    monkeypatch.setattr(reactions.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(telegram, "fingerprint", lambda part: "ok")
    monkeypatch.setattr(reactions, "catalogue", AsyncMock(return_value=[]))
    monkeypatch.setattr(reactions, "own", lambda m: ["❤"] if m.id % 2 else [])
    posts = [NS(id=i, noforwards=False, photo=None) for i in range(1, 32)]
    client.get_messages.side_effect = [posts[:30], FloodWaitError(None, 3), posts[30:]]
    with pytest.raises(FloodWaitError):
        await reactions.inventory(s, reader, {})
    assert s.get("reaction_inventory")["checked"] == 30
    assert not reactions.exchange(s, {})
    await reactions.inventory(s, reader, {})
    assert client.get_messages.call_args.kwargs["ids"] == [31]
    assert s.get("reaction_inventory")["matched"] == 16
    assert not s.get("reaction_partial")
    assert len(reactions.samples(s)) == 16
