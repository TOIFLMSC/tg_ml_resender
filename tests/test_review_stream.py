"""No live data, sessions or models. All video fixtures are generated locally."""

import base64
import hashlib
import json
import shutil
import subprocess

import pytest
from aiohttp.test_utils import TestClient, TestServer

from app import transport
from app.server import make_app
from app.store import Conflict, Store

from .test_flow import CFG
from .test_pipeline import put, source


@pytest.fixture(autouse=True)
def available_space(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(shutil, "disk_usage", lambda _: SimpleNamespace(free=100 * 10**9))


def movie_store(root):
    s = source(root, False)
    with s.db:
        s.db.execute("UPDATE parts SET doc=json_set(doc,'$.item.kind','video')")
        s.db.execute("UPDATE parts SET size=?", (len(b"synthetic"),))
    job = put(s, b"synthetic")
    s.flow.ack({**job, "op": "verified"})
    return s, job


def upload(job, data, **more):
    return {
        **job,
        "op": "clip",
        "total": len(data),
        "source_seconds": 320,
        "seconds": 300,
        "digest": hashlib.sha256(data).hexdigest(),
        "offset": 0,
        "chunk": base64.b64encode(data).decode(),
        **more,
    }


async def test_stream_access_and_resume(tmp_path):
    s, j = movie_store(tmp_path)
    k = j["key"]
    payload = b"\0\0\0\x20ftyp" + b"a" * 1000
    partial = upload(j, payload, chunk=base64.b64encode(payload[:51]).decode())
    assert s.flow.transfer(partial)["offset"] == 51
    s.db.close()
    s = Store(tmp_path)
    assert s.flow.transfer(upload(j, payload, chunk=""))["offset"] == 51
    with pytest.raises(Conflict):
        s.flow.transfer(upload(j, payload, offset=51, chunk="YQ==" * 900))
    assert s.flow.transfer(
        upload(j, payload, offset=51, chunk=base64.b64encode(payload[51:]).decode())
    )["offset"] == len(payload)
    assert s.flow.transfer(upload(j, payload, chunk=""))["offset"] == len(payload)
    s.flow.ack({**j, "op": "extracted", "preview": base64.b64encode(payload[:80]).decode()})
    assert not (s.media / k).exists()
    s.db.close()
    owner = {"Authorization": "Bearer " + CFG["ui_key"]}
    worker = {"Authorization": "Bearer " + CFG["worker_key"]}
    async with TestClient(TestServer(make_app(tmp_path, CFG))) as c:
        path = "/api/clip/" + k
        assert (await c.get(path, headers=worker)).status == 401
        r = await c.get(path, headers=owner)
        assert r.status == 200
        info = await r.json()
        assert info["seconds"] == 300 and info["source_seconds"] == 320
        play = info["url"]
        assert CFG["ui_key"] not in play
        h = {"Range": "bytes=31-72", "Sec-Fetch-Site": "same-origin", "Sec-Fetch-Dest": "video"}
        res = await c.get(play, headers=h)
        assert res.status == 206 and await res.read() == payload[31:73]
        assert (await c.get(play, headers={**h, "Sec-Fetch-Site": "same-site"})).status == 401
        c.session.cookie_jar.clear()
        assert (await c.get(play, headers=h)).status == 401


def test_refresh_scope_and_settings(tmp_path):
    s, j = movie_store(tmp_path)
    assert s.flow.limits["video_seconds"] == 300
    for bad in [301, 0, True, 1.5]:
        with pytest.raises(Conflict):
            s.flow.control("limits", {"values": {"video_seconds": bad}})
    s.flow.control("limits", {"values": {"video_seconds": 250}})
    pic = base64.b64encode(b"\0\0\0\x20ftyp" + b"v" * 30).decode()
    s.flow.ack({**j, "op": "extracted", "preview": pic})
    s.flow.ack({**j, "op": "completed"})
    s.predict("album", "cpu", [0.8], ["-"])
    s.flow.transfer({"op": "poll", "status": {}})
    assert s.db.execute("SELECT stage FROM parts").fetchone()[0] == "completed"
    s.flow.transfer({"op": "poll", "status": {"stream_video": 1}})
    assert s.flow.batch()[0]["key"] == j["key"]
    assert (s.flow.preview / j["key"]).exists()
    assert s.db.execute("SELECT count(*) FROM predictions").fetchone()[0] == 1
    assert s.flow.limits["preview_seconds"] == 20
    s.db.close()


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="ffmpeg")
@pytest.mark.parametrize(
    ("length", "limit", "expected"), [(7, 300, 7), (317, 300, 300), (28, 9, 9)]
)
def test_video_duration(tmp_path, length, limit, expected):
    src = tmp_path / "test.mp4"
    audio = (
        [] if length == 28 else ["-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono", "-t", str(length)]
    )
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-nostdin",
            "-f",
            "lavfi",
            "-i",
            f"testsrc2=s=160x90:r=12:d={length}",
            *audio,
            "-threads",
            "2",
            "-c:v",
            "libx264",
            "-c:a",
            "aac",
            str(src),
        ],
        check=True,
        timeout=60,
    )
    target = tmp_path / "stream.mp4"
    seconds, original = transport.encode_clip(src, target, limit)
    assert seconds == pytest.approx(expected, abs=0.1)
    assert original == pytest.approx(length, abs=0.1)
    raw = target.read_bytes()
    assert 0 < len(raw) <= 35_000_000 and raw.index(b"moov") < raw.index(b"mdat")
    streams = json.loads(
        subprocess.check_output(
            ["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(target)]
        )
    )["streams"]
    assert len(streams) == (2 if audio else 1)
    assert all(float(s["duration"]) == pytest.approx(expected, abs=0.1) for s in streams)


def test_full_partial_recovery_and_auto_eviction(tmp_path):
    from app import clips

    s, j = movie_store(tmp_path)
    data = b"\0\0\0\x20ftyp" + b"x" * 1234
    probe = upload(j, data, chunk="")
    tmp = s.flow.preview / (j["key"] + "-" + probe["digest"] + ".upload")
    tmp.write_bytes(data)
    assert s.flow.transfer(probe) == {"offset": len(data)}
    assert clips.file_for(s.flow, j["key"]).read_bytes() == data
    s.flow.ack({**j, "op": "extracted", "preview": base64.b64encode(data[:40]).decode()})
    s.flow.ack({**j, "op": "completed"})
    with s.db:
        s.put("mode", "auto")
        s.put("audit:album", False)
        s.db.execute("UPDATE review_clips SET created=1")
    clips.cleanup(s.flow, True)
    assert not clips.clip_info(s.flow, j["key"])
    s.flow.refresh_clips()
    assert not s.flow.batch()
    s.db.close()


def test_room_for_encodes_without_blocking_photo(tmp_path):
    s = source(tmp_path, False)
    s.flow.control(
        "limits", {"values": {"vps": 10**9, "file": 10**9, "batch": 10**9, "round_posts": 1}}
    )
    with s.db:
        s.db.execute("UPDATE parts SET size=880000000")
    assert len(s.flow.batch()) == 1
    assert not s.flow.round_room()
    with s.db:
        s.db.execute("UPDATE parts SET doc=json_set(doc,'$.item.kind','video')")
    assert not s.flow.batch()
    assert s.flow.round_room() == 1
    s.db.close()


def test_refresh_end_to_end(tmp_path, monkeypatch):
    from types import SimpleNamespace as NS

    from app import clips
    from app.worker import Replica

    monkeypatch.setattr("shutil.disk_usage", lambda _: NS(free=100 * 10**9))
    raw = b"synthetic"
    s, j = movie_store(tmp_path / "vps")
    k = j["key"]
    preview = base64.b64encode(b"\0\0\0\x20ftyp" + b"v" * 60).decode()
    s.flow.ack({**j, "op": "extracted", "preview": preview})
    s.flow.ack({**j, "op": "completed"})
    s.predict("album", "cpu", [0.8], ["-"])
    p = transport.Pipeline(
        Replica(tmp_path / "pc", {"recipes": [{"id": "test", "encoders": ["clip-cpu"]}]})
    )
    p.api = lambda op, **data: s.flow.transfer(dict(data, op=op))
    p.poll("refresh")
    r = s.flow.batch()[0]
    (s.media / k).write_bytes(raw)
    s.flow.downloaded(r, k)
    (p.root / k).write_bytes(raw)
    payload = b"\0\0\0\x20ftyp" + b"v" * 2300000

    def encode(src, dest, limit):
        assert limit == 300 and src.read_bytes() == raw
        dest.write_bytes(payload)
        return 300, 317

    monkeypatch.setattr(transport, "encode_clip", encode)
    monkeypatch.setattr(transport, "preview", lambda *a: preview)
    monkeypatch.setattr(transport, "run_encoders", lambda *a: pytest.fail("Repeated ML"))
    assert p.transfer()
    assert clips.file_for(s.flow, k).read_bytes() == payload
    assert s.db.execute("SELECT count(*) FROM predictions").fetchone()[0] == 1
    assert not (s.media / k).exists() and not (p.root / k).exists()
    assert not list(p.root.glob("*.review.part"))
    assert s.db.execute("SELECT stage FROM parts").fetchone()[0] == "completed"
    s.db.close()
    p.db.close()


def test_pc_reserves_encoding_space(tmp_path, monkeypatch):
    from types import SimpleNamespace as NS

    from app.flow import LIMITS
    from app.worker import Replica

    monkeypatch.setattr("shutil.disk_usage", lambda _: NS(free=100 * 10**9))
    p = transport.Pipeline(Replica(tmp_path, {"recipes": []}))
    p.limits = {**LIMITS, "pc": 100_000_000}
    jobs = [
        {"key": str(n) * 64, "id": n, "history": 0, "size": 40_000_000, "item": {"kind": "video"}}
        for n in [1, 2]
    ]
    p.poll = lambda *a: {"mode": "running", "jobs": jobs}
    chosen = []

    def capture(rep, j, lim):
        chosen.append(j["id"])
        return False

    monkeypatch.setattr(transport, "receive", capture)
    p.ack = lambda *a: None
    assert not p.transfer()
    assert chosen == [1]
    p.db.close()


def test_invalid_track(monkeypatch):
    monkeypatch.setattr(subprocess, "check_output", lambda *a, **k: b'{"streams":[]}')
    with pytest.raises(ValueError):
        transport.video_length("empty")


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="ffmpeg")
@pytest.mark.parametrize("audio_length", [2, 10])
def test_video_track_controls_length(tmp_path, audio_length):
    src = tmp_path / "different.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-nostdin",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=160x90:r=10:d=5",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=44100:cl=mono:d=" + str(audio_length),
            "-threads",
            "2",
            "-c:v",
            "libx264",
            "-c:a",
            "aac",
            str(src),
        ],
        check=True,
        timeout=30,
    )
    target = tmp_path / "stream.mp4"
    seconds, original = transport.encode_clip(src, target, 300)
    assert seconds == pytest.approx(5, abs=0.1)
    assert original == pytest.approx(5, abs=0.1)
    duration = subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            "-of",
            "default=nw=1:nk=1",
            "-show_entries",
            "format=duration",
            str(target),
        ]
    )
    assert float(duration) == pytest.approx(5, abs=0.1)


async def test_missing_preview_before_new_worker_poll(tmp_path):
    s, j = movie_store(tmp_path)
    s.flow.ack(
        {
            **j,
            "op": "extracted",
            "preview": base64.b64encode(b"\0\0\0\x20ftyp" + b"v" * 60).decode(),
        }
    )
    (s.flow.preview / j["key"]).unlink()
    s.db.close()
    async with TestClient(TestServer(make_app(tmp_path, CFG))) as c:
        res = await c.get(
            "/api/media/" + j["key"], headers={"Authorization": "Bearer " + CFG["ui_key"]}
        )
        assert res.status == 404
    s = Store(tmp_path)
    row = s.db.execute("SELECT stage,doc FROM parts").fetchone()
    assert row["stage"] == "waiting" and json.loads(row["doc"])["clip_only"]
    s.db.close()


def test_video_fit_room_on_small_pc(tmp_path):
    s = source(tmp_path, False)
    s.flow.control(
        "limits",
        {
            "values": {
                "pc": 100_000_000,
                "file": 100_000_000,
                "batch": 100_000_000,
                "round_posts": 1,
            }
        },
    )
    with s.db:
        s.db.execute("UPDATE parts SET size=80000000,doc=json_set(doc,'$.item.kind','video')")
    assert s.flow.round_room() == 1
    assert not s.flow.batch()
    s.db.close()
