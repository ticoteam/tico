"""View access: managers never see another department (seeded property test), payroll shows only as whole closed runs
so no day, range or own line isolates a bonus, grants lapse with their grantor's authority, writes check every tag,
and moving an account needs company-wide view. Managers see their reports' expenses with no team to lead. Plus the
P&L's revenue sign."""

import json
import random

from backend import access as A
from backend.modules.finance.finance import actions as FA
from backend.modules.finance.finance.store import access as SA
from backend.modules.finance.finance import reads as FR
from backend.modules.finance.finance import tab as FT
from backend.tests.helpers.finance_fixtures import (
    AT,
    GROUPS,
    OWNER,
    PEOPLE,
    account,
    act,
    books,
    finance_template,
    set_lead,
    spend,
    store,
)
from backend.modules.finance.finance import brief as BR
import pytest
from backend.modules.finance.finance import reads, tab
from backend.modules.finance.finance.core.errors import NOT_FOUND, FinanceError
from backend.modules.finance.finance.context import load
from backend.store import Store
from backend.tests.helpers.finance_ad_budgets import platform_spend, rows_by_name, world
from backend.tests.helpers.finance_fixtures import owner_only_books

TEAMS = {
    "human:ben": "eng",
    "human:cara": "web",
    "human:eve": "web",
    "human:fay": "web",
    "human:dan": "sales",
    "human:gus": "sales",
    "bot:coder": "web",
    "bot:seller": "sales",
}
SEES = {"human:ben": {"eng", "web"}, "human:cara": {"web"}, "human:dan": {"sales"}}


def test_managers_see_only_their_teams_and_members_only_their_own(books):
    rng = random.Random(11)
    with books.transaction() as c:
        posted: list[tuple[str, str, int]] = []
        for _ in range(150):
            mate = rng.choice([""] + sorted(TEAMS))
            team = TEAMS.get(mate) or rng.choice(["", "eng", "web", "sales"])
            amount = rng.randint(1, 9_000)
            spend(c, rng.choice(["5100", "5200", "6100", "6900"]), amount, team=team, teammate=mate)
            posted.append((team, mate, amount))
        for viewer, teams in SEES.items():
            got = FR.expenses(c, viewer, "2026-10-01", "2026-10-31", "team", top_n=50, at=AT)
            assert {r["key"] for r in got["rows"]} <= teams | {FR.OTHER}
            assert got["total"] == sum(a for t, m, a in posted if t in teams or m == viewer)
            assert (
                FR.expenses(
                    c,
                    viewer,
                    "2026-10-01",
                    "2026-10-31",
                    "team",
                    team="sales" if viewer != "human:dan" else "web",
                    at=AT,
                )["total"]
                == 0
            )
        mine = FR.expenses(c, "human:eve", "2026-10-01", "2026-10-31", "teammate", at=AT)
        assert {r["key"] for r in mine["rows"]} <= {"human:eve"}
        assert mine["total"] == sum(a for t, m, a in posted if m == "human:eve")
        everyone = FR.expenses(c, OWNER, "2026-10-01", "2026-10-31", "team", top_n=2, at=AT)
        assert everyone["total"] == sum(a for _, _, a in posted)
        assert any(
            r["key"] == FR.NONE
            for r in FR.expenses(c, OWNER, "2026-10-01", "2026-10-31", "team", top_n=10, at=AT)["rows"]
        )
        assert everyone["rows"][-1]["label"].startswith("Other · ")
        assert FR.pnl(c, "human:cara", "2026-10-01", "2026-10-31", at=AT)["income"] == [0]
        revenue = [
            r for r in FR.pnl(c, "human:cara", "2026-10-01", "2026-10-31", at=AT)["rows"] if r["type"] == "income"
        ]
        assert revenue == []


def _org(c, people, groups):
    c.execute(
        "UPDATE registry_metadata SET value=? WHERE key='people'",
        (json.dumps({"people": people, "org_groups": groups, "default_user": "ana"}),),
    )


def test_managers_see_everyone_who_reports_to_them_without_leading_a_team(books):
    no_leads = {k: {n: v for n, v in g.items() if n != "lead"} for k, g in GROUPS.items()}
    with books.transaction() as c:
        _org(c, PEOPLE, no_leads)
        for mate, amount in (
            ("human:cara", 100),
            ("human:eve", 200),
            ("human:fay", 400),
            ("bot:coder", 800),
            ("human:gus", 1_600),
            ("human:ben", 3_200),
        ):
            spend(c, "6100", amount, team=TEAMS.get(mate, "eng"), teammate=mate)
        spend(c, "6100", 6_400, team="web")  # a team's line with no teammate on it: nobody's report
        assert FR.expenses(c, "human:ben", by="team", at=AT)["total"] == 3_200 + 100 + 200 + 400 + 800  # indirect too
        assert FR.expenses(c, "human:cara", by="team", at=AT)["total"] == 100 + 200 + 400 + 800
        assert FR.expenses(c, "human:eve", by="team", at=AT)["total"] == 200
        acc = FT.access(c, OWNER, at=AT)
        default = {r["teammate"]: r["default"] for r in acc["teammates"]}
        assert default["human:ben"] == default["human:cara"] == default["human:dan"] == "team_expenses"
        assert default["human:eve"] == "own_expenses"
        assert {r["teammate"] for r in FT.access(c, "human:cara", at=AT)["teammates"]} == {
            "human:cara",
            "human:eve",
            "human:fay",
            "bot:coder",
        }
        # A manager grants to a report; not to someone else's.
        assert (
            act(c, "human:cara", "view_grant", {"subject": "human:eve", "what": "expenses", "whose": "own"}).status
            == "committed"
        )
        assert (
            act(c, "human:cara", "view_grant", {"subject": "human:gus", "what": "expenses", "whose": "own"}).code
            == "denied"
        )
        # Reporting lines change: the view follows on the next read.
        _org(c, [{**p, "reports_to": "dan"} if p["id"] == "eve" else p for p in PEOPLE], no_leads)
        assert FR.expenses(c, "human:cara", by="team", at=AT)["total"] == 100 + 400 + 800
        assert FR.expenses(c, "human:dan", by="team", at=AT)["total"] == 1_600 + 200


def test_a_reports_payroll_stays_private_from_their_manager(books):
    with books.transaction() as c:
        _org(c, PEOPLE, {k: {n: v for n, v in g.items() if n != "lead"} for k, g in GROUPS.items()})
        pay = str(
            act(
                c,
                OWNER,
                "account_create",
                {"code": "6200", "name": "Payroll", "type": "expense", "parent_id": account(c, "6000")},
            ).result["account_id"]
        )
        assert act(c, OWNER, "private_lines_set", {"account_id": pay, "others_see": "totals"}).status == "committed"
        spend(c, "6200", 9_000, teammate="human:eve")
        spend(c, "6100", 500, teammate="human:eve")
        got = FR.expenses(c, "human:cara", by="teammate", at=AT)
        assert got["total"] == 500 and got["excluded"]
        assert FR.expenses(c, "human:eve", by="teammate", at=AT)["total"] == 9_500


PAY = {
    "human:ben": 11_000,
    "human:cara": 12_000,
    "human:eve": 13_000,
    "human:fay": 14_000,
    "human:dan": 15_000,
    "human:gus": 16_000,
}
ENG = ("human:ben", "human:cara", "human:eve", "human:fay")


def _close(c, *months):
    for month in months:
        assert act(c, OWNER, "close_period", {"month": month}).status == "committed"


def _payroll(c):
    """A private Payroll line. Q3 has two regular runs (Engineering pays four people, Sales two) and one off-cycle
    bonus for Fay on Sep 15; Jul-Sep are closed."""
    made = act(
        c,
        OWNER,
        "account_create",
        {"code": "6200", "name": "Payroll", "type": "expense", "parent_id": account(c, "6000")},
    )
    pay = str(made.result["account_id"])
    assert act(c, OWNER, "private_lines_set", {"account_id": pay, "others_see": "totals"}).status == "committed"
    for day in ("2026-08-31", "2026-09-30"):
        for mate, amount in PAY.items():
            spend(c, "6200", amount, day=day, teammate=mate)
    spend(c, "6200", 50_000, day="2026-09-15", teammate="human:fay")
    spend(c, "6100", 3_000, day="2026-09-10", team="web")
    spend(c, "6100", 2_000, day="2026-09-10", team="sales")
    _close(c, "2026-07", "2026-08", "2026-09")
    return pay


DAYS = ("2026-09-14", "2026-09-15", "2026-09-16", "2026-09-30")
RANGES = (
    ("2026-09-01", "2026-09-15"),
    ("2026-09-10", "2026-09-30"),
    ("2026-09-15", "2026-09-30"),
    ("2026-09-01", "2026-09-30"),
    ("2026-07-01", "2026-09-30"),
)


def _everything(c, viewer, pay):
    """Every read the viewer can make over single days and overlapping ranges, daily P&L buckets included."""
    out = {}
    for a, z in [(d, d) for d in DAYS] + list(RANGES):
        for by in ("department", "team", "teammate", "account", "vendor"):
            out[(a, z, by)] = FR.expenses(c, viewer, a, z, by, top_n=50, at=AT)
        out[(a, z, "spend")] = FR.metric(c, viewer, "spend", start=a, end=z, at=AT)
        out[(a, z, "eng")] = FR.expenses(c, viewer, a, z, "account", team="eng", at=AT)
        out[(a, z, "line")] = FR.line_detail(c, viewer, pay, a, z, at=AT)
    out["pnl-day"] = FR.pnl(c, viewer, "2026-09-01", "2026-09-30", period="day", at=AT)
    out["pnl-month"] = FR.pnl(c, viewer, "2026-07-01", "2026-09-30", at=AT)
    return out


def _dept(c, viewer, a, z):
    return {r["key"]: r["amount"] for r in FR.expenses(c, viewer, a, z, "department", at=AT)["rows"]}


def test_payroll_shows_only_as_whole_closed_runs(books):
    with books.transaction() as c:
        pay = _payroll(c)
        assert act(c, OWNER, "view_grant", {"subject": "human:eve", "what": "expenses"}).status == "committed"
        run = sum(PAY[m] for m in ENG)
        assert _dept(c, "human:eve", "2026-09-30", "2026-09-30") == {"eng": run}
        # The bonus run paid one person: no single day, range or bucket shows it.
        assert _dept(c, "human:eve", "2026-09-15", "2026-09-15") == {}
        assert _dept(c, "human:eve", "2026-09-10", "2026-09-30") == {"eng": 3_000 + run, "sales": 2_000}
        before = _everything(c, "human:eve", pay)
        # A bigger bonus for Fay, or a raise in two-person Sales, changes nothing Eve can read.
        assert act(c, OWNER, "reopen_period", {"month": "2026-09"}).status == "committed"
        spend(c, "6200", 7_777, day="2026-09-15", teammate="human:fay")
        spend(c, "6200", 999, day="2026-09-30", teammate="human:gus")
        _close(c, "2026-09")
        assert _everything(c, "human:eve", pay) == before
        # A run in an open period never shows: Eve gets her own pay only.
        spend(c, "6200", 9_000, day="2026-10-10", teammate="human:ben")
        for mate in ENG[1:]:
            spend(c, "6200", 9_000, day="2026-10-10", teammate=mate)
        assert _dept(c, "human:eve", "2026-10-01", "2026-10-31") == {"eng": 9_000}


def test_a_window_over_closed_months_counts_each_private_run_once(books):
    with books.transaction() as c:
        pay = str(
            act(
                c,
                OWNER,
                "account_create",
                {"code": "6200", "name": "Payroll", "type": "expense", "parent_id": account(c, "6000")},
            ).result["account_id"]
        )
        assert act(c, OWNER, "private_lines_set", {"account_id": pay, "others_see": "totals"}).status == "committed"
        for day in ("2026-08-31", "2026-09-30"):
            for mate in ENG:
                spend(c, "6200", PAY[mate], day=day, teammate=mate)
        _close(c, "2026-08", "2026-09")
        run = sum(PAY[m] for m in ENG)

        def total(a, z):
            return FR.line_detail(c, "human:ben", pay, a, z, at=AT)["total"]

        assert (total("2026-08-01", "2026-08-31"), total("2026-09-01", "2026-09-30")) == (run, run)
        assert total("2026-08-01", "2026-09-30") == 2 * run


def test_own_lines_never_sit_beside_the_department_cell(books):
    with books.transaction() as c:
        _payroll(c)
        assert act(c, OWNER, "view_grant", {"subject": "human:fay", "what": "expenses"}).status == "committed"
        run = sum(PAY[m] for m in ENG)
        dept = FR.expenses(c, "human:fay", "2026-09-01", "2026-09-30", "department", at=AT)
        assert {r["key"]: r["amount"] for r in dept["rows"]} == {"eng": 3_000 + run, "sales": 2_000}
        assert dept["excluded"] and dept["total"] == 5_000 + run  # her own bonus is not added in
        mine = FR.expenses(c, "human:fay", "2026-09-01", "2026-09-30", "teammate", at=AT)
        assert {r["key"]: r["amount"] for r in mine["rows"]} == {"human:fay": PAY["human:fay"] + 50_000, FR.NONE: 5_000}


def test_grants_lapse_when_the_grantor_loses_authority(books):
    with books.transaction() as c:
        spend(c, "6100", 4_000, team="web")
        made = act(
            c,
            "human:cara",
            "view_grant",
            {"subject": "human:eve", "what": "expenses", "whose": "team", "whose_team": "web"},
        )
        assert made.status == "committed"
        assert FR.expenses(c, "human:eve", by="team", at=AT)["total"] == 4_000
        set_lead(c, "web", "")  # Cara no longer leads Web
        assert FR.expenses(c, "human:eve", by="team", at=AT)["total"] == 0
        before = FR.view_version(c)
        act(c, OWNER, "account_create", {"code": "6400", "name": "Ads", "type": "expense"})  # any write notices
        status = c.execute("SELECT status FROM fin_view_grants WHERE id=?", (made.result["grant_id"],)).fetchone()[0]
        assert status == "suspended" and FR.view_version(c) == before + 1


def test_writes_check_every_tag(books):
    with books.transaction() as c:
        act(c, OWNER, "right_grant", {"teammate": "human:cara", "right": "finance.book"})
        act(c, OWNER, "view_grant", {"subject": "human:cara", "what": "bs_lines", "account_ids": [account(c, "1000")]})

        def entry(**tags):
            return {
                "date": "2026-10-03",
                "lines": [
                    {"account_id": account(c, "6100"), "amount": 100, "tags": tags},
                    {"account_id": account(c, "1000"), "amount": -100},
                ],
            }

        assert act(c, "human:cara", "journal", entry(team="web", teammate="human:gus")).code == "denied"
        assert act(c, "human:cara", "journal", entry(team="sales", teammate="human:cara")).code == "denied"
        assert act(c, "human:cara", "journal", entry()).code == "denied"  # unattributed: company-wide only
        ok = act(c, "human:cara", "journal", entry(team="web", teammate="human:eve"))
        assert ok.status == "committed"
        line = next(
            i
            for i in ok.result["line_ids"]
            if c.execute("SELECT account_id FROM fin_lines WHERE id=?", (i,)).fetchone()[0] == account(c, "6100")
        )
        moved = act(c, "human:cara", "categorize", {"lines": [{"line_id": line, "tags": {"teammate": "human:gus"}}]})
        assert moved.code == "denied"


def test_moving_an_account_needs_company_wide_view_and_keeps_budgets_whole(books):
    with books.transaction() as c:
        act(c, OWNER, "right_grant", {"teammate": "human:ben", "right": "finance.book"})
        tools = str(
            act(
                c,
                OWNER,
                "account_create",
                {"code": "6110", "name": "Dev tools", "type": "expense", "parent_id": account(c, "6100")},
            ).result["account_id"]
        )
        assert (
            act(c, "human:ben", "account_update", {"account_id": tools, "parent_id": account(c, "6900")}).code
            == "denied"
        )
        soft = act(c, OWNER, "budget_create", {"name": "Software", "account_id": account(c, "6100"), "amount": 9_000})
        act(
            c, OWNER, "budget_create", {"name": "Dev tools", "account_id": tools, "parent_id": soft.result["budget_id"]}
        )
        broken = act(c, OWNER, "account_update", {"account_id": tools, "parent_id": account(c, "6900")})
        assert broken.code == "invalid" and "breaks budget" in broken.reason
        assert act(c, OWNER, "account_update", {"account_id": tools, "name": "Developer tools"}).status == "committed"


def test_revenue_shows_positive_and_net_is_income_less_expense(books):
    with books.transaction() as c:
        FA.post_entry(
            c,
            {
                "date": "2026-10-05",
                "source": "import",
                "source_id": "sale-1",
                "lines": [
                    {"account_id": account(c, "4000"), "amount": -10_000},
                    {"account_id": account(c, "1000"), "amount": 10_000},
                ],
            },
            at=AT,
        )
        spend(c, "6100", 2_000)
        out = FR.pnl(c, OWNER, "2026-10-01", "2026-10-31", at=AT)
        assert (out["income"], out["expense"], out["net"]) == ([10_000], [2_000], [8_000])


def test_who_may_grant(books):
    with books.transaction() as c:
        assert (
            act(
                c,
                "human:cara",
                "view_grant",
                {"subject": "human:eve", "what": "expenses", "whose": "team", "whose_team": "web"},
            ).status
            == "committed"
        )
        assert (
            act(
                c,
                "human:cara",
                "view_grant",
                {"subject": "human:gus", "what": "expenses", "whose": "team", "whose_team": "web"},
            ).code
            == "denied"
        )
        assert act(c, "human:cara", "view_grant", {"subject": "human:eve", "what": "pnl"}).code == "denied"
        assert act(c, "human:eve", "view_grant", {"subject": "human:eve", "what": "everything"}).code == "denied"
        assert (
            act(
                c,
                OWNER,
                "view_grant",
                {"subject": "human:eve", "what": "balance_sheet", "whose": "team", "whose_team": "web"},
            ).code
            == "invalid"
        )


def test_a_vendor_or_org_filter_on_a_line_never_rebuilds_a_payroll_cell(books):
    """N5: a closed four-person run shows whole; a vendor that paid three of them, or a filter narrower than the
    department, shows no payroll cell, so the fourth person's pay can't be found by subtraction."""
    with books.transaction() as c:
        made = act(
            c,
            OWNER,
            "account_create",
            {"code": "6200", "name": "Payroll", "type": "expense", "parent_id": account(c, "6000")},
        )
        pay = str(made.result["account_id"])
        assert act(c, OWNER, "private_lines_set", {"account_id": pay, "others_see": "totals"}).status == "committed"
        for mate in ENG:
            spend(
                c,
                "6200",
                PAY[mate],
                day="2026-09-30",
                teammate=mate,
                vendor="" if mate == "human:fay" else "payroll-co",
            )
        _close(c, "2026-07", "2026-08", "2026-09")
        assert act(c, OWNER, "view_grant", {"subject": "human:eve", "what": "expenses"}).status == "committed"
        run = sum(PAY[m] for m in ENG)

        def total(**kw):
            return FR.line_detail(c, "human:eve", pay, "2026-09-01", "2026-09-30", at=AT, **kw)["total"]

        assert total() == run
        assert total(teams=["eng"]) == run  # a whole department is its own cohort
        own = PAY["human:eve"]
        for kw in (
            {"vendor": "payroll-co"},
            {"vendor": ""},
            {"teammates": ["human:ben", "human:cara", "human:eve"]},
            {"who": "people"},
        ):
            assert total(**kw) in (None, own), kw  # at most her own pay, never a cohort
        three = FR.line_detail(c, "human:eve", pay, "2026-09-01", "2026-09-30", vendor="payroll-co", at=AT)
        assert run - PAY["human:fay"] not in [r["amount"] for k in ("by_vendor", "by_team") for r in three[k]]


def test_a_hidden_payroll_row_shows_no_budget_either(books):
    """Grok round 2: a narrow filter's "Payroll (private)" row has no amount, its budget included."""
    with books.transaction() as c:
        pay = _payroll(c)
        top = act(c, OWNER, "budget_create", {"name": "Payroll", "account_id": pay, "amount": 200_000})
        made = act(
            c,
            OWNER,
            "budget_create",
            {
                "name": "Fay pay",
                "account_id": pay,
                "teammate": "human:fay",
                "amount": 14_000,
                "parent_id": top.result["budget_id"],
            },
        )
        assert made.status == "committed", (made.code, made.reason)
        assert act(c, OWNER, "view_grant", {"subject": "human:eve", "what": "expenses"}).status == "committed"
        rows = FR.pnl(c, "human:eve", "2026-09-01", "2026-09-30", view="expenses", teammates=["human:fay"], at=AT)[
            "rows"
        ]
        (row,) = [r for r in rows if r["account_id"] == pay]
        assert row["private"] and row["budget"] is None and row["actual"] is None


def _on_team(person: str, team: str) -> list[dict[str, object]]:
    return [{**p, "team": team} if p["id"] == person.removeprefix("human:") else p for p in PEOPLE]


def test_a_team_grant_ends_at_once_for_a_member_who_leaves_the_team(books):
    """A team grant reaches the people on the team when it was made (spec §7.5). Someone who moves to another team
    loses it at once, and someone who joins later does not get it unless the grant says new_members."""
    with books.transaction() as c:
        spend(c, "6100", 1_000, team="web", teammate="human:eve")
        spend(c, "6100", 2_000, team="sales", teammate="human:dan")
        grant = act(
            c, OWNER, "view_grant", {"subject_kind": "team", "subject": "web", "what": "expenses", "whose": "company"}
        )
        assert grant.status == "committed"
        assert FR.expenses(c, "human:eve", by="team", at=AT)["total"] == 3_000
        _org(c, _on_team("eve", "sales"), GROUPS)
        assert FR.expenses(c, "human:eve", by="team", at=AT)["total"] == 1_000  # her own line only
        _org(c, _on_team("dan", "web"), GROUPS)
        assert FR.expenses(c, "human:dan", by="team", at=AT)["total"] == 2_000  # a later joiner: own only


def _roster(c) -> dict:
    return json.loads(c.execute("SELECT value FROM registry_metadata WHERE key='people'").fetchone()[0])


def _move_on_roster(c, person: str, team: str) -> None:
    """Move a person to another team through Tico's roster save, as the people pages do."""
    doc = _roster(c)
    doc["people"] = [{**p, "team": team} if p["id"] == person else p for p in doc["people"]]
    A.save_roster(c, doc)


def test_a_team_grant_forgets_a_member_who_left_so_rejoining_does_not_bring_it_back(books):
    """Leaving the team ends a team grant's reach at once (spec §7.5), and the grant forgets the leaver, so rejoining
    the team does not restore it: the grant reaches the people it was made for."""
    with books.transaction() as c:
        spend(c, "6100", 1_000, team="web", teammate="human:eve")
        spend(c, "6100", 2_000, team="sales", teammate="human:dan")
        grant = act(
            c, OWNER, "view_grant", {"subject_kind": "team", "subject": "web", "what": "expenses", "whose": "company"}
        )
        assert grant.status == "committed", grant
        gid = str(grant.result["grant_id"])
        _move_on_roster(c, "eve", "sales")
        assert "human:eve" not in SA.grant(c, gid).members
        assert FR.expenses(c, "human:eve", by="team", at=AT)["total"] == 1_000  # her own line only
        _move_on_roster(c, "eve", "web")
        assert FR.expenses(c, "human:eve", by="team", at=AT)["total"] == 1_000  # not restored on rejoining


def test_a_grant_its_manager_loses_with_the_team_lead_is_suspended_by_the_roster_save(books):
    """A manager grants a team's expenses only while they lead that team (spec §7.5). Taking the lead off the team on
    Tico's roster suspends the grant there and then, not at the next Finance write."""
    with books.transaction() as c:
        spend(c, "6100", 1_000, team="web", teammate="human:eve")
        made = act(
            c,
            "human:cara",
            "view_grant",
            {"subject": "human:eve", "what": "expenses", "whose": "team", "whose_team": "web"},
        )
        assert made.status == "committed", made
        gid = str(made.result["grant_id"])
        doc = _roster(c)
        doc["org_groups"]["web"].pop("lead")
        A.save_roster(c, doc)
        assert SA.grant(c, gid).status == "suspended"


def test_a_bot_moved_to_another_team_leaves_the_team_grant_at_once(books):
    """A bot is a member of its team's grant (spec 7.5: a team's grant covers its members). Moving it to another team
    through the groups write takes it off the grant there and then, not at the next Finance write."""
    from backend import groups

    with books.transaction() as c:
        grant = act(
            c, OWNER, "view_grant", {"subject_kind": "team", "subject": "web", "what": "expenses", "whose": "company"}
        )
        assert grant.status == "committed", grant
        gid = str(grant.result["grant_id"])
        assert "bot:coder" in SA.grant(c, gid).members
        groups._set_bot(c, "coder", "sales")
        assert "bot:coder" not in SA.grant(c, gid).members


LATER = "2026-10-15T14:00:00.000000Z"


def _software(c, amount=1_000_000):
    """The company's Software budget on 6100, returned with its account id."""
    soft = account(c, "6100")
    made = act(
        c, OWNER, "budget_create", {"name": "Software", "account_id": soft, "amount": amount, "at_limit": "decline"}
    )
    assert made.status == "committed", made
    return str(made.result["budget_id"]), soft


def test_a_revoked_grant_changes_the_brief(books):
    with books.transaction() as c:
        _software(c)
        spend(c, "6100", 5_000, day="2026-10-11")
        granted = act(c, OWNER, "view_grant", {"subject": "human:dan", "what": "expenses", "whose": "company"})
        assert granted.status == "committed", granted
        grant_id = granted.result["grant_id"]
        seen = BR.brief(c, "human:dan", at=AT)
        assert "Unattributed: $50 (1 line)." in seen["lines"], seen
    with books.transaction() as c:
        assert act(c, OWNER, "view_revoke", {"grant_id": grant_id}).status == "committed"
        gone = BR.brief(c, "human:dan", at=LATER)
        assert gone["lines"] == []
        assert gone["changed_since"] == seen["as_of"]


def test_the_on_demand_brief_is_worked_out_again_when_a_grant_is_revoked_under_it(books, monkeypatch):
    """The lines come from a read snapshot: a grant revoked before they are stored means the reader may see less now,
    so they are worked out again and the brief never pairs the old view's lines with the new one."""
    with books.transaction() as c:
        _software(c)
        spend(c, "6100", 5_000, day="2026-10-11")
        granted = act(c, OWNER, "view_grant", {"subject": "human:dan", "what": "expenses", "whose": "company"})
        assert granted.status == "committed", granted
        grant_id = granted.result["grant_id"]
    real, worked = BR.compute, []

    def revoked_meanwhile(c, reader, at):
        lines = real(c, reader, at)
        worked.append(lines)
        if len(worked) == 1:  # the owner revokes while the first snapshot's lines are worked out
            with books.transaction() as w:
                assert act(w, OWNER, "view_revoke", {"grant_id": grant_id}).status == "committed"
        return lines

    monkeypatch.setattr(BR, "compute", revoked_meanwhile)
    got = BR.on_demand(books, "human:dan", at=AT)
    assert "Unattributed: $50 (1 line)." in worked[0], worked
    assert len(worked) == 2 and got["lines"] == worked[1] == []


def test_a_new_book_shows_nothing_to_anyone_but_the_owner(owner_only_books: Store):
    with owner_only_books.read() as c:
        ctx = load(c, AT)
        assert ctx.view(OWNER).everything
        # ben leads Engineering, cara leads Web, eve is a member, coder a bot.
        for who in ("human:ben", "human:cara", "human:eve", "bot:coder"):
            assert not ctx.view(who).sees_anything(), who
        rows = {r["teammate"]: r["default"] for r in tab.access(c, OWNER, AT)["teammates"]}
        assert rows[OWNER] == "everything"
        assert {rows[w] for w in ("human:ben", "human:cara", "human:eve", "bot:coder")} == {"none"}


def test_the_owner_opens_it_by_grant_or_by_default(owner_only_books: Store):
    with owner_only_books.transaction() as c:
        assert act(c, OWNER, "view_grant", {"subject": "human:eve", "what": "expenses", "whose": "own"}).status == (
            "committed"
        )
        ctx = load(c, AT)
        assert ctx.view("human:eve").sees_anything()
        assert not ctx.view("human:fay").sees_anything()
        # A manager grants nothing while managers see only what everyone else does.
        assert act(
            c, "human:cara", "view_grant", {"subject": "human:fay", "what": "expenses", "whose": "own"}
        ).code == ("denied")
        assert act(c, OWNER, "view_defaults_set", {"manager": "team_expenses"}).status == "committed"
        ctx = load(c, AT)
        assert ctx.view("human:cara").teams() == frozenset({"web"})
        assert not ctx.view("human:fay").sees_anything()
        assert act(c, OWNER, "view_defaults_set", {"manager": "none", "member": "own_expenses"}).status == "committed"
        ctx = load(c, AT)
        assert not ctx.view("human:cara").teams()
        assert ctx.view("human:fay").sees_anything()


def test_a_bot_always_sees_its_own_budget_and_nothing_else(owner_only_books: Store):
    w = world(owner_only_books)
    platform_spend(owner_only_books, w["google_ads"], [("2026-10-03", 50_000)], "2026-10-01", "2026-10-15")
    with owner_only_books.read() as c:
        assert not load(c, AT).view("bot:paid-rental-ads").sees_anything()
        own = rows_by_name(c, "bot:paid-rental-ads")
        assert set(own) == {"Rental Google Ad Owner"}
        assert own["Rental Google Ad Owner"]["state"]["actual"] == 50_000  # type: ignore[index]
        assert reads.metric(c, "bot:paid-rental-ads", "budget_remaining", budget_id=w["google"], at=AT)["value"] == (
            250_000
        )
        listed = reads.budget_vs_actual(c, "bot:paid-rental-ads", "2026-10-01", "2026-10-31", at=AT)["budgets"]
        assert [b["name"] for b in listed] == ["Rental Google Ad Owner"]
        # Not another bot's, and not its reports' for the manager bot, which has no budget of its own here.
        assert set(rows_by_name(c, "bot:rental-social-ad-owner")) == {"Rental Social Ads Owner"}
        assert rows_by_name(c, "bot:cmo") == {}
        with pytest.raises(FinanceError) as refused:
            reads.metric(c, "bot:rental-social-ad-owner", "budget_remaining", budget_id=w["google"], at=AT)
        assert refused.value.code == NOT_FOUND
        # Nothing else of Finance: no P&L, and Access counts the budgets My budget lists.
        with pytest.raises(FinanceError):
            reads.records(c, "bot:paid-rental-ads", kind="item")
        rows = {r["teammate"]: r for r in tab.access(c, OWNER, AT)["teammates"]}
        assert rows["bot:paid-rental-ads"]["budgets"] == 1 and rows["bot:cmo"]["budgets"] == 0
        assert rows["bot:paid-rental-ads"]["default"] == "none"


CODER, SELLER = "bot:coder", "bot:seller"


CARA, BEN = "human:cara", "human:ben"


MONTH = ("2026-10-01", "2026-10-31")


def _post(c) -> dict[str, str]:
    ids = {
        name: str(act(c, OWNER, "contact_create", {"name": name, "kind": "vendor"}).result["contact_id"])
        for name in ("Acme Cloud", "Mixed Co", "Payroll Co")
    }
    made = act(
        c,
        OWNER,
        "account_create",
        {"code": "6200", "name": "Payroll", "type": "expense", "parent_id": account(c, "6000")},
    )
    assert made.status == "committed", made.reason
    private = {"account_id": str(made.result["account_id"]), "others_see": "totals"}
    assert act(c, OWNER, "private_lines_set", private).status == "committed"
    spend(c, "6100", 10_000, day="2026-10-05", team="web", teammate=CODER, vendor=ids["Acme Cloud"])
    spend(c, "6100", 5_000, day="2026-10-06", team="web", teammate="human:eve", vendor=ids["Acme Cloud"])
    spend(c, "6100", 2_000, day="2026-10-07", team="web", teammate="human:eve", vendor=ids["Mixed Co"])
    spend(c, "6200", 3_000, day="2026-10-08", team="web", teammate="human:eve", vendor=ids["Mixed Co"])
    spend(c, "6200", 9_000, day="2026-10-09", team="web", teammate="human:eve", vendor=ids["Payroll Co"])
    spend(c, "6100", 4_000, day="2026-10-10", vendor=ids["Acme Cloud"])  # no team, no teammate: Unattributed
    return ids


def _by_vendor(c, who: str) -> dict[str, tuple[int, bool]]:
    """The vendor rows a reader sees, by name: (total, excl). A vendor whose name is hidden has no row."""
    rows = FR.spend_by(c, who, "vendor", *MONTH, top_n=50, at=AT)["rows"]
    return {str(r["label"]): (int(r["amount"]), bool(r.get("excl"))) for r in rows if r["label"]}


def _search(c, who: str, q: str = "") -> dict[str, dict[str, object]]:
    """The vendors a reader's search lists. A reader with no finance view at all is refused (as every kind is), which
    lists nothing."""
    try:
        found = FR.search(c, who, kind="vendor", q=q, at=AT)["results"]
    except FinanceError:
        return {}
    return {str(r["name"]): r for r in found}


@pytest.mark.parametrize("who", [CARA, BEN])
def test_a_manager_sees_the_names_of_their_lines_and_a_private_line_is_left_out_with_excl(books, who):
    with books.transaction() as c:
        _post(c)
        rows = _by_vendor(c, who)
        # Acme's untagged line is not theirs; Mixed Co's payroll line is private to them: the total says excl.
        assert rows == {"Acme Cloud": (15_000, False), "Mixed Co": (2_000, True)}
        assert "Payroll Co" not in rows, "a vendor with only private lines shows nowhere"
        found = _search(c, who)
        assert set(found) == {"Acme Cloud", "Mixed Co"}
        assert found["Mixed Co"]["month"] == {"spend": 2_000, "excl": True, "as_of": AT}


def test_a_vendor_with_only_private_lines_is_hidden_from_search_and_spend(books):
    with books.transaction() as c:
        _post(c)
        for who in (CARA, BEN, CODER, SELLER):
            assert "Payroll Co" not in _search(c, who, "Payroll")
            assert "Payroll Co" not in _by_vendor(c, who)


def test_another_bot_sees_nothing_of_the_vendor(books):
    with books.transaction() as c:
        _post(c)
        assert _by_vendor(c, SELLER) == {}
        assert _search(c, SELLER) == {}


def test_a_revoked_grant_changes_the_next_read(books):
    """Members already see their own expenses by default, so the grant here is the web team's expenses: lines SELLER
    cannot see without it (Acme's 15,000 on Web, plus SELLER's own 1,500 it sees anyway)."""
    with books.transaction() as c:
        ids = _post(c)
        spend(c, "6100", 1_500, day="2026-10-12", teammate=SELLER, vendor=ids["Acme Cloud"])
        assert _by_vendor(c, SELLER) == {"Acme Cloud": (1_500, False)}
        grant = act(
            c,
            OWNER,
            "view_grant",
            {"subject": SELLER, "what": "expenses", "whose": "team", "whose_team": "web"},
        )
        assert grant.status == "committed", grant.reason
        assert _by_vendor(c, SELLER) == {"Acme Cloud": (16_500, False), "Mixed Co": (2_000, True)}
        before = FR.view_version(c)
        assert act(c, OWNER, "view_revoke", {"grant_id": grant.result["grant_id"]}).status == "committed"
        assert FR.view_version(c) == before + 1
        assert _by_vendor(c, SELLER) == {"Acme Cloud": (1_500, False)}


def test_a_grant_asked_for_a_bot_by_slug_goes_to_that_bot_even_if_the_slug_changes_hands(books: Store):
    """A bot's grant waits for a person's OK. The subject is fixed to the bot's id when it is asked: a slug renamed and
    handed to another bot before the OK still grants the bot that was asked about."""
    from backend import hubdb as H
    from backend.modules.finance.finance import actions as FA
    from backend.tests.helpers.finance_oks import give

    with books.transaction() as c:
        c.execute("UPDATE bot_config SET reports_to='bot:finance-owner' WHERE bot='coder'")
        H.rename_bot(c, "coder", "example-web-helper")
        grant = {"subject": "bot:example-web-helper", "what": "expenses", "whose": "own"}
        asked = act(c, "bot:finance-owner", "view_grant", grant)
        assert asked.status == "needs_approval", (asked.code, asked.reason)
        stored = c.execute("SELECT payload FROM fin_actions WHERE id=?", (asked.action_id,)).fetchone()[0]
        assert '"subject": "bot:coder"' in stored
        H.rename_bot(c, "coder", "example-coder-two")
        H.rename_bot(c, "seller", "example-web-helper")
        give(c, asked.approver, asked.approval_id)
        done = FA.approval_decided(c, asked.approval_id, AT)
        assert done.status == "committed", (done.code, done.reason)
        ctx = load(c, AT)
        assert ctx.view("bot:coder").grant_ids == (done.result["grant_id"],) and not ctx.view("bot:seller").grant_ids
