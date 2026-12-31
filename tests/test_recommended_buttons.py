"""Exercise the real keyboard and page callbacks against a synthetic catalog."""

from copy import deepcopy
from types import SimpleNamespace

import pytest

from app import album, card_actions, reactions
from app.store import Conflict


def catalog(size):
    special = [
        {"id": f"custom:{i}", "number": i, "alt": "🔥"} for i in range(1, 7)
    ]
    entries = [*reversed(special), *({"id": chr(0x1F600 + i)} for i in range(size - 6))]
    store = SimpleNamespace(get=lambda key, default: entries if key == "reaction_icons" else default)
    return store, reactions.catalog_ids(store)


@pytest.mark.parametrize("size", [6, 26, 27, 29, 30, 31, 52, 53, 101])
def test_recommendations_across_pages(size):
    store, icons = catalog(size)
    picked = ["custom:1", icons[-1]]
    choice = {"origin": "manual", "icons": picked, "top3": ["custom:6", icons[-1]]}
    payload = {"choice": choice, "edit_rev": 4, "palette": True}
    original = deepcopy(choice)
    pages = album.reaction_pages(icons, choice["top3"])
    other = []
    for index, page in enumerate(pages):
        assert page[0] == choice["top3"]
        assert all(len(row) <= 5 for row in page)
        assert sum(map(len, page[1:])) <= 25
        other.extend(v for row in page[1:] for v in row)
        card_actions.react(store, payload, f"rxpage{index}", "4")
        mark = album.publication_buttons(album.keyboard("test"), "test", payload, icons, True)
        rows = mark.inline_keyboard
        assert [b.text for b in rows[2]] == ["🔥 №6", "✓ " + album.reaction_caption(icons[-1], icons)]
        assert rows[2][0].callback_data == reactions.token("custom:6") + "+:test:4"
        assert rows[2][1].callback_data == reactions.token(icons[-1]) + "-:test:4"
        assert len({b.callback_data for row in rows for b in row}) == sum(map(len, rows))
        assert all(len(b.callback_data.encode()) <= 64 for row in rows for b in row)
        assert payload["choice"] == original
    assert other == [v for v in [*reversed(icons[:6]), *icons[6:]] if v not in choice["top3"]]
    with pytest.raises(Conflict):
        card_actions.react(store, payload, f"rxpage{len(pages)}", "4")


def test_filter_missing_and_duplicate_ids_and_keep_legacy_pinning():
    _, icons = catalog(12)
    top = ["gone", "custom:3", "custom:3", icons[-1], "custom:5", icons[6]]
    page = album.reaction_pages(icons, top)[0]
    assert page[0] == ["custom:3", icons[-1], "custom:5"]
    assert sorted(v for row in page for v in row) == sorted(icons)
    assert album.reaction_pages(icons, ["gone"]) == album.reaction_pages(icons)
    assert album.reaction_pages(icons)[0][0] == [f"custom:{i}" for i in range(1, 6)]
    assert album.reaction_pages(["🔥"], ["🔥"]) == [[["🔥"]]]
