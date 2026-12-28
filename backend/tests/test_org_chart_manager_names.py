"""The team chart's bot list names each bot's manager the way one bot's page does (`GET /api/v2/bots/{bot}`), for a
manager the caller may see: a bot manager stored as its id or as its slug (old rows hold `general-manager`), and a
person. A manager the caller may not see is never named, while one left off the list only by a filter (`?can=`) still
is (task 7879, 2026-12-18)."""

from backend.store import H
from backend.tests.helpers.api import get
from backend.tests.helpers.bot_access import bot, bot_id, world  # noqa: F401  (fixture)
from backend.tests.helpers.teammate_access import set_access

CARA_ONLY = {"everyone": False, "people": ["cara"]}


def _report_to(api, slug, stored):
    """Store `stored` as the bot's reports_to as it is kept, past the definition route's own clean-up."""
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_config SET reports_to=? WHERE bot=?", (stored, H.resolve_bot(c, slug)["id"]))


def _chart(api, token, **query):
    path = "org" + ("?" + "&".join(f"{k}={v}" for k, v in query.items()) if query else "")
    return {row["slug"]: row for row in get(api, path, token)["bots"]}


def _company(api):
    """Lead (everyone sees it, only Cara reads it) manages analyst by id and stranger by slug; Boss (only Cara sees it)
    manages scout by id and runner by slug; counsel reports to Ben."""
    for slug in ("lead", "boss", "scout", "runner"):
        bot(api, slug)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE humans SET name='Ben Ortiz' WHERE id='ben'")
        c.execute("UPDATE bots SET display_name='Hidden Chief' WHERE slug='boss'")  # unlike its slug, so a leak shows
    # A private bot may not take reports through the API (private_has_reports), but older rows and a bot's own view
    # still put a report under a manager the caller cannot see: set access first, then write the rows as stored.
    set_access(api, "bots/lead", read=CARA_ONLY, write=CARA_ONLY)
    set_access(api, "bots/boss", see=CARA_ONLY, read=CARA_ONLY, write=CARA_ONLY)
    _report_to(api, "analyst", bot_id(api, "lead"))
    _report_to(api, "stranger", "lead")
    _report_to(api, "scout", bot_id(api, "boss"))
    _report_to(api, "runner", "boss")


def test_the_chart_names_a_bot_manager_like_the_bots_own_page(world):  # noqa: F811
    api, tokens, _ = world
    _company(api)
    lead, boss = bot_id(api, "lead"), bot_id(api, "boss")
    for who in ("ana", "cara"):  # the owner, and the one person the private managers admit
        chart = _chart(api, tokens[who])
        for slug, stored, name in (
            ("analyst", lead, "Lead"),
            ("stranger", "lead", "Lead"),
            ("scout", boss, "Hidden Chief"),
            ("runner", "boss", "Hidden Chief"),
            ("counsel", "human:ben", "Ben Ortiz"),
        ):
            page = get(api, f"bots/{slug}", tokens[who])
            assert chart[slug]["reports_to"] == page["reports_to"] == stored, (who, slug)
            assert chart[slug]["reports_to_name"] == page["reports_to_name"] == name, (who, slug)


def test_a_manager_left_off_only_by_a_filter_is_still_named(world):  # noqa: F811
    api, tokens, _ = world
    _company(api)
    chart = _chart(api, tokens["dee"], can="read")  # Dee sees Lead but may not read it, so it is not listed
    assert "lead" not in chart
    assert chart["analyst"]["reports_to_name"] == chart["stranger"]["reports_to_name"] == "Lead"


def test_a_manager_the_caller_may_not_see_is_never_named(world):  # noqa: F811
    api, tokens, _ = world
    _company(api)
    for who in ("dee", "stranger"):  # a person and a bot outside Boss's audience
        chart = _chart(api, tokens[who])
        assert "boss" not in chart
        for slug in ("scout", "runner"):
            assert chart[slug]["reports_to_name"] is None, (who, slug)
            assert chart[slug]["reports_to"] not in ("boss", bot_id(api, "boss")), (who, slug)
            # One bot's page, and the bots list, hide it the same way for both stored forms (review of PR 6618).
            page = get(api, f"bots/{slug}", tokens[who])
            listed = next(b for b in get(api, "bots", tokens[who]) if b.get("slug") == slug)
            for row in (page, listed):
                assert row["reports_to"] not in ("boss", bot_id(api, "boss")), (who, slug, row)
                assert row.get("reports_to_name") is None and "Hidden Chief" not in str(row), (who, slug)
    # Their visible managers are still named for them.
    assert _chart(api, tokens["dee"])["analyst"]["reports_to_name"] == "Lead"


def test_nobody_set_as_manager_has_no_name(world):  # noqa: F811
    api, tokens, _ = world
    chart = _chart(api, tokens["ana"])
    assert not chart["stranger"]["reports_to"] and chart["stranger"].get("reports_to_name") is None
