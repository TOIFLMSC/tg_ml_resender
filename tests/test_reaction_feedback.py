"""Synthetic stores, mocked worker messages and local card decisions only."""

import json

import pytest

from app import palette, publishing, reaction_feedback, reactions
from app.store import Conflict, Store, dump

from .test_series_delivery import setup

CUSTOM = "custom:8011234567890123456"
ICONS = ["❤", "🔥", CUSTOM]
V2 = {"protocol": 2}


def fixture(path):
    s = setup(path)
    palette.install(s, [{"id": icon} for icon in ICONS], 2)
    with s.db:
        s.put("panel:1", ["cpu"])
        s.put("reaction_inventory", {"state": "done"})
        s.put("reaction_history", [
            {"post": "history", "keys": ["old"], "icons": ["❤", "🔥"], "stamp": 1},
            {"post": "history2", "keys": ["old2"], "icons": [CUSTOM], "stamp": 2},
        ])
    return s


def predict(s, icons, top=ICONS):
    work = reactions.exchange(s, V2)
    row = work["work"][0]
    reactions.exchange(s, {
        **V2, "stamp": work["stamp"], "save": True, "report": {"version": "v123"},
        "results": [{**row, "icons": icons, "top3": top}],
    })
    return publishing.batch(s, 1)["rows"][0]


def pending(s):
    batch = publishing.batch(s, 1)
    publishing.release(s, 1, batch["tag"])
    oid = s.claim()["id"]
    with s.db:
        s.db.execute("UPDATE offers SET state='pending',control=7 WHERE id=?", (oid,))
    return oid


def test_confirmation_and_protocol_isolation(tmp_path):
    s = fixture(tmp_path)
    legacy = reactions.exchange(s, {})
    row = predict(s, ["❤", "🔥"])
    assert row["choice"]["top3"] == ICONS
    oid = pending(s)
    assert s.vote(oid, 7, True)
    assert not s.vote(oid, 7, True)
    new = reactions.exchange(s, V2)
    assert [r["origin"] for r in new["labels"]] == ["history", "history", "confirmed"]
    label = new["labels"][-1]
    assert label["keys"] == [i["key"] for i in row["items"]]
    assert label["icons"] == label["prediction"] == ["❤", "🔥"]
    assert label["predicted"] is True
    assert (label["model"], label["version"], label["top3"]) == ("Hybrid", "v123", ICONS)
    assert reactions.exchange(s, {})["dataset"] == legacy["dataset"]
    assert "labels" not in reactions.exchange(s, {**V2, "dataset": new["dataset"]})
    for protocol, stamp in [({}, new["stamp"]), (V2, legacy["stamp"])]:
        with pytest.raises(Conflict):
            reactions.exchange(s, {**protocol, "save": True, "stamp": stamp})
    assert publishing.status(s)["feedback"]["all"]["unchanged"] == 100


def test_edit_clear_and_repeated_archive_edits(tmp_path):
    s = fixture(tmp_path)
    row = predict(s, ["❤", "🔥"])
    for rev, values in enumerate([[CUSTOM], ["🔥"], []], start=1):
        publishing.edit_choice(s, {"ref": row["ref"], "rev": rev, "icons": values})
    before = reactions.exchange(s, V2)
    oid = pending(s)
    assert s.vote(oid, 7, True)
    assert reactions.exchange(s, V2)["dataset"] == before["dataset"]
    assert len(reaction_feedback.decisions(s)) == 1
    label = before["labels"][-1]
    assert label["origin"] == "manual" and label["icons"] == []
    assert label["prediction"] == ["❤", "🔥"]
    assert label["top3"] == ICONS and label["version"] == "v123"
    stats = publishing.status(s)["feedback"]["all"]
    assert stats["n"] == 1 and stats["exact"] == stats["top1"] == stats["second"] == 0
    assert stats["matrix"] == {"❤": {"": 1}, "🔥": {"": 1}}


def test_telegram_edit_and_composition_switch(tmp_path):
    s = fixture(tmp_path)
    row = predict(s, ["❤"])
    oid = pending(s)
    s.compose(oid, 7, "clear", "0")
    s.compose(oid, 7, reactions.token(CUSTOM), "1")
    s.compose(oid, 7, "edit", "2")
    s.compose(oid, 7, "pick5", "3")
    s.compose(oid, 7, "cancel", "4")
    s.compose(oid, 7, "yes", "5")
    label, = reaction_feedback.decisions(s)
    assert label["keys"] == [i["key"] for i in row["items"]]
    assert label["icons"] == [CUSTOM] and label["prediction"] == ["❤"]
    assert label["top3"] == ICONS and label["version"] == "v123"
    stats = publishing.status(s)["feedback"]["all"]
    assert stats["top3"] == 100 and stats["top1"] == 0
    assert stats["custom"] == {"n": 1, "exact": 0}
    assert stats["matrix"] == {"❤": {CUSTOM: 1}}


def test_new_album_selection_has_its_own_forecast(tmp_path):
    s = fixture(tmp_path)
    predict(s, ["❤"])
    oid = pending(s)
    s.compose(oid, 7, "edit", "0")
    s.compose(oid, 7, "pick5", "1")
    s.compose(oid, 7, reactions.token("🔥"), "2")
    s.compose(oid, 7, "publish", "3")
    label, = reaction_feedback.decisions(s)
    assert label["keys"] == [i["key"] for i in s.post("p")["items"] if i["pos"] in (1, 3, 5)]
    assert label["icons"] == ["🔥"] and label["predicted"] is False
    assert "top3" not in label and "model" not in label


def test_restore_same_album_keeps_card_edit_and_forecast(tmp_path):
    s = fixture(tmp_path)
    predict(s, ["❤"])
    oid = pending(s)
    s.compose(oid, 7, "clear", "0")
    s.compose(oid, 7, "edit", "1")
    s.compose(oid, 7, "pick5", "2")
    s.compose(oid, 7, "pick5", "3")
    s.compose(oid, 7, "publish", "4")
    label, = reaction_feedback.decisions(s)
    assert label["origin"] == "manual" and label["icons"] == []
    assert label["prediction"] == ["❤"] and label["top3"] == ICONS


@pytest.mark.parametrize("scenario", ["reject", "empty", "withdraw", "late"])
def test_no_spurious_feedback(tmp_path, scenario):
    s = fixture(tmp_path)
    row = predict(s, [], top=None) if scenario == "empty" else predict(s, ["❤"])
    oid = pending(s)
    if scenario == "withdraw":
        palette.install(s, [{"id": "🔥"}], 1)
    if scenario == "late":
        work = reactions.exchange(s, V2)
        result = {"keys": [i["key"] for i in row["items"]], "rev": 1, "icons": ["🔥"]}
        reactions.exchange(s, {**V2, "stamp": work["stamp"], "save": True, "results": [result]})
        assert publishing.choices(s, row["items"]) == row["choice"]
        return
    _, _, payload = s.pending_offer(oid, 7)
    s.compose(oid, 7, "no" if scenario == "reject" else "yes", str(payload.get("edit_rev", 0)))
    assert not reaction_feedback.decisions(s)


@pytest.mark.parametrize("bad", [["🔥"], ["❤", "❤"], ["❤", "unknown"], [None], "❤", ICONS * 2])
def test_invalid_ranking_never_enters_choice(tmp_path, bad):
    s = fixture(tmp_path)
    choice = predict(s, ["❤"], bad)["choice"]
    assert "top3" not in choice
    assert choice["icons"] == ["❤"]


def test_recovery_preserves_legacy_and_publication_time(tmp_path):
    s = fixture(tmp_path)
    batch = publishing.batch(s, 3)
    publishing.release(s, 3, batch["tag"])
    offers = s.db.execute("SELECT * FROM offers ORDER BY rowid").fetchall()
    with s.db:
        for i, offer in enumerate(offers):
            payload = json.loads(offer["payload"])
            payload["choice"] = {"origin": "model", "icons": ["❤"]}
            payload["reserved"] = 200 + i
            s.db.execute(
                "UPDATE offers SET state=?,vote=1,payload=?,updated=? WHERE id=?",
                (["approved", "sent", "sent"][i], dump(payload), 300 + i, offer["id"]),
            )
            s.db.execute(
                "INSERT INTO events(post,kind,data,stamp) VALUES(?,'publication',?,?)",
                (offer["post"], dump({"offer": offer["id"], "vote": 1}), 100 + i),
            )
        manual = {
            "keys": [i["key"] for i in json.loads(offers[2]["items"])],
            "icons": [CUSTOM], "prediction": ["❤"], "stamp": 99, "post": "p",
        }
        s.event("p", "reaction-label", manual)
    legacy = reactions.exchange(s, {})
    snapshot = list(s.db.execute("SELECT * FROM offers"))
    route = s.route
    s.db.close()
    for _ in range(2):
        s = Store(tmp_path, route)
        assert list(s.db.execute("SELECT * FROM offers")) == snapshot
        rows = reaction_feedback.decisions(s)
        assert rows[0] == {**manual, "origin": "manual"}
        assert [r["stamp"] for r in rows] == [99, 100, 101]
        assert [r["origin"] for r in rows] == ["manual", "confirmed", "confirmed"]
        assert reactions.exchange(s, {})["dataset"] == legacy["dataset"]
        assert s.db.execute("SELECT count(*) FROM events WHERE kind='reaction-recovered'").fetchone()[0] == 2
        stats = publishing.status(s)["feedback"]["all"]
        assert stats["legacy"] == 1 and stats["n"] == stats["confirmed"] == 2
        with s.db:
            s.db.execute("UPDATE offers SET updated=777")
        snapshot = list(s.db.execute("SELECT * FROM offers"))
        s.db.close()


def test_windows_and_legacy_denominators(tmp_path):
    s = fixture(tmp_path)
    with s.db:
        for i in range(120):
            s.event("p", "reaction-label", {
                "keys": [str(i)], "post": "p", "stamp": i, "predicted": True,
                "prediction": ["❤", "🔥"], "icons": ["🔥"] if i >= 95 else ["❤"],
            })
    stats = publishing.status(s)["feedback"]
    assert [stats[k]["n"] for k in ["all", "25", "50", "100"]] == [120, 25, 50, 100]
    assert stats["25"]["second"] == 100 and stats["50"]["second"] == 50
    assert stats["100"]["top1"] == 75 and stats["all"]["top3"] is None
    assert stats["25"]["icons"]["🔥"] == {"predicted": 25, "selected": 25, "kept": 25}


def test_cursor_and_changed_head(tmp_path):
    s = fixture(tmp_path)
    with s.db:
        for i in range(5):
            item = {**s.post("p")["items"][0], "key": f"new{i}"}
            s.add(f"p{i}", "a", i + 1, False, [item])
            s.db.execute(
                "UPDATE posts SET review=?,round=1 WHERE id=?",
                (dump({"votes": [1], "groups": ["-"]}), f"p{i}"),
            )
    first = reactions.exchange(s, V2)
    assert len(first["work"]) == 5
    following = reactions.exchange(s, {**V2, "after": first["work"][-1]["keys"]})
    assert len(following["work"]) == 3
    assert not {tuple(r["keys"]) for r in first["work"]}.intersection(
        tuple(r["keys"]) for r in following["work"]
    )
    wrapped = reactions.exchange(s, {**V2, "after": following["work"][-1]["keys"]})
    assert wrapped["work"] == first["work"]
    row = predict(s, ["❤"])
    same = reactions.exchange(s, {**V2, "version": "v123"})
    assert row["items"][0]["key"] not in {r["keys"][0] for r in same["work"]}
    fresh = reactions.exchange(s, {**V2, "version": "new"})
    assert fresh["stamp"] == first["stamp"]
    assert fresh["work"][0]["keys"] == [row["items"][0]["key"]]
    assert fresh["work"][0]["rev"] == 1


def test_reject_invalid_and_unissued_results(tmp_path):
    s = fixture(tmp_path)
    work = reactions.exchange(s, V2)
    with s.db:
        s.db.execute("UPDATE posts SET invalid=1 WHERE id='p'")
    fake = {"keys": ["alien"], "rev": 0}
    reactions.exchange(s, {
        **V2, "stamp": work["stamp"], "save": True, "report": {"version": "v123"},
        "results": [{**r, "icons": ["❤"], "top3": ICONS} for r in [*work["work"], fake]],
    })
    assert not s.db.execute("SELECT key FROM settings WHERE key LIKE 'choice:%'").fetchall()


def test_invalid_second_rank(tmp_path):
    s = fixture(tmp_path)
    choice = predict(s, ["❤", "🔥"], ["❤", CUSTOM, "🔥"])["choice"]
    assert "top3" not in choice


@pytest.mark.parametrize("replacement", [None, [], [CUSTOM]])
def test_approved_choice_retained_on_return(tmp_path, replacement):
    s = fixture(tmp_path)
    row = predict(s, ["❤"])
    oid = pending(s)
    rev = 0
    if replacement is not None:
        s.compose(oid, 7, "clear", "0")
        rev = 1
        if replacement:
            s.compose(oid, 7, reactions.token(replacement[0]), "1")
            rev = 2
    s.compose(oid, 7, "yes", str(rev))
    with s.db:
        publishing.cancel(s, oid)
        publishing.restore(s, oid)
    archived = publishing.batch(s, 1)["rows"][0]["choice"]
    assert archived["icons"] == (replacement if replacement is not None else ["❤"])
    assert archived["prediction"] == ["❤"] and archived["top3"] == ICONS
    for protocol in [V2, {}]:
        work = reactions.exchange(s, {**protocol, "version": "new"})
        assert not any(r["keys"] == [i["key"] for i in row["items"]] for r in work["work"])
        reactions.exchange(s, {
            **protocol, "save": True, "stamp": work["stamp"],
            "results": [{"keys": [i["key"] for i in row["items"]],
                         "rev": archived["rev"], "icons": ["🔥"]}],
        })
    assert publishing.choices(s, row["items"]) == archived


@pytest.mark.parametrize("selection", [[], [CUSTOM]])
def test_empty_v2_is_a_real_prediction(tmp_path, selection):
    s = fixture(tmp_path)
    predict(s, [])
    oid = pending(s)
    if selection:
        s.compose(oid, 7, reactions.token(CUSTOM), "0")
    s.compose(oid, 7, "yes", "1" if selection else "0")
    label, = reaction_feedback.decisions(s)
    assert label["predicted"] is True and label["prediction"] == []
    assert label["icons"] == selection
    assert label["origin"] == ("manual" if selection else "confirmed")
    stats = publishing.status(s)["feedback"]["all"]
    assert stats["n"] == 1 and stats["exact"] == (0 if selection else 100)
    assert stats["top3"] == (100 if selection else None)


@pytest.mark.parametrize("telegram", [
    {"vote": 1, "keys": ["first", "second"]},
    {"votes": {"first": 1, "second": 1, "removed": -1}},
    {"votes": {"first": 1, "second": 1}},
])
def test_recover_telegram_time(tmp_path, telegram):
    s = fixture(tmp_path)
    oid = pending(s)
    items = [{"key": "first"}, {"key": "second"}]
    with s.db:
        payload = json.loads(s.db.execute("SELECT payload FROM offers").fetchone()[0])
        payload.update(choice={"origin": "model", "icons": ["❤"]}, reserved=200)
        s.db.execute("UPDATE offers SET state='sent',vote=1,updated=300,items=?,payload=?",
                     (dump(items), dump(payload)))
        s.db.execute("INSERT INTO events(post,kind,data,stamp) VALUES('p','telegram',?,100)",
                     (dump(telegram),))
    reaction_feedback.recover(s)
    label, = reaction_feedback.decisions(s)
    assert label["stamp"] == 100
    assert label["keys"] == ["first", "second"]
    assert s.db.execute("SELECT id FROM offers").fetchone()[0] == oid


def test_legacy_empty_is_not_a_forecast(tmp_path):
    s = fixture(tmp_path)
    work = reactions.exchange(s, {})
    reactions.exchange(s, {
        "save": True, "stamp": work["stamp"], "report": {"version": "old"},
        "results": [{**work["work"][0], "icons": [], "top3": ICONS}],
    })
    oid = pending(s)
    assert s.vote(oid, 7, True)
    assert not reaction_feedback.decisions(s)


@pytest.mark.parametrize("state", ["approved", "cancelled", "returned"])
def test_legacy_approval_reinstates_choice(tmp_path, state):
    s = fixture(tmp_path)
    row = predict(s, ["❤"])
    oid = pending(s)
    with s.db:
        payload = json.loads(s.db.execute("SELECT payload FROM offers").fetchone()[0])
        if state == "returned":
            s.db.execute("DELETE FROM offers")
            s.event("p", "reaction-label", {
                "post": "p", "keys": [i["key"] for i in row["items"]], "icons": [],
                "prediction": ["❤"], "stamp": 50,
            })
        else:
            s.db.execute("UPDATE offers SET state=?,vote=1,updated=500", (state,))
            s.db.execute(
                "INSERT INTO events(post,kind,data,stamp) VALUES('p','publication',?,100)",
                (dump({"offer": oid, "vote": 1}),),
            )
    s.db.close()
    s = Store(tmp_path, s.route)
    if state == "approved":
        with s.db:
            publishing.cancel(s, oid)
    if state != "returned":
        with s.db:
            publishing.restore(s, oid)
    choice = publishing.choices(s, row["items"])
    assert choice["icons"] == ([] if state == "returned" else payload["choice"]["icons"])
    assert choice["origin"] == ("manual" if state == "returned" else "confirmed")
    assert choice["prediction"] == ["❤"]
    assert not any(task["keys"] == [i["key"] for i in row["items"]]
                   for task in reactions.exchange(s, V2)["work"])


@pytest.mark.parametrize("votes", [0, 2])
def test_recovery_never_uses_delivery_time(tmp_path, votes):
    s = fixture(tmp_path)
    row = predict(s, ["❤"])
    pending(s)
    with s.db:
        s.db.execute("UPDATE offers SET state='sent',vote=1,updated=500")
        for stamp in range(votes):
            s.db.execute(
                "INSERT INTO events(post,kind,data,stamp) VALUES('p','telegram',?,?)",
                (dump({"vote": 1, "keys": [i["key"] for i in row["items"]]}), stamp),
            )
    reaction_feedback.recover(s)
    assert not reaction_feedback.decisions(s)


def test_v2_manual_label_carries_rgb_after_leaving_work(tmp_path):
    s = fixture(tmp_path)
    items = s.post("p")["items"]
    colors = [[0.1, 0.2, 0.3, 0.4, 0.5, 0.6], [0.6, 0.5, 0.4, 0.3, 0.2, 0.1]]
    history = {"old": [0.3] * 6}
    with s.db:
        items[0]["rgb"] = colors[0]
        items[1]["rgb"] = [0.8] * 6  # Different composition in the same post.
        items[2]["rgb"] = colors[1]
        s.db.execute("UPDATE posts SET items=? WHERE id='p'", (dump(items),))
        s.put("reaction_colors", history)
    row = publishing.batch(s, 1)["rows"][0]
    keys = [item["key"] for item in row["items"]]
    previous = reactions.exchange(s, V2)
    assert keys[0] in previous["recent_colors"]
    publishing.edit_choice(s, {"ref": row["ref"], "rev": 0, "icons": ["❤"]})
    work = reactions.exchange(s, {**V2, "dataset": previous["dataset"]})
    assert work["protocol"] == 2
    assert work["labels"][-1]["keys"] == keys
    assert not set(keys).intersection(work["recent_colors"])
    assert work["colors"] == {**history, **dict(zip(keys, colors, strict=True))}
    assert s.get("reaction_colors") == history
    assert reactions.exchange(s, {})["colors"] == history
    cached = reactions.exchange(s, {**V2, "dataset": work["dataset"]})
    assert cached["protocol"] == 2
    assert "labels" not in cached and "colors" not in cached
    with s.db:
        items[0]["rgb"] = [0.7] * 6
        s.db.execute("UPDATE posts SET items=? WHERE id='p'", (dump(items),))
    changed = reactions.exchange(s, {**V2, "dataset": work["dataset"]})
    assert changed["dataset"] != work["dataset"] and changed["stamp"] != work["stamp"]
    assert changed["labels"] == work["labels"] and changed["colors"][keys[0]] == [0.7] * 6
    assert reactions.exchange(s, {})["colors"] == history
    with s.db:
        s.db.execute("UPDATE posts SET invalid=1 WHERE id='p'")
    assert reactions.exchange(s, V2)["colors"] == history


@pytest.mark.parametrize("final, active, cap", [
    ([CUSTOM], ["❤", "🔥"], 2),
    (["❤", "🔥"], ICONS, 1),
])
def test_recovery_respects_current_palette(tmp_path, final, active, cap):
    s = fixture(tmp_path)
    row = predict(s, ["❤"])
    with s.db:
        s.event("p", "reaction-label", {
            "post": "p", "keys": [i["key"] for i in row["items"]], "icons": final,
            "prediction": ["❤"], "stamp": 100,
        })
        palette.install(s, [{"id": v} for v in active], cap)
    route = s.route
    s.db.close()
    for _ in range(2):
        s = Store(tmp_path, route)
        choice = publishing.choices(s, row["items"])
        assert choice["origin"] == "unavailable" and choice["icons"] == []
        assert choice["previous"] == final and choice["prediction"] == ["❤"]
        assert choice["rev"] == row["choice"]["rev"] + 1
        label, = reaction_feedback.decisions(s)
        assert label["icons"] == final
        assert s.db.execute("SELECT count(*) FROM events WHERE kind LIKE 'reaction-%'").fetchone()[0] == 1
        s.db.close()


def test_recovery_does_not_learn_unavailable_offer(tmp_path):
    s = fixture(tmp_path)
    row = predict(s, ["❤"])
    pending(s)
    with s.db:
        payload = json.loads(s.db.execute("SELECT payload FROM offers").fetchone()[0])
        payload["choice"] = {"origin": "manual", "icons": [CUSTOM], "prediction": ["❤"]}
        s.db.execute("UPDATE offers SET state='approved',vote=1,payload=?", (dump(payload),))
        s.put("reaction_icons", [{"id": "❤"}])
        reaction_feedback.recover(s)
    assert publishing.choices(s, row["items"])["origin"] == "unavailable"
    assert not reaction_feedback.decisions(s)


@pytest.mark.parametrize("final, active, expected", [
    (["🔥"], ["🔥"], ["🔥"]),
    (["❤"], ["🔥"], []),
    ([CUSTOM], ["🔥"], []),
])
def test_restore_after_old_model_choice_withdrawn(tmp_path, final, active, expected):
    s = fixture(tmp_path)
    row = predict(s, ["❤"])
    oid = pending(s)
    # Legacy approvals stored the edit in the offer and event, leaving the model choice intact.
    with s.db:
        payload = json.loads(s.db.execute("SELECT payload FROM offers").fetchone()[0])
        payload["choice"] = {"origin": "manual", "icons": final, "prediction": ["❤"]}
        s.db.execute("UPDATE offers SET state='approved',vote=1,payload=?", (dump(payload),))
        s.event("p", "reaction-label", {
            **payload["choice"], "post": "p", "keys": [i["key"] for i in row["items"]],
            "stamp": 100,
        })
        palette.install(s, [{"id": v} for v in active], 1)
    withdrawn = publishing.choices(s, row["items"])
    assert withdrawn["origin"] == "unavailable" and withdrawn["previous"] == ["❤"]
    route = s.route
    s.db.close()
    s = Store(tmp_path, route)
    with s.db:
        publishing.cancel(s, oid)
        palette.install(s, [{"id": "❤"}, {"id": "🔥"}], 2)
        publishing.restore(s, oid)
    choice = publishing.batch(s, 1)["rows"][0]["choice"]
    assert choice["icons"] == expected
    assert choice["origin"] == ("manual" if expected else "unavailable")
    assert choice["prediction"] == ["❤"]
    assert len(reaction_feedback.decisions(s)) == 1
