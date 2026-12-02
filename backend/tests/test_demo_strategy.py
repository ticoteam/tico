"""Demo mode's Strategy section: a live strategy with earlier versions to compare, three bets linked to goals, the
Strategy Owner's one proposal already accepted and live, and this week's briefing, the market map, listening news and the brand book.
Read as the owner, the way the page reads them."""

import os
import sqlite3
import time
from datetime import datetime, timedelta, timezone

import pytest
import time_machine
from fastapi.testclient import TestClient

from backend.modules.demo import demo
from backend import hubdb as H
from backend import strategy
from backend.app import create_app
from backend.modules.market.market_briefing import this_week

NOW = datetime(2026, 9, 25, 18, 30, tzinfo=timezone.utc)
FIXED_SECTIONS = ("serve", "sell", "know", "how", "not")


@pytest.fixture(scope="module", autouse=True)
def demo_clock():
    """Builds and API reads see the same day, including clocks outside hubdb.now."""
    with time_machine.travel(NOW, tick=False):
        yield


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    return demo.build(tmp_path_factory.mktemp("demo-strategy"), now=NOW)


def signed_in(settings):
    client = TestClient(create_app(settings), base_url="http://127.0.0.1:8765")
    client.headers["Authorization"] = "Bearer " + settings.local_owner_token_file.read_text().strip()
    return client


def _the_live_strategy_has_three_active_bets_and_its_sections(built):
    with signed_in(built) as api:
        strategy = api.get("/api/v2/strategy").json()
    version = strategy["current"]
    assert version["n"] == 3
    assert version["guide"] == "default"
    assert version["vision"]
    assert all(version["sections"][key].strip() for key in FIXED_SECTIONS)
    active = [bet for bet in strategy["bets"] if bet["status"] == "active"]
    assert len(active) == 3
    for bet in active:
        assert bet["why"] and bet["rules_out"]
        assert bet["wrong_if"]["kind"] == "text" and bet["wrong_if"]["check_by"] > NOW.date().isoformat()
    assert strategy["draft"] is not None and strategy["may_edit"] is True


def _an_earlier_version_and_a_diff_show_the_change(built):
    with signed_in(built) as api:
        versions = api.get("/api/v2/strategy/versions").json()
        diff = api.get("/api/v2/strategy/diff?from=1&to=2").json()
    assert [v["n"] for v in versions] == [3, 2, 1] and all(v["note"] for v in versions[1:])
    assert [field["key"] for field in diff["fields"]] == [
        "summary",
        "sections.serve",
        "sections.sell",
        "sections.proof",
        "sections.how",
        "sections.not",
    ]
    assert [bet["statement"] for bet in diff["bets"]["added"]] == [
        "Business installs are the margin; homes are the volume and the brand."
    ]


def _bets_serve_the_goals_the_core_seed_made(built):
    with signed_in(built) as api:
        strategy = api.get("/api/v2/strategy").json()
        goals = {g["id"]: g for g in api.get("/api/v2/goals?all=true").json()["goals"]}
    active = [bet["id"] for bet in strategy["bets"] if bet["status"] == "active"]
    assert all(strategy["goals_by_bet"].get(bet_id) for bet_id in active)
    for bet_id, rows in strategy["goals_by_bet"].items():
        assert all(goals[row["id"]]["bet_id"] == bet_id for row in rows)


def _the_strategy_bot_proposal_is_accepted_and_live(built):
    """The briefing's bet was proposed by the Strategy Owner and Ana said yes on her card: it is live as a proposed
    bet, and nothing waits on Goals."""
    with signed_in(built) as api:
        strategy = api.get("/api/v2/strategy").json()
        pending = api.get("/api/v2/proposals?status=pending").json()["proposals"]
        decided = api.get("/api/v2/proposals?status=confirmed").json()["proposals"]
        needs = api.get("/api/v2/goals/needs-you").json()
    assert pending == []
    [proposal] = [p for p in decided if p["kind"] == "strategy_draft"]
    assert proposal["proposed_by"] == "bot:strategy-owner" and proposal["decided_by"] == "human:ana"
    assert proposal["payload"]["source"] == "briefing"
    statement = "Public bids from towns and HOAs are a motion of their own, with a survey and a fixed date."
    [bet] = [b for b in strategy["bets"] if b["statement"] == statement]
    assert bet["status"] == "proposed"
    assert bet["wrong_if"]["kind"] == "text" and bet["wrong_if"]["check_by"] > NOW.date().isoformat()
    assert statement in str(strategy["current"])
    assert not [item for item in needs["items"] if item["kind"] == "proposal"]


def _this_weeks_briefing_is_posted_by_the_librarian(built):
    with signed_in(built) as api:
        briefing = api.get("/api/v2/market/briefings/latest").json()["briefing"]
    assert briefing["week"] == this_week(NOW)
    assert briefing["created_by"] == "bot:librarian"
    assert len(briefing["items"]) == 3


def parse(stamp):
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


def test_a_check_day_is_the_servers_calendar_day(monkeypatch):
    """A bet's check falls due on the day the server's own calendar shows. 01:30 UTC on the 3rd is 17:30 on the 2nd in
    Los Angeles, so a server there does not trip a bet a day early."""
    if not os.path.exists("/usr/share/zoneinfo/America/Los_Angeles"):
        pytest.skip("no zone database on this machine")
    monkeypatch.setattr(H, "now", lambda: "2026-11-03T01:30:00.000000Z")
    saved = os.environ.get("TZ")
    try:
        os.environ["TZ"] = "America/Los_Angeles"
        time.tzset()
        assert strategy.local_day() == "2026-11-02"
        os.environ["TZ"] = "UTC"
        time.tzset()
        assert strategy.local_day() == "2026-11-03"
    finally:
        if saved is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = saved
        time.tzset()


def _the_owners_card_for_the_proposal_was_filed_when_it_was_proposed_and_closed_by_her_yes(built):
    # Her yes settled the card (backend/strategy.py settle_card), which drops its goal_asks row: the task stays.
    with sqlite3.connect(built.db_path) as db:
        row = db.execute(
            "SELECT t.owner_id, t.status, t.created_at, p.proposed_at, p.decided_at FROM goal_proposals p "
            "JOIN tasks t ON t.title = 'Decide a suggested change to your strategy' "
            # What it was filed with is on its chat now (its request, or Tico's instructions to its bot).
            "AND EXISTS (SELECT 1 FROM messages m WHERE json_extract(m.refs, '$.task') = t.id "
            "AND m.body LIKE '%from this week''s market briefing%') "
            "WHERE p.kind = 'strategy_draft' AND p.status = 'confirmed'"
        ).fetchone()
        assert not db.execute("SELECT 1 FROM goal_asks WHERE kind = 'proposal'").fetchone()
    assert row is not None
    owner, status, created, proposed, decided = row
    # The Strategy Owner's card, with its question to Ana (backend/person_asks.py), settled by her yes.
    assert owner == "bot:strategy-owner" and status != "open"
    assert parse(proposed) <= parse(created) < parse(proposed) + timedelta(minutes=1)
    assert parse(created) > NOW - timedelta(days=2) and parse(decided) > parse(created)


def _where_we_play_has_a_market_with_us_next_and_sized_segments(built):
    with signed_in(built) as api:
        spend = api.get("/api/v2/market/spend").json()
    assert spend["definition"]["root"] == "segment/holiday-light-shows"
    assert spend["year"] == spend["definition"]["year"] == NOW.year
    urls = [e["source_url"] for seg in spend["segments"] for row in seg["estimates"] for e in row["evidence"]]
    assert urls and all(f"-{NOW.year}" in url for url in urls)
    segments = {seg["name"]: seg for seg in spend["segments"]}
    assert {"Home light shows", "Shops and hotels", "Towns, malls and HOAs", "Event venues"} <= set(segments)
    assert segments["Home light shows"]["self"] and segments["Shops and hotels"]["self"]
    assert segments["Towns, malls and HOAs"]["next"] and segments["Event venues"]["next"]
    sized = [seg for seg in spend["segments"] if seg["size"]]
    assert len(sized) >= 2 and all(seg["size"]["accepted"] for seg in sized)
    assert spend["total"]["spend_usd"] > 0
    assert "Lumenhaus" in {player["name"] for player in segments["Home light shows"]["players"]}


def _related_news_lists_listening_finds_from_the_last_week(built):
    with signed_in(built) as api:
        insights = api.get("/api/v2/market/insights").json()["insights"]
    finds = [i for i in insights if i["about"].startswith("Listening:") and i["status"] != "rejected"]
    recent = [i for i in finds if parse(i["reported_at"]) >= NOW - timedelta(days=7)]
    assert {i["about"] for i in recent} >= {"Listening: rival", "Listening: market"}
    assert all(i["source_url"].startswith("https://") for i in recent)


def _the_brand_book_is_published_by_the_owner(built):
    with signed_in(built) as api:
        published = api.get("/api/v2/brand").json()["published"]
    assert published["n"] == 1 and published["published_by"] == "human:ana"
    assert published["body"]["name"] == "Acme Lights"
    assert published["body"]["words"]["avoid"] and published["body"]["claims"]["never"]


def test_the_demo_strategy_tells_its_story(built, subtests):
    """Every check reads the one demo build, in file order, each as its own subtest."""
    for check in (
        _the_live_strategy_has_three_active_bets_and_its_sections,
        _an_earlier_version_and_a_diff_show_the_change,
        _bets_serve_the_goals_the_core_seed_made,
        _the_strategy_bot_proposal_is_accepted_and_live,
        _this_weeks_briefing_is_posted_by_the_librarian,
        _the_owners_card_for_the_proposal_was_filed_when_it_was_proposed_and_closed_by_her_yes,
        _where_we_play_has_a_market_with_us_next_and_sized_segments,
        _related_news_lists_listening_finds_from_the_last_week,
        _the_brand_book_is_published_by_the_owner,
    ):
        with subtests.test(check.__name__):
            check(built)
