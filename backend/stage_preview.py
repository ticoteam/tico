# pyright: strict
"""Try a stage's plain-English rules before saving them: a draft Skip this stage when question and a draft decision
model check, asked of the stage's most recent tasks the caller may read, beside the stage's saved ones, and how many
open tasks the caller reads that a save could move at once (`open_impact`), so the stage editor can warn before tasks
fly through.

It writes nothing: no task, visit, skip, rule, requirement or verdict. The decision model is asked live, at most
LIMIT tasks a call, under the company's Decide cap (429 before any call, and 429 when the cap is reached during one).
A task the caller may not read is never a candidate and never counted; a page or a message they may not read is never
shown to the model for them, and a saved verdict is shown only when it was given on exactly what they read.
"""

from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    import sqlite3

Row = dict[str, Any]
Job = tuple[str, int, str, Row, Row]  # (field, item index, which, requirement, attachment)

LIMIT = 5
CANDIDATES = 50  # recent tasks read to find LIMIT the caller may read
OPEN_AT_MOST = 200  # open tasks read for `open_impact`
SKIPS, RUNS, VETOED = "skips", "runs", "vetoed"
READY, NOT_YET = "ready", "not_yet"
GATES_UNMET = "The stage's other requirements are not met yet"
COULD_NOT = "The decision model could not answer"
NOTICE = (
    "Results are the decision model's for each task shown, as it is now. The counts are of open tasks you can read: "
    "could_leave_now and could_skip_now are the ones Tico's own checks would let a save move, before the decision "
    "model is asked; evaluated counts only the tasks shown."
)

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


class Reader:
    """What the caller may read, for one preview: tasks, pages, blobs and messages."""

    def __init__(self, conn: "sqlite3.Connection", who: Any, auth: Any) -> None:
        from . import task_privacy as privacy

        self.conn, self.who, self.auth = conn, who, auth
        self.actor: Any = privacy.actor(who)
        if hasattr(auth, "task_snapshot"):
            auth.task_snapshot(conn)

    def task(self, task_id: str) -> bool:
        from .store import Problem

        row = _h().task_untagged(self.conn, task_id)
        if not row:
            return False
        try:
            self.auth.task_row(self.conn, self.who, row, audit=False)
            return True
        except Problem:
            return False

    def page(self, file_id: str) -> bool:
        from . import files as F

        return bool(F.page_refs_readable(self.conn, self.auth, self.who, [f"page:{file_id}"]))

    def blob(self, blob_id: str) -> bool:
        from . import files as F
        from . import task_privacy as privacy

        return bool(F.page_blob_visible(self.conn, self.auth, self.who, blob_id)) and bool(
            privacy.blob_readable(self.conn, self.actor, blob_id)
        )


def _snapshot(conn: "sqlite3.Connection", task: Row, rule: Row | None, reader: Reader) -> tuple[Row, str]:
    """The task as the model would be shown it for this caller: the rule's own PR settings, and only the pages,
    attachments and messages the caller may read."""
    from . import stage_skips as SS
    from . import task_snapshots as TS

    params = SS._params(rule) if rule else {}  # pyright: ignore[reportPrivateUsage]
    return TS.build_snapshot(
        conn,
        task,
        allowed_actor_ids=params.get("trusted_reviewers") or (),
        protected_paths=params.get("protected_paths") or TS.DEFAULT_PROTECTED_PATHS,
        allowed_repos=params.get("repos"),
        page_readable=reader.page,
        reader=reader.actor,
        task_readable=reader.task,
        blob_readable=reader.blob,
    )


def gates_met(conn: "sqlite3.Connection", task: Row, stage_id: str) -> bool | None:
    """Whether everything the stage asks of the task but its decision model checks is met: None when the task is not
    in the stage (its requirements there are not known yet)."""
    from . import task_requirements as R

    if task.get("stage_id") != stage_id or task.get("status") != "open" or not task.get("visit"):
        return None
    return not [s for s in R.unmet(conn, task) if s.requirement.get("kind") != "check"]


def preview(
    conn: "sqlite3.Connection",
    who: Any,
    auth: Any,
    pipeline_id: str,
    stage_id: str,
    skip_question: str | None,
    check_rubric: str | None,
    limit: int = LIMIT,
    *,
    watch_rules: list[Row] | None = None,
) -> tuple[Row, list[Job], list[Row]]:
    """Read what a preview needs in one read: (the answer without the model's results, the Skip/Leave jobs to ask,
    and the Decide-backed watch Rule jobs on the exact same readable sample). Facts-only ($0) watch Rules evaluate
    inline here so they work even when Decide is down."""
    from . import stage_rules as SR
    from . import stage_skips as SS
    from . import task_engine as E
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
    rubric = check_rubric.strip() if check_rubric is not None else None
    if rubric is not None and not rubric:
        raise _problem("validation", "A decision model check needs its question", 422)
    reader = Reader(conn, who, auth)
    want_stage = skip_question is not None or rubric is not None
    saved_rule = SS.rule_on(conn, pipeline_id, stage_id) if want_stage else None
    draft = _draft(saved_rule, pipeline_id, stage_id, question) if question else None
    problem = SR.skip_problem(conn, pipeline_id, stage_id, (saved_rule or {}).get("id")) if draft else ""
    saved_checks = (
        [r for r in R.on_stage(conn, stage_id) if r["kind"] == "check" and TV.rubric_of(r)] if want_stage else []
    )
    limit = max(1, min(LIMIT, int(limit)))
    stage_ids = [stage_id] + ([str(before["id"])] if before else [])
    rows: list[Row] = []
    recent = conn.execute(RECENT_SQL, (pipeline_id, H._dump(stage_ids), CANDIDATES)).fetchall()
    capped = len(recent) == CANDIDATES  # older tasks the caller reads may lie past the window read
    for found in recent:
        task = E.task(conn, str(found[0]))
        if not task or not reader.task(str(task["id"])):
            continue
        if len(rows) == limit:
            capped = True
            break
        rows.append(task)

    items: list[Row] = []
    jobs: list[Job] = []
    for n, task in enumerate(rows):
        gates = gates_met(conn, task, stage_id)
        item: Row = {
            "task_id": task["id"],
            "title": task.get("title") or "",
            "status": task.get("status"),
            "current_stage_id": task.get("stage_id"),
            "gates_met": gates,
            "skip_result": None,
            "skip_reason": None,
            "veto_reason": None,
            "previous_skip_result": None,
            "exit_result": None,
            "exit_reason": None,
            "failed_parts": [],
            "previous_exit_result": None,
            "watch_results": [],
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
                continue
            snapshot, digest = _snapshot(conn, task, rule, reader)
            given: Row = found.verdict or {}
            if which == "saved" and found.state in (SS.PASS, SS.RUNS) and given.get("snapshot_digest") == digest:
                item[field] = SKIPS if found.state == SS.PASS else RUNS  # given on exactly what the caller reads
                continue
            name = f"Skip this stage when: {rule.get('name')}"
            asked = TV.ask(task, str(rule.get("id") or "draft"), name, str(rule.get("jev") or ""), snapshot, digest)
            jobs.append((field, n, which, *asked))
        snapshot, digest = _snapshot(conn, task, None, reader)
        if gates is False:
            if rubric is not None:
                item["exit_result"], item["exit_reason"] = NOT_YET, GATES_UNMET
            if saved_checks:
                item["previous_exit_result"] = NOT_YET
        else:
            if rubric is not None:
                jobs.append(
                    ("exit_result", n, "draft", *TV.ask(task, "draft", "Draft check", rubric, snapshot, digest))
                )
            for check in saved_checks:
                asked = TV.ask(task, str(check["id"]), R.name_of(check), TV.rubric_of(check), snapshot, digest)
                jobs.append(("previous_exit_result", n, "saved", *asked))
        items.append(item)
    watch_jobs: list[Row] = []
    if watch_rules:
        from . import stage_rule_timers as timers
        from . import stage_rules as SR
        from . import waiting_on

        # Load live timer/visit/blocker/snooze state for sample tasks so watch previews match live sweeps.
        live_by_id: dict[str, Row] = {}
        if rows:
            tids = [str(t["id"]) for t in rows]
            marks = ",".join("?" * len(tids))
            for live_row in conn.execute(f"{timers._OPEN_WORK} AND t.id IN ({marks})", tids).fetchall():
                live_by_id[str(live_row["id"])] = dict(live_row)
            waiting_on.prime(conn, tids)
            in_stage_keys = [
                (str(v["visit_id"]), str(v["id"]), str(v["entered_at"]))
                for v in live_by_id.values()
                if v.get("visit_id")
            ]
            answered = timers.last_answers(conn, in_stage_keys) if in_stage_keys else {}
            for v in live_by_id.values():
                v["answered_at"] = answered.get(str(v.get("visit_id") or ""))
        at = _h().now()
        for rule_raw in watch_rules:
            saved: Row | None = None
            raw_id = str(rule_raw.get("id") or "").strip()
            if raw_id:
                cand = SR.get(conn, raw_id)
                cand_stages = cand.get("stages") or [] if cand else []
                if (
                    cand
                    and not cand.get("retired_at")
                    and not cand.get("target_id")
                    and cand.get("then") == SR.MONITOR
                    and (not cand.get("pipeline_id") or cand.get("pipeline_id") == pipeline_id)
                    and (not cand_stages or stage_id in cand_stages)
                ):
                    saved = cand
            has_ask = rule_raw.get("ask") is not None
            ask_text = str(rule_raw["ask"] if has_ask else (saved.get("ask") if saved else "") or "").strip()
            raw_cond = rule_raw.get("cond")
            cond = raw_cond if isinstance(raw_cond, dict) else (dict(saved.get("cond") or {}) if saved else {})
            raw_timer = rule_raw.get("timer")
            tmap = (
                raw_timer
                if isinstance(raw_timer, dict)
                else (dict(saved.get("timer") or {}) if saved else {"kind": "quiet", "hours": 2})
            )
            tkind = str(tmap.get("kind") or "quiet")
            hours = float(tmap.get("hours") or 0)
            rule_obj: Row = {
                "id": str(saved["id"] if saved else (raw_id or "draft")),
                "name": str(rule_raw.get("name") or (saved.get("name") if saved else "") or "Rule"),
                "ask": ask_text,
                "do": str(rule_raw.get("do") or (saved.get("do") if saved else "") or "wake_owner"),
                "event": "timer",
                "timer": tmap,
                "timer_kind": tkind,
                "hours": hours,
                "cond": cond,
                "pipeline_id": pipeline_id,
                "stages": [stage_id],
            }
            matched_indices: list[int] = []
            matched_items: list[Any] = []
            for n, task in enumerate(rows):
                live = live_by_id.get(str(task["id"]))
                in_stage_open = (
                    live is not None
                    and task.get("stage_id") == stage_id
                    and task.get("status") == "open"
                    and not live.get("snoozed")
                )
                cond_ok = in_stage_open and live is not None and (not cond or timers._matches(conn, rule_obj, live))
                if not cond_ok or live is None:
                    items[n]["watch_results"].append(
                        {
                            "rule_id": rule_obj["id"],
                            "name": rule_obj["name"],
                            "do": rule_obj["do"],
                            "result": "quiet",
                            "reason": "Condition does not match",
                            "free": not ask_text,
                        }
                    )
                    continue
                started = timers._started(conn, rule_obj, live) if hours > 0 else None
                timer_due = (
                    bool(started and timers._due(conn, rule_obj, live, started, at))
                    and (not live.get("blocked") or timers._quiet_blockers(conn, live, hours, at))
                    if hours > 0
                    else True
                )
                if not timer_due:
                    items[n]["watch_results"].append(
                        {
                            "rule_id": rule_obj["id"],
                            "name": rule_obj["name"],
                            "do": rule_obj["do"],
                            "result": "quiet",
                            "reason": "Timer not due yet",
                            "free": not ask_text,
                        }
                    )
                    continue
                if not ask_text:
                    # $0 facts-only rule evaluates immediately without Decide!
                    items[n]["watch_results"].append(
                        {
                            "rule_id": rule_obj["id"],
                            "name": rule_obj["name"],
                            "do": rule_obj["do"],
                            "result": "fires",
                            "reason": "Always runs (free)",
                            "free": True,
                        }
                    )
                else:
                    mark_row = timers.evidence_mark(conn, str(task["id"]))
                    check = {"task": live, "mark": mark_row[0] if mark_row else ""}
                    matched_indices.append(n)
                    matched_items.append(timers._item(conn, check))
            if matched_indices:
                watch_jobs.append({"rule": rule_obj, "indices": matched_indices, "items": matched_items})
    impact, counts_capped = open_impact(conn, reader, stage, before, draft, rubric)
    answer: Row = {
        "pipeline_id": pipeline_id,
        "stage_id": stage_id,
        "items": items,
        "open_impact": impact,
        "truncated_or_capped": capped or counts_capped,
        "notices": [NOTICE],
    }
    return answer, jobs, watch_jobs


def evaluate_watches(store: Any, who: Any, answer: Row, watch_jobs: list[Row]) -> None:
    """Evaluate Decide-backed watch Rules on the same preview sample without blocking facts-only results if Decide
    is down."""
    from . import monitor_core, plain_time
    from . import stage_rule_timers as timers

    engine = timers._engine(store)
    scope = f"person:{_h().actor_id(who.actor)}"
    for job in watch_jobs:
        rule: Row = job["rule"]
        indices: list[int] = job["indices"]
        if engine is None:
            for n in indices:
                answer["items"][n]["watch_results"].append(
                    {
                        "rule_id": rule["id"],
                        "name": rule["name"],
                        "do": rule["do"],
                        "result": "unavailable",
                        "reason": COULD_NOT,
                        "free": False,
                    }
                )
            continue
        asked = monitor_core.ask(store, engine, rule, job["items"], preview=True, scope=scope)
        for n, ans in zip(indices, asked.answers, strict=True):
            if isinstance(ans, monitor_core.Limited):
                raise _problem("limited", f"Too many previews: room again from {plain_time.day_time(ans.until)}", 429)
            if isinstance(ans, BaseException):
                answer["items"][n]["watch_results"].append(
                    {
                        "rule_id": rule["id"],
                        "name": rule["name"],
                        "do": rule["do"],
                        "result": "unavailable",
                        "reason": COULD_NOT,
                        "free": False,
                    }
                )
                continue
            v = monitor_core.verdict(ans)
            answer["items"][n]["watch_results"].append(
                {
                    "rule_id": rule["id"],
                    "name": rule["name"],
                    "do": rule["do"],
                    "result": "fires" if v["word"] == "yes" else ("unsure" if v["word"] == "unsure" else "quiet"),
                    "reason": v["reason"],
                    "free": False,
                }
            )


def _readable_open(conn: "sqlite3.Connection", reader: Reader, stage_id: str) -> tuple[list[Row], bool]:
    """The open tasks in a stage the caller reads, at most OPEN_AT_MOST read; and whether that cap was reached."""
    from . import task_engine as E

    ids = [str(r[0]) for r in conn.execute(OPEN_SQL, (stage_id, OPEN_AT_MOST)).fetchall()]
    rows: list[Row] = [task for task in (E.task(conn, i) for i in ids if reader.task(i)) if task]
    return rows, len(ids) == OPEN_AT_MOST


def open_impact(
    conn: "sqlite3.Connection", reader: Reader, stage: Row, before: Row | None, draft: Row | None, rubric: str | None
) -> tuple[Row, bool]:
    """How many open tasks the caller reads a save could move at once, read without the model: in the stage, and those
    of them with everything but its checks met (a check is all that would hold them: `could_leave_now`); in the stage
    before, and those of them ready to leave that Tico's own checks would let skip (`could_skip_now`: each is asked the
    question when it saves, and may well run the stage). Neither is a decision. `evaluated` (filled by `results`) counts
    the decision model's answers on the tasks shown. Returns (counts, whether a cap cut the reading short)."""
    from . import stage_skips as SS
    from . import task_requirements as R

    in_stage, capped = _readable_open(conn, reader, str(stage["id"]))
    leave = sum(1 for task in in_stage if gates_met(conn, task, str(stage["id"]))) if rubric is not None else 0
    ahead, capped_ahead = _readable_open(conn, reader, str(before["id"])) if before else ([], False)
    skip = 0
    if draft is not None:
        for task in ahead:
            if task.get("snooze") or R.unmet(conn, task):
                continue
            if SS.assess(conn, task, stage, draft).state != SS.VETOED:
                skip += 1
    counts: Row = {
        "open_tasks_in_stage": len(in_stage),
        "could_leave_now": leave,
        "open_tasks_before_stage": len(ahead),
        "could_skip_now": skip,
        "evaluated": {"tasks": 0, SKIPS: 0, RUNS: 0, VETOED: 0, READY: 0, NOT_YET: 0},
    }
    return counts, capped or capped_ahead


def results(answer: Row, jobs: list[Job], judged: list[Row]) -> Row:
    """The answer with each job's verdict in its item: met skips or is ready; not met or unsure runs or is not yet; a
    failed call is null with its reason. The saved checks are all met for `previous_exit_result` to be ready. Raises
    the Decide spend cap as a 429 when it was reached during the calls."""
    if any(result.get("spend_cap") for result in judged):
        from . import judge

        raise _problem("spend_cap", judge.FAILED["spend_cap"], 429)
    saved_exits: dict[int, list[str | None]] = {}
    for (field, n, which, _asked, _attachment), result in zip(jobs, judged, strict=True):
        item: Row = answer["items"][n]
        verdict = str(result.get("verdict") or "")
        failed = bool(result.get("failed")) or verdict not in ("met", "not_met", "unsure")
        if field == "previous_exit_result":
            saved_exits.setdefault(n, []).append(None if failed else verdict)
            continue
        skip = field in ("skip_result", "previous_skip_result")
        reason_key = "skip_reason" if skip else "exit_reason"
        if failed:
            item[field] = None
            if which == "draft":
                item[reason_key] = str(result.get("reason") or COULD_NOT)
            continue
        if skip:
            item[field] = SKIPS if verdict == "met" else RUNS
        else:
            item[field] = READY if verdict == "met" else NOT_YET
            item["failed_parts"] = [str(p) for p in cast("list[object]", result.get("failed_parts") or [])]
        if which == "draft":
            item[reason_key] = str(result.get("reason") or "")
    for n, verdicts in saved_exits.items():
        if any(v in ("not_met", "unsure") for v in verdicts):
            answer["items"][n]["previous_exit_result"] = NOT_YET
        elif all(v == "met" for v in verdicts):
            answer["items"][n]["previous_exit_result"] = READY
    evaluated: Row = answer["open_impact"]["evaluated"]
    for item in answer["items"]:
        evaluated["tasks"] += 1
        for field in ("skip_result", "exit_result"):
            if item[field] is not None:
                evaluated[str(item[field])] += 1
    return answer
