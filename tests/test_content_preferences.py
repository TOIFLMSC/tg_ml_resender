"""No real models or services. Use synthetic features, clips and stand-in grants."""

import io
import json
import shutil
import subprocess
from contextlib import contextmanager

import numpy as np
import pytest
from PIL import Image

from app import vision, worker
from app.store import dump

from .test_prediction_batches import FakeGate, replica, run


def album(name, keys, votes, groups, *, kinds=None):
    kinds = kinds or ["photo"] * len(keys)
    return {
        "id": name,
        "stamp": 1,
        "history": False,
        "items": [{"key": k, "kind": kind} for k, kind in zip(keys, kinds, strict=True)],
        "review": {"votes": votes, "groups": list(groups)},
    }


def test_pair_eligibility_and_mass():
    p = album("a", "abcdefghi", [1, 1, -1, -1, 0, 1, -1, 1, -1], "AAAAA?-BB")
    p["items"][-1]["kind"] = "video"
    q = album("b", "jkl", [1, -1, -1], "AAA")
    q["telegram"] = {"votes": {"j": -1, "k": 1}}
    dup = album("c", "abc", [1, 1, -1], "AAA")
    pending = album("d", "mn", [1, -1], "AA")
    pending["review"]["pending"] = True
    features = {k: [i, 1] for i, k in enumerate("abcdefghijklmn")}
    posts = [p, q, dup, pending]
    pairs = []
    x, y, w = worker.samples(posts, features, "photo", pairs=pairs)
    assert worker.samples(posts, features, "photo")[1:] == (y, w)
    assert [(int(x[a, 0]), int(x[b, 0])) for a, b, _ in pairs] == [
        (0, 2), (0, 3), (1, 2), (1, 3), (10, 9), (10, 11),
    ]
    assert sum(t[2] for t in pairs[:4]) == pytest.approx(1.15 / 9)
    assert sum(t[2] for t in pairs[4:]) == pytest.approx(1.15 / 3)
    data, labels, weights = worker._pair_rows(x, np.array(y), np.array(w), pairs)
    assert np.array_equal(data[:len(x)], x)
    assert np.array_equal(data[len(x):, -1], np.zeros(len(pairs)))
    assert np.all(labels[len(y):] == 1)
    assert weights[len(w):].sum() == pytest.approx(worker.PAIR_WEIGHT)
    assert np.array_equal(data[len(x):, 0], [-2, -3, -1, -2, 1, -1])


def test_recipe_boundary_and_old_panel(tmp_path, monkeypatch):
    rep, sent, _, reply = replica(tmp_path, monkeypatch)
    rep.work = {}
    old = run(rep)
    before = rep.db.execute("SELECT * FROM runs WHERE version=?", (old,)).fetchone()
    posts = rep.snapshot()
    p = posts[1]
    p["items"].append({"key": "b" * 64, "kind": "photo", "transfer": True})
    with rep.db:
        rep.db.execute("UPDATE posts SET content=? WHERE post='1'", (dump(p),))
        rep.db.execute("UPDATE events SET data=? WHERE post='1'",
                       (dump({"round": 1, "votes": [-1, 1], "groups": ["A", "A"]}),))
        rep.db.execute("INSERT INTO features VALUES(?,?,?)",
                       ("b" * 64, "test", np.asarray([-1], dtype="float32").tobytes()))
    calls = []

    def fake_fit(x, y, w, device, check, *, pairs=()):
        calls.append(pairs)
        return {"fake": True}

    monkeypatch.setattr(worker, "fit_head", fake_fit)
    rep.panel = [old]
    rep.work = {"4": [old]}
    reply.update(panel=[old], work={})
    new = run(rep)
    assert new != old and new.startswith("test-cpu-")
    assert len(calls) == 1 and len(calls[0]) == 1
    assert sent[-1][0]["version"] == old
    assert rep.db.execute("SELECT * FROM runs WHERE version=?", (old,)).fetchone() == before
    result = rep.db.execute("SELECT * FROM runs WHERE version=?", (new,)).fetchone()
    assert result["recipe"] == before["recipe"]
    assert json.loads(result["weights"])["preference"] == worker.PAIR_RECIPE
    assert run(rep) == new and len(calls) == 1
    assert rep.db.execute("SELECT count(*) FROM runs").fetchone()[0] == 2
    rep.db.close()


@pytest.mark.parametrize("kind, count", [("video", 8), ("animation", 6)])
def test_scene_sampling_is_isolated(monkeypatch, kind, count):
    monkeypatch.setattr(vision, "duration", lambda path: (12, False))
    probes = np.zeros((48, 32, 32, 3), dtype=np.uint8)
    probes[3:5] = 255
    calls = []

    def read(path, start, options):
        calls.append(start)
        if "rawvideo" in options:
            return probes.tobytes()
        image = Image.new("RGB", (16, 16), "white" if 0.75 <= start < 1.25 else "black")
        buf = io.BytesIO()
        image.save(buf, "PNG")
        return buf.getvalue()

    monkeypatch.setattr(vision, "ffmpeg", read)
    ordinary = vision.frames("synthetic", kind, lambda _: None)
    assert len(ordinary) == count and all(im.getpixel((0, 0)) == (0, 0, 0) for im in ordinary)
    report = vision.scene_benchmark("synthetic", kind, FakeGate())
    assert report["scenes"] == 2
    base, adaptive = report["baseline"], report["adaptive"]
    assert base["frames"] == count and adaptive["frames"] == count * 2
    assert 1.0 in adaptive["starts"] and 1.0 not in base["starts"]
    assert len(adaptive["clips"]) > len(base["clips"]) == 3
    assert all(0 <= t <= 12 - 16 / 15 for t in adaptive["clips"])
    assert calls[0:count] == base["starts"]
    assert vision.frames("synthetic", kind, lambda _: None) == ordinary


def test_scene_sampling_without_cuts(monkeypatch):
    monkeypatch.setattr(vision, "duration", lambda path: (12, False))
    monkeypatch.setattr(vision, "ffmpeg", lambda *args: bytes(48 * 32 * 32 * 3))
    monkeypatch.setattr(vision, "_frames_at", lambda path, starts, check: starts)
    report = vision.scene_benchmark("synthetic", "video", FakeGate())
    assert report["scenes"] == 0
    assert report["adaptive"]["frames"] == 16
    assert len(report["adaptive"]["clips"]) == 6
    assert set(report["baseline"]["starts"]) <= set(report["adaptive"]["starts"])


def test_scene_denial_and_stop(monkeypatch):
    class Gate:
        @contextmanager
        def job(self, key, size):
            assert key == "clip-cpu" and size == 1
            raise InterruptedError()
            yield

    monkeypatch.setattr(vision, "duration", lambda path: pytest.fail("read without grant"))
    with pytest.raises(InterruptedError):
        vision.scene_benchmark("synthetic", "video", Gate())
    with pytest.raises(ValueError):
        vision.scene_benchmark("synthetic", "photo", Gate())


@pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="FFmpeg required"
)
def test_real_synthetic_scene(tmp_path):
    path = tmp_path / "sample.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi", "-i",
         "color=black:size=64x64:rate=24:duration=12", "-vf",
         "drawbox=color=white:t=fill:enable='between(t,0.75,1.2)'",
         "-c:v", "mpeg4", str(path)],
        check=True, timeout=30,
    )
    report = vision.scene_benchmark(path, "video", FakeGate())
    assert report["scenes"] == 2
    base, adaptive = report["baseline"], report["adaptive"]
    assert base["frames"] == 8 and adaptive["frames"] == 16
    assert not any(0.75 <= t < 1.2 for t in base["starts"])
    assert any(0.75 <= t < 1.2 for t in adaptive["starts"])
    assert list(tmp_path.iterdir()) == [path]
