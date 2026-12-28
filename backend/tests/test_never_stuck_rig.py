# pyright: strict
"""The fault rig (evals/never_stuck) against the real engine: the 52 scenarios, the known bugs, a seed, and the
Product and Engineering cases and a seed (software_scenarios, software_sim). `python -m evals.never_stuck.run` runs
more seeds on demand.

The rig is seeded and replays exactly, so each case here runs the same way every time. A scenario or seed that fails
because of an engine bug stays here as a strict expected failure named for the bug (evals/never_stuck/README.md): it
turns red the day the bug is fixed, and the mark comes off. The engine modules are imported here so a change to any
of them selects this file."""

import os
import random

import pytest

from backend import answers, never_stuck, pipeline_settings, task_engine, task_requirements, task_wakes, waiting_on
from backend.store import WAL_CHECKPOINT_BYTES, hold_writer
from evals.never_stuck import perf
from evals.never_stuck import run as rig_run
from evals.never_stuck import scenarios as SC
from evals.never_stuck import sim, software, software_scenarios, software_sim, world
from evals.never_stuck.fake_github import DOWN, Faults, RigGitHub
from evals.never_stuck.fake_jev import FAIL, MET, NOT_MET, UNSURE, FakeJev

# Imported here, not only through the rig, so a change to any of them selects this file directly (scripts/pr_checks.py).
SELECTED_BY = (answers, never_stuck, pipeline_settings, task_engine, task_requirements, task_wakes, waiting_on, world)

# Seeds that pass, and seeds that fail on a known bug (the bug each one hits).
PASSING_SEEDS = (1,)
FAILING_SEEDS: dict[int, str] = {}


def _scenario_cases() -> list[object]:
    cases: list[object] = []
    for number, case in sorted(SC.SCENARIOS.items()):
        marks: list[pytest.MarkDecorator] = []
        if number in SC.FAILING:
            marks.append(pytest.mark.xfail(strict=True, raises=SC.ScenarioFailed, reason=SC.FAILING[number]))
        cases.append(pytest.param(case, id=f"{number:02d}", marks=marks))
    return cases


@pytest.mark.parametrize("case", _scenario_cases())
def test_scenario(case: SC.Scenario) -> None:
    SC.run(case)


@pytest.mark.parametrize("name", sorted(SC.CHECKS))
def test_extra_check(name: str) -> None:
    SC.run(SC.CHECKS[name])


@pytest.mark.parametrize("seed", PASSING_SEEDS)
def test_seed(seed: int) -> None:
    report = rig_run.one(seed)
    assert report["ok"], f"seed {seed} step {report.get('step')}: {report.get('what')}"
    assert report["runs"] > 0 and report["most_unchanged_runs"] <= 7


def test_wal_maintenance_leaves_the_armed_fault_for_the_rig() -> None:
    with world.World(1) as w:
        # With no worker, SQLite's own checkpoint inside a commit is what keeps the rig's WAL small.
        assert w.read(lambda c: c.execute("PRAGMA wal_autocheckpoint").fetchone()[0]) == 1000
        with w.store.transaction() as c:
            c.execute("CREATE TABLE checkpoint_probe(payload BLOB)")
            c.execute("INSERT INTO checkpoint_probe VALUES (zeroblob(?))", (WAL_CHECKPOINT_BYTES,))
            c.after_commit.append(hold_writer(lambda: world.METER.arm(0)))
        # The rig starts no worker. If one comes back, wait for it, so this fails every time and not only when it wins.
        checkpointer = w.store._checkpointer
        if checkpointer is not None:
            checkpointer.join()
        with pytest.raises(world.Crash, match="SELECT payload"):
            w.read(lambda c: c.execute("SELECT payload FROM checkpoint_probe"))


def test_sim_people_can_act_on_asks_and_own_work() -> None:
    from backend import person_asks

    with world.World(1) as w:
        rig = SC.Rig(w)
        own = rig.task(world.CARA, "Draft a plan")
        snoozed = rig.task(world.CARA, "Write the notes")
        asked = rig.task(world.BEN, "Review the plan", assignee=world.WRITER)
        rig.ok(
            world.CARA,
            lambda c: task_engine.snooze(c, snoozed, world.CARA, "Later today", None),
            "snooze Cara's task",
        )
        rig.ok(
            world.WRITER,
            lambda c: person_asks.mention(c, world.WRITER, asked, world.CARA, "Is the plan ready?", let_in=True),
            "ask Cara a question",
        )

        items = sim.Sim(w, 1).person_items(world.CARA)
        assert sorted((item["kind"], item["task_id"]) for item in items) == [("question", asked), ("task", own)]


def test_one_pass_reads_as_many_statements_over_many_idle_tasks_as_over_a_few() -> None:
    """Cost: a pass reads what it needs for every open task together, in a fixed number of statements, not a few
    statements a task (it read 20 a task when the runs had ended; now about 60 a pass). 25 tasks made through the
    engine and people's requests queued behind a full stage, copied 2 and 10 times, none due for a try: each bot's run
    ended and its next try is later."""
    small = perf.measure(25, profile=False, copies=1, due=0)
    big = perf.measure(25, profile=False, copies=9, due=0)
    assert big["tasks"] == 5 * small["tasks"]
    assert small["pass"] == big["pass"] == {}
    assert big["reads"] == small["reads"], big["top_statements"]
    assert big["reads"] < 70, big["top_statements"]


def test_a_first_pass_with_only_queued_requests_reads_and_writes_as_many_statements_at_any_size() -> None:
    """Cost: with no task the ladder checks, the room pass still reads the queued requests together, and the wait spans
    its first pass opens for them go in one statement: as many statements for 20 requests as for 110."""
    small = perf.measure(10, profile=False, copies=1, due=0, backfill=True, ladder=False)
    big = perf.measure(10, profile=False, copies=10, due=0, backfill=True, ladder=False)
    assert small["kinds"] == {"queued behind a full stage": 10}
    assert big["reads"] == small["reads"] and big["statements"] == small["statements"], big["top_statements"]
    assert big["reads"] < 70, big["top_statements"]


def test_a_world_puts_the_environment_back() -> None:
    before = {name: os.environ.get(name) for name in world.OFFLINE}
    with world.World(1):
        assert all(os.environ.get(name) == value for name, value in world.OFFLINE.items())
    assert {name: os.environ.get(name) for name in world.OFFLINE} == before


# ----------------------------------------------------------------------------- Product and Engineering (G18)
SS = software_scenarios
SOFTWARE_SEEDS = (1,)


def _software_cases() -> list[object]:
    cases: list[object] = []
    for name, case in SS.CASES.items():
        marks: list[pytest.MarkDecorator] = []
        if name in SS.PENDING:
            reason = f"not built yet: {SS.PENDING[name]}"
            marks.append(pytest.mark.xfail(strict=True, raises=software.NotBuiltYet, reason=reason))
        cases.append(pytest.param(case, id=name, marks=marks))
    return cases


@pytest.mark.parametrize("case", _software_cases())
def test_software_case(case: SS.Case) -> None:
    SS.run(case)


@pytest.mark.parametrize("seed", SOFTWARE_SEEDS)
def test_software_seed(seed: int) -> None:
    if "idea-to-done" in SS.PENDING:
        with pytest.raises(software.NotBuiltYet):
            software_sim.run_software_seed(seed)
        return
    report = software_sim.run_software_seed(seed)
    assert report["runs"] > 0 and report["most_unchanged_runs"] <= software_sim.MOST_UNCHANGED_RUNS
