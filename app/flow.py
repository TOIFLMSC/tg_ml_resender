"""Durable Telegram inventory, transfer and retention. All mutations on the app loop."""

import base64
import json
import re
import shutil
import time

from . import clips, dedup, parallel
from .store import Conflict, dump

GB = 10**9
CHUNK = 8 * 1024**2
LIMITS = {
    "round_posts": 50,
    "preview_seconds": 20,
    "video_seconds": 300,
    "target": 5,
    "maximum": 15,
    "batch": 10 * GB,
    "file": 2 * GB,
    "vps": 10 * GB,
    "pc": 50 * GB,
    "server_reserve": 15 * GB,
    "pc_reserve": 50 * GB,
    "uploads": 2,
    "attempts": 5,
    "fit_every": 25,
    "compare_every": 100,
    "calibrate_every": 250,
    "audit_border": 20,
    "audit_low": 5,
}
MAXIMA = {**LIMITS, "round_posts": 500, "preview_seconds": 60}
KEY = re.compile("[0-9a-f]{64}")
SCHEMA = """
CREATE TABLE IF NOT EXISTS parts(
 id INTEGER PRIMARY KEY AUTOINCREMENT, post TEXT,source TEXT,version INTEGER,history INTEGER,
 slot INTEGER,doc TEXT,size INTEGER,key TEXT,stage TEXT DEFAULT 'waiting',hold INTEGER DEFAULT 0,
 tries INTEGER DEFAULT 0,issue TEXT,at INTEGER,retry INTEGER DEFAULT 0,UNIQUE(post,slot));
CREATE INDEX IF NOT EXISTS pending_parts ON parts(stage,retry,history,id);
CREATE INDEX IF NOT EXISTS shared_parts ON parts(key,hold);
CREATE INDEX IF NOT EXISTS collected_posts ON parts(source,version,history,post);
CREATE TABLE IF NOT EXISTS previews(key TEXT PRIMARY KEY,expires INTEGER);
CREATE TABLE IF NOT EXISTS review_clips(key TEXT PRIMARY KEY,digest TEXT,size INTEGER,
 seconds REAL,source_seconds REAL,created INTEGER);
"""


def now():
    return int(time.time())


def plan(rows, space, limits):
    chosen = []
    posts = set()
    total = 0
    budget = min(space, limits["batch"])
    for row in rows:
        if row["post"] not in posts:
            if len(posts) >= limits["maximum"]:
                break
            if len(posts) >= limits["target"] and total >= budget // 4:
                break
        if total + row["size"] > budget:
            break
        chosen.append(row)
        posts.add(row["post"])
        total += row["size"]
    return chosen


def usage(folder):
    return sum(f.stat().st_size for f in folder.iterdir() if f.is_file())


class Flow:
    def __init__(self, store):
        self.s = store
        self.db = store.db
        self.db.executescript(SCHEMA)
        self.preview = store.root / "previews"
        self.preview.mkdir(exist_ok=True)
        self.last_clean = 0
        self.active = set()
        self.warned = False
        self.reserved = 0
        self.next_clip_check = 0

    @property
    def limits(self):
        saved = self.s.get("limits", {})
        return {key: saved.get(key, default) for key, default in LIMITS.items()}

    @property
    def mode(self):
        return self.s.get("collection", "paused")

    def control(self, op, data):
        with self.db:
            if op in ("inventory", "running", "paused"):
                if op != "paused" and not (self.s.get("sources") or self.s.get("training")):
                    raise Conflict("Сначала выберите каналы")
                self.s.put("collection", op)
            elif op == "limits":
                limits = self.limits
                for k, v in data["values"].items():
                    if (
                        k not in LIMITS
                        or type(v) != int
                        or not 1 <= v <= MAXIMA[k]
                        or (k.endswith("reserve") and v != LIMITS[k])
                    ):
                        raise Conflict("Значение вне согласованного лимита")
                    limits[k] = v
                if not limits["target"] <= limits["maximum"] or not limits["file"] <= limits[
                    "batch"
                ] <= min(limits["vps"], limits["pc"]):
                    raise Conflict("Проверьте размер файла, батча и буфера")
                if (parallel.enabled(self.s) and self.s.reviewed()
                        and self.limits["round_posts"] != limits["round_posts"]):
                    raise Conflict("Меняйте размер раунда между сверками")
                self.s.put("limits", limits)
                self.s.finish_round()
            elif op == "retry":
                self.db.execute(
                    """UPDATE parts SET stage=CASE WHEN hold THEN 'downloaded' WHEN key IS NULL OR issue LIKE 'fetch:%' THEN 'waiting' ELSE 'verified' END,
                issue=NULL,tries=0,retry=0,at=? WHERE stage IN ('failed','retry') AND (?=0 OR id=?)""",
                    (now(), data["id"], data["id"]),
                )
            elif op == "retrain":
                self.s.put("train_request", self.s.get("train_request", 0) + 1)
            else:
                raise Conflict("Неизвестная операция")

    def size_issue(self, size):
        if not size or size < 0:
            return "Размер неизвестен"
        return "Превышен лимит файла" if size > self.limits["file"] else None

    def inbox_issue(self, items):
        # An incomplete album cannot enter training or free its originals.
        for item in items:
            if issue := self.size_issue(item["bytes"]):
                return issue
        size = sum(i["bytes"] for i in items)
        videos = sum(i["kind"] == "video" for i in items)
        if size + clips.MAX_VIDEO * videos + self.preview_reserve() > self.limits["vps"]:
            return "Альбом превышает буфер сервера"

    def reject_inbox(self, post, issue):
        keys = self.db.execute("SELECT key FROM parts WHERE post=? AND hold=1", (post,)).fetchall()
        with self.db:
            self.db.execute(
                "UPDATE parts SET stage='oversize',hold=0,issue=?,at=? WHERE post=?",
                (issue, now(), post),
            )
        for row in keys:
            self.drop(row[0])

    def register(self, post, source, version, history, doc, items):
        inbox = source == self.s.inbox_source
        album_issue = self.inbox_issue(items) if inbox else None
        if inbox:
            doc = {**doc, "caption": "", "entities": []}
        accepted = False
        for it in items:
            size = it["bytes"]
            issue = album_issue or self.size_issue(size)
            inserted = self.db.execute(
                """INSERT OR IGNORE INTO parts(post,source,version,history,slot,doc,size,stage,issue,at)
                VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (
                    post,
                    source,
                    version,
                    history,
                    it["pos"],
                    dump({**doc, "item": it}),
                    size,
                    "oversize" if issue else "waiting",
                    issue,
                    now(),
                ),
            )
            if inserted.rowcount and not issue:
                accepted = True
        return accepted

    def current(self, r):
        key = "training" if r["history"] else "sources"
        return self.s.get(key, {}).get(r["source"]) == r["version"]

    def space(self):
        lim = self.limits
        used = usage(self.s.media) + usage(self.preview)
        free = shutil.disk_usage(self.s.media).free
        ratio = used / lim["vps"]
        self.warned = ratio >= 0.95 or (self.warned and ratio > 0.70)
        return (
            used,
            free,
            max(0, min(lim["vps"] - used, free - lim["server_reserve"])) if not self.warned else 0,
        )

    def history_settled(self):
        return bool(self.s.get("history_done")) and not any(
            self.current(r)
            for r in self.db.execute(
                "SELECT * FROM parts WHERE history=1 AND stage NOT IN ('extracted','completed','oversize','failed','retired')"
            )
        )

    def preview_reserve(self, held=0):
        return min(self.limits["vps"] // 10, 2_500_000 * (held + 150))

    def round_room(self):
        """Reserve one place per pending post, including partially transferred albums."""
        if self.s.get("mode", "closed") == "auto":
            return None
        room = self.limits["round_posts"] - self.s.reviewed()
        if parallel.enabled(self.s):
            low, target = parallel.targets(self.s)
            count = sum(1 for _ in self.pending_posts())
            pc = self.s.get("pc_status", {})
            spare = min(self.space()[2], self.limits["pc"] - pc.get("used", 0),
                        pc.get("free", 10**15) - self.limits["pc_reserve"])
            if spare < 2 * clips.MAX_VIDEO:
                target = 0
            elif spare < self.limits["file"]:
                target = min(low, spare // clips.MAX_VIDEO)
            return max(0, room + min(200, target) - count)
        if room <= 0:
            return 0
        return max(0, room - sum(1 for _ in self.pending_posts()))

    def pending_posts(self):
        """Unreviewed queue, including albums still downloading, one slot per post."""
        # A completed training set with e.g. photos only cannot score video.
        # Do not let such posts consume every slot while waiting for a missing head.
        missing = None
        if self.s.get("history_done") and self.s.get("panel"):
            kinds = {
                row[0]
                for row in self.db.execute("""
                SELECT DISTINCT json_extract(i.value,'$.kind')='photo'
                FROM posts p, json_each(p.items) i
                WHERE p.invalid=0 AND (p.history=1 OR
                  (p.review IS NOT NULL AND json_extract(p.review,'$.votes['||i.key||']')=1))
                LIMIT 2
            """)
            }
            if len(kinds) == 1:
                missing = 1 - next(iter(kinds))
        limits = self.limits
        # A reduced limit must not reserve a round slot forever. Only account for
        # permanent capacity here, not transient free space during transfers.
        pending = self.db.execute(
            """
            WITH blocked AS (
                SELECT DISTINCT post FROM parts WHERE history=0 AND (
                    stage='failed'
                    OR (stage IN ('waiting','retry','downloaded') AND size>:file)
                    OR (stage='verified' AND size>:batch)
                    OR (json_extract(doc,'$.item.kind')='video'
                        AND stage IN ('waiting','downloaded','verified','retry') AND size>:video_room)
                    OR (stage='waiting' AND size+CASE WHEN json_extract(doc,'$.item.kind')='video'
                        THEN :clip ELSE 0 END>:download)
                )
            )
            SELECT id FROM (
                SELECT p.id FROM posts p WHERE p.history=0 AND p.invalid=0 AND p.review IS NULL
                  AND NOT EXISTS (SELECT 1 FROM offers WHERE post=p.id)
                  AND (:missing IS NULL OR NOT EXISTS (
                    SELECT 1 FROM json_each(p.items) i
                    WHERE (json_extract(i.value,'$.kind')='photo')=:missing))
                  AND NOT EXISTS (SELECT 1 FROM blocked WHERE post=p.id)
                  AND NOT EXISTS (SELECT 1 FROM predictions m WHERE m.post=p.id AND m.blind=0
                    AND m.version IN (SELECT value FROM json_each(
                        (SELECT value FROM settings WHERE key='panel'))))
                UNION
                SELECT r.post FROM parts r JOIN settings s ON s.key='sources'
                  JOIN json_each(s.value) j ON j.key=r.source AND j.value=r.version
                WHERE r.history=0 AND r.stage NOT IN ('retired','oversize')
                  AND r.source IS NOT :inbox
                  AND NOT EXISTS (SELECT 1 FROM posts WHERE id=r.post)
                  AND NOT EXISTS (SELECT 1 FROM blocked WHERE post=r.post)
            )
        """,
            {
                "missing": missing,
                "inbox": self.s.inbox_source,
                "file": limits["file"],
                "batch": limits["batch"],
                "download": limits["vps"] - self.preview_reserve(),
                "clip": clips.MAX_VIDEO,
                "video_room": limits["pc"] - clips.MAX_VIDEO,
            },
        )
        if parallel.enabled(self.s):
            excluded = set(self.s.get("duplicates", []))
        else:
            used = dedup.review_used(self.s)
            excluded = {
                p for p, raw in self.db.execute(
                    "SELECT id,items FROM posts WHERE invalid=0 AND history=0 AND review IS NULL"
                ) if not dedup.visible(self.s, json.loads(raw), used)
            }
        return (row[0] for row in pending if row[0] not in excluded)

    def batch(self):
        available = self.space()[2]
        if self.s.get("sources"):
            reserved = self.db.execute(
                "SELECT count(*) FROM parts WHERE history=0 AND hold=1 AND stage IN ('downloaded','verified','retry')"
            ).fetchone()[0]
            videos = self.db.execute("""SELECT count(*) FROM parts WHERE history=0
                AND hold=1 AND stage IN ('downloaded','verified','retry')
                AND json_extract(doc,'$.item.kind')='video'""").fetchone()[0]
            available = max(
                0, available - self.preview_reserve(reserved) - clips.MAX_VIDEO * videos
            )
        # Rank post IDs before applying the file window: one channel may already
        # have hundreds of waiting files. Resume a split album before rotating.
        last = self.s.get("last_download", {})
        rows = self.db.execute(
            """
            WITH inbox_ready AS (
              SELECT post FROM parts WHERE source=:inbox AND history=0
              GROUP BY post HAVING
                max(stage IN ('failed','oversize','retired'))=0
                AND max(size)<=:file
                AND sum(CASE WHEN hold THEN 0 ELSE size +
                    CASE WHEN json_extract(doc,'$.item.kind')='video' THEN :clip ELSE 0 END
                    END)<=:available
            ), pending AS (
              SELECT r.id,r.post,r.history,r.source FROM parts r
              JOIN settings s ON s.key=CASE r.history WHEN 1 THEN 'training' ELSE 'sources' END
              JOIN json_each(s.value) j ON j.key=r.source AND j.value=r.version
              WHERE (r.stage='waiting' OR (r.stage='retry' AND (r.key IS NULL OR r.issue LIKE 'fetch:%')))
                AND r.retry<=:now AND r.size<=:capacity
                AND (r.source IS NOT :inbox OR r.post IN (SELECT post FROM inbox_ready))
                AND (r.history=1 OR json_extract(r.doc,'$.item.kind') IS NOT 'video' OR r.size<=:video_room)
            ), turns AS (
              SELECT post, row_number() OVER (
                PARTITION BY source,post=:tail ORDER BY min(id)
              ) AS turn FROM pending WHERE history=0 GROUP BY post
            )
            SELECT r.* FROM pending p JOIN parts r ON r.id=p.id LEFT JOIN turns t ON t.post=p.post
            ORDER BY (p.source IS :inbox) DESC, p.history DESC, CASE WHEN p.history=1 THEN p.id END,
              (p.post=:tail) DESC, t.turn, p.source<=:last,p.source,p.id LIMIT 150
            """,
            {
                "now": now(),
                "inbox": self.s.inbox_source,
                "file": self.limits["file"],
                "available": available,
                "clip": clips.MAX_VIDEO,
                "tail": last.get("post", ""),
                "last": last.get("source", ""),
                "capacity": min(available, self.limits["batch"], self.limits["file"]),
                "video_room": min(available, self.limits["pc"]) - clips.MAX_VIDEO,
            },
        )
        selected = plan(rows, available, self.limits)
        # Reserve all additional video copies before downloading this batch.
        extra = 0
        for index, row in enumerate(selected):
            if not row["history"] and json.loads(row["doc"]).get("item", {}).get("kind") == "video":
                extra += clips.MAX_VIDEO
            available -= row["size"]
            if available < extra:
                return selected[:index]
        return selected

    def failed(self, r, issue):
        if r["stage"] == "waiting" or (r["issue"] or "").startswith("fetch:"):
            issue = "fetch:" + issue
        n = r["tries"] + 1
        stage = "failed" if n >= self.limits["attempts"] else "retry"
        if stage == "failed":
            self.s.dedup_dirty = True
        release = []
        with self.db:
            self.db.execute(
                "UPDATE parts SET tries=?,stage=?,issue=?,at=?,retry=? WHERE id=?",
                (n, stage, issue[:120], now(), now() + min(600, 10 * 2 ** min(n, 6)), r["id"]),
            )
            if (stage == "failed" and r["source"] == self.s.inbox_source
                    and not self.db.execute("SELECT 1 FROM posts WHERE id=?", (r["post"],)).fetchone()):
                # A terminal fetch failure may leave earlier slots holding space forever.
                # Retries download the whole album against fresh Telegram metadata.
                release = self.db.execute(
                    "SELECT key FROM parts WHERE post=? AND hold=1", (r["post"],)
                ).fetchall()
                self.db.execute(
                    """UPDATE parts SET hold=0,key=NULL,stage='waiting'
                    WHERE post=? AND hold=1 AND stage='downloaded'""", (r["post"],)
                )
        for row in release:
            self.drop(row[0])

    def downloaded(self, r, key):
        with self.db:
            # Fast downloads can share a timestamp. Preserve their order for the PC.
            sequence = self.s.get("last_download", {}).get("sequence", 0) + 1
            self.db.execute(
                """UPDATE parts SET key=?,hold=1,stage='downloaded',issue=NULL,at=?,retry=0,
                doc=CASE WHEN history=0 THEN json_set(doc,'$.download_order',?) ELSE doc END
                WHERE id=?""",
                (key, now(), sequence, r["id"]),
            )
            if not r["history"]:
                self.s.put(
                    "last_download",
                    {"source": r["source"], "post": r["post"], "sequence": sequence},
                )
        self.assemble(r["post"])

    def assemble(self, post):
        rows = self.db.execute(
            "SELECT * FROM parts WHERE post=? ORDER BY slot", (post,)
        ).fetchall()
        inbox = bool(rows) and rows[0]["source"] == self.s.inbox_source
        if not inbox:
            rows = [r for r in rows if r["stage"] != "oversize"]
        if not rows or not self.current(rows[0]) or any(not r["key"] for r in rows):
            return
        if inbox and any(r["stage"] != "downloaded" or not r["hold"] for r in rows):
            return
        if self.db.execute("SELECT 1 FROM posts WHERE id=?", (post,)).fetchone():
            return
        unique = {}
        for r in rows:
            doc = json.loads(r["doc"])
            unique.setdefault(r["key"], {**doc["item"], "key": r["key"], "transfer": r["id"]})
        if inbox and (len(unique) != len(rows) or len(rows) != len(doc["item"]["origin"])):
            self.reject_inbox(post, "Неполный альбом или повтор файла")
            return
        self.s.add(
            post,
            r["source"],
            doc["stamp"],
            bool(r["history"]),
            list(unique.values()),
            doc["caption"],
            doc["entities"],
        )

    def drop(self, key):
        if not key or not KEY.fullmatch(key) or key in self.active:
            return
        if self.db.execute("SELECT 1 FROM parts WHERE key=? AND hold=1", (key,)).fetchone():
            return
        if self.db.execute(
            """SELECT 1 FROM posts,json_each(posts.items) j WHERE json_extract(j.value,'$.key')=?
            AND json_extract(j.value,'$.transfer') IS NULL""",
            (key,),
        ).fetchone():
            return
        (self.s.media / key).unlink(missing_ok=True)

    def release(self, post, keep=()):
        rows = self.db.execute(
            "SELECT id,key FROM parts WHERE post=? AND hold=1 AND stage IN ('extracted','completed')",
            (post,),
        ).fetchall()
        with self.db:
            for r in rows:
                if r["key"] not in keep:
                    self.db.execute("UPDATE parts SET hold=0,at=? WHERE id=?", (now(), r["id"]))
        for r in rows:
            self.drop(r["key"])

    def jobs(self, room=None, previews=False):
        if self.mode != "running":
            return []
        rows = self.db.execute(
            """SELECT * FROM parts WHERE stage IN ('verified','downloaded','retry')
        AND (?=0 OR (history=0 AND NOT EXISTS(SELECT 1 FROM previews p WHERE p.key=parts.key)))
        AND EXISTS(SELECT 1 FROM settings s,json_each(s.value) j
            WHERE s.key=CASE parts.history WHEN 1 THEN 'training' ELSE 'sources' END
            AND j.key=parts.source AND j.value=parts.version) AND key IS NOT NULL
        AND COALESCE(issue,'') NOT LIKE 'fetch:%' AND retry<=? AND (?=0 OR hold=1 AND stage!='verified')
            AND size<=CASE WHEN stage='verified' THEN ? ELSE ? END
            AND (? IS NULL OR stage='verified' OR size<=?)
            AND (source IS NOT ? OR EXISTS (SELECT 1 FROM posts WHERE id=parts.post AND invalid=0))
            ORDER BY (source IS ?) DESC, CASE WHEN post IN (
                SELECT id FROM posts WHERE round=? AND invalid=0 AND json_extract(review,'$.pending')=1
            ) THEN 0 WHEN post IN (SELECT value FROM json_each(?)) THEN 1 ELSE 2 END,
                     CASE WHEN stage='verified' AND retry=0 THEN 0
                          WHEN id=(SELECT id FROM parts WHERE stage='verified' AND retry>0
                                   AND retry<=? ORDER BY retry,id LIMIT 1) THEN 1 ELSE 2 END,
                     CASE WHEN stage='verified' AND retry>0 THEN retry ELSE at END,
                     history DESC, json_extract(doc,'$.download_order'), id LIMIT 150""",
            (
                int(previews),
                now(),
                int(not previews and bool(self.s.get("pc_status", {}).get("hub", {}).get("reason"))),
                self.limits["batch"],
                self.limits["file"],
                room,
                room,
                self.s.inbox_source,
                self.s.inbox_source,
                self.s.get("round", 1),
                dump(self.s.get("lineup", [])) if parallel.enabled(self.s) else "[]",
                now(),
            ),
        )
        jobs = []
        concurrent = parallel.enabled(self.s)
        for r in rows:
            if not self.current(r):
                continue
            jobs.append(
                {k: r[k] for k in ("post", "id", "key", "size", "stage", "history", "hold")}
                | {"item": json.loads(r["doc"])["item"]}
                | ({"prepared": True} if concurrent and not r["history"]
                   and parallel.available(self.s, [{**json.loads(r["doc"])["item"], "key": r["key"]}])
                   else {})
                | ({"clip_only": True} if json.loads(r["doc"]).get("clip_only") else {})
            )
        return plan(jobs, self.limits["batch"], self.limits)

    def ack(self, data):
        r = self.db.execute(
            "SELECT * FROM parts WHERE id=? AND key=?", (data["id"], data["key"])
        ).fetchone()
        if not r or not self.current(r):
            raise Conflict("Устаревшее вложение")
        op = data["op"]
        stage = r["stage"]
        key = r["key"]
        if op == "error" and stage in ("retry", "downloaded", "verified"):
            self.failed(r, str(data["error"]))
        elif op == "missing" and stage in (
            "verified",
            "downloaded",
            "retry",
            "extracted",
            "completed",
        ):
            with self.db:
                self.db.execute(
                    "UPDATE parts SET stage='waiting',hold=0,retry=0,at=? WHERE id=?",
                    (now(), r["id"]),
                )
        elif op == "deferred" and stage == "verified":
            # Keep the verified receipt and local original. No transfer retry or failed attempt.
            with self.db:
                self.db.execute("UPDATE parts SET retry=? WHERE id=?", (now() + 60, r["id"]))
        elif op == "verified" and stage in ("downloaded", "retry", "verified"):
            with self.db:
                self.db.execute(
                    "UPDATE parts SET stage='verified',issue=NULL,retry=0,hold=?,at=? WHERE id=?",
                    (int(not r["history"]), now(), r["id"]),
                )
            if r["history"]:
                self.drop(key)
        elif op in ("preview", "extracted") and stage in ("verified", "extracted", "completed"):
            if stage != "verified":
                return
            early = op == "preview"
            if early and (r["history"] or not parallel.enabled(self.s)):
                raise Conflict("Ранняя подготовка недоступна")
            if not r["history"] and "preview" in data:
                raw = base64.b64decode(data["preview"], validate=True)
                if not (
                    0 < len(raw) <= 2_500_000
                    and (raw.startswith(b"RIFF") and raw[8:12] == b"WEBP" or raw[4:8] == b"ftyp")
                ):
                    raise Conflict("Некорректное превью")
                used, free, _ = self.space()
                if len(raw) + self.reserved > min(
                    free - self.limits["server_reserve"], self.limits["vps"] - used
                ):
                    raise Conflict("Недостаточно места")
                dest = self.preview / key
                tmp = dest.with_suffix(".part")
                tmp.write_bytes(raw)
                tmp.replace(dest)
            elif not r["history"] and not (self.preview / key).is_file():
                raise Conflict("Нет превью")
            with self.db:
                if not r["history"]:
                    self.db.execute(
                        "INSERT OR REPLACE INTO previews VALUES(?,?)", (key, now() + 7 * 86400)
                    )
                if early:
                    parallel.refresh(self.s)
                    return
                self.db.execute(
                    "UPDATE parts SET stage='extracted',doc=json_remove(doc,'$.clip_only'),issue=NULL,at=? WHERE id=?",
                    (now(), r["id"]),
                )
            if not r["history"]:
                if not self.db.execute("SELECT 1 FROM posts WHERE id=?", (r["post"],)).fetchone():
                    self.release(r["post"])
                else:
                    self.decision(r["post"])
        elif op == "completed" and stage in ("completed", "extracted"):
            if stage == "completed":
                return
            with self.db:
                self.s.put("last_completed", now())
                self.db.execute(
                    "UPDATE parts SET stage='completed',at=? WHERE id=?", (now(), r["id"])
                )
        else:
            raise Conflict("Неподходящий этап")

    def recover(self):
        for r in self.db.execute("SELECT * FROM parts WHERE hold=1").fetchall():
            if not (self.s.media / r["key"]).is_file():
                with self.db:
                    self.db.execute(
                        "UPDATE parts SET hold=0,stage=CASE WHEN stage IN ('downloaded','retry') THEN 'waiting' ELSE stage END WHERE id=?",
                        (r["id"],),
                    )
        for row in self.db.execute(
            "SELECT DISTINCT post FROM parts WHERE post NOT IN (SELECT id FROM posts)"
        ).fetchall():
            self.assemble(row[0])

    def clean(self):
        if now() - self.last_clean < 600:
            return
        self.last_clean = now()
        clips.cleanup(self, self.warned)
        with self.db:
            self.db.execute("""UPDATE parts SET stage='retired',hold=0 WHERE stage!='retired' AND
                NOT EXISTS(SELECT 1 FROM settings s,json_each(s.value) j WHERE s.key=CASE parts.history WHEN 1 THEN 'training' ELSE 'sources' END AND j.key=parts.source AND j.value=parts.version)""")
            for r in self.db.execute(
                """SELECT key FROM previews WHERE (expires<=? OR ?=1) AND NOT EXISTS(
                    SELECT 1 FROM parts r JOIN posts p ON p.id=r.post WHERE r.key=previews.key
                    AND p.invalid=0 AND p.review IS NULL AND r.history=0
                    AND r.stage!='retired' AND NOT EXISTS(SELECT 1 FROM offers WHERE post=p.id)
                    AND p.id NOT IN (SELECT value FROM json_each(?))
                    AND ?=1)""", (now(), int(self.warned and parallel.enabled(self.s)),
                                  dump(self.s.get("duplicates", [])), int(parallel.enabled(self.s)))
            ).fetchall():
                (self.preview / r[0]).unlink(missing_ok=True)
                clips.file_for(self, r[0]).unlink(missing_ok=True)
                self.db.execute("DELETE FROM review_clips WHERE key=?", (r[0],))
                self.db.execute("DELETE FROM previews WHERE key=?", (r[0],))
        for folder in [self.s.media, self.preview]:
            for path in folder.iterdir():
                if path.is_file() and now() - path.stat().st_mtime > 86400:
                    if path.suffix == ".part" and not self.active:
                        path.unlink(missing_ok=True)
                    elif folder == self.s.media and KEY.fullmatch(path.name):
                        self.drop(path.name)

    def part_status(self, part_id):
        if not 0 < part_id < 2**63:
            raise Conflict("Некорректный номер вложения")
        row = self.db.execute(
            """SELECT id,post,slot,issue,stage,tries,size,at,retry,hold,
                json_extract(doc,'$.item.kind') kind, json_extract(doc,'$.refresh') refresh
               FROM parts WHERE id=?""", (part_id,)
        ).fetchone()
        if not row:
            raise Conflict("Вложение не найдено")
        return {**row, "refresh": json.loads(row["refresh"]) if row["refresh"] else None}

    def status(self):
        used, free, room = self.space()
        inbox = self.s.inbox_source
        issues = [
            dict(x)
            for x in self.db.execute("""SELECT id,post,slot,issue,stage,tries,size,at,retry,json_extract(doc,'$.item.kind') kind FROM parts
            WHERE source IS NOT ? AND stage IN ('retry','failed','oversize')
            ORDER BY at DESC LIMIT 100""", (inbox,))
        ]
        totals = [
            dict(r)
            for r in self.db.execute("""SELECT history,stage,source,json_extract(doc,'$.item.kind') kind,count(*) n,sum(size) bytes
            FROM parts WHERE source IS NOT ? AND stage!='retired' GROUP BY history,stage,source,kind""",
            (inbox,))
        ]
        return {
            "mode": self.mode,
            "reads": self.s.get("read_report", {}),
            "limits": self.limits,
            "maxima": MAXIMA,
            "worker": self.s.get("worker", 0),
            "online": now() - self.s.get("worker", 0) < 120,
            "pc": self.s.get("pc_status"),
            "as_of": now(),
            "last_completed": self.s.get("last_completed")
            or self.db.execute("SELECT max(at) FROM parts WHERE stage='completed'").fetchone()[0],
            "delayed": self.db.execute(
                "SELECT count(*) FROM parts WHERE stage='verified' AND retry>0"
            ).fetchone()[0],
            "issues": issues,
            "rows": totals,
            "used": used,
            "free": free,
            "room": room,
            "warning": used >= 0.8 * self.limits["vps"],
            "snapshot": self.s.get("history_done", False),
            "server_speed": self.s.get("server_speed", 0),
            "finished": self.history_settled(),
            "limited": self.s.get("reader_retry_at", 0),
            "measurement": self.s.get("measurement", {}),
            "batch": self.s.get("last_batch"),
            "active": self.s.get("active_download") if self.active else None,
            "inventory": self.db.execute(
                "SELECT count(DISTINCT post) FROM parts WHERE stage!='retired'"
            ).fetchone()[0],
            "unique": self.db.execute(
                "SELECT count(DISTINCT key) FROM parts WHERE stage!='retired'"
            ).fetchone()[0],
            "labels": self.db.execute(
                "SELECT count(*) FROM events WHERE kind IN ('review','telegram')"
            ).fetchone()[0],
            "overdue": self.db.execute(
                "SELECT count(*) FROM parts WHERE stage='failed' AND at<?", (now() - 72 * 3600,)
            ).fetchone()[0],
            "sources": [
                dict(r)
                for r in self.db.execute(
                    """SELECT source,history,count(DISTINCT post) posts, count(*) files,sum(size) bytes
                    FROM parts WHERE source IS NOT ? AND stage!='retired' GROUP BY source,history""",
                    (inbox,),
                )
            ],
        }

    def decision(self, post):
        """Hold only files selected for Resend until Telegram confirms receipt."""
        offers = self.db.execute(
            "SELECT state,items,payload FROM offers WHERE post=?", (post,)
        ).fetchall()
        if offers:
            keep = set()
            for offer in offers:
                if offer["state"] in ("sent", "rejected", "revoked", "unsupported", "duplicate"):
                    continue
                received = json.loads(offer["payload"]).get("file_ids", {})
                keep.update(i["key"] for i in json.loads(offer["items"]) if i["key"] not in received)
            self.release(post, keep)
            return
        if (
            self.s.get("mode") != "auto"
            or self.s.is_rated(post)
            or self.db.execute(
                "SELECT 1 FROM predictions WHERE post=? AND version=?", (post, self.s.get("model"))
            ).fetchone()
        ):
            self.release(post)

    def refresh_clips(self):
        # A restore or upgrade can leave only the small legacy preview. Reuse
        # the fingerprint and expected SHA, never invalidate the existing vote panel.
        if self.mode != "running" or self.next_clip_check > now():
            return
        self.next_clip_check = now() + 60
        rows = self.db.execute("""SELECT r.* FROM parts r JOIN posts p ON p.id=r.post
            WHERE r.history=0 AND r.stage IN ('completed','extracted')
            AND p.invalid=0 AND p.review IS NULL AND (? OR json_extract(r.doc,'$.item.kind')='video')
            AND NOT EXISTS(SELECT 1 FROM offers WHERE post=p.id)
            AND NOT EXISTS(SELECT 1 FROM parts x WHERE x.key=r.key
                AND x.stage NOT IN ('completed','extracted','retired','oversize'))
            ORDER BY r.id""", (int(parallel.enabled(self.s) or self.s.get("mode") == "auto"),)).fetchall()
        excluded = set(self.s.get("duplicates", [])) if parallel.enabled(self.s) else set()
        seen = set()
        with self.db:
            for row in rows:
                key = row["key"]
                if self.s.get("mode") == "auto" and not self.s.get("audit:" + row["post"]):
                    continue
                if not key or key in seen or row["post"] in excluded or not self.current(row):
                    continue
                video = json.loads(row["doc"])["item"]["kind"] == "video"
                if (not video or clips.clip_info(self, key)) and (
                    (not parallel.enabled(self.s) and self.s.get("mode") != "auto")
                    or (self.preview / key).is_file()
                ):
                    continue
                seen.add(key)
                stage = "downloaded" if row["hold"] and (self.s.media / key).exists() else "waiting"
                self.db.execute(
                    """UPDATE parts SET stage=?,tries=0,retry=0,issue=NULL,
                    doc=json_set(doc,'$.clip_only',1) WHERE id=?""",
                    (stage, row["id"]),
                )

    def transfer(self, data):
        if data["op"] == "clip":
            return clips.receive_clip(self, data)
        if data["op"] == "pulse":
            with self.db:
                self.s.put("worker", now())
            return {"mode": self.mode}
        if data["op"] == "measurement":
            work = self.evaluation()
            if work and work["count"] == data["count"] and data["epoch"] == self.s.get("epoch", 0):
                old = self.s.get("measurement", {})
                with self.db:
                    self.s.put(
                        "measurement",
                        {
                            "count": data["count"],
                            "calibrated": data["count"]
                            if work["calibrate"]
                            else old.get("calibrated", 0),
                            "summary": data["summary"],
                            "thresholds": data["thresholds"]
                            if work["calibrate"]
                            else old.get("thresholds", {}),
                        },
                    )
            return {"ok": True}
        if data["op"] != "poll":
            self.ack(data)
            return {"ok": True}
        with self.db:
            self.s.put("worker", now())
            self.s.put("pc_status", data["status"])
            self.s.put("pc_reported", now())
        if data["status"].get("stream_video") == 1:
            self.refresh_clips()
        done = []
        cancelled = []
        for pair in data.get("receipts", [])[:500]:
            row = self.db.execute(
                "SELECT * FROM parts WHERE id=? AND key=?", (pair[0], pair[1])
            ).fetchone()
            if not row:
                continue
            if not self.current(row):
                cancelled.append(pair)
                continue
            if row["stage"] == "completed" or (
                row["stage"] == "extracted"
                and (
                    row["history"]
                    or parallel.enabled(self.s)
                    or self.db.execute(
                        "SELECT 1 FROM parts WHERE post=? AND stage IN ('failed','oversize')",
                        (row["post"],),
                    ).fetchone()
                    or self.db.execute(
                        "SELECT 1 FROM predictions WHERE post=?", (row["post"],)
                    ).fetchone()
                    or self.s.is_rated(row["post"])
                )
            ):
                done.append(pair)
        return {
            "mode": self.mode,
            "jobs": self.jobs(data.get("fit_room"), previews=bool(
                data.get("previews") and parallel.enabled(self.s)
            )),
            "limits": self.limits,
            "done": done,
            "cancelled": cancelled,
            "request": self.s.get("train_request", 0),
        }

    def evaluation(self):
        if self.mode != "running":
            return None
        count = self.db.execute(
            """SELECT count(*) FROM events WHERE kind IN ('review','telegram')"""
        ).fetchone()[0]
        last = self.s.get("measurement", {})
        comp = self.limits["compare_every"]
        cal = self.limits["calibrate_every"]
        compare = count // comp > last.get("count", 0) // comp
        tune = count // cal > last.get("calibrated", 0) // cal
        if not compare and not tune:
            return None
        if self.s.reviewed():
            return None
        return {
            "count": count,
            "calibrate": tune,
            "scores": self.s.metrics(),
            "threshold": self.s.get("threshold", 70),
        }

    def audit(self):
        if self.s.get("mode") != "auto":
            return
        from .selection_modes import audit

        audit(self.s)
