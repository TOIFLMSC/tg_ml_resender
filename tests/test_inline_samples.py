"""Resend-only samples on the original control. No Telegram sessions."""

from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from telethon import types
from telethon.errors import FloodWaitError

from app import card_actions, legend, palette, reactions
from app.store import Conflict

from .test_live_palette import FIRST, SECOND, options
from .test_queue_cards import ready, snapshot


def fixture(tmp_path, monkeypatch):
    pub, q, oid = ready(tmp_path, monkeypatch)
    palette.install(pub.s, [{"id": "😍"}, *options()], 2)
    link = types.MessageEntityTextUrl(3, 10, "https://example.org")
    keys = NS(rows=[NS(buttons=[NS(type=NS(data=f"yes:{oid}".encode()))])])
    msg = NS(
        id=11,
        chat_id=pub.cfg["review"],
        raw_text="🖤 Edging Hub 🖤",
        media=True,
        entities=[link],
        reply_markup=keys,
    )
    client = NS(get_messages=AsyncMock(return_value=msg), edit_message=AsyncMock())
    pub.reader = NS(ready=True, reader=NS(client=client, cfg=pub.cfg, note_flood=AsyncMock()))
    pub.bot.delete_message = AsyncMock()

    async def edit(peer, mid, text, *, formatting_entities, parse_mode):
        assert peer == msg.chat_id != pub.cfg["target"]
        assert mid == msg.id and parse_mode is None
        msg.raw_text, msg.entities = text, formatting_entities
        return msg

    client.edit_message.side_effect = edit
    return pub, q, oid, client, msg


def test_pinned_on_each_page(tmp_path, monkeypatch):
    pub, _, oid, _, _ = fixture(tmp_path, monkeypatch)
    s = pub.s
    icons = options()
    # Reordering the channel's list must not renumber either custom emoji.
    palette.install(s, [icons[2], icons[1], *({"id": chr(0x1F600 + i)} for i in range(27))], 2)
    post, original, payload = s.pending_offer(oid, 11)
    for page in (0, 1):
        card_actions.react(s, payload, f"rxpage{page}", "0")
        rows = card_actions.controls(
            oid, post, original, payload, reactions.catalog_ids(s), True
        ).inline_keyboard
        index = next(i for i, row in enumerate(rows) if row[0].callback_data.startswith("openrx:"))
        buttons = rows[index + 1]
        assert [b.text for b in buttons] == ["🔥 №1", "🔥 №2"]
        assert all(not b.url for row in rows for b in row)
        assert buttons[1].callback_data.startswith(reactions.token(SECOND) + "+:")
    with pytest.raises(Conflict, match="Список реакций"):
        card_actions.react(s, payload, "rxpage2", "0")


@pytest.mark.parametrize("approved", [False, True])
async def test_migrate_in_place(tmp_path, monkeypatch, approved):
    pub, q, oid, client, msg = fixture(tmp_path, monkeypatch)
    s = pub.s
    if approved:
        q.data = f"queueyes:{oid}:{s.pending_offer(oid, 11)[2]['edit_rev']}"
        await pub.callback(q)
        assert pub.queue_card(oid, 11)
        pub.pace = type(pub.pace)()
    before = snapshot(s)
    assert await legend.sync(pub)
    assert not await legend.sync(pub)
    client.edit_message.assert_awaited_once()
    assert msg.raw_text.startswith("🖤 Edging Hub 🖤\n")
    assert msg.entities[0] == types.MessageEntityTextUrl(3, 10, "https://example.org")
    assert [e.document_id for e in msg.entities[1:]] == [int(v[7:]) for v in (FIRST, SECOND)]
    for e in msg.entities[1:]:
        raw = msg.raw_text.encode("utf-16-le")
        assert raw[2 * e.offset : 2 * (e.offset + e.length)].decode("utf-16-le") == "🔥"
    assert snapshot(s) == before
    assert palette.snapshot(s)["palette"]["resend"]["verified"] == 1
    legend.invalidate(s, oid)
    pub.pace = type(pub.pace)()
    await legend.sync(pub)
    client.edit_message.assert_awaited_once()
    palette.install(s, [{"id": "😍"}], 2)
    pub.pace = type(pub.pace)()
    await legend.sync(pub)
    assert msg.raw_text == "🖤 Edging Hub 🖤"
    assert len(msg.entities) == 1


async def test_only_edit_bound_control(tmp_path, monkeypatch):
    pub, _, _, client, msg = fixture(tmp_path, monkeypatch)
    msg.reply_markup.rows[0].buttons[0].type.data = b"yes:other"
    await legend.sync(pub)
    client.edit_message.assert_not_awaited()
    assert palette.snapshot(pub.s)["palette"]["resend"]["verified"] == 0


async def test_flood_wait(tmp_path, monkeypatch):
    from unittest.mock import Mock

    pub, _, _, client, _ = fixture(tmp_path, monkeypatch)
    pub.reader.reader.note_flood = Mock()
    client.edit_message.side_effect = FloodWaitError(request=None, capture=30)
    await legend.sync(pub)
    pub.reader.reader.note_flood.assert_called_once()
    assert palette.snapshot(pub.s)["palette"]["resend"]["verified"] == 0


@pytest.mark.parametrize("ours", [True, False])
async def test_retire_only_verified_photo_after_keyboard_and_caption(tmp_path, monkeypatch, ours):
    pub, _, oid, client, msg = fixture(tmp_path, monkeypatch)
    s = pub.s
    channel = pub.cfg["review"]
    old = NS(id=81, chat_id=channel, photo=True, raw_text=legend.OLD_CAPTION if ours else "Фото")
    client.get_messages.side_effect = lambda peer, ids: old if ids == 81 else msg
    with s.db:
        s.put("reaction_legend", {"route": s.route, "message": 81})
    assert await legend.sync(pub)
    assert s.pending_offer(oid, 11)[2]["refresh_icons"]
    await pub.repair_pending()
    mark = pub.bot.edit_message_reply_markup.await_args.kwargs["reply_markup"]
    assert all(not b.url for row in mark.inline_keyboard for b in row)
    pub.pace = type(pub.pace)()
    assert await legend.sync(pub)
    pub.bot.delete_message.assert_not_awaited()
    pub.pace = type(pub.pace)()
    assert await legend.sync(pub)
    if ours:
        pub.bot.delete_message.assert_awaited_once_with(chat_id=channel, message_id=81)
        assert not s.get("reaction_legend")
    else:
        pub.bot.delete_message.assert_not_awaited()


async def test_guard_changed_during_read(tmp_path, monkeypatch):
    pub, _, _, client, msg = fixture(tmp_path, monkeypatch)

    async def disconnect(*args, **kwargs):
        pub.reader.ready = False
        return msg

    client.get_messages.side_effect = disconnect
    await legend.sync(pub)
    client.edit_message.assert_not_awaited()


async def test_editor_replaces_text_and_removes_old_entities(tmp_path, monkeypatch):
    pub, _, oid, client, msg = fixture(tmp_path, monkeypatch)
    msg.raw_text, msg.media, msg.entities = "Вложений · 2", None, []
    await legend.sync(pub)
    assert msg.raw_text.startswith("Вложений · 2")
    legend.invalidate(pub.s, oid)
    msg.raw_text, msg.media, msg.entities = "Ваш выбор · 1", True, []
    pub.pace = type(pub.pace)()
    await legend.sync(pub)
    assert msg.raw_text.startswith("Ваш выбор · 1")
    assert client.edit_message.await_count == 2 and len(msg.entities) == 2


def test_no_truncation_or_unrelated_suffix():
    msg = NS(raw_text="x" * 1019, media=True, entities=[])
    with pytest.raises(ValueError):
        legend.decorate(msg, [(1, "42", "🐋")])
    msg.raw_text = "Фото" + legend.LABEL + " и текст"
    with pytest.raises(ValueError):
        legend.decorate(msg, [])


@pytest.mark.parametrize("approved", [False, True])
@pytest.mark.parametrize("interrupted", [False, True])
async def test_lost_keyboard_is_repaired(tmp_path, monkeypatch, approved, interrupted):
    pub, q, oid, client, msg = fixture(tmp_path, monkeypatch)
    s = pub.s
    if approved:
        q.data = f"queueyes:{oid}:{s.pending_offer(oid, 11)[2]['edit_rev']}"
        await pub.callback(q)
        assert oid in s.get("queue_cards")
    else:
        await pub.repair_pending()
        assert s.pending_offer(oid, 11)[2]["ui_ack"]
    pub.bot.edit_message_reply_markup.reset_mock()
    pub.pace = type(pub.pace)()
    edit = client.edit_message.side_effect

    async def lost(*args, **kwargs):
        await edit(*args, **kwargs)
        msg.reply_markup = None
        if interrupted:
            pub.reader.ready = False

    client.edit_message.side_effect = lost
    await legend.sync(pub)
    assert legend.status(s)["verified"] == 0
    pub.pace = type(pub.pace)()
    pub.reader.ready = True
    if s.get("resend_edit"):
        assert await legend.sync(pub)
    assert await (pub.sync_queue_card() if approved else pub.repair_pending())
    pub.bot.edit_message_reply_markup.assert_awaited_once()


async def test_repair_during_overlap_editor(tmp_path):
    from .test_card_actions import prepared

    pub, q, oid = await prepared(tmp_path)
    pub.reader.album_thumbs.return_value = {}
    palette.install(pub.s, options(), 2)
    with pub.s.db:
        pub.s.db.execute("UPDATE offers SET error='overlap'")
        pub.s.put(legend.KEY, {oid: [7, "older"]})
    assert not legend.active(pub.s)
    q.data = f"edit:{oid}:{pub.s.pending_offer(oid, 7)[2].get('edit_rev', 0)}"
    await pub.callback(q)
    assert legend.active(pub.s) == [(oid, 7, "pending")]
    assert not pub.s.get(legend.KEY)[oid]
    with pub.s.db:
        pub.s.put("resend_edit", [oid, 7])
    assert legend.recover_keyboard(pub.s)
    pub.pace = type(pub.pace)()
    assert await pub.repair_pending()


async def test_repair_accepts_sqlite_appended_refresh_flag(tmp_path, monkeypatch):
    pub, _, oid, _, _ = fixture(tmp_path, monkeypatch)
    s = pub.s
    await pub.repair_pending()
    assert "refresh_icons" not in s.pending_offer(oid, 11)[2]
    with s.db:
        s.put("reaction_legend", {"route": s.route, "message": 81})
    assert await legend.sync(pub)
    pub.pace = type(pub.pace)()
    assert await pub.repair_pending()
    assert "refresh_icons" not in s.pending_offer(oid, 11)[2]
    pub.pace = type(pub.pace)()
    assert not await pub.repair_pending()


async def test_stale_ack_does_not_clear_new_selection(tmp_path, monkeypatch):
    pub, _, oid, _, _ = fixture(tmp_path, monkeypatch)
    old = pub.s.pending_offer(oid, 11)[2]
    pub.s.compose(oid, 11, "clear", str(old["edit_rev"]))
    before = snapshot(pub.s)
    pub.acknowledge(oid, old)
    assert snapshot(pub.s) == before


async def test_interrupted_album_only_offers_safe_redraw(tmp_path):
    from .test_card_actions import prepared

    pub, q, oid = await prepared(tmp_path)
    s = pub.s
    s.compose(oid, 7, "edit", "0")
    with s.db:
        s.put("resend_edit", [oid, 7])
    assert legend.recover_keyboard(s)
    assert await pub.repair_pending()
    mark = pub.bot.edit_message_reply_markup.await_args.kwargs["reply_markup"]
    actions = [b.callback_data for row in mark.inline_keyboard for b in row]
    assert len(actions) == 1 and actions[0].startswith("openrx:")
    pending = s.pending_offer(oid, 7)[2]
    assert pending["needs_caption"] and "refresh_icons" not in pending
    assert not await pub.repair_pending()
    q.data = actions[0]
    pub.reader.album_thumbs.return_value = {}
    pub.pace = type(pub.pace)()
    await pub.callback(q)
    assert not s.pending_offer(oid, 7)[2].get("needs_caption")
