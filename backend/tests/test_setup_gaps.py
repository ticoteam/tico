"""Setup gaps (backend/setup_gaps.py): which areas wait on a person, which bot asks for each, and the `setup` change
that tells a page to read again.
Ana owns Acme, Ben is an admin, Cara a member (the base fixture); its company bots (ops, cpo...) fill the org."""

from backend.tests.helpers.api import get

BUILT_INS = (
    ("librarian", "Librarian"),
    ("strategy-owner", "Strategy Owner"),
    ("botops", "Agent Ops"),
    ("tools-owner", "Tools Owner"),
)
NOW = "2026-11-16T00:00:00Z"


def built_ins(api):
    """The built-ins every new company gets at setup (the base fixture skips setup)."""
    with api.app.state.store.transaction() as c:
        for slug, name in BUILT_INS:
            c.execute("INSERT INTO bots(id,slug,display_name,state) VALUES(?,?,?,'active')", (slug, slug, name))


def gaps(api, token="ana-test"):
    return {g["area"]: g for g in get(api, "setup/gaps", token)["areas"]}


def needing(api, token="ana-test"):
    return [a for a, g in gaps(api, token).items() if g["needs"]]


def setup_rings(api):
    with api.app.state.store.read() as c:
        return [r[0] for r in c.execute("SELECT kind FROM changes WHERE topic='setup' ORDER BY seq")]


def test_each_area_needs_the_person_until_it_is_filled_and_names_the_bot_that_asks(api):
    built_ins(api)
    found = gaps(api)
    assert list(found) == ["strategy", "goals", "org", "tools", "budget"]
    assert {a: (g["bot"] or {}).get("id") for a, g in found.items()} == {
        "strategy": "bot:strategy-owner",
        "goals": "bot:strategy-owner",
        "org": "bot:botops",
        "tools": "bot:tools-owner",
        "budget": "bot:botops",
    }
    assert found["tools"]["href"] == "#/tools" and found["goals"]["bot"]["name"] == "Strategy Owner"
    assert needing(api) == ["strategy", "goals", "tools", "budget"]  # the fixture's own bots fill the org
    store = api.app.state.store
    with store.transaction() as c:
        c.execute("UPDATE bots SET state='archived' WHERE slug NOT IN (?,?,?,?)", tuple(s for s, _ in BUILT_INS))
    assert "org" in needing(api)
    with store.transaction() as c:  # each area filled, the way its own writes fill it
        c.execute("UPDATE bots SET state='active' WHERE slug='ops'")
        c.execute(
            "INSERT INTO goals(id,title,owner_id,created_at,created_by_id,updated_at) VALUES('g1','Grow','human:ana',?,?,?)",
            (NOW, "human:ana", NOW),
        )
        c.execute(
            "INSERT INTO tools(id,name,created_by,created_at,updated_at) VALUES('stripe','Stripe','human:ana',?,?)",
            (NOW, NOW),
        )
        c.execute(
            "INSERT INTO budget_nodes(id,scope,period,amount_nano,created_at,updated_at) "
            "VALUES('b1','company','monthly',100000000000,?,?)",
            (NOW, NOW),
        )
    assert needing(api) == ["strategy"]
    with store.transaction() as c:  # a strategy needs its summary and a brand, draft or published
        if not c.execute("SELECT 1 FROM strategy_versions").fetchone():
            c.execute("INSERT INTO strategy_versions(id,status) VALUES('s1','draft')")
        c.execute("UPDATE strategy_versions SET summary='Clean offices, booked in a minute'")
        c.execute("INSERT INTO brand_drafts(id,body) VALUES(1,'{\"voice\": \"\"}')")
    assert needing(api) == ["strategy"]
    with store.transaction() as c:
        c.execute("""UPDATE brand_drafts SET body='{"voice": "Plain and warm"}'""")
    assert needing(api) == []


def test_only_the_owner_an_admin_or_a_bot_is_waited_on(api):
    built_ins(api)
    assert "goals" in needing(api, "ben-test")
    assert needing(api, "cara-test") == []
    assert (
        gaps(api, "cara-test")["goals"]["bot"]["id"] == "bot:strategy-owner"
    )  # where it is, never that it waits on them


def test_a_write_that_closes_a_gap_rings_setup_once(api):
    built_ins(api)
    before = setup_rings(api)
    with api.app.state.store.transaction() as c:
        for n in (1, 2):
            c.execute(
                "INSERT INTO goals(id,title,owner_id,created_at,created_by_id,updated_at) VALUES(?,?,?,?,?,?)",
                (f"g{n}", f"Goal {n}", "human:ana", NOW, "human:ana", NOW),
            )
    assert setup_rings(api)[len(before) :] == ["goals"]  # the first goal only
    assert "goals" not in needing(api)
