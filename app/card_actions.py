"""Telegram reaction controls. Navigation never grants publication consent."""
import json

from . import reactions
from .album import keyboard, picker, publication_buttons, reaction_pages


def controls(oid, post, original, payload, icons, timed):
    if "draft" in payload:
        _, mark = picker(oid, post, original, payload)
    else:
        mark = keyboard(oid, len(post["items"]) > 1, payload.get("edit_rev", 0))
    return publication_buttons(mark, oid, payload, icons, timed)


def stamp(payload):
    return [payload.get("edit_rev", 0), bool(payload.get("palette"))]


def react(s, payload, action, rev):
    """True if handled. Never replay a toggle from a previous keyboard."""
    current = payload.get("edit_rev", 0)
    if action.startswith("rxpage"):
        page = action.removeprefix("rxpage")
        if not page.isascii() or not page.isdigit() or int(page) >= len(reaction_pages(reactions.catalog_ids(s))):
            from .store import Conflict
            raise Conflict("Список реакций изменился")
        payload.pop("ui_ack", None)
        payload["palette"] = True
        payload["rx_page"] = int(page)
        return True
    if action in ("openrx", "donerx", "palette"):
        # A new request can come from a client still displaying an older keyboard.
        payload.pop("ui_ack", None)
        payload.pop("rx_page", None)
        # Older clients have a single toggle. An outdated one may only reopen.
        payload["palette"] = action == "openrx" or (
            action == "palette" and (rev != str(current) or not payload.get("palette"))
        )
        if action == "palette" and rev == str(current):
            payload["edit_rev"] = current + 1
        return True
    if action != "clear" and not action.startswith("rx"):
        return False
    explicit = action.endswith(("+", "-"))
    token = action[:-1] if explicit else action
    if rev != str(current):
        # Merge distinct buttons pressed rapidly on the same album selection.
        floor = max(payload.get("rx_floor", current), payload.get("rx_seen", {}).get(token, 0))
        if not explicit or not rev.isascii() or not rev.isdigit() or not floor <= int(rev) < current:
            return False
    before = payload.get("choice", {})
    values = list(before.get("icons", []))
    if action == "clear":
        values.clear()
    else:
        icon = next((v for v in reactions.catalog_ids(s) if reactions.token(v) == token), None)
        if icon is None:
            from .store import Conflict
            raise Conflict("Список реакций изменился")
        add = action.endswith("+") if explicit else icon not in values
        if add == (icon in values):
            return True
        if add:
            values.append(icon)
        else:
            values.remove(icon)
    reactions.allowed(s, values)
    payload["choice"] = {"origin": "manual", "icons": values,
                         "predicted": before.get("predicted",before.get("origin")=="model"),
                         "prediction": before.get("prediction", before.get("icons", []))}
    payload["edit_rev"] = current + 1
    if explicit:
        payload.setdefault("rx_floor", current)
        payload.setdefault("rx_seen", {})[token] = current + 1
    else:
        reset_choices(payload)
    return True


def reset_choices(payload):
    payload["rx_floor"] = payload["edit_rev"]
    payload.pop("rx_seen", None)


def terminal(s, oid, control):
    if s.get("mode", "closed") == "closed":
        return None
    row = s.db.execute("SELECT state,payload FROM offers WHERE id=? AND control=?",
                       (oid, control)).fetchone()
    if not row:
        return None
    state, raw = row
    payload = json.loads(raw)
    if payload.get("route") != s.route or payload.get("epoch") != s.get("epoch", 0):
        return None
    return {
        "sent": "Пост уже опубликован",
        "publishing": "Публикация уже идёт",
        "cancelled": "Публикация уже отменена",
        "rejected": "Вы уже отклонили этот пост",
        "uncertain": "Статус отправки уточняется. Проверьте очередь.",
        "unsupported": "Исходная публикация недоступна",
    }.get(state)
