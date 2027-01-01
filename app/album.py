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

from .publishing import reaction_caption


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


def selection_rows(oid, post, draft, rev, prefix=""):
    items = post["items"]
    buttons = [
        button(("✓ " if i["key"] in draft else "＋ ") + str(i["pos"]), f"{prefix}pick{i['pos']}", oid, rev)
        for i in items
    ]
    cols = columns(len(items))
    rows = [buttons[i : i + cols] for i in range(0, len(items), cols)]
    origin = items[0].get("origin")
    if not prefix and origin and post["source"].startswith("-100") and post["source"][4:].isdigit():
        url = f"https://t.me/c/{post['source'][4:]}/{origin[0]}"
        rows.append([InlineKeyboardButton(text="Открыть исходный альбом", url=url)])
    return rows


def picker(oid, post, original, payload):
    items = post["items"]
    rev = payload["edit_rev"]
    draft = payload.get("draft")
    series = payload.get("series")
    heading = f"{series} · " if series else ""
    proposed = ", ".join(str(i["pos"]) for i in items if i["key"] in original)
    if draft is None:
        return f"{heading}Выбор модели · № {proposed}", keyboard(oid, True, rev)
    rows = selection_rows(oid, post, draft, rev)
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


async def sheet_media(post, preview, reader, text):
    missing = [
        i["pos"]
        for i in post["items"]
        if i["kind"] != "photo" or not (preview / i["key"]).is_file()
    ]
    thumbs = {}
    if missing and hasattr(reader, "album_thumbs"):
        thumbs = await reader.album_thumbs(post, missing)
    blob = await asyncio.to_thread(sheet, post["items"], preview, thumbs)
    return InputMediaPhoto(media=BufferedInputFile(blob, filename="album.jpg"), caption=text)


async def display(msg, oid, post, original, payload, preview, reader, *, permit, icons=(), scheduled=False):
    text, mark = picker(oid, post, original, payload)
    publication_buttons(mark,oid,payload,icons,scheduled)
    if payload.get("origin") in ("archive", "inbox"):
        text=text.replace("Модель выбрала","Выбрано").replace("Выбор модели","Ваш выбор")
    if msg.photo:
        if not await permit():
            return False
        await msg.edit_caption(caption=text, reply_markup=mark)
        return True
    media = await sheet_media(post, preview, reader, text)
    if not await permit():
        return False
    await msg.edit_media(media=media, reply_markup=mark)
    return True


def reaction_pages(icons, top3=None):
    """Pin recommendations, or the original numbered samples on older cards."""
    metadata = getattr(icons, "metadata", {})
    special = sorted((v for v in icons if v.startswith("custom:")),
                     key=lambda v: metadata.get(v, {}).get("number", 0))
    standard = [v for v in icons if not v.startswith("custom:")]
    # Bound keyboard size even if a channel enables many more custom reactions.
    pinned = []
    if isinstance(top3, list):
        for value in top3:
            if value in icons and value not in pinned:
                pinned.append(value)
                if len(pinned) == 3:
                    break
    if not pinned:
        pinned = special[:5]
    rest = [value for value in special + standard if value not in pinned]
    return [([pinned] if pinned else []) +
            [rest[j:j+5] for j in range(i, min(i+25, len(rest)), 5)]
            for i in range(0, max(1, len(rest)), 25)]


def reaction_rows(oid, payload, icons, prefix=""):
    from .reactions import token

    rev = payload.get("edit_rev", 0)
    choice = payload.get("choice", {})
    selected = choice.get("icons", [])
    title = " ".join(reaction_caption(v, icons) for v in selected) or "Без реакции"
    rows = [[button("Реакции · " + title, prefix + "openrx", oid, rev)]]
    if payload.get("palette"):
        pages = reaction_pages(icons, choice.get("top3"))
        page = min(payload.get("rx_page", 0), len(pages)-1)
        for values in pages[page]:
            rows.append([
                button(("✓ " if v in selected else "") + reaction_caption(v, icons),
                       prefix + token(v) + ("-" if v in selected else "+"), oid, rev)
                for v in values
            ])
        if len(pages) > 1:
            rows.append([
                button(f"Страница {i+1}", f"{prefix}rxpage{i}", oid, rev)
                for i in (page-1, page+1) if 0 <= i < len(pages)])
        rows.append([button("Без реакции", prefix + "clear", oid, rev),
                     button("Готово", prefix + "donerx", oid, rev)])
    return rows


def publication_buttons(mark,oid,payload,icons,scheduled):
    """Render only the current revision. Callback payloads contain no Telegram data."""
    rev=payload.get("edit_rev",0)
    inbox = payload.get("origin") == "inbox"
    archive = inbox or payload.get("origin") == "archive"
    for row in mark.inline_keyboard:
        for b in row:
            op=(b.callback_data or "").split(":")[0]
            if scheduled and op in ("yes","publish"):
                b.text="👍 В очередь"
                b.callback_data="queue"+b.callback_data
            if archive and op=="no":
                b.text="Не публиковать"
    if icons or inbox:
        rows = reaction_rows(oid, payload, icons)
        if inbox:
            title = rows[0][0]
            if payload.get("choice", {}).get("origin") == "fallback":
                title.text = "Inbox · Нет прогноза · Реакции" if icons else "Inbox · Реакции недоступны"
            else:
                title.text = "Inbox · " + title.text
        mark.inline_keyboard.extend(rows)
    if scheduled and "draft" not in payload:
        mark.inline_keyboard.append([button("Опубликовать сейчас","now",oid,rev)])
    return mark


def queue_label(card):
    selected = " ".join(card["icons"]) or "Без реакции"
    if not card["enabled"] and card["icons"]:
        selected += " (выкл.)"
    if card["selected"]:
        selected += " · № " + ", ".join(map(str, card["selected"]))
    return selected


def queue_status(card, oid, plan):
    from datetime import datetime

    from .store import MOSCOW

    if card["editing"]:
        return queue_label(card) + " · Пауза до сохранения или отмены изменений"
    when = plan.get(oid)
    if not when:
        return queue_label(card) + " · Пауза"
    label = datetime.fromtimestamp(when, MOSCOW).strftime("%d.%m %H:%M МСК")
    return f"{queue_label(card)} · {label} · Позиция {list(plan).index(oid) + 1} из {len(plan)}"


def queued_buttons(oid, card, *, post=None, edit=None, icons=()):
    rev = str(card["rev"])
    if not card["editing"]:
        rows = [[button("В очереди · " + queue_label(card), "status", oid, 0)]]
        if card["editable"]:
            rows.append([button("Изменить реакции", "qreact", oid, rev)])
            if card["album"]:
                rows.append([button("Изменить состав", "qedit", oid, rev)])
        rows.append([button("Отменить публикацию", "unsend", oid, rev)])
    else:
        draft = edit["draft"]
        label = "Публикация на паузе"
        if card["album"]:
            positions = [str(i["pos"]) for i in post["items"] if i["key"] in draft]
            label += " · № " + ", ".join(positions) if positions else " · Выберите вложения"
        rows = [[button(label, "status", oid, 0)]]
        if edit["composition"]:
            rows.extend(selection_rows(oid, post, draft, rev, "q"))
        elif card["album"]:
            rows.append([button("Изменить состав", "qedit", oid, rev)])
        rows.extend(reaction_rows(oid, edit, icons, "q"))
        if draft:
            rows.append([button("Сохранить", "qsave", oid, rev)])
        rows.append([button("Отменить изменения", "qdiscard", oid, rev)])
    return InlineKeyboardMarkup(inline_keyboard=rows)
