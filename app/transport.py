"""PC-side resumable transfers and gated, per-encoder extraction."""

import base64
import hashlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import time
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, wait
from contextlib import closing
from pathlib import Path

from .flow import CHUNK, KEY, LIMITS, now


def checksum(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def preview(path, kind):
    if kind == "photo":
        from PIL import Image, ImageOps

        with Image.open(path) as im:
            im.thumbnail((960, 960))
            b = io.BytesIO()
            ImageOps.exif_transpose(im).convert("RGB").save(b, "WEBP", quality=80)
            raw = b.getvalue()
    else:
        raw = subprocess.check_output(
            [
                "ffmpeg",
                "-v",
                "error",
                "-nostdin",
                "-threads",
                "2",
                "-i",
                str(path),
                "-t",
                "10",
                "-vf",
                "fps=12,scale=512:512:force_original_aspect_ratio=decrease:force_divisible_by=2",
                "-c:v",
                "libx264",
                "-threads",
                "2",
                "-pix_fmt",
                "yuv420p",
                "-b:v",
                "600k",
                "-maxrate",
                "900k",
                "-bufsize",
                "1200k",
                "-c:a",
                "aac",
                "-b:a",
                "64k",
                "-movflags",
                "frag_keyframe+empty_moov",
                "-f",
                "mp4",
                "pipe:1",
            ],
            timeout=90,
        )
    if not raw or len(raw) > 2_500_000:
        raise ValueError("Preview size")
    return base64.b64encode(raw).decode("ascii")


def receive(rep, j, limits):
    key, size = j["key"], j["size"]
    if not KEY.fullmatch(key) or not 0 < size <= limits["file"]:
        raise ValueError("Transfer limits")
    path = rep.root / key
    if path.exists() and path.stat().st_size == size and checksum(path) == key:
        return True
    if not j["hold"]:
        return False
    tmp = path.with_suffix(".part")
    start = time.monotonic()
    base = tmp.stat().st_size if tmp.exists() else 0
    if base > size:
        tmp.unlink()
        base = 0
    offset = base
    while offset < size:
        end = min(size, offset + CHUNK) - 1
        if shutil.disk_usage(rep.root).free < limits["pc_reserve"] + end - offset + 1:
            raise BufferError()
        with rep.fetch("media/" + key, span=(offset, end)) as stream:
            if (
                stream.status != 206
                or stream.headers.get("Content-Range") != f"bytes {offset}-{end}/{size}"
            ):
                raise OSError("Range mismatch")
            with tmp.open("ab") as out:
                while offset <= end:
                    chunk = stream.read(min(end - offset + 1, 1024**2))
                    if not chunk:
                        raise OSError("Truncated range")
                    out.write(chunk)
                    offset += len(chunk)
                    time.sleep(
                        max(
                            0,
                            (offset - base) * limits["uploads"] / (limits["pc_mbps"] * 1e6)
                            - (time.monotonic() - start),
                        )
                    )
                out.flush()
                os.fsync(out.fileno())
    if checksum(tmp) != key:
        tmp.unlink()
        raise OSError("SHA-256 mismatch")
    tmp.replace(path)
    return True


def required(cfg, item):
    return sorted(
        {
            name
            for recipe in cfg["recipes"]
            for name in recipe["encoders"]
            if item["kind"] != "photo" or not name.startswith(("audio", "motion"))
        }
    )


def schedule(names, profiles):
    pending = list(dict.fromkeys(names))
    while pending:
        name = pending.pop(0)
        one = profiles[name]
        resources = one["resources"]
        if resources["ram_mib"] > 16384 or resources["vram_mib"] > 10240:
            raise ValueError("Budget")
        pair = [name]
        for other in pending:
            two = profiles[other]
            if one["route"]["device"] == two["route"]["device"]:
                continue
            if all(
                resources[k] + two["resources"][k] <= limit
                for k, limit in (("ram_mib", 16384), ("vram_mib", 10240))
            ):
                pair.append(other)
                pending.remove(other)
                break
        yield pair


def encode(root, cfg, name, items):
    # One PID per grant. Return only bounded vectors and opaque errors.
    from types import SimpleNamespace

    import numpy as np

    from .vision import extract
    from .worker import Gate

    rep = SimpleNamespace(root=Path(root), cfg=cfg)
    vectors = {}
    errors = {}
    gate = Gate(cfg["hub"])
    from mlhub.sdk import Deferred

    try:
        with gate.job(name, len(items)) as check:
            keys = list(items)
            for i, v in enumerate(extract(rep, name, keys, items, check)):
                check(i)
                a = np.asarray(v, dtype="float32").reshape(-1)
                if not a.size or not np.isfinite(a).all():
                    raise ValueError("Invalid vector")
                vectors[keys[i]] = a.tobytes()
    except (InterruptedError, Deferred):
        return vectors, errors, True
    except Exception as exc:  # noqa: BLE001 - failed grant must reach ML Hub before isolation
        if len(vectors) < len(items):
            errors[list(items)[len(vectors)]] = type(exc).__name__
    return vectors, errors, False


def run_encoders(rep, jobs, report):
    from .worker import PROFILES

    requests = {}
    for j in jobs:
        for name in required(rep.cfg, j["item"]):
            if not rep.db.execute(
                "SELECT 1 FROM features WHERE encoder=? AND key=?", (name, j["key"])
            ).fetchone():
                requests.setdefault(name, {})[j["key"]] = j["item"]
    errors = {}
    for pair in schedule(requests, PROFILES):
        if not report(" · ".join(pair)):
            break
        with ProcessPoolExecutor(max_workers=len(pair)) as pool:
            tasks = {
                name: pool.submit(
                    encode, str(rep.root), rep.cfg, name, dict(list(requests[name].items())[:8])
                )
                for name in pair
            }
            while wait(tasks.values(), timeout=25).not_done:
                report(" · ".join(pair))
            for name, t in tasks.items():
                try:
                    vectors, failed, deferred = t.result()
                except Exception as exc:  # noqa: BLE001 - failed encoder process
                    errors[next(iter(requests[name]))] = name + " " + type(exc).__name__
                    continue
                with rep.db:
                    rep.db.executemany(
                        "INSERT OR REPLACE INTO features VALUES(?,?,?)",
                        [(k, name, v) for k, v in vectors.items()],
                    )
                errors.update({k: name + " " + err for k, err in failed.items()})
                if deferred:
                    report("Ожидание ML Hub")
                    return errors
    return errors


class Pipeline:
    def __init__(self, rep):
        self.rep = rep
        self.root = rep.root
        self.db = rep.db
        self.db.executescript("""
           CREATE TABLE IF NOT EXISTS receipts(id INTEGER PRIMARY KEY,key TEXT,post TEXT,history INTEGER,ready INTEGER DEFAULT 0);
           CREATE TABLE IF NOT EXISTS milestones(recipe TEXT PRIMARY KEY,history INTEGER,labels INTEGER,request INTEGER,complete INTEGER,version TEXT);
        """)
        self.limits = LIMITS
        self.phase = "Ожидание"
        self.last_backup = max(
            (
                int(p.stat().st_mtime)
                for p in (self.root / "snapshots").glob("worker-????????.sqlite3")
            ),
            default=0,
        )

    def api(self, op, **data):
        with self.rep.fetch("transfer", dict(op=op, **data)) as stream:
            return json.load(stream)

    def ack(self, j, op, **data):
        return self.api(op, id=j["id"], key=j["key"], **data)

    def usage(self):
        return sum(
            p.stat().st_size
            for p in self.root.iterdir()
            if (KEY.fullmatch(p.stem) and p.suffix in ("", ".part")) and p.is_file()
        )

    def backup(self):
        folder = self.root / "snapshots"
        folder.mkdir(exist_ok=True)
        target = folder / ("worker-" + time.strftime("%Y%m%d") + ".sqlite3")
        temp = folder / "pending.sqlite3"
        if (
            shutil.disk_usage(folder).free
            < self.limits["pc_reserve"] + (self.root / "worker.sqlite3").stat().st_size
        ):
            raise OSError("Backup would use reserved space")
        with closing(sqlite3.connect(temp)) as copy:
            self.db.backup(copy)
            if copy.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise OSError("Backup integrity")
        temp.replace(target)
        for old in sorted(folder.glob("worker-????????.sqlite3"))[:-7]:
            old.unlink()
        self.last_backup = now()

    def poll(self, phase):
        self.phase = phase
        status = {
            "phase": phase,
            "hub": getattr(self, "hub", {}),
            "used": self.usage(),
            "free": shutil.disk_usage(self.root).free,
            "models": {
                name: count
                for name, count in self.db.execute(
                    "SELECT encoder,count(*) FROM features GROUP BY encoder"
                )
            },
            "recipes": [r["id"] for r in self.rep.cfg["recipes"]],
            "versions": [dict(r) for r in self.db.execute("SELECT * FROM milestones")],
            "backup": self.last_backup,
            "speed": getattr(self, "speed", 0),
        }
        # Rotate receipt pages, so an unscored post cannot starve later history.
        offset = getattr(self, "receipt_cursor", 0)
        pairs = [
            list(r)
            for r in self.db.execute(
                "SELECT id,key FROM receipts WHERE id>? ORDER BY id LIMIT 500", (offset,)
            )
        ]
        self.receipt_cursor = pairs[-1][0] if len(pairs) == 500 else 0
        result = self.api("poll", status=status, receipts=pairs)
        self.limits = result["limits"]
        for i, k in result["done"] + result.get("cancelled", []):
            row = self.db.execute(
                "SELECT ready FROM receipts WHERE id=? AND key=?", (i, k)
            ).fetchone()
            if not row or not KEY.fullmatch(k):
                continue
            if [i, k] in result["done"]:
                if not row[0]:
                    continue
                self.api("completed", id=i, key=k)
            if not self.db.execute(
                "SELECT 1 FROM receipts WHERE key=? AND id!=?", (k, i)
            ).fetchone() and not any(j["key"] == k and j["id"] != i for j in result["jobs"]):
                (self.root / k).unlink(missing_ok=True)
            with self.db:
                self.db.execute("DELETE FROM receipts WHERE id=?", (i,))
        return result

    def transfer(self):
        result = self.poll("Синхронизация")
        if result["mode"] != "running":
            return False
        lim = self.limits
        room = min(lim["pc"] - self.usage(), shutil.disk_usage(self.root).free - lim["pc_reserve"])
        selected = []
        keys = set()
        for j in result["jobs"]:
            k = j["key"]
            if k in keys or not KEY.fullmatch(k):
                continue
            path = self.root / k
            part = path.with_suffix(".part")
            need = max(0, j["size"] - sum(p.stat().st_size for p in (path, part) if p.exists()))
            if need > room and need > 0:
                continue
            room -= need
            selected.append(j)
            keys.add(k)
            if len(selected) >= 8:
                break
        if not selected:
            if result["jobs"]:
                self.poll("Недостаточно места на ПК")
            return False
        accepted = []
        started = time.monotonic()
        with ThreadPoolExecutor(max_workers=lim["uploads"]) as pool:
            tasks = [(j, pool.submit(receive, self.rep, j, lim)) for j in selected]
            for j, t in tasks:
                while wait([t], timeout=25).not_done:
                    if self.api("pulse")["mode"] != "running":
                        for _, task in tasks:
                            task.cancel()
                        return False
                try:
                    ok = t.result()
                except BufferError:
                    continue
                except (OSError, ValueError, EOFError) as exc:
                    self.ack(j, "error", error=type(exc).__name__)
                    continue
                if not ok:
                    self.ack(j, "missing")
                    continue
                with self.db:
                    self.db.execute(
                        "INSERT OR REPLACE INTO receipts VALUES(?,?,?,?,0)",
                        (j["id"], j["key"], j["post"], j["history"]),
                    )
                self.ack(j, "verified")
                accepted.append(j)
        moved = sum(j["size"] for j in accepted if j["stage"] == "downloaded")
        if moved:
            self.speed = int(moved / max(0.01, time.monotonic() - started))
        if getattr(self, "hub", {}).get("reason"):
            self.poll(self.hub["reason"])
            return False
        errors = run_encoders(self.rep, accepted, lambda msg: self.poll(msg)["mode"] == "running")
        complete = []
        for j in accepted:
            k = j["key"]
            if k in errors:
                self.ack(j, "error", error=errors[k])
                continue
            names = required(self.rep.cfg, j["item"])
            if not names or any(
                not self.db.execute(
                    "SELECT 1 FROM features WHERE key=? AND encoder=?", (k, n)
                ).fetchone()
                for n in names
            ):
                continue
            try:
                pic = None if j["history"] else preview(self.root / k, j["item"]["kind"])
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                self.ack(j, "error", error="preview " + type(exc).__name__)
                continue
            complete.append((j, pic))
        if complete:
            self.backup()
            for j, pic in complete:
                with self.db:
                    self.db.execute("UPDATE receipts SET ready=1 WHERE id=?", (j["id"],))
                self.ack(j, "extracted", preview=pic)
            self.poll("Признаки сохранены")
        return bool(complete)

    def cleanup(self):
        for path in self.root.glob("*.part"):
            if (
                KEY.fullmatch(path.stem)
                and now() - path.stat().st_mtime > 86400
                and not self.db.execute(
                    "SELECT 1 FROM receipts WHERE key=?", (path.stem,)
                ).fetchone()
            ):
                path.unlink(missing_ok=True)
