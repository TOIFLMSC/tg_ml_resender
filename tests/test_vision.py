"""Media timing checks do not load models or open Telegram sessions."""

import json
import shutil
import subprocess

import pytest

from app import vision


def probe(monkeypatch, streams, total="10"):
    def read(args, **kwargs):
        return json.dumps({"format": {"duration": total}, "streams": streams}).encode()

    monkeypatch.setattr(vision.subprocess, "check_output", read)


def test_video_ends_before_audio(monkeypatch):
    probe(
        monkeypatch,
        [
            {"codec_type": "audio", "duration": "10"},
            {"codec_type": "video", "duration": "8.25"},
        ],
    )
    assert vision.duration("clip") == (8.25, True)
    assert vision.duration("clip", track="audio") == (10, True)


def test_skip_cover_and_use_shorter_audio_duration(monkeypatch):
    probe(
        monkeypatch,
        [
            {"codec_type": "video", "duration": "1", "disposition": {"attached_pic": 1}},
            {"codec_type": "video", "duration": "10"},
            {"codec_type": "audio", "duration": "3.5"},
        ],
    )
    assert vision.duration("clip") == (10, True)
    assert vision.duration("clip", track="audio") == (3.5, True)


@pytest.mark.parametrize("value", [None, "N/A", "0", "-1", "nan", "inf"])
def test_missing_stream_duration_falls_back_to_container(monkeypatch, value):
    probe(monkeypatch, [{"codec_type": "video", "duration": value}])
    assert vision.duration("clip") == (10, False)


def test_video_duration_without_format_duration(monkeypatch):
    probe(monkeypatch, [{"codec_type": "video", "duration": "7.1"}], total="N/A")
    assert vision.duration("clip") == (7.1, False)


@pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="FFmpeg required"
)
def test_real_audio_tail(tmp_path):
    path = tmp_path / "long-audio.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-nostdin",
            "-f",
            "lavfi",
            "-i",
            "color=size=64x64:rate=15:duration=3",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=16000:cl=mono:d=7",
            "-c:v",
            "mpeg4",
            "-c:a",
            "aac",
            str(path),
        ],
        check=True,
        timeout=30,
    )
    seconds, audio = vision.duration(path)
    assert audio and seconds == pytest.approx(3, abs=0.1)
    assert len(vision.frames(path, "video", lambda _: None)) == 8
    for n in (16, 32):
        raw = vision.motion_frames(path, seconds - n / 15, n)
        assert len(raw) == 256 * 256 * 3 * n


def test_ffmpeg_bounds_both_sides(monkeypatch):
    def run(args, **kwargs):
        assert args[args.index("-filter_threads") + 1] == "2"
        assert args.count("-threads") == 2
        assert args.index("-threads") < args.index("-i")
        assert args[-3:] == ["-threads", "2", "pipe:1"]
        return b"frames"

    monkeypatch.setattr(vision.subprocess, "check_output", run)
    assert vision.ffmpeg("clip", 0, ["-f", "rawvideo"]) == b"frames"
