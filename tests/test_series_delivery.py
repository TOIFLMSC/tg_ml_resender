"""One source post may have several independently approved shoots."""

import json
import sqlite3
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from app.store import Conflict, Store, dump
from app.telegram import Publisher
from app.worker import Replica, samples

from .test_flow import CFG, items


def setup(path, auto=False, groups="ABABAABB--"):
    s = Store(path, [23, -1001, -1002])
    s.sources(["a"], 0, {"a"})
    media = items(10)
    s.add("p", "a", s.get("sources")["a"] + 1, False, media, "Unsplit text")
    s.predict("p", "cpu", [0.95, 0.91, 0.9, 0.94, 0.14, 0.21, 0.15, 0.11, 0.86, 0.95], list(groups))
    if not auto:
        s.review("p", 0, [1, 1, 1, 1, -1, -1, -1, -1, 1, 1], ["?"] * 10)
    with s.db:
        s.put("round", 2)
        s.put("mode", "auto" if auto else "review")
        s.put("model", "cpu")
    return s


@pytest.mark.parametrize("auto", [False, True])
async def test_isolated_series_and_training(tmp_path, auto):
    s = setup(tmp_path / "s", auto)
    b = s.batch("cpu", 70, auto=auto)
    assert [r["series"] for r in b["rows"]] == ["Серия A", "Серия B", "Отдельные"]
    assert [[i["pos"] for i in r["items"]] for r in b["rows"]] == [[1, 3], [2, 4], [9, 10]]
    assert s.release("cpu", 70, b["tag"], auto=auto) == 3
    with pytest.raises(Conflict):
        s.release("cpu", 70, b["tag"], auto=auto)
    assert not s.batch("cpu", 70, auto=auto)["rows"]
    bot = NS(
        send_media_group=AsyncMock(return_value=[NS(message_id=2), NS(message_id=3)]),
        send_message=AsyncMock(side_effect=[NS(message_id=i) for i in (10, 11, 12)]),
    )
    pub = Publisher(
        s, {**CFG, "delivery_enabled": True}, bot, NS(verify=AsyncMock(return_value=True))
    )
    first, second, rest = s.claim(), s.claim(), s.claim()
    for row in [first, second, rest]:
        await pub.send(row)
    assert all(call.args[0] == CFG["review"] for call in bot.send_media_group.await_args_list)
    assert "Серия A" in bot.send_message.await_args_list[0].args[1]
    assert not s.vote(first["id"], 11, True)
    post, _, _, _ = s.compose(first["id"], 10, "edit", "0")
    assert [i["pos"] for i in post["items"]] == [1, 3, 5, 6]
    with pytest.raises(Conflict):
        s.compose(first["id"], 10, "pick2", "1")
    s.compose(first["id"], 10, "pick5", "1")
    assert s.vote(second["id"], 11, False)
    assert not s.claim()
    assert s.compose(first["id"], 10, "publish", "2") is None
    approved = s.claim()
    assert [x["pos"] for x in json.loads(approved["items"])] == [1, 3, 5]
    await pub.send(approved)
    assert bot.send_media_group.await_args.args[0] == CFG["target"]
    assert len(bot.send_media_group.await_args.kwargs["media"]) == 3
    assert s.vote(rest["id"], 12, True)
    assert s.claim()["id"] == rest["id"]
    assert not s.claim()
    replica = Replica(tmp_path / "pc", {})
    p = s.post("p")
    with replica.db:
        replica.db.execute("INSERT INTO posts(seq,post,content) VALUES(1,'p',?)", (dump(p),))
        for event in s.db.execute("SELECT id,post,kind,data FROM events WHERE kind='telegram'"):
            replica.db.execute("INSERT INTO events VALUES(?,?,?,?)", tuple(event))
    replica.round = 2
    snapshot = replica.snapshot()
    assert snapshot[0]["telegram"]["decisions"] == 3
    features = {item["key"]: [i] for i, item in enumerate(p["items"])}
    assert samples(snapshot, features, "photo")[1][:4] == [1, 0, 0, 1]
    assert samples(snapshot, features, "video")[1] == [1]
    replica.db.close()
    s.db.close()


def test_migrate_legacy_offer(tmp_path):
    s = setup(tmp_path)
    with s.db:
        s.db.execute("DROP TABLE offers")
        s.db.execute("""CREATE TABLE offers(
            id TEXT PRIMARY KEY,post TEXT UNIQUE REFERENCES posts(id), items TEXT NOT NULL,
            state TEXT NOT NULL, control INTEGER, vote INTEGER, updated INTEGER,
            payload TEXT NOT NULL, log TEXT DEFAULT '{}', error TEXT)""")
        s.db.execute(
            "INSERT INTO offers VALUES('old','p',?,'pending',12,NULL,123,?,'{}',NULL)",
            (dump(items(2)), dump({"route": s.route, "epoch": s.get("epoch", 0)})),
        )
    s.db.close()
    s = Store(tmp_path, [23, -1001, -1002])
    assert s.vote("old", 12, True)
    assert s.claim()["id"] == "old"
    assert not s.db.execute("PRAGMA foreign_key_check").fetchall()
    with pytest.raises(sqlite3.IntegrityError):
        s.db.execute(
            "INSERT INTO offers SELECT 'dupe',post,items,state,control,vote,updated,payload,log,error FROM offers"
        )


def test_manual_shoot_corrections_and_model_fallback(tmp_path):
    s = setup(tmp_path)
    p = s.post("p")
    p["review"]["groups"] = list("C?ACAA-C--")
    with s.db:
        s.db.execute("UPDATE posts SET review=?", (dump(p["review"]),))
    rows = s.preview("cpu", 70)
    assert [(r["series"], [i["pos"] for i in r["items"]]) for r in rows] == [
        ("Серия C", [1, 2, 4]),
        ("Серия A", [3]),
        ("Отдельные", [9, 10]),
    ]
    assert rows[1]["scope"] == [p["items"][n - 1]["key"] for n in (3, 5, 6)]
    p["review"]["groups"] = ["-"] * 10
    with s.db:
        s.db.execute("UPDATE posts SET review=?", (dump(p["review"]),))
    rows = s.preview("cpu", 70)
    assert len(rows) == 1 and len(rows[0]["items"]) == 6


def test_hold_until_each_shoot_received(tmp_path, monkeypatch):
    s = setup(tmp_path)
    b = s.batch("cpu", 70)
    s.release("cpu", 70, b["tag"])
    first = s.claim()
    with s.db:
        s.db.execute("UPDATE offers SET state='sent' WHERE id=?", (first["id"],))
    held = []
    monkeypatch.setattr(s.flow, "release", lambda p, keys: held.extend(keys))
    s.flow.decision("p")
    assert set(held) == {i["key"] for row in b["rows"][1:] for i in row["items"]}


def test_manual_likes_win_over_threshold_and_old_recheck_flag(tmp_path):
    s = setup(tmp_path)
    data = s.post("p")["review"]
    data["votes"] = [-1, 0, 0, -1, 1, 1, 1, 1, 0, 0]
    with s.db:
        s.db.execute("UPDATE posts SET review=?", (dump(data),))
    for recheck in [True, False]:
        rows = s.preview("cpu", 100, recheck)
        assert [[i["pos"] for i in row["items"]] for row in rows] == [[5, 6], [7, 8]]
        rows = s.preview("cpu", 90, recheck)
        assert [[i["pos"] for i in row["items"]] for row in rows] == [[3, 5, 6], [2, 7, 8], [10]]
