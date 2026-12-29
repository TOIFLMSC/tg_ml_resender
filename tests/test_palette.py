"""Synthetic stickers and Telegram transport. No real user data."""

import base64
import gzip
import io
import json
import shutil
import subprocess
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from PIL import Image
from telethon import functions, types

from app import emoji_art, palette, reactions

from .test_composition import offer
from .test_live_palette import FIRST, options
from .test_polling import scheduled
from .test_queue_cards import ready


def picture():
    raw = io.BytesIO()
    Image.new("RGBA", (128, 128), "#AC1230").save(raw, "PNG")
    return raw.getvalue()


async def test_invalidate_rollback(tmp_path):
    pub, _q = await offer(tmp_path)
    s = pub.s
    oid = s.db.execute("SELECT id FROM offers").fetchone()[0]

    def action(op):
        rev = s.pending_offer(oid, 7)[2].get("edit_rev", 0)
        return s.compose(oid, 7, op, str(rev))[2]

    palette.install(s, options(), 2)
    action(reactions.token(FIRST))
    action(reactions.token("🔥"))
    assert action("edit")["before_edit"]["icons"] == [FIRST, "🔥"]
    palette.install(s, options()[::2], 2)
    assert action("cancel")["choice"]["icons"] == []


async def test_legacy_thumbnail_is_refetched_only_once(tmp_path, monkeypatch):
    pub, _, _ = ready(tmp_path, monkeypatch)
    s = pub.s
    with s.db:
        s.put("reaction_icons", [{"id": FIRST, "image": "obsolete"}])
    client = AsyncMock()
    client.return_value = [NS(id=int(FIRST[7:]), mime_type="image/webp", attributes=[])]
    client.download_media.return_value = picture()
    icons = await palette.artwork(s, client, [FIRST])
    palette.install(s, icons, 1)
    assert base64.b64decode(icons[0]["image"]).startswith(bytes.fromhex("89504e47"))
    assert await palette.artwork(s, client, [FIRST]) == icons
    client.download_media.assert_awaited_once()
    assert client.download_media.await_args.kwargs["thumb"] is None


async def test_refresh_uses_cached_permissions_and_keeps_them_on_timeout(tmp_path, monkeypatch):
    s, tick, con, cfg = scheduled(tmp_path, monkeypatch)
    client = con.reader.client
    client.get_me.return_value = NS(id=23, premium=False)
    icons = AsyncMock(return_value=options())
    monkeypatch.setattr(palette, "read", icons)
    await palette.sync(s, con, cfg)
    palette.request(s)
    await palette.sync(s, con, cfg)
    icons.assert_awaited_once()
    tick[0] += 31
    palette.request(s)
    icons.side_effect = TimeoutError
    await palette.sync(s, con, cfg)
    result = palette.snapshot(s)
    assert result["palette"]["error"] == "TimeoutError"
    assert not result["palette"]["pending"] and len(result["icons"]) == 3
    tick[0] += 3601
    icons.side_effect = None
    await palette.sync(s, con, cfg)
    assert not palette.snapshot(s)["palette"]["error"]


@pytest.mark.parametrize("removed", [True, False])
async def test_delivery_checks_live_even_before_refresh(tmp_path, monkeypatch, removed):
    s, tick, con, cfg = scheduled(tmp_path, monkeypatch)
    client = con.reader.client
    items = [types.ReactionEmoji("🔥")]
    if not removed:
        items.append(types.ReactionCustomEmoji(int(FIRST[7:])))
    client.return_value = NS(
        views=[NS(views=5)],
        full_chat=NS(available_reactions=types.ChatReactionsSome(items)),
        config=NS(value=[NS(key="reactions_user_max_premium", value=NS(value=2))]),
    )
    palette.install(s, options(), 2)
    with s.db:
        reactions.enqueue(
            s, "pair", {"route": s.route, "choice": {"icons": ["🔥", FIRST]}}, 20, cfg
        )
    tick[0] += 1200
    await reactions.poll_due(s, con, cfg)
    calls = [
        c.args[0]
        for c in client.await_args_list
        if isinstance(c.args[0], functions.messages.SendReactionRequest)
    ]
    if removed:
        assert not calls and s.get("react:pair")["state"] == "changed"
    else:
        assert len(calls) == 1 and calls[0].reaction[1].document_id == int(FIRST[7:])
        assert s.get("react:pair")["state"] == "done"


def test_tgs_render(tmp_path):
    doc = {
        "v": "5.5.2",
        "fr": 30,
        "ip": 0,
        "op": 30,
        "w": 128,
        "h": 128,
        "layers": [
            {
                "ty": 1,
                "nm": "square",
                "sw": 128,
                "sh": 128,
                "sc": "#cc3311",
                "ip": 0,
                "op": 30,
                "ks": {
                    "p": {"a": 0, "k": [0, 0, 0]},
                    "o": {"a": 0, "k": 100},
                    "s": {"a": 0, "k": [100, 100, 100]},
                },
            }
        ],
    }
    raw = gzip.compress(json.dumps(doc).encode())
    still, animated = emoji_art.render(tmp_path, 42, raw, "application/x-tgsticker")
    assert Image.open(io.BytesIO(still)).size == (96, 96)
    assert animated and (tmp_path / "42.webp").exists()


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg only on media hosts")
def test_webm_render(tmp_path):
    raw = subprocess.check_output(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=96x96:duration=0.4",
            "-c:v",
            "libvpx-vp9",
            "-f",
            "webm",
            "pipe:1",
        ]
    )
    _, animated = emoji_art.render(tmp_path, 44, raw, "video/webm")
    assert animated and Image.open(tmp_path / "44.webp").n_frames > 1
