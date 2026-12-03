"""What changed (backend/modules/finance/finance/brief.py): the lines a reader is handed are cut to what they see (a spending bot its own
budget, a manager bot its team's budget, over-pace teammates and the team's unattributed spend, the owner the company's
cash, burn and unattributed spend, a person with no view none). The brief is cached per reader (same numbers keep
`as_of`; a change in the reader's slice moves it and sets `changed_since`; a revoked grant changes it), and a turn start
is handed the lines only when they differ from the ones that reader was last handed."""

from backend.modules.finance.finance import brief as BR
from backend.tests.helpers.finance_fixtures import AT, OWNER, account, act, books, finance_template, spend, store

LATER = "2026-10-15T14:00:00.000000Z"
LATEST = "2026-10-15T15:00:00.000000Z"
COLLEAGUE = "bot:seller"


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


def test_owner_brief_has_budget_cash_burn_and_unattributed(books):
    with books.transaction() as c:
        _software(c)
        spend(c, "6100", 25_000, day="2026-10-10")  # untagged: no team, no teammate
        got = BR.brief(c, OWNER, at=AT)
    lines = got["lines"]
    assert any(line.startswith("Budget: Software · $10,000. Spent $250") for line in lines), lines
    assert any(line.startswith("Cash $") for line in lines), lines
    assert any(line.startswith("Burn $") and "this month" in line for line in lines), lines
    assert "Unattributed: $250 (1 line)." in lines, lines
    assert len(lines) <= BR.MAX_LINES and all(len(line) <= BR.LINE_CHARS for line in lines)
    assert got["as_of"] == AT and got["changed_since"] is None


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


def test_a_budget_pacing_past_its_amount_reads_over_budget(books):
    with books.transaction() as c:
        parent, soft = _software(c)
        _coder_budget(c, parent, soft, amount=50_000)
        spend(c, "6100", 25_000, day="2026-10-10", teammate="bot:coder")  # half a month spent: paces past $500
        over = BR.brief(c, "bot:coder", at=AT)["lines"][0]
        assert over.endswith(", over budget."), over
        made = act(
            c,
            OWNER,
            "budget_create",
            {
                "name": "Small",
                "account_id": soft,
                "teammate": "bot:seller",
                "parent_id": parent,
                "amount": 1_000_000,
                "at_limit": "warn",
            },
        )
        assert made.status == "committed", made
        spend(c, "6100", 1_000, day="2026-10-10", teammate="bot:seller")  # $10 spent: far under $10,000
        under = BR.brief(c, "bot:seller", at=AT)["lines"][0]
        assert under.startswith("Budget: Small · $10,000. Spent $10"), under
        assert "over budget" not in under, under


def test_a_manager_bot_sees_the_team_budget_its_over_pace_teammates_and_its_unattributed_spend(books):
    with books.transaction() as c:
        parent, soft = _software(c)
        web = act(
            c,
            OWNER,
            "budget_create",
            {
                "name": "Web",
                "account_id": soft,
                "team": "web",
                "parent_id": parent,
                "amount": 900_000,
                "at_limit": "warn",
            },
        )
        assert web.status == "committed", web
        _coder_budget(c, str(web.result["budget_id"]), soft, team="web")  # nests under Web: no sibling overlap
        granted = act(
            c, OWNER, "view_grant", {"subject": COLLEAGUE, "what": "expenses", "whose": "team", "whose_team": "web"}
        )
        assert granted.status == "committed", granted
        spend(c, "6100", 25_000, day="2026-10-10", team="web", teammate="bot:coder")
        spend(c, "6100", 14_000, day="2026-10-12", team="web")  # a team's spend with no teammate: $140
        got = BR.brief(c, COLLEAGUE, at=AT)
    lines = got["lines"]
    assert any(line.startswith("Team: Web · $9,000. Spent $") for line in lines), lines
    # The coder's budget paces past $500: a manager sees it by name, with its pace.
    assert any(line.startswith("Over pace: coder (Coder ads: pace $") and "vs $500)" in line for line in lines), lines
    assert "Unattributed in your team: $140 (1 line)." in lines, lines
    assert not any(line.startswith(("Cash", "Burn", "Unattributed:")) for line in lines), lines


def test_a_person_with_no_finance_view_gets_no_lines(books):
    with books.transaction() as c:
        _software(c)
        spend(c, "6100", 25_000, day="2026-10-10")
        assert BR.brief(c, "human:eve", at=AT)["lines"] == []
    assert BR.turn_start(books, "human:eve") is None


def test_same_numbers_keep_as_of_and_a_change_in_the_slice_moves_it(books):
    with books.transaction() as c:
        _software(c)
        spend(c, "6100", 25_000, day="2026-10-10")
        first = BR.brief(c, OWNER, at=AT)
    with books.transaction() as c:
        again = BR.brief(c, OWNER, at=LATER)
        assert again["lines"] == first["lines"]
        assert again["as_of"] == first["as_of"], "same numbers keep the time they were worked out"
        assert again["changed_since"] is None
    with books.transaction() as c:
        spend(c, "6100", 12_000, day="2026-10-12")  # a new posted line in the owner's slice
        moved = BR.brief(c, OWNER, at=LATEST)
    assert moved["lines"] != first["lines"]
    assert moved["as_of"] == LATEST
    assert moved["changed_since"] == first["as_of"]


def test_a_line_outside_the_readers_slice_leaves_their_brief_alone(books):
    with books.transaction() as c:
        parent, soft = _software(c)
        _coder_budget(c, parent, soft)
        spend(c, "6100", 25_000, day="2026-10-10", teammate="bot:coder")
        first = BR.brief(c, "bot:coder", at=AT)
    with books.transaction() as c:
        spend(c, "6100", 12_000, day="2026-10-12", teammate=COLLEAGUE)  # the seller's spend, not the coder's
        same = BR.brief(c, "bot:coder", at=LATER)
    assert same["lines"] == first["lines"]
    assert same["as_of"] == first["as_of"] and same["changed_since"] is None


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


def test_turn_start_hands_lines_only_when_the_fingerprint_changed(books, monkeypatch):
    with books.transaction() as c:
        _software(c)
        spend(c, "6100", 25_000, day="2026-10-10")
    first = BR.turn_start(books, OWNER, at=AT)
    assert first is not None and first["lines"], first
    real, writes = books.transaction, []

    def counted(*a, **k):
        writes.append(1)
        return real(*a, **k)

    monkeypatch.setattr(books, "transaction", counted)
    assert BR.turn_start(books, OWNER, at=LATER) is None, "same numbers, already handed: nothing this turn"
    assert writes == [], "an unchanged turn start reads and compares, and takes no write lock"
    monkeypatch.undo()
    with books.transaction() as c:
        spend(c, "6100", 12_000, day="2026-10-12")
    again = BR.turn_start(books, OWNER, at=LATEST)
    assert again is not None and again["lines"] != first["lines"]
    assert again["changed_since"] == first["as_of"]


def test_an_on_demand_brief_does_not_use_up_the_turn_start_hand_off(books):
    with books.transaction() as c:
        parent, soft = _software(c)
        _coder_budget(c, parent, soft)
        spend(c, "6100", 25_000, day="2026-10-10", teammate="bot:coder")
        asked = BR.brief(c, "bot:coder", at=AT)  # tico_finance_brief answers on demand
        assert asked["lines"]
    handed = BR.turn_start(books, "bot:coder", at=LATER)  # the turn start still gets them: nothing was handed yet
    assert handed is not None and handed["lines"] == asked["lines"]


def test_an_install_without_finance_hands_no_lines_and_never_fails_a_turn(store):
    with store.transaction() as c:
        assert BR.compute(c, OWNER, AT) == []
    assert BR.turn_start(store, "bot:coder", at=AT) is None


def test_a_failing_read_hands_no_lines_instead_of_failing_the_turn(books, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("a finance read broke")

    monkeypatch.setattr(BR, "compute", boom)
    assert BR.turn_start(books, OWNER, at=AT) is None


def test_the_on_demand_brief_works_out_its_lines_outside_the_write_lock(books, monkeypatch):
    """GET /api/v2/finance/brief: working the lines out reads the whole ledger. Inside a write transaction it held the
    write lock for minutes on a big company, and every other write (an email's preview, an OK) answered `busy`."""
    with books.transaction() as c:
        _software(c)
        spend(c, "6100", 25_000, day="2026-10-10")
    real, writing = BR.compute, []

    def watched(c, reader, at):
        writing.append(bool(getattr(c, "write_transaction", False)))
        return real(c, reader, at)

    monkeypatch.setattr(BR, "compute", watched)
    first = BR.on_demand(books, OWNER, at=AT)
    again = BR.on_demand(books, OWNER, at=LATER)
    assert writing == [False, False], "the lines are read in a snapshot, not under the write lock"
    assert first["lines"] and again["lines"] == first["lines"]
    assert again["as_of"] == first["as_of"] == AT, "the brief is still stored, and same numbers keep their time"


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


def test_a_turn_start_whose_brief_moves_under_it_hands_nothing_and_the_next_one_hands_the_lines(books, monkeypatch):
    """Lines worked out in a snapshot are stored only if the brief and the views are as the snapshot read them. When
    another turn start of the same reader stores between, twice, this one hands nothing and records nothing handed,
    so the lines are never handed twice nor lost: the next turn start hands them."""
    with books.transaction() as c:
        _software(c)
        spend(c, "6100", 25_000, day="2026-10-10")
    real, kept = BR.compute, []

    def raced(c, reader, at):
        lines = real(c, reader, at)
        with books.transaction() as w:  # a brief stored meanwhile (the people page, another turn's start)
            other = [f"Earlier line {len(kept)}"]
            BR._save(w, reader, other, BR.fingerprint(other), AT, BR._row(w, reader), deliver=False)
        kept.append(lines)
        return lines

    monkeypatch.setattr(BR, "compute", raced)
    assert BR.turn_start(books, OWNER, at=AT, also=lambda c, got: kept.append("kept")) is None
    assert len(kept) == 2 and "kept" not in kept
    monkeypatch.undo()
    handed = BR.turn_start(books, OWNER, at=LATER)
    assert handed is not None and BR.fingerprint(handed["lines"]) == BR.fingerprint(kept[0])


def test_a_turn_start_whose_lines_were_handed_skips_the_ledger_read_until_something_it_keys_on_moves(
    books, monkeypatch
):
    """Every claim's turn start used to work the lines out again (the ledger and bank feeds, seconds on a big company)
    only to find them handed already. Within REFRESH_SECONDS it now reads nothing, while a grant, an on-demand brief
    with new lines, a new day, or the refresh time running out works them out again."""
    with books.transaction() as c:
        _software(c)
        spend(c, "6100", 25_000, day="2026-10-10")
        granted = act(c, OWNER, "view_grant", {"subject": "human:dan", "what": "expenses", "whose": "company"})
        assert granted.status == "committed", granted
    real, worked = BR.compute, []

    def counted(c, reader, at):
        worked.append(at)
        return real(c, reader, at)

    monkeypatch.setattr(BR, "compute", counted)
    first = BR.turn_start(books, "human:dan", at="2026-10-15T12:00:00.000000Z")
    assert first is not None and "Unattributed: $250 (1 line)." in first["lines"], first
    assert BR.turn_start(books, "human:dan", at="2026-10-15T12:01:00.000000Z") is None
    assert len(worked) == 1, "handed a minute ago and nothing it keys on moved: not worked out again"

    # A ledger change waits for the refresh time; then the next turn start hands it.
    with books.transaction() as c:
        spend(c, "6100", 12_000, day="2026-10-12")
    assert BR.turn_start(books, "human:dan", at="2026-10-15T12:02:00.000000Z") is None
    assert len(worked) == 1
    moved = BR.turn_start(books, "human:dan", at="2026-10-15T12:05:01.000000Z")
    assert len(worked) == 2 and moved is not None and "Unattributed: $370 (2 lines)." in moved["lines"], moved

    # A grant revoked: the view version moves, so the very next turn start works the lines out (and hands them).
    with books.transaction() as c:
        assert act(c, OWNER, "view_revoke", {"grant_id": granted.result["grant_id"]}).status == "committed"
    assert BR.turn_start(books, "human:dan", at="2026-10-15T12:06:00.000000Z") is None
    assert len(worked) == 3, "a revoke works the lines out at once"

    # An on-demand brief that stored new lines moves the stored fingerprint: the next turn start hands them.
    with books.transaction() as c:
        spend(c, "6100", 7_000, day="2026-10-13")
    asked = BR.on_demand(books, OWNER, at="2026-10-15T12:07:00.000000Z")
    BR.turn_start(books, OWNER, at="2026-10-15T12:07:30.000000Z")  # handed; remembered
    with books.transaction() as c:
        spend(c, "6100", 3_000, day="2026-10-13")
    again = BR.on_demand(books, OWNER, at="2026-10-15T12:08:00.000000Z")
    assert again["lines"] != asked["lines"]
    before = len(worked)
    handed = BR.turn_start(books, OWNER, at="2026-10-15T12:08:30.000000Z")
    assert len(worked) == before + 1 and handed is not None and handed["lines"] == again["lines"]

    # A new day works the lines out again, however soon.
    before = len(worked)
    assert BR.turn_start(books, OWNER, at="2026-10-15T23:59:00.000000Z") is None
    assert BR.turn_start(books, OWNER, at="2026-10-15T23:59:30.000000Z") is None
    assert len(worked) == before + 1
    BR.turn_start(books, OWNER, at="2026-10-16T00:00:10.000000Z")
    assert len(worked) == before + 2, "a new day works the lines out"


def test_a_turn_start_that_handed_nothing_after_a_failure_remembers_nothing(books, monkeypatch):
    """A failed or raced turn start records nothing handed, so the next turn start works the lines out and hands them,
    however soon it comes."""
    with books.transaction() as c:
        _software(c)
        spend(c, "6100", 25_000, day="2026-10-10")

    def boom(*_a, **_k):
        raise RuntimeError("a finance read broke")

    monkeypatch.setattr(BR, "compute", boom)
    assert BR.turn_start(books, OWNER, at=AT) is None
    monkeypatch.undo()
    handed = BR.turn_start(books, OWNER, at="2026-10-15T12:00:30.000000Z")
    assert handed is not None and handed["lines"]
