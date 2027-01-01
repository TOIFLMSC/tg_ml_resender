"""Integration checks for filtering cards without rewriting Telegram originals."""

import json

import pytest
from aiohttp.test_utils import TestClient, TestServer

from app import dedup, parallel, publishing, selection_quality, target_history
from app.server import make_app
from app.store import Store

from .test_flow import CFG, items

UI = {"Authorization": "Bearer " + CFG["ui_key"]}
WORKER = {"Authorization": "Bearer " + CFG["worker_key"]}


def prepare(path):
    s = Store(path, [23, -1001, -1002])
    with s.db:
        s.put("sources", {"1": 1})
        s.put("history_done", True)
        s.put("panel", ["cpu"])
        s.put("parallel", True)
        s.put("mode", "review")
        s.put("limits", {"round_posts": 1})
    return s


def add(s, name, *media):
    s.add(name, "1", 10, False, [dict(it, transfer=1) for it in media])
    for it in media:
        (s.flow.preview / it["key"]).write_bytes(b"RIFF")


def link(s, a, b):
    with s.db:
        s.db.execute("INSERT INTO photo_pairs_v1 VALUES(?,?)", (a["key"], b["key"]))
    s.photos.link(a["key"], b["key"])


def published(s, media):
    with s.db:
        s.db.execute(target_history.SCHEMA)
        s.db.execute("""INSERT INTO target_media(owner,target,message,media,key,state)
                        VALUES(23,-1002,1,2,?,'indexed')""", (media["key"],))


def test_direct_matches_only_and_fresh_album_members(tmp_path):
    s = prepare(tmp_path)
    a, b, _, c, d = items(5)
    s.add("history", "channel", 1, True, [a])
    link(s, a, b)
    link(s, b, c)
    add(s, "old", b)
    add(s, "mixed", b, c, d)
    with s.db:
        parallel.refresh(s)
    assert s.get("lineup") == ["mixed"]
    assert "old" in s.get("duplicates")
    assert dedup.visible(s, [b, c, d], dedup.review_used(s)) == [1, 2]
    assert "old" not in s.flow.pending_posts()


async def test_motion_pair_reaches_review_and_archive_after_restart(tmp_path, monkeypatch):
    from app import video_dedup

    from .test_video_dedup import descriptor

    s = prepare(tmp_path)
    a, b = items(2)
    a["kind"], b["kind"] = "animation", "video"
    s.add("history", "channel", 1, True, [a])
    add(s, "copy", b)
    monkeypatch.setattr(video_dedup, "describe", lambda _: descriptor())
    for it in (a, b):
        assert await dedup.index_media(s, it["key"], it["kind"], tmp_path)
    s.db.close()
    s = Store(tmp_path, [23, -1001, -1002])
    assert b["key"] in s.reserved_keys()
    assert "copy" in parallel.window(s)[2]
    status = publishing.status(s)
    assert status["video_index"]["pairs"] == 1
    assert status["photo_index"]["pairs"] == 0


@pytest.mark.parametrize("exact", [False, True])
async def test_partial_album_review_keeps_positions_and_closes_round(tmp_path, exact):
    s = prepare(tmp_path)
    a, b, _, c, d = items(5)
    s.add("old", "channel", 1, True, [a])
    link(s, a, b)
    add(s, "album", c, a if exact else b, d)
    with s.db:
        parallel.refresh(s)
    s.db.close()
    async with TestClient(TestServer(make_app(tmp_path, {**CFG, "processing_enabled": True}))) as client:
        state = await (await client.get("/api/state", headers=UI)).json()
        card = state["current"]
        assert [i["key"] for i in card["items"]] == [c["key"], d["key"]]
        data = {"round": 1, "id": "album", "revision": card["revision"], "votes": [1, -1], "groups": ["A", "A"]}
        assert (await client.post("/api/review", headers=UI, json=dict(data, revision=0))).status == 409
        assert (await client.post("/api/review", headers=UI, json=data)).status == 200
        pred = {"post": "album", "scores": [.8, .99, .1], "groups": ["A"] * 3, "version": "cpu"}
        body = {"round": 1, "epoch": 0, "parallel": 1, "predictions": [pred]}
        res = await client.post("/api/worker/sync", headers=WORKER, json=body)
        assert res.status == 200
        assert len((await res.json())["visual_pairs"]) == 1
        body.pop("predictions")
        res = await client.post("/api/worker/sync", headers=WORKER, json=body)
        archived = await res.json()
        assert archived["round"] == 2
        # The legacy PC recognises "?" as the only unknown series label.
        event = next(e for e in archived["events"] if e["kind"] == "review")
        assert json.loads(event["data"])["groups"] == ["A", "?", "A"]
        saved = next(p for p in archived["posts"] if p["id"] == "album")
        assert saved["review"]["groups"] == ["A", "?", "A"]
    s = Store(tmp_path, [23, -1001, -1002])
    assert s.get("round") == 2
    row = s.post("album")
    assert len(row["items"]) == 3 and row["review"]["votes"] == [1, 0, -1]
    assert row["review"]["hidden"] == [1]
    assert row["review"]["groups"] == ["A", "-", "A"]
    assert len(s.metrics()["cpu"]) == 2
    drift = selection_quality.status(s)["drift"]
    assert drift[0]["recent"] == {"rounds": [1], "hits": 1, "likes": 1, "recall_pct": 100}
    assert [i["key"] for r in publishing.archive(s) for i in r["items"]] == [c["key"]]


async def test_target_update_invalidates_open_card_without_a_vote(tmp_path):
    s = prepare(tmp_path)
    a, b = items(2)
    add(s, "p", a)
    link(s, a, b)
    with s.db:
        parallel.refresh(s)
    s.db.close()
    async with TestClient(TestServer(make_app(tmp_path, CFG))) as client:
        card = (await (await client.get("/api/state", headers=UI)).json())["current"]
        writer = Store(tmp_path, [23, -1001, -1002])
        published(writer, b)
        writer.db.close()
        vote = {"round": 1, "id": "p", "revision": card["revision"], "votes": [1], "groups": ["-"]}
        assert (await client.post("/api/review", headers=UI, json=vote)).status == 409
        state = await (await client.get("/api/state", headers=UI)).json()
        assert not state["reviewed"] and not state["current"]


@pytest.mark.parametrize("exact", [False, True])
def test_target_update_removes_approved_duplicate_without_changing_vote(tmp_path, exact):
    s = prepare(tmp_path)
    a, b = items(2)
    add(s, "p", a)
    s.review("p", 0, [1], ["-"])
    with s.db:
        s.put("round", 2)
    batch = publishing.batch(s, 1)
    publishing.release(s, 1, batch["tag"])
    with s.db:
        s.db.execute("UPDATE offers SET state='approved',vote=1")
    if not exact:
        link(s, a, b)
    published(s, a if exact else b)
    assert a["key"] in s.reserved_keys(s.db.execute("SELECT id FROM offers").fetchone()[0])
    dedup.reconcile(s)
    row = s.db.execute("SELECT * FROM offers").fetchone()
    assert row["state"] == "duplicate" and row["vote"] == 1
    assert json.loads(row["items"])[0]["key"] == a["key"]
    assert not publishing.due(s)


async def test_review_only_supported_positions_and_sealed_mask(tmp_path):
    s = prepare(tmp_path)
    photo, _, video = items(3)
    published(s, video)
    add(s, "mixed", photo, video)
    with s.db:
        s.put("supports", ["photo"])
        s.db.execute("INSERT INTO parts(post,slot,key,stage) VALUES('mixed',2,?,'failed')",
                     (video["key"],))
        parallel.refresh(s)
    assert not s.get("lineup")
    s.db.close()
    async with TestClient(TestServer(make_app(tmp_path, CFG))) as client:
        req = {"round": 1, "epoch": 0, "parallel": 1, "masked_review": 1}

        async def sync(**payload):
            return await client.post("/api/worker/sync", headers=WORKER, json=req | payload)

        assert (await (await sync()).json())["work_hidden"] == {"mixed": [1]}
        state = await (await client.get("/api/state", headers=UI)).json()
        card = state["current"]
        assert [item["key"] for item in card["items"]] == [photo["key"]]
        vote = {"round": 1, "id": "mixed", "revision": card["revision"], "votes": [1], "groups": ["-"]}
        assert (await client.post("/api/review", headers=UI, json=vote)).status == 200
        assert (await (await sync()).json())["work_hidden"] == {"mixed": [1]}
        pred = {"post": "mixed", "version": "cpu", "scores": [.91, 0], "groups": ["-", "?"], "masked": [1]}
        assert (await sync(predictions=[dict(pred, masked=[0])])).status == 409
        assert (await sync(predictions=[pred])).status == 200
        assert (await (await sync()).json())["round"] == 2


def test_failed_visible_position_still_blocks_review(tmp_path):
    s = prepare(tmp_path)
    photo, _, video = items(3)
    published(s, video)
    add(s, "mixed", photo, video)
    with s.db:
        s.put("masked_review", True)
        s.db.execute("INSERT INTO parts(post,slot,key,stage) VALUES('mixed',1,?,'failed')",
                     (photo["key"],))
        parallel.refresh(s)
    assert not s.get("lineup")
    assert not parallel.jobs(s)


def test_revealed_position_requests_real_forecast(tmp_path):
    s = prepare(tmp_path)
    a, b, _, c = items(4)
    link(s, a, b)
    link(s, a, c)
    add(s, "album", a, b)
    with s.db:
        s.put("masked_review", True)
        parallel.refresh(s)
        assert parallel.work_hidden(s, parallel.jobs(s)) == {"album": [1]}
        assert s.record_prediction("album", "cpu", [.9, 0], ["-", "?"], [1])
        assert s.ready("album")
    published(s, c)
    with s.db:
        parallel.refresh(s)
    assert not s.ready("album")
    assert parallel.work_hidden(s, parallel.jobs(s)) == {"album": [0]}
    assert s.predict("album", "cpu", [.9, .8], ["A", "A"])
    assert s.ready("album")


@pytest.mark.parametrize("before_start", [False, True])
async def test_unavailable_newly_visible_member_cannot_seal_vote(tmp_path, before_start):
    s = prepare(tmp_path)
    a, b, _, c = items(4)
    link(s, a, b)
    link(s, a, c)
    add(s, "album", a, b)
    with s.db:
        s.put("masked_review", True)
        s.db.execute("INSERT INTO parts(post,slot,key,stage) VALUES('album',2,?,'failed')",
                     (b["key"],))
        parallel.refresh(s)
        assert s.get("lineup") == ["album"]
        assert s.record_prediction("album", "cpu", [.9, 0], ["-", "?"], [1])
    revision = dedup.card_revision(s.post("album"), [1])
    if before_start:
        published(s, c)
    s.db.close()
    async with TestClient(TestServer(make_app(tmp_path, CFG))) as client:
        state = await (await client.get("/api/state", headers=UI)).json()
        if before_start:
            assert not state["current"]
        else:
            assert state["current"]["items"][0]["key"] == a["key"]
            writer = Store(tmp_path, [23, -1001, -1002])
            published(writer, c)
            writer.db.close()
        vote = {"round": 1, "id": "album", "revision": revision, "votes": [1], "groups": ["-"]}
        assert (await client.post("/api/review", headers=UI, json=vote)).status == 409
        state = await (await client.get("/api/state", headers=UI)).json()
        assert not state["reviewed"] and not state["current"]


async def test_transient_video_failure_retries_after_restart(tmp_path, monkeypatch):
    from app import video_dedup

    from .test_video_dedup import descriptor

    s = prepare(tmp_path)
    clip = items(3)[2]
    add(s, "clip", clip)
    now = [1000]
    monkeypatch.setattr(dedup.time, "time", lambda: now[0])
    key = clip["key"]

    def missing(_):
        raise FileNotFoundError("ffmpeg")

    monkeypatch.setattr(video_dedup, "describe", missing)
    assert await dedup.index_media(s, key, "video", tmp_path) is None
    s.db.close()
    s = Store(tmp_path, [23, -1001, -1002])
    assert not list(dedup.unindexed_clips(s))
    now[0] += 3600
    assert len(list(dedup.unindexed_clips(s))) == 1
    monkeypatch.setattr(video_dedup, "describe", lambda _: descriptor())
    assert await dedup.index_media(s, key, "video", tmp_path)
    assert not list(dedup.unindexed_clips(s))
