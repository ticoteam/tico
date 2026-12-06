"""What the hot writes keep out of the single writer. Every write in the server queues behind the one SQLite write lock
(store.transaction, BEGIN IMMEDIATE), so a whole-list read under it stalls every other writer for as long as it runs:
a batch commit's next line-up, a snooze's whole Needs you, a funded claim's allocations, an unchanged Brex page and a
statement file's parse and match each read in a snapshot before or after the write, never inside it.

Each guard watches the real write lock (a wrapped store.transaction that knows, per thread, whether it is held, and a
trace of every statement between BEGIN IMMEDIATE and its end on any connection the store lends), not the internals of
the fix, so a different way back to the old pattern fails the same check. Fictional company only (Acme)."""

import base64
import sqlite3
import threading
from collections.abc import Callable, Generator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from backend import batch as B
from backend import views
from backend.modules.finance.finance import actions as FA
from backend.modules.finance.finance import brex_sync
from backend.modules.finance.finance import statement_upload as SU
from backend.modules.finance.finance.store import ledger as SL
from backend.store import H
from backend.tests.helpers import engine as X
from backend.tests.helpers.api import get, headers, post
from backend.tests.helpers.finance_brex import CASH, FakeBrex, brex_pass, card_txn, cash_txn, connect_brex
from backend.tests.helpers.finance_fixtures import AT, OWNER, account, act, books, budget, finance_template, store
from backend.tests.helpers.statement_scope import measuring, recorder

__all__ = ["books", "finance_template", "store"]  # pytest fixtures


class Writer:
    """The write lock of one store, watched: `held()` says whether the calling thread is inside store.transaction, and
    `statements` holds every statement the measured block ran on any connection the store lent it (the write's too)."""

    def __init__(self, store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        self.statements: list[str] = []
        self.transactions = 0
        self._local = threading.local()
        take, give, real = store._take, store._give, store.transaction  # noqa: SLF001 - every lent connection

        def traced() -> sqlite3.Connection:
            c = take()
            c.set_trace_callback(recorder(self.statements))
            return c

        def untraced(c: sqlite3.Connection) -> None:
            c.set_trace_callback(None)
            give(c)

        @contextmanager
        def transaction(*args: Any, **kwargs: Any) -> Generator[Any]:
            self.transactions += 1
            self._local.depth = getattr(self._local, "depth", 0) + 1
            try:
                with real(*args, **kwargs) as c:
                    yield c
            finally:
                self._local.depth -= 1

        monkeypatch.setattr(store, "_take", traced)
        monkeypatch.setattr(store, "_give", untraced)
        monkeypatch.setattr(store, "transaction", transaction)

    def held(self) -> bool:
        return getattr(self._local, "depth", 0) > 0

    @contextmanager
    def measured(self) -> Generator["Writer"]:
        self.statements.clear()
        self.transactions = 0
        with measuring(self.statements):
            yield self

    def locked(self) -> list[str]:
        """The statements run between a BEGIN IMMEDIATE and its COMMIT or ROLLBACK."""
        out, inside = [], False
        for sql in self.statements:
            text = sql.strip().upper()
            if text.startswith("BEGIN IMMEDIATE"):
                inside = True
            elif (text.startswith("COMMIT") or text.startswith("ROLLBACK")) and not text.startswith("ROLLBACK TO"):
                inside = False
            elif inside:
                out.append(sql.strip())
        return out


def spy(monkeypatch: pytest.MonkeyPatch, owner: Any, name: str, writer: Writer) -> list[bool]:
    """Replaces `owner.name` with a wrapper that records, for each call, whether the write lock was held."""
    real: Callable[..., Any] = getattr(owner, name)
    calls: list[bool] = []

    def watched(*args: Any, **kwargs: Any) -> Any:
        calls.append(writer.held())
        return real(*args, **kwargs)

    monkeypatch.setattr(owner, name, watched)
    return calls


def _bot_asks_ana(api: Any, title: str) -> None:
    with api.app.state.store.transaction() as c:
        made = H.task_create(c, "human:ana", title, "Q4.", "bot:finance", lint=False)
        H.task_ask(
            c,
            "bot:finance",
            made["id"],
            "human:ana",
            "Spend $1,200?",
            kind="ok",
            shows=X.shown(c),
            seen_version=made["version"],
        )


def test_a_batch_commit_reads_its_next_lineup_outside_the_write_lock(api, monkeypatch):
    for n in range(4):
        _bot_asks_ana(api, f"Run the spring ads {n}")
    bid = post(api, "batch", {})["id"]
    post(api, f"batch/{bid}/respond", {"kind": "decide", "decision": "ok", "text": ""})
    writer = Writer(api.app.state.store, monkeypatch)
    candidates = spy(monkeypatch, B, "candidates", writer)
    lineup = spy(monkeypatch, B, "lineup", writer)
    with writer.measured():
        done = post(api, f"batch/{bid}/commit", {}, key="commit-guard")
    assert done["committed"] and writer.transactions >= 1
    assert candidates and lineup, "the commit answers with its next line-up"
    assert not any(candidates) and not any(lineup), (
        "Write-lock discipline: POST /api/v2/batch/{id}/commit read batch.candidates or batch.lineup (all of Needs "
        "you) inside store.transaction(). Read the next line-up in a snapshot after the durable write commits "
        "(store.read_transaction() after deps.mutate), never inside the write: "
        f"candidates held={candidates}, lineup held={lineup}"
    )


ANA, BEN = "human:ana", "human:ben"


def _ask_ben(api: Any, title: str) -> str:
    """Ana asks Ben for an OK on a task of hers; the ask's Needs-you id in Ben's list."""
    with api.app.state.store.transaction() as c:
        task = H.task_create(c, ANA, title, "Due Friday.", ANA, lint=False)
        asked = H.task_ask(c, ANA, task["id"], BEN, "OK it?", kind="ok", seen_version=H.task(c, task["id"])["version"])
    items = get(api, "needs-you", token="ben-test")["items"]
    return next(i["id"] for i in items if i.get("requirement_id") == asked["requirement_id"])


def test_snoozing_one_ask_works_out_its_own_task_not_the_whole_needs_you_under_the_lock(api, monkeypatch):
    item = _ask_ben(api, "Write the launch note")
    for n in range(3):  # other asks waiting on Ben, which a snooze of one need not work out
        _ask_ben(api, f"Plan the offsite {n}")
    writer = Writer(api.app.state.store, monkeypatch)
    whole = spy(monkeypatch, views, "needs_shown", writer)
    until = (datetime.now(timezone.utc) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"
    with writer.measured():
        done = post(api, "needs-you/snooze", {"id": item, "until": until}, token="ben-test")
    assert done == {"id": item, "snoozed_until": until} and writer.transactions == 1
    assert not any(whole), (
        "Write-lock discipline: POST /api/v2/needs-you/snooze of one task ask built the whole Needs you "
        "(views.needs_shown) inside store.transaction(). Find the ask on its own task (inbox_marks._task_ask: "
        "waiting_on.needs with `among` its one task); the whole list is only the fallback for a question or a "
        f"row without a task. Calls under the lock: {whole}"
    )
    assert item not in [i["id"] for i in get(api, "needs-you", token="ben-test")["items"]]


def _reserved_ai_budget(c: sqlite3.Connection, amount: int) -> str:
    """AI services at `amount`, half of it set aside for a Gateway key nobody used: a reserve a claim fits past."""
    ai = budget(c, "AI services")
    act(c, OWNER, "budget_update", {"budget_id": ai, "amount": amount, "at_limit": "warn"})
    made = act(
        c,
        OWNER,
        "allocation_set",
        {"budget_id": ai, "target_kind": "gateway_key", "target_id": "gw-1", "amount": amount // 2},
    )
    assert made.status == "committed"
    return ai


def test_a_funded_claim_that_crosses_nothing_reads_no_allocations_in_its_write(books, monkeypatch):
    with books.transaction() as c:
        ai = _reserved_ai_budget(c, 1_000)
    writer = Writer(books, monkeypatch)
    with writer.measured(), books.transaction() as c:
        held = FA.run_hold(c, "coder", "job-guard", at=AT)
    assert held.hold_id and not held.refused
    inside = writer.locked()
    assert inside, "the claim's hold is written"
    read = [s for s in inside if "fin_allocations" in s]
    assert not read, (
        "Write-lock discipline: a funded bot claim (FA.run_hold) that crosses no warn or limit read fin_allocations "
        "inside store.transaction(). A claim fits against spend, which unused allocations never change: read the "
        f"reserve only when a crossing is found (budgeting's crossing check). Statements: {read[:3]}"
    )
    with books.read() as c:
        assert not c.execute("SELECT 1 FROM fin_events WHERE subject=?", (ai,)).fetchone(), "nothing was crossed"


def test_a_brex_replay_of_an_unchanged_page_takes_no_write_transaction(books, monkeypatch):
    fake = FakeBrex()
    connect_brex(books, fake)
    fake.card_txns.append(card_txn("ctx_1", "PURCHASE", -1_200))
    fake.cash_txns[CASH].append(cash_txn("cash_1", "PAYMENT", -4_000))
    assert brex_pass(books, fake) == "ok"
    writer = Writer(books, monkeypatch)
    pages: list[int] = []
    real = brex_sync._take  # noqa: SLF001 - the page writer the catch-up calls for each page

    def page(*args: Any, **kwargs: Any) -> Any:
        before = writer.transactions
        try:
            return real(*args, **kwargs)
        finally:
            pages.append(writer.transactions - before)

    monkeypatch.setattr(brex_sync, "_take", page)
    assert brex_pass(books, fake, "2026-10-15T13:00:00.000000Z") == "ok"
    assert pages, "the catch-up re-read its window"
    assert sum(pages) == 0, (
        "Write-lock discipline: a Brex catch-up page whose rows are all in and unchanged took "
        f"{sum(pages)} write transactions ({pages} per page). Prove the page unchanged in a read snapshot first "
        "(brex_sync._unchanged) and open store.transaction() only for a page with a new or changed row."
    )
    fake.card_txns[0]["amount"] = {"amount": 1_500, "currency": "USD"}
    pages.clear()
    assert brex_pass(books, fake, "2026-10-15T14:00:00.000000Z") == "ok"
    assert sum(pages) >= 1, "a changed row is still taken in"


def _money_account(c: sqlite3.Connection) -> str:
    book = SL.book(c)
    assert book is not None
    mid = SL.new_id()
    c.execute(
        "INSERT INTO fin_money_accounts(id, book_id, kind, name, account_id, created_at, created_by) "
        "VALUES(?,?,?,?,?,?,?)",
        (mid, book.id, "bank", f"bank {mid[:4]}", account(c, "1000"), AT, OWNER),
    )
    return mid


def test_a_statement_preview_parses_and_matches_outside_the_write_and_writes_only_its_token(api, monkeypatch):
    store = api.app.state.store
    with store.transaction() as c:
        assert FA.ensure_setup(c, store.settings.owner_email)
        money = _money_account(c)
    writer = Writer(store, monkeypatch)
    reviewed = spy(monkeypatch, SU, "review", writer)
    rows = "".join(f"2026-10-{d:02d},ACME CLOUD {d},-{d}.00\n" for d in range(1, 13))
    with writer.measured():
        res = api.post(
            "/api/v2/finance/statements/preview",
            json={
                "money_account_id": money,
                "file": base64.b64encode(f"Date,Description,Amount\n{rows}".encode()).decode(),
            },
            headers=headers(),
        )
    assert res.status_code == 200, res.text
    assert res.json()["token"] and res.json()["new"] == 12
    assert reviewed == [False], (
        "Write-lock discipline: POST /api/v2/finance/statements/preview parsed and matched the file "
        "(statement_upload.review) inside store.transaction(). Review it in store.read_transaction() and open the "
        f"write only for statement_upload.keep (the reviewer check and the token). Calls under the lock: {reviewed}"
    )
    window = [s for s in writer.locked() if "fin_feed_txns" in s]
    assert not window, (
        "Write-lock discipline: the statement preview's write read the account's feed rows (the match window) under "
        f"BEGIN IMMEDIATE; only the token is written there. Statements: {window[:3]}"
    )
    with store.read() as c:
        kept = c.execute("SELECT COUNT(*) FROM fin_statement_previews").fetchone()[0]
    assert kept == 1
