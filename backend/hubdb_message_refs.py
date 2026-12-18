# pyright: strict
"""Message refs: the task a message names, in Python and as SQL.

A bot writes `refs` freely, so `refs.task` may be a string or a list; `_task_ref` and its SQL twins read either.
The job queries splice `MESSAGE_TASK_SQL` and `unheld_sql` to find the task a queued run is for.

Split out of hubdb.py, which re-exports every name here, so `H.refs_task_id` and `from .hubdb import ...` callers are
unchanged. This module imports nothing from hubdb at load, so hubdb can import it; `typed_by_person_sql` reads
hubdb's `OWN_HAND_VIA` through `_H()` when it runs.
"""

from typing import Any, cast

# What hubdb re-exports: the private ones too, which hubdb itself and its callers use.
__all__ = [
    "_task_ref",
    "refs_task_id",
    "message_task_id",
    "_task_ref_sql",
    "task_ref_sql",
    "ref_task_id_sql",
    "unheld_sql",
    "MESSAGE_TASK_SQL",
    "in_person_name_sql",
    "typed_by_person_sql",
]


def _H() -> Any:
    from . import hubdb

    return hubdb


def _task_ref(value: Any):
    """One task id out of a ref a bot wrote: a string, or the first string of a list.

    `refs` is a free-form dict, and bots have been sending `{"task": ["<id>"]}` for a while. Binding that list straight into SQL raised sqlite3.ProgrammingError inside
    `jobs/claim` and stalled every claim on the runner whose queue it headed.
    """
    if isinstance(value, (list, tuple)):
        value = next((v for v in cast("list[Any]", value) if isinstance(v, str) and v.strip()), None)
    return value.strip() if isinstance(value, str) and value.strip() else None


def refs_task_id(refs: Any):
    """The task a message's refs name, as one id or None: `refs.task`, else `refs.task_id`, read by `_task_ref` (so a
    list names its first task, and anything else is no task). Callers that bind it into SQL or a reach check use this."""
    refs = cast("dict[str, Any]", refs) if isinstance(refs, dict) else {}
    return _task_ref(refs.get("task")) or _task_ref(refs.get("task_id"))


def message_task_id(message: dict[str, Any] | None, conversation: dict[str, Any] | None = None):
    """The task a message is about: refs on the message, else a dedicated task conversation."""
    return refs_task_id((message or {}).get("refs") or {}) or _task_ref((conversation or {}).get("task_id"))


def _task_ref_sql(path: Any):
    """The SQL twin of `_task_ref` for one `$.key` of `m.refs`: an array yields its first element. A query that reads
    the message alone reads `message_refs.ref_task_id` (migration 0051), the same value for `$.task`; this stays for
    MESSAGE_TASK_SQL, which callers splice under other aliases."""
    return (
        f"CASE WHEN json_type(m.refs,'{path}')='array' THEN json_extract(m.refs,'{path}[0]') "
        f"ELSE json_extract(m.refs,'{path}') END"
    )


def task_ref_sql(column: Any, key: Any = "$.task"):
    """SQL predicate: the JSON in `column` names the task whose id is bound to the two `?` at `key`, either as that
    string or as an element of an array. A list names every task in it, so this matches any element, where `_task_ref`
    (Python) and `message_refs.ref_task_id` read the first. Both `?` take the same id. The string arm is the expression
    an index on json_extract(column, key) is built on; the array arm is not indexable."""
    return (
        f"(json_extract({column},'{key}')=? OR (json_type({column},'{key}')='array' AND EXISTS "
        f"(SELECT 1 FROM json_each({column},'{key}') WHERE value=?)))"
    )


def ref_task_id_sql(alias: Any = "m", param: Any = ":task"):
    """SQL predicate over a `message_refs` row: `{alias}.ref_task_id` is the task bound to `param` (a named parameter),
    read through the index on json_extract(refs,'$.task'). `ref_task_id` alone is a CASE the planner can't search,
    so it reads every message. A string ref is that index's value; a list whose first element is the task is a JSON
    text starting `["<id>"` (task ids need no JSON escaping), a range of it. `ref_task_id` stays in the
    predicate: the ranges only narrow the search."""
    ref = f"json_extract({alias}.refs,'$.task')"
    return (
        f"({ref}={param} OR ({ref}>='[\"'||{param}||'\"' AND {ref}<'[\"'||{param}||'#')) "
        f"AND {alias}.ref_task_id={param}"
    )


# Job/status SQL: the queued message names the task; a dedicated task thread still has task_id.
# A job a wake preset holds (backend/wake_presets.py) is queued but starts no run until its batch is let go: a check
# for a run already waiting, before it writes an immediate wake, counts only the jobs that are not held.
def unheld_sql(alias: Any = "j"):
    return f"coalesce({alias}.held,0)=0"


MESSAGE_TASK_SQL = f"coalesce({_task_ref_sql('$.task')}, {_task_ref_sql('$.task_id')}, cv.task_id)"


def in_person_name_sql(alias: Any = "m"):
    """SQL (in_person_name over a row): the message `alias` is in a person's name, typed by them or written for them,
    or Tico's carrier of one."""
    return (
        f"({alias}.sender_id LIKE 'human:%' OR ({alias}.sender_id='keeper' "
        f"AND json_extract({alias}.refs,'$.carries') IS NOT NULL AND json_extract({alias}.refs,'$.from') LIKE 'human:%'))"
    )


def typed_by_person_sql(alias: Any = "m"):
    """SQL (typed_by_person over a row): in a person's name and not delegated (refs.via empty or one of OWN_HAND_VIA)."""
    H = _H()
    own = ",".join(f"'{v}'" for v in H.OWN_HAND_VIA)
    return f"({in_person_name_sql(alias)} AND coalesce(json_extract({alias}.refs,'$.via'),'') IN ('',{own}))"
