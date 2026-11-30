"""The domains split out of execution.py: every moved name still reads as `execution.<name>` and is the moved module's
own object, each domain module loads without execution (so execution can import it at its top), and moved code reaches
execution's names at call time, so a test that patches `execution.<name>` (job_refusal, CLAIMED_BUSY, time) patches
the moved callers too. The second wave moved methods of `Execution`: the class keeps each as an attribute that is the
moved module's function, so `Execution.<name>`, `self.<name>` and a patch of either still reach it. The third wave
(task 5097) moved a run's end (execution_complete) and lapsed or handed-back work (execution_lapses) the same way, but
reaches execution through the typed module (`from . import execution as E` inside each function) rather than an
`-> Any` accessor, so basedpyright checks every call into execution, and strict mode is relaxed only line by line
for the unknown types of untyped legacy code."""

import ast
import builtins
import io
import json
import re
import subprocess
import symtable
import sys
import tokenize
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend import execution
from backend import execution_claims, execution_held, execution_limits, execution_retry_facts
from backend import execution_inputs, execution_machines, execution_picking, execution_review
from backend import execution_complete, execution_lapses
from backend.execution import Execution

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


# Methods of Execution moved by the second wave (task 4997), by module; the static ones stay static on the class.
METHODS = {
    execution_machines: (
        "waking",
        "awake",
        "issue_enrollment",
        "enroll",
        "heartbeat",
        "assigned",
        "assign",
        "stamp",
        "stamp_due",
        "contact",
    ),
    execution_picking: (
        "candidate",
        "_candidate",
        "pick",
        "held_answer",
        "claim_runner_status",
        "held_starts",
        "company_waiter",
        "empty_claim",
        "idle_claim",
        "_idle_claim",
        "maintenance_due",
        "maintain",
    ),
    execution_inputs: (
        "record_thread",
        "fold_behind",
        "record_source_thread",
        "thread",
        "input_reply",
        "idle_inputs",
        "inputs",
        "release_undelivered",
        "acknowledge_input",
        "events",
    ),
    execution_review: (
        "reviewer",
        "review_jobs",
        "reconcile_job",
        "run_now_held",
        "_finish_recovery_review",
        "_decide",
        "hold_unrunnable",
        "drop_unreadable",
        "release_limits",
        "release_deploy_drains",
        "auto_reconcile",
        "_update_choice",
        "_held_resumed",
        "_held_choice",
        "_cut_off_note",
        "_covered",
        "_say_settled",
        "_hand_to_maintainer",
        "_operator",
        "_hand_to_operator",
        "_tell_maintainer",
    ),
    # The third wave (task 5097).
    execution_complete: (
        "stamp_reply",
        "file_result",
        "no_usage_reason",
        "cache_write_split",
        "run_usage",
        "complete",
        "account_failure",
    ),
    execution_lapses: ("expire", "tell_held", "settle_unstarted", "return_payer_claim", "hand_back", "restore"),
}
TYPED = (execution_complete, execution_lapses)  # reach execution through the typed module, with no `-> Any` accessor
STATIC = {"waking", "awake", "held_answer", "claim_runner_status", "fold_behind", "record_source_thread", "input_reply"}
STATIC |= {"_update_choice", "_held_resumed", "_held_choice", "_cut_off_note", "_covered", "_say_settled"}
STATIC |= {"no_usage_reason", "cache_write_split"}
# What strict mode may be told to skip, line by line, in TYPED modules: the unknown-type rules (a value from untyped
# legacy code) and a legacy module's private helper the code called before it moved. Standard mode, which checked
# this code in execution.py, runs none of them; any other rule must be fixed in code.
SKIPPABLE = {
    "reportUnknownMemberType",
    "reportUnknownArgumentType",
    "reportUnknownVariableType",
    "reportUnknownParameterType",
    "reportUnknownLambdaType",
    "reportPrivateUsage",
}


@pytest.mark.parametrize(("module", "name"), [(m, n) for m, names in MOVED.items() for n in names])
def test_each_moved_name_is_the_same_object_through_execution(module, name):
    assert getattr(execution, name) is getattr(module, name)
    if callable(getattr(module, name)) and not isinstance(getattr(module, name), re.Pattern):
        assert getattr(module, name).__module__ == module.__name__


def test_each_domain_lists_what_execution_re_exports():
    for module, names in MOVED.items():
        assert sorted(getattr(module, "__all__")) == sorted(names), module.__name__


@pytest.mark.parametrize("module", sorted(m.__name__ for m in [*MOVED, *METHODS]))
def test_a_domain_module_loads_without_execution(module):
    probe = f"import sys, {module}; print('backend.execution' in sys.modules)"
    done = subprocess.run([sys.executable, "-c", probe], cwd=ROOT, capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "False", done.stderr


@pytest.mark.parametrize("module", sorted([*MOVED, *METHODS], key=lambda m: m.__name__), ids=lambda m: m.__name__)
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


@pytest.mark.parametrize(("module", "name"), [(m, n) for m, names in METHODS.items() for n in names])
def test_each_moved_method_is_the_moved_function_on_the_class(module, name):
    fn = getattr(module, name)
    assert fn.__module__ == module.__name__
    assert getattr(Execution, name) is fn
    bound = vars(Execution)[name]
    if name in STATIC:
        assert isinstance(bound, staticmethod) and bound.__func__ is fn
    else:
        assert bound is fn
        assert getattr(object.__new__(Execution), name).__func__ is fn


def test_each_method_module_lists_what_the_class_binds():
    for module, names in METHODS.items():
        assert sorted(getattr(module, "__all__")) == sorted(names), module.__name__


@pytest.mark.parametrize("module", sorted(METHODS, key=lambda m: m.__name__), ids=lambda m: m.__name__)
def test_a_moved_method_reads_no_name_bare_that_execution_defines(module):
    # Every execution name moved code reads goes through `E.` (execution at call time): a bare one raises NameError
    # only when that path runs, or (were it imported here) stops a patch of `execution.<name>` from reaching it. A
    # moved function may read a builtin, one of its own module's imports, and `_E` only.
    path = Path(module.__file__)
    top = symtable.symtable(path.read_text(), str(path), "exec")
    imported = {s.get_name() for s in top.get_symbols() if s.is_imported()}
    allowed = set(dir(builtins)) | imported | {"_E"}

    def reads(table):
        for symbol in table.get_symbols():
            if symbol.is_global() and symbol.is_referenced():
                yield symbol.get_name()
        for child in table.get_children():
            yield from reads(child)

    bare = {
        (fn.get_name(), name)
        for fn in top.get_children()
        if fn.get_type() == "function"
        for name in reads(fn)
        if name not in allowed
    }
    assert sorted(bare) == []


def test_a_patch_of_execution_reaches_the_moved_machine_checks(monkeypatch):
    # awake reads AWAKE_SETTLE and stamp_due CONTACT_EVERY through execution at call time.
    since, now = "2026-11-30T10:00:00.000000Z", "2026-11-30T10:05:00.000000Z"
    assert Execution.awake(since, now, "darwin")
    monkeypatch.setattr(execution, "AWAKE_SETTLE", 600)
    assert not Execution.awake(since, now, "darwin")
    assert Execution.awake(since, now, "linux")
    runner = {"awake_since": since, "last_seen_at": "2026-11-30T10:04:55.000000Z"}
    machine = object.__new__(Execution)
    assert not machine.stamp_due(runner, now)
    monkeypatch.setattr(execution, "CONTACT_EVERY", 1)
    assert machine.stamp_due(runner, now)


def test_a_patch_of_the_class_and_of_execution_reaches_the_moved_claim_upkeep(monkeypatch):
    # maintain calls self.expire, which stays on Execution, with execution's CLAIM_MAINTENANCE.
    calls = []
    monkeypatch.setattr(Execution, "expire", lambda self, c, *, limit: calls.append((c, limit)))
    monkeypatch.setattr(execution, "CLAIM_MAINTENANCE", 3)
    object.__new__(Execution).maintain("conn")
    assert calls == [("conn", 3)]


def test_a_patch_of_execution_reaches_the_moved_input_reply(monkeypatch):
    # input_reply builds the runner's message list with execution's runner_wire and names the bot as execution's Identity.
    class NoRows:
        def execute(self, sql, args):
            assert args == ("a-1",)
            return SimpleNamespace(fetchall=lambda: [])

    monkeypatch.setattr(execution, "runner_wire", SimpleNamespace(messages=lambda c, views, who: (views, who.actor)))
    assert Execution.input_reply(NoRows(), {"id": "a-1", "bot_id": "acme-ops"}) == {
        "attempt_id": "a-1",
        "messages": ([], "bot:acme-ops"),
    }


def test_a_patch_of_execution_reaches_the_moved_review_note(monkeypatch):
    # The cut-off note reads the time from execution's H when the attempt has no finish time.
    monkeypatch.setattr(execution, "H", SimpleNamespace(now=lambda: "2026-11-30T10:30:00.000000Z"))
    facts = {"outside": ["merge pull request"], "ok_kinds": [], "consumed": False}
    note = Execution._cut_off_note({"finished_at": None}, facts, by="Ada")
    assert note.startswith("Your last turn was cut off at 10:30 UTC. Ada pressed Run now to run it again. ")
    assert note.endswith("it recorded merge pull request: verify whether that already took effect first.")


def test_a_deploy_drain_record_is_dropped_only_when_every_entry_is_stamped_before_the_cutoff():
    # release_deploy_drains drops a deploy's drain record once every entry in it has an `at` older than
    # DEPLOY_DRAIN_MAX, so a retry of that release drains afresh; an entry with no stamp, or a recent one, keeps it.
    import sqlite3

    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.executescript(
        "CREATE TABLE bots(id TEXT, slug TEXT, state TEXT);"
        "CREATE TABLE bot_control(bot TEXT, draining INTEGER);"
        "CREATE TABLE registry_metadata(key TEXT PRIMARY KEY, value TEXT);"
    )
    now = execution.H.now()
    old = execution.H.shift(now, seconds=-(execution.DEPLOY_DRAIN_MAX + 60))
    older = execution.H.shift(now, seconds=-(execution.DEPLOY_DRAIN_MAX + 3600))
    records = {
        "deployment-drain:all-old": [{"bot": "a", "at": older}, {"bot": "b", "at": old}, "not a record"],
        "deployment-drain:one-unstamped": [{"bot": "a", "at": old}, {"bot": "b"}],
        "deployment-drain:one-recent": [{"bot": "a", "at": old}, {"bot": "b", "at": now}],
        "deployment-drain:empty": [],
    }
    for key, value in records.items():
        c.execute("INSERT INTO registry_metadata VALUES(?,?)", (key, json.dumps(value)))
    assert Execution.release_deploy_drains(object.__new__(Execution), c) == []
    left = {row["key"] for row in c.execute("SELECT key FROM registry_metadata")}
    assert left == {"deployment-drain:one-unstamped", "deployment-drain:one-recent", "deployment-drain:empty"}


def _is_type_checking(node):
    return isinstance(node, ast.If) and ast.unparse(node.test) == "TYPE_CHECKING"


@pytest.mark.parametrize("module", TYPED, ids=lambda m: m.__name__)
def test_a_typed_domain_reaches_execution_only_through_the_typed_module(module):
    # No `_E() -> Any` accessor, no `cast`, no function annotated `-> Any`: each function imports execution itself
    # (`from . import execution as E`, read at call time, so a patch of execution.<name> reaches it), and the module
    # imports it at load only for type checking (`Execution` for `self`), so execution can import it at its top.
    text = Path(module.__file__).read_text()
    assert text.startswith("# pyright: strict\n")
    tree = ast.parse(text)
    for node in tree.body:
        if _is_type_checking(node):
            assert [ast.unparse(n) for n in node.body] == ["from .execution import Execution"]
        else:
            assert not (isinstance(node, ast.ImportFrom) and "execution" in {a.name for a in node.names}), node.lineno
    found = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            assert node.name != "_E", node.lineno
            assert not (node.returns and ast.unparse(node.returns) in ("Any", "'Any'")), node.name
        if isinstance(node, ast.Call):
            assert ast.unparse(node.func) not in ("cast", "typing.cast"), node.lineno
        if isinstance(node, ast.ImportFrom) and node.level == 1 and node.module is None:
            if "execution" in {a.name for a in node.names}:
                found.append(ast.unparse(node))
    assert found and set(found) == {"from . import execution as E"}
    # The functions are annotated `self: "Execution"`, never `self: Any`.
    for fn in tree.body:
        if isinstance(fn, ast.FunctionDef) and fn.name not in STATIC:
            assert ast.unparse(fn.args.args[0].annotation) == "'Execution'", fn.name


@pytest.mark.parametrize("module", TYPED, ids=lambda m: m.__name__)
def test_a_typed_domain_skips_only_the_unknown_type_rules(module):
    text = Path(module.__file__).read_text()
    comments = [t for t in tokenize.generate_tokens(io.StringIO(text).readline) if t.type == tokenize.COMMENT]
    rules = []
    for token in comments:
        assert "type: ignore" not in token.string, token.start
        # A trailing comment can come first (`x = y  # why  # pyright: ignore[...]`), as basedpyright reads it.
        for m in re.finditer(r"pyright:\s*ignore\s*(\[([\w, ]*)\])?(\s+-\s+\S)?", token.string):
            assert m.group(2), f"line {token.start[0]}: an ignore must name its rules: {token.string}"
            # AGENTS.md: a suppression says why on the same line (`- untyped hubdb.message result`).
            assert m.group(3), f"line {token.start[0]}: an ignore must say why after ` - `: {token.string}"
            rules += [r.strip() for r in m.group(2).split(",")]
    assert set(rules) <= SKIPPABLE, sorted(set(rules) - SKIPPABLE)


def test_a_patch_of_execution_reaches_the_moved_usage_pricing(monkeypatch):
    # run_usage prices each part with execution's providers and asks execution's gateway_connection whether it ran on
    # the Gateway, at call time, so a patch of either reaches the moved code.
    priced = []

    def estimate(model, prompt, cached, output, requests, *, cache_writes):
        priced.append((model, prompt, cached, output, cache_writes))
        return 0.25, True

    monkeypatch.setattr(
        execution,
        "providers",
        SimpleNamespace(MODEL_BY_ID={}, runtime_provider=lambda runtime: f"via-{runtime}", estimate=estimate),
    )
    monkeypatch.setattr(execution, "gateway_connection", SimpleNamespace(is_tico=lambda model: False))
    part = SimpleNamespace(
        segments=None,
        model="m-1",
        runtime="claude",
        billing="subscription",
        input_tokens=10,
        cached_tokens=2,
        cache_write_tokens=4,
        cache_write_1h_tokens=None,
        output_tokens=5,
        requests=None,
        harness=None,
        effort=None,
        profile_used=None,
    )
    usage = Execution.run_usage(object.__new__(Execution), None, {}, SimpleNamespace(usage=part))
    assert priced == [("m-1", 14, 2, 5, (0, 4))]
    assert (usage["provider"], usage["est_cost_usd"], usage["est_cost_low"]) == ("via-claude", 0.25, 1)
    assert usage["billing"] == "subscription" and usage["prompt_tokens"] is None


def test_a_patch_of_the_class_reaches_the_moved_payer_return(monkeypatch):
    # return_payer_claim hands a leased payer claim back through self.hand_back (still Execution's attribute), and
    # expires a stopped one through self.expire, so a patch of the class reaches the moved code.
    handed, expired = [], []
    monkeypatch.setattr(Execution, "hand_back", lambda self, c, row, body, **kw: handed.append((row["id"], kw)))
    monkeypatch.setattr(Execution, "expire", lambda self, c, **kw: expired.append(kw))

    class Leased:
        def execute(self, sql, args):
            if sql.startswith("UPDATE holds"):  # the probes the claim took go back (FV-15)
                return None
            assert args == ("a-1", "runner-1") and "stop_requested_at IS NULL" in sql
            return SimpleNamespace(fetchone=lambda: {"id": "a-1", "stop_requested_at": None, "job_id": "j-1"})

    assert Execution.return_payer_claim(object.__new__(Execution), Leased(), "runner-1", "a-1") is True
    assert handed == [("a-1", {"payer": True})] and expired == []


def test_complete_imports_the_org_rule_check_only_when_the_run_has_one():
    # As on main, complete() imports backend.org_rule_check (whose load registers its replay handlers) only under
    # `if rule_check and not refused:`, so a run with no rule check never loads it. Review 1 of task 5097 found the
    # moved copy importing it before that branch, on every run.
    fn = next(
        n
        for n in ast.walk(ast.parse(Path(execution_complete.__file__).read_text()))
        if isinstance(n, ast.FunctionDef) and n.name == "complete"
    )
    guards = []

    def visit(node, under):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ImportFrom) and any(a.name == "org_rule_check" for a in child.names):
                guards.append(under)
            visit(child, under + [ast.unparse(child.test)] if isinstance(child, ast.If) else under)

    visit(fn, [])
    assert guards and all(g and g[-1] == "rule_check and (not refused)" for g in guards), guards
