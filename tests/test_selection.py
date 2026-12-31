import pytest
from aiohttp.test_utils import TestClient, TestServer

from app import selection as sel
from app.server import make_app
from app.store import Store

from .test_flow import CFG, items


def trial(folder, *, missing=False, shadow=True, active=False):
    s = Store(folder, [23, -1001, -1002])
    s.sources(["a"], 0, {"a"})
    panel = [sel.SIG + "-abcdef012345", sel.DINO + "-abcdef012345"]
    with s.db:
        s.put("panel", panel)
        s.put("selection", {"shadow": shadow})
        if active:
            s.put("active:1", {"p": "control"})
    s.add("p", "a", s.get("sources")["a"] + 1, False, items(3), "test")
    for version in panel:
        s.predict("p", version, [0.48, 0.03, 0.05], ["A", "A", "-"])
    s.review("p", 0, [1, 1, -1], ["A", "A", "-"])
    with s.db:
        if missing:
            s.db.execute("UPDATE predictions SET blind=0 WHERE version=?", (panel[1],))
        assert s.finish_round(early=True)
    return s


def test_shadow_captures_only_closed_round_and_never_enqueues(tmp_path):
    s = trial(tmp_path)
    report = sel.status(s)
    row = report["latest"]["strategies"][sel.SIG]
    assert row["counts"]["found_photo"] == 2
    assert row["counts"]["found_video"] == row["counts"]["liked_video"] == 0
    assert row["counts"]["hits"] == 1
    assert row["counts"]["exact_albums"] == 0
    assert not report["rounds"]  # Early close is never a pilot pass.
    assert not s.db.execute("SELECT 1 FROM offers").fetchone()
    assert s.get("model") is None
    assert s.get("threshold", 70) == 70
    s.db.close()
    s = Store(tmp_path, [23, -1001, -1002])
    assert sel.status(s) == report
    with s.db:
        s.reset_learning()
    assert sel.status(s)["latest"] is None


def test_missing_blind_version_and_disabled_shadow(tmp_path):
    report = sel.status(trial(tmp_path / "missing", missing=True))["latest"]
    assert report["paired"] == 0 and report["total"] == 1
    assert sel.status(trial(tmp_path / "manual", shadow=False))["latest"] is None
    report = sel.status(trial(tmp_path / "active", active=True))["latest"]
    assert report["control"][sel.SIG]["posts"] == 1 and not report["complete"]


def test_video_is_shown_in_full_and_top_is_by_post():
    posts = {}
    for i in range(5):
        score = i / 5
        typ = "animation" if i == 0 else "photo"
        posts[str(i)] = (
            [{"kind": typ, "pos": 1}],
            [1 if i == 0 else -1],
            {sel.SIG: [score], sel.DINO: [score]},
        )
    hybrid = sel.measure(posts, sel.HYBRID, 47, 70)
    assert hybrid["counts"]["found_video"] == 1
    assert hybrid["counts"]["shown"] == 3
    assert hybrid["counts"]["manual"] == 1
    top = sel.measure(posts, sel.TOP, 46, 70)
    assert top["counts"]["shown"] == 2 and top["extras"] == ["3", "4"]
    assert top["misses"] == [{"id": "0", "positions": [1]}]


def test_calibration_skips_unsupported_groups_and_never_uses_future(monkeypatch):
    class Source:
        def get(self, key):
            return None

    def read(_, number):
        assert number < 3
        return {
            str(i): ([{"kind": "photo"}], [1 if i else -1], {sel.SIG: [i / 20]}) for i in range(11)
        }

    monkeypatch.setattr(sel, "closed_posts", read)
    assert sel.calibration(Source(), 2)[sel.SIG]["photo"]["cut"] == 5
    assert sel.calibration(Source(), 3)[sel.SIG]["photo"]["likes"] == 20


def test_pilot_requires_ten_consecutive_comparable_rounds(tmp_path):
    s = trial(tmp_path)
    report = sel.status(s)["latest"]
    with s.db:
        for i in range(1, 11):
            s.put(f"shadow:{i}", {**report, "complete": True, "round": i})
        s.put("shadow_last", 10)
        assert sel.status(s)["rounds"] == 10
        assert sel.status(s)["totals"][sel.SIG]["found_photo"] == 20
        s.put("shadow:6", {**report, "complete": False, "round": 6})
        assert sel.status(s)["rounds"] == 4
        s.put("selection", {"shadow": True, "video": 69})
        assert sel.status(s)["rounds"] == 0


@pytest.mark.asyncio
async def test_shadow_settings_guards_and_poll(tmp_path):
    s = trial(tmp_path, shadow=False)
    s.db.close()
    cfg = {**CFG}
    app = make_app(tmp_path, cfg)
    async with TestClient(TestServer(app)) as client:
        data = {
            "mode": "shadow",
            "model": "",
            "threshold": 70,
            "cuts": {**sel.DEFAULTS, "video": 70},
        }
        h = {"Authorization": "Bearer " + cfg["ui_key"]}
        assert (await client.post("/api/settings", json=data)).status == 401
        for bad in [True, 101, -1, "9"]:
            body = {**data, "cuts": {**data["cuts"], "video": bad}}
            assert (await client.post("/api/settings", json=body, headers=h)).status == 409
        assert (await client.post("/api/settings", json=data, headers=h)).status == 409
        cfg["delivery_enabled"] = True  # No actual sender is started.
        assert (await client.post("/api/settings", json=data, headers=h)).status == 200
        result = await (await client.get("/api/state", headers=h)).json()
        assert result["selection"]["config"]["shadow"]
        assert result["mode"] == "review"
        assert not result["publication"]["counts"]


async def test_active_toggle_and_explicit_short_round(tmp_path):
    s = Store(tmp_path, [23, -1001, -1002])
    item = items(1)[0]
    s.add("p", "1", 1, False, [item], "")
    with s.db:
        s.put("round", 2)
        s.put("panel", ["cpu"])
        s.put("parallel", True)
        s.put("sources", {"1": 1})
        s.put("history_done", True)
    (s.flow.preview / item["key"]).write_bytes(b"RIFF")
    s.predict("p", "cpu", [0.3], ["-"])
    s.db.close()
    cfg = {**CFG}
    h = {"Authorization": "Bearer " + cfg["ui_key"]}
    async with TestClient(TestServer(make_app(tmp_path, cfg))) as c:
        cfg["delivery_enabled"] = True
        async def submit(name, **data):
            return (await c.post("/api/" + name, headers=h, json=data)).status

        options = {"mode": "shadow", "model": "", "threshold": 70}
        assert await submit("settings", **options, active_learning=1) == 409
        assert await submit("settings", **options, active_learning=True) == 200
        assert await submit("shrink", round=2) == 409
        assert await submit("review", id="p", revision=0, round=2, groups=["-"], votes=[1]) == 200
        state = await (await c.get("/api/state", headers=h)).json()
        assert state["progress"]["can_shrink"]
        assert await submit("settings", **options, active_learning=False) == 409
        assert await submit("settings", **options, cuts={**sel.DEFAULTS, "video": 34}) == 409
        assert await submit("settings", mode="closed", threshold=70) == 200
        assert (await c.post("/api/shrink", json={"round": 2})).status == 401
        assert await submit("shrink", round=2) == 200
        assert await submit("shrink", round=2) == 409
        state = await (await c.get("/api/state", headers=h)).json()
        assert state["selection"]["latest"]["active"]
        assert state["round"] == 3
        assert state["selection"]["rounds"] == 0
