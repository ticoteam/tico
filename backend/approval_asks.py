# pyright: strict
"""A stage's Human approval, asked in a comment on the task's thread (docs/tasks.md, "Asks and OKs").

    sync(conn, row, waits) -> str | None           post the ask once the stage is ready for it
    heard(conn, message, room, actor)              a reply that may answer it: owed to the decision model
    run(store, now=None) -> int                    the Heartbeat's step: judge what is owed, then answer the OK
    undo(conn, actor, task_id, message_id) -> Row  the approver takes a counted reply back
    views(conn, ids, actor) -> {message id: view}  the line under each judged reply
    carded(conn, row, standings, requirement)      whether the OK is still a card in Needs you

A stage's people-only OK (`kind` ok, `who_oks` people_only: Human approval in the stage panel) is not a Needs you
card. Once the rest of the stage is met (`ready`: what is left is the decision model's check, judged after it, or
another person's approval), the bot that has the task, else Agent Ops (person_asks.author), @mentions the person it
falls to (waiting_on.person_for) on the task's thread: "ready for your approval", and what the stage moves on when.
Once a round: it asks again only after a send back is done again (answers.reopen_sent_back). The OK stays a card only
while no comment could be posted (no bot to write it).

A later post by that person, or a reply to the comment by any person who could answer the OK, is judged once by the
decision model (pipeline_judges, on its bar): does it approve, or send the work back? Approve answers the OK `ok`, a
send back answers it `no` with the reply as its notes, as the card did (task_calls.task_answer, in the replier's name),
and the task moves on or goes back to its owner. Unsure, or a call that failed TRIES times, changes nothing, and the
reply says so. No other comment is judged.

What a reply was judged is kept here, never as a message, so the snapshot a stage's Move on when… check is judged
against (backend/task_snapshots.py) does not change for it. The ask comment carries `refs.asks`, which the snapshot
leaves out.
"""

import hashlib
import json
import logging
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from . import hubdb_core
from . import person_asks
from . import task_requirements as R

if TYPE_CHECKING:
    import sqlite3

    from .waiting_on import Wait

Row = dict[str, Any]

_core: Any = hubdb_core
is_bot = _core.is_bot
is_human = _core.is_human

READY = "ready for your approval"
TRIES = 3  # failed calls before a reply is not counted
RETRY_S = (60, 300, 900)
BATCH = 5  # replies judged at most a beat: each is a model call
NOTES_MAX = 2000  # a send back's notes, from the reply
TEXT_MAX = 4000  # the reply as the decision model reads it
JUDGED = ("approve", "send_back", "unsure", "error")
QUESTION = (
    "A person was asked to approve this task's work before it leaves its stage, and wrote the reply below. Met: the "
    "reply approves the work, so it may move on (such as 'approved', 'looks good', 'ship it', 'yes'). Not met: the "
    "reply sends the work back or asks for a change before it can move on (such as 'no', 'fix the title first'). "
    "A reply that does neither, such as a question, a note or 'looking now', is neither: answer that you cannot tell."
)
COUNTED = {"approve": "Counted as approval", "send_back": "Sent back"}
NOT_COUNTED = "Not counted as approval yet"
TAKEN_BACK = "Taken back"
MOVED_ON = "The task already moved on: Undo does not move it back."
NOT_COUNTED_REPLY = "That reply was not counted"
EDITED = "Edited after it was posted: only words as first posted count, so post the answer again"

log = logging.getLogger(__name__)


def _h() -> Any:
    from . import hubdb

    return hubdb


def _rows(conn: "sqlite3.Connection", sql: str, args: tuple[Any, ...]) -> list[Row]:
    cursor = conn.execute(sql, args)
    names = [d[0] for d in cursor.description]
    return [dict(zip(names, found, strict=True)) for found in cursor.fetchall()]


def gate(requirement: Row) -> bool:
    """Whether a requirement is a stage's Human approval, as the stage panel adds it: a people-only OK of the stage with
    no words of its own. One added to a task, or one with its own question (which may show a page), stays a card."""
    return (
        requirement.get("kind") == "ok"
        and not requirement.get("visit_id")
        and not str(requirement.get("line") or "").strip()
        and R.people_only(requirement)
    )


def ready(standings: Sequence[R.Standing], requirement_id: str) -> bool:
    """Whether the OK waits on its person and nothing else of the stage is missing but what comes after it (a check,
    which the decision model judges once the rest is met) or another person's approval."""
    mine = next((s for s in standings if str(s.requirement["id"]) == requirement_id), None)
    if mine is None or mine.state != R.WAITING:
        return False
    for standing in standings:
        if standing.met or standing is mine:
            continue
        kind = standing.requirement.get("kind")
        if kind == "check":
            continue
        if kind in R.OK_KINDS and standing.state == R.WAITING and (standing.on is None or is_human(standing.on)):
            continue
        return False
    return True


def _round(conn: "sqlite3.Connection", requirement: Row, visit_id: str) -> str:
    """Which time the OK is asked on this visit: when it was asked again after a send back, '' the first time."""
    return R.given_at(conn, requirement, visit_id) or ""


def _asked(conn: "sqlite3.Connection", visit_id: str, requirement: Row) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM approval_asks WHERE visit_id=? AND requirement_id=? AND round=?",
            (visit_id, str(requirement["id"]), _round(conn, requirement, visit_id)),
        ).fetchone()
        is not None
    )


def carded(conn: "sqlite3.Connection", row: Row, standings: Sequence[R.Standing], requirement: Row) -> bool:
    """Whether a stage's Human approval is still a card in its person's Needs you: only while it is ready (`ready`)
    and no comment asks it, as when no bot could write one."""
    visit_id = str((row.get("visit") or {}).get("id") or "")
    return bool(visit_id) and ready(standings, str(requirement["id"])) and not _asked(conn, visit_id, requirement)


def _what(conn: "sqlite3.Connection", row: Row, requirement: Row) -> str:
    """One line on what is approved: the stage and its Move on when… text, or that it moves on once approved."""
    from .task_verdicts import rubric_of

    stage: Row = row.get("stage") or {}
    name = str(stage.get("name") or "This stage")
    check = next((r for r in R.on_stage(conn, str(row["stage_id"])) if r["kind"] == "check"), None)
    text = " ".join(rubric_of(check).replace("- ", " ").split()) if check else ""
    return f"{name}: {text}" if text else f"{name} moves on once you approve."


def sync(conn: "sqlite3.Connection", row: Row, waits: "Sequence[Wait]") -> str | None:
    """Post the ask of each Human approval of the task that is ready for it and not yet asked this round, to the person
    its wait names. `waits` (waiting_on.of) are what the caller read just now. Returns the last comment's id, or None.
    A person who may not read the task is never let in here: their wait asks someone to share it first."""
    from . import waiting_on as W

    visit: Row = row.get("visit") or {}
    if row.get("status") != "open" or not visit.get("id") or (row.get("stage") or {}).get("kind") != "work":
        return None
    asks = [w for w in waits if w.state == W.PERSON and w.ask and w.requirement_id and is_human(w.who) and not w.share]
    if not asks:
        return None
    standings = R.standings(conn, row)
    stage_oks = {str(s.requirement["id"]): s.requirement for s in standings if gate(s.requirement)}
    posted: str | None = None
    for wait in asks:
        requirement = stage_oks.get(str(wait.requirement_id))
        if requirement is None or not ready(standings, str(requirement["id"])):
            continue
        if _asked(conn, str(visit["id"]), requirement):
            continue
        posted = _post(conn, row, requirement, str(wait.who)) or posted
    return posted


def _post(conn: "sqlite3.Connection", row: Row, requirement: Row, person: str) -> str | None:
    """Write the ask: its row, then the comment. A refusal (they left, or may not read the task) writes nothing, and
    the OK stays a card in their Needs you (`carded`)."""
    from . import waiting_on as W

    H = _h()
    visit_id = str(row["visit"]["id"])
    owner = row.get("owner_id")
    asker = person_asks.author(conn, owner if is_bot(owner) else None, W.holder(conn, row))
    if not asker:
        log.warning("No bot here to ask for the approval on task %s; it stays in Needs you", row["id"])
        return None
    line, what = person_asks.shaped(READY, _what(conn, row, requirement))
    ask_id = H.new_id()
    conn.execute("SAVEPOINT approval_ask")
    try:
        # The row first: a write the comment sets off that reads the task again finds it asked already.
        conn.execute(
            "INSERT INTO approval_asks (id, task_id, visit_id, requirement_id, round, person_id, message_id, "
            "created_at) VALUES (?,?,?,?,?,?,'',?)",
            (
                ask_id,
                str(row["id"]),
                visit_id,
                str(requirement["id"]),
                _round(conn, requirement, visit_id),
                person,
                H.now(),
            ),
        )
        said = person_asks.mention(conn, asker, str(row["id"]), person, f"{line}\n\n{what}", let_in=False)
        conn.execute("UPDATE approval_asks SET message_id=? WHERE id=?", (str(said["id"]), ask_id))
    except H.Refused:
        conn.execute("ROLLBACK TO approval_ask")
        conn.execute("RELEASE approval_ask")
        return None
    except BaseException:
        conn.execute("ROLLBACK TO approval_ask")
        conn.execute("RELEASE approval_ask")
        raise
    conn.execute("RELEASE approval_ask")
    return str(said["id"])


def _waiting(conn: "sqlite3.Connection", visit_id: str, requirement_id: str) -> bool:
    """Whether the OK has no answer on this visit that settles it (an OK or a send back not taken back)."""
    return (R.newest_answers(conn, visit_id).get(requirement_id) or {}).get("answer") not in ("ok", "no")


def _live(conn: "sqlite3.Connection", ask: Row, requirement: Row) -> bool:
    """Whether the ask still stands for its OK: the OK a Human approval still (`gate`: not since given its own question,
    which makes it a card), not withdrawn, unanswered on the ask's visit, and not since given to someone else than the
    person asked (R.person_of: the one it waits on now)."""
    if requirement.get("withdrawn_at") or not gate(requirement):
        return False
    if not _waiting(conn, str(ask["visit_id"]), str(ask["requirement_id"])):
        return False
    who = R.person_of(conn, requirement, str(ask["visit_id"]))
    return not who or who == ask["person_id"]


def heard(conn: "sqlite3.Connection", message: Row, room: Row, actor: str) -> None:
    """A person posted on a task's thread: a post by the person a Human approval asked, after the ask, or their reply to
    the ask comment by another person who could answer it, is owed to the decision model while the OK still waits.
    Only a person's own words count: never the Assistant's, Agent Ops' or a token's in their name. The task is the one
    the message names (a chat several tasks share names each comment's), and a reply to an ask is about that ask's
    task: a comment on one task never answers another's approval."""
    H = _h()
    body = str(message.get("body") or "").strip()
    if not body or message.get("kind") != "say" or not H.by_own_hand(actor):
        return
    target = str(message.get("in_reply_to") or "")
    replied_task = _ask_task(conn, target) if target else None
    named = _task_of(message)
    if named and replied_task and named != replied_task:
        return
    task_id = named or replied_task or room.get("task_id")
    if not task_id:
        return
    found = _rows(
        conn,
        "SELECT a.*, coalesce((SELECT rowid FROM messages WHERE id=a.message_id) < "
        "(SELECT rowid FROM messages WHERE id=?), 0) AS before FROM approval_asks a "
        "JOIN visits v ON v.id = a.visit_id AND v.left_at IS NULL "
        "WHERE a.task_id=? AND a.message_id<>? ORDER BY a.rowid DESC",
        (str(message["id"]), str(task_id), str(message["id"])),
    )
    seen: set[str] = set()
    for ask in found:
        if ask["requirement_id"] in seen:
            continue  # only the newest round of each OK
        seen.add(ask["requirement_id"])
        if not ask["before"]:
            continue  # asked after the message was written (by a write it set off): it never saw that ask
        requirement = R.get(conn, str(ask["requirement_id"]))
        if not requirement or not _live(conn, ask, requirement):
            continue
        if target and target != ask["message_id"] and _is_ask(conn, str(task_id), target):
            continue  # a reply to an earlier ask answers the work as it was then, never the work now
        # The person it waits on answers by a post or a reply; once it waits on nobody named (it fell to the task's
        # person, waiting_on.person_for), anyone who could answer the OK may reply (task_calls.task_answer checks them).
        replied = target == ask["message_id"] and not R.person_of(conn, requirement, str(ask["visit_id"]))
        if actor != ask["person_id"] and not replied:
            continue
        now = H.now()
        conn.execute(
            "INSERT OR IGNORE INTO approval_replies (message_id, ask_id, task_id, by_id, due_at, created_at) "
            "VALUES (?,?,?,?,?,?)",
            (str(message["id"]), ask["id"], str(task_id), actor, now, now),
        )
        return


def _is_ask(conn: "sqlite3.Connection", task_id: str, message_id: str) -> bool:
    return (
        conn.execute("SELECT 1 FROM approval_asks WHERE task_id=? AND message_id=?", (task_id, message_id)).fetchone()
        is not None
    )


def _ask_task(conn: "sqlite3.Connection", message_id: str) -> str | None:
    """The task of the approval ask this message is, or None when it is no ask."""
    found = conn.execute("SELECT task_id FROM approval_asks WHERE message_id=?", (message_id,)).fetchone()
    return str(found[0]) if found else None


def _task_of(message: Row) -> str | None:
    """The task a message names in its refs (hubdb_message_refs.refs_task_id), or None."""
    from .hubdb_message_refs import refs_task_id

    refs: Any = message.get("refs")
    if isinstance(refs, str):
        try:
            refs = json.loads(refs)
        except ValueError:
            return None
    found = refs_task_id(refs)
    return str(found) if found else None


def _edited(conn: "sqlite3.Connection", message_id: str) -> bool:
    """Whether the reply was edited since it was heard: what the model read, or would read, is not what was posted."""
    found = conn.execute("SELECT edited_at FROM messages WHERE id=?", (message_id,)).fetchone()
    return bool(found and found[0])


def _stands(conn: "sqlite3.Connection", reply: Row) -> tuple[Row, Row, Row] | None:
    """(task, ask, message) while the reply can still answer its OK: the task open on the ask's visit, the OK there and
    unanswered, the reply not deleted. None otherwise."""
    from . import task_engine as E

    ask = next(iter(_rows(conn, "SELECT * FROM approval_asks WHERE id=?", (reply["ask_id"],))), None)
    task = E.task(conn, str(reply["task_id"])) if ask else None
    if not ask or not task or task["status"] != "open" or (task.get("visit") or {}).get("id") != ask["visit_id"]:
        return None
    requirement = R.get(conn, str(ask["requirement_id"]))
    if not requirement or not _live(conn, ask, requirement):
        return None
    if ask["round"] != _round(conn, requirement, str(ask["visit_id"])):
        return None  # asked again since: a reply to an earlier round never answers the work as it is now
    message = next(
        iter(_rows(conn, "SELECT id, body FROM messages WHERE id=? AND deleted_at IS NULL", (reply["message_id"],))),
        None,
    )
    return (task, ask, message) if message else None


def _job(task: Row, ask: Row, message: Row, asked_line: str) -> tuple[Row, Row]:
    """(requirement, attachment) for pipeline_judges.judge_many: the question, and what was asked and replied."""
    from . import task_snapshots as TS

    body = str(message.get("body") or "")
    said = body[:TEXT_MAX]
    text = json.dumps({"asked": asked_line, "reply": said}, ensure_ascii=False, indent=1)
    asked: Row = {
        "id": f"approval:{ask['requirement_id']}",
        "name": "Human approval",
        "rubric": QUESTION,
        "goal": "",
        "pipeline_id": task.get("pipeline_id"),
    }
    attachment: Row = {
        "id": f"message:{message['id']}",
        "source": f"message:{message['id']}",
        "digest": hashlib.sha256(text.encode()).hexdigest(),
        "text": text,
        "truncated": len(body) > TEXT_MAX,  # the judge stays unsure of words it was not all shown
        "task_title": TS.fence("title", task.get("title")),
        "task_spec": "",
        "task_work_version": int(task.get("version") or 0),
        "work_version": int(task.get("version") or 0),
        "older_evidence_ok": True,
    }
    return asked, attachment


def _asked_line(conn: "sqlite3.Connection", ask: Row) -> str:
    found = conn.execute("SELECT body FROM messages WHERE id=?", (ask["message_id"],)).fetchone()
    return " ".join(str(found[0] if found else READY).split())


def _settle(
    conn: "sqlite3.Connection", message_id: str, verdict: str, reason: str = "", answer_id: str | None = None
) -> None:
    settled = conn.execute(
        "UPDATE approval_replies SET verdict=?, reason=?, answer_id=?, due_at=NULL, judged_at=? "
        "WHERE message_id=? AND verdict='pending'",
        (verdict, reason, answer_id, _h().now(), message_id),
    ).rowcount
    if settled and verdict in JUDGED:
        _shown(conn, message_id)


def _shown(conn: "sqlite3.Connection", message_id: str) -> None:
    """Tell every open chat the reply's line changed: a `messages` update, which each viewer's stream sends with the
    line as that viewer reads it (events._messages), so the verdict and Undo show without a reload."""
    conn.execute(
        "INSERT INTO changes(topic,kind,subject_id,conversation_id,created_at) "
        "SELECT 'messages','update',id,conversation_id,? FROM messages WHERE id=?",
        (_h().now(), message_id),
    )


def _answer(conn: "sqlite3.Connection", reply: Row, task: Row, ask: Row, value: str, notes: str | None) -> str | None:
    """Answer the OK in the replier's name, as the card did; the answer's id, or None when it was refused."""
    from . import task_calls

    H = _h()
    conn.execute("SAVEPOINT approval_answer")
    try:
        answered = task_calls.task_answer(
            conn, str(reply["by_id"]), str(task["id"]), str(ask["requirement_id"]), value, notes
        )
    except H.Refused as refused:
        conn.execute("ROLLBACK TO approval_answer")
        conn.execute("RELEASE approval_answer")
        log.info("An approval reply on task %s was not counted: %s", task["id"], refused)
        return None
    except BaseException:
        conn.execute("ROLLBACK TO approval_answer")
        conn.execute("RELEASE approval_answer")
        raise
    conn.execute("RELEASE approval_answer")
    return str(answered.get("answer_id") or "") or None


def record(conn: "sqlite3.Connection", reply: Row, result: Row) -> str:
    """Record one judge's answer on an owed reply, checked again against what the task waits on now, and act on it:
    approve answers the OK `ok`, a send back answers it `no` with the reply as notes. A failed call counts a try and
    stays owed RETRY_S later, until TRIES. Returns the verdict written, '' when it stays owed."""
    H = _h()
    message_id = str(reply["message_id"])
    if _edited(conn, message_id):
        _settle(conn, message_id, "unsure", EDITED)
        return "unsure"
    stands = _stands(conn, reply)
    if stands is None:
        _settle(conn, message_id, "moot")
        return "moot"
    task, ask, message = stands
    cost = float(reply.get("cost_usd") or 0) + float(result.get("cost_usd") or 0)
    attempts = int(reply.get("attempts") or 0) + 1
    conn.execute("UPDATE approval_replies SET cost_usd=?, attempts=? WHERE message_id=?", (cost, attempts, message_id))
    if result.get("failed"):
        if attempts < TRIES:
            conn.execute(
                "UPDATE approval_replies SET due_at=?, reason=? WHERE message_id=?",
                (H.shift(H.now(), seconds=RETRY_S[attempts - 1]), str(result.get("reason") or ""), message_id),
            )
            return ""
        _settle(conn, message_id, "error", str(result.get("reason") or "The call failed"))
        return "error"
    said = str(result.get("verdict") or "")
    verdict = {"met": "approve", "not_met": "send_back"}.get(said, "unsure")
    answer_id = None
    if verdict == "approve":
        answer_id = _answer(conn, reply, task, ask, "ok", None)
    elif verdict == "send_back":
        answer_id = _answer(conn, reply, task, ask, "no", str(message["body"]).strip()[:NOTES_MAX])
    if verdict != "unsure" and answer_id is None:
        verdict = "unsure"  # refused: nothing changed, as for an unsure reply
    _settle(conn, message_id, verdict, str(result.get("reason") or ""), answer_id)
    return verdict


def run(store: Any, now: str | None = None) -> int:
    """The Heartbeat's step: read the replies owed and still standing (`_stands`; one that no longer does is moot), ask
    the decision model with no transaction held (pipeline_judges.judge_many: the Decide cap checked), then record each
    answer in its own short write (`record`). Returns how many replies were judged."""
    from . import pipeline_judges as PJ

    H = _h()
    at = str(now or H.now())
    jobs: list[tuple[Row, Row, Row]] = []
    gone: list[str] = []
    edited: list[str] = []
    with store.read() as c:
        owed = _rows(
            c,
            "SELECT * FROM approval_replies WHERE verdict='pending' AND (due_at IS NULL OR due_at<=?) "
            "ORDER BY created_at, message_id LIMIT ?",
            (at, BATCH),
        )
        for reply in owed:
            if _edited(c, str(reply["message_id"])):
                edited.append(str(reply["message_id"]))
                continue
            stands = _stands(c, reply)
            if stands is None:
                gone.append(str(reply["message_id"]))
                continue
            task, ask, message = stands
            jobs.append((reply, *_job(task, ask, message, _asked_line(c, ask))))
    if gone or edited:
        with store.transaction(notify=True) as c:
            for message_id in gone:
                _settle(c, message_id, "moot")
            for message_id in edited:
                _settle(c, message_id, "unsure", EDITED)
    if not jobs:
        return 0
    results = PJ.judge_many(store, [(asked, attachment) for _reply, asked, attachment in jobs])
    judged = 0
    for (reply, _asked, _attachment), result in zip(jobs, results, strict=True):
        with store.transaction(notify=True) as c:
            if record(c, reply, result):
                judged += 1
    return judged


def undo(conn: "sqlite3.Connection", actor: str, task_id: str, message_id: str) -> Row:
    """The person whose reply was counted takes it back: the OK waits on them again (answers.undo). When the task has
    left that stage since, nothing moves: it is refused with MOVED_ON."""
    from . import task_calls
    from . import task_engine as E
    from .store import Problem

    found = _rows(
        conn,
        "SELECT r.by_id, r.answer_id, a.undone_at, v.left_at FROM approval_replies r "
        "JOIN answers a ON a.id = r.answer_id JOIN visits v ON v.id = a.visit_id "
        "WHERE r.message_id=? AND r.task_id=? AND r.verdict IN ('approve', 'send_back')",
        (message_id, task_id),
    )
    if not found:
        raise Problem("not_found", NOT_COUNTED_REPLY, 404)
    reply = found[0]
    if reply["by_id"] != actor:
        raise Problem("forbidden", "Only whoever replied takes it back", 403)
    if reply["undone_at"]:
        return E.task(conn, task_id) or {}
    if reply["left_at"]:
        raise Problem("task_changed", MOVED_ON, 409)
    undone = task_calls.task_answer_undo(conn, actor, str(reply["answer_id"]))
    _shown(conn, message_id)
    return undone


def judged(conn: "sqlite3.Connection", message_ids: Sequence[str]) -> dict[str, Row]:
    """{message id: {state, line, by}} for each of these messages that is a judged reply to a Human approval:
    `approved` or `sent_back` (`undone` once taken back), else `not_counted`. A reply still owed, or one that could no
    longer answer, is left out. The same for every reader: `view_for` adds what is one reader's own."""
    out: dict[str, Row] = {}
    ids = [str(m) for m in message_ids]
    if not ids:
        return out
    for found in _rows(
        conn,
        "SELECT r.message_id, r.verdict, r.by_id, a.undone_at FROM approval_replies r "
        "LEFT JOIN answers a ON a.id = r.answer_id WHERE r.message_id IN (SELECT value FROM json_each(?)) "
        "AND r.verdict IN (?,?,?,?)",
        (json.dumps(ids), *JUDGED),
    ):
        verdict = str(found["verdict"])
        if verdict in COUNTED and found["undone_at"]:
            state, line = "undone", TAKEN_BACK
        elif verdict in COUNTED:
            state, line = ("approved" if verdict == "approve" else "sent_back"), COUNTED[verdict]
        else:
            state, line = "not_counted", NOT_COUNTED
        out[str(found["message_id"])] = {"state": state, "line": line, "by": str(found["by_id"])}
    return out


def view_for(found: Row, actor: object) -> Row:
    """One reader's line under a judged reply (`judged`): `can_undo` when `actor` wrote it and it still counts."""
    return {**found, "can_undo": found["by"] == actor and found["state"] in ("approved", "sent_back")}


def views(conn: "sqlite3.Connection", message_ids: Sequence[str], actor: object = None) -> dict[str, Row]:
    """{message id: {state, line, by, can_undo}} for each of these messages that is a judged reply (`judged`), as
    `actor` reads it (`view_for`)."""
    return {message_id: view_for(found, actor) for message_id, found in judged(conn, message_ids).items()}
