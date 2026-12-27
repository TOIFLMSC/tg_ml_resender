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
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, ThreadPoolExecutor, wait
from contextlib import closing
from pathlib import Path

from .clips import CHUNK_VIDEO, MAX_VIDEO
from .flow import CHUNK, KEY, LIMITS, now


def checksum(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def video_length(path):
    result = subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "V:0",
            "-show_entries",
            "stream=duration",
            "-of",
            "json",
            str(path),
        ],
        timeout=30,
    )
    streams = json.loads(result).get("streams")
    if not streams:
        raise ValueError("Missing video track")
    duration = streams[0].get("duration")
    return float(duration) if duration not in (None, "N/A") else 0


def encode_clip(src, dest, limit):
    """One small, seekable MP4 on disk. Do not derive length from an audio track."""
    if type(limit) is not int or not 1 <= limit <= 300:
        raise ValueError("Video limit")
    source = video_length(src)
    duration = min(source, limit) if source > 0 else limit
    for rate in (650, 450):
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-v",
                "error",
                "-nostdin",
                "-threads",
                "2",
                "-i",
                str(src),
                "-map",
                "0:V:0",
                "-map",
                "0:a:0?",
                "-map_metadata",
                "-1",
                "-map_chapters",
                "-1",
                "-t",
                str(duration),
                "-shortest",
                "-af",
                "apad",
                "-vf",
                "fps=20,scale=w='min(iw,640)':h='min(ih,640)':force_original_aspect_ratio=decrease:force_divisible_by=2",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-threads",
                "2",
                "-g",
                "40",
                "-keyint_min",
                "40",
                "-sc_threshold",
                "0",
                "-pix_fmt",
                "yuv420p",
                "-b:v",
                f"{rate}k",
                "-maxrate",
                f"{rate + 150}k",
                "-bufsize",
                "1200k",
                "-c:a",
                "aac",
                "-ac",
                "2",
                "-b:a",
                "64k",
                "-movflags",
                "+faststart",
                "-f",
                "mp4",
                str(dest),
            ],
            timeout=420,
            check=True,
        )
        if 0 < dest.stat().st_size <= MAX_VIDEO:
            actual = video_length(dest)
            if not 0 < actual <= limit + 0.1:
                raise ValueError("Invalid output duration")
            return actual, max(source, actual)
    raise ValueError("Video preview too large")


def preview(path, kind, seconds=LIMITS["preview_seconds"]):
    if kind == "photo":
        from PIL import Image, ImageOps

        with Image.open(path) as im:
            im.thumbnail((960, 960))
            b = io.BytesIO()
            ImageOps.exif_transpose(im).convert("RGB").save(b, "WEBP", quality=80)
            raw = b.getvalue()
    else:
        # Leave room for AAC, the VBV buffer and MP4 headers within 2.5 MB.
        peak_kbps = min(900, 17_000 // seconds - 64)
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
                str(seconds),
                "-vf",
                "fps=12,scale=512:512:force_original_aspect_ratio=decrease:force_divisible_by=2",
                "-c:v",
                "libx264",
                "-threads",
                "2",
                "-pix_fmt",
                "yuv420p",
                "-b:v",
                f"{min(600, peak_kbps * 9 // 10)}k",
                "-maxrate",
                f"{peak_kbps}k",
                "-bf",
                "0",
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
    offset = tmp.stat().st_size if tmp.exists() else 0
    if offset > size:
        tmp.unlink()
        offset = 0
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


def wait_code(exc):
    if isinstance(exc, InterruptedError):
        return "paused"
    code = str(exc)
    if code in {
        "ram",
        "vram",
        "cpu",
        "gpu",
        "busy",
        "capacity",
        "telemetry",
        "priority",
        "disabled",
        "paused",
        "game",
    }:
        return code
    return {
        "Нет допуска": "permission",
        "Маршрут изменился": "permission",
        "ML Hub unavailable": "offline",
        "Admission withdrawn": "paused",
    }.get(code, "unknown")


def record_wait(waits, name, reason):
    from .worker import PROFILES

    stamp = now()
    previous = waits.get(name, {})
    waits[name] = {
        "reason": reason,
        "since": previous["since"] if previous.get("reason") == reason else stamp,
        "retry": stamp + 60,
        "ram": PROFILES[name]["resources"]["ram_mib"],
        "vram": PROFILES[name]["resources"]["vram_mib"],
    }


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
    except (InterruptedError, Deferred) as exc:
        return vectors, errors, wait_code(exc)
    except Exception as exc:  # noqa: BLE001 - failed grant must reach ML Hub before isolation
        if len(vectors) < len(items):
            errors[list(items)[len(vectors)]] = type(exc).__name__
    return vectors, errors, False


def run_encoders(rep, jobs, report, waits=None):
    from .worker import PROFILES

    waits = {} if waits is None else waits
    requests = {}
    for j in jobs:
        for name in required(rep.cfg, j["item"]):
            if not rep.db.execute(
                "SELECT 1 FROM features WHERE encoder=? AND key=?", (name, j["key"])
            ).fetchone():
                requests.setdefault(name, {})[j["key"]] = j["item"]
    errors = {}
    eligible = [n for n in requests if waits.get(n, {}).get("retry", 0) <= now()]
    pairs = deque(schedule(eligible, PROFILES))
    while pairs:
        pair = pairs.popleft()
        if not report(" · ".join(pair)):
            break
        with ProcessPoolExecutor(max_workers=len(pair)) as pool:
            tasks = {
                name: pool.submit(
                    encode,
                    str(rep.root),
                    rep.cfg,
                    name,
                    dict(list(requests[name].items())[:8]),
                )
                for name in pair
            }
            pending = {task: name for name, task in tasks.items()}
            connection_error = None
            cpu_denied = None
            partner_progress = False
            while pending:
                done, _ = wait(pending, timeout=25, return_when=FIRST_COMPLETED)
                for t in done:
                    name = pending.pop(t)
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
                    if (
                        len(pair) == 2
                        and PROFILES[name]["route"]["device"] == "cpu"
                        and deferred == "cpu"
                        and not vectors
                        and not failed
                    ):
                        cpu_denied = name
                    elif deferred:
                        record_wait(waits, name, "unknown" if deferred is True else deferred)
                    else:
                        partner_progress |= bool(vectors)
                        waits.pop(name, None)
                if not done and connection_error is None:
                    try:
                        report(" · ".join(pair))
                    except (OSError, ValueError, EOFError) as exc:
                        # Drain both granted processes and commit their results before reconnecting.
                        connection_error = exc
            if connection_error:
                raise connection_error
            # A GPU grant can temporarily leave too few CPU threads for its partner.
            # One solo retry goes through report() and a fresh Hub claim, never a loop.
            if cpu_denied:
                if partner_progress:
                    pairs.appendleft([cpu_denied])
                else:
                    record_wait(waits, cpu_denied, "cpu")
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
        self.waits = {}
        self.gate = None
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
            if (
                (KEY.fullmatch(p.stem) and p.suffix in ("", ".part"))
                or (p.name.endswith(".review.part") and KEY.fullmatch(p.name[:-12]))
            )
            and p.is_file()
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

    def report(self, phase):
        if self.gate:
            self.hub = self.gate.status()
        result = self.poll(phase)
        return result["mode"] == "running" and not getattr(self, "hub", {}).get("reason")

    def poll(self, phase, fit_room=None, previews=False):
        self.phase = phase
        status = {
            "phase": phase,
            "stream_video": 1,
            "waits": {
                k: v
                for k, v in self.waits.items()
                if v["retry"] > now()
                or any(k in recipe["encoders"] for recipe in self.rep.cfg["recipes"])
            },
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
        result = self.api("poll", status=status, receipts=pairs, fit_room=fit_room, previews=previews)
        self.rep.pipeline_mode = result["mode"]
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

    def send_clip(self, job, limit):
        path = self.root / job["key"]
        target = path.with_suffix(".review.part")
        try:
            if (
                min(
                    self.limits["pc"] - self.usage(),
                    shutil.disk_usage(self.root).free - self.limits["pc_reserve"],
                )
                < MAX_VIDEO
            ):
                return False
            with ThreadPoolExecutor(max_workers=1) as executor:
                task = executor.submit(encode_clip, path, target, limit)
                while wait([task], timeout=20).not_done:
                    if self.api("pulse")["mode"] != "running":
                        return False
                seconds, source = task.result()
            total = target.stat().st_size
            meta = {
                "id": job["id"],
                "key": job["key"],
                "seconds": seconds,
                "source_seconds": source,
                "total": total,
                "digest": checksum(target),
            }
            with target.open("rb") as stream:
                offset = 0
                chunk = ""
                while True:
                    reply = self.api("clip", **meta, offset=offset, chunk=chunk)
                    if reply.get("paused"):
                        return False
                    position = reply["offset"]
                    if position == total:
                        return True
                    if not 0 <= position < total or (chunk and offset == position):
                        raise ValueError("Invalid video offset")
                    stream.seek(position)
                    offset = position
                    chunk = base64.b64encode(stream.read(CHUNK_VIDEO)).decode("ascii")
        finally:
            target.unlink(missing_ok=True)

    def make_preview(self, j):
        lim = self.limits
        k = j["key"]
        try:
            if (
                not j["history"]
                and j["item"]["kind"] == "video"
                and "video_seconds" in lim
                and not self.send_clip(j, lim["video_seconds"])
            ):
                self.ack(j, "deferred")
                return None
            pic = (
                None
                if j["history"]
                else preview(
                    self.root / k,
                    j["item"]["kind"],
                    min(lim["video_seconds"], 5)
                    if j["item"]["kind"] == "video" and "video_seconds" in lim
                    else lim.get("preview_seconds", LIMITS["preview_seconds"]),
                )
            )
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            self.ack(j, "error", error="preview " + type(exc).__name__)
            return None
        return pic

    def transfer(self, fit_room=None, previews=False):
        result = self.poll("Подготовка превью" if previews else "Синхронизация", fit_room, previews)
        if result["mode"] != "running":
            return False
        lim = self.limits
        room = min(lim["pc"] - self.usage(), shutil.disk_usage(self.root).free - lim["pc_reserve"])
        # One encoder at a time. Keep its workspace free even across partial
        # batches of originals waiting for hub grants.
        if "video_seconds" in lim and (
            any(not job["history"] and job["item"]["kind"] == "video" for job in result["jobs"])
            or self.db.execute(
                "SELECT 1 FROM receipts WHERE history=0 AND ready=0 LIMIT 1"
            ).fetchone()
        ):
            room -= MAX_VIDEO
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
            if result["jobs"] and fit_room is None:
                # Apply the actual disk budget before the server page and batch limits.
                return self.transfer(fit_room=max(0, room), previews=previews)
            if fit_room is not None:
                self.poll("Недостаточно места на ПК")
            return False
        accepted = []
        started = time.monotonic()
        with ThreadPoolExecutor(max_workers=lim["uploads"]) as pool:
            tasks = [(j, pool.submit(receive, self.rep, j, lim)) for j in selected]
            for j, t in tasks:
                while wait([t], timeout=25).not_done:
                    self.rep.pipeline_mode = self.api("pulse")["mode"]
                    if self.rep.pipeline_mode != "running":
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
                        """INSERT INTO receipts VALUES(?,?,?,?,0) ON CONFLICT(id) DO UPDATE SET
                        key=excluded.key, post=excluded.post, history=excluded.history,
                        ready=CASE WHEN receipts.key=excluded.key THEN receipts.ready ELSE 0 END""",
                        (j["id"], j["key"], j["post"], j["history"]),
                    )
                self.ack(j, "verified")
                accepted.append(j)
        moved = sum(j["size"] for j in accepted if j["stage"] == "downloaded")
        if moved:
            self.speed = int(moved / max(0.01, time.monotonic() - started))
        if previews:
            prepared = 0
            for j in accepted:
                if j["history"] or j.get("prepared"):
                    continue
                pic = self.make_preview(j)
                if pic:
                    self.ack(j, "preview", preview=pic)
                    prepared += 1
            return bool(prepared)
        if getattr(self, "hub", {}).get("reason"):
            self.poll(self.hub["reason"])
            return False
        new_items = [j for j in accepted if not j.get("clip_only")]
        errors = run_encoders(self.rep, new_items, self.report, self.waits) if new_items else {}
        complete = []
        for j in accepted:
            k = j["key"]
            if k in errors:
                self.ack(j, "error", error=errors[k])
                continue
            names = required(self.rep.cfg, j["item"])
            missing = [
                n
                for n in names
                if not self.db.execute(
                    "SELECT 1 FROM features WHERE key=? AND encoder=?", (k, n)
                ).fetchone()
            ]
            if not j.get("clip_only") and (not names or missing):
                if any(n in self.waits for n in missing):
                    self.ack(j, "deferred")
                continue
            pic = "" if j.get("prepared") else self.make_preview(j)
            if pic is None and not j["history"]:
                continue
            complete.append((j, pic))
        if complete:
            self.backup()
            for j, pic in complete:
                with self.db:
                    self.db.execute("UPDATE receipts SET ready=1 WHERE id=?", (j["id"],))
                self.ack(j, "extracted", **({} if j.get("prepared") else {"preview": pic}))
            self.poll("Признаки сохранены")
        elif self.waits:
            self.poll("Ожидание ML Hub")
        return bool(complete)

    def cleanup(self):
        for path in self.root.glob("*.review.part"):
            if KEY.fullmatch(path.name.split(".")[0]) and now() - path.stat().st_mtime > 3600:
                path.unlink(missing_ok=True)
        for path in self.root.glob("*.part"):
            if (
                KEY.fullmatch(path.stem)
                and now() - path.stat().st_mtime > 86400
                and not self.db.execute(
                    "SELECT 1 FROM receipts WHERE key=?", (path.stem,)
                ).fetchone()
            ):
                path.unlink(missing_ok=True)
