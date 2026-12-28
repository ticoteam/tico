"""A manager's reports keep the order someone put them in on the team chart (backend/report_order.py): stored on the
server for every viewer, a new report goes last, and only someone who may put reports under that manager orders them."""

from backend.tests.helpers.api import get, headers, post, put, setup_attempt  # noqa: F401
from backend.tests.helpers.org_chart import revision, roster
from backend import bot_settings as BS


def slugs(api):
    """Bot id to slug: the order holds ids, these tests compare the slugs people see."""
    with api.app.state.store.read() as c:
        return {r["id"]: r["slug"] for r in c.execute("SELECT id,slug FROM bots")}


def order(api, manager, token="ana-test"):
    names = slugs(api)
    return [names.get(r["id"], r["id"]) for r in get(api, "org/order/" + manager, token=token)["reports"]]


def report_to(api, bot, boss, token="ana-test", expected=200):
    return post(
        api,
        f"bots/{bot}/definition",
        {"reports_to": boss, "expected_revision": revision(api, bot)},
        token=token,
        expected=expected,
    )


def chart(api):
    roster(
        api,
        [
            {"id": "ana", "email": "ana@acme.example", "name": "Ana", "primary_for": ["*"]},
            {"id": "ben", "email": "ben@acme.example", "name": "Ben", "reports_to": "ana"},
            {"id": "cara", "email": "cara@acme.example", "name": "Cara", "reports_to": "ana"},
        ],
    )
    for bot in ("ops", "finance", "doc-updater"):
        report_to(api, bot, "assistant")


def test_the_order_is_kept_for_everyone_and_a_new_report_goes_last(api):
    chart(api)
    assert order(api, "assistant") == ["doc-updater", "finance", "ops"]  # nobody placed them: by name
    put(api, "org/order/assistant", {"reports": ["ops", "doc-updater", "finance"]})
    assert order(api, "assistant") == order(api, "assistant", token="cara-test") == ["ops", "doc-updater", "finance"]
    places = {
        e["name"]: e.get("report_position") for e in api.get("/api/employees", headers=headers("cara-test")).json()
    }
    assert places["ops"] == 0 and places["finance"] == 2 and places["cpo"] is None
    # Naming two swaps just those two; the others keep their places.
    put(api, "org/order/assistant", {"reports": ["finance", "ops"]})
    assert order(api, "assistant") == ["finance", "doc-updater", "ops"]
    # A new report goes last, whatever its name; one that leaves and comes back is new again.
    report_to(api, "cpo", "assistant")
    assert order(api, "assistant") == ["finance", "doc-updater", "ops", "cpo"]
    report_to(api, "ops", "human:ben")
    report_to(api, "ops", "assistant")
    assert order(api, "assistant") == ["finance", "doc-updater", "cpo", "ops"]
    # Humans are ordered under a human the same way, and only direct reports can be named.
    put(api, "org/order/ana", {"reports": ["cara", "ben"]})
    assert order(api, "human:ana")[:2] == ["cara", "ben"]
    for wrong in (["nobody"], ["ben"], ["ops", "ops"]):
        put(api, "org/order/assistant", {"reports": wrong}, expected=422)
    get(api, "org/order/nobody", expected=404)
    # The private inbox cannot receive Finance. Its refusal preserves the saved order.
    refused = report_to(api, "finance", "inbox", expected=422)
    assert refused["error"]["code"] == "private_manager"
    assert order(api, "assistant") == ["finance", "doc-updater", "cpo", "ops"]
    get(api, "org/order/inbox", token="cara-test", expected=404)
    assert order(api, "inbox") == []


def test_only_someone_who_may_put_reports_there_orders_them(api):
    chart(api)
    put(api, "org/order/assistant", {"reports": ["ops", "finance", "doc-updater"]})
    # Cara is a member nothing reports up to: she sees the order and may not change it.
    view = get(api, "org/order/assistant", token="cara-test")
    assert view["can_order"] is False
    put(api, "org/order/assistant", {"reports": ["finance", "ops"]}, token="cara-test", expected=403)
    # Nor may she move a report onto another manager: nothing moves, and the order stays.
    report_to(api, "ops", "human:cara", token="cara-test", expected=403)
    assert order(api, "assistant") == ["ops", "finance", "doc-updater"]
    from backend.tests.helpers.api import restrict

    # The person who runs the COO may order its reports, though nothing reports up to him; Cara still may not.
    from backend.tests.helpers.api import as_member

    as_member(api, "ben@acme.example")
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_config SET owner_id='ben' WHERE bot='assistant'")
    put(api, "org/order/assistant", {"reports": ["finance", "ops"]}, token="ben-test")
    put(api, "org/order/assistant", {"reports": ["ops", "finance"]}, token="cara-test", expected=403)
    assert order(api, "assistant") == ["finance", "ops", "doc-updater"]
    # A report he may not see keeps its place when he orders the others.
    with api.app.state.store.transaction() as c:
        restrict(c, "ops", people=["ana"])
    assert order(api, "assistant", token="ben-test") == ["finance", "doc-updater"]
    put(api, "org/order/assistant", {"reports": ["doc-updater", "finance"]}, token="ben-test")
    assert order(api, "assistant") == ["doc-updater", "ops", "finance"], "Ops stays where it was, between them"
    # Once the COO reports to her, she may order its reports.
    report_to(api, "assistant", "human:cara")
    assert get(api, "org/order/assistant", token="cara-test")["can_order"] is True
    put(api, "org/order/assistant", {"reports": ["finance", "ops"]}, token="cara-test")
    # A bot orders its own reports, and no other bot's.
    _, _, coo = setup_attempt(api, "assistant")
    _, _, ops = setup_attempt(api, "ops")
    put(api, "org/order/assistant", {"reports": ["doc-updater", "ops", "finance"]}, token=coo["token"])
    put(api, "org/order/assistant", {"reports": ["ops"]}, token=ops["token"], expected=403)
    assert order(api, "assistant") == ["doc-updater", "ops", "finance"]


def test_reports_that_join_go_last_in_the_order_they_came_whatever_their_names(api):
    from backend.tests.helpers.bot_contact import bot

    chart(api)
    put(api, "org/order/assistant", {"reports": ["ops", "doc-updater", "finance"]})
    bot(api, "zulu", "Zulu", reports_to="assistant")
    bot(api, "alpha", "Alpha", reports_to="assistant")
    assert order(api, "assistant") == ["ops", "doc-updater", "finance", "zulu", "alpha"]
    report_to(api, "zulu", "human:ben")  # leaves, and comes back last
    report_to(api, "zulu", "assistant")
    assert (
        order(api, "assistant")
        == order(api, "assistant", token="cara-test")
        == ["ops", "doc-updater", "finance", "alpha", "zulu"]
    )
    places = {
        e["name"]: e.get("report_position") for e in api.get("/api/employees", headers=headers("cara-test")).json()
    }
    assert sorted(("ops", "doc-updater", "finance", "alpha", "zulu"), key=places.get) == [
        "ops",
        "doc-updater",
        "finance",
        "alpha",
        "zulu",
    ], "the chart reloads the same places"
    # Humans the same: added to the team, or moved under the manager, each goes last.
    put(api, "org/order/ana", {"reports": ["cara", "ben"]})
    zed = post(api, "access/humans", {"name": "Zed", "email": "zed@acme.example", "reports_to": "ana"})["person"]
    abe = post(api, "access/humans", {"name": "Abe", "email": "abe@acme.example", "reports_to": "ana"})["person"]
    post(api, "humans/cara", {"reports_to": "ben"})
    post(api, "humans/cara", {"reports_to": "ana"})
    assert [r for r in order(api, "human:ana") if r in ("cara", "ben", zed, abe)] == ["ben", zed, abe, "cara"]
    places = {
        p["id"]: p.get("report_position") for p in api.get("/api/humans", headers=headers("cara-test")).json()["people"]
    }
    assert sorted(("cara", "ben", zed, abe), key=places.get) == ["ben", zed, abe, "cara"], (
        "the chart reloads the same places"
    )


def test_reports_nobody_placed_follow_one_rule_humans_then_a_bots_order_then_names(api):
    import json
    from backend.store import encode

    roster(
        api,
        [
            {"id": "ana", "email": "ana@acme.example", "name": "Ana", "primary_for": ["*"]},
            {"id": "zoe", "email": "zoe@acme.example", "name": "Zoë", "reports_to": "ana"},
            {"id": "eli", "email": "eli@acme.example", "name": "Éli", "reports_to": "ana"},
            {"id": "bea", "email": "bea@acme.example", "name": "bea", "reports_to": "ana"},
        ],
    )
    for slug in ("ops", "finance", "doc-updater"):
        report_to(api, slug, "assistant")
    with api.app.state.store.transaction() as c:  # a bot's own `order`, from its definition
        for slug, place in (("ops", 1), ("finance", 2)):
            config = BS.read(c, slug)
            BS.write(c, slug, {**config, 'order': place})
    assert order(api, "assistant") == ["ops", "finance", "doc-updater"], "ordered bots first, lowest first, then names"
    assert [r for r in order(api, "human:ana") if r in ("zoe", "eli", "bea")] == ["bea", "eli", "zoe"], (
        "by name, accents and case aside, not as the roster lists them"
    )
    # A place someone saved comes first; the ones with none keep the same rule after it.
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO registry_metadata VALUES('report_order',?)",
            (encode({"bot:doc-updater": {"manager": "bot:assistant", "position": 0}}),),
        )
    assert order(api, "assistant") == ["doc-updater", "ops", "finance"]


def org_places(api, token="ana-test"):
    """Each person's and bot's place as GET /api/v2/org, the app's own chart, gives it."""
    chart = get(api, "org", token)
    return {row["id"]: row["report_position"] for row in chart["people"] + chart["bots"]}


def test_the_apps_chart_carries_the_saved_places_and_none_under_a_manager_the_viewer_may_not_see(api):
    from backend.tests.helpers.api import restrict

    chart(api)
    assert set(org_places(api).values()) == {None}, "nobody ordered anyone"
    put(api, "org/order/assistant", {"reports": ["ops", "doc-updater", "finance"]})
    put(api, "org/order/ana", {"reports": ["cara", "ben"]})
    for token in ("ana-test", "cara-test"):
        places = org_places(api, token)
        assert (places["ops"], places["doc-updater"], places["finance"]) == (0, 1, 2), token
        assert places["cara"] < places["ben"], token
        assert places["cpo"] is None, token
    # Its reports hang from someone else on Cara's chart, where a place under the hidden manager means nothing.
    with api.app.state.store.transaction() as c:
        restrict(c, "assistant", people=["ana"])
    places = org_places(api, "cara-test")
    assert places["ops"] is None and places["finance"] is None
    assert org_places(api)["ops"] == 0


def org_rings(api, after):
    """How many times open pages were told to read the chart again since change `after`."""
    with api.app.state.store.read() as c:
        return c.execute(
            "SELECT COUNT(*) FROM changes WHERE topic='setup' AND subject_id='org' AND seq>?", (after,)
        ).fetchone()[0]


def newest(api):
    with api.app.state.store.read() as c:
        return c.execute("SELECT COALESCE(MAX(seq),0) FROM changes").fetchone()[0]


def test_open_pages_read_the_chart_again_when_an_order_is_saved_or_a_bot_is_paused_or_resumed(api):
    chart(api)
    for reports in (["ops", "finance"], ["finance", "ops"]):  # the first order anyone saves, then a change to it
        at = newest(api)
        put(api, "org/order/assistant", {"reports": reports})
        assert org_rings(api, at) == 1, reports
    at = newest(api)
    put(api, "org/order/assistant", {"reports": ["finance", "ops"]})
    assert org_rings(api, at) == 0, "the same order again moves nobody"
    setup_attempt(api, "ops")  # it has a computer and a repository, so it can be resumed
    for action, state in (("pause", "paused"), ("resume", "active")):
        at = newest(api)
        post(api, "bots/ops/control", {"action": action, "expected_revision": revision(api, "ops")})
        assert org_rings(api, at) >= 1, action  # a resume moves the state more than once; the app reads once
        assert {b["id"]: b["status"] for b in get(api, "org", "cara-test")["bots"]}["ops"] == state
