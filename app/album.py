"""Native Telegram album picker. The numbered sheet never enters the publication payload."""

import asyncio
import io

from aiogram.types import (
    BufferedInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
)
from PIL import Image, ImageDraw, ImageFont, ImageOps


def button(label, action, oid, rev):
    suffix = f":{rev}" if rev else ""
    return InlineKeyboardButton(text=label, callback_data=f"{action}:{oid}{suffix}")


def keyboard(oid, album=False, rev=0):
    rows = [[button("👍 В канал", "yes", oid, rev), button("👎 Отклонить", "no", oid, rev)]]
    if album:
        rows.append([button("Изменить состав", "edit", oid, rev)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def columns(n):
    return {2: 2, 4: 2, 7: 4, 8: 4, 10: 5}.get(n, 3)


def picker(oid, post, original, payload):
    items = post["items"]
    rev = payload["edit_rev"]
    draft = payload.get("draft")
    series = payload.get("series")
    heading = f"{series} · " if series else ""
    proposed = ", ".join(str(i["pos"]) for i in items if i["key"] in original)
    if draft is None:
        return f"{heading}Выбор модели · № {proposed}", keyboard(oid, True, rev)
    buttons = [
        button(("✓ " if i["key"] in draft else "＋ ") + str(i["pos"]), f"pick{i['pos']}", oid, rev)
        for i in items
    ]
    cols = columns(len(items))
    rows = [buttons[i : i + cols] for i in range(0, len(items), cols)]
    origin = items[0].get("origin")
    if origin and post["source"].startswith("-100") and post["source"][4:].isdigit():
        url = f"https://t.me/c/{post['source'][4:]}/{origin[0]}"
        rows.append([InlineKeyboardButton(text="Открыть исходный альбом", url=url)])
    actions = [button("Отмена", "cancel", oid, rev)]
    if draft:
        actions.append(button(f"В канал · {len(draft)}", "publish", oid, rev))
    rows.append(actions)
    text = f"{heading}Модель выбрала № {proposed}\nНажмите номер, чтобы убрать или добавить вложение."
    if draft:
        chosen = ", ".join(str(i["pos"]) for i in items if i["key"] in draft)
        text += f"\nВ канал пойдут № {chosen}"
    else:
        text += "\nВыберите хотя бы одно вложение."
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def sheet(items, preview, thumbs):
    cols = columns(len(items))
    width, height = 300, 352
    canvas = Image.new("RGB", (cols * width, ((len(items) + cols - 1) // cols) * height), "#191b20")
    draw = ImageDraw.Draw(canvas)
    font = ImageFont.load_default(size=42)
    for index, item in enumerate(items):
        x, y = index % cols * width, index // cols * height
        pos = item["pos"]
        src = io.BytesIO(thumbs[pos]) if pos in thumbs else preview / item["key"]
        try:
            with Image.open(src, formats=["JPEG", "WEBP", "PNG"]) as image:
                if max(image.size) > 4096:
                    raise ValueError("Not a thumbnail")
                image.thumbnail((width - 8, height - 8))
                tile = ImageOps.exif_transpose(image).convert("RGB")
                canvas.paste(tile, (x + (width - tile.width) // 2, y + (height - tile.height) // 2))
        except (OSError, ValueError, Image.DecompressionBombError):
            draw.text((x + 150, y + 175), "?", anchor="mm", fill="white", font=font)
        draw.rounded_rectangle((x + 8, y + 8, x + 82, y + 70), radius=12, fill="#111318")
        draw.text((x + 45, y + 39), str(pos), anchor="mm", fill="white", font=font)
        if item["kind"] != "photo":
            draw.ellipse((x + 117, y + 143, x + 183, y + 209), fill="#111318")
            draw.polygon([(x + 141, y + 159), (x + 141, y + 193), (x + 168, y + 176)], fill="white")
    result = io.BytesIO()
    canvas.save(result, format="JPEG", quality=88)
    return result.getvalue()


async def display(msg, oid, post, original, payload, preview, reader):
    text, mark = picker(oid, post, original, payload)
    if msg.photo:
        await msg.edit_caption(caption=text, reply_markup=mark)
        return
    missing = [
        i["pos"]
        for i in post["items"]
        if i["kind"] != "photo" or not (preview / i["key"]).is_file()
    ]
    thumbs = {}
    if missing and hasattr(reader, "album_thumbs"):
        thumbs = await reader.album_thumbs(post, missing)
    blob = await asyncio.to_thread(sheet, post["items"], preview, thumbs)
    media = InputMediaPhoto(media=BufferedInputFile(blob, filename="album.jpg"), caption=text)
    await msg.edit_media(media=media, reply_markup=mark)
