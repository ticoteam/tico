# pyright: strict
"""Which GitHub Actions runs on a commit a newer run of the same workflow replaced (task 8942).

GitHub makes one check suite per workflow run and names no workflow on it, so a check run alone cannot say whether a
red one was run again (a second run started at the same commit) or belongs to another workflow with a job of the same
name. The list of workflow runs says which. It is read only when it can change the answer (`in_doubt`), and what it
does not prove leaves every check counting."""

from collections.abc import Iterable
from typing import Any, cast

Row = dict[str, Any]

ACTIONS = "github-actions"  # the App whose suites are workflow runs
RUN = "workflow-run"  # `app` of the row that stands for a replacing run still going (`replaced`)
RED = ("failure", "failing", "cancelled")  # as metadata and as a link's stored checks name them
JUDGED = ("success", "failure", "timed_out")  # how a finished run ends when its jobs ran: only such a run replaces one


def in_doubt(suites: Iterable[tuple[object, str]]) -> bool:
    """Whether a red Actions suite stands beside another Actions suite, given each one's (id, state): only then can a
    newer run have replaced it."""
    rows = [(suite, state) for suite, state in suites if suite]
    return any(state in RED for _, state in rows) and len({str(suite) for suite, _ in rows}) > 1


def suites_of(checks: Iterable[Row]) -> list[tuple[object, str]]:
    """The (suite, state) of each Actions check in metadata `checks`, for `in_doubt`."""
    return [(c.get("suite"), str(c.get("state") or "")) for c in checks if c.get("app") == ACTIONS]


def run_again(checks: Iterable[Row]) -> bool:
    """Whether a full read may change these metadata `checks`: a red Actions check has a namesake in another suite."""
    named: dict[str, list[tuple[object, str]]] = {}
    for check in checks:
        if check.get("app") == ACTIONS:
            named.setdefault(str(check.get("name")), []).append((check.get("suite"), str(check.get("state") or "")))
    return any(in_doubt(rows) for rows in named.values())


def wants_read(checks: list[Row]) -> bool:
    """Whether a workflow run that finished is news for these metadata `checks` that only a full read brings."""
    return in_doubt(suites_of(checks)) or any(c.get("app") == RUN for c in checks)


def replaced(runs: Iterable[Row]) -> tuple[set[int], list[Row]]:
    """From GitHub's list of the workflow runs on one commit: the check suite ids a newer run replaced, and one pending
    row for each replacing run still going. The newest run of a workflow is the one that started last (a re-run of an
    old one starts again). Runs of one workflow for another event or branch are apart: a push run's failure is not
    answered by a pull request run. A newer run that judged nothing (cancelled, every job skipped as on a draft, or
    never started) replaces nothing. The pending row holds the commit between two jobs of the newer run, when every job
    made so far has passed."""
    groups: dict[tuple[str, str, str], list[Row]] = {}
    for run in runs:
        if run.get("check_suite_id") and run.get("workflow_id"):
            key = (str(run["workflow_id"]), str(run.get("event") or ""), str(run.get("head_branch") or ""))
            groups.setdefault(key, []).append(run)
    gone: set[int] = set()
    going: list[Row] = []
    for group in groups.values():
        group.sort(key=lambda r: (str(r.get("run_started_at") or r.get("created_at") or ""), int(r.get("id") or 0)))
        judged = [i for i, r in enumerate(group) if r.get("status") != "completed" or r.get("conclusion") in JUDGED]
        if not judged or not judged[-1]:
            continue
        newest = group[judged[-1]]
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
