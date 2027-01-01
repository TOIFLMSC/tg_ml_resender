import io
import json
import sqlite3
import sys
from contextlib import contextmanager
from types import SimpleNamespace

import numpy as np
import pytest

from app import reaction_learning as learning
from app import reaction_ml as ml
from app.publishing import fingerprint

VOCAB = ["a", "b", "custom:1", "d"]


def label(i, icons, **extra):
    return {"keys": [str(i)], "post": f"p{i}", "stamp": i * 86400, "icons": icons, **extra}


def fixture_work(count=40):
    rows = [label(i, [["a"], ["b", "custom:1"], [], ["d"]][i % 4]) for i in range(count)]
    return {
        "protocol": 2,
        "labels": rows,
        "icons": VOCAB,
        "cap": 2,
        "model": "Color",
        "stamp": "stamp",
        "dataset": "dataset",
        "work": [{"keys": ["1"], "rev": 5}],
        "colors": {str(i): np.eye(4)[i % 4].tolist() for i in range(count)},
    }


@pytest.fixture
def rep():
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE meta(key TEXT PRIMARY KEY, value INTEGER)")
    db.execute("CREATE TABLE features(key TEXT, encoder TEXT, vec BLOB, PRIMARY KEY(key,encoder))")
    yield SimpleNamespace(db=db)
    db.close()


def add_features(rep, work):
    with rep.db:
        for name in ("clip-cpu", "siglip-gpu", "audio-gpu", "motion-gpu"):
            for key, values in work["colors"].items():
                rep.db.execute(
                    "INSERT INTO features VALUES(?,?,?)",
                    (key, name, np.asarray(values, dtype="<f4").tobytes()),
                )


def test_weights_legacy_and_decay():
    rows = [
        label(0, ["a"]),
        label(30, ["a"], prediction=[]),
        label(60, ["a"], origin="confirmed", prediction=["a"]),
        label(90, [], origin="manual"),
    ]
    assert learning.weights(rows, 0) == pytest.approx([0.5, 1.5, 0.7, 1.5])
    assert learning.weights(rows, 30) == pytest.approx([0.5 / 8, 1.5 / 4, 0.7 / 2, 1.5])


def test_replacement_and_class_balance():
    rows = [label(i, ["a"]) for i in range(10)] + [
        label(10, ["b"], prediction=["a"], predicted=True),
        label(11, ["b"], prediction=["a"], predicted=False),
        label(12, [], prediction=["a"]),
        label(13, ["a", "b"], prediction=["a"]),
    ]
    y, support = learning.targets(rows, VOCAB)
    assert support.tolist() == [11, 3, 0, 0]
    assert y[10, 0] < 0 and y[11, 0] == 0
    assert y[10, 1] > y[11, 1] > y[0, 0]
    assert y[12, -2] == 1 and y[12, -1] == 0
    assert y[13, 0] == 1 and y[13, -1] == 1


def test_three_reactions_share_one_companion_and_still_recommend_a_pair():
    row = label(1, ["a", "b", "custom:1"], prediction=["a", "b"], predicted=True)
    y, support = learning.targets([row], VOCAB)
    assert y[0].tolist() == [1, 0, 0, 0, 0, 0.5, 0.5, 0, 0, 1]
    assert support.tolist() == [1, 1, 1, 0]

    head = learning.learn([(np.ones(1), row)], VOCAB, 0)
    assert head["w"].shape == (1, 2 * len(VOCAB) + 2)
    assert head["b"].tolist() == y[0].tolist()
    compatibility = np.asarray(head["compatibility"])
    # A manual decision weighs 1.5, split equally before row-wise shrinkage.
    assert compatibility[0].tolist() == pytest.approx([0, 0.75 / 2.5, 0.75 / 2.5, 0])
    assert compatibility[:, 0].tolist() == pytest.approx([0, 0.75 / 1.75, 0.75 / 1.75, 0])
    assert compatibility[1, 2] == compatibility[2, 1] == 0
    selected, top = learning.recommend(head, head["b"], VOCAB, 3)
    assert selected == ["a", "b"]
    assert top == ["a", "b", "custom:1"]


def test_preference_changes_ranking_and_rejected_companion():
    rows = [label(i, ["a"]) for i in range(20)]
    rows += [label(i, ["b"], prediction=["a"], predicted=True) for i in range(20, 23)]
    data = [(np.ones(1), row) for row in rows]
    model = learning.learn(data, VOCAB, 0)
    selected, top = learning.recommend(model, model["b"], VOCAB, 2)
    assert selected == ["b"] and top == ["b", "a"]
    for row in rows[-3:]:
        row["predicted"] = False
    model = learning.learn(data, VOCAB, 0)
    assert learning.recommend(model, model["b"], VOCAB, 2)[0] == ["a"]
    for row in rows[-3:]:
        del row["predicted"]
    legacy = learning.learn(data, VOCAB, 0)
    assert learning.recommend(legacy, legacy["b"], VOCAB, 2)[0] == ["a"]
    pair = label(1, ["a", "b"], prediction=["a", "d"], predicted=True)
    y, _ = learning.targets([pair], VOCAB)
    assert y[0, 0] == 1 and y[0, 3] == 0
    assert y[0, 5] > 1 and y[0, 7] < 0


def test_split_is_temporal_and_keeps_latest_decision():
    rows = [label(i, ["a"]) for i in range(20)]
    rows.append(label(20, ["b"], keys=["0"]))
    rows[18]["post"] = rows[1]["post"]
    rows[19]["keys"].append("2")
    train, test = learning.split(rows)
    assert test[-1]["icons"] == ["b"]
    assert not {r["post"] for r in train} & {r["post"] for r in test}
    assert not {k for r in train for k in r["keys"]} & {k for r in test for k in r["keys"]}
    assert max(r["stamp"] for r in train) < min(r["stamp"] for r in test)
    assert [r["keys"] for r in train] == [[str(i)] for i in range(3, 17)]


def test_all_profiles_holdout_and_rank(rep):
    work = fixture_work()
    add_features(rep, work)
    model = ml.train(rep, work, lambda _: None)
    assert set(model["heads"]) == set(model["report"]) == set(ml.FEATURES)
    for name, stats in model["report"].items():
        assert stats["n"] == 8 and stats["train"] == 32
        assert stats["top3"] == stats["exact"] == stats["second"] == 100
        assert stats["custom_n"] == 2 and stats["custom_exact"] == 100
        assert set(stats["validation"]) == {"0", "30", "90"}
        assert stats["support"]["custom:1"] == 8
        work["work"] = [{"keys": [str(i)], "rev": i} for i in range(4)]
        results = ml.rank(rep, work, model["heads"][name], lambda _: None)
        assert [r["icons"] for r in results] == [["a"], ["b", "custom:1"], [], ["d"]]
        for row in results:
            assert len(set(row["top3"])) == len(row["top3"]) == 3
            assert row["top3"][: len(row["icons"])] == row["icons"]
        single = ml.rank(rep, {**work, "cap": 1}, model["heads"][name], lambda _: None)
        assert single[1]["icons"] == ["b"]


def test_decay_is_selected_only_on_past_data(rep):
    work = fixture_work(50)
    for i, row in enumerate(work["labels"]):
        row["icons"] = ["a" if i < 24 else "b"]
        work["colors"][str(i)] = [1.0, 0.0]
        row["stamp"] *= 10
    first = ml.train(rep, work, lambda _: None)
    stats = first["report"]["Color"]
    assert stats["decay_days"] in (30, 90)
    assert stats["validation"]["0"]["exact"] == 0 and stats["exact"] == 100
    for row in work["labels"][-10:]:
        row["icons"] = ["custom:1"]
    second = ml.train(rep, work, lambda _: None)
    updated = second["report"]["Color"]
    assert updated["validation"] == stats["validation"]
    assert updated["decay_days"] == stats["decay_days"]
    assert updated["exact"] == 0 and updated["support"]["custom:1"] == 0
    assert second["heads"]["Color"]["support"][2] == 10


def test_missing_features_and_unknown_reactions(rep):
    work = fixture_work()
    work["labels"].append({"keys": ["one"], "icons": ["a"]})
    work["labels"].append(label(40, ["obsolete"], keys=["0"]))
    data = ml.train(rep, work, lambda _: None)
    assert set(data["report"]) == set(ml.FEATURES)
    assert set(data["heads"]) == {"Color"}
    assert data["report"]["Hybrid"]["n"] == 0
    assert data["heads"]["Color"]["support"][0] == 9
    work["work"] = [{"keys": ["unavailable"], "rev": 1}]
    assert ml.rank(rep, work, data["heads"]["Color"], lambda _: None) == []


class Gate:
    def __init__(self, interrupt=None):
        self.jobs = []
        self.interrupt = interrupt

    @contextmanager
    def job(self, name, count):
        self.jobs.append(name)

        def check(done):
            if (name, done) == self.interrupt:
                raise InterruptedError()

        yield check


def test_cached_reaction_v2_refits_only_for_triples(rep):
    work = fixture_work()
    work["cap"] = 3
    add_features(rep, work)
    features = rep.db.execute("SELECT key,encoder,rowid FROM features ORDER BY rowid").fetchall()

    def old_revision():
        return fingerprint(
            ["reaction-v2", work["dataset"], work["icons"], work["cap"], work["colors"], features]
        )

    assert ml.revision_for(rep.db, work) == old_revision()
    for row in work["labels"]:
        row.update(icons=["a", "b", "custom:1"], origin="manual")
    work["dataset"] = fingerprint([work["labels"], work["colors"]])
    old = old_revision()
    # The previous worker fitted only the primary score for these triples.
    head = {
        "layout": {"color": 4},
        "w": np.zeros((4, 10)).tolist(),
        "b": [1, 0, 0, 0, 0, 0, 0, 0, 0, 0],
        "support": [40, 40, 40, 0],
        "compatibility": np.zeros((4, 4)).tolist(),
    }
    cached = json.dumps({"recipe": "reaction-v2", "heads": {"Color": head}, "report": {}})
    rep.db.execute("CREATE TABLE reaction_runs(rev TEXT PRIMARY KEY, weights TEXT)")
    rep.db.execute("INSERT INTO reaction_runs VALUES(?,?)", (old, cached))
    saved = []

    def fetch(path, body):
        if body.get("save"):
            saved.append(body)
            return io.BytesIO(b'{"ok":true}')
        return io.BytesIO(json.dumps(work).encode())

    rep.fetch = fetch
    gate = Gate()
    ml.cycle(rep, gate, {})
    assert gate.jobs == ["reaction-fit", "reaction-rank"]
    new = ml.revision_for(rep.db, work)
    assert new != old and saved[0]["report"]["version"] == new[:12]
    assert saved[0]["results"][0]["icons"] == ["a", "b"]
    assert rep.db.execute("SELECT rev FROM reaction_runs ORDER BY rowid").fetchall() == [
        (old,),
        (new,),
    ]
    restarted = SimpleNamespace(db=rep.db, fetch=fetch)
    ml.cycle(restarted, gate, {})
    assert gate.jobs == ["reaction-fit", "reaction-rank", "reaction-rank"]
    assert saved[1] == saved[0]


def test_exchange_and_recovery(rep):
    work = fixture_work()
    calls = []

    def fetch(path, body):
        assert path == "reactions" and body["protocol"] == 2
        calls.append(body)
        if body.get("save"):
            return io.BytesIO(b'{"ok":true}')
        reply = work.copy()
        if body["dataset"] == work["dataset"]:
            del reply["labels"], reply["colors"]
        return io.BytesIO(json.dumps(reply).encode())

    rep.fetch = fetch
    old = fingerprint(["reaction-v1", work["dataset"], work["icons"], work["cap"]])
    rep.db.execute("CREATE TABLE reaction_runs(rev TEXT PRIMARY KEY, weights TEXT)")
    rep.db.execute("INSERT INTO reaction_runs VALUES(?,?)", (old, '{"heads":{}}'))
    gate = Gate(("reaction-fit", 4))
    ml.cycle(rep, gate, {"reason": "paused"})
    assert not calls
    rep.next_reaction = 0
    with pytest.raises(InterruptedError):
        ml.cycle(rep, gate, {})
    assert rep.db.execute("SELECT rev FROM reaction_runs").fetchall() == [(old,)]
    assert len(calls) == 1
    gate.interrupt = None
    rep.next_reaction = 0
    ml.cycle(rep, gate, {})
    saved = calls[-1]
    assert saved["report"]["version"] != old[:12]
    assert saved["results"][0]["top3"][:2] == ["b", "custom:1"]
    assert saved["results"][0]["rev"] == 5
    assert gate.jobs == ["reaction-fit", "reaction-fit", "reaction-rank"]
    restarted = SimpleNamespace(db=rep.db, fetch=fetch)
    ml.cycle(restarted, gate, {})
    assert calls[-1] == saved and gate.jobs[-1] == "reaction-rank"
    assert gate.jobs.count("reaction-fit") == 2
    add_features(rep, work)
    restarted.next_reaction = 0
    ml.cycle(restarted, gate, {})
    assert gate.jobs.count("reaction-fit") == 3
    assert calls[-1]["report"]["version"] != saved["report"]["version"]
    assert rep.db.execute("SELECT weights FROM reaction_runs WHERE rev=?", (old,)).fetchone() == (
        '{"heads":{}}',
    )


def test_gpu_conflict_does_not_read_blocked_features_or_persist_partial(rep, monkeypatch):
    work = fixture_work()
    add_features(rep, work)
    rep.cfg = {"blocked": "audio-gpu"}

    class Conflict(InterruptedError):
        pass

    def pin(db, cfg, name):
        if name == cfg.get("blocked"):
            raise Conflict()

    gpu = SimpleNamespace(
        GPU_EMBED={"audio-gpu", "motion-gpu", "siglip-gpu"}, CacheConflict=Conflict, cache_pin=pin
    )
    monkeypatch.setitem(sys.modules, "app.gpu_resident", gpu)
    trace = []
    rep.db.set_trace_callback(trace.append)
    with pytest.raises(Conflict):
        ml.build(rep.db, work["labels"], work["colors"], rep.cfg)
    calls = []

    def fetch(path, body):
        calls.append(body)
        return io.BytesIO(json.dumps({"ok": True} if body.get("save") else work).encode())

    rep.fetch = fetch
    gate = Gate()
    ml.cycle(rep, gate, {})
    assert set(calls[-1]["report"]) == {"version", "Color", "CLIP", "SigLIP"}
    assert not rep.db.execute("SELECT rev FROM reaction_runs").fetchall()
    assert not any("SELECT key,vec" in sql and "audio-gpu" in sql for sql in trace)
    rep.next_reaction = 0
    ml.cycle(rep, gate, {})
    assert gate.jobs.count("reaction-fit") == 1
    rep.cfg.clear()
    rep.next_reaction = 0
    ml.cycle(rep, gate, {})
    assert rep.partial_reactions is None
    assert "Hybrid" in calls[-1]["report"]
    assert gate.jobs.count("reaction-fit") == 2
    assert len(rep.db.execute("SELECT rev FROM reaction_runs").fetchall()) == 1
    rep.cfg["blocked"] = "siglip-gpu"
    rep.next_reaction = 0
    ml.cycle(rep, gate, {})
    assert set(calls[-1]["report"]) == {"version", "Color", "CLIP"}
    assert gate.jobs.count("reaction-fit") == 2


def test_broken_optional_import_fails_closed(monkeypatch, rep):
    def broken(*args):
        raise ModuleNotFoundError(name="broken_dependency")

    monkeypatch.setattr(ml.importlib, "import_module", broken)
    with pytest.raises(ModuleNotFoundError) as error:
        ml.blocked_heads(rep.db, {})
    assert error.value.name == "broken_dependency"


def test_skip_missing_page_and_revisit_when_features_arrive(rep):
    work = fixture_work()
    for row in work["labels"]:
        row.update(origin="manual", prediction=[], predicted=False)
    queue = [{"keys": [f"missing{i}"], "rev": 2} for i in range(5)]
    queue.append({"keys": ["ready"], "rev": 1})
    work["recent_colors"] = {"ready": work["colors"]["1"]}
    reads, writes = [], []
    applied = {}

    def fetch(path, body):
        assert body["protocol"] == 2
        if body.get("save"):
            writes.append(body)
            for row in body.get("results", []):
                applied[row["keys"][0]] = body["report"]["version"]
            return io.BytesIO(b'{"ok":true}')
        reads.append(body)
        reply = work.copy()
        if body["dataset"] == work["dataset"]:
            del reply["labels"], reply["colors"]
        after = body.get("after")
        start = next((i + 1 for i, r in enumerate(queue) if r["keys"] == after), 0)
        version = body.get("version")
        pending = [
            r
            for r in queue
            if r["keys"][0] not in applied or version and applied[r["keys"][0]] != version
        ]
        reply["work"] = ([r for r in queue[start:] if r in pending] or pending)[:5]
        return io.BytesIO(json.dumps(reply).encode())

    rep.fetch = fetch
    gate = Gate()

    def cycle():
        rep.next_reaction = 0
        ml.cycle(rep, gate, {})

    cycle()
    assert "results" not in writes[0]
    assert rep.next_reaction - ml.time.monotonic() > 10
    version = writes[0]["report"]["version"]
    cycle()
    assert reads[1].get("after") == ["missing4"]
    assert reads[1].get("version") == version
    [row] = writes[-1]["results"]
    assert row["keys"] == ["ready"] and row["rev"] == 1
    assert row["icons"] == row["top3"][:2] == ["b", "custom:1"]
    assert applied == {"ready": version}
    assert gate.jobs.count("reaction-fit") == 1
    add_features(rep, work)
    cycle()
    new_version = writes[-1]["report"]["version"]
    assert new_version != version
    cycle()
    assert reads[-1].get("version") == new_version
    assert reads[-1].get("after") == ["missing4"]
    assert applied == {"ready": new_version}
    work["dataset"] = "changed"
    work["labels"][0]["icons"] = ["b"]
    cycle()
    cycle()
    assert reads[-1].get("after") is None
    assert reads[-1].get("version") == writes[-1]["report"]["version"]
    assert gate.jobs.count("reaction-fit") == 3


def test_cursor_waits_for_success_and_training_uses_only_label_colors(rep):
    work = fixture_work()
    for row in work["labels"]:
        row.update(origin="manual", predicted=False, prediction=[])
    work["recent_colors"] = {"1": work["colors"]["0"], "new": work["colors"]["3"]}
    work["work"] = [{"keys": ["new"], "rev": 3}]
    sent = []
    reads = []

    def fetch(path, body):
        if body.get("save"):
            sent.append(body)
            return io.BytesIO(json.dumps({"ok": len(sent) > 1}).encode())
        reads.append(body)
        return io.BytesIO(json.dumps(work).encode())

    rep.fetch = fetch
    gate = Gate()
    ml.cycle(rep, gate, {})
    assert reads[0]["after"] is reads[0]["version"] is None
    assert sent[0]["report"]["Color"]["exact"] == 100
    assert sent[0]["results"][0]["icons"] == ["d"]
    rep.next_reaction = 0
    ml.cycle(rep, gate, {})
    assert reads[1]["after"] is reads[1]["version"] is None
    assert sent[-1] == sent[0]
    rep.next_reaction = 0
    ml.cycle(rep, gate, {})
    assert reads[-1]["after"] == ["new"]
    assert reads[-1]["version"] == sent[0]["report"]["version"]
    assert gate.jobs.count("reaction-fit") == 1
    work["colors"]["1"] = work["colors"]["0"]
    rep.next_reaction = 0
    ml.cycle(rep, gate, {})
    assert gate.jobs.count("reaction-fit") == 2
    assert sent[-1]["report"]["version"] != sent[0]["report"]["version"]


def test_legacy_server_without_cursor_releases_next_page(rep):
    work = fixture_work()
    del work["protocol"]
    queue = [{"keys": [f"missing{i}"], "rev": 2} for i in range(5)]
    queue += [{"keys": ["1"], "rev": 4}, {"keys": ["3"], "rev": 5}]
    saved = {}

    def fetch(path, body):
        if body.get("save"):
            for row in body.get("results", []):
                saved[row["keys"][0]] = row
            return io.BytesIO(b'{"ok":true}')
        reply = work.copy()
        if body["dataset"] == work["dataset"]:
            del reply["colors"], reply["labels"]
        # v1 always starts at the first row without the current stamp.
        reply["work"] = [row for row in queue if row["keys"][0] not in saved][:5]
        return io.BytesIO(json.dumps(reply).encode())

    rep.fetch = fetch
    gate = Gate()
    for _ in range(2):
        rep.next_reaction = 0
        ml.cycle(rep, gate, {})
    assert len(saved) == 7
    for row in queue[:5]:
        assert saved[row["keys"][0]] == {**row, "icons": []}
    assert saved["1"]["icons"] == ["b", "custom:1"]
    assert saved["3"]["icons"] == ["d"]
    assert gate.jobs == ["reaction-fit", "reaction-rank", "reaction-rank"]
