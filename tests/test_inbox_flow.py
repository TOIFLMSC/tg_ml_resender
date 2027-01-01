import json
from unittest.mock import Mock

import numpy as np
import pytest

from app import parallel, publishing
from app.store import Store, dump
from app.telegram import Publisher
from app.worker import Replica, samples, train_series

from .test_flow import CFG, items
from .test_inbox_ingest import INBOX, reader
from .test_source_modes import message


async def test_priority_and_complete_album_transfer(tmp_path):
    rd = reader(tmp_path, {INBOX: [], "-1": []})
    s = rd.s
    with s.db:
        s.put("parallel", True)
        s.put("mode", "review")
        s.put("lineup", ["ordinary"])
    await rd.ingest("-1", [message(1)], False)
    ordinary = s.flow.batch()[0]
    s.flow.downloaded(ordinary, "a" * 64)
    with s.db:
        s.put("lineup", [ordinary["post"]])
    await rd.ingest(INBOX, [message(2, 12), message(3, 12)], False)
    first, second = s.flow.batch()
    assert first["source"] == second["source"] == INBOX
    s.flow.downloaded(first, "b" * 64)
    assert [j["post"] for j in s.flow.jobs()] == [ordinary["post"]]
    s.flow.downloaded(second, "c" * 64)
    assert [j["post"] for j in s.flow.jobs()] == [first["post"], first["post"], ordinary["post"]]
    assert [j["post"] for j in s.flow.jobs(previews=True)][:2] == [first["post"]] * 2
    assert not s.reviewed() and s.flow.round_room() > 0
    assert first["post"] not in parallel.window(s)[0]
    assert first["post"] not in parallel.jobs(s)
    assert not s.metrics()
    assert not s.preview("model", 0)


async def test_incomplete_album_failure_releases_files_and_restarts_as_one(tmp_path):
    rd = reader(tmp_path, {INBOX: []})
    s = rd.s
    s.flow.control("limits", {"values": {"attempts": 1}})
    await rd.ingest(INBOX, [message(1, 12), message(2, 12)], False)
    first, second = s.flow.batch()
    key = "c" * 64
    (s.media / key).write_bytes(b"fake")
    s.flow.downloaded(first, key)
    s.flow.failed(second, "unavailable")
    assert not (s.media / key).exists()
    assert not s.flow.batch() and not s.flow.jobs()
    s.db.close()
    s = Store(tmp_path)
    s.flow.recover()
    assert not s.db.execute("SELECT 1 FROM posts").fetchone()
    s.flow.control("retry", {"id": second["id"]})
    rows = s.flow.batch()
    assert [r["slot"] for r in rows] == [1, 2]
    for r in rows:
        s.flow.downloaded(r, f"{r['id']:064x}")
    assert s.post(first["post"])["review"]["votes"] == [1, 1]


@pytest.mark.parametrize("size", [0, 2_000_000_001])
async def test_oversize_rejects_whole_inbox_album_only(tmp_path, size):
    rd = reader(tmp_path, {INBOX: [], "-1": []})
    s = rd.s
    album = [message(1, 7), message(2, 7, size=size)]
    assert not await rd.ingest(INBOX, album, False)
    assert not s.flow.batch()
    assert s.db.execute("SELECT count(*) FROM parts WHERE stage='oversize'").fetchone()[0] == 2
    assert await rd.ingest("-1", album, False)
    assert len(s.flow.batch()) == 1
    assert s.flow.batch()[0]["source"] == "-1"


async def test_replica_samples_and_series_keep_embedded_positive_labels(tmp_path):
    rd = reader(tmp_path, {INBOX: []})
    s = rd.s
    album = [message(1, 7), message(2, 7)]
    await rd.ingest(INBOX, album, False)
    for row in s.flow.batch():
        s.flow.downloaded(row, f"{row['id']:064x}")
    p = s.post(row["post"])
    assert not s.predict(p["id"], "model", [0.1, 0.1], ["-", "-"])
    assert not s.reviewed() and not s.flow.evaluation()
    assert not list(publishing.archive(s))
    rep = Replica(tmp_path / "pc", {})
    with rep.db:
        rep.db.execute("INSERT INTO posts VALUES(?,?,?)", (1, p["id"], dump(p)))
    posts = rep.snapshot()
    assert posts[0]["review"] == p["review"]
    features = {it["key"]: np.array([1.0, 0.0]) for it in p["items"]}
    _, labels, weights = samples(posts, features, "photo")
    assert labels == [1, 1] and sum(weights) == pytest.approx(1.15)
    assert train_series(posts, features) == 0.82
    # A real negative pair distinguishes a positive album from absent series data.
    negative = {
        "review": {"groups": ["-", "-"]},
        "items": [{"key": "a"}, {"key": "b"}],
    }
    features.update(a=np.array([1.0, 0.0]), b=np.array([0.6, 0.8]))
    assert train_series([*posts, negative], features) == 0.61
    rep.db.close()


@pytest.mark.parametrize("action", ["yes", "no", "publish"])
def test_publication_decisions_do_not_change_training(tmp_path, action):
    s = Store(tmp_path, [23, -1001, -1002])
    s.sources([INBOX], 0, {INBOX})
    with s.db:
        s.put("inbox", {"source": INBOX})
        s.put("mode", "review")
    media = items(2)
    s.add("p", INBOX, 123, False, media, "private", [{"type": "url"}])
    post = s.post("p")
    assert post["caption"] == "" and post["entities"] == []
    payload = {"origin": "inbox", "route": s.route, "epoch": 0}
    if action == "publish":
        payload["draft"] = [media[0]["key"]]
    with s.db:
        s.db.execute(
            """INSERT INTO offers(id,post,items,state,control,payload)
               VALUES('o','p',?,'pending',5,?)""", (dump(media), dump(payload)),
        )
    assert s.compose("o", 5, action, "0") is None
    assert s.post("p")["review"] == post["review"]
    assert not s.db.execute("SELECT 1 FROM events WHERE kind='telegram'").fetchone()
    row = s.db.execute("SELECT state,vote FROM offers").fetchone()
    assert tuple(row) == (("rejected", -1) if action == "no" else ("approved", 1))
    data = s.db.execute("SELECT data FROM events WHERE kind='publication'").fetchone()[0]
    assert json.loads(data)["vote"] == row["vote"]


def test_sender_budgets_the_same_inbox_album_it_claims(tmp_path):
    s = Store(tmp_path, [23, -1001, -1002])
    s.sources(["-1", INBOX], 0, {"-1", INBOX})
    with s.db:
        s.put("inbox", {"source": INBOX})
        s.put("mode", "review")
        s.put("collection", "running")
    for post, source, count, stamp, origin in [
        ("ordinary", "-1", 1, 1, "archive"), ("inbox", INBOX, 3, 2, "inbox")
    ]:
        s.add(post, source, stamp, False, items(count))
        with s.db:
            s.db.execute(
                "INSERT INTO offers(id,post,items,state,payload) VALUES(?,?,?,'queued',?)",
                (post, post, dump(items(count)), dump({"origin": origin})),
            )
    pub = Publisher(s, CFG, bot=Mock())
    pub.pace.can_start_refill = Mock(return_value=False)
    assert pub.claim_next() is None
    pub.pace.can_start_refill.assert_called_once_with(4)
    pub.pace.can_start_refill.return_value = True
    assert pub.claim_next()["post"] == "inbox"
    with s.db:
        s.db.execute("UPDATE offers SET state='queued' WHERE post='inbox'")
        s.put("collection", "paused")
    assert pub.claim_next()["post"] == "ordinary"
    pub.pace.can_start_refill.assert_called_with(2)
