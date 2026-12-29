import asyncio
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pyotp
import pytest
from aiohttp.test_utils import TestClient, TestServer
from cryptography.fernet import Fernet
from PIL import Image

from app import web_admin
from app.server import make_app
from app.store import Store
from app.web_access import make_public
from app.web_admin import open_owner
from app.web_owner import COOKIE, DAY, LOCK, Limited, Owner, required
from app.web_steps import TTL
from tests.test_flow import CFG, items

HOST = "agent-test.toinex.com"
HEADERS = {
    "Host": HOST, "Origin": "https://" + HOST, "X-Forwarded-Host": HOST,
    "X-Forwarded-For": "192.0.2.1", "X-Forwarded-Proto": "https", "X-Agent-Request": "1",
}
CREDENTIALS = {"login": "owner", "password": "example password", "pin": "123456"}
KEY = "a" * 64
TAB = {"X-Agent-Tab": "b" * 64}
PASSWORD = {name: CREDENTIALS[name] for name in ("login", "password")}


async def start(client, headers=None):
    headers = {**HEADERS, **TAB, **(headers or {})}
    response = await client.post("/api/login/start", headers=headers, json={})
    assert response.status == 200 and not response.cookies
    return headers, await response.json()


async def step(client, headers, state, data, route=None):
    path = "/api/login/" + (route or state["step"])
    return await client.post(path, headers={**headers, "X-Agent-Challenge": state["challenge"]},
                             json=data)


async def sign_in(client, code=None, cookie=""):
    headers, state = await start(client, {"Cookie": COOKIE + "=" + cookie} if cookie else None)
    for name, data in (("password", PASSWORD), ("code", {"code": code}), ("pin", {"pin": "123456"})):
        if state["step"] != name:
            continue
        response = await step(client, headers, state, data)
        assert response.status == 200
        if name == "pin":
            return response
        assert not response.cookies
        state = await response.json()
    raise AssertionError("Missing PIN step")


@pytest.fixture
def account(tmp_path):
    now = [1800000000]
    owner = Owner(tmp_path / "test.sqlite", Fernet.generate_key(), Fernet.generate_key(), lambda: now[0])
    secret = pyotp.random_base32()
    totp = pyotp.TOTP(secret)
    codes = owner.enroll(secret, **CREDENTIALS, code=totp.at(now[0]))
    now[0] += 30
    return owner, now, totp, codes


def test_replay_recovery_and_reset(account):
    owner, now, totp, codes = account
    assert len(set(codes)) == 8
    assert totp.secret.encode() not in owner.path.read_bytes()
    assert all(c.encode() not in owner.path.read_bytes() for c in codes)

    def attempt(code):
        return owner.login("", {**CREDENTIALS, "code": code}, "ip", "device")

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(attempt, [totp.at(now[0])] * 2))
    assert sum(bool(r) for r in results) == 1
    with pytest.raises(Limited):
        attempt(codes[0])
    now[0] += 5
    token = attempt(codes[0])
    assert token and not attempt(codes[0])
    new = pyotp.TOTP(pyotp.random_base32())
    with pytest.raises(ValueError):
        owner.enroll(new.secret, **CREDENTIALS, code=new.at(now[0]), previous=(
            CREDENTIALS["password"], CREDENTIALS["pin"], codes[0],
        ))
    owner.enroll(new.secret, **CREDENTIALS, code=new.at(now[0]), previous=(
        CREDENTIALS["password"], CREDENTIALS["pin"], codes[1],
    ))
    assert not owner.device(token)
    assert not attempt(codes[2])


def test_setup_retry_and_rotation(tmp_path, monkeypatch):
    keys = tmp_path / "keys"
    monkeypatch.setenv("AGENT_WEB_DATA", str(tmp_path / "data"))
    monkeypatch.setenv("AGENT_WEB_KEYS", str(keys))
    old_mask = os.umask(0o022)
    try:
        owner, configured = open_owner(initialize=True)
    finally:
        os.umask(old_mask)
    assert not configured
    if os.name == "posix":
        assert keys.stat().st_mode & 0o777 == 0o600
    original = keys.read_bytes()
    owner, configured = open_owner(initialize=True)
    assert not configured and keys.read_bytes() == original
    totp = pyotp.TOTP(pyotp.random_base32())
    owner.enroll(totp.secret, **CREDENTIALS, code=totp.now())
    prompts = []
    monkeypatch.setattr(sys, "argv", ["web_admin", "setup"])
    terminal = SimpleNamespace(isatty=lambda: True)
    monkeypatch.setattr(sys, "stdin", terminal)
    monkeypatch.setattr(sys, "stdout", terminal)
    monkeypatch.setattr("builtins.input", lambda _: "owner")
    monkeypatch.setattr(web_admin, "getpass", lambda prompt: prompts.append(prompt) or (
        CREDENTIALS["pin"] if "PIN" in prompt else CREDENTIALS["password"]
    ))
    monkeypatch.setattr(web_admin.segno, "make", lambda *a, **kw: SimpleNamespace(
        terminal=lambda **kw: prompts.append("QR")
    ))
    monkeypatch.setattr(web_admin, "print", lambda *a, **kw: None, raising=False)
    monkeypatch.setattr(Owner, "enroll", lambda *a: [])
    try:
        web_admin.main()
    finally:
        os.umask(old_mask)
    assert prompts[-3:] == ["QR", "Previous TOTP or recovery code: ", "New Google Authenticator code: "]
    assert keys.read_bytes() == original


def test_device_deadlines(account):
    owner, now, _, codes = account
    tokens = [owner.login("", {**CREDENTIALS, "code": c}, "ip", "device") for c in codes[:2]]
    first, second = tokens
    now[0] += 7 * DAY - 1
    assert required(owner.device(first), now[0]) == "pin"
    assert owner.login(first, {"pin": "123456"}, "ip", "device")
    now[0] += 1
    assert required(owner.device(second), now[0]) == "code"
    for _ in range(22):
        now[0] += DAY
        assert owner.login(first, {"pin": "123456"}, "ip", "device")
    now[0] += DAY - 1
    assert required(owner.device(first), now[0]) == "pin"
    assert required(owner.device(second), now[0]) == "code"
    now[0] += 1
    assert required(owner.device(first), now[0]) == "code"
    assert required(owner.device(second), now[0]) == "full"
    assert owner.login(first, {"pin": "123456", "code": codes[2]}, "ip", "device")
    for _ in range(5):
        assert not owner.login(first, {"pin": "000000"}, "ip", "device")
        now[0] += 60
    assert not owner.device(first)


async def test_steps(account):
    owner, now, totp, codes = account
    clock = [0]
    app = make_public(owner, HOST, dict, lambda _: {}, lambda _: None, lambda: clock[0])
    async with TestClient(TestServer(app)) as client:
        headers, password = await start(client)
        assert password["step"] == "password" and not password["qr_enabled"]
        legacy = await client.post("/api/unlock", headers=headers, json={**CREDENTIALS, "code": codes[0]})
        assert legacy.status == 404
        assert (await step(client, headers, password, {"pin": "123456"}, "pin")).status == 410
        assert (await step(client, headers, password, CREDENTIALS)).status == 400
        assert (await step(client, headers, password, {"login": "owner"})).status == 400
        wrong_tab = {**headers, "X-Agent-Tab": "c" * 64}
        assert (await step(client, wrong_tab, password, PASSWORD)).status == 410
        assert (await step(client, {**headers, "Cookie": COOKIE + "=other"}, password, PASSWORD)).status == 410
        bad = await step(client, headers, password, {**PASSWORD, "password": "invalid"})
        assert bad.status == 401 and not bad.cookies
        retry = await bad.json()
        assert retry["step"] == "password" and retry["challenge"] != password["challenge"]
        assert (await step(client, headers, retry, PASSWORD)).status == 429
        now[0] += 2
        response = await step(client, headers, retry, PASSWORD)
        code = await response.json()
        assert code["step"] == "code" and not response.cookies
        assert (await step(client, headers, retry, PASSWORD)).status == 410
        assert (await step(client, headers, code, {"code": "bad"})).status == 400
        response = await step(client, headers, code, {"code": totp.at(now[0])})
        pin = await response.json()
        assert pin["step"] == "pin" and not response.cookies
        assert (await step(client, headers, code, {"code": codes[0]})).status == 410
        assert (await client.get("/api/state", headers={
            **headers, "X-Agent-Window": pin["challenge"],
        })).status == 401
        now[0] += 90
        response = await step(client, headers, pin, {"pin": "111111"})
        assert response.status == 401
        retry = await response.json()
        assert retry["step"] == "pin"
        now[0] += 3
        response = await step(client, headers, retry, {"pin": "123456"})
        assert response.status == 200 and response.cookies[COOKIE]
        assert (await step(client, headers, retry, {"pin": "123456"})).status == 410
        assert (await client.get("/api/state", headers={
            **headers, "Cookie": COOKIE + "=" + response.cookies[COOKIE].value,
            "X-Agent-Window": (await response.json())["window"],
        })).status == 200


async def test_step_replay_and_expiry(account):
    owner, now, _, codes = account
    clock = [0]
    app = make_public(owner, HOST, dict, lambda _: {}, lambda _: None, lambda: clock[0])
    async with TestClient(TestServer(app)) as client:
        async def password(tab):
            headers, state = await start(client, {"X-Agent-Tab": tab * 64})
            result = await step(client, headers, state, PASSWORD)
            return headers, await result.json()

        first, second = await password("a"), await password("b")
        response = await step(client, *first, {"code": codes[0]})
        assert response.status == 200
        pin = await response.json()
        assert (await step(client, *second, {"code": codes[0]})).status == 401
        clock[0] += TTL
        assert (await step(client, first[0], pin, {"pin": "123456"})).status == 410
        now[0] += 5
        first = await password("a")
        response = await step(client, *first, {"code": codes[1]})
        pin = await response.json()
        with owner.tx() as db:
            assert db.execute("SELECT count(*) FROM codes").fetchone()[0] == 6
            assert not db.execute("SELECT 1 FROM devices").fetchone()
            db.execute("UPDATE owner SET login='new'")
        assert (await step(client, first[0], pin, {"pin": "123456"})).status == 410


@pytest.mark.parametrize("scope", ["all", "others"])
async def test_revoke_pending_login(account, scope):
    owner, _, _, codes = account
    app = make_public(owner, HOST, dict, lambda _: {}, lambda _: None)
    async with TestClient(TestServer(app)) as client:
        login = await sign_in(client, codes[0])
        cookie = {"Cookie": COOKIE + "=" + login.cookies[COOKIE].value}
        current = {**HEADERS, **cookie, "X-Agent-Window": (await login.json())["window"]}
        trusted = await start(client, {**cookie, "X-Agent-Tab": "c" * 64})
        headers, password = await start(client)
        code = await (await step(client, headers, password, PASSWORD)).json()
        pin = await (await step(client, headers, code, {"code": codes[1]})).json()
        assert pin["step"] == "pin"
        if scope == "all":
            web_admin.revoke(owner)
        else:
            revoked = await client.post("/api/revoke", headers=current, json={"id": "others"})
            assert revoked.status == 200
        result = await step(client, headers, pin, {"pin": "123456"})
        assert result.status == 410 and not result.cookies
        expected = 401 if scope == "all" else 200
        assert (await client.get("/api/state", headers=current)).status == expected
        assert (await step(client, *trusted, {"pin": "123456"})).status == (
            410 if scope == "all" else 200
        )
        with owner.tx() as db:
            assert db.execute("SELECT count(*) FROM devices").fetchone()[0] == int(scope == "others")
        assert (await sign_in(client, codes[2])).status == 200


async def test_step_device_boundaries(account):
    owner, now, _, codes = account
    app = make_public(owner, HOST, dict, lambda _: {}, lambda _: None)
    async with TestClient(TestServer(app)) as client:
        login = await sign_in(client, codes[0])
        cookie = login.cookies[COOKIE].value
        bound = {"Cookie": COOKIE + "=" + cookie}
        now[0] += 7 * DAY - 1
        headers, state = await start(client, bound)
        assert state["step"] == "pin"
        now[0] += 1
        assert (await step(client, headers, state, {"pin": "123456"})).status == 410
        headers, state = await start(client, bound)
        assert state["step"] == "code"
        response = await step(client, headers, state, {"code": codes[1]})
        pin = await response.json()
        with owner.tx() as db:
            db.execute("DELETE FROM devices")
        assert (await step(client, headers, pin, {"pin": "123456"})).status == 410
        assert (await start(client, bound))[1]["step"] == "password"
        login = await sign_in(client, codes[2])
        bound = {"Cookie": COOKIE + "=" + login.cookies[COOKIE].value}
        now[0] += 30 * DAY
        assert (await start(client, bound))[1]["step"] == "password"


async def test_steps_parallel_tabs(account):
    owner, _, _, codes = account
    app = make_public(owner, HOST, dict, lambda _: {}, lambda _: None)
    async with TestClient(TestServer(app)) as client:
        first = await sign_in(client, codes[0])
        cookie = {"Cookie": COOKIE + "=" + first.cookies[COOKIE].value}
        opened = {**HEADERS, **cookie, "X-Agent-Window": (await first.json())["window"]}
        headers, old = await start(client, cookie)
        other = await start(client, {**cookie, "X-Agent-Tab": "e" * 64})
        _, pin = await start(client, cookie)
        data = {"pin": "123456"}
        assert (await step(client, headers, old, data)).status == 410
        assert (await step(client, *other, data)).status == 200
        responses = await asyncio.gather(*(step(client, headers, pin, data) for _ in range(2)))
        assert sum(r.status == 200 for r in responses) == 1
        assert all(r.status in (200, 410, 429) for r in responses)
        assert (await step(client, headers, pin, data)).status == 410
        assert (await client.get("/api/state", headers=opened)).status == 200


async def test_steps_attempt_limit(account):
    owner, now, _, codes = account
    app = make_public(owner, HOST, dict, lambda _: {}, lambda _: None)
    async with TestClient(TestServer(app)) as client:
        login = await sign_in(client, codes[0])
        cookie = login.cookies[COOKIE].value
        headers, state = await start(client, {"Cookie": COOKIE + "=" + cookie})
        for _ in range(4):
            response = await step(client, headers, state, {"pin": "000000"})
            assert response.status == 401
            state = await response.json()
            assert (await step(client, headers, state, {"pin": "123456"})).status == 429
            now[0] += 60
        assert (await step(client, headers, state, {"pin": "000000"})).status == 410
        assert owner.device(cookie) is None
        assert (await start(client, {"Cookie": COOKIE + "=" + cookie}))[1]["step"] == "password"


async def test_public_boundary(account, tmp_path):
    owner, now, _, codes = account
    path = tmp_path / "movie"
    path.write_bytes(b"123456789")
    clock = [0]
    app = make_public(owner, HOST, lambda: {"ok": True}, lambda _: {},
                      lambda key: (path, "video/mp4"), lambda: clock[0])
    async with TestClient(TestServer(app)) as client:
        async def call(route, data=None, **headers):
            return await client.request(
                "GET" if data is None else "POST", route, json=data, headers={**HEADERS, **headers},
            )

        for route in ("/healthz", "/api/worker/media/x", "/api/telegram", "/api/pipeline",
                      "/api/training", "/api/clip/x", "/api/play/x", "/api/worker/sync",
                      "/api/release", "/api/choose-reaction", "/api/batch", "/api/setup",
                      "/api/publication-queue", "/app.js", "/api/media/../worker"):
            assert (await call(route)).status in (403, 404)
            assert (await call(route, {})).status in (403, 404)
        for headers in ({"Origin": "https://neighbor.toinex.com"}, {"Host": "other"},
                        {"X-Forwarded-For": "bad"}, {"X-Real-IP": "127.0.0.1"},
                        {"Authorization": "Bearer test"}, {"X-Forwarded-Proto": "http"},
                        {"X-Agent-Request": ""}):
            assert (await call("/api/login/start", {}, **headers)).status == 403
        icon = await call("/favicon.ico")
        assert icon.status == 200 and icon.content_type == "image/x-icon"
        assert icon.headers["Cache-Control"] == "private, no-store"
        assert (await icon.read()).startswith(b"\x00\x00\x01\x00")
        assert (await call("/favicon.ico", {})).status == 405
        assert (await call("/favicon.ico", **{"Sec-Fetch-Site": "cross-site"})).status == 403
        assert (await call("/api/state")).status == 401
        media = "/api/media/" + KEY
        assert (await call(media, Range="bytes=0-1")).status == 401
        login = await sign_in(client, codes[0])
        assert login.status == 200
        cookie = login.cookies[COOKIE]
        assert cookie["secure"] and cookie["httponly"] and cookie["samesite"] == "Strict"
        headers = {"Cookie": COOKIE + "=" + cookie.value}
        assert (await call(media, **headers)).status == 401
        headers["X-Agent-Window"] = (await login.json())["window"]
        response = await call(media, **headers, Range="bytes=2-5")
        assert response.status == 206 and await response.read() == b"3456"
        assert response.headers["Cache-Control"] == "private, no-store"
        assert (await call(media, **headers, Range="bytes=99-")).status == 416
        for value in ("bytes=-0", "bytes=-00", "Bytes=-0", "BYTES=-00"):
            invalid = await call(media, **headers, Range=value)
            assert invalid.status == 416 and invalid.headers["Content-Range"] == "bytes */9"
        suffix = await call(media, **headers, Range="bytes=-2")
        assert suffix.status == 206 and await suffix.read() == b"89"
        assert (await call("/api/hide", {}, **headers)).status == 200
        assert (await call(media, **headers)).status == 401
        clock[0] += LOCK - 1
        assert (await call("/api/resume", {}, **headers)).status == 200
        now[0] += 60
        assert (await call("/api/check", {}, **headers)).status == 200
        assert owner.device(cookie.value)["used"] == now[0] - 60
        assert (await call("/api/active", {}, **headers)).status == 200
        assert owner.device(cookie.value)["used"] == now[0]
        assert (await call("/api/hide", {}, **headers)).status == 200
        clock[0] += LOCK
        assert (await call("/api/resume", {}, **headers)).status == 401
        login = await sign_in(client, cookie=cookie.value)
        headers["X-Agent-Window"] = (await login.json())["window"]
        assert (await call("/api/lock", {}, **headers)).status == 200
        assert (await call(media, **headers)).status == 401


async def test_listener_integration(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_WEB_DATA", str(tmp_path / "web"))
    monkeypatch.setenv("AGENT_WEB_KEYS", str(tmp_path / "keys"))
    monkeypatch.delenv("AGENT_WEB_HOST", raising=False)
    root = tmp_path / "service"
    private = make_app(root, CFG)
    assert len(private.cleanup_ctx) == 1
    owner, configured = open_owner(initialize=True)
    assert not configured
    totp = pyotp.TOTP(pyotp.random_base32())
    codes = owner.enroll(totp.secret, **CREDENTIALS, code=totp.now())
    monkeypatch.setenv("AGENT_WEB_HOST", HOST)
    public = []
    from app.web_access import make_public as factory

    def capture(*args, **kwargs):
        public.append(factory(*args, **kwargs))
        return public[0]

    monkeypatch.setattr("app.web_access.make_public", capture)
    private = make_app(root, CFG)
    assert len(private.cleanup_ctx) == 2
    async with TestClient(TestServer(public[0])) as client:
        login = await sign_in(client, codes[0])
        headers = {**HEADERS, "Cookie": COOKIE + "=" + login.cookies[COOKIE].value,
                   "X-Agent-Window": (await login.json())["window"]}
        for path in ("round", "catalog", "pipeline", "palette", "queue"):
            url = "/api/panel/" + path
            assert (await client.get(url, headers=HEADERS)).status == 401
            assert (await client.get(url, headers=headers)).status == 200
            assert (await client.post(url, headers=headers, json={})).status == 405
        for path in ("worker/sync", "telegram", "release", "settings", "pipeline", "sources", "training"):
            assert (await client.post("/api/" + path, headers=headers, json={})).status == 404
        assert (await client.post("/api/panel/preview", headers=headers, json={"limit": 10})).status == 400
        preview = await client.post("/api/panel/preview", headers=headers, json={"archive": True, "limit": 10})
        assert preview.status == 200 and "tag" not in await preview.json()
        state = await (await client.get("/api/state", headers=headers)).json()
        assert state["current"] is None and not state["online"] and not state["qr_enabled"]
        assert "catalog" in state and "publication" in state and not state["can_send"]
        assert CFG["ui_key"] not in str(state) and CFG["worker_key"] not in str(state)
        db = Store(root)
        with db.db:
            db.put("panel", ["fixture"])
        db.add("post", "source", 123, False, items(1))
        db.predict("post", "fixture", [0.9], ["-"])
        key = items(1)[0]["key"]
        Image.new("RGB", (160, 160)).save(db.media / key, "JPEG")
        state = await (await client.get("/api/state", headers=headers)).json()
        card = state["current"]
        assert card["id"] == "post"
        assert not db.db.execute("SELECT 1 FROM parts WHERE key=?", (key,)).fetchone()
        media = "/api/media/" + key
        assert (await client.get(media, headers=headers)).status == 404
        Image.new("RGB", (80, 80)).save(db.flow.preview / key, "WEBP")
        preview = await client.get(media, headers=headers)
        assert preview.status == 200 and preview.content_type == "image/webp"
        assert await preview.read() == (db.flow.preview / key).read_bytes()
        assert (await client.get("/api/media/" + KEY, headers=headers)).status == 404
        vote = {"round": state["round"], "id": card["id"], "revision": card["revision"],
                "votes": [1], "groups": ["-"]}
        assert (await client.post("/api/review", headers=headers, json=vote)).status == 200
        assert (await client.post("/api/review", headers=headers, json=vote)).status == 409
        assert db.db.execute("SELECT count(*) FROM offers").fetchone()[0] == 0
        video = {**items(3)[2], "transfer": "synthetic"}
        db.add("movie", "source", 124, False, [video])
        db.predict("movie", "fixture", [0.9], ["-"])
        key = video["key"]
        (db.flow.preview / key).write_bytes(b"\x00\x00\x00\x18ftypisom-preview")
        state = await (await client.get("/api/state", headers=headers)).json()
        assert state["current"]["items"] == [{"key": key, "kind": "video", "stream": True,
                                             "pos": video["pos"], "mime": video["mime"]}]
        media = "/api/media/" + key
        assert (await client.get(media, headers=headers)).status == 404
        clip = b"\x00\x00\x00\x18ftypisom-ready"
        (db.flow.preview / (key + ".mp4")).write_bytes(clip)
        with db.db:
            db.db.execute("INSERT INTO review_clips VALUES(?,?,?,?,?,?)",
                          (key, "test", len(clip), 300, 317, 2000000000))
        state = await (await client.get("/api/state", headers=headers)).json()
        assert state["current"]["items"][0]["source_seconds"] == 317
        assert state["current"]["items"][0]["seconds"] == 300
        round_data = await (await client.get("/api/panel/round", headers=headers)).json()
        assert round_data["current"] == state["current"]
        ready = await client.get(media, headers=headers)
        assert ready.status == 200 and ready.content_type == "video/mp4"
        assert await ready.read() == clip
        db.db.close()


async def test_animation_preview(account, tmp_path):
    from app.web_access import review_media

    owner, _, _, codes = account
    db = Store(tmp_path / "data")
    card = {"items": [{"key": KEY, "kind": "animation"}]}
    app = make_public(owner, HOST, dict, lambda _: {},
                      lambda key: review_media(db, lambda: {"current": card}, key))
    movie = b"\x00\x00\x00\x18ftypisom" + b"test"
    (db.media / KEY).write_bytes(movie)
    async with TestClient(TestServer(app)) as client:
        login = await sign_in(client, codes[0])
        headers = {**HEADERS, "Cookie": COOKIE + "=" + login.cookies[COOKIE].value,
                   "X-Agent-Window": (await login.json())["window"]}
        media = "/api/media/" + KEY
        assert (await client.get(media, headers=headers)).status == 404
        (db.flow.preview / KEY).write_bytes(movie)
        response = await client.get(media, headers={**headers, "Range": "bytes=4-7"})
        assert response.status == 206 and response.content_type == "video/mp4"
        assert await response.read() == b"ftyp"
    db.db.close()


async def test_revoke_stops_stream(account, tmp_path):
    owner, _, _, codes = account
    path = tmp_path / "video"
    path.write_bytes(b"0" * 16000000)
    app = make_public(owner, HOST, dict, lambda _: {}, lambda key: (path, "video/mp4"))
    async with TestClient(TestServer(app)) as client:
        async def device_headers(code):
            response = await sign_in(client, code)
            cookie = response.cookies[COOKIE].value
            return {**HEADERS, "Cookie": COOKIE + "=" + cookie,
                    "X-Agent-Window": (await response.json())["window"]}

        first, second = await device_headers(codes[0]), await device_headers(codes[1])
        response = await client.get("/api/media/" + KEY, headers=first)
        assert await response.content.read(1)
        revoked = await client.post("/api/revoke", headers=second, json={"id": "others"})
        assert revoked.status == 200
        assert (await client.get("/api/state", headers=first)).status == 401
        assert (await client.get("/api/state", headers=second)).status == 200
        from aiohttp import ClientPayloadError
        with pytest.raises(ClientPayloadError):
            await asyncio.wait_for(response.read(), 5)
