"""Review media fixtures contain only a generated test chart and silence."""

import base64
import json
import shutil
import subprocess

import pytest

from app.store import Conflict, Store
from app.transport import preview


def test_preview_setting(tmp_path):
    s = Store(tmp_path)
    assert s.flow.limits["preview_seconds"] == 20
    for bad in (0, 61, 1.5, True):
        with pytest.raises(Conflict):
            s.flow.control("limits", {"values": {"preview_seconds": bad}})
    s.flow.control("limits", {"values": {"preview_seconds": 35}})
    s.db.close()
    s = Store(tmp_path)
    assert s.flow.limits["preview_seconds"] == 35
    s.db.close()


@pytest.mark.skipif(
    not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="FFmpeg required"
)
@pytest.mark.parametrize(("length", "limit"), [(4, None), (26, None), (26, 7), (61, 60)])
def test_review_duration(tmp_path, length, limit):
    path = tmp_path / "source.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-nostdin",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=320x240:rate=12",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=44100:cl=mono",
            "-t",
            str(length),
            "-threads",
            "2",
            "-c:v",
            "libx264",
            "-c:a",
            "aac",
            str(path),
        ],
        check=True,
        timeout=45,
    )
    original = path.read_bytes()
    encoded = preview(path, "video") if limit is None else preview(path, "video", limit)
    assert original == path.read_bytes()
    result = tmp_path / "preview.mp4"
    result.write_bytes(base64.b64decode(encoded))
    assert result.stat().st_size <= 2_500_000
    info = json.loads(
        subprocess.check_output(
            ["ffprobe", "-v", "error", "-of", "json", "-show_streams", str(result)], timeout=15
        )
    )
    assert {s["codec_type"] for s in info["streams"]} == {"video", "audio"}
    for stream in info["streams"]:
        assert float(stream["duration"]) == pytest.approx(min(length, limit or 20), abs=0.1)
