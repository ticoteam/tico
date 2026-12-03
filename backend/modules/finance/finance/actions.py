"""Finance's one write path (spec §5). Every change is an action: checked against rights, view and the default gates,
then committed, sent to one person for approval, denied or failed, and recorded in `fin_actions` with its audit row
in the same transaction. Callers outside backend/modules/finance/finance write only through here.

An approval is an OK bound to exactly what was shown (backend/task_asks.py, subject `finance:<action id>`), asked of
one person on a task of its own; the action's `approval_id` is the OK's requirement id. A bot never gives one: only the
named person's own click on its preview in Tico does, and never the person who asked (`_approver`). Once the OK is
given (`ok_given`, in the click's own transaction; the hourly `ok_sweep` only ends what was sent back or withdrawn and
never claims an OK), `approval_decided` checks the OK is the one
Finance asked for, given by that person, for exactly the payload about to run, re-checks rights, view and budgets, uses
it, and commits, all in one transaction."""

import json
import logging
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, cast

from .... import hubdb as tico_db
from . import (
    attribution,
    banking,
    budgeting,
    campaigns,
    cards,
    catalog,
    documents,
    gating,
    handlers,
    jobs,
    mirror,
    receipts,
    payments,
    subscriptions,
)
from . import prepaids, purchasing, topups
from . import posting
from . import raw_totals, runs
from . import setup as setup_mod
from . import books_link, books_sync, delivery, rights, sync, tax, turn_off, usage
from . import statement_upload, vendors
from .context import APPROVER_KEY, Ctx, is_set_up, load
from .core import kinds as K
from .core import org as O
from .core import rights as R
from .core import validate as V
from .core.errors import CONFLICT, DENIED, INVALID, NOT_AVAILABLE, NOT_FOUND, FinanceError, Named
from .store import actions as SX
from .store import budgets as SB
from .store import usage as SU
from .store import ledger as SL
from .store import tico

# What part B and the HTTP routes call.
setup = setup_mod.setup
SetupResult = setup_mod.SetupResult
post_entry = posting.post_entry
HoldDecision = budgeting.HoldDecision
hold_place = budgeting.hold_place
hold_settle = budgeting.hold_settle
hold_release = budgeting.hold_release
holds_expire = budgeting.holds_expire
budget_state = budgeting.budget_state
budget_for = budgeting.budget_for
SYSTEM = O.SYSTEM
Principal = O.Principal
log = logging.getLogger(__name__)


def bills_address_set(ctx: Ctx, who: str, p: V.Payload) -> handlers.Plan:
    """The bills address vendors send bills to (spec §5), set or cleared (""): the settings route asks through here."""
    V.only(p, ("address",))
    if "address" not in p:
        raise FinanceError(INVALID, "address is the bills address, or empty to clear it")
    value = str(p["address"] or "").strip().lower()

    def apply(aid: str) -> handlers.Result:
        set_bills_email(ctx.c, value, by=who, at=ctx.at)
        return {"address": value or None}

    return handlers.Plan(K.ALLOW, "Set the bills address" if value else "Clear the bills address", apply)


def books_disconnect(ctx: Ctx, who: str, p: V.Payload) -> handlers.Plan:
    """A books connection's local part (spec §5): its credentials leave Tico's vault and its ids are cleared, and the
    connection is disconnected. Its HQ grant is revoked first, outside any transaction, by books_link.drop."""
    from .store import mirror as SM

    V.only(p, ("connection_id",))
    cid = V.text(p, "connection_id", 80)
    if cid not in {str(row[0]) for row in SM.books_connections(ctx.c)}:
        raise FinanceError(NOT_FOUND, "no such books connection")

    def apply(aid: str) -> handlers.Result:
        books_link.clear_local(ctx.c, cid, now=ctx.at)
        return {"connection_id": cid, "status": "disconnected"}

    return handlers.Plan(K.ALLOW, "Disconnect the books connection", apply)


def finance_approver_set(ctx: Ctx, who: str, p: V.Payload) -> handlers.Plan:
    """The one person finance-admin approvals go to (spec §16): named by the owner, or "" to send them back to the owner.
    Only a person on the org chart can be named, never a bot."""
    from .store import ledger as SL

    V.only(p, ("approver",))
    if "approver" not in p:
        raise FinanceError(INVALID, "approver is a person, or empty for the owner")
    value = str(p["approver"] or "").strip()
    if value and not ctx.org.is_person(value):
        raise FinanceError(INVALID, "the finance approver is a person on the org chart")

    def apply(aid: str) -> handlers.Result:
        SL.set_setting(ctx.c, APPROVER_KEY, value or None, who, ctx.at)
        return {"approver": value or None}

    return handlers.Plan(
        K.ALLOW, "Name the finance approver" if value else "Send finance approvals to the owner", apply
    )


# Every live kind's planner: phase 0's in handlers, then banking, cards, payments, rules, and payables/receivables.
PLANNERS: dict[str, handlers.Planner] = {
    **handlers.PLANNERS,
    "connection_create": banking.connection_create,
    "reconcile": banking.reconcile,
    "reconcile_undo": banking.reconcile_undo,
    "connection_sync": banking.connection_sync,
    "connection_disconnect": banking.connection_disconnect,
    "connection_map": banking.connection_map,
    "money_account_add": banking.money_account_add,
    "connection_settings": banking.connection_settings,
    "bills_address_set": bills_address_set,
    "books_disconnect": books_disconnect,
    "finance_approver_set": finance_approver_set,
    **cards.PLANNERS,
    **payments.PLANNERS,
    **gating.PLANNERS,
    **documents.PLANNERS,
    **mirror.PLANNERS,
    **tax.PLANNERS,
    **raw_totals.PLANNERS,
    **catalog.PLANNERS,
    **purchasing.PLANNERS,
    **prepaids.PLANNERS,
    **topups.PLANNERS,
    **attribution.PLANNERS,
    **campaigns.PLANNERS,
    **receipts.PLANNERS,
    **subscriptions.PLANNERS,
    **vendors.PLANNERS,
    **statement_upload.PLANNERS,
}
assert set(PLANNERS) == set(K.LIVE)

STATUSES = ("committed", "needs_approval", "denied", "failed", "withdrawn")
DENIAL_CODES = (DENIED, NOT_AVAILABLE)
SOURCE = "finance"  # what an OK's content says it is for
SUBJECT = "finance:"  # an OK's subject: this and the action id
MAX_KEY = 200
CARD_NUMBER_REFUSED = V.CARD_NUMBER_REFUSED
# Payload fields a planner fills in when the asker leaves them out (Plan.resolved): a retry without them is the same
# request.
RESOLVED_KEYS = frozenset(
    {"effective_from", "date", "raise_check", "recipient_version", "provider_user_id", delivery.MAIL}
)
# What an invoice email's approval is for (its addresses, text, document and mailbox): a change to any of it before the
# approval is decided voids the ask, and it is asked again (approval_decided).
MAIL_MOVED = "the invoice email changed since it was asked: its addresses, text, subject, document or mailbox"
RECIPIENT_RULE = payments.RECIPIENT_RULE  # the rule an approval asked for changed payee details names
NEW_RECIPIENT_RULE = payments.NEW_RECIPIENT_RULE


@dataclass(frozen=True)
class ActionResult:
    status: str
    kind: str
    action_id: str | None = None
    result: Mapping[str, object] = field(default_factory=lambda: dict[str, object]())
    code: str = ""
    reason: str = ""
    approval_id: str | None = None
    approver: str | None = None
    rule: str = ""
    dry_run: bool = False
    impact: Mapping[str, object] = field(default_factory=lambda: dict[str, object]())
    replayed: bool = False  # the key's earlier action, returned again: nothing was done now

    def as_dict(self) -> dict[str, object]:
        return {
            "status": self.status,
            "kind": self.kind,
            "action_id": self.action_id,
            "result": dict(self.result),
            "code": self.code,
            "reason": self.reason,
            "approval_id": self.approval_id,
            "approver": self.approver,
            "rule": self.rule,
            "dry_run": self.dry_run,
            "impact": dict(self.impact),
        }


def _canonical(payload: object) -> dict[str, object]:
    """The payload as stored and hashed: plain JSON, keys sorted, its top-level ids (`*_id`, `obligation`) trimmed as
    the planners read them, so a stored id always matches the record it names (a bill's waiting asks are found by
    it)."""
    if not isinstance(payload, Mapping):
        raise FinanceError(INVALID, "payload is an object")
    try:
        loaded: object = json.loads(json.dumps(payload, sort_keys=True))
    except (TypeError, ValueError):
        raise FinanceError(INVALID, "payload is plain JSON") from None
    return _trim_ids(cast(dict[str, object], loaded))


# Payload fields that name a teammate beyond `teammate` itself (anywhere): the kind and, when one says so, the field
# that must name a teammate for it to be one.
TEAMMATE_FIELDS: dict[str, tuple[str, str]] = {
    "view_grant": ("subject", "subject_kind"),
    "allocation_set": ("target_id", "target_kind"),
    "card_create": ("holder", ""),
}


def _teammates(c: sqlite3.Connection, kind: str, body: dict[str, object]) -> dict[str, object]:
    """The payload with each teammate it names as the org chart keys it (`bot:<slug>` as `bot:<id>`), fixed when it is
    asked: what is stored, approved and run names the bot that was asked about, even if its slug changes hands."""

    def walk(value: object) -> object:
        if isinstance(value, dict):
            items = cast(dict[str, object], value).items()
            return {k: tico.teammate(c, v) if k == "teammate" and isinstance(v, str) else walk(v) for k, v in items}
        if isinstance(value, list):
            return [walk(v) for v in cast(list[object], value)]
        return value

    out = cast(dict[str, object], walk(body))
    key, kind_key = TEAMMATE_FIELDS.get(kind, ("", ""))
    if key and isinstance(out.get(key), str) and (not kind_key or out.get(kind_key, "teammate") == "teammate"):
        out[key] = tico.teammate(c, str(out[key]))
    return out


def _trim_ids(payload: Mapping[str, object]) -> dict[str, object]:
    return {
        k: v.strip() if isinstance(v, str) and (k.endswith("_id") or k == "obligation") else v
        for k, v in payload.items()
    }


def _replayed_reason(c: sqlite3.Connection, p: O.Principal, row: Mapping[str, object], at: str | None) -> str:
    """The reason a replay returns: a refusal's names come back only for a caller who may see each budget it named
    (spec §7.5); otherwise the fallback its record kept."""
    fallback = str(row["reason"] or "")
    result = cast(dict[str, Any], json.loads(str(row["result"] or "{}")))
    if "named" not in result:
        return fallback
    try:
        ctx = load(c, at)
    except FinanceError:
        return fallback
    return handlers.named_reason(ctx, p.who, fallback, result)


def _stored(row: Mapping[str, object], full: bool = False) -> ActionResult:
    """An action as recorded. A replay or a status lookup carries the id, status, code and reason only (`full` is for
    the call that just committed it): finance data is read fresh through finance/reads with the caller's current view,
    so a retry after a revoked grant returns nothing they may no longer see (spec §5)."""
    result = cast(dict[str, object], json.loads(str(row["result"] or "{}"))) if full else dict[str, object]()
    return ActionResult(
        status=str(row["status"]),
        kind=str(row["kind"]),
        action_id=str(row["id"]),
        result={k: v for k, v in result.items() if k != "what"},
        code=str(row["code"] or ""),
        reason=str(row["reason"] or ""),
        approval_id=str(row["approval_id"] or "") or None,
        approver=str(row["approval_to"] or "") or None,
        rule=str(row["rule_id"] or ""),
    )


def _approval_payload(action_id: str, kind: str, payload: Mapping[str, object], what: str) -> dict[str, object]:
    shown = {k: v for k, v in payload.items() if k not in K.SERVER_ONLY_KEYS}
    out: dict[str, object] = {"source": SOURCE, "action_id": action_id, "kind": kind, "what": what, "payload": shown}
    if kind in K.SPEND:
        # A Tico spend approval names the amount and the account it comes from (its rule 7 refuses one without).
        out["amount"] = payload.get("amount")
        out["account"] = str(
            payload.get("money_account_id") or payload.get("account_id") or payload.get("from_account") or "bank"
        )
    return out


def _audit(
    c: sqlite3.Connection,
    p: O.Principal,
    action_id: str,
    kind: str,
    status: str,
    code: str = "",
    extra: Mapping[str, object] | None = None,
) -> None:
    tico.audit(
        c,
        p.actor,
        f"finance.{kind}",
        action_id,
        {"status": status, "code": code, "on_behalf_of": p.for_actor, "rule": p.rule, **(extra or {})},
    )


def _hooks(c: sqlite3.Connection) -> list[object] | None:
    return cast(list[object] | None, getattr(c, "after_commit", None))


def _savepoint(c: sqlite3.Connection, name: str) -> int:
    """Open the savepoint; returns how many after-commit callbacks were queued before it."""
    c.execute(f"SAVEPOINT {name}")
    hooks = _hooks(c)
    return len(hooks) if hooks is not None else 0


def _rollback(c: sqlite3.Connection, name: str, mark: int) -> None:
    """Undo to the savepoint, with the after-commit callbacks queued since (a ring for an undone card change)."""
    c.execute(f"ROLLBACK TO SAVEPOINT {name}")
    c.execute(f"RELEASE SAVEPOINT {name}")
    hooks = _hooks(c)
    if hooks is not None:
        del hooks[mark:]


def _release(c: sqlite3.Connection, name: str) -> None:
    c.execute(f"RELEASE SAVEPOINT {name}")


def _requester(c: sqlite3.Connection, who: str) -> str:
    """Who the OK is asked by: the teammate, or Tico for system work."""
    return who if who != O.SYSTEM and tico.known_actor(c, who) else "keeper"


def _same_request(prior: Mapping[str, object], body: Mapping[str, object]) -> bool:
    """Whether a stored payload is this request: equal, or equal but for defaults the planner filled in. Ids compare
    trimmed, so a request stored before ids were trimmed still replays."""
    prior = _trim_ids(prior)
    if prior == body:
        return True
    extra = set(prior) - set(body)
    return extra <= RESOLVED_KEYS | {"details_ref"} and all(prior.get(k) == v for k, v in body.items())


def _approver(ctx: Ctx, gate: K.Gate, who: str) -> str:
    """The one person the gate sends this to now, or "" when it needs nobody (it allows, or its approver asked)."""
    if gate.outcome != "needs_approval":
        return ""
    approver = O.approver(ctx.org, gate.who, who, ctx.approver_setting(), gate.person)
    if approver == who and who != ctx.org.owner:
        # A rule can make a gate stricter than the right's, and the person it names may be the requester (a finance
        # approver asking). Their own approval is never permission: the install owner decides instead (spec §6.3).
        approver = ctx.org.owner
    if not approver:
        raise FinanceError(DENIED, "nobody can approve this: the install has no owner")
    return "" if approver == who else approver


def _decider(ctx: Ctx, row: Mapping[str, object], gate: K.Gate, who: str) -> str:
    """Who decides an approved action now (_approver). A request asked of the requester's manager (default:budget-request)
    keeps that route here: while deciding, figure_route is "" (the true figures), so the planned gate may no longer name
    the manager. The manager must still be the person the request was sent to, or it is asked again (spec 6.3)."""
    if str(row["rule_id"] or "") == handlers.REQUEST_GATE.rule:
        gate = gating.combine(handlers.REQUEST_GATE, gate, who)
    return _approver(ctx, gate, who)


def _mirror_refusal(kind: str) -> str:
    """Why a mirrored book does not take this kind. It names the kind only, never what the request sent."""
    return f"{kind} is not available while the books are a provider's (mirror mode)"


def _plan(
    ctx: Ctx, p: O.Principal, kind: str, payload: Mapping[str, object], action_id: str
) -> tuple[K.Gate, handlers.Plan]:
    """The right check first (a missing right is a denial, or for budgets a request to the asker's manager), then the
    kind's own checks and default gate, then the gate rules (§6.3), which run again whenever this does: at consume."""
    if ctx.book.mode == "mirror" and kind in mirror.REFUSED:
        raise FinanceError(NOT_AVAILABLE, _mirror_refusal(kind))
    if ctx.book.mode == "mirror" and prepaids.in_lines(payload):
        # The mirror's planners send bill lines to the provider as they are, which has no prepaid schedule.
        raise FinanceError(NOT_AVAILABLE, "prepaid bill lines are not available while the books are a provider's")
    by_right = K.authority(ctx.org, p.who, kind, ctx.rights(p.who))
    if by_right is not None and by_right.outcome == "deny":
        raise FinanceError(DENIED, f"{kind} needs {by_right.rule.removeprefix('right:')}")
    # A mirrored book sends its documents to the provider first: the mirror's planner queues the write.
    planner = mirror.DOC_PLANNERS.get(kind) if ctx.book.mode == "mirror" else None
    plan = (planner or PLANNERS[kind])(ctx, p.who, payload)
    gate = by_right or plan.gate
    if by_right is not None:
        gate = gating.combine(by_right, plan.gate, p.who)
    judged = gating.judge(ctx, p, kind, gate, plan, action_id)
    return judged.gate, judged.plan


def act(
    c: sqlite3.Connection,
    principal: O.Principal | str,
    kind: str,
    payload: Mapping[str, object],
    idempotency_key: str,
    dry_run: bool = False,
    at: str | None = None,
) -> ActionResult:
    """Request one Finance action. The same key returns the first result and does nothing again. A dry run writes
    nothing and says what would happen: the outcome, the rule, the approver and the budget impact."""
    p = O.principal(principal)
    key = (idempotency_key or "").strip()
    if not key or len(key) > MAX_KEY:
        return ActionResult(status="failed", kind=kind, code=INVALID, reason=f"an idempotency key is 1-{MAX_KEY} chars")
    book = SL.book(c)
    if book is not None and book.mode == "mirror" and kind in mirror.REFUSED:
        # Refused before any check reads the payload, so a sealed-payload or card-number error never answers first. Not
        # recorded: the request may name bank details, and a refusal that names none needs no stored copy.
        return ActionResult(status="denied", kind=kind, code=NOT_AVAILABLE, reason=_mirror_refusal(kind))
    try:
        body, sealed = payments.strip_details(c, kind, _teammates(c, kind, _canonical(payload)))
    except FinanceError as e:
        return ActionResult(status="failed", kind=kind, code=e.code, reason=e.message)
    except tico.Refused as e:
        return ActionResult(status="failed", kind=kind, code=NOT_AVAILABLE, reason=str(e)[:300])
    if V.has_card_number(body):
        return ActionResult(status="failed", kind=kind, code=INVALID, reason=CARD_NUMBER_REFUSED)
    if not dry_run:
        # Every caller's commit of a Finance action reaches the disk: a webhook rule, a books disconnect or a bills
        # address change opens a plain transaction, and losing an acknowledged money write to a power cut is not OK.
        tico_db.durable_commit(c)
        prior = SX.by_key(c, key)
        if prior is not None:
            if (
                prior["kind"] != kind
                or not _same_request(json.loads(prior["payload"]), body)
                or prior["actor"] != p.actor
            ):
                return ActionResult(
                    status="failed",
                    kind=kind,
                    code=CONFLICT,
                    reason="that idempotency key was used for a different request",
                )
            return replace(_stored(prior), reason=_replayed_reason(c, p, prior, at), replayed=True)
    action_id = tico.new_id()
    try:
        if kind not in K.ALL:
            raise FinanceError(INVALID, f"no Finance action {kind}")
        if kind not in K.LIVE:
            raise FinanceError(NOT_AVAILABLE, f"{kind} is not available yet")
        turn_off.fenced(c, kind, body)  # no new money obligation while Finance turns off
        ctx = load(c, at)
    except FinanceError as e:
        return _finish_refused(c, p, kind, body, key, action_id, e, dry_run, at)
    if not dry_run:
        handlers.suspend_unstanding(ctx)
    mark = _savepoint(c, "fin_act")
    try:
        if sealed and not dry_run:
            body = payments.seal_details(c, body, sealed, p.actor, ctx.at)
        gate, plan = _plan(ctx, p, kind, body, action_id)
        approver = _approver(ctx, gate, p.who)
        body = {**body, **plan.resolved}
        would = "needs_approval" if approver else "committed"
        if dry_run:
            _rollback(c, "fin_act", mark)
            return ActionResult(
                status=would,
                kind=kind,
                approver=approver or None,
                rule=gate.rule,
                dry_run=True,
                impact={**plan.impact, "summary": plan.summary},
            )
        if approver:
            what = _what(plan, action_id)
            SX.insert(
                c,
                action_id=action_id,
                kind=kind,
                payload=body,
                actor=p.actor,
                on_behalf_of=p.for_actor,
                rule_id=gate.rule,
                key=key,
                rules=_rule_rows(plan, gate.rule, gate.outcome),
                status="needs_approval",
                result={"what": what},
                code="",
                reason="",
                by=p.actor,
                at=ctx.at,
            )
            approval_id = _ask(ctx, action_id, kind, body, what, p.who, approver, gate.rule, plan.asks)
            _audit(c, p, action_id, kind, "needs_approval", extra={"approval_id": approval_id, "to": approver})
            _release(c, "fin_act")
            return ActionResult(
                status="needs_approval",
                kind=kind,
                action_id=action_id,
                approval_id=approval_id,
                approver=approver,
                rule=gate.rule,
                impact=plan.impact,
            )
        SX.insert(
            c,
            action_id=action_id,
            kind=kind,
            payload=body,
            actor=p.actor,
            on_behalf_of=p.for_actor,
            rule_id=gate.rule,
            key=key,
            rules=_rule_rows(plan, gate.rule, "allow"),
            status="committed",
            result={},
            code="",
            reason="",
            by=p.actor,
            at=ctx.at,
        )
        result = plan.apply(action_id)
        SX.finish(c, action_id, status="committed", result=result, code="", reason="", at=ctx.at)
        _audit(c, p, action_id, kind, "committed")
        _release(c, "fin_act")
        return ActionResult(
            status="committed", kind=kind, action_id=action_id, result=result, rule=gate.rule, impact=plan.impact
        )
    except FinanceError as e:
        _rollback(c, "fin_act", mark)
        if isinstance(e, gating.Denied) and not dry_run:
            gating.logged_denial(ctx, e, action_id)
        return _finish_refused(c, p, kind, body, key, action_id, e, dry_run, at)
    except (sqlite3.IntegrityError, tico.Refused) as e:
        _rollback(c, "fin_act", mark)
        return _finish_refused(c, p, kind, body, key, action_id, FinanceError("failed", str(e)[:300]), dry_run, at)
    except BaseException:
        _rollback(c, "fin_act", mark)
        raise


def carries_card_number(payload: Mapping[str, object]) -> bool:
    """Whether a payload holds a card number anywhere in it: a route then keeps no receipt of the payload as sent."""
    return V.has_card_number(payload)


def receipt_payload(c: sqlite3.Connection, kind: str, payload: Mapping[str, object]) -> dict[str, object]:
    """The payload as a route's idempotency receipt may hash it: bank account and routing numbers become a keyed
    fingerprint and the last 4, and a card number is never kept (the receipt says it was refused), so no receipt holds
    (or a plain hash of) a number."""
    try:
        body = payments.strip_details(c, kind, _canonical(payload))[0]
    except (FinanceError, tico.Refused):
        body = {k: v for k, v in payload.items() if k not in payments.BANK_FIELDS}
    return {"refused": CARD_NUMBER_REFUSED} if V.has_card_number(body) else body


def _recorded(named: Named | None) -> dict[str, object]:
    """What a refusal keeps of the budgets and cards it names: their ids and the sentence, never a name."""
    if named is None:
        return {}
    return {
        "named": {
            "budgets": list(named.budgets),
            "cards": list(named.cards),
            "template": named.template,
            "numbers": named.numbers,
            "plain": named.plain,
            "on": named.on,
        }
    }


def _finish_refused(
    c: sqlite3.Connection,
    p: O.Principal,
    kind: str,
    body: Mapping[str, object],
    key: str,
    action_id: str,
    e: FinanceError,
    dry_run: bool,
    at: str | None,
) -> ActionResult:
    """A denial or failure is recorded under its key too, so a retry gets the same answer. Bank details it sealed
    were rolled back with its savepoint, so the stored payload does not name them."""
    status = "denied" if e.code in DENIAL_CODES else "failed"
    body = {k: v for k, v in body.items() if k not in payments.REFS}
    if dry_run:
        return ActionResult(status=status, kind=kind, code=e.code, reason=e.message, dry_run=True)
    when = at or tico.now()
    SX.insert(
        c,
        action_id=action_id,
        kind=kind,
        payload=body,
        actor=p.actor,
        on_behalf_of=p.for_actor,
        rule_id=p.rule,
        key=key,
        rules=[],
        status=status,
        result=_recorded(e.named),
        code=e.code,
        reason=e.named.fallback if e.named else e.message,
        by=p.actor,
        at=when,
    )
    _audit(c, p, action_id, kind, status, e.code)
    return ActionResult(status=status, kind=kind, action_id=action_id, code=e.code, reason=e.message)


def _what(plan: handlers.Plan, action_id: str) -> str:
    """The approval's text: the plan's summary and the reason of each rule that needs approval, so the approver sees
    every reason (an over-budget payment that also needs a new recipient's approval names both)."""
    reasons = [why for _, why in plan.asks if why]
    named = f"{plan.summary}; {'; '.join(reasons)}" if reasons else plan.summary
    return f"{named} (Finance action {action_id})"


def _rule_rows(plan: handlers.Plan, gate_rule: str, outcome: str) -> list[dict[str, object]]:
    """The rules an action records: every rule that needs approval (its approval names and covers each one), else the
    gate's own outcome."""
    asked: list[dict[str, object]] = [{"rule": rule, "outcome": "needs_approval"} for rule, _ in plan.asks]
    return asked or [{"rule": gate_rule, "outcome": outcome}]


def _uncovered(row: Mapping[str, object], plan: handlers.Plan) -> set[str]:
    """The rules the plan needs now that the approval did not name. An approval covers only what it named; a re-ask for
    changed payee details also names the new-recipient rule, for that same recipient (the action is for that one)."""
    named = payments.asked_rules(row)
    if RECIPIENT_RULE in named:
        named.add(NEW_RECIPIENT_RULE)
    return {rule for rule, _ in plan.asks if rule not in named}


def _ask(
    ctx: Ctx,
    action_id: str,
    kind: str,
    body: Mapping[str, object],
    what: str,
    who: str,
    approver: str,
    rule: str,
    asks: Sequence[tuple[str, str]] | None = None,
) -> str:
    turn_off.ask_fenced(ctx.c, kind, body)  # no new Finance ask while Finance turns off, unless it winds down
    requester = _requester(ctx.c, who)
    payload = _approval_payload(action_id, kind, body, what)
    title = what.removesuffix(f" (Finance action {action_id})")
    approval_id = tico.ok_ask(ctx.c, requester, approver, title, SUBJECT + action_id, payload)
    named = None if asks is None else [{"rule": r, "outcome": "needs_approval"} for r, _ in asks]
    SX.asked(
        ctx.c,
        action_id,
        approval_id=approval_id,
        approval_hash=tico.content_hash(payload),
        requester=requester,
        to=approver,
        rule_id=rule,
        payload=body,
        at=ctx.at,
        rules=named,
    )
    return approval_id


# ------------------------------------------------------------------------------------------------ decisions
def _expected(row: Mapping[str, object]) -> dict[str, object]:
    """The content an action's OK must be bound to: the payload as it was asked, with its text."""
    result = json.loads(str(row["result"] or "{}"))
    return _approval_payload(
        str(row["id"]), str(row["kind"]), json.loads(str(row["payload"])), str(result.get("what", ""))
    )


def verify(row: Mapping[str, object], found: Mapping[str, object]) -> str:
    """Whether a given OK is the one this action waits on: asked by Finance for this action, given by the person it
    was asked of (never a bot, never anyone else), not used, for exactly the payload about to run. "" when it is;
    "payload" when the payload differs (ask again); else why not."""
    if found.get("subject") != SUBJECT + str(row["id"]):
        return "it is an OK for something else"
    if found.get("asked_by_id") != row["approval_by"]:
        return "Finance did not ask for it"
    given_by = str(found.get("ok_by_id") or "")
    if not tico.is_person(given_by) or given_by != row["approval_to"]:
        return "it was given by someone other than the person it was asked of"
    if found.get("used_at"):
        return "it was already used"
    expected = tico.content_hash(_expected(row))
    if found.get("content_hash") != expected or row["approval_hash"] != expected:
        return "payload"
    return ""


def _close(
    ctx: Ctx, row: Mapping[str, object], status: str, code: str, reason: str, named: Named | None = None
) -> ActionResult:
    """End a waiting action: it releases any hold it reserved, and the key's result is final (ask again with a new
    key). A refusal that named budgets keeps its fallback and record, as a refused call does (`named`)."""
    action_id = str(row["id"])
    text = named.fallback if named else reason
    budgeting.release_for(ctx, "action", action_id)
    payments.drop_details(ctx.c, json.loads(str(row["payload"] or "{}")))
    SX.finish(ctx.c, action_id, status=status, result=_recorded(named), code=code, reason=text, at=ctx.at)
    if row["approval_id"]:  # its OK is not needed any more: the task it was asked on closes with why
        tico.ok_withdraw(ctx.c, str(row["approval_id"]), text)
    if str(row["kind"]) == "payment_create":  # a scheduled bill that asked for it is open again, and says why
        documents.payment_ask_ended(ctx, action_id, json.loads(str(row["payload"] or "{}")), status, text)
    p = O.Principal(actor=str(row["actor"]), for_actor=str(row["on_behalf_of"] or ""))
    _audit(ctx.c, p, action_id, str(row["kind"]), status, code, {"approval_id": row["approval_id"]})
    done = _stored(SX.by_id(ctx.c, action_id))
    return replace(done, reason=reason) if named else done  # the caller who just refused it gets the sentence


def withdraw_bill_asks(ctx: Ctx, bill_id: str, keep: str, why: str) -> list[str]:
    """End every waiting ask about paying this bill (its scheduled payment's payment_create, an earlier bill_schedule
    or bill_unschedule) other than `keep`: its OK is withdrawn and it can never run, so an OK given for one schedule
    never acts on a newer one. The ids ended."""
    out: list[str] = []
    for row in SX.waiting(ctx.c, ("payment_create", "bill_schedule", "bill_unschedule")):
        body = json.loads(str(row["payload"] or "{}"))
        mine = (
            str(body.get("obligation") or "").strip() == f"bill:{bill_id}"
            if row["kind"] == "payment_create"
            else str(body.get("bill_id") or "").strip() == bill_id
        )  # trimmed as the planners read them
        if not mine or str(row["id"]) == keep:
            continue
        _close(ctx, row, "withdrawn", "withdrawn", why)
        out.append(str(row["id"]))
    return out


def revalidate_org(c: sqlite3.Connection, at: str | None = None) -> None:
    """Tico's org chart, membership or a grantor's view changed outside an action: write down what that did to the view
    grants now (spec §7.5), the same revalidation an action runs. Called inside Tico's own writes (a roster save, a bot
    edit, an archive, a recruit), so a Finance fault must not fail them: the revalidation runs in a savepoint, and a
    fault rolls back its partial writes, logs the traceback and returns, leaving the caller's change intact. The next
    Finance action runs the same revalidation again. A no-op until Finance is set up."""
    if not is_set_up(c):
        return
    mark = _savepoint(c, "fin_revalidate")
    try:
        handlers.suspend_unstanding(load(c, at))
    except Exception:
        _rollback(c, "fin_revalidate", mark)
        log.exception("Finance could not revalidate its view grants after an org change; the change stands")
    else:
        _release(c, "fin_revalidate")


def approval_decided(c: sqlite3.Connection, approval_id: str, at: str | None = None) -> ActionResult | None:
    """Act on how a Finance action's OK stands, in the caller's transaction: given, it commits once (re-checked); sent
    back, the action is denied; withdrawn (or gone), the action ends. None when the OK is not Finance's. Safe to call
    more than once."""
    row = SX.by_approval(c, approval_id)
    if row is None:
        return None
    tico_db.durable_commit(c)  # an OK can move money: its commit reaches the disk (act says why)
    if row["status"] != "needs_approval":
        return _stored(row)
    ctx = load(c, at)
    handlers.suspend_unstanding(ctx)
    found = tico.ok_grant(c, approval_id)
    standing = tico.ok_standing(c, approval_id)
    if found is None:
        return _close(ctx, row, "withdrawn", "withdrawn", "its OK is gone")
    if standing == "waiting":
        return _stored(row)
    if standing == "sent_back":
        return _close(ctx, row, "denied", "declined", f"sent back by {row['approval_to']}")
    if standing != "ok":
        return _close(ctx, row, "withdrawn", "withdrawn", "its OK was withdrawn; ask again")
    problem = verify(row, found)
    p = O.Principal(actor=str(row["actor"]), for_actor=str(row["on_behalf_of"] or ""), rule=str(row["rule_id"] or ""))
    kind, body = str(row["kind"]), json.loads(str(row["payload"]))
    if problem:
        # Any mismatch voids the approval and asks again (§5): only a declined approval closes denied (above).
        return _reask(ctx, row, p, kind, body, problem)
    mark = _savepoint(c, "fin_decide")
    try:
        ctx.deciding = True
        ctx.decider = str(found.get("ok_by_id") or "")  # the person who gave the OK (verify: approval_to)
        gate, plan = _plan(ctx, p, kind, body, str(row["id"]))
        now_to = _decider(ctx, row, gate, p.who)
        unnamed = _uncovered(row, plan)
        if now_to == "" and gate.outcome == "needs_approval":
            # The planned gate's only decider is the requester (the install owner's own raise): nobody else decides it,
            # so it is not a rule the approval missed. Other rules the plan now needs still ask again.
            unnamed.discard(gate.rule)
        if (
            payments.moved(body, plan.resolved)
            or unnamed
            or _mail_moved(body, plan)
            or (now_to and (now_to != row["approval_to"] or _drifted(body, plan)))
        ):
            # The person who decides this changed since it was asked (a new manager, a finance approver named), or the
            # planner would now fix a value differently from the approved one (a parent raise that moved). When nobody
            # needs to decide it any more, it runs below with the plan as it now stands. A rule the plan now needs that
            # the approval did not name (a budget that went over since) is asked again as well, never run on this one.
            # An invoice email that changed is asked again too, whoever decides it (no send approval for the new one).
            _rollback(c, "fin_decide", mark)
            if unnamed:
                return _reask(
                    ctx, row, p, kind, body, f"a rule now needs approval it did not name: {', '.join(sorted(unnamed))}"
                )
            if _mail_moved(body, plan):
                return _reask(ctx, row, p, kind, body, MAIL_MOVED)
            return _reask(ctx, row, p, kind, body)
        tico.ok_use(c, approval_id, SUBJECT + str(row["id"]), _expected(row), str(row["approval_by"]))
        result = plan.apply(str(row["id"]))
        SX.finish(c, str(row["id"]), status="committed", result=result, code="", reason="", at=ctx.at)
        _audit(c, p, str(row["id"]), kind, "committed", extra={"approval_id": approval_id})
        tico.ok_settle(c, approval_id, "Done in Finance.")
        _release(c, "fin_decide")
        return _stored(SX.by_id(c, str(row["id"])), full=True)
    except FinanceError as e:
        _rollback(c, "fin_decide", mark)
        if isinstance(e, gating.Denied):
            gating.logged_denial(ctx, e, str(row["id"]))
        return _close(ctx, row, "denied" if e.code in DENIAL_CODES else "failed", e.code, e.message, e.named)
    except (sqlite3.IntegrityError, tico.Refused) as e:
        _rollback(c, "fin_decide", mark)
        return _close(ctx, row, "failed", "failed", str(e)[:300])
    except BaseException:
        _rollback(c, "fin_decide", mark)
        raise


def void_for_recipient(
    ctx: Ctx, old_action_id: str, kind: str, body: Mapping[str, object], summary: str, p: O.Principal
) -> str:
    """A queued payment's recipient was replaced after its approval: that approval is void, and the new details are asked
    for as a new action (its own payment, with its own key) of a finance admin (§5, §6.4 rule 1). The old action keeps its
    record. Called by payments.recheck; a pending OK is asked again by approval_decided instead. Returns the new OK's
    requirement id."""
    action_id = tico.new_id()
    what = f"{summary} (Finance action {action_id})"
    SX.insert(
        ctx.c,
        action_id=action_id,
        kind=kind,
        payload=body,
        actor=p.actor,
        on_behalf_of=p.for_actor,
        rule_id=RECIPIENT_RULE,
        key=f"reask-{old_action_id}-{body.get('recipient_version')}",
        rules=[{"rule": RECIPIENT_RULE, "outcome": "needs_approval"}],
        status="needs_approval",
        result={"what": what},
        code="",
        reason="the recipient's details changed; asked again",
        by=p.actor,
        at=ctx.at,
    )
    approver = payments.admin_person(ctx, p.who)
    if not approver:  # nobody else decides the new details (§6.3): the ask fails, as _reask fails one
        _close(ctx, SX.by_id(ctx.c, action_id), "failed", DENIED, "nobody else decides this now; ask again")
        return ""
    try:
        turn_off.ask_fenced(ctx.c, kind, body)
    except FinanceError as e:  # Finance is turning off: the new details are not asked for, as when nobody decides
        _close(ctx, SX.by_id(ctx.c, action_id), "denied", e.code, e.message)
        return ""
    approval_id = _ask(ctx, action_id, kind, body, what, p.who, approver, RECIPIENT_RULE)
    _audit(
        ctx.c,
        p,
        action_id,
        kind,
        "needs_approval",
        "reask",
        {"void": old_action_id, "approval_id": approval_id, "to": approver},
    )
    return approval_id


def _drifted(body: Mapping[str, object], plan: handlers.Plan) -> bool:
    """Whether the planner would now fix a value differently from the one asked (Plan.resolved): what was approved
    is then not what would run."""
    return any(body.get(k) != v for k, v in plan.resolved.items())


def _mail_moved(body: Mapping[str, object], plan: handlers.Plan) -> bool:
    """Whether the invoice email an approval was asked for is no longer the one the plan would send (its addresses,
    subject, text, invoice document or mailbox). Checked whoever decides it now: a send approval is never issued for a
    changed email, even when nobody needs to decide the ask any more. None on both sides is the same: no email goes."""
    return delivery.MAIL in plan.resolved and body.get(delivery.MAIL) != plan.resolved[delivery.MAIL]


class _NobodyDecides(Exception):
    """Raised inside _reask's savepoint when nobody but the requester decides the change now."""


def _reask(
    ctx: Ctx,
    row: Mapping[str, object],
    p: O.Principal,
    kind: str,
    body: Mapping[str, object],
    why: str = "the approved payload did not match",
) -> ActionResult:
    """The approved payload is not the one about to run, so that approval is void (or it does not verify for another
    reason, `why`). The change is planned again and asked again for the payload it would now run, of the person who
    decides it now. Never the requester."""
    action_id = str(row["id"])
    ctx.deciding = True  # the recheck runs on the true figures (figure_route)
    mark = _savepoint(ctx.c, "fin_reask")
    try:
        gate, plan = _plan(ctx, p, kind, body, action_id)
        approver = _decider(ctx, row, gate, p.who)
        if payments.moved(body, plan.resolved):
            approver = payments.admin_person(ctx, p.who)  # new payment details are a finance admin's to approve (§6.4)
        if not approver:
            raise _NobodyDecides()
        if row["approval_id"]:  # the old OK is void: never asked again as the same one
            tico.ok_withdraw(ctx.c, str(row["approval_id"]), f"{why}; asked again")
        fresh = {**body, **plan.resolved}
        what = _what(plan, action_id)
        SX.finish(
            ctx.c,
            action_id,
            status="needs_approval",
            result={"what": what},
            code="",
            reason=f"{why}; asked again",
            at=ctx.at,
        )
        approval_id = _ask(
            ctx, action_id, kind, fresh, what, p.who, approver, gate.rule or str(row["rule_id"]), plan.asks
        )
        _audit(
            ctx.c,
            p,
            action_id,
            kind,
            "needs_approval",
            "reask",
            {"void": row["approval_id"], "approval_id": approval_id, "to": approver},
        )
        _release(ctx.c, "fin_reask")
        return _stored(SX.by_id(ctx.c, action_id))
    except _NobodyDecides:  # its own clause, so a failure in _close is not rolled back to the released savepoint
        _rollback(ctx.c, "fin_reask", mark)
        return _close(ctx, row, "failed", DENIED, "nobody else decides this now; ask again")
    except FinanceError as e:
        _rollback(ctx.c, "fin_reask", mark)
        if isinstance(e, gating.Denied):
            gating.logged_denial(ctx, e, action_id)
        return _close(ctx, row, "denied" if e.code in DENIAL_CODES else "failed", e.code, e.message, e.named)
    except (sqlite3.IntegrityError, tico.Refused) as e:
        _rollback(ctx.c, "fin_reask", mark)
        return _close(ctx, row, "failed", "failed", str(e)[:300])
    except BaseException:
        _rollback(ctx.c, "fin_reask", mark)
        raise


def ok_given(c: sqlite3.Connection, grant: Mapping[str, object], ctx: object = None) -> None:
    """In the transaction of an OK of a Finance action (task_asks.ON_OK "finance"): the action commits now, or is
    asked again or ends as approval_decided decides."""
    approval_decided(c, str(grant["requirement_id"]))


def ok_sweep(c: sqlite3.Connection, at: str | None = None, most: int = 200) -> list[ActionResult]:
    """End waiting actions whose OK was sent back, withdrawn or is gone: what a scheduler job runs. It never claims
    an OK: a given one is claimed and the action committed only by the person's click, in its own transaction
    (`ok_given`, task_asks.ON_OK); a given OK whose action still waits (given before that step, or by a path without
    it) is left for a new ask, never committed from here."""
    out: list[ActionResult] = []
    for approval_id in SX.waits(c):
        if len(out) >= most:
            break
        if tico.ok_standing(c, approval_id) in ("waiting", "ok"):
            continue
        done = approval_decided(c, approval_id, at)
        if done is not None:
            out.append(done)
    return out


def action(c: sqlite3.Connection, action_id: str) -> ActionResult:
    """An action's status by id: the one fin_* read allowed outside Finance besides connection status."""
    row = SX.by_id(c, action_id)
    if row is None:
        raise FinanceError(NOT_FOUND, "no such action")
    return _stored(row)


def help(kind: str | None = None) -> dict[str, object]:
    """Plain-words docs for one action kind (`finance_act kind=help`), or every kind in one line each: what it does,
    its payload fields, the right it needs and whether it is live yet."""

    def need(k: str) -> str:
        n = K.NEEDS.get(k)
        if k in K.OWNER_ONLY:
            return "owner"
        if k in K.ADMIN_ONLY:
            return "finance.admin"
        return " or ".join(n) if isinstance(n, tuple) else (n or "")

    if kind is None:
        return {"kinds": [{"kind": k, "words": K.WORDS[k], "live": k in K.LIVE} for k in K.ALL]}
    if kind not in K.ALL:
        raise FinanceError(INVALID, f"unknown action kind {kind}")
    return {
        "kind": kind,
        "words": K.WORDS[kind],
        "right": need(kind),
        "live": kind in K.LIVE,
        "fields": [
            {"name": n.rstrip("?"), "type": t, "required": not n.endswith("?"), "words": w}
            for n, t, w in K.SHAPES[kind]
        ],
    }


# What the server, the scheduler and the run hooks call (part B).
ensure_setup = jobs.ensure_setup
drain_events = jobs.drain
DRAIN_CHUNK, DRAIN_MOST = jobs.DRAIN_CHUNK, jobs.DRAIN_MOST
watch_reads = jobs.watch_reads
subscription_charges = subscriptions.detect_charges
open_next_period = jobs.open_next_period
amortize_prepaids = jobs.amortize
watch_documents = jobs.watch
detect_subscriptions = (
    subscriptions.detect
)  # the daily look (Finance upkeep, backend/modules/finance/finance/lifespan.py)
grant_defaults = rights.grant_defaults
RIGHT_RULES = R.RULES  # the one right an install from before RIGHTS_VERSION 2 is granted (bookkeeper)


def set_bills_email(c: sqlite3.Connection, address: str | None, by: str = O.SYSTEM, at: str | None = None) -> None:
    """Record the install's bills address (reads.bills_email and GET /finance/bills show it); None clears it."""
    from .store import ledger as SL
    from .tab_ap import BILLS_EMAIL_KEY

    value = (address or "").strip().lower()
    if value and ("@" not in value or len(value) > 200):
        raise FinanceError(INVALID, "a bills address is an email address")
    SL.set_setting(c, BILLS_EMAIL_KEY, value or None, by, at or tico.now())


RunHold = runs.RunHold
run_hold = runs.hold
run_ended = runs.ended
expire_holds = runs.expire
post_usage = usage.post
usage_snapshot = usage.snapshot
bind_vault = tico.bind_vault
may_use_credential = tico.may_use_credential
KEY_NOT_YOURS = banking.KEY_NOT_YOURS
BANK_FIELDS = payments.BANK_FIELDS
banking_stop = sync.stop
banking_ring = sync.ring
banking_step = sync.step
mercury_probe = sync.probe_credential
stripe_delivery = sync.stripe_delivery
books_delivery = books_sync.delivery
books_relayed = books_link.relayed_call
stripe_probe = sync.stripe_probe
brex_probe = sync.brex_probe


def receive(c: sqlite3.Connection, payload: dict[str, object]) -> bool:
    """A kept call to a trigger whose consumer is Finance (spec §3.4): Mercury's event, kept once by its id. Mercury is
    the only bank feed so far, so every Finance call is one of its deliveries."""
    return sync.delivery(c, None, payload)


# ------------------------------------------------------------------------------------------------ watch rules
WATCH_ACTIONS = ("finance_freeze_cards", "finance_pause_budget", "finance_act")


def watch(
    c: sqlite3.Connection,
    rule_id: str,
    by: str,
    action: str,
    params: Mapping[str, object],
    data: Mapping[str, object],
    key: str,
    at: str | None = None,
) -> ActionResult:
    """A Tico rule's Finance action (spec §6.1 watch rules), run as an ordinary action by the rule's maker under that
    rule, so it gets exactly the maker's rights and gates. A Tico-made rule acts as Finance itself (system work,
    which may only freeze cards). `budget_id` defaults to the event's own budget. One key per rule and event: the
    same event never acts twice."""
    who = SYSTEM if by in ("", "keeper") else by
    p = O.Principal(actor=who, rule=rule_id)
    budget = str(params.get("budget_id") or data.get("budget_id") or "")
    if action == "finance_freeze_cards":
        return act(c, p, "card_freeze", {"budget_id": budget, "reason": f"finance rule {rule_id}"}, key, at=at)
    if action == "finance_pause_budget":
        return act(c, p, "budget_update", {"budget_id": budget, "amount": 0, "at_limit": "decline"}, key, at=at)
    if action == "finance_act":
        payload = params.get("payload")
        return act(
            c,
            p,
            str(params.get("kind") or ""),
            cast(Mapping[str, object], payload) if isinstance(payload, Mapping) else {},
            key,
            dry_run=params.get("dry_run") is True,
            at=at,
        )
    return ActionResult(status="failed", kind=action, code=INVALID, reason=f"no Finance watch action {action}")


def note_view_as(c: sqlite3.Connection, owner: str, target: str) -> None:
    """ "View as" is audited (spec §7.5): the owner reads Finance exactly as `target` sees it."""
    tico.audit(c, owner, "finance.view_as", target, {})


def note_export(c: sqlite3.Connection, viewer: str, kind: str, year: int | None) -> None:
    """An export is made for whoever downloads it and recorded in events with that viewer (spec §7.5). Exports are not
    stored, so there is no copy to expire; a stored export would expire after 7 days."""
    tico.audit(c, viewer, "finance.export", kind, {"year": year})


def full_read_lines(c: sqlite3.Connection, viewer: str, at: str | None = None) -> list[str]:
    """The private accounts whose detail a viewer other than the owner reads in full (spec §7.5). The owner's own reads
    are not logged; nothing is logged before Finance is set up."""
    if not is_set_up(c):
        return []
    ctx = load(c, at)
    if viewer == ctx.org.owner:
        return []
    return sorted(ctx.view(viewer).full_detail)


def note_full_read(c: sqlite3.Connection, viewer: str, accounts: Sequence[str]) -> None:
    """A full read of private lines is written to events (spec §7.5)."""
    tico.audit(c, viewer, "finance.private_read", ",".join(accounts), {"accounts": list(accounts)})


# ------------------------------------------------------------------------------------------------ dev copies
# backend/devcopy.py classifies every Finance table by these two lists. DEV_COPY_KEPT is kept whole: the books, budgets,
# views, rules and history, and the definitions that act only through an action (scrub_dev_copy trims the pending ones).
DEV_COPY_KEPT = (
    "fin_accounts",
    "fin_actions",
    "fin_allocations",
    "fin_attachments",
    "fin_bill_lines",
    "fin_bill_retained",
    "fin_bills",
    "fin_books",
    "fin_budget_versions",
    "fin_budgets",
    "fin_book_entities",
    "fin_dimensions",
    "fin_entries",
    "fin_events",
    "fin_feed_txns",
    "fin_invoice_lines",
    "fin_invoices",
    "fin_line_tags",
    "fin_lines",
    "fin_money_accounts",
    "fin_periods",
    "fin_private_lines",
    "fin_projections",
    "fin_reconciliations",
    "fin_restatements",
    "fin_rights",
    "fin_rollups",
    "fin_rule_counters",
    "fin_rule_runs",
    "fin_rules",
    "fin_settings",
    "fin_statements",
    "fin_usage_snapshots",
    "fin_settlements",
    "fin_cash_rollups",
    "fin_credit_refunds",
    "fin_vendor_labels",
    "fin_vendor_legacy",
    "fin_view_defaults",
    "fin_view_grants",
    "fin_view_versions",
    "fin_raw_imports",
    "fin_statement_uploads",
    "fin_close_snapshots",
    "fin_tax_jurisdictions",
    "fin_tax_seeds",
    "fin_purchase_orders",
    "fin_po_lines",
    "fin_estimates",
    "fin_estimate_lines",
    "fin_prepaid_postings",
    "fin_invoice_reminders",
    "fin_ad_accounts",
    "fin_ad_campaigns",
    "fin_receipts",
    "fin_ad_spends",
    "fin_ad_warnings",
    "fin_attributions",
    "fin_attribution_rules",
    "fin_subscriptions",
)
# Emptied: what moves money or calls a provider (connections and their tokens, cursors and id maps, the outbox and
# inbox, cards and their authorizations, payees and payments, the ad spend imports) and spend holds. In the order they
# are deleted: a row goes after the rows that point at it.
DEV_COPY_EMPTIED = (
    "fin_card_auths",
    "fin_card_saves",
    "fin_statement_previews",
    "fin_payments",
    "fin_transfers",
    "fin_recipients",
    "fin_external_refs",
    "fin_outbox",
    "fin_inbox",
    "fin_provider_users",
    "fin_cards",
    "fin_holds",
    "fin_connections",
    "fin_ad_imports",
    "fin_briefs",
)


def scrub_dev_copy(c: sqlite3.Connection, at: str) -> dict[str, int]:
    """Make a dev copy's Finance tables inert: an action waiting on approval would commit when someone approves it in the
    copy, so it goes; an undrained budget event would reach rules and the owner, so it is marked drained without acting;
    allocations lose their link to the holds, which go, not themselves; the DEV_COPY_EMPTIED tables are emptied. A table
    the copy does not have is skipped, and the others are still made inert. {table: rows removed}."""
    present = {str(row[0]) for row in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    removed: dict[str, int] = {}
    if "fin_allocations" in present:
        SB.unlink_allocation_holds(c)
    if "fin_events" in present:
        SU.drain_all(c, at)
    if "fin_actions" in present:
        removed["fin_actions"] = SX.drop_waiting(c)
    removed.update(SX.empty_tables(c, [table for table in DEV_COPY_EMPTIED if table in present]))
    return removed
