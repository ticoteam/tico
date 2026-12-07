"""Budgets and holds: trees that never over-allocate, holds that reserve in the whole tree (seeded property test),
settle and release that never count twice, settlement that never fails for budget reasons, and two holds racing for
the last dollars."""

import json
import random
import threading
from dataclasses import replace
from datetime import date

import pytest

from backend import task_asks
from backend.modules.finance.finance import actions as FA
from backend.modules.finance.finance import reads as FR
from backend.modules.finance.finance.context import load
from backend.modules.finance.finance.core import budgets as B
from backend.modules.finance.finance.core.errors import FinanceError
from backend.modules.finance.finance.store import budgets as SB
from backend.tests.helpers.finance_fixtures import (
    open_views,
    AT,
    OWNER,
    account,
    act,
    books,
    budget,
    finance_template,
    spend,
    store,
)  # noqa: F401
from backend.tests.helpers.finance_oks import give
from backend import usage_limits
from backend.modules.finance.finance import mirror as M


def _tree(c, parent_amount=10_000, kids=(("web", 6_000), ("sales", 4_000)), under=None):
    """A Software budget with a child per team, under `under` if given; the ids (parent, {team: child})."""
    soft = account(c, "6100")
    root = act(
        c,
        OWNER,
        "budget_create",
        {"name": "Software", "account_id": soft, "amount": parent_amount, "at_limit": "decline", "parent_id": under},
    )
    assert root.status == "committed", root
    pid = str(root.result["budget_id"])
    out = {}
    for team, amount in kids:
        body = {"name": f"Software {team}", "account_id": soft, "team": team, "parent_id": pid, "at_limit": "decline"}
        r = act(c, OWNER, "budget_create", body if amount is None else {**body, "amount": amount})
        assert r.status == "committed", r
        out[team] = str(r.result["budget_id"])
    return pid, out


def _sees_parent(c, who: str) -> None:
    """Give `who` the company's expenses, so the parent budget's figures are true for them. A change that passes the
    parent then asks the parent's owner (§4.4). Without the view, figure_route hides the fit and the install owner
    decides every amount."""
    assert act(c, OWNER, "view_grant", {"subject": who, "what": "expenses", "whose": "company"}).status == "committed"


def test_children_never_pass_the_parent_and_siblings_never_overlap(books):
    with books.transaction() as c:
        pid, kids = _tree(c)
        soft = account(c, "6100")
        over = act(
            c,
            OWNER,
            "budget_create",
            {"name": "More", "account_id": soft, "team": "eng", "parent_id": pid, "amount": 1},
        )
        assert over.code == "invalid"  # eng contains web: overlap
        assert "overlaps" in over.reason or "total" in over.reason
        lower = act(c, OWNER, "budget_update", {"budget_id": pid, "amount": 9_999})
        assert lower.code == "invalid" and "children" in lower.reason
        assert act(c, OWNER, "budget_update", {"budget_id": kids["web"], "amount": 5_000}).status == "committed"
        assert act(c, OWNER, "budget_update", {"budget_id": pid, "amount": 9_000}).status == "committed"
        assert FA.budget_for(c, account_id=soft, teammate="human:eve", at=AT) == kids["web"]
        assert FA.budget_for(c, account_id=soft, team="eng", at=AT) == pid
        assert FA.budget_for(c, account_id=account(c, "6900"), at=AT) == budget(c, "Other expenses")
        assert FA.budget_for(c, account_id=account(c, "1000"), at=AT) is None


def _latest(c, budget_id):
    """The version in force last: the highest (effective day, version)."""
    return max(SB.versions(c, [budget_id])[budget_id], key=lambda v: (v.effective_from, v.version))


def test_approving_a_child_that_passes_its_parent_raises_the_parent_by_the_excess(books):
    with books.transaction() as c:
        pid, kids = _tree(c)
        assert act(c, OWNER, "budget_update", {"budget_id": pid, "owner": "human:ben"}).status == "committed"
        change = {"budget_id": kids["web"], "amount": 6_500}  # 500 over the parent's 10,000 with sales at 4,000
        preview = act(c, OWNER, "budget_update", change, dry_run=True)
        assert (preview.status, preview.approver) == ("needs_approval", "human:ben")
        summary = str(preview.impact["summary"])
        assert "Software web" in summary and "raise Software" in summary
        grow = act(c, OWNER, "budget_update", change)
        assert (grow.status, grow.approver) == ("needs_approval", "human:ben")
        give(c, "human:ben", grow.approval_id)
        done = FA.approval_decided(c, grow.approval_id, AT)
        assert done is not None and done.status == "committed"
        assert (_latest(c, kids["web"]).amount, _latest(c, pid).amount) == (6_500, 10_500)
        assert _latest(c, pid).effective_from == _latest(c, kids["web"]).effective_from


def test_a_scoped_requesters_approval_never_carries_the_raise_amount(books):
    with books.transaction() as c:
        pid, kids = _tree(c)
        assert act(c, OWNER, "budget_update", {"budget_id": pid, "owner": "human:dan"}).status == "committed"
        grow = act(c, "human:cara", "budget_update", {"budget_id": kids["web"], "amount": 6_500})
        assert grow.status == "needs_approval"
        # The raise is 10,500, and 10,500 less Cara's 6,500 would show sales' 4,000. Neither she nor Dan's view holds it.
        payload = json.dumps(task_asks.grant(c, grow.approval_id)["content"])
        assert "raise_to" not in payload and "raise_check" not in payload
        assert "10500" not in payload and "105.00" not in payload


def test_a_grandparent_refusal_names_no_budget_a_scoped_asker_cannot_see(books):
    with books.transaction() as c:
        company = act(
            c,
            OWNER,
            "budget_create",
            {"name": "Company", "account_id": account(c, "6000"), "amount": 10_000, "at_limit": "decline"},
        )
        pid, kids = _tree(c, under=str(company.result["budget_id"]))
        # Company is outside Cara's view, so her change gets the one outcome for any amount (no refusal that names it).
        asked = act(c, "human:cara", "budget_update", {"budget_id": kids["web"], "amount": 6_500})
        assert asked.status == "needs_approval" and "Company" not in repr(asked)
        owner = act(c, OWNER, "budget_update", {"budget_id": kids["web"], "amount": 6_500})
        assert owner.status == "failed" and "raise Company first" in owner.reason


def test_a_manager_gets_one_outcome_for_every_set_aside_under_a_parent_they_cannot_see(books):
    """Web (100.00) is Cara's under Software (100.00), which covers Sales too and which she cannot see. Sales has spent
    40.00 on Software's line, so Software has 60.00 left for the owner. Her set-asides of 60.00 and 60.01 used to differ:
    the first fit and the second was refused, which gave Software's 60.00 away. Now both wait for an approver with no
    amount, and the owner still sees the refusal of 60.01."""
    with books.transaction() as c:
        pid, kids = _tree(c, parent_amount=10_000, kids=(("web", 10_000),))
        spend(c, "6100", 4_000, team="sales")
        assert (
            act(c, OWNER, "right_grant", {"teammate": "human:cara", "right": "finance.budgets"}).status == "committed"
        )
        ask = {"budget_id": kids["web"], "target_kind": "gateway_key", "target_id": "gw-1"}
        six = act(c, "human:cara", "allocation_set", {**ask, "amount": 6_000}, "dry-6000", dry_run=True)
        seven = act(c, "human:cara", "allocation_set", {**ask, "amount": 6_001}, "dry-6001", dry_run=True)
        owner_six = act(c, OWNER, "allocation_set", {**ask, "amount": 6_000}, "owner-6000", dry_run=True)
        owner_seven = act(c, OWNER, "allocation_set", {**ask, "amount": 6_001}, "owner-6001", dry_run=True)
    assert (six.status, seven.status) == ("needs_approval", "needs_approval"), (six, seven)
    assert (six.approver, seven.approver) == (OWNER, OWNER)
    assert owner_six.status == "committed"
    assert (owner_seven.code, owner_seven.reason) == ("invalid", "it does not fit: Software has 6000 left")


def test_a_grandparent_hidden_by_private_lines_is_not_named_when_the_rest_is_visible(books):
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
        company = act(
            c,
            OWNER,
            "budget_create",
            {"name": "Company", "account_id": account(c, "6000"), "amount": 10_000, "at_limit": "decline"},
        )
        _, kids = _tree(c, under=str(company.result["budget_id"]))
        assert act(c, OWNER, "view_grant", {"subject": "human:dan", "what": "everything"}).status == "committed"
        # Dan sees Software and its teams, but Company covers the private payroll line, so its name stays out.
        refused = act(c, "human:dan", "budget_update", {"budget_id": kids["web"], "amount": 6_001})
        assert refused.status == "failed" and refused.reason == "it does not fit: not enough left"
        owner = act(c, OWNER, "budget_update", {"budget_id": kids["web"], "amount": 6_001})
        assert owner.status == "failed" and "raise Company first" in owner.reason


def test_random_holds_never_let_children_pass_the_parent(books):
    rng = random.Random(7)
    with books.transaction() as c:
        pid, kids = _tree(c, 10_000, (("web", None), ("sales", 6_000)))  # web is bounded only by its parent
        live: dict[str, int] = {}  # in the order placed: hold ids are random, so the seed alone fixes the run
        allowed = refused = 0
        for n in range(200):
            roll = rng.random()
            if roll < 0.6 or not live:
                team = rng.choice(["web", "sales"])
                d = FA.hold_place(
                    c,
                    budget_scope=kids[team],
                    amount=rng.randint(1, 2_500),
                    currency="USD",
                    source="run",
                    source_id=f"r{n}",
                    expires_at=None,
                    at=AT,
                )
                if d.allowed:
                    live[str(d.hold_id)] = int(
                        c.execute("SELECT amount FROM fin_holds WHERE id=?", (d.hold_id,)).fetchone()[0]
                    )
                    allowed += 1
                else:
                    assert d.action == "decline"
                    refused += 1
            elif roll < 0.8:
                hid = rng.choice(list(live))
                FA.hold_settle(c, hid, rng.randint(0, live.pop(hid)), at=AT)  # at most what was held
            else:
                hid = rng.choice(list(live))
                del live[hid]
                assert FA.hold_release(c, hid, at=AT)
            parent = FA.budget_state(c, pid, AT)
            children = [FA.budget_state(c, k, AT) for k in kids.values()]
            assert parent.held == sum(s.held for s in children)
            assert parent.held <= 10_000 and children[1].held <= 6_000
        assert allowed > 20 and refused > 20


def test_settle_and_release_never_count_twice(books):
    with books.transaction() as c:
        ai = budget(c, "AI services")
        assert act(c, OWNER, "budget_update", {"budget_id": ai, "amount": 1_000}).status == "committed"
        d = FA.hold_place(
            c, budget_scope=ai, amount=400, currency="USD", source="run", source_id="r1", expires_at=None, at=AT
        )
        again = FA.hold_place(
            c, budget_scope=ai, amount=400, currency="USD", source="run", source_id="r1", expires_at=None, at=AT
        )
        assert d.allowed and again.hold_id == d.hold_id
        assert FA.budget_state(c, ai, AT).held == 400
        FA.hold_settle(c, str(d.hold_id), 300, at=AT)
        assert not FA.hold_release(c, str(d.hold_id), at=AT)
        assert (FA.budget_state(c, ai, AT).held, FA.budget_state(c, ai, AT).actual) == (300, 0)
        posted = spend(c, "5100", 300, source_id="day-1")
        FA.hold_settle(c, str(d.hold_id), 300, entry_id=str(posted["entry_id"]), at=AT)
        s = FA.budget_state(c, ai, AT)
        assert (s.held, s.actual, s.remaining) == (0, 300, 700)


def test_settlement_past_the_budget_is_accepted_and_shows_as_over(books):
    with books.transaction() as c:
        ai = budget(c, "AI services")
        act(c, OWNER, "budget_update", {"budget_id": ai, "amount": 1_000})
        d = FA.hold_place(
            c,
            budget_scope={"account_id": account(c, "5100"), "teammate": "bot:coder"},
            amount=900,
            currency="USD",
            source="run",
            source_id="big",
            expires_at=None,
            at=AT,
        )
        assert d.allowed and d.budget_id == ai
        assert FA.hold_settle(c, str(d.hold_id), 2_500, at=AT)
        spend(c, "5100", 400)
        s = FA.budget_state(c, ai, AT)
        assert s.remaining == 1_000 - 2_500 - 400 and s.at_limit
        refused = FA.hold_place(
            c, budget_scope=ai, amount=1, currency="USD", source="run", source_id="next", expires_at=None, at=AT
        )
        assert not refused.allowed and refused.action == "decline" and refused.limit_budget_id == ai
        names = {r[0] for r in c.execute("SELECT name FROM fin_events WHERE subject=?", (ai,))}
        assert names == {"finance.budget.warn", "finance.budget.cutoff"}


def test_allocations_set_aside_and_rollover_carries_unused(books):
    with books.transaction() as c:
        pid, kids = _tree(c, 10_000, (("web", 10_000),))
        assert (
            act(
                c,
                OWNER,
                "allocation_set",
                {"budget_id": kids["web"], "target_kind": "teammate", "target_id": "bot:coder", "amount": 4_000},
            ).status
            == "committed"
        )
        assert FA.budget_state(c, pid, AT).remaining == 6_000
        too_much = act(
            c,
            OWNER,
            "allocation_set",
            {"budget_id": kids["web"], "target_kind": "teammate", "target_id": "human:eve", "amount": 6_001},
        )
        assert too_much.code == "invalid"
        mine = FA.hold_place(
            c,
            budget_scope={"account_id": account(c, "6100"), "teammate": "bot:coder"},
            amount=9_000,
            currency="USD",
            source="run",
            source_id="coder",
            expires_at=None,
            at=AT,
        )
        assert mine.allowed  # its own 4,000 plus the 6,000 free
        other = FA.hold_place(
            c,
            budget_scope={"account_id": account(c, "6100"), "teammate": "human:eve"},
            amount=1_001,
            currency="USD",
            source="run",
            source_id="eve",
            expires_at=None,
            at=AT,
        )
        assert not other.allowed
        roll = act(
            c,
            OWNER,
            "budget_create",
            {
                "name": "Video roll",
                "account_id": account(c, "5200"),
                "amount": 1_000,
                "rollover": "unused",
                "parent_id": None,
                "effective_from": "2026-08-01",
            },
        )
        assert roll.code == "invalid"  # Video production already has a root budget


def test_budget_vs_actual_prorates_a_monthly_budget_over_weeks(books):
    with books.transaction() as c:
        ai = budget(c, "AI services")
        act(c, OWNER, "budget_update", {"budget_id": ai, "amount": 31_000, "effective_from": "2026-10-01"})
        spend(c, "5100", 1_200, day="2026-10-06")
        out = FR.budget_vs_actual(c, OWNER, "2026-10-05", "2026-10-11", "week", at=AT)
        row = next(r for r in out["budgets"] if r["id"] == ai)
        assert row["budget"] == [7_000] and row["actual"] == [1_200]


def test_two_holds_racing_for_the_last_dollars(books):
    with books.transaction() as c:
        ai = budget(c, "AI services")
        act(c, OWNER, "budget_update", {"budget_id": ai, "amount": 1_000})
    barrier = threading.Barrier(2)
    results: list[FA.HoldDecision] = []

    def claim(n: int) -> None:
        barrier.wait()
        with books.transaction() as c:
            results.append(
                FA.hold_place(
                    c,
                    budget_scope=ai,
                    amount=600,
                    currency="USD",
                    source="run",
                    source_id=f"race{n}",
                    expires_at=None,
                    at=AT,
                )
            )

    threads = [threading.Thread(target=claim, args=(n,)) for n in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert sorted(r.allowed for r in results) == [False, True]
    with books.read() as c:
        assert FA.budget_state(c, ai, AT).held == 600


def test_impacts_and_errors_show_only_numbers_the_actor_may_see(books):
    with books.transaction() as c:
        pid, kids = _tree(c, 10_000, (("eng", 6_000), ("sales", None)))
        spend(c, "6100", 5_000, team="sales")  # Software has 5,000 left; Engineering 6,000
        for right in ("finance.book", "finance.budgets"):
            act(c, OWNER, "right_grant", {"teammate": "human:ben", "right": right})
        act(c, OWNER, "view_grant", {"subject": "human:ben", "what": "bs_lines", "account_ids": [account(c, "1000")]})
        dry = act(
            c,
            "human:ben",
            "journal",
            {
                "date": "2026-10-03",
                "lines": [
                    {"account_id": account(c, "6100"), "amount": 100, "tags": {"team": "web"}},
                    {"account_id": account(c, "1000"), "amount": -100},
                ],
            },
            dry_run=True,
        )
        assert [b["budget_id"] for b in dry.impact["budgets"]] == [kids["eng"]]  # not company-wide Software
        # Software is outside Ben's view, so his set-aside over what Software has left is asked, with no amount.
        over = act(
            c,
            "human:ben",
            "allocation_set",
            {"budget_id": kids["eng"], "target_kind": "teammate", "target_id": "bot:coder", "amount": 5_500},
        )
        assert over.status == "needs_approval" and over.approver == OWNER
        assert (
            "5000"
            in act(
                c,
                OWNER,
                "allocation_set",
                {"budget_id": kids["eng"], "target_kind": "teammate", "target_id": "bot:coder", "amount": 5_500},
            ).reason
        )


def test_a_settled_hold_draws_its_allocation_down_once(books):
    with books.transaction() as c:
        soft = act(c, OWNER, "budget_create", {"name": "Software", "account_id": account(c, "6100"), "amount": 100})
        bid = str(soft.result["budget_id"])
        act(
            c,
            OWNER,
            "allocation_set",
            {"budget_id": bid, "target_kind": "teammate", "target_id": "bot:coder", "amount": 100},
        )
        d = FA.hold_place(
            c,
            budget_scope=bid,
            amount=100,
            currency="USD",
            source="card",
            source_id="t1",
            expires_at=None,
            target="teammate:bot:coder",
            at=AT,
        )
        assert d.allowed
        FA.post_entry(
            c,
            {
                "date": "2026-10-10",
                "source": "import",
                "source_id": "t1",
                "lines": [
                    {"account_id": account(c, "6100"), "amount": 100, "tags": {"teammate": "bot:coder"}},
                    {"account_id": account(c, "1000"), "amount": -100},
                ],
            },
            hold_ids=[str(d.hold_id)],
            at=AT,
        )
        s = FA.budget_state(c, bid, AT)
        assert (s.actual, s.held, s.remaining) == (100, 0, 0)


def test_an_overlap_refusal_names_a_sibling_only_where_the_asker_may_see_it(books):
    with books.transaction() as c:
        acct = account(c, "6100")
        tools = {"name": "Tools", "account_id": acct, "amount": 50_000}
        root = str(act(c, OWNER, "budget_create", tools).result["budget_id"])
        eng = str(
            act(
                c,
                OWNER,
                "budget_create",
                {"name": "Eng tools", "account_id": acct, "team": "eng", "parent_id": root, "amount": 10_000},
            ).result["budget_id"]
        )
        ctx = load(c, AT)
        budgets = ctx.budgets()
        twin = replace(budgets[eng], id="twin", name="Twin")  # the same scope under the same parent
        with pytest.raises(FinanceError) as hidden:
            B.check(twin, budgets, ctx.accounts, ctx.org)
        assert hidden.value.message == "it overlaps another budget"
        with pytest.raises(FinanceError) as shown:
            B.check(twin, budgets, ctx.accounts, ctx.org, seen=lambda b: True)
        assert shown.value.message == "it overlaps budget Eng tools"


def test_a_fit_refusal_keeps_no_amounts_and_a_replay_gives_the_viewer_its_sentence_back(books):
    with books.transaction() as c:
        acct = account(c, "6100")
        tools = {"name": "Tools", "account_id": acct, "amount": 50_000}
        root = str(act(c, OWNER, "budget_create", tools).result["budget_id"])
        eng = str(
            act(
                c,
                OWNER,
                "budget_create",
                {"name": "Eng tools", "account_id": acct, "team": "eng", "parent_id": root, "amount": 10_000},
            ).result["budget_id"]
        )
        # A child under Eng tools: lowering Eng tools below it is refused outright (it is not routed to an owner).
        act(
            c,
            OWNER,
            "budget_create",
            {"name": "Web tools", "account_id": acct, "team": "web", "parent_id": eng, "amount": 6_000},
        )
        refused = act(c, OWNER, "budget_update", {"budget_id": eng, "amount": 5_000}, key="too-small")
        assert refused.status == "failed" and "Eng tools" in refused.reason and "6000" in refused.reason, refused
        stored = c.execute("SELECT reason FROM fin_actions WHERE id=?", (refused.action_id,)).fetchone()[0]
        assert stored == "it does not fit: not enough left"
        replay = act(c, OWNER, "budget_update", {"budget_id": eng, "amount": 5_000}, key="too-small")
        assert replay.replayed and replay.reason == refused.reason


def test_a_rule_that_names_the_finance_approver_never_lets_them_approve_their_own_raise(books):
    # Cara owns Software and is the finance approver; a rule asks a finance admin for every budget change. Her raise
    # goes to the owner, the finance admin who is not the requester, and nothing moves until the owner decides.
    with books.transaction() as c:
        pid, kids = _tree(c)
        _sees_parent(c, "human:cara")
        assert act(c, OWNER, "budget_update", {"budget_id": pid, "owner": "human:cara"}).status == "committed"
        FA.setup(c, OWNER, AT, finance_approver="human:cara")
        open_views(c)
        rule = act(
            c,
            OWNER,
            "rule_create",
            {
                "name": "Budget changes",
                "when": {"kind": "budget_update"},
                "outcome": {"outcome": "needs_approval", "who": "finance_admin"},
                "examples": [{"input": {"kind": "budget_update"}, "expect": "needs_approval"}],
            },
        )
        assert rule.status == "committed", rule
        grow = act(c, "human:cara", "budget_update", {"budget_id": kids["web"], "amount": 6_500})
        assert (grow.status, grow.approver) == ("needs_approval", OWNER)
        assert (_latest(c, kids["web"]).amount, _latest(c, pid).amount) == (6_000, 10_000)
        give(c, OWNER, grow.approval_id)
        done = FA.approval_decided(c, grow.approval_id, AT)
        assert done is not None and done.status == "committed"
        assert (_latest(c, kids["web"]).amount, _latest(c, pid).amount) == (6_500, 10_500)


def test_a_set_aside_adds_only_the_part_its_target_does_not_already_hold(books):
    """A live 4,000 hold for a Gateway key already counts against a 10,000 budget, so setting that key aside at 7,000 adds
    3,000 to the reserve (4,000 held and 3,000 unspent), not the whole 7,000. Totals up to 10,000 fit; 10,001 does not."""
    with books.transaction() as c:
        bid = str(
            act(
                c, OWNER, "budget_create", {"name": "Gateway", "account_id": account(c, "6900"), "amount": 10_000}
            ).result["budget_id"]
        )
        assert FA.hold_place(
            c,
            budget_scope=bid,
            amount=4_000,
            currency="USD",
            source="run",
            source_id="gw-run",
            expires_at=None,
            target="gateway_key:gw-1",
            at=AT,
        ).allowed
        ask = {"budget_id": bid, "target_kind": "gateway_key", "target_id": "gw-1"}
        assert act(c, OWNER, "allocation_set", {**ask, "amount": 7_000}).status == "committed"
        s = FA.budget_state(c, bid, AT)
        assert (s.held, s.remaining) == (7_000, 3_000), s
        assert act(c, OWNER, "allocation_set", {**ask, "amount": 10_000}, dry_run=True).status == "committed"
        over = act(c, OWNER, "allocation_set", {**ask, "amount": 10_001}, dry_run=True)
        assert over.code == "invalid" and "3000 left" in over.reason, over


def test_a_past_period_budget_amount_is_refused_on_create_and_update(books):
    """§12: only future periods are editable, so an amount dated into a closed past period is refused."""
    with books.transaction() as c:
        past = act(
            c,
            OWNER,
            "budget_create",
            {"name": "Software", "account_id": account(c, "6100"), "amount": 5_000, "effective_from": "2026-09-01"},
        )
        assert past.code == "invalid" and "past period" in past.reason
        made = act(c, OWNER, "budget_create", {"name": "Software", "account_id": account(c, "6100"), "amount": 5_000})
        assert made.status == "committed", made.reason
        again = act(
            c,
            OWNER,
            "budget_update",
            {"budget_id": budget(c, "Software"), "amount": 6_000, "effective_from": "2026-09-01"},
        )
        assert again.code == "invalid" and "past period" in again.reason


def test_an_edit_that_lands_in_a_closed_month_is_flagged_on_its_snapshot(books):
    """§10: a mirrored edit made inside a closed month is flagged on that month's close snapshot, with the amounts left
    out. The snapshot's totals are not touched."""
    with books.transaction() as c:
        spend(c, "5100", 1_000, day="2026-09-05")
        assert act(c, OWNER, "close_period", {"month": "2026-09"}).status == "committed"
        sep = FR.pnl(c, OWNER, "2026-09-01", "2026-09-30", at=AT)
        assert sep["snapshot"] == {"month": "2026-09", "restatements": 0}
        M._restate(c, load(c, AT), "2026-09-05", "added", None, None, None, "ext-1", AT)  # what a mirror edit does
        flagged = FR.pnl(c, OWNER, "2026-09-01", "2026-09-30", at=AT)
        assert flagged["snapshot"] == {"month": "2026-09", "restatements": 1}
        assert flagged["expense"] == sep["expense"]


def test_a_team_budget_at_its_cutoff_pauses_that_teams_bot(books):
    """§9 check: a team's decline budget at its limit holds that team's bot (usage limits read every budget on the bot's
    path). The Gateway key cap is company-wide, so the team budget does not set it (a spec question, see the report)."""
    from datetime import datetime, timezone

    with books.transaction() as c:
        ai = budget(c, "AI services")
        act(c, OWNER, "budget_update", {"budget_id": ai, "amount": 100})
        act(
            c,
            OWNER,
            "budget_create",
            {
                "name": "AI web",
                "account_id": account(c, "5100"),
                "team": "web",
                "parent_id": ai,
                "amount": 50,
                "at_limit": "decline",
            },
        )
        spend(c, "5100", 51, team="web")
        cut = usage_limits.budget_cutoff(c, "coder", at=datetime(2026, 10, 15, 12, tzinfo=timezone.utc))
        assert cut is not None and cut["name"] == "AI web"
        assert usage_limits.budget_cutoff(c, "seller", at=datetime(2026, 10, 15, 12, tzinfo=timezone.utc)) is None


def test_a_gateway_key_allocation_reserves_but_pauses_no_bot_until_the_ai_budget_is_spent(books):
    """Spec 4.4 and 9: a Gateway key's allocation sets money aside on AI services. The reserve is not spend, so it pauses
    no bot, does not cut the Gateway key cap, and does not refuse a bot's run: the run goes ahead on the spend room left
    and its hold counts as spend. Spend that reaches the budget does both, and the refused run reads the pause reason."""
    from datetime import datetime, timezone

    from backend.modules.finance.finance import jobs
    from backend.modules.finance.finance import limits

    at = datetime(2026, 10, 15, 12, tzinfo=timezone.utc)
    with books.transaction() as c:
        ai = budget(c, "AI services")
        act(c, OWNER, "budget_update", {"budget_id": ai, "amount": 100})
        assert (
            act(
                c,
                OWNER,
                "allocation_set",
                {"budget_id": ai, "target_kind": "gateway_key", "target_id": "gw-1", "amount": 100},
            ).status
            == "committed"
        )
        assert usage_limits.budget_cutoff(c, "coder", at=at) is None
        assert usage_limits.budget_cutoff(c, "seller", at=at) is None
        assert limits.cutoffs(c, AT).of("coder") is None
        assert jobs.cap_wanted(c, AT)[0] == "clear"
        # The reserve fills the budget's remaining, but the run is work: it goes ahead, held against the spend room.
        held = FA.run_hold(c, "coder", "job-coder", at=AT)
        assert held.hold_id and not held.refused
        assert FA.budget_state(c, ai, AT).spent == 5
        assert usage_limits.budget_cutoff(c, "coder", at=at) is None
        spend(c, "5100", 100)
        cut = usage_limits.budget_cutoff(c, "coder", at=at)
        assert cut is not None and cut["name"] == "AI services"
        assert jobs.cap_wanted(c, AT)[0] == "cut"
        # At the cutoff the next run is refused, and the bot reads the usage pause reason (execution.py claim refusal).
        refused = FA.run_hold(c, "coder", "job-coder-2", at=AT)
        assert refused.refused and refused.budget == "AI services"
        assert usage_limits.blocked(c, "coder", at=at)
        paused = usage_limits.over(c, "coder", at=at)
        assert paused["scope"] == "budget" and usage_limits.why(paused) == "Paused: AI services budget reached"
