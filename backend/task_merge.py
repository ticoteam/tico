# pyright: strict
"""Drop one task on another on the Tasks board (docs/tasks.md, "Merge and make a subtask"): make it a subtask, or merge.

`set_parent(A, B)` puts A under B after it was filed: A keeps its owner, stage and pipeline, and B waits on it as on any
task it filed (the engine's `links` row on B's open visit, beside the `parent` relation). History on both names who did
it.

`merge(A, into=B)` keeps B and ends A as its duplicate, in one write (the route's transaction: if any part is refused,
nothing changes). B gets A's description under "From #A", A's files and pages (linked, not copied), labels, related
links and requesters; A's open subtasks move under B before A closes, so the close cascade finds none. A's
comments stay on A and its open asks end with it: B's note counts the comments and lists each question. A is Closed
with "Archiving this one as a duplicate of #B; its details were added there." and linked as a duplicate of B. With
`owner`, B is first given to that owner with the usual hand-over checks (the caller passes them in: `reassign`). A bot
owner of B is woken once with the note; a person is not. Nothing here calls a model.

`checks(A, B)` says, for each choice, the one line why it cannot be done (or None), and what a merge would move: the
board's dialog reads it before anyone confirms. People only, the route says; both tasks must be ones the person can
change.
"""

from collections.abc import Callable
from typing import Any

from . import issue_sync
from . import task_asks
from . import task_engine as _engine
from . import task_relations as _relations_mod

# Both are untyped modules: named as Any so strict typing here does not reach into them.
E: Any = _engine
TR: Any = _relations_mod
Row = dict[str, Any]

SUBTASK, MERGE = "subtask", "merge"


def _h() -> Any:
    from . import hubdb

    return hubdb


def _rooms() -> Any:
    from . import bot_home_merge

    return bot_home_merge


def _message_links() -> Any:
    from . import message_links

    return message_links


def _calls() -> Any:
    from . import task_calls

    return task_calls


def _num(row: Row) -> str:
    return f"#{row['number']}" if row.get("number") is not None else str(row["id"])[:8]


# ----------------------------------------------------------------------------- what stands in the way
def _height(conn: Any, task_id: str) -> int:
    """How many levels sit under a task: 0 for one with no subtasks."""
    found = conn.execute(
        "WITH RECURSIVE tree(id, level) AS (SELECT to_task_id, 1 FROM links WHERE from_task_id=? "
        "UNION SELECT l.to_task_id, tree.level+1 FROM links l JOIN tree ON l.from_task_id=tree.id WHERE tree.level<50) "
        "SELECT max(level) FROM tree",
        (task_id,),
    ).fetchone()
    return int(found[0] or 0) if found else 0


def _open_children(conn: Any, task_id: str) -> list[str]:
    return [
        row[0]
        for row in conn.execute(
            "SELECT t.id FROM links l JOIN tasks t ON t.id=l.to_task_id WHERE l.from_task_id=? AND t.status='open' "
            "ORDER BY l.created_at, l.id",
            (task_id,),
        )
    ]


def _open_pr(conn: Any, task_id: str) -> bool:
    """A pull request linked to the task that is still open (or a draft): its work would be lost with the duplicate."""
    from .item_sources import github as GS

    if conn.execute(
        "SELECT 1 FROM task_links WHERE task_id=? AND kind='pr' AND state IN ('open','draft') LIMIT 1", (task_id,)
    ).fetchone():
        return True
    return any(link["metadata"] and link["metadata"].get("state") == "open" for link in GS.prs_of(conn, task_id))


def why_not(conn: Any, a: Row, b: Row, choice: str) -> str | None:
    """One line why `a` cannot be dropped on `b` as `choice`, or None when it can."""
    H = _h()
    if a["id"] == b["id"]:
        return "A task cannot be dropped on itself."
    if a.get("status") != "open" or b.get("status") != "open":
        return f"{_num(a if a.get('status') != 'open' else b)} has ended."
    if b["id"] == TR.parent_of(conn, a["id"]) and choice == SUBTASK:
        return f"{_num(a)} is already a subtask of {_num(b)}."
    if TR.is_descendant(conn, a["id"], b["id"]):
        return f"{_num(b)} is under {_num(a)}: that would make a loop."
    if choice == SUBTASK:
        if E.depth(conn, b["id"]) + 1 + _height(conn, a["id"]) > E.MAX_DEPTH:
            return f"Subtasks nest at most {E.MAX_DEPTH} deep."
        return None
    # A merge copies one task's content into the other; a new parent shares nothing (privacy does not spread).
    if bool(H.task_private(conn, a)) != bool(H.task_private(conn, b)):
        return "One is private and the other is not."
    if H.task_private(conn, a):
        from . import page_access

        if page_access.is_widening_beyond_audience(
            conn, page_access._task_audience(conn, a["id"]), page_access._task_audience(conn, b["id"])
        ):
            return "The target task has readers who cannot read this private task."
    if a.get("pipeline_id") != b.get("pipeline_id"):
        return "Both tasks must be in the same pipeline to merge."
    if _open_pr(conn, a["id"]):
        return f"{_num(a)} has an open pull request."
    moved = [_height(conn, c) + 1 for c in _open_children(conn, a["id"])]
    if moved and E.depth(conn, b["id"]) + max(moved) > E.MAX_DEPTH:
        return f"{_num(a)}'s subtasks would nest more than {E.MAX_DEPTH} deep under {_num(b)}."
    return None


def _may_change(conn: Any, actor: str, row: Row, mover: Any) -> bool:
    return bool(_calls().can_work(conn, actor, row, mover))


def _rows(conn: Any, actor: str, a_id: str, b_id: str, mover: Any) -> list[Row]:
    H = _h()
    rows: list[Row] = []
    for tid in (a_id, b_id):
        row: Any = H.task(conn, tid) if tid else None
        if not row or not H.task_private_readable(conn, actor, row):
            H.refuse(conn, actor, "not-found", "No such task")
        if not _may_change(conn, actor, row, mover):
            H.refuse(conn, actor, "identity", f"You cannot change {_num(row)}: both tasks must be ones you may change.")
        rows.append(row)
    return rows


# ----------------------------------------------------------------------------- make it a subtask
def _link_under(conn: Any, actor: str, child: Row, parent: Row, ts: str) -> str | None:
    """Put `child` under `parent`: the engine's link on the parent's open visit and the `parent` relation. Returns the
    old parent's id, or None."""
    H = _h()
    old = TR.parent_of(conn, child["id"])
    above: Row = E.task(conn, parent["id"]) or {}
    conn.execute("DELETE FROM links WHERE to_task_id=?", (child["id"],))
    conn.execute("DELETE FROM task_relations WHERE from_task=? AND kind='parent'", (child["id"],))
    visit: Row = above.get("visit") or {}
    conn.execute(
        "INSERT INTO links (id, from_task_id, to_task_id, visit_id, kind, created_at) VALUES (?,?,?,?,?,?)",
        (H.new_id(), parent["id"], child["id"], visit.get("id"), "sub_task", ts),
    )
    TR._insert(conn, actor, child["id"], parent["id"], "parent", ts)
    H._task_event(conn, child["id"], actor, "parent_id", old, parent["id"], "")
    H._task_event(conn, parent["id"], actor, "subtask", None, child["id"], "")
    if old:
        H._task_event(conn, old, actor, "subtask", child["id"], None, "")
    for tid in {child["id"], parent["id"], old} - {None}:
        conn.execute("UPDATE tasks SET updated_at=? WHERE id=?", (ts, tid))
    E._drop_stale(conn, parent["id"])  # the parent waits on it now: a queued wake for its owner goes
    return old


def set_parent(conn: Any, actor: str, task_id: str, parent_id: str, *, mover: Any = None) -> Row:
    """A person puts a task under another after it was filed. Both keep their owners, stages and pipelines; the parent
    waits on it as on any subtask. Returns the task."""
    H = _h()
    a, b = _rows(conn, actor, task_id, parent_id, mover)
    reason = why_not(conn, a, b, SUBTASK)
    if reason:
        H.refuse(conn, actor, "task_cannot_drop", reason)
    old = _link_under(conn, actor, a, b, H.now())
    H.event(conn, actor, "task.parent", a["id"], {"parent": b["id"], "was": old})
    if old:
        E.changed(conn, old, actor)
    return H.task(conn, a["id"])


# ----------------------------------------------------------------------------- merge: what moves
def _ref_sql(key: str) -> str:
    """hubdb_message_refs._task_ref on `$.key` of a message's refs: the string there, or the first in a list that is not
    blank."""
    # What str.strip takes off in the text a bot writes: a bare trim() takes only spaces.
    blank = "' '||char(9,10,11,12,13)"
    return (
        f"CASE json_type(refs,'$.{key}') WHEN 'text' THEN nullif(trim(json_extract(refs,'$.{key}'),{blank}),'') "
        f"WHEN 'array' THEN (SELECT trim(value,{blank}) FROM json_each(refs,'$.{key}') "
        f"WHERE type='text' AND trim(value,{blank})<>'' ORDER BY key LIMIT 1) END"
    )


# The messages of one room said about a task (H.shows_on_task), counted without reading their bodies. Args: the task a
# message that names none is about, the task, the room, the message to leave out.
_SAID_SQL = (
    f"SELECT count(*) FROM messages WHERE coalesce(CASE WHEN json_valid(refs) THEN "
    f"coalesce({_ref_sql('task')},{_ref_sql('task_id')}) END,?)=? "
    "AND conversation_id=? AND kind='say' AND deleted_at IS NULL AND id IS NOT ?"
)


def _comments(conn: Any, task_id: str) -> int:
    """The comments left on A: its said messages, not its request (that comes over to B under "From #A"). As many as
    H.task_comments lists, over the same rooms."""
    H = _h()
    row: Row | None = H.task_untagged(conn, task_id)
    if not row or not row.get("conversation_id"):
        return 0
    request: Row | None = H.task_request(conn, task_id)
    asked = request["id"] if request else None
    rooms: list[str] = _rooms().history_ids(conn, row["conversation_id"])
    # The room a write lands in now says what a message that names no task is about, in the older rooms too.
    about: str | None = H.message_task_id(None, H.conversation(conn, rooms[-1]))
    count = 0
    for room in rooms:
        # In a bot's room, only the messages that name the task (backend/message_links.py), not the whole room.
        ids: set[str] | None = _message_links().named(conn, task_id, room)
        sql, args = _SAID_SQL, [about, task_id, room, asked]
        if ids is not None:
            sql = sql.replace("conversation_id=?", "+conversation_id=?")
            sql, args = f"{sql} AND id IN (SELECT value FROM json_each(?))", [*args, H._dump(sorted(ids))]
        count += conn.execute(sql, args).fetchone()[0]
    return count


def _asks(conn: Any, task_id: str) -> list[Row]:
    """The open asks and OKs on the task's open visit: [{id, line, kind, person}]."""
    return [
        {"id": row["id"], "line": row["line"], "kind": row["kind"], "person": row["person_id"]}
        for row in conn.execute(
            "SELECT r.id, r.line, r.kind, r.person_id FROM requirements r JOIN visits v ON v.id=r.visit_id "
            "AND v.left_at IS NULL WHERE v.task_id=? AND r.withdrawn_at IS NULL AND r.kind='ok' "
            "ORDER BY r.position, r.created_at",
            (task_id,),
        )
    ]


def _ask_line(conn: Any, ask: Row, *, viewer: str | None = None, public: bool = False) -> str:
    """An open OK's line for a viewer or for a public comment: bound OKs hide their line unless the viewer is a party
    (and always hide it in public comments copied onto the kept task)."""
    rid = str(ask["id"])
    if public or viewer is None:
        return task_asks.PRIVATE_LINE if task_asks.bound(conn, rid) else str(ask["line"])
    return task_asks.PRIVATE_LINE if task_asks.hidden_from(conn, viewer, rid) else str(ask["line"])


def _files(conn: Any, task_id: str) -> list[Row]:
    """The task's files and the pages attached to it: [{id, name, version, page}]. Linked from the kept task, never
    copied."""
    out: list[Row] = []
    seen: set[str] = set()
    for row in conn.execute(
        "SELECT f.id, f.mime, f.current_version, v.name FROM bot_files f JOIN bot_file_versions v ON v.file_id=f.id "
        "AND v.version=f.current_version WHERE f.task_id=? AND NOT f.archived ORDER BY f.first_activity_at, f.id",
        (task_id,),
    ):
        seen.add(row["id"])
        out.append(
            {
                "id": row["id"],
                "name": row["name"],
                "version": row["current_version"],
                "page": "html" in str(row["mime"] or ""),
            }
        )
    for row in conn.execute(
        "SELECT p.file_id, max(p.version) AS version FROM requirement_pages p JOIN visits v ON v.id=p.visit_id "
        "WHERE v.task_id=? AND p.replaced_at IS NULL GROUP BY p.file_id ORDER BY min(p.created_at)",
        (task_id,),
    ):
        if row["file_id"] in seen:
            continue
        seen.add(row["file_id"])
        name = conn.execute(
            "SELECT name FROM bot_file_versions WHERE file_id=? AND version=?", (row["file_id"], row["version"])
        ).fetchone()
        out.append({"id": row["file_id"], "name": name[0] if name else "Page", "version": row["version"], "page": True})
    return out


def _teammate(actor: Any) -> bool:
    return isinstance(actor, str) and actor.startswith(("human:", "bot:"))


def _requesters(conn: Any, a: Row, b: Row) -> list[Row]:
    """A's requesters that B does not have yet: its own requester first, then the rows of task_requesters. A teammate
    who may not read B is left out."""
    H = _h()
    have = {b.get("requester_id")} | {
        row[0]
        for row in conn.execute("SELECT actor FROM task_requesters WHERE task_id=? AND actor IS NOT NULL", (b["id"],))
    }
    out: list[Row] = []
    if a.get("requester_id") and a["requester_id"] not in have:
        if not _teammate(a["requester_id"]) or H.task_private_readable(conn, a["requester_id"], b):
            out.append({"actor": a["requester_id"], "source": "manual"})
        have.add(a["requester_id"])
    for row in conn.execute("SELECT * FROM task_requesters WHERE task_id=? ORDER BY created_at", (a["id"],)):
        if row["actor"] and row["actor"] in have:
            continue
        have.add(row["actor"])
        if _teammate(row["actor"]) and not H.task_private_readable(conn, row["actor"], b):
            continue
        out.append(dict(row))
    return out


# Relations that move to the kept task, as (kind, A's end): a parent moves with the subtasks, an order stays.
_MOVES = {("related", "both"), ("follow_up", "out"), ("follow_up", "in"), ("duplicate_of", "in")}


def _relations(conn: Any, a: Row, b: Row) -> list[tuple[str, str, str]]:
    """(from, to, kind) rows to add for B, in place of A's."""
    out: list[tuple[str, str, str]] = []
    for row in conn.execute(
        "SELECT from_task, to_task, kind FROM task_relations WHERE (from_task=? OR to_task=?) AND kind<>'parent'",
        (a["id"], a["id"]),
    ):
        end = "both" if row["kind"] == "related" else "out" if row["from_task"] == a["id"] else "in"
        other = row["to_task"] if row["from_task"] == a["id"] else row["from_task"]
        if (row["kind"], end) not in _MOVES or other == b["id"]:
            continue
        pair = (b["id"], other) if end in ("out", "both") else (other, b["id"])
        if not TR._exists(conn, *pair, row["kind"]) and not (
            row["kind"] != "related" and TR._exists(conn, pair[1], pair[0], row["kind"])
        ):
            out.append((*pair, row["kind"]))
    return out


def _links(conn: Any, a: Row, b: Row) -> list[Row]:
    """A's links B lacks: by URL (B's link to it, with its connection, is kept), and a typed one (an outside item) by
    its item, which B holds once."""
    columns = "url, connection_id, source, item_type, item_key"
    have = [tuple(row) for row in conn.execute(f"SELECT {columns} FROM task_links WHERE task_id=?", (b["id"],))]
    urls = {row[0] for row in have}
    items = {row[1:] for row in have if row[2] is not None}
    return [
        dict(row)
        for row in conn.execute(
            f"SELECT title, kind, {columns} FROM task_links WHERE task_id=? "
            "AND kind NOT IN ('pr','session','worktree') ORDER BY created_at",
            (a["id"],),
        )
        if row["url"] not in urls
        and (
            row["source"] is None
            or (row["connection_id"], row["source"], row["item_type"], row["item_key"]) not in items
        )
    ]


def _labels(a: Row, b: Row) -> list[str]:
    H = _h()
    kept: list[str] = list(H.task_labels(b))
    return kept + [k for k in H.task_labels(a) if k not in kept]


def moves(conn: Any, a: Row, b: Row, *, actor: str | None = None) -> Row:
    """What a merge of `a` into `b` would move, counted from the tasks as they are."""
    H = _h()
    for row in (a, b):
        H.hydrate_task_tags(conn, [row])
    return {
        "comments": _comments(conn, a["id"]),
        "asks": [_ask_line(conn, ask, viewer=actor) for ask in _asks(conn, a["id"])],
        "subtasks": len(_open_children(conn, a["id"])),
        "files": len(_files(conn, a["id"])),
        "requesters": len(_requesters(conn, a, b)),
        "labels": len(_labels(a, b)) - len(H.task_labels(b)),
        "links": len(_relations(conn, a, b)) + len(_links(conn, a, b)),
        "description": bool(H.task_request_text(conn, a["id"]).strip()),
        "due": a.get("due_at"),
    }


def checks(conn: Any, actor: str, task_id: str, into_id: str, *, mover: Any = None) -> Row:
    """For the board's dialog, before anyone confirms: both tasks, why each choice cannot be done (None when it can)
    and what a merge would move."""
    H = _h()
    a, b = _rows(conn, actor, task_id, into_id, mover)

    def end(row: Row) -> Row:
        owner = row.get("owner_id")
        return {
            "id": row["id"],
            "number": row.get("number"),
            "title": row.get("title") or "",
            "owner_id": owner,
            "owner": H.actor_name(conn, owner) if owner else "",
        }

    return {
        "task": end(a),
        "into": end(b),
        "same_owner": a.get("owner_id") == b.get("owner_id"),
        "subtask": why_not(conn, a, b, SUBTASK),
        "merge": why_not(conn, a, b, MERGE),
        "moves": moves(conn, a, b, actor=actor),
    }


# ----------------------------------------------------------------------------- merge: the write
def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def duplicate_note(b: Row) -> str:
    return f"Archiving this one as a duplicate of {_num(b)}; its details were added there."


def _from_section(a: Row, files: list[Row], asked: str = "") -> str:
    """What the merge note on B carries: A's request (`asked`, its first message) under "From #A", with its title, and
    links to A's files and pages."""
    lines = [f"## From {_num(a)}: {a.get('title') or ''}".rstrip()]
    body = str(asked or "").strip()
    if body:
        lines += ["", body]
    if files:
        lines += ["", "Files and pages:"]
        lines += [
            f"- {f['name']}: page:{f['id']}@{f['version']}"
            if f["page"]
            else f"- [{f['name']}](/api/v2/files/{f['id']})"
            for f in files
        ]
    return "\n".join(lines)


def merge(
    conn: Any,
    actor: str,
    task_id: str,
    into_id: str,
    *,
    owner: str | None = None,
    reassign: Callable[[Any, str, str], Any] | None = None,
    mover: Any = None,
) -> Row:
    """Merge task `task_id` (A) into `into_id` (B), in the caller's one write. `owner`, when given, is A's or B's owner:
    B is given to them first with `reassign(conn, b_id, owner)`, the route's usual hand-over checks; a refusal there
    leaves everything as it was. Returns {task: B, closed: A, note}."""
    H = _h()
    a, b = _rows(conn, actor, task_id, into_id, mover)
    reason = why_not(conn, a, b, MERGE)
    if reason:
        H.refuse(conn, actor, "task_cannot_drop", reason)
    if owner and owner not in (a.get("owner_id"), b.get("owner_id")):
        H.refuse(conn, actor, "kind", "The merged task is kept by one of the two owners")
    if owner and owner != b.get("owner_id"):
        if reassign is None:
            raise H.Refused("kind", "A new owner needs the hand-over checks")
        reassign(conn, b["id"], owner)
        b = H.task(conn, b["id"])
        reason = why_not(conn, a, b, MERGE)
        if reason:
            H.refuse(conn, actor, "task_cannot_drop", reason)
    for row in (a, b):
        H.hydrate_task_tags(conn, [row])
    ts = H.now()
    files, asks, comments = _files(conn, a["id"]), _asks(conn, a["id"]), _comments(conn, a["id"])
    requesters = _requesters(conn, a, b)
    relations, links, labels = _relations(conn, a, b), _links(conn, a, b), _labels(a, b)
    added_labels = labels[len(H.task_labels(b)) :]
    # B: A's labels; A's request and files go in the merge note on B's chat (a task has no description).
    asked = H.task_request_text(conn, a["id"]).strip()
    if added_labels:
        H.task_update(conn, actor, b["id"], labels=labels, mover=mover)
    from . import task_publication as _task_publication

    task_publication: Any = _task_publication
    for req in requesters:
        values = {k: req.get(k) or "" for k in ("name", "email", "phone", "other", "organization", "note")}
        task_publication.add_requester(
            conn,
            b["id"],
            {**values, "source": req.get("source") or "manual", "important": int(bool(req.get("important")))},
            actor=req.get("actor"),
        )
    for from_id, to_id, kind in relations:
        TR._insert(conn, actor, from_id, to_id, kind, ts)
        TR._history(conn, actor, from_id, to_id, kind, True, f"from {_num(a)}", at=ts)
    for link in links:
        H.task_link(
            conn,
            actor,
            b["id"],
            link["url"],
            link.get("title"),
            kind=link["kind"],
            mover=mover,
            # A's stored link as it is: an outside item keeps its connection whatever the tools say now, a plain link
            # stays plain.
            item=(link["source"], link["item_type"], link["item_key"], link["connection_id"])
            if link["source"]
            else False,
        )
    # An item A was filed for (its primary link) is B's now: a create naming it finds B, never the merged-away A
    # (POST /api/v2/tasks `primary_link`). B first holds A's exact row for the item, connection included (B may link
    # the same URL through another connection, which the copy above kept), then takes the claim.
    scoped = "source=? AND item_type=? AND item_key=? AND connection_id=?"
    for link in conn.execute(
        "SELECT url, title, kind, source, item_type, item_key, connection_id FROM task_links WHERE task_id=? "
        "AND is_primary=1 AND source IS NOT NULL",
        (a["id"],),
    ).fetchall():
        item = (link["source"], link["item_type"], link["item_key"], link["connection_id"])
        conn.execute(f"UPDATE task_links SET is_primary=0 WHERE task_id=? AND {scoped}", (a["id"], *item))
        if not conn.execute(f"SELECT 1 FROM task_links WHERE task_id=? AND {scoped}", (b["id"], *item)).fetchone():
            conn.execute(
                "INSERT INTO task_links (id, task_id, kind, url, title, added_by, created_at, source, item_type, "
                "item_key, connection_id) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (H.new_id(), b["id"], link["kind"], link["url"], link["title"], actor, ts, *item),
            )
        conn.execute(f"UPDATE task_links SET is_primary=1 WHERE task_id=? AND {scoped}", (b["id"], *item))
        # B may already sync through that link: release close-out owns the issue's status from now on.
        issue_sync.primary_claimed(conn, b["id"], actor)
    # A's open subtasks go under B before A closes, so the close finds none to close.
    moved: list[str] = []
    for child in _open_children(conn, a["id"]):
        _link_under(conn, actor, H.task(conn, child), b, ts)
        moved.append(child)
    TR.relate(conn, actor, a["id"], b["id"], "duplicate_of", mover=mover)
    # A's sync ends: B's copy of the link is a new row that no one consented to sync.
    issue_sync.detach_task(conn, a["id"], "merged", actor)
    note = duplicate_note(b)
    H.task_close(conn, actor, a["id"], note, mover=mover)
    H.task_comment(conn, actor, a["id"], note, wake=False)
    # The note on B: what came in, the comments left on A and each question that ended with it.
    came = [f'its request under "From {_num(a)}"'] if asked else []
    came += [f"{len(files)} of its files and pages, linked"] if files else []
    came += [_plural(len(added_labels), "label")] if added_labels else []
    came += [_plural(len(requesters), "requester")] if requesters else []
    came += [_plural(len(relations) + len(links), "related link")] if relations or links else []
    came += [_plural(len(moved), "open subtask") + " moved here"] if moved else []
    lines = [f"Merged {_num(a)} \"{a.get('title') or ''}\" into this task as its duplicate."]
    if came:
        lines.append("Added: " + "; ".join(came) + ".")
    if comments:
        lines.append(f"{_plural(comments, 'comment')} on [{_num(a)}](#/task/{a['id']}) stay there.")
    if asks:
        lines.append(f"Open questions on {_num(a)} ended with it; ask again if one still matters:")
        lines += [
            f"- {_ask_line(conn, ask, public=True)}"
            + (f" ({H.actor_name(conn, ask['person'])})" if ask.get("person") else "")
            for ask in asks
        ]
    if a.get("due_at"):
        lines.append(f"{_num(a)} was due {str(a['due_at'])[:10]}.")
    text = "\n".join(lines)
    if asked or files:
        text += "\n\n" + _from_section(a, files, asked)
    H.task_comment(conn, actor, b["id"], text, wake=False)
    E.tell_owner(conn, b["id"], text, f"merged:{a['id']}")
    H.event(conn, actor, "task.merge", a["id"], {"into": b["id"], "subtasks": moved, "owner": owner})
    return {"task": H.task(conn, b["id"]), "closed": H.task(conn, a["id"]), "note": text}
