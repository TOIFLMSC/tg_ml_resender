"""Bounded local render of Telegram sticker documents. Never serve raw sticker JSON."""

import gzip
import io
import json
import subprocess
import sys
from pathlib import Path

from PIL import Image

SIZE = 96
FPS = 15
LIMIT = 3 * FPS


def frames(raw, kind):
    if kind == "application/x-tgsticker":
        from rlottie_python import LottieAnimation

        with gzip.GzipFile(fileobj=io.BytesIO(raw)) as zipped:
            data = zipped.read(2_000_001)
        if len(data) > 2_000_000:
            raise ValueError("Size limit")
        source = json.loads(data)
        if any("p" in a or "u" in a for a in source.get("assets", [])):
            raise ValueError("External resources")
        animation = LottieAnimation.from_data(data.decode())
        rate = max(1, animation.lottie_animation_get_framerate())
        total = animation.lottie_animation_get_totalframe()
        for i in range(LIMIT):
            index = i * rate // FPS
            if index >= total:
                break
            yield animation.render_pillow_frame(frame_num=int(index), width=SIZE, height=SIZE)
    elif kind == "video/webm":
        result = subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-nostdin",
                "-protocol_whitelist",
                "pipe",
                "-threads",
                "1",
                "-c:v",
                "libvpx-vp9",
                "-f",
                "matroska",
                "-i",
                "pipe:0",
                "-an",
                "-vf",
                (
                    f"fps={FPS},scale=96:96:force_original_aspect_ratio=decrease,"
                    "format=rgba,pad=96:96:(ow-iw)/2:(oh-ih)/2:color=0x00000000"
                ),
                "-frames:v",
                str(LIMIT),
                "-f",
                "rawvideo",
                "-pix_fmt",
                "rgba",
                "pipe:1",
            ],
            input=raw,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=6,
            check=True,
        )
        stride = SIZE * SIZE * 4
        for i in range(0, len(result.stdout), stride):
            yield Image.frombytes("RGBA", (SIZE, SIZE), result.stdout[i : i + stride])
    else:
        with Image.open(io.BytesIO(raw)) as im:
            if max(im.size) > 1024:
                raise ValueError("Invalid sticker")
            im.thumbnail((SIZE, SIZE))
            yield im.convert("RGBA")


def convert(raw, kind):
    images = list(frames(raw, kind))
    if not images:
        raise ValueError("No frames")
    still = images[0]
    if len(images) > 1:
        still = max(images, key=lambda i: sum(i.getchannel("A").resize((12, 12)).tobytes()))
    out = io.BytesIO()
    still.save(out, "PNG")
    motion = io.BytesIO()
    if len(images) > 1:
        images[0].save(
            motion,
            "WEBP",
            save_all=True,
            append_images=images[1:],
            duration=round(1000 / FPS),
            loop=0,
            quality=88,
            method=2,
        )
    return out.getvalue(), motion.getvalue()


def render(directory, doc_id, raw, kind):
    directory.mkdir(parents=True, exist_ok=True)
    if kind in ("application/x-tgsticker", "video/webm"):
        proc = subprocess.run(
            [sys.executable, "-B", str(Path(__file__).resolve()), kind],
            input=raw,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=12,
            check=True,
        )
        size = int.from_bytes(proc.stdout[:4], "big")
        image, motion = proc.stdout[4 : 4 + size], proc.stdout[4 + size :]
    else:
        image, motion = convert(raw, kind)
    if not image or len(motion) > 1_000_000:
        raise ValueError("Sticker result too large")
    (directory / f"{doc_id}.source").write_bytes(raw)
    if motion:
        tmp = directory / f"{doc_id}.part"
        tmp.write_bytes(motion)
        tmp.replace(directory / f"{doc_id}.webp")
    return image, bool(motion)


if __name__ == "__main__":
    png, webp = convert(sys.stdin.buffer.read(512001), sys.argv[1])
    sys.stdout.buffer.write(len(png).to_bytes(4, "big") + png + webp)
