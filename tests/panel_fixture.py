"""Synthetic local and remote UI using the same private server and owner login."""
import asyncio
import os
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

import pyotp
import segno
from aiohttp import web
from PIL import Image

from app import server, web_access
from app.connection import TelegramConnection
from app.server import make_app
from app.store import Store
from app.web_admin import open_owner
from tests.test_flow import CFG, items


async def run():
    with tempfile.TemporaryDirectory(dir=".local") as temp:
        root = Path(temp)
        controls = sys.argv[1:] == ["--controls"]
        full = controls or sys.argv[1:] == ["--compare"]
        basic = sys.argv[1:] == ["--basic"]
        os.environ["AGENT_WEB_PERMISSIONS"] = "collection,telegram,delivery" if full else (
            "basic" if basic else ""
        )
        if os.environ.get("PANEL_ORIGINAL_STATIC"):
            server.STATIC = Path(os.environ["PANEL_ORIGINAL_STATIC"])
        os.environ.update(AGENT_WEB_DATA=str(root / "auth"), AGENT_WEB_KEYS=str(root / "key"),
                          AGENT_WEB_HOST="agent-test.toinex.com")
        owner, _ = open_owner(initialize=True)
        secret = pyotp.random_base32()
        codes = owner.enroll(secret, "owner", "example password", "123456", pyotp.TOTP(secret).now())
        db = Store(root / "db")
        with db.db:
            db.put("catalog", {"folders": [{"id": "1", "title": "Тестовая папка"}],
                               "channels": [{"id": "1", "name": "Пример канала", "user": "example",
                                             "folders": ["1"]},
                                            {"id": "2", "name": "Второй канал", "user": "",
                                             "folders": []}]})
            db.put("panel", ["fixture"])
            db.put("model", "fixture")
        photos = items(3)
        for i, item in enumerate(photos):
            item.update(kind="photo", mime="image/jpeg")
            image = Image.new("RGB", (640, 480), ["#225460", "#CF7651", "#957D52"][i])
            image.save(db.flow.preview / item["key"], "WEBP")
            image.save(db.media / item["key"], "JPEG")
        db.add("fixture", "1", 123, False, photos)
        db.predict("fixture", "fixture", [0.8, 0.6, 0.9], ["A", "A", "-"])
        cfg = CFG.copy()
        if full:
            cfg.update(qr_session=str(root / "test.session"), api_id=1, api_hash="synthetic",
                       token="synthetic", processing_enabled=True, delivery_enabled=True,
                       history_since=1700000000)
            with db.db:
                db.put("worker", int(time.time()))
                db.put("reaction_icons", [{"id": "👍"}])
                db.db.execute("INSERT INTO parts(post,slot,history,stage,size,doc) "
                              "VALUES('sample',1,0,'completed',2,'{}')")
        db.db.close()
        public = []
        original = web_access.make_public

        def capture(*args, **kwargs):
            public.append(original(*args, **kwargs))
            return public[0]

        with patch.object(web_access, "make_public", capture), patch("app.server.Store", wraps=Store) as store:
            created = []
            def remember(*args):
                created.append(Store(*args))
                return created[-1]
            store.side_effect = remember
            app = make_app(root / "db", cfg)
        app.cleanup_ctx.clear()
        if controls:
            # Simulate the worker reporting a new panel after the training selection resets it.
            store = created[0]
            control = store.flow.control

            def report(op, data):
                control(op, data)
                if op == "retrain":
                    with store.db:
                        store.put("panel", ["fixture"])
                        store.put("model", "fixture")
                        store.predict("fixture", "fixture", [0.8, 0.6, 0.9], ["A", "A", "-"])

            store.flow.control = report

        async def login(self):
            self.state = {"phase": "scanning", "image": segno.make("synthetic").png_data_uri(),
                          "expires": time.time() + 30}
            await asyncio.Event().wait()

        TelegramConnection.login = login
        runners = [web.AppRunner(a, access_log=None) for a in (app, public[0])]
        for runner in runners:
            await runner.setup()
            await web.TCPSite(runner, "127.0.0.1", 0).start()
        print(*(r.addresses[0][1] for r in runners), codes[0], codes[1], flush=True)
        await asyncio.to_thread(input)
        for runner in runners:
            await runner.cleanup()
        db = created[0]
        try:
            if controls:
                assert db.get("train_request") == 1
                assert db.get("training_dates") and db.get("sources")
                assert db.get("threshold") == 76
                assert db.get("mode") == "review" and db.get("publication")["daily"] == 11
                assert db.flow.mode == "paused" and db.flow.limits["round_posts"] == 1
                assert db.get("round") == 2 and db.post("fixture")["review"]["votes"] == [1, 1, 1]
                assert db.db.execute("SELECT count(*) FROM offers WHERE state='queued'").fetchone()[0] == 1
                assert db.db.execute("SELECT count(*) FROM offers WHERE vote IS NOT NULL").fetchone()[0] == 0
                assert not (root / "test.session").exists()
            if basic:
                assert set(db.get("sources")) == {"1"}
                assert db.flow.mode == "paused"
                assert not db.get("train_request") and not db.get("training")
                assert not db.db.execute("SELECT count(*) FROM offers").fetchone()[0]
        finally:
            db.db.close()


if __name__ == "__main__":
    asyncio.run(run())
