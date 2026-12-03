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
SCAN_AT_MOST = 50  # tasks the owing scan reads a beat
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


def rule_hash(question: str, params: Row | None = None) -> str:
    """The key for what the decision model is asked: the question, the settings it is read with, and how the model
    asks it now (pipeline_judges.fingerprint), so a verdict holds only under the question that gave it."""
    from . import pipeline_judges as PJ

    held = {"question": " ".join(question.split()), "params": params or {}, "questions": PJ.fingerprint(question)}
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
CHECK_TASKS_SQL = (
    "SELECT DISTINCT v.task_id FROM visits v JOIN tasks t ON t.id = v.task_id JOIN requirements r "
    "ON (r.stage_id = v.stage_id OR r.visit_id = v.id) WHERE v.left_at IS NULL AND t.status = 'open' "
    "AND r.kind = 'check' AND r.withdrawn_at IS NULL ORDER BY v.entered_at, v.id LIMIT ?"
)


def scan(conn: "sqlite3.Connection") -> int:
    """Owe what open tasks wait on: each check whose visit is otherwise met and has no verdict for the task as it is
    now, and each skip a ready task may take (stage_skips.owe). In the caller's write; no model call. Returns how many
    were owed."""
    from . import stage_skips
    from . import task_engine as E

    made = 0
    for (task_id,) in conn.execute(CHECK_TASKS_SQL, (SCAN_AT_MOST,)).fetchall():
        task = E.task(conn, str(task_id))
        if not task or not task.get("visit"):
            continue
        for requirement in R.for_visit(conn, task["visit"]):
            if requirement["kind"] != "check":
                continue
            key = check_key(conn, task, requirement)
            if key is None:
                continue
            snapshot, digest, rule = key
            args = ("requirement", str(requirement["id"]), str(task["id"]), str(task["visit"]["id"]), digest, rule)
            if get(conn, *args) is None:
                owe(conn, *args, snapshot)
                made += 1
    made += stage_skips.scan(conn, SCAN_AT_MOST)
    return made


# ----------------------------------------------------------------------------- asking
def job_of(conn: "sqlite3.Connection", row: Row) -> tuple[Row, Row] | None:
    """What the decision model is asked for one pending verdict: (requirement, attachment) for judge_many, the
    attachment being the snapshot the verdict was owed for, as JSON. None when its subject is gone."""
    from . import stage_rules as SR
    from . import task_engine as E

    task = E.task(conn, str(row["task_id"]))
    if not task:
        return None
    if row["subject_kind"] == "requirement":
        requirement = R.get(conn, str(row["subject_id"]))
        if not requirement or requirement.get("withdrawn_at"):
            return None
        name, question = R.name_of(requirement), rubric_of(requirement)
    else:
        rule = SR.get(conn, str(row["subject_id"]))
        if not rule or rule.get("retired_at") or rule.get("status") != "active":
            return None
        name, question = f"Skip this stage when: {rule['name']}", str(rule.get("jev") or "").strip()
    if not question:
        return None
    snapshot: Row = json.loads(row["snapshot_json"] or "{}")
    return ask(task, str(row["subject_id"]), name, question, snapshot, str(row["snapshot_digest"]))


def ask(task: Row, subject_id: str, name: str, question: str, snapshot: Row, digest: str) -> tuple[Row, Row]:
    """(requirement, attachment) for judge_many: the question, and the snapshot as JSON."""
    pipeline: Row = task.get("pipeline") or {}
    asked: Row = {
        "id": subject_id,
        "name": name,
        "rubric": question,
        "goal": pipeline.get("goal") or "",
        "pipeline_id": task.get("pipeline_id"),
    }
    untrusted: Row = snapshot.get("untrusted_content") or {}
    attachment: Row = {
        "id": f"task:{task['id']}@{digest[:16]}",
        "source": f"task:{task['id']}",
        "digest": digest,
        "text": json.dumps(snapshot, indent=1, sort_keys=True, ensure_ascii=False),
        "truncated": False,
        "task_title": str(untrusted.get("title") or ""),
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
    """After a verdict is given: a history line on the task, then the task moves on if that was what it waited for.
    A check that failed or is unsure wakes the owner once per (visit, requirement, failed parts); a repeat or a pass
    is a quiet note (`_mark` kind `note`). Returns `wake`, `note` or '' (the task moved on, or is not on that visit)."""
    from . import task_engine as E

    task = E.task(conn, str(row["task_id"]))
    if not task or task["status"] != "open" or (task.get("visit") or {}).get("id") != row["visit_id"]:
        return ""
    said = " ".join(str(row.get("reason") or "").split())
    E._event(  # pyright: ignore[reportPrivateUsage]
        conn,
        str(row["task_id"]),
        E.SYSTEM,
        "decision_check" if row["subject_kind"] == "requirement" else "skip_check",
        None,
        str(row["verdict"]),
        said or None,
        {row["subject_kind"]: row["subject_id"], "verdict": row["id"], "parts": json.loads(row["parts_json"] or "[]")},
    )
    if E.advance(conn, str(row["task_id"])) is not None:
        return ""
    E.changed(conn, str(row["task_id"]), E.SYSTEM)
    if row["subject_kind"] != "requirement":
        return ""
    key = failed_key(json.loads(row["parts_json"] or "[]"))
    requirement = R.get(conn, str(row["subject_id"])) or {"kind": "check"}
    if row["verdict"] in ("fail", "unsure", "error") and not _told(
        conn, row["visit_id"], row["subject_id"], key, "wake"
    ):
        lead = {"fail": "found it not met", "unsure": "can't tell", "error": "couldn't check"}[str(row["verdict"])]
        line = f'The decision model {lead} on "{R.name_of(requirement)}"' + (f": {said}" if said else "")
        digest = hashlib.sha256(key.encode()).hexdigest()[:12]
        sent = E.tell_owner(conn, str(row["task_id"]), line, f"check:{row['subject_id']}:{digest}")
        if sent:
            _mark(conn, row, key, "wake")
            return "wake"
    _mark(conn, row, key, "note")
    return "note"


def run(store: Any, now: str | None = None) -> int:
    """The Heartbeat's step: owe what open tasks wait on (`scan`, one short write), read what is owed, ask the decision
    model with no transaction held (pipeline_judges.judge_many: the Decide cap checked), then record each answer in its
    own short write and nudge its task (`nudge`). Returns how many verdicts it gave."""
    from . import pipeline_judges as PJ

    H = _h()
    at = str(now or H.now())
    with store.transaction() as c:
        scan(c)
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
                record(c, verdict_id, {"failed": True, "reason": "What this was asked about is gone"})
                c.execute("UPDATE task_verdicts SET verdict='error', due_at=NULL WHERE id=?", (verdict_id,))
    if not jobs:
        return 0
    results = PJ.judge_many(store, [(asked, attachment) for _row, asked, attachment in jobs])
    given = 0
    for (row, _asked, _attachment), result in zip(jobs, results, strict=True):
        if result.get("moved"):
            continue  # asked under questions the row is not keyed by: a new key is owed on the next scan
        with store.transaction() as c:
            saved = record(c, str(row["id"]), result)
            if saved["verdict"] == "pending":
                continue
            given += 1
            nudge(c, saved)
    return given
