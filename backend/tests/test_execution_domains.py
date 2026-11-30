"""The domains split out of execution.py: every moved name still reads as `execution.<name>` and is the moved module's
own object, each domain module loads without execution (so execution can import it at its top), and moved code reaches
execution's names at call time, so a test that patches `execution.<name>` (job_refusal, CLAIMED_BUSY, time) patches
the moved callers too."""

import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend import execution
from backend import execution_claims, execution_held, execution_limits, execution_retry_facts

ROOT = Path(__file__).resolve().parents[2]

MOVED = {
    execution_retry_facts: (
        "oks_used",
        "positive_effect",
        "only_a_notice",
        "stopper",
        "settle_status",
        "LAST_STOP",
        "STOP_ATTEMPT_SQL",
        "STOP_JOB_SQL",
        "HELD_SQL",
        "HELD_RUN_SQL",
        "HELD_ATTEMPT_SQL",
        "NOT_STARTED",
        "last_stop",
        "reports_tools",
        "OUTSIDE_ACTIONS",
        "OUTSIDE_TOOLS",
        "OUTSIDE_LABELS",
        "LEGACY_OUTSIDE_PROGRAMS",
        "restart_reported",
        "UPDATE_MARGIN_S",
        "UPDATE_CUT",
        "UPDATE_RESUMES",
        "UPDATE_STALE_S",
        "HELD_REVIEW_HOURS",
        "flag_cut",
        "cut_by_update",
        "restart_cause",
        "run_limit_minutes",
        "harness_died",
        "harness_deaths",
        "run_limit_cuts",
        "outside_actions",
        "retry_facts",
        "READ_ONLY_TOOLS",
        "SHELL_CALLS",
        "read_only_shells",
        "recorded_tools",
        "hop_failed",
        "RUNNER_NOTICE",
        "split_runner_notices",
        "clear_stop_status",
        "failed_starts",
        "YIELD_EVENT_SQL",
        "EXCUSED_YIELD_SQL",
        "NOT_EXCUSED_SQL",
        "planned_yield_available",
        "retry_attempts",
        "reported_planned_drain",
        "computer_missed",
        "wait_unstarted",
        "PRIVATE_COPY_FAILURE",
        "private_copy_failed",
        "quiet_recheck",
        "turn_wrote",
        "check_unanswered",
        "told_only",
    ),
    execution_held: (
        "owner_name",
        "quiet_source_wait",
        "_held_key",
        "_readable_held",
        "prime_readable_held",
        "_readable_held_for",
        "tico_chosen",
        "_tico_chosen_for",
        "held_runs",
        "STOP_WHY",
        "ROUTINE_STOPS",
        "stop_cause",
        "stopped_rows",
        "isolation_refused",
        "held_back",
        "unreviewed",
        "left_by_tico",
    ),
    execution_limits: (
        "LIMIT_COOLDOWN",
        "LIMIT_COOLDOWN_LONG",
        "LIMIT_RESET_MAX",
        "LIMIT_STRIKES",
        "BILLING_LIMIT_RE",
        "model_changed_since",
        "ran_another_model",
        "model_choice",
        "model_change_hold",
        "lift_after_model_change",
        "lift_after_connection_change",
        "relieve",
        "lift_limited_on_computer",
        "lift_after_login_switch",
        "limit_streak",
        "limit_errors",
        "outage_only",
        "CONTINUE_NOTE",
        "capacity_continuation",
        "CONTINUATION_SOURCE",
        "CONTINUATION_CAPACITY",
        "CONTINUATION_WHERE",
        "CONTINUATION_ORDER",
        "CONTINUATION_FIELDS",
        "CONTINUATION_FROM",
        "CONTINUATION_SQL",
        "continuation_run",
        "source_continuation",
        "continuation_thread",
        "LAST_LIMIT_SQL",
        "last_limit",
        "billing_limit",
        "provider_reset",
        "limit_cooldown",
        "reset_cooldown",
        "limit_until",
        "release_limits",
        "empty_fallback_interruption",
        "note_reset_wait",
        "fallback_mark",
        "limit_lifted",
        "person_wrote_since",
        "PLACE_SQL",
        "cooling_off_loads",
        "cooling_off",
        "gateway_admit",
        "gateway_waits",
        "gateway_wait",
        "_limits_login",
        "clear_limits",
        "own_login_hold",
        "signed_in_by_lapsed_plan",
        "login_refusal",
        "primary_hold",
        "login_wait",
        "fallback_uses_primary_login",
        "without_unknown_fallback",
        "restrict_fallbacks",
        "fallback_choice",
        "login_key",
        "verify_link",
    ),
    execution_claims: (
        "turns_here",
        "CLAIMED_BUSY",
        "CLAIMED_FRESH",
        "CLAIMED_WAITING_FRESH",
        "note_claim",
        "claiming",
        "claimed_busy",
        "source_idle",
        "FORK_SESSION",
        "FRESH_SESSION",
        "runner_forks",
        "runner_starts_fresh",
        "capability_set",
        "session_task_id",
        "computer_session_key",
        "run_session_key",
        "SAVED_SESSION_RUN",
        "LATEST_SESSION_RUN_SQL",
        "latest_session_run",
        "session_computer",
        "claim_session_fence",
        "fork_source_current",
        "finished_before_start",
        "START_REFUSED",
        "start_refused",
        "refuse_start",
        "held_before_start",
        "queued_task_sql",
        "claim_refusal",
        "relationship_readiness",
        "_claim_refusal",
        "unfenced_sql",
        "scoped_sql",
        "relationship_queue_head_sql",
        "claim_scope",
        "in_scope",
        "live_tasks",
        "live_lanes",
        "PRIME_QUEUED",
        "OPEN_SNOOZE_SQL",
        "task_snoozed",
        "job_message_readable",
        "turn_meeting",
        "meeting_model",
        "job_model",
        "continuation_payer",
        "queued_payer",
        "waiting_payers",
        "job_refusal",
        "turn_moved_on",
        "QUEUE_STARVE_S",
        "FILER_HOLD_S",
        "filer_live",
        "bot_refusal",
        "RUNNER_SQL",
        "queued_jobs_sql",
        "prime_claimables",
        "prime_job_continuations",
        "prime_job_checks",
        "bot_claimable",
        "queued_reasons",
        "claim_waiting",
        "job_reason",
    ),
}


@pytest.mark.parametrize(("module", "name"), [(m, n) for m, names in MOVED.items() for n in names])
def test_each_moved_name_is_the_same_object_through_execution(module, name):
    assert getattr(execution, name) is getattr(module, name)
    if callable(getattr(module, name)) and not isinstance(getattr(module, name), re.Pattern):
        assert getattr(module, name).__module__ == module.__name__


def test_each_domain_lists_what_execution_re_exports():
    for module, names in MOVED.items():
        assert sorted(getattr(module, "__all__")) == sorted(names), module.__name__


@pytest.mark.parametrize("module", sorted(m.__name__ for m in MOVED))
def test_a_domain_module_loads_without_execution(module):
    probe = f"import sys, {module}; print('backend.execution' in sys.modules)"
    done = subprocess.run([sys.executable, "-c", probe], cwd=ROOT, capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "False", done.stderr


@pytest.mark.parametrize("module", sorted(MOVED, key=lambda m: m.__name__), ids=lambda m: m.__name__)
def test_every_execution_name_a_moved_module_reads_is_on_execution(module):
    # The moved code reaches execution's names at call time (`E.credentials`, `E.time`): an import execution no
    # longer uses itself must stay, or the moved code fails only when it runs.
    read = set(re.findall(r"\bE\.(\w+)", Path(module.__file__).read_text()))
    assert sorted(name for name in read if not hasattr(execution, name)) == []


def test_constants_that_read_execution_at_load_stay_on_execution():
    # CLAIM_CONFIG_SQL reads bot_settings (BS) and DRAINING_SQL when it is built, so both stay beside the claim code.
    for name in ("CLAIM_CONFIG_SQL", "DRAINING_SQL"):
        assert not hasattr(execution_claims, name), name
    assert execution.DRAINING_SQL.replace("a.bot", "bc.bot") in execution.CLAIM_CONFIG_SQL


def test_a_patch_of_execution_time_reaches_the_moved_claim_freshness(monkeypatch):
    # test_claim_refusals swaps execution.time to stand a new computer inside the freshness window.
    monkeypatch.setitem(execution.CLAIMED_BUSY, "runner-x", (frozenset({"ops"}), ["ops|task:t-1"], 100.0))
    monkeypatch.setattr(execution, "time", SimpleNamespace(monotonic=lambda: 100.0 + execution.CLAIMED_FRESH / 2))
    assert execution.claiming("runner-x")
    assert execution.claimed_busy("runner-x") == (frozenset({"ops"}), frozenset({("ops", "task:t-1")}))
    monkeypatch.setattr(execution, "time", SimpleNamespace(monotonic=lambda: 100.0 + execution.CLAIMED_FRESH + 1))
    assert not execution.claiming("runner-x")
    assert execution.claimed_busy("runner-x") == (frozenset(), frozenset())


def test_a_patch_of_execution_claimed_busy_reaches_the_moved_readers(monkeypatch):
    monkeypatch.setattr(execution, "CLAIMED_BUSY", {"runner-y": (frozenset({"cmo"}), [], 5.0)})
    monkeypatch.setattr(execution, "time", SimpleNamespace(monotonic=lambda: 5.0))
    assert execution.claimed_busy("runner-y")[0] == frozenset({"cmo"})


def test_a_patch_of_execution_reaches_a_caller_in_another_domain(monkeypatch):
    # outage_only (limits) and only_a_notice (retry facts) read limit_errors through execution, not their own module.
    monkeypatch.setattr(execution, "limit_errors", lambda c, attempt_id: ["<title>502 Bad Gateway</title>"])
    monkeypatch.setattr(execution.gateway, "edge_outage", lambda error: "502" in error)
    assert execution.outage_only(None, "a-1")
    monkeypatch.setattr(execution, "limit_errors", lambda c, attempt_id: ["usage limit reached"])
    assert not execution.outage_only(None, "a-1")


def test_a_patch_of_execution_retry_facts_reaches_the_held_runs_module(monkeypatch):
    # quiet_source_wait (held runs) reads retry_facts (retry facts) through execution at call time.
    job = {"id": "j-1", "attempt_id": "a-2"}
    preloads = {"started_counts": {"j-1": 2}, "attempt_times": {"a-2": {"started_at": "t0", "finished_at": "t1"}}}
    monkeypatch.setattr(execution, "retry_facts", lambda c, job, started, finished: {"safe": True, "lease_lost": True})
    assert execution_held.quiet_source_wait(None, job, **preloads)
    monkeypatch.setattr(execution, "retry_facts", lambda c, job, started, finished: {"safe": False, "lease_lost": True})
    assert not execution_held.quiet_source_wait(None, job, **preloads)


def test_moved_pure_helpers_answer_as_before():
    reply = "Done.\n\nnot pushed: a commit made this turn contains a secret"
    assert execution.split_runner_notices(reply) == (
        "Done.",
        ["not pushed: a commit made this turn contains a secret"],
    )
    assert execution.split_runner_notices("Just a reply.") == ("Just a reply.", [])
    assert execution.OUTSIDE_LABELS >= {"merge pull request", "send email", "make payment"}
    assert execution.billing_limit.__module__ == execution_limits.__name__
