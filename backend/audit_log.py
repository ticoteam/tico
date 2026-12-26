"""One audit trail for the redesign's settings: task caps, spend limits, groups and automations.

Every change writes one row with who made it, the object it changed (`<kind>:<id>`, e.g. `task_cap:<id>`,
`automation:<id>`) and the whole object before and after (null when created or deleted), in the same transaction as
the change, so a change without its row cannot exist. Rows are never edited or pruned: the table is migration 0001 and
its append-only triggers are migration 0010 (backend/migrations).
"""

import json

from fastapi import Request

from . import api_routing
from .deps import Injected
from .store import H, encode
from .api_contract import api_v2

LIMIT = 50
LIST_BYTES = 262_144  # as the automations list: a page stays under 256 KB


def write(c, actor, obj, before, after, via=None):
    """Record one change. `via` names who acted for the actor (Agent Ops for a person, an approval id)."""
    row_id = H.new_id()
    c.execute(
        "INSERT INTO audit_log VALUES(?,?,?,?,?,?,?)",
        (
            row_id,
            H.now(),
            actor,
            obj,
            None if before is None else encode(before),
            None if after is None else encode(after),
            via,
        ),
    )
    return row_id


def _row(r):
    return {
        "id": r["id"],
        "created_at": r["created_at"],
        "actor": r["actor"],
        "object": r["object"],
        "via": r["via"],
        "before": None if r["before"] is None else json.loads(r["before"]),
        "after": None if r["after"] is None else json.loads(r["after"]),
    }


def rows(c, obj=None, actor=None, limit=LIMIT, before=None, versions=False, who=None, present=None):
    """Newest first, paged by `before`: the last row's `<at>|<id>`, so rows sharing a time are never skipped. A page
    stops at LIST_BYTES too (a row carries whole objects), and the next page starts at the first row it left out.
    `versions`: only the rows whose object carries a version (an org rule's own, not its due dates')."""
    sql, args = "SELECT * FROM audit_log WHERE 1=1", []
    if versions:
        sql += " AND (json_extract(after,'$.version') IS NOT NULL OR json_extract(before,'$.version') IS NOT NULL)"
    # One object has a few dozen rows and one person up to half a million, so with both the unary plus keeps the page off
    # the actor's index: until that index had statistics the planner preferred it (1 to 30 s for one object's history).
    for column, value in (("object", obj), ("+actor" if obj else "actor", actor)):
        if value:
            sql += f" AND {column}=?"
            args.append(value)
    if who is not None:
        from . import channel_hooks, threads
        from .automations import INTAKE_AUTOMATION, readable_intake_ids

        inboxes = channel_hooks.mail().readable_intake_inboxes(c, who)
        sql += " AND (object NOT GLOB ? OR object IN (SELECT value FROM json_each(?)))"
        args += [
            "automation:" + INTAKE_AUTOMATION + "*",
            json.dumps(["automation:" + aid for aid in readable_intake_ids(c, who, inboxes=inboxes)]),
        ]
        sql += " AND " + threads.outside_audit_gate(
            "substr(audit_log.object,1,instr(audit_log.object,':')-1)",
            "substr(audit_log.object,instr(audit_log.object,':')+1)",
            "(SELECT value FROM json_each(?))",
        )
        args.append(json.dumps(sorted(inboxes)))

        # A person's read state and the instruction authorizing it are private, even on a shared thread.
        sql += (
            " AND NOT (object GLOB 'thread:*' AND via IS 'assistant' AND actor<>?"
            " AND coalesce(json_extract(after,'$.action'), '') IN ('read','read-all'))"
        )
        args.append(who.actor)
    if before:
        at, _, row_id = before.partition("|")
        # The bound on its own lets the page seek its place in the time index; the OR alone read and sorted every row
        # older than the cursor (27 s a page on a 1.2M-row log).
        sql += " AND created_at<=? AND (created_at<? OR id<?)"
        args += [at, at, row_id]
    limit = max(1, min(int(limit or LIMIT), 200))
    found = c.execute(sql + " ORDER BY created_at DESC, id DESC LIMIT ?", (*args, limit + 1)).fetchall()
    return page(found, limit, present=present)


def page(found, limit, *, present=None):
    """Apply the byte limit to events as presented to the reader."""
    shown, used = [], 256
    for stored in found[:limit]:
        row = _row(stored)
        if present is not None:
            row = present(row)
        size = len(json.dumps(row, default=str).encode()) + 1
        if shown and used + size > LIST_BYTES:
            break  # the first row of a page always fits
        used += size
        shown.append(row)
    last = shown[-1] if len(shown) < len(found) else None
    return {"rows": shown, "next": last and last["created_at"] + "|" + last["id"]}


router = api_routing.router()


@router.get(
    "/api/v2/audit",
    **api_v2(
        "Team",
        "listAudit",
        "Who changed caps, spend, groups and automations, newest first (owner: company; others: their own). "
        "Conversation intake and outside thread changes also require inbox access. Assistant thread reads are personal.",
        "AuditPage",
    ),
)
def audit_view(
    request: Request, deps: Injected, object: str | None = None, limit: int = LIMIT, before: str | None = None
):
    """Who changed what. The owner reads company changes; anyone else reads only their own changes.
    Intake and outside thread changes also require access to the inbox."""
    who = request.state.identity
    deps.auth.domain(who)
    from .org_rules import redact_audit
    from . import risk
    from . import channel_hooks

    with deps.store.read() as c:

        def present(event):
            if event["object"].startswith("mail_setup:"):
                return channel_hooks.mail().show_setup_event(c, deps.auth, who, event)
            return event

        mine = None if who.role == "owner" else who.actor
        page = rows(c, obj=object, actor=mine, limit=limit, before=before, who=who, present=present)
        redact_audit(c, deps.auth, who, page["rows"])
        risk.redact_audit(c, deps.auth, who, page["rows"])  # a matter's facts follow its task's privacy
        return page
