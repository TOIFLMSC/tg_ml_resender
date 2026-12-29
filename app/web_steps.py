"""Short-lived, single-use challenges for the public owner login."""

import re
import secrets
from dataclasses import dataclass

from aiohttp import web

from .web_owner import TRUST, Limited, digest, matches, required

TTL = 180
MAX_PENDING = 64
MAX_FAILURES = 5
FIRST = {"full": "password", "code": "code", "pin": "pin"}
FIELDS = {"password": {"login", "password"}, "code": {"code"}, "pin": {"pin"}}


@dataclass
class Challenge:
    tab: str
    cookie: str
    device: str | None
    revision: tuple[str | None, int]
    mode: str
    step: str
    expires: float
    failures: int = 0


def validate(step, data):
    if set(data) != FIELDS[step] or not all(isinstance(v, str) for v in data.values()):
        raise web.HTTPBadRequest()
    if step == "password":
        if not 1 <= len(data["login"].strip()) <= 128 or not 1 <= len(data["password"]) <= 512:
            raise web.HTTPBadRequest()
    elif step == "code":
        if not re.fullmatch(r"[0-9]{6}|[a-f0-9]{24}", data["code"]):
            raise web.HTTPBadRequest()
    elif not re.fullmatch(r"[0-9]{6}", data["pin"]):
        raise web.HTTPBadRequest()


def identity(db, cookie):
    owner = db.execute("SELECT * FROM owner").fetchone()
    device = db.execute("SELECT * FROM devices WHERE token=?", (cookie,)).fetchone()
    revision = None
    if owner:
        revision = digest("\0".join((owner["login"], owner["password"], owner["pin"],
                                    owner["secret"].hex())))
    # Older databases acquire this table only on the first administrative revoke.
    revoked = 0
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='login_revocation'").fetchone():
        revoked = db.execute("SELECT revision FROM login_revocation WHERE id=1").fetchone()[0]
    return owner, device, (revision, revoked)


def check_limits(db, buckets, now):
    for bucket in buckets:
        limit = db.execute("SELECT retry FROM limits WHERE bucket=?", (bucket,)).fetchone()
        if limit and limit[0] > now:
            raise Limited()


def record_failure(db, buckets, device, now):
    db.execute("DELETE FROM limits WHERE retry<?", (now - 3600,))
    for bucket in buckets:
        db.execute("""
            INSERT INTO limits VALUES (?,1,?)
            ON CONFLICT(bucket) DO UPDATE SET failures=failures+1,
            retry=?+min(300,1<<min(failures,9))
        """, (bucket, now + 1, now))
    if device:
        db.execute("UPDATE devices SET failures=failures+1 WHERE id=?", (device,))
        db.execute("DELETE FROM devices WHERE id=? AND failures>=5", (device,))


class Steps:
    def __init__(self, owner, clock):
        self.owner = owner
        self.clock = clock
        self.pending = {}

    def revoke_others(self, device):
        self.pending = {key: item for key, item in self.pending.items() if item.device == device}

    def issue(self, state):
        ticket = secrets.token_urlsafe(32)
        self.pending[ticket] = state
        return {"step": state.step, "challenge": ticket, "qr_enabled": False}

    def begin(self, tab, cookie):
        now = self.clock()
        for key, item in list(self.pending.items()):
            if item.expires <= now or item.tab == tab:
                del self.pending[key]
        if len(self.pending) >= MAX_PENDING:
            raise Limited()
        with self.owner.tx() as db:
            _, device, revision = identity(db, cookie)
            mode = required(device, int(self.owner.clock()))
        return self.issue(Challenge(tab, cookie, device["id"] if device else None,
                                    revision, mode, FIRST[mode], now + TTL))

    def advance(self, tab, cookie, ticket, step, data, address, name):
        validate(step, data)
        state = self.pending.get(ticket)
        if not state or state.tab != tab or state.cookie != cookie or state.step != step:
            raise web.HTTPGone()
        del self.pending[ticket]
        if self.clock() >= state.expires:
            raise web.HTTPGone()
        try:
            result = self.verify(state, data, address, name)
        except Limited:
            self.pending[ticket] = state
            raise
        if result:
            return result, 200
        if result is None:
            state.failures += 1
            if state.failures >= MAX_FAILURES:
                raise web.HTTPGone()
            return self.issue(state), 401
        state.step = "code" if step == "password" else "pin"
        return self.issue(state), 200

    def verify(self, state, data, address, name):
        with self.owner.tx() as db:
            now = int(self.owner.clock())
            owner, device, revision = identity(db, state.cookie)
            device_id = device["id"] if device else None
            if (revision != state.revision or device_id != state.device
                    or required(device, now) != state.mode):
                raise web.HTTPGone()
            buckets = ["account", "ip:" + digest(address)]
            if device:
                buckets.append("device:" + device_id)
            check_limits(db, buckets, now)
            if not owner:
                good = False
            elif state.step == "password":
                good = matches(owner["password"], data["password"]) and secrets.compare_digest(
                    owner["login"].encode(), data["login"].strip().encode()
                )
            elif state.step == "code":
                good = self.owner.factor(db, owner, data["code"], now)
            else:
                good = matches(owner["pin"], self.owner.pin(data["pin"]))
            if self.clock() >= state.expires:
                raise web.HTTPGone()
            if not good:
                record_failure(db, buckets, device_id, now)
                return None
            if state.step != "pin":
                return False
            now = int(self.owner.clock())
            if required(device, now) != state.mode:
                raise web.HTTPGone()
            db.executemany("DELETE FROM limits WHERE bucket=?", [(b,) for b in buckets])
            if state.mode == "full":
                db.execute("DELETE FROM devices WHERE used<=? OR id=?", (now - TRUST, device_id))
                token = secrets.token_urlsafe(32)
                device_id = secrets.token_hex(12)
                db.execute("INSERT INTO devices VALUES (?,?,?,?,?,0)",
                           (device_id, digest(token), name, now, now))
            else:
                token = None
                db.execute("UPDATE devices SET used=?,verified=?,failures=0 WHERE id=?",
                           (now, now if state.mode == "code" else device["verified"], device_id))
            return device_id, token
