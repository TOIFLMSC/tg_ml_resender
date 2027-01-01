"""Real SQLite approvals, synthetic attachments and local reaction decisions."""
import json

import pytest

from app import palette, publishing, queue_edit, reaction_feedback, reactions
from app.store import Conflict, Store, dump
from app.worker import Replica, samples

from .test_reaction_feedback import CUSTOM, ICONS, fixture, pending, predict
from .test_series_delivery import setup


def approved(path, *, prediction=True):
    s = fixture(path)
    with s.db:
        s.put("publication", dict(publishing.DEFAULT, scheduled=True, reactions=True))
    if prediction:
        predict(s, ["❤"])
    oid = pending(s)
    assert s.vote(oid, 7, True)
    for item in s.post("p")["items"]:
        (s.media / item["key"]).write_bytes(b"ok")
    return s, oid


def change(s, oid, *actions):
    for action in actions:
        payload = queue_edit.view(s, oid, 7)[2]
        queue_edit.apply(s, oid, 7, action, str(payload.get("edit_rev", 0)))
    return queue_edit.view(s, oid, 7)[2]


def snapshot(s):
    return [tuple(r) for r in s.db.execute("SELECT * FROM offers")], [
        tuple(r) for r in s.db.execute("SELECT * FROM events")
    ]


def auto_approval(path):
    s = setup(path, auto=True, groups="-" * 10)
    with s.db:
        s.put("publication", dict(publishing.DEFAULT, scheduled=True))
    batch = publishing.batch(s, 1, auto=True)
    publishing.release(s, 1, batch["tag"], auto=True)
    oid = s.claim()["id"]
    with s.db:
        s.db.execute("UPDATE offers SET state='pending',control=7 WHERE id=?", (oid,))
    assert s.vote(oid, 7, True)
    for item in s.post("p")["items"]:
        (s.media / item["key"]).write_bytes(b"ok")
    return s, oid


def replica_snapshot(s, path):
    replica = Replica(path, {})
    with replica.db:
        replica.db.execute("INSERT INTO posts VALUES(1,'p',?)", (dump(s.post("p")),))
        for row in s.db.execute("SELECT id,post,kind,data FROM events WHERE kind='telegram'"):
            replica.db.execute("INSERT INTO events VALUES(?,?,?,?)", tuple(row))
    replica.round = 2
    posts = replica.snapshot()
    replica.db.close()
    return posts


def test_auto_composition_edits_replay_across_worker_versions(tmp_path):
    s, oid = auto_approval(tmp_path / "server")
    _, original, _ = queue_edit.view(s, oid, 7)
    change(s, oid, "qedit", "qpick1", "qpick5", "qsave")
    s.db.close()
    s = Store(tmp_path / "server", s.route)
    change(s, oid, "qedit", "qpick2", "qpick6", "qsave")
    posts = replica_snapshot(s, tmp_path / "pc")
    items = s.post("p")["items"]
    final = [i["key"] for i in items if i["pos"] in (3, 4, 5, 6, 9, 10)]
    votes = {**dict.fromkeys(final, 1), **dict.fromkeys(original[:2], -1)}
    assert posts[0]["telegram"] == {"votes": votes, "decisions": 3}
    features = {i["key"]: [i["pos"]] for i in items}
    assert samples(posts, features, "photo")[1] == [0, 0, 1, 1, 1, 1, 1]
    data = [json.loads(r[0]) for r in s.db.execute(
        "SELECT data FROM events WHERE kind='telegram' ORDER BY id"
    )]
    assert data[0] == {"vote": 1, "keys": original}
    assert data[-1] == {"vote": 1, "keys": final, "item_votes": votes}
    assert all("votes" not in entry for entry in data)


def test_auto_feedback_does_not_label_forced_removal_on_later_edits(tmp_path):
    s, oid = auto_approval(tmp_path / "server")
    first, second = s.post("p")["items"][:2]
    s.add("history", "target", 1, True, [first])
    change(s, oid, "qedit", "qpick1", "qsave")
    change(s, oid, "qedit", "qpick2", "qsave")
    result = replica_snapshot(s, tmp_path / "pc")[0]["telegram"]
    assert result["decisions"] == 3
    assert first["key"] not in result["votes"]
    assert result["votes"][second["key"]] == -1
    raw = s.db.execute("SELECT data FROM events WHERE kind='telegram' ORDER BY id DESC").fetchone()
    assert json.loads(raw[0])["item_votes"] == result["votes"]


@pytest.mark.parametrize("simple_first", [True, False])
def test_legacy_mixed_events_merge_by_key_in_both_orders(tmp_path, simple_first):
    s = setup(tmp_path / "server", auto=True, groups="-" * 10)
    a, b, c = [item["key"] for item in s.post("p")["items"][:3]]
    simple = {"vote": 1, "keys": [a, b]}
    explicit = {"votes": {b: -1, c: 1}}
    with s.db:
        for data in (simple, explicit) if simple_first else (explicit, simple):
            s.event("p", "telegram", data)
    result = replica_snapshot(s, tmp_path / "pc")[0]["telegram"]
    assert result == {"votes": {a: 1, b: -1 if simple_first else 1, c: 1}, "decisions": 2}


def test_discard_after_restart_keeps_approval_and_decisions(tmp_path):
    s, oid = approved(tmp_path)
    before, events = snapshot(s)
    edit = change(s, oid, "qedit", "qpick5", "qopenrx", "q" + reactions.token("🔥") + "+")
    assert edit["choice"]["icons"] == ["❤"]
    assert edit["queue_edit"]["choice"]["icons"] == ["🔥"]
    assert edit["queue_edit"]["edit_rev"] == edit["edit_rev"]
    assert snapshot(s)[0][0][2] == before[0][2]
    s.db.close()
    s = Store(tmp_path, s.route)
    assert queue_edit.view(s, oid, 7)[2] == edit
    after = change(s, oid, "qdiscard")
    assert "queue_edit" not in after
    assert after["choice"] == edit["choice"]
    assert after["edit_rev"] > edit["edit_rev"]
    assert snapshot(s)[0][0][:7] == before[0][:7]
    assert snapshot(s)[1] == events
    with pytest.raises(Conflict):
        queue_edit.apply(s, oid, 7, "qsave", str(edit["edit_rev"]))
    assert snapshot(s)[1] == events


def test_reactions_only_preserve_forecast_and_never_vote_again(tmp_path):
    s, oid = approved(tmp_path)
    before, events = snapshot(s)
    change(s, oid, "qreact", "qclear", "q" + reactions.token(CUSTOM) + "+", "qsave")
    change(s, oid, "qreact", "qclear", "qsave")
    change(s, oid, "qreact", "qdonerx", "qsave")
    after, updated_events = snapshot(s)
    assert after[0][:7] == before[0][:7]
    assert [e for e in updated_events if e[2] in ("telegram", "publication")] == [
        e for e in events if e[2] in ("telegram", "publication")
    ]
    assert [e[2] for e in updated_events[len(events):]] == ["reaction-label", "reaction-label"]
    s.db.close()
    s = Store(tmp_path, s.route)
    row, = reaction_feedback.decisions(s)
    assert row["icons"] == [] and row["origin"] == "manual"
    assert row["prediction"] == ["❤"] and row["top3"] == ICONS
    assert publishing.choices(s, json.loads(after[0][2]))["icons"] == []
    assert snapshot(s) == (after, updated_events)


def test_repeated_composition_restores_own_reactions_and_removed_keys(tmp_path):
    s, oid = approved(tmp_path)
    post, original, payload = queue_edit.view(s, oid, 7)
    assert [i["pos"] for i in post["items"]] == [1, 3, 5, 6]
    key = post["items"][2]["key"]
    with s.db:
        s.db.execute(
            "UPDATE offers SET payload=?",
            (dump(dict(payload, caption="Old text", entities=[], before_edit={}, palette=True,
                       footer_only=False)),),
        )
    before = snapshot(s)[0][0]
    edit = change(s, oid, "qedit", "qpick1", "qpick5", "qopenrx", "q" + reactions.token("🔥"))
    assert edit["queue_edit"]["choice"]["prediction"] == []
    change(s, oid, "qpick5", "qpick5")
    s.db.close()
    s = Store(tmp_path, s.route)
    saved = change(s, oid, "qsave")
    assert saved["removed"] == original[:1]
    assert saved["choice"]["icons"] == ["🔥"]
    assert "caption" not in saved and "entities" not in saved
    assert saved["footer_only"] is True
    assert saved["queue_sheet"] is False
    assert set(original + [key]) <= s.reserved_keys()
    assert queue_edit.view(s, oid, 7)[1] == [original[1], key]
    assert snapshot(s)[0][0][3:7] == before[3:7]
    saved = change(s, oid, "qedit", "qpick1", "qpick5", "qsave")
    assert saved["removed"] == [key]
    assert saved["choice"]["icons"] == ["❤"]
    s.db.close()
    s = Store(tmp_path, s.route)
    decisions = {tuple(r["keys"]): r for r in reaction_feedback.decisions(s)}
    assert len(decisions) == 2
    assert decisions[tuple(original)]["prediction"] == ["❤"]
    assert decisions[original[1], key]["predicted"] is False
    votes = {}
    for raw, in s.db.execute("SELECT data FROM events WHERE kind='telegram' ORDER BY id"):
        votes.update(json.loads(raw)["votes"])
    assert votes == {original[0]: 1, original[1]: 1, key: -1}


@pytest.mark.parametrize("start_full", [True, False])
def test_adding_members_never_introduces_source_caption(tmp_path, start_full):
    s, oid = approved(tmp_path, prediction=False)
    items = s.post("p")["items"][:2]
    payload = queue_edit.view(s, oid, 7)[2]
    payload.update(scope=None, series=None, footer_only=False)
    with s.db:
        s.db.execute("UPDATE posts SET items=?", (dump(items),))
        s.db.execute(
            "UPDATE offers SET items=?,payload=?",
            (dump(items if start_full else items[:1]), dump(payload)),
        )
    if start_full:
        change(s, oid, "qedit", "qpick2", "qsave")
    result = change(s, oid, "qedit", "qpick2", "qsave")
    assert result["footer_only"] is True and result["removed"] == []
    assert queue_edit.view(s, oid, 7)[1] == [item["key"] for item in items]


@pytest.mark.parametrize("reason", ["wrong_control", "pending", "publishing", "reserved", "vote", "route",
                                    "epoch", "source", "invalid", "immediate", "closed", "unscheduled"])
def test_only_live_approved_scheduled_card_can_open(tmp_path, reason):
    s, oid = approved(tmp_path)
    with s.db:
        if reason in ("pending", "publishing"):
            s.db.execute("UPDATE offers SET state=?", (reason,))
        elif reason == "reserved":
            s.db.execute("UPDATE offers SET payload=json_set(payload,'$.reserved',123)")
        elif reason == "vote":
            s.db.execute("UPDATE offers SET vote=-1")
        elif reason == "route":
            s.route = [1, 2, 3]
        elif reason == "epoch":
            s.put("epoch", 44)
        elif reason == "source":
            s.put("sources", {})
        elif reason == "invalid":
            s.invalidate("p")
        elif reason == "immediate":
            s.db.execute("UPDATE offers SET payload=json_set(payload,'$.immediate',1)")
        elif reason == "closed":
            s.put("mode", "closed")
        elif reason == "unscheduled":
            s.put("publication", publishing.DEFAULT)
    before = snapshot(s)
    with pytest.raises(Conflict):
        queue_edit.apply(s, oid, 8 if reason == "wrong_control" else 7, "qreact", "0")
    assert snapshot(s) == before


def test_stale_invalid_and_empty_draft_stay_on_hold(tmp_path):
    s, oid = approved(tmp_path, prediction=False)
    change(s, oid, "qedit", "qpick1", "qpick3")
    before = snapshot(s)
    for action, rev in [("qsave", "3"), ("qsave", "2"), ("qdiscard", "1"), ("qpick2", "3"),
                        ("qpick7", "3"), ("qpick3", "2"), ("qclear", "3"), ("qpublish", "3")]:
        with pytest.raises(Conflict):
            queue_edit.apply(s, oid, 7, action, rev)
        assert snapshot(s) == before
    assert change(s, oid, "qpick1", "qsave")["removed"] == [s.post("p")["items"][2]["key"]]
    assert not reaction_feedback.decisions(s)


@pytest.mark.parametrize("issue", ["reserved", "photo", "oversize", "missing"])
def test_recheck_added_media_at_save(tmp_path, issue):
    s, oid = approved(tmp_path)
    change(s, oid, "qedit", "qpick5")
    items = s.post("p")["items"]
    item = items[4]
    with s.db:
        if issue == "reserved":
            s.add("history", "target", 1, True, [item])
        elif issue == "photo":
            s.photos.link(item["key"], items[0]["key"])
        elif issue == "oversize":
            item["bytes"] = 10 * 1024**2 + 1
            s.db.execute("UPDATE posts SET items=?", (dump(items),))
        else:
            (s.media / item["key"]).unlink()
    before = snapshot(s)
    with pytest.raises(Conflict):
        change(s, oid, "qsave")
    assert snapshot(s) == before
    change(s, oid, "qpick5", "qsave")
    assert reaction_feedback.decisions(s)[0]["origin"] == "confirmed"


def test_reaction_limits_and_invalidated_manual_snapshot(tmp_path):
    s, oid = approved(tmp_path)
    change(s, oid, "qedit", "qopenrx", "q" + reactions.token(CUSTOM) + "+")
    with pytest.raises(Conflict):
        change(s, oid, "q" + reactions.token("🔥") + "+")
    edit = change(s, oid, "qpick5", "q" + reactions.token("🔥") + "+")
    palette.install(s, [{"id": "❤"}], 1)
    with pytest.raises(Conflict):
        queue_edit.apply(s, oid, 7, "qsave", str(edit["edit_rev"]))
    edit = change(s, oid, "qpick5")["queue_edit"]
    assert edit["choice"]["icons"] == []
    change(s, oid, "qdiscard")
    assert queue_edit.view(s, oid, 7)[2]["choice"]["icons"] == ["❤"]
    assert len(reaction_feedback.decisions(s)) == 1


def test_rapid_switches_merge_only_on_the_same_composition(tmp_path):
    s, oid = approved(tmp_path, prediction=False)
    change(s, oid, "qreact")
    first, second = ["q" + reactions.token(icon) + "+" for icon in ICONS[:2]]
    queue_edit.apply(s, oid, 7, first, "1")
    queue_edit.apply(s, oid, 7, second, "1")
    with pytest.raises(Conflict):
        queue_edit.apply(s, oid, 7, first, "1")
    with pytest.raises(Conflict):
        queue_edit.apply(s, oid, 7, "qsave", "1")
    edit = change(s, oid, "qedit", "qpick5", "qopenrx")["queue_edit"]
    assert edit["choice"]["icons"] == []
    with pytest.raises(Conflict):
        queue_edit.apply(s, oid, 7, first, "3")
    assert change(s, oid, "qpick5", "qsave")["choice"]["icons"] == ICONS[:2]


def test_save_rolls_back_items_and_events_on_feedback_failure(tmp_path, monkeypatch):
    s, oid = approved(tmp_path)
    change(s, oid, "qedit", "qpick5", "qopenrx", "qclear")
    before = snapshot(s)

    def fail(*args):
        raise Conflict("Ошибка сохранения")

    monkeypatch.setattr(publishing, "label", fail)
    with pytest.raises(Conflict):
        change(s, oid, "qsave")
    assert snapshot(s) == before
