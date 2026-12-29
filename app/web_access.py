"""Separate loopback application. Never dispatch requests to private routes."""

import asyncio
import ipaddress
import json
import os
import re
import secrets
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from aiohttp import web
from argon2.exceptions import VerificationError
from cryptography.fernet import InvalidToken

from .clips import clip_info, file_for
from .store import Conflict
from .web_owner import COOKIE, LOCK, TRUST, Limited, digest, required
from .web_steps import Steps

STATIC = Path(__file__).with_name("web")
HEADERS = {
    "Cache-Control": "private, no-store",
    "Pragma": "no-cache",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; "
        "img-src 'self' blob:; media-src blob:; connect-src 'self'; manifest-src 'self'; "
        "base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
    ),
}


@dataclass
class Window:
    device: str
    cookie: str
    checked: float
    hidden: float | None = None
    permit: Callable[[], bool] | None = None
    batch: tuple[str, str] | None = None


async def stream(req, media, valid):
    path, mime = media
    if not path or path.is_symlink():
        raise web.HTTPNotFound()
    with path.open("rb") as source:
        size = os.fstat(source.fileno()).st_size
        headers = {**HEADERS, "Accept-Ranges": "bytes", "Content-Type": mime}
        start, end = 0, size
        if "Range" in req.headers:
            try:
                if len(req.headers.getall("Range")) != 1:
                    raise ValueError()
                if re.fullmatch(r"bytes=-0+", req.headers["Range"], re.IGNORECASE):
                    raise ValueError()
                bounds = req.http_range
                start, end, _ = bounds.indices(size)
                if start >= end:
                    raise ValueError()
            except ValueError:
                headers["Content-Range"] = f"bytes */{size}"
                return web.Response(status=416, headers=headers)
            headers["Content-Range"] = f"bytes {start}-{end-1}/{size}"
        response = web.StreamResponse(status=206 if "Range" in req.headers else 200, headers=headers)
        response.content_length = end - start
        source.seek(start)
        await response.prepare(req)
        try:
            while source.tell() < end:
                if not valid():
                    req.transport.close()
                    return response
                chunk = source.read(min(65536, end - source.tell()))
                if not chunk:
                    req.transport.close()
                    return response
                await response.write(chunk)
                await asyncio.sleep(0)
            await response.write_eof()
        except (OSError, sqlite3.Error, RuntimeError):
            if req.transport:
                req.transport.close()
        return response


def review_media(db, round_state, key, *, archive=None):
    state = round_state()
    cards = [state["current"], *state.get("upcoming", [])]
    item = next((i for card in cards if card for i in card["items"] if i["key"] == key), None)
    if not item and archive:
        item = next((i for row in archive() for i in row["items"] if i["key"] == key), None)
    if not item:
        raise web.HTTPNotFound()
    if item["kind"] == "video" and clip_info(db.flow, key):
        return file_for(db.flow, key), "video/mp4"
    if item["kind"] == "video" and item.get("stream"):
        raise web.HTTPNotFound()
    path = db.flow.preview / key
    if not path.is_file() or path.is_symlink():
        raise web.HTTPNotFound()
    with path.open("rb") as file:
        signature = file.read(12)
    if signature[:4] == b"RIFF" and signature[8:] == b"WEBP":
        return path, "image/webp"
    if signature.startswith(b"\xff\xd8\xff"):
        return path, "image/jpeg"
    if signature.startswith(b"\x89PNG\r\n\x1a\n"):
        return path, "image/png"
    if signature[4:8] == b"ftyp" and item["kind"] in ("video", "animation"):
        return path, "video/mp4"
    raise web.HTTPNotFound()


def gateway(req, host):
    headers = req.headers
    peer = req.transport.get_extra_info("peername") if req.transport else None
    if not peer or peer[0] != "127.0.0.1":
        return False
    for key, value in (
        ("Host", host), ("X-Forwarded-Host", host), ("X-Forwarded-Proto", "https"),
    ):
        if headers.getall(key, []) != [value]:
            return False
    if any(key.lower() in ("authorization", "forwarded", "upgrade", "x-real-ip")
           or key.lower().startswith("x-forwarded-") and key.lower() not in {
               "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto"
           } for key in headers):
        return False
    addresses = headers.getall("X-Forwarded-For", [])
    if len(addresses) != 1:
        return False
    try:
        ipaddress.ip_address(addresses[0])
    except ValueError:
        return False
    origins = headers.getall("Origin", [])
    if origins and origins != ["https://" + host]:
        return False
    navigation = (req.method == "GET" and req.path == "/" and not origins
                  and headers.get("Sec-Fetch-Mode") == "navigate")
    if headers.get("Sec-Fetch-Site") in ("cross-site", "same-site") and not navigation:
        return False
    if req.method == "POST":
        return bool(origins and headers.getall("X-Agent-Request", []) == ["1"]
                    and req.content_type == "application/json")
    return True


def make_public(owner, host, snapshot, review, media, clock=time.monotonic, *, panel=None,
                preview=None, controls=None, pictures=None, on_close=None):
    if not re.fullmatch(r"[a-z0-9-]+\.toinex\.com", host):
        raise ValueError("Invalid public hostname")
    windows = {}
    signing_in = asyncio.Lock()
    steps = Steps(owner, clock)

    @web.middleware
    async def guard(req, handler):
        try:
            if not gateway(req, host) or req.query_string or req.raw_path != req.path:
                raise web.HTTPForbidden()
            response = await handler(req)
        except web.HTTPException as error:
            response = web.Response(status=error.status)
        except Limited:
            response = web.Response(status=429)
        except Conflict:
            response = web.Response(status=409)
        except (ValueError, TypeError, KeyError, UnicodeError, OverflowError):
            response = web.Response(status=400)
        except (OSError, sqlite3.Error, VerificationError, InvalidToken, RuntimeError):
            response = web.Response(status=503)
        if not response.prepared:
            response.headers.update(HEADERS)
            if response.status == 200 and req.path in ("/api/active", "/api/review", "/api/revoke"):
                response.set_cookie(COOKIE, req.cookies[COOKIE], secure=True, httponly=True,
                                    samesite="Strict", path="/", max_age=TRUST)
        return response

    app = web.Application(middlewares=[guard], client_max_size=4 * 1024**2)

    def retire(window):
        permit, window.permit = window.permit, None
        window.batch = None
        if on_close and permit:
            on_close(permit)

    def valid(token, cookie, resume=False):
        window = windows.get(token)
        if not window or not cookie or window.cookie != cookie:
            return None
        start = window.hidden if window.hidden is not None else window.checked
        if not 0 <= clock() - start < LOCK:
            retire(window)
            windows.pop(token, None)
            return None
        if window.hidden is not None and not resume:
            return None
        row = owner.device(cookie)
        if required(row, int(owner.clock())) != "pin" or row["id"] != window.device:
            retire(window)
            windows.pop(token, None)
            return None
        return window

    def bind_permit(window, token, cookie):
        def current():
            return window.permit is current and valid(token, cookie) is window
        window.permit = current

    async def body(req):
        def unique(pairs):
            result = dict(pairs)
            if len(result) != len(pairs):
                raise web.HTTPBadRequest()
            return result

        large = req.path in ("/api/panel/sources", "/api/panel/training")
        if not large and req.content_length and req.content_length > 16384:
            raise web.HTTPRequestEntityTooLarge(max_size=16384, actual_size=req.content_length)
        raw = await req.read()
        if not large and len(raw) > 16384:
            raise web.HTTPRequestEntityTooLarge(max_size=16384, actual_size=len(raw))
        data = json.loads(raw, object_pairs_hook=unique)
        if not isinstance(data, dict):
            raise web.HTTPBadRequest()
        return data

    async def mode(req):
        row = owner.device(req.cookies.get(COOKIE))
        return web.json_response({"mode": required(row, int(owner.clock())), "qr_enabled": False})

    async def login(req):
        step = req.path.rsplit("/", 1)[-1]
        data = await body(req)
        tab = req.headers.get("X-Agent-Tab", "")
        ticket = req.headers.get("X-Agent-Challenge", "")
        if (not re.fullmatch(r"[a-f0-9]{64}", tab)
                or len(req.headers.getall("X-Agent-Tab")) != 1
                or len(req.headers.getall("X-Agent-Challenge", [])) > 1
                or "X-Agent-Window" in req.headers):
            raise web.HTTPBadRequest()
        cookie = req.cookies.get(COOKIE, "")
        if signing_in.locked():
            raise Limited()
        async with signing_in:
            if step == "start":
                if data or ticket:
                    raise web.HTTPBadRequest()
                return web.json_response(await asyncio.to_thread(steps.begin, tab, digest(cookie)))
            if not re.fullmatch(r"[A-Za-z0-9_-]{43}", ticket):
                raise web.HTTPBadRequest()
            now = clock()
            for key, window in list(windows.items()):
                if now - (window.hidden if window.hidden is not None else window.checked) >= LOCK:
                    retire(window)
                    del windows[key]
            if step == "pin" and len(windows) >= 128:
                raise Limited()
            result, status = await asyncio.to_thread(
                steps.advance, tab, digest(cookie), ticket, step, data,
                req.headers["X-Forwarded-For"], req.headers.get("User-Agent", "Браузер")[:100],
            )
        if isinstance(result, dict):
            return web.json_response(result, status=status)
        device, fresh = result
        cookie = fresh or cookie
        token = secrets.token_urlsafe(32)
        windows[token] = Window(device, cookie, clock())
        bind_permit(windows[token], token, cookie)
        response = web.json_response({"window": token})
        response.set_cookie(COOKIE, cookie, secure=True, httponly=True, samesite="Strict",
                            path="/", max_age=TRUST)
        return response

    def accept_vote(data):
        if not isinstance(data, dict) or set(data) != {"id", "revision", "round", "votes", "groups"}:
            raise web.HTTPBadRequest()
        if not isinstance(data["id"], str) or any(type(data[k]) is not int for k in ("revision", "round")):
            raise web.HTTPBadRequest()
        if any(not isinstance(data[k], list) for k in ("votes", "groups")):
            raise web.HTTPBadRequest()
        return review(data)

    async def protected(req):
        operation = req.path.rsplit("/", 1)[-1]
        cookie = req.cookies.get(COOKIE)
        token = req.headers.get("X-Agent-Window")
        resume = operation in ("resume", "lock", "hide", "logout")
        window = valid(token, cookie, resume=resume)
        if not window:
            raise web.HTTPUnauthorized()
        permit = window.permit
        data = await body(req) if req.method == "POST" else {}
        if window.permit is not permit or valid(token, cookie, resume=resume) is not window:
            raise web.HTTPUnauthorized()
        if operation == "hide":
            if data and (window.hidden is not None or not permit):
                raise web.HTTPUnauthorized()
            if window.hidden is None:
                window.hidden = clock()
            retire(window)
            if data:
                votes = data.get("reviews")
                if set(data) != {"reviews"} or not isinstance(votes, list) or not 1 <= len(votes) <= 6:
                    raise web.HTTPBadRequest()
                for vote in votes:
                    accept_vote(vote)
                owner.devices(window.device, active=True)
        elif operation == "lock":
            retire(window)
            del windows[token]
        elif operation in ("resume", "check"):
            if window.hidden is not None:
                bind_permit(window, token, cookie)
            window.hidden = None
            window.checked = clock()
        elif operation == "state":
            return web.json_response(snapshot())
        elif operation == "preview" and preview:
            window.batch = None
            result = preview(data)
            if "tag" in result:
                ticket = secrets.token_urlsafe(32)
                window.batch = (ticket, result["tag"])
                result["tag"] = ticket
            return web.json_response(result)
        elif req.match_info.get("picture") and pictures:
            permit = window.permit
            image = await pictures[req.match_info["picture"]](req.match_info)
            if not permit():
                raise web.HTTPUnauthorized()
            return await stream(req, image, permit)
        elif req.method == "POST" and controls and operation in controls:
            if operation == "release":
                batch, window.batch = window.batch, None
                if not batch or data.get("tag") != batch[0]:
                    raise Conflict("Повторите расчёт состава")
                data["tag"] = batch[1]
            permit = window.permit
            result = await controls[operation](data, permit)
            if not permit():
                raise web.HTTPUnauthorized()
            owner.devices(window.device, active=True)
            return result
        elif panel and operation in panel:
            return web.json_response(panel[operation]())
        elif operation == "review":
            result = accept_vote(data)
            owner.devices(window.device, active=True)
            return web.json_response(result)
        elif operation in ("devices", "revoke", "logout", "active"):
            target = ""
            if operation == "revoke":
                target = data.get("id")
                if not isinstance(target, str) or not re.fullmatch("others|[0-9a-f]{24}", target):
                    raise web.HTTPBadRequest()
                if target == window.device:
                    raise web.HTTPBadRequest()
            if operation == "logout":
                target = window.device
            if target == "others":
                async with signing_in:
                    if not valid(token, cookie):
                        raise web.HTTPUnauthorized()
                    rows = owner.devices(window.device, target, active=True)
                    if rows is not None:
                        steps.revoke_others(window.device)
            else:
                rows = owner.devices(window.device, target, active=operation != "devices")
            if rows is None:
                raise web.HTTPUnauthorized()
            if target:
                allowed = {row["id"] for row in rows}
                for key, item in list(windows.items()):
                    if item.device not in allowed:
                        retire(item)
                        del windows[key]
            if operation in ("devices", "revoke"):
                return web.json_response(rows)
            if operation == "logout":
                response = web.json_response({})
                response.set_cookie(COOKIE, "", max_age=0, secure=True, httponly=True,
                                    samesite="Strict", path="/")
                return response
        else:
            return await stream(req, media(operation), lambda: valid(token, cookie))
        return web.json_response({})

    def asset(filename):
        async def serve(req):
            data = (STATIC / filename).read_bytes()
            if filename == "access.html":
                original = (STATIC / "index.html").read_bytes()
                shell = original[original.index(b'<div id="alert"'):original.index(b"</body>")]
                shell = shell[:shell.index(b'<form id="login"')] + shell[shell.index(b'<div hidden id="shell"'):]
                data = data.replace(b"<!-- PANEL -->", shell)
            return web.Response(body=data, content_type={
                ".html": "text/html", ".js": "text/javascript", ".css": "text/css",
                ".webmanifest": "application/manifest+json", ".ico": "image/x-icon",
            }[Path(filename).suffix])
        return serve

    for path, file in (("/", "access.html"), ("/access.js", "access.js"),
                       ("/access.css", "access.css"), ("/app.webmanifest", "app.webmanifest"),
                       ("/favicon.ico", "favicon.ico")):
        app.router.add_get(path, asset(file), allow_head=False)
    if panel:
        for filename in ("app.js", "style.css"):
            app.router.add_get("/" + filename, asset(filename), allow_head=False)
        for name in ("round", "catalog", "palette", "pipeline", "queue"):
            app.router.add_get("/api/panel/" + name, protected, allow_head=False)
        app.router.add_post("/api/panel/preview", protected)
        for name in controls or ():
            app.router.add_post("/api/panel/" + name, protected)
        if pictures:
            app.router.add_get(r"/api/panel/{picture:avatar}/{peer:-?[0-9]{1,20}}/{photo:[0-9]{1,20}}",
                               protected, allow_head=False)
            app.router.add_get(r"/api/panel/{picture:reaction-art}/{doc:[0-9]{1,20}}",
                               protected, allow_head=False)
    app.router.add_get("/api/mode", mode, allow_head=False)
    for step in ("start", "password", "code", "pin"):
        app.router.add_post("/api/login/" + step, login)
    for path in ("state", "devices", "media/{key:[a-f0-9]{64}}"):
        app.router.add_get("/api/" + path, protected, allow_head=False)
    for path in ("hide", "resume", "check", "active", "lock", "logout", "revoke", "review"):
        app.router.add_post("/api/" + path, protected)
    return app
