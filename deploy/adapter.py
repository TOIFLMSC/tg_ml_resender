"""Snapshot durable metadata and legacy media. Managed files can be fetched again."""

import hashlib
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

DB = "app.sqlite3"


def required(db):
    managed = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='parts'"
    ).fetchone()
    for post, source, items in db.execute("SELECT id,source,items FROM posts WHERE invalid=0"):
        import json

        for item in json.loads(items):
            key = item["key"]
            if (
                not isinstance(key, str)
                or len(key) != 64
                or any(c not in "0123456789abcdef" for c in key)
            ):
                raise ValueError("Invalid key")
            if (
                managed
                and item.get("transfer")
                and item.get("origin")
                and item.get("pos")
                and item.get("fingerprint")
                and db.execute(
                    "SELECT 1 FROM parts WHERE id=? AND post=? AND source=? AND key=? AND slot=?",
                    (item["transfer"], post, source, key, item["pos"]),
                ).fetchone()
            ):
                continue
            yield (key,)


def verify(folder):
    with closing(sqlite3.connect((folder / DB).resolve().as_uri() + "?mode=ro", uri=True)) as db:
        if (
            db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
            or db.execute("PRAGMA foreign_key_check").fetchone()
        ):
            raise ValueError("Database integrity failed")
        v = db.execute("PRAGMA user_version").fetchone()[0]
        if v == 0:
            if db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchone():
                raise ValueError("Unexpected initial schema")
            return
        if v != 1:
            raise ValueError("Unknown schema")
        for table in ["posts", "settings", "offers", "events", "predictions"]:
            db.execute("SELECT 1 FROM " + table + " LIMIT 1")
        if db.execute(
            "SELECT 1 FROM offers WHERE state IN ('approved','publishing','sent') AND vote IS NOT 1"
        ).fetchone():
            raise ValueError("Missing owner approval")
        for (key,) in required(db):
            if (
                not isinstance(key, str)
                or len(key) != 64
                or any(c not in "0123456789abcdef" for c in key)
            ):
                raise ValueError("Invalid file id")
            with (folder / "media" / key).open("rb") as f:
                if hashlib.file_digest(f, "sha256").hexdigest() != key:
                    raise ValueError("Media mismatch")


def snapshot(src, dest):
    import shutil

    with (
        closing(sqlite3.connect(src / DB)) as original,
        closing(sqlite3.connect(dest / DB)) as target,
    ):
        original.backup(target)
    (dest / DB).chmod(0o660)
    with closing(sqlite3.connect(src / DB)) as db:
        if db.execute("PRAGMA user_version").fetchone()[0]:
            (dest / "media").mkdir(exist_ok=True)
            for (key,) in required(db):
                if len(key) != 64 or any(c not in "0123456789abcdef" for c in key):
                    raise ValueError("Invalid key")
                shutil.copyfile(src / "media" / key, dest / "media" / key)
                (dest / "media" / key).chmod(0o660)


def main(args):
    op, *paths = args
    paths = list(map(Path, paths))
    if op == "verify":
        return verify(paths[0])
    data = Path(os.environ["PULL_CD_DATA"])
    if op == "stage":
        root = paths[0]
        subprocess.run([sys.executable, "-m", "venv", "--copies", root / "runtime"], check=True)
        exe = root / "runtime/bin/python"
        subprocess.run(
            [
                exe,
                "-m",
                "pip",
                "install",
                "--no-index",
                "--find-links",
                root / "install-inputs",
                "-r",
                root / "requirements.txt",
            ],
            check=True,
        )
        subprocess.run([exe, "-m", "pip", "check"], check=True)
        subprocess.run([exe, "-B", "-c", "from app.server import make_app"], cwd=root, check=True)
    elif op == "can-stop":
        if (data / DB).exists():
            with closing(sqlite3.connect(data / DB)) as db:
                if (
                    db.execute("PRAGMA user_version").fetchone()[0]
                    and db.execute(
                        "SELECT 1 FROM offers WHERE state IN ('sending','publishing')"
                    ).fetchone()
                ):
                    return 75
    elif op == "snapshot":
        if (data / DB).exists():
            snapshot(data, paths[0])
        else:
            with closing(sqlite3.connect(paths[0] / DB)) as db:
                db.execute("PRAGMA user_version=0")
    elif op == "migrate":
        release, candidate = paths
        verify(candidate)
        subprocess.run(
            [
                release / "runtime/bin/python",
                "-B",
                "-c",
                "from app.store import Store;import sys;Store(sys.argv[1]).db.close()",
                candidate,
            ],
            cwd=release,
            check=True,
        )
        verify(candidate)
    elif op == "apply":
        verify(paths[0])
        snapshot(paths[0], data)
        if (data / "media").exists():
            (data / "media").chmod(0o2770)
    elif op == "start":
        root = paths[0].resolve()
        os.chdir(root)
        exe = root / "runtime/bin/python"
        # The controller drops CREDENTIALS_DIRECTORY from its child environment.
        # systemd expands %d for the app unit before the controller starts.
        if not os.environ.get("RESENDER_CONFIG"):
            os.environ["RESENDER_CONFIG"] = str(
                Path(os.environ["CREDENTIALS_DIRECTORY"]) / "app-config"
            )
        os.execv(exe, [str(exe), "-B", "-m", "app.server"])
    else:
        raise ValueError(op)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
