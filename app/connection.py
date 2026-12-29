"""Owner-only QR handshake. The QR token stays in RAM until expiry or cancellation."""

import asyncio
import os
import secrets
import struct
import time
from dataclasses import dataclass
from pathlib import Path

import segno
from telethon import TelegramClient
from telethon.errors import (
    FloodWaitError,
    PasswordHashInvalidError,
    RPCError,
    SessionPasswordNeededError,
)
from telethon.sessions import StringSession

from .store import Conflict
from .telegram import Reader


@dataclass(frozen=True)
class VerifiedAlbum:
    reader: Reader
    source: str
    messages: list
    checked: float


class TelegramConnection:
    def __init__(self, store, cfg):
        self.s = store
        self.cfg = cfg
        self.path = Path(cfg["qr_session"]) if cfg.get("qr_session") else None
        self.reader = None
        self.listener = None
        self.task = None
        self.password = None
        self.attempt = None
        self.permit = None
        self.state = {"phase": "idle"}
        self.retry_at = 0

    def restore(self):
        if self.path and self.path.exists():
            try:
                self.attach(StringSession(self.path.read_text(encoding="ascii")))
            except (ValueError, OSError, struct.error):
                with self.s.db:
                    self.s.put("reader", "expired")
                    self.s.put("catalog", {"folders": [], "channels": []})
        elif self.cfg.get("session"):
            self.attach(self.cfg["session"])

    def attach(self, session):
        owner = self.cfg.get("owner") or self.s.get("telegram_owner")
        if not owner:
            raise ValueError("Missing bound account")
        self.reader = Reader(self.s, {**self.cfg, "session": session, "owner": owner})
        self.listener = asyncio.create_task(self.reader.run())
        self.state = {"phase": "connected"}

    @property
    def connected(self):
        return self.listener is not None and not self.listener.done()

    @property
    def ready(self):
        return self.connected and self.reader.ready and self.reader.client.is_connected()

    async def album_thumbs(self, post, positions):
        return await self.reader.album_thumbs(post, positions) if self.ready else {}

    async def restore_item(self, post, item, verified):
        if not self.ready or self.reader is not verified.reader or post["source"] != verified.source:
            raise OSError("Reader changed")
        # Reuse only inside this send. Long uploads still refresh expired references.
        await self.reader.materialize(post["source"], item, item["key"],
                                      part=verified.messages, verified_at=verified.checked)

    async def verify(self, post):
        if not self.ready:
            raise OSError("Reader offline")
        reader = self.reader
        messages = await reader.verify(post)
        if self.reader is not reader or not self.ready:
            raise OSError("Reader changed")
        return VerifiedAlbum(reader, post["source"], messages, time.monotonic()) if messages else None

    async def close(self):
        for task in [self.listener, self.task]:
            if task and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self.state = {"phase": "idle"}

    def cancel_window(self, permit):
        if permit and self.permit is permit and self.task and not self.task.done():
            self.task.cancel()

    async def action(self, data, *, permit=None):
        op = data["op"]
        if op == "start":
            if not self.path or self.connected:
                raise Conflict("Вход недоступен")
            if time.time() < self.retry_at:
                raise Conflict("Telegram ограничил попытки. Повторите позже.")
            if self.task and not self.task.done():
                if self.permit and not self.permit():
                    raise Conflict("Дождитесь отмены предыдущей попытки")
                if permit or self.permit:
                    raise Conflict("Другая попытка входа уже открыта")
                return {"attempt": self.attempt, **self.state}
            self.attempt = secrets.token_urlsafe(18)
            self.permit = permit
            self.state = {"phase": "starting"}
            self.task = asyncio.create_task(self.login())
        elif not self.attempt or data.get("attempt") != self.attempt:
            raise Conflict("Попытка входа устарела")
        elif self.permit is not permit:
            raise Conflict("Попытка входа принадлежит другому окну")
        elif op == "cancel":
            current = self.attempt
            if self.task and not self.task.done():
                self.task.cancel()
                await asyncio.gather(self.task, return_exceptions=True)
            if current != self.attempt:
                return {"attempt": None, "phase": "idle"}
            if not self.connected:
                self.state = {"phase": "idle"}
            self.attempt = None
            self.permit = None
        elif op == "password":
            value = data["password"]
            if (
                not isinstance(value, str)
                or not 0 < len(value) <= 1024
                or not self.password
                or self.password.done()
            ):
                raise Conflict("Telegram не ожидает пароль")
            self.state = {"phase": "verifying"}
            self.password.set_result(value)
        elif op != "poll":
            raise Conflict("Неизвестное действие")
        return {"attempt": self.attempt, **self.state}

    async def login(self):
        permit = self.permit
        attempt = self.attempt
        try:
            async with asyncio.timeout(240):
                client = TelegramClient(
                    StringSession(),
                    int(self.cfg["api_id"]),
                    self.cfg["api_hash"],
                    device_model="TG ML Resender",
                    receive_updates=True,
                    flood_sleep_threshold=0,
                )
                try:
                    await client.connect()
                    user = await self.scan(client)
                    if not user:
                        self.state = {"phase": "expired"}
                        return
                    expected = self.cfg.get("owner") or self.s.get("telegram_owner")
                    if user.bot or (expected and expected != user.id):
                        self.state = {"phase": "mismatch"}
                        await client.log_out()
                        return
                    saved = client.session.save()
                finally:
                    await client.disconnect()
                if attempt != self.attempt or (permit and not permit()):
                    self.state = {"phase": "expired"}
                    return
                self.bind(user.id, saved)
        except FloodWaitError as exc:
            self.retry_at = time.time() + exc.seconds
            self.state = {"phase": "limited", "seconds": exc.seconds}
        except TimeoutError:
            self.state = {"phase": "expired"}
        except (RPCError, OSError, ValueError, TypeError, RuntimeError, AttributeError):
            self.state = {"phase": "failed"}
        finally:
            self.password = None
            if self.state.get("image"):
                self.state = {"phase": "expired"}

    async def scan(self, client):
        for _ in range(5):
            self.state = {"phase": "starting"}
            try:
                qr = await client.qr_login()
                self.state = {
                    "phase": "scanning",
                    "image": segno.make(qr.url, micro=False).png_data_uri(scale=7, border=4),
                    "expires": qr.expires.timestamp(),
                }
                return await qr.wait()
            except TimeoutError:
                continue
            except SessionPasswordNeededError:
                for retry in range(3):
                    self.password = asyncio.get_running_loop().create_future()
                    self.state = {"phase": "password", "retry": bool(retry)}
                    try:
                        return await client.sign_in(password=await self.password)
                    except PasswordHashInvalidError:
                        continue
                raise Conflict("Password failed")
        return None

    def bind(self, owner, saved):
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        session = StringSession(saved)
        tmp = self.path.with_suffix(".tmp-" + secrets.token_hex(8))
        try:
            with os.fdopen(
                os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="ascii"
            ) as f:
                f.write(saved)
            with self.s.db:
                self.s.put("telegram_owner", owner)
                self.s.put("catalog_time", 0)
            tmp.replace(self.path)
        finally:
            tmp.unlink(missing_ok=True)
        self.attach(session)
