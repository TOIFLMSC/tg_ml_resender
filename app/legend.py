"""A single reusable numbered key for custom reactions in the moderation channel."""

import asyncio
import base64
import io
import json
import time

from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramRetryAfter
from aiogram.types import (
    BufferedInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
)
from PIL import Image, ImageDraw, ImageFont

from . import palette
from .outbound import Outbound
from .store import dump


def sheet(items):
    columns = min(5, len(items))
    canvas = Image.new(
        "RGB", (176 * columns, 180 * ((len(items) + columns - 1) // columns)), "#eef4f3"
    )
    draw = ImageDraw.Draw(canvas)
    font = ImageFont.load_default(size=28)
    for i, item in enumerate(items):
        x, y = i % columns * 176, i // columns * 180
        draw.rounded_rectangle((x + 5, y + 5, x + 170, y + 174), 14, fill="white")
        with Image.open(io.BytesIO(base64.b64decode(item["image"]))) as src:
            icon = src.convert("RGBA")
            icon.thumbnail((108, 108))
            canvas.paste(icon, (x + (176 - icon.width) // 2, y + 66 - icon.height // 2), icon)
        draw.text((x + 88, y + 139), str(item["number"]), font=font, anchor="mm", fill="#075f50")
    out = io.BytesIO()
    canvas.save(out, "PNG")
    return out.getvalue()


def installed(s, record):
    with s.db:
        s.put("reaction_legend", record)
        for (
            oid,
            raw,
        ) in s.db.execute("""SELECT id,payload FROM offers WHERE state IN ('pending','sending')
                AND json_extract(payload,'$.palette')=1""").fetchall():
            info = json.loads(raw)
            if info.get("route") == s.route:
                palette.invalidate(info)
                s.db.execute("UPDATE offers SET payload=? WHERE id=?", (dump(info), oid))


async def sync(pub):
    s = pub.s
    cfg = pub.cfg
    version = s.get("reaction_palette", {}).get("version")
    if (
        not version
        or pub.route != s.route
        or not cfg.get("delivery_enabled")
        or not str(cfg.get("review", "")).startswith("-100")
        or cfg["review"] == cfg.get("target")
        or s.get("mode", "closed") == "closed"
        or getattr(pub, "legend_retry", 0) > time.time()
    ):
        return False
    previous = s.get("reaction_legend", {})
    if previous.get("route") != s.route:
        previous = {}
    if previous.get("version") == version or previous.get("sending"):
        return False
    icons = [i for i in s.get("reaction_icons", []) if i["id"].startswith("custom:")]
    if not icons or any(not i.get("image") for i in icons):
        pub.legend_retry = time.time() + (5 if getattr(s, "palette_busy", False) else 60)
        return False
    channel = cfg["review"]
    mid = previous.get("message")
    record = {"route": s.route, "version": version}
    try:
        png = await asyncio.to_thread(sheet, icons)
        if not await pub.pace.acquire(Outbound.REPAIR):
            return False
        if version != s.get("reaction_palette", {}).get("version") or s.get("mode") == "closed":
            return False
        # Try the actual icon on this bot and this channel. Telegram may silently strip it.
        label = "Особые реакции Edging Hub · номера на кнопках соответствуют образцам."
        first = icons[0]
        native = previous.get("native", True)
        example = InlineKeyboardButton(
            text=f"№{first['number']} · Образец",
            icon_custom_emoji_id=first["id"][7:],
            callback_data="example",
        )
        mark = InlineKeyboardMarkup(inline_keyboard=[[example]]) if native else None
        photo = BufferedInputFile(png, filename="reactions.png")
        if mid:
            sent = await pub.bot.edit_message_media(
                chat_id=channel,
                message_id=mid,
                media=InputMediaPhoto(media=photo, caption=label),
                reply_markup=mark,
            )
        else:
            with s.db:
                s.put("reaction_legend", {**previous, "route": s.route, "sending": True})
            sent = await pub.bot.send_photo(
                chat_id=channel,
                photo=photo,
                caption=label,
                disable_notification=True,
                reply_markup=mark,
            )
            mid = sent.message_id
        echoed = getattr(sent, "reply_markup", None)
        supported = bool(
            mark
            and echoed
            and any(
                b.icon_custom_emoji_id == first["id"][7:]
                for row in echoed.inline_keyboard
                for b in row
            )
        )
        installed(
            s,
            {
                **record,
                "message": mid,
                "native": supported,
                "link": f"https://t.me/c/{str(channel)[4:]}/{mid}",
            },
        )
    except TelegramRetryAfter as exc:
        pub.record_error(exc)
        with s.db:
            s.put("reaction_legend", previous)
    except TelegramBadRequest as exc:
        error = str(exc).lower()
        if mid and "message is not modified" in error:
            installed(s, {**previous, "version": version})
        else:
            if mid and "message to edit not found" in error:
                previous = {}
            with s.db:
                s.put("reaction_legend", {**previous, "route": s.route, "native": False})
            pub.legend_retry = time.time() + (6 if previous.get("native", True) else 3600)
    except (TelegramAPIError, OSError, ValueError) as exc:
        pub.record_error(exc)
        # A lost send receipt is ambiguous. Never automatically send a second legend.
        pub.legend_retry = time.time() + 300
    return True
