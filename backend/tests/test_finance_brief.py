"""What changed (backend/modules/finance/finance/brief.py): the lines a reader is handed are cut to what they see. A
spending bot gets its own budget and no company lines, a person with no finance view gets none, and a revoked grant
changes the brief, even one revoked while the on-demand brief is being worked out."""

from backend.modules.finance.finance import brief as BR
from backend.tests.helpers.finance_fixtures import AT, OWNER, account, act, books, finance_template, spend, store

LATER = "2026-10-15T14:00:00.000000Z"


def _software(c, amount=1_000_000):
    """The company's Software budget on 6100, returned with its account id."""
    soft = account(c, "6100")
    made = act(
        c, OWNER, "budget_create", {"name": "Software", "account_id": soft, "amount": amount, "at_limit": "decline"}
    )
    assert made.status == "committed", made
    return str(made.result["budget_id"]), soft


def _coder_budget(c, parent: str, soft: str, amount: int = 50_000, team: str = "") -> None:
    """The coding bot's ad budget ($500 by default) under `parent`, on `team` when it nests under a team's budget."""
    mine = act(
        c,
        OWNER,
        "budget_create",
        {
            "name": "Coder ads",
            "account_id": soft,
            "teammate": "bot:coder",
            "parent_id": parent,
            "amount": amount,
            "at_limit": "warn",
            **({"team": team} if team else {}),
        },
    )
    assert mine.status == "committed", mine


def test_a_spending_bot_sees_only_its_own_budget_and_no_company_lines(books):
    with books.transaction() as c:
        parent, soft = _software(c)
        _coder_budget(c, parent, soft)
        spend(c, "6100", 25_000, day="2026-10-10", teammate="bot:coder")
        got = BR.brief(c, "bot:coder", at=AT)
        assert got["lines"][0].startswith("Budget: Coder ads · $500. Spent $250 (50%). Pace $"), got
        assert not any(line.startswith(("Cash", "Burn", "Unattributed", "Watch")) for line in got["lines"]), got
        # A bot with no budget and no slice gets no lines, so its turn is handed no Finance block.
        assert BR.brief(c, "bot:finance-owner", at=AT)["lines"] == []
    assert BR.turn_start(books, "bot:finance-owner") is None


def test_a_person_with_no_finance_view_gets_no_lines(books):
    with books.transaction() as c:
        _software(c)
        spend(c, "6100", 25_000, day="2026-10-10")
        assert BR.brief(c, "human:eve", at=AT)["lines"] == []
    assert BR.turn_start(books, "human:eve") is None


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
