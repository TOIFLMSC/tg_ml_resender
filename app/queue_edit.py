"""Edit one approved Telegram selection while its saved delivery remains on hold."""
import json

from . import card_actions, dedup, publishing, reactions
from .store import Conflict, dump, upload_limit


def view(s, oid, control):
    post, original, payload = s.controlled_offer(oid, control, "approved")
    if "reserved" in payload or payload.get("immediate") or not (
        publishing.config(s)["scheduled"] or payload.get("hold_schedule")
    ):
        raise Conflict("Пост недоступен для изменения")
    keys = [item["key"] for item in post["items"]]
    if not original or original != [key for key in keys if key in original]:
        raise Conflict("Состав поста изменился")
    return post, original, payload


def _check_added(s, item, payload, reserved):
    key = item["key"]
    if key in reserved:
        raise Conflict("Вложение уже есть в истории или другом предложении")
    if item["bytes"] > upload_limit(item):
        raise Conflict("Файл превышает лимит отправки бота")
    if not (
        payload.get("file_ids", {}).get(key) or item.get("transfer") or (s.media / key).is_file()
    ):
        raise Conflict("Файл недоступен для отправки")


def _pick(s, oid, post, original, payload, edit, action):
    if not edit["composition"]:
        raise Conflict("Откройте выбор состава")
    items = post["items"]
    item = next((i for i in items if action == f"qpick{i['pos']}"), None)
    if item is None:
        raise Conflict("Вложение вне этого альбома")
    draft = edit["draft"]
    key = item["key"]
    if key not in draft:
        if key not in original:
            _check_added(s, item, payload, s.reserved_keys(oid))
        if not set(draft).isdisjoint(s.photos.links.get(key, ())):
            raise Conflict("Уберите повтор из состава")
    # A manual reaction belongs only to the exact set that was visible when chosen.
    choices = edit.setdefault("choices", {})
    if edit["choice"].get("origin") == "manual":
        choices[publishing.fingerprint(draft)] = edit["choice"]
    selected = set(draft) ^ {key}
    selection = [i for i in items if i["key"] in selected]
    edit["draft"] = [i["key"] for i in selection]
    signature = publishing.signature(selection)
    if signature in choices:
        edit["choice"] = choices[signature]
    elif edit["draft"] == original:
        edit["choice"] = payload.get("choice", {})
    else:
        edit["choice"] = publishing.choices(s, selection)
    edit.pop("rx_page", None)


def _feedback(s, post, payload, draft, removed, forced):
    votes = dict.fromkeys(draft, 1)
    votes.update({key: -1 for key in removed if key not in forced})
    # A legacy PC cannot merge a vote/keys approval followed by a votes event.
    # Keep its simple view and carry the complete per-item correction separately.
    simple = not payload.get("series") and payload.get("origin") != "archive"
    previous = {}
    for raw, in s.db.execute(
        "SELECT data FROM events WHERE post=? AND kind='telegram' ORDER BY id", (post,)
    ):
        data = json.loads(raw)
        simple |= "vote" in data
        previous.update(data.get("item_votes", data.get("votes", {})))
    if not simple:
        return {"votes": votes}
    for key in payload.get("removed", []):
        if previous.get(key) == -1 and key not in draft and key not in forced:
            votes[key] = -1
    return {"vote": 1, "keys": draft, "item_votes": votes}


def _save(s, oid, post, original, payload, edit):
    draft = edit["draft"]
    if not draft:
        raise Conflict("Выберите хотя бы одно вложение")
    items = [i for i in post["items"] if i["key"] in draft]
    if draft != [i["key"] for i in items]:
        raise Conflict("Состав поста изменился")
    choice = edit["choice"]
    reactions.allowed(s, choice.get("icons", []))
    if oid in dedup.conflicts(s, override=(oid, draft)):
        raise Conflict("Уберите повтор из состава")
    if original != draft:
        reserved = s.reserved_keys(oid)
        for item in items:
            if item["key"] not in original:
                _check_added(s, item, payload, reserved)
        removed = [key for key in original if key not in draft]
        if payload.get("origin") != "inbox":
            forced = dedup.conflicts(s, override=(oid, original)).get(oid, ())
            s.event(post["id"], "telegram", _feedback(s, post["id"], payload, draft, removed, forced))
        previous = payload.get("removed", [])
        payload["removed"] = [key for key in previous + removed if key not in draft]
        # A changed set has a partial selection on at least one side. Never introduce
        # source text the owner did not see, even after a later expansion.
        payload["footer_only"] = True
        payload.pop("caption", None)
        payload.pop("entities", None)
        s.db.execute("UPDATE offers SET items=? WHERE id=?", (dump(items), oid))
    if original != draft or choice != payload.get("choice", {}):
        payload["choice"] = choice
        publishing.label(s, post["id"], items, choice)


def _update(s, oid, post, original, payload, action, rev):
    current = payload.get("edit_rev", 0)
    edit = payload.get("queue_edit")
    if edit and edit["edit_rev"] != current:
        raise Conflict("Карточка изменилась. Обновите выбор.")
    # card_actions checks the palette floor and per-icon revision for rapid +/- presses.
    switch = action.startswith("qrx") and action.endswith(("+", "-"))
    if rev != str(current) and not (edit and switch):
        raise Conflict("Карточка изменилась. Обновите выбор.")
    if action in ("qreact", "qedit"):
        if action == "qedit" and len(post["items"]) < 2:
            raise Conflict("Это одиночный пост")
        if edit is None:
            payload.setdefault("queue_sheet", "removed" in payload)
            edit = payload["queue_edit"] = {
                "draft": original,
                "choice": payload.get("choice", {}),
                "composition": False,
                "edit_rev": current,
            }
        edit["composition"] |= action == "qedit"
        edit["palette"] = action == "qreact"
        edit["rx_page"] = 0
    elif edit is None:
        raise Conflict("Откройте редактор поста")
    elif action == "qdiscard":
        del payload["queue_edit"]
        return "Изменения отменены"
    elif action == "qsave":
        _save(s, oid, post, original, payload, edit)
        del payload["queue_edit"]
        return "Изменения сохранены"
    elif action.startswith("qpick"):
        _pick(s, oid, post, original, payload, edit, action)
    elif action == "qopenrx" or (
        edit["palette"] and (action in ("qclear", "qdonerx") or action.startswith("qrx"))
    ):
        if not card_actions.react(s, edit, action[1:], rev):
            raise Conflict("Карточка изменилась. Обновите выбор.")
        if switch and edit["edit_rev"] != current:
            return ""
    else:
        raise Conflict("Действие недоступно")
    edit["edit_rev"] = current + 1
    card_actions.reset_choices(edit)
    return ""


def apply(s, oid, control, action, rev):
    """Lock before reading the approval so a concurrent claim cannot race a draft."""
    with s.db:
        s.db.execute("BEGIN IMMEDIATE")
        post, original, payload = view(s, oid, control)
        notice = _update(s, oid, post, original, payload, action, rev)
        payload["edit_rev"] = payload.get("edit_rev", 0) + 1
        s.db.execute("UPDATE offers SET payload=? WHERE id=?", (dump(payload), oid))
        return notice
