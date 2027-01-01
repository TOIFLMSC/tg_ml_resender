"""Local stores, mock worker responses and a fake Resend bot."""

import hashlib
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from app import dedup, publishing, queue_edit, reaction_feedback, reactions
from app.store import Conflict, Store
from app.telegram import Publisher

from .test_flow import CFG, items
from .test_reaction_feedback import fixture

V2 = {"protocol": 2}
SOURCE = "-1003"


@pytest.fixture
def store(tmp_path):
    s = fixture(tmp_path)
    s.sources(["a", SOURCE], s.get("rev"), {"a", SOURCE})
    with s.db:
        s.put("inbox", {"source": SOURCE})
        s.put("collection", "running")
        s.put("footer_only", False)
    return s


def album(s, post="inbox", count=3, *, transfer=False):
    media = items(count)
    for item in media:
        item.update(
            key=hashlib.sha256(f"{post}:{item['pos']}".encode()).hexdigest(),
            inbox=True, origin=list(range(1, count + 1)), fingerprint="synthetic",
        )
        (s.media / item["key"]).write_bytes(b"ok")
    if transfer:
        s.flow.register(post, SOURCE, s.get("sources")[SOURCE], False, {"stamp": 100}, media)
        parts = s.db.execute("SELECT * FROM parts WHERE post=? ORDER BY slot", (post,)).fetchall()
        for part, item in zip(parts, media, strict=True):
            s.flow.downloaded(part, item["key"])
    else:
        s.add(post, SOURCE, 100, False, media, "private text", [{"type": "bold"}])
    return s.post(post)["items"]


def reply(s, work, icons, *, version="head"):
    reactions.exchange(s, {
        **V2, "save": True, "stamp": work["stamp"], "report": {"version": version},
        "results": [{**work["work"][0], "icons": icons}],
    })


def offers(s):
    return [r for r in publishing.queue(s) if r["origin"] == "inbox"]


def publisher(s):
    bot = NS(
        send_media_group=AsyncMock(return_value=[
            NS(message_id=1, photo=[NS(file_id="first")]),
            NS(message_id=2, photo=[NS(file_id="second")]),
            NS(message_id=3, video=NS(file_id="third")),
        ]),
        send_message=AsyncMock(return_value=NS(message_id=7)),
    )
    p = Publisher(s, {**CFG, "delivery_enabled": True}, bot, NS(verify=AsyncMock(return_value=True)))
    p.pace.acquire = AsyncMock(return_value=True)
    return p


@pytest.mark.parametrize("icons", [[], ["❤"]])
async def test_full_stock_inbox_first_and_owner_vote(store, icons):
    s = store
    with s.db:
        s.put("publication", {"refill": True, "stock": 1})
    publishing.refill(s)
    media = album(s)
    publishing.refill(s)
    assert not offers(s)
    work = reactions.exchange(s, V2)
    assert work["work"][0]["keys"] == [item["key"] for item in media]
    reply(s, work, icons)
    publishing.refill(s)
    publishing.refill(s)
    assert len(offers(s)) == 1
    p = publisher(s)
    p.pace.review_writes.extend([p.pace.clock()] * 13)
    assert p.claim_next() is None
    p.pace.review_writes.clear()
    row = p.claim_next()
    assert row["post"] == "inbox" and row["state"] == "sending" and row["vote"] is None
    payload = json.loads(row["payload"])
    assert payload["footer_only"] and not payload["inbox_fallback"]
    assert payload["choice"]["origin"] == "model" and payload["choice"]["icons"] == icons
    assert json.loads(row["items"]) == media
    await p.send(row)
    sent = p.bot.send_media_group.await_args
    assert sent.args[0] == CFG["review"]
    assert [m.media.path.name for m in sent.kwargs["media"]] == [i["key"] for i in media]
    assert "private text" not in sent.kwargs["media"][0].caption
    assert [r["state"] for r in offers(s)] == ["pending"]
    assert not s.vote(row["id"], 8, True)
    assert not publishing.due(s)
    s.compose(row["id"], 7, "clear", "0")
    s.compose(row["id"], 7, reactions.token("🔥"), "1")
    assert not s.vote(row["id"], 7, True)
    reply(s, work, ["❤"], version="late")
    assert offers(s)[0]["choice"]["icons"] == ["🔥"]
    assert s.compose(row["id"], 7, "yes", "2") is None
    final = s.claim()
    assert final["state"] == "publishing" and final["vote"] == 1
    await p.send(final)
    assert p.bot.send_media_group.await_args.args[0] == CFG["target"]
    assert reaction_feedback.decisions(s)[-1]["icons"] == ["🔥"]
    assert s.claim()["post"] == "p"


@pytest.mark.parametrize("inventory", ["missing", "empty"])
def test_fallback_timer_after_full_media_and_restart(store, monkeypatch, inventory):
    s = store
    media = album(s)
    last = s.media / media[-1]["key"]
    last.unlink()
    with s.db:
        s.put("reaction_inventory", {"state": "done" if inventory == "empty" else "failed"})
        s.put("reaction_history", [])
    clock = [1000]
    monkeypatch.setattr(publishing.time, "time", lambda: clock[0])
    publishing.refill(s)
    assert not s.get("inbox_ready:inbox")
    clock[0] += 1000
    last.write_bytes(b"ok")
    publishing.refill(s)
    clock[0] += 899
    s.db.close()
    s = Store(s.root, s.route)
    publishing.refill(s)
    assert not publishing.queue(s)
    clock[0] += 1
    publishing.refill(s)
    [offer] = offers(s)
    assert offer["state"] == "queued" and offer["inbox_fallback"]
    assert offer["choice"] == {"origin": "fallback", "icons": []}
    assert not reaction_feedback.decisions(s)
    assert not publishing.due(s)
    assert not s.get("inbox_ready:inbox")


def test_pauses_and_separate_stock(store):
    s = store
    media = album(s)
    with s.db:
        reactions.save(s, media, 0, ["❤"])
        s.put("mode", "closed")
    publishing.refill(s)
    assert not offers(s)
    with s.db:
        s.put("mode", "review")
        s.put("publication", {"pause": True})
    publishing.refill(s)
    assert not offers(s)
    with s.db:
        s.put("publication", {"refill": True, "stock": 1})
    publishing.refill(s)
    assert len(publishing.queue(s)) == 2
    with s.db:
        s.put("collection", "paused")
    assert s.claim()["post"] == "p"
    assert s.claim() is None
    with s.db:
        s.put("collection", "running")
    assert s.claim()["post"] == "inbox"


def test_stale_and_edited_choices(store):
    s = store
    media = album(s)
    initial = reactions.exchange(s, V2)
    reply(s, initial, ["❤"])
    with s.db:
        s.put("reaction_model", "New")
    publishing.refill(s)
    assert not offers(s)
    with pytest.raises(Conflict):
        reply(s, initial, ["🔥"])
    work = reactions.exchange(s, V2)
    with s.db:
        reactions.save(s, media, 1, [])
    reply(s, work, ["🔥"])
    publishing.refill(s)
    assert offers(s)[0]["choice"]["origin"] == "manual"
    assert offers(s)[0]["choice"]["icons"] == []


def test_late_duplicate_never_shrinks_offer(store):
    s = store
    media = album(s)
    with s.db:
        reactions.save(s, media, 0, [])
    publishing.refill(s)
    s.photos.link(media[0]["key"], media[1]["key"])
    dedup.reconcile(s)
    row = s.db.execute("SELECT * FROM offers").fetchone()
    assert row["state"] == "duplicate" and json.loads(row["items"]) == media
    publishing.refill(s)
    assert not s.claim()


def test_partial_duplicate_and_rejection_are_terminal(store):
    s = store
    media = album(s)
    s.photos.link(media[0]["key"], media[1]["key"])
    publishing.refill(s)
    assert not offers(s)
    assert not s.get("inbox_ready:inbox")
    media = album(s, "second", 1)
    with s.db:
        reactions.save(s, media, 0, [])
    publishing.refill(s)
    oid = s.claim()["id"]
    with s.db:
        s.db.execute("UPDATE offers SET state='pending',control=1 WHERE id=?", (oid,))
    assert s.vote(oid, 1, False)
    publishing.refill(s)
    assert not s.claim()
    assert s.db.execute("SELECT state FROM offers").fetchone()[0] == "rejected"


def test_transfer_readiness_and_recovery(store):
    s = store
    media = album(s, transfer=True)
    publishing.refill(s)
    assert s.get("inbox_ready:inbox")
    assert next(reactions.tasks(s)) != media
    with s.db:
        s.db.execute("UPDATE parts SET stage='extracted' WHERE post='inbox' AND slot<3")
    s.flow.decision("inbox")
    assert not (s.media / media[0]["key"]).exists()
    assert next(reactions.tasks(s)) != media
    with s.db:
        s.db.execute("UPDATE parts SET stage='completed' WHERE post='inbox' AND slot=3")
    s.flow.decision("inbox")
    assert next(reactions.tasks(s)) == media
    reply(s, reactions.exchange(s, V2), ["❤"])
    publishing.refill(s)
    assert offers(s)[0]["items"] == media


async def test_fallback_sends_to_resend_but_keeps_unprocessed_originals(store, monkeypatch):
    s = store
    media = album(s, transfer=True)
    clock = [1000]
    monkeypatch.setattr(publishing.time, "time", lambda: clock[0])
    publishing.refill(s)
    clock[0] += 900
    publishing.refill(s)
    p = publisher(s)
    await p.send(p.claim_next())
    assert offers(s)[0]["state"] == "pending"
    markup = p.bot.send_message.await_args.kwargs["reply_markup"]
    assert any("Нет прогноза" in b.text for row in markup.inline_keyboard for b in row)
    assert all((s.media / item["key"]).is_file() for item in media)
    assert s.db.execute("SELECT sum(hold) FROM parts").fetchone()[0] == len(media)
    assert not reaction_feedback.decisions(s)
    assert not publishing.due(s)


def test_waiting_inbox_keeps_ordinary_refill_open_but_reserves_overlap(store):
    s = store
    duplicate = s.post("p")["items"][0]
    (s.media / duplicate["key"]).write_bytes(b"ok")
    s.add("inbox", SOURCE, 100, False, [duplicate])
    with s.db:
        s.put("publication", {"refill": True, "stock": 1})
    publishing.refill(s)
    assert s.get("inbox_ready:inbox")
    [normal] = publishing.queue(s)
    assert normal["origin"] == "archive"
    assert duplicate not in normal["items"]
    reply(s, reactions.exchange(s, V2), ["❤"])
    publishing.refill(s)
    assert s.claim()["post"] == "inbox"


def test_approved_album_requires_explicit_edit_after_late_duplicate(store):
    s = store
    media = album(s)
    with s.db:
        s.put("publication", {"scheduled": True})
        reactions.save(s, media, 0, ["❤"])
    publishing.refill(s)
    oid = s.claim()["id"]
    with s.db:
        s.db.execute("UPDATE offers SET state='pending',control=7 WHERE id=?", (oid,))
    assert s.vote(oid, 7, True)
    s.photos.link(media[0]["key"], media[1]["key"])
    dedup.reconcile(s)
    assert not s.claim()
    [offer] = offers(s)
    assert offer["state"] == "pending" and offer["items"] == media
    assert not s.vote(oid, 7, True)
    s.compose(oid, 7, "edit", "0")
    assert s.compose(oid, 7, "publish", "1") is None
    assert offers(s)[0]["items"] == [media[0], media[2]]
    assert offers(s)[0]["choice"]["icons"] == []
    assert s.post("inbox")["review"]["votes"] == [1, 1, 1]


def test_queue_edit_does_not_relabel_inbox_or_reuse_old_selection(store):
    s = store
    media = album(s)
    with s.db:
        s.put("publication", {"scheduled": True})
        reactions.save(s, media, 0, ["❤"])
    publishing.refill(s)
    oid = s.claim()["id"]
    with s.db:
        s.db.execute("UPDATE offers SET state='pending',control=7 WHERE id=?", (oid,))
    assert s.vote(oid, 7, True)
    queue_edit.apply(s, oid, 7, "qedit", "0")
    queue_edit.apply(s, oid, 7, "qpick1", "1")
    with pytest.raises(Conflict):
        queue_edit.apply(s, oid, 7, "qsave", "1")
    queue_edit.apply(s, oid, 7, "qsave", "2")
    assert offers(s)[0]["items"] == media[1:]
    assert offers(s)[0]["choice"]["icons"] == []
    assert s.post("inbox")["review"]["votes"] == [1, 1, 1]
    assert not s.db.execute("SELECT 1 FROM events WHERE kind='telegram'").fetchone()


def test_new_inbox_preempts_old_cursor_once_then_advances_past_missing_vectors(store):
    s = store
    ordinary = reactions.exchange(s, V2)["work"]
    assert len(ordinary) >= 2
    media = album(s)
    first = reactions.exchange(s, {**V2, "after": ordinary[0]["keys"]})["work"]
    assert first[0]["keys"] == [item["key"] for item in media]
    # The PC skipped the album because it had no vectors. It still advances.
    second = reactions.exchange(s, {**V2, "after": first[-1]["keys"]})["work"]
    assert second == ordinary
    third = reactions.exchange(s, {**V2, "after": second[0]["keys"]})["work"]
    assert third == ordinary[1:]
    media = album(s, "new")
    fresh = reactions.exchange(s, {**V2, "after": third[0]["keys"]})["work"]
    assert fresh[0]["keys"] == [item["key"] for item in media]
