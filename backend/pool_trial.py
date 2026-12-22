"""Decide whether there is evidence for the next QA trial. Never changes settings."""

import argparse
import json
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .pool_preview import PILOT_LIMIT

STEPS = (PILOT_LIMIT, 32, 40, 48)


class Window(BaseModel):
    """A complete 30-minute busy window. API p95 is the worst of its five-minute buckets."""

    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)
    start_utc_seconds: int = Field(ge=0)
    duration_seconds: int = Field(gt=0)
    work_class: str = Field(min_length=1)
    cap: int = Field(gt=0)
    at_cap_seconds: int = Field(ge=0, le=1800)
    eligible: int = Field(ge=0)
    completed: int = Field(ge=0)
    queue_p95_seconds: float = Field(ge=0)
    infrastructure_failures: int = Field(ge=0)
    duplicate_starts: int = Field(ge=0)
    stale_commits: int = Field(ge=0)
    lost_evidence: int = Field(ge=0)
    cross_task_writes: int = Field(ge=0)
    oom_restarts: int = Field(ge=0)
    expired_leases: int = Field(ge=0)
    api_p95_ms: float = Field(ge=0)
    claim_or_renew_timeouts: int = Field(ge=0)
    sustained_db_wait_ms: float = Field(ge=0)
    sustained_resource_hold: bool
    provider_throttled: bool
    fixture_collision: bool
    cost_micros: int = Field(ge=0)
    budget_micros: int = Field(ge=0)

    def unsafe(self):
        return any(
            (
                self.duplicate_starts,
                self.stale_commits,
                self.lost_evidence,
                self.cross_task_writes,
                self.oom_restarts,
                self.expired_leases,
                self.fixture_collision,
                self.cost_micros > self.budget_micros,
            )
        )


def decision(baseline: Window, current: Window):
    """Compare the last accepted window with this trial, including the first 24 vs 24 pilot."""
    if current.unsafe():
        return {"action": "disable_remote", "reason": "safety_or_budget"}
    if current.cap not in STEPS or baseline.cap != STEPS[max(0, STEPS.index(current.cap) - 1)]:
        return {"action": "hold", "reason": "unverified_stage"}
    problems = []
    if current.api_p95_ms > 2000 or current.claim_or_renew_timeouts or current.sustained_db_wait_ms > 2000:
        problems.append("hub")
    if current.provider_throttled or current.sustained_resource_hold:
        problems.append("capacity")
    if (
        current.infrastructure_failures * 100 > current.eligible
        or current.infrastructure_failures * baseline.eligible > baseline.infrastructure_failures * current.eligible
    ):
        problems.append("reliability")
    if (
        baseline.unsafe()
        or baseline.work_class != current.work_class
        or baseline.duration_seconds != 1800
        or baseline.eligible < 100
        or not baseline.at_cap_seconds
        or not baseline.completed
    ):
        # Never keep a failing trial running or recommend a return to an unverified cap.
        return {"action": "disable_remote" if problems else "hold", "reason": "unverified_baseline"}
    if (
        current.start_utc_seconds < baseline.start_utc_seconds + 1800
        or current.duration_seconds != 1800
        or current.eligible < 100
        or not current.at_cap_seconds
        or not current.completed
    ):
        if problems:
            return {"action": "rollback", "cap": baseline.cap, "reasons": problems}
        return {"action": "hold", "reason": "insufficient_comparable_demand"}
    if current.cost_micros * baseline.completed * 10 > baseline.cost_micros * current.completed * 11:
        problems.append("cost")
    if current.queue_p95_seconds > 60 or not (
        (baseline.queue_p95_seconds > 0 and current.queue_p95_seconds * 5 <= baseline.queue_p95_seconds * 4)
        or current.completed * 100 >= baseline.completed * 115
    ):
        problems.append("benefit")
    if problems:
        return {"action": "rollback", "cap": baseline.cap, "reasons": problems}
    if current.cap == STEPS[-1]:
        return {"action": "hold", "reason": "target_reached"}
    if current.queue_p95_seconds < 15:
        return {"action": "hold", "reason": "queue_clears_quickly"}
    return {"action": "next_trial", "cap": STEPS[STEPS.index(current.cap) + 1]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("current", type=Path)
    args = parser.parse_args()
    try:
        outcome = decision(
            Window.model_validate_json(args.baseline.read_bytes()),
            Window.model_validate_json(args.current.read_bytes()),
        )
    except (ValidationError, OSError) as exc:
        parser.error(f"Cannot evaluate incomplete evidence ({type(exc).__name__})")
    print(json.dumps(outcome))


if __name__ == "__main__":
    main()
