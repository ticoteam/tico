# pyright: strict
"""Turning Finance off (A-6): what is still open, the fence while it turns off, the final check at a start and the
catch-up when it comes back on. backend/module_state.py runs the module states; Finance fills in its part through
`module_state.Hooks` (backend/modules/finance/registration.py).

Readiness: nine hard blockers, each read from Finance's own tables with no provider call (`readiness`):

  1 approvals      actions waiting on an OK (`fin_actions.status='needs_approval'`) whose OK is not given yet
  2 given_oks      actions whose OK was given but which never committed: the gap `actions.ok_sweep` leaves for a new ask
  3 payments       payments not final (queued, sending, awaiting_bank_approval, submitted, unknown)
  4 transfers      transfers not final (queued, submitted, unknown)
  5 outbox         provider writes pending, or unknown (`fin_outbox.status='pending'` or `unknown=1`)
  6 card_writes    cards whose last write to the bank is pending or uncertain
  7 cards          active cards: frozen together (`freeze_cards`), or each kept active by an owner (`acknowledge`)
  8 bills          scheduled bills
  9 gateway_key    the current Gateway key's AI services cutoff recorded as cut, pending or unknown: lifted by a budget
                   edit (the Gateway worker clears the cap), or kept by an owner (`acknowledge`). A key that is no
                   longer current (retired) never blocks.

Warnings never block: open bills (tracked elsewhere once Finance is off) and rules whose action is a Finance action.

The fence (`fenced`): while Finance is turning off (and when it reads Ready), every new money obligation is refused
with "Finance is being turned off": a payment or transfer, a card issued, reissued, unfrozen or given a higher limit, a
bill scheduled, and any action that would open a new Finance ask. What winds Finance down still runs: freezing,
cancelling and resolving cards, cancelling a payment or transfer (the bank look-up included), paying, marking paid,
unscheduling or voiding a bill, and budget edits. Budgets and holds keep enforcing until Finance is off.

The final check (`wind_down` / `reopened`, run by module_state.final_checks in one `BEGIN IMMEDIATE` write before any
Finance worker or route starts): with nothing open, every soft hold still held is released (reason "Finance turned
off"), waiting `fin_inbox` and `fin_events` rows stay as they are, and the time Finance went off is kept (`OFF_KEY`).
With anything open the owner is told what reopened, and Finance starts as usual to finish it.

The catch-up (`catch_up`, a job of Finance's lifespan when Finance starts On after being off, before its bank and books
workers start): every inbox row not yet handled is set aside, the org chart's view grants are revalidated, any missed
books period is opened, then every bank connection syncs in full and the books are read through. Only then is the kept
inbox handed back to its worker, which reads each event again whole and takes it in by its version (one older than
what the sync read changes nothing); then the bank and books workers start, and last the books' webhook triggers are
made again. A sync that keeps failing, or a catch-up that fails outright (`give_up`), hands the backlog on as it is,
and the owner is told. Kept `finance.*` events are never marked handled by the catch-up: until it
ends Finance upkeep leaves them alone (`catching_up`), then delivers each as usual.

The turn-off's own bookkeeping (the owner's acknowledgements and when Finance went off) lives in `registry_metadata`
under `OFF_KEY`, never in a `fin_*` table: turning Finance off and on again keeps every `fin_*` table's row count."""

import hashlib
import json
import sqlite3
import threading
from collections.abc import Callable, Mapping, Sequence
from typing import Any, cast

from .core.errors import NOT_AVAILABLE, FinanceError
from .core.org import SYSTEM
from .store import tico


FENCED_WORDS = "Finance is being turned off"
OFF_KEY = "finance_turn_off"  # registry_metadata: {"acks": {...}, "for": requested_at, "off_at": at}
HOLD_REASON = "Finance turned off"
BANK_WAIT = "Waiting on the bank, usually 1-3 business days"
KEEP_CARD = "Keep active, managed in the bank"
KEEP_CARD_NOTE = "No Tico limits apply"
KEEP_KEY = "Keep the key stopped"
KEEP_KEY_NOTE = "Charged AI calls on this key stay refused until someone changes it at the Gateway"
ITEMS = 50  # rows listed with a blocker resolved row by row

LIVE_PAYMENT = ("queued", "sending", "awaiting_bank_approval", "submitted", "unknown")
BANK_WAITS = ("awaiting_bank_approval", "submitted")
LIVE_TRANSFER = ("queued", "submitted", "unknown")
WATCH_ACTIONS = ("finance_freeze_cards", "finance_pause_budget", "finance_act")

# New money obligations: refused outright while Finance turns off (`fenced`).
OBLIGATIONS = frozenset({"payment_create", "card_create", "card_unfreeze", "bill_schedule"})
# Winding down: allowed, and allowed to ask for an OK, while Finance turns off.
WIND_DOWN = frozenset(
    {
        "card_freeze",
        "card_cancel",
        "card_resolve",
        "payment_cancel",
        "bill_mark_paid",
        "bill_unschedule",
        "bill_void",
        "budget_create",
        "budget_update",
        "allocation_set",
    }
)

RESOLVE = {
    "approvals": "/needs-you",
    "given_oks": "/needs-you",
    "payments": "/company/finance?tab=payables",
    "transfers": "/company/finance?tab=transactions",
    "outbox": "/company/finance?tab=sources",
    "card_writes": "/company/finance?tab=cards",
    "cards": "/company/finance?tab=cards",
    "bills": "/company/finance?tab=payables",
    "gateway_key": "/company/finance?tab=budgets",
    "open_bills": "/company/finance?tab=payables",
    "rules": "/company/rules",
}


# ------------------------------------------------------------------------------------------------ the state
def _module_state() -> Any:
    from .... import module_state

    return module_state


def _entry(c: sqlite3.Connection) -> Mapping[str, Any]:
    return cast(Mapping[str, Any], _module_state().read(c, "finance"))


def turning_off(c: sqlite3.Connection) -> bool:
    """Whether the company's Finance is turning off now, read in the caller's transaction (Ready included)."""
    return _entry(c)["state"] == "turning_off"


def _stored(c: sqlite3.Connection) -> dict[str, Any]:
    row = c.execute("SELECT value FROM registry_metadata WHERE key=?", (OFF_KEY,)).fetchone()
    try:
        value: object = json.loads(row[0]) if row else {}
    except (TypeError, ValueError):
        value = {}
    return cast(dict[str, Any], value) if isinstance(value, dict) else {}


def _store_it(c: sqlite3.Connection, value: Mapping[str, Any]) -> None:
    if value:
        c.execute(
            "INSERT INTO registry_metadata VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (OFF_KEY, json.dumps(dict(value), sort_keys=True)),
        )
    else:
        c.execute("DELETE FROM registry_metadata WHERE key=?", (OFF_KEY,))


def acks(c: sqlite3.Connection) -> dict[str, Any]:
    """The owner's acknowledgements for this turn-off: those made for an earlier one (another `requested_at`) are gone."""
    stored = _stored(c)
    if stored.get("for") != _entry(c)["requested_at"]:
        return {"cards": {}, "gateway_key": None}
    found = cast(dict[str, Any], stored.get("acks") or {})
    return {"cards": dict(cast(dict[str, Any], found.get("cards") or {})), "gateway_key": found.get("gateway_key")}


def acknowledge(
    c: sqlite3.Connection, what: str, by: str, at: str, *, card_id: str = "", fingerprint: str = "", keep: bool = True
) -> dict[str, Any]:
    """An owner keeps a card active (managed in the bank, no Tico limits) or keeps the Gateway key stopped, for this
    turn-off; `keep=False` takes it back. Refused unless Finance is turning off."""
    entry = _entry(c)
    if entry["state"] != "turning_off":
        raise FinanceError(NOT_AVAILABLE, "Finance is not turning off")
    found = acks(c)
    if what == "card":
        row = c.execute("SELECT status FROM fin_cards WHERE id=?", (card_id,)).fetchone()
        if row is None:
            raise FinanceError("not_found", "no such card")
        if keep:
            found["cards"][card_id] = {"by": by, "at": at}
        else:
            found["cards"].pop(card_id, None)
    elif what == "gateway_key":
        found["gateway_key"] = {"for": fingerprint, "by": by, "at": at} if keep else None
    else:
        raise FinanceError("invalid", "acknowledge a card or the gateway_key")
    stored = _stored(c)
    _store_it(c, {**stored, "for": entry["requested_at"], "acks": found})
    tico.audit(c, by, "finance.turn_off_acknowledged", card_id or what, {"what": what, "keep": keep})
    return found


# ------------------------------------------------------------------------------------------------ readiness
def _count(c: sqlite3.Connection, sql: str, args: Sequence[object] = ()) -> int:
    return int(c.execute(sql, tuple(args)).fetchone()[0])


def _marks(values: Sequence[str]) -> str:
    return ",".join("?" * len(values))


def _waiting(c: sqlite3.Connection) -> tuple[list[Mapping[str, Any]], list[Mapping[str, Any]]]:
    """Actions waiting on an OK, split into (still waiting, OK given but never committed)."""
    waiting: list[Mapping[str, Any]] = []
    given: list[Mapping[str, Any]] = []
    for row in c.execute(
        "SELECT id, kind, approval_id, approval_to FROM fin_actions WHERE status='needs_approval' ORDER BY created_at, id"
    ).fetchall():
        item = {"id": str(row[0]), "kind": str(row[1]), "approver": row[3]}
        approval = row[2]
        (given if approval and tico.ok_standing(c, str(approval)) == "ok" else waiting).append(item)
    return waiting, given


def _card_writes(c: sqlite3.Connection) -> int:
    return _count(
        c,
        "SELECT count(*) FROM fin_cards WHERE status != 'canceled' "
        "AND (sync_status IN ('pending','waiting') OR provider_status='uncertain')",
    )


def active_cards(c: sqlite3.Connection) -> list[dict[str, Any]]:
    """Every active card, each with whether an owner kept it active for this turn-off."""
    kept = acks(c)["cards"]
    return [
        {
            "id": str(r[0]),
            "label": f"{r[1] or 'Card'} ••{r[2] or '----'}",
            "holder": str(r[3]),
            "kept": str(r[0]) in kept,
        }
        for r in c.execute(
            "SELECT id, nickname, last4, holder FROM fin_cards WHERE status='active' ORDER BY created_at, id"
        ).fetchall()
    ]


def current_key(c: sqlite3.Connection, settings: object) -> str:
    """The current Gateway key's fingerprint (store/tico.py `gateway_fingerprint`); "" when no key is current."""
    return tico.gateway_fingerprint(c, settings)


def gateway_key(c: sqlite3.Connection, settings: object, at: str | None = None) -> str:
    """The current Gateway key's AI services cutoff as recorded: `cut`, `pending`, `unknown` or `clear`. Recorded only,
    never asked of the Gateway: `cut` once a cut was pushed, `unknown` while a push is claimed (it may have landed),
    `pending` while what the budget wants differs from what was pushed or the last push did not land. A key the record
    is not for (retired, or none current) reads `clear`."""
    from . import jobs

    state = jobs.cap_state(c)
    if not state:
        return "clear"
    current = current_key(c, settings)
    if not current or str(state.get("for") or "") != current:
        return "clear"
    if state.get("claimed_at"):
        return "unknown"
    pushed, status = str(state.get("pushed") or ""), str(state.get("status") or "")
    wanted, _month = jobs.cap_wanted(c, at)
    if pushed == wanted and status == "ok":
        return "cut" if pushed == "cut" else "clear"
    return "pending" if "cut" in (pushed, wanted) else "clear"


def _blocker(
    id: str, label: str, count: int, owner: str | None, note: str = "", items: Sequence[Mapping[str, Any]] | None = None
) -> dict[str, Any]:
    found: dict[str, Any] = {
        "id": id,
        "label": label,
        "count": count,
        "owner": owner,
        "resolve": RESOLVE[id],
        "note": note,
    }
    if items is not None:
        found["items"] = [dict(item) for item in items[:ITEMS]]
    return found


def readiness(c: sqlite3.Connection, settings: object) -> dict[str, Any]:
    """Finance's nine hard blockers and its warnings, read from its own tables now (see the module): `module_state`'s
    Readiness. No provider is called."""
    owner = tico.owner_person(c) or None
    waiting, given = _waiting(c)
    payments = {
        str(r[0]): int(r[1])
        for r in c.execute(
            f"SELECT status, count(*) FROM fin_payments WHERE status IN ({_marks(LIVE_PAYMENT)}) GROUP BY status",
            LIVE_PAYMENT,
        ).fetchall()
    }
    at_bank = sum(payments.get(s, 0) for s in BANK_WAITS)
    cards = active_cards(c)
    key = gateway_key(c, settings)
    key_kept = acks(c)["gateway_key"]
    current = current_key(c, settings)
    key_open = key != "clear" and not (key_kept and key_kept.get("for") == current)
    blockers = [
        _blocker("approvals", "Finance actions waiting on an OK", len(waiting), owner, items=list(waiting)),
        _blocker("given_oks", "OKs given to actions that never went through", len(given), owner, items=list(given)),
        _blocker("payments", "Payments not final", sum(payments.values()), owner, BANK_WAIT if at_bank else ""),
        _blocker(
            "transfers",
            "Transfers not final",
            _count(
                c,
                f"SELECT count(*) FROM fin_transfers WHERE status IN ({_marks(LIVE_TRANSFER)})",
                LIVE_TRANSFER,
            ),
            owner,
        ),
        _blocker(
            "outbox",
            "Writes to a bank or the books not yet sent or not known",
            _count(c, "SELECT count(*) FROM fin_outbox WHERE status='pending' OR unknown=1"),
            owner,
        ),
        _blocker("card_writes", "Card changes the bank has not confirmed", _card_writes(c), owner),
        _blocker(
            "cards",
            "Active cards",
            sum(1 for card in cards if not card["kept"]),
            owner,
            f"Freeze all cards, or keep a card active: {KEEP_CARD} ({KEEP_CARD_NOTE})",
            items=cards,
        ),
        _blocker(
            "bills", "Scheduled bills", _count(c, "SELECT count(*) FROM fin_bills WHERE status='scheduled'"), owner
        ),
        _blocker(
            "gateway_key",
            "AI services cutoff on the Gateway key",
            1 if key_open else 0,
            owner,
            f"Recorded {key}: lift the AI services cutoff with a budget edit, or {KEEP_KEY} ({KEEP_KEY_NOTE})"
            if key != "clear"
            else "",
            items=[{"id": "gateway_key", "state": key, "kept": bool(key_kept and key_kept.get("for") == current)}],
        ),
    ]
    rules = _count(
        c,
        "SELECT count(*) FROM rules WHERE enabled=1 AND then_outcome='action' "
        f"AND json_extract(params,'$.action') IN ({_marks(WATCH_ACTIONS)})",
        WATCH_ACTIONS,
    )
    warnings: list[dict[str, Any]] = [
        {
            "id": "open_bills",
            "label": "Bills you'll track elsewhere",
            "count": _count(c, "SELECT count(*) FROM fin_bills WHERE status='open'"),
            "resolve": RESOLVE["open_bills"],
            "note": "Open bills stay as they are; nothing reminds anyone or pays them while Finance is off",
        },
        {
            "id": "rules",
            "label": "Rules that use Finance actions",
            "count": rules,
            "resolve": RESOLVE["rules"],
            "note": "Their Finance actions fail as \"Finance is off\" once it is off",
        },
    ]
    return {
        "checked": True,
        "ready": all(b["count"] == 0 for b in blockers),
        "blockers": blockers,
        "warnings": [w for w in warnings if w["count"] > 0],
    }


# ------------------------------------------------------------------------------------------------ the fence
def _bill_payment(c: sqlite3.Connection, body: Mapping[str, object]) -> bool:
    """A payment for a bill that is still open or scheduled: paying it winds Finance down, it is no new obligation."""
    obligation = str(body.get("obligation") or "").strip()
    bill_id = obligation[5:] if obligation.startswith("bill:") else str(body.get("bill_id") or "").strip()
    if not bill_id:
        return False
    row = c.execute("SELECT status FROM fin_bills WHERE id=?", (bill_id,)).fetchone()
    return row is not None and str(row[0]) in ("open", "scheduled")


def _raises_limit(c: sqlite3.Connection, body: Mapping[str, object]) -> bool:
    row = c.execute("SELECT limit_amount FROM fin_cards WHERE id=?", (str(body.get("card_id") or ""),)).fetchone()
    amount = body.get("amount")
    if row is None or not isinstance(amount, int):
        return True  # cannot tell: refused as a raise
    return row[0] is None or amount > int(row[0])


def _reissues(c: sqlite3.Connection, body: Mapping[str, object]) -> bool:
    """A card_resolve that issues the card again (`none`) rather than adopting the one the bank has."""
    return bool(body.get("none"))


def obligation(c: sqlite3.Connection, kind: str, body: Mapping[str, object]) -> bool:
    """Whether this request is a new money obligation (see the module)."""
    if kind == "payment_create":
        return not _bill_payment(c, body)
    if kind in OBLIGATIONS:
        return True
    if kind == "card_update_limit":
        return _raises_limit(c, body)
    if kind == "card_resolve":
        return _reissues(c, body)
    return False


def fenced(c: sqlite3.Connection, kind: str, body: Mapping[str, object]) -> None:
    """Refuse a new money obligation while Finance turns off: FinanceError(not_available, FENCED_WORDS)."""
    if turning_off(c) and obligation(c, kind, body):
        raise FinanceError(NOT_AVAILABLE, FENCED_WORDS)


def ask_fenced(c: sqlite3.Connection, kind: str, body: Mapping[str, object]) -> None:
    """Refuse a new Finance ask while Finance turns off, unless what is asked winds Finance down."""
    if kind in WIND_DOWN or (kind == "payment_create" and _bill_payment(c, body)):
        return
    if turning_off(c):
        raise FinanceError(NOT_AVAILABLE, FENCED_WORDS)


# ------------------------------------------------------------------------------------------------ resolving
def _child(key: str, card: Mapping[str, Any]) -> str:
    """One card's freeze key under the request's: the same on a retry, its own per card, and within actions.MAX_KEY
    however long the request's key is."""
    digest = hashlib.sha256(f"{key}\n{card['id']}".encode()).hexdigest()[:40]
    return f"turn-off-freeze:{digest}"


def freeze_cards(c: sqlite3.Connection, who: str, key: str, at: str | None = None) -> dict[str, Any]:
    """Freeze every active card an owner did not keep active, as `who` through card_freeze (one action per card, each
    with its own idempotency key under `key`). What each came to, by card id."""
    from . import actions

    done: dict[str, Any] = {}
    for card in active_cards(c):
        if card["kept"]:
            continue
        res = actions.act(
            c, who, "card_freeze", {"card_id": card["id"], "reason": FENCED_WORDS}, _child(key, card), at=at
        )
        done[card["id"]] = {"status": res.status, "reason": res.reason}
    return done


# ------------------------------------------------------------------------------------------------ the final check
def wind_down(c: sqlite3.Connection, at: str) -> None:
    """In the start's final write, with nothing open: every soft hold still held is released ("Finance turned off"),
    and the time Finance went off is kept for its catch-up. Waiting inbox and event rows stay as they are."""
    held = [str(r[0]) for r in c.execute("SELECT id FROM fin_holds WHERE status='held' ORDER BY id").fetchall()]
    if held:
        c.execute(
            f"UPDATE fin_holds SET status='released', released_at=? WHERE status='held' AND id IN ({_marks(held)})",
            (at, *held),
        )
        tico.audit(c, SYSTEM, "finance.holds_released", "finance", {"reason": HOLD_REASON, "holds": held})
    _store_it(c, {"off_at": at})


def reopened(c: sqlite3.Connection, blockers: Sequence[Mapping[str, Any]], at: str) -> None:
    """In the start's final write, with something still open: Finance keeps turning off and starts to finish it; the
    owner is told what reopened."""
    owner = tico.owner_person(c)
    lines = ", ".join(f"{b['label'].lower()} ({b['count']})" for b in blockers)
    tico.audit(c, SYSTEM, "finance.turn_off_reopened", "finance", {"blockers": [dict(b) for b in blockers]})
    if not owner:
        return
    text = (
        f"Finance did not turn off at this restart: {lines} reopened. It keeps turning off and runs until they are "
        "resolved; Settings > Modules lists them."
    )
    c.execute("SAVEPOINT fin_turn_off_notice")
    try:
        tico.notice(c, owner, text)
        c.execute("RELEASE fin_turn_off_notice")
    except tico.Refused:
        c.execute("ROLLBACK TO fin_turn_off_notice")
        c.execute("RELEASE fin_turn_off_notice")


def resumed(c: sqlite3.Connection, at: str) -> None:
    """A turn-off cancelled (Finance back to on, in the same write): each card held back for want of an allocation that
    has one now is issued, as an allocation edit would have issued it had Finance not been turning off."""
    from . import cards
    from .context import is_set_up, load

    if not is_set_up(c):
        return
    held = [
        str(r[0])
        for r in c.execute(
            "SELECT id FROM fin_cards WHERE sync_status=? AND status!='canceled' ORDER BY created_at, id",
            (cards.WAITING,),
        ).fetchall()
    ]
    if held:
        ctx = load(c, at)
        for card_id in held:
            cards.sync(ctx, card_id, "", SYSTEM)


# ------------------------------------------------------------------------------------------------ the catch-up
def off_since(c: sqlite3.Connection) -> str | None:
    """When Finance went off, while its catch-up has not run since it came back on; None otherwise."""
    value = _stored(c).get("off_at")
    return str(value) if isinstance(value, str) and value else None


def catching_up(c: sqlite3.Connection) -> bool:
    """Whether the catch-up still has to drain what was kept: upkeep leaves the kept events alone until then."""
    return off_since(c) is not None and not turning_off(c)


RETAINED = "retained"  # fin_inbox.status of a row kept from before Finance went off, until the catch-up's sync ends


Step = Callable[[], object]  # one pass; what it answers is what failed in it (None or empty: nothing)


def set_aside(store: Any) -> bool:
    """When Finance starts On after being off: every inbox row not yet handled, kept from before it went off or taken
    in while it was off, waits out the catch-up's sync (status `retained`), so nothing handles it before what the sync
    reads afresh. Run before Finance's workers start. Whether a catch-up is due."""
    with store.transaction() as c:
        since = off_since(c)
        if since is None or turning_off(c):
            return False
        c.execute("UPDATE fin_inbox SET status=? WHERE status='new'", (RETAINED,))
    return True


TRIES = 3  # full sync attempts before the kept backlog is handed on as it is, with the owner told
PAUSE = 60.0  # seconds between attempts
BOOK_PAGES = 1_000  # books pages one attempt reads at most while the books are still read in full


def _full_sync(
    store: Any, sync_bank: Step, sync_books: Step, books_reading: Callable[[], bool], halt: threading.Event
) -> list[str]:
    """One full bank pass, then books passes until the books are read through. What failed, in words ([] when
    everything was read afresh)."""
    problems = [str(p) for p in cast(Sequence[object], sync_bank() or [])]
    with store.read() as c:
        problems += [
            f"the bank connection {r[0]} is in error"
            for r in c.execute("SELECT id FROM fin_connections WHERE status='error' ORDER BY id").fetchall()
        ]
    for _page in range(BOOK_PAGES):
        found = [str(p) for p in cast(Sequence[object], sync_books() or [])]
        problems += found
        if found or halt.is_set() or not books_reading():
            break
    else:
        problems.append(f"the books were still being read after {BOOK_PAGES} pages")
    return problems


def catch_up(
    store: Any,
    *,
    sync_bank: Step,
    sync_books: Step,
    books_reading: Callable[[], bool] = lambda: False,
    resume: Callable[[], object] = lambda: None,
    halt: threading.Event | None = None,
    tries: int = TRIES,
    pause: float = PAUSE,
    at: Callable[[], str] = tico.now,
) -> list[str]:
    """Finance's catch-up after it was off (see the module), in order. `sync_bank` runs a full pass of every bank
    connection and `sync_books` one books pass (read again while `books_reading`); each answers what failed. The kept
    inbox is handed on only after both have read everything afresh, or after `tries` attempts, with the owner told;
    then `resume` (Finance's bank and books workers) and the webhook presets. Kept `finance.*` events are never marked
    handled here: upkeep delivers each once the catch-up's mark is gone. A `halt` (the app stopping) leaves the backlog
    kept, for the next start. The steps it ran, by name."""
    from . import actions, books_link, posting
    from .context import is_set_up, load

    halt = halt or threading.Event()
    ran: list[str] = []
    if not set_aside(store):
        return ran
    with store.read() as c:
        since = str(off_since(c))
    with store.transaction() as c:
        actions.revalidate_org(c, at())
        ran.append("revalidate_org")
    with store.transaction() as c:
        if is_set_up(c):
            ctx = load(c, at())
            month, last = since[:7], ctx.at[:7]
            while month <= last:
                posting.ensure_period(ctx, month + "-01")
                year, mon = int(month[:4]), int(month[5:7]) + 1
                month = f"{year + (mon > 12):04d}-{(mon - 1) % 12 + 1:02d}"
        ran.append("periods")
    problems: list[str] = []
    for attempt in range(max(1, tries)):
        with store.transaction() as c:  # every connection is due now: the passes below read each one in full
            c.execute("UPDATE fin_connections SET next_sync_at=NULL WHERE status IN ('active','error')")
        problems = _full_sync(store, sync_bank, sync_books, books_reading, halt)
        ran += ["bank_sync", "books_sync"]
        if not problems or halt.is_set() or attempt == tries - 1 or halt.wait(pause):
            break
    if halt.is_set():
        return ran
    hand_on(store, since, problems, at())
    ran.append("drain")
    resume()
    books_link.ensure_triggers(store, now=at())
    ran.append("webhooks")
    return ran


def hand_on(store: Any, since: str, problems: Sequence[str], at: str) -> None:
    """The catch-up's end, in one write: every kept inbox row goes back to its worker (`new`), where each event is
    read again whole and taken in by its version, so one older than what the sync read changes nothing; kept events
    are left to upkeep's drain. Its mark goes, and the owner is told when the sync could not read everything."""
    with store.transaction() as c:
        back = c.execute("UPDATE fin_inbox SET status='new' WHERE status=?", (RETAINED,)).rowcount
        events = _count(c, "SELECT count(*) FROM fin_events WHERE drained_at IS NULL")
        tico.audit(
            c,
            SYSTEM,
            "finance.caught_up",
            "finance",
            {
                "off_at": since,
                "synced": not problems,
                "problems": list(problems[:5]),
                "inbox_handed_on": back,
                "events_to_deliver": events,
            },
        )
        owner = tico.owner_person(c)
        if problems and owner:
            c.execute("SAVEPOINT fin_catch_up")
            try:
                tico.notice(
                    c,
                    owner,
                    "Finance is back on, but its catch-up could not read everything afresh "
                    f"({problems[0]}): what arrived while it was off is handled as it is.",
                )
                c.execute("RELEASE fin_catch_up")
            except tico.Refused:
                c.execute("ROLLBACK TO fin_catch_up")
                c.execute("RELEASE fin_catch_up")
        stored = _stored(c)  # only the catch-up's own mark: a turn-off asked for meanwhile keeps its acks
        stored.pop("off_at", None)
        _store_it(c, stored)


def give_up(store: Any, reason: str, at: Callable[[], str] = tico.now) -> bool:
    """A catch-up that failed outright: its kept backlog is handed on as it is and the owner told, so Finance's events
    are never held back until another start. Whether there was a catch-up to end."""
    with store.read() as c:
        since = off_since(c)
        if since is None or turning_off(c):
            return False
    hand_on(store, since, [reason], at())
    return True
