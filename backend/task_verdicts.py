# pyright: strict
"""The decision model's verdicts on whole tasks: a `check` requirement's plain-English rubric, and a stage's Skip this
stage when question (backend/stage_skips.py). Pages keep their own (backend/page_verdicts.py).

A verdict is one `task_verdicts` row, keyed by what it is about (`subject_kind` `requirement` or `stage_rule`, and its
id), the task and visit, the digest of the snapshot it was shown (backend/task_snapshots.py) and the hash of what it was
asked (`rule_hash`: the question and how the decision model asks it). A change to the task that matters is a new
digest, so a new verdict; reading the same task twice judges it once.

- Owed, never asked in a write. A check's standing (`standing`) and a skip's (`stage_skips.assess`) only read. What is
  owed is written as `pending` by the Heartbeat's step (`run`, `scan`) or by the engine's move (`stage_skips.owe`), and
  asked on the Heartbeat through `pipeline_judges.judge_many`, with no transaction held, under the Decide cap.
- Judged last. A check is owed only once every requirement of its visit that is neither a page nor another check is
  met, so a model call is never spent on work that is not done, and no check waits on another or on a page.
- Fail closed. Only `pass` meets a check or lets a stage be skipped; `fail`, `unsure`, `error` (every try failed) and
  a verdict for an older digest hold the task.
- One wake per failure. A check that fails or is unsure wakes the owner bot once for each (visit, requirement, failed
  parts) (`task_verdict_wakes`, kind `wake`); the same parts failing again wake nobody, other parts wake once more. A
  pass or a repeat is a quiet note (kind `note`), kept apart so it never takes a wake's place.

Copy always calls it the decision model.
"""

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from . import read_cache
from . import task_requirements as R

if TYPE_CHECKING:
    import sqlite3

Row = dict[str, Any]

VERDICTS = ("pending", "pass", "fail", "unsure", "error")
SUBJECTS = ("requirement", "stage_rule")
TRIES = 3  # failed calls before the verdict is `error`
RETRY_S = (60, 300, 900)
BATCH = 5  # verdicts asked at most a beat: each is a model call
SCAN_AT_MOST = 50  # verdicts the owing scan owes a beat
READ_AT_MOST = 500  # open visits the owing scan reads a beat, from where the last one stopped (`fair`)
PAGE = 50
CHECKING = "Checking with the decision model"
AFTER_REST = "The decision model checks this once the rest of the stage is met"
NO_RUBRIC = "This check has no question for the decision model"
COULD_NOT = "The decision model couldn't check this: push it past with a reason, or change the work"
NOT_JUDGED = ("page", "check")  # kinds a check never waits on (judged last, never in a cycle)
ANSWERED = {"met": "pass", "not_met": "fail", "unsure": "unsure"}


def _h() -> Any:
    from . import hubdb

    return hubdb


def _rows(conn: "sqlite3.Connection", sql: str, args: tuple[Any, ...]) -> list[Row]:
    cursor = conn.execute(sql, args)
    names = [d[0] for d in cursor.description]
    return [dict(zip(names, found, strict=True)) for found in cursor.fetchall()]


def rubric_of(requirement: Row) -> str:
    settings: Row = requirement.get("settings") or {}
    return str(settings.get("rubric") or "").strip()


def rule_hash(question: str, params: Row | None = None, printed: str | None = None) -> str:
    """The key for what the decision model is asked: the question, the settings it is read with, and how the model
    asks it (`printed`, pipeline_judges.fingerprint read now when not given), so a verdict holds only under the
    question that gave it."""
    from . import pipeline_judges as PJ

    printed = printed if printed is not None else PJ.fingerprint(question)
    held = {"question": " ".join(question.split()), "params": params or {}, "questions": printed}
    return hashlib.sha256(json.dumps(held, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _hash_of(conn: "sqlite3.Connection", question: str, params: Row | None = None) -> str:
    key = ("task_verdict_hash", question, json.dumps(params or {}, sort_keys=True))
    return read_cache.value(conn, key, lambda: rule_hash(question, params), shared=True)


GET_SQL = (
    "SELECT * FROM task_verdicts WHERE subject_kind=? AND subject_id=? AND task_id=? AND visit_id=? "
    "AND snapshot_digest=? AND rule_hash=?"
)


def get(
    conn: "sqlite3.Connection", subject_kind: str, subject_id: str, task_id: str, visit_id: str, digest: str, key: str
) -> Row | None:
    found = _rows(conn, GET_SQL, (subject_kind, subject_id, task_id, visit_id, digest, key))
    return found[0] if found else None


def owe(
    conn: "sqlite3.Connection",
    subject_kind: str,
    subject_id: str,
    task_id: str,
    visit_id: str,
    digest: str,
    key: str,
    snapshot: Row,
) -> Row:
    """The verdict row for this key, made `pending` and due now when there is none. Never asks the model."""
    found = get(conn, subject_kind, subject_id, task_id, visit_id, digest, key)
    if found:
        return found
    H = _h()
    now = H.now()
    conn.execute(
        "INSERT INTO task_verdicts (id, subject_kind, subject_id, task_id, visit_id, snapshot_digest, rule_hash, "
        "snapshot_json, due_at, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (H.new_id(), subject_kind, subject_id, task_id, visit_id, digest, key, json.dumps(snapshot), now, now, now),
    )
    made = get(conn, subject_kind, subject_id, task_id, visit_id, digest, key)
    assert made is not None
    return made


def record(conn: "sqlite3.Connection", verdict_id: str, result: Row) -> Row:
    """Record one judge_many answer on a pending verdict: its verdict (`ANSWERED`), the failed parts, reason, model and
    cost. A failed call (`failed`: no model, an error, over the Decide cap) counts a try and stays pending RETRY_S
    later, until TRIES, then it is `error`. A verdict already given is left as it is."""
    H = _h()
    now = H.now()
    found = _rows(conn, "SELECT * FROM task_verdicts WHERE id=?", (verdict_id,))
    if not found:
        raise KeyError(verdict_id)
    row = found[0]
    if row["verdict"] != "pending":
        return row
    cost = float(row["cost_usd"] or 0) + float(result.get("cost_usd") or 0)
    attempts = int(row["attempts"] or 0) + 1
    if result.get("failed"):
        gave_up = attempts >= TRIES
        conn.execute(
            "UPDATE task_verdicts SET verdict=?, attempts=?, reason=?, cost_usd=?, due_at=?, updated_at=? WHERE id=?",
            (
                "error" if gave_up else "pending",
                attempts,
                str(result.get("reason") or "The call failed"),
                cost,
                None if gave_up else H.shift(now, seconds=RETRY_S[min(attempts, len(RETRY_S)) - 1]),
                now,
                verdict_id,
            ),
        )
    else:
        verdict = ANSWERED.get(str(result.get("verdict") or ""), "unsure")
        parts = sorted({str(p) for p in cast("list[object]", result.get("failed_parts") or [])})
        conn.execute(
            "UPDATE task_verdicts SET verdict=?, parts_json=?, reason=?, model=?, cost_usd=?, attempts=?, due_at=NULL, "
            "updated_at=? WHERE id=?",
            (
                verdict,
                json.dumps([] if verdict == "pass" else parts),
                str(result.get("reason") or ""),
                result.get("model"),
                cost,
                attempts,
                now,
                verdict_id,
            ),
        )
    return _rows(conn, "SELECT * FROM task_verdicts WHERE id=?", (verdict_id,))[0]


def owed(conn: "sqlite3.Connection", now: str, limit: int = BATCH) -> list[Row]:
    """The pending verdicts whose try is due, oldest first."""
    return _rows(
        conn,
        "SELECT * FROM task_verdicts WHERE verdict='pending' AND (due_at IS NULL OR due_at <= ?) "
        "ORDER BY created_at, id LIMIT ?",
        (now, int(limit)),
    )


# ----------------------------------------------------------------------------- the check requirement
def _rest_met(conn: "sqlite3.Connection", task: Row, requirement: Row) -> bool:
    """Every requirement of the task's open visit but pages and checks is met (judged last: `NOT_JUDGED`)."""
    visit: Row = task.get("visit") or {}
    answers = R.newest_answers(conn, str(visit.get("id") or ""))
    for other in R.for_visit(conn, visit):
        if other["id"] == requirement["id"] or other["kind"] in NOT_JUDGED:
            continue
        if not R.standing(conn, task, other, answers.get(other["id"])).met:
            return False
    return True


def snapshot_of(conn: "sqlite3.Connection", task: Row) -> tuple[Row, str]:
    """The task's snapshot and digest (task_snapshots.build_snapshot), once a read snapshot for each task version."""
    from . import task_snapshots as TS

    visit: Row = task.get("visit") or {}
    key = ("task_snapshot", task["id"], visit.get("id"), task.get("version"), task.get("stage_id"))
    return read_cache.value(conn, key, lambda: TS.build_snapshot(conn, task))


def check_key(conn: "sqlite3.Connection", task: Row, requirement: Row) -> tuple[Row, str, str] | None:
    """(snapshot, digest, rule_hash) a check is judged under for the task now, or None while it owes nothing yet
    (no rubric, or the rest of its visit is not met)."""
    rubric = rubric_of(requirement)
    if not rubric or not task.get("visit") or not _rest_met(conn, task, requirement):
        return None
    snapshot, digest = snapshot_of(conn, task)
    return snapshot, digest, _hash_of(conn, rubric)


def standing(conn: "sqlite3.Connection", task: Row, requirement: Row) -> "R.Standing":
    """Where a check stands for the task's open visit: met only on a pass for the task as it is now; waiting on the
    decision model while it is owed; not met, on the owner, on a fail, unsure or error. Reads only."""
    owner = task.get("owner_id")
    if not rubric_of(requirement):
        return R.Standing(requirement, R.NOT_MET, owner, NO_RUBRIC)
    key = check_key(conn, task, requirement)
    if key is None:
        return R.Standing(requirement, R.WAITING, R.JEV, AFTER_REST)
    _snapshot, digest, rule = key
    visit: Row = task["visit"]
    found = get(conn, "requirement", str(requirement["id"]), str(task["id"]), str(visit["id"]), digest, rule)
    said = " ".join(str((found or {}).get("reason") or "").split())
    if not found or found["verdict"] == "pending":
        return R.Standing(requirement, R.WAITING, R.JEV, CHECKING)
    if found["verdict"] == "pass":
        return R.Standing(requirement, R.MET, line=f"The decision model found it met. {said}".strip())
    if found["verdict"] == "error":
        return R.Standing(requirement, R.NOT_MET, owner, COULD_NOT)
    lead = "The decision model can't tell" if found["verdict"] == "unsure" else "The decision model found it not met"
    return R.Standing(requirement, R.NOT_MET, owner, f"{lead}: {said}" if said else lead)


# ----------------------------------------------------------------------------- owing
@dataclass
class Owing:
    """What a walk (`fair`) found, to be written later: the tasks that owe a verdict, and the cursor its next walk
    starts from when that moved (None when it did not)."""

    tasks: list[str]
    place: tuple[str, str] | None = None


def fair(
    conn: "sqlite3.Connection",
    name: str,
    sql: str,
    args: tuple[Any, ...],
    visit: "Callable[[str], int]",
    want: int = SCAN_AT_MOST,
) -> Owing:
    """Walk open visits oldest first from where the last walk named `name` stopped, calling `visit(task_id)` (how many
    verdicts it owes) until `want` are owed or READ_AT_MOST visits are read, wrapping round once; the next walk goes on
    from there, once `keep_place` has saved it. So visits that owe nothing (not ready, already judged) never keep a
    newer one from being read. Reads only. `sql` selects (task id, entered_at, visit id) and ends in
    `(v.entered_at, v.id) > (?, ?) ORDER BY v.entered_at, v.id LIMIT ?`."""
    saved = conn.execute("SELECT value FROM registry_metadata WHERE key=?", (f"fair_scan:{name}",)).fetchone()
    start = cast("tuple[str, str]", tuple(json.loads(saved[0]))) if saved else ("", "")
    made = read = 0
    owing: list[str] = []
    cursor, last, lapped = start, start, start == ("", "")
    while made < want and read < READ_AT_MOST:
        rows = [(str(r[0]), (str(r[1]), str(r[2]))) for r in conn.execute(sql, (*args, *cursor, PAGE)).fetchall()]
        if lapped and start != ("", ""):
            rows = [r for r in rows if r[1] <= start]
        if not rows:
            if lapped:
                last = ("", "")
                break
            lapped, cursor = True, ("", "")
            continue
        for task_id, place in rows:
            read += 1
            last = place
            found = visit(task_id)
            if found:
                owing.append(task_id)
            made += found
            if made >= want or read >= READ_AT_MOST:
                break
        cursor = last
    return Owing(owing, last if last != start else None)


def keep_place(conn: "sqlite3.Connection", name: str, owing: Owing) -> None:
    """Save where the next walk named `name` starts."""
    if owing.place is not None:
        conn.execute(
            "INSERT INTO registry_metadata (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (f"fair_scan:{name}", json.dumps(list(owing.place))),
        )


# Walk open visits in (entered_at, id) order from the cursor through visits_open_entered and stop at a full page, so
# the writer's work follows the page, not the number of open tasks, the hub's history or its pipelines. Each visit is
# probed through the requirement indexes for a live check on its stage or on itself.
CHECK_TASKS_SQL = (
    "SELECT v.task_id, v.entered_at, v.id FROM visits v INDEXED BY visits_open_entered "
    "JOIN tasks t ON t.id = v.task_id WHERE v.left_at IS NULL AND (v.entered_at, v.id) > (?, ?) "
    "AND t.status = 'open' AND (EXISTS (SELECT 1 FROM requirements s WHERE s.stage_id = v.stage_id "
    "AND s.kind = 'check' AND s.withdrawn_at IS NULL) "
    "OR EXISTS (SELECT 1 FROM requirements r WHERE r.visit_id = v.id AND r.kind = 'check' AND r.withdrawn_at IS NULL)) "
    "ORDER BY v.entered_at, v.id LIMIT ?"
)


def _owe_checks(conn: "sqlite3.Connection", task_id: str, write: bool = True) -> int:
    """Owe each check of the task's open visit that is otherwise met and has no verdict for the task as it is now, or
    only count them (`write` off)."""
    from . import task_engine as E

    task = E.task(conn, task_id)
    if not task or task["status"] != "open" or not task.get("visit"):  # it moved on since the walk read it
        return 0
    made = 0
    for requirement in R.for_visit(conn, task["visit"]):
        if requirement["kind"] != "check":
            continue
        key = check_key(conn, task, requirement)
        if key is None:
            continue
        snapshot, digest, rule = key
        args = ("requirement", str(requirement["id"]), str(task["id"]), str(task["visit"]["id"]), digest, rule)
        if get(conn, *args) is None:
            if write:
                owe(conn, *args, snapshot)
            made += 1
    return made


def waiting(conn: "sqlite3.Connection") -> tuple[Owing, Owing]:
    """What open tasks wait on: the tasks with a check whose visit is otherwise met and has no verdict for the task as
    it is now, and the ready ones that may take a skip (stage_skips.waiting), each walked fairly (`fair`). Reads only:
    it goes over every open visit and builds the snapshot of each ready task, which no write should wait for."""
    from . import stage_skips

    # With no live check anywhere, no open visit can owe one: skip the walk over all of them.
    if conn.execute("SELECT 1 FROM requirements WHERE kind='check' AND withdrawn_at IS NULL LIMIT 1").fetchone():
        checks = fair(conn, "checks", CHECK_TASKS_SQL, (), lambda task_id: _owe_checks(conn, task_id, write=False))
    else:
        checks = Owing([])
    return checks, stage_skips.waiting(conn, SCAN_AT_MOST)


def scan(conn: "sqlite3.Connection", found: tuple[Owing, Owing] | None = None) -> int:
    """Owe what `waiting` found (looked for now when not given), each task judged again as it is in the caller's write.
    No model call. Returns how many were owed."""
    from . import stage_skips

    checks, skips = found if found is not None else waiting(conn)
    made = sum(_owe_checks(conn, task_id) for task_id in checks.tasks)
    made += sum(stage_skips.owe_ready(conn, task_id) for task_id in skips.tasks)
    keep_place(conn, "checks", checks)
    keep_place(conn, "skips", skips)
    return made


# ----------------------------------------------------------------------------- asking
def job_of(conn: "sqlite3.Connection", row: Row) -> tuple[Row, Row] | None:
    """What the decision model is asked for one pending verdict, checked again right before it is asked: (requirement,
    attachment) for judge_many, the attachment being the snapshot the verdict was owed for, as JSON, and the requirement
    carrying the `fingerprint` of the questions its key was owed under (pipeline_judges answers `moved` when they
    changed since). None when the row no longer stands for what the task waits on: the task left that visit, its
    subject is gone, a check's prerequisites are no longer met, a skip is now vetoed or its stage is no longer next, or
    the task, its question or how it is asked changed (another digest or rule hash)."""
    from . import pipeline_judges as PJ
    from . import stage_rules as SR
    from . import stage_skips as SS
    from . import task_engine as E

    task = E.task(conn, str(row["task_id"]))
    if not task or task["status"] != "open" or (task.get("visit") or {}).get("id") != row["visit_id"]:
        return None
    if row["subject_kind"] == "requirement":
        requirement = R.get(conn, str(row["subject_id"]))
        if not requirement or requirement.get("withdrawn_at") or requirement.get("kind") != "check":
            return None
        key = check_key(conn, task, requirement)
        if key is None or key[1] != row["snapshot_digest"]:
            return None
        name, question, params = R.name_of(requirement), rubric_of(requirement), None
    else:
        rule = SR.get(conn, str(row["subject_id"]))
        nxt: Row | None = E.plain_next(conn, task)
        if not rule or rule.get("status") != "active" or rule.get("retired_at") or rule.get("then") != SR.SKIP:
            return None
        if not nxt or nxt["id"] not in rule["stages"]:
            return None
        found = SS.assess(conn, task, nxt, rule)
        if found.state == SS.VETOED or found.digest != row["snapshot_digest"]:
            return None
        name, question = f"Skip this stage when: {rule['name']}", str(rule.get("jev") or "").strip()
        params = SS._params(rule)  # pyright: ignore[reportPrivateUsage]
    # Read once: the row's key is checked under the questions the model is then asked with, never a later read.
    printed = PJ.fingerprint(question)
    if rule_hash(question, params, printed) != row["rule_hash"]:
        return None
    snapshot: Row = json.loads(row["snapshot_json"] or "{}")
    asked, attachment = ask(task, str(row["subject_id"]), name, question, snapshot, str(row["snapshot_digest"]))
    asked["fingerprint"] = printed
    return asked, attachment


def ask(task: Row, subject_id: str, name: str, question: str, snapshot: Row, digest: str) -> tuple[Row, Row]:
    """(requirement, attachment) for judge_many: the question, and the snapshot as JSON."""
    from . import task_snapshots as TS

    pipeline: Row = task.get("pipeline") or {}
    asked: Row = {
        "id": subject_id,
        "name": name,
        "rubric": question,
        "goal": pipeline.get("goal") or "",
        "pipeline_id": task.get("pipeline_id"),
    }
    attachment: Row = {
        "id": f"task:{task['id']}@{digest[:16]}",
        "source": f"task:{task['id']}",
        "digest": digest,
        "text": json.dumps(snapshot, indent=1, sort_keys=True, ensure_ascii=False),
        "truncated": False,
        "task_title": TS.fence("title", task.get("title")),  # as untrusted_content.title is
        "task_spec": "",
        "task_work_version": int(task.get("version") or 0),
        "work_version": int(task.get("version") or 0),
        "older_evidence_ok": True,
    }
    return asked, attachment


def failed_key(parts: object) -> str:
    """The wake key of a failure: its failed parts, sorted, joined."""
    listed = cast("list[object]", parts) if isinstance(parts, list) else []
    return ",".join(sorted({str(p) for p in listed}))


def _told(conn: "sqlite3.Connection", visit_id: str, requirement_id: str, key: str, kind: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM task_verdict_wakes WHERE visit_id=? AND requirement_id=? AND failed_key=? AND kind=?",
            (visit_id, requirement_id, key, kind),
        ).fetchone()
        is not None
    )


def _mark(conn: "sqlite3.Connection", row: Row, key: str, kind: str) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO task_verdict_wakes (visit_id, requirement_id, failed_key, kind, task_id, verdict_id, "
        "created_at) VALUES (?,?,?,?,?,?,?)",
        (row["visit_id"], row["subject_id"], key, kind, row["task_id"], row["id"], _h().now()),
    )


def nudge(conn: "sqlite3.Connection", row: Row) -> str:
    """After a verdict is given: a history line on the task, then the task moves on if that was what it waited for (a
    snooze its owner bot set on its own task ends for that, task_engine.move_on_past_own_snooze). A check that failed
    or is unsure wakes the owner once per (visit, requirement, failed parts), counted only when a wake is delivered: told
    while it is not the owner's turn (snoozed, waiting on a person) it is a quiet note under a key of its own, and the
    next such failure wakes them. A repeat or a pass is a quiet note (`_mark` kind `note`). Returns `wake`, `note` or ''
    (the task moved on, or is not on that visit)."""
    from . import task_engine as E

    task_id = str(row["task_id"])
    task = E.task(conn, task_id)
    if not task or task["status"] != "open" or (task.get("visit") or {}).get("id") != row["visit_id"]:
        return ""
    said = " ".join(str(row.get("reason") or "").split())
    E._event(  # pyright: ignore[reportPrivateUsage]
        conn,
        task_id,
        E.SYSTEM,
        "decision_check" if row["subject_kind"] == "requirement" else "skip_check",
        None,
        str(row["verdict"]),
        said or None,
        {row["subject_kind"]: row["subject_id"], "verdict": row["id"], "parts": json.loads(row["parts_json"] or "[]")},
    )
    if E.advance(conn, task_id) is not None:
        return ""
    if E.own_snooze(task) and E.move_on_past_own_snooze(conn, task_id, "The decision model answered"):
        return ""
    E.changed(conn, task_id, E.SYSTEM)
    if row["subject_kind"] != "requirement":
        return ""
    key = failed_key(json.loads(row["parts_json"] or "[]"))
    requirement = R.get(conn, str(row["subject_id"])) or {"kind": "check"}
    if row["verdict"] in ("fail", "unsure", "error") and not _told(
        conn, row["visit_id"], row["subject_id"], key, "wake"
    ):
        lead = {"fail": "found it not met", "unsure": "can't tell", "error": "couldn't check"}[str(row["verdict"])]
        line = f'The decision model {lead} on "{R.name_of(requirement)}"' + (f": {said}" if said else "")
        what = f"check:{row['subject_id']}:{hashlib.sha256(key.encode()).hexdigest()[:12]}"
        if E.owner_wakes_now(conn, task):
            if E.tell_owner(conn, task_id, line, what):
                _mark(conn, row, key, "wake")
                return "wake"
        else:
            E.tell_owner(conn, task_id, line, f"{what}:quiet:{row['id']}", wake=False)
    _mark(conn, row, key, "note")
    return "note"


def run(store: Any, now: str | None = None) -> int:
    """The Heartbeat's step: look for what open tasks wait on (`waiting`) and owe it (`scan`, one short write, none when
    there is nothing to save), read what is owed and still stands
    (`job_of`; a row that no longer does is retired), ask the decision model with no transaction held
    (pipeline_judges.judge_many: the Decide cap checked), then record each answer in its own short write, checked again
    against what the task waits on now, and nudge its task (`nudge`). Returns how many verdicts it gave."""
    from . import pipeline_judges as PJ

    H = _h()
    at = str(now or H.now())
    with store.read_transaction() as c:
        found = waiting(c)
    if any(owing.tasks or owing.place is not None for owing in found):
        with store.transaction() as c:
            scan(c, found)
    jobs: list[tuple[Row, Row, Row]] = []
    gone: list[str] = []
    with store.read() as c:
        for row in owed(c, at, BATCH):
            job = job_of(c, row)
            if job is None:
                gone.append(str(row["id"]))
                continue
            jobs.append((row, *job))
    if gone:
        with store.transaction() as c:
            for verdict_id in gone:
                retire(c, verdict_id)
    if not jobs:
        return 0
    results = PJ.judge_many(store, [(asked, attachment) for _row, asked, attachment in jobs])
    given = 0
    for (row, asked, _attachment), result in zip(jobs, results, strict=True):
        if result.get("moved"):
            continue  # asked under questions the row is not keyed by: the next beat retires it and owes it anew
        with store.transaction() as c:
            still = job_of(c, row)
            if still is None or still[0]["rubric"] != asked["rubric"]:
                retire(c, str(row["id"]))  # what it was asked changed during the call: never stored under it
                continue
            saved = record(c, str(row["id"]), result)
            if saved["verdict"] == "pending":
                continue
            given += 1
            nudge(c, saved)
    return given


def retire(conn: "sqlite3.Connection", verdict_id: str) -> None:
    """A pending verdict that no longer stands for what the task waits on is dropped, never asked or answered: what is
    owed now is owed under its own key on the next scan."""
    conn.execute("DELETE FROM task_verdicts WHERE id=? AND verdict='pending'", (verdict_id,))
