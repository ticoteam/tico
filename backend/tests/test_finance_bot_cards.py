"""Bot cards (spec §8, phase 3) against a fake Mercury: a bot's card is standing and its limit is its budget's; a bot
sees and acts on its own cards only; a decline budget's cutoff freezes them and a purchase over the budget is not held;
a card is saved on vendor accounts by a person, replay-safe, and a bot reads where its card works; a single-use card
waits for a provider that has them; and no card number reaches a payload, a receipt, a read or a tool."""

import json
import re
import threading

import pytest

from backend.modules.finance.finance import actions as FA
from backend.modules.finance.finance import budgeting
from backend.modules.finance.finance import reads as FR
from backend.modules.finance.finance.context import load
from backend.modules.finance.finance.core import validate as V
from backend.modules.finance.finance.core.org import SYSTEM
from backend.modules.finance.finance.store import budgets as SB
from backend.tests.helpers.api import headers  # noqa: F401
from backend.tests.helpers.finance_fixtures import (
    AT,
    MERCURY,
    OWNER,
    FakeMercury,
    account,
    act,
    books,
    connect,
    finance_template,
    spend,
    store,
    sync_once,
)
from clients import hubtools
from clients.tico import APIError
from backend.tests.helpers.finance_oks import give

LATER = "2026-10-15T13:30:00.000000Z"
CARD_NUMBER = re.compile(r"(?<!\d)\d{13,19}(?!\d)")


def _budget(c, name="Tools", amount=50_000, at_limit="decline", **scope):
    payload = {"name": name, "account_id": account(c, "6100"), "amount": amount, "at_limit": at_limit, **scope}
    made = act(c, OWNER, "budget_create", payload)
    assert made.status == "committed", (made.code, made.reason)
    return str(made.result["budget_id"])


def _bot_card(c, budget, bot, amount=20_000, user="user-cara"):
    return act(
        c, OWNER, "card_create", {"holder": bot, "budget_id": budget, "amount": amount, "provider_user_id": user}
    )


def _world(books, fake):
    """Acme's Mercury connected; a 50.00 budget with a 20.00 standing card for each bot, both synced to Mercury (the
    fake answers card-coder and card-seller); both bots granted finance.cards."""
    connect(books, fake)
    fake.queue["create_card"] = [
        {**MERCURY["card_created"], "id": "card-coder", "lastFour": "1111"},
        {**MERCURY["card_created"], "id": "card-seller", "lastFour": "2222"},
    ]
    with books.transaction() as c:
        budget = _budget(c)
        coder = str(_bot_card(c, budget, "bot:coder").result["card_id"])
    sync_once(books, fake)
    with books.transaction() as c:
        seller = str(_bot_card(c, budget, "bot:seller", user="user-dan").result["card_id"])
    sync_once(books, fake)
    with books.transaction() as c:
        for bot in ("bot:coder", "bot:seller"):
            assert act(c, OWNER, "right_grant", {"teammate": bot, "right": "finance.cards"}).status == "committed"
    return budget, coder, seller


def _status(c, card_id):
    return c.execute("SELECT status FROM fin_cards WHERE id=?", (card_id,)).fetchone()[0]


def _ids(found):
    return [str(r["id"]) for r in found["cards"]]


def _walk(value):
    if isinstance(value, dict):
        for k, v in value.items():
            yield str(k)
            yield from _walk(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from _walk(v)
    else:
        yield value


def test_a_bot_card_is_standing_and_its_limit_follows_its_budget(books):
    fake = FakeMercury()
    budget, coder, _ = _world(books, fake)
    assert fake.sent("create_card") == [("user-cara", 20_000), ("user-dan", 20_000)]
    with books.transaction() as c:
        row = c.execute(
            "SELECT holder, kind, provider_card_id, provider_limit FROM fin_cards WHERE id=?", (coder,)
        ).fetchone()
        assert tuple(row) == ("bot:coder", "standing", "card-coder", 20_000)
        # The budget's 50.00 holds both bots' cards (20.00 each): 10.00 of room until the budget grows.
        assert act(c, OWNER, "card_update_limit", {"card_id": coder, "amount": 25_000}).status == "committed"
        assert act(c, OWNER, "card_update_limit", {"card_id": coder, "amount": 35_000}).code == "invalid"
        assert act(c, OWNER, "budget_update", {"budget_id": budget, "amount": 70_000}).status == "committed"
        assert act(c, OWNER, "card_update_limit", {"card_id": coder, "amount": 50_000}).status == "committed"
    sync_once(books, fake, LATER)
    assert fake.sent("card_limit") == [("card-coder", 50_000)]  # the two changes before the send, sent as one
    with books.read() as c:
        assert c.execute("SELECT provider_limit FROM fin_cards WHERE id=?", (coder,)).fetchone()[0] == 50_000


def test_a_bot_card_waits_for_a_finance_admin_and_a_teammate_cannot_issue_one_alone(books):
    fake = FakeMercury()
    connect(books, fake)
    with books.transaction() as c:
        line = _budget(c)
        budget = _budget(c, name="Eng tools", amount=20_000, team="eng", parent_id=line)
        assert act(c, OWNER, "right_grant", {"teammate": "human:ben", "right": "finance.cards"}).status == "committed"
        asked = act(
            c,
            "human:ben",
            "card_create",
            {"holder": "bot:coder", "budget_id": budget, "amount": 5_000, "provider_user_id": "user-cara"},
        )
        assert (asked.status, asked.rule) == ("needs_approval", "rule:bot-card-standing")
        assert asked.approver == OWNER
        assert c.execute("SELECT count(*) FROM fin_cards").fetchone()[0] == 0


def test_a_bot_sees_and_acts_only_on_its_own_cards(books):
    fake = FakeMercury()
    _, coder, seller = _world(books, fake)
    with books.transaction() as c:
        assert _ids(FR.cards(c, "bot:coder")) == [coder]
        assert _ids(FR.cards(c, "bot:seller")) == [seller]
        assert [str(r["id"]) for r in FR.search(c, "bot:coder", kind="card")["results"]] == [coder]
        for kind, payload in (
            ("card_freeze", {"card_id": seller}),
            ("card_unfreeze", {"card_id": seller}),
            ("card_update_limit", {"card_id": seller, "amount": 10_000}),
            ("card_save", {"card_id": seller, "vendor": "Acme Cloud"}),
        ):
            refused = act(c, "bot:coder", kind, payload)
            assert refused.code == "not_found", kind
        assert act(c, "bot:coder", "card_freeze", {"card_id": coder}).status == "committed"
        assert _status(c, coder) == "frozen"


def _frozen_by(c, card_id):
    return c.execute("SELECT freeze_by FROM fin_cards WHERE id=?", (card_id,)).fetchone()[0]


def test_a_cutoff_freeze_lifts_when_a_raise_leaves_room_and_a_raise_short_of_it_does_not(books):
    fake = FakeMercury()
    budget, coder, seller = _world(books, fake)
    with books.transaction() as c:
        spend(c, "6100", 50_000)
        FA.drain_events(c, AT)
        assert _status(c, coder) == "frozen" and _frozen_by(c, coder) == "budget"
        assert act(c, OWNER, "card_unfreeze", {"card_id": coder}).code == "denied"
    sync_once(books, fake, LATER)
    assert sorted(fake.sent("card_state")) == [("card-coder", "freeze"), ("card-seller", "freeze")]
    with books.transaction() as c:
        # 60.00 against 50.00 spent is under the cutoff, so both freezes lift. The 40.00 the cards reserve is not spend,
        # but it still refuses a new hold that no room leaves: a 20.00 hold does not fit (reserves count in remaining).
        assert act(c, OWNER, "budget_update", {"budget_id": budget, "amount": 60_000}).status == "committed"
        assert _status(c, coder) == "active" and _status(c, seller) == "active"
        assert _frozen_by(c, coder) is None and _frozen_by(c, seller) is None
        ctx = load(c, AT)
        refused = budgeting.place(
            ctx,
            budget_scope=budget,
            amount=20_000,
            currency=ctx.book.base_currency,
            source="manual",
            source_id="reserve-check",
            expires_at=None,
        )
        assert not refused.allowed
        assert budgeting.held_amount(ctx, "manual", "reserve-check") == 0
        assert act(c, OWNER, "budget_update", {"budget_id": budget, "amount": 100_000}).status == "committed"
        assert _status(c, coder) == "active" and _status(c, seller) == "active"
        assert act(c, OWNER, "card_unfreeze", {"card_id": coder}).code == "conflict"
    sync_once(books, fake, LATER)
    sent = fake.sent("card_state")
    assert ("card-coder", "unfreeze") in sent and ("card-seller", "unfreeze") in sent


def test_system_work_cannot_lift_a_person_freeze_through_the_action_path(books):
    fake = FakeMercury()
    _, coder, seller = _world(books, fake)
    with books.transaction() as c:
        assert act(c, OWNER, "card_freeze", {"card_id": seller}).status == "committed"
        spend(c, "6100", 50_000)
        FA.drain_events(c, AT)
        refused = act(c, SYSTEM, "card_unfreeze", {"card_id": seller}, key="system-lift-person")
        assert (refused.status, refused.code) == ("failed", "conflict")
        assert _status(c, seller) == "frozen" and _frozen_by(c, seller) == "person"
        assert _frozen_by(c, coder) == "budget"


def test_a_budget_cannot_go_below_its_cards_and_child_budgets(books):
    fake = FakeMercury()
    budget, coder, seller = _world(books, fake)
    with books.transaction() as c:
        assert _budget(c, name="Eng tools", amount=10_000, team="eng", parent_id=budget)
        refused = act(c, OWNER, "budget_update", {"budget_id": budget, "amount": 45_000})
        assert refused.code == "invalid"
        assert "lower these cards first" in refused.reason and "coder" in refused.reason
        assert "seller" in refused.reason and "reserves 200.00" in refused.reason
        assert act(c, OWNER, "budget_update", {"budget_id": budget, "amount": 49_000}).code == "invalid"
        assert act(c, OWNER, "budget_update", {"budget_id": budget, "amount": 50_000}).status == "committed"


def test_a_pause_freezes_the_cards_keeping_allocations_and_a_raise_that_leaves_room_lifts_them(books):
    fake = FakeMercury()
    budget, coder, seller = _world(books, fake)
    with books.transaction() as c:
        assert act(c, OWNER, "card_freeze", {"card_id": coder}).status == "committed"  # a person froze coder
        assert act(c, OWNER, "budget_update", {"budget_id": budget, "amount": 0}).status == "committed"
        assert _status(c, seller) == "frozen" and _frozen_by(c, seller) == "budget"
        assert _frozen_by(c, coder) == "person"
        allocated = c.execute(
            "SELECT amount FROM fin_allocations WHERE budget_id=? AND target_kind='card' ORDER BY target_id", (budget,)
        ).fetchall()
        assert [int(r[0]) for r in allocated] == [20_000, 20_000]
    sync_once(books, fake, LATER)
    assert sorted(fake.sent("card_state")) == [("card-coder", "freeze"), ("card-seller", "freeze")]
    with books.transaction() as c:
        # Nothing is spent, so 40.00 (the cards' reserves exactly) is under the cutoff and the seller's card lifts. The
        # reserves still leave no room for a new hold: a 10.00 hold is refused, and the person's freeze on coder stays.
        assert act(c, OWNER, "budget_update", {"budget_id": budget, "amount": 40_000}).status == "committed"
        assert _status(c, seller) == "active" and _frozen_by(c, seller) is None
        assert _status(c, coder) == "frozen" and _frozen_by(c, coder) == "person"
        ctx = load(c, AT)
        refused = budgeting.place(
            ctx,
            budget_scope=budget,
            amount=10_000,
            currency=ctx.book.base_currency,
            source="manual",
            source_id="reserve-pause",
            expires_at=None,
        )
        assert not refused.allowed
        assert budgeting.held_amount(ctx, "manual", "reserve-pause") == 0
        assert act(c, OWNER, "budget_update", {"budget_id": budget, "amount": 100_000}).status == "committed"
        assert _status(c, seller) == "active" and _frozen_by(c, seller) is None
        assert _status(c, coder) == "frozen" and _frozen_by(c, coder) == "person"
    sync_once(books, fake, LATER)
    sent = fake.sent("card_state")
    assert ("card-seller", "unfreeze") in sent and ("card-coder", "unfreeze") not in sent


def test_a_card_that_used_more_than_its_allocation_reserves_what_it_used(books):
    fake = FakeMercury()
    budget, coder, _ = _world(books, fake)
    with books.transaction() as c:
        ctx = load(c, AT)
        held = budgeting.place(
            ctx,
            budget_scope=budget,
            amount=25_000,
            currency=ctx.book.base_currency,
            source="card",
            source_id="auth-big",
            expires_at=None,
            target=f"card:{coder}",
        )
        assert held.allowed
        # Coder reserves its 25.00 used (not its 20.00 allocation) and seller 20.00: 45.00 in all.
        refused = act(c, OWNER, "budget_update", {"budget_id": budget, "amount": 44_000})
        assert refused.code == "invalid" and "coder" in refused.reason and "reserves 250.00" in refused.reason
        assert act(c, OWNER, "budget_update", {"budget_id": budget, "amount": 45_000}).status == "committed"


def test_a_bot_card_purchase_over_a_decline_budget_is_declined_and_one_within_it_is_held(books):
    fake = FakeMercury()
    _, coder, _ = _world(books, fake)
    with books.transaction() as c:
        spend(c, "6100", 5_000)
        ctx = load(c, AT)
        budget = next(b.id for b in ctx.budgets().values() if b.name == "Tools")
        over = budgeting.place(
            ctx,
            budget_scope=budget,
            amount=30_000,
            currency=ctx.book.base_currency,
            source="card",
            source_id="auth-1",
            expires_at=None,
            target=f"card:{coder}",
        )
        assert (over.allowed, over.action) == (False, "decline")
        assert c.execute("SELECT count(*) FROM fin_holds WHERE source='card'").fetchone()[0] == 0
        within = budgeting.place(
            ctx,
            budget_scope=budget,
            amount=10_000,
            currency=ctx.book.base_currency,
            source="card",
            source_id="auth-2",
            expires_at=None,
            target=f"card:{coder}",
        )
        assert within.allowed and within.hold_id
        assert c.execute("SELECT count(*) FROM fin_holds WHERE source='card'").fetchone()[0] == 1


def _whole_budget_card(books, fake):
    """Tools (50.00, decline) with one bot card whose limit is the whole budget and nothing else on it, so the card runs
    until the money is spent (spec 4.4). The fake answers card-coder."""
    connect(books, fake)
    fake.queue["create_card"] = [{**MERCURY["card_created"], "id": "card-coder", "lastFour": "1111"}]
    with books.transaction() as c:
        budget = _budget(c)
        coder = str(_bot_card(c, budget, "bot:coder", amount=50_000).result["card_id"])
    sync_once(books, fake)
    with books.transaction() as c:
        assert act(c, OWNER, "right_grant", {"teammate": "bot:coder", "right": "finance.cards"}).status == "committed"
    return budget, coder


def _auth(c, budget, card, amount, source_id):
    """A card purchase authorised on `card`: a hold that moves capacity from the card's allocation to held."""
    ctx = load(c, AT)
    return budgeting.place(
        ctx,
        budget_scope=budget,
        amount=amount,
        currency=ctx.book.base_currency,
        source="card",
        source_id=source_id,
        expires_at=None,
        target=f"card:{card}",
    )


def test_a_force_post_past_the_limit_shows_as_over_and_freezes_the_card(books):
    fake = FakeMercury()
    budget, coder = _whole_budget_card(books, fake)
    with books.transaction() as c:
        held = _auth(c, budget, coder, 20_000, "auth-force")
        assert held.allowed
        # Mercury posts a force post in full (spec 8.2): the hold settles at 600.00 with no ledger entry yet.
        assert budgeting.hold_settle(c, held.hold_id, 60_000, at=AT)
        st = budgeting.budget_state(c, budget, AT)
        assert (st.actual, st.spent, st.remaining, st.at_limit) == (0, 60_000, -10_000, True)
        FA.drain_events(c, AT)
        assert _status(c, coder) == "frozen" and _frozen_by(c, coder) == "budget"


def _race(store, n, work):
    barrier, out = threading.Barrier(n), []

    def one(i):
        barrier.wait()
        with store.transaction() as c:
            out.append(work(c, i))

    threads = [threading.Thread(target=one, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    return out


def test_a_saved_card_record_is_replay_safe_and_a_bot_reads_where_its_card_works(books):
    fake = FakeMercury()
    _, coder, seller = _world(books, fake)
    with books.transaction() as c:
        saved = act(c, OWNER, "card_save", {"card_id": coder, "vendor": " Acme Cloud "}, key="save-coder")
        assert (saved.status, saved.result["vendor"], saved.result["vendor_label"]) == (
            "committed",
            "acme cloud",
            "Acme Cloud",
        )
        replay = act(c, OWNER, "card_save", {"card_id": coder, "vendor": " Acme Cloud "}, key="save-coder")
        assert (replay.status, replay.replayed, replay.action_id) == ("committed", True, saved.action_id)
        again = act(c, OWNER, "card_save", {"card_id": coder, "vendor": "acme cloud"}, key="save-again")
        assert again.code == "conflict"
        assert c.execute("SELECT count(*) FROM fin_card_saves").fetchone()[0] == 1
        found = FR.search(c, "bot:coder", kind="card", filters={"vendor": "ACME CLOUD"})["results"]
        assert [str(r["id"]) for r in found] == [coder]
        saved_on = found[0]["saved_on"]
        assert [(s["vendor"], s["label"], s["saved_by"]) for s in saved_on] == [("acme cloud", "Acme Cloud", OWNER)]
        assert FR.search(c, "bot:coder", kind="card", filters={"vendor": "Other Co"})["results"] == []
        assert FR.search(c, "bot:seller", kind="card", filters={"vendor": "Acme Cloud"})["results"] == []
        assert (
            act(c, OWNER, "card_unsave", {"card_id": coder, "vendor": "Acme Cloud"}, key="unsave").status == "committed"
        )
        assert FR.search(c, "bot:coder", kind="card", filters={"vendor": "Acme Cloud"})["results"] == []
        again_off = act(c, OWNER, "card_unsave", {"card_id": coder, "vendor": "Acme Cloud"}, key="unsave-2")
        assert again_off.code == "conflict"
        assert (
            act(c, OWNER, "card_save", {"card_id": coder, "vendor": "Acme Cloud"}, key="save-back").status
            == "committed"
        )
        assert tuple(c.execute("SELECT count(*), sum(active) FROM fin_card_saves").fetchone()) == (1, 1)
        asked = act(c, "bot:coder", "card_save", {"card_id": coder, "vendor": "Partner Shop"}, key="bot-save")
        assert (asked.status, asked.rule) == ("needs_approval", "default:bot-card-vendor")


def test_saving_a_card_at_a_vendor_twice_at_once_records_it_once(books):
    fake = FakeMercury()
    _, coder, _ = _world(books, fake)
    done = _race(
        books, 2, lambda c, i: act(c, OWNER, "card_save", {"card_id": coder, "vendor": "Acme Cloud"}, key=f"race-{i}")
    )
    assert sorted(r.status for r in done) == ["committed", "failed"]
    with books.read() as c:
        assert c.execute("SELECT count(*) FROM fin_card_saves").fetchone()[0] == 1


def test_no_card_number_is_taken_stored_or_read_back(books):
    fake = FakeMercury()
    budget, coder, _ = _world(books, fake)
    typed = "4242 4242 4242 4242"
    with books.transaction() as c:
        for kind, payload in (
            (
                "card_create",
                {
                    "holder": "bot:coder",
                    "budget_id": budget,
                    "amount": 5_000,
                    "provider_user_id": "u",
                    "card_number": typed,
                },
            ),
            ("card_save", {"card_id": coder, "vendor": "Acme", "note": typed}),
            ("card_update_limit", {"card_id": coder, "amount": 9_000, "cvc": "123"}),
        ):
            refused = act(c, OWNER, kind, payload, key=f"typed-{kind}")
            assert (refused.status, refused.code) == ("failed", "invalid"), kind
        assert FA.receipt_payload(c, "card_save", {"card_id": coder, "vendor": typed}) == {
            "refused": FA.CARD_NUMBER_REFUSED
        }
        # Fields join on newlines: a space would glue one field's digits onto the next once spaces are removed below,
        # and a random id's digits could then read as a card number.
        stored = "\n".join(
            str(v)
            for table in ("fin_actions", "fin_cards", "fin_card_saves")
            for row in c.execute(f"SELECT * FROM {table}").fetchall()
            for v in tuple(row)
        )
        assert typed.replace(" ", "") not in stored.replace(" ", "")
        assert not CARD_NUMBER.search(stored.replace(" ", ""))
        outputs = [
            FR.cards(c, "bot:coder"),
            FR.cards(c, OWNER),
            FR.search(c, "bot:coder", kind=None),
            FR.search(c, OWNER, kind="card"),
            FA.help(),
        ]
    for output in outputs:
        for item in _walk(output):
            assert str(item).replace(" ", "") != typed.replace(" ", ""), item
            assert not CARD_NUMBER.search(str(item).replace(" ", "")), item
        assert not {
            k
            for k in _walk(output)
            if isinstance(k, str) and k.lower() in {"number", "card_number", "pan", "cvc", "cvv", "security_code"}
        }
    for tool in ("tico_finance_card_fill", "tico_finance_search"):
        fields = set(hubtools.BY_NAME[tool]["inputSchema"]["properties"])
        assert not {"number", "card_number", "pan", "cvc", "cvv"} & fields
    with pytest.raises(APIError) as refused:
        hubtools.BY_NAME["tico_finance_card_fill"]["fn"](
            None, {"card_id": coder, "merchant": "shop.example", "amount": 5_000}
        )
    assert refused.value.code == "not_available"


def _stored_digits(c):
    """Every digit the action log, the card rows and the saved-card records hold, as one string."""
    text = " ".join(
        str(v)
        for table in ("fin_actions", "fin_cards", "fin_card_saves")
        for row in c.execute(f"SELECT * FROM {table}").fetchall()
        for v in tuple(row)
    )
    return re.sub(r"\D", "", text)


def test_a_card_number_is_refused_however_its_digits_are_spaced_or_followed(books):
    fake = FakeMercury()
    _, coder, _ = _world(books, fake)
    for typed in (
        "4242  4242  4242  4242",
        "4242\t4242 4242-4242",
        "4242\u00a04242\u00a04242\u00a04242",
        "4242 4242 4242 4242 123",
        "4242-4242-4242-4242",
    ):
        assert V.has_card_number({"vendor": typed}), typed
        with books.transaction() as c:
            refused = act(c, OWNER, "card_save", {"card_id": coder, "vendor": typed})
            assert (refused.status, refused.code, refused.reason) == ("failed", "invalid", FA.CARD_NUMBER_REFUSED), (
                typed
            )
    with books.read() as c:
        assert "4242424242424242" not in _stored_digits(c)
    # Ordinary text with digits in it, and a number that fails Luhn, stay as they are.
    assert not V.has_card_number("4242 4242 4242 4241")
    assert not V.has_card_number("order 2026-10-31 ref 0001")
    assert not V.has_card_number({"budget_id": "ab4222222222222cd", "card_id": "12345678-1234-1234-1234-123456789012"})


def test_a_cvc_typed_as_free_text_is_refused_and_never_stored(books):
    """§8.3, §13: a CVC is never stored, logged or sent to a model, whatever sentence it is typed into."""
    for typed in ("CVC 123", "cvc: 4567", "CVV2=123", "CVC123", "security code 987", "cvc is 123"):
        assert V.has_card_number({"memo": typed}), typed
    # CSC alone is not a card code: a memo can name a year or an invoice with it (only CVC, CVV and security code are).
    for text in (
        "invoice 123 for cvc work",
        "CVC check passed on 3 runs",
        "security code 123456",
        "order 2026-10-31 ref 0001",
        "CSC 2026",
    ):
        assert not V.has_card_number({"memo": text}), text
    with books.transaction() as c:
        budgets = c.execute("SELECT count(*) FROM fin_budgets").fetchone()[0]
        refused = act(
            c,
            OWNER,
            "budget_create",
            {"name": "CVC 123", "account_id": account(c, "6100"), "amount": 10_000, "at_limit": "decline"},
        )
        assert (refused.status, refused.code, refused.reason) == ("failed", "invalid", FA.CARD_NUMBER_REFUSED)
        assert c.execute("SELECT count(*) FROM fin_budgets").fetchone()[0] == budgets
        assert c.execute("SELECT count(*) FROM fin_actions WHERE payload LIKE '%CVC%'").fetchone()[0] == 0


def test_a_card_number_in_a_route_payload_never_reaches_the_idempotency_receipt(api, monkeypatch):
    """store.mutate hashes the body it is given as the receipt: a card number must not be in that body."""
    from backend.store import Store

    given, original = [], Store.mutate

    def spy(self, *args, **kwargs):
        given.append(repr(args) + repr(kwargs))
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Store, "mutate", spy)
    body = {"kind": "card_save", "payload": {"card_id": "card-none", "vendor": 4242424242424242}}
    refused = api.post("/api/v2/finance/actions", json=body, headers=headers("ana-test")).json()
    assert refused["status"] == "failed" and "4242424242424242" not in repr(refused)
    assert given and not any("4242424242424242" in text for text in given)


def test_an_unfreeze_refusal_names_only_budgets_the_asker_can_see(books):
    fake = FakeMercury()
    budget, _, _ = _world(books, fake)  # Tools: 50.00, decline; coder and seller hold 40.00 of it
    with books.transaction() as c:
        eng = _budget(c, name="Eng tools", amount=10_000, team="eng", parent_id=budget)
        kid = str(_bot_card(c, eng, "bot:coder", amount=5_000).result["card_id"])
        spend(c, "6100", 50_000)  # Tools at its cutoff: spend, not the reserves, holds the cards
        FA.drain_events(c, AT)
        assert _status(c, kid) == "frozen" and _frozen_by(c, kid) == "budget"
        # The bot holds its card but has no view of Tools, the budget above it: the refusal does not name it.
        refused = act(c, "bot:coder", "card_unfreeze", {"card_id": kid})
        assert (refused.status, refused.code) == ("denied", "denied")
        assert "Tools" not in refused.reason
        assert refused.reason == "a budget above this one is used up; raise it before unfreezing"
        assert "Tools budget is used up" in act(c, OWNER, "card_unfreeze", {"card_id": kid}).reason


def test_a_child_budget_cannot_push_its_parents_cards_past_the_parent(books):
    fake = FakeMercury()
    budget, _, _ = _world(books, fake)  # Tools 500.00, decline; coder and seller cards 200.00 each
    with books.transaction() as c:
        made = act(
            c,
            OWNER,
            "budget_create",
            {
                "name": "Ops tools",
                "account_id": account(c, "6100"),
                "vendor": "Acme Cloud",
                "parent_id": budget,
                "amount": 20_000,
            },
        )
        assert (made.status, made.code) == ("failed", "invalid") and "reserve 600.00" in made.reason  # 400 + 200
        eng = str(
            act(
                c,
                OWNER,
                "budget_create",
                {
                    "name": "Eng tools",
                    "account_id": account(c, "6100"),
                    "team": "eng",
                    "parent_id": budget,
                    "amount": 500,
                },
            ).result["budget_id"]
        )
        raised = act(c, OWNER, "budget_update", {"budget_id": eng, "amount": 20_000})  # 400 + 200
        assert (raised.status, raised.code) == ("failed", "invalid") and "reserve 600.00" in raised.reason
        assert act(c, OWNER, "budget_update", {"budget_id": eng, "amount": 9_000}).status == "committed"  # 400 + 90
        # A later version of the child is fit on its own day too: 400.00 of cards + 110.00 is over Tools' 500.00.
        later = act(c, OWNER, "budget_update", {"budget_id": eng, "amount": 11_000, "effective_from": "2026-11-01"})
        assert (later.status, later.code) == ("failed", "invalid") and "reserve 510.00" in later.reason
        ok = act(c, OWNER, "budget_update", {"budget_id": eng, "amount": 10_000, "effective_from": "2026-11-01"})
        assert ok.status == "committed"  # 400 + 100


def test_a_card_number_entered_as_a_tax_id_is_refused_before_it_is_sealed(books):
    with books.transaction() as c:
        before = c.execute("SELECT count(*) FROM fin_contacts").fetchone()[0]
        for typed in (4242424242424242, "4242 4242 4242 4242"):
            refused = act(c, OWNER, "contact_create", {"name": "Acme Shop", "kind": "vendor", "tax_id": typed})
            assert (refused.status, refused.code, refused.reason) == ("failed", "invalid", V.CARD_NUMBER_REFUSED)
        assert c.execute("SELECT count(*) FROM fin_contacts").fetchone()[0] == before
        assert "4242424242424242" not in _stored_digits(c)
        assert (
            act(c, OWNER, "contact_create", {"name": "Acme Shop", "kind": "vendor", "tax_id": "12-3456789"}).status
            == "committed"
        )


def test_a_routed_raise_must_fit_every_ancestor_with_its_cards_not_only_its_parent(books):
    """Codex P2: a routed raise raises the parent and checks the parent's cards, but not the first unchanged ancestor
    above it. Company 1,000.00 with 600.00 of cards; Software 300.00 under it; Engineering 300.00 under Software. Raising
    Engineering to 500.00 raises Software to 500.00, and Company would then reserve 1,100.00: refused, not routed. Once
    Company is 1,200.00 the same raise fits, and goes to Software's owner."""
    fake = FakeMercury()
    connect(books, fake)
    with books.transaction() as c:
        company = _budget(c, name="Company", amount=100_000)
        assert _bot_card(c, company, "bot:coder", amount=30_000).status == "committed"
        assert _bot_card(c, company, "bot:seller", amount=30_000, user="user-dan").status == "committed"
        software = _budget(c, name="Software", amount=30_000, team="eng", parent_id=company)
        eng = _budget(c, name="Engineering", amount=30_000, team="eng", vendor="Acme Cloud", parent_id=software)
        assert act(c, OWNER, "budget_update", {"budget_id": software, "owner": "human:dan"}).status == "committed"
        refused = act(c, OWNER, "budget_update", {"budget_id": eng, "amount": 50_000}, key="grand-refused")
        assert (refused.status, refused.code) == ("failed", "invalid"), (refused.status, refused.code, refused.reason)
        assert "Company" in refused.reason, refused.reason
        amounts = {
            bid: max(SB.versions(c, [bid])[bid], key=lambda v: (v.effective_from, v.version)).amount
            for bid in (company, software, eng)
        }
        assert amounts == {company: 100_000, software: 30_000, eng: 30_000}
        assert act(c, OWNER, "budget_update", {"budget_id": company, "amount": 120_000}).status == "committed"
        asked = act(c, OWNER, "budget_update", {"budget_id": eng, "amount": 50_000}, key="grand-fits")
        assert (asked.status, asked.approver) == ("needs_approval", "human:dan"), (asked.code, asked.reason)
        give(c, "human:dan", asked.approval_id)
        done = FA.approval_decided(c, asked.approval_id, AT)
        assert done is not None and done.status == "committed", done and done.reason
        amounts = {
            bid: max(SB.versions(c, [bid])[bid], key=lambda v: (v.effective_from, v.version)).amount
            for bid in (company, software, eng)
        }
        assert amounts == {company: 120_000, software: 50_000, eng: 50_000}


def test_a_hold_inside_a_child_counts_once_against_the_parents_teammate_allocation(books):
    """A teammate's allocation on a parent reserves only what that teammate uses outside the children: a hold for them on a
    child sits inside the child's amount, which the parent already counts. Parent 1,000.00 with a 500.00 child and a 100.00
    teammate allocation for eve, and a 300.00 hold for eve on the child. The parent needs 600.00 (500.00 of child and
    100.00 of allocation): lowering it to 700.00 commits, lowering it to 599.00 is refused."""
    connect(books, FakeMercury())
    with books.transaction() as c:
        parent = _budget(c, name="Parent", amount=100_000)
        child = _budget(c, name="Child", amount=50_000, team="eng", parent_id=parent)
        made = act(
            c,
            OWNER,
            "allocation_set",
            {"budget_id": parent, "target_kind": "teammate", "target_id": "human:eve", "amount": 10_000},
        )
        assert made.status == "committed", (made.status, made.reason)
        held = FA.hold_place(
            c,
            budget_scope=child,
            amount=30_000,
            currency="USD",
            source="run",
            source_id="run-eve",
            expires_at=None,
            target="teammate:human:eve",
            at=AT,
        )
        assert held.allowed, held
        lowered = act(c, OWNER, "budget_update", {"budget_id": parent, "amount": 70_000}, key="child-hold-700")
        assert lowered.status == "committed", (lowered.status, lowered.code, lowered.reason)
        refused = act(c, OWNER, "budget_update", {"budget_id": parent, "amount": 59_900}, key="child-hold-599")
        assert (refused.status, refused.code) == ("failed", "invalid"), (refused.status, refused.code, refused.reason)
