import asyncio
import base64
import hashlib
import io
import subprocess
import sys

from aiohttp import web
from PIL import Image

from app.server import make_app
from app.store import Store

from .test_flow import CFG


async def start():
    path = sys.argv[1]
    s = Store(path)
    with s.db:
        s.put(
            "catalog",
            {
                "folders": [{"id": "a", "title": "Фото"}, {"id": "b", "title": "Портреты"}],
                "channels": [
                    {"id": str(i), "name": name, "user": user, "folders": f, "archived": i == 2}
                    for i, (name, user, f) in enumerate(
                        [
                            ("Дневной свет", "daylight", ["a"]),
                            ("Журнал", "journal", ["a"]),
                            ("Студия", "studio", ["a", "b"]),
                            ("Длинное название канала для проверки", "sample", ["b"]),
                        ]
                    )
                ],
            },
        )
        s.put("model", "fixture-cpu")
        s.put("panel", ["fixture-cpu"])
    data = []
    for i, color in enumerate(["#445650", "#c05c41", "#717da0", "#996630"]):
        b = io.BytesIO()
        Image.new("RGB", (80, 80), color).save(b, "JPEG")
        raw = b.getvalue()
        key = hashlib.sha256(raw).hexdigest()
        (s.media / key).write_bytes(raw)
        with Image.open(io.BytesIO(raw)) as image:
            image.save(s.flow.preview / key, "WEBP")
        data.append(
            {"key": key, "kind": "photo", "pos": i + 1, "bytes": len(raw), "mime": "image/jpeg"}
        )
    catalog = s.get("catalog")
    catalog["channels"][0]["thumb"] = base64.b64encode(raw).decode("ascii")
    catalog["channels"][0]["photo"] = "12345"
    with s.db:
        s.put("catalog", catalog)
    s.add("fixture", "0", 123, False, data)
    s.predict("fixture", "fixture-cpu", [0.9, 0.5, 0.88, 0.77], ["A", "A", "-", "?"])
    name = "f" * 64
    movie = s.flow.preview / (name + ".mp4")
    await asyncio.to_thread(
        subprocess.run,
        [
            "ffmpeg",
            "-v",
            "error",
            "-nostdin",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=160x90:r=10:d=300",
            "-threads",
            "2",
            "-preset",
            "ultrafast",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-g",
            "20",
            "-movflags",
            "+faststart",
            str(movie),
        ],
        check=True,
        timeout=45,
    )
    with s.db:
        s.db.execute(
            "INSERT INTO review_clips VALUES(?,?,?,?,?,?)",
            (name, "test", movie.stat().st_size, 300, 317, 2000000000),
        )
    s.db.close()
    import time

    import segno

    from app.connection import TelegramConnection

    async def fake_login(self):
        self.state = {
            "phase": "scanning",
            "image": segno.make("browser fixture").png_data_uri(),
            "expires": time.time() + 30,
        }
        await asyncio.Event().wait()

    TelegramConnection.login = fake_login
    runner = web.AppRunner(
        make_app(
            path,
            {
                **CFG,
                "qr_session": path + "/fixture.session",
                "api_id": 1,
                "collection_allowed": True,
                "api_hash": "fake",
                "history_since": 1784149200,
            },
        )
    )
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    print(runner.addresses[0][1], flush=True)
    await asyncio.Event().wait()


if __name__ == "__main__":
    # Exercise the same selector-based HTTP cancellation path as the Linux
    # service when Chrome abandons the video socket during a slide change.
    asyncio.run(start(), loop_factory=asyncio.SelectorEventLoop)
