"""Only synthetic profiles and SQLite. The public server is isolated from all service tasks."""
import asyncio
import hashlib
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp.test_utils import TestClient, TestServer
from aiohttp.web_request import BaseRequest
from PIL import Image

from app import publishing, web_access
from app.connection import TelegramConnection
from app.server import make_app
from app.web_owner import COOKIE
from tests.test_flow import CFG
from tests.test_series_delivery import setup
from tests.test_web_access import HEADERS, HOST, sign_in
from tests.test_web_access import account as account_fixture

account = account_fixture


async def test_owner_routes(monkeypatch, tmp_path, account):
    """The owner Caddy list must match the actual server routes, without private endpoints."""
    rights = "collection,telegram,delivery"
    async with remote(monkeypatch, tmp_path, account, rights) as (_, client, headers, _):
        caddy = Path("deploy/agent-web-owner.Caddyfile.example").read_text(encoding="utf-8")
        post = next(line for line in caddy.splitlines() if line.strip().startswith("path ")).split()[1:]
        routes = {r.resource.canonical for r in client.server.app.router.routes() if r.method == "POST"}
        assert set(post) == routes and len(post) == len(routes)
        for route in post:
            if route.startswith("/api/panel/"):
                assert (await client.post(route, headers=HEADERS, json={})).status == 401
        for path in ("worker/sync", "worker/media", "setup", "clip", "play", "close",
                     "training", "telegram", "pipeline", "release", "revoke-playback",
                     "vote", "callback", "publish", "panel/approve", "panel/publish"):
            assert (await client.post("/api/" + path, headers=headers, json={})).status == 404
        result = await client.get("/", headers=HEADERS)
        html = await result.read()
        original = (web_access.STATIC / "index.html").read_bytes()
        assert original[original.index(b'<div hidden id="shell"'):original.index(b"</body>")] in html
        assert b'id="key"' not in html and b"<!-- PANEL -->" not in html
        for file in ("app.js", "style.css"):
            response = await client.get("/" + file, headers=HEADERS)
            assert await response.read() == (web_access.STATIC / file).read_bytes()


@asynccontextmanager
async def remote(monkeypatch, tmp_path, account, rights):
    owner, _, _, codes = account
    monkeypatch.setenv("AGENT_WEB_HOST", HOST)
    monkeypatch.setenv("AGENT_WEB_PERMISSIONS", rights)
    monkeypatch.setattr("app.web_admin.open_owner", lambda: (owner, True))
    public = []
    original = web_access.make_public

    def capture(*args, **kw):
        public.append(original(*args, **kw))
        return public[0]

    monkeypatch.setattr(web_access, "make_public", capture)
    root = tmp_path / "service"
    db = setup(root)
    with db.db:
        db.put("catalog", {"folders": [], "channels": [
            {"id": "a", "name": "Sample", "user": "test", "folders": []},
            {"id": "b", "name": "Other", "user": "example", "folders": []},
            {"id": "-1002", "name": "Target", "user": "edginghub", "folders": []},
        ]})
        db.put("reaction_icons", [{"id": "👍"}])
    db.db.close()
    cfg = {**CFG, "delivery_enabled": True, "processing_enabled": True, "token": "synthetic",
           "qr_session": str(root / "fixture.session"), "api_id": 1, "api_hash": "fixture",
           "history_since": 1700000000}
    connections = []

    def connection(*args):
        connections.append(TelegramConnection(*args))
        return connections[0]

    monkeypatch.setattr("app.server.TelegramConnection", connection)
    private = make_app(root, cfg)
    private.cleanup_ctx.clear()
    conn = connections[0]
    async with TestClient(TestServer(public[0])) as client:
        login = await sign_in(client, codes[0])
        cookie = login.cookies[COOKIE].value
        headers = {**HEADERS, "Cookie": COOKIE + "=" + cookie,
                   "X-Agent-Window": (await login.json())["window"]}

        async def post(route, data, expected=200, h=headers):
            res = await client.post("/api/panel/" + route, headers=h, json=data)
            assert res.status == expected, (route, res.status, expected)
            return await res.json() if expected == 200 else None

        try:
            yield post, client, headers, conn
        finally:
            await conn.close()
            conn.s.db.close()


@pytest.mark.parametrize("rights", ["", "collection", "delivery", "telegram"])
async def test_rights(monkeypatch, tmp_path, account, rights):
    async with remote(monkeypatch, tmp_path, account, rights) as (post, client, headers, conn):
        state = await (await client.get("/api/state", headers=headers)).json()
        assert state["permissions"] == ([rights] if rights else [])
        assert state["can_send"] is (rights == "delivery")
        assert state["qr_enabled"] is (rights == "telegram")
        for group, names in {"collection": ["sources", "training", "control", "restore-preview"],
                             "telegram": ["telegram", "refresh"],
                             "delivery": ["settings", "inventory-reactions", "refresh-reactions",
                                          "release", "choose-reaction", "restore-offer", "cancel-send"]}.items():
            for name in names:
                if group != rights:
                    await post(name, {}, 404)
                else:
                    await post(name, {}, 401, HEADERS)
                    await post(name, {}, 403, {**headers, "Origin": "https://wrong.toinex.com"})
        for name in ("worker/sync", "worker/transfer", "setup", "action", "close"):
            await post(name, {}, 404)
        await post("pipeline", {}, 405)
        assert not conn.task


async def test_sources_and_flow(monkeypatch, tmp_path, account):
    async with remote(monkeypatch, tmp_path, account, "collection") as (post, client, headers, conn):
        db = conn.s
        rev = db.get("rev", 0)
        data = {"ids": ["a", "b"], "rev": rev, "start": "connected"}
        await post("sources", {**data, "ids": ["-1002"]}, 409)
        await post("sources", data)
        assert "b" in db.get("sources")
        await post("sources", data, 409)
        await post("training", {"ids": ["b"], "rev": 0, "dates": {"b": "2025-01-01"}})
        assert db.get("training_dates") == {"b": "2025-01-01"}
        for op in ("inventory", "running", "paused"):
            assert (await post("control", {"op": op}))["mode"] == op
        await post("control", {"op": "limits", "values": {"round_posts": 70}})
        assert db.flow.limits["round_posts"] == 70
        await post("control", {"op": "limits", "values": {"round_posts": 999}}, 409)
        await post("control", {"op": "retry", "id": 0})
        await post("control", {"op": "retrain"})
        assert db.get("train_request") == 1
        await post("control", {"op": "transfer"}, 400)
        await post("control", {"op": "retrain", "extra": True}, 400)
        assert db.get("train_request") == 1
        await client.post("/api/hide", headers=headers, json={})
        await post("control", {"op": "running"}, 401)
        assert db.flow.mode == "paused"


async def test_live_unread_requires_collection(monkeypatch, tmp_path, account):
    async with remote(monkeypatch, tmp_path, account, "collection") as (post, client, headers, conn):
        db = conn.s
        data = {"ids": ["a"], "rev": db.get("rev"), "start": "connected"}
        await post("sources", {**data, "live_unread": True})
        state = await (await client.get("/api/state", headers=headers)).json()
        assert state["live_unread"] is True
        await post("sources", {**data, "live_unread": False}, 409)
        data.update(ids=["a", "b"], rev=state["rev"], start="date", day="2025-01-01")
        await post("sources", data)
        assert db.get("live_unread") is True
        await post("sources", {**data, "rev": db.get("rev"), "live_unread": False})
        assert db.get("live_unread") is False


async def test_basic_operations(monkeypatch, tmp_path, account):
    async with remote(monkeypatch, tmp_path, account, "basic") as (post, client, headers, conn):
        db = conn.s
        data = {"ids": ["a", "b"], "rev": db.get("rev"), "start": "connected"}
        db.flow.control("running", {})
        await post("sources", data, 403)
        await post("control", {"op": "paused"})
        await post("sources", {**data, "ids": ["b"]}, 403)
        await post("sources", {**data, "start": "unread"}, 403)
        await post("sources", {**data, "live_unread": True}, 403)
        assert db.get("live_unread", False) is False
        await post("sources", data)
        assert set(db.get("sources")) == {"a", "b"}
        assert db.get("model") == "cpu" and db.get("mode") == "review"
        assert not db.get("train_request") and not db.get("training")
        assert db.flow.mode == "paused"
        for op in ("retrain", "inventory", "running"):
            await post("control", {"op": op}, 403)
        await post("control", {"op": "limits", "values": {"round_posts": 1}}, 403)
        await post("control", {"op": "retry", "id": 0}, 403)
        for name in ("telegram", "refresh", "training", "settings", "release", "choose-reaction"):
            await post(name, {}, 404)
        state = await (await client.get("/api/state", headers=headers)).json()
        assert state["permissions"] == ["basic"] and state["collection_paused"]
        assert not state["qr_enabled"] and not state["can_send"]


async def test_restore_current_preview(monkeypatch, tmp_path, account):
    from tests.test_flow import items
    async with remote(monkeypatch, tmp_path, account, "collection") as (post, client, headers, conn):
        db = conn.s
        item = {**items(1)[0], "key": "d" * 64}
        key = item["key"]
        db.add("next", "a", 1000, False, [item])
        db.predict("next", "cpu", [0.8], ["-"])
        with db.db:
            db.put("panel", ["cpu"])
            db.db.execute("INSERT INTO parts(post,slot,history,stage,key,doc) "
                          "VALUES('next',1,0,'completed',?,'{}')", (key,))
        await post("restore-preview", {"key": "e" * 64}, 404)
        assert (await client.get("/api/media/" + key, headers=headers)).status == 404
        assert db.db.execute("SELECT stage FROM parts WHERE key=?", (key,)).fetchone()[0] == "completed"
        await post("restore-preview", {"key": key})
        assert db.db.execute("SELECT stage FROM parts WHERE key=?", (key,)).fetchone()[0] == "waiting"


@pytest.mark.parametrize("rights", ["", "collection", "collection,telegram,delivery"])
async def test_archive_boundary_and_vote(monkeypatch, tmp_path, account, rights):
    async with remote(monkeypatch, tmp_path, account, rights) as (post, client, headers, conn):
        db = conn.s
        keys = []
        for i in range(55):
            key = hashlib.sha256(f"sample-{i}".encode()).hexdigest()
            keys.append(key)
            item = {"kind": "photo", "pos": 1, "bytes": 10, "key": key, "mime": "image/jpeg"}
            db.add(f"sample-{i}", "a", 500 + i, False, [item])
            db.predict(f"sample-{i}", "cpu", [0.8], ["-"])
            Image.new("RGB", (12, 12), (i, 0, 0)).save(db.flow.preview / key, "WEBP")
        with db.db:
            db.put("panel", ["cpu"])
        state = await (await client.get("/api/state", headers=headers)).json()
        card = state["current"]
        assert len(state["upcoming"]) == 16
        vote = {"round": state["round"], "id": card["id"], "revision": card["revision"],
                "votes": [1], "groups": ["-"]}
        for wrong in ({"revision": -1}, {"round": 0}, {"id": state["upcoming"][0]["id"]}):
            response = await client.post("/api/review", headers=headers, json={**vote, **wrong})
            assert response.status == 409
        assert (await client.post("/api/review", headers=headers, json=vote)).status == 200
        assert (await client.post("/api/review", headers=headers, json=vote)).status == 409
        assert db.reviewed() == 1 and not publishing.queue(db)
        next_card = state["upcoming"][0]
        pending = {**vote, "id": next_card["id"], "revision": next_card["revision"]}
        for expected in (200, 401):
            saved = await client.post("/api/hide", headers=headers, json={"reviews": [pending]})
            assert saved.status == expected
        assert db.reviewed() == 2 and not publishing.queue(db)
        assert (await client.post("/api/resume", headers=headers, json={})).status == 200
        with db.db:
            db.db.execute("UPDATE posts SET review=?,round=1 WHERE id LIKE 'sample-%'",
                          ('{"votes":[1],"groups":["-"]}',))
        for limit in (5, 10, 20, 50):
            batch = await post("preview", {"archive": True, "limit": limit})
            native = publishing.batch(db, limit)
            assert batch["rows"] == native["rows"] and batch["count"] == native["count"]
            assert ("tag" in batch) == ("delivery" in rights)
        assert len(batch["rows"]) == 50 and batch["count"] > 50
        assert [row["post"] for row in batch["rows"] if row["post"].startswith("sample-")] == [
            f"sample-{i}" for i in range(50)
        ]
        await post("preview", {"archive": True, "limit": 51}, 409)
        allowed = {i["key"] for row in batch["rows"] for i in row["items"]}
        for key in keys:
            reply = await client.get("/api/media/" + key, headers=headers)
            assert reply.status == (200 if key in allowed else 404)
        assert (await client.get("/api/media/" + keys[0], headers=HEADERS)).status == 401
        assert (await client.get("/api/media/" + keys[0] + "?warm=1", headers=headers)).status == 403
        assert (await client.get("/api/panel/avatar/999/123", headers=headers)).status == 404
        assert (await client.get("/api/panel/reaction-art/123", headers=headers)).status == 404
        if rights:
            with db.db:
                for i in (0, 50):
                    (db.flow.preview / keys[i]).unlink()
                    db.db.execute("INSERT INTO parts(post,slot,history,stage,key,doc) "
                                  "VALUES(?,1,0,'completed',?,'{}')", (f"sample-{i}", keys[i]))
            await post("restore-preview", {"key": keys[50]}, 404)
            await post("restore-preview", {"key": keys[0]})
            assert db.db.execute("SELECT stage FROM parts WHERE key=?", (keys[0],)).fetchone()[0] == "waiting"
            assert db.db.execute("SELECT stage FROM parts WHERE key=?", (keys[50],)).fetchone()[0] == "completed"
        if "delivery" in rights:
            with db.db:
                db.put("mode", "review")
            first = await post("preview", {"archive": True, "limit": 5})
            assert (await post("release", {"archive": True, "limit": 5, "tag": first["tag"]}))["count"] == 5
            next_batch = await post("preview", {"archive": True, "limit": 50})
            assert next_batch["rows"] == publishing.batch(db, 50)["rows"]
            assert next_batch["count"] == batch["count"] - 5
            assert (await client.get("/api/media/" + keys[50], headers=headers)).status == 404
            await post("restore-preview", {"key": keys[50]})
            assert db.db.execute("SELECT stage FROM parts WHERE key=?", (keys[50],)).fetchone()[0] == "waiting"
            assert db.db.execute("SELECT COUNT(*) FROM offers WHERE vote IS NOT NULL").fetchone()[0] == 0


async def test_delivery(monkeypatch, tmp_path, account):
    async with remote(monkeypatch, tmp_path, account, "delivery") as (post, client, headers, conn):
        db = conn.s
        data = {"mode": "review", "model": "cpu", "threshold": 76, "footer_only": True,
                "reaction_model": "Hybrid", "publication": {**publishing.DEFAULT, "daily": 11}}
        data["version"] = (await (await client.get("/api/state", headers=headers)).json())["settings_version"]
        await post("settings", data)
        assert db.get("threshold") == 76 and publishing.config(db)["daily"] == 11
        await post("settings", {**data, "mode": "closed"}, 409)
        assert db.get("mode") == "review"
        data["version"] = (await (await client.get("/api/state", headers=headers)).json())["settings_version"]
        await post("settings", {**data, "threshold": 102}, 400)
        for model in ([], {}, False, None):
            await post("settings", {**data, "mode": "closed", "model": model}, 400)
        assert db.get("model") == "cpu"
        await post("settings", {**data, "token": "synthetic"}, 400)
        await post("inventory-reactions", {}, 409)
        conn.reader = SimpleNamespace(ready=True, client=SimpleNamespace(is_connected=lambda: True))
        conn.listener = asyncio.create_task(asyncio.Event().wait())
        with db.db:
            db.put("training", {"-1002": 1})
        await post("inventory-reactions", {})
        assert db.get("reaction_inventory")["state"] == "running"
        await post("refresh-reactions", {})
        assert db.palette_due == 0
        request = {"archive": True, "limit": 10}
        batch = await post("preview", request)
        assert batch["rows"]
        row = batch["rows"][0]
        choice = {"ref": row["ref"], "rev": row["choice"]["rev"], "icons": ["👍"]}
        assert (await post("choose-reaction", choice))["icons"] == ["👍"]
        await post("release", {**request, "tag": batch["tag"]}, 409)
        batch = await post("preview", request)
        other_login = await sign_in(client, cookie=headers["Cookie"].split("=", 1)[1])
        other = {**headers, "X-Agent-Window": (await other_login.json())["window"]}
        await post("release", {**request, "tag": batch["tag"]}, 409, other)
        assert (await post("release", {**request, "tag": batch["tag"]}))["count"] > 0
        queue = (await (await client.get("/api/panel/queue", headers=headers)).json())["rows"]
        assert all(row["state"] == "queued" for row in queue)
        oid = queue[0]["id"]
        assert not db.db.execute("SELECT 1 FROM offers WHERE vote IS NOT NULL").fetchone()
        fresh = await post("preview", request)
        await post("release", {**request, "tag": fresh["tag"], "vote": 1}, 400)
        await post("choose-reaction", {**choice, "vote": 1}, 400)
        await post("cancel-send", {"id": oid, "state": "approved"}, 400)
        assert not db.db.execute("SELECT 1 FROM offers WHERE vote IS NOT NULL").fetchone()
        claimed = db.claim()
        assert claimed["state"] == "sending" and claimed["vote"] is None
        assert not db.db.execute("SELECT 1 FROM offers WHERE state='publishing'").fetchone()
        await post("cancel-send", {"id": oid}, 409)
        with db.db:
            db.db.execute("UPDATE offers SET state='approved',vote=1 WHERE id=?", (oid,))
        await post("cancel-send", {"id": oid})
        await post("restore-offer", {"id": oid})
        assert all(row["id"] != oid for row in publishing.queue(db))
        await post("release", {**request, "tag": batch["tag"]}, 409)


async def test_stale_settings_cannot_reopen_delivery(monkeypatch, tmp_path, account):
    async with remote(monkeypatch, tmp_path, account, "delivery") as (post, client, headers, conn):
        other = await sign_in(client, cookie=headers["Cookie"].split("=", 1)[1])
        second = {**headers, "X-Agent-Window": (await other.json())["window"]}
        state = await (await client.get("/api/state", headers=second)).json()
        data = {"version": state["settings_version"], "model": "cpu", "threshold": 70,
                "reaction_model": "Hybrid", "footer_only": False, "publication": publishing.DEFAULT}
        await post("settings", {**data, "mode": "closed"})
        await post("settings", {**data, "mode": "review"}, 409, second)
        assert conn.s.get("mode") == "closed"


async def test_body_started_before_hide(monkeypatch, tmp_path, account):
    async with remote(monkeypatch, tmp_path, account, "collection") as (post, client, headers, conn):
        entered, release = asyncio.Event(), asyncio.Event()
        original = BaseRequest.read

        async def slow_read(req):
            if req.path == "/api/panel/control":
                entered.set()
                await release.wait()
            return await original(req)

        monkeypatch.setattr(BaseRequest, "read", slow_read)
        pending = asyncio.create_task(post("control", {"op": "running"}, 401))
        await asyncio.wait_for(entered.wait(), 2)
        for op in ("hide", "resume"):
            assert (await client.post("/api/" + op, headers=headers, json={})).status == 200
        release.set()
        await pending
        assert conn.s.flow.mode == "paused"
        await post("control", {"op": "running"})
        assert conn.s.flow.mode == "running"


async def test_channel_body_limit(monkeypatch, tmp_path, account):
    async with remote(monkeypatch, tmp_path, account, "collection") as (post, _client, _headers, conn):
        ids = [str(10**12 + i) for i in range(1400)]
        with conn.s.db:
            conn.s.put("catalog", {"channels": [{"id": i} for i in ids], "folders": []})
        await post("sources", {"ids": ids, "rev": conn.s.get("rev"), "start": "connected"})
        assert len(conn.s.get("sources")) == len(ids)
        await post("control", {"op": "paused", "extra": "x" * 16384}, 413)
        await post("sources", {"ids": ["a" * (4 * 1024**2)], "rev": 0, "start": "connected"}, 413)


async def test_telegram(monkeypatch, tmp_path, account):
    async with remote(monkeypatch, tmp_path, account, "telegram") as (post, client, headers, conn):
        async def login():
            conn.state = {"phase": "scanning", "image": "fixture"}
            await asyncio.Event().wait()

        monkeypatch.setattr(conn, "login", login)
        start = await post("telegram", {"op": "start", "attempt": None})
        attempt = start["attempt"]
        await asyncio.sleep(0)
        data = {"op": "poll", "attempt": attempt}
        assert (await post("telegram", data))["phase"] == "scanning"
        login2 = await sign_in(client, cookie=headers["Cookie"].split("=", 1)[1])
        other = {**headers, "X-Agent-Window": (await login2.json())["window"]}
        await post("telegram", data, 409, other)
        await post("telegram", {"op": "start", "attempt": None}, 409, other)
        conn.password = asyncio.get_running_loop().create_future()
        await post("telegram", {"op": "password", "attempt": attempt, "password": "synthetic"})
        assert conn.password.result() == "synthetic"
        await post("telegram", {"op": "cancel", "attempt": attempt})
        assert conn.task.done() and not conn.path.exists()
        conn.reader = SimpleNamespace(request_catalog=Mock(), ready=True,
                                      client=SimpleNamespace(is_connected=lambda: True),
                                      unread_starts=AsyncMock())
        conn.listener = asyncio.create_task(asyncio.Event().wait())
        await post("refresh", {})
        conn.reader.request_catalog.assert_called_once()


async def test_hidden_during_source_update(monkeypatch, tmp_path, account):
    async with remote(monkeypatch, tmp_path, account, "collection") as (post, client, headers, conn):
        entered, release = asyncio.Event(), asyncio.Event()

        async def unread(_):
            entered.set()
            await release.wait()
            return {"b": (1, 1)}

        conn.reader = SimpleNamespace(ready=True, client=SimpleNamespace(is_connected=lambda: True),
                                      unread_starts=unread)
        conn.listener = asyncio.create_task(asyncio.Event().wait())
        request = {"ids": ["a", "b"], "rev": conn.s.get("rev"), "start": "unread"}
        pending = asyncio.create_task(post("sources", request, 401))
        await asyncio.wait_for(entered.wait(), 2)
        for name in ("hide", "resume"):
            assert (await client.post("/api/" + name, headers=headers, json={})).status == 200
        release.set()
        await pending
        assert "b" not in conn.s.get("sources")


async def test_qr_revoke_before_bind(monkeypatch, tmp_path, account):
    from tests.test_qr_history import sample_qr
    async with remote(monkeypatch, tmp_path, account, "telegram") as (post, client, headers, conn):
        entered, release = asyncio.Event(), asyncio.Event()

        async def scanned():
            entered.set()
            await release.wait()
            return SimpleNamespace(id=23, bot=False)

        transport = SimpleNamespace(connect=AsyncMock(), disconnect=AsyncMock(),
                                    qr_login=AsyncMock(return_value=sample_qr(scanned)),
                                    session=SimpleNamespace(save=Mock(return_value="synthetic")))
        monkeypatch.setattr("app.connection.TelegramClient", Mock(return_value=transport))
        bind = Mock()
        monkeypatch.setattr(conn, "bind", bind)
        await post("telegram", {"op": "start", "attempt": None})
        await asyncio.wait_for(entered.wait(), 2)
        for op in ("hide", "resume"):
            assert (await client.post("/api/" + op, headers=headers, json={})).status == 200
        release.set()
        await asyncio.gather(conn.task, return_exceptions=True)
        bind.assert_not_called()
        assert not conn.path.exists()
        assert conn.task.cancelled() or conn.state["phase"] == "expired"


async def test_cancel_does_not_clear_new_attempt(monkeypatch, tmp_path, account):
    async with remote(monkeypatch, tmp_path, account, "telegram") as (post, _, _, conn):
        async def login():
            await asyncio.Event().wait()

        monkeypatch.setattr(conn, "login", login)
        start = await post("telegram", {"op": "start", "attempt": None})
        original = conn.task
        saved = asyncio.gather

        async def during_cancel(*tasks, **options):
            result = await saved(*tasks, **options)
            if original in tasks:
                await conn.action({"op": "start"}, permit=lambda: False)
            return result

        monkeypatch.setattr("app.connection.asyncio.gather", during_cancel)
        await post("telegram", {"op": "cancel", "attempt": start["attempt"]})
        assert conn.attempt and conn.attempt != start["attempt"]
        assert conn.permit and not conn.permit()
        assert conn.task is not original
