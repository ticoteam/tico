"""Tests for canonical backend/org_chain.py and file_library.py private sidebar pin filtering."""

from backend import auth as hub_auth
from backend import goals, leaving, org_chain, people, task_caps
from backend.tests.helpers.api import get, headers, post, put


def test_org_chain_walk_ancestors_is_above_and_subtree(api):
    """Canonical org_chain agrees with people.manages, goals.above, auth.above, leaving.above, and handles cycles."""
    # Cycle-safe walk
    cyc = {"a": "b", "b": "a"}
    assert org_chain.walk("a", lambda k: cyc.get(k, "")) == ["b"]
    assert org_chain.bot_above({"child": "mid", "mid": "top"}, "top", "child") is True
    assert org_chain.bot_above({"child": "mid", "mid": "top"}, "child", "top") is False
    assert hub_auth.above({"child": "mid", "mid": "top"}, "top", "child") is True

    # person_chain / leaving.above
    ppl = [{"id": "ana", "reports_to": ""}, {"id": "ben", "reports_to": "ana"}, {"id": "cara", "reports_to": "ben"}]
    assert org_chain.person_chain(ppl, "cara") == {"ben", "ana", ""}
    assert leaving.above(ppl, "cara") == {"ben", "ana", ""}

    # Multi-hop roster + bots + group step-through
    roster = {
        "people": [
            {"id": "ana", "name": "Ana", "reports_to": "", "hidden": False},
            {"id": "ben", "name": "Ben", "reports_to": "ana", "hidden": False},
            {"id": "cara", "name": "Cara", "reports_to": "ben", "hidden": False},
            {"id": "left", "name": "Left", "reports_to": "ben", "hidden": True},
        ],
        "org_groups": {"eng": {"id": "eng", "name": "Eng", "reports_to": "ben", "lead": "ben"}},
    }
    entries = {
        "ops": {"reports_to": "human:ben", "team": "eng"},
        "sub-bot": {"reports_to": "ops", "team": "eng"},
    }
    assert org_chain.ancestors("bot:sub-bot", roster, entries, bare_people=True) == [
        "bot:ops",
        "human:ben",
        "human:ana",
    ]
    assert goals.above("bot:sub-bot", roster, entries, bare_people=True) == ["bot:ops", "human:ben", "human:ana"]
    assert people.manages("ana", "bot", "sub-bot", roster, entries, bare_people=True) is True
    assert people.manages("cara", "bot", "sub-bot", roster, entries, bare_people=True) is False

    with api.app.state.store.read() as c:
        assert org_chain.is_above(c, "human:ana", "bot:sub-bot", roster=roster, entries=entries, archived=()) is True
        assert org_chain.is_above(c, "human:cara", "bot:sub-bot", roster=roster, entries=entries, archived=()) is False
        assert org_chain.subtree(c, "human:ben", roster=roster, entries=entries, archived=()) == {
            "human:cara",
            "bot:ops",
            "bot:sub-bot",
        }
        # task_caps.above delegates to org_chain cleanly
        assert isinstance(task_caps.above(c, "bot:ops"), list)


def test_file_library_hides_private_bot_sidebar_pins_and_pinned_filter(api):
    """GET /api/v2/files never leaks private bot sidebar IDs in `pins` or matches them under `pinned=true`."""
    # Make `finance` bot private (readable only by ana, not cara), while `ops` stays open.
    rev = get(api, "bots/finance/access")["revision"]
    put(
        api,
        "bots/finance/access",
        {
            "see": {"people": ["ana"]},
            "read": {"people": ["ana"]},
            "write": {"people": ["ana"]},
            "revision": rev,
        },
    )
    # Create an open page and pin it ONLY to `bot:finance`'s private sidebar.
    page = post(
        api,
        "pages",
        {"name": "shared-guide.html", "text": "<p>Open page</p>"},
    )["page"]
    fid = page["file_id"]
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO pins(id, place, item, position, size, made_by, created_at) "
            "VALUES ('pin-priv-1', 'bot:finance', ?, 0, 'card', 'human:ana', '2026-01-01T00:00:00Z')",
            ("page:" + fid,),
        )

    # Ana can read bot:finance, so she sees the pin and pinned=true returns the page.
    ana_all = get(api, "files?kind=page", "ana-test")["files"]
    ana_row = next(f for f in ana_all if f["id"] == fid)
    assert ana_row["pins"] == ["bot:finance"]
    ana_pinned = get(api, "files?kind=page&pinned=true", "ana-test")["files"]
    assert any(f["id"] == fid for f in ana_pinned)

    # Cara can read the open page, but CANNOT read bot:finance -> pins must hide bot:finance and pinned=true must omit it.
    cara_all = get(api, "files?kind=page", "cara-test")["files"]
    cara_row = next(f for f in cara_all if f["id"] == fid)
    assert cara_row["pins"] == []
    cara_pinned = get(api, "files?kind=page&pinned=true", "cara-test")["files"]
    assert all(f["id"] != fid for f in cara_pinned)
    assert headers("cara-test")
