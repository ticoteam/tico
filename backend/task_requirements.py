# pyright: strict
"""What a task needs before it leaves a stage (docs/dev/pipelines-v3.md, "The six requirement kinds").

A requirement sits on a stage (every task that visits it) or on one visit (this task, this time). Each kind answers one
question for a task's open visit: met, waiting on something named, or not met and why. A kind reads tables only. It never
calls GitHub, Jev or a computer, so a move and the never-stuck check can't be stalled by the outside. Kind `item` asks a
`condition` of the items a task links in a `source` (backend/item_sources: GitHub's PR open, Checks pass, PR merged and
In a release); the source's condition says where it stands.

What met a requirement is its newest answer on the visit that is not undone (`answers`):

- `done`: the owner said the stage's work is finished (owner_done).
- `ok`: the named person approved. `no`: they sent it back, with notes. `again`: the owner said done again after a
  send back, so it waits on the person again (answers.reopen_sent_back; older rows are a Look again).
- `give`: a stage's OK was given to another person, named in `notes`. It waits on them now.
- `pushed_past`: someone moved the task on without it, with the reason in `notes`. Any kind.

A requirement never waits on a person who left, was removed or cannot sign in (`active_person`): it waits on nobody named instead, and
`waiting_on` gives it to the person the task falls to.
"""

import json
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from . import read_cache

if TYPE_CHECKING:
    import sqlite3

Row = dict[str, Any]

MET, WAITING, NOT_MET = "met", "waiting", "not_met"
# What a requirement waits on when it is not a person or a task: `Standing.on` is `jev` for a page Jev has not judged,
# and the source's id (`github`) for an item whose metadata a source has yet to bring.
JEV = "jev"
KIND_NAMES = {
    "owner_done": "Owner says done",
    "ok": "OK from someone",
    "page": "A page",
    "item": "An item",
    "linked_done": "Linked work done",
    "related_input": "Related input",
    "check": "Decision model check",
}
# Kinds whose "Who OKs" switch means something. Elsewhere it reads as `none`.
OK_KINDS = ("ok", "page")
# Answers that steer an OK instead of meeting it: a send back, an ask again, a give. They mean that only on the kinds in
# STEERED. `again` is written only by the owner saying done after a send back (answers.reopen_sent_back); stored rows
# from the retired Look again read the same, so undoing one never reads as the answer that moved the task.
STEERS = ("no", "again", "give")
STEERED = ("ok", "page")


def steers(kind: str, value: object) -> bool:
    """Whether an answer of this value steers a requirement of this kind (send back, ask again, give) instead of
    meeting it."""
    return kind in STEERED and value in STEERS


def active_person(conn: "sqlite3.Connection", actor: object) -> bool:
    """Whether `actor` is a person who is still here and can act: `human:<id>` with a `humans` row, whose roster row is
    not marked as left (`hidden`, set by `access.leave`), nor dropped by the directory (`directory_left`), nor has
    sign-in turned off (`sign_in: false`, the People tab's switch). Remove deletes the `humans` row
    (`people_remove`). A bot, nobody, or anything else is not an active person."""
    text = str(actor or "")
    if not text.startswith("human:") or not text[len("human:") :]:
        return False
    if read_cache.cache(conn) is None:
        return conn.execute(ACTIVE_PEOPLE_SQL + " AND h.id=?", (text[len("human:") :],)).fetchone() is not None
    # In one snapshot every person is read once: a list asks this for each task's people.
    return text[len("human:") :] in read_cache.value(conn, ("active_people",), lambda: _active_ids(conn), shared=True)


# The people who are here and can act (`active_person`). The roster's people who cannot act are one list, built once
# per statement: a NOT EXISTS naming h.id walked the whole roster again for every person.
ACTIVE_PEOPLE_SQL = (
    "SELECT h.id FROM humans h WHERE h.id NOT IN (SELECT json_extract(p.value, '$.id') FROM registry_metadata m, "
    "json_each(CASE WHEN json_valid(m.value) THEN m.value ELSE '{}' END, '$.people') p "
    "WHERE m.key='people' AND json_extract(p.value, '$.id') IS NOT NULL "
    "AND (json_extract(p.value, '$.hidden') OR json_extract(p.value, '$.directory_left') "
    "OR json_extract(p.value, '$.sign_in') = 0))"
)


def _active_ids(conn: "sqlite3.Connection") -> frozenset[str]:
    return frozenset(str(found[0]) for found in conn.execute(ACTIVE_PEOPLE_SQL).fetchall())


@dataclass
class Standing:
    """Where one requirement stands for one visit. `on` is who or what it waits on: an actor, `jev`, a source, or a
    task id. `line` is one sentence: what is missing, or what met it. `about` is the task it filed whose title (and
    why it was closed) the line says, so a reader who may not open that task is not told them (waiting_on.unnamed).
    `fix` is where a person fixes what stops anyone meeting it (a link in the app, such as GitHub's "#/tools/github"
    while no GitHub App is installed): a bot that has it is Paused on that cause and nobody is woken until it goes."""

    requirement: Row
    state: str
    on: str | None = None
    line: str = ""
    about: str | None = None
    since: str | None = None  # when it was asked of whom it waits on, when that is later than the visit began
    fix: str | None = None
    # On a page a person is asked to OK: the sentences of `line` that say why they are asked again or what a bot read
    # since (new commits since an OK, a bot's read of them). The decision view shows them on their own when it draws the
    # page's rounds instead of the line (backend/page_rounds.py notices).
    notices: tuple[str, ...] = ()
    # A document approval whose decision-model check could not run (three tries): it reaches the person anyway, marked.
    unchecked: bool = False
    # Met by an approval: the page versions it was given on (`page:<id>@<version>`), a carried one's included.
    approved: tuple[str, ...] = ()

    @property
    def met(self) -> bool:
        return self.state == MET

    @property
    def name(self) -> str:
        return name_of(self.requirement)


def name_of(requirement: Row) -> str:
    """What a requirement is called on a task: its own line if it has one, else its condition's name (an item), else its
    kind's."""
    found = condition_of(requirement)
    named = found.name if found else KIND_NAMES.get(requirement["kind"])
    return (requirement.get("line") or "").strip() or named or requirement["kind"]


ENDS = (".", "!", "?", "…")


def verdict_and_rest(notes: object) -> tuple[str, str]:
    """A reviewer's notes as (its first line, everything after it), each on one line: the first is its verdict ("No
    blockers", "Blocks: …", "Unsure: …") when it wrote one, as the reviewer's skill asks (task #389)."""
    lines = [line.strip() for line in str(notes or "").strip().splitlines()]
    lines = [line for line in lines if line]
    if not lines:
        return "", ""
    return lines[0], " ".join(" ".join(lines[1:]).split())


def sentence(text: str) -> str:
    """`text` as one sentence: a period added only when it has no end mark of its own, inside a closing quote or
    bracket too, so a person's note that ends with one is never followed by a second ("criterion.." was)."""
    text = text.strip()
    if not text or text.rstrip("\"')]”’").endswith(ENDS):
        return text
    return f"{text}."


def sentences(*parts: str) -> str:
    """Sentences joined into one line, each ended once (`sentence`). Empty parts are left out."""
    return " ".join(sentence(part) for part in parts if part and part.strip())


def condition_of(requirement: Row) -> Any:
    """The source's condition an `item` requirement asks (item_sources.Condition), or None (another kind, or a source
    or condition that does not exist)."""
    if requirement.get("kind") != "item":
        return None
    from . import item_sources

    return item_sources.condition(requirement.get("source"), requirement.get("condition"))


def outside(on: object) -> bool:
    """Whether a requirement waits on something outside the company's people and tasks: Jev, or a source."""
    from . import item_sources

    return on == JEV or on in item_sources.SOURCES


def _rows(cursor: "sqlite3.Cursor") -> list[Row]:
    names = [d[0] for d in cursor.description]
    return [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]


_JSON = ("settings", "shows", "person_ids")  # a requirement's columns that hold JSON


def _loaded(row: Row) -> Row:
    for key in _JSON:
        value = row.get(key)
        if isinstance(value, str):
            try:
                row[key] = json.loads(value)
            except ValueError:
                row[key] = None
    row["settings"] = row.get("settings") or {}
    return row


def _own(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _own(found) for key, found in cast("Row", value).items()}
    if isinstance(value, list):
        return [_own(found) for found in cast("list[Any]", value)]
    return value


def _copied(row: Row) -> Row:
    """A caller's own copy of a stored row, its decoded JSON included (`_loaded`): every other value is plain."""
    out = dict(row)
    for key in _JSON:
        if out.get(key) is not None:
            out[key] = _own(out[key])
    return out


STAGE_SQL = (
    "SELECT * FROM requirements WHERE stage_id IN (%s) AND withdrawn_at IS NULL ORDER BY position, created_at, id"
)
VISIT_SQL = "SELECT * FROM requirements WHERE visit_id IN (%s) AND withdrawn_at IS NULL ORDER BY created_at, id"
ANSWERS_SQL = "SELECT * FROM answers WHERE visit_id IN (%s) AND undone_at IS NULL ORDER BY created_at, id"


def _by(conn: "sqlite3.Connection", sql: str, column: str, keys: list[str]) -> dict[str, list[Row]]:
    """{key: its rows} for `sql` over many keys, one statement however many (the keys go in as one JSON list).
    Requirements come `_loaded`, so a snapshot decodes each once."""
    out: dict[str, list[Row]] = {key: [] for key in keys}
    if keys:
        for row in _rows(conn.execute(sql % "SELECT value FROM json_each(?)", (json.dumps(keys),))):
            out[str(row[column])].append(row if sql is ANSWERS_SQL else _loaded(row))
    return out


def _cached(conn: "sqlite3.Connection", what: str, sql: str, column: str, key: str) -> list[Row]:
    """The rows of `sql` for one key, read once in a snapshot (or seeded by `prime`)."""
    found = read_cache.value(conn, (what, key), lambda: _by(conn, sql, column, [key])[key], shared=True)
    return [_copied(row) for row in found]


def prime(conn: "sqlite3.Connection", tasks: Iterable[Row], *, reviews: bool = False) -> None:
    """Read the requirements and answers of many tasks' open visits (`task_engine.task()` shapes) together, for the
    `standings` of each that follow in this snapshot: a list costs what one task does. `reviews`: `_prime_pages`."""
    values = read_cache.cache(conn)
    if values is None:
        return
    tasks = list(tasks)
    visits = [visit for visit in (task.get("visit") for task in tasks) if visit]
    from . import pr_conflicts

    pr_conflicts.prime(conn, [str(task["id"]) for task in tasks if task.get("visit")])
    for what, sql, column, keys in (
        ("requirements_on_stage", STAGE_SQL, "stage_id", {str(v["stage_id"]) for v in visits}),
        ("requirements_on_visit", VISIT_SQL, "visit_id", {str(v["id"]) for v in visits}),
        ("answers_on_visit", ANSWERS_SQL, "visit_id", {str(v["id"]) for v in visits}),
    ):
        unread = sorted(key for key in keys if (what, key) not in values)
        for key, rows in _by(conn, sql, column, unread).items():
            values.setdefault((what, key), rows)
    _prime_pages(conn, tasks, reviews=reviews)
    _prime_linked_done(conn, tasks)


def prime_stages(conn: "sqlite3.Connection", stage_ids: Iterable[str]) -> None:
    """Read the requirements of many stages together, for the `on_stage` reads that follow in this snapshot (a list of
    pipeline records). Nothing outside a snapshot."""
    values = read_cache.cache(conn)
    if values is None:
        return
    unread = sorted({str(s) for s in stage_ids if s and ("requirements_on_stage", str(s)) not in values})
    for key, rows in _by(conn, STAGE_SQL, "stage_id", unread).items():
        values.setdefault(("requirements_on_stage", key), rows)


def _prime_pages(conn: "sqlite3.Connection", tasks: list[Row], *, reviews: bool = False) -> None:
    """What a page requirement's standing (`_page`, `_one_page`) reads of each of these tasks, together: the pages
    attached on its open visit, Jev's verdict on each, its newest send back on the visit, the task's PRs and its visits
    (`_carried_ok`). A few statements however many pages, where each page read them one by one. `reviews`: also what
    the PRs' reviews covered (`prime_reviews`), of the tasks whose standing can read it."""
    from . import page_verdicts as V
    from . import task_pages as P
    from .item_sources import github as F

    values = read_cache.cache(conn)
    if values is None:
        return

    documents: dict[str, str | None] = {}
    loaded: dict[str, Row] = {}

    def page_ids(what: str, key: str) -> list[str]:
        # The rows `prime` just kept, read in place and never changed: copying each task's requirements costs more
        # here than the pages it finds.
        found = [r for r in values.get((what, key)) or () if r["kind"] == "page"]
        for r in found:
            if str(r["id"]) not in documents:
                loaded[str(r["id"])] = r
                documents[str(r["id"])] = document_of(r)
        return [str(r["id"]) for r in found]

    on_stage: dict[str, list[str]] = {}
    pairs: list[tuple[str, str]] = []
    paged: list[str] = []
    of_task: list[tuple[str, str, str]] = []  # (task, visit, requirement)
    approvals: list[tuple[str, str]] = []
    for task in tasks:
        visit = task.get("visit")
        if not visit:
            continue
        stage_id = str(visit["stage_id"])
        if stage_id not in on_stage:
            on_stage[stage_id] = page_ids("requirements_on_stage", stage_id)
        pages = on_stage[stage_id] + page_ids("requirements_on_visit", str(visit["id"]))
        if pages:
            pairs += [(str(visit["id"]), requirement_id) for requirement_id in pages]
            of_task += [(str(task["id"]), str(visit["id"]), requirement_id) for requirement_id in pages]
            paged.append(str(task["id"]))
            approvals += [(str(task["id"]), d) for d in (documents[r] for r in pages) if d]
    if not pairs:
        return
    P.prime_live_documents(conn, approvals)  # a document approval's live pages in its role (`_page`)
    found = P.prime_current(conn, pairs)
    judged = [(p, V.key_now(conn, p, loaded[str(p["requirement_id"])])) for p in found]
    V.prime(conn, [(str(p["file_id"]), int(p["version"]), key) for p, key in judged])
    _prime_previous(conn, judged, loaded)
    prime_sent_back(conn, pairs)
    cast("Any", F).prime_prs(conn, paged)
    if reviews:
        # `_new_heads` is asked only for a page someone OKs that is not a review (`_one_page`'s signoff), and reads the
        # reviews only when a linked PR has a commit.
        signoffs = {
            task_id
            for task_id, _, requirement_id in of_task
            if (named(loaded[requirement_id]) or people_only(loaded[requirement_id]))
            and not loaded[requirement_id]["settings"].get("at_head")
        }
        prime_reviews(conn, [task_id for task_id in signoffs if heads_now(conn, {"id": task_id})])
    # Only a page with none on this visit, that names who OKs it, looks back over the task's visits (`page_for`).
    looks_back = {
        task_id
        for task_id, visit_id, requirement_id in of_task
        if (named(loaded[requirement_id]) or people_only(loaded[requirement_id]))
        and not P.current(conn, visit_id, requirement_id)
    }
    unread = sorted({task_id for task_id in looks_back if (VISIT_TRAIL_SQL % "?", (task_id,)) not in values})
    trails: dict[tuple[str], list[Any]] = {(task_id,): [] for task_id in unread}
    for at in range(0, len(unread), 500):
        part = unread[at : at + 500]
        for row in conn.execute(VISIT_TRAIL_SQL % ",".join("?" * len(part)), part):
            trails[(str(row[4]),)].append(row)
    read_cache.prime_rows(conn, VISIT_TRAIL_SQL % "?", trails)


def on_stage(conn: "sqlite3.Connection", stage_id: str) -> list[Row]:
    """A stage's requirements, in order."""
    return _cached(conn, "requirements_on_stage", STAGE_SQL, "stage_id", stage_id)


def on_visit(conn: "sqlite3.Connection", visit_id: str) -> list[Row]:
    """The requirements added to one visit, oldest first."""
    return _cached(conn, "requirements_on_visit", VISIT_SQL, "visit_id", visit_id)


def for_visit(conn: "sqlite3.Connection", visit: Row) -> list[Row]:
    """Everything a task needs to leave its open visit: the stage's requirements, then the ones added to this visit."""
    return on_stage(conn, visit["stage_id"]) + on_visit(conn, visit["id"])


def get(conn: "sqlite3.Connection", requirement_id: str) -> Row | None:
    row: Row | None = read_cache.one_dict(conn, "SELECT * FROM requirements WHERE id=?", (requirement_id,))
    return _loaded(row) if row else None


def newest_answers(conn: "sqlite3.Connection", visit_id: str) -> dict[str, Row]:
    """{requirement id: its newest answer on this visit that is not undone}."""
    out: dict[str, Row] = {}
    for row in _cached(conn, "answers_on_visit", ANSWERS_SQL, "visit_id", visit_id):
        out[row["requirement_id"]] = row
    return out


def person_of(conn: "sqlite3.Connection", requirement: Row, visit_id: str) -> str | None:
    """Who a requirement waits on in one visit: the first of `people_of`. With nobody left, it is None, and the task's
    person takes it (`waiting_on.person_for`)."""
    found = people_of(conn, requirement, visit_id)
    return found[0] if found else None


def approvers(requirement: Row) -> tuple[str, ...]:
    """Everyone a requirement names to answer it: a page's `person_ids` when it lists several, else its one
    `person_id`, else nobody."""
    listed: object = requirement.get("person_ids")
    if isinstance(listed, str):
        try:
            listed = json.loads(listed)
        except ValueError:
            listed = None
    if requirement.get("kind") == "page" and isinstance(listed, list) and listed:
        return tuple(dict.fromkeys(str(found) for found in cast("list[object]", listed) if found))
    return (str(requirement["person_id"]),) if requirement.get("person_id") else ()


def shared(requirement: Row) -> bool:
    """Whether a page names a list of approvers (`person_ids`), several or, once all were taken off, none: the first
    answer of any of them settles it, and with none who can act it is the owner's or an Admin's
    (waiting_on.asked_of)."""
    return requirement.get("kind") == "page" and requirement.get("person_ids") is not None


def named(requirement: Row) -> bool:
    """Whether an OK or a page names who answers it: a person or bot, or a list of approvers (`shared`)."""
    return bool(requirement.get("person_id")) or shared(requirement)


def people_of(conn: "sqlite3.Connection", requirement: Row, visit_id: str) -> list[str]:
    """Everyone a requirement waits on in one visit, in the order it names them: the person it was last given to (a
    `give` answer that is not undone, on a kind a give steers), else each of its `approvers`, a person or a bot. A
    person who left, was removed or cannot sign in is skipped. A page naming several is answered by whichever of them answers first."""
    gives = (
        [
            row
            for row in _cached(conn, "answers_on_visit", ANSWERS_SQL, "visit_id", visit_id)
            if row["requirement_id"] == requirement["id"] and row["answer"] == "give"
        ]
        if requirement["kind"] in STEERED
        else []
    )
    given = gives[-1]["notes"] if gives else None  # the newest: answers are oldest first

    def acts(found: str) -> bool:
        return not found.startswith("human:") or active_person(conn, found)

    if given and acts(str(given)):
        return [str(given)]
    return [found for found in approvers(requirement) if acts(found)]


def given_at(conn: "sqlite3.Connection", requirement: Row, visit_id: str) -> str | None:
    """When an OK or a page was last given to someone, or asked again after a send back, on this visit, or None: from
    then it waits on whom it names. An ask added to the task keeps its give in its settings (answers.give_to); a stage's
    is its newest `give` or `again` answer (`people_of`, answers.reopen_sent_back)."""
    if requirement["kind"] not in STEERED:
        return None
    if requirement.get("visit_id"):
        raw: Any = requirement.get("settings")  # its JSON, or already read as a dict
        settings: Any = json.loads(raw) if isinstance(raw, str) and raw else raw or {}
        given: Any = settings.get("given_at")
        return str(given) if given else None
    gives = [
        str(row["created_at"])
        for row in _cached(conn, "answers_on_visit", ANSWERS_SQL, "visit_id", visit_id)
        if row["requirement_id"] == requirement["id"] and row["answer"] in ("give", "again")
    ]
    return gives[-1] if gives else None


_FILED = (
    "SELECT l.to_task_id AS id, COALESCE(t.title, 'A deleted task') AS title, "
    "COALESCE(t.status, 'closed') AS status, t.number, t.id IS NULL AS deleted, "
    "t.owner_id AS owner_id, t.conversation_id AS conversation_id, "
    "CASE WHEN t.id IS NULL THEN 'It was deleted' ELSE "
    "(SELECT v.why FROM visits v WHERE v.task_id = t.id AND v.how = 'closed' ORDER BY v.left_at DESC LIMIT 1) "
    "END AS why%s FROM links l LEFT JOIN tasks t ON t.id = l.to_task_id WHERE l.visit_id%s "
    "ORDER BY l.created_at, l.id"
)
FILED_SQL = _FILED % ("", "=?")
# Many visits' filed tasks: FILED_SQL's columns and order, then the visit each was filed on (dropped from the rows).
FILED_MANY_SQL = _FILED % (", l.visit_id AS filed_on", " IN (SELECT value FROM json_each(?))")


def _filed(conn: "sqlite3.Connection", visit_id: str) -> list[Row]:
    """The tasks filed during a visit, with how each stands. One that was deleted since counts as closed: it is not
    work that got done. A visit `prime` read is not read again in this snapshot."""
    values = read_cache.cache(conn)
    primed = values.get(("filed", str(visit_id))) if values is not None else None
    if primed is not None:
        return [dict(row) for row in primed]
    return _rows(conn.execute(FILED_SQL, (visit_id,)))


def _prime_linked_done(conn: "sqlite3.Connection", tasks: list[Row]) -> None:
    """What a linked_done requirement's standing (`_linked_done`) reads of each of these tasks, together: the tasks
    filed on its open visit and whether its stage is a Review stage (`_at_head_gate`). Two statements however many."""
    values = read_cache.cache(conn)
    if values is None:
        return

    def linked(what: str, key: str) -> bool:
        return any(r["kind"] == "linked_done" for r in values.get((what, key)) or ())

    visits: set[str] = set()
    stages: set[str] = set()
    for task in tasks:
        visit = task.get("visit")
        if not visit:
            continue
        if linked("requirements_on_stage", str(visit["stage_id"])) or linked("requirements_on_visit", str(visit["id"])):
            visits.add(str(visit["id"]))
            if task.get("stage_id") is not None:
                stages.add(str(task["stage_id"]))
    unread = sorted(v for v in visits if ("filed", v) not in values)
    if unread:
        found: dict[str, list[Row]] = {visit_id: [] for visit_id in unread}
        for row in _rows(conn.execute(FILED_MANY_SQL, (json.dumps(unread),))):
            found[str(row.pop("filed_on"))].append(row)
        for visit_id, rows in found.items():
            values.setdefault(("filed", visit_id), tuple(rows))
    unread_gates = sorted(s for s in stages if ("one", AT_HEAD_SQL, (s,)) not in values)
    if unread_gates:
        gated = {str(row[0]) for row in conn.execute(AT_HEAD_MANY_SQL, (json.dumps(unread_gates),))}
        read_cache.prime(
            conn, AT_HEAD_SQL, {(stage_id,): (1,) if stage_id in gated else None for stage_id in unread_gates}
        )


def _owner_done(conn: "sqlite3.Connection", task: Row, requirement: Row, answer: Row | None) -> Standing:
    if answer and answer["answer"] == "done":
        return Standing(requirement, MET, line="Done")
    return Standing(requirement, NOT_MET, task.get("owner_id"), requirement.get("line") or "Say when the work is done")


def _ok_authority_valid(conn: "sqlite3.Connection", requirement: Row, person: str | None, by: str) -> bool:
    """Whether `by` still has authority to satisfy this OK requirement under its current policy."""
    if not by:
        return False
    if person is not None:
        return by == person
    return str(by).startswith("human:")


def _ok(conn: "sqlite3.Connection", task: Row, requirement: Row, answer: Row | None) -> Standing:
    person = person_of(conn, requirement, task["visit"]["id"])
    what = requirement.get("line") or "OK"
    if (
        answer
        and answer["answer"] == "ok"
        and _ok_authority_valid(conn, requirement, person, str(answer.get("by_id") or ""))
    ):
        shows = tuple(str(r) for r in requirement.get("shows") or () if str(r).startswith(("page:", "file:")))
        return Standing(requirement, MET, line="OK'd", approved=shows)
    if answer and answer["answer"] == "no":
        notes = (answer.get("notes") or "").strip()
        return Standing(requirement, NOT_MET, task.get("owner_id"), f"Sent back: {notes}" if notes else "Sent back")
    return Standing(requirement, WAITING, person, what)


def _linked_done(conn: "sqlite3.Connection", task: Row, requirement: Row, answer: Row | None) -> Standing:
    filed = _filed(conn, task["visit"]["id"])
    if _at_head_gate(conn, task):
        return _second_review(conn, task, requirement, filed)
    if not filed:
        return Standing(requirement, NOT_MET, task.get("owner_id"), "No task filed yet")
    still_open = [f for f in filed if f["status"] == "open"]
    if still_open:
        first = still_open[0]
        return Standing(requirement, WAITING, first["id"], first.get("title") or "", first["id"])
    has_done = any(f["status"] == "done" for f in filed)
    # A finished retry can replace closed work, but a deleted task still needs the owner's attention.
    closed = [f for f in filed if f["status"] != "done" and (f["deleted"] or not has_done)]
    if closed:
        first = closed[0]
        why = (first.get("why") or "").strip()
        title = first.get("title") or "A filed task"
        line = f"{title} was closed: {why}" if why else f"{title} was closed"
        return Standing(requirement, NOT_MET, task.get("owner_id"), line, first["id"])
    return Standing(requirement, MET, line="Done")


# How a review request names the commit it reads: "<PR> at <commit>", where the PR is its GitHub link, owner/repo#N or
# #N. A commit is 7 to 40 hex characters with at least one digit, so an English word never reads as one.
_SHA = r"(?=[0-9a-f]*[0-9])[0-9a-f]{7,40}"
_PR_AT_RE = re.compile(
    r"(?:https://github\.com/(?P<url>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/|(?P<repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)?#)"
    rf"(?P<number>\d+)\s+(?:at|@)\s+(?:commit\s+)?(?P<sha>{_SHA})\b",
    re.IGNORECASE,
)
_BARE_SHA_RE = re.compile(rf"\b{_SHA}\b", re.IGNORECASE)


def requested_commits(text: str, refs: Iterable[str] = ()) -> dict[str, str]:
    """{pr_ref: commit} a review request names. `refs` are the PRs linked to the task under review: "#N at <commit>"
    names the one numbered N, and with exactly one PR linked a lone commit in the text names it. Anything else names
    nothing: no commit is ever guessed."""
    from .item_sources import github as F

    refs = list(refs)
    body = str(text or "")
    out: dict[str, str] = {}
    for m in _PR_AT_RE.finditer(body):
        number, sha = int(m["number"]), m["sha"].lower()
        repo = m["url"] or m["repo"]
        if repo:
            out[F.pr_ref(repo, number)] = sha
            continue
        same = [ref for ref in refs if ref.endswith(f"#{number}")]
        if len(same) == 1:
            out[same[0]] = sha
    if not out and len(refs) == 1:
        lone = {sha.lower() for sha in _BARE_SHA_RE.findall(body)}
        if len(lone) == 1:
            out[refs[0]] = lone.pop()
    return out


def _at_head_gate(conn: "sqlite3.Connection", task: Row) -> bool:
    """Whether the task's stage is a Review stage: its page is read at the newest commit (`at_head`). Its linked_done
    gate is the second review (`_second_review`), not any task filed on the visit."""
    return read_cache.one(conn, AT_HEAD_SQL, (task.get("stage_id"),)) is not None


_AT_HEAD = (
    "FROM requirements WHERE stage_id%s AND kind='page' AND withdrawn_at IS NULL "
    "AND json_extract(settings, '$.at_head')=1"
)
AT_HEAD_SQL = "SELECT 1 " + _AT_HEAD % "=?" + " LIMIT 1"
# The stages of many that are Review stages: the same test as AT_HEAD_SQL, one statement for all of them.
AT_HEAD_MANY_SQL = "SELECT DISTINCT stage_id " + _AT_HEAD % " IN (SELECT value FROM json_each(?))"


def _reviews(conn: "sqlite3.Connection", filed: list[Row]) -> list[Row]:
    """The filed tasks that are second reviews: subtasks filed with a review check model (`--role review`,
    backend/check_models.py), whoever owns them. A routing, repair or build task filed on the visit is none."""
    ids = [f["id"] for f in filed if not f["deleted"]]
    if not ids:
        return []
    marks = ",".join("?" * len(ids))
    review = {
        row[0]
        for row in conn.execute(
            f"SELECT task_id FROM task_check_models WHERE role='review' AND task_id IN ({marks})", ids
        ).fetchall()
    }
    return [f for f in filed if f["id"] in review]


def _named_commits(conn: "sqlite3.Connection", review: Row, refs: Iterable[str]) -> list[tuple[str, str]]:
    """(PR ref, commit) pairs the review was asked to read: those its request named when it was filed
    (check_models.record), then those named in a message about the review, whoever wrote it. Nothing else: a review
    that names no commit reads none, and the PR's head is never taken for it."""
    from .hubdb import MESSAGE_TASK_SQL

    named: list[tuple[str, str]] = []
    for (data,) in conn.execute(
        "SELECT data FROM history_events WHERE subject_type='task' AND subject_id=? AND kind='check_model' "
        "AND data IS NOT NULL ORDER BY created_at, id",
        (review["id"],),
    ).fetchall():
        requested = _json_object(data).get("requested")
        if isinstance(requested, dict):
            saved = cast("dict[str, object]", requested)
            named.extend((ref, str(sha).lower()) for ref, sha in saved.items() if sha)
    # Only messages about this review: a conversation several tasks share carries other tasks' PRs and commits too.
    # `+m.kind` keeps the kind index out: with no stats SQLite read every say in the company in date order to find the
    # review room's few (TIDY, Nov 19: 29,134 says, 19 ms a review, 11 a Needs you build) instead of the room's index.
    for (body,) in conn.execute(
        "SELECT m.body FROM messages m LEFT JOIN conversations cv ON cv.id = m.conversation_id "
        "WHERE m.conversation_id=? AND +m.kind='say' AND m.deleted_at IS NULL AND m.superseded_at IS NULL "
        f"AND {MESSAGE_TASK_SQL}=? ORDER BY m.created_at, m.id",
        (review["conversation_id"], review["id"]),
    ).fetchall():
        named.extend(requested_commits(str(body or ""), refs).items())
    return named


def _json_object(text: object) -> dict[str, Any]:
    try:
        value = json.loads(str(text))
    except ValueError:
        return {}
    return cast("dict[str, Any]", value) if isinstance(value, dict) else {}


def _names_heads(named: list[tuple[str, str]], heads: dict[str, str | None]) -> bool:
    """Whether the (PR ref, commit) pairs name the newest commit of every PR in `heads`. No PR linked: any review does."""
    return all(
        any(ref == name and head is not None and head.startswith(sha) for name, sha in named)
        for ref, head in heads.items()
    )


def _second_review(conn: "sqlite3.Connection", task: Row, requirement: Row, filed: list[Row]) -> Standing:
    """The Review stage's gate. Only a second review counts (`_reviews`), and only when it is Done and reads the newest
    commit of every PR linked to the task (no PR linked: Done is enough). A Done review of the newest commit meets it
    even while an older one is open; the gate waits only on an open review of the newest commit (or one naming no commit
    yet, which can still name one). A Done review that names no commit never meets it. Any other filed task, a review of an older commit, or an unread PR head leaves it not met."""
    from .item_sources import github as F

    reviews = _reviews(conn, filed)
    if not reviews:
        return Standing(requirement, NOT_MET, task.get("owner_id"), "No second review filed yet")
    heads = F.heads(conn, task["id"])
    if any(head is None for head in heads.values()):
        return Standing(requirement, NOT_MET, task.get("owner_id"), "The newest commit of a linked PR is not read yet")
    named = {f["id"]: _named_commits(conn, f, heads) for f in reviews}
    at_head = [f for f in reviews if _names_heads(named[f["id"]], heads)]
    if any(f["status"] == "done" for f in at_head):
        return Standing(requirement, MET, line="Done")
    waiting = [f for f in reviews if f["status"] == "open" and (f in at_head or not named[f["id"]])]
    if waiting:
        first = waiting[0]
        return Standing(requirement, WAITING, first["id"], first.get("title") or "", first["id"])
    unbound = [f for f in reviews if f["status"] == "done" and not named[f["id"]]]
    if unbound and heads:
        first = unbound[0]
        title = first.get("title") or "The second review"
        return Standing(
            requirement,
            NOT_MET,
            task.get("owner_id"),
            f"{title} names no commit it read: file a second review that says PR <link> at <commit>",
            first["id"],
        )
    stale = [f for f in reviews if f["status"] in ("open", "done")]
    if stale:
        first = stale[0]
        title = first.get("title") or "The second review"
        return Standing(
            requirement,
            NOT_MET,
            task.get("owner_id"),
            f"{title} did not read the newest commit: file a second review of it",
            first["id"],
        )
    first = reviews[0]
    why = (first.get("why") or "").strip()
    title = first.get("title") or "A second review"
    line = f"{title} was closed: {why}" if why else f"{title} was closed"
    return Standing(requirement, NOT_MET, task.get("owner_id"), line, first["id"])


def _verdict_key(conn: "sqlite3.Connection", page: Row, requirement: Row, visit_id: str) -> str:
    """The key `_page` reads a pin's verdict under. A pin of this visit: the check it is judged by now, so a verdict
    given under questions or scoring since changed holds nothing and the Jev step owes it a new one
    (page_verdicts.key_now, recheck). A pin carried from an earlier visit (brought back from Merge, `page_for`): the
    key it was last judged under (page_verdicts.judged_key), as that visit finished with it; the Jev step never judges
    a left visit again, so its key now would wait for ever."""
    from . import page_verdicts as V

    if str(page.get("visit_id") or visit_id) != str(visit_id):
        return V.judged_key(page)
    return V.key_now(conn, page, requirement)


# The five kinds the Product and Engineering pipelines bring. Each is its own function so each lands on its own:
# `_page` with backend/task_pages.py and Jev's verdicts (page_verdicts), the four GitHub kinds with backend/item_sources/github.py.
# The lines each one says are in docs/dev/pipelines-v3-build.md ("Standings of the Product and Engineering kinds").
# The key a pin was last owed a verdict under (page_verdicts.judged_key): where `recheck` moved it when its check changed,
# else its attach-time key. A replaced or left pin's verdict, and the Review a pin passed, are read under it.
JUDGED_KEY = "COALESCE(json_extract(p.judged_against, '$.judged_key'), p.rubric_hash)"
# A person already decided an earlier page of this requirement on this visit that Jev was unsure of or could not check.
ASKED_ONCE_SQL = (
    "SELECT 1 FROM requirement_pages p JOIN page_verdicts v ON v.file_id = p.file_id AND v.version = p.version "
    f"AND v.rubric_hash = {JUDGED_KEY} JOIN answers a ON a.visit_id = p.visit_id AND a.requirement_id = p.requirement_id "
    "AND a.page_version = p.version AND a.undone_at IS NULL AND a.created_at >= p.created_at "
    "WHERE p.visit_id=? AND p.requirement_id=? AND p.replaced_at IS NOT NULL AND v.verdict IN ('unsure', 'failed') "
    "AND a.answer IN ('ok', 'no') LIMIT 1"
)
# Jev was unsure of an earlier page of this requirement on this visit (one since replaced): the bot had its one round.
UNSURE_BEFORE_SQL = (
    "SELECT 1 FROM requirement_pages p JOIN page_verdicts v ON v.file_id = p.file_id AND v.version = p.version "
    f"AND v.rubric_hash = {JUDGED_KEY} WHERE p.visit_id=? AND p.requirement_id=? AND p.replaced_at IS NOT NULL "
    "AND v.verdict = 'unsure' LIMIT 1"
)
# Jev sent back an earlier page of this requirement on this visit (one since replaced): on a page a person OKs anyway,
# the owner had its one round, so the next send back is that person's to decide (`_page`).
NOT_MET_BEFORE_SQL = UNSURE_BEFORE_SQL.replace("v.verdict = 'unsure'", "v.verdict = 'not_met'")
# What Jev's unsure says to the pipeline's manager bot (`_unsure_to_bots`).
DECIDE = "Decide if it meets the check: OK it or send it back, and say why."


def decide_commands(task_id: str, requirement_id: str) -> str:
    """The two answers a bot asked to DECIDE gives, as commands: its decision is an answer on the requirement."""
    answer = f"tico task answer {task_id} {requirement_id}"
    return (
        f'Give it as an answer, not a move. OK it: {answer} ok -m "<why it meets the check>" --version N. '
        f'Send it back: {answer} no -m "<what to change>" --version N.'
    )


def asked_to_decide(standing: Standing, by: object) -> bool:
    """Whether this standing asks `by`, a bot, to decide a page Jev was unsure of (`_unsure_to_bots`)."""
    return standing.state == WAITING and bool(by) and standing.on == by and standing.line.startswith(DECIDE)


# What a bot does to get a page a person OKs looked at again, instead of an ask of its own (task_engine.people_page).
PAGE_OK_HINT = "Publish a new version of the page (or attach it); Tico asks the person."
DOCUMENT_OK_HINT = "Write the new version of the {document}; it is submitted for approval."


# A page `at_head` attached for an older commit of a linked PR than its newest one.
STALE_REVIEW = "New commits since the review"


def _previous_lookup(sql: str, visit_id: str, requirement: Row, file_id: str) -> tuple[str, tuple[str, ...]]:
    """A document's earlier decision-model round belongs to this page, never another page sharing the role."""
    args = (str(visit_id), str(requirement["id"]))
    if document_of(requirement):
        return sql.replace(" LIMIT 1", " AND p.file_id=? LIMIT 1"), (*args, str(file_id))
    return sql, args


def _previous_page(conn: "sqlite3.Connection", sql: str, visit_id: str, requirement: Row, file_id: str) -> bool:
    return read_cache.one(conn, *_previous_lookup(sql, visit_id, requirement, file_id)) is not None


def _prime_previous(conn: "sqlite3.Connection", judged: list[tuple[Row, str]], loaded: dict[str, Row]) -> None:
    """What `_previous_page` reads for each of these current pages (with the key its verdict is under), together: one
    statement for each of the two questions that some page's verdict makes `_one_page` ask, none when none does."""
    from . import page_verdicts as V

    asking: dict[str, list[tuple[Row, Row]]] = {}
    for page, key in judged:
        requirement = loaded[str(page["requirement_id"])]
        said = (V.get(conn, str(page["file_id"]), int(page["version"]), key) or {}).get("verdict")
        oks_anyway = named(requirement) or people_only(requirement)
        if said == "not_met" and oks_anyway and jev_gates(requirement):
            asking.setdefault(NOT_MET_BEFORE_SQL, []).append((page, requirement))
        elif said in ("unsure", "failed") and not oks_anyway:
            asking.setdefault(ASKED_ONCE_SQL, []).append((page, requirement))
    for sql, pages in asking.items():
        many = (
            sql.replace("SELECT 1 ", "SELECT p.visit_id, p.requirement_id, p.file_id ", 1)
            .replace("p.visit_id=? AND p.requirement_id=?", "p.visit_id IN (SELECT value FROM json_each(?))")
            .replace(" LIMIT 1", "")
        )
        visits = json.dumps(sorted({str(page["visit_id"]) for page, _ in pages}))
        earlier = {tuple(map(str, row)) for row in conn.execute(many, (visits,))}
        earlier |= {row[:2] for row in earlier}  # a requirement that is no document asks of any page
        for page, requirement in pages:
            one, args = _previous_lookup(sql, page["visit_id"], requirement, page["file_id"])
            read_cache.prime(conn, one, {args: (1,) if args in earlier else None})


def _page(conn: "sqlite3.Connection", task: Row, requirement: Row, answer: Row | None) -> Standing:
    """A document approval meets the check only when every submitted page version does."""
    from . import task_pages as P

    document = document_of(requirement)
    if not document:
        return _one_page(conn, task, requirement, answer)
    linked = P.live_documents(conn, task["id"], document)
    pages = P.current_pages(conn, task["visit"]["id"], requirement["id"])
    if linked and not pages:
        page, _ = page_for(conn, task, requirement)
        if page:
            pages = P.current_pages(conn, str(page["visit_id"]), requirement["id"])
    if not pages or linked.keys() != {str(p["file_id"]) for p in pages}:
        return Standing(requirement, NOT_MET, task.get("owner_id"), "No page attached")
    # A decision on a page several people approve is for the whole submission it was given on, an OK carried back
    # from Merge too: any page added, dropped or at a new version since asks every approver again.
    whole = {str(p["file_id"]): int(p["version"]) for p in pages} if shared(requirement) else None
    if whole is not None and answer:
        decided = (
            _newest_signoff(conn, task["visit"]["id"], requirement) if _reviews_new(requirement, answer) else answer
        )
        if not decided or P.answer_pages(conn, str(task["id"]), decided) != whole:
            answer = None
    results = [_one_page(conn, task, requirement, answer, page, whole) for page in pages]
    # Work owed to the writer or decision model comes before asking a person to decide the complete set.
    result = next((r for r in results if r.state == NOT_MET), None)
    result = result or next((r for r in results if r.on == JEV and not r.met), None)
    result = result or next((r for r in results if not r.met), results[0])
    result.notices = tuple(dict.fromkeys(n for r in results for n in r.notices))
    result.unchecked = any(r.unchecked for r in results)
    if result.met:
        result.approved = tuple(v for r in results for v in r.approved)
    if result.state == NOT_MET and len(pages) > 1 and result.line != STALE_REVIEW:
        result.line = sentences(result.line, _pages_read(task, document, pages, results))
    return result


# How a page one of several on a document approval is read: the approval waits on every one of them.
_PAGE_STATE = {MET: "passed", NOT_MET: "not met", WAITING: "waiting"}


def _pages_read(task: Row, document: str, pages: list[Row], results: list[Standing]) -> str:
    """The pages a document approval judged together, each with how it stands, and the command that takes one off: a
    page the decision model sent back keeps the approval not met beside a newer one it passed until it is unlinked
    (D-2273, Nov 19). Attaching a page with --req replaces the others (task_pages.attach); a page linked another way
    does not."""
    read = ", ".join(
        f"page:{p['file_id']}@{p['version']} {_PAGE_STATE.get(r.state, r.state)}"
        for p, r in zip(pages, results, strict=True)
    )
    drop = f"tico page unlink <file id> --task {task['id']} --as '{document}'"
    return f"Read {len(pages)} pages as {document}, all must pass: {read}. To drop one: {drop}"


def _one_page(
    conn: "sqlite3.Connection",
    task: Row,
    requirement: Row,
    answer: Row | None,
    submitted: Row | None = None,
    whole: dict[str, int] | None = None,
) -> Standing:
    """A page attached to this visit (task_pages), Jev's verdict on it (page_verdicts), then the named person's OK of that
    exact version when the requirement names one or is people only. An answer counts only for the page version it was given on,
    except a person's OK of an earlier version of the same page at the same commits (`_same_code_ok`), which stays.
    Jev's send back is the owner's turn; on a page a person OKs anyway, the next send back on the same visit is that
    person's to decide. Jev unsure, or unable to check, on a stage a bot holds goes straight to the pipeline's manager bot
    for one look per version (`_unsure_to_bots`); the page's own bot is not woken to rewrite. On a stage a person OKs,
    an unsure shows the person nothing from Jev. The manager looks even when it holds the stage itself. With no manager bot to look, a person decides once per visit: after a
    person decided one such page, the next one goes back to the owner, so a noisy rubric never fills a person's list. On a page a person OKs that is not a review (QA's), commits pushed after the reviews are a bot's to
    review before the person is asked (`_new_commits`). The person's OK is for the commits it was given at: new ones
    since keep it when they change the same lines, or once a bot read and OK'd them (`_after_ok`); and it comes back
    with the task from Merge (`page_for`)."""
    from . import page_verdicts as V
    from .item_sources import github as F

    visit_id = task["visit"]["id"]
    owner = task.get("owner_id")
    page, carried = page_for(conn, task, requirement)
    if carried and whole is not None:
        from . import task_pages as P

        if P.answer_pages(conn, str(task["id"]), carried) != whole:
            carried = None  # an OK of another submission than every page submitted now (`_page`)
    page = submitted or page
    if not page:
        return Standing(requirement, NOT_MET, owner, "No page attached")
    settings: Row = requirement.get("settings") or {}
    if settings.get("at_head") and json.loads(page["item_versions"] or "{}") != F.heads(conn, task["id"]):
        return Standing(requirement, NOT_MET, owner, STALE_REVIEW)
    signoff = bool(named(requirement) or people_only(requirement)) and not settings.get("at_head")
    if signoff and answer and _reviews_new(requirement, answer):
        answer = _newest_signoff(conn, visit_id, requirement)  # a bot's review of new commits is not the OK
    answer = answer or carried
    if answer and answer["answer"] == "ok":
        if shared(requirement):
            if not _still_approves(conn, task, requirement, str(answer["by_id"])):
                answer = None  # authority is read again now: an approver taken off the list no longer approves
        else:
            named_person = person_of(conn, requirement, visit_id)
            if named_person is not None and str(answer["by_id"]) != named_person:
                answer = None  # authority is read again now: a changed named approver requires the new approver's OK
            elif named_person is None and people_only(requirement) and not str(answer["by_id"]).startswith("human:"):
                answer = None
    if answer and document_of(requirement):
        from . import task_pages as P

        approved = P.answer_pages(conn, task["id"], answer)
        if approved.get(page["file_id"]) != page["version"]:
            answer = None
        elif answer.get("page_version") != page["version"]:
            answer = dict(answer, page_version=page["version"])
    if answer and (answer.get("page_version") != page["version"] or answer["created_at"] < page["created_at"]):
        # Given on an earlier page. A person's OK of an earlier version of this same page, at the commits the PRs are
        # at now, stays: publishing the page again changed no code (Nov 13, #3584: Chris was asked again for nothing).
        # Only on the visit where it was given: an OK brought back from Merge is the Merge return's to judge.
        if signoff and answer is not carried and _same_code_ok(conn, task, requirement, answer, page):
            name, was = _name(conn, answer["by_id"]), answer["page_version"]
            return Standing(
                requirement,
                MET,
                line=f"OK'd by {name} on version {was}; no new commits since",
                approved=(f"page:{page['file_id']}@{was}",),
            )
        answer = None
    if signoff and carried and answer is carried and (held := _queued_as_is(conn, task, requirement)):
        return held  # back from Merge at the commits the queue just ran: the OK waits for a fix (task #344)
    lapsed, lapsed_by, lapsed_ok, since_ok = "", None, None, None
    if signoff and answer and answer["answer"] == "ok" and _moved_since(conn, task, answer):
        # The OK was for the commits the person was shown. New ones that change the same lines keep it; others keep it
        # once a bot read them and OK'd them (`_after_ok`). Otherwise it lapses: the same person is asked again.
        kept, since_ok = _after_ok(conn, task, requirement, answer)
        if kept:
            if kept.met:
                kept.approved = (f"page:{page['file_id']}@{page['version']}",)
            return kept
        lapsed_by, lapsed_ok = str(answer["by_id"]), answer
        answer, lapsed = None, sentence(f"New commits since {_name(conn, lapsed_by)}'s OK") + " "
        if carried:
            # Back from Merge with no page of its own: the Builder fixes what was sent back and attaches the page again.
            back = since_ok[-1] if since_ok and since_ok[-1]["answer"] == "no" else None
            said = " ".join(str((back or {}).get("notes") or "").split())
            line = f"{_name(conn, back['by_id'])} sent back the new commits: {said}" if back else lapsed.strip()
            return Standing(requirement, NOT_MET, owner, sentences(line, ATTACH_AGAIN))
    if answer and answer["answer"] == "ok":
        return Standing(requirement, MET, line="OK'd", approved=(f"page:{page['file_id']}@{page['version']}",))
    if answer and answer["answer"] == "no":
        notes = (answer.get("notes") or "").strip()
        line = f"Sent back: {notes}" if notes else "Sent back"
        if named(requirement) or people_only(requirement):
            document = document_of(requirement)
            line = sentences(line, DOCUMENT_OK_HINT.format(document=document) if document else PAGE_OK_HINT)
        return Standing(requirement, NOT_MET, owner, line)
    verdict = V.get(conn, page["file_id"], page["version"], _verdict_key(conn, page, requirement, visit_id))
    said = (verdict or {}).get("verdict")
    reasons = " ".join(str((verdict or {}).get("reasons") or "").split())
    if said is None:
        return Standing(requirement, WAITING, JEV, "Decision model is checking")
    oks_anyway = bool(named(requirement) or people_only(requirement))
    # Jev's verdict on a spec predicts nothing a person decides (task #351: specs it passed were sent back 49% of the
    # time, those it was unsure of 36%), so on a Spec page it never gates: a missing part goes to the person as its line.
    gates = jev_gates(requirement)
    if (
        said == "not_met"
        and gates
        and not (oks_anyway and _previous_page(conn, NOT_MET_BEFORE_SQL, visit_id, requirement, page["file_id"]))
    ):
        return Standing(
            requirement,
            NOT_MET,
            owner,
            f"Decision model sent it back: {reasons}" if reasons else "Decision model sent it back",
        )
    # This version was asked of someone once Jev had looked: its wait counts from then, not from the stage's start.
    asked = max(str(page["created_at"]), str((verdict or {}).get("updated_at") or ""))
    first = ""
    if signoff:
        # Commits pushed after the reviews are a bot's to review before the person is asked (`_new_commits`).
        held, first = _new_commits(conn, task, requirement, asked, since_ok)
        if held:
            return held
    person = person_of(conn, requirement, visit_id)
    back = _sent_back(conn, visit_id, requirement["id"]) if oks_anyway else None
    if back and not named(requirement):
        person = person or str(back["by_id"])  # the person who sent it back is asked again, by Tico, not by the bot
    if lapsed_by and not named(requirement) and lapsed_by.startswith("human:"):
        person = person or (lapsed_by if active_person(conn, lapsed_by) else None)
    if lapsed_ok:
        lapsed = sentence(_since_ok(conn, task, lapsed_ok, person)) + " "
    # Why a person is asked again (new commits, a bot's read of them) is a notice beside the approval, never pasted into
    # its row: the row is the document's name (or the requirement's), and the version line says which version.
    notices = tuple(part.strip() for part in (lapsed, first) if part.strip())
    if said == "not_met":
        # A page a person OKs anyway that Jev sent back before on this visit: the owner had its round, so the person
        # decides with Jev's reason, as on an unsure (Initech, Nov 11: a page Jev could never pass left only a push-past).
        # A Spec page Jev never gates: the person sees the part that is missing.
        said_why = f"Decision model: {reasons}" if reasons else "Decision model: a part is missing"
        if gates:
            said_why = (
                f"Decision model sent it back again: {reasons}" if reasons else "Decision model sent it back again"
            )
        # The decision model only advises the person: what it found is a notice beside the approval, the row its name.
        return Standing(
            requirement, WAITING, person, approval_line(requirement), since=asked, notices=(*notices, said_why)
        )
    if said in ("unsure", "failed"):
        # A failed verdict's reason is why the calls failed (last_error): it was Jev, not the page.
        failure = " ".join(str((verdict or {}).get("last_error") or "").split())
        line = (
            (f"Decision model couldn't check this: {failure}" if failure else "Decision model couldn't check this")
            if said == "failed"
            else (f"Decision model is unsure: {reasons}" if reasons else "Decision model is unsure")
        )
        if oks_anyway:
            # A person OKs this page whatever Jev says: they are asked at once, every version. A bot round trip adds
            # nothing (Acme, Nov 11: after a send back, v2 went to nobody and the Builder improvised asks). Jev's can't
            # tell names nothing to fix and predicts nothing they decide (task #351: people OK'd 41 of 45 QA pages it
            # was unsure of), so they see nothing from Jev, as when every part is there.
            return Standing(
                requirement,
                WAITING,
                person,
                approval_line(requirement),
                since=asked,
                notices=notices,
                unchecked=said == "failed",
            )
        routed = _unsure_to_bots(conn, task, requirement, line)
        if routed:
            routed.since = asked if routed.state == WAITING else None
            return routed
        if _previous_page(conn, ASKED_ONCE_SQL, visit_id, requirement, page["file_id"]):
            return Standing(requirement, NOT_MET, owner, line)
        return Standing(requirement, WAITING, person, line, since=asked)
    if oks_anyway:
        # A people-only page that names nobody (or whose person left) is any person's: Jev passing it is never enough.
        return Standing(requirement, WAITING, person, approval_line(requirement), since=asked, notices=notices)
    return Standing(
        requirement, MET, line="Decision model passed it", approved=(f"page:{page['file_id']}@{page['version']}",)
    )


def _still_approves(conn: "sqlite3.Connection", task: Row, requirement: Row, by: str) -> bool:
    """Whether whoever gave an OK on a page several people approve may still approve it: one of its approvers who can
    act, or with none the owner or Admin standing in (waiting_on.asked_of), and on a private task one who can open
    it. Read every time the OK is counted, so it lapses once they are taken off the list or lose access."""
    from . import task_engine as E
    from . import waiting_on as W

    eligible = people_of(conn, requirement, task["visit"]["id"]) or [W.admin_person(conn)]
    return by in eligible and not E.not_shared(conn, task, by)


def _same_code_ok(conn: "sqlite3.Connection", task: Row, requirement: Row, answer: Row, page: Row) -> bool:
    """Whether `answer`, given on an earlier version of the page now attached, is a person's OK that still holds: the
    same file (another page is another thing to OK), and the linked PRs' newest commits the ones it was given at. Never
    on a page several people approve: each new version asks all of them again."""
    if document_of(requirement) or shared(requirement):
        return False
    if answer["answer"] != "ok" or not str(answer["by_id"]).startswith("human:"):
        return False
    heads = _heads_of(answer.get("heads"))
    if not heads or heads != heads_now(conn, task):
        return False
    shown = conn.execute(
        "SELECT file_id, version FROM requirement_pages WHERE visit_id=? AND requirement_id=? AND created_at<=? "
        "ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (answer["visit_id"], requirement["id"], answer["created_at"]),
    ).fetchone()
    return bool(shown) and shown[0] == page["file_id"] and shown[1] == answer.get("page_version")


def short_heads(heads: dict[str, object] | None) -> str:
    """The commits an OK was given at, as a person reads them: one PR's short head, or each PR's."""
    found = sorted((heads or {}).items())
    if len(found) == 1:
        return str(found[0][1])[:7]
    return ", ".join(f"{ref} at {str(sha)[:7]}" for ref, sha in found)


def _since_ok(conn: "sqlite3.Connection", task: Row, ok: Row, person: str | None) -> str:
    """Why `person` is asked again after new commits did not keep their OK (`ok`): "2 new commits since your OK at
    b4b690b: 'card shows a pick wait's line' and 1 more, 1 file." (item_sources.github.since: GitHub's compare of each
    commit). While Tico has not read what the commits are: "New commits since Ben's OK"."""
    from .item_sources import github as F

    kept = _heads_of(ok.get("heads")) or {}
    whose = "your" if person and person == str(ok["by_id"]) else f"{_name(conn, ok['by_id'])}'s"
    came = F.since(conn, kept, cast("dict[str, object]", heads_now(conn, task)))
    if not came or not came["commits"]:
        return f"New commits since {_name(conn, ok['by_id'])}'s OK"  # as before Tico kept what commits are
    count, titles, files = came["commits"], came["titles"], came["files"]
    what = f"{count} new commit{'s' if count != 1 else ''} since {whose} OK at {short_heads(kept)}"
    if titles:
        more = count - 1
        what += f": '{titles[0]}'" + (f" and {more} more" if more else "")
    return f"{what}, {files} file{'s' if files != 1 else ''}"


def ok_kept(conn: "sqlite3.Connection", task: Row, requirement: Row, page: Row) -> Row | None:
    """The person's OK that a page just attached (`page`, a `requirement_pages` row) keeps: given on an earlier version
    of the same page on this visit, at the commits the PRs are at now (`_same_code_ok`), as `_page` counts it. None when
    the requirement is not a person's OK, or no OK carries. task_pages.attach says so on the task and to the bot."""
    settings: Row = requirement.get("settings") or {}
    if settings.get("at_head") or not (named(requirement) or people_only(requirement)):
        return None
    visit_id = task["visit"]["id"]
    answer = newest_answers(conn, visit_id).get(requirement["id"])
    if answer and _reviews_new(requirement, answer):
        answer = _newest_signoff(conn, visit_id, requirement)
    if not answer or answer.get("page_version") == page["version"]:
        return None
    return answer if _same_code_ok(conn, task, requirement, answer, page) else None


def document_of(requirement: Row) -> str | None:
    """The task document a stage's page requirement approves (`settings.document`, any task document name), or None for
    an unnamed page gate. A bot writing that document while the task is in the stage submits it (task_pages.submit)."""
    settings: Row = requirement.get("settings") or {}
    found = settings.get("document")
    return str(found) if requirement.get("kind") == "page" and isinstance(found, str) and found else None


def approval_line(requirement: Row) -> str:
    """What a page a person approves says while it waits on them: the document's name (or the requirement's). Which
    version, who wrote it and what changed is the version line beside the document, never pasted into the row."""
    return document_of(requirement) or name_of(requirement)


def jev_gates(requirement: Row) -> bool:
    """Whether the decision model's not met sends a page back to its owner: everywhere but a Spec a person approves,
    where it only shows the person the part that is missing (`_page`)."""
    oks_anyway = bool(named(requirement) or people_only(requirement))
    return not (oks_anyway and document_of(requirement) == "Spec")


def last_sent_back(
    conn: "sqlite3.Connection", requirement_id: str, *, visit_id: str | None = None, task_id: str | None = None
) -> Row | None:
    """The newest send back of a requirement that is not undone, on one visit, on any visit of one task, or on any
    visit: {id, visit_id, by_id, notes, page_version, created_at}, or None. Every reader of "the last send back" reads
    it here, so how a send back is stored is read in one place."""
    sql = SENT_BACK_SQL
    args: list[str] = [requirement_id]
    if visit_id is not None:
        sql, args = sql + " AND a.visit_id=?", [*args, visit_id]
    if task_id is not None:
        sql, args = sql + " AND v.task_id=?", [*args, task_id]
    # One visit's is kept for the read snapshot (`prime_sent_back` reads many visits' together).
    values = read_cache.cache(conn) if visit_id is not None and task_id is None else None
    key = (SENT_BACK_SQL, str(requirement_id), str(visit_id))
    if values is not None and key in values:
        kept: Row | None = values[key]
        return dict(kept) if kept else None
    cursor = conn.execute(sql + " ORDER BY a.created_at DESC, a.id DESC LIMIT 1", args)
    found = cursor.fetchone()
    out = dict(zip([d[0] for d in cursor.description], found, strict=True)) if found else None
    if values is not None:
        values[key] = dict(out) if out else None
    return out


SENT_BACK_SQL = (
    "SELECT a.id, a.visit_id, a.by_id, a.notes, a.page_version, a.created_at FROM answers a "
    "JOIN visits v ON v.id = a.visit_id WHERE a.requirement_id=? AND a.answer='no' AND a.undone_at IS NULL"
)
SENT_BACK_MANY_SQL = (
    "SELECT a.requirement_id, a.id, a.visit_id, a.by_id, a.notes, a.page_version, a.created_at FROM answers a "
    "JOIN visits v ON v.id = a.visit_id WHERE a.visit_id IN (SELECT value FROM json_each(?)) AND a.answer='no' "
    "AND a.undone_at IS NULL ORDER BY a.created_at DESC, a.id DESC"
)


def prime_sent_back(conn: "sqlite3.Connection", pairs: Iterable[tuple[str, str]]) -> None:
    """`last_sent_back(requirement, visit_id=visit)` of many (visit id, requirement id) pairs in one statement, misses
    too, for the reads that follow in this snapshot. Nothing outside a snapshot."""
    values = read_cache.cache(conn)
    if values is None:
        return
    wanted = {(str(v), str(r)) for v, r in pairs if (SENT_BACK_SQL, str(r), str(v)) not in values}
    if not wanted:
        return
    newest: dict[tuple[str, str], Row] = {}
    cursor = conn.execute(SENT_BACK_MANY_SQL, (json.dumps(sorted({v for v, _ in wanted})),))
    names = [d[0] for d in cursor.description][1:]
    for raw in cursor.fetchall():
        row = dict(zip(names, tuple(raw)[1:], strict=True))  # the columns `last_sent_back` reads, without the key
        newest.setdefault((str(row["visit_id"]), str(raw[0])), row)  # newest first
    for visit_id, requirement_id in wanted:
        values.setdefault((SENT_BACK_SQL, requirement_id, visit_id), newest.get((visit_id, requirement_id)))


def _sent_back(conn: "sqlite3.Connection", visit_id: str, requirement_id: str) -> Row | None:
    """The newest send back of an earlier version of this page on this visit, by a person who can still act: who said
    it (`by_id`) and what (`said`). A page a person OKs comes back to them marked with it."""
    found = last_sent_back(conn, requirement_id, visit_id=visit_id)
    if not found or not str(found["by_id"] or "").startswith("human:") or not active_person(conn, found["by_id"]):
        return None
    return {"by_id": str(found["by_id"]), "said": " ".join(str(found["notes"] or "").split())}


# A Review is history once given: one passed under any key its pin was attached, judged or rechecked under counts
# (`judged_keys`, kept by page_verdicts.recheck), so a recheck still pending, or one sending it back under a changed
# check, does not erase the review of that commit. The active gate reads only the key now (`_verdict_key`).
# The heads each met Review page was for: a page `at_head` keeps the linked PRs' newest commits as they were when it was
# attached (`item_versions`), and it counts where Jev passed it or someone OK'd that version. The last page of each
# visit only: a replaced one was never the review.
REVIEWED_SQL = (
    "SELECT p.item_versions FROM requirement_pages p JOIN visits v ON v.id = p.visit_id "
    "JOIN requirements r ON r.id = p.requirement_id WHERE v.task_id=? AND p.replaced_at IS NULL "
    "AND json_valid(r.settings) AND json_extract(r.settings, '$.at_head') "
    "AND (EXISTS (SELECT 1 FROM page_verdicts j WHERE j.file_id = p.file_id AND j.version = p.version "
    f"AND (j.rubric_hash IN (p.rubric_hash, {JUDGED_KEY}) OR j.rubric_hash IN (SELECT value FROM "
    "json_each(COALESCE(json_extract(p.judged_against, '$.judged_keys'), '[]')))) AND j.verdict = 'met') "
    "OR EXISTS (SELECT 1 FROM answers a WHERE a.visit_id = p.visit_id AND a.requirement_id = p.requirement_id "
    "AND a.page_version = p.version AND a.answer = 'ok' AND a.undone_at IS NULL))"
)
NOT_REVIEWED = "not reviewed by a bot."
# The bot that wrote the task's newest review: it reviews commits pushed after it (`_new_commits`).
REVIEWER_SQL = (
    REVIEWED_SQL.replace("SELECT p.item_versions", "SELECT p.attached_by_id")
    + " ORDER BY p.created_at DESC, p.id DESC LIMIT 1"
)
# A bot's OK of the commits pushed after the reviews, at the commits it names (`_new_commits`): they count as reviewed.
NEW_REVIEWED_SQL = (
    "SELECT a.by_id, a.heads, r.person_id FROM answers a JOIN visits v ON v.id = a.visit_id "
    "JOIN requirements r ON r.id = a.requirement_id WHERE v.task_id=? AND r.kind='page' AND a.answer='ok' "
    "AND a.undone_at IS NULL AND a.heads IS NOT NULL AND (r.who_oks = 'people_only' OR r.person_id IS NOT NULL OR r.person_ids IS NOT NULL)"
)
# What the bot that wrote the newest review is asked when commits came after it, before a person OKs a page that is not
# a review (QA's page). It does so DELTA_ROUNDS times a visit at most: after that the person is asked, told
# that the newest commits had no bot's review. The Builder's fixes after a send back each start a round.
REVIEW_NEW = "Review the new commits"
# What the Builder is told when the person's OK, brought back from Merge, lapsed: the page is OK'd again.
ATTACH_AGAIN = "Attach the QA page again"
DELTA_ROUNDS = 2


def heads_now(conn: "sqlite3.Connection", task: Row) -> dict[str, str]:
    """{pr ref: newest commit} of the task's linked PRs Tico has read (item_sources.github.heads)."""
    from .item_sources import github as F

    return {ref: str(sha) for ref, sha in F.heads(conn, task["id"]).items() if sha}


def _heads_of(text: object) -> dict[str, object] | None:
    try:
        found = json.loads(str(text)) if text else None
    except ValueError:
        return None
    return cast("dict[str, object]", found) if isinstance(found, dict) else None


def _new_heads(conn: "sqlite3.Connection", task: Row) -> list[tuple[str, str]]:
    """The linked PRs whose newest commit no bot reviewed: no met Review page was for it (`REVIEWED_SQL`), and no bot
    OK'd it as the commits after the reviews (`NEW_REVIEWED_SQL`). Empty when the task had no Review page."""
    heads = heads_now(conn, task)
    if not heads:
        return []
    reads: Any = read_cache  # its rows, as the snapshot keeps them (`prime_reviews` reads many tasks' together)
    reviewed: list[dict[str, object]] = []
    for found in reads.rows(conn, REVIEWED_SQL, (task["id"],)):
        if (versions := _heads_of(found[0] or "{}")) is not None:
            reviewed.append(versions)
    if not reviewed:
        return []
    for by, text, named in reads.rows(conn, NEW_REVIEWED_SQL, (task["id"],)):
        if _is_bot(by) and by != named and (versions := _heads_of(text)) is not None:
            reviewed.append(versions)
    return [(ref, sha) for ref, sha in sorted(heads.items()) if not any(each.get(ref) == sha for each in reviewed)]


def _of_tasks(statement: str, first: str) -> str:
    """`statement`, which reads one task's rows (`v.task_id=?`), for many tasks at once, each row led by its task."""
    return statement.replace(first, first.replace("SELECT ", "SELECT v.task_id, "), 1).replace(
        "WHERE v.task_id=?", "WHERE v.task_id IN (SELECT value FROM json_each(?))", 1
    )


REVIEWED_MANY_SQL = _of_tasks(REVIEWED_SQL, "SELECT p.item_versions")
NEW_REVIEWED_MANY_SQL = _of_tasks(NEW_REVIEWED_SQL, "SELECT a.by_id")


def prime_reviews(conn: "sqlite3.Connection", task_ids: "Iterable[str]") -> None:
    """Read what `_new_heads` reads of each task (its reviewed heads, and the commits a bot OK'd after them) for many
    tasks in one statement each, for the reads that follow in this snapshot. Nothing outside a snapshot. A task with no
    reviewed head is kept with no OK after it, unread: `_new_heads` stops before it asks."""
    values = read_cache.cache(conn)
    if values is None:
        return
    ids = sorted({str(t) for t in task_ids if t})
    for one, many in ((REVIEWED_SQL, REVIEWED_MANY_SQL), (NEW_REVIEWED_SQL, NEW_REVIEWED_MANY_SQL)):
        wanted = [t for t in ids if (one, (t,)) not in values]
        if not wanted:
            continue
        found: dict[tuple[Any, ...], list[tuple[Any, ...]]] = {(task_id,): [] for task_id in wanted}
        read = [t for t in wanted if one == REVIEWED_SQL or values[(REVIEWED_SQL, (t,))]]
        for row in conn.execute(many, (json.dumps(read),)) if read else ():
            found[(str(row[0]),)].append(tuple(row)[1:])
        read_cache.prime_rows(conn, one, found)


def _where(conn: "sqlite3.Connection", task: Row, new: list[tuple[str, str]]) -> str:
    if len(heads_now(conn, task)) == 1:
        return f"now at {new[0][1][:7]}"
    return ", ".join(f"{ref} at {sha[:7]}" for ref, sha in new)


def unreviewed(conn: "sqlite3.Connection", task: Row) -> str | None:
    """One line when a linked PR's newest commit is not one a bot reviewed (`_new_heads`): "New commits since the
    reviews (now at eace67e): not reviewed by a bot." None when every newest commit was reviewed, or the task had no
    Review page. It reads what Tico keeps (the PR's head, each Review page's `item_versions`, the commits a bot's OK
    names), never a page's words. Tico keeps no commit count, so the line names the newest commit, not how many came
    after the review."""
    new = _new_heads(conn, task)
    return f"New commits since the reviews ({_where(conn, task, new)}): {NOT_REVIEWED}" if new else None


def _is_bot(actor: object) -> bool:
    from . import hubdb_core

    core: Any = hubdb_core
    return bool(core.is_bot(actor))


def _name(conn: "sqlite3.Connection", actor: object) -> str:
    from . import hubdb

    H: Any = hubdb
    return str(H.actor_name(conn, actor)) if actor else "someone"


def _reviews_new(requirement: Row, answer: Row) -> bool:
    """Whether `answer`, on a page a person OKs, is a bot's review of the commits after the reviews, not the OK: a bot's
    answer that keeps its commits, unless the page names that bot to OK it."""
    return _is_bot(answer["by_id"]) and bool(answer.get("heads")) and answer["by_id"] != requirement.get("person_id")


def _visit_answers(conn: "sqlite3.Connection", visit_id: str, requirement: Row) -> list[Row]:
    return [
        row
        for row in _cached(conn, "answers_on_visit", ANSWERS_SQL, "visit_id", visit_id)
        if row["requirement_id"] == requirement["id"]
    ]


def _newest_signoff(conn: "sqlite3.Connection", visit_id: str, requirement: Row) -> Row | None:
    """The newest answer on this visit's page that is not a bot's review of new commits (`_reviews_new`)."""
    found = [row for row in _visit_answers(conn, visit_id, requirement) if not _reviews_new(requirement, row)]
    return found[-1] if found else None


def _moved_since(conn: "sqlite3.Connection", task: Row, answer: Row) -> bool:
    """Whether the linked PRs' newest commits are not the ones `answer` was given at. An answer from before Tico kept
    them (`heads` empty) stands."""
    kept = _heads_of(answer.get("heads"))
    return kept is not None and kept != heads_now(conn, task)


def delta_reviewer(conn: "sqlite3.Connection", task: Row) -> str | None:
    """The bot that wrote the task's newest review (Review 2's owner in Engineering), while it is still here. Not the
    task's owner now: a bot never reviews the commits it pushed."""
    from . import hubdb

    H: Any = hubdb
    found = conn.execute(REVIEWER_SQL, (task["id"],)).fetchone()
    who = str(found[0]) if found and found[0] else None
    if not who or not _is_bot(who) or who == task.get("owner_id"):
        return None
    return who if H._actor_exists(conn, who) else None


def page_for(conn: "sqlite3.Connection", task: Row, requirement: Row) -> tuple[Row | None, Row | None]:
    """(the page that counts for a requirement on the task's visit, the person's OK it carries). A page a person OKs
    with none attached on this visit, on a task sent back to this stage from the stage that queues its PRs (Merge, as
    the Release Owner does with new commits after the OK, C22), is the one the person OK'd on the visit before Merge,
    with that OK. Else this visit's page, and no OK carried."""
    from . import task_pages as P

    page = P.current(conn, task["visit"]["id"], requirement["id"])
    if page or not (named(requirement) or people_only(requirement)):
        return page, None
    ok = _carried_ok(conn, task, requirement)
    if not ok:
        return None, None
    return P.current(conn, str(ok["visit_id"]), requirement["id"]) or _submitted_for(conn, task, requirement, ok), ok


def _submitted_for(conn: "sqlite3.Connection", task: Row, requirement: Row, ok: Row) -> Row | None:
    """The page an OK given on pages brought back from Merge was for: its visit has none of its own, so the visit they
    were submitted on, found by the page versions the OK covered (task_pages.answer_pages). A second return from
    Merge then reads them again."""
    from . import task_pages as P

    for file_id, version in P.answer_pages(conn, str(task["id"]), ok).items():
        found = conn.execute(
            "SELECT p.visit_id FROM requirement_pages p JOIN visits v ON v.id = p.visit_id WHERE v.task_id=? "
            "AND p.requirement_id=? AND p.file_id=? AND p.version=? ORDER BY p.created_at DESC LIMIT 1",
            (task["id"], requirement["id"], file_id, version),
        ).fetchone()
        page = P.current(conn, str(found[0]), requirement["id"]) if found else None
        if page:
            return page
    return None


# A task's visits, newest first, with each stage's on_enter and position (`_carried_ok`); `%s` is the task ids. Read
# through read_cache, so a page's every requirement asks once, and `_prime_pages` reads a list's tasks together.
VISIT_TRAIL_SQL = (
    "SELECT v.id, v.stage_id, s.on_enter, s.position, v.task_id FROM visits v JOIN stages s ON s.id = v.stage_id "
    "WHERE v.task_id IN (%s) ORDER BY v.task_id, v.entered_at DESC, v.rowid DESC"
)


def _carried_ok(conn: "sqlite3.Connection", task: Row, requirement: Row) -> Row | None:
    """The person's OK of this page on the task's visit to this stage before the visits to Merge just before this one,
    passing over the stages after this one it went through on its way to Merge (Product's OK release)."""
    from .item_sources import github as F

    visits = read_cache.rows(conn, VISIT_TRAIL_SQL % "?", (task["id"],))
    if len(visits) < 3 or str(visits[0][0]) != str(task["visit"]["id"]):
        return None
    at = 1
    while at < len(visits) and F.queues_prs({"on_enter": visits[at][2]}):
        at += 1
    if at == 1:
        return None
    while at < len(visits) and visits[at][1] != visits[0][1] and int(visits[at][3]) > int(visits[0][3]):
        at += 1
    if at == len(visits) or visits[at][1] != visits[0][1]:
        return None
    ok = _newest_signoff(conn, str(visits[at][0]), requirement)
    if not ok or ok["answer"] != "ok" or not ok.get("heads") or not str(ok["by_id"]).startswith("human:"):
        return None
    return ok


# The end of the line when a task came back from the stage that queues its PRs at the commits the queue ran (task #344).
QUEUED_AS_IS = "The OK from before {stage} comes back once there are new commits"


def _queued_as_is(conn: "sqlite3.Connection", task: Row, requirement: Row) -> Standing | None:
    """The person's OK carried back from Merge (`page_for`) does not count while a linked PR is still at the commit it
    was last queued at: the queue ran that commit and it did not merge, so the task waits for the Builder's fix instead
    of going straight back to be queued as it is (Tico Team, Nov 12-13: four bounces, a queue run each). Once every PR
    has new commits, C22 decides (`_after_ok`). None when no PR is at its queued commit."""
    from .item_sources import github as F

    still = F.queued_as_is(conn, task["id"])
    if not still:
        return None
    one = len(heads_now(conn, task)) == 1
    said: list[str] = []
    for each in still:
        at = str(each["head"])[:7] if one else f"{each['ref']} at {str(each['head'])[:7]}"
        why = ", ".join(str(word) for word in (each.get("reason"), each.get("check")) if word)
        # "failed" only for a failed check: a removal by hand or a conflict says the run did not merge, and why.
        outcome = "it failed" if each.get("failed") else "it did not merge"
        # No removal recorded: it was taken out of Merge while still queued, so the queue may never have run it.
        said.append(
            f"Merge queue ran {at} and {outcome} ({why}): push a fix"
            if why
            else f"Merge queue had {at} and it did not merge: push a fix"
        )
    # The visit it came back from: its stage's name, and the note the move back gave, so the one wake on entering
    # (task_engine._wake_turn, whose "Missing to leave" carries this line) says what the mover said.
    found = conn.execute(
        "SELECT s.name, v.how, v.why FROM visits v JOIN stages s ON s.id = v.stage_id WHERE v.task_id=? "
        "ORDER BY v.entered_at DESC, v.rowid DESC LIMIT 1 OFFSET 1",
        (task["id"],),
    ).fetchone()
    stage = str(found[0]) if found and found[0] else "Merge"
    note = " ".join(str(found[2] or "").split()) if found and found[1] == "back" else ""
    if note:
        said.append(f"Sent back from {stage}: {note}")
    return Standing(requirement, NOT_MET, task.get("owner_id"), sentences(*said, QUEUED_AS_IS.format(stage=stage)))


def _after_ok(conn: "sqlite3.Connection", task: Row, requirement: Row, ok: Row) -> tuple[Standing | None, list[Row]]:
    """New commits since a person's OK (`ok`, a rebase or a conflict fixed, C22): (the standing that keeps the OK or
    holds it for a bot's read, or None when it lapses; the bot reviews of new commits since it). Commits that change
    the same lines as the OK'd ones (item_sources.github.same_changes) keep it; while Tico reads what they change, it
    waits on GitHub. Others go to the bot that wrote the newest review (`_new_commits`, the same DELTA_ROUNDS): its OK
    at the newest commits keeps the person's OK. Its send back, no such bot, or the rounds spent: the OK lapses, and
    the person is asked again once the next commits were read."""
    from .item_sources import github as F

    name = _name(conn, ok["by_id"])
    same = F.same_changes(conn, _heads_of(ok.get("heads")) or {}, cast("dict[str, object]", heads_now(conn, task)))
    if same is None:
        return Standing(requirement, WAITING, F.SOURCE, f"Reading what the commits since {name}'s OK change"), []
    if same:
        return Standing(requirement, MET, line=f"OK'd by {name}; the commits since change the same lines"), []
    since = [
        row
        for row in _visit_answers(conn, task["visit"]["id"], requirement)
        if _reviews_new(requirement, row) and row["created_at"] >= ok["created_at"]
    ]
    if any(row["answer"] == "no" for row in since):
        return None, since
    last = since[-1] if since else None
    if last and _heads_of(last["heads"]) == heads_now(conn, task):
        return Standing(
            requirement, MET, line=f"OK'd by {name}; {_name(conn, last['by_id'])} read the commits since"
        ), since
    held, _ = _new_commits(conn, task, requirement, str(ok["created_at"]), since)
    return held, since


def _new_commits(
    conn: "sqlite3.Connection", task: Row, requirement: Row, asked: str, reviews: list[Row] | None = None
) -> tuple[Standing | None, str]:
    """Before a person OKs a page that is not a review (QA's page): the commits no bot reviewed since the
    reviews (`_new_heads`) go to the bot that wrote the newest review (`delta_reviewer`), which reads only them against
    what the reviews found and the spec, and OKs them or sends them back as an answer on this page, at the commits it
    read (answers.heads). Its send back is the owner's turn to fix them; the next commits are a new round. After
    DELTA_ROUNDS rounds this visit, or with no such bot, the person is asked with "not reviewed by a bot" said. Returns
    the standing that holds the person's ask, or None and what the ask says first. `reviews`: the bot reviews that
    count (after a person's OK, those since it); else all of this visit's."""
    visit_id = task["visit"]["id"]
    if reviews is None:
        reviews = [row for row in _visit_answers(conn, visit_id, requirement) if _reviews_new(requirement, row)]
    here = heads_now(conn, task)
    last = reviews[-1] if reviews else None
    new = _new_heads(conn, task)
    if not new:
        if last and last["answer"] == "ok" and _heads_of(last["heads"]) == here:
            read = f"{_name(conn, last['by_id'])} reviewed the commits since the reviews"
            verdict, rest = verdict_and_rest(last.get("notes"))
            if not verdict:
                return None, sentence(read) + " "
            # The verdict on a line of its own, the rest after a line break: the review screen shows the first and
            # folds the rest behind More (task #389).
            return None, sentence(f"{read}: {verdict}") + (f"\n{rest}" if rest else "") + " "
        return None, ""
    if last and last["answer"] == "no" and _heads_of(last["heads"]) == here:
        said = " ".join(str(last.get("notes") or "").split())
        line = f"{_name(conn, last['by_id'])} sent back the new commits: {said}"
        return Standing(requirement, NOT_MET, task.get("owner_id"), line), ""
    reviewer = delta_reviewer(conn, task)
    rounds = len({str(row["heads"]) for row in reviews})
    if reviewer and rounds < DELTA_ROUNDS:
        line = (
            f"{REVIEW_NEW} since the reviews ({_where(conn, task, new)}): read only them, against what the reviews "
            "found and the spec. OK them or send them back. Your note's first line is the verdict (No blockers, "
            "Blocks: …, or Unsure: …); what you read goes on the lines after it"
        )
        return Standing(requirement, WAITING, reviewer, sentence(line), since=asked), ""
    return None, f"New commits since the reviews ({_where(conn, task, new)}): {NOT_REVIEWED} "


def asked_to_review(standing: Standing, by: object) -> bool:
    """Whether this standing asks `by`, a bot, to review the commits after the reviews (`_new_commits`)."""
    return standing.state == WAITING and bool(by) and standing.on == by and standing.line.startswith(REVIEW_NEW)


def review_commands(task_id: str, requirement_id: str) -> str:
    """The two answers a bot asked to review new commits gives, as commands."""
    answer = f"tico task answer {task_id} {requirement_id}"
    return (
        f'OK them: {answer} ok -m "<the commits you read and what you checked>" --version N. '
        f'Send them back: {answer} no -m "<what must change>" --version N. Do not move the task.'
    )


def _unsure_to_bots(conn: "sqlite3.Connection", task: Row, requirement: Row, line: str) -> Standing | None:
    """Jev unsure of a page on a stage a bot holds (docs/dev/pipelines-v3.md "Jev is checking"; the two sign-offs rule of
    Nov 11 put this before a person). The pipeline's manager bot looks once per version: it gets Jev's line naming the
    part it can't tell, and OKs the page or sends it back, with why, as an answer on the task. The page's own bot is not
    sent back to rewrite on an unsure (task #351: after unsure, 76 reviews and 25 Validate pages were rewritten and
    judged again); a part that is no still goes back to it (`_page`). The manager decides even on a stage it holds
    itself: this page names no person to OK it, and a person is not paged for a bot's page (Tico Team, Nov 18: spec
    Approval is the only person sign-off, yet QA pages the Engineering Manager held went to Chris). None, so a person
    decides as before, when a person holds the stage or no manager bot is set. `failed` (Jev could not check,
    after its retries) goes the same way: the page may be fine and only Jev was down. A page a person OKs anyway (people
    only, or naming someone) never comes here. The line never carries the check's full wording."""
    from . import waiting_on as W

    held = W.holder(conn, task)
    if not W.is_bot(held):
        return None
    said = sentence(line)
    pipeline: Row = task.get("pipeline") or {}
    manager: object = pipeline.get("manager_id")
    if W.is_bot(manager):
        return Standing(requirement, WAITING, str(manager), f"{DECIDE} {said}")
    return None


def _item(conn: "sqlite3.Connection", task: Row, requirement: Row, answer: Row | None) -> Standing:
    """A condition of the items the task links in a source: the source's condition says where it stands."""
    found = condition_of(requirement)
    if found is None:
        return Standing(requirement, NOT_MET, task.get("owner_id"), "No such condition")
    standing: Standing = found.standing(conn, task, requirement, answer)
    return standing


def _check(conn: "sqlite3.Connection", task: Row, requirement: Row, answer: Row | None) -> Standing:
    """A plain-English rubric the decision model checks against the whole task, met only on its pass for the task as
    it is now (backend/task_verdicts.py: owed and asked on the Heartbeat, never here)."""
    from . import task_verdicts

    return task_verdicts.standing(conn, task, requirement)


def _related_input(conn: "sqlite3.Connection", task: Row, requirement: Row, answer: Row | None) -> Standing:
    """Jev picks the bots the work touches and each comments once; met on their comments, on no pick, or on time
    (backend/related_input.py)."""
    from . import related_input

    return related_input.standing(conn, task, requirement, answer)


KINDS: dict[str, Callable[["sqlite3.Connection", Row, Row, "Row | None"], Standing]] = {
    "owner_done": _owner_done,
    "ok": _ok,
    "linked_done": _linked_done,
    "page": _page,
    "item": _item,
    "related_input": _related_input,
    "check": _check,
}
# The keys a requirement's `settings` may hold, by kind. Anything else is refused at save (pipeline_settings).
# - page: `document` (optional fixed task document name; unset lets an agent publish under any label), `rubric` (Jev's "what to check"; empty means the requirement's line), `at_head` (the page is for the newest
#   commit of every linked PR: a new commit puts it back to the owner), `with_release` (Jev is also shown the release
#   of the task's PRs and of the tasks it filed, so "production is older than the release" is judged against what
#   GitHub says).
# - item: its condition's (item_sources.Condition.settings, `settings_of`).
# - related_input: `bar` (Jev's score a bot needs to be asked, 0 to 1), `most` (bots asked at most), `wait_hours` (how
#   long the stage waits for their comments before it is met anyway). Defaults in backend/related_input.py.
# - check: `rubric`, the plain-English question the decision model checks the task against (never empty).
SETTINGS: dict[str, tuple[str, ...]] = {
    "owner_done": (),
    "ok": (),
    "linked_done": (),
    "page": ("document", "rubric", "at_head", "with_release"),
    "item": (),
    "related_input": ("bar", "most", "wait_hours"),
    "check": ("rubric",),
}


def settings_of(requirement: Row) -> tuple[str, ...]:
    """The keys a requirement's `settings` may hold: its kind's, or for an item its condition's."""
    found = condition_of(requirement)
    if found is not None:
        keys: tuple[str, ...] = found.settings
        return keys
    return SETTINGS.get(requirement.get("kind") or "", ())


def never_pushed_past(requirement: Row) -> bool:
    """A requirement no one may move a task on without, whatever its row says (C3): its condition says never."""
    found = condition_of(requirement)
    return found is not None and found.can_push_past == "never"


def standing(conn: "sqlite3.Connection", task: Row, requirement: Row, answer: Row | None = None) -> Standing:
    """Where `requirement` stands for the task's open visit. `task` is `task_engine.task()`'s shape."""
    if answer and answer["answer"] == "pushed_past":
        return Standing(requirement, MET, line="Pushed past")
    return KINDS[requirement["kind"]](conn, task, requirement, answer)


def standings(conn: "sqlite3.Connection", task: Row) -> list[Standing]:
    """Every requirement of the task's open visit with where it stands, stage's first; before them a merge conflict on
    an open PR of the task while it is before Merge (pr_conflicts: not a stored requirement)."""
    visit = task.get("visit")
    if not visit:
        return []
    # Worked out once per task in a snapshot: Needs you asks for the same task's standings for its list, its brief and
    # its ask. A Standing is never changed after it is made; a write starts the snapshot's values again (read_cache).
    # The key holds every field of the row a standing reads (pr_conflicts reads its status, stage and who works it),
    # so a caller that judges a changed copy of the row gets its own answer, not the stored row's.
    stage: Row = task.get("stage") or {}
    key = (
        "standings",
        task["id"],
        visit["id"],
        visit.get("stage_id"),
        task.get("version"),
        task.get("status"),
        task.get("pipeline_id"),
        task.get("stage_id"),
        stage.get("id"),
        task.get("owner_id"),
        task.get("assignee_id"),
    )
    return list(read_cache.value(conn, key, lambda: _standings(conn, task, visit), shared=True))


def _standings(conn: "sqlite3.Connection", task: Row, visit: Row) -> list[Standing]:
    answers = newest_answers(conn, visit["id"])
    out = [standing(conn, task, r, answers.get(r["id"])) for r in for_visit(conn, visit)]
    from . import pr_conflicts

    # A PR that conflicts with its base branch before Merge: the bot that built it rebases it first, or after a
    # person's answer the stage waits on (pr_conflicts).
    conflict = pr_conflicts.standing(conn, task, out)
    from . import merge_order

    # A task that goes after another one in a stage that queues PRs: held until that one merges (merge_order).
    order = merge_order.standing(conn, task)
    return [s for s in (order, conflict) if s] + out


def unmet(conn: "sqlite3.Connection", task: Row) -> list[Standing]:
    return [s for s in standings(conn, task) if not s.met]


def can_push_past(requirement: Row, *, owner_or_admin: bool = False) -> bool:
    return owner_or_admin or (bool(requirement.get("can_push_past")) and not never_pushed_past(requirement))


def people_only(requirement: Row) -> bool:
    return requirement["kind"] in OK_KINDS and requirement.get("who_oks") == "people_only"
