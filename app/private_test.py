"""Temporary isolated verification for the bound owner. No arbitrary peers, tokens or messages accepted."""

import asyncio
import copy
import hashlib
import json
import os
import re
import secrets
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
TOKEN = re.compile(r"\b\d{6,14}:[A-Za-z0-9_-]{30,60}")
LOCK = asyncio.Lock()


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
        if "owner" not in self.s:
            self.record(
                owner=me.id, username="TGML_Test_" + secrets.token_hex(5) + "_bot", stage="start"
            )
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

    async def create_bot(self):
        if self.secret.exists():
            return
        father = await self.c.get_entity("BotFather")
        if not (father.verified and father.bot and father.username.lower() == "botfather"):
            raise ValueError("identity")
        for index, command in enumerate(("/newbot", "TG ML Resender Test", self.s["username"])):
            if self.s.get("step", 0) > index:
                continue
            self.record(stage=("newbot", "bot-name", "bot-username")[index])
            if not self.s.get("asked"):
                if self.s.get("asking"):
                    raise ValueError("uncertain request")
                self.record(asking=True)
                try:
                    sent = await self.c.send_message(father, command, parse_mode=None)
                except FloodWaitError:
                    self.record(asking=False)
                    raise
                self.record(asked=sent.id, asking=False)
            for _ in range(12):
                await asyncio.sleep(1)
                replies = await self.c.get_messages(
                    father, min_id=self.s["asked"], limit=8, reverse=True
                )
                if replies:
                    break
            if len(replies) != 1 or any(m.out or m.sender_id != father.id for m in replies):
                raise ValueError("unexpected reply")
            answer = "\n".join(m.raw_text or "" for m in replies)
            lower = answer.casefold()
            if index == 2:
                match = TOKEN.search(answer)
                if not match or self.s["username"].casefold() not in lower:
                    if "taken" in lower or "занят" in lower:
                        self.record(
                            username="TGML_Test_" + secrets.token_hex(5) + "_bot", asked=None
                        )
                    raise ValueError("botfather")
                with os.fdopen(
                    os.open(self.secret, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w"
                ) as out:
                    out.write(match.group())
            elif not any(
                w in lower
                for w in (
                    (
                        "what are we going to call",
                        "choose a name",
                        "как назов",
                        "выберите имя",
                        "выбери имя",
                        "придумайте имя",
                        "назовём",
                        "назовем",
                    )
                    if index == 0
                    else (
                        "choose a username",
                        "username for your bot",
                        "выберите юзернейм",
                        "имя пользователя",
                        "выбери username",
                    )
                )
            ):
                raise ValueError("botfather")
            self.record(step=index + 1, asked=None)
        self.record(bot_ready=True)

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
        if action not in ("prepare", "test", "check", "review"):
            raise ValueError("action")
        if self.s.get("retry", 0) > time.time():
            return
        await self.bind()
        if self.s.get("error") == "ChannelsTooMuchError" and self.s.get("creating") == "target":
            self.record(creating=None)
        self.record(error=None, retry=0)
        if action == "prepare":
            await self.channels()
            await self.create_bot()
        if not self.secret.exists():
            raise ValueError("missing")
        async with Bot(self.secret.read_text()) as bot:
            await self.admin(bot)
            if action == "review":
                await self.review_only(bot)
            elif action != "prepare" and "target" in self.s:
                await self.exercise(bot, action)

    async def review_only(self, bot):
        if self.s.get("cancelled"):
            self.record(stage="review-checked")
            return
        cfg = {
            "owner": self.owner,
            "review": self.s["review"],
            "target": None,
            "delivery_enabled": True,
            "footer": "🖤 [Edging Hub](https://t.me/edginghub) 🖤",
        }
        db = Store(self.folder / "review-only", [self.owner, cfg["review"], None])
        try:

            async def verify(post):
                return post["source"] == "fixture" and post["id"] in ("accept", "reject")

            publisher = Publisher(db, cfg, bot, SimpleNamespace(verify=verify))
            if not db.db.execute("SELECT 1 FROM offers").fetchone():
                self.populate(db)
            for name, command in (("reject", "no"), ("accept", "queueyes")):

                def current(name=name):
                    return db.db.execute("SELECT * FROM offers WHERE post=?", (name,)).fetchone()

                row = current()
                oid = row["id"]
                if row["state"] == "queued":
                    self.record(stage="card-" + name)
                    job = db.claim()
                    if not job or job["id"] != oid or job["state"] != "sending":
                        raise ValueError("claim")
                    await publisher.send(job)
                    row = current()
                mid = row["control"]
                if row["state"] == "pending":
                    self.record(control=mid)
                    await self.click(publisher, bot, oid, mid, command)
                if name == "reject":
                    if current()["state"] != "rejected":
                        raise ValueError("reject")
                    self.record(rejected=True)
                    continue
                if current()["state"] == "approved":
                    self.record(approved=True)
                    await self.click(publisher, bot, oid, mid, "unsend")
                if current()["state"] != "cancelled" or db.claim() is not None:
                    raise ValueError("delivery")
                self.record(stage="review-checked", cancelled=True)
        finally:
            db.db.close()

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
        try:

            async def verify(post):
                return post["source"] == "fixture" and post["id"] in ("accept", "reject")

            publi = Publisher(db, cfg, bot, SimpleNamespace(verify=verify))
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
                    await self.click(publi, bot, oid, row["control"], command)
                row = db.db.execute("SELECT * FROM offers WHERE id=?", (oid,)).fetchone()
                if name == "reject":
                    if row["state"] != "rejected":
                        raise ValueError("reject")
                    self.record(rejected=True)
                    continue
                if row["state"] == "approved":
                    if not self.s.get("scheduled") or (
                        action == "test" and time.time() > self.s.get("due", 0) + 58
                    ):
                        now = int(time.time())
                        minute = (now - pub.midnight(now)) // 60 + 1
                        if minute >= 1439:
                            raise ValueError("midnight")
                        with db.db:
                            pub.schedule(
                                db, dict(pub.config(db), start=minute, end=minute + 1, daily=1)
                            )
                        when = pub.due(db)[oid]
                        self.record(approved=True, scheduled=True, due=when)
                    if time.time() < self.s["due"]:
                        self.record(stage="scheduled")
                        return
                    self.record(stage="delivery")
                    claim = db.claim()
                    if not claim:
                        raise ValueError("slot missed")
                    await publi.send(claim)
                    row = db.db.execute("SELECT * FROM offers WHERE id=?", (oid,)).fetchone()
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
                self.record(count=len(ids), caption=True)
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
                if job["state"] in ("waiting", "checking"):
                    await reactions.apply(db, self.link.reader, cfg, key, job)
                    with db.db:
                        db.put(key, job)
                if job["state"] == "done":
                    real = await self.c.get_messages(target, ids=ids[0])
                    if reactions.own(real) != ["❤"]:
                        raise ValueError("reaction")
                    if db.claim():
                        raise ValueError("duplicate")
                    self.record(stage="complete", reaction=True)
                elif job["state"] != "waiting":
                    self.record(stage=job["state"])
        finally:
            db.db.close()


async def execute(link, data):
    if (
        not link.path
        or data.get("purpose") != "private-owner-test"
        or link.cfg.get("delivery_enabled")
        or link.s.get("mode", "closed") != "closed"
    ):
        return {"stage": "closed"}
    if LOCK.locked():
        return {"stage": "busy"}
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
                )
                else type(ex).__name__
            )
            p.record(error=safe)
        return p.status()
