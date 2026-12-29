"""Server-owned Task Creation Rule (`kind:task_for_person`) + `task.for_person` rate limit.

Checks a bot's task for a person (`POST /api/v2/tasks`) and a bot handing its own task to one
(`POST /api/v2/tasks/{tid}/owner`) without reusing normal hold-producing org-rule Blocks:
- Evaluates active `org_rules` carrying `where=["kind:task_for_person"]` (pre-seeded once as an editable/removable
  Internal rule) via the single plain-English `holds` noul question (`questions/monitor.json`) in an isolated
  `decision_slots.Calls` pool outside the write transaction (`preflight`). Warn records a judge event.
- Explicit Decide-outage policy: passes through on Decide unconfigured, spend cap, busy, breaker, timeout, malformed
  answer, or provider error while still enforcing the deterministic `task.for_person` sliding-window limit in
  `backend/limits.py` and all normal company policy rules (`org_rule_check`).
- Revalidates effective `(actor, recipient)` and active rule `(id, version)` set inside the commit transaction
  (`enforce`): raises `StaleVerdict` on mismatch so the route re-preflights once cleanly; raises `422 ask_refused`
  BEFORE any task or hold card is written (zero Needs You flicker, zero quarantine/refusal counter bump).
- Charges `task.for_person` ONLY when a new bot->person ask commits, in the same write transaction as the task.
"""

from collections.abc import Callable
from dataclasses import dataclass, replace
import hashlib
import json
import logging
import threading
from typing import Any
import uuid
import weakref

from clients import judge as J

from . import limits, monitor_core, org_rules, person_asks
from .decision_slots import NEUTRAL, REFUSED, Calls
from .judge import audit_detail, over_spend_cap, server_engine
from .store import H, Problem

LOG = logging.getLogger("tico.task_creation_rule")
LABEL = "task-creation-rule@2"
DEADLINE = 10
CONCURRENCY = 8  # isolated pool apart from org_rule_check gates
MAX_TEXT = 6000  # title + body excerpt sent to Decide
ACTION = "task.for_person"
DECIDE_ACTION = "decide.task_create"

_POOLS: weakref.WeakKeyDictionary[Any, Calls] = weakref.WeakKeyDictionary()
_LOCK = threading.Lock()


def calls_for(store: Any) -> Calls:
    """Dedicated concurrency/breaker pool for Task Creation Rule checks, isolated from org_rule_check gates."""
    with _LOCK:
        pool = _POOLS.get(store)
        if pool is None:
            pool = Calls(CONCURRENCY, "task_creation_rule")
            _POOLS[store] = pool
        return pool


@dataclass(frozen=True)
class Verdict:
    actor: str
    person: str
    rules: tuple[tuple[str, int], ...]
    refused: bool
    reason: str
    rule_id: str
    rule_text: str
    status: str  # "passed" | "warned" | "refused" | "unsure" | "unconfigured" | "failed_open" | "no_rules"
    judged: str = ""  # a hand-over's: the digest of the task's title and request as Decide read them (`opening`)


class StaleVerdict(Exception):
    """Raised inside the write transaction when the resolved (who, owner) or active task-creation rule versions
    changed between preflight and commit; the route catches it, re-preflights outside the write, and retries once."""

    def __init__(self, who: Any, owner: str) -> None:
        super().__init__("task creation verdict stale")
        self.who = who
        self.owner = owner


def _resolve_human(c: Any, owner_raw: Any) -> str | None:
    if not owner_raw:
        return None
    person = H.resolve_actor(c, owner_raw)
    if not person or not H.is_human(person) or not H.human(c, H.actor_id(person)):
        return None
    return str(person)


def _ask(
    calls: Calls, engine: Any, state: dict[str, Any], questions: dict[str, Any], label: str
) -> tuple[Any, str | None]:
    """Run one Decide call under `calls` (slot + breaker) with `DEADLINE` timeout, never raising."""
    refused, probe = calls.admit()
    if refused:
        return None, refused
    box: dict[str, Any] = {}

    def work() -> None:
        try:
            with J.within(DEADLINE):
                box["result"] = engine(state, questions, label)
        except J.JudgeError as exc:
            box["error"] = exc.code
        except Exception as exc:  # noqa: BLE001 - quality gate explicitly passes through on Decide faults
            LOG.warning("task_creation_rule call failed: %s", type(exc).__name__)
            box["error"] = "error"
        finally:
            calls.slots.release()

    worker = threading.Thread(target=work, name="task-creation-rule", daemon=True)
    try:
        worker.start()
    except RuntimeError:
        calls.slots.release()
        calls.done(None, probe)
        return None, "busy"
    worker.join(DEADLINE)
    if worker.is_alive():
        calls.done(False, probe)
        return None, "timeout"
    error: str | None = box.get("error")
    answered = error is None and box.get("result") is not None
    calls.done(None if error in NEUTRAL else answered, probe)
    return box.get("result"), error


def _audit(store: Any, result: dict[str, Any] | None, outcome: str, rule_id: str, error: str | None = None) -> None:
    detail: dict[str, Any] = {"label": LABEL, "outcome": outcome, "rule_id": rule_id}
    if result is not None:
        detail.update(audit_detail(result))
    if error:
        detail["error"] = error
    with store.transaction() as c:
        H.event(c, H.TICO_ACTOR, "judge.call", LABEL, detail)


def _excerpt(title: Any, body: Any) -> str:
    head = str(title or "").strip()
    rest = str(body or "").strip()
    text = f"{head}\n\n{rest}".strip() if rest else head
    return text if len(text) <= MAX_TEXT else text[: MAX_TEXT - 1] + "…"


def _quota_full(c: Any, person: str) -> bool:
    """Whether `person`'s deterministic `task.for_person` limit is already full (avoid spending Decide calls)."""
    return bool(limits.over(c, f"person:{H.actor_id(person)}", ACTION, at=limits.clock_ms()))


def preflight(
    store: Any,
    primary_engine: Any,
    who: Any,
    owner_raw: Any,
    title: Any,
    body: Any,
    *,
    routed: bool = False,
    assistant_bot: str = "",
) -> Verdict | None:
    """Evaluate active Task Creation Rules (`kind:task_for_person`) outside the write transaction.
    Returns None when the caller or target is not gated (person, Assistant/Agent Ops for person, bot owner, routed)."""
    if routed or not person_asks.gated(who, assistant_bot):
        return None
    with store.read_transaction() as c:
        finish = prepare(c, store, primary_engine, who, owner_raw, title, body, assistant_bot=assistant_bot)
    return finish()


def prepare(
    c: Any,
    store: Any,
    primary_engine: Any,
    who: Any,
    owner_raw: Any,
    title: Any,
    body: Any,
    *,
    assistant_bot: str = "",
) -> Callable[[], Verdict | None]:
    """`preflight` up to its calls: all it reads, on the caller's connection, so a create's reads share one snapshot.
    Returns what takes no argument and gives the verdict, to call once `c` is given back: it asks Decide."""
    if not person_asks.gated(who, assistant_bot):
        return lambda: None
    person = _resolve_human(c, owner_raw)
    if not person:
        return lambda: None
    rules = org_rules.task_creation_rules(c, who.actor, person)
    versions = tuple((str(r["id"]), int(r.get("version") or 1)) for r in rules)

    def decided(status: str, versions: tuple[tuple[str, int], ...] = versions) -> Callable[[], Verdict]:
        verdict = Verdict(who.actor, person, versions, False, "", "", "", status)
        return lambda: verdict

    if _quota_full(c, person):
        # Deterministic limit will refuse at commit ($0 Decide spent).
        return decided("quota_full")
    if not rules:
        return decided("no_rules", ())
    if over_spend_cap(c, store.settings) is not None:
        return decided("failed_open")
    engine = server_engine(store, c, primary_engine)
    if engine is None:
        return decided("unconfigured")
    bot_name = str(H.actor_name(c, who.actor))
    return lambda: _judged(store, engine, who, person, rules, versions, bot_name, title, body)


def _judged(
    store: Any,
    engine: Any,
    who: Any,
    person: str,
    rules: list[Any],
    versions: tuple[tuple[str, int], ...],
    bot_name: str,
    title: Any,
    body: Any,
) -> Verdict:
    """The rules' answer on one task, a call a rule, holding no connection while it asks."""
    pool = calls_for(store)
    state = {
        "target": {"kind": "task_create", "from": "bot", "to": "person"},
        "facts": {"sender_kind": "bot", "recipient_kind": "person", "bot": bot_name},
        "evidence": [{"by": "bot", "at": H.now(), "quote": _excerpt(title, body)}],
    }
    saw_unsure = False
    warned = False
    for rule in sorted(rules, key=lambda rule: rule.get("if_broken") == "warn"):
        ask_text = str(rule.get("text") or "").strip()[: monitor_core.ASK_CHARS]
        if not ask_text:
            continue
        questions = monitor_core.built(ask_text)
        action_id = f"{DECIDE_ACTION}:{uuid.uuid4().hex}"
        with store.transaction() as c:
            taken = limits.take(c, action_id, {"company": DECIDE_ACTION})
        if isinstance(taken, limits.Limited):
            return Verdict(who.actor, person, versions, False, "", "", "", "failed_open")
        raw_res, error = _ask(pool, engine, state, questions, LABEL)
        if error in REFUSED or error in monitor_core.UNSENT:
            with store.transaction() as c:
                limits.release_action(c, action_id)
        if error in REFUSED:
            return Verdict(who.actor, person, versions, False, "", "", "", "failed_open")
        result: dict[str, Any] | None = dict(raw_res) if isinstance(raw_res, dict) else None
        if error is not None or result is None:
            _audit(store, result, "failed_open", str(rule["id"]), error or "shape")
            return Verdict(who.actor, person, versions, False, "", "", "", "failed_open")

        answers = result.get("answers")
        if not isinstance(answers, dict):
            _audit(store, result, "failed_open", str(rule["id"]), "shape")
            return Verdict(who.actor, person, versions, False, "", "", "", "failed_open")

        merged: dict[str, Any] = dict(answers)
        ev = result.get("evidence")
        if isinstance(ev, dict) and isinstance(ev.get("summary"), str):
            merged.setdefault("reason", ev["summary"])
        elif isinstance(result.get("reason"), str):
            merged.setdefault("reason", result["reason"])
        v = monitor_core.verdict(merged)
        word = str(v["word"])
        reason = str(v["reason"] or "")
        warning = word == "yes" and rule.get("if_broken") == "warn"
        if warning:
            _audit(store, result, "warned", str(rule["id"]))
            warned = True
            continue
        _audit(store, result, "refused" if word == "yes" else word, str(rule["id"]))
        if word == "yes":
            return Verdict(
                who.actor,
                person,
                versions,
                True,
                reason,
                str(rule["id"]),
                ask_text,
                "refused",
            )
        if word == "unsure":
            saw_unsure = True

    return Verdict(
        who.actor, person, versions, False, "", "", "", "warned" if warned else "unsure" if saw_unsure else "passed"
    )


def _refusal_message(verdict: Verdict) -> str:
    why = f" {verdict.reason}." if verdict.reason else ""
    return (
        f"Refused by rule ({verdict.rule_text}):{why} "
        "Handle it yourself, post an update on your own task, or @mention the person with your question on the task."
    )


def enforce(
    c: Any,
    who: Any,
    owner: str,
    verdict: Verdict | None,
    *,
    routed: bool = False,
    assistant_bot: str = "",
) -> None:
    """Revalidate (actor, owner) and active task-creation rule versions inside the write transaction.
    Raises StaleVerdict if preflight must be re-run for the resolved actor/recipient/rules, or 422 ask_refused
    on a confirmed violation — BEFORE any task or hold card is written."""
    if routed or not person_asks.gated(who, assistant_bot) or not H.is_human(owner):
        return
    rules = org_rules.task_creation_rules(c, who.actor, owner)
    versions = tuple((str(r["id"]), int(r.get("version") or 1)) for r in rules)
    if (
        verdict is None
        or verdict.actor != who.actor
        or verdict.person != owner
        or verdict.rules != versions
        or (verdict.status == "quota_full" and not _quota_full(c, owner))
    ):
        raise StaleVerdict(who, owner)
    if verdict.refused:
        raise Problem("ask_refused", _refusal_message(verdict), 422)


def charge(c: Any, owner: str, task_id: str, handoff: Any = None) -> None:
    """Charge `task.for_person` inside the commit transaction ONLY when a new bot->person ask commits.
    Raises 422 ask_refused (rolling back the transaction with zero task/hold) when the recipient's limit is full.
    `handoff`: the task's version a hand-over is made from, so each hand-over of one task to a person is charged on
    its own while a retry of the same one is not charged twice."""
    scope = f"person:{H.actor_id(owner)}"
    action_id = f"{ACTION}:{task_id}" if handoff is None else f"{ACTION}:{task_id}:handoff:{handoff}"
    taken = limits.take(c, action_id, {scope: ACTION})
    if isinstance(taken, limits.Limited):
        person_name = H.person_name(c, H.actor_id(owner)) or H.actor_id(owner)
        raise Problem(
            "ask_refused",
            f"Too many bot tasks for {person_name}: {taken.words()}.",
            422,
        )


def _digest(title: Any, asked: Any) -> str:
    raw = json.dumps([str(title or ""), str(asked or "")], separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def opening(c: Any, task_id: str) -> str:
    """The digest of what a hand-over's check reads of the task now: its title and request. A verdict whose `judged`
    differs was made on words since edited, so the hand-over is checked again (`StaleVerdict`)."""
    row = H.task(c, task_id)
    return _digest(row["title"] if row else "", H.task_request_text(c, task_id))


def handoff(
    store: Any,
    primary_engine: Any,
    who: Any,
    task_id: str,
    owner_raw: Any,
    note: Any = None,
    *,
    assistant_bot: str = "",
) -> Verdict | None:
    """`preflight` for a bot handing its own task to `owner_raw`: checked like a task it files for them, on the task's
    title and request with the hand-over's `note`, and the title and request kept as `judged` for `opening`."""
    with store.read_transaction() as c:
        row = H.task(c, task_id)
        if not row:
            return None
        title, asked = row["title"], H.task_request_text(c, task_id)
        finish = prepare(
            c,
            store,
            primary_engine,
            who,
            owner_raw,
            title,
            "\n\n".join(filter(None, (asked, note))),
            assistant_bot=assistant_bot,
        )
    verdict = finish()
    return None if verdict is None else replace(verdict, judged=_digest(title, asked))
