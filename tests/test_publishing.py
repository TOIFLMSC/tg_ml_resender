import json
from datetime import datetime

import pytest

from app import publishing as pub
from app.store import MOSCOW, Conflict

from .test_series_delivery import setup


def stamp(h, m=0):
    return int(datetime(2026, 12, 28, h, m, tzinfo=MOSCOW).timestamp())


def test_schedule():
    slots = pub.slots(pub.DEFAULT, stamp(9))
    assert len(slots) == 10 and slots[0] == stamp(10) and slots[-1] == stamp(23)
    assert slots[1] - slots[0] == 5200
    assert len(pub.slots(dict(pub.DEFAULT, daily=1), stamp(11))) == 1
    with pytest.raises(Conflict):
        pub.validate(dict(pub.DEFAULT, daily=15))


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
    monkeypatch.setattr(pub.time, "time", lambda: stamp(10))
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
