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

import hashlib
import json
from typing import Any

from . import hubdb as H
from . import org_rules as R
from .store import Problem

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
