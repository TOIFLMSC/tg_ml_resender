"""Conservative direct matches on local moving images. No model or original media in the index."""

import json
import math
import subprocess
from pathlib import Path

from PIL import Image, ImageChops, ImageStat

FRAMES = 12
SIDE = 32
MAX_SECONDS = 300
MAX_PIXELS = 9_000_000
FRAME_BYTES = SIDE * SIDE * 3
DETAIL_BYTES = SIDE * SIDE + 8 * 8 * 3
# Exclude playlist and image sequence demuxers. The input is always a single local file.
INPUT = [
    "-v", "error", "-protocol_whitelist", "file",
    "-format_whitelist", "mov,matroska,webm,gif,avi,ogg,flv,mpegts",
    "-max_alloc", "67108864", "-probesize", "2000000", "-analyzeduration", "2000000",
    "-threads", "1",
]


def _probe(path):
    result = subprocess.check_output(
        ["ffprobe", *INPUT, "-select_streams", "V:0", "-show_entries",
         "stream=width,height,sample_aspect_ratio,duration:stream_side_data=rotation:format=duration",
         "-of", "json", str(path)],
        timeout=5, stderr=subprocess.DEVNULL,
    )
    data = json.loads(result)
    stream = data["streams"][0]
    width, height = stream["width"], stream["height"]
    if min(width, height) < 32 or width * height > MAX_PIXELS:
        raise ValueError("Unsupported frame size")
    duration = stream.get("duration")
    if duration in (None, "N/A"):
        duration = data["format"]["duration"]
    seconds = float(duration)
    if not 0.25 <= seconds <= MAX_SECONDS:
        raise ValueError("Unsupported duration")
    aspect = width / height
    sar = stream.get("sample_aspect_ratio")
    if sar and sar not in ("N/A", "0:1"):
        a, b = map(int, sar.split(":"))
        aspect *= a / b
    rotation = next((side["rotation"] for side in stream.get("side_data_list", [])
                     if "rotation" in side), 0)
    if rotation % 180 == 90:
        aspect = 1 / aspect
    if not math.isfinite(aspect) or not 0.1 <= aspect <= 10:
        raise ValueError("Unsupported aspect")
    return seconds, aspect


def _frames(path, seconds):
    # One decode, capped output. fps samples bin centres and accounts for variable frame rates.
    return subprocess.check_output(
        ["ffmpeg", "-nostdin", "-xerror", "-filter_threads", "1", *INPUT,
         "-t", str(seconds), "-i", str(path), "-map", "0:V:0", "-an", "-sn", "-dn",
         "-vf", f"fps={FRAMES / seconds},scale={SIDE}:{SIDE}:flags=area",
         "-frames:v", str(FRAMES), "-threads", "1", "-pix_fmt", "rgb24",
         "-f", "rawvideo", "pipe:1"],
        timeout=20, stderr=subprocess.DEVNULL,
    )


def describe(path):
    """Return a fingerprint or None for unsuitable content. Raise OSError for retryable failures."""
    try:
        path = Path(path).resolve(strict=True)
        if not path.is_file():
            return None
        seconds, aspect = _probe(path)
        raw = _frames(path, seconds)
        if len(raw) != FRAMES * FRAME_BYTES:
            return None
        detail = bytearray()
        moving = textured = 0
        previous = None
        for offset in range(0, len(raw), FRAME_BYTES):
            frame = Image.frombytes("RGB", (SIDE, SIDE), raw[offset:offset + FRAME_BYTES])
            grey = frame.convert("L")
            textured += ImageStat.Stat(grey).stddev[0] >= 10
            if previous is not None:
                change = ImageChops.difference(grey, previous)
                moving += ImageStat.Stat(change).mean[0] >= 2
            previous = grey
            detail.extend(grey.tobytes())
            detail.extend(frame.resize((8, 8), Image.Resampling.BOX).tobytes())
        if moving < 3 or textured < FRAMES // 2:
            return None
        return seconds, aspect, bytes(detail)
    except subprocess.TimeoutExpired as exc:
        raise OSError("Video fingerprint timed out") from exc
    except (subprocess.SubprocessError, ValueError, TypeError, KeyError,
            IndexError, ZeroDivisionError, OverflowError):
        return None


def _tolerance(seconds):
    # Accommodate a small change in the last frame duration after re-encoding.
    return min(0.12, 0.04 + seconds * 0.01)


def matches(left, right):
    seconds, aspect, data = left
    other, ratio, pixels = right
    if abs(seconds - other) > _tolerance(min(seconds, other)):
        return False
    if abs(aspect - ratio) > 0.015 * min(aspect, ratio):
        return False
    if len(data) != FRAMES * DETAIL_BYTES or len(pixels) != len(data):
        return False
    total = 0
    previous = None
    for offset in range(0, len(data), DETAIL_BYTES):
        end = offset + SIDE * SIDE
        a = Image.frombytes("L", (SIDE, SIDE), data[offset:end])
        b = Image.frombytes("L", (SIDE, SIDE), pixels[offset:end])
        delta = ImageStat.Stat(ImageChops.difference(a, b))
        # Require agreement throughout, including the end, not just on average.
        if delta.mean[0] > 6 or delta.rms[0] > 14:
            return False
        total += delta.mean[0]
        if previous is not None:
            # Two clips can share a background while different regions move.
            motion_a = ImageChops.difference(previous[0], a)
            motion_b = ImageChops.difference(previous[1], b)
            motion = ImageStat.Stat(ImageChops.difference(motion_a, motion_b))
            if motion.rms[0] > 18:
                return False
        previous = a, b
        a = Image.frombytes("RGB", (8, 8), data[end:offset + DETAIL_BYTES])
        b = Image.frombytes("RGB", (8, 8), pixels[end:offset + DETAIL_BYTES])
        if max(ImageStat.Stat(ImageChops.difference(a, b)).mean) > 9:
            return False
    return total <= FRAMES * 4


class Index:
    """Persist only directly verified pairs, with duration-indexed candidate lookup."""

    def __init__(self, db, link):
        self.db = db
        self.link = link
        db.execute("""CREATE TABLE IF NOT EXISTS video_index_v1(
            key TEXT PRIMARY KEY, seconds REAL NOT NULL, aspect REAL NOT NULL, detail BLOB NOT NULL)""")
        db.execute("CREATE INDEX IF NOT EXISTS video_duration_v1 ON video_index_v1(seconds)")
        db.execute("""CREATE TABLE IF NOT EXISTS video_pairs_v1(
            a TEXT NOT NULL, b TEXT NOT NULL, PRIMARY KEY(a,b))""")
        self.known = {key for key, in db.execute("SELECT key FROM video_index_v1")}
        for a, b in db.execute("SELECT a,b FROM video_pairs_v1"):
            link(a, b)

    def add(self, key, descriptor):
        if descriptor is None or key in self.known:
            return
        seconds, aspect, detail = descriptor
        tolerance = _tolerance(seconds)
        pairs = []
        with self.db:
            # Insert first to serialize concurrent writers before reading candidates.
            inserted = self.db.execute(
                "INSERT OR IGNORE INTO video_index_v1 VALUES(?,?,?,?)",
                (key, seconds, aspect, detail),
            )
            if not inserted.rowcount:
                return
            for other, length, ratio, pixels in self.db.execute(
                """SELECT key,seconds,aspect,detail FROM video_index_v1
                WHERE seconds BETWEEN ? AND ? AND key<>? ORDER BY seconds,key""",
                (seconds - tolerance, seconds + tolerance, key),
            ):
                if matches(descriptor, (length, ratio, pixels)):
                    pairs.append((key, other))
            self.db.executemany("INSERT INTO video_pairs_v1 VALUES(?,?)", pairs)
        self.known.add(key)
        for a, b in pairs:
            self.link(a, b)
