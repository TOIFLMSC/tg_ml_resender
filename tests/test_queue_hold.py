"""Exercise the approval boundary independently of Telegram rendering."""

import json

import pytest

from app import dedup, palette, publishing, queue_edit
from app.store import Conflict, Store, dump

from .test_adaptive_schedule import add, store
from .test_publishing import stamp


def approved(path, monkeypatch):
    now = stamp(8)
    monkeypatch.setattr(publishing.time, "time", lambda: now)
    s = store(path)
    add(s, "first", 10)
    add(s, "second", 11)
    with s.db:
        publishing.schedule(s, dict(publishing.DEFAULT, scheduled=True, reactions=True))
        s.put("calendar_start", now - 86400)
        s.put("reaction_icons", [{"id": "A"}, {"id": "B"}])
        s.put("reaction_cap", 2)
    publishing.release(s, 2, publishing.batch(s, 2)["tag"])
    with s.db:
        s.db.execute(
            """UPDATE offers SET state='approved',vote=1,updated=?,
            control=CASE post WHEN 'first' THEN 11 ELSE 12 END""",
            (now - 86400,),
        )
    ids = dict(s.db.execute("SELECT post,id FROM offers"))
    return s, ids["first"], ids["second"]


def hold(s, oid):
    edit = {
        "draft": ["first"],
        "choice": {"icons": ["B"], "origin": "manual"},
        "choices": {"other": {"icons": ["A", "B"]}, "valid": {"icons": ["A"]}},
        "palette": True,
        "rx_page": 2,
        "composition": False,
        "edit_rev": 1,
    }
    with s.db:
        s.db.execute(
            """UPDATE offers SET payload=json_set(payload,'$.queue_edit',json(?),'$.edit_rev',1,
               '$.choice',json(?)) WHERE id=?""",
            (dump(edit), dump({"icons": ["A"], "origin": "manual"}), oid),
        )


def test_held_approval_persists_and_does_not_block_others(tmp_path, monkeypatch):
    s, first, second = approved(tmp_path, monkeypatch)
    assert list(publishing.due(s)) == [first, second]
    hold(s, first)
    s.db.close()
    s = Store(tmp_path, [23, -1001, -1002])
    assert list(publishing.due(s)) == [second]
    assert publishing.queue_cards(s)[first]["editing"]
    assert not publishing.queue_cards(s)[second]["album"]
    with s.db:
        publishing.schedule(s, dict(publishing.config(s), scheduled=False))
        s.db.execute(
            "UPDATE offers SET payload=json_remove(payload,'$.hold_schedule') WHERE id=?", (second,)
        )
    assert s.claim()["id"] == second
    assert not s.claim()
    assert s.db.execute("SELECT state FROM offers WHERE id=?", (first,)).fetchone()[0] == "approved"


def test_hold_wins_if_claim_uses_an_outdated_plan(tmp_path, monkeypatch):
    s, first, _ = approved(tmp_path, monkeypatch)
    hold(s, first)
    monkeypatch.setattr(publishing, "due", lambda *_: {first: 0})
    assert s.claim() is None
    with pytest.raises(Conflict, match="Resend"), s.db:
        publishing.cancel(s, first, 11)
    with pytest.raises(Conflict, match="Resend"), s.db:
        publishing.cancel(s, first)


def test_palette_change_invalidates_draft_and_preserves_original(tmp_path, monkeypatch):
    s, first, _ = approved(tmp_path, monkeypatch)
    hold(s, first)
    before = publishing.queue_cards(s)[first]
    palette.install(s, [{"id": "A"}], 1)
    after = publishing.queue_cards(s)[first]
    assert after["rev"] > before["rev"]
    payload = json.loads(
        s.db.execute("SELECT payload FROM offers WHERE id=?", (first,)).fetchone()[0]
    )
    assert payload["choice"]["icons"] == ["A"]
    edit = payload["queue_edit"]
    assert edit["choice"]["icons"] == []
    assert edit["choices"]["other"]["icons"] == []
    assert edit["choices"]["valid"]["icons"] == ["A"]
    assert edit["edit_rev"] == after["rev"] and "rx_page" not in edit
    assert not s.db.execute("SELECT 1 FROM events WHERE kind LIKE 'reaction-%'").fetchone()


def test_late_duplicate_does_not_turn_a_draft_into_a_second_approval(tmp_path, monkeypatch):
    s, first, second = approved(tmp_path, monkeypatch)
    hold(s, first)
    with s.db:
        s.db.execute("UPDATE offers SET state='sent' WHERE id=?", (second,))
    s.photos.link("first", "second")
    assert first in dedup.conflicts(s)
    dedup.reconcile(s)
    assert publishing.queue_cards(s)[first]["editing"]
    assert not s.claim()


def test_save_checks_exact_history_even_without_photo_index(tmp_path, monkeypatch):
    s, first, _ = approved(tmp_path, monkeypatch)
    queue_edit.apply(s, first, 11, "qreact", "0")
    assert not s.photos.links
    s.add("prior", "a", 9, True, s.post("first")["items"])
    with pytest.raises(Conflict, match="повтор"):
        queue_edit.apply(s, first, 11, "qsave", "1")
    assert publishing.queue_cards(s)[first]["editing"]


async def test_scheduled_delivery_consumes_only_saved_edit_once(tmp_path, monkeypatch):
    from app import reactions

    from .test_card_actions import prepared
    from .test_composition import press

    pub, q, oid = await prepared(tmp_path)
    s = pub.s
    with s.db:
        publishing.schedule(s, dict(publishing.config(s), reactions=True))
    for action in (
        "openrx",
        reactions.token("❤") + "+",
        "queueyes",
        "qedit",
        "qpick1",
        "qopenrx",
        "qclear",
        "q" + reactions.token("🔥") + "+",
        "qsave",
    ):
        pub.pace.at -= 5
        await press(pub, q, action)
    slot = publishing.due(s)[oid]
    monkeypatch.setattr(publishing.time, "time", lambda: slot)
    pub.bot.send_media_group.reset_mock()
    pub.bot.send_media_group.return_value = pub.bot.send_media_group.return_value[:3]
    pub.pace.at -= 5
    row = s.claim()
    assert row["state"] == "publishing" and row["id"] == oid
    assert not s.claim()
    await pub.send(row)
    pub.bot.send_media_group.assert_awaited_once()
    call = pub.bot.send_media_group.await_args
    assert call.args[0] == pub.cfg["target"]
    assert [i.media for i in call.kwargs["media"]] == ["1", "2", "3"]
    assert s.get("react:" + oid)["icons"] == ["🔥"]
    assert not s.claim()
