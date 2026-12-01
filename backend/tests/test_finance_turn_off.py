"""Turning Finance off (A-6, backend/modules/finance/finance/turn_off.py and backend/module_state.py):

- the preflight counts Finance's nine hard blockers from its own tables, each with who resolves it and where, plus the
  warnings that do not block (open bills, rules using Finance actions), and calls no provider;
- while Finance turns off (Ready included), a new money obligation is refused with "Finance is being turned off", and
  what winds Finance down still runs (a card freeze, a card adopted, a budget edit, a lower card limit);
- the final check at a start runs before Finance's workers and routes, in one write and with no network: nothing open
  turns Finance off (soft holds released, the inbox and events kept), a blocker reopened before the restart keeps it
  turning off and tells the owner;
- On -> Off -> On keeps every fin_* table's row count;
- back On, the catch-up syncs in full first, then drains what was kept, skipping what the sync read fresher.

Synthetic fixtures; the fake Mercury stands in for the bank."""

import json
import socket
import sqlite3
import threading
from contextlib import closing, contextmanager

import pytest
from fastapi.testclient import TestClient

from backend import module_state
from backend.app import create_app
from backend.modules.finance.finance import jobs
from backend.modules.finance.finance import lifespan as finance_lifespan
from backend.modules.finance.finance import turn_off as T
from backend.modules.finance.finance.store import tico as finance_tico
from backend.store import Store
from backend.tests.helpers.api import headers
from backend.tests.helpers.company import seed
from backend.tests.helpers.finance_banking import _card_for_eve
from backend.tests.helpers.finance_fixtures import (  # noqa: F401 - fixtures
    ACME_ADDRESS,
    AT,
    OWNER,
    FakeMercury,
    act,
    books,
    budget,
    connect,
    finance_template,
    store,
    sync_once,
)

LATER = "2026-10-16T09:00:00.000000Z"
FENCED = "Finance is being turned off"
NINE = ["approvals", "given_oks", "payments", "transfers", "outbox", "card_writes", "cards", "bills", "gateway_key"]


_filled = iter(range(10**9))


def row(path, table, **values):
    """One row written straight to the file (foreign keys off), every NOT NULL column without a default filled in."""
    with closing(sqlite3.connect(path)) as c:
        c.execute("PRAGMA foreign_keys=OFF")
        for _cid, name, kind, notnull, default, _pk in c.execute(f"PRAGMA table_info({table})").fetchall():
            if notnull and default is None and name not in values:
                values[name] = 1 if ("INT" in kind.upper()) else f"{name}-{table}-{next(_filled)}"
        names = ", ".join(values)
        c.execute(f"INSERT INTO {table} ({names}) VALUES ({', '.join('?' * len(values))})", tuple(values.values()))
        c.commit()


def counts(found):
    return {b["id"]: b["count"] for b in found["blockers"]}


def turning_off(store, off_at_restart=False):
    store.update_module_state("finance", OWNER, state="turning_off", off_at_restart=off_at_restart)


@contextmanager
def no_network(monkeypatch):
    """Any socket connect fails the test: the code under it reads SQLite only."""

    def refuse(*a, **k):
        pytest.fail(f"a network call was made: {a!r}")

    with monkeypatch.context() as m:
        m.setattr(socket.socket, "connect", refuse)
        m.setattr(socket, "create_connection", refuse)
        m.setattr(socket, "getaddrinfo", refuse)
        yield


def readiness(store):
    with store.read() as c:
        return module_state.readiness(c, "finance", store.settings)


def finance_rows(path):
    with closing(sqlite3.connect(path)) as c:
        names = [
            r[0]
            for r in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'fin\\_%' ESCAPE '\\'")
        ]
        return {name: c.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0] for name in names}


def notices(path):
    with closing(sqlite3.connect(path)) as c:
        return [r[0] for r in c.execute("SELECT body FROM messages WHERE kind='notice' ORDER BY rowid")]


# ------------------------------------------------------------------------------------------------ the preflight
def test_the_preflight_counts_each_of_the_nine_blockers_with_its_owner_and_link_and_calls_no_provider(
    books, monkeypatch
):
    path = books.settings.db_path
    with no_network(monkeypatch):
        empty = readiness(books)
    assert [b["id"] for b in empty["blockers"]] == NINE
    assert empty["checked"] is True and empty["ready"] is True and set(counts(empty).values()) == {0}

    row(
        path,
        "fin_actions",
        id="a-wait",
        kind="payment_create",
        payload="{}",
        status="needs_approval",
        approval_id="ok-1",
    )
    row(path, "fin_actions", id="a-given", kind="journal", payload="{}", status="needs_approval", approval_id="ok-2")
    row(path, "fin_actions", id="a-done", kind="journal", payload="{}", status="committed")
    given = {"ok-1": "waiting", "ok-2": "ok"}
    monkeypatch.setattr(finance_tico, "ok_standing", lambda c, rid: given[rid])
    for i, status in enumerate(("queued", "sending", "awaiting_bank_approval", "submitted", "unknown", "settled")):
        row(path, "fin_payments", id=f"p{i}", status=status, amount=100, method="ach", mode="direct")
    for i, status in enumerate(("queued", "submitted", "unknown", "posted", "failed")):
        row(
            path,
            "fin_transfers",
            id=f"t{i}",
            status=status,
            amount=100,
            from_money_account_id="m1",
            to_money_account_id="m2",
        )
    row(path, "fin_outbox", id="o1", op="card_sync", status="pending")
    row(path, "fin_outbox", id="o2", op="journal", status="failed", unknown=1)
    row(path, "fin_outbox", id="o3", op="journal", status="sent")
    row(path, "fin_cards", id="c-pending", kind="standing", status="frozen", sync_status="pending")
    row(path, "fin_cards", id="c-uncertain", kind="standing", status="frozen", provider_status="uncertain")
    row(path, "fin_cards", id="c-active", kind="standing", status="active", sync_status="ok", last4="4242")
    row(path, "fin_cards", id="c-canceled", kind="standing", status="canceled", sync_status="pending")
    row(path, "fin_bills", id="b-scheduled", status="scheduled")
    row(path, "fin_bills", id="b-open", status="open")
    with books.transaction() as c:  # the Gateway key's cutoff, pushed and landed, for the current key
        jobs.cap_record(c, {"pushed": "cut", "status": "ok", "for": "key-now", "month": AT[:7]}, AT)
    monkeypatch.setattr(T, "current_key", lambda c, settings: "key-now")
    monkeypatch.setattr(jobs, "cap_wanted", lambda c, at=None: ("cut", AT[:7]))

    with no_network(monkeypatch):
        found = readiness(books)
    assert counts(found) == {
        "approvals": 1,
        "given_oks": 1,
        "payments": 5,  # settled is final
        "transfers": 3,
        "outbox": 2,  # pending, and failed but unknown
        "card_writes": 2,  # a canceled card's write blocks nothing
        "cards": 1,
        "bills": 1,
        "gateway_key": 1,
    }
    assert found["ready"] is False
    by_id = {b["id"]: b for b in found["blockers"]}
    assert {b["owner"] for b in found["blockers"]} == {OWNER}
    assert by_id["payments"]["note"] == "Waiting on the bank, usually 1-3 business days"
    assert by_id["payments"]["resolve"] == "/company/finance?tab=payables"
    assert by_id["approvals"]["resolve"] == "/needs-you"
    assert [i["id"] for i in by_id["approvals"]["items"]] == ["a-wait"]
    assert [i["id"] for i in by_id["given_oks"]["items"]] == ["a-given"]
    assert [i["id"] for i in by_id["cards"]["items"]] == ["c-active"]
    assert "Recorded cut" in by_id["gateway_key"]["note"]
    assert [w["id"] for w in found["warnings"]] == ["open_bills"]
    assert found["warnings"][0]["label"] == "Bills you'll track elsewhere"


def test_a_retired_gateway_key_never_blocks_and_a_pending_or_unknown_cutoff_does(books, monkeypatch):
    monkeypatch.setattr(T, "current_key", lambda c, settings: "key-now")
    monkeypatch.setattr(jobs, "cap_wanted", lambda c, at=None: ("cut", AT[:7]))

    def key(state):
        with books.transaction() as c:
            jobs.cap_record(c, state, AT)
        return counts(readiness(books))["gateway_key"]

    assert key({"pushed": "cut", "status": "ok", "for": "key-before"}) == 0  # retired: another key's cut
    assert key({"pushed": "cut", "status": "ok", "for": "key-now", "claimed_at": AT}) == 1  # unknown
    assert key({"pushed": "clear", "status": "ok", "for": "key-now"}) == 1  # pending: the budget wants a cut
    monkeypatch.setattr(jobs, "cap_wanted", lambda c, at=None: ("clear", AT[:7]))
    assert key({"pushed": "clear", "status": "ok", "for": "key-now"}) == 0  # lifted: the budget has room again


def test_finance_rules_and_open_bills_are_warnings_that_never_block(books):
    path = books.settings.db_path
    row(path, "fin_bills", id="b-open", status="open")
    row(
        path,
        "rules",
        id="r-fin",
        then_outcome="action",
        enabled=1,
        params=json.dumps({"action": "finance_freeze_cards"}),
    )
    row(path, "rules", id="r-other", then_outcome="action", enabled=1, params=json.dumps({"action": "notify"}))
    found = readiness(books)
    assert found["ready"] is True
    assert {w["id"]: w["count"] for w in found["warnings"]} == {"open_bills": 1, "rules": 1}


# ------------------------------------------------------------------------------------------------ the fence
def test_while_finance_turns_off_new_obligations_are_refused_and_wind_down_actions_run(books):
    fake = FakeMercury()
    connect(books, fake)
    budget_id, card_id = _card_for_eve(books, fake)
    assert sync_once(books, fake) == "ok"
    turning_off(books)
    with books.transaction() as c:
        refused = {
            kind: act(c, OWNER, kind, payload)
            for kind, payload in (
                ("payment_create", {"amount": 1_000}),
                ("card_create", {"holder": "human:eve", "budget_id": budget_id, "amount": 1_000}),
                ("card_update_limit", {"card_id": card_id, "amount": 50_000}),
                ("bill_schedule", {"bill_id": "nothing"}),
                ("card_unfreeze", {"card_id": card_id}),
            )
        }
    assert {k: (r.status, r.reason) for k, r in refused.items()} == {k: ("denied", FENCED) for k in refused}
    with books.transaction() as c:
        lower = act(c, OWNER, "card_update_limit", {"card_id": card_id, "amount": 10_000})
        edit = act(c, OWNER, "budget_update", {"budget_id": budget_id, "amount": 120_000})
        adopt = act(c, OWNER, "card_resolve", {"card_id": card_id, "provider_card_id": "card-eve"})
        freeze = act(c, OWNER, "card_freeze", {"card_id": card_id, "reason": "turning off"})
    assert lower.status == "committed", lower
    assert edit.status == "committed", edit
    assert adopt.reason != FENCED  # refused for its own reason (the card is not uncertain), never by the fence
    assert freeze.status == "committed", freeze
    with books.read() as c:
        assert c.execute("SELECT status FROM fin_cards WHERE id=?", (card_id,)).fetchone()[0] == "frozen"
        # Reissuing an uncertain card is a new card; adopting the bank's is not.
        assert T.obligation(c, "card_resolve", {"card_id": card_id, "none": True}) is True
        assert T.obligation(c, "card_resolve", {"card_id": card_id, "provider_card_id": "x"}) is False
        # A new Finance ask is refused unless what it asks for winds Finance down.
        with pytest.raises(T.FinanceError, match=FENCED):
            T.ask_fenced(c, "journal", {})
        T.ask_fenced(c, "card_freeze", {})


def test_an_allocation_while_finance_turns_off_keeps_a_held_back_card_unissued(books):
    """Review: allocation_set stays allowed while Finance turns off, but a card held back for want of an allocation
    must not be issued by it: issuing a card is a new obligation."""
    from backend.tests.helpers.finance_fixtures import account

    fake = FakeMercury()
    connect(books, fake)
    with books.transaction() as c:
        b = act(c, OWNER, "budget_create", {"name": "Cloud", "account_id": account(c, "6100"), "amount": 30_000})
        budget_id = str(b.result["budget_id"])
        made = act(
            c,
            OWNER,
            "card_create",
            {"holder": "human:eve", "budget_id": budget_id, "amount": 20_000, "provider_user_id": "user-eve"},
        )
        card_id = str(made.result["card_id"])
        zero = {"budget_id": budget_id, "target_kind": "card", "target_id": card_id, "amount": 0}
        assert act(c, OWNER, "allocation_set", zero).status == "committed"
    sync_once(books, fake, AT)
    sync_once(books, fake, LATER)
    with books.read() as c:
        assert c.execute("SELECT sync_status FROM fin_cards WHERE id=?", (card_id,)).fetchone()[0] == "waiting"
    turning_off(books)
    with books.transaction() as c:
        room = {"budget_id": budget_id, "target_kind": "card", "target_id": card_id, "amount": 12_000}
        assert act(c, OWNER, "allocation_set", room).status == "committed"  # a budget edit stays allowed
        assert (
            c.execute("SELECT count(*) FROM fin_outbox WHERE op='card_create' AND status='pending'").fetchone()[0] == 0
        )
    sync_once(books, fake, "2026-10-17T09:00:00.000000Z")
    assert fake.sent("create_card") == []
    with books.read() as c:
        assert c.execute("SELECT sync_status FROM fin_cards WHERE id=?", (card_id,)).fetchone()[0] == "waiting"


def test_the_fence_lifts_when_the_turn_off_is_cancelled(books):
    turning_off(books)
    with books.transaction() as c:
        assert act(c, OWNER, "payment_create", {"amount": 1_000}).reason == FENCED
    books.update_module_state("finance", OWNER, state="on")
    with books.transaction() as c:
        assert act(c, OWNER, "payment_create", {"amount": 1_000}).reason != FENCED


# ------------------------------------------------------------------------------------------------ resolving it
def test_freeze_all_cards_and_keep_active_resolve_the_cards_blocker_and_ready_follows(api):
    from backend.modules.finance.finance import actions as FA
    from backend.tests.helpers.finance_fixtures import account, store_keys

    store = api.app.state.store
    with store.transaction() as c:
        store_keys(c)
        assert FA.ensure_setup(c, store.settings.owner_email)
    fake = FakeMercury()
    connect(store, fake)
    with store.transaction() as c:
        b = act(c, OWNER, "budget_create", {"name": "Cloud", "account_id": account(c, "6100"), "amount": 100_000})
        made = act(
            c,
            OWNER,
            "card_create",
            {
                "holder": "human:cara",
                "budget_id": b.result["budget_id"],
                "amount": 20_000,
                "provider_user_id": "user-eve",
            },
        )
        assert made.status == "committed", made
        card_id = made.result["card_id"]
    assert sync_once(store, fake) == "ok"

    early = api.post("/api/v2/finance/turn-off/freeze-cards", json={}, headers=headers())
    assert early.status_code == 409, early.text  # not turning off yet
    assert api.post("/api/v2/modules/finance", json={"state": "turning_off"}, headers=headers()).status_code == 200
    member = api.post("/api/v2/finance/turn-off/freeze-cards", json={}, headers=headers("cara-test"))
    assert member.status_code == 403, member.text

    pre = api.get("/api/v2/modules/finance/preflight", headers=headers()).json()
    assert counts(pre)["cards"] == 1

    kept = api.post(
        "/api/v2/finance/turn-off/acknowledge", json={"what": "card", "card_id": card_id}, headers=headers()
    )
    assert kept.status_code == 200, kept.text
    assert counts(kept.json())["cards"] == 0  # kept active, managed in the bank
    back = api.post(
        "/api/v2/finance/turn-off/acknowledge",
        json={"what": "card", "card_id": card_id, "keep": False},
        headers=headers(),
    )
    assert counts(back.json())["cards"] == 1

    long_key = {**headers(), "Idempotency-Key": "k" * 200}  # the longest key a request may carry
    froze = api.post("/api/v2/finance/turn-off/freeze-cards", json={}, headers=long_key)
    assert froze.status_code == 200, froze.text
    assert froze.json()["cards"][card_id]["status"] == "committed"
    assert sync_once(store, fake, LATER) == "ok"  # the freeze reaches the bank: its write is no longer pending
    (finance,) = api.get("/api/v2/modules", headers=headers()).json()["modules"]
    assert finance["readiness"]["ready"] is True and finance["phase"] == "ready"
    assert finance["state"] == "turning_off"

    direct = api.post("/api/v2/modules/finance", json={"state": "off"}, headers=headers())
    assert direct.status_code == 409, direct.text  # off only at a restart, after the final check
    confirmed = api.post("/api/v2/modules/finance", json={"off_at_restart": True}, headers=headers())
    assert confirmed.json()["off_at_restart"] is True and confirmed.json()["restart_pending"] is True


# ------------------------------------------------------------------------------------------------ the final check
def test_the_final_check_with_nothing_open_turns_finance_off_releasing_holds_and_keeping_inbox_and_events(
    books, monkeypatch
):
    path = books.settings.db_path
    row(path, "fin_holds", id="h-soft", status="held", amount=500, currency="USD", source="run", held_on=AT[:10])
    row(path, "fin_holds", id="h-done", status="settled", amount=500, currency="USD", source="run", held_on=AT[:10])
    row(path, "fin_inbox", id="i-1", provider="mercury", provider_event_id="e1", created_at=AT)
    row(path, "fin_events", id="e-1", name="budget.limit", subject="b1", created_at=AT)
    turning_off(books, off_at_restart=True)
    books.close()

    again = Store(books.settings)
    with no_network(monkeypatch):
        assert again.boot_modules() == {"finance": "off"}
    assert again.module_checks == {"finance": "off"}
    entry = again.module_state("finance")
    assert entry["state"] == "off" and entry["off_at_restart"] is False
    assert entry["confirmed_by"] == module_state.SYSTEM
    with again.read() as c:
        holds = dict(c.execute("SELECT id, status FROM fin_holds").fetchall())
        assert holds == {"h-soft": "released", "h-done": "settled"}
        assert c.execute("SELECT status FROM fin_inbox WHERE id='i-1'").fetchone()[0] == "new"
        assert c.execute("SELECT drained_at FROM fin_events WHERE id='e-1'").fetchone()[0] is None
        released = c.execute("SELECT detail FROM events WHERE action='finance.holds_released'").fetchone()
        assert json.loads(released[0]) == {"reason": "Finance turned off", "holds": ["h-soft"]}
        assert T.off_since(c) is not None
    again.close()


def test_a_blocker_reopened_before_the_restart_keeps_finance_turning_off_and_tells_the_owner(books, monkeypatch):
    path = books.settings.db_path
    turning_off(books, off_at_restart=True)  # confirmed while ready
    row(path, "fin_payments", id="p-late", status="queued", amount=100, method="ach", mode="direct")  # then reopened
    row(path, "fin_holds", id="h-soft", status="held", amount=500, currency="USD", source="run", held_on=AT[:10])
    books.close()

    again = Store(books.settings)
    with no_network(monkeypatch):
        assert again.boot_modules() == {"finance": "on"}  # Finance starts to finish what is open
    assert again.module_checks == {"finance": "turning_off"}
    entry = again.module_state("finance")
    assert entry["state"] == "turning_off" and entry["off_at_restart"] is True
    with again.read() as c:
        assert c.execute("SELECT status FROM fin_holds WHERE id='h-soft'").fetchone()[0] == "held"
    (told,) = notices(path)
    assert told.startswith("Finance did not turn off at this restart: payments not final (1) reopened.")
    again.close()


def test_the_final_check_runs_before_finances_routes_are_added_and_a_start_not_confirmed_checks_nothing(tmp_path):
    from backend.tests.helpers.api import api_settings

    settings = api_settings(tmp_path)
    with TestClient(create_app(settings)) as api:
        store = api.app.state.store
        with store.transaction() as c:
            seed(c)
        turning_off(store)  # not confirmed for the restart
    again = create_app(settings)
    assert again.state.store.module_checks == {} and again.state.module_boot == {"finance": "on"}
    again.state.store.update_module_state("finance", OWNER, off_at_restart=True)
    again.state.store.close()
    third = create_app(settings)
    assert third.state.store.module_checks == {"finance": "off"} and third.state.module_boot == {"finance": "off"}
    with TestClient(third) as api:
        paths = set(api.get("/api/v2/openapi.json", headers=headers()).json()["paths"])
        assert not [p for p in paths if p.startswith("/api/v2/finance")]


def test_on_off_on_keeps_every_finance_tables_row_count(books):
    fake = FakeMercury()
    connect(books, fake)
    _card_for_eve(books, fake)
    assert sync_once(books, fake) == "ok"
    with books.transaction() as c:
        assert act(c, OWNER, "card_freeze", {"budget_id": budget(c, "Cloud"), "reason": "off"}).status == "committed"
    assert sync_once(books, fake, LATER) == "ok"
    books.close()
    path = books.settings.db_path
    before = finance_rows(path)

    store = Store(books.settings)
    store.update_module_state("finance", OWNER, state="turning_off", off_at_restart=True)
    store.close()
    off = Store(books.settings)
    assert off.boot_modules() == {"finance": "off"}
    off.update_module_state("finance", OWNER, state="on")
    off.close()
    on = Store(books.settings)
    assert on.boot_modules() == {"finance": "on"}
    on.close()
    assert finance_rows(path) == before


# ------------------------------------------------------------------------------------------------ the catch-up
def _back_on(books):
    """Finance turned off at a restart, then turned on again and started: the store of that start, the catch-up due.
    What Finance went off at."""
    turning_off(books, off_at_restart=True)
    books.close()
    off = Store(books.settings)
    assert off.boot_modules() == {"finance": "off"}
    with off.read() as c:
        since = T.off_since(c)
    off.update_module_state("finance", OWNER, state="on")
    off.close()
    store = Store(books.settings)
    assert store.boot_modules() == {"finance": "on"}
    return store, since


def test_back_on_the_catch_up_reads_bank_and_books_through_before_the_kept_inbox_and_then_the_presets(
    books, monkeypatch
):
    """Review: a bank event kept from before Finance went off and one taken in while it was off both wait out the full
    bank pass and every books page; only then is the backlog handed on, the workers started and the presets
    registered."""
    from backend.modules.finance.finance import books_link

    path = books.settings.db_path
    fake = FakeMercury()
    connect(books, fake)
    assert sync_once(books, fake) == "ok"
    with books.read() as c:
        cid = c.execute("SELECT id FROM fin_connections").fetchone()[0]
    row(path, "fin_inbox", id="i-old", connection_id=cid, provider="mercury", provider_event_id="old", created_at=AT)
    store, since = _back_on(books)
    # A Mercury webhook taken in after Finance went off (the webhook route keeps answering while it is off).
    row(path, "fin_inbox", id="i-off", connection_id=cid, provider="mercury", provider_event_id="off", created_at=since)
    now = finance_tico.now()
    with store.read() as c:
        assert T.catching_up(c) is True  # upkeep leaves the kept events alone meanwhile
    seen = []

    def inbox():
        with store.read() as c:
            return dict(c.execute("SELECT id, status FROM fin_inbox WHERE id IN ('i-old','i-off')").fetchall())

    def bank():
        seen.append(("bank", inbox()))  # the kept inbox is not the bank pass's to handle
        assert sync_once(store, fake, now) == "ok"

    pages = iter([True, True, False])  # the books are read in full over three passes

    def books_pass():
        seen.append(("books", inbox()))

    monkeypatch.setattr(books_link, "ensure_triggers", lambda store, now: seen.append(("presets", inbox())))
    ran = T.catch_up(
        store,
        sync_bank=bank,
        sync_books=books_pass,
        books_reading=lambda: next(pages),
        resume=lambda: seen.append(("workers", inbox())),
        at=lambda: now,
    )
    assert ran == ["revalidate_org", "periods", "bank_sync", "books_sync", "drain", "webhooks"]
    kept = {"i-old": "retained", "i-off": "retained"}
    # Both handed back to the bank worker, which reads each event whole and takes it in by its version: none is skipped
    # by how fresh its connection is.
    done = {"i-old": "new", "i-off": "new"}
    assert seen == [
        ("bank", kept),
        ("books", kept),
        ("books", kept),
        ("books", kept),
        ("workers", done),
        ("presets", done),
    ]
    with store.read() as c:
        assert T.catching_up(c) is False and T.off_since(c) is None
    assert T.catch_up(store, sync_bank=bank, sync_books=books_pass) == []  # once
    store.close()


def test_kept_finance_events_are_delivered_after_the_catch_up_even_with_no_provider_connection(books, monkeypatch):
    """Review: the catch-up never marks a kept `finance.*` event handled. A bill received and a budget at cutoff,
    kept while Finance was off with no bank connected, are each delivered by upkeep's drain once it is over: the
    rules hear both, and the budget's owner is told of the cutoff."""
    from backend.tests.helpers.finance_fixtures import account

    path = books.settings.db_path
    with books.transaction() as c:
        made = act(c, OWNER, "budget_create", {"name": "Cloud", "account_id": account(c, "6100"), "amount": 30_000})
        budget_id = str(made.result["budget_id"])
    row(
        path,
        "fin_events",
        id="e-bill",
        name="finance.bill.received",
        subject="b-1",
        payload='{"bill_id": "b-1"}',
        created_at=AT,
    )
    row(
        path,
        "fin_events",
        id="e-cut",
        name="finance.budget.cutoff",
        subject=budget_id,
        period_key="2026-10",
        created_at=AT,
    )
    store, _since = _back_on(books)
    told = len(notices(path))
    now = finance_tico.now()
    heard = []
    emit = finance_tico.emit
    monkeypatch.setattr(
        finance_tico, "emit", lambda c, name, subject, data: (heard.append(name), emit(c, name, subject, data))
    )
    ran = T.catch_up(store, sync_bank=lambda: None, sync_books=lambda: None, at=lambda: now)
    assert heard == []  # the catch-up delivers nothing itself
    assert ran[-2:] == ["drain", "webhooks"]
    with store.read() as c:
        undrained = {r[0] for r in c.execute("SELECT id FROM fin_events WHERE drained_at IS NULL").fetchall()}
        assert {"e-bill", "e-cut"} <= undrained
        assert T.catching_up(c) is False
    with store.transaction() as c:
        assert jobs.drain(c, now) >= 2
    assert {"finance.bill.received", "finance.budget.cutoff"} <= set(heard)  # each handed to the rules
    with store.read() as c:
        assert (
            c.execute(
                "SELECT count(*) FROM fin_events WHERE id IN ('e-bill','e-cut') AND drained_at IS NULL"
            ).fetchone()[0]
            == 0
        )
    assert len(notices(path)) == told + 1  # the cutoff's notice to the budget's owner
    store.close()


def test_a_catch_up_whose_sync_keeps_failing_hands_the_backlog_on_tells_the_owner_and_keeps_a_new_turn_offs_acks(
    books,
):
    """Review: a sync that fails is tried again; after the last try the kept inbox is handed on as it is (never
    skipped as stale) and the owner told. A kept event is never marked drained unprocessed. The catch-up clears only
    its own mark, so an owner's keep made meanwhile stays."""
    path = books.settings.db_path
    fake = FakeMercury()
    connect(books, fake)
    assert sync_once(books, fake) == "ok"
    with books.read() as c:
        cid = c.execute("SELECT id FROM fin_connections").fetchone()[0]
    row(path, "fin_inbox", id="i-old", connection_id=cid, provider="mercury", provider_event_id="old", created_at=AT)
    row(path, "fin_events", id="e-old", name="finance.budget.warn", subject="b1", created_at=AT)
    store, _since = _back_on(books)
    now = finance_tico.now()
    tries = []

    def books_pass():  # an owner starts turning Finance off again, and keeps the key stopped, while the books fail
        tries.append(1)
        if len(tries) == 1:
            store.update_module_state("finance", OWNER, state="turning_off")
            with store.transaction() as c:
                T.acknowledge(c, "gateway_key", OWNER, now, card_id="", fingerprint="fp-1", keep=True)
        return ["books: the provider answered 503"]

    told = len(notices(path))
    ran = T.catch_up(store, sync_bank=lambda: None, sync_books=books_pass, tries=2, pause=0, at=lambda: now)
    assert len(tries) == 2
    assert ran == ["revalidate_org", "periods"] + ["bank_sync", "books_sync"] * 2 + ["drain", "webhooks"]
    with store.read() as c:
        assert c.execute("SELECT status FROM fin_inbox WHERE id='i-old'").fetchone()[0] == "new"
        assert c.execute("SELECT drained_at FROM fin_events WHERE id='e-old'").fetchone()[0] is None
        assert T.off_since(c) is None
        assert T.acks(c)["gateway_key"]["for"] == "fp-1"
    said = notices(path)[told:]
    assert len(said) == 1 and "books: the provider answered 503" in said[0]
    store.close()


def test_a_catch_up_stopped_with_the_app_keeps_the_backlog_for_the_next_start(books):
    path = books.settings.db_path
    row(path, "fin_inbox", id="i-old", provider="mercury", provider_event_id="old", created_at=AT)
    store, _since = _back_on(books)
    halt = threading.Event()
    resumed = []
    ran = T.catch_up(
        store, sync_bank=halt.set, sync_books=lambda: None, resume=lambda: resumed.append(1), halt=halt, pause=0
    )
    assert ran == ["revalidate_org", "periods", "bank_sync", "books_sync"]
    assert resumed == []
    with store.read() as c:
        assert c.execute("SELECT status FROM fin_inbox WHERE id='i-old'").fetchone()[0] == "retained"
        assert T.catching_up(c) is True
    assert T.set_aside(store) is True  # the next start catches up again
    store.close()


def test_finances_lifespan_runs_the_catch_up_as_a_stoppable_worker_before_the_bank_and_books_workers(monkeypatch):
    """Review: the catch-up is a job of the run's workers, stopped with them, and the bank and books workers wait for
    it; a start with nothing to catch up starts them at once."""
    jobs_run, stops, workers, halts = [], [], [], []

    def catching(store, vault, settings, halt):
        halts.append(halt)
        jobs_run.append((store, halt.is_set()))

    monkeypatch.setattr(finance_lifespan, "catch_up", catching)
    monkeypatch.setattr(T, "set_aside", lambda store: store == "was-off")
    for name in ("gateway_sync", "ad_import"):
        monkeypatch.setattr(f"backend.modules.finance.finance.{name}.start", lambda *a, **k: None)
    for name in ("sync", "books_sync"):
        monkeypatch.setattr(
            f"backend.modules.finance.finance.{name}.start", lambda store, *a, _n=name, **k: workers.append((_n, store))
        )

    class Loops:
        def start(self, periodic):
            pass

    class Workers:
        def job(self, name, work, *args):
            assert name == "finance_catch_up"
            work(*args)

        def on_stop(self, name, stop):
            stops.append((name, stop))

    for store in ("was-off", "always-on"):
        run = type("Run", (), {})()
        run.store, run.vault, run.settings = store, None, None
        run.timers, run.rehearsal, run.demo = True, False, False
        run.loops, run.onboarding, run.auth, run.telemetry = Loops(), None, None, None
        run.workers = Workers()
        finance_lifespan.start(run)
    assert jobs_run == [("was-off", False)]
    assert [n for n, _ in stops] == ["finance_catch_up"]
    stops[0][1]()  # the app stopping
    assert halts[0].is_set()  # stops the catch-up between its steps
    assert workers == [("sync", "always-on"), ("books_sync", "always-on")]  # the catch-up starts the others itself


def test_a_catch_up_that_fails_outright_hands_its_backlog_on_and_tells_the_owner_unless_the_app_is_stopping(
    books, monkeypatch
):
    """Review: a catch-up that raises never leaves Finance's events held back until another start. Its kept inbox is
    handed on, its mark cleared and the owner told, and the bank and books workers start; one stopped with the app
    keeps everything for the next start."""
    from backend.modules.finance.finance import books_sync, sync

    path = books.settings.db_path
    row(path, "fin_inbox", id="i-old", provider="mercury", provider_event_id="old", created_at=AT)
    store, _since = _back_on(books)
    started = []
    monkeypatch.setattr(sync, "start", lambda store, vault, **k: started.append("sync"))
    monkeypatch.setattr(books_sync, "start", lambda store, vault, settings, **k: started.append("books"))

    def fails(store, **k):
        T.set_aside(store)
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(T, "catch_up", fails)
    told = len(notices(path))
    halt = threading.Event()
    halt.set()
    assert finance_lifespan.catch_up(store, None, None, halt) == []
    assert started == []
    with store.read() as c:
        assert c.execute("SELECT status FROM fin_inbox WHERE id='i-old'").fetchone()[0] == "retained"
        assert T.catching_up(c) is True
    assert len(notices(path)) == told

    assert finance_lifespan.catch_up(store, None, None, threading.Event()) == []
    assert started == ["sync", "books"]
    with store.read() as c:
        assert c.execute("SELECT status FROM fin_inbox WHERE id='i-old'").fetchone()[0] == "new"
        assert T.catching_up(c) is False and T.off_since(c) is None
    said = notices(path)[told:]
    assert len(said) == 1 and "the catch-up failed: OperationalError" in said[0]
    store.close()


def test_a_books_read_still_going_at_the_page_limit_is_reported_not_called_complete(books, monkeypatch):
    path = books.settings.db_path
    store, _since = _back_on(books)
    monkeypatch.setattr(T, "BOOK_PAGES", 2)
    pages = []
    told = len(notices(path))
    T.catch_up(
        store,
        sync_bank=lambda: None,
        sync_books=lambda: pages.append(1),
        books_reading=lambda: True,
        tries=1,
        pause=0,
    )
    assert len(pages) == 2
    with store.read() as c:
        caught = c.execute("SELECT detail FROM events WHERE action='finance.caught_up'").fetchone()
        assert json.loads(caught[0])["synced"] is False
    said = notices(path)[told:]
    assert len(said) == 1 and "still being read after 2 pages" in said[0]
    store.close()


def test_a_restart_confirm_belongs_to_the_turn_off_it_was_given_for(books):
    """Review: a confirm stored while Finance was on (or for an earlier request) never finalizes a later turn-off that
    was not confirmed itself."""
    books.update_module_state("finance", OWNER, state="turning_off", off_at_restart=True)
    books.update_module_state("finance", OWNER, state="on", off_at_restart=True)  # kept by the same change (A-5)
    again = books.update_module_state("finance", OWNER, state="turning_off")
    assert again["off_at_restart"] is False
    books.close()
    boot = Store(books.settings)
    assert boot.boot_modules() == {"finance": "on"}  # still turning off: nothing was confirmed for this request
    assert boot.module_state("finance")["state"] == "turning_off"
    boot.close()


# ------------------------------------------------------------------------------------------------ wind-down
def test_an_owner_unschedules_a_bill_while_finance_turns_off_and_it_stays_open_as_a_warning(books):
    """Review: a scheduled bill is a blocker the owner resolves by taking it off its schedule, unpaid: it leaves the
    blockers and shows as an open bill, a warning."""
    from backend.tests.helpers.finance_ap import _bill, _vendor
    from backend.tests.helpers.finance_fixtures import account
    from backend.tests.helpers.finance_payments import _checking

    connect(books, FakeMercury())
    with books.transaction() as c:
        added = act(
            c,
            OWNER,
            "recipient_add",
            {
                "name": "Acme Supplies",
                "method": "ach",
                "account_number": "000099998888",
                "routing_number": "000000000",
                "address": ACME_ADDRESS,
            },
        )
        vendor = _vendor(c, recipient_id=str(added.result["recipient_id"]))
        bid = _bill(c, vendor, [{"account_id": account(c, "6100"), "amount": 50_000}], due_date="2026-10-20")
        assert act(c, OWNER, "bill_approve", {"bill_id": bid}).status == "committed"
        sched = {"bill_id": bid, "pay_on": "2026-10-20", "money_account_id": _checking(c)}
        assert act(c, OWNER, "bill_schedule", sched).status == "committed"
    turning_off(books)
    found = readiness(books)
    assert counts(found)["bills"] == 1
    with books.transaction() as c:
        done = act(c, OWNER, "bill_unschedule", {"bill_id": bid, "reason": "Finance is turning off"})
        assert done.status == "committed", done
        assert tuple(c.execute("SELECT status, pay_on FROM fin_bills WHERE id=?", (bid,)).fetchone()) == ("open", None)
        again = act(c, OWNER, "bill_unschedule", {"bill_id": bid})
        assert again.status != "committed"  # an open bill has no schedule to take off
    found = readiness(books)
    assert counts(found)["bills"] == 0
    assert {w["id"]: w["count"] for w in found["warnings"]}["open_bills"] == 1
    # An ask to unschedule that waits on an OK never acts on a schedule written after it: rescheduling (once the
    # turn-off is cancelled) withdraws it.
    books.update_module_state("finance", OWNER, state="on")
    row(
        books.settings.db_path,
        "fin_actions",
        id="a-unschedule",
        kind="bill_unschedule",
        status="needs_approval",
        payload=json.dumps({"bill_id": bid}),
        created_at=AT,
    )
    with books.transaction() as c:
        assert act(c, OWNER, "bill_schedule", sched).status == "committed"
        assert c.execute("SELECT status FROM fin_actions WHERE id='a-unschedule'").fetchone()[0] == "withdrawn"


def test_cancelling_the_turn_off_issues_a_card_it_held_back(books):
    """Review: a funded card the fence kept unissued is issued once the turn-off is cancelled, without waiting for
    another budget edit."""
    from backend.tests.helpers.finance_fixtures import account

    fake = FakeMercury()
    connect(books, fake)
    with books.transaction() as c:
        b = act(c, OWNER, "budget_create", {"name": "Cloud", "account_id": account(c, "6100"), "amount": 30_000})
        budget_id = str(b.result["budget_id"])
        made = act(
            c,
            OWNER,
            "card_create",
            {"holder": "human:eve", "budget_id": budget_id, "amount": 20_000, "provider_user_id": "user-eve"},
        )
        card_id = str(made.result["card_id"])
        zero = {"budget_id": budget_id, "target_kind": "card", "target_id": card_id, "amount": 0}
        assert act(c, OWNER, "allocation_set", zero).status == "committed"
    sync_once(books, fake, AT)
    turning_off(books)
    with books.transaction() as c:
        room = {"budget_id": budget_id, "target_kind": "card", "target_id": card_id, "amount": 12_000}
        assert act(c, OWNER, "allocation_set", room).status == "committed"
    sync_once(books, fake, LATER)
    assert fake.sent("create_card") == []
    books.update_module_state("finance", OWNER, state="on")
    with books.read() as c:
        assert (
            c.execute("SELECT count(*) FROM fin_outbox WHERE op='card_create' AND status='pending'").fetchone()[0] == 1
        )
    sync_once(books, fake, "2026-10-17T09:00:00.000000Z")
    assert len(fake.sent("create_card")) == 1
