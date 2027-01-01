"""Synthetic moving images and an isolated SQLite index. No external media or models."""

import shutil
import sqlite3
import subprocess

import pytest
from PIL import Image, ImageDraw

from app import video_dedup as video


def sequence(*, changed_end=False, still=False, reverse=False):
    frames = []
    for n in range(24):
        image = Image.new("RGB", (160, 120), "#c9e9f9")
        draw = ImageDraw.Draw(image)
        for x in range(0, 160, 24):
            draw.ellipse((x, 10, x + 15, 40), fill="#224466")
        x = 0 if still else n * 5
        draw.rectangle((x, 50, x + 36, 95), fill="#e65524")
        if changed_end and n >= 20:
            draw.rectangle((0, 48, 160, 120), fill="#113333")
        frames.append(image)
    return frames[::-1] if reverse else frames


def gif(path, **options):
    frames = sequence(**options)
    frames[0].save(path, format="GIF", save_all=True, append_images=frames[1:], duration=100, loop=0)


def transcode(source, dest, size="320:240"):
    subprocess.run(
        ["ffmpeg", "-v", "error", "-nostdin", "-threads", "1", "-filter_threads", "1",
         "-i", str(source), "-vf", f"scale={size}", "-an", "-c:v", "mpeg4",
         "-q:v", "5", "-threads", "1", "-f", "mp4", str(dest)],
        timeout=20, check=True,
    )


@pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="FFmpeg required"
)
def test_extensionless_gif_and_video_reencoding(tmp_path):
    source = tmp_path / "original"
    resized = tmp_path / "resized"
    gif(source)
    transcode(source, resized)
    a, b = video.describe(source), video.describe(resized)
    assert a is not None and b is not None
    assert a[0] == pytest.approx(2.4) and b[0] == pytest.approx(2.4)
    assert video.matches(a, b) and video.matches(b, a)
    transcode(resized, tmp_path / "reencoded", "160:120")
    c = video.describe(tmp_path / "reencoded")
    assert c is not None and video.matches(b, c)
    for name, kwargs in [("tail", {"changed_end": True}), ("reversed", {"reverse": True})]:
        other = tmp_path / name
        gif(other, **kwargs)
        sig = video.describe(other)
        assert sig is not None and not video.matches(a, sig)
    gif(tmp_path / "still", still=True)
    assert video.describe(tmp_path / "still") is None
    assert {p.name for p in tmp_path.iterdir()} == {
        "original", "resized", "reencoded", "tail", "reversed", "still"
    }


def descriptor(shift=0, seconds=2.4, aspect=4 / 3):
    data = bytearray()
    for frame in sequence()[::2]:
        grey = frame.resize((video.SIDE, video.SIDE)).convert("L")
        data.extend(min(255, x + shift) for x in grey.tobytes())
        data.extend(frame.resize((8, 8)).tobytes())
    return seconds, aspect, bytes(data)


def test_duration_aspect_and_color_guard():
    sig = descriptor()
    assert not video.matches(sig, descriptor(seconds=2.6))
    assert not video.matches(sig, descriptor(aspect=1))
    data = bytearray(sig[-1])
    data[-192:] = bytes(192)
    assert not video.matches(sig, (*sig[:2], bytes(data)))
    assert not video.matches(sig, (*sig[:2], bytes(data[:-1])))


def test_a_single_changed_frame_is_not_averaged_away():
    original = descriptor()
    data = bytearray(original[-1])
    start = 7 * video.DETAIL_BYTES
    data[start:start + 80] = bytes(80)
    assert not video.matches(original, (*original[:2], bytes(data)))


def test_different_motion_over_similar_background():
    a = bytearray(descriptor()[-1])
    b = bytearray(a)
    for frame in range(video.FRAMES):
        i = frame * video.DETAIL_BYTES
        a[i:i + 24] = bytes([40 if frame % 2 else 200] * 24)
        b[i:i + 24] = bytes([120] * 24)
    assert not video.matches((2.4, 4 / 3, bytes(a)), (2.4, 4 / 3, bytes(b)))


@pytest.mark.parametrize("duration", ["0", "301", "nan", "inf", "N/A"])
def test_unknown_or_out_of_bounds_duration_skips_decode(tmp_path, monkeypatch, duration):
    path = tmp_path / "input"
    path.touch()
    info = f'{{"streams":[{{"width":640,"height":480,"duration":"{duration}"}}]}}'
    monkeypatch.setattr(subprocess, "check_output", lambda *a, **kw: info.encode())
    monkeypatch.setattr(video, "_frames", lambda *_: pytest.fail("Unexpected decode"))
    assert video.describe(path) is None


def test_persistence_direct_links_and_replay(tmp_path):
    path = tmp_path / "index.sqlite3"
    db = sqlite3.connect(path)
    links = []
    index = video.Index(db, lambda a, b: links.append((a, b)))
    index.add("absent", None)
    for key, shift in zip("abc", [0, 3, 6], strict=True):
        index.add(key, descriptor(shift))
    index.add("a", descriptor())
    index.add("d", descriptor(seconds=4))
    assert index.known == set("abcd")
    assert links == [("b", "a"), ("c", "b")]
    db.close()
    db = sqlite3.connect(path)
    links.clear()
    restored = video.Index(db, lambda a, b: links.append((a, b)))
    assert restored.known == set("abcd")
    assert sorted(links) == [("b", "a"), ("c", "b")]
    db.close()


def test_failed_transaction_does_not_publish_link():
    db = sqlite3.connect(":memory:")
    links = []
    index = video.Index(db, lambda a, b: links.append((a, b)))
    index.add("a", descriptor())
    db.execute("""CREATE TRIGGER fail BEFORE INSERT ON video_pairs_v1
        BEGIN SELECT RAISE(ABORT, 'fail'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        index.add("b", descriptor())
    assert index.known == {"a"} and not links
    assert db.execute("SELECT key FROM video_index_v1").fetchall() == [("a",)]
    db.close()


@pytest.mark.parametrize("tool", ["ffprobe", "ffmpeg"])
def test_unavailable_tool_is_retryable(tmp_path, monkeypatch, tool):
    path = tmp_path / "input"
    path.touch()

    def run(args, **kwargs):
        if args[0] == tool:
            raise FileNotFoundError(tool)
        return b'{"streams":[{"width":320,"height":240,"duration":"2.4"}]}'

    monkeypatch.setattr(subprocess, "check_output", run)
    with pytest.raises(FileNotFoundError, match=tool):
        video.describe(path)


def test_missing_file_is_retryable(tmp_path):
    with pytest.raises(FileNotFoundError):
        video.describe(tmp_path / "missing")


def test_bad_input_and_resource_limits(tmp_path, monkeypatch):
    path = tmp_path / "broken"
    path.write_bytes(b"bad")
    calls = []

    def run(args, *, timeout, stderr):
        calls.append(args)
        assert timeout <= 20 and stderr == subprocess.DEVNULL
        assert args[args.index("-protocol_whitelist") + 1] == "file"
        assert args[args.index("-threads") + 1] == "1"
        if args[0] == "ffprobe":
            return b'{"streams":[{"width":320,"height":240,"duration":"2.4"}]}'
        assert args[args.index("-frames:v") + 1] == str(video.FRAMES)
        assert args[args.index("-filter_threads") + 1] == "1"
        raise subprocess.TimeoutExpired(args, timeout)

    monkeypatch.setattr(subprocess, "check_output", run)
    with pytest.raises(OSError) as err:
        video.describe(path)
    assert isinstance(err.value.__cause__, subprocess.TimeoutExpired)
    assert [a[0] for a in calls] == ["ffprobe", "ffmpeg"]

    def invalid(args, **kwargs):
        raise subprocess.CalledProcessError(1, args)

    monkeypatch.setattr(subprocess, "check_output", invalid)
    assert video.describe(path) is None
    monkeypatch.setattr(subprocess, "check_output", lambda *a, **kw: b'{"streams":[]}')
    assert video.describe(path) is None
    monkeypatch.setattr(video, "_probe", lambda _: (2.4, 4 / 3))
    monkeypatch.setattr(video, "_frames", lambda *_: bytes(video.FRAME_BYTES))
    assert video.describe(path) is None
    monkeypatch.setattr(video, "_frames", lambda *_: bytes(video.FRAMES * video.FRAME_BYTES))
    assert video.describe(path) is None
