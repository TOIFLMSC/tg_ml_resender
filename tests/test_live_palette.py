"""Live palette, stale keyboards and scheduled delivery on isolated stores."""

import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from telethon import types

from app import card_actions, palette, publishing, reactions
from app.store import Conflict

from .test_queue_cards import ready

FIRST = "custom:8011234567890123456"
SECOND = "custom:8011234567890123457"


def options():
    return [{"id": "🔥"}, {"id": FIRST, "alt": "🔥"}, {"id": SECOND, "alt": "🔥"}]


def test_removed_half_pair_never_replaced(tmp_path, monkeypatch):
    pub, _, oid = ready(tmp_path, monkeypatch)
    s = pub.s
    palette.install(s, options(), 2)

    def current():
        return json.loads(
            s.db.execute("SELECT payload FROM offers WHERE id=?", (oid,)).fetchone()[0]
        )

    for item in ("🔥", FIRST):
        if item not in current()["choice"]["icons"]:
            s.compose(oid, 11, reactions.token(item), str(current()["edit_rev"]))
    assert set(current()["choice"]["icons"]) == {"🔥", FIRST}
    s.compose(oid, 11, "yes", str(current()["edit_rev"]))
    plan = publishing.due(s)
    assert oid in plan
    labels = reactions.samples(s)
    with s.db:
        reactions.enqueue(s, "prev", current(), 42, pub.cfg)
    palette.install(s, options()[::2], 2)
    assert s.get("react:prev")["state"] == "changed"
    assert publishing.due(s) == plan
    assert current()["choice"]["icons"] == []
    assert current()["choice"]["origin"] == "unavailable"
    assert reactions.samples(s) == labels
    assert not publishing.queue_cards(s)[oid]["icons"]
    palette.install(s, options(), 2)
    assert not current()["choice"]["icons"]


def test_manual_only_until_first_label(tmp_path, monkeypatch):
    pub, _, oid = ready(tmp_path, monkeypatch)
    s = pub.s
    palette.install(s, options(), 2)
    with s.db:
        s.put("reaction_inventory", {"state": "done"})
        s.put("reaction_history", [{"icons": ["🔥"], "keys": ["one"]}])
    before = reactions.exchange(s, {})
    assert before["icons"] == ["🔥"]
    payload = s.pending_offer(oid, 11)[2]
    s.compose(oid, 11, reactions.token(SECOND), str(payload["edit_rev"]))
    payload = s.pending_offer(oid, 11)[2]
    s.compose(oid, 11, "yes", str(payload["edit_rev"]))
    after = reactions.exchange(s, {})
    assert after["icons"] == ["🔥", SECOND]
    with pytest.raises(Conflict):
        reactions.exchange(s, {"save": True, "stamp": before["stamp"]})
    assert FIRST in reactions.catalog_ids(s)


def test_same_alt_buttons_are_distinct(tmp_path, monkeypatch):
    pub, _, oid = ready(tmp_path, monkeypatch)
    s = pub.s
    palette.install(s, options(), 2)
    post, original, payload = s.pending_offer(oid, 11)
    payload["palette"] = True
    mark = card_actions.controls(oid, post, original, payload, reactions.catalog_ids(s), True)
    buttons = {
        b.callback_data.split(":")[0]: b for r in mark.inline_keyboard for b in r if b.callback_data
    }
    a, b = [buttons[reactions.token(i) + "+"] for i in (FIRST, SECOND)]
    assert a.text != b.text and "custom:" not in a.text
    assert len(a.callback_data.encode()) <= 64


async def test_reads_new_emojis_without_any_history(tmp_path, monkeypatch):
    pub, _, _ = ready(tmp_path, monkeypatch)
    s = pub.s
    items = [types.ReactionCustomEmoji(int(FIRST[7:])), types.ReactionEmoji("🔥")]
    client = AsyncMock()
    client.return_value = NS(full_chat=NS(available_reactions=types.ChatReactionsSome(items)))
    monkeypatch.setattr(palette, "artwork", AsyncMock(return_value=options()[:2][::-1]))
    result = await palette.read(s, client, -1002)
    assert palette.artwork.await_args.args[2] == [FIRST, "🔥"]
    assert [i["id"] for i in result] == [FIRST, "🔥"]
    client.return_value = NS(full_chat=NS(available_reactions=types.ChatReactionsNone()))
    assert await palette.read(s, client, -1002) == []
