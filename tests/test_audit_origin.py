import json

import pytest

from app import publishing
from app.store import Conflict

from .test_selection_modes import add, setup


def test_mixed_auto_batch_preserves_audit_origin_and_return(tmp_path):
    s = setup(tmp_path)
    add(s, "video", [0.2], video=True)
    add(s, "photo", [0.9])
    s.flow.audit()
    s.review("video", 0, [1], ["-"])
    with s.db:
        assert s.finish_round(early=True)

    batch = publishing.batch(s, 10, auto=True)
    rows = {row["post"]: row for row in batch["rows"]}
    assert rows["video"]["round"] == 1 and "stamp" in rows["video"]
    assert "round" not in rows["photo"]
    assert publishing.release(s, 10, batch["tag"], auto=True) == 2
    offers = {row["post"]: row for row in (s.claim(), s.claim())}
    with s.db:
        for control, row in enumerate(offers.values(), start=1):
            s.db.execute(
                "UPDATE offers SET state='pending',control=? WHERE id=?", (control, row["id"])
            )
            assert s.vote(row["id"], control, True)
            publishing.cancel(s, row["id"])

    video = json.loads(offers["video"]["payload"])
    photo = json.loads(offers["photo"]["payload"])
    assert (video["origin"], video["version"]) == ("archive", "archive")
    assert (photo["origin"], photo["version"]) == ("auto", "cpu")
    with s.db:
        publishing.restore(s, offers["video"]["id"])
        with pytest.raises(Conflict):
            publishing.restore(s, offers["photo"]["id"])
    returned = publishing.batch(s, 10, auto=True)["rows"]
    assert [row["post"] for row in returned] == ["video"]
    assert returned[0]["ref"] == rows["video"]["ref"]
