# pyright: strict
"""Which GitHub Actions runs on a commit a newer run of the same workflow replaced (task 8942).

GitHub makes one check suite per workflow run and names no workflow on it, so a check run alone cannot say whether a
red one was run again (a second run started at the same commit) or belongs to another workflow with a job of the same
name. The list of workflow runs says which. It is read only when it can change the answer (`in_doubt`), and what it
does not prove leaves every check counting. Job names never decide it for a full read; until one, a cancelled check with
a newer namesake waits (`HELD`)."""

from collections.abc import Callable, Iterable
from typing import Any, cast

Row = dict[str, Any]

ACTIONS = "github-actions"  # the App whose suites are workflow runs
RUN = "workflow-run"  # `app` of the row that stands for a replacing run still going (`replaced`)
RED = ("failure", "failing", "cancelled")  # as metadata and as a link's stored checks name them
JUDGED = ("success", "failure", "timed_out")  # how a finished run ends when its jobs ran: only such a run replaces one


HELD = "held"  # marks a cancelled check kept as pending until a full read says whether a newer run replaced it


def red(checks: Iterable[Row]) -> bool:
    """Whether metadata `checks` hold a red Actions check: a newer run, even one with no job yet, can have replaced it."""
    return any(c.get("app") == ACTIONS and c.get("state") in RED for c in checks)


def run_again(checks: Iterable[Row]) -> bool:
    """Whether a check's webhook calls for a full read of these metadata `checks`: a red Actions check has a namesake in
    another suite, or one is held."""
    named: dict[str, list[Row]] = {}
    for check in checks:
        if check.get(HELD):
            return True
        if check.get("app") == ACTIONS:
            named.setdefault(str(check.get("name")), []).append(check)
    return any(red(rows) and len({str(r.get("suite")) for r in rows}) > 1 for rows in named.values())


def wants_read(checks: Iterable[Row], suite: object) -> bool:
    """Whether news of the workflow run of check suite `suite` can change these metadata `checks`, which only a full read
    does: another suite's check is red, one is held, or a run stands here as still going."""
    return any(c.get(HELD) or c.get("app") == RUN or (c.get("suite") != suite and red([c])) for c in checks)


def unfinished_as_pending(checks: Iterable[Row]) -> list[Row]:
    """Metadata `checks` with each red check of a replacing run that is still going (a `RUN` row stands for it) read as
    pending: that run answers for the commit only once it has finished. Every other run's red checks stay red."""
    rows = list(checks)
    going = {c.get("suite") for c in rows if c.get("app") == RUN}
    return [{**c, "state": "pending"} if c.get("suite") in going and red([c]) else c for c in rows]


def group_of(run: Row) -> str | None:
    """What a workflow run is a run of: its workflow, event and branch. None when GitHub did not say."""
    if not run.get("check_suite_id") or not run.get("workflow_id"):
        return None
    return "\n".join(str(run.get(name) or "") for name in ("workflow_id", "event", "head_branch"))


def proven(run: Row, jobs: Iterable[Row], checks: Iterable[Row]) -> bool:
    """Whether metadata `checks` hold the result GitHub gives for the finished `run`, whose attempt had `jobs`: for each
    job, the check listed under its name in the run's suite is that attempt's own (a job's id is its check run's), and
    one is red when the run did not pass. An attempt gives every job a new check run, so when the list of runs still
    shows an attempt that was started again, its jobs are no longer the ones listed. False for a run with no job."""
    own = [c for c in checks if c.get("app") == ACTIONS and c.get("suite") == run.get("check_suite_id")]
    listed: dict[str, set[object]] = {}
    for check in own:
        listed.setdefault(str(check.get("name")), set()).add(check.get("id"))
    jobs = list(jobs)
    ids = {job.get("id") for job in jobs}
    names = {str(job.get("name") or "Checks")[:200] for job in jobs}
    if not all(listed.get(name) and listed[name] <= ids for name in names):
        return False
    return bool(names) and (run.get("conclusion") == "success" or red(own))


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
    """What `replaced` judges by: every run of a workflow that ran more than once, as it is now. A finished run started
    again keeps its id and its suite, so its attempt, start, status and conclusion are part of it."""
    fields = ("id", "check_suite_id", "run_attempt", "run_started_at", "status", "conclusion")
    return sorted(
        (tuple(run.get(name) for name in fields) for group in _groups(runs) if len(group) > 1 for run in group),
        key=repr,
    )


def replaced(runs: Iterable[Row], proof: Callable[[Row], bool] | None = None) -> tuple[set[int], list[Row]]:
    """From GitHub's list of the workflow runs on one commit: the check suite ids a newer run replaced, and one pending
    row for each replacing run still going. The newest run of a workflow is the one that started last (a re-run of an
    old one starts again). Runs of one workflow for another event or branch are apart: a push run's failure is not
    answered by a pull request run. A newer run that judged nothing (cancelled, every job skipped as on a draft, or
    never started) replaces no failure; one whose jobs were all skipped still replaces a cancelled run, which judged
    nothing either. The pending row holds the commit until the newer run ends: between two of its jobs, and when one has
    failed already (`unfinished_as_pending`).

    With `proof` (`proven`), a finished run replaces the older ones only when its own result is among the checks. GitHub
    can still call a run finished that was started again and whose old checks are gone, and without either result the
    older failure would be lost."""
    gone: set[int] = set()
    going: list[Row] = []
    for group in _groups(runs):
        judged = [i for i, r in enumerate(group) if r.get("status") != "completed" or r.get("conclusion") in JUDGED]
        skipped = max((i for i, r in enumerate(group) if r.get("conclusion") == "skipped"), default=0)
        gone.update(int(r["check_suite_id"]) for r in group[:skipped] if r.get("conclusion") == "cancelled")
        if not judged or not judged[-1]:
            continue
        newest = group[judged[-1]]
        if proof is not None and newest.get("status") == "completed" and not proof(newest):
            continue
        gone.update(int(r["check_suite_id"]) for r in group[: judged[-1]])
        if newest.get("status") != "completed":
            going.append(
                {
                    "name": f"{str(newest.get('name') or 'Workflow')[:180]} (workflow run)",
                    "app": RUN,
                    "state": "pending",
                    "url": str(newest.get("html_url") or ""),
                    "tico": False,
                    "suite": cast(int, newest["check_suite_id"]),
                    "id": None,
                }
            )
    return gone, going
