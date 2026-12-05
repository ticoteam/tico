# pyright: strict
"""Tags: the tag rows, who may edit them, and the labels on a task.

`tag_create` and `tag_update` write a tag (a plain tag or a risk); `hydrate_task_tags` reads a task's tags onto its
row; `_set_task_tags`, `_label_writer` and `_create_labels` apply the label rules: a label Tico acts on is a mover's.

Split out of hubdb.py, which re-exports every name here, so `H.tag_create` and `from .hubdb import ...` callers are
unchanged. This module imports nothing from hubdb at load, so hubdb can import it; it reaches hubdb's names (its own
moved ones too) through `_H()` when it runs, so a test that patches `H.hydrate_task_tags` patches every caller.
"""

from typing import Any, cast

from . import hubdb_core
from .hubdb_core import TICO_ACTOR

_core: Any = hubdb_core  # its actor helpers are untyped: bound as Any, as strict modules read them
is_bot = _core.is_bot


# What hubdb re-exports: the private ones too, which hubdb itself and its callers use.
__all__ = [
    "tag",
    "tag_by_key",
    "TAG_KINDS",
    "DEFAULT_TAGS",
    "ensure_default_tags",
    "_tag_view",
    "tags",
    "tag_can_edit",
    "tag_create",
    "tag_update",
    "_tag_bot_writers",
    "_granted_labels",
    "TASK_TAGS_SQL",
    "hydrate_task_tags",
    "_set_task_tags",
    "_label_writer",
    "_held_labels",
    "_create_labels",
]


def _H() -> Any:
    from . import hubdb

    return hubdb


def tag(conn: Any, ident: Any):
    H = _H()
    row = H._one(conn, "SELECT * FROM tags WHERE id=? OR key=? ORDER BY id=? DESC LIMIT 1", (ident, ident, ident))
    return H._tag_view(row) if row else None


def tag_by_key(conn: Any, key: Any):
    H = _H()
    row = H._one(conn, "SELECT * FROM tags WHERE key=?", (key,))
    return H._tag_view(row) if row else None


# A tag's kind is set when it is made and never changes: '' for a plain tag, 'risk' for a risk (backend/risk.py).
TAG_KINDS = ("", "risk")

# Built-in company tags ensured on fresh and existing installs.
DEFAULT_TAGS: tuple[tuple[str, str], ...] = (("starred", "Starred"),)


def ensure_default_tags(conn: Any) -> None:
    """Seed built-in company tags idempotently without duplicating existing keys."""
    H = _H()
    ts = H.now()
    for key, label in DEFAULT_TAGS:
        if not H.tag_by_key(conn, key):
            conn.execute(
                "INSERT INTO tags(id,key,label,metadata,markdown,is_template,template_id,owner,kind,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (H.new_id(), key, label, "{}", "", 0, None, None, "", ts, ts),
            )


def _tag_view(row: Any):
    H = _H()
    value = dict(row)
    value["kind"] = value.get("kind") or ""
    value["metadata"] = H._json(value.pop("metadata"), {}) or {}
    value["is_template"] = bool(value["is_template"])
    value["bot_writers"] = H._json(value.get("bot_writers"), []) or []
    return value


def tags(conn: Any, is_template: Any = None):
    H = _H()
    where = "" if is_template is None else " WHERE is_template=?"
    args = () if is_template is None else (int(is_template),)
    return [H._tag_view(row) for row in conn.execute("SELECT * FROM tags" + where + " ORDER BY label,key", args)]


def tag_can_edit(conn: Any, actor: Any, row: Any, mover: Any = None):
    H = _H()
    if mover is None:
        mover = actor == TICO_ACTOR or H.can_move(conn, actor)
    return bool(mover or row.get("owner") == actor)


def tag_create(
    conn: Any,
    actor: Any,
    key: Any,
    label: Any = None,
    metadata: Any = None,
    markdown: Any = None,
    is_template: Any = False,
    template_id: Any = None,
    owner: Any = None,
    mover: Any = None,
    kind: Any = "",
):
    H = _H()
    H._writer(conn, actor)
    if kind not in H.TAG_KINDS:
        H.refuse(conn, actor, "kind", f"a tag's kind is one of {', '.join(repr(k) for k in H.TAG_KINDS)}")
    keys = H._labels([key])
    if not keys:
        H.refuse(conn, actor, "kind", "give the tag a key")
    key = keys[0]
    if H.tag_by_key(conn, key):
        H.refuse(conn, actor, "duplicate", f"tag {key} already exists")
    if not H.tag_can_edit(conn, actor, {"owner": owner}, mover):
        H.refuse(conn, actor, "identity", "create a tag you own, or ask a task mover")
    template = H.tag(conn, template_id) if template_id else None
    if template_id and (not template or not template["is_template"]):
        H.refuse(conn, actor, "kind", "make an instance from a template tag")
    if template and is_template:
        H.refuse(conn, actor, "kind", "a template instance is a task tag")
    defaults = dict(template["metadata"]) if template else {}
    defaults.update(metadata or {})
    label = str(label if label is not None else template["label"] if template else key).strip()
    if not label:
        H.refuse(conn, actor, "kind", "give the tag a label")
    ts, ident = H.now(), H.new_id()
    conn.execute(
        "INSERT INTO tags(id,key,label,metadata,markdown,is_template,template_id,owner,kind,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (
            ident,
            key,
            label,
            H._dump(defaults),
            markdown if markdown is not None else template["markdown"] if template else "",
            int(is_template),
            template["id"] if template else None,
            owner,
            kind,
            ts,
            ts,
        ),
    )
    H.event(
        conn,
        actor,
        "tag.create",
        ident,
        {"key": key, "template_id": template["id"] if template else None, "kind": kind},
    )
    return H.tag(conn, ident)


def tag_update(
    conn: Any,
    actor: Any,
    ident: Any,
    version: Any,
    *,
    label: Any = None,
    metadata: Any = None,
    markdown: Any = None,
    owner: Any = None,
    bot_writers: Any = None,
    mover: Any = None,
):
    H = _H()
    H._writer(conn, actor)
    row = H.tag(conn, ident)
    if not row:
        H.refuse(conn, actor, "not-found", "no such tag")
    if not H.tag_can_edit(conn, actor, row, mover):
        H.refuse(conn, actor, "identity", "this tag is edited by its owner or a task mover")
    if bot_writers is not None:
        bot_writers = H._tag_bot_writers(conn, actor, row, bot_writers, mover)
    if row["version"] != version:
        H.refuse(conn, actor, "version_conflict", "Tag changed; fetch it and retry your update")
    fields = {
        k: v
        for k, v in (
            ("label", label),
            ("metadata", H._dump(metadata) if metadata is not None else None),
            ("markdown", markdown),
            ("owner", owner),
            ("bot_writers", H._dump(bot_writers) if bot_writers is not None else None),
        )
        if v is not None
    }
    if label is not None and not label.strip():
        H.refuse(conn, actor, "kind", "give the tag a label")
    if not fields:
        return row
    if "owner" in fields:
        fields["owner"] = fields["owner"] or None
    sets = ",".join(f"{name}=?" for name in fields)
    changed = conn.execute(
        f"UPDATE tags SET {sets},updated_at=?,version=version+1 WHERE id=? AND version=?",
        (*fields.values(), H.now(), row["id"], version),
    ).rowcount
    if not changed:
        H.refuse(conn, actor, "version_conflict", "Tag changed; fetch it and retry your update")
    H.event(conn, actor, "tag.update", row["id"], {"fields": list(fields), "version": version + 1})
    return H.tag(conn, row["id"])


def _tag_bot_writers(conn: Any, actor: Any, row: Any, writers: Any, mover: Any = None) -> list[Any]:
    """The bots that may attach and remove `row` on any task they can read (_label_writer). A grant reaches past the
    tasks a bot manages, so only a task mover sets it: the tag's owner, a bot among them, cannot grant itself. A label
    Tico acts on (WORKFLOW_LABELS) is never granted. An empty list revokes every grant."""
    H = _H()
    if mover is None:
        mover = actor == TICO_ACTOR or H.can_move(conn, actor)
    if not mover:
        H.refuse(conn, actor, "identity", "the bots that may set a tag are chosen by the Owner or an Admin")
    if row["key"] in H.WORKFLOW_LABELS and any(str(w).strip() for w in writers):
        H.refuse(conn, actor, "kind", f"{row['key']} changes how Tico runs a task, so only a person sets it")
    wanted: list[Any] = []
    for name in [w for w in writers if str(w).strip()]:  # `--bot-writers ''` on a command line revokes
        ident = H.resolve_actor(conn, str(name))
        if not is_bot(ident):
            H.refuse(conn, actor, "kind", f"{name} is not a bot on this team")
        if ident not in wanted:
            wanted.append(ident)
    return sorted(wanted)


def _granted_labels(conn: Any, actor: Any, row: Any, keys: Any) -> set[Any]:
    """The labels in `keys` that a mover let `actor` set on any task it can read (tags.bot_writers)."""
    H = _H()
    if not is_bot(actor) or not keys or not H.task_private_readable(conn, actor, row):
        return set()
    granted: set[Any] = set()
    for key in keys:
        found = H.tag_by_key(conn, key)
        if found and actor in found["bot_writers"] and key not in H.WORKFLOW_LABELS:
            granted.add(key)
    return granted


TASK_TAGS_SQL = (
    "SELECT tags.*,task_tags.task_id FROM task_tags JOIN tags ON tags.id=task_tags.tag_id "
    "WHERE task_tags.task_id IN (%s) ORDER BY task_tags.rowid"
)


def hydrate_task_tags(conn: Any, rows: Any):
    """Read tag display data for a page in one query, including rows from older readers."""
    H = _H()
    by_id = {row["id"]: row for row in rows}
    for row in rows:
        row["tags"] = []
    if by_id:
        marks = ",".join("?" * len(by_id))
        from .read_cache import rows as cached_rows  # pyright: ignore[reportUnknownVariableType]

        for row in cast(Any, cached_rows)(conn, H.TASK_TAGS_SQL % marks, tuple(by_id)):
            value = H._tag_view(row)
            by_id[value.pop("task_id")]["tags"].append(value)


def _set_task_tags(conn: Any, actor: Any, task_id: Any, labels: Any, note: Any = ""):
    H = _H()
    keys, resolved = H._labels(labels), cast("list[tuple[Any, Any]]", [])
    for key in keys:
        row = H.tag_by_key(conn, key)
        if row and row["is_template"]:
            H.refuse(conn, actor, "kind", f"{key} is a template; make an instance to put on a task")
        resolved.append((key, row))
    task_row = H.task(conn, task_id)
    old = H.task_labels(task_row)
    old_ids = {r[0] for r in conn.execute("SELECT tag_id FROM task_tags WHERE task_id=?", (task_id,))}
    wanted, ordered = cast("set[Any]", set()), cast("list[Any]", [])
    for key, row in resolved:
        # Unknown legacy label keys still create plain tags for every existing task writer.
        row = row or H.tag_create(conn, actor, key, owner=actor, mover=True)
        wanted.add(row["id"])
        ordered.append(row["id"])
    conn.execute("DELETE FROM task_tags WHERE task_id=?", (task_id,))
    for ident in ordered:
        conn.execute("INSERT INTO task_tags(task_id,tag_id) VALUES(?,?)", (task_id, ident))
        if ident not in old_ids:
            H.event(conn, actor, "tag.attach", ident, {"task_id": task_id})
    for ident in old_ids - wanted:
        H.event(conn, actor, "tag.detach", ident, {"task_id": task_id})
    if old != keys:
        H._task_event(conn, task_id, actor, "labels", H._dump(old), H._dump(keys), note)


def _label_writer(conn: Any, actor: Any, row: Any, labels: Any):
    """A bot that is not a mover changing labels on `row` (task_update): it may change a classification label
    on a task it manages, one it owns or asked for or whose pipeline it manages or owns, and nothing
    else. A label Tico acts on (WORKFLOW_LABELS) stays a mover's. Refused as rule `label`, which counts once per task
    an hour (_escalate)."""
    H = _H()
    keys = H._labels(labels)
    changed = sorted(set(keys) ^ set(H.task_labels(row)))
    granted = H._granted_labels(conn, actor, row, changed)
    changed = [k for k in changed if k not in granted]
    if not changed:
        return
    if not H.task_participant(conn, actor, row) and not H.task_pipeline_head(conn, actor, row):
        H.refuse(
            conn,
            actor,
            "label",
            f"{H.actor_name(conn, actor)} changes labels only on a task it owns, asked for, whose party it manages or "
            f"whose pipeline it manages or owns; labels on {row['id']} are changed by the Owner or an Admin",
            task=row["id"],
        )
    flow = [k for k in changed if k in H.WORKFLOW_LABELS]
    if flow:
        rest = [k for k in changed if k not in flow]
        H.refuse(
            conn,
            actor,
            "label",
            H._held_labels(flow) + (f". {', '.join(rest)} you may change on its own" if rest else ""),
            task=row["id"],
        )


def _held_labels(flow: Any):
    """The clause of a `label` refusal for `flow`, the labels Tico acts on."""
    return (
        f"{', '.join(flow)} {'changes' if len(flow) == 1 else 'change'} how Tico runs the task, so "
        f"the Owner or an Admin changes {'it' if len(flow) == 1 else 'them'}"
    )


def _create_labels(conn: Any, actor: Any, keys: Any):
    """A bot that is not a mover creating a task with `keys` (task_create): _label_writer's rule for the new task.
    A classification label goes on as before; a label Tico acts on stays a mover's, refused before anything is
    written. Refused as rule `label`."""
    H = _H()
    flow = [k for k in keys if k in H.WORKFLOW_LABELS]
    if flow:
        rest = [k for k in keys if k not in flow]
        H.refuse(
            conn,
            actor,
            "label",
            H._held_labels(flow) + (f". {', '.join(rest)} you may set on its own" if rest else ""),
        )
