"""Local terminal only. Keep the web key file outside backups of application data."""

import argparse
import os
import sqlite3
import sys
import time
from contextlib import closing
from getpass import getpass
from pathlib import Path

import pyotp
import segno
from cryptography.fernet import Fernet

from .web_owner import Owner


def open_owner(initialize=False):
    data = Path(os.environ["AGENT_WEB_DATA"])
    keys = Path(os.environ["AGENT_WEB_KEYS"])
    if not data.is_absolute() or not keys.is_absolute() or keys.resolve().is_relative_to(data.resolve()):
        raise ValueError("Use separate absolute paths for web data and keys")
    path = data / "owner.sqlite3"
    if initialize:
        data.mkdir(mode=0o700, exist_ok=True)
        if not path.exists() and not keys.exists():
            fd = os.open(keys, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(Fernet.generate_key() + b"\n" + Fernet.generate_key())
    if not keys.is_file() or not data.is_dir() or (not initialize and not path.is_file()):
        raise ValueError("Missing web configuration")
    if os.name == "posix" and (keys.stat().st_mode | data.stat().st_mode) & 0o077:
        raise ValueError("Private web paths required")
    key, pepper = keys.read_bytes().splitlines()
    owner = Owner(path, key, pepper)
    with closing(sqlite3.connect(path)) as db:
        row = db.execute("SELECT secret FROM owner").fetchone()
    if row:
        owner.seal.decrypt(row[0])
    elif not initialize:
        raise ValueError("Web enrollment required")
    return owner, bool(row)


def revoke(owner):
    with owner.tx() as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS login_revocation (
                id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL)
        """)
        db.execute("""
            INSERT INTO login_revocation VALUES (1,1)
            ON CONFLICT(id) DO UPDATE SET revision=revision+1
        """)
        db.execute("DELETE FROM devices")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["setup", "revoke"])
    args = parser.parse_args()
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        parser.error("Interactive terminal required")
    os.umask(0o077)
    owner, configured = open_owner(args.action == "setup")
    if args.action == "revoke":
        revoke(owner)
        return
    previous = None
    if configured:
        previous = tuple(getpass(prompt) for prompt in (
            "Previous password: ", "Previous PIN: "
        ))
    login = input("Login: ").strip()
    password = getpass("New password (14+ characters): ")
    pin = getpass("New PIN (6 digits): ")
    if password != getpass("Repeat password: ") or pin != getpass("Repeat PIN: "):
        parser.error("Confirmation mismatch")
    secret = pyotp.random_base32()
    uri = pyotp.TOTP(secret).provisioning_uri(name=login, issuer_name="Agent Hub")
    start = time.monotonic()
    segno.make(uri, micro=False).terminal(compact=True)
    if previous:
        previous += (getpass("Previous TOTP or recovery code: "),)
    code = getpass("New Google Authenticator code: ")
    if time.monotonic() - start >= 600:
        parser.error("Enrollment expired")
    try:
        codes = owner.enroll(secret, login, password, pin, code, previous)
    except ValueError:
        parser.error("Enrollment rejected")
    print("Save these one-use recovery codes. Wait for the next TOTP before logging in.")
    print(*codes, sep="\n")


if __name__ == "__main__":
    main()
