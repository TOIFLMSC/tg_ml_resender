"""Temporary isolated verification for the bound owner. No arbitrary peers, tokens or messages accepted."""

import asyncio
import copy
import hashlib
import json
import time
from types import SimpleNamespace

from aiogram import Bot
from PIL import Image, ImageDraw
from telethon import functions as f
from telethon import types as t
from telethon import utils
from telethon.errors import ChannelsTooMuchError, FloodWaitError, RPCError

from . import publishing as pub
from . import reactions
from .store import Store
from .telegram import Publisher

TITLES = {"review": "TG ML · Test Resend", "target": "TG ML · Test Hub"}
LOCK = asyncio.Lock()


def observer(pilot, job, target, ids):

    class Observe:
        def __getattr__(self, key):
            return getattr(pilot.c, key)

        async def __call__(self, req):
            if isinstance(req, f.messages.SendReactionRequest):
                delta = int(time.time()) - job["time"]
                if (
                    delta < 180
                    or req.peer != target
                    or req.msg_id != ids[0]
                    or pilot.s.get("sent_reaction_after")
                ):
                    raise ValueError("timing")
                pilot.record(sent_reaction_after=delta)
            return await pilot.c(req)

    return Observe()


class Pilot:
    def __init__(self, link):
        self.link = link
        self.folder = link.path.parent / "private-delivery-test"
        self.folder.mkdir(mode=0o700, exist_ok=True)
        self.path = self.folder / "progress.json"
        self.secret = self.folder / "bot.token"
        self.s = json.loads(self.path.read_text()) if self.path.exists() else {}

    def record(self, **data):
        self.s.update(data)
        tmp = self.folder / "next.json"
        tmp.write_text(json.dumps(self.s))
        tmp.replace(self.path)

    def status(self):
        return {
            k: v
            for k, v in self.s.items()
            if k
            in (
                "stage",
                "sent_reaction_after",
                "actual",
                "reacted_after",
                "initial_reaction",
                "clean",
                "verified_result",
                "cancelled",
                "control",
                "review",
                "target",
                "username",
                "verified",
                "bot_ready",
                "admins",
                "test",
                "rejected",
                "approved",
                "posted",
                "caption",
                "reaction",
                "retry",
                "error",
                "count",
                "views",
                "wait",
                "elapsed",
                "due",
                "receipt",
                "scheduled",
            )
        }

    async def bind(self):
        for _ in range(30):
            if self.link.ready:
                break
            await asyncio.sleep(1)
        if not self.link.ready:
            raise ValueError("offline")
        self.c = self.link.reader.client
        me = await self.c.get_me()
        if (
            not me
            or me.bot
            or me.id != self.link.reader.cfg["owner"]
            or self.s.get("owner", me.id) != me.id
        ):
            raise ValueError("owner")
        if not self.secret.is_file() or not all(
            self.s.get(k) for k in ("owner", "review", "verified", "bot_ready", "username")
        ):
            raise ValueError("missing")
        self.owner = me.id

    async def check(self, role):
        entity = await self.c.get_entity(self.s[role])
        if not (
            isinstance(entity, t.Channel)
            and entity.creator
            and entity.broadcast
            and not entity.username
            and entity.title == TITLES[role]
            and utils.get_peer_id(entity) == self.s[role]
            and self.s[role] not in self.link.s.route
        ):
            raise ValueError("unexpected channel")
        return entity

    async def channels(self):
        for key, title in TITLES.items():
            if key not in self.s:
                if self.s.get("creating"):
                    raise ValueError("creation uncertain")
                self.record(stage="create-" + key, creating=key)
                try:
                    single = copy.copy(self.c)
                    single._request_retries = (
                        0  # This RPC has no random_id. Never replay an ambiguous write.
                    )
                    r = await single(
                        f.channels.CreateChannelRequest(
                            title, "Private TG ML Resender test", broadcast=True
                        )
                    )
                except ChannelsTooMuchError:
                    self.record(creating=None)
                    if key == "target":
                        return
                    raise
                except FloodWaitError:
                    self.record(creating=None)
                    raise
                channel = next(
                    x
                    for x in r.chats
                    if isinstance(x, t.Channel) and x.title == title and x.creator
                )
                self.record(**{key: utils.get_peer_id(channel), "creating": None})
            await self.check(key)
        if self.s["review"] == self.s["target"]:
            raise ValueError("channels")
        if not self.s.get("reactions"):
            self.record(stage="channel-reactions")
            await self.c(
                f.messages.SetChatAvailableReactionsRequest(
                    self.s["target"],
                    t.ChatReactionsSome([t.ReactionEmoji("❤"), t.ReactionEmoji("🔥")]),
                )
            )
            self.record(reactions=True)

    async def admin(self, bot):
        self.record(stage="verify-bot")
        identity = await bot.get_me()
        if identity.username.lower() != self.s["username"].lower():
            raise ValueError("bot")
        user = await self.c.get_entity(identity.username)
        if user.id != identity.id or not user.bot:
            raise ValueError("identity")
        self.record(verified=True)
        for key in TITLES:
            if key not in self.s:
                continue
            self.record(stage="admin-" + key)
            channel = await self.check(key)
            if key not in self.s.get("admins", []):
                await self.c(
                    f.channels.EditAdminRequest(
                        channel, user, t.ChatAdminRights(post_messages=True), "Test"
                    )
                )
            member = await bot.get_chat_member(self.s[key], identity.id)
            if not getattr(member, "can_post_messages", None) or member.can_promote_members:
                raise ValueError("permissions")
            participants = await self.c.get_participants(channel, limit=4)
            if {p.id for p in participants} != {identity.id, self.owner}:
                raise ValueError("participants")
            self.record(admins=list(dict.fromkeys([*self.s.get("admins", []), key])))
        self.record(stage="ready" if "target" in self.s else "channel-limit")

    def config(self):
        return {k: self.s[k] for k in ("owner", "review", "target")} | {
            "delivery_enabled": True,
            "footer": "🖤 [Edging Hub](https://t.me/edginghub) 🖤",
        }

    async def run(self, action):
        if action == "status":
            return
        if action not in ("prepare", "test"):
            raise ValueError("action")
        if self.s.get("retry", 0) > time.time():
            return
        if self.s.get("verified_result"):
            return
        await self.bind()
        if self.s.get("error") == "ChannelsTooMuchError" and self.s.get("creating") == "target":
            self.record(creating=None)
        self.record(error=None, retry=0)
        if action == "prepare":
            await self.channels()
        async with Bot(self.secret.read_text()) as bot:
            await self.admin(bot)
            if action == "test" and "target" in self.s:
                async with asyncio.timeout(420):
                    await self.exercise(bot, action)

    async def click(self, publi, bot, oid, mid, command):
        self.record(stage="click-" + command)
        channel = self.s["review"]
        msg = await self.c.get_messages(channel, ids=mid)
        if not msg or not msg.buttons:
            raise ValueError("no buttons")
        selected = next(
            b for line in msg.buttons for b in line if b.data == f"{command}:{oid}".encode()
        )
        task = asyncio.create_task(selected.click())
        try:
            for _ in range(5):
                updates = await bot.get_updates(
                    offset=self.s.get("offset"), timeout=2, allowed_updates=["callback_query"]
                )
                for update in updates:
                    q = update.callback_query
                    if (
                        q
                        and q.from_user.id == self.owner
                        and q.message.chat.id == channel
                        and q.message.message_id == mid
                        and q.data == selected.data.decode()
                    ):
                        await publi.callback(q)
                        self.record(offset=update.update_id + 1)
                        return
                    self.record(offset=update.update_id + 1)
            raise TimeoutError()
        finally:
            if not task.done():
                try:
                    await asyncio.wait_for(task, 3)
                except (TimeoutError, RPCError):
                    pass
            if not task.cancelled():
                task.exception()

    def populate(self, store):
        store.sources(["fixture"], 0, {"fixture"})
        with store.db:
            store.put("mode", "review")
            store.put("round", 2)
            store.put("footer_only", True)
            store.put("reaction_icons", [{"id": "❤"}])
            store.put(
                "publication", dict(pub.DEFAULT, scheduled=True, reactions=True, views=1, delay=3)
            )
            store.put("sources", {"fixture": 1})
            for name, count in (("reject", 1), ("accept", 2)):
                items = []
                for i in range(count):
                    key = hashlib.sha256(f"pilot-{name}-{i}".encode()).hexdigest()
                    path = store.media / key
                    image = Image.new(
                        "RGB", (640, 360), ["#006352", "#383468"][i] if count > 1 else "#782340"
                    )
                    draw = ImageDraw.Draw(image)
                    draw.text((32, 100), "TG ML / TEST", fill="white", font_size=48)
                    draw.text(
                        (32, 220),
                        f"{name.upper()}    {i + 1} / {count}",
                        fill="white",
                        font_size=32,
                    )
                    image.save(path, format="JPEG")
                    items.append(
                        {
                            "pos": i + 1,
                            "key": key,
                            "kind": "photo",
                            "bytes": path.stat().st_size,
                            "mime": "image/jpeg",
                        }
                    )
                store.add(name, "fixture", 100 - count, False, items)
                with store.db:
                    store.db.execute(
                        "UPDATE posts SET round=1,review=? WHERE id=?",
                        (json.dumps({"votes": [1] * count, "groups": ["A"] * count}), name),
                    )
            b = pub.batch(store, 2)
            pub.edit_choice(store, {"ref": b["rows"][1]["ref"], "rev": 0, "icons": ["❤"]})
            pub.release(store, 2, pub.batch(store, 2)["tag"])

    async def exercise(self, bot, action):
        cfg = self.config()
        db = Store(self.folder / "fixture", [cfg[k] for k in ("owner", "review", "target")])
        runners = []
        try:

            async def verify(post):
                return post["source"] == "fixture" and post["id"] in ("accept", "reject")

            publi = Publisher(db, cfg, bot, SimpleNamespace(verify=verify, ready=True))
            if action == "test" and not self.s.get("test"):
                self.record(stage="fixture", test=True)
                self.populate(db)
            if not self.s.get("test"):
                return
            for name, command in (("reject", "no"), ("accept", "queueyes")):
                row = db.db.execute("SELECT * FROM offers WHERE post=?", (name,)).fetchone()
                if not row:
                    raise ValueError("missing fixture")
                oid = row["id"]
                if row["state"] == "queued" and action == "test":
                    self.record(stage="card-" + name)
                    claim = db.claim()
                    if not claim or claim["id"] != oid:
                        raise ValueError("claim")
                    await publi.send(claim)
                    row = db.db.execute("SELECT * FROM offers WHERE id=?", (oid,)).fetchone()
                if row["state"] == "pending" and action == "test":
                    if name == "accept":
                        now = int(time.time())
                        minute = (now - pub.midnight(now)) // 60 + (2 if now % 60 > 45 else 1)
                        if minute >= 1439:
                            raise ValueError("midnight")
                        with db.db:
                            pub.schedule(
                                db, dict(pub.config(db), start=minute, end=minute + 1, daily=1)
                            )
                    self.record(control=row["control"])
                    await self.click(publi, bot, oid, row["control"], command)
                row = db.db.execute("SELECT * FROM offers WHERE id=?", (oid,)).fetchone()
                if name == "reject":
                    if row["state"] != "rejected":
                        raise ValueError("reject")
                    self.record(rejected=True)
                    continue
                if row["state"] == "approved":
                    when = pub.due(db)[oid]
                    self.record(approved=True, scheduled=True, due=when)
                    with db.db:
                        db.put("offset", self.s.get("offset"))
                    self.record(stage="scheduled")
                    runners.append(asyncio.create_task(publi.run()))
                    while time.time() < self.s["due"] + 50:
                        row = db.db.execute("SELECT * FROM offers WHERE id=?", (oid,)).fetchone()
                        if row["state"] not in ("approved", "publishing"):
                            break
                        await asyncio.sleep(1)
                if row["state"] != "sent":
                    raise ValueError("delivery")
                ids = json.loads(row["log"])["publishing0"]
                self.record(posted=True, receipt=ids[0], stage="verify")
                target = self.s["target"]
                messages = await self.c.get_messages(target, ids=ids)
                m = messages[0]
                if (
                    len(ids) != 2
                    or not m.grouped_id
                    or m.grouped_id != messages[1].grouped_id
                    or not all(x.photo for x in messages)
                ):
                    raise ValueError("album")
                if m.message != "🖤 Edging Hub 🖤" or not any(
                    getattr(e, "url", "") == "https://t.me/edginghub" for e in m.entities or []
                ):
                    raise ValueError("caption")
                if "initial_reaction" not in self.s:
                    self.record(
                        count=len(ids),
                        caption=True,
                        actual=int(m.date.timestamp()),
                        initial_reaction=bool(reactions.own(m)),
                    )
                if (
                    not self.s["due"] - 2 <= self.s["actual"] < self.s["due"] + 60
                    or self.s["initial_reaction"]
                ):
                    raise ValueError("timing")
                # A single owner read of this just-verified private test post.
                if not m.views and not self.s.get("opened"):
                    self.record(opened=True)
                    await self.c(
                        f.messages.GetMessagesViewsRequest(peer=target, id=[ids[0]], increment=True)
                    )
                key = "react:" + oid
                job = db.get(key)
                if job["msg"] != ids[0]:
                    raise ValueError("receipt")
                elapsed = int(time.time()) - job["time"]
                self.record(
                    stage="reaction", views=m.views, elapsed=elapsed, wait=max(0, 180 - elapsed)
                )
                bound = SimpleNamespace(
                    ready=True,
                    reader=SimpleNamespace(
                        client=observer(self, job, target, ids), cfg=self.link.reader.cfg
                    ),
                )
                runners.append(asyncio.create_task(reactions.run(db, bound, cfg)))
                while job["state"] in ("waiting", "checking") and time.time() < job["time"] + 325:
                    await asyncio.sleep(3)
                    job = db.get(key)
                    elapsed = int(time.time()) - job["time"]
                    self.record(elapsed=elapsed, wait=max(0, 180 - elapsed))
                if job["state"] == "done":
                    real = await self.c.get_messages(target, ids=ids[0])
                    if reactions.own(real) != ["❤"]:
                        raise ValueError("reaction")
                    if db.claim():
                        raise ValueError("duplicate")
                    recent = await self.c.get_messages(target, limit=10)
                    media_ids = sorted(x.id for x in recent if x.photo)
                    if (
                        media_ids != sorted(ids)
                        or self.s.get("sent_reaction_after", 0) < 180
                        or not real.views
                    ):
                        raise ValueError("duplicate")
                    self.record(
                        stage="complete",
                        reaction=True,
                        views=real.views,
                        reacted_after=elapsed,
                        clean=True,
                        verified_result=True,
                    )
                else:
                    self.record(stage=job["state"], error=job.get("error", "unconfirmed"))
        finally:
            for runner in runners:
                runner.cancel()
            await asyncio.gather(*runners, return_exceptions=True)
            db.db.close()


async def execute(link, data):
    if (
        not link.path
        or data.get("purpose") != "private-owner-test"
        or link.cfg.get("delivery_enabled")
        or link.s.get("mode", "closed") != "closed"
    ):
        return {"stage": "closed"}
    global JOB
    if data.get("action") == "status":
        return Pilot(link).status()
    if LOCK.locked() or JOB and not JOB.done():
        return {"stage": "busy"}
    if data.get("action") == "test":
        JOB = asyncio.create_task(launch(link, data))
        return {"stage": "started"}
    return await launch(link, data)


JOB = None


async def launch(link, data):
    async with LOCK:
        p = Pilot(link)
        try:
            await p.run(data.get("action"))
        except FloodWaitError as ex:
            p.record(error="FloodWait", retry=int(time.time()) + ex.seconds + 1)
        except Exception as ex:  # noqa: BLE001 - never propagate bot API credentials
            # Do not log API response text, peer objects or bot credentials.
            safe = (
                str(ex)
                if type(ex) is ValueError
                and str(ex)
                in (
                    "unexpected channel",
                    "creation uncertain",
                    "identity",
                    "participants",
                    "owner",
                    "permissions",
                    "offline",
                    "botfather",
                    "unexpected reply",
                    "missing fixture",
                    "no buttons",
                    "caption",
                    "receipt",
                    "album",
                    "reaction",
                    "delivery",
                    "slot missed",
                    "reject",
                    "claim",
                    "midnight",
                    "duplicate",
                    "timing",
                )
                else type(ex).__name__
            )
            p.record(error=safe)
        return p.status()
