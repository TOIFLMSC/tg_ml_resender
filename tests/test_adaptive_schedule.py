"""Source-time FIFO and daily pacing for the owner-approved queue."""

from app import publishing as pub
from app.store import Store, dump

from .test_flow import items
from .test_publishing import stamp

DAY = 86400


def store(path):
    s = Store(path, [23, -1001, -1002])
    s.sources(["a"], 0, {"a"})
    with s.db:
        s.put("round", 2)
        s.put("mode", "review")
    return s


def add(s, key, when, media=None):
    photo = dict(items(1)[0], key=media or key)
    s.add(key, "a", when, False, [photo])
    with s.db:
        s.db.execute("UPDATE posts SET review=?,round=1 WHERE id=?",
                     (dump({"votes": [1], "groups": ["-"]}), key))


def enable(s, **kw):
    c = dict(pub.DEFAULT, stock=15, daily=15, adaptive=True, scheduled=True, refill=True)
    with s.db:
        pub.schedule(s, {**c, **kw})


def test_oldest_wins_before_dedup_and_after_refill(tmp_path):
    s = store(tmp_path)
    add(s, "fresh", 90, "shared")
    add(s, "older", 10, "shared")
    add(s, "other", 30)
    assert [r["post"] for r in pub.archive(s)] == ["older", "other"]
    enable(s)
    pub.refill(s)
    add(s, "late_import", 5)
    pub.refill(s)
    assert s.claim()["post"] == "late_import"


def test_approval_order_does_not_override_source_order(tmp_path, monkeypatch):
    now = stamp(8)
    monkeypatch.setattr(pub.time, "time", lambda: now)
    s = store(tmp_path)
    add(s, "recent", 12)
    add(s, "old", 11)
    enable(s)
    pub.refill(s)
    with s.db:
        s.db.execute("UPDATE offers SET state='approved',vote=1,updated=? WHERE post='recent'", (now-2,))
        s.db.execute("UPDATE offers SET state='approved',vote=1 WHERE post='old'")
    by_id = {r["id"]: r["post"] for r in pub.queue(s)}
    assert [by_id[k] for k in pub.due(s)] == ["old", "recent"]
    with s.db:
        s.db.execute("UPDATE offers SET payload=json_set(payload,'$.immediate',1) WHERE post='recent'")
    assert s.claim()["post"] == "recent"


def test_adaptive_day_rollover_and_persistence(tmp_path, monkeypatch):
    now = stamp(17)
    monkeypatch.setattr(pub.time, "time", lambda: now)
    s = store(tmp_path)
    for i in range(160):
        add(s, str(i), now - i)
    enable(s)
    pub.refill(s)
    assert len(pub.queue(s)) == 15 and pub.limits(s)["daily"] == 15
    now = stamp(0) + DAY
    pub.refill(s)
    assert len(pub.queue(s)) == 18 and pub.limits(s)["daily"] == 18
    assert pub.status(s)["pace"]["backlog"] == 160
    assert pub.status(s)["pace"]["days"] == 0
    s.db.close()
    s = Store(tmp_path, [23, -1001, -1002])
    pub.refill(s)
    assert pub.limits(s)["daily"] == 18
    now += DAY
    pub.refill(s)
    assert pub.status(s)["pace"]["inflow"] == 0
    assert len(pub.queue(s)) == 20 and pub.limits(s)["daily"] == 20
    with s.db:
        s.db.execute("UPDATE posts SET invalid=1 WHERE id NOT IN (SELECT post FROM offers)")
        s.db.execute("UPDATE offers SET state='pending'")
    now += DAY * 15
    pub.refill(s)
    assert pub.limits(s)["daily"] == 17 and pub.limits(s)["stock"] == 17
    assert len(pub.queue(s)) == 20
    now += DAY
    pub.refill(s)
    assert pub.limits(s)["daily"] == 14 and pub.limits(s)["stock"] == 15
    assert len(pub.queue(s)) == 20


def test_flow_uses_source_days_and_includes_already_sent_once(tmp_path, monkeypatch):
    now = stamp(12)
    monkeypatch.setattr(pub.time, "time", lambda: now)
    s = store(tmp_path)
    enable(s, refill=False)
    pub.refill(s)
    now = stamp(0) + 15 * DAY
    for i in range(14):
        for j in range(8 if i % 2 else 12):
            add(s, f"{i}/{j}", now - DAY * (i+1))
    add(s, "today", now)
    add(s, "old", now - 40 * DAY)
    b = pub.batch(s, 10)
    pub.release(s, 10, b["tag"])
    with s.db:
        s.db.execute("UPDATE offers SET state='sent' WHERE post!='old'")
        s.db.execute("UPDATE offers SET state='unsupported' WHERE post='old'")
    pub.refill(s)
    pace = pub.status(s)["pace"]
    assert pace["inflow"] == 10 and pace["days"] == 14
    assert pace["backlog"] == 132
    assert pace["daily"] == 18


def test_fixed_and_legacy_config(tmp_path):
    s = store(tmp_path)
    legacy = dict(pub.DEFAULT, daily=26, stock=2)
    legacy.pop("adaptive")
    with s.db:
        pub.schedule(s, legacy)
    assert pub.limits(s)["daily"] == 26 and pub.limits(s)["stock"] == 2
    enable(s, daily=26)
    assert pub.limits(s)["daily"] == 15
    pub.refill(s)
    with s.db:
        pub.schedule(s, dict(pub.config(s), adaptive=False, stock=3, daily=8))
    assert pub.limits(s)["daily"] == 8 and pub.limits(s)["stock"] == 3
    assert pub.status(s)["pace"] is None


def test_initial_tempo_even_on_legacy_database(tmp_path):
    s = store(tmp_path)
    with s.db:
        pub.schedule(s, dict(pub.DEFAULT, scheduled=True, adaptive=True, refill=True))
    assert pub.limits(s)["daily"] == pub.limits(s)["stock"] == 15
    pub.refill(s)
    assert pub.limits(s)["daily"] == pub.limits(s)["stock"] == 15


def test_midnight_claim_uses_new_pace_before_refill(tmp_path, monkeypatch):
    now = stamp(22, 35)
    monkeypatch.setattr(pub.time, "time", lambda: now)
    s = store(tmp_path)
    enable(s)
    add(s, "a", 10)
    add(s, "b", 11)
    pub.refill(s)
    with s.db:
        s.put("pace", dict(s.get("pace"), daily=18))
        s.put("pace_start", stamp(0) - DAY * 15)
        s.db.execute("UPDATE offers SET state='approved', vote=1")
        s.db.execute("UPDATE offers SET state='sent',payload=json_set(payload,'$.immediate',1) "
                     "WHERE post='a'")
    now = stamp(0) + DAY
    assert pub.claim(s) is None
    assert pub.limits(s)["daily"] == 15
    assert list(pub.due(s).values()) == [now + 5760]


def test_start_from_first_full_day_with_schedule_enabled(tmp_path, monkeypatch):
    now = stamp(12)
    monkeypatch.setattr(pub.time, "time", lambda: now)
    s = store(tmp_path)
    enable(s, scheduled=False)
    now = stamp(0) + 18 * DAY
    enable(s)
    pub.refresh_pace(s)
    assert s.get("pace_start") == now
    assert s.get("pace")["days"] == 0
    add(s, "old", now - 1)
    add(s, "new", now + 1)
    now += DAY
    pub.refresh_pace(s)
    assert s.get("pace")["days"] == 1
    assert s.get("pace")["inflow"] == 1
    assert s.get("pace")["estimate"] == 14
    assert s.get("pace")["backlog"] == 2


def test_auto_uses_only_eligible_candidates(tmp_path, monkeypatch):
    now = stamp(0)
    monkeypatch.setattr(pub.time, "time", lambda: now)
    s = store(tmp_path)
    enable(s)
    with s.db:
        s.put("auto_since", now - DAY)
        s.put("mode", "auto")
        s.put("model", "m")
    for key, score in (("low", 0.1), ("high", 0.9)):
        s.add(key, "a", now, False, [dict(items(1)[0], key=key)])
        s.predict(key, "m", [score], ["-"])
    pub.refill(s)
    assert s.get("pace")["backlog"] == 1
    assert [r["post"] for r in pub.queue(s)] == ["high"]
