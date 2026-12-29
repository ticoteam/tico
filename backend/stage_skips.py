# pyright: strict
"""Skip this stage when: a stage a task may pass over on its way forward, on the decision model's pass and Tico's own
checks (backend/stage_rules.py `then` = `skip`).

`resolve_next` is the one answer to "where does this task go next": the next main work stage, or the stage after it
when that one may be skipped. It reads only (no write, no model call), and the engine's move, its advance, the
never-stuck pass and every reader that shows "Moving to …" ask it, so none of them disagree.

A stage is skipped only when all of these hold (`assess`):

- it carries a live Skip this stage when rule, and may carry one (stage_rules.skip_problem: not the first stage, no
  on-enter action, no requirement nobody pushes past or only a person OKs);
- no move back took the right away in this cycle (`stage_skips` kind `revoked`, until Done or Closed clears it);
- for code work (a task with a linked PR, or a pipeline that queues PRs or asks GitHub), Tico's own checks pass before
  any model is asked: an open PR is linked, its labels and paths are read for its head (`fresh_for_head`), its paths
  are whole (`paths_truncated`) and touch no protected path (`protected_paths_touched`);
- the decision model passed the rule's question for the task exactly as it is now (backend/task_verdicts.py, keyed by
  the snapshot digest).

At most HOPS_AT_MOST stages are skipped in one move: the stage after a skipped one is entered, whatever its rules. A
missing or pending verdict never skips: the engine owes it (`owe`) and holds a ready task for it at most WAIT_S
(`holds`), then the task enters the stage as usual. A skip is recorded as a `stage_skips` row of kind `skipped` with
the PR heads it was taken at, never as a visit. Before a task enters a stage that queues PRs, every skip of the cycle is
checked again (`revalidate`): a new commit, a protected path or a cut-short path list since sends the task back to the
stage it skipped.
"""

import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, cast

from . import read_cache

if TYPE_CHECKING:
    import sqlite3

    from . import task_verdicts as TV

Row = dict[str, Any]

HOPS_AT_MOST = 1
WAIT_S = 600  # how long a ready task waits for its skip verdict before it enters the stage as usual
NONE, VETOED, PENDING, PASS, RUNS = "none", "vetoed", "pending", "pass", "runs"
RULES_SQL = (
    "SELECT * FROM stage_rules WHERE status='active' AND retired_at IS NULL AND then_do='skip' AND pipeline_id <> '' "
    "ORDER BY created_at, id"
)


def _h() -> Any:
    from . import hubdb

    return hubdb


def _E() -> Any:
    from . import task_engine

    return task_engine


def _rows(conn: "sqlite3.Connection", sql: str, args: tuple[Any, ...] = ()) -> list[Row]:
    cursor = conn.execute(sql, args)
    names = [d[0] for d in cursor.description]
    return [dict(zip(names, found, strict=True)) for found in cursor.fetchall()]


def skip_rules(conn: "sqlite3.Connection") -> list[Row]:
    """Every live Skip this stage when rule, as stage_rules.view reads it. Once a read snapshot."""
    from . import stage_rules as SR

    def work() -> list[Row]:
        if not SR.has_table(conn):
            return []
        return [SR.view(r) for r in _rows(conn, RULES_SQL)]

    return [dict(r) for r in read_cache.value(conn, ("stage_skip_rules",), work, shared=True)]


def rule_on(conn: "sqlite3.Connection", pipeline_id: str | None, stage_id: str | None) -> Row | None:
    """The live Skip this stage when rule on a stage, or None (also for no pipeline or stage: no rule names one)."""
    return next((r for r in skip_rules(conn) if r["pipeline_id"] == pipeline_id and stage_id in r["stages"]), None)


def _params(rule: Row) -> Row:
    found: Any = rule.get("then_params") or {}
    return cast(Row, found) if isinstance(found, dict) else {}


def code_work(conn: "sqlite3.Connection", row: Row) -> bool:
    """Whether the task is code work, whose skip Tico's own PR checks gate: it links a PR, or its pipeline queues PRs
    or asks GitHub of them."""
    from . import task_snapshots as TS
    from .item_sources import github as GS

    if TS.linked_prs(conn, str(row["id"])):
        return True
    pipeline_id = str(row.get("pipeline_id") or "")

    def work() -> bool:
        stages = _E().stages(conn, pipeline_id)
        if any(GS.queues_prs(s) for s in stages):
            return True
        found = conn.execute(
            "SELECT 1 FROM requirements r JOIN stages s ON s.id = r.stage_id WHERE s.pipeline_id=? "
            "AND r.source='github' AND r.withdrawn_at IS NULL LIMIT 1",
            (pipeline_id,),
        ).fetchone()
        return found is not None

    return bool(read_cache.value(conn, ("code_pipeline", pipeline_id), work, shared=True))


def revoked(conn: "sqlite3.Connection", task_id: str, stage_id: str) -> bool:
    """Whether a move back took away the task's right to skip this stage in this cycle."""
    return (
        conn.execute(
            "SELECT 1 FROM stage_skips WHERE task_id=? AND stage_id=? AND kind='revoked' AND cleared_at IS NULL",
            (task_id, stage_id),
        ).fetchone()
        is not None
    )


def snapshot_for(conn: "sqlite3.Connection", row: Row, rule: Row) -> tuple[Row, str]:
    """The task's snapshot as the rule reads it (its trusted reviewers, protected paths and repos), once a read
    snapshot."""
    from . import task_snapshots as TS

    params = _params(rule)
    visit: Row = row.get("visit") or {}
    key = ("skip_snapshot", row["id"], visit.get("id"), row.get("version"), rule["id"], rule.get("revision"))

    def work() -> tuple[Row, str]:
        return TS.build_snapshot(
            conn,
            row,
            allowed_actor_ids=params.get("trusted_reviewers") or (),
            protected_paths=params.get("protected_paths") or TS.DEFAULT_PROTECTED_PATHS,
            allowed_repos=params.get("repos"),
        )

    return read_cache.value(conn, key, work)


def security_for(conn: "sqlite3.Connection", row: Row, rule: Row | None) -> Row:
    """The four security fields over the task's PRs now, as `rule` reads them (task_snapshots.security)."""
    from . import task_snapshots as TS

    params = _params(rule or {})
    found, _shown = TS.security(
        conn,
        TS.open_prs(conn, str(row["id"])),
        allowed_actor_ids=params.get("trusted_reviewers") or (),
        protected_paths=params.get("protected_paths") or TS.DEFAULT_PROTECTED_PATHS,
        allowed_repos=params.get("repos"),
        now=_h().now(),
        linked=TS.linked_prs(conn, str(row["id"])),
    )
    return found


def code_veto(snapshot: Row) -> str:
    """Why Tico's own PR checks stop a code skip ('' when they pass): read before any model call."""
    security: Row = snapshot.get("security") or {}
    prs: list[Row] = list(snapshot.get("prs") or [])
    if not any(pr.get("state", "open") == "open" and pr.get("metadata_fetched", True) for pr in prs):
        return "No open pull request is linked"
    if security.get("protected_paths_touched"):
        return "A pull request touches a protected path"
    if security.get("paths_truncated"):
        return "Tico could not read every path a pull request changes"
    if not security.get("fresh_for_head"):
        return "Tico has not read the pull requests' labels and paths for their newest commit yet"
    return ""


@dataclass
class Assessment:
    """Where a task stands on skipping one stage: `state` NONE (no rule), VETOED (`reason` says why, no model asked),
    PENDING (owed or being asked), PASS (it skips) or RUNS (the model said no, or could not tell: it enters)."""

    stage: Row
    state: str
    rule: Row | None = None
    reason: str = ""
    digest: str = ""
    key: str = ""
    snapshot: Row = field(default_factory=lambda: {})
    verdict: Row | None = None


def assess(conn: "sqlite3.Connection", row: Row, stage: Row, rule: Row | None = None) -> Assessment:
    """Whether the task may skip `stage` now. Read only. `rule` is the stage's own (read when not given; a preview
    passes a draft)."""
    from . import stage_rules as SR
    from . import task_verdicts as TV

    rule = rule if rule is not None else rule_on(conn, row.get("pipeline_id"), stage.get("id"))
    if rule is None:
        return Assessment(stage, NONE)
    problem = SR.skip_problem(conn, str(row.get("pipeline_id") or ""), str(stage["id"]), str(rule.get("id") or ""))
    if problem:
        return Assessment(stage, VETOED, rule, problem)
    if revoked(conn, str(row["id"]), str(stage["id"])):
        return Assessment(stage, VETOED, rule, f"The task was sent back to {stage['name']} in this cycle")
    snapshot, digest = snapshot_for(conn, row, rule)
    if code_work(conn, row) or _params(rule).get("repos"):
        # A rule that names its repos is about PRs wherever it is: no PR in them is no skip.
        veto = code_veto(snapshot)
        if veto:
            return Assessment(stage, VETOED, rule, veto, digest, snapshot=snapshot)
    key = TV.rule_hash(str(rule.get("jev") or ""), _params(rule))
    visit: Row = row.get("visit") or {}
    found = (
        TV.get(conn, "stage_rule", str(rule["id"]), str(row["id"]), str(visit.get("id") or ""), digest, key)
        if rule.get("id")
        else None
    )
    state = PENDING if not found or found["verdict"] == "pending" else (PASS if found["verdict"] == "pass" else RUNS)
    said = " ".join(str((found or {}).get("reason") or "").split())
    return Assessment(stage, state, rule, said, digest, key, snapshot, found)


def _after(conn: "sqlite3.Connection", row: Row, stage: Row) -> Row | None:
    """The main work stage after `stage` in the task's pipeline, or Done after the last one."""
    E = _E()
    order: list[Row] = E.stages(conn, row["pipeline_id"])
    work: list[Row] = E.main_work(order)
    at = next((i for i, s in enumerate(work) if s["id"] == stage["id"]), None)
    if at is not None and at + 1 < len(work):
        return work[at + 1]
    return next((s for s in order if s["kind"] == "done"), None)


def resolve_next(conn: "sqlite3.Connection", row: Row) -> tuple[Row | None, list[Row]]:
    """(the stage the task goes to next, the stages it skips on the way): the next main work stage (task_engine
    `plain_next`), or the one after it when that one may be skipped (`assess` PASS). At most HOPS_AT_MOST. Each skip
    is {stage, rule, verdict_id, heads, digest, reason}. Read only: no write, no model call."""
    E = _E()
    target: Row | None = E.plain_next(conn, row)
    skips: list[Row] = []
    if not row.get("visit") or row.get("status") != "open":
        return target, skips
    for _ in range(HOPS_AT_MOST):
        if not target or target.get("kind") != "work":
            break
        found = assess(conn, row, target)
        if found.state != PASS or found.rule is None:
            break
        skips.append(
            {
                "stage": target,
                "rule": found.rule,
                "verdict_id": (found.verdict or {}).get("id"),
                "heads": heads_of(conn, row),
                "digest": found.digest,
                "reason": found.reason,
            }
        )
        target = _after(conn, row, target)
    return target, skips


def heads_of(conn: "sqlite3.Connection", row: Row) -> dict[str, str]:
    """{pr ref: head commit} of the task's open PRs, as a skip pins them."""
    from . import task_snapshots as TS

    return {
        f"{link['repo']}#{link['number']}": str(link["metadata"].get("head_sha") or "").lower()
        for link in TS.open_prs(conn, str(row["id"]))
    }


# ----------------------------------------------------------------------------- owing and holding (writes, no model)
def owe(conn: "sqlite3.Connection", row: Row, write: bool = True) -> Assessment | None:
    """For a task whose next stage carries a Skip this stage when no check in code stops: its verdict, owed (pending)
    when there is none for the task as it is now. In the caller's write (`write` off: only what it would owe);
    never asks the model. None when the next stage has no such rule."""
    from . import task_verdicts as TV

    nxt: Row | None = _E().plain_next(conn, row)
    if not nxt or nxt.get("kind") != "work" or not row.get("visit"):
        return None
    found = assess(conn, row, nxt)
    if found.state == NONE:
        return None
    if write and found.state == PENDING and found.rule is not None and found.verdict is None:
        TV.owe(
            conn,
            "stage_rule",
            str(found.rule["id"]),
            str(row["id"]),
            str(row["visit"]["id"]),
            found.digest,
            found.key,
            found.snapshot,
        )
    return found


def holds(conn: "sqlite3.Connection", row: Row, now: str | None = None) -> bool:
    """Whether a ready task waits for the decision model's answer on skipping its next stage: owed now (`owe`), and
    the first verdict owed on this visit for it is younger than WAIT_S. After that it enters the stage as usual."""
    found = owe(conn, row)
    if found is None or found.state != PENDING or found.rule is None:
        return False
    first = conn.execute(
        "SELECT MIN(created_at) FROM task_verdicts WHERE subject_kind='stage_rule' AND subject_id=? AND task_id=? "
        "AND visit_id=?",
        (found.rule["id"], row["id"], row["visit"]["id"]),
    ).fetchone()
    H = _h()
    return bool(first and first[0]) and str(now or H.now()) < str(H.shift(first[0], seconds=WAIT_S))


READY_SQL = (
    "SELECT t.id, v.entered_at, v.id FROM tasks t JOIN visits v ON v.task_id = t.id AND v.left_at IS NULL "
    "WHERE t.status='open' AND t.stage_id IN (SELECT value FROM json_each(?)) AND (v.entered_at, v.id) > (?, ?) "
    "ORDER BY v.entered_at, v.id LIMIT ?"
)


def owe_ready(conn: "sqlite3.Connection", task_id: str, write: bool = True) -> int:
    """Owe the skip verdict of one open task when it is ready (everything its stage asks is met), or only count it
    (`write` off). A snooze holds it, but the one its owner bot set on its own task does not: that ends once the stage
    is met (task_engine.move_on_past_own_snooze), and the verdict must be owed for it to go on."""
    from . import task_requirements as R

    E = _E()
    row = E.task(conn, task_id)
    if not row or row["status"] != "open" or (row.get("snooze") and not E.own_snooze(row)):
        return 0
    if R.unmet(conn, {**row, "snooze": None}):
        return 0
    found = owe(conn, row, write)
    return int(found is not None and found.state == PENDING and found.rule is not None and found.verdict is None)


def waiting(conn: "sqlite3.Connection", limit: int) -> "TV.Owing":
    """The ready tasks in the stage before a skip rule's that owe a skip verdict, walked fairly (task_verdicts.fair).
    Reads only."""
    from . import task_verdicts as TV

    E = _E()
    before: list[str] = []
    for rule in skip_rules(conn):
        work: list[Row] = E.main_work(E.stages(conn, str(rule["pipeline_id"])))
        ids = [str(s["id"]) for s in work]
        before += [ids[ids.index(s) - 1] for s in rule["stages"] if s in ids and ids.index(s) > 0]
    if not before:
        return TV.Owing([])
    stages = json.dumps(sorted(set(before)))
    return TV.fair(conn, "skips", READY_SQL, (stages,), lambda task_id: owe_ready(conn, task_id, write=False), limit)


# ----------------------------------------------------------------------------- what a move writes
def verified(conn: "sqlite3.Connection", row: Row, target: Row) -> list[Row]:
    """The skips a move of `row` to `target` by NEXT or the engine is allowed, checked again inside its write: the
    stages `resolve_next` skips when it lands on `target` now; [] when it lands elsewhere."""
    landed, skips = resolve_next(conn, row)
    return skips if landed is not None and landed["id"] == target["id"] else []


def skip_line(skip: Row) -> str:
    """One line saying which stage a skip passed over, under which rule, and the model's reason when it gave one."""
    stage, rule = skip["stage"], skip["rule"]
    return f"Skipped {stage['name']}: {rule['name']}" + (f". {skip['reason']}" if skip.get("reason") else "")


def record_skips(conn: "sqlite3.Connection", row: Row, skips: list[Row], by: str) -> None:
    """A `skipped` row and a history line for each stage the move passes over. Never a visit."""
    H = _h()
    E = _E()
    now = H.now()
    for skip in skips:
        stage, rule = skip["stage"], skip["rule"]
        line = skip_line(skip)
        conn.execute(
            "INSERT INTO stage_skips (id, task_id, stage_id, kind, rule_id, visit_id, verdict_id, heads_json, reason, "
            "by_actor, created_at) VALUES (?,?,?,'skipped',?,?,?,?,?,?,?)",
            (
                H.new_id(),
                row["id"],
                stage["id"],
                rule["id"],
                row["visit"]["id"],
                skip.get("verdict_id"),
                json.dumps(skip.get("heads") or {}, sort_keys=True),
                line,
                by,
                now,
            ),
        )
        E._event(conn, row["id"], by, "stage_skipped", stage["id"], None, line, {"rule": rule["id"]})


LAST_WORK_SQL = (
    "SELECT v.stage_id FROM visits v WHERE v.task_id=? AND v.stage_id IN (SELECT value FROM json_each(?)) "
    "ORDER BY v.entered_at DESC, v.rowid DESC LIMIT 1"
)


def _reached(conn: "sqlite3.Connection", row: Row, ids: list[str]) -> int:
    """How far along the main work stages a task off them (in a side stage) had gone: the last main work stage it was
    in, or a later one it skipped. -1 when none."""
    found = conn.execute(LAST_WORK_SQL, (row["id"], json.dumps(ids))).fetchone()
    places = [ids.index(str(found[0]))] if found else []
    places += [
        ids.index(str(r[0]))
        for r in conn.execute(
            "SELECT stage_id FROM stage_skips WHERE task_id=? AND kind='skipped' AND cleared_at IS NULL", (row["id"],)
        ).fetchall()
        if str(r[0]) in ids
    ]
    return max(places, default=-1)


def revoke(conn: "sqlite3.Connection", row: Row, target: Row, by: str, why: str) -> list[str]:
    """A move back from the task's stage to `target`: every main work stage from `target` up to the one it leaves may
    not be skipped again in this cycle, and a skip of one of them is over (it runs this time). From a side stage, it is
    up to the furthest main work stage the task had reached (`_reached`); a move from there to a later stage revokes
    nothing. Returns the stage ids revoked now."""
    H = _h()
    E = _E()
    work: list[Row] = E.main_work(E.stages(conn, row["pipeline_id"]))
    ids = [str(s["id"]) for s in work]
    if target["id"] not in ids:
        return []
    start = ids.index(target["id"])
    if row["stage_id"] in ids:
        end = ids.index(row["stage_id"])
    else:
        end = _reached(conn, row, ids)
        if end < start:
            return []
    now = H.now()
    made: list[str] = []
    for stage_id in ids[start : max(start, end) + 1]:
        # A stage it skipped and now goes back over is run this time: its skip is over.
        conn.execute(
            "UPDATE stage_skips SET cleared_at=? WHERE task_id=? AND stage_id=? AND kind='skipped' AND cleared_at IS NULL",
            (now, row["id"], stage_id),
        )
        if revoked(conn, str(row["id"]), stage_id):
            continue
        conn.execute(
            "INSERT INTO stage_skips (id, task_id, stage_id, kind, visit_id, reason, by_actor, created_at) "
            "VALUES (?,?,?,'revoked',?,?,?,?)",
            (H.new_id(), row["id"], stage_id, (row.get("visit") or {}).get("id"), why, by, now),
        )
        made.append(stage_id)
    return made


def clear(conn: "sqlite3.Connection", task_id: str, at: str) -> None:
    """The task is done or closed at `at` (the move's time, its visit's `left_at`): its cycle's skips and revokes are
    cleared, so a reopened task starts clean."""
    conn.execute("UPDATE stage_skips SET cleared_at=? WHERE task_id=? AND cleared_at IS NULL", (at, str(task_id)))


def unclear(conn: "sqlite3.Connection", task_id: str, at: str) -> None:
    """An Undo gave back the visit the close or Done at `at` ended: the skips and revokes that move cleared are its
    cycle's again, so a skip still holds only while its PR does (`revalidate`)."""
    conn.execute("UPDATE stage_skips SET cleared_at=NULL WHERE task_id=? AND cleared_at=?", (str(task_id), at))


def _judged_trusted(conn: "sqlite3.Connection", verdict_id: object) -> bool:
    """Whether the snapshot a skip's verdict was given on had every open PR approved by a trusted reviewer."""
    if not verdict_id:
        return False
    found = conn.execute("SELECT snapshot_json FROM task_verdicts WHERE id=?", (str(verdict_id),)).fetchone()
    snapshot: Any = json.loads(found[0] or "{}") if found else {}
    return bool(((snapshot or {}).get("security") or {}).get("trusted_reviewer"))


def revalidate(conn: "sqlite3.Connection", row: Row) -> tuple[Row, str] | None:
    """Before the task's PRs are queued: the earliest stage it skipped in this cycle whose skip no longer holds, with
    why: a PR's head moved since the skip or it is no longer open, a PR was linked since or is not read yet, its paths
    now touch a protected path or cannot all be read, its labels and paths are not read for its head now (a label
    change marks them stale until they are read again), or the trusted reviewer's label the verdict saw is gone. Labels
    read again on the same commit that still hold change nothing. None when every skip holds."""
    from . import stage_rules as SR
    from . import task_snapshots as TS

    E = _E()
    skipped = _rows(
        conn,
        "SELECT * FROM stage_skips WHERE task_id=? AND kind='skipped' AND cleared_at IS NULL ORDER BY created_at, id",
        (row["id"],),
    )
    if not skipped:
        return None
    work: list[Row] = E.main_work(E.stages(conn, row["pipeline_id"]))
    place = {str(s["id"]): i for i, s in enumerate(work)}
    now_heads = heads_of(conn, row)
    linked = bool(TS.linked_prs(conn, str(row["id"])))
    bad: list[tuple[int, Row, str]] = []
    for skip in skipped:
        if skip["stage_id"] not in place:
            continue
        pinned: dict[str, str] = json.loads(skip["heads_json"] or "{}")
        if not pinned and not linked:
            continue  # no PR then or now: nothing to have changed
        rule: Row = (SR.get(conn, str(skip["rule_id"])) if skip.get("rule_id") else None) or {}
        security = security_for(conn, row, rule)
        why = ""
        if any(now_heads.get(ref) != head for ref, head in pinned.items()):
            why = "a pull request has new commits since, or is no longer open"
        elif set(now_heads) - set(pinned):
            why = "a pull request was linked since"
        elif security["protected_paths_touched"] or security["paths_truncated"]:
            why = "a pull request now touches a protected path, or its paths cannot all be read"
        elif not security["fresh_for_head"]:
            why = "Tico has not read the pull requests' labels and paths for their newest commit since"
        elif _judged_trusted(conn, skip.get("verdict_id")) and not security["trusted_reviewer"]:
            why = "the trusted reviewer's label is gone"
        if why:
            bad.append((place[skip["stage_id"]], skip, why))
    if not bad:
        return None
    _at, skip, why = min(bad, key=lambda found: found[0])
    stage = work[place[skip["stage_id"]]]
    return stage, f"{stage['name']} was skipped, and {why}: it runs before the merge queue"


def pull_back(conn: "sqlite3.Connection", task_id: str) -> bool:
    """Before a `queue` action is owed for the task (on entering Merge, a delayed merge-order release, a PR's metadata
    coming in, a person's Queue again): a skip that no longer holds (`revalidate`) sends the task back to the stage it
    skipped, its skip over, and nothing is queued. True when it did."""
    E = _E()
    row: Row | None = E.task(conn, task_id)
    if not row or row.get("status") != "open":
        return False
    pulled = revalidate(conn, row)
    if pulled is None:
        return False
    revoke(conn, row, pulled[0], E.SYSTEM, pulled[1])
    E.move(conn, task_id, pulled[0]["id"], E.SYSTEM, pulled[1])
    return True
