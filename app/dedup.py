"""Direct, conservative photo matches. Never infer A=C solely through B."""
import json
import time
from io import BytesIO

from PIL import Image, ImageChops, ImageOps, ImageStat


def describe(source):
    """Normalize detail and colour separately, independent of container metadata."""
    try:
        with Image.open(source) as im:
            if min(im.size) < 64 or im.width * im.height > 32_000_000 or getattr(im, "is_animated", False):
                return None
            im.draft("RGB", (128, 128))
            frame = ImageOps.exif_transpose(im).convert("RGB")
            grey = frame.convert("L").resize((32, 32), Image.Resampling.LANCZOS)
            small = grey.resize((8, 8)).tobytes()
            mean = sum(small) / 64
            bits = sum((v > mean) << i for i, v in enumerate(small))
            return (frame.width / frame.height, bits,
                    grey.tobytes() + frame.resize((8, 8)).tobytes())
    except (ValueError, OSError, SyntaxError, Image.DecompressionBombError):
        return None


def matches(left, right):
    ratio, bits, detail = left
    other, code, pixels = right
    if abs(ratio - other) > .012 * min(ratio, other) or (bits ^ code).bit_count() > 7:
        return False
    a = Image.frombytes("L", (32, 32), detail[:1024])
    b = Image.frombytes("L", (32, 32), pixels[:1024])
    if min(ImageStat.Stat(x).stddev[0] for x in (a, b)) < 10:
        return False
    diff = ImageStat.Stat(ImageChops.difference(a, b))
    color = [abs(x-y) for x, y in zip(detail[1024:], pixels[1024:], strict=True)]
    return (diff.mean[0] <= 3 and diff.rms[0] <= 4.5 and diff.extrema[0][1] <= 25
            and max(color) <= 20 and sum(color) <= 4 * len(color))


class Index:
    def __init__(self, db):
        self.db = db
        db.execute("""CREATE TABLE IF NOT EXISTS photo_index_v1(
            key TEXT PRIMARY KEY, aspect REAL, bits TEXT, detail BLOB)""")
        db.execute("""CREATE TABLE IF NOT EXISTS photo_pairs_v1(
            a TEXT, b TEXT, PRIMARY KEY(a,b))""")
        self.known = {r[0] for r in db.execute("SELECT key FROM photo_index_v1")}
        self.links = {}
        for a, b in db.execute("SELECT a,b FROM photo_pairs_v1"):
            self.link(a, b)

    def link(self, a, b):
        self.links.setdefault(a, set()).add(b)
        self.links.setdefault(b, set()).add(a)

    def add(self, key, descriptor):
        if descriptor is None or key in self.known:
            return
        aspect, bits, detail = descriptor
        # Pull the detail blob only for candidates passing both cheap filters.
        candidates = [k for k, code in self.db.execute(
            "SELECT key,bits FROM photo_index_v1 WHERE aspect BETWEEN ? AND ?",
            (aspect / 1.012, aspect * 1.012)
        ) if (bits ^ int(code)).bit_count() <= 7]
        pairs = []
        for k in candidates:
            r, code, data = self.db.execute(
                "SELECT aspect,bits,detail FROM photo_index_v1 WHERE key=?", (k,)
            ).fetchone()
            if matches(descriptor, (r, int(code), data)):
                pairs.append((key, k))
        with self.db:
            self.db.execute("INSERT INTO photo_index_v1 VALUES(?,?,?,?)",
                            (key, aspect, str(bits), detail))
            self.db.executemany("INSERT INTO photo_pairs_v1 VALUES(?,?)", pairs)
        self.known.add(key)
        for a, b in pairs:
            self.link(a, b)

    def reserve(self, seen, key):
        if key in seen:
            return False
        seen.add(key)
        seen.update(self.links.get(key, ()))
        return True

    def unique(self, items, seen):
        return [item for item in items if self.reserve(seen, item["key"])]


def conflicts(s, override=None):
    """Prioritize delivery receipts, then owner approvals, then existing cards."""
    # A newly saved selection also needs an exact-key check without a photo index.
    if not s.photos.links and override is None:
        return {}
    used = set()
    for raw, in s.db.execute("SELECT items FROM posts WHERE history=1 AND invalid=0"):
        for item in json.loads(raw):
            used.add(item["key"])
    result = {}
    for oid, state, raw in s.db.execute("""
        SELECT id,state,items FROM offers
        WHERE state IN ('sent','uncertain','publishing','approved','pending','sending','queued')
        ORDER BY CASE state WHEN 'sent' THEN 0 WHEN 'uncertain' THEN 0
          WHEN 'publishing' THEN 1 WHEN 'approved' THEN 2 WHEN 'pending' THEN 3
          WHEN 'sending' THEN 4 ELSE 5 END,rowid"""):
        keys = [i["key"] for i in json.loads(raw)]
        if override and oid == override[0]:
            keys = override[1]
        if state in ("sent", "uncertain"):
            used.update(keys)
            continue
        repeated = []
        for key in keys:
            if key in used or not used.isdisjoint(s.photos.links.get(key, ())):
                repeated.append(key)
            else:
                used.add(key)
        if repeated:
            result[oid] = repeated
    return result


def reconcile(s, sending=None):
    """Never vote, rewrite a confirmed album, or retry an ambiguous delivery."""
    from .publishing import choices
    from .store import dump

    for oid, repeated in conflicts(s).items():
        row = s.db.execute("SELECT * FROM offers WHERE id=?", (oid,)).fetchone()
        if row["state"] in ("sending", "publishing") and oid != sending:
            continue
        if row["state"] == "approved" and "queue_edit" in json.loads(row["payload"]):
            # Save checks the draft for conflicts. Discard restores normal reconciliation.
            continue
        remaining = [i for i in json.loads(row["items"]) if i["key"] not in repeated]
        with s.db:
            if not remaining or (
                row["state"] in ("queued", "sending") and json.loads(row["payload"]).get("origin") == "inbox"
            ):
                s.db.execute("""UPDATE offers SET state='duplicate',updated=?,error='duplicate'
                             WHERE id=?""", (int(time.time()), oid))
            elif row["state"] in ("queued", "sending"):
                # Before the first external write the proposed selection is still ours.
                payload = json.loads(row["payload"])
                payload["choice"] = choices(s, remaining)
                payload.pop("caption", None)
                payload.pop("entities", None)
                s.db.execute("UPDATE offers SET state='queued',items=?,payload=? WHERE id=?",
                             (dump(remaining), dump(payload), oid))
            elif row["state"] == "pending" and row["error"] == "overlap":
                continue
            else:
                # Keep the original and its vote for audit. A new composition needs consent.
                s.db.execute("UPDATE offers SET state='pending',error='overlap' WHERE id=?", (oid,))
        s.flow.decision(row["post"])
        if oid == sending:
            return True
    return False


def missing(s, live=False):
    sql = ("SELECT DISTINCT p.id,p.source,p.items FROM posts p JOIN offers o ON o.post=p.id "
           "WHERE o.state IN ('pending','approved','queued','sent','uncertain')" if live else
           "SELECT id,source,items FROM posts WHERE invalid=0 ORDER BY history DESC,stamp DESC")
    for row in s.db.execute(sql).fetchall():
        items = json.loads(row["items"])
        todo = [i for i in items if i["kind"] == "photo" and i["key"] not in s.photos.known]
        if todo:
            yield {"id": row["id"], "source": row["source"], "items": items}, todo


def index_files(s, items):
    """Read a bounded group off the event loop. Never persist a downloaded file."""
    found = []
    for item in items:
        key = item["key"]
        for path in (s.flow.preview / key, s.media / key):
            if path.is_file() and (sig := describe(path)):
                found.append((key, sig))
                break
    return found


def index_thumbs(items, thumbs):
    return [(i["key"], describe(BytesIO(thumbs[i["pos"]]))) for i in items if i["pos"] in thumbs]
