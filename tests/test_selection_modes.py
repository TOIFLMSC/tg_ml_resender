import hashlib

import pytest
from aiohttp.test_utils import TestClient, TestServer

from app import publishing, selection, selection_modes
from app.server import make_app
from app.store import Conflict, Store

from .test_flow import CFG, items
from .test_panel_controls import account as account_fixture
from .test_panel_controls import remote
from .test_selection import trial

account = account_fixture


def add(s, pid, scores, *, video=False, source="a"):
    media = [
        {**item, "key": hashlib.sha256(f"{pid}:{i}".encode()).hexdigest()}
        for i, item in enumerate(items(len(scores)))
    ]
    if video:
        media[-1]["kind"] = "video"
    s.add(pid, source, s.get("sources")[source] + 1, False, media)
    s.predict(pid, "cpu", scores, ["-"] * len(scores))
    return media


def setup(path, hybrid=True):
    s = Store(path, [23, -1001, -1002])
    s.sources(["a", "b"], 0, {"a", "b"})
    with s.db:
        s.put("panel", ["cpu"])
        s.put("model", "cpu")
        s.put("mode", "auto")
        s.put("threshold", 47)
        s.put("automation", {"hybrid": hybrid, "mini": 10, "video": 85, "diverse": True})
    return s


def test_hybrid_review_video_and_rescue_likes_only_after_round(tmp_path):
    s = setup(tmp_path)
    for i in range(10):
        add(s, str(i), [0.9, 0.2], video=True)
    add(s, "photo", [0.48, 0.46])
    s.flow.audit()
    for i in range(10):
        assert s.get(f"audit:{i}")
        s.review(str(i), 0, [-1, 1 if i == 0 else -1], ["-", "-"])
        if i != 9:
            assert len(s.preview("cpu", 47, auto=True)) == 1
    assert s.get("round") == 2
    assert selection_modes.audit_summary(s)["videos"] == 10
    batch = publishing.batch(s, 10, auto=True)
    assert [(row["post"], row["items"][0]["pos"]) for row in batch["rows"]] == [
        ("0", 2),
        ("photo", 1),
    ]
    publishing.release(s, 10, batch["tag"], auto=True)
    assert list(map(tuple, s.db.execute("SELECT state,vote FROM offers"))) == [("queued", None)] * 2
    assert not publishing.batch(s, 10, auto=True)["rows"]


def test_auto_media_thresholds_rotation_and_missed_positives(tmp_path):
    s = setup(tmp_path, False)
    add(s, "1", [0.81], video=True)
    add(s, "2", [0.87], video=True)
    add(s, "3", [0.9])
    add(s, "4", [0.49], source="b")
    rows = s.preview("cpu", 47, auto=True)
    assert [r["post"] for r in rows] == ["2", "4", "3"]
    with s.db:
        s.put("limits", {"audit_border": 100})
    s.flow.audit()
    assert s.get("audit:1") and not s.get("audit:2")
    s.review("1", 0, [1], ["-"])
    with s.db:
        s.finish_round(early=True)
    assert selection_modes.audit_summary(s)["misses"] == [{"id": "1", "positions": [1]}]


def test_single_slot_refills_turn_through_all_sources():
    rows = [{"post": source + str(i)} for i in range(8) for source in "xyz"]
    sources = {r["post"]: r["post"][0] for r in rows}
    taken = []
    for _ in range(7):
        r = next(selection_modes.rotate(rows, sources, taken[-1][0] if taken else None))
        rows.remove(r)
        taken.append(r["post"])
    assert taken == ["x0", "y0", "z0", "x1", "y1", "z1", "x2"]


@pytest.mark.parametrize("slots", [1, 10])
def test_mini_review_precedes_similar_model_pick_even_with_rotation(tmp_path, slots):
    s = setup(tmp_path)
    manual = add(s, "manual", [0.1], source="b")
    other = add(s, "model", [0.99])
    s.review("manual", 0, [1], ["-"])
    with s.db:
        assert s.finish_round(early=True)
    s.photos.link(manual[0]["key"], other[0]["key"])
    batch = publishing.batch(s, slots, auto=True)
    assert [row["post"] for row in batch["rows"]] == ["manual"]
    assert publishing.release(s, slots, batch["tag"], auto=True) == 1
    assert not publishing.batch(s, slots, auto=True)["rows"]


def test_refill_after_lower_cut_keeps_issued_album_intact(tmp_path):
    s = setup(tmp_path)
    add(s, "old", [0.91, 0.34])
    now = publishing.batch(s, 1, auto=True)
    publishing.release(s, 1, now["tag"], auto=True)
    with s.db:
        s.put("threshold", 30)
    add(s, "new", [0.4])
    batch = publishing.batch(s, 10, auto=True)
    assert [row["post"] for row in batch["rows"]] == ["new"]
    publishing.release(s, 10, batch["tag"], auto=True)
    assert not publishing.batch(s, 10, auto=True)["rows"]


async def test_hybrid_gif_without_any_model_or_panel_respects_manual_skip(tmp_path):
    s = setup(tmp_path)
    gif = {**items(1)[0], "kind": "animation"}
    with s.db:
        s.put("panel", [])
    s.add("gif", "a", s.get("sources")["a"] + 1, False, [gif])
    s.flow.audit()
    assert s.get("audit:gif") and not s.ready("gif")
    (s.flow.preview / gif["key"]).write_bytes(b"RIFF")
    assert s.ready("gif")
    s.db.close()
    headers = {"Authorization": "Bearer " + CFG["ui_key"]}
    async with TestClient(TestServer(make_app(tmp_path, {**CFG, "processing_enabled": True}))) as c:
        state = await (await c.get("/api/state", headers=headers)).json()
        assert state["current"]["id"] == "gif"
        assert (await c.post("/api/shrink", headers=headers, json={"round": 1})).status == 409
        data = {"round": 1, "id": "gif", "revision": 0, "votes": [0], "groups": ["-"]}
        assert (await c.post("/api/review", headers=headers, json=data)).status == 200
        state = await (await c.get("/api/state", headers=headers)).json()
        assert state["progress"]["can_shrink"]
        assert (await c.post("/api/shrink", headers=headers, json={"round": 1})).status == 200
        assert (await c.post("/api/shrink", headers=headers, json={"round": 1})).status == 409
    s = Store(tmp_path, [23, -1001, -1002])
    assert s.get("round") == 2
    with pytest.raises(Conflict):
        s.batch("cpu", 47)
    assert not s.preview("cpu", 47, auto=True)


async def test_legacy_close_does_not_skip_waiting_hybrid_cards(tmp_path):
    s = setup(tmp_path)
    for i in ("1", "2"):
        gif = {**items(1)[0], "key": i * 64, "kind": "animation"}
        s.add(i, "a", s.get("sources")["a"] + 1, False, [gif])
        (s.flow.preview / gif["key"]).write_bytes(b"RIFF")
    s.flow.audit()
    s.review("1", 0, [1], ["-"])
    s.db.close()
    headers = {"Authorization": "Bearer " + CFG["ui_key"]}
    async with TestClient(TestServer(make_app(tmp_path, CFG))) as c:
        for path in ("close", "shrink"):
            r = await c.post("/api/" + path, headers=headers, json={"round": 1})
            assert r.status == 409
        state = await (await c.get("/api/state", headers=headers)).json()
        assert state["round"] == 1 and state["current"]["id"] == "2"


def test_shadow_blocks_old_tag_and_skipped_attachment(tmp_path):
    s = setup(tmp_path)
    add(s, "1", [0.94])
    s.review("1", 0, [0], ["-"])
    with s.db:
        s.finish_round(early=True)
        s.put("mode", "review")
    before = s.batch("cpu", 70)
    assert before["rows"]
    with s.db:
        s.put("selection", {"shadow": True})
    with pytest.raises(Conflict):
        s.batch("cpu", 70)
    with pytest.raises(Conflict):
        s.release("cpu", 70, before["tag"])
    assert not publishing.batch(s, 10)["rows"]
    assert not s.db.execute("SELECT 1 FROM offers").fetchone()


async def test_auto_options_previous_version_and_guards(tmp_path):
    s = trial(tmp_path, shadow=False)
    one, two = s.get("panel:1")
    s.db.close()
    cfg = {**CFG}
    async with TestClient(TestServer(make_app(tmp_path, cfg))) as client:
        cfg["delivery_enabled"] = True
        headers = {"Authorization": "Bearer " + cfg["ui_key"]}

        async def change(model, mode="hybrid", size=15):
            data = {
                "model": model,
                "mode": mode,
                "threshold": 47,
                "automation": {"mini": size, "video": 70, "diverse": True},
            }
            return (await client.post("/api/settings", json=data, headers=headers)).status

        for invalid in (9, 21, True, "12"):
            assert await change(one, size=invalid) == 409
        assert await change(one) == 200
        old = {"mode": "auto", "model": one, "threshold": 47}
        assert (await client.post("/api/settings", json=old, headers=headers)).status == 409
        s = Store(tmp_path, [23, -1001, -1002])
        assert (
            s.db.execute("SELECT value FROM settings WHERE key='mode'").fetchone()[0] == '"hybrid"'
        )
        s.db.close()
        assert await change(two, "auto", 20) == 200
        state = await (await client.get("/api/state", headers=headers)).json()
        assert state["round_limit"] == 20
        prev = state["automation"]["previous"]
        assert prev["model"] == one and prev["hybrid"] and prev["mini"] == 15
        assert await change(one) == 200
        assert not state["publication"]["counts"]


def test_ranked_pool_not_control_or_calibration(tmp_path):
    s = trial(tmp_path)
    with s.db:
        s.put("ranked:0", {"p": 0})
        report = selection.capture(s, 1)
    assert report["dependent"] == 1
    assert not report["complete"] and not report["calibration"]
    assert s.metrics(latest=True) and not s.metrics()


@pytest.mark.parametrize("sample", ["active", "audit"])
async def test_targeted_round_is_not_auto_admission(tmp_path, sample):
    s = trial(tmp_path, shadow=False, active=sample == "active")
    if sample == "audit":
        with s.db:
            s.put("audit_round:1", {"epoch": 0, "model": "v"})
    version = s.get("panel:1")[0]
    assert s.metrics(latest=True) and not s.metrics()
    s.db.close()
    headers = {"Authorization": "Bearer " + CFG["ui_key"]}
    cfg = {**CFG}
    async with TestClient(TestServer(make_app(tmp_path, cfg))) as c:
        cfg["delivery_enabled"] = True
        state = await (await c.get("/api/state", headers=headers)).json()
        assert state["last_result"]["summary"]["sample"] == sample
        data = {"mode": "auto", "model": version, "threshold": 47}
        assert (await c.post("/api/settings", headers=headers, json=data)).status == 409


@pytest.mark.parametrize("rights", ["basic", "collection"])
async def test_public_shrink_via_existing_caddy_route(monkeypatch, tmp_path, account, rights):
    async with remote(monkeypatch, tmp_path, account, rights) as (post, _, _, conn):
        s = conn.s
        with s.db:
            s.put("mode", "auto")
            s.put("automation", {"mini": 15, "video": 70, "diverse": False, "hybrid": False})
        add(s, "audited", [0.3])
        s.review("audited", 0, [1], ["-"])
        data = {"op": "shrink", "round": 2}
        if rights == "basic":
            await post("control", data, 403)
            assert s.get("round") == 2
        else:
            await post("control", data)
            assert s.get("round") == 3 and s.get("last_audit") == 2
            await post("control", data, 409)


async def test_legacy_auto_audit_only_can_pause_but_not_resume(tmp_path):
    s = trial(tmp_path, shadow=False)
    version = s.get("panel:1")[0]
    with s.db:
        s.put("mode", "auto")
        s.put("model", version)
        s.put("audit:p", True)
    add(s, "second", [0.1])
    s.review("second", 0, [1], ["-"])
    cfg = {**CFG}
    headers = {"Authorization": "Bearer " + CFG["ui_key"]}
    schedule = publishing.config(s)
    s.db.close()
    async with TestClient(TestServer(make_app(tmp_path, cfg))) as c:
        cfg["delivery_enabled"] = True
        data = {
            "mode": "auto",
            "model": version,
            "threshold": 70,
            "publication": {**schedule, "pause": True},
        }
        assert (await c.post("/api/settings", headers=headers, json=data)).status == 200
        assert (
            await c.post("/api/settings", headers=headers, json={**data, "threshold": 30})
        ).status == 409
        data["publication"]["pause"] = False
        assert (await c.post("/api/settings", headers=headers, json=data)).status == 409
        state = await (await c.get("/api/state", headers=headers)).json()
        assert state["publication"]["config"]["pause"]
        assert state["reviewed"] == 1 and state["model"] == version


async def test_active_sync_updates_owner_deck_without_another_worker_poll(tmp_path):
    s = setup(tmp_path)
    with s.db:
        s.put("mode", "review")
        s.put("parallel", True)
        s.put("active_learning", True)
    item = items(1)[0]
    s.add("p", "a", s.get("sources")["a"] + 1, False, [item])
    (s.flow.preview / item["key"]).write_bytes(b"RIFF")
    s.db.close()
    async with TestClient(TestServer(make_app(tmp_path, {**CFG, "processing_enabled": True}))) as c:
        h = {"Authorization": "Bearer " + CFG["worker_key"]}
        data = {"round": 1, "epoch": 0, "parallel": 1}
        assert (await c.post("/api/worker/sync", headers=h, json=data)).status == 200
        pred = {"post": "p", "version": "cpu", "scores": [0.9], "groups": ["-"]}
        data["predictions"] = [pred]
        assert (await c.post("/api/worker/sync", headers=h, json=data)).status == 200
        h = {"Authorization": "Bearer " + CFG["ui_key"]}
        state = await (await c.get("/api/state", headers=h)).json()
        assert state["current"]["id"] == "p"
