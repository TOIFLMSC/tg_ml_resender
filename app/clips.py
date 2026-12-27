"""Private, seekable review copies. Never serve or modify a Telegram original."""

import base64
import hashlib
import json
import re
import secrets
import time

from aiohttp import web

from .store import Conflict

MAX_VIDEO = 35_000_000
CHUNK_VIDEO = 2_000_000
DIGEST = re.compile("[a-f0-9]{64}")


def file_for(flow, key):
    return flow.preview / (key + ".mp4")


def clip_info(flow, key):
    row = flow.db.execute("SELECT * FROM review_clips WHERE key=?", (key,)).fetchone()
    if row:
        path = file_for(flow, key)
        if path.is_file() and path.stat().st_size == row["size"]:
            return row
    return None


def cleanup(flow, pressure=False):
    # A rated copy is recoverable, unlike a vote. Keep the current deck intact.
    cutoff = time.time() - (0 if pressure else 900)
    rows = flow.db.execute(
        """SELECT key FROM review_clips c WHERE created<? AND NOT EXISTS(
        SELECT 1 FROM parts r JOIN posts p ON p.id=r.post WHERE r.key=c.key
        AND p.invalid=0 AND p.review IS NULL AND r.history=0 AND r.stage!='retired'
        AND NOT EXISTS(SELECT 1 FROM offers WHERE post=p.id)
        AND p.id NOT IN (SELECT value FROM json_each(?))
        AND (?=0 OR EXISTS(SELECT 1 FROM settings WHERE key='audit:'||p.id AND value='true')))""",
        (cutoff, json.dumps(flow.s.get("duplicates", []) if flow.s.get("mode", "closed") == "closed"
                            else []), int(flow.s.get("mode") == "auto")),
    ).fetchall()
    with flow.db:
        for (key,) in rows:
            file_for(flow, key).unlink(missing_ok=True)
            flow.db.execute("DELETE FROM review_clips WHERE key=?", (key,))
    for path in flow.preview.glob("*.upload"):
        if path.stat().st_mtime < time.time() - 3600:
            path.unlink(missing_ok=True)


def receive_clip(flow, data):
    key, digest = data["key"], data["digest"]
    total, offset = data["total"], data["offset"]
    seconds, source = data["seconds"], data["source_seconds"]
    if not (
        DIGEST.fullmatch(key)
        and DIGEST.fullmatch(digest)
        and type(total) is int
        and 12 <= total <= MAX_VIDEO
        and type(offset) is int
        and 0 <= offset <= total
        and type(seconds) in (int, float)
        and 0 < seconds <= 300.1
        and type(source) in (int, float)
        and 0 < source < 1e8
        and seconds <= source + 0.15
    ):
        raise Conflict("Неверные параметры видео")
    row = flow.db.execute("SELECT * FROM parts WHERE id=? AND key=?", (data["id"], key)).fetchone()
    if (
        not row
        or row["history"]
        or row["stage"] != "verified"
        or not flow.current(row)
        or json.loads(row["doc"])["item"]["kind"] != "video"
    ):
        raise Conflict("Устаревшее видео")
    if flow.mode != "running":
        return {"paused": True}
    current = clip_info(flow, key)
    if current and current["digest"] == digest:
        return {"offset": total}
    partial = flow.preview / (key + "-" + digest + ".upload")
    size = partial.stat().st_size if partial.exists() else 0
    try:
        raw = base64.b64decode(data["chunk"], validate=True)
    except ValueError as exc:
        raise Conflict("Повреждённая часть видео") from exc
    if len(raw) > CHUNK_VIDEO or offset + len(raw) > total or size > total:
        raise Conflict("Неверный размер части")
    # A worker can reconnect after the final write but before verification.
    if size == total:
        raw = b""
    elif size != offset or not raw:
        return {"offset": size}
    if raw and not offset and raw[4:8] != b"ftyp":
        raise Conflict("Нужен файл MP4")

    def room():
        used, free, _ = flow.space()
        return min(free - flow.limits["server_reserve"], flow.limits["vps"] - used) - flow.reserved

    if total - size > room():
        cleanup(flow, True)
        if total - size > room():
            return {"paused": True}
    with partial.open("ab") as f:
        f.write(raw)
    size += len(raw)
    if size == total:
        with partial.open("rb") as f:
            if f.read(8)[4:] != b"ftyp":
                raise Conflict("Нужен файл MP4")
            f.seek(0)
            actual = hashlib.file_digest(f, "sha256").hexdigest()
        if actual != digest:
            partial.unlink()
            raise Conflict("Ошибка проверки видео")
        partial.replace(file_for(flow, key))
        with flow.db:
            flow.db.execute(
                "INSERT OR REPLACE INTO review_clips VALUES(?,?,?,?,?,?)",
                (key, digest, total, seconds, source, int(time.time())),
            )
    return {"offset": size}


class Playback:
    """Grant a short, per-video browser cookie after ordinary owner authentication."""

    def __init__(self, flow):
        self.flow = flow
        self.grants = {}

    async def issue(self, req):
        key = req.match_info["key"]
        if not DIGEST.fullmatch(key):
            raise web.HTTPNotFound()
        row = clip_info(self.flow, key)
        if not row:
            return web.json_response({"pending": True})
        now = time.monotonic()
        self.grants = {k: v for k, v in self.grants.items() if v[0] > now}
        if len(self.grants) >= 256:
            self.grants.pop(next(iter(self.grants)))
        handle = secrets.token_hex(16)
        secret = secrets.token_hex(24)
        self.grants[handle] = (now + 900, key, secret)
        url = "/api/play/" + handle
        response = web.json_response(
            {"url": url, "seconds": row["seconds"], "source_seconds": row["source_seconds"]}
        )
        response.set_cookie("play", secret, max_age=900, path=url, httponly=True, samesite="Strict")
        return response

    def authorize(self, req):
        grant = self.grants.get(req.match_info.get("handle"))
        if not (
            grant
            and grant[0] > time.monotonic()
            and req.headers.get("Sec-Fetch-Site") == "same-origin"
            and req.headers.get("Sec-Fetch-Dest") == "video"
            and secrets.compare_digest(req.cookies.get("play", "").encode(), grant[2].encode())
        ):
            raise web.HTTPUnauthorized()
        return grant[1]

    async def stream(self, req):
        key = self.authorize(req)
        if not clip_info(self.flow, key):
            raise web.HTTPNotFound()
        return web.FileResponse(
            file_for(self.flow, key),
            headers={"Content-Type": "video/mp4", "Cross-Origin-Resource-Policy": "same-origin"},
        )

    async def revoke(self, req):
        self.grants.clear()
        return web.json_response({"ok": True})
