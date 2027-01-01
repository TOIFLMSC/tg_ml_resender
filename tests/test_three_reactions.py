"""One ordered selection across Resend, the scheduled queue and Telegram."""

from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from telethon import functions, types

from app import palette, publishing, reaction_feedback, reactions
from app.store import Conflict

from .test_card_actions import prepared
from .test_live_palette import FIRST, SECOND, options
from .test_polling import scheduled
from .test_queue_buttons import offer, tap
from .test_reaction_feedback import ICONS, fixture, predict

TRIPLE = ["🔥", SECOND, FIRST]


def config(limit):
    return NS(value=[NS(key="reactions_user_max_premium", value=NS(value=limit))])


def test_third_reaction_requires_manual_selection(tmp_path):
    s = fixture(tmp_path)
    palette.install(s, [{"id": icon} for icon in ICONS], 3)
    assert predict(s, ICONS)["choice"]["origin"] == "empty"
    row = predict(s, ICONS[:2])
    assert row["choice"]["icons"] == ICONS[:2]
    with s.db:
        reactions.save(s, row["items"], row["choice"]["rev"], ICONS)
    assert publishing.choices(s, row["items"])["icons"] == ICONS


async def test_account_limit():
    client = AsyncMock()
    assert await reactions.max_choices(client, NS(premium=False)) == 1
    client.assert_not_awaited()
    for limit, expected in [(1, 1), (2, 2), (3, 3), (5, 3)]:
        client.return_value = NS(config=config(limit))
        assert await reactions.max_choices(client, NS(premium=True)) == expected
    client.return_value = NS(config=NS(value=[]))
    assert await reactions.max_choices(client, NS(premium=True)) == 1


async def test_three_buttons_edit_and_downgrade(tmp_path):
    pub, q, oid = await prepared(tmp_path)
    s = pub.s
    icons = options() + [{"id": "❤"}]
    palette.install(s, icons, 3)
    assert palette.snapshot(s)["maximum"] == 3
    with pytest.raises(Conflict):
        palette.install(s, icons, 4)
    for invalid in [TRIPLE + ["❤"], ["🔥", FIRST, FIRST], ["🔥", FIRST, "missing"]]:
        with pytest.raises(Conflict):
            reactions.allowed(s, invalid)
    await tap(pub, q, "openrx")
    for icon in TRIPLE:
        await tap(pub, q, reactions.token(icon) + "+")
    await tap(pub, q, "queueyes")
    assert reaction_feedback.decisions(s)[0]["icons"] == TRIPLE
    assert len(publishing.queue_cards(s)[oid]["icons"]) == 3
    await tap(pub, q, "qreact")
    await tap(pub, q, "q" + reactions.token(SECOND) + "-")
    await tap(pub, q, "q" + reactions.token("❤") + "+")
    assert offer(s, oid)["payload"]["choice"]["icons"] == TRIPLE
    await tap(pub, q, "qsave")
    edited = ["🔥", FIRST, "❤"]
    assert offer(s, oid)["payload"]["choice"]["icons"] == edited
    assert [r["icons"] for r in reaction_feedback.decisions(s)] == [edited]
    await tap(pub, q, "qreact")
    palette.install(s, icons, 2)
    payload = offer(s, oid)["payload"]
    for state in (payload, payload["queue_edit"]):
        assert state["choice"]["origin"] == "unavailable"
        assert state["choice"]["previous"] == edited
        assert state["choice"]["icons"] == []


@pytest.mark.parametrize("limit", [2, 3])
async def test_scheduled_triple_sent_together_or_blocked(tmp_path, monkeypatch, limit):
    s, tick, con, cfg = scheduled(tmp_path, monkeypatch)
    client = con.reader.client
    items = [types.ReactionEmoji("🔥"), types.ReactionCustomEmoji(int(FIRST[7:])),
             types.ReactionCustomEmoji(int(SECOND[7:]))]
    client.return_value = NS(
        views=[NS(views=5)],
        full_chat=NS(available_reactions=types.ChatReactionsSome(items)),
        config=config(limit),
    )
    palette.install(s, options(), 3)
    with s.db:
        reactions.enqueue(s, "triple", {"route": s.route, "choice": {"icons": TRIPLE}}, 21, cfg)
    tick[0] += 1200
    await reactions.poll_due(s, con, cfg)
    sent = [c.args[0] for c in client.await_args_list
            if isinstance(c.args[0], functions.messages.SendReactionRequest)]
    if limit == 3:
        assert len(sent) == 1 and sent[0].msg_id == 21
        assert [reactions.code(icon) for icon in sent[0].reaction] == TRIPLE
        assert s.get("react:triple")["state"] == "done"
    else:
        assert not sent and s.get("react:triple")["state"] == "changed"
