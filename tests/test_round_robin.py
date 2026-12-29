from collections import Counter
from unittest.mock import AsyncMock

from aiohttp.test_utils import TestClient, TestServer

from app.flow import GB
from app.server import make_app
from app.store import Store

from .test_flow import CFG, items
from .test_source_modes import HEADERS, message, reader


def setup(tmp_path, pages):
    s = Store(tmp_path)
    s.sources(list(pages), 0, set(pages), "date", "2026-07-16")
    s.flow.control("running", {})
    return make_reader(s, pages)


def make_reader(s, pages):
    rd = reader(s)
    rd.allowed = set(pages)

    async def fetch(peer, *, limit, min_id=0, **kw):
        page = pages[str(peer)]
        if isinstance(page, Exception):
            raise page
        return [m for m in page if m.id > min_id][:limit]

    rd.client.get_messages = AsyncMock(side_effect=fetch)
    return rd


def order(s):
    return [
        r[0]
        for r in s.db.execute(
            "SELECT source FROM parts WHERE history=0 AND stage!='oversize' GROUP BY post ORDER BY MIN(id)"
        )
    ]


async def test_three_channels_round_and_restarts(tmp_path, monkeypatch):
    pages = {
        src: [message(i, size=600_000_000) for i in range(1, 60)] for src in ("-1", "-2", "-3")
    }
    rd = setup(tmp_path, pages)
    s = rd.s
    await rd.collect_sources()
    cycle = list(pages) * 20
    assert order(s) == cycle[:50]
    assert Counter(order(s)) == {"-1": 17, "-2": 17, "-3": 16}
    assert rd.client.get_messages.await_count == 3
    assert s.flow.round_room() == 0
    assert set(s.flow.pending_posts()) == {r[0] for r in s.db.execute("SELECT post FROM parts")}
    monkeypatch.setattr("app.flow.Flow.space", lambda self: (0, 100 * GB, 10 * GB))
    for start in (0, 5):
        batch = s.flow.batch()
        assert [r["source"] for r in batch] == cycle[start : start + 5]
        for r in batch:
            s.flow.downloaded(r, f"{r['id']:064x}")
    with s.db:
        s.db.execute("UPDATE posts SET review='{}',round=1")
        s.put("round", 2)
    s.db.close()
    s = Store(tmp_path)
    rd = make_reader(s, pages)
    await rd.collect_sources()
    assert order(s) == cycle[:60]
    assert s.get("cursor:-3") == 20


async def test_empty_failed_and_skipped_do_not_consume_turn(tmp_path, monkeypatch):
    monkeypatch.setattr("app.telegram.monotonic", lambda: 0)
    text = message(1)
    text.photo = text.gif = text.video = None
    pages = {
        "-1": [text, message(2, size=0), message(3, 77), message(4, 77), message(5)],
        "-2": OSError("offline"),
        "-3": [],
        "-4": [message(1), message(2), message(3)],
    }
    rd = setup(tmp_path, pages)
    await rd.collect_sources()
    assert order(rd.s) == ["-1", "-4", "-1", "-4", "-4"]
    assert rd.s.get("issue:-2") == "OSError"
    assert rd.s.flow.round_room() == 45
    assert rd.s.get("cursor:-1") == 5
    pages["-3"] = [message(1)]
    pages["-2"] = [message(1)]
    monkeypatch.setattr("app.telegram.monotonic", lambda: 200)
    await rd.collect_sources()
    assert order(rd.s)[-2:] == ["-2", "-3"]
    assert rd.s.get("issue:-2") is None


async def test_full_page_does_not_cut_album_or_drop_a_channel(tmp_path):
    pages = {
        "-1": [message(i, (i - 1) // 10 + 1) for i in range(1, 261)],
        "-2": [message(i) for i in range(1, 31)],
    }
    rd = setup(tmp_path, pages)
    await rd.collect_sources()
    assert order(rd.s) == list(pages) * 25
    assert rd.s.get("cursor:-1") == 250
    assert rd.s.db.execute("SELECT count(*) FROM parts WHERE source='-1'").fetchone()[0] == 250


async def test_review_rotates_after_save_only(tmp_path):
    s = Store(tmp_path)
    for i in range(6):
        post = str(i)
        s.add(post, "-1" if i < 3 else "-2", i + 1, False, [{**items(1)[0], "key": f"{i:064x}"}])
        if i != 3:
            s.predict(post, "cpu", [0.8], ["-"])
    s.db.close()
    async with TestClient(TestServer(make_app(tmp_path, CFG)), headers=HEADERS) as c:
        order = ["0", "4", "1", "5", "2"]
        for i, expected in enumerate(order):
            full = await (await c.get("/api/state")).json()
            quick = await (await c.get("/api/state?scope=round")).json()
            fields = ("round", "panel", "reviewed", "round_limit", "current", "upcoming", "total")
            assert quick == {k: full[k] for k in fields}
            assert quick["current"]["id"] == expected
            assert [p["id"] for p in quick["upcoming"]] == order[i + 1 :]
            assert all("scores" not in p for p in quick["upcoming"])
            vote = {"id": expected, "revision": 0, "round": 1, "votes": [1], "groups": ["-"]}
            response = await c.post("/api/review", json=vote)
            assert response.status == 200
            fresh = (await response.json())["review_state"]
            assert fresh == await (await c.get("/api/state?scope=round")).json()


async def test_channel_removed_during_fetch(tmp_path):
    pages = {"-1": [message(1)], "-2": [message(1)]}
    rd = setup(tmp_path, pages)

    async def changed(*args, **kw):
        rd.s.sources(["-2"], 1, set(pages))
        return [message(1)]

    rd.client.get_messages.side_effect = changed
    await rd.collect_sources()
    assert order(rd.s) == []
    assert rd.s.get("cursor:-1") is None


async def test_preexisting_download_backlog_and_large_album(tmp_path, monkeypatch):
    # Before round robin was enabled, A could occupy the whole 150-row SQL window.
    pages = {
        "-1": [message(i, size=10) for i in range(1, 161)],
        "-2": [message(i, 44, size=2 * GB) for i in range(1, 11)] + [message(11)],
        "-3": [message(1), message(2)],
    }
    rd = setup(tmp_path, pages)
    s = rd.s
    monkeypatch.setattr("app.flow.Flow.space", lambda self: (0, 100 * GB, 10 * GB))
    for src, entries in pages.items():
        if src == "-2":
            await rd.ingest(src, entries[:10], False)
            await rd.ingest(src, entries[10:], False)
        else:
            for m in entries:
                await rd.ingest(src, [m], False)
    batches = []
    for _ in range(3):
        rows = s.flow.batch()
        assert sum(r["size"] for r in rows) <= 10 * GB
        assert len({r["post"] for r in rows}) <= 15
        batches.append([(r["source"], r["slot"]) for r in rows])
        for r in rows:
            s.flow.downloaded(r, f"{r['id']:064x}")
        s.db.close()
        s = Store(tmp_path)
    assert batches[0] == [("-1", 1)] + [("-2", i) for i in range(1, 5)]
    assert batches[1] == [("-2", i) for i in range(5, 9)]
    assert batches[2][:5] == [("-2", 9), ("-2", 10), ("-3", 1), ("-1", 1), ("-2", 1)]


async def test_twenty_channels_and_pause(tmp_path, monkeypatch):
    pages = {str(-100 - i): [message(n, size=600_000_000) for n in range(1, 5)] for i in range(20)}
    rd = setup(tmp_path, pages)
    s = rd.s
    monkeypatch.setattr("app.flow.Flow.space", lambda self: (0, 100 * GB, 10 * GB))
    fetch = rd.client.get_messages.side_effect

    async def pause(peer, **kw):
        if peer == -107:
            s.flow.control("paused", {})
        return await fetch(peer, **kw)

    rd.client.get_messages.side_effect = pause
    await rd.collect_sources()
    assert order(s) == list(pages)[:7]
    s.flow.control("running", {})
    rd = make_reader(s, pages)
    await rd.collect_sources()
    assert order(s) == (list(pages) * 3)[:50]
    served = []
    for _ in range(4):
        batch = s.flow.batch()
        assert len(batch) == 5
        for r in batch:
            served.append(r["source"])
            s.flow.downloaded(r, f"{r['id']:064x}")
    assert served == list(pages)


async def test_removed_anchor_and_new_channel(tmp_path, monkeypatch):
    pages = {src: [message(i) for i in range(1, 5)] for src in ("-1", "-2", "-4")}
    rd = setup(tmp_path, pages)
    s = rd.s
    s.flow.control("limits", {"values": {"round_posts": 2}})
    await rd.collect_sources()
    assert order(s) == ["-1", "-2"]
    pages["-3"] = [message(1)]
    rd.allowed.add("-3")
    s.sources(["-1", "-3", "-4"], 1, rd.allowed, "date", "2026-07-16")
    s.flow.control("limits", {"values": {"round_posts": 4}})

    await rd.collect_sources()
    assert order(s)[2:] == ["-3", "-4", "-1"]
    monkeypatch.setattr("app.flow.Flow.space", lambda self: (0, 100 * GB, 10 * GB))
    assert [r["source"] for r in s.flow.batch()] == ["-1", "-3", "-4", "-1"]


async def test_inventory_ends_after_last_available_post(tmp_path):
    pages = {"-1": [message(1), message(2)], "-2": [message(3), message(4)]}
    rd = setup(tmp_path, pages)
    rd.s.flow.control("inventory", {})
    await rd.collect_sources()
    await rd.collect_sources()
    assert order(rd.s) == ["-1", "-2", "-1", "-2"]
    assert rd.s.flow.round_room() == 46
    assert rd.s.flow.jobs() == []


async def test_temporarily_too_large_file_does_not_block_neighbor(tmp_path, monkeypatch):
    rd = setup(tmp_path, {"-1": [message(1, size=2 * GB)], "-2": [message(2)]})
    monkeypatch.setattr("app.flow.Flow.space", lambda self: (0, 100 * GB, 10 * GB))
    await rd.collect_sources()
    flow = rd.s.flow
    flow.control("limits", {"values": {"file": GB, "batch": GB}})
    assert [row["source"] for row in flow.batch()] == ["-2"]
    assert flow.round_room() == 49
    flow.control("limits", {"values": {"file": 2 * GB, "batch": 10 * GB}})
    assert [row["source"] for row in flow.batch()] == ["-1", "-2"]
    for row in flow.batch():
        flow.downloaded(row, f"{row['id']:064x}")
    flow.control("limits", {"values": {"file": GB, "batch": GB}})
    assert flow.round_room() == 49
    assert [j["size"] for j in flow.jobs()] == [10]
    flow.control("limits", {"values": {"file": 2 * GB, "batch": 10 * GB}})
    assert flow.round_room() == 48


async def test_empty_full_page_keeps_its_place(tmp_path):
    texts = [message(i) for i in range(1, 111)]
    for m in texts:
        m.photo = m.video = m.gif = None
    pages = {"-1": texts + [message(111)], "-2": [message(i) for i in range(1, 61)]}
    rd = setup(tmp_path, pages)
    await rd.collect_sources()
    assert order(rd.s)[:2] == ["-2", "-1"]
    assert rd.s.get("cursor:-1") == 111
    assert rd.s.flow.round_room() == 0


async def test_same_second_transfers_follow_downloads(tmp_path, monkeypatch):
    pages = {src: [message(i) for i in range(1, 8)] for src in ("-1", "-2")}
    rd = setup(tmp_path, pages)
    monkeypatch.setattr("app.flow.Flow.space", lambda self: (0, 100 * GB, 10 * GB))
    monkeypatch.setattr("app.flow.now", lambda: 123456)
    s = rd.s
    for src, rows in pages.items():
        for m in rows:
            await rd.ingest(src, [m], False)
    rows = s.flow.batch()
    assert [r["source"] for r in rows] == list(pages) * 7
    for r in rows:
        s.flow.downloaded(r, f"{r['id']:064x}")
    s.db.close()
    assert [j["id"] for j in Store(tmp_path).flow.jobs()] == [r["id"] for r in rows]


async def test_waiting_summary_tracks_only_closed_labels_and_eligible_posts(tmp_path):
    import time

    s = Store(tmp_path)
    s.flow.control("limits", {"values": {"round_posts": 2, "fit_every": 2}})
    for i in range(5):
        s.add(str(i), "-1", i + 1, False, [{**items(1)[0], "key": f"{i:064x}"}])
    s.predict("0", "old", [0.8], ["-"])
    s.review("0", 0, [1], ["-"])
    s.predict("1", "old", [0.1], ["-"])
    s.review("1", 0, [0], ["-"])
    s.predict("2", "old", [0.9], ["-"])
    s.predict("3", "new", [0.8], ["-"])
    stamp = int(time.time())
    with s.db:
        assert s.get("round") == 2
        s.put("collection", "running")
        s.put("worker", stamp)
        s.put("pc_reported", stamp)
        s.put(
            "pc_status",
            {
                "recipes": ["a", "b"],
                "versions": [
                    {"recipe": "a", "version": "new", "labels": 2, "complete": 1},
                    {"recipe": "b", "version": "old", "labels": 0, "complete": 1},
                ],
                "waits": {
                    "foo": {"reason": "cpu", "retry": stamp + 60},
                    "stale": {"reason": "vram", "retry": stamp - 5},
                },
            },
        )
    s.db.close()
    cfg = {**CFG, "collection_allowed": True}
    async with TestClient(TestServer(make_app(tmp_path, cfg)), headers=HEADERS) as c:
        for url in ["/api/state", "/api/state?scope=round"]:
            data = await (await c.get(url)).json()
            assert data["current"] is None
            w = data["waiting"]
            assert w["previous"] == {"round": 1, "posts": 2, "yes": 1, "no": 0, "skip": 1}
            assert (w["models"], w["trained"], w["labels"]) == (2, 1, 2)
            assert (w["queued"], w["scored"]) == (2, 1)
            assert w["online"] and w["reported"] and w["reasons"] == ["cpu"]
            assert "versions" not in w and "scores" not in w

    s = Store(tmp_path)
    s.flow.control("limits", {"values": {"fit_every": 25}})
    s.db.close()
    async with TestClient(TestServer(make_app(tmp_path, cfg)), headers=HEADERS) as c:
        w = (await (await c.get("/api/state?scope=round")).json())["waiting"]
        assert (w["trained"], w["reused"], w["scored"]) == (1, 1, 2)

    s = Store(tmp_path)
    with s.db:
        s.reset_learning()
    s.db.close()
    async with TestClient(TestServer(make_app(tmp_path, cfg)), headers=HEADERS) as c:
        w = (await (await c.get("/api/state?scope=round")).json())["waiting"]
        assert (w["trained"], w["reused"], w["scored"]) == (0, 0, 0)


async def test_prefetch_window_is_bounded_and_rotates_ready_posts(tmp_path):
    s = Store(tmp_path)
    for i in range(26):
        post = str(i)
        s.add(post, str(i % 2), i, False, [{**items(1)[0], "key": f"{i:064x}"}])
        if i != 2:
            s.predict(post, "cpu", [0.8], ["-"])
    s.db.close()
    async with TestClient(TestServer(make_app(tmp_path, CFG)), headers=HEADERS) as c:
        state = await (await c.get("/api/state?scope=round")).json()
        assert state["current"]["id"] == "0"
        assert [int(p["id"]) for p in state["upcoming"]] == [
            x for i in range(8) for x in (2 * i + 1, 2 * i + 4)
        ]


async def test_prefetch_bounded_and_read_only(tmp_path):
    s = Store(tmp_path)
    s.flow.control("limits", {"values": {"round_posts": 2}})
    for i in range(4):
        s.add(str(i), "-1", i, False, [{**items(1)[0], "key": f"{i:064x}"}])
        s.predict(str(i), "cpu", [0.8], ["-"])
    key = f"{1:064x}"
    with s.db:
        s.db.execute(
            """INSERT INTO parts(post,history,slot,key,stage,tries,retry)
                      VALUES('1',0,1,?,'completed',3,123)""",
            (key,),
        )
    s.db.close()
    async with TestClient(TestServer(make_app(tmp_path, CFG)), headers=HEADERS) as c:
        quick = await (await c.get("/api/state?scope=round")).json()
        assert [p["id"] for p in quick["upcoming"]] == ["1"]
        assert (await c.get(f"/api/media/{key}?warm=1")).status == 404
    s = Store(tmp_path)
    assert tuple(s.db.execute("SELECT stage,tries,retry FROM parts").fetchone()) == (
        "completed",
        3,
        123,
    )
    s.db.close()
