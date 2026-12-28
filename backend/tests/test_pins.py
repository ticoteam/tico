"""An agent's sidebar pins (backend/pins.py): the pinning rule (a bot pins only its own pages to its own sidebar, a
person who manages the bot pins there); pinning a page widens nobody's read; the retired places are no place; pages as
bot sidebar widgets; and Tico's retired built-in cards are refused and gone."""

from pathlib import Path

import pytest

from backend.tests.helpers.api import get, headers, post, put, restrict, setup_attempt  # noqa: F401
from backend.tests.helpers.pins import delete, legacy_pin, page, patch, place, task


@pytest.mark.parametrize("retired", ["dashboard", "growth", "team:product", "task:t1", "person:me", "person:ana"])
def test_the_retired_places_are_no_place(api, retired):
    """Only an agent's sidebar is a place: the Dashboard, Growth, team, task and Company places are gone, read or
    written, and a pin left at one in the database is no pin."""
    get(api, "places/" + retired, expected=404)
    post(api, "pins", {"place": retired, "item": "page:" + page(api, "ops")}, expected=404)
    post(api, "places/" + retired + "/order", {"ids": []}, expected=404)
    assert api.put("/api/v2/places/" + retired, json={}, headers=headers()).status_code == 405
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO pins(id,place,item,position,size,made_by,created_at) "
            "VALUES('old-pin',?,'page:x',0,'medium','human:ana','2026-01-01')",
            (retired,),
        )
    patch(api, "pins/old-pin", {"size": "large"}, expected=404)
    delete(api, "pins/old-pin", expected=404)


def test_pinning_a_page_to_a_sidebar_widens_nobodys_read_and_is_in_its_activity(api):
    """A page Ana pins to a sidebar Cara reads stays Ana's: Cara neither sees it there nor reads it anywhere, a
    private task's page included, and old pins at the retired Dashboard or team places widen nothing either."""
    fid = page(api, "inbox", "Mail volume")
    secret = page(api, "ops", "Private numbers", task=task(api, "bot:ops", "Private", private=True))
    for item in (fid, secret):
        post(api, "pins", {"place": "bot:ops", "item": "page:" + item})
    assert [p["page"]["file_id"] for p in place(api, "bot:ops")["pins"]] == [fid, secret]
    assert place(api, "bot:ops", "cara-test")["pins"] == []
    for item in (fid, secret):
        get(api, f"files/{item}/activity", "cara-test", expected=404)
    with api.app.state.store.transaction() as c:
        for old in ("dashboard", "growth", "team:everyone"):
            c.execute(
                "INSERT INTO pins(id,place,item,position,size,made_by,created_at) "
                "VALUES(?,?,?,0,'medium','human:ana','2026-01-01')",
                ("old-" + old, old, "page:" + fid),
            )
    get(api, f"files/{fid}/activity", "cara-test", expected=404)
    assert fid not in str(get(api, "pages", "cara-test"))
    pin = next(p for p in place(api, "bot:ops")["pins"] if p["item"] == "page:" + fid)
    delete(api, "pins/" + pin["id"])
    with api.app.state.store.read() as c:
        assert [
            r[0] for r in c.execute("SELECT action FROM bot_file_activity WHERE file_id=? ORDER BY id", (fid,))
        ] == ["pinned", "unpinned"]


def test_the_pinning_rule(api):
    own, other = page(api, "ops", "Ops page"), page(api, "cpo", "Product page")
    _, _, attempt = setup_attempt(api, "ops")
    bot = attempt["token"]
    post(api, "pins", {"place": "bot:cpo", "item": "page:" + own}, bot, expected=403)
    post(api, "pins", {"place": "bot:ops", "item": "page:" + other}, bot, expected=404)  # not its own
    post(api, "pins", {"place": "bot:ops", "item": "page:" + own}, bot)
    assert [w["id"] for w in get(api, "bots/ops/task-tabs")["widgets"]] == [
        "updates",
        "tasks",
        "files",
        "tools",
        "page:" + own,
    ]
    # A person who manages the bot pins another bot's page there.
    post(api, "pins", {"place": "bot:ops", "item": "page:" + other})
    post(api, "pins", {"place": "bot:ops", "item": "page:" + other}, expected=409)
    # A member arranges no bot they do not manage.
    post(api, "pins", {"place": "bot:ops", "item": "page:" + own}, "cara-test", expected=403)


def test_sidebar_pages_follow_the_saved_widgets(api):
    mail, ops = page(api, "inbox", "Mail volume"), page(api, "ops", "Ops page")
    widgets = [
        {"id": "page:" + ops},
        {"id": "page:" + mail},
        {"id": "tasks", "hidden": True},
        {"id": "updates", "hidden": True},
        {"id": "files", "hidden": True},
        {"id": "tools", "hidden": True},
    ]
    saved = put(api, "bots/ops/task-tabs", {"widgets": widgets})
    assert [w["id"] for w in saved["widgets"]] == [w["id"] for w in widgets]  # a sidebar all of pages
    assert [p["item"] for p in place(api, "bot:ops")["pins"]] == ["page:" + ops, "page:" + mail]
    # Cara reads ops but not the inbox's page: it is not on her sidebar, and her save keeps it.
    seen = get(api, "bots/ops/task-tabs", "cara-test")
    assert [w["id"] for w in seen["widgets"]] == ["page:" + ops, "tasks", "updates", "files", "tools"]
    assert mail not in str(place(api, "bot:ops", "cara-test"))
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_config SET owner_id='cara' WHERE bot='ops'")
    put(api, "bots/ops/task-tabs", {"widgets": [{"id": "tasks"}]}, "cara-test")
    assert [p["item"] for p in place(api, "bot:ops")["pins"]] == ["page:" + mail]
    # The Assistant's sidebar is each person's own: no pages there.
    put(api, "bots/assistant/task-tabs", {"widgets": [{"id": "page:" + ops}]}, expected=422)
    # A card is no widget any more.
    put(api, "bots/ops/task-tabs", {"widgets": [{"id": "card:c1"}]}, expected=422)


def test_a_runner_reads_no_sidebar_and_one_who_only_sees_the_bot_gets_its_defaults(api):
    """GET /bots/{bot}/task-tabs guards as GET /bots/{bot} does: a runner's credential is refused, and one who may see
    the bot but not read it gets the default built-ins, none of its saved pages."""
    from backend.tests.helpers.api import runner

    ops = page(api, "ops", "Ops page")
    put(api, "bots/ops/task-tabs", {"widgets": [{"id": "page:" + ops}]})
    get(api, "bots/ops/task-tabs", runner(api)["token"], expected=403)
    with api.app.state.store.transaction() as c:
        restrict(c, "ops", see={"people": ["ana", "cara"]}, read={"people": ["ana"]}, write={"people": ["ana"]})
    seen = get(api, "bots/ops/task-tabs", "cara-test")
    assert [w["id"] for w in seen["widgets"]] == ["updates", "tasks", "files", "tools"]
    assert (seen["saved"], seen["can_edit"]) == (False, False)
    mine = get(api, "bots/ops/task-tabs")
    assert [w["id"] for w in mine["widgets"]] == ["page:" + ops, "updates", "tasks", "files", "tools"]


def test_the_sidebar_layout_reads_its_pages_rows_and_access_only(api, monkeypatch):
    """GET /bots/{bot}/task-tabs checks its pinned pages may be read; it never reads them in full (their versions,
    links), which only the place's own read draws."""
    from backend import pages, pins

    ops = page(api, "ops", "Ops page")
    full, calls = pages.prime_views, []
    monkeypatch.setattr(pages, "prime_views", lambda c, rows: calls.append(len(rows)) or full(c, rows))
    real = pins.prime_pins
    primed = []
    monkeypatch.setattr(pins, "prime_pins", lambda ctx, pins, **kw: primed.append(pins) or real(ctx, pins, **kw))
    get(api, "bots/ops/task-tabs")
    assert primed == []  # nothing pinned, nothing to read
    put(api, "bots/ops/task-tabs", {"widgets": [{"id": "page:" + ops}]})
    assert [w["id"] for w in get(api, "bots/ops/task-tabs")["widgets"]][0] == "page:" + ops
    assert primed and all(pins == [{"item": "page:" + ops}] for pins in primed) and calls == []


def test_a_pinned_pages_version_is_declared_but_optional():
    """A page whose full read is not drawn (page_brief) has no version; the contract must not require one."""
    from backend.api_schemas._base import SCHEMAS
    import backend.api_schemas.pins  # noqa: F401

    page = SCHEMAS["Place"]["properties"]["pins"]["items"]["properties"]["page"]
    assert "version" in page["properties"] and "version" not in page["required"]


def widgets_of(token="ana-test"):
    return lambda api: [(w["id"], w["hidden"]) for w in get(api, "bots/ops/task-tabs", token)["widgets"]]


def test_an_agent_hides_and_moves_its_built_in_sections_with_tico_pin_update(api):
    from backend.tests.helpers.settings_assistant import mcp

    _, _, attempt = setup_attempt(api, "ops")
    bot = attempt["token"]
    assert mcp(api, "tico_pin_update", {"pin": "files", "position": 0}, bot)[0] is False
    assert mcp(api, "tico_pin_update", {"pin": "updates", "hidden": True}, bot)[0] is False
    assert widgets_of()(api) == [("files", False), ("updates", True), ("tasks", False), ("tools", False)]
    assert mcp(api, "tico_pin_update", {"pin": "updates", "place": "bot:ops", "hidden": False}, bot)[0] is False
    assert not get(api, "bots/ops/task-tabs")["widgets"][1]["hidden"]
    # Another agent's sidebar is not its to arrange.
    assert mcp(api, "tico_pin_update", {"pin": "tasks", "place": "bot:cpo", "hidden": True}, bot)[0] is True


def test_a_built_in_hidden_while_a_pin_is_saved_loses_neither(api):
    """The hide is one write on the server: a page pinned between the tool's start and its write stays."""
    from backend.tests.helpers.settings_assistant import mcp

    _, _, attempt = setup_attempt(api, "ops")
    fid = page(api, "ops", "Ops page")
    meanwhile = []

    class Racing:
        """The test app, with another writer's pin landing just before the tool's first write."""

        def request(self, method, path, **kw):
            if method != "GET" and not meanwhile:
                post(api, "pins", {"place": "bot:ops", "item": "page:" + fid})
                meanwhile.append("page:" + fid)
            return api.request(method, path, **kw)

    refused, _ = mcp(
        Racing(), "tico_pin_update", {"pin": "files", "place": "bot:ops", "hidden": True}, attempt["token"]
    )
    sidebar = get(api, "bots/ops/task-tabs")
    assert refused is False and meanwhile
    assert [(w["id"], w["hidden"]) for w in sidebar["widgets"]] == [
        ("updates", False),
        ("tasks", False),
        ("files", True),
        ("tools", False),
        (meanwhile[0], False),
    ]


def listed(api, bot):
    """The agent's own read of its sidebar's pins: each item at the position it is listed at."""
    from backend.tests.helpers.settings_assistant import mcp

    return {p["item"]: p["position"] for p in mcp(api, "tico_pin_list", {"place": "bot:ops"}, bot)[1]["pins"]}


def test_a_position_on_an_agents_sidebar_counts_its_built_ins(api):
    """A page pinned at 0, or a pin moved to 0, is drawn first, above Updates, as the skill says."""
    from backend.tests.helpers.settings_assistant import mcp

    _, _, attempt = setup_attempt(api, "ops")
    bot = attempt["token"]
    one, two = "page:" + page(api, "ops", "First"), "page:" + page(api, "ops", "Second")
    refused, added = mcp(api, "tico_pin_add", {"place": "bot:ops", "item": one, "position": 0}, bot)
    assert refused is False, added
    refused, later = mcp(api, "tico_pin_add", {"place": "bot:ops", "item": two}, bot)
    assert refused is False, later
    assert [w for w, _ in widgets_of()(api)] == [one, "updates", "tasks", "files", "tools", two]
    # Listed at the position it is drawn at, built-ins counted: moved there, it stays.
    assert listed(api, bot) == {one: 0, two: 5}
    pins = {p["item"]: p["id"] for p in place(api, "bot:ops")["pins"]}
    assert mcp(api, "tico_pin_update", {"pin": pins[two], "position": 5}, bot)[0] is False
    assert [w for w, _ in widgets_of()(api)][-1] == two
    # The last spot on a full sidebar, below its 60 pins and 4 built-ins, is one a pin may be moved to.
    moved = api.request("PATCH", "/api/v2/pins/" + pins[one], json={"position": 63}, headers=headers(bot))
    assert moved.status_code == 200, moved.text
    assert [w for w, _ in widgets_of()(api)][-1] == one
    assert mcp(api, "tico_pin_update", {"pin": pins[one], "position": 0}, bot)[0] is False
    assert mcp(api, "tico_pin_update", {"pin": pins[two], "position": 0}, bot)[0] is False
    assert [w for w, _ in widgets_of()(api)] == [two, one, "updates", "tasks", "files", "tools"]
    assert [p["item"] for p in place(api, "bot:ops")["pins"]] == [two, one]


def unread_by_the_agent(monkeypatch, hidden):
    """The agent may not read the page `hidden`; everyone else reads as before."""
    from backend import files as F

    visible = F.file_visible

    def check(c, auth, who, row, cache):
        return visible(c, auth, who, row, cache) and (who.role != "bot" or row["id"] != hidden)

    monkeypatch.setattr(F, "file_visible", check)


def test_a_page_its_reader_may_not_read_moves_no_position_on_an_agents_sidebar(api, monkeypatch):
    """Positions count only what the reader may know is there: a page they may not read leaves no gap, and a pin they
    move to where it is listed, or away and back, keeps that page where it was among the rest."""
    from backend.tests.helpers.settings_assistant import mcp

    _, _, attempt = setup_attempt(api, "ops")
    bot = attempt["token"]
    mine = "page:" + page(api, "ops", "Ops page")
    put(api, "bots/ops/task-tabs", {"widgets": [{"id": w} for w in ("updates", "tasks", "files", mine)]})
    assert listed(api, bot) == {mine: 3}
    hidden = page(api, "ops", "Not for the agent")
    unread_by_the_agent(monkeypatch, hidden)
    saved = ["updates", "page:" + hidden, "tasks", "files", mine, "tools"]
    put(api, "bots/ops/task-tabs", {"widgets": [{"id": w} for w in saved]})
    assert listed(api, bot) == {mine: 3}
    pin = next(p["id"] for p in place(api, "bot:ops")["pins"] if p["item"] == mine)
    for position in (3, 1, 3, 0, 3):
        assert mcp(api, "tico_pin_update", {"pin": pin, "position": position}, bot)[0] is False
        assert listed(api, bot) == {mine: position}
    assert [w for w, _ in widgets_of()(api)] == saved


def test_a_pin_moved_to_where_its_reader_sees_it_stays_before_a_page_they_may_not_read(api, monkeypatch):
    """A page first, then a page its agent may not read: moved to 0, where the agent sees it, the first stays first."""
    from backend.tests.helpers.settings_assistant import mcp

    _, _, attempt = setup_attempt(api, "ops")
    bot = attempt["token"]
    mine, hidden = "page:" + page(api, "ops", "Ops page"), page(api, "ops", "Not for the agent")
    unread_by_the_agent(monkeypatch, hidden)
    saved = [mine, "page:" + hidden, "updates", "tasks", "files", "tools"]
    put(api, "bots/ops/task-tabs", {"widgets": [{"id": w} for w in saved]})
    pin = next(p["id"] for p in place(api, "bot:ops")["pins"] if p["item"] == mine)
    assert mcp(api, "tico_pin_update", {"pin": pin, "position": 0}, bot)[0] is False
    assert [w for w, _ in widgets_of()(api)] == saved


def test_the_last_pin_on_the_fullest_sidebar_a_layout_saves_moves_to_where_it_is_listed(api):
    """Every position listed is one a pin may be moved to: the full-layout save holds no more widgets than that."""
    from backend.models import SIDEBAR_ITEMS, SIDEBAR_WIDGETS

    built_ins = ["updates", "tasks", "files", "tools"]
    made = ["page:" + page(api, "ops", f"Page {k}") for k in range(SIDEBAR_WIDGETS)]
    pages, more = made[4:], made[:4]
    full = built_ins + pages
    put(api, "bots/ops/task-tabs", {"widgets": [{"id": w} for w in full]})
    last = place(api, "bot:ops")["pins"][-1]
    assert (last["item"], last["position"]) == (pages[-1], SIDEBAR_WIDGETS - 1)
    patch(api, "pins/" + last["id"], {"position": last["position"]})
    assert [w for w, _ in widgets_of()(api)] == full
    # Built-ins left out of a save come back after it: a layout that would run past the furthest position is refused.
    put(api, "bots/ops/task-tabs", {"widgets": [{"id": w} for w in more + pages]}, expected=422)
    assert [w for w, _ in widgets_of()(api)] == full
    # A layout saved before the Tools widget, as full as it could be then, still saves: Tools joins it, last.
    old = ["updates", "tasks", "files"] + made[: SIDEBAR_ITEMS + 1]  # 64, its most then
    put(api, "bots/ops/task-tabs", {"widgets": [{"id": w} for w in old]})
    assert [w for w, _ in widgets_of()(api)] == old + ["tools"]


def test_an_open_agent_page_hears_that_its_sidebar_changed(api):
    """A change to an agent's sidebar is a `bots` event naming it (`sidebar`: its slug), to whoever may see the agent,
    so its open page reads the sidebar again."""
    from backend import events as E
    from backend.auth import Identity
    from backend.tests.helpers.settings_assistant import mcp

    store = api.app.state.store
    with store.read() as c:
        cursor = E.latest(c)
    _, _, attempt = setup_attempt(api, "ops")
    assert mcp(api, "tico_pin_update", {"pin": "files", "hidden": True}, attempt["token"])[0] is False

    def heard(person):
        with store.read() as c:
            events, _, _, _ = E.read(
                c,
                api.app.state.auth,
                Identity(f"human:{person}", "human", f"{person}@acme.example"),
                cursor,
                topics=("bots",),
                task_views=lambda rows, c, who, visible_sql="1": [],
                task_view=None,
            )
        return [d.get("sidebar") for _, topic, d in events if topic == "bots" and d.get("sidebar")]

    assert heard("cara") == ["ops"]
    with store.transaction() as c:
        restrict(c, "ops", people=["ana"])
    assert heard("cara") == []


def test_a_card_is_no_item_and_its_routes_are_gone(api):
    """Tico's built-in cards are retired: a card is refused as a pin, and /api/v2/cards answers nothing."""
    post(api, "pins", {"place": "bot:ops", "item": "card:c1"}, expected=422)
    post(api, "pins", {"place": "bot:ops", "item": "page:"}, expected=422)
    assert api.get("/api/v2/cards", headers=headers()).status_code == 404
    made = api.post("/api/v2/cards", json={"template": "tasks_by_status"}, headers=headers())
    assert made.status_code in (404, 405), made.text


def test_the_migration_takes_the_cards_their_pins_and_their_widgets(api):
    """backend/migrations/*_remove_cards.sql: every card, every card pin (on a sidebar or at a retired place) and every
    card widget saved with a sidebar goes; the pages and built-ins around them stay, in their order."""
    from backend.store import H

    fid = page(api, "ops", "Ops page")
    put(api, "bots/ops/task-tabs", {"widgets": [{"id": "page:" + fid}, {"id": "tasks", "hidden": True}]})
    widgets = '[{"id":"card:c1","hidden":false,"height":null},{"id":"page:%s","hidden":false,"height":null},' % fid
    widgets += '{"id":"tasks","hidden":true,"height":null},{"id":"card:c2","hidden":false,"height":120}]'
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO cards(id,template,settings,title,made_by_id,created_at,updated_at,updated_by_id) "
            "VALUES('c1','tasks_by_status','{}','','human:ana',?,?,'human:ana')",
            (H.now(), H.now()),
        )
        c.execute("UPDATE bot_task_tabs SET widgets=? WHERE bot='ops' AND viewer=''", (widgets,))
    legacy_pin(api, "bot:ops", "card:c1")
    legacy_pin(api, "dashboard", "card:c2")
    (migration,) = (Path(__file__).resolve().parents[1] / "migrations").glob("*_remove_cards.sql")
    with api.app.state.store.transaction() as c:
        sql = "\n".join(line for line in migration.read_text().splitlines() if not line.startswith("--"))
        for statement in filter(str.strip, sql.split(";")):
            c.execute(statement)
        assert c.execute("SELECT count(*) FROM cards").fetchone()[0] == 0
        assert [r[0] for r in c.execute("SELECT item FROM pins ORDER BY item")] == ["page:" + fid]
    assert [(w["id"], w["hidden"]) for w in get(api, "bots/ops/task-tabs")["widgets"]] == [
        ("page:" + fid, False),
        ("tasks", True),
        ("updates", False),
        ("files", False),
        ("tools", False),
    ]
