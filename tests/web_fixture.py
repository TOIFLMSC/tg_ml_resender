"""Synthetic public listener for Playwright, without private startup tasks."""

import asyncio
import subprocess
import tempfile
from datetime import date
from pathlib import Path

import pyotp
from aiohttp import web
from cryptography.fernet import Fernet
from PIL import Image

from app.store import Store
from app.web_access import make_public, review_media
from app.web_owner import Owner


async def serve():
    Path(".local").mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=".local") as directory:
        owner = Owner(Path(directory) / "auth", Fernet.generate_key(), Fernet.generate_key())
        secret = pyotp.random_base32()
        codes = owner.enroll(secret, "owner", "example password", "123456", pyotp.TOTP(secret).now())
        db = Store(Path(directory) / "service")
        preview = db.flow.preview
        Image.new("RGB", (80, 80), "blue").save(preview / ("a" * 64), "PNG")
        await asyncio.to_thread(subprocess.run, [
            "ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi", "-i", "testsrc2=s=160x90:r=10:d=1",
            "-threads", "2", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-f", "mp4",
            str(preview / ("c" * 64)),
        ], check=True, timeout=30)
        state = {
            "catalog": {"channels": [], "folders": []}, "today": date.today().isoformat(),
            "training": [], "sources": [], "excluded": [], "training_dates": {}, "versions": [],
            "offers": [], "issues": [], "metrics": {}, "panel": [], "mode": "closed",
            "upcoming": [], "total": 2, "history": 0, "skipped": 0, "threshold": 70,
            "round": 1, "reviewed": 0, "round_limit": 50, "waiting": {},
            "online": False, "telegram_ready": False, "progress": None,
            "current": {"id": "test", "revision": 1, "items": [
                {"key": "a" * 64, "kind": "photo"},
                {"key": "b" * 64, "kind": "photo"},
                {"key": "c" * 64, "kind": "animation"},
            ], "groups": ["-", "-", "-"]},
        }

        def review(data):
            if state["reviewed"] == 0:
                assert data["votes"] == [1, 0, 1]
                key = "d" * 64
                clip = (preview / ("c" * 64)).read_bytes()
                (preview / (key + ".mp4")).write_bytes(clip)
                with db.db:
                    db.db.execute("INSERT INTO review_clips VALUES(?,?,?,?,?,?)",
                                  (key, "test", len(clip), 1, 65, 2000000000))
                state.update(reviewed=1, current={
                    "id": "next", "revision": 1, "items": [
                        {"key": key, "kind": "video", "stream": True},
                    ],
                    "groups": ["-"],
                })
            elif state["reviewed"] == 1:
                assert data["id"] == "next" and data["votes"] == [-1]
                card = {"revision": 1, "items": [{"key": "a" * 64, "kind": "photo"}], "groups": ["-"]}
                state.update(reviewed=2, current={**card, "id": "quick"}, upcoming=[{**card, "id": "last"}])
            else:
                assert data["id"] == "quick" and data["votes"] == [1]
                state.update(reviewed=3, current=state["upcoming"][0], upcoming=[])
            return state

        def snapshot():
            if state["reviewed"] == 1 and "seconds" not in state["current"]["items"][0]:
                # The first refresh loads the next card, the second checks clip metadata.
                state["checked"] = state.get("checked", 0) + 1
                if state["checked"] <= 2:
                    return state
                state["current"]["items"][0].update(seconds=1, source_seconds=65)
            return state

        app = make_public(owner, "agent-test.toinex.com", snapshot, review,
                          lambda key: review_media(db, lambda: state, key), panel={"round": snapshot})
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        print(runner.addresses[0][1], codes[0], flush=True)
        await asyncio.to_thread(input)
        await runner.cleanup()
        db.db.close()


if __name__ == "__main__":
    asyncio.run(serve())
