# pyright: strict
"""Which GitHub Actions runs on a commit a newer run of the same workflow replaced (task 8942).

GitHub makes one check suite per workflow run and names no workflow on it, so a check run alone cannot say whether a
red one was run again (a second run started at the same commit) or belongs to another workflow with a job of the same
name, or whether a green one is being run again. The list of workflow runs says which. What it
does not prove leaves every check counting. Job names never decide it for a full read; until one, a cancelled check with
a newer namesake waits (`HELD`)."""

from collections.abc import Callable, Iterable
from typing import Any, cast

Row = dict[str, Any]

ACTIONS = "github-actions"  # the App whose suites are workflow runs
RUN = "workflow-run"  # `app` of the row that stands for a replacing run still going (`replaced`)
UNREAD = "github-read"  # `app` of the row that holds a commit whose last read was not complete
RED = ("failure", "failing", "cancelled")  # as metadata and as a link's stored checks name them
JUDGED = ("success", "failure", "timed_out")  # how a finished run ends when its jobs ran: only such a run replaces one
LOST = ("failure", "timed_out", "cancelled")  # how a finished run ends when a job of it can be red
PASSING = ("success", "skipped", "neutral")  # how a finished run ends when no job of it failed
UNJUDGED = ("skipped", "cancelled")  # the state of a check that says nothing of what an earlier one found
ENDS = {"failure": "failure", "timed_out": "failure", "startup_failure": "failure", "cancelled": "cancelled"}

HELD = "held"  # marks a check kept as pending until a full read says what answers it, or which attempt it is of
WAS = "was"  # the state of a `HELD` check before it was held
KEPT = "kept"  # marks a check that had not passed and that no verified result answers yet: a row of its own, by its id


def red(checks: Iterable[Row]) -> bool:
    """Whether metadata `checks` hold a red Actions check: a newer run, even one with no job yet, can have replaced it."""
    return any(c.get("app") == ACTIONS and c.get("state") in RED for c in checks)


def run_again(checks: Iterable[Row]) -> bool:
    """Whether a check's webhook calls for a full read of these metadata `checks`: a red Actions check has a namesake in
    another suite, or one is held."""
    named: dict[str, list[Row]] = {}
    for check in unfinished_as_pending(checks):
        if check.get(HELD):
            return True
        if check.get("app") == ACTIONS:
            named.setdefault(str(check.get("name")), []).append(check)
    return any(red(rows) and len({str(r.get("suite")) for r in rows}) > 1 for rows in named.values())


def ended(run: Row) -> bool:
    return run.get("status") == "completed"


def final(run: Row) -> bool:
    """Whether the run's attempt is over. One that waits for an approval has "completed" too, and has not run yet."""
    return ended(run) and run.get("conclusion") != "action_required"


def attempt(run: Row) -> int:
    return int(run.get("run_attempt") or 1)


def reached(run: Row) -> tuple[int, bool]:
    """How far the run has come: of two views of one run, the greater is the newer."""
    return attempt(run), final(run)


def again(run: Row) -> bool:
    return attempt(run) > 1


def next_attempt(run: Row) -> Row:
    """The workflow `run` started again, which GitHub's list does not show yet: the last of its workflow to start."""
    return {**run, "run_attempt": attempt(run) + 1, "status": "queued", "conclusion": None, "run_started_at": "9999"}


def wants_read(checks: Iterable[Row], run: Row) -> bool:
    """Whether news of the workflow `run` can change these metadata `checks`, which only a full read settles: a run
    stands here as still going, a check is held, the run was started again, or another Actions suite has a result the
    run can replace (a red one always, a green one while the run is going)."""
    suite, going = run.get("check_suite_id"), run.get("status") is not None and not ended(run)
    return again(run) or any(
        c.get(HELD)
        or c.get("app") in (RUN, UNREAD)
        or (
            c.get("suite") != suite
            and (red([c]) or (going and c.get("app") == ACTIONS and c.get("state") == "success"))
        )
        for c in checks
    )


def run_row(run: Row, over: Iterable[int] = ()) -> Row:
    """The metadata row of a workflow run whose result is not verified: pending, or how it ended when that was not a
    pass. `over`: the suites whose checks wait on this run, being older runs of its workflow."""
    conclusion = run.get("conclusion") if final(run) else None
    return {
        "name": f"{str(run.get('name') or 'Workflow')[:180]} (workflow run)",
        "app": RUN,
        "state": ENDS.get(str(conclusion), "pending"),
        "url": str(run.get("html_url") or ""),
        "tico": False,
        "suite": cast(int, run.get("check_suite_id")),
        "id": None,
        "run": run.get("id"),
        "attempt": attempt(run),
        "conclusion": conclusion,
        "over": sorted(over),
    }


def stray_row(check: Row) -> Row:
    """The metadata row of a workflow run that GitHub does not list yet, known by a passed `check` of its suite."""
    return run_row({"check_suite_id": check["suite"], "name": check["name"], "html_url": check["url"]})


def unread_row(runs: bool = False) -> Row:
    """The metadata row that holds a commit as pending until a complete read of its checks, which leaves it out. `runs`:
    Tico could read the workflow runs, so no later refusal of them ends the hold."""
    name = "GitHub's list of checks (not complete)"
    row = {"name": name, "app": UNREAD, "state": "pending", "url": "", "tico": False, "suite": None, "id": None}
    return {**row, "runs": runs}


def with_news(checks: Iterable[Row], run: Row) -> list[Row]:
    """Metadata `checks` with what a `workflow_run` webhook says of `run`: from its start the commit waits, also while
    GitHub still lists the results of the attempt before, until a read verifies its result (`proven`). News of an
    older attempt, or of a start that comes after the end, changes nothing. An end whose start was never told counts
    here only when a run started again failed; a read finds the others."""
    rows = list(checks)
    suite = run.get("check_suite_id")
    old = next((c for c in rows if c.get("app") == RUN and c.get("suite") == suite), None)
    if old is None:
        if ended(run) and not (again(run) and run.get("conclusion") in ("failure", "timed_out")):
            return rows
    elif reached(run) < (old["attempt"], bool(old["conclusion"])):
        return rows
    return [*(c for c in rows if c is not old), run_row(run, old["over"] if old else ())]


def latest(row: Row, run: Row | None) -> Row:
    """The workflow run a `RUN` row stands for, as the newer of the row and GitHub's list (`run`) has it."""
    if run is not None and reached(run) >= (row["attempt"], bool(row["conclusion"])):
        return run
    return {
        "id": row["run"],
        "check_suite_id": row["suite"],
        "run_attempt": row["attempt"],
        "status": "completed" if row["conclusion"] else "in_progress",
        "conclusion": row["conclusion"],
    }


def joined(row: Row, run: Row, going: Row | None) -> Row:
    """The `RUN` row kept for `run` (`latest`), from the saved `row` and the one this read made (`going`)."""
    now = run_row(run, {*row["over"], *(going["over"] if going else ())})
    return {**now, "name": row["name"], "url": row["url"]}


def own_checks(checks: Iterable[Row], run: Row) -> list[Row]:
    """The Actions checks among metadata `checks` that are in the suite of `run`."""
    return [c for c in checks if c.get("app") == ACTIONS and c.get("suite") == run.get("check_suite_id")]


def held(check: Row) -> Row:
    """A check kept as pending beside a later one of its name until a full read."""
    return {**check, "state": "pending", HELD: True, WAS: check.get(WAS) or check.get("state"), KEPT: True}


def not_passed(checks: Iterable[Row]) -> list[Row]:
    """The checks a later read must account for, as they were seen: each that did not pass (or was skipped), but no
    run's row or Tico's."""
    return [
        {**{k: v for k, v in c.items() if k not in (HELD, WAS, KEPT)}, "state": c.get(WAS) or c.get("state")}
        for c in checks
        if (c.get(WAS) or c.get("state")) not in ("success", "skipped")
        and c.get("app") not in (RUN, UNREAD)
        and not c.get("tico")
    ]


def unread(seen: Iterable[Row], checks: Iterable[Row]) -> list[Row]:
    """The Actions checks `seen` that `checks` do not have, held as pending: a full read has to say which attempt each
    is of."""
    known = {c.get("id") for c in checks}
    new = {c["id"]: c for c in seen if c.get("app") == ACTIONS and c.get("id") not in known}
    return [held(c) for c in new.values()]


def answered(check: Row, run: Row, results: Iterable[Row]) -> bool:
    """Whether the verified attempt of `run`, with its jobs' `results`, answers a `check` that had not passed in an
    earlier attempt or run of its workflow: the job of that name ran to a result, or the attempt judged the commit
    without such a job. A job that was skipped or cancelled answers only a cancelled one, which found nothing."""
    if check.get("state") == "cancelled":
        return True
    same = [r.get("state") for r in results if r.get("name") == check.get("name")]
    return not any(state in UNJUDGED for state in same) if same else run.get("conclusion") in JUDGED


def unfinished_as_pending(checks: Iterable[Row]) -> list[Row]:
    """Metadata `checks` with each red check of a run that has not finished (a pending `RUN` row stands for it), and of
    the older runs it replaces, read as pending: that run answers for the commit once it has finished. Every other
    run's red checks stay red."""
    rows = list(checks)
    waiting = {
        suite
        for c in rows
        if c.get("app") == RUN and c.get("state") == "pending"
        for suite in (c.get("suite"), *(c.get("over") or ()))
    }
    return [{**c, "state": "pending"} if c.get("suite") in waiting and red([c]) else c for c in rows]


def group_of(run: Row) -> str | None:
    """What a workflow run is a run of: its workflow, event and branch. None when GitHub did not say."""
    if not run.get("check_suite_id") or not run.get("workflow_id"):
        return None
    return "\n".join(str(run.get(name) or "") for name in ("workflow_id", "event", "head_branch"))


def proven(run: Row, jobs: Iterable[Row], checks: Iterable[Row]) -> bool:
    """Whether metadata `checks` hold the result GitHub gives for the finished `run`, whose attempt had `jobs`: for
    each job, the check listed under its name in the run's suite is that attempt's own (a job's id is its check run's),
    and one is red when the run failed. An attempt gives every job a new check run, so when the list of runs still
    shows an attempt that was started again, its jobs are no longer the ones listed. A check `KEPT` from an attempt
    before does not count here; that no other check is of a later attempt is the caller's to know. False for a run with
    no job."""
    jobs = list(jobs)
    ids = {job.get("id") for job in jobs}
    own = [c for c in own_checks(checks, run) if not (c.get(KEPT) and c.get("id") not in ids)]
    listed: dict[str, set[object]] = {}
    for check in own:
        listed.setdefault(str(check.get("name")), set()).add(check.get("id"))
    names = {str(job.get("name") or "Checks")[:200] for job in jobs}
    if not all(listed.get(name) and listed[name] <= ids for name in names):
        return False
    return bool(names) and (run.get("conclusion") in PASSING or red(c for c in own if c.get("id") in ids))


def _in_order(run: Row) -> tuple[str, int]:
    return str(run.get("run_started_at") or run.get("created_at") or ""), int(run.get("id") or 0)


def _groups(runs: Iterable[Row]) -> list[list[Row]]:
    """The runs of each workflow, event and branch (`group_of`), oldest first."""
    groups: dict[str, list[Row]] = {}
    for run in runs:
        key = group_of(run)
        if key:
            groups.setdefault(key, []).append(run)
    return [sorted(group, key=_in_order) for group in groups.values()]


def moment(runs: Iterable[Row]) -> list[tuple[object, ...]]:
    """What `replaced` judges by: every run of a workflow that ran more than once (a run started again too), as it is
    now. A finished run started again keeps its id and its suite, so its attempt, start, status and conclusion are part
    of it."""
    fields = ("id", "check_suite_id", "run_attempt", "run_started_at", "status", "conclusion")
    return sorted(
        (
            tuple(run.get(name) for name in fields)
            for group in _groups(runs)
            if len(group) > 1 or again(group[0])
            for run in group
        ),
        key=repr,
    )


def replaced(runs: Iterable[Row], proof: Callable[[Row], bool]) -> tuple[dict[int, list[Row]], list[Row]]:
    """From GitHub's list of the workflow runs on one commit: the check suites a newer run replaced (each with the runs
    that can answer it, newest first), and one pending row for each run still going that is to replace some (`over`) or
    was started again. The newest run of a workflow is the one that started last (a re-run of an old one starts again).
    Runs of one workflow for another event or branch are apart: a push run's failure is not answered by a pull request
    run. A newer run that judged nothing (cancelled, every job skipped as on a draft, or never started) replaces no
    failure; one whose jobs were all skipped still replaces a cancelled run, which judged nothing either. The pending
    row holds the commit until the newer run ends: between two of its jobs, and when one has failed already
    (`unfinished_as_pending`).

    By `proof` (`proven`), a finished run replaces the older ones only when its own result is among the checks. GitHub
    can still call a run finished that was started again and whose old checks are gone, and without either result the
    older failure would be lost."""
    gone: dict[int, list[Row]] = {}
    going: list[Row] = []
    for group in _groups(runs):
        judged = [i for i, r in enumerate(group) if r.get("status") != "completed" or r.get("conclusion") in JUDGED]
        skipped = max((i for i, r in enumerate(group) if r.get("conclusion") == "skipped"), default=0)
        by = [group[skipped]]
        gone.update({int(r["check_suite_id"]): by for r in group[:skipped] if r.get("conclusion") == "cancelled"})
        if not judged:
            continue
        newest = group[judged[-1]]
        if not ended(newest) and (judged[-1] or again(newest)):
            going.append(run_row(newest, [int(r["check_suite_id"]) for r in group[: judged[-1]]]))
        elif judged[-1] and proof(newest):
            for at, run in enumerate(group[: judged[-1]]):
                gone[int(run["check_suite_id"])] = [group[i] for i in reversed(judged) if i > at]
    return gone, going


def with_unsettled(checks: Iterable[Row], runs: Iterable[Row]) -> list[Row]:
    """Metadata `checks` with a row for the newest of each workflow's `runs` that is still going or that failed:
    the read that saw it could not be finished, so an older run it is to replace can be missing from `runs`."""
    rows = list(checks)
    for group in _groups(runs):
        judged = [run for run in group if not ended(run) or run.get("conclusion") in JUDGED]
        newest = judged[-1] if judged else {}
        if newest and (not ended(newest) or newest.get("conclusion") in LOST):
            suite = newest["check_suite_id"]
            old = next((c for c in rows if c.get("app") == RUN and c.get("suite") == suite), None)
            if old is None or reached(newest) > (old["attempt"], bool(old["conclusion"])):
                rows = [*(c for c in rows if c is not old), run_row(newest, old["over"] if old else ())]
    return rows
