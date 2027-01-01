"""Loopback service for owner UI, worker transfer and the Telegram bot."""

import asyncio
import json
import os
import re
import secrets
import time
from collections import deque
from datetime import datetime
from pathlib import Path

from aiohttp import web

from . import (
    dedup,
    inbox_channel,
    palette,
    parallel,
    publishing,
    reactions,
    selection,
    selection_modes,
    selection_quality,
    target_history,
)
from .clips import Playback
from .connection import TelegramConnection
from .store import MOSCOW, Conflict, Store
from .telegram import Publisher, backfill_clips

STATIC = Path(__file__).with_name("web")
VERSION = re.compile(r"[a-zA-Z0-9._-]{1,85}")
KEY = re.compile("[a-f0-9]{64}")


def read_config():
    path = Path(os.environ.get("RESENDER_CONFIG", ".local/config.json"))
    cfg = json.loads(path.read_text(encoding="utf-8-sig"))
    if (
        not all(isinstance(cfg.get(k), str) and len(cfg[k]) >= 32 for k in ("ui_key", "worker_key"))
        or cfg["ui_key"] == cfg["worker_key"]
    ):
        raise ValueError("Two different private access keys required")
    return cfg


def validate(cfg):
    if cfg.get("qr_session") and (
        cfg.get("session") or not cfg.get("api_id") or not cfg.get("api_hash")
    ):
        raise ValueError("QR requires application credentials and a separate session")
    if cfg.get("processing_enabled") and cfg.get("qr_session") and not cfg.get("history_since"):
        raise ValueError("Missing history date")
    if cfg.get("delivery_enabled") and Path("/run/systemd/system").exists():
        import subprocess

        check = subprocess.run(
            check=False,
            args=["systemctl", "is-active", "tg_messages_resender.service"],
            capture_output=True,
            text=True,
            timeout=8,
        )
        if check.stdout.strip() not in ("inactive", "failed", "unknown"):
            raise ValueError("Check legacy publisher before enabling delivery")
    if (cfg.get("session") or cfg.get("delivery_enabled")) and (
        not all(type(cfg.get(k)) is int and cfg[k] for k in ("owner", "target", "review"))
        or cfg["target"] == cfg["review"]
    ):
        raise ValueError("Configure owner and two distinct channel IDs")
    if cfg.get("delivery_enabled") and not (
        (cfg.get("session") or cfg.get("qr_session"))
        and cfg.get("processing_enabled")
        and cfg.get("token")
        and cfg.get("footer")
    ):
        raise ValueError("Missing delivery configuration")


def make_app(root, cfg):
    validate(cfg)
    db = Store(root, [cfg.get(k) for k in ("owner", "review", "target")])
    sql = db.db
    db.flow.recover()
    playback = Playback(db.flow)
    with sql:
        db.finish_round()  # A previous release may have stopped at the limit.
        # The last target-history commit may have preceded a restart. Rebuild
        # the saved deck before the first owner request, even without a bot.
        parallel.refresh(db)
    if not cfg.get("collection_allowed", cfg.get("processing_enabled")):
        db.flow.control("paused", {})
    connection = TelegramConnection(db, cfg)
    default_day = (
        datetime.fromtimestamp(cfg["history_since"], MOSCOW).date().isoformat()
        if cfg.get("history_since")
        else None
    )

    async def avatar(req):
        if not connection.ready:
            raise web.HTTPNotFound()
        reader = connection.reader
        path = await reader.avatars.get(
            reader.client, req.match_info["peer"], req.match_info["photo"]
        )
        if not path or not connection.ready or connection.reader is not reader:
            raise web.HTTPNotFound()
        return web.FileResponse(path)

    @web.middleware
    async def auth(req, handler):
        if req.path.startswith("/api/") and req.match_info.handler != playback.stream:
            worker = req.path.startswith("/api/worker/")
            secret = cfg["worker_key" if worker else "ui_key"]
            if not secrets.compare_digest(
                req.headers.get("Authorization", "").encode(), ("Bearer " + secret).encode()
            ):
                raise web.HTTPUnauthorized()
            if req.method == "POST" and req.content_type != "application/json":
                raise web.HTTPUnsupportedMediaType()
        try:
            resp = await handler(req)
        except (ValueError, KeyError, TypeError, IndexError) as e:
            raise web.HTTPConflict(
                text=str(e) if isinstance(e, Conflict) else "Проверьте данные запроса"
            ) from e
        resp.headers.update(
            {
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; object-src 'none'; base-uri 'none'; img-src 'self' blob: data:; media-src 'self' blob:",
            }
        )
        return resp

    app = web.Application(middlewares=[auth], client_max_size=4 * 1024**2)

    async def static(req):
        return web.FileResponse(STATIC / req.match_info.get("name", "index.html"))

    async def health(req):
        sql.execute("SELECT 1")
        return web.json_response(
            {"status": "ok", "revision": os.environ.get("PULL_CD_REVISION", "local")}
        )

    def restore_preview(key):
        with sql:
            sql.execute(
                """UPDATE parts SET stage='waiting',retry=0,tries=0,
                doc=CASE WHEN json_extract(doc,'$.item.kind')='video'
                    THEN json_set(doc,'$.clip_only',1) ELSE doc END
                WHERE id=(SELECT id FROM parts
                WHERE key=? AND history=0 AND stage IN ('completed','extracted') LIMIT 1)""",
                (key,),
            )

    async def media(req):
        key = req.match_info["key"]
        if not KEY.fullmatch(key):
            raise web.HTTPNotFound()
        if req.query.get("warm") == "1":
            # Speculation must not enqueue a restoration or fetch an original.
            path = db.flow.preview / key
            if not path.is_file() or path.stat().st_size > 2_500_000:
                raise web.HTTPNotFound()
            with path.open("rb") as f:
                mime = "image/webp" if f.read(4) == b"RIFF" else "video/mp4"
            return web.FileResponse(path, headers={"Content-Type": mime})
        if (
            not req.path.startswith("/api/worker/")
            and sql.execute("SELECT 1 FROM parts WHERE key=?", (key,)).fetchone()
        ):
            path = db.flow.preview / key
            if not path.is_file():
                restore_preview(key)
                raise web.HTTPNotFound()
            with path.open("rb") as f:
                mime = "image/webp" if f.read(4) == b"RIFF" else "video/mp4"
            return web.FileResponse(path, headers={"Content-Type": mime})
        if not (db.media / key).is_file():
            raise web.HTTPNotFound()
        return web.FileResponse(db.media / key)

    async def pipeline(req):
        if req.method == "GET" and "part" in req.query:
            return web.json_response(db.flow.part_status(int(req.query["part"])))
        if req.method == "POST":
            data = await req.json()
            if req.path.startswith("/api/worker/"):
                return web.json_response(db.flow.transfer(data))
            return web.json_response(control_flow(data))
        return web.json_response(db.flow.status())

    def control_flow(data):
        if data["op"] in ("inventory", "running") and not cfg.get(
            "collection_allowed", cfg.get("processing_enabled")
        ):
            raise Conflict("Сбор закрыт в конфигурации сервера")
        db.flow.control(data["op"], data)
        return db.flow.status()

    def candidates():
        auto = db.get("mode") == "auto"
        used = dedup.review_used(db)
        for row in sql.execute(
            """SELECT id,source,items FROM posts WHERE history=0 AND invalid=0 AND review IS NULL
            AND NOT EXISTS(SELECT 1 FROM offers WHERE post=posts.id)
            ORDER BY source<=?,source,stamp,rowid""",
            (db.get("last_reviewed_source", ""),),
        ):
            if (not auto or db.get("audit:" + row[0])) and dedup.visible(db, json.loads(row[2]), used):
                yield row[0], row[1]

    def ready_deck(limit):
        if parallel.enabled(db):
            yield from db.get("lineup", [])[:max(0, limit)]
            return
        # Sources are already rotated by the last confirmed vote. Never advance
        # the persistent cursor or repeatedly scan unready posts for lookahead.
        sources = {}
        for post, source in candidates():
            sources.setdefault(source, []).append(post)
        turns = deque(iter(posts) for posts in sources.values())
        while turns and limit > 0:
            channel = turns.popleft()
            post = next((p for p in channel if db.ready(p)), None)
            if post is not None:
                yield post
                limit -= 1
                turns.append(channel)

    def last_summary():
        number = db.get("round", 1)
        previous = None
        if number > 1:
            previous = {"round": number - 1, "posts": 0, "yes": 0, "no": 0, "skip": 0}
            if sample := db.targeted_rounds().get(number - 1):
                previous["sample"] = sample
            for row in sql.execute(
                "SELECT review FROM posts WHERE round=? AND review IS NOT NULL AND invalid=0",
                (number - 1,),
            ):
                decision = json.loads(row[0])
                votes = decision["votes"]
                previous["posts"] += 1
                previous["yes"] += votes.count(1)
                previous["no"] += votes.count(-1)
                previous["skip"] += votes.count(0) - len(decision.get("hidden", ()))
        return previous

    def expected_labels():
        return sql.execute(
            """SELECT (SELECT count(*) FROM posts i WHERE i.invalid=0 AND i.history=0 AND i.source=?
                       AND json_extract(i.review,'$.inbox')=1
                       AND NOT EXISTS (SELECT 1 FROM parts t WHERE t.post=i.id
                                       AND t.stage NOT IN ('extracted','completed'))) + count(*)
            FROM events e JOIN posts p ON p.id=e.post
            WHERE p.invalid=0 AND (e.kind='telegram' OR (e.kind='review' AND p.round<?))""",
            (db.get("inbox", {}).get("source"), db.get("round", 1)),
        ).fetchone()[0]

    def round_wait(panel, remaining):
        previous = last_summary()

        # Milestones describe fitted weights. Only sync() can pin a panel for review.
        pc = db.get("pc_status") or {}
        recipes = set(pc.get("recipes", []))
        labels = expected_labels()
        # Report the latest fit observed on the PC, not a prediction of when it will finish.
        outdated = set(db.get("retired_milestones", []))
        threshold = 1 if parallel.enabled(db) else db.flow.limits["fit_every"]
        request = db.get("train_request", 0)
        models = {
            m["recipe"]: m
            for m in pc.get("versions", [])
            if m.get("recipe") in recipes
            and m.get("complete")
            and m.get("version")
            and m["version"] not in outdated
            and m.get("request", 0) == request
        }
        trained = {k for k, m in models.items() if m.get("labels", 0) >= labels}
        reused = {k for k, m in models.items() if 0 < labels - m.get("labels", 0) < threshold}
        versions = set(panel or [models[k]["version"] for k in trained | reused])
        queued = scored = 0
        pending = (
            db.flow.pending_posts()
            if db.get("mode", "closed") == "closed"
            else (r[0] for r in candidates())
        )
        for post in pending:
            queued += 1
            if versions and any(
                r[0] in versions
                for r in sql.execute(
                    "SELECT version FROM predictions WHERE post=? AND blind=1", (post,)
                )
            ):
                scored += 1
            if queued == remaining:
                break

        now = int(time.time())
        hub = pc.get("hub") or {}
        return {
            "previous": previous,
            "models": len(panel) or len(recipes),
            "trained": len(trained),
            "fits": [{"name": k, "done": k in trained} for k in sorted(recipes)],
            "phase": pc.get("phase", ""),
            "failed": sql.execute(
                """SELECT count(*) FROM parts t JOIN posts p ON p.id=t.post
                WHERE p.invalid=0 AND t.stage='failed' AND p.round=?
                AND json_extract(p.review,'$.pending')=1""", (db.get("round", 1),)
            ).fetchone()[0],
            "reused": len(reused),
            "fit_every": threshold,
            "report_time": db.get("pc_reported", 0),
            "labels": labels,
            "queued": queued,
            "scored": scored,
            "mode": db.flow.mode,
            "sources": len(inbox_channel.visible(db, db.get("sources", {}))),
            "online": now - db.get("worker", 0) < 120,
            "reported": now - db.get("pc_reported", 0) < 120,
            "blocked": hub.get("reason", ""),
            "pending": len(hub.get("pending", [])),
            "reasons": sorted(
                {
                    w.get("reason", "unknown")
                    for w in pc.get("waits", {}).values()
                    if w.get("retry", 0) > now
                }
            ),
            "delayed": sql.execute(
                """SELECT count(*) FROM parts WHERE history=0
                AND stage='verified' AND retry>0"""
            ).fetchone()[0],
        }

    def round_state():
        if getattr(db, "dedup_dirty", False):
            with sql:
                parallel.refresh(db)
            db.dedup_dirty = False
        if parallel.active(db):
            pool = db.get(f"active_pool:{db.get('round', 1)}", {})
            if pool.get("ready") and time.time() >= pool["deadline"]:
                with sql:
                    parallel.refresh(db)
        panel = db.get("panel", [])
        reviewed = db.reviewed()
        round_limit = selection_modes.round_limit(db)
        cards = []
        if panel or db.get("mode") == "auto" or not cfg.get("collection_allowed", cfg.get("processing_enabled")):
            used = dedup.review_used(db)
            for post in ready_deck(min(17, round_limit - reviewed)):
                p = db.post(post)
                indices = dedup.visible(db, p["items"], used)
                if not indices:
                    continue
                for i in indices:
                    db.photos.reserve(used, p["items"][i]["key"])
                pred = sql.execute(
                    "SELECT series FROM predictions WHERE post=? ORDER BY version=? DESC LIMIT 1",
                    (p["id"], db.get("model")),
                ).fetchone()
                groups = json.loads(pred[0]) if pred else ["?"] * len(p["items"])
                cards.append(
                    {
                        "id": p["id"],
                        "revision": dedup.card_revision(p, indices),
                        "items": [
                            {k: it[k] for k in ("key", "kind", "pos", "mime") if k in it}
                            | (
                                {"stream": True}
                                if it["kind"] == "video" and it.get("transfer")
                                else {}
                            )
                            for it in (p["items"][i] for i in indices)
                        ],
                        "groups": ["-"] if len(indices) == 1 else [groups[i] for i in indices],
                    }
                )
        current = cards[0] if cards else None
        result = {
            "round": db.get("round", 1),
            "panel": panel,
            "reviewed": reviewed,
            "round_limit": round_limit,
            "current": current,
            "upcoming": cards[1:],
            "total": sql.execute(
                "SELECT count(*) FROM posts WHERE history=0 AND invalid=0"
            ).fetchone()[0],
        }

        if parallel.enabled(db):
            result["progress"] = parallel.progress(db)
        elif db.get("mode") == "auto" and reviewed and not current:
            result["progress"] = {"audit": True, "can_shrink": True}
        if not current and (reviewed < round_limit or parallel.enabled(db)):
            result["waiting"] = round_wait(panel, round_limit - reviewed)
        return result

    def submit_review(data):
        if data["round"] != db.get("round", 1):
            raise Conflict("Раунд закрыт")
        concurrent = parallel.enabled(db)
        with sql:
            parallel.refresh(db)
        post = db.post(data["id"])
        indices = dedup.visible(db, post["items"], dedup.review_used(db))
        if not indices or data["revision"] != dedup.card_revision(post, indices):
            raise Conflict("Состав изменился или найден повтор, включая Inbox. Обновите сверку.")
        if concurrent:
            if not db.get("panel") or data["id"] not in db.get("lineup", []):
                raise Conflict("Пост не входит в текущую сверку")
        elif (
            db.get("mode") != "auto" and cfg.get("collection_allowed", cfg.get("processing_enabled"))
            and not db.get("panel")
        ) or not db.ready(data["id"]):
            raise Conflict("Ожидаем прогнозы моделей")
        if db.get("mode") == "auto" and not db.get("audit:" + data["id"]):
            raise Conflict("Пост больше не участвует в сверке")
        hidden = sorted(set(range(len(post["items"]))) - set(indices))
        votes, groups = data["votes"], data["groups"]
        if hidden:
            if not all(isinstance(x, list) and len(x) == len(indices) for x in (votes, groups)):
                raise Conflict("Проверьте все вложения")
            votes, groups = votes.copy(), groups.copy()
            for i in hidden:
                votes.insert(i, 0)
                groups.insert(i, "-")
        db.review(data["id"], post["revision"], votes, groups, pending=concurrent, hidden=hidden)
        if concurrent:
            with sql:
                parallel.refresh(db)
        if db.get("mode") == "auto":
            db.flow.decision(data["id"])

    def state_data(scope=None, *, public=False):
        if scope == "round":
            return round_state()
        if scope == "palette":
            return palette.snapshot(db)
        if scope == "catalog":
            stamp = db.get("catalog_time", 0)
            result = {
                "account": connection.connected,
                "catalog_time": stamp,
                "reader": db.get("reader", "offline"),
                "reader_retry_at": db.get("reader_retry_at", 0),
            }
            if stamp and connection.connected:
                result["catalog"] = inbox_channel.catalog(db)
            return result
        models = [
            r[0] for r in sql.execute("SELECT DISTINCT version FROM predictions ORDER BY version")
        ]
        catalog = inbox_channel.catalog(db)
        sources = inbox_channel.visible(db, db.get("sources", {}))
        return {
            **round_state(),
            "active_learning": db.get("active_learning", False),
            "catalog": catalog,
            "sources": list(sources),
            "live_unread": db.get("live_unread", False),
            "source_starts": inbox_channel.visible(db, db.get("source_starts", {})),
            "training": list(db.get("training", {})),
            "training_rev": db.get("training_rev", 0),
            "training_dates": db.get("training_dates", {}),
            "default_day": default_day,
            "today": datetime.now(MOSCOW).date().isoformat(),
            "excluded": [str(cfg.get(k)) for k in ("target", "review") if cfg.get(k)],
            "qr_enabled": not public and bool(cfg.get("qr_session")),
            "catalog_time": db.get("catalog_time", 0),
            "rev": db.get("rev", 0),
            "reader": db.get("reader", "offline"),
            "verified_at": db.get("verified_at", 0),
            "reader_retry_at": db.get("reader_retry_at", 0),
            "history_since": cfg.get("history_since"),
            "history_done": db.get("history_done", False),
            "skipped": sql.execute("SELECT count(*) FROM events WHERE kind='skip'").fetchone()[
                0
            ],
            "issues": [
                db.get("issue:" + k)
                for k in [*db.get("training", {}), *sources]
                if db.get("issue:" + k)
            ],
            "history": sql.execute(
                "SELECT count(*) FROM posts WHERE history=1 AND invalid=0"
            ).fetchone()[0],
            "worker": db.get("worker"),
            "mode": db.get("mode", "closed"),
            "versions": models,
            "model": db.get("model"),
            "footer_only": db.get("footer_only", False),
            "threshold": db.get("threshold", 70),
            "can_send": not public and bool(cfg.get("delivery_enabled")),
            "publication": publishing.status(db),
            "metrics": db.metrics(),
            "selection": selection.status(db),
            "automation": {
                **selection_modes.options(db), "previous": db.get("previous_policy"),
                "audit": selection_modes.audit_summary(db),
            },
            "quality": selection_quality.status(db),
            "last_result": {"summary": summary, "metrics": db.metrics(latest=True)}
            if (summary := last_summary())
            else None,
            "account": connection.connected,
            "offers": [
                dict(x)
                for x in sql.execute(
                    "SELECT id,state,updated,error,vote FROM offers ORDER BY updated DESC LIMIT 100"
                )
            ],
        }

    async def state(req):
        return web.json_response(state_data(req.query.get("scope")))

    async def action(req):
        if req.match_info["name"] == "inbox":
            result = await inbox_channel.provision(db, connection, cfg, await req.json())
            return web.json_response(result)
        return await perform(req.match_info["name"], await req.json())

    async def perform(name, data, permit=None):
        if not isinstance(data, dict):
            raise TypeError()
        if name=="refresh-reactions":
            if connection.ready and cfg.get("delivery_enabled"):
                palette.request(db)
            return web.json_response(palette.snapshot(db))
        if name=="inventory-reactions":
            if not connection.ready:
                raise Conflict("Подключите Telegram")
            with sql:
                reactions.start(db,cfg)
            return web.json_response({"ok":True})
        if name=="choose-reaction":
            return web.json_response(publishing.edit_choice(db,data))
        if name=="publication-queue":
            return web.json_response({"rows":publishing.queue(db),**publishing.status(db, coverage=True)})
        if name=="restore-offer":
            with sql:
                publishing.restore(db,data["id"])
            return web.json_response({"ok":True})
        if name=="cancel-send":
            with sql:
                publishing.cancel(db,data["id"])
            return web.json_response({"ok":True})
        if name == "telegram":
            return web.json_response(await connection.action(data, permit=permit))
        if name == "training":
            allowed = {x["id"] for x in inbox_channel.catalog(db)["channels"]} - {
                str(cfg.get("review"))
            }
            if "dates" in data and not isinstance(data["dates"], dict):
                raise Conflict("Проверьте даты обучения")
            db.training(
                data["ids"], data["rev"], allowed, data.get("dates"), cfg.get("history_since")
            )
        elif name == "sources":
            excluded = {str(cfg.get(k)) for k in ("target", "review")}
            allowed = {x["id"] for x in inbox_channel.catalog(db)["channels"]} - excluded
            start = data.get("start", "connected")
            live_unread = data.get("live_unread", db.get("live_unread", False))
            if type(live_unread) is not bool:
                raise Conflict("Проверьте режим сбора непрочитанных")
            ids = data["ids"]
            if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
                raise Conflict("Источник недоступен")
            # Changing only the filter must also work during a catalog refresh.
            current = inbox_channel.visible(db, db.get("sources", {}))
            if "live_unread" in data and set(ids) == current.keys():
                allowed |= current.keys() - excluded
            if not set(ids) <= allowed:
                raise Conflict("Источник недоступен")
            if data["rev"] != db.get("rev", 0):
                raise Conflict("Список изменился. Обновите страницу.")
            added = set(ids) - db.get("sources", {}).keys()
            borders = None
            if start == "unread" and added:
                if not connection.ready:
                    raise Conflict("Дождитесь подключения Telegram и повторите сохранение.")
                reader = connection.reader
                borders = await reader.unread_starts(added)
                if permit and not permit():
                    raise web.HTTPUnauthorized()
                if not connection.ready or connection.reader is not reader:
                    raise Conflict("Сессия изменилась. Повторите сохранение.")
                allowed &= {x["id"] for x in db.get("catalog", {}).get("channels", [])}
            db.sources(ids, data["rev"], allowed, start, data.get("day"), borders,
                       live_unread=live_unread)
        elif name == "refresh":
            if connection.connected:
                connection.reader.request_catalog()
        elif name == "review":
            submit_review(data)
            return web.json_response({"ok": True, "review_state": round_state()})
        elif name == "shrink" or (name == "close" and db.get("mode") == "auto"):
            with sql:
                if type(data["round"]) is not int or data["round"] != db.get("round", 1):
                    raise Conflict("Сверка изменилась")
                if parallel.active(db):
                    parallel.refresh(db)
                    exhausted = parallel.progress(db)["can_shrink"]
                else:
                    exhausted = db.get("mode") == "auto" and not any(ready_deck(1))
                if not exhausted or not db.finish_round(early=True):
                    raise Conflict("Дождитесь готовности прогнозов и оцените доступные посты")
        elif name == "close":
            if parallel.enabled(db):
                raise Conflict("Дождитесь всех оценок и прогнозов")
            # Retain explicit early close for older API clients.
            with sql:
                if data["round"] != db.get("round", 1) or not db.finish_round(early=True):
                    raise Conflict("Нет решений")
        elif name == "settings":
            model = data.get("model")
            mode = data["mode"]
            shadow = mode == "shadow"
            hybrid = mode == "hybrid"
            if hybrid:
                mode = "auto"
            if shadow:
                mode = "review"
            cfg_selection = dict(db.get("selection", {}))
            active = data.get("active_learning", db.get("active_learning", False))
            if type(active) is not bool:
                raise Conflict("Проверьте выбор примеров")
            change = active != db.get("active_learning", False)
            if change and (db.reviewed() or (active and (mode != "review" or not db.get("parallel")))):
                raise Conflict("Меняйте выбор примеров между параллельными сверками")
            if mode != "closed" and bool(cfg_selection.get("shadow")) != shadow and db.reviewed():
                raise Conflict("Завершите сверку перед сменой теневого режима")
            if mode != "closed":
                cfg_selection["shadow"] = shadow
            if "cuts" in data:
                cuts = data["cuts"]
                if (not isinstance(cuts, dict) or set(cuts) != {*selection.STRATEGIES, "video"}
                        or any(type(c) is not int or not 0 <= c <= 100 for c in cuts.values())):
                    raise Conflict("Проверьте пороги отбора")
                cfg_selection.update(
                    cuts={k: cuts[k] for k in selection.STRATEGIES}, video=cuts["video"]
                )
                if db.reviewed() and cfg_selection != db.get("selection", {}):
                    raise Conflict("Изменение порогов доступно между сверками")
            threshold = data["threshold"]
            automation = selection_modes.options(db)
            if (mode == "auto" and not hybrid and db.get("mode") == "auto"
                    and automation["hybrid"] and "automation" not in data):
                raise Conflict("Обновите панель перед выходом из гибридного режима")
            if "automation" in data:
                extra = data["automation"]
                if (mode != "auto" or not isinstance(extra, dict)
                        or set(extra) != {"mini", "video", "diverse"}
                        or type(extra["mini"]) is not int or not 10 <= extra["mini"] <= 20
                        or type(extra["video"]) is not int or not 0 <= extra["video"] <= 100
                        or type(extra["diverse"]) is not bool):
                    raise Conflict("Проверьте порог видео и размер мини-сверки")
                automation.update(extra)
            elif not db.get("automation"):
                automation["video"] = threshold
            automation["hybrid"] = hybrid
            if (
                mode not in ["closed", "review", "auto"]
                or type(threshold) is not int
                or not 0 <= threshold <= 100
            ):
                raise ValueError()
            if (
                model
                and not sql.execute(
                    "SELECT 1 FROM predictions WHERE version=?", (model,)
                ).fetchone()
            ):
                raise ValueError()
            if mode != "closed" and (
                not cfg.get("delivery_enabled") or (mode=="auto" and not model) or db.get("round", 1) < 2
            ):
                raise Conflict("Сначала завершите сверку и подключите бот")
            was_auto = db.get("mode") == "auto"
            previous = selection_modes.policy(db)
            updated = {"model": model, "threshold": threshold, **automation}
            if db.reviewed() and ((mode=="auto") != was_auto or (was_auto and updated != previous)):
                raise Conflict("Сначала закончите параллельную сверку")
            if mode == "auto" and model not in db.metrics():
                # A legacy policy may have been admitted exclusively on audit votes.
                # Preserve the emergency stop without reauthorizing that policy.
                paused = {**publishing.config(db), "pause": True}
                if (was_auto and updated == previous and not change
                        and data.get("publication") == paused
                        and data.get("publication", {}).get("pause") is True):
                    with sql:
                        publishing.schedule(db, paused)
                    return web.json_response({"ok": True, "paused": True})
                raise Conflict("Нет независимой сверки этой версии")
            with sql:
                db.put("selection", cfg_selection)
                if change:
                    db.put("active_learning", active)
                    db.put("lineup", [])
                    number = db.get("round", 1)
                    db.put(f"active:{number}", {})
                    db.put(f"active_pool:{number}", {})
                if "publication" in data:
                    publishing.schedule(db,data["publication"])
                if "reaction_model" in data:
                    if data["reaction_model"] not in ("Hybrid","Color","CLIP","SigLIP"):
                        raise Conflict("Выберите модель реакций")
                    db.put("reaction_model",data["reaction_model"])
                if was_auto and (mode != "auto" or updated != previous):
                    db.put("previous_policy", previous)
                if mode == "auto":
                    if not was_auto:
                        db.put("auto_since", int(time.time()))
                    if not was_auto or updated != previous:
                        sql.execute("DELETE FROM settings WHERE key LIKE 'audit:%' AND NOT EXISTS "
                                    "(SELECT 1 FROM posts WHERE 'audit:'||id=key AND review IS NOT NULL)")
                    db.put("automation", automation)
                for k, v in [
                    ("mode", "hybrid" if hybrid else mode),
                    ("model", model),
                    ("threshold", threshold),
                    ("footer_only", bool(data.get("footer_only"))),
                ]:
                    db.put(k, v)
                if change or (was_auto and mode != "auto"):
                    parallel.refresh(db)
        elif name in ("preview", "release"):
            if data.get("archive"):
                if name=="preview":
                    return web.json_response({**publishing.batch(db,data["limit"]),
                                              "palette_version": db.get("reaction_palette",{}).get("version")})
                if not cfg.get("delivery_enabled"):
                    raise Conflict("Отправка отключена")
                return web.json_response({"count":publishing.release(db,data["limit"],data["tag"])})
            args = (db.get("model"), data["threshold"])
            if not args[0]:
                raise Conflict("Сначала выберите модель в разделе «Поток»")
            recheck = data.get("recheck") is True
            if name == "preview":
                return web.json_response(db.batch(*args, recheck))
            if not cfg.get("delivery_enabled"):
                raise Conflict("Отправка отключена")
            return web.json_response({"count": db.release(*args, data["tag"], recheck)})
        else:
            raise web.HTTPNotFound()
        return web.json_response({"ok": True})

    def first_panel_matches(versions):
        # Milestones are announced on the next PC poll. Wait for the full training
        # snapshot instead of freezing the first intermediate fit at 100 posts.
        if not db.flow.history_settled():
            return False
        status = db.get("pc_status") or {}
        recipes = status.get("recipes", [])
        count = sql.execute("""
            SELECT count(*) FROM posts p WHERE history=1 AND invalid=0
            AND NOT EXISTS (SELECT 1 FROM parts WHERE post=p.id AND stage='failed')
        """).fetchone()[0]
        trained = {
            m["recipe"]: m["version"]
            for m in status.get("versions", [])
            if m.get("history", 0) >= count and m.get("recipe") in recipes
        }
        return bool(
            count
            and recipes
            and len(trained) == len(recipes)
            and [trained[r] for r in recipes] == versions
        )

    def worker_review(review):
        # Legacy train_series ignores "?" only. Keep the archive grouping intact.
        for i in review.get("hidden", ()):
            review["groups"][i] = "?"
        return review

    async def sync(req):
        data = await req.json()
        if not isinstance(data, dict):
            raise TypeError()
        predictions = data.get("predictions", [])
        if not isinstance(predictions, list) or len(predictions) > 10:
            raise Conflict("До 10 прогнозов за запрос")
        current = data.get("epoch") == db.get("epoch", 0) and data.get("round") == db.get(
            "round", 1
        )
        decided = {}
        rated = []
        with sql:
            db.put("worker", int(time.time()))
            if current and bool(db.get("masked_review")) != (data.get("masked_review") == 1):
                db.put("masked_review", data.get("masked_review") == 1)
            if (current and data.get("parallel") == 1 and db.get("history_done")
                    and db.get("mode", "closed") != "auto" and not parallel.enabled(db)):
                db.put("parallel", True)
            # Change rounds only on a plain poll so a final prediction batch
            # always receives an acknowledgement for its own round.
            if current and not predictions and not data.get("ready") and parallel.enabled(db):
                db.finish_round()
            ready = data.get("ready")
            initial = db.get("round", 1) == 1 and bool(db.get("training"))
            if (
                initial
                and db.get("panel")
                and not inbox_channel.visible(db, db.get("sources", {}))
                and not db.reviewed()
                and not first_panel_matches(db.get("panel"))
            ):
                # Older builds pinned a panel during inventory. Only reset an empty round.
                db.put("panel", [])
            if (
                ready
                and not db.get("panel")
                and data.get("epoch") == db.get("epoch", 0)
                and data.get("round") == db.get("round", 1)
            ):
                if not isinstance(ready, list) or not all(VERSION.fullmatch(v) for v in ready):
                    raise ValueError()
                if parallel.enabled(db):
                    labels = expected_labels()
                    status = db.get("pc_status") or {}
                    recipes = status.get("recipes", [])
                    fits = {v["recipe"]: v for v in status.get("versions", [])}
                    valid = (recipes and len(ready) == len(recipes) == len(set(ready))
                             and all(fits.get(k, {}).get("version") == v
                                     and fits[k].get("complete")
                                     and fits[k].get("request", 0) == db.get("train_request", 0)
                                     and fits[k].get("labels", -1) >= labels
                                     for k, v in zip(recipes, ready)))
                    if not valid:
                        ready = []
                if ready and (not initial or first_panel_matches(ready)):
                    db.put("panel", ready)
            masked = any(isinstance(p, dict) and "masked" in p for p in predictions)
            if masked and current:
                assigned = parallel.jobs(db) if parallel.enabled(db) else {}
                masks = parallel.work_hidden(db, assigned)
            for pred in predictions if current else ():
                if not isinstance(pred, dict) or not VERSION.fullmatch(pred["version"]):
                    raise ValueError()
                if "masked" in pred:
                    slots = pred["masked"]
                    if (pred["version"] not in assigned.get(pred["post"], ())
                            or not isinstance(slots, list) or not slots
                            or any(type(i) is not int or i not in masks.get(pred["post"], ())
                                   or pred["scores"][i] != 0 or pred["groups"][i] != "?"
                                   for i in slots)):
                        raise Conflict("Изменились скрытые позиции прогноза")
                if db.record_prediction(
                    pred["post"], pred["version"], pred["scores"], pred["groups"], pred.get("masked")
                ):
                    decided[pred["post"]] = None
                else:
                    rated.append(pred["post"])
            if predictions and current and parallel.active(db):
                parallel.refresh(db)
            if not predictions:
                if current and data.get("pinned") and data["pinned"] == db.get("panel"):
                    supports = data.get("supports", [])
                    if supports and supports != db.get("supports"):
                        db.put("supports", supports)
                parallel.refresh(db)
        if (
            (current or not predictions)
            and cfg.get("delivery_enabled")
            and db.get("mode") == "auto"
        ):
            publishing.refill(db)
            db.flow.audit()
        for post in decided:
            db.flow.decision(post)
        offset = int(data.get("after", 0))
        posts = []
        for row in sql.execute(
            "SELECT rowid,id,invalid FROM posts WHERE rowid>? ORDER BY rowid LIMIT 100", (offset,)
        ).fetchall():
            posts.append(
                {
                    **(
                        db.post(row["id"])
                        if not row["invalid"]
                        else {"id": row["id"], "invalid": 1}
                    ),
                    "seq": row["rowid"],
                }
            )
        for post in posts:
            if (post.get("review") or {}).get("pending"):
                post["review"] = None
            elif post.get("review"):
                worker_review(post["review"])
        events = [
            dict(x)
            for x in sql.execute(
                "SELECT * FROM events WHERE id>? ORDER BY id LIMIT 300",
                (int(data.get("event", 0)),),
            )
        ]
        for event in events:
            if event["kind"] == "review" and '"hidden"' in event["data"]:
                event["data"] = json.dumps(worker_review(json.loads(event["data"])))
        work = parallel.jobs(db) if parallel.enabled(db) else None
        return web.json_response(
            {
                "posts": posts,
                "events": events,
                "visual_pairs": db.photos.pairs(),
                "rated": rated,
                "work": work,
                "work_hidden": parallel.work_hidden(db, work),
                "round": db.get("round", 1),
                "model": db.get("model"),
                "epoch": db.get("epoch", 0),
                "pipeline": db.flow.mode,
                "history_settled": db.flow.history_settled(),
                "evaluation": db.flow.evaluation() if not data.get("predictions") else None,
                "limits": db.flow.limits,
                "train_request": db.get("train_request", 0),
                "history_done": db.get("history_done", False),
                "panel": db.get("panel", []),
                "failed_history": [x[0] for x in sql.execute(
                    "SELECT DISTINCT post FROM parts WHERE history=1 AND stage='failed'"
                )],
                "invalid": [x[0] for x in sql.execute("SELECT id FROM posts WHERE invalid=1")],
            }
        )

    async def manage(app):
        tasks = []
        connection.restore()
        tasks.append(asyncio.create_task(reactions.run(db,connection,cfg)))
        if cfg.get("processing_enabled"):
            tasks.append(asyncio.create_task(target_history.run(db, connection, cfg)))
            tasks.append(asyncio.create_task(backfill_clips(db, connection)))
        if cfg.get("delivery_enabled"):
            tasks.append(asyncio.create_task(palette.run(db,connection,cfg)))
            tasks.append(asyncio.create_task(Publisher(db, cfg, reader=connection).run()))
        try:
            yield
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await connection.close()
            sql.close()

    app.cleanup_ctx.append(manage)
    if os.environ.get("AGENT_WEB_HOST"):
        from .clips import clip_info
        from .web_access import make_public, review_media
        from .web_admin import open_owner

        permissions = frozenset(os.environ.get("AGENT_WEB_PERMISSIONS", "").split(",")) - {""}
        if not permissions <= {"basic", "collection", "telegram", "delivery"}:
            raise ValueError("Invalid Agent Hub permissions")
        controls = {}

        def settings_version():
            return publishing.fingerprint([
                db.get("epoch", 0), db.get("mode", "closed"), db.get("model"),
                db.get("threshold", 70), db.get("footer_only", False), db.get("reaction_model"),
                publishing.config(db), db.get("calendar_start"), db.get("rev", 0),
                db.get("selection", {}), db.get("active_learning", False),
                db.get("automation", {}),
            ])

        def allow(name, required, fields):
            if required not in permissions and not (name == "sources" and "basic" in permissions):
                return

            async def invoke(data, permit):
                if set(data) not in fields:
                    raise ValueError()
                if "rev" in data and type(data["rev"]) is not int:
                    raise ValueError()
                if name == "sources" and "collection" not in permissions:
                    if (not isinstance(data["ids"], list)
                            or not all(isinstance(i, str) for i in data["ids"])):
                        raise ValueError()
                    if ("live_unread" in data or db.flow.mode != "paused"
                            or data["start"] not in ("connected", "date")
                            or not set(inbox_channel.visible(db, db.get("sources", {}))) <= set(data["ids"])):
                        raise web.HTTPForbidden()
                if name == "settings" and (type(data["footer_only"]) is not bool or
                                           not isinstance(data["model"], str)):
                    raise ValueError()
                if name == "settings" and data["version"] != settings_version():
                    raise Conflict("Настройки изменились. Обновите состояние.")
                if name == "release" and data["archive"] is not True:
                    raise ValueError()
                if name == "telegram":
                    expected = {"start": {"op", "attempt"}, "poll": {"op", "attempt"},
                                "cancel": {"op", "attempt"}, "password": {"op", "attempt", "password"}}
                    if set(data) != expected.get(data["op"]) or (
                        data["op"] == "start" and data["attempt"] is not None
                    ):
                        raise ValueError()
                return await perform(name, data, permit)

            controls[name] = invoke

        allow("sources", "collection", tuple(
            {"ids", "rev", "start"} | extra
            for extra in (set(), {"day"}, {"live_unread"}, {"day", "live_unread"})
        ))
        allow("training", "collection", ({"ids", "rev", "dates"},))
        allow("refresh", "telegram", (set(),))
        allow("telegram", "telegram", ({"op", "attempt"}, {"op", "attempt", "password"}))
        settings_fields = {"version", "publication", "reaction_model", "model", "mode",
                           "threshold", "footer_only"}
        allow("settings", "delivery", tuple(settings_fields | extra | other for extra in (
            set(), {"cuts"}, {"active_learning"}, {"cuts", "active_learning"}
        ) for other in (set(), {"automation"})))
        allow("inventory-reactions", "delivery", (set(),))
        allow("refresh-reactions", "delivery", (set(),))
        allow("choose-reaction", "delivery", ({"ref", "rev", "icons"},))
        allow("release", "delivery", ({"archive", "limit", "tag"},))
        allow("restore-offer", "delivery", ({"id"},))
        allow("cancel-send", "delivery", ({"id"},))

        async def flow_action(data, permit):
            if data["op"] == "shrink":
                if "collection" not in permissions:
                    raise web.HTTPForbidden()
                if set(data) != {"op", "round"} or type(data["round"]) is not int:
                    raise ValueError()
                return await perform("shrink", {"round": data["round"]}, permit)
            allowed = {"inventory": {"op"}, "running": {"op"}, "paused": {"op"},
                       "retrain": {"op"}, "retry": {"op", "id"}, "limits": {"op", "values"}}
            if set(data) != allowed.get(data["op"]):
                raise ValueError()
            if "collection" not in permissions and data["op"] != "paused":
                raise web.HTTPForbidden()
            if data["op"] == "retry" and (type(data["id"]) is not int or data["id"] < 0):
                raise ValueError()
            if data["op"] == "limits" and not isinstance(data["values"], dict):
                raise ValueError()
            return web.json_response(control_flow(data))

        if permissions & {"basic", "collection"}:
            controls["control"] = flow_action

        def archive_rows():
            return publishing.batch(db, publishing.MAX_BATCH, count_all=False)["rows"]

        async def restore_current(data, permit):
            key = data.get("key")
            if set(data) != {"key"} or not isinstance(key, str) or not KEY.fullmatch(key):
                raise ValueError()
            card = round_state()["current"]
            current = card and any(item["key"] == key for item in card["items"])
            if not current and not any(
                item["key"] == key for row in archive_rows() for item in row["items"]
            ):
                raise web.HTTPNotFound()
            if not (db.flow.preview / key).exists():
                restore_preview(key)
            return web.json_response({"ok": True})

        if "collection" in permissions:
            controls["restore-preview"] = restore_current

        def with_clip_info(result):
            for card in [result["current"], *result["upcoming"]]:
                if card:
                    for item in card["items"]:
                        if item.get("stream") and (clip := clip_info(db.flow, item["key"])):
                            item.update(seconds=clip["seconds"], source_seconds=clip["source_seconds"])
            return result

        def snapshot():
            result = state_data(public=True)
            result["permissions"] = sorted(permissions)
            if "delivery" in permissions:
                result["settings_version"] = settings_version()
            result["collection_paused"] = db.flow.mode == "paused"
            result["qr_enabled"] = "telegram" in permissions and bool(cfg.get("qr_session"))
            result["can_send"] = "delivery" in permissions and bool(cfg.get("delivery_enabled"))
            result["online"] = time.time() - db.get("worker", 0) < 120
            result["telegram_ready"] = bool(connection.ready)
            result.setdefault("waiting", {})
            return with_clip_info(result)

        def public_review(data):
            card = round_state()["current"]
            if not card or card["id"] != data["id"]:
                raise Conflict("Сверка устарела")
            submit_review(data)
            return snapshot()

        def archive_preview(data):
            if set(data) != {"archive", "limit"} or data["archive"] is not True:
                raise ValueError()
            result = publishing.batch(db, data["limit"])
            if "delivery" not in permissions:
                result.pop("tag")
            return {**result, "palette_version": db.get("reaction_palette", {}).get("version")}

        def preview_media(key):
            return review_media(db, round_state, key, archive=archive_rows)

        async def panel_avatar(params):
            peer, photo = params["peer"], params["photo"]
            if not any(c["id"] == peer and str(c.get("photo")) == photo
                       for c in inbox_channel.catalog(db)["channels"]):
                raise web.HTTPNotFound()
            if not connection.ready:
                raise web.HTTPNotFound()
            reader = connection.reader
            if "telegram" in permissions:
                path = await reader.avatars.get(reader.client, peer, photo)
            else:
                path = reader.avatars.path / f"{peer}_{photo}.jpg"
                if not path.is_file():
                    raise web.HTTPNotFound()
            if not path or not connection.ready or connection.reader is not reader:
                raise web.HTTPNotFound()
            return path, "image/jpeg"

        async def panel_reaction(params):
            return reaction_file(params["doc"]), "image/webp"

        public = make_public(
            open_owner()[0], os.environ["AGENT_WEB_HOST"], snapshot, public_review, preview_media,
            panel={
                "round": lambda: with_clip_info(round_state()),
                "catalog": lambda: state_data("catalog"),
                "palette": lambda: palette.snapshot(db),
                "pipeline": db.flow.status,
                "queue": lambda: {"rows": publishing.queue(db), **publishing.status(db, coverage=True)},
            },
            preview=archive_preview,
            controls=controls,
            on_close=connection.cancel_window,
            pictures={"avatar": panel_avatar, "reaction-art": panel_reaction},
        )

        async def listen(app):
            runner = web.AppRunner(public, access_log=None)
            await runner.setup()
            try:
                await web.TCPSite(runner, "127.0.0.1", 18766).start()
                yield
            finally:
                await runner.cleanup()

        app.cleanup_ctx.append(listen)
    app.router.add_get("/healthz", health)
    app.router.add_get("/", static)
    app.router.add_get("/{name:style.css|app.js|favicon.ico}", static)
    app.router.add_get("/api/state", state)
    def reaction_file(doc):
        if not (doc.isascii() and doc.isdigit() and len(doc) <= 20 and
                "custom:" + doc in reactions.catalog_ids(db)):
            raise web.HTTPNotFound()
        file = db.root / "reaction-art" / (doc + ".webp")
        if not file.is_file():
            raise web.HTTPNotFound()
        return file

    async def reaction_art(req):
        return web.FileResponse(reaction_file(req.match_info["doc"]))

    app.router.add_get("/api/reaction-art/{doc}", reaction_art)
    app.router.add_get("/api/avatar/{peer}/{photo}", avatar)
    app.router.add_get("/api/media/{key}", media)
    app.router.add_get("/api/clip/{key}", playback.issue)
    app.router.add_get("/api/play/{handle}", playback.stream)
    app.router.add_post("/api/revoke-playback", playback.revoke)
    app.router.add_get("/api/worker/media/{key}", media)
    app.router.add_get("/api/pipeline", pipeline)
    app.router.add_post("/api/pipeline", pipeline)
    app.router.add_post("/api/worker/transfer", pipeline)
    async def reaction_work(req):
        return web.json_response(reactions.exchange(db,await req.json()))

    app.router.add_post("/api/worker/reactions",reaction_work)
    app.router.add_post("/api/worker/sync", sync)
    app.router.add_post("/api/{name}", action)
    return app


if __name__ == "__main__":
    cfg = read_config()
    web.run_app(
        make_app(os.environ.get("PULL_CD_DATA", ".local/server"), cfg),
        host="127.0.0.1",
        port=cfg.get("port", 18789),
        access_log=None,
    )
