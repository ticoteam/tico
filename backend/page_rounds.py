# pyright: strict
"""A page that comes back: its rounds, and what a bot says with each new version (spec "Decision view: a page that
comes back", #263).

- At attach (backend/task_pages.py), a bot may say what it changed (`changed`, up to CHANGED_MAX one-line bullets) and
  what it did with each point of the person's last send back (`answered`, up to ANSWERED_MAX entries, each
  "<point>: done|not done, <why>"), beside its short `note`. They are kept on the `page_attached` event's data. Tico
  never splits a person's note into points: the bot does.
- A note or line that repeats QUOTE_WORDS or more words in a row from the person's last send back is refused
  (`quoted_back`): say what was done with each point instead. No model call.
- `rounds` is the page's history on one task and requirement, oldest first: each version attached, when and by whom,
  what the bot said with it, Jev's verdict on it, and each person's answer to it (OK'd or sent back, with the note).
  The decision view draws its right side and its review history from it.

Every function takes the caller's open connection and never commits.
"""

import json
import re
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import sqlite3

Row = dict[str, Any]

CHANGED_MAX = 5
CHANGED_CHARS = 120
ANSWERED_MAX = 12
ANSWERED_CHARS = 300
NOTE_CHARS = 500
QUOTE_WORDS = 12
ANSWERED_FORM = '--answered takes "<point>: done|not done, <why>"'
QUOTED = "Don't quote their note back; say what you did with each point (--answered)"
# The point is everything before the last ": done," or ": not done,"; the why is what follows.
_ANSWERED = re.compile(r"^(?P<point>.+):\s*(?P<state>not done|done)\s*,\s*(?P<why>\S.*)$", re.IGNORECASE | re.DOTALL)
_WORD = re.compile(r"[\w']+")
# Jev's stored reason (pipeline_judges.reason_for) carries its probability: "(p 0.81)" or "(p 0.73, between 0.2 and
# 0.75)". The chip shows the reason without it.
_P_VALUE = re.compile(r"\s*\(p [0-9.]+(?:, between [0-9.]+ and [0-9.]+)?\)")


def parse_answered(entry: str) -> Row | None:
    """One `--answered` entry as {point, done, why}, or None when it is not "<point>: done|not done, <why>"."""
    found = _ANSWERED.match(" ".join(str(entry or "").split()))
    if not found or not found.group("point").strip():
        return None
    return {
        "point": found.group("point").strip(),
        "done": found.group("state").lower() == "done",
        "why": found.group("why").strip(),
    }


def said(note: str | None, changed: list[str] | None, answered: list[str] | None) -> tuple[Row, str | None]:
    """What a bot says with a new version, checked: ({note, changed, answered}, None), or ({}, the sentence it is
    refused with). Each part is optional; an older client sends none."""
    text = " ".join(str(note or "").split())
    if len(text) > NOTE_CHARS:
        return {}, f"A note on a page is at most {NOTE_CHARS} characters"
    lines = [" ".join(str(line).split()) for line in changed or []]
    lines = [line for line in lines if line]
    if len(lines) > CHANGED_MAX:
        return {}, f"--changed takes at most {CHANGED_MAX} lines; keep the {CHANGED_MAX} that matter most"
    if any("\n" in str(line) for line in changed or []) or any(len(line) > CHANGED_CHARS for line in lines):
        return {}, f"Each --changed line is one line of at most {CHANGED_CHARS} characters"
    entries = [str(entry) for entry in answered or [] if str(entry).strip()]
    if len(entries) > ANSWERED_MAX:
        return {}, f"--answered takes at most {ANSWERED_MAX} points"
    points: list[Row] = []
    for entry in entries:
        point = parse_answered(entry)
        if point is None or len(entry) > ANSWERED_CHARS:
            return {}, f"{ANSWERED_FORM}, at most {ANSWERED_CHARS} characters each. Not: {entry[:80]}"
        points.append(point)
    return {"note": text, "changed": lines, "answered": points}, None


def _words(text: str) -> list[str]:
    return [w.casefold() for w in _WORD.findall(text or "")]


def _shingles(words: list[str]) -> set[tuple[str, ...]]:
    return {tuple(words[i : i + QUOTE_WORDS]) for i in range(len(words) - QUOTE_WORDS + 1)}


def quoted_back(sent_back: str | None, parts: list[str]) -> bool:
    """Whether any part (a note, a changed line, an answered entry) repeats QUOTE_WORDS or more words in a row from
    the person's send-back note. Case and punctuation are ignored."""
    theirs = _shingles(_words(sent_back or ""))
    return bool(theirs) and any(_shingles(_words(part)) & theirs for part in parts)


def parts_of(saying: Row) -> list[str]:
    """Each piece of text a bot says with a version, for `quoted_back`."""
    answered: list[Row] = saying.get("answered") or []
    changed: list[str] = saying.get("changed") or []
    return [
        str(saying.get("note") or ""),
        *changed,
        *[f"{p['point']}: {p['why']}" for p in answered],
    ]


def last_sent_back(conn: "sqlite3.Connection", task_id: str, requirement_id: str) -> str | None:
    """The newest send-back note on this page requirement of the task, any visit, not undone."""
    from . import task_requirements

    found = task_requirements.last_sent_back(conn, requirement_id, task_id=task_id)
    return str(found["notes"]) if found and found["notes"] else None


def _rows(conn: "sqlite3.Connection", sql: str, args: tuple[Any, ...]) -> list[Row]:
    cursor = conn.execute(sql, args)
    names = [d[0] for d in cursor.description]
    return [dict(zip(names, found, strict=True)) for found in cursor.fetchall()]


def _jev(verdict: Row | None) -> Row:
    """Jev's verdict as the decision view draws it: no p-value, only the verdict and its reason."""
    if not verdict or verdict.get("verdict") is None:
        return {"verdict": None, "reason": ""}
    said_ = str(verdict["verdict"])
    reason = " ".join(str(verdict.get("last_error") if said_ == "failed" else verdict.get("reasons") or "").split())
    if said_ == "failed":
        reason = f"Decision model couldn't check this: {reason}" if reason else "Decision model couldn't check this"
    else:
        reason = _P_VALUE.sub("", reason, count=1)
    return {"verdict": said_, "reason": reason}


def rounds(conn: "sqlite3.Connection", task_id: str, requirement_id: str) -> list[Row]:
    """Each version of the page attached to this requirement of the task, oldest first: {file_id, version, at, by,
    replaced, note, changed, answered, jev: {verdict, reason}, answers: [{by, answer, note, at}]}. `answers` are the
    people's and bots' OKs (`ok`) and send backs (`no`) given while that version counted, not undone."""
    from . import page_verdicts as V
    from . import task_pages as P

    pages = _rows(
        conn,
        "SELECT p.* FROM requirement_pages p JOIN visits v ON v.id = p.visit_id WHERE v.task_id=? "
        "AND p.requirement_id=? ORDER BY p.created_at, p.id",
        (task_id, requirement_id),
    )
    if not pages:
        return []
    events = _rows(
        conn,
        "SELECT data, created_at FROM history_events WHERE subject_type='task' AND subject_id=? AND kind='page_attached' "
        "ORDER BY created_at, id",
        (task_id,),
    )
    saying: dict[tuple[str, int], list[tuple[str, Row]]] = {}  # each attach's words, oldest first
    for event in events:
        try:
            data: Row = json.loads(event["data"] or "{}")
        except ValueError:
            continue
        if data.get("requirement") == requirement_id and data.get("file_id"):
            key = (str(data["file_id"]), int(data.get("version") or 0))
            saying.setdefault(key, []).append((str(event["created_at"]), data))
    answers = _rows(
        conn,
        "SELECT a.id, a.requirement_id, a.by_id, a.answer, a.notes, a.page_version, a.created_at, a.visit_id FROM answers a "
        "JOIN visits v ON v.id = a.visit_id WHERE v.task_id=? AND a.requirement_id=? AND a.undone_at IS NULL "
        "AND a.answer IN ('ok', 'no') ORDER BY a.created_at, a.id",
        (task_id, requirement_id),
    )
    snapshots = {a["id"]: P.answer_pages(conn, task_id, a) for a in answers}
    # The same version attached again right after itself (a new commit to judge it against) is one round: from its
    # first attach, with its newest verdict. A version attached again after another version of the page is a new round.
    runs: list[tuple[str, Row]] = []
    newest: dict[str, int] = {}  # file id -> index of its newest run
    for page in pages:
        fid, version = str(page["file_id"]), int(page["version"])
        index = newest.get(fid)
        if index is not None and int(runs[index][1]["version"]) == version:
            runs[index] = (runs[index][0], page)
        else:
            newest[fid] = len(runs)
            runs.append((str(page["created_at"]), page))
    out: list[Row] = []
    for index, (start, page) in enumerate(runs):
        end = next((at for at, later in runs[index + 1 :] if later["file_id"] == page["file_id"]), None)
        version = int(page["version"])
        given = [
            {"by": a["by_id"], "answer": a["answer"], "note": a["notes"] or "", "at": a["created_at"]}
            for a in answers
            if snapshots[a["id"]].get(page["file_id"]) == version
            and str(a["created_at"]) >= start
            and (end is None or str(a["created_at"]) < end)
        ]
        # the words of this run's newest attach: a version attached again later is another run with its own
        said = [d for at, d in saying.get((str(page["file_id"]), version), []) if end is None or at < end]
        data = said[-1] if said else {}
        verdict = V.get(conn, page["file_id"], version, page.get("rubric_hash") or "")
        out.append(
            {
                "file_id": page["file_id"],
                "version": version,
                "at": page["created_at"],
                "by": page["attached_by_id"],
                "replaced": bool(page.get("replaced_at")),
                "note": str(data.get("note") or ""),
                "changed": list(data.get("changed") or []),
                "answered": list(data.get("answered") or []),
                "jev": _jev(verdict),
                "answers": given,
            }
        )
    return out


def notices(conn: "sqlite3.Connection", task_id: str, requirement_id: str) -> list[str]:
    """What the person's ask of this page says besides the send back and Jev, each one sentence, for the decision view
    to keep when it draws the rounds instead of the ask's line: new commits since an OK, a bot's read of them
    (`Standing.notices`), and a merge conflict their OK hands to the Builder (pr_conflicts, as Needs you adds it)."""
    from . import pr_conflicts
    from . import task_engine as E
    from . import task_requirements as R

    task = E.task(conn, task_id)
    if not task or task.get("status") != "open":
        return []
    standings = R.standings(conn, task)
    mine = next((s for s in standings if str(s.requirement.get("id")) == requirement_id), None)
    if mine is None or mine.met:
        return []
    out = list(mine.notices)
    held = next((s for s in standings if pr_conflicts.held(s)), None)
    if held is not None:
        out.append(pr_conflicts.ask_line(conn, held))
    return out
