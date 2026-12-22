"""Tests for canonical backend/org_chain.py and file_library.py private sidebar pin filtering."""

import pytest

from backend import auth as hub_auth
from backend import goals, groups, leaving, org_chain, people, task_caps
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
            {"id": "ben", "name": "Ben", "reports_to": "ana", "hidden": False, "team": "eng"},
            {"id": "cara", "name": "Cara", "reports_to": "ben", "hidden": False, "team": "eng"},
            {"id": "left", "name": "Left", "reports_to": "ben", "hidden": True},
        ],
        "org_groups": {
            "eng": {"id": "eng", "name": "Eng", "reports_to": "ana", "lead": "person:ben"},
            "sub": {"id": "sub", "name": "Sub", "reports_to": "", "lead": "", "parent": "eng"},
            "botgrp": {"id": "botgrp", "name": "BotGrp", "reports_to": "ana", "lead": "bot:ops"},
        },
    }
    entries = {
        "ops": {"reports_to": "human:ben", "team": "botgrp"},
        "sub-bot": {"reports_to": "ops", "team": "eng"},
        "eng-bot": {"reports_to": "human:ana", "team": "eng"},
        "bot-led": {"reports_to": "human:ana", "team": "botgrp"},
    }
    assert org_chain.ancestors("bot:sub-bot", roster, entries, bare_people=True) == [
        "bot:ops",
        "human:ben",
        "human:ana",
    ]
    # use_group_lead normalizes `person:<id>` and `bot:<id>` group leads and steps through parent groups.
    assert org_chain.ancestors("bot:eng-bot", roster, entries, bare_people=True, use_group_lead=True) == [
        "human:ben",
        "human:ana",
    ]
    assert org_chain.ancestors("bot:bot-led", roster, entries, bare_people=True, use_group_lead=True) == [
        "bot:ops",
        "human:ben",
        "human:ana",
    ]
    assert org_chain._group_parent("sub", roster, entries, use_group_lead=True) == "g:eng"
    assert org_chain._group_parent("eng", roster, entries, use_group_lead=True) == "p:ben"
    assert org_chain.ancestors("group:unknown", roster, entries) == []
    assert goals.above("bot:sub-bot", roster, entries, bare_people=True) == ["bot:ops", "human:ben", "human:ana"]
    assert people.manages("ana", "bot", "sub-bot", roster, entries, bare_people=True) is True
    assert people.manages("cara", "bot", "sub-bot", roster, entries, bare_people=True) is False

    with api.app.state.store.read() as c:
        assert org_chain.is_above(c, "human:ana", "human:ana") is False
        assert org_chain.is_above(c, "human:ana", "bot:sub-bot", roster=roster, entries=entries, archived=()) is True
        assert org_chain.is_above(c, "human:cara", "bot:sub-bot", roster=roster, entries=entries, archived=()) is False
        assert org_chain.subtree(c, "human:ben", roster=roster, entries=entries, archived=()) == {
            "human:cara",
            "bot:ops",
            "bot:sub-bot",
        }
        # DB-backed defaults work without pre-loaded roster/entries.
        assert isinstance(org_chain.is_above(c, "human:ana", "bot:ops"), bool)
        assert isinstance(org_chain.subtree(c, "human:ana"), set)
        assert task_caps.above(c, "bot:ops") == ["human:ana"]
        # automation_access.Chart.above delegates to org_chain.walk cleanly.
        from backend import automation_access

        chart = automation_access.Chart(c)
        assert chart.above("b:ops") == ["p:ana"]


def test_the_chart_is_walked_once_a_snapshot_and_a_changed_manager_shows_in_the_next(api, monkeypatch):
    store = api.app.state.store

    def below(c):
        roster, configs, gone = groups._roster(c), groups._configs(c), groups._archived(c)
        active = ["human:" + p["id"] for p in roster["people"] if not p.get("hidden")]
        active += ["bot:" + slug for slug in configs if slug not in gone]
        return {
            who: {one for one in active if who in org_chain.ancestors(one, roster, configs, gone, bare_people=True)}
            for who in active
        }

    walked = []
    step = people.org_parent
    monkeypatch.setattr(people, "org_parent", lambda kind, one, *a: walked.append((kind, one)) or step(kind, one, *a))
    with store.read_transaction() as c:
        found = {who: org_chain.subtree(c, who) for who in ("human:ana", "human:ben", "human:cara", "bot:ops")}
        assert walked and len(walked) == len(set(walked)), "each person and bot is stepped from once"
        assert found["human:ana"] and found == {who: below(c)[who] for who in found}
        assert groups._configs(c) is groups._configs(c)
        with pytest.raises(TypeError):
            groups._configs(c)["ops"]["reports_to"] = "human:cara"  # every later request reads the same one
        before = groups._configs(c)["ops"]["reports_to"]

    with store.transaction() as c:
        c.execute("UPDATE bot_config SET reports_to='human:cara' WHERE bot='ops'")
        assert groups._configs(c)["ops"]["reports_to"] == "human:cara"
    assert before != "human:cara"
    with store.read_transaction() as c:
        assert groups._configs(c)["ops"]["reports_to"] == "human:cara"
        assert "bot:ops" in org_chain.subtree(c, "human:cara")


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
        # Stale pin for a nonexistent bot must be excluded for everyone (matching cards.pinned_places).
        c.execute(
            "INSERT INTO pins(id, place, item, position, size, made_by, created_at) "
            "VALUES ('pin-ghost-1', 'bot:nonexistent-ghost', ?, 1, 'card', 'human:ana', '2026-01-01T00:00:00Z')",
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
