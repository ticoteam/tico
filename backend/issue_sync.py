# pyright: strict
"""Two-way issue sync, the engine's first wave: pairs, consent and the guards that end a pair.

A pair joins one task to one outside issue through one of the task's typed links (backend/item_sources), linked through
a record integration of a provider in backend/issue_sync_providers.py (Jira; another tracker registers its own). Nothing
here, in the tables or in the routes names one tracker. Its `generation` starts at 1 for a task and issue never paired before and goes up on
every detach and every new consent for the same task or issue, so work begun under an older generation can tell it is
stale. One task has at most one live pair (`active` or `paused`), and so has one issue across every connection on its
site: the partial unique indexes of migration 20261130230036_issue_sync hold both.

Consent (`POST /api/v2/tasks/{tid}/links/{lid}/sync`) is a person's, in two steps. `dry_run` shows what pairing would
do: who reads the task in Tico and who reads the issue outside, the title and status each side starts with, whether a
status map covers the task's pipeline, and whether release close-out owns the issue's status (a Jira issue the task was
filed for, its primary link). Without a map, or under close-out, only the title is offered. The preview carries a
`consent_hash`; the person sends it back to consent, and a preview that has changed since (a new reader, a new map, a
new title) is refused, so they consent to what they saw. Consent creates the pair with its owner (the person), the
time and the hash, and one row per field: `synced` where both sides start the same, `conflict` (with `needs_owner`)
where they differ, `pending` where the outside value is not read yet, `off` for a field not synced.

Both steps refuse, before anything is written:
- a Counsel page copy (backend/counsel.py `page_copies`): its title is a document's words;
- a link that is not an issue of a registered provider, or whose connection is not that provider's record integration
  with a shared read and write key (a person's or a bot's own key never syncs);
- a caller who may not edit and move the task, or who holds less than Read and write on the connection's write key;
- a link on another tenant than its connection's (`tenant_mismatch`: a Jira site), and a task or issue that already has a live pair.

A pair ends (`detach`: state `detached`, its generation raised, the reason kept) in app code, in the transaction of the
change that ends it: the link removed (hubdb_tasks.task_unlink), the task deleted (task_delete.delete_tasks) or merged
away (task_merge.merge: the surviving task's copy of the link has no pair), its connection deleted or replaced
(api_tools.delete_tool, tool_settings), a Counsel scrub of the task (counsel.scrub_page_task), and an HTML file published
as a page while a Counsel read task holds it (`page_published`), which makes that task a page copy.

The owner answers for a pair's conflicts. When they leave or are archived (`owner_gone`), the pair passes to the task's
owner, else its requester, else the company owner or an Admin, whoever is still here first; with none, it is paused.
"""

import hashlib
import json
import sqlite3
from typing import Any, cast

from . import issue_sync_providers as P
from .store import H as _H
from .store import Problem

H: Any = _H
Row = dict[str, Any]

FIELDS = ("title", "status")
LIVE = "state <> 'detached'"
NOT_A_PERSON = "Only a person consents to syncing a task with an outside issue"


def _rows(c: Any, sql: str, args: tuple[Any, ...] | list[Any] = ()) -> list[Row]:
    return [dict(r) for r in c.execute(sql, args).fetchall()]


def _one(c: Any, sql: str, args: tuple[Any, ...] | list[Any] = ()) -> Row | None:
    found = c.execute(sql, args).fetchone()
    return dict(found) if found else None


def live_pair(c: Any, task_id: str) -> Row | None:
    """The task's live pair (active or paused), or None."""
    return _one(c, f"SELECT * FROM issue_sync_pairs WHERE task_id=? AND {LIVE}", (task_id,))


# ----------------------------------------------------------------------------- ending a pair


def _detach(c: Any, actor: str, where: str, args: tuple[Any, ...], reason: str) -> list[str]:
    """Detach every live pair `where` picks; the ids detached."""
    found = _rows(c, f"SELECT id, task_id FROM issue_sync_pairs WHERE {LIVE} AND ({where})", args)
    now = H.now()
    for pair in found:
        c.execute(
            "UPDATE issue_sync_pairs SET state='detached', generation=generation+1, detached_at=?, detached_reason=? "
            "WHERE id=?",
            (now, reason, pair["id"]),
        )
        H.event(c, actor, "issue_sync.detached", pair["task_id"], {"pair": pair["id"], "reason": reason})
    return [str(p["id"]) for p in found]


def detach_task(c: Any, task_id: str, reason: str, actor: str | None = None) -> list[str]:
    """End the task's live pair: deleted, merged away, scrubbed or stopped."""
    return _detach(c, actor or H.TICO_ACTOR, "task_id=?", (task_id,), reason)


def detach_link(c: Any, link_id: str, reason: str, actor: str | None = None) -> list[str]:
    """End the pair consented on this link, before the link goes."""
    return _detach(c, actor or H.TICO_ACTOR, "link_id=?", (link_id,), reason)


def detach_connection(c: Any, connection_id: str, reason: str, actor: str | None = None) -> list[str]:
    """End every pair through this connection, deleted or replaced by another."""
    return _detach(c, actor or H.TICO_ACTOR, "connection_id=?", (connection_id,), reason)


def primary_claimed(c: Any, task_id: str, actor: str | None = None) -> bool:
    """Call once a link of the task became its primary link (a create's claim, a merge): if the task syncs through
    that link, release close-out owns the issue's status from now on, so the pair's status field goes off. Whether
    it did."""
    pair = _one(
        c,
        f"SELECT p.id, p.provider FROM issue_sync_pairs p JOIN task_links l ON l.id = p.link_id WHERE p.task_id=? "
        f"AND p.{LIVE} AND l.is_primary=1",
        (task_id,),
    )
    provider = P.get(str(pair["provider"])) if pair else None
    if not pair or provider is None or not provider.closeout:
        return False
    off = c.execute(
        "UPDATE issue_sync_fields SET state='off', reason='release_closeout', needs_owner=0, updated_at=? "
        "WHERE pair_id=? AND field='status' AND NOT (state='off' AND reason='release_closeout')",
        (H.now(), pair["id"]),
    ).rowcount
    c.execute("UPDATE issue_sync_pairs SET map_id=NULL WHERE id=?", (pair["id"],))
    if off:
        H.event(
            c,
            actor or H.TICO_ACTOR,
            "issue_sync.status_off",
            task_id,
            {"pair": pair["id"], "reason": "release_closeout"},
        )
    return bool(off)


def connection_changed(c: Any, connection_id: str, actor: str | None = None) -> list[str]:
    """Call after any change to a connection or its keys: once it is no longer a record integration with a shared read
    and write key (its record owner cleared, it became Only listed, its key deleted or lowered, ...), its pairs end."""
    live = _one(c, f"SELECT provider FROM issue_sync_pairs WHERE connection_id=? AND {LIVE} LIMIT 1", (connection_id,))
    if not live:
        return []
    provider = P.get(str(live["provider"]))
    if provider is not None and provider.writable(c, connection_id):
        return []
    return detach_connection(c, connection_id, "not_a_record_integration", actor)


def page_published(c: Any, file_id: str, actor: str | None = None) -> list[str]:
    """`file_id` is a page now: a Counsel read task holding it is a page copy (counsel.page_copies), so its pair ends in
    the same transaction."""
    return _detach(
        c,
        actor or H.TICO_ACTOR,
        "task_id IN (SELECT task_id FROM rule_reads WHERE file_id=?)",
        (file_id,),
        "counsel_page_copy",
    )


# ----------------------------------------------------------------------------- the owner


def _present(c: Any, actor: str) -> bool:
    """Whether `actor` is still here: a person on the roster who has not left and may sign in, a bot not archived."""
    if not actor:
        return False
    if H.is_human(actor):
        from . import auth as _auth

        auth: Any = _auth
        pid = H.actor_id(actor)
        found = c.execute("SELECT 1 FROM humans WHERE id=?", (pid,)).fetchone()
        return found is not None and not auth.standing(c, pid)
    if H.is_bot(actor):
        found = c.execute("SELECT state FROM bots WHERE id=?", (H.actor_id(actor),)).fetchone()
        return found is not None and found[0] != "archived"
    return False


def _admins(c: Any) -> list[str]:
    """The company owner, then each Admin, as people on the roster."""
    from . import access

    out: list[str] = []
    for email in access.owner_and_admin_emails(c):
        found = c.execute("SELECT id FROM humans WHERE lower(email)=? ORDER BY id LIMIT 1", (email,)).fetchone()
        if found:
            out.append("human:" + str(found[0]))
    return out


def fallback_owner(c: Any, task_id: str, gone: str = "") -> str:
    """Who answers for a pair whose owner is gone: the task's owner, else its requester, else the company owner or an
    Admin, the first still here and not `gone` (one leaving, whose roster row is saved after this); '' for none."""
    task: Row = H.task(c, task_id) or {}
    for actor in (task.get("owner_id"), task.get("requester_id"), *_admins(c)):
        if actor and actor != gone and _present(c, str(actor)):
            return str(actor)
    return ""


def owner_gone(c: Any, actor: str) -> int:
    """Each live pair `actor` owned passes to `fallback_owner`, or is paused when no one is left; how many changed.
    Call it when `actor` is removed, leaves, may no longer sign in, or is archived."""
    changed = 0
    for pair in _rows(c, f"SELECT id, task_id FROM issue_sync_pairs WHERE owner=? AND {LIVE}", (actor,)):
        heir = fallback_owner(c, str(pair["task_id"]), actor)
        if heir:
            c.execute("UPDATE issue_sync_pairs SET owner=? WHERE id=?", (heir, pair["id"]))
        else:
            c.execute("UPDATE issue_sync_pairs SET state='paused' WHERE id=?", (pair["id"],))
        H.event(c, H.TICO_ACTOR, "issue_sync.owner", pair["task_id"], {"pair": pair["id"], "was": actor, "now": heir})
        changed += 1
    return changed


# ----------------------------------------------------------------------------- consent


def person(who: Any) -> str:
    """The person consenting: signed in as themselves. A bot, Agent Ops or a page chat acting for them is refused."""
    if (
        who.role not in ("owner", "human")
        or not H.is_human(who.actor)
        or getattr(who, "via", "")
        or getattr(who, "task_actor", "")
        or getattr(who, "support", "")
        or getattr(who, "view", "")
    ):
        raise Problem("forbidden", NOT_A_PERSON, 403)
    return str(who.actor)


def _write_level(c: Any, provider: P.Provider, connection_id: str, actor: str) -> str | None:
    """`actor`'s level on the key a write through the connection goes with (as outbound_jira._level)."""
    from . import api_tools as _api_tools
    from . import credentials as _credentials

    tools: Any = _api_tools
    vault: Any = _credentials
    key = provider.write_key(c, connection_id)
    grant = vault.effective_grant(c, key["id"], tools.subject_of(c, actor)) if key is not None else None
    if grant is None:
        return None
    return "read" if grant["access_level"] == "read" else "read_write"


def _tico_readers(c: Any, task: Row) -> Row:
    """Who reads the task in Tico: everyone in the company, or a private task's parties and named readers."""
    if not task.get("private"):
        return {"private": False, "who": "everyone in the company"}
    named: list[Any] = [task.get("owner_id"), task.get("requester_id"), *(H._json(task.get("readers"), []) or [])]
    readers = sorted({str(r) for r in named if r})
    return {"private": True, "who": "its owner, requester, their managers and named readers", "readers": readers}


def _map_for(c: Any, task: Row, provider: str, connection_id: str, scope: str) -> Row | None:
    """The status map for the task's pipeline on this connection: the issue's own scope first, else the whole
    connection's. Only a map with at least one row counts."""
    return _one(
        c,
        "SELECT m.* FROM issue_sync_maps m WHERE m.pipeline_id=? AND m.provider=? AND m.connection_id=? "
        "AND m.scope IN (?, '') AND EXISTS (SELECT 1 FROM issue_sync_map_rows r WHERE r.map_id=m.id) "
        "ORDER BY m.scope = '' LIMIT 1",
        (task.get("pipeline_id") or "", provider, connection_id, scope),
    )


def _remote(c: Any, link: Row) -> Row:
    """The issue as Tico last read it (item_metadata): its title, status name and status id, None where not read."""
    found = _one(
        c,
        "SELECT title, fields FROM item_metadata WHERE source=? AND item_type=? AND item_key=? AND connection_id=?",
        (link["source"], link["item_type"], link["item_key"], link["connection_id"]),
    )
    fields: Row = json.loads(found["fields"] or "{}") if found else {}
    return {"title": (found or {}).get("title"), "status": fields.get("status"), "status_id": fields.get("status_id")}


def _start(c: Any, task: Row, link: Row, map_row: Row | None) -> Row:
    """What each side starts with, field by field: Tico's value, the outside value, and whether they differ (None
    while the outside value is not read)."""
    remote = _remote(c, link)
    title = str(task.get("title") or "")
    start: Row = {
        "title": {
            "tico": title,
            "remote": remote["title"],
            "differs": None if remote["title"] is None else remote["title"] != title,
        }
    }
    stage = _stage(c, str(task.get("stage_id") or ""))
    wanted = (
        _one(
            c,
            "SELECT status_id, status_name FROM issue_sync_map_rows WHERE map_id=? AND stage_id=? AND outbound=1",
            (map_row["id"], task.get("stage_id") or ""),
        )
        if map_row
        else None
    )
    start["status"] = {
        "tico": (stage or {}).get("name"),
        "maps_to": (wanted or {}).get("status_name"),
        "remote": remote["status"],
        "differs": _status_differs(wanted, remote),
    }
    return start


def _status_differs(wanted: Row | None, remote: Row) -> bool | None:
    """Whether the outside status is not the one the task's stage maps to: by status id where the read names one, by
    name where the rule names one, else None (unknown until a read with an id)."""
    if wanted is None or remote["status"] is None:
        return None
    if remote.get("status_id"):
        return str(wanted["status_id"]) != str(remote["status_id"])
    if not wanted.get("status_name"):
        return None
    return str(wanted["status_name"]).lower() != str(remote["status"]).lower()


def _stage(c: Any, stage_id: str) -> Row | None:
    from . import task_engine

    return task_engine.stage(c, stage_id) if stage_id else None


def _may_edit_and_move(c: Any, actor: str, task: Row) -> bool:
    """A party to the task (its owner, its requester, or someone over them) or someone who may move it."""
    from . import task_rights as _task_rights

    rights: Any = _task_rights
    return bool(rights.participant(c, actor, task) or rights.mover(c, actor, task))


def _check(c: Any, who: Any, task: Row, link: Row) -> Row:
    """Every refusal, before anything is written; the pair's identity (provider, connection, tenant, issue)."""
    from . import counsel as _counsel

    counsel: Any = _counsel
    actor = person(who)
    H._task_private_writer(c, actor, task)
    if not _may_edit_and_move(c, actor, task):
        raise Problem("forbidden", "Only someone who may edit and move this task syncs it", 403)
    if counsel.page_copies(c).get(task["id"]):
        raise Problem("counsel_page_copy", "A task copied from a page for the Rules Owner never syncs outside", 409)
    found, connection_id = P.get(str(link.get("source") or "")), str(link.get("connection_id") or "")
    if found is None or link.get("item_type") != found.item_type or not connection_id:
        raise Problem("not_an_issue", "Only an outside issue linked through its connection syncs", 422)
    provider: P.Provider = found
    if not provider.writable(c, connection_id):
        raise Problem(
            "record_integration",
            "Syncing goes only through a company record integration with a shared read and write key, never a "
            "person's or a bot's own key",
            422,
        )
    if _write_level(c, provider, connection_id, actor) != "read_write":
        raise Problem(
            "forbidden", "Syncing through this connection needs Read and write on it: ask for it in Tools", 403
        )
    tenant = provider.tenant(c, connection_id)
    if not tenant or provider.tenant_of(link) != tenant:
        raise Problem("tenant_mismatch", "This link is on another site or workspace than its connection", 409)
    key = str(link["item_key"])
    if live_pair(c, str(task["id"])):
        raise Problem("already_paired", "This task already syncs with an outside issue", 409)
    if _one(
        c,
        f"SELECT 1 FROM issue_sync_pairs WHERE provider=? AND tenant_id=? AND external_id=? AND {LIVE}",
        (provider.name, tenant, key),
    ):
        raise Problem("issue_already_paired", "Another task already syncs with this issue", 409)
    return {"provider": provider.name, "connection_id": connection_id, "tenant_id": tenant, "external_id": key}


def _generation(c: Any, task: Row, ident: Row) -> int:
    """The generation a new pair starts at: one past every earlier pair of this task or this issue."""
    previous = c.execute(
        "SELECT MAX(generation) FROM issue_sync_pairs WHERE task_id=? OR (provider=? AND tenant_id=? AND external_id=?)",
        (task["id"], ident["provider"], ident["tenant_id"], ident["external_id"]),
    ).fetchone()[0]
    return int(previous or 0) + 1


def _map_rules(c: Any, map_id: str) -> list[Row]:
    """A status map's rows in one order, so the preview names the rules themselves and not only the map's id."""
    return [
        dict(r)
        for r in c.execute(
            "SELECT stage_id, status_id, status_name, category, inbound, outbound FROM issue_sync_map_rows "
            "WHERE map_id=? ORDER BY stage_id, status_id, inbound, outbound",
            (map_id,),
        ).fetchall()
    ]


def _preview(c: Any, who: Any, task: Row, link: Row, ident: Row, title_only: bool) -> Row:
    """What consent would do, and the hash that names it. The hash covers who consents, the generation the pair would
    start at, the fields chosen and the map's rules: a stop, a changed map or another choice needs a new preview."""
    provider = P.get(str(ident["provider"]))
    assert provider is not None  # _check found it
    scope = provider.scope(str(ident["external_id"]))
    map_row = _map_for(c, task, ident["provider"], ident["connection_id"], scope)
    locked = (
        "release_closeout"
        if link.get("is_primary") and provider.closeout
        else "no_status_map"
        if map_row is None
        else "title_only"
        if title_only
        else None
    )
    view: Row = {
        "task_id": task["id"],
        "link_id": link["id"],
        **ident,
        "by": person(who),
        "generation": _generation(c, task, ident),
        "readers": {
            "tico": _tico_readers(c, task),
            "outside": {
                "provider": ident["provider"],
                "site": ident["tenant_id"],
                "scope": scope,
                # Tico cannot list who reads an outside tracker: this is the scope, not a list of people.
                "estimate": True,
                "who": provider.audience,
            },
        },
        "start": _start(c, task, link, map_row),
        "map_id": map_row["id"] if map_row else None,
        "map_rules": _map_rules(c, str(map_row["id"])) if map_row and not locked else [],
        "fields": ["title"] if locked else list(FIELDS),
        "status_locked": locked,
    }
    digest = hashlib.sha256(json.dumps(view, sort_keys=True, default=str).encode()).hexdigest()
    return {**view, "consent_hash": digest}


def _field(pair_id: str, field: str, start: Row, on: bool, reason: str | None, now: str) -> tuple[Any, ...]:
    """A field's first row: synced where both sides start the same, a conflict for the owner where they differ,
    pending until the outside value is read, off when not synced."""
    if not on:
        return (pair_id, field, None, None, None, None, "off", reason, 0, now)
    local = start["tico"] if field == "title" else start["maps_to"]
    if start["differs"] is None:
        return (pair_id, field, None, None, local, start["remote"], "pending", None, 0, now)
    if start["differs"]:
        return (pair_id, field, None, None, local, start["remote"], "conflict", "start_differs", 1, now)
    return (pair_id, field, local, now, local, start["remote"], "synced", None, 0, now)


def sync(c: Any, who: Any, task: Row, link: Row, *, dry_run: bool, consent_hash: str = "", title_only: bool = False):
    """The preview (`dry_run`), or the pair consented to: refused unless `consent_hash` is the current preview's."""
    ident = _check(c, who, task, link)
    view = _preview(c, who, task, link, ident, title_only)
    if dry_run:
        return {"preview": view}
    if not consent_hash or consent_hash != view["consent_hash"]:
        raise Problem("preview_changed", "What syncing would do has changed: look at the preview again", 409)
    now, pair_id, owner = H.now(), H.new_id(), str(view["by"])
    status_on = "status" in view["fields"]
    try:
        c.execute(
            "INSERT INTO issue_sync_pairs(id, link_id, task_id, provider, connection_id, tenant_id, external_id, "
            "external_key, state, generation, owner, consented_at, consent_hash, map_id, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,'active',?,?,?,?,?,?)",
            (
                pair_id,
                link["id"],
                task["id"],
                ident["provider"],
                ident["connection_id"],
                ident["tenant_id"],
                ident["external_id"],
                ident["external_id"],
                view["generation"],
                owner,
                now,
                view["consent_hash"],
                view["map_id"] if status_on else None,
                now,
            ),
        )
    except sqlite3.IntegrityError:
        raise Problem("already_paired", "This task or issue already syncs", 409) from None
    off = view["status_locked"]
    for field in FIELDS:
        c.execute(
            "INSERT INTO issue_sync_fields(pair_id, field, base, base_at, local_seen, remote_seen, state, reason, "
            "needs_owner, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            _field(pair_id, field, view["start"][field], field == "title" or status_on, off, now),
        )
    H.event(c, owner, "issue_sync.paired", task["id"], {"pair": pair_id, "link": link["id"]})
    return {"pair": pair_view(c, pair_id)}


def stop(c: Any, who: Any, task: Row, link: Row) -> Row:
    """End the pair consented on this link: its owner, or anyone who may edit and move the task."""
    actor = str(who.actor)
    H._task_private_writer(c, actor, task)
    pair = _one(c, f"SELECT * FROM issue_sync_pairs WHERE link_id=? AND {LIVE}", (link["id"],))
    if not pair:
        raise Problem("not_found", "This link does not sync", 404)
    if actor != pair["owner"] and not _may_edit_and_move(c, actor, task):
        raise Problem("forbidden", "Only the pair's owner or someone who may edit and move this task stops it", 403)
    detach_link(c, str(link["id"]), "stopped", actor)
    return {"pair": pair_view(c, str(pair["id"]))}


def pair_view(c: Any, pair_id: str) -> Row:
    pair = _one(c, "SELECT * FROM issue_sync_pairs WHERE id=?", (pair_id,)) or {}
    pair["fields"] = _rows(
        c,
        "SELECT field, base, state, reason, needs_owner FROM issue_sync_fields WHERE pair_id=? ORDER BY field",
        (pair_id,),
    )
    return pair


# ----------------------------------------------------------------------------- status maps


def _map_rows(rows: list[Row]) -> list[tuple[Any, ...]]:
    out: list[tuple[Any, ...]] = []
    seen_out: set[str] = set()
    seen_in: set[str] = set()
    for row in rows:
        stage, status = str(row["stage_id"]), str(row["status_id"])
        inbound, outbound = int(bool(row.get("inbound"))), int(bool(row.get("outbound")))
        if outbound and stage in seen_out:
            raise Problem("map_rows", f"Stage {stage} maps out to one status only", 422)
        if inbound and status in seen_in:
            raise Problem("map_rows", f"Status {status} maps in to one stage only", 422)
        seen_out |= {stage} if outbound else set()
        seen_in |= {status} if inbound else set()
        out.append(
            (stage, status, str(row.get("status_name") or ""), str(row.get("category") or ""), inbound, outbound)
        )
    return out


def _may_map(c: Any, actor: str, pipeline_id: str) -> Row:
    from . import pipeline_settings, task_engine

    pipe = task_engine.pipeline(c, pipeline_id)
    if not pipe:
        raise Problem("not_found", "No such pipeline", 404)
    if not pipeline_settings.may_change(c, actor, pipe):
        raise Problem("forbidden", "Only someone who may change this pipeline maps its statuses", 403)
    return pipe


def save_map(c: Any, who: Any, body: Row, map_id: str | None = None) -> Row:
    """Create a status map, or replace the rows of one no live pair uses. Every stage is the pipeline's own."""
    from . import task_engine

    actor = person(who)
    if map_id:
        found = _one(c, "SELECT * FROM issue_sync_maps WHERE id=?", (map_id,))
        if not found:
            raise Problem("not_found", "No such status map", 404)
        body = {**found, "rows": body["rows"]}
    _may_map(c, actor, str(body["pipeline_id"]))
    provider = P.get(str(body["provider"]))
    if provider is None:
        raise Problem("provider", f"Sync knows these trackers: {', '.join(P.names())}", 422)
    if not provider.writable(c, str(body["connection_id"])):
        raise Problem("record_integration", f"A status map is for a {provider.label} record integration", 422)
    stages = {str(s["id"]) for s in task_engine.stages(c, str(body["pipeline_id"]))}
    rows = _map_rows(cast("list[Row]", body["rows"]))
    stray = sorted({r[0] for r in rows} - stages)
    if stray:
        raise Problem("map_rows", f"Not a stage of this pipeline: {', '.join(stray)}", 422)
    now = H.now()
    if not map_id:
        mid = str(H.new_id())
        try:
            c.execute(
                "INSERT INTO issue_sync_maps(id, pipeline_id, provider, connection_id, scope, created_by, updated_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (
                    mid,
                    body["pipeline_id"],
                    body["provider"],
                    body["connection_id"],
                    body.get("scope") or "",
                    actor,
                    now,
                ),
            )
        except sqlite3.IntegrityError:
            raise Problem(
                "map_exists", "This pipeline already has a status map for that connection and scope", 409
            ) from None
    else:
        mid = map_id
        _not_in_use(c, mid)
        c.execute("UPDATE issue_sync_maps SET updated_at=? WHERE id=?", (now, mid))
        c.execute("DELETE FROM issue_sync_map_rows WHERE map_id=?", (mid,))
    c.executemany(
        "INSERT INTO issue_sync_map_rows(map_id, stage_id, status_id, status_name, category, inbound, outbound) "
        "VALUES (?,?,?,?,?,?,?)",
        [(mid, *row) for row in rows],
    )
    H.event(c, actor, "issue_sync.map_saved", mid, {"pipeline": body["pipeline_id"], "rows": len(rows)})
    return map_view(c, mid)


def delete_map(c: Any, who: Any, map_id: str) -> Row:
    """Remove a status map no live pair uses."""
    actor = person(who)
    found = _one(c, "SELECT * FROM issue_sync_maps WHERE id=?", (map_id,))
    if not found:
        raise Problem("not_found", "No such status map", 404)
    _may_map(c, actor, str(found["pipeline_id"]))
    _not_in_use(c, map_id)
    c.execute("DELETE FROM issue_sync_maps WHERE id=?", (map_id,))
    H.event(c, actor, "issue_sync.map_deleted", map_id, {"pipeline": found["pipeline_id"]})
    return {"deleted": map_id}


def _not_in_use(c: Any, map_id: str) -> None:
    """A live pair keeps the rules it was consented to: its map is neither replaced nor deleted under it."""
    if c.execute(f"SELECT 1 FROM issue_sync_pairs WHERE map_id=? AND {LIVE}", (map_id,)).fetchone():
        raise Problem("map_in_use", "A task syncs its status through this map: stop that first", 409)


def map_view(c: Any, map_id: str) -> Row:
    found = _one(c, "SELECT * FROM issue_sync_maps WHERE id=?", (map_id,)) or {}
    found["rows"] = _rows(
        c,
        "SELECT stage_id, status_id, status_name, category, inbound, outbound FROM issue_sync_map_rows "
        "WHERE map_id=? ORDER BY stage_id, status_id",
        (map_id,),
    )
    return found


def maps(c: Any, pipeline_id: str) -> list[Row]:
    ids = [
        str(r[0]) for r in c.execute("SELECT id FROM issue_sync_maps WHERE pipeline_id=? ORDER BY id", (pipeline_id,))
    ]
    return [map_view(c, i) for i in ids]
