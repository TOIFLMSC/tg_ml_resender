"""Owner credentials and durable device trust for the optional web listener."""

import base64
import hashlib
import hmac
import re
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager

import pyotp
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from cryptography.fernet import Fernet

DAY = 86400
TRUST = 30 * DAY
LOCK = 300
COOKIE = "__Host-agent-hub"
HASH = PasswordHasher(time_cost=3, memory_cost=32768, parallelism=1)


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def required(device, now):
    if not device or not 0 <= now - device["used"] < TRUST:
        return "full"
    if now - device["used"] >= 7 * DAY or not 0 <= now - device["verified"] < TRUST:
        return "code"
    return "pin"


def matches(encoded, value):
    try:
        return HASH.verify(encoded, value)
    except VerifyMismatchError:
        return False


def counter(secret, code, now):
    if re.fullmatch("[0-9]{6}", code):
        try:
            return pyotp.TOTP(secret).verify_and_get_timecode(code, for_time=now, valid_window=1)
        except pyotp.exceptions.OTPVerificationError:
            pass
    return -1


class Limited(Exception):
    pass


class Owner:
    def __init__(self, path, key, pepper, clock=time.time):
        self.path = path
        self.clock = clock
        self.seal = Fernet(key)
        self.pepper = base64.urlsafe_b64decode(pepper)
        if len(self.pepper) != 32 or self.pepper == base64.urlsafe_b64decode(key):
            raise ValueError("Invalid web keys")
        with closing(sqlite3.connect(path)) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS owner (
                    id INTEGER PRIMARY KEY CHECK(id=1), login TEXT, password TEXT,
                    pin TEXT, secret BLOB, last_counter INTEGER);
                CREATE TABLE IF NOT EXISTS codes (code TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS devices (
                    id TEXT PRIMARY KEY, token TEXT UNIQUE, name TEXT, used INTEGER,
                    verified INTEGER, failures INTEGER DEFAULT 0);
                CREATE TABLE IF NOT EXISTS limits (
                    bucket TEXT PRIMARY KEY, failures INTEGER, retry INTEGER);
            """)

    @contextmanager
    def tx(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            yield db

    def pin(self, value):
        return hmac.digest(self.pepper, value.encode(), "sha256")

    def device(self, token):
        if not token:
            return None
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            return db.execute("SELECT * FROM devices WHERE token=?", (digest(token),)).fetchone()

    def factor(self, db, owner, code, now):
        if re.fullmatch("[a-f0-9]{24}", code):
            return bool(db.execute("DELETE FROM codes WHERE code=?", (digest(code),)).rowcount)
        count = counter(self.seal.decrypt(owner["secret"]).decode(), code, now)
        return bool(db.execute(
            "UPDATE owner SET last_counter=? WHERE last_counter<?", (count, count)
        ).rowcount)

    def enroll(self, secret, login, password, pin, code, previous=None):
        login = login.strip()
        if not login or len(login) > 128 or not 14 <= len(password) <= 512:
            raise ValueError("Invalid credentials")
        if not re.fullmatch("[0-9]{6}", pin):
            raise ValueError("Invalid PIN")
        codes = [secrets.token_hex(12) for _ in range(8)]
        with self.tx() as db:
            now = int(self.clock())
            count = counter(secret, code, now)
            if count < 0:
                raise ValueError("Invalid new code")
            old = db.execute("SELECT * FROM owner").fetchone()
            if old and not (
                previous and matches(old["password"], previous[0])
                and matches(old["pin"], self.pin(previous[1]))
                and self.factor(db, old, previous[2], now)
            ):
                raise ValueError("Invalid previous credentials")
            db.execute("DELETE FROM devices")
            db.execute("DELETE FROM codes")
            db.execute("DELETE FROM limits")
            db.execute("INSERT OR REPLACE INTO owner VALUES (1,?,?,?,?,?)", (
                login, HASH.hash(password), HASH.hash(self.pin(pin)),
                self.seal.encrypt(secret.encode()), count,
            ))
            db.executemany("INSERT INTO codes VALUES (?)", [(digest(c),) for c in codes])
        return codes

    def login(self, token, data, address, name):
        with self.tx() as db:
            now = int(self.clock())
            db.execute("DELETE FROM devices WHERE used<=?", (now - TRUST,))
            row = db.execute("SELECT * FROM devices WHERE token=?", (digest(token),)).fetchone()
            mode = required(row, now)
            owner = db.execute("SELECT * FROM owner").fetchone()
            if not owner:
                return None
            buckets = ["account", "ip:" + digest(address)]
            if row:
                buckets.append("device:" + row["id"])
            for bucket in buckets:
                limit = db.execute("SELECT retry FROM limits WHERE bucket=?", (bucket,)).fetchone()
                if limit and limit[0] > now:
                    raise Limited()
            good = mode != "full" or (
                matches(owner["password"], data.get("password", ""))
                and secrets.compare_digest(owner["login"].encode(), data.get("login", "").strip().encode())
            )
            good = good and matches(owner["pin"], self.pin(data.get("pin", "")))
            if good and mode != "pin":
                good = self.factor(db, owner, data.get("code", "").strip(), now)
            if not good:
                db.execute("DELETE FROM limits WHERE retry<?", (now - 3600,))
                for bucket in buckets:
                    db.execute("""
                        INSERT INTO limits VALUES (?,1,?)
                        ON CONFLICT(bucket) DO UPDATE SET failures=failures+1,
                        retry=?+min(300,1<<min(failures,9))
                    """, (bucket, now + 1, now))
                if row:
                    db.execute("UPDATE devices SET failures=failures+1 WHERE id=?", (row["id"],))
                    db.execute("DELETE FROM devices WHERE failures>=5")
                return None
            db.executemany("DELETE FROM limits WHERE bucket=?", [(b,) for b in buckets])
            if not row:
                token = secrets.token_urlsafe(32)
                db.execute("INSERT INTO devices VALUES (?,?,?,?,?,0)", (
                    secrets.token_hex(12), digest(token), name, now, now,
                ))
            else:
                db.execute("UPDATE devices SET used=?,verified=?,failures=0 WHERE id=?", (
                    now, now if mode == "code" else row["verified"], row["id"],
                ))
            return token

    def devices(self, current, revoke="", active=False):
        with self.tx() as db:
            now = int(self.clock())
            row = db.execute("SELECT * FROM devices WHERE id=?", (current,)).fetchone()
            if required(row, now) != "pin":
                return None
            if active:
                db.execute("UPDATE devices SET used=? WHERE id=?", (now, current))
            if revoke == "others":
                db.execute("DELETE FROM devices WHERE id<>?", (current,))
            elif revoke:
                db.execute("DELETE FROM devices WHERE id=?", (revoke,))
            return [
                dict(r, current=r["id"] == current)
                for r in db.execute(
                    "SELECT id,name,used FROM devices WHERE used>? ORDER BY used DESC",
                    (now - TRUST,),
                )
            ]
