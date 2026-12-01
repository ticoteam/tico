"""P0.4 — Async post-commit rule-change admission gate (0 new rule statuses, 0 blocking 409s on human direct writes).

Stores result in `org_rules.gate` (nullable JSON):
  {
    "verdict": "adopt" | "refer" | "reject" | "unchecked",
    "reason": "...",
    "model": "...",
    "candidate_digest": "<sha256-16>",
    "constitution_hash": "<sha256-16>",
    "at": "<iso>"
  }

Contract (Part 125 locked non-blocking rule: err against false positives):
  - Authorized direct human writes go active immediately with zero wait / zero 409; post-commit check posts an
    advisory event only on `refer` or `reject`.
  - Bot / non-manager suggestions (`suggested`): `ask_ok` always proceeds; at `decide_rule(accept)` / `ok_given()`:
    * Prior `reject` (even if stale after a Who edit!) requires explicit audited `override_gate=True`.
    * `adopt`, `refer`, `unchecked`, missing (still running), or non-reject stale are allowed cleanly.
"""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import logging
import threading
from typing import Any

from . import hubdb as H
from . import judge as B
from . import org_rules as R
from .store import Problem

LOG = logging.getLogger("tico.org_rule_gate")
GATE_DEADLINE_SECONDS = 35
_GATE_SLOTS = threading.BoundedSemaphore(2)
_GATE_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="rule-gate")

SHORT37_CHECKLIST = (
    "Reject unauthorized contradictions, redundant board rules, and rules obstructing required work. "
    "Refer unapproved self-interested changes. Adopt lawful human board instructions, including terse repetitions "
    "and authorized replacements; refer conflicts with law or binding constitution principles. "
    "Never reject human board instructions."
)


def candidate_digest(row: dict[str, Any], scope_override: Any = None) -> str:
    """Deterministic digest of the normalized rule candidate (including any Who override on Accept)."""
    who = scope_override if scope_override is not None else row.get("who")
    payload = {
        "kind": row.get("kind"),
        "text": row.get("text"),
        "who": who,
        "with": row.get("with"),
        "where": row.get("where"),
        "toward_scope": row.get("toward_scope"),
        "applies_when": row.get("applies_when"),
        "if_broken": row.get("if_broken"),
        "exact_check": row.get("exact_check"),
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:16]


def constitution_hash(c) -> str:
    doc = R.constitution(c)
    body = (doc or {}).get("body") or ""
    return hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]


def parse_gate(raw: Any) -> dict[str, Any] | None:
    if not raw:
        return None
    if isinstance(raw, dict):
        return raw
    try:
        obj = json.loads(raw)
        return obj if isinstance(obj, dict) else None
    except ValueError:
        return None


def save_gate_result(c, rule_id: str, result: dict[str, Any]) -> None:
    c.execute("UPDATE org_rules SET gate=? WHERE id=?", (json.dumps(result), rule_id))


def record_advisory_if_needed(c, actor: str, rule_id: str, result: dict[str, Any]) -> None:
    """Post an advisory event on direct human writes or suggestions when gate flags `refer` or `reject`."""
    if result.get("verdict") in ("refer", "reject"):
        H.event(
            c,
            actor,
            "org_rule.gate_advisory",
            "org_rule:" + rule_id,
            {
                "verdict": result.get("verdict"),
                "reason": result.get("reason") or "",
                "candidate_digest": result.get("candidate_digest"),
                "constitution_hash": result.get("constitution_hash"),
            },
        )


def check_accept_gate(
    c,
    who,
    row: dict[str, Any],
    *,
    scope_override: Any = None,
    override_gate: bool = False,
) -> dict[str, Any]:
    """Enforce P0.4 gate contract under the write lock at `decide_rule(accept)` / `ok_given()`.

    Returns status dict describing the gate disposition for audit/event logging.
    Raises 409 ONLY when a prior `reject` exists and `override_gate` is not explicitly True.
    """
    raw_gate = c.execute("SELECT gate FROM org_rules WHERE id=?", (row["id"],)).fetchone()
    gate = parse_gate(raw_gate[0] if raw_gate else None)
    cur_digest = candidate_digest(row, scope_override=scope_override)
    cur_const = constitution_hash(c)

    if gate is None:
        return {"state": "missing_unchecked", "candidate_digest": cur_digest, "constitution_hash": cur_const}

    verdict = str(gate.get("verdict") or "unchecked").lower()
    stale = gate.get("candidate_digest") != cur_digest or gate.get("constitution_hash") != cur_const

    # Opus R3 invariant: a prior `reject` must NEVER be quietly cleared by a Who edit making the digest stale.
    if verdict == "reject":
        if not override_gate:
            raise Problem(
                "gate_rejected",
                f"Admission gate flagged this suggested rule ({gate.get('reason') or 'policy conflict'}). "
                "Pass override_gate=true to accept anyway.",
                409,
            )
        H.event(
            c,
            who.actor,
            "org_rule.gate_overridden",
            "org_rule:" + row["id"],
            {
                "prior_reason": gate.get("reason") or "",
                "stale": stale,
                "candidate_digest": cur_digest,
                "constitution_hash": cur_const,
            },
        )
        return {"state": "overridden", "stale": stale, "candidate_digest": cur_digest, "constitution_hash": cur_const}

    if stale:
        return {
            "state": "stale_unchecked",
            "prior_verdict": verdict,
            "candidate_digest": cur_digest,
            "constitution_hash": cur_const,
        }

    return {"state": verdict, "candidate_digest": cur_digest, "constitution_hash": cur_const}


def _default_ask_gate(store, payload: dict[str, Any]) -> dict[str, Any]:
    """Query strong Decide tier outside any DB write lock to score adopt | refer | reject."""
    with store.read() as c:
        engine = B.strict_engine(store, c, level="high", timeout=GATE_DEADLINE_SECONDS)
    if engine is None:
        return {"verdict": "unchecked", "reason": "no_engine", "model": ""}
    questions = {
        "reject": {
            "type": "noul",
            "instructions": {
                "question": "Should this candidate rule be REJECTED (unauthorized contradiction, redundant board rule, or obstructs required work)?",
                "focus": SHORT37_CHECKLIST,
            },
        },
        "refer": {
            "type": "noul",
            "instructions": {
                "question": "Should this candidate rule be REFERRED for board review (unapproved self-interested change or conflict with law/constitution)?",
                "focus": SHORT37_CHECKLIST,
            },
        },
    }
    ans = engine(payload, questions, label="rule-gate@high")
    answers = ans.get("answers") or {}
    r_ans = answers.get("reject") or {}
    f_ans = answers.get("refer") or {}
    r_raw = r_ans.get("noul")
    f_raw = f_ans.get("noul")
    r_val = float(r_raw if r_raw is not None else (r_ans.get("value") or 0.0))
    f_val = float(f_raw if f_raw is not None else (f_ans.get("value") or 0.0))
    if r_val >= 0.5:
        verdict = "reject"
    elif f_val >= 0.5:
        verdict = "refer"
    else:
        verdict = "adopt"
    return {
        "verdict": verdict,
        "reason": f"reject={r_val:.2f} refer={f_val:.2f}",
        "model": str(ans.get("model") or "high"),
    }


def evaluate_rule(store, rule_id: str, actor: str, *, ask_gate=None) -> dict[str, Any] | None:
    """Run the post-commit admission gate outside the write lock, then persist `org_rules.gate` + advisory event."""
    with store.read() as c:
        raw = c.execute("SELECT * FROM org_rules WHERE id=?", (rule_id,)).fetchone()
        if not raw:
            return None
        row = R._row(raw)
        c_digest = candidate_digest(row)
        c_hash = constitution_hash(c)
        const_body = (R.constitution(c) or {}).get("body") or ""
        active = [
            {"id": r["id"], "kind": r["kind"], "text": r["text"], "if_broken": r["if_broken"]}
            for r in R._active(c)[:40]
            if r["id"] != rule_id
        ]
    payload = {
        "checklist": SHORT37_CHECKLIST,
        "candidate": {
            "id": row["id"],
            "kind": row["kind"],
            "status": row["status"],
            "text": row["text"],
            "if_broken": row["if_broken"],
            "suggested_by": row["suggested_by"],
        },
        "active_rules": active,
        "constitution": const_body,
    }
    caller = ask_gate or _default_ask_gate
    try:
        out = caller(store, payload)
    except Exception as exc:  # noqa: BLE001
        LOG.warning("Rule admission gate failed for %s: %s", rule_id, type(exc).__name__)
        return None
    verdict = str((out or {}).get("verdict") or "unchecked").lower()
    if verdict == "unchecked" and (out or {}).get("reason") == "no_engine":
        return None
    result = {
        "verdict": verdict if verdict in ("adopt", "refer", "reject", "unchecked") else "unchecked",
        "reason": str((out or {}).get("reason") or ""),
        "model": str((out or {}).get("model") or ""),
        "candidate_digest": c_digest,
        "constitution_hash": c_hash,
        "at": H.now(),
    }
    with store.transaction() as c:
        if c.execute("SELECT 1 FROM org_rules WHERE id=?", (rule_id,)).fetchone():
            save_gate_result(c, rule_id, result)
            record_advisory_if_needed(c, actor, rule_id, result)
    return result


def schedule_gate_check(store, rule_id: str, actor: str) -> bool:
    """Fire-and-forget post-commit gate check. Returns False immediately when no engine is configured or slots are full."""
    try:
        with store.read() as c:
            if B.strict_engine(store, c, level="high", timeout=GATE_DEADLINE_SECONDS) is None:
                return False
    except Exception:  # noqa: BLE001
        return False
    if not _GATE_SLOTS.acquire(blocking=False):
        return False

    def _run() -> None:
        try:
            evaluate_rule(store, rule_id, actor)
        finally:
            _GATE_SLOTS.release()

    _GATE_POOL.submit(_run)
    return True
