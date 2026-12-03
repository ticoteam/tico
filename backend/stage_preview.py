# pyright: strict
"""Try a stage's plain-English rules before saving them: a draft Skip this stage when question and a draft decision
model check, asked of the stage's most recent tasks the caller may read, and how many open tasks the save would move at
once (`open_impact`), so the stage editor can warn before tasks fly through.

It writes nothing: no task, visit, skip, rule, requirement or verdict. The decision model is asked live, at most
LIMIT tasks a call, under the company's Decide cap (a capped company is answered 429 before any call). A task the caller
may not read is never a candidate, and a page on one they may not read is never shown to the model for them.
"""

from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    import sqlite3

Row = dict[str, Any]

LIMIT = 5
CANDIDATES = 50  # recent tasks read to find LIMIT the caller may read
OPEN_AT_MOST = 200  # open tasks counted for `open_impact`
SKIPS, RUNS, VETOED = "skips", "runs", "vetoed"
READY, NOT_YET = "ready", "not_yet"
NOTICE = "Results are the decision model's for each task as it is now; counts are of open tasks the save could move."

# The pipeline's tasks that were in the stage or in the one before it, newest visit first.
RECENT_SQL = (
    "SELECT v.task_id, MAX(v.entered_at) AS at FROM visits v JOIN tasks t ON t.id = v.task_id "
    "WHERE t.pipeline_id = ? AND v.stage_id IN (SELECT value FROM json_each(?)) GROUP BY v.task_id "
    "ORDER BY at DESC, v.task_id LIMIT ?"
)
OPEN_SQL = "SELECT id FROM tasks WHERE status = 'open' AND stage_id = ? ORDER BY updated_at DESC, id LIMIT ?"


def _h() -> Any:
    from . import hubdb

    return hubdb


def _problem(code: str, detail: str, status: int) -> Exception:
    from .store import Problem as _Problem

    found: Any = _Problem
    return found(code, detail, status)


def _draft(saved: Row | None, pipeline_id: str, stage_id: str, question: str) -> Row:
    """A draft Skip this stage when, standing in for the stage's saved one (its id, so it is not counted twice)."""
    return {
        "id": (saved or {}).get("id") or "",
        "name": "Draft",
        "pipeline_id": pipeline_id,
        "stages": [stage_id],
        "event": "enters",
        "jev": question,
        "then": "skip",
        "then_params": dict((saved or {}).get("then_params") or {}),
        "revision": 0,
    }


def _snapshot(conn: "sqlite3.Connection", task: Row, rule: Row | None, readable: Any) -> tuple[Row, str]:
    """The task as the model would be shown it for this caller: the rule's own PR settings, and only the pages the
    caller may read."""
    from . import stage_skips as SS
    from . import task_snapshots as TS

    params = SS._params(rule) if rule else {}  # pyright: ignore[reportPrivateUsage]
    return TS.build_snapshot(
        conn,
        task,
        allowed_actor_ids=params.get("trusted_reviewers") or (),
        protected_paths=params.get("protected_paths") or TS.DEFAULT_PROTECTED_PATHS,
        allowed_repos=params.get("repos"),
        page_readable=readable,
    )


def preview(
    conn: "sqlite3.Connection",
    who: Any,
    auth: Any,
    pipeline_id: str,
    stage_id: str,
    skip_question: str | None,
    check_rubric: str | None,
    limit: int = LIMIT,
) -> tuple[Row, list[tuple[str, int, str, Row, Row]]]:
    """Read what a preview needs in one read: (the answer without the model's results, the jobs to ask). Each job is
    (field, item index, which, requirement, attachment) where which is `draft` or `saved`."""
    from . import files as F
    from . import stage_rules as SR
    from . import stage_skips as SS
    from . import task_engine as E
    from . import task_privacy as privacy
    from . import task_requirements as R
    from . import task_verdicts as TV

    H = _h()
    pipeline = E.pipeline(conn, pipeline_id)
    if not pipeline or pipeline.get("retired_at"):
        raise _problem("not_found", "No such pipeline", 404)
    work: list[Row] = E.main_work(E.stages(conn, pipeline_id))
    stage = next((s for s in work if s["id"] == stage_id), None)
    if stage is None:
        raise _problem("not_found", "No such work stage in this pipeline", 404)
    at = work.index(stage)
    before: Row | None = work[at - 1] if at > 0 else None
    question = (skip_question or "").strip()
    rubric = (check_rubric or "").strip() if check_rubric is not None else None
    if skip_question is not None and not question:
        raise _problem("validation", "A Skip this stage when needs its question for the decision model", 422)
    if rubric is not None and not rubric:
        raise _problem("validation", "A decision model check needs its question", 422)
    saved_rule = SS.rule_on(conn, pipeline_id, stage_id)
    draft = _draft(saved_rule, pipeline_id, stage_id, question) if question else None
    problem = SR.skip_problem(conn, pipeline_id, stage_id, (saved_rule or {}).get("id")) if draft else ""
    saved_check = next((r for r in R.on_stage(conn, stage_id) if r["kind"] == "check" and TV.rubric_of(r)), None)
    limit = max(1, min(LIMIT, int(limit)))
    stage_ids = [stage_id] + ([str(before["id"])] if before else [])
    rows: list[Row] = []
    capped = False
    for found in conn.execute(RECENT_SQL, (pipeline_id, H._dump(stage_ids), CANDIDATES)).fetchall():
        task = E.task(conn, str(found[0]))
        if not task or not privacy.task_readable(conn, who, H.task(conn, task["id"])):
            continue
        if len(rows) == limit:
            capped = True
            break
        rows.append(task)

    def readable(file_id: str) -> bool:
        return bool(F.page_refs_readable(conn, auth, who, [f"page:{file_id}"]))

    items: list[Row] = []
    jobs: list[tuple[str, int, str, Row, Row]] = []
    for n, task in enumerate(rows):
        item: Row = {
            "task_id": task["id"],
            "title": task.get("title") or "",
            "status": task.get("status"),
            "current_stage_id": task.get("stage_id"),
            "skip_result": None,
            "skip_reason": None,
            "veto_reason": None,
            "previous_skip_result": None,
            "exit_result": None,
            "exit_reason": None,
            "failed_parts": [],
            "previous_exit_result": None,
        }
        for which, rule in (("draft", draft), ("saved", saved_rule)):
            if rule is None:
                continue
            field = "skip_result" if which == "draft" else "previous_skip_result"
            if which == "draft" and problem:
                item[field], item["veto_reason"] = VETOED, problem
                continue
            found = SS.assess(conn, task, stage, rule)
            if found.state == SS.VETOED:
                item[field] = VETOED
                if which == "draft":
                    item["veto_reason"] = found.reason
            elif which == "saved" and found.state in (SS.PASS, SS.RUNS):
                item[field] = SKIPS if found.state == SS.PASS else RUNS
            else:
                snapshot, digest = _snapshot(conn, task, rule, readable)
                name = f"Skip this stage when: {rule.get('name')}"
                jobs.append(
                    (
                        field,
                        n,
                        which,
                        *TV.ask(
                            task, str(rule.get("id") or "draft"), name, str(rule.get("jev") or ""), snapshot, digest
                        ),
                    )
                )
        snapshot, digest = _snapshot(conn, task, None, readable)
        if rubric is not None:
            jobs.append(("exit_result", n, "draft", *TV.ask(task, "draft", "Draft check", rubric, snapshot, digest)))
        if saved_check is not None:
            asked = TV.ask(
                task, str(saved_check["id"]), R.name_of(saved_check), TV.rubric_of(saved_check), snapshot, digest
            )
            jobs.append(("previous_exit_result", n, "saved", *asked))
        items.append(item)
    answer: Row = {
        "pipeline_id": pipeline_id,
        "stage_id": stage_id,
        "items": items,
        "open_impact": open_impact(conn, pipeline_id, stage, before, draft, rubric),
        "truncated_or_capped": capped,
        "notices": [NOTICE],
    }
    return answer, jobs


def open_impact(
    conn: "sqlite3.Connection", pipeline_id: str, stage: Row, before: Row | None, draft: Row | None, rubric: str | None
) -> Row:
    """How many open tasks the save could move at once, read without the model: in the stage, and those of them with
    everything else met (a check is all that would hold them); in the stage before, and those of them ready to leave
    that Tico's own checks would not stop from skipping (each is asked the question the moment it saves)."""
    from . import stage_skips as SS
    from . import task_engine as E
    from . import task_requirements as R

    in_stage = [str(r[0]) for r in conn.execute(OPEN_SQL, (stage["id"], OPEN_AT_MOST)).fetchall()]
    leave = 0
    if rubric is not None:
        for task_id in in_stage:
            task = E.task(conn, task_id)
            if task and not [s for s in R.unmet(conn, task) if s.requirement.get("kind") != "check"]:
                leave += 1
    ahead = [str(r[0]) for r in conn.execute(OPEN_SQL, (before["id"], OPEN_AT_MOST)).fetchall()] if before else []
    skip = 0
    if draft is not None:
        for task_id in ahead:
            task = E.task(conn, task_id)
            if not task or task.get("snooze") or R.unmet(conn, task):
                continue
            if SS.assess(conn, task, stage, draft).state != SS.VETOED:
                skip += 1
    return {
        "open_tasks_in_stage": len(in_stage),
        "would_leave_now": leave,
        "open_tasks_before_stage": len(ahead),
        "would_skip_now": skip,
    }


def results(answer: Row, jobs: list[tuple[str, int, str, Row, Row]], judged: list[Row]) -> Row:
    """The answer with each job's verdict in its item: met skips or is ready; not met or unsure runs or is not yet; a
    failed call is null with its reason."""
    for (field, n, which, _asked, _attachment), result in zip(jobs, judged, strict=True):
        item: Row = answer["items"][n]
        verdict = str(result.get("verdict") or "")
        skip = field in ("skip_result", "previous_skip_result")
        if result.get("failed") or verdict not in ("met", "not_met", "unsure"):
            item[field] = None
            reason_key = "skip_reason" if skip else "exit_reason"
            if which == "draft":
                item[reason_key] = str(result.get("reason") or "The decision model could not answer")
            continue
        if skip:
            item[field] = SKIPS if verdict == "met" else RUNS
            if which == "draft":
                item["skip_reason"] = str(result.get("reason") or "")
        else:
            item[field] = READY if verdict == "met" else NOT_YET
            if which == "draft":
                item["exit_reason"] = str(result.get("reason") or "")
                item["failed_parts"] = [str(p) for p in cast("list[object]", result.get("failed_parts") or [])]
    return answer
