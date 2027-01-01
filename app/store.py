"""SQLite state transitions. Only a verified Telegram callback can queue a final send."""

import hashlib
import json
import secrets
import sqlite3
import time
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from . import selection_modes as modes

MOSCOW = ZoneInfo("Europe/Moscow")


def history_start(day):
    try:
        chosen = date.fromisoformat(day)
        if day != chosen.isoformat() or chosen > datetime.now(MOSCOW).date() or chosen.year < 2013:
            raise ValueError()
    except (TypeError, ValueError) as exc:
        raise Conflict("Укажите дату с 2013 года по сегодня по Москве") from exc
    return int(datetime.combine(chosen, datetime.min.time(), MOSCOW).timestamp())


class Conflict(ValueError):
    pass


def dump(x):
    return json.dumps(x, ensure_ascii=False, sort_keys=True, allow_nan=False)


def upload_limit(item):
    return (10 if item["kind"] == "photo" else 50) * 1024 * 1024


def series_rows(post, selected, predicted):
    """Partition before thresholding so a hidden member can be restored in its own shoot."""
    manual = (post.get("review") or {}).get("groups", ["?"] * len(predicted))
    labels = set("ABCDEFGHIJ")
    # Letter names are local to each annotation. Match them by shared members only.
    used = labels.intersection(manual)
    aliases = {}
    for name in dict.fromkeys(predicted):
        if name not in labels:
            continue
        matched = {m for m, p in zip(manual, predicted) if p == name and m in labels}
        if len(matched) == 1:
            aliases[name] = next(iter(matched))
        elif not matched:
            alias = name if name not in used else min(labels - used, default="-")
            aliases[name] = alias
            used.add(alias)
    groups = {}
    for item, m, p in zip(post["items"], manual, predicted, strict=True):
        group = aliases.get(p, "-") if m == "?" else m
        groups.setdefault(group, []).append(item)
    shoots = {g for g, members in groups.items() if g in labels and len(members) >= 2}
    base = {"post": post["id"], "revision": post["revision"]}
    if len(shoots) < 2:
        return [{**base, "items": selected}]
    by_key = {i["key"]: g for g, group in groups.items() if g in shoots for i in group}
    scopes = {}
    for i in post["items"]:
        scopes.setdefault(by_key.get(i["key"]), []).append(i["key"])
    rows = []
    for name, scope in scopes.items():
        items = [i for i in selected if i["key"] in scope]
        if items:
            label = f"Серия {name}" if name else "Отдельные"
            rows.append({**base, "series": label, "scope": scope, "items": items})
    return rows


def prepare_offers(db):
    """Replace the legacy UNIQUE(post) atomically, retaining offers and receipts."""
    db.execute("BEGIN IMMEDIATE")
    legacy = any(row["origin"] == "u" for row in db.execute("PRAGMA index_list(offers)"))
    if legacy:
        db.execute("ALTER TABLE offers RENAME TO offers_legacy")
    db.execute("""CREATE TABLE IF NOT EXISTS offers(
        id TEXT PRIMARY KEY,post TEXT REFERENCES posts(id), items TEXT NOT NULL,
        state TEXT NOT NULL, control INTEGER, vote INTEGER, updated INTEGER,
        payload TEXT NOT NULL, log TEXT DEFAULT '{}', error TEXT)""")
    if legacy:
        db.execute("""INSERT INTO offers
            SELECT id,post,items,state,control,vote,updated,payload,log,error FROM offers_legacy""")
        db.execute("DROP TABLE offers_legacy")
    db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS offers_by_series
        ON offers(post,coalesce(json_extract(payload,'$.series'),''))""")


class Store:
    def __init__(self, root, route=None):
        self.route = route
        self.root = Path(root)
        self.root.mkdir(exist_ok=True, parents=True)
        self.media = self.root / "media"
        self.media.mkdir(exist_ok=True)
        self.db = sqlite3.connect(self.root / "app.sqlite3")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
        PRAGMA foreign_keys=ON;
        PRAGMA busy_timeout=5000;
        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS posts(
            id TEXT PRIMARY KEY, source TEXT NOT NULL, stamp INTEGER NOT NULL,
            history INTEGER NOT NULL, caption TEXT, entities TEXT, items TEXT NOT NULL,
            revision INTEGER DEFAULT 0, review TEXT, round INTEGER, created INTEGER NOT NULL,
            invalid INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS predictions(
            post TEXT REFERENCES posts(id), version TEXT, scores TEXT, series TEXT,
            created INTEGER, blind INTEGER, PRIMARY KEY(post,version));
        CREATE TABLE IF NOT EXISTS prediction_masks(
            post TEXT, version TEXT, slots TEXT NOT NULL, PRIMARY KEY(post,version));
        CREATE TABLE IF NOT EXISTS events(
            id INTEGER PRIMARY KEY, post TEXT, kind TEXT, data TEXT, stamp INTEGER);
        CREATE INDEX IF NOT EXISTS posts_order ON posts(history,stamp);
        PRAGMA user_version=1;
        """)
        with self.db:
            from .dedup import Index
            self.photos = Index(self.db)
            prepare_offers(self.db)
            self.db.execute(
                "UPDATE offers SET state='uncertain',error='Interrupted' WHERE state IN ('sending','publishing')"
            )

            # Old releases implicitly included the destination. Require explicit opt-in.
            if self.get("training") is None:
                self.put("training", {})
                had_history = self.db.execute(
                    "UPDATE posts SET invalid=1 WHERE history=1 AND invalid=0"
                ).rowcount
                if had_history or self.get("history_done") or self.get("history_end"):
                    self.reset_learning()
                self.put("history_done", False)

            from .reaction_feedback import recover
            recover(self)

        from .flow import Flow

        self.flow = Flow(self)

    def get(self, k, default=None):
        row = self.db.execute("SELECT value FROM settings WHERE key=?", (k,)).fetchone()
        # Keep hybrid distinct on disk. A rollback must not interpret it as full auto.
        if k == "mode" and row and row[0] == '"hybrid"':
            return "auto"
        return json.loads(row[0]) if row else default

    def put(self, k, v):
        self.db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (k, dump(v)))

    @property
    def inbox_source(self):
        return self.get("inbox", {}).get("source")

    def event(self, p, kind, data):
        self.db.execute(
            "INSERT INTO events(post,kind,data,stamp) VALUES(?,?,?,?)",
            (p, kind, dump(data), int(time.time())),
        )

    def publish_labels(self):
        rows = self.db.execute(
            """SELECT id,review,round FROM posts WHERE invalid=0
               AND round=? AND json_extract(review,'$.pending')=1 ORDER BY rowid""",
            (self.get("round", 1),),
        ).fetchall()
        if any(not self.ready(r["id"]) for r in rows):
            return False
        for post, raw, number in rows:
            data = json.loads(raw)
            del data["pending"]
            data.pop("inbox_cutoff", None)
            self.db.execute("UPDATE posts SET review=? WHERE id=?", (dump(data), post))
            self.event(post, "review", {**data, "round": number})
        return True

    def reset_learning(self):
        self.put("previous_policy", None)
        self.put("automation", {})
        self.put("last_audit", None)
        number = self.get("round", 1)
        self.put("active_learning", False)
        self.put(f"active:{number}", {})
        self.put(f"active_pool:{number}", {})
        self.put("selection", {})
        self.put("shadow_last", None)
        self.put("supports", [])
        self.put("parallel", False)
        self.put("lineup", [])
        self.put("duplicates", [])
        # A PC report may still contain fits for the previous training set.
        pc = self.get("pc_status") or {}
        previous = {m["version"] for m in pc.get("versions", []) if m.get("version")}
        self.put("retired_milestones", sorted(previous.union(self.get("panel", []))))
        self.put("epoch", self.get("epoch", 0) + 1)
        self.put("model", None)
        self.put("measurement", {})
        self.put("panel", [])
        self.put("mode", "closed")
        self.db.execute("DELETE FROM predictions")
        self.db.execute("DELETE FROM prediction_masks")
        self.db.execute(
            "UPDATE offers SET state='revoked' WHERE state IN ('queued','pending','approved')"
        )

    def invalidate(self, p):
        with self.db:
            self.db.execute("UPDATE posts SET invalid=1 WHERE id=?", (p,))
            self.reset_learning()

    def training(self, ids, expected, allowed, dates=None, default_since=None):
        if not isinstance(ids, list) or not all(isinstance(i, str) and i in allowed for i in ids):
            raise Conflict("Источник обучения недоступен")
        if self.inbox_source in ids:
            raise Conflict("Inbox нельзя выбрать для сбора истории")
        with self.db:
            old = self.get("training", {})
            if expected != self.get("training_rev", 0):
                raise Conflict("Список обучения изменился. Обновите страницу.")
            previous = self.get("training_dates", {})
            default_day = (
                datetime.fromtimestamp(default_since, MOSCOW).date().isoformat()
                if default_since
                else None
            )
            if dates is None:
                dates = {
                    i: previous.get(i, default_day) for i in ids if i in previous or default_day
                }
            elif not isinstance(dates, dict) or set(dates) != set(ids):
                raise Conflict("Задайте дату начала для каждого канала")
            starts = {i: history_start(day) for i, day in dates.items()}
            changed = {
                i
                for i in ids
                if i in old
                and starts.get(i)
                != (history_start(previous[i]) if i in previous else default_since)
            }
            new = {
                i: expected + 1 if i in changed else old.get(i, expected + 1)
                for i in sorted(set(ids))
            }
            self.put("training_dates", dates)
            if old == new:
                return
            if self.get("parallel") and self.reviewed():
                raise Conflict("Сначала завершите текущую сверку")
            for source in (old.keys() - new.keys()) | changed:
                self.db.execute(
                    "UPDATE posts SET invalid=1 WHERE history=1 AND source=?", (source,)
                )
            if old or self.get("reaction_inventory"):
                self.db.execute("""DELETE FROM settings WHERE key IN ('reaction_inventory','reaction_partial',
                       'reaction_history','reaction_colors','reaction_report') OR key LIKE 'choice:%' AND json_extract(value,'$.origin')='model'""")
            self.put("training", new)
            self.put("training_rev", expected + 1)
            self.put(
                "history_done", bool(new) and all(self.get(f"done:{v}:{k}") for k, v in new.items())
            )
            self.reset_learning()
            self.event(None, "training", list(new))

    def complete_history(self, source, version):
        selected = self.get("training", {})
        if selected.get(source) != version:
            return
        with self.db:
            self.put(f"done:{version}:{source}", True)
            self.put("history_done", all(self.get(f"done:{v}:{k}") for k, v in selected.items()))

    def source_since(self, source):
        return (
            self.get("source_starts", {})
            .get(source, {})
            .get("since", self.get("sources", {}).get(source))
        )

    def sources(self, ids, expected, allowed, start="connected", day=None, borders=None,
                *, live_unread=None):
        if not isinstance(ids, list) or not all(isinstance(i, str) and i in allowed for i in ids):
            raise Conflict("Источник недоступен")
        if expected != self.get("rev", 0):
            raise Conflict("Список изменился. Обновите страницу.")
        if start not in ("connected", "unread", "date"):
            raise Conflict("Выберите начало сбора")
        old = self.get("sources", {})
        inbox = self.inbox_source
        if inbox in old and inbox not in ids:
            ids = [*ids, inbox]
        added = set(ids) - old.keys()
        change_filter = live_unread is not None and live_unread != self.get("live_unread", False)
        if set(ids) == old.keys() and not change_filter:
            return
        if start == "unread" and added and (not borders or set(borders) != added):
            raise Conflict("Не удалось определить границу непрочитанных постов")
        if old.keys() - set(ids) and self.get("parallel") and self.reviewed():
            raise Conflict("Сначала завершите текущую сверку")
        now = int(time.time())
        since = history_start(day) if start == "date" and added else now
        starts = self.get("source_starts", {})
        new = {i: old[i] for i in sorted(set(ids)) if i in old}
        with self.db:
            for source in sorted(added):
                # The generation identifies parts even when reconnecting to the same date.
                training = self.get("training", {}).get(source)
                end = self.get(f"history_end:{training}:{source}", 0)
                version = max(now, end + 1, self.get("last_source:" + source, 0) + 1)
                new[source] = version
                first = since
                cursor = None
                if start == "unread":
                    cursor, first = borders[source]
                starts[source] = {
                    "mode": start,
                    "since": max(first, end + 1),
                    "after_history": bool(end and first <= end),
                    "floor": end + 1,
                    "day": day if start == "date" else None,
                    "generation": expected + 1,
                }
                self.put("cursor:" + source, cursor)
            self.put("sources", new)
            if change_filter:
                self.put("live_unread", live_unread)
            if set(ids) != old.keys():
                self.put("read_report", {})
            self.put("rev", expected + 1)
            for i in old.keys() - new.keys():
                self.db.execute("UPDATE posts SET invalid=1 WHERE source=? AND history=0", (i,))
                self.db.execute(
                    "UPDATE offers SET state='revoked' WHERE state IN ('queued','pending','approved') AND post IN (SELECT id FROM posts WHERE invalid=1)"
                )
                self.put("cursor:" + i, None)
                self.put("last_source:" + i, old[i])
                starts.pop(i, None)
            self.put("source_starts", starts)
            if old.keys() - new.keys():
                self.reset_learning()
            self.event(None, "sources", [src for src in new if src != inbox])

    def add(self, p, source, stamp, history, items, caption="", entities=None):
        if not items or len(items) > 10 or len({i["key"] for i in items}) != len(items):
            raise Conflict("Некорректный состав")
        review = None
        if source == self.inbox_source:
            if history or any(i["kind"] not in ("photo", "video", "animation") for i in items):
                raise Conflict("Некорректный пост Inbox")
            caption, entities = "", []
            # The replica reads the embedded label immediately. Keep SQL round NULL
            # so the post is outside the ordinary review, archive and metrics.
            count = len(items)
            review = dump({
                "votes": [1] * count,
                "groups": ["A" if count > 1 else "-"] * count,
                "round": -1,
                "inbox": True,
            })
        with self.db:
            old = self.db.execute(
                "SELECT items,caption,entities FROM posts WHERE id=?", (p,)
            ).fetchone()
            if old:
                if tuple(old) != (dump(items), caption, dump(entities or [])):
                    self.invalidate(p)
                    self.db.execute(
                        "UPDATE offers SET state='revoked' WHERE post=? AND state IN ('queued','pending','approved')",
                        (p,),
                    )
                return False
            self.db.execute(
                """INSERT INTO posts(id,source,stamp,history,caption,entities,items,created,review)
                VALUES(?,?,?,?,?,?,?,?,?)""",
                (
                    p,
                    source,
                    stamp,
                    int(history),
                    caption,
                    dump(entities or []),
                    dump(items),
                    int(time.time()),
                    review,
                ),
            )
            return True

    def post(self, p):
        row = self.db.execute("SELECT * FROM posts WHERE id=? AND invalid=0", (p,)).fetchone()
        if row is None:
            raise Conflict("Пост недоступен или изменился")
        return {**row, **{k: json.loads(row[k]) for k in ["items", "entities", "review"] if row[k]}}

    def ready(self, p):
        if self.get("mode") == "auto" and self.get("automation", {}).get("hybrid"):
            from .parallel import available

            post = self.post(p)
            if any(item["kind"] != "photo" for item in post["items"]):
                return (modes.eligible(self, post) and self.get("audit:" + p, False)
                        and available(self, post["items"]))
        panel = self.get("panel", [])
        versions = {
            r[0]
            for r in self.db.execute(
                "SELECT version FROM predictions WHERE post=? AND blind=1", (p,)
            )
        }
        return bool(versions and set(panel) <= versions)

    def reviewed(self):
        return self.db.execute(
            "SELECT count(*) FROM posts WHERE round=? AND invalid=0 AND review IS NOT NULL",
            (self.get("round", 1),),
        ).fetchone()[0]

    def finish_round(self, *, early=False):
        """Archive the panel in the caller's transaction, after recording the last vote."""
        count = self.reviewed()
        if not count or (not early and count < modes.round_limit(self)):
            return False
        number = self.get("round", 1)
        if not self.publish_labels():
            return False
        self.put("lineup", [])
        self.put(f"panel:{number}", self.get("panel", []))
        if self.get("mode") == "auto":
            self.put(f"audit_round:{number}", {**modes.policy(self), "epoch": self.get("epoch", 0)})
            self.put("last_audit", number)
        elif self.get("selection", {}).get("shadow") or self.get(f"active:{number}"):
            from .selection import capture

            capture(self, number)
        self.put("panel", [])
        self.put("round", number + 1)
        return True

    def review(self, p, revision, votes, groups, *, pending=False, hidden=()):
        with self.db:
            if self.reviewed() >= modes.round_limit(self):
                raise Conflict("Раунд заполнен. Обновите сверку.")
            r = self.post(p)
            if (
                r["history"]
                or r["revision"] != revision
                or r["review"]
                or self.db.execute("SELECT 1 FROM offers WHERE post=?", (p,)).fetchone()
            ):
                raise Conflict("Сверка устарела")
            n = len(r["items"])
            if not (
                isinstance(votes, list)
                and isinstance(groups, list)
                and len(votes) == len(groups) == n
                and all(type(x) is int and x in [-1, 0, 1] for x in votes)
                and all(x in ["?", "-", *list("ABCDEFGHIJ")] for x in groups)
            ):
                raise Conflict("Проверьте все вложения")
            data = {"votes": votes, "groups": ["-"] if n == 1 else groups}
            if hidden:
                data["hidden"] = hidden
            if pending:
                data["pending"] = True
                # A later Inbox copy cannot have influenced the already pinned panel.
                data["inbox_cutoff"] = self.db.execute("SELECT max(rowid) FROM posts").fetchone()[0]
            self.db.execute(
                "UPDATE posts SET review=?,revision=revision+1,round=? WHERE id=?",
                (dump(data), self.get("round", 1), p),
            )
            self.put("last_reviewed_source", r["source"])
            if not pending:
                self.event(p, "review", {**data, "round": self.get("round", 1)})
            self.finish_round()

    def is_rated(self, post):
        return bool(
            self.db.execute(
                """SELECT 1 FROM posts WHERE id=? AND review IS NOT NULL
            UNION ALL SELECT 1 FROM events WHERE post=? AND kind='telegram' LIMIT 1""",
                (post, post),
            ).fetchone()
        )

    def predict(self, p, version, scores, groups):
        with self.db:
            return self.record_prediction(p, version, scores, groups)

    def record_prediction(self, p, version, scores, groups, masked=None):
        """Part of the caller's transaction. A vote may have arrived during inference."""
        r = self.post(p)
        if (
            len(scores) != len(r["items"])
            or len(scores) != len(groups)
            or not all(isinstance(x, (int, float)) and 0 <= x <= 1 for x in scores)
        ):
            raise Conflict("Некорректные оценки")
        if any(g not in ["?", "-", *list("ABCDEFGHIJ")] for g in groups):
            raise Conflict("Серии")
        # A forecast can arrive after the owner's vote only for an explicitly
        # sealed vote on the current panel. Its event is still private to the VPS.
        sealed = (
            (r["review"] or {}).get("pending")
            and r["round"] == self.get("round", 1)
            and version in self.get("panel", [])
            and not self.db.execute(
                "SELECT 1 FROM events WHERE post=? AND kind='telegram'", (p,)
            ).fetchone()
        )
        if self.is_rated(p) and not sealed:
            return False
        cutoff = r["review"].get("inbox_cutoff") if sealed else None
        seen = {row[0] for row in self.db.execute(
            """
            SELECT json_extract(i.value,'$.key') FROM posts p, json_each(p.items) i
            WHERE p.invalid=0 AND p.id<>?
            AND (history OR review IS NOT NULL OR EXISTS (SELECT 1 FROM offers WHERE post=p.id))
            AND NOT EXISTS(SELECT 1 FROM json_each(p.review,'$.hidden') h WHERE h.value=i.key)
            AND (? IS NULL OR p.rowid<=? OR json_extract(p.review,'$.inbox') IS NOT 1)
            AND json_extract(i.value,'$.key') IN
            (SELECT json_extract(value,'$.key') FROM json_each(?))
        """,
            (p, cutoff, cutoff, dump(r["items"])),
        )}
        # A mixed album has blind scores for the novel positions only. Repeated
        # positions are hidden from voting and have no label in the evaluation.
        hidden = (r["review"] or {}).get("hidden", ())
        fresh = [item["key"] not in seen for i, item in enumerate(r["items"]) if i not in hidden]
        blind = all(fresh) if sealed else any(fresh)
        offered = self.db.execute("SELECT 1 FROM offers WHERE post=?", (p,)).fetchone()
        inserted = self.db.execute(
            "INSERT OR IGNORE INTO predictions VALUES(?,?,?,?,?,?)",
            (
                p,
                version,
                dump(scores),
                dump(groups),
                int(time.time()),
                int((sealed or not r["review"]) and blind and not offered),
            ),
        )
        if inserted.rowcount and masked and not sealed:
            self.db.execute("INSERT OR REPLACE INTO prediction_masks VALUES(?,?,?)",
                            (p, version, dump(masked)))
        return True

    def targeted_rounds(self):
        """Separate operational review data from independent model admission."""
        ranked = self.get(f"ranked:{self.get('epoch', 0)}", {})
        result = {}
        for post, number, audit in self.db.execute(
            """SELECT p.id,p.round,t.value FROM posts p
            LEFT JOIN settings t ON t.key='audit:'||p.id
            WHERE p.invalid=0 AND p.history=0 AND p.review IS NOT NULL AND p.round<?""",
            (self.get("round", 1),),
        ):
            if audit == "true":
                result[number] = "audit"
            elif ranked.get(post, number) < number:
                result.setdefault(number, "dependent")
        for key, raw in self.db.execute(
            "SELECT key,value FROM settings WHERE key GLOB 'active:*' OR key GLOB 'audit_round:*'"
        ):
            prefix, _, number = key.partition(":")
            if number.isdigit() and json.loads(raw):
                result[int(number)] = "audit" if prefix == "audit_round" else "active"
        return result

    def metrics(self, *, latest=False):
        results = {}
        used = set()
        excluded = {} if latest else self.targeted_rounds()
        current = self.get("round", 1)
        for r in self.db.execute(
            """SELECT version,scores,items,review,round FROM predictions JOIN posts ON post=id
            WHERE blind=1 AND invalid=0 AND round>=? AND round<?
            AND review IS NOT NULL ORDER BY round,post""",
            (current - 1 if latest else 1, current),
        ):
            if r["round"] in excluded:
                continue
            panel = self.get("panel:" + str(r["round"]), [])
            if panel and r["version"] not in panel:
                continue
            for s, it, v in zip(
                json.loads(r["scores"]), json.loads(r["items"]), json.loads(r["review"])["votes"]
            ):
                pair = (r["version"], it["key"])
                if v and pair not in used:
                    used.add(pair)
                    results.setdefault(r["version"], []).append((s, v, it["kind"]))
        return results

    def preview(self, version, threshold, recheck=False, auto=False):
        if not auto and self.get("mode") == "auto" and self.get("automation", {}).get("hybrid"):
            raise Conflict("В гибридном режиме для видео нужна ручная оценка")
        if self.get("selection", {}).get("shadow"):
            raise Conflict("В теневом режиме доступна только выдача из архива")
        if not isinstance(threshold, int) or not 0 <= threshold <= 100:
            raise Conflict("Порог 0–100")
        rows, channels = [], {}
        seen = self.reserved_keys()
        policy = {**modes.policy(self), "threshold": threshold}
        if auto and self.get("automation"):
            from .publishing import archive

            for choice in archive(self):
                if self.get(f"audit_round:{choice['round']}"):
                    rows.append(choice)
                    for item in choice["items"]:
                        self.photos.reserve(seen, item["key"])
                    channels[choice["post"]] = self.post(choice["post"])["source"]
        for row in self.db.execute(
            """SELECT p.id,scores,series FROM posts p JOIN predictions m ON m.post=p.id
          WHERE p.history=0 AND p.invalid=0 AND m.version=?
          AND json_extract(p.review,'$.inbox') IS NOT 1 AND
          (? OR NOT EXISTS (SELECT 1 FROM offers o WHERE o.post=p.id))
          ORDER BY p.stamp,p.id""",
            (version,auto),
        ):
            r = self.post(row[0])
            if r["source"] not in self.get("sources", {}):
                continue
            if not auto and (not r["review"] or r["round"] >= self.get("round", 1)):
                continue
            if auto and (r["review"] or not modes.eligible(self, r)):
                continue
            channels[r["id"]] = r["source"]
            votes = r["review"]["votes"] if r["review"] else [0] * len(r["items"])
            scores = json.loads(row["scores"])
            mask = modes.gate(r["items"], scores, policy) if auto else [
                score * 100 >= threshold for score in scores
            ]
            if mask is None:
                continue
            items = [
                i
                for pos, (i, keep, v) in enumerate(zip(r["items"], mask, votes, strict=True))
                if (v == 1 or (v == 0 and keep)) and i["key"] not in seen
                and pos not in (r["review"] or {}).get("hidden", ())
            ]
            items = self.photos.unique(items, seen)
            if items:
                rows.extend(series_rows(r, items, json.loads(row["series"])))
        if auto:
            rows = list(modes.remaining(self, rows))
        if auto and policy["diverse"]:
            last = self.db.execute(
                "SELECT p.source FROM offers o JOIN posts p ON p.id=o.post ORDER BY o.rowid DESC LIMIT 1"
            ).fetchone()
            return list(modes.rotate(rows, channels, last[0] if last else None))
        return rows

    def batch(self, version, threshold, recheck=False, auto=False):
        rows = self.preview(version, threshold, recheck, auto)
        tag = hashlib.sha256(
            dump(
                [
                    version,
                    threshold,
                    recheck,
                    rows,
                    self.get("rev", 0),
                    self.get("footer_only", False),
                ]
            ).encode()
        ).hexdigest()
        return {"rows": rows, "tag": tag}

    def release(self, version, threshold, tag, recheck=False, auto=False):
        with self.db:
            batch = self.batch(version, threshold, recheck, auto)
            if tag != batch["tag"]:
                raise Conflict("Состав изменился. Обновите отбор.")
            if self.get("mode", "closed") not in ("review", "auto"):
                raise Conflict("Выдача закрыта")
            if version != self.get("model") or not version:
                raise Conflict("Выберите рабочую модель")
            for row in batch["rows"]:
                p = row["post"]
                self.db.execute(
                    "INSERT INTO offers(id,post,items,state,payload,updated) VALUES(?,?,?,'queued',?,?)",
                    (
                        secrets.token_hex(10),
                        p,
                        dump(row["items"]),
                        dump(
                            {
                                "route": self.route,
                                "epoch": self.get("epoch", 0),
                                "version": version,
                                "series": row.get("series"),
                                "scope": row.get("scope"),
                                "threshold": threshold,
                                "footer_only": self.get("footer_only", False),
                            }
                        ),
                        int(time.time()),
                    ),
                )
                self.event(p, "offer", row)
            return len(batch["rows"])

    def reserved_keys(self, exclude=""):
        from . import dedup

        seen = dedup.published(self)
        for key in list(seen):
            seen.update(self.photos.links.get(key, ()))
        for row in self.db.execute(
            """SELECT items, NULL, 'history' FROM posts WHERE history=1 AND invalid=0
            UNION ALL SELECT items, json_extract(payload,'$.removed'),state FROM offers WHERE id!=?""",
            (exclude,),
        ):
            for item in json.loads(row[0]):
                key = item["key"]
                seen.add(key)
                if row[2] != "duplicate":
                    seen.update(self.photos.links.get(key, ()))
            if row[1]:
                seen.update(json.loads(row[1]))
        return seen

    def pending_offer(self, oid, control):
        return self.controlled_offer(oid, control, "pending")

    def controlled_offer(self, oid, control, state):
        row = self.db.execute(
            "SELECT * FROM offers WHERE id=? AND control=? AND state=?", (oid, control, state)
        ).fetchone()
        if not row or self.get("mode", "closed") == "closed" or (
            state == "approved" and row["vote"] != 1
        ):
            raise Conflict("Предложение недоступно")
        payload = json.loads(row["payload"])
        post = self.post(row["post"])
        if (
            payload.get("route") != self.route
            or payload.get("epoch") != self.get("epoch", 0)
            or post["history"]
            or post["source"] not in self.get("sources", {})
        ):
            raise Conflict("Предложение недоступно")
        if payload.get("scope"):
            post["items"] = [i for i in post["items"] if i["key"] in payload["scope"]]
        return post, [x["key"] for x in json.loads(row["items"])], payload

    def compose(self, oid, control, action, rev):
        """One version per displayed selection. Ignore stale decisions, redraw current state."""
        with self.db:
            post, original, payload = self.pending_offer(oid, control)
            items = post["items"]
            keys = [x["key"] for x in items]
            current = payload.get("edit_rev", 0)
            draft = payload.get("draft")
            from . import card_actions, publishing, reactions
            if card_actions.react(self, payload, action, rev):
                self.db.execute("UPDATE offers SET payload=? WHERE id=?", (dump(payload), oid))
                return post, original, payload, ""
            if rev != str(current):
                notice = "Карточка обновлена. Проверьте выбор."
                if action.startswith("rx") or action == "clear":
                    notice = "Показаны актуальные реакции"
                return post, original, payload, notice
            if action in ("now","yes","publish"):
                reactions.allowed(self,payload.get("choice",{}).get("icons",[]))
            if action == "now" and draft is None:
                if publishing.usage(self,int(time.time()))[0]>=publishing.limits(self)["daily"]:
                    raise Conflict("Дневной лимит исчерпан")
                payload["immediate"]=True
                action="yes"
            if action in ("yes", "no") and draft is None:
                vote = 1 if action == "yes" else -1
                feedback = {"vote": vote, "keys": original}
                if payload.get("series"):
                    feedback = {"votes": dict.fromkeys(original, vote)}
                chosen = original
            elif len(items) < 2:
                raise Conflict("Это одиночный пост")
            elif action == "publish" and draft:
                chosen = draft
                removed = [key for key in original if key not in chosen]
                added = set(chosen).difference(original)
                if added and added.intersection(self.reserved_keys(oid)):
                    raise Conflict("Вложение уже отобрано. Снимите отметку с повтора.")
                from .dedup import conflicts
                forced = conflicts(self).get(oid, ())
                feedback = {"votes": {key: 1 if key in chosen else -1
                                      for key in chosen + removed if key not in forced}}
                vote = 1
                payload["removed"] = removed
                payload.pop("draft")
                # Never add unseen source text when expanding a footer-only proposal.
                if not payload.get("scope") and chosen != original and len(original) == len(items):
                    payload.pop("caption", None)
                    payload.pop("entities", None)
            else:
                if action == "edit" and draft is None:
                    from .dedup import conflicts
                    repeated = conflicts(self).get(oid, ())
                    payload["draft"] = [k for k in original if k not in repeated]
                elif action == "cancel" and draft is not None:
                    payload.pop("draft")
                elif draft is not None and action in {f"pick{i['pos']}" for i in items}:
                    item = next(i for i in items if action == f"pick{i['pos']}")
                    key = item["key"]
                    if key not in draft and key not in original:
                        if item["bytes"] > upload_limit(item):
                            raise Conflict("Файл превышает лимит отправки бота")
                        if (key in self.reserved_keys(oid) or
                                not set(draft).isdisjoint(self.photos.links.get(key, ()))):
                            raise Conflict("Вложение уже есть в истории или другом предложении")
                    selected = set(draft) ^ {key}
                    payload["draft"] = [key for key in keys if key in selected]
                else:
                    raise Conflict("Проверьте выбранные вложения")
                if action == "cancel" and "before_edit" in payload:
                    payload["choice"]=payload.pop("before_edit")
                if action=="edit":
                    payload["before_edit"]=payload.get("choice",{})
                if action.startswith("pick") and payload["draft"] == original and "before_edit" in payload:
                    payload["choice"] = payload["before_edit"]
                elif action.startswith("pick") or (action == "edit" and payload["draft"] != original):
                    selection = [x for x in items if x["key"] in payload["draft"]]
                    payload["choice"] = publishing.choices(self, selection)
                payload["edit_rev"] = current + 1
                payload["needs_caption"] = True
                card_actions.reset_choices(payload)
                self.db.execute("UPDATE offers SET payload=? WHERE id=?", (dump(payload), oid))
                return post, original, payload, ""
            if vote == -1 or payload.get("immediate") or not publishing.config(self)["scheduled"]:
                payload["clear_buttons"] = True
            if vote == 1:
                from .dedup import conflicts
                if oid in conflicts(self, override=(oid, chosen)):
                    raise Conflict("Есть повтор. Уберите его из состава перед публикацией.")
            final_items = [i for i in items if i["key"] in chosen]
            self.db.execute(
                "UPDATE offers SET vote=?,state=?,updated=?,items=?,payload=?,error=NULL WHERE id=?",
                (vote, "approved" if vote == 1 else "rejected", int(time.time()),
                 dump(final_items), dump(payload), oid),
            )
            if vote == 1:
                publishing.label(self, post["id"], final_items, payload.get("choice", {}))
            if payload.get("origin") == "inbox" or (
                payload.get("origin") == "archive" and action != "publish"
            ):
                self.event(post["id"],"publication",{"vote":vote,"offer":oid})
            else:
                self.event(post["id"], "telegram", feedback)
            return None

    def vote(self, oid, control, positive):
        try:
            return self.compose(oid, control, "yes" if positive else "no", "0") is None
        except Conflict:
            return False

    def claim(self):
        from .publishing import claim
        return claim(self)
