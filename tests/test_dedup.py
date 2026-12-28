"""Two JPEGs of the same frame must never become two owner decisions."""
import json
from io import BytesIO
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from PIL import Image, ImageDraw

from app import publishing
from app.store import Conflict
from app.telegram import Publisher

from .test_flow import CFG
from .test_series_delivery import setup


def photo(q, size, move=0):
    image = Image.new("RGB", (600, 750), "#c9e9f9")
    draw = ImageDraw.Draw(image)
    for x in range(30, 540, 64):
        draw.ellipse((x, x, x+70, x+105), fill="#224466")
    draw.rectangle((220+move, 302, 390+move, 434), fill="#e65524")
    out = BytesIO()
    image.resize((size, size*5//4)).save(out, "JPEG", quality=q)
    return out.getvalue()


def seed(s):
    for i, data in enumerate([photo(96, 600), photo(55, 240), photo(85, 480, 35)]):
        (s.flow.preview / s.post("p")["items"][[0, 1, 3][i]]["key"]).write_bytes(data)


@pytest.mark.parametrize("auto", [True, False])
async def test_album_quality_and_distinct_frame(tmp_path, auto):
    s = setup(tmp_path, auto)
    seed(s)
    with s.db:
        s.put("panel:1", ["cpu"])
    pub = Publisher(s, CFG, NS())
    await pub.index_local()
    rows = publishing.batch(s, 10, auto)["rows"]
    assert [[i["pos"] for i in row["items"]] for row in rows] == [[1, 3], [4], [9, 10]]


def queue_pair(s):
    with s.db:
        s.put("round", 3)
        s.put("publication", dict(publishing.DEFAULT, scheduled=True))
        s.db.execute("UPDATE posts SET invalid=1 WHERE id='p'")
    for n, item in enumerate(json.loads(s.db.execute("SELECT items FROM posts WHERE id='p'").fetchone()[0])[:2]):
        post = f"item{n}"
        s.add(post, "a", 100 + n, False, [dict(item, pos=1)])
        s.predict(post, "cpu", [.9], ["-"])
        s.review(post, 0, [1], ["-"])
    with s.db:
        s.put("round", 4)
    batch = publishing.batch(s, 2)
    assert publishing.release(s, 2, batch["tag"]) == 2
    first, second = list(s.db.execute("SELECT id FROM offers ORDER BY rowid"))
    with s.db:
        s.db.execute("UPDATE offers SET state='pending',control=11 WHERE id=?", first)
        s.db.execute("UPDATE offers SET state='approved',control=12,vote=1 WHERE id=?", second)
    return first[0], second[0]


async def test_existing_duplicate_no_vote_or_second_delivery(tmp_path):
    s = setup(tmp_path)
    seed(s)
    repeat, winner = queue_pair(s)
    before = list(s.db.execute("SELECT * FROM events"))
    plan = publishing.due(s)
    bot = NS(edit_message_reply_markup=AsyncMock())
    pub = Publisher(s, {**CFG, "delivery_enabled": True}, bot)
    await pub.index_local(live=True)
    assert publishing.due(s) == plan and winner in plan
    assert list(s.db.execute("SELECT * FROM events")) == before
    assert tuple(s.db.execute("SELECT state,vote FROM offers WHERE id=?", (repeat,)).fetchone()) == ("duplicate", None)
    with pytest.raises(Conflict):
        s.compose(repeat, 11, "yes", "0")
    msg = NS(chat=NS(id=-1001), message_id=11, edit_reply_markup=AsyncMock())
    q = NS(message=msg, from_user=NS(id=23), answer=AsyncMock(), data=f"queueyes:{repeat}:0")
    await pub.callback(q)
    mark = msg.edit_reply_markup.await_args.kwargs["reply_markup"].inline_keyboard
    assert [b.callback_data for row in mark for b in row] == [f"status:{repeat}"]
    assert not publishing.batch(s, 10)["rows"]
    assert publishing.status(s)["counts"]["duplicate"] == 1


async def test_history_survives_restart_and_thumbnail_deletion(tmp_path):
    from app.store import Store

    s = setup(tmp_path)
    seed(s)
    key = s.post("p")["items"][0]
    s.add("historical", "target", 1, True, [key])
    await Publisher(s, CFG, NS()).index_local()
    assert s.post("p")["items"][1]["key"] in s.reserved_keys()
    s.db.close()
    for file in s.flow.preview.iterdir():
        file.unlink()
    s = Store(tmp_path)
    assert [i["pos"] for r in publishing.archive(s) for i in r["items"]] == [3, 4, 9, 10]


async def test_detect_before_external_write(tmp_path):
    s = setup(tmp_path)
    seed(s)
    repeat, winner = queue_pair(s)
    with s.db:
        s.db.execute("UPDATE offers SET state='queued', control=NULL WHERE id=?", (repeat,))
        s.db.execute("UPDATE offers SET state='sent' WHERE id=?", (winner,))
    pub = Publisher(s, {**CFG, "delivery_enabled": True}, NS(), NS(verify=AsyncMock(return_value=True)))
    row = s.claim()
    assert row["id"] == repeat
    await pub.index_local()
    await pub.send(row)
    assert publishing.status(s)["counts"] == {"duplicate": 1, "sent": 1}


@pytest.mark.parametrize("stage", ["pending", "approved", "queued", "sending"])
def test_late_overlap_retains_novel_media(tmp_path, stage):
    from app import dedup

    s = setup(tmp_path)
    with s.db:
        s.put("panel:1", ["cpu"])
    batch = publishing.batch(s, 1)
    publishing.release(s, 1, batch["tag"])
    oid, = s.db.execute("SELECT id FROM offers").fetchone()
    with s.db:
        s.db.execute("UPDATE offers SET state=?,control=11 WHERE id=?", (stage, oid))
    original, other, novel = s.post("p")["items"][:3]
    s.add("history", "t", 0, True, [other])
    s.photos.link(original["key"], other["key"])
    dedup.reconcile(s, oid)
    row = s.db.execute("SELECT * FROM offers WHERE id=?", (oid,)).fetchone()
    if stage in ("queued", "sending"):
        assert row["state"] == "queued"
        assert json.loads(row["items"]) == [novel]
    else:
        assert row["state"] == "pending"
        assert publishing.queue_cards(s)[oid]["duplicate"] == "overlap"
        with pytest.raises(Conflict):
            s.compose(oid, 11, "yes", "0")
        assert s.compose(oid, 11, "edit", "0")[2]["draft"] == [novel["key"]]
        s.compose(oid, 11, "publish", "1")
        feedback = s.db.execute("SELECT data FROM events WHERE kind='telegram'").fetchone()
        assert json.loads(feedback[0])["votes"] == {novel["key"]: 1}


def test_direct_matches_only(tmp_path):
    from app import dedup

    s = setup(tmp_path)
    repeat, winner = queue_pair(s)
    one, two, three = json.loads(s.db.execute("SELECT items FROM posts WHERE id='p'").fetchone()[0])[:3]
    s.photos.link(one["key"], two["key"])
    s.photos.link(one["key"], three["key"])
    dedup.reconcile(s)
    assert three["key"] not in s.reserved_keys()
    with s.db:
        s.db.execute("UPDATE offers SET state='sent' WHERE id=?", (repeat,))
        s.db.execute("UPDATE offers SET state='sent' WHERE id=?", (winner,))
        s.db.execute("INSERT INTO offers(id,post,items,state,payload) VALUES('c','p',?,'queued','{}')",
                     (json.dumps([three]),))
    assert three["key"] in s.reserved_keys()
    assert dedup.conflicts(s)["c"] == [three["key"]]
