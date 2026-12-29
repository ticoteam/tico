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
status map covers the task's pipeline, and whether release close-out owns the issue's status (a Jira issue any task
was filed for: some task's primary link to the same issue on the same site, `closeout_owned`, whichever link this pair
goes through). Without a map, or under close-out, only the title is offered. The preview carries a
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
from collections.abc import Callable
from typing import Any, cast

from . import issue_sync_providers as P
from .store import H as _H
from .store import Problem

H: Any = _H
Row = dict[str, Any]

FIELDS = ("title", "status")
LIVE = "state <> 'detached'"
DONE = "__done__"  # a status map row's stage for "done", in whatever stage the pipeline ends a done task
NOT_A_PERSON = "Only a person consents to syncing a task with an outside issue"


def _rows(c: Any, sql: str, args: tuple[Any, ...] | list[Any] = ()) -> list[Row]:
    return [dict(r) for r in c.execute(sql, args).fetchall()]


def _one(c: Any, sql: str, args: tuple[Any, ...] | list[Any] = ()) -> Row | None:
    found = c.execute(sql, args).fetchone()
    return dict(found) if found else None


def live_pair(c: Any, task_id: str) -> Row | None:
    """The task's live pair (active or paused), or None."""
    return _one(c, f"SELECT * FROM issue_sync_pairs WHERE task_id=? AND {LIVE}", (task_id,))


def _shown(c: Any, task_id: str) -> None:
    """A `sync` change on the task's stream: what its open view shows of the pair (a hold put or lifted, a wait, a
    pause, a stop) moved, and the task's row leaves the pair out (web/src/live/patch.ts reads it again)."""
    c.execute("INSERT INTO changes(topic,kind,subject_id,created_at) VALUES('tasks','sync',?,?)", (task_id, H.now()))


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
        _shown(c, str(pair["task_id"]))
        cancel_open(c, str(pair["id"]), f"The sync ended ({reason})")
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


def _marks(ids: set[str]) -> str:
    return ",".join("?" * len(ids))


def known_ids(c: Any, provider: P.Provider, connection_id: str, ids: Any) -> set[str]:
    """Every id Tico knows one issue by: the ids and keys given, and the immutable id Tico last read for any of them
    through this connection (item_metadata `issue_id`). An issue moved to another project gets a new key; its id stays,
    so a link saved under either key is the same issue."""
    out = {str(i) for i in ([ids] if isinstance(ids, str) else ids) if i}
    if not out:
        return out
    for row in _rows(
        c,
        "SELECT json_extract(fields, '$.issue_id') AS issue_id FROM item_metadata WHERE source=? AND item_type=? "
        f"AND connection_id=? AND item_key IN ({_marks(out)})",
        (provider.name, provider.item_type, connection_id, *out),
    ):
        if row["issue_id"]:
            out.add(str(row["issue_id"]))
    return out


def _pair_ids(c: Any, provider: P.Provider, pair: Row, more: Any = ()) -> set[str]:
    """Every id the pair's issue is known by: its saved id and key, the id last read for them, and `more` (what a read
    of the issue just now named it)."""
    return known_ids(c, provider, str(pair["connection_id"]), [pair["external_id"], pair.get("external_key"), *more])


def _pairs_on(c: Any, provider: P.Provider, tenant: str, connection_id: str, ids: set[str], but: str = "") -> list[Row]:
    """The live pairs (but `but`) on the issue `ids` name on this tenant: saved under one of them, or through a link
    whose issue Tico last read with one of them as its id."""
    if not ids:
        return []
    m = _marks(ids)
    return _rows(
        c,
        "SELECT p.* FROM issue_sync_pairs p WHERE p.provider=? AND p.tenant_id=? AND p.state <> 'detached' AND p.id<>? "
        f"AND (p.external_id IN ({m}) OR p.external_key IN ({m}) OR EXISTS (SELECT 1 FROM task_links l "
        "JOIN item_metadata im ON im.source=l.source AND im.item_type=l.item_type AND im.item_key=l.item_key "
        f"AND im.connection_id=p.connection_id WHERE l.id=p.link_id AND json_extract(im.fields, '$.issue_id') IN ({m})))",
        (provider.name, tenant, but, *ids, *ids, *ids),
    )


def closeout_owned(c: Any, provider: P.Provider, tenant: str, ids: Any) -> bool:
    """Whether release close-out owns the status of the issue `ids` name (its id, its keys, one or several) on this
    tenant: some task, open or done, holds a primary link to it (it was filed for that issue), through any connection
    on that tenant, under any key the issue had or its id. Then every pair on the issue syncs its title only, whichever
    link (primary or not, on whichever task) it goes through."""
    if not provider.closeout:
        return False
    wanted = {str(i) for i in ([ids] if isinstance(ids, str) else ids) if i}
    if not wanted:
        return False
    m = _marks(wanted)
    links = _rows(
        c,
        "SELECT l.url FROM task_links l WHERE l.is_primary=1 AND l.source=? AND l.item_type=? "
        f"AND (l.item_key IN ({m}) OR EXISTS (SELECT 1 FROM item_metadata im WHERE im.source=l.source "
        "AND im.item_type=l.item_type AND im.item_key=l.item_key AND im.connection_id=l.connection_id "
        f"AND json_extract(im.fields, '$.issue_id') IN ({m})))",
        (provider.name, provider.item_type, *wanted, *wanted),
    )
    return any(provider.tenant_of(link) == tenant for link in links)


def _closeout_off(c: Any, pair: Row, actor: str) -> bool:
    """Turn the pair's status field off for release close-out (its map cleared); whether it was on."""
    off = c.execute(
        "UPDATE issue_sync_fields SET state='off', reason='release_closeout', needs_owner=0, updated_at=? "
        "WHERE pair_id=? AND field='status' AND NOT (state='off' AND reason='release_closeout')",
        (H.now(), pair["id"]),
    ).rowcount
    c.execute("UPDATE issue_sync_pairs SET map_id=NULL WHERE id=?", (pair["id"],))
    if off:
        H.event(c, actor, "issue_sync.status_off", pair["task_id"], {"pair": pair["id"], "reason": "release_closeout"})
        _shown(c, str(pair["task_id"]))
    return bool(off)


def primary_claimed(c: Any, task_id: str, actor: str | None = None) -> bool:
    """Call once a link of the task became its primary link (a create's claim, a merge): release close-out owns the
    status of that issue from now on, so every live pair on the same issue (this task's, or another task's through a
    link of its own) has its status field turned off. Whether any was."""
    turned = False
    for link in _rows(
        c, "SELECT * FROM task_links WHERE task_id=? AND is_primary=1 AND source IS NOT NULL", (task_id,)
    ):
        provider = P.get(str(link["source"]))
        if provider is None or not provider.closeout or link.get("item_type") != provider.item_type:
            continue
        tenant = provider.tenant_of(link)
        ids = known_ids(c, provider, str(link.get("connection_id") or ""), [link["item_key"]])
        for pair in _pairs_on(c, provider, tenant, str(link.get("connection_id") or ""), ids):
            turned = _closeout_off(c, pair, actor or H.TICO_ACTOR) or turned
    return turned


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
            pause(c, str(pair["id"]), OWNER_LEFT)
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


def writes_through(c: Any, provider: P.Provider, connection_id: str, actor: str) -> bool:
    """Whether `actor` holds Read and write on the key a write through the connection goes with."""
    return _write_level(c, provider, connection_id, actor) == "read_write"


def _tico_readers(c: Any, task: Row) -> Row:
    """Who reads the task in Tico: everyone in the company, or a private task's parties and named readers."""
    if not task.get("private"):
        return {"private": False, "who": "everyone in the company"}
    named: list[Any] = [task.get("owner_id"), task.get("requester_id"), *(H._json(task.get("readers"), []) or [])]
    readers = sorted({str(r) for r in named if r})
    return {"private": True, "who": "its owner, requester, their managers and named readers", "readers": readers}


def _map_for(c: Any, task: Row, provider: str, connection_id: str, scopes: list[str]) -> Row | None:
    """The status map for the task's pipeline on this connection: one saved for the issue's own scope, under any name
    `scopes` give it (first first: Jira's project id, then its key), else the whole connection's. Only a map with at
    least one row counts."""
    names = [s for s in dict.fromkeys(scopes) if s]
    found = _rows(
        c,
        "SELECT m.* FROM issue_sync_maps m WHERE m.pipeline_id=? AND m.provider=? AND m.connection_id=? "
        f"AND m.scope IN ({','.join('?' * (len(names) + 1))}) "
        "AND EXISTS (SELECT 1 FROM issue_sync_map_rows r WHERE r.map_id=m.id)",
        (task.get("pipeline_id") or "", provider, connection_id, *names, ""),
    )
    order = [*names, ""]
    return min(found, key=lambda m: order.index(str(m["scope"])), default=None)


def _scopes(c: Any, provider: P.Provider, link: Row) -> list[str]:
    """The names of the issue's scope, as Tico last read it (Jira: the project's id, then its key), or, for an issue
    not read yet, as its key spells it (never beside a read one: the key may name the project it moved from)."""
    found = _one(
        c,
        "SELECT fields FROM item_metadata WHERE source=? AND item_type=? AND item_key=? AND connection_id=?",
        (link["source"], link["item_type"], link["item_key"], link["connection_id"]),
    )
    fields: Row = json.loads(found["fields"] or "{}") if found else {}
    read = [str(fields.get("scope") or ""), str(fields.get("scope_key") or "")]
    return read if any(read) else [provider.scope(str(link["item_key"]))]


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
    wanted = _outbound(_map_table(c, {"map_id": map_row["id"]}), task, stage) if map_row else None
    inbound = (
        _one(
            c,
            "SELECT stage_id FROM issue_sync_map_rows WHERE map_id=? AND status_id=? AND inbound=1",
            (map_row["id"], remote.get("status_id") or ""),
        )
        if map_row and remote.get("status_id")
        else None
    )
    start["status"] = {
        "tico": (stage or {}).get("name"),
        "stage_id": task.get("stage_id") or "",
        "maps_to": (wanted or {}).get("status_name"),
        "remote": remote["status"],
        "remote_id": remote.get("status_id"),
        "differs": _status_differs(wanted, remote, inbound, task, stage),
    }
    return start


def _status_differs(
    wanted: Row | None, remote: Row, inbound: Row | None = None, task: Row | None = None, stage: Row | None = None
) -> bool | None:
    """Whether the outside status disagrees with the task's stage. A status that maps in to the task's stage (or to
    Done while the task is done) agrees, whichever status the stage maps out to (many to one). Otherwise by status id
    against the stage's outbound status where the read names one, by name where the rule names one, else None
    (unknown until a read with an id)."""
    if inbound is not None and task is not None:
        here = str(task.get("stage_id") or "")
        done = bool(stage) and (stage or {}).get("kind") == "done"
        if inbound["stage_id"] == here or (inbound["stage_id"] == DONE and done):
            return False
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
    live = live_pair(c, str(task["id"]))
    # A pair paused (its task's readers changed, its owner gone) on this link is confirmed again by a fresh consent.
    again = live if live and live["state"] == "paused" and live["link_id"] == link["id"] else None
    if live and not again:
        raise Problem("already_paired", "This task already syncs with an outside issue", 409)
    if _pairs_on(
        c, provider, tenant, connection_id, known_ids(c, provider, connection_id, [key]), (again or {}).get("id") or ""
    ):
        raise Problem("issue_already_paired", "Another task already syncs with this issue", 409)
    # The pair keys on the issue's immutable id when Tico has read it for the link (no call to the tracker here, inside
    # the consent's transaction), else on the key until its first read promotes it (`_promote`).
    read = _one(
        c,
        "SELECT json_extract(fields, '$.issue_id') AS issue_id FROM item_metadata WHERE source=? AND item_type=? "
        "AND item_key=? AND connection_id=?",
        (provider.name, provider.item_type, key, connection_id),
    )
    return {
        "provider": provider.name,
        "connection_id": connection_id,
        "tenant_id": tenant,
        "external_id": str((read or {}).get("issue_id") or "") or key,
        "external_key": key,
    }


def _generation(c: Any, task: Row, ident: Row) -> int:
    """The generation a new pair starts at: one past every earlier pair of this task or this issue (under any id or
    key Tico knows it by: an earlier pair was promoted to the issue's immutable id), and past a paused pair's once
    consenting again detaches it (which raises its generation)."""
    provider = P.get(str(ident["provider"]))
    assert provider is not None  # _check found it
    ids = known_ids(c, provider, str(ident["connection_id"]), [ident["external_id"], ident.get("external_key")])
    m = _marks(ids)
    previous = c.execute(
        "SELECT MAX(generation) FROM issue_sync_pairs WHERE task_id=? OR (provider=? AND tenant_id=? AND "
        f"(external_id IN ({m}) OR external_key IN ({m})))",
        (task["id"], ident["provider"], ident["tenant_id"], *ids, *ids),
    ).fetchone()[0]
    paused = c.execute("SELECT 1 FROM issue_sync_pairs WHERE task_id=? AND state='paused'", (task["id"],)).fetchone()
    return int(previous or 0) + (2 if paused else 1)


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
    scopes = _scopes(c, provider, link)
    scope = next((s for s in scopes if s), "")
    map_row = _map_for(c, task, ident["provider"], ident["connection_id"], scopes)
    ids = known_ids(c, provider, str(ident["connection_id"]), [ident["external_id"], ident.get("external_key")])
    locked = (
        "release_closeout"
        if closeout_owned(c, provider, str(ident["tenant_id"]), ids)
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
    if field == "title":
        local, far, base = start["tico"], start["remote"], start["tico"]
    else:  # the status's baseline is both sides at once: the stage and the status that agreed (`_status_base`)
        local, far = start["stage_id"], start["remote_id"]
        base = _status_base(str(local), str(far or ""))
    if start["differs"] is None:
        return (pair_id, field, None, None, local, far, "pending", None, 0, now)
    if start["differs"]:
        return (pair_id, field, None, None, local, far, "conflict", "start_differs", 1, now)
    return (pair_id, field, base, now, local, far, "synced", None, 0, now)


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
    paused = live_pair(c, str(task["id"]))
    if paused:  # `_check` let only a paused pair on this link through: the fresh consent replaces it
        _detach(c, owner, "id=?", (paused["id"],), "consented_again")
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
                ident["external_key"],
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
    c.execute(
        "INSERT INTO issue_sync_audience(pair_id, audience, updated_at) VALUES (?,?,?)",
        (pair_id, audience_of(task), now),
    )
    made = _one(c, "SELECT * FROM issue_sync_pairs WHERE id=?", (pair_id,)) or {}
    for field in FIELDS:  # sides that differ from the start wait on the owner, who answers them like any other hold
        start = cast("Row", view["start"][field])
        if start["differs"] and (field == "title" or status_on):
            local = start["tico"] if field == "title" else start["stage_id"]
            remote = start["remote"] if field == "title" else start["remote_id"]
            _hold(
                c,
                made,
                field,
                "start_differs",
                f"The {field} differs on each side: pick the one that wins",
                {"local": local, "remote": remote},
            )
    H.event(c, owner, "issue_sync.paired", task["id"], {"pair": pair_id, "link": link["id"]})
    _shown(c, str(task["id"]))  # another open view of the task shows the sync on
    _refresh(c)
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
    """The pair, each field (`shown`: matching, sending, needs_you or off, with the words a person reads) and why it is
    paused."""
    pair = _one(c, "SELECT * FROM issue_sync_pairs WHERE id=?", (pair_id,)) or {}
    holds = {
        str(h["field"]): h
        for h in _rows(
            c,
            "SELECT pair_id, field, code, line, detail, owner, waited_at FROM issue_sync_holds WHERE pair_id=?",
            (pair_id,),
        )
    }
    label = _label(str(pair.get("provider") or ""))
    fields: list[Row] = []
    for f in _rows(
        c,
        "SELECT field, base, state, reason, needs_owner, action_id FROM issue_sync_fields WHERE pair_id=? ORDER BY field",
        (pair_id,),
    ):
        hold = holds.get(str(f["field"])) if f["state"] != "off" else None
        f["shown"] = SHOWN.get(str(f["state"]), str(f["state"]))
        f["line"] = (
            str(hold["line"]) if hold else NOT_SHOWN.format(provider=label) if f["reason"] == "not_shown" else ""
        )
        if hold:
            detail = cast("Row", json.loads(str(hold["detail"] or "{}")))
            f["hold"] = {**hold, "detail": detail, "seen": _seen(hold)}
            if f["field"] == "status":
                f["hold"]["names"] = _status_names(c, pair, detail)
        fields.append(f)
    pair["fields"] = fields
    paused = _one(c, "SELECT paused_line FROM issue_sync_audience WHERE pair_id=?", (pair_id,))
    pair["paused_line"] = (paused or {}).get("paused_line") if pair.get("state") == "paused" else None
    return pair


def _seen(hold: Row) -> str:
    """What a hold shows, as a short key: an answer sent with it acts only on the hold its sender saw, on that pair (a
    sync stopped and started again is a new pair, whose hold can read the same)."""
    return hashlib.sha256(f"{hold['pair_id']}\n{hold['code']}\n{hold['detail'] or ''}".encode()).hexdigest()[:16]


def _status_names(c: Any, pair: Row, detail: Row) -> dict[str, str]:
    """The names a person picks between on a status hold: the stage (`local`, `target`) and the tracker's status
    (`remote`), from the pair's map; one it cannot name is left out, and the screen says its id."""
    from . import task_engine

    out: dict[str, str] = {}
    for side in ("local", "target"):
        stage_id = str(detail.get(side) or "")
        if stage_id == DONE or stage_id == _engine().DONE:
            out[side] = "Finish task"
        elif stage_id and (stage := task_engine.stage(c, stage_id)):
            out[side] = str(stage["name"])
    status_id = str(detail.get("remote") or "")
    rule = _one(
        c,
        "SELECT status_name FROM issue_sync_map_rows WHERE map_id=? AND status_id=? AND status_name<>''",
        (pair.get("map_id") or "", status_id),
    )
    if status_id and rule:
        out["remote"] = str(rule["status_name"])
    elif status_id:  # a status the map does not name: the issue's own, when Tico last read it there
        link = _one(c, "SELECT * FROM task_links WHERE id=?", (pair.get("link_id") or "",))
        read = _remote(c, link) if link else {}
        if str(read.get("status_id") or "") == status_id and read.get("status"):
            out["remote"] = str(read["status"])
    return out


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
    # DONE stands for whichever stage ends the task as done.
    stages = {str(s["id"]) for s in task_engine.stages(c, str(body["pipeline_id"]))} | {DONE}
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
                    provider.scope_name(str(body.get("scope") or "")),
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


def connections(c: Any) -> list[Row]:
    """Every connection a tracker syncs through, by tracker then name: what a status map is saved for."""
    out: list[Row] = []
    for name in P.names():
        provider = P.get(name)
        assert provider is not None  # names() lists registered ones
        for connection_id, tenant in provider.connections(c).items():
            if not provider.writable(c, connection_id):
                continue
            tool = _one(c, "SELECT name FROM tools WHERE id=?", (connection_id,))
            out.append(
                {
                    "provider": name,
                    "label": provider.label,
                    "connection_id": connection_id,
                    "name": str((tool or {}).get("name") or connection_id),
                    "tenant": tenant,
                }
            )
    return sorted(out, key=lambda r: (r["provider"], r["name"].lower(), r["connection_id"]))


def statuses(store: Any, who: Any, pipeline_id: str, provider_name: str, connection_id: str, scope: str) -> list[Row]:
    """The statuses a status map for `pipeline_id` may name, read now from the tracker (`Sync.statuses`, outside every
    transaction): for someone who may change that pipeline, through a connection sync goes through."""
    actor = person(who)
    provider = P.get(provider_name)
    with store.read() as c:
        _may_map(c, actor, pipeline_id)
        if provider is None:
            raise Problem("provider", f"Sync knows these trackers: {', '.join(P.names())}", 422)
        if not provider.writable(c, connection_id):
            raise Problem("record_integration", f"A status map is for a {provider.label} record integration", 422)
    sync = sync_of(provider.name)
    if sync is None:
        raise Problem("state", f"{provider.label} cannot be read yet", 409)
    try:
        listed = cast("list[Row]", sync.statuses(Connection(store, connection_id), scope.strip()))
    except Exception as exc:
        # A tracker's own refusal (Jira's Unreadable, Linear's Retry) is said in its words; anything else is a bug.
        if not type(exc).__module__.startswith("backend.item_sources"):
            raise
        said = f"{provider.label}'s statuses could not be read: {str(exc)[:300]}"
        raise Problem("statuses_unreadable", said, 502) from None
    return [{"id": str(s["id"]), "name": str(s["name"]), "category": str(s.get("category") or "")} for s in listed]


# ============================================================================= the engine
#
# A provider plugs in with two registered parts, both found by its name and never imported here by name: its item
# source's `SYNC` (backend/item_sources, `source(provider).SYNC`, the `Sync` contract below) reads and writes its
# issues, and its outbound adapter (`outbound_actions.ADAPTERS[provider]`, backend/outbound_<provider>.py) delivers
# each write through the outbound gate, operation `set_title` or `set_status`; `deliver` and `look_up` below are what
# such an adapter calls for those two operations.
#
# What wakes a pair: any write to its task (the trigger-fed `changes` log, so a direct SQL write too: `wake`), a write
# the outbound gate finished (`settled`), a verified webhook call from its tracker that named its issue (`mark`, from
# backend/issue_sync_doorbell.py; `rung`), and the sweep (`sweep`), which reads every active pair's issue a page at a
# time every SWEEP_S, and at once after a restart or when the log was pruned past the engine's cursor. A call only
# marks the pair: what it said is never read as the issue's state, the provider's API is. The sweep stays the repair
# for a call that never came (a webhook dropped, its secret expired, its credential revoked).
#
# Each field settles on its own against its baseline (`issue_sync_fields.base`): the title as the provider normalizes
# it, the status as the stage and the status that last agreed (`_status_base`). Both sides agree: the baseline moves
# to them. One side moved off the baseline: it goes to the other (inbound through Tico's own task commands as
# `integration:<connection id>`, outbound queued in the outbound gate). Both moved, differently: the field waits on
# the pair's owner (state `conflict` with needs_owner, shown as needs_you, its words in `issue_sync_holds`). A
# provider's echo of a pending write confirms it.

STALE = "Stale: "  # how a sync write canceled at its final permit starts its error (`permit_stale`)
SHOWN = {"synced": "matching", "pending": "sending", "conflict": "needs_you", "off": "off"}
NOT_SHOWN = "Not shown in {provider}"
AUDIENCE_LINE = "Who can see this task changed. Confirm sync again"
OWNER_LEFT = "The person who answered for this sync left. Confirm sync again"
TOO_LONG = "Too long for {provider} by {over} characters"
SWEEP_S = 300.0  # every active pair's issue is read at least this often
SWEEP_PAGE = 100  # pairs read per sweep page
WAKE_PAGE = 500  # change rows read per wake
WAKE_S = 2.0  # how often the worker looks at the change log when active pairs exist and nothing rings it
IDLE_WAKE_S = 60.0  # how often the worker wakes when no active sync pairs exist (ring() wakes immediately)
RUNG_PAGE = 500  # pairs a webhook call marked, read per turn


class Stale(Exception):
    """A sync write stopped at its last moment (`Connection.check`): `reason` starts with STALE. Nothing was sent."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class Connection:
    """The provider connection a `Sync` call goes through: the store (for its key) and the connection id. Never a
    database connection: a provider call is made outside every transaction. `check(ids)`, which a provider's write
    calls just before it sends (with every id the issue answers by now), raises Stale when the write may no longer go;
    `deliver` sets what it checks."""

    def __init__(self, store: Any, connection_id: str, guard: Callable[[list[str]], str] | None = None):
        self.store, self.connection_id, self.guard = store, connection_id, guard

    def check(self, ids: list[str]) -> None:
        reason = self.guard(ids) if self.guard is not None else ""
        if reason:
            raise Stale(reason)


class Remote:
    """An issue as one read found it. `status_id` is the provider's own id for its status; `scope` the issue's scope
    (a project or team), compared with its status map's, and `scope_key` another name the provider gives that same
    scope (Jira: the project's key beside its id). `aliases` are every id the provider knows the issue by now (Jira:
    its numeric id and its current key), so a link saved under an older key is still found as the same issue.
    `external_id` is the issue's immutable id (Jira's numeric id, Linear's UUID) and `key` the one people read now
    (`PROJ-12`, `ENG-12`, which changes when the issue moves): a read naming them promotes its pair to them
    (`settle_pair`). '' where the provider names none."""

    def __init__(
        self,
        title: str | None,
        status_id: str | None,
        status_name: str = "",
        scope: str = "",
        revision: str = "",
        scope_key: str = "",
        aliases: tuple[str, ...] = (),
        external_id: str = "",
        key: str = "",
    ):
        self.title, self.status_id, self.status_name = title, status_id, status_name
        self.scope, self.revision, self.scope_key = scope, revision, scope_key
        self.aliases = tuple(a for a in aliases if a)
        self.external_id, self.key = external_id, key


class Sync:
    """The contract a provider's `SYNC` keeps (duck-typed; this class documents it and is what a test fake extends).

    - `tenant(conn)`: the site or workspace the connection serves, '' for none.
    - `resolve(conn, ref)`: the issue a key, id or URL names, read now: its immutable `external_id`, its display `key`,
      `url`, `title`, `status_id`, `scope` (and `scope_key`, another name for it) and `revision`; None for none.
    - `normalize_title(text)`: a title as the provider stores it (what both sides are compared as).
    - `max_title`: the longest title the provider takes. A longer one is never cut short: the field waits on its owner.
    - `read_many(conn, ids)`: {id: Remote} for the issues it could read, each under the id or key it was asked by; one
      missing is not read this time. Each Remote's `external_id` is the issue's immutable id and `key` its key now,
      its `aliases` every id the issue answers to now, its `scope_key` its scope's other name. A pair is asked for by
      its `external_id`: its key until a read promotes it, the immutable id after.
    - A write calls `conn.check(ids)` just before it sends, with the ids the issue answers to then.
    - `statuses(conn, scope)`: the statuses a status map can name, [{id, name, category}].
    - `set_title(conn, id, title)`, `set_status(conn, id, status_id)`: the one write; a receipt dict, or raise.
    - `reconcile(conn, id, field)`: the field's value now (a normalized title, a status id), for an unknown write.
    """

    max_title = 255

    def tenant(self, conn: Connection) -> str:
        raise NotImplementedError

    def resolve(self, conn: Connection, ref: str) -> Row | None:
        raise NotImplementedError

    def normalize_title(self, text: str) -> str:
        return text

    def read_many(self, conn: Connection, ids: list[str]) -> dict[str, Remote]:
        raise NotImplementedError

    def statuses(self, conn: Connection, scope: str) -> list[Row]:
        raise NotImplementedError

    def set_title(self, conn: Connection, id: str, title: str) -> Row:
        raise NotImplementedError

    def set_status(self, conn: Connection, id: str, status_id: str) -> Row:
        raise NotImplementedError

    def reconcile(self, conn: Connection, id: str, field: str) -> str | None:
        raise NotImplementedError


def sync_of(provider: str) -> Any:
    """The provider's `SYNC`, from its item source, or None where it has none yet."""
    from . import item_sources

    module = item_sources.source(provider)
    return getattr(module, "SYNC", None) if module is not None else None


def _oa() -> Any:
    from . import outbound_actions

    return outbound_actions


def _engine() -> Any:
    from . import task_engine

    return task_engine


def _label(provider: str) -> str:
    found = P.get(provider)
    return found.label if found is not None else provider


# ----------------------------------------------------------------------------- the integration identity


INTEGRATION = "integration:"


def integration_actor(connection_id: str) -> str:
    """The narrow actor an inbound change is made as: no person, no bot, and allowed only on its own pairs' tasks."""
    return INTEGRATION + connection_id


def integration_exists(c: Any, actor: str) -> bool:
    """Whether the integration actor has an active pair (hubdb `_actor_exists`)."""
    return bool(
        c.execute(
            "SELECT 1 FROM issue_sync_pairs WHERE connection_id=? AND state='active' LIMIT 1",
            (str(actor).removeprefix(INTEGRATION),),
        ).fetchone()
    )


def integration_task(c: Any, actor: str, task_id: str) -> bool:
    """Whether `actor` is the integration an active pair of this task syncs through: the only task it may change."""
    return str(actor).startswith(INTEGRATION) and bool(
        c.execute(
            "SELECT 1 FROM issue_sync_pairs WHERE task_id=? AND connection_id=? AND state='active'",
            (task_id, str(actor).removeprefix(INTEGRATION)),
        ).fetchone()
    )


def actor_label(c: Any, actor: str) -> str:
    """How a person reads the integration actor: "<Provider> (via sync)"."""
    found = _one(
        c,
        "SELECT provider FROM issue_sync_pairs WHERE connection_id=? ORDER BY created_at DESC LIMIT 1",
        (str(actor).removeprefix(INTEGRATION),),
    )
    return f"{_label(str((found or {}).get('provider') or ''))} (via sync)".strip()


def audit_line(provider: str, key: str) -> str:
    """The audit line of an inbound change: "<Provider> <KEY> (via sync)"."""
    return f"{_label(provider)} {key} (via sync)"


# ----------------------------------------------------------------------------- the audience


def audience_of(task: Row) -> str:
    """Who reads the task, as the pair keeps it: its private flag, its named readers and its pipeline."""
    readers = task.get("readers")
    named = cast("list[Any]", (H._json(readers, []) if isinstance(readers, str) else readers) or [])
    return json.dumps([bool(task.get("private")), sorted(str(r) for r in named), task.get("pipeline_id") or ""])


def _snapshot_audience(ref: Any) -> str | None:
    """The audience a `changes` row's party snapshot names (events_triggers `_WAS_ON`: owner, requester, private,
    readers, pipeline, status, assignee as they were), or None when the row carries none."""
    try:
        was = json.loads(str(ref)) if ref else None
    except ValueError:
        return None
    if not isinstance(was, list) or len(cast("list[Any]", was)) < 5:
        return None
    old = cast("list[Any]", was)
    return audience_of({"private": old[2], "readers": old[3], "pipeline_id": old[4]})


def _audience(c: Any, pair_id: str, task: Row) -> str:
    """The pair's consented audience; a pair made before the engine keeps the one its task has now."""
    found = _one(c, "SELECT audience FROM issue_sync_audience WHERE pair_id=?", (pair_id,))
    if found:
        return str(found["audience"])
    now = audience_of(task)
    c.execute("INSERT INTO issue_sync_audience(pair_id, audience, updated_at) VALUES (?,?,?)", (pair_id, now, H.now()))
    return now


def _audience_moved(c: Any, pair: Row, task: Row) -> bool:
    """Whether who can see the task differs from what was consented to, now or in any change-log party snapshot the
    engine has not read yet (a change made and undone between two reads counts)."""
    consented = _audience(c, str(pair["id"]), task)
    if audience_of(task) != consented:
        return True
    at = _cursor(c, "changes")
    if at is not None:
        rows = c.execute(
            "SELECT ref, created_at FROM changes WHERE topic='tasks' AND seq>? AND subject_id=? AND ref IS NOT NULL",
            (int(at["seq"]), pair["task_id"]),
        ).fetchall()
    else:
        rows = c.execute(
            "SELECT ref, created_at FROM changes WHERE created_at>=? AND topic='tasks' AND subject_id=? "
            "AND ref IS NOT NULL",
            (pair["consented_at"], pair["task_id"]),
        ).fetchall()
    for ref, created_at in rows:
        was = _snapshot_audience(ref)
        if str(created_at) >= str(pair["consented_at"]) and was is not None and was != consented:
            return True
    return False


def pause(c: Any, pair_id: str, line: str) -> bool:
    """Pause an active pair (fencing what it queued: its generation rises), with the words its owner reads. Consent
    again starts a new generation. Whether it paused."""
    moved = c.execute(
        "UPDATE issue_sync_pairs SET state='paused', generation=generation+1 WHERE id=? AND state='active'",
        (pair_id,),
    ).rowcount
    if not moved:
        return False
    now = H.now()
    c.execute(
        "INSERT INTO issue_sync_audience(pair_id, audience, paused_line, updated_at) VALUES (?, '[]', ?, ?) "
        "ON CONFLICT(pair_id) DO UPDATE SET paused_line=excluded.paused_line, updated_at=excluded.updated_at",
        (pair_id, line, now),
    )
    pair = _one(c, "SELECT task_id, owner FROM issue_sync_pairs WHERE id=?", (pair_id,)) or {}
    H.event(c, H.TICO_ACTOR, "issue_sync.paused", pair.get("task_id"), {"pair": pair_id, "line": line})
    if pair:
        _shown(c, str(pair["task_id"]))
    cancel_open(c, pair_id, line)
    return True


def cancel_open(c: Any, pair_id: str, why: str) -> int:
    """Cancel the pair's sync writes that have not gone (queued, waiting for an OK, blocked) and their asks. One
    attempted or unknown stays as it is, with its own generation, until it is reconciled."""
    OA = _oa()
    rows = _rows(
        c,
        "SELECT * FROM outbound_actions WHERE occurrence_key LIKE ? AND state IN ('waiting_approval','queued','blocked')",
        (f"{OA.SYNC}{pair_id}:%",),
    )
    for row in rows:
        OA.settle(c, row, "canceled", error=STALE + why)
    return len(rows)


# ----------------------------------------------------------------------------- holds: what waits on the owner


def _hold(c: Any, pair: Row, field: str, code: str, line: str, detail: Row) -> bool:
    """The field waits on the pair's owner: state conflict with needs_owner (shown as needs_you), its words and what
    each side holds kept. The same hold again (same code and detail) changes nothing and tells no one again. Whether
    it is new."""
    now, text = H.now(), json.dumps(detail, sort_keys=True, default=str)
    seen = _one(c, "SELECT code, detail FROM issue_sync_holds WHERE pair_id=? AND field=?", (pair["id"], field))
    if seen and seen["code"] == code and seen["detail"] == text:
        return False
    c.execute(
        "INSERT INTO issue_sync_holds(pair_id, field, code, line, detail, owner, generation, created_at) "
        "VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(pair_id, field) DO UPDATE SET code=excluded.code, line=excluded.line, "
        "detail=excluded.detail, owner=excluded.owner, generation=excluded.generation, waited_at=NULL, "
        "created_at=excluded.created_at",
        (pair["id"], field, code, line, text, pair["owner"], pair["generation"], now),
    )
    c.execute(
        "UPDATE issue_sync_fields SET state='conflict', reason=?, needs_owner=1, updated_at=? WHERE pair_id=? AND field=?",
        (code, now, pair["id"], field),
    )
    H.event(
        c,
        H.TICO_ACTOR,
        "issue_sync.needs_you",
        pair["task_id"],
        {"pair": pair["id"], "field": field, "code": code, "owner": pair["owner"], "line": line},
    )
    _shown(c, str(pair["task_id"]))
    return True


def _settle(c: Any, pair: Row, field: str, base: str, local: str, far: str, reason: str | None = None) -> None:
    """Both sides agree (or the field is set aside, `reason`): the baseline moves to them and nothing waits."""
    now = H.now()
    was = _one(c, "SELECT state, reason FROM issue_sync_fields WHERE pair_id=? AND field=?", (pair["id"], field))
    c.execute(
        "UPDATE issue_sync_fields SET state='synced', base=?, base_at=?, local_seen=?, remote_seen=?, reason=?, "
        "needs_owner=0, action_id=NULL, updated_at=? WHERE pair_id=? AND field=?",
        (base, now, local, far, reason, now, pair["id"], field),
    )
    if was and (was["state"] != "synced" or was["reason"] != reason) and not _lift(c, str(pair["id"]), field):
        _shown(c, str(pair["task_id"]))  # a sent value landed ("sending" ends), or the field is set aside
    else:
        _lift(c, str(pair["id"]), field)


def _clear(c: Any, pair_id: str, field: str) -> None:
    """Back to deciding afresh from the baseline: the hold and any write it waited on let go."""
    c.execute(
        "UPDATE issue_sync_fields SET state='synced', reason=NULL, needs_owner=0, action_id=NULL, updated_at=? "
        "WHERE pair_id=? AND field=?",
        (H.now(), pair_id, field),
    )
    _lift(c, pair_id, field)


def _lift(c: Any, pair_id: str, field: str) -> bool:
    """Let the field's hold go; a hold there was is a change its task's open view shows. Whether there was one."""
    if not c.execute("DELETE FROM issue_sync_holds WHERE pair_id=? AND field=?", (pair_id, field)).rowcount:
        return False
    task = _one(c, "SELECT task_id FROM issue_sync_pairs WHERE id=?", (pair_id,))
    if task:
        _shown(c, str(task["task_id"]))
    return True


def _status_base(stage: str, status: str) -> str:
    return json.dumps({"stage": stage, "status": status}, sort_keys=True)


def _parse_status_base(base: Any) -> Row | None:
    try:
        found = json.loads(str(base)) if base else None
    except ValueError:
        return None
    return cast("Row", found) if isinstance(found, dict) else None


# ----------------------------------------------------------------------------- sending: the outbound gate


def occurrence_key(pair: Row, field: str, value: str) -> str:
    """`sync:{pair}:{generation}:{field}:{hash of the intended value}`, a namespace only Tico queues."""
    digest = hashlib.sha256(value.encode()).hexdigest()[:16]
    return f"{_oa().SYNC}{pair['id']}:{pair['generation']}:{field}:{digest}"


def _send(c: Any, settings: Any, pair: Row, field: str, value: str, payload: Row, stage: str = "") -> Row:
    """Queue the field's write to the issue in the outbound gate, under the pair's generation; the field is pending on
    it. A pair promoted to the issue's id writes to that id, its payload naming the key (`issue`) for an OK to show. The same value queued before in this generation and already ended takes a new generation (the key would
    answer the old row)."""
    OA = _oa()

    key = str(pair.get("external_key") or "")
    if key and key != str(pair["external_id"]):  # what a person asked to OK it reads: the key, not a raw id
        payload = {**payload, "issue": key}

    def queue(p: Row) -> tuple[Row, bool]:
        return OA.enqueue(
            c,
            settings,
            actor=H.TICO_ACTOR,
            channel=p["provider"],
            operation=f"set_{field}",
            destination=p["external_id"],
            occurrence_key=occurrence_key(p, field, value),
            payload=payload,
            metadata={"pair": p["id"], "generation": p["generation"], "field": field, "value": value, "stage": stage},
            connection_id=p["connection_id"],
            task_id=p["task_id"],
        )

    row, new = queue(pair)
    if not new and row["state"] in OA.ENDED:
        c.execute("UPDATE issue_sync_pairs SET generation=generation+1 WHERE id=?", (pair["id"],))
        pair = {**pair, "generation": int(pair["generation"]) + 1}
        row, new = queue(pair)
    c.execute(
        "UPDATE issue_sync_fields SET state='pending', action_id=?, needs_owner=0, reason=NULL, updated_at=? "
        "WHERE pair_id=? AND field=?",
        (row["id"], H.now(), pair["id"], field),
    )
    _lift(c, str(pair["id"]), field)
    return row


def _sent_for(row: Row) -> str:
    """The stage a status write was queued for: the receipt's baseline, whatever stage the task is in by then."""
    meta = json.loads(str(row.get("metadata") or "{}"))
    return str(cast("Row", meta).get("stage") or "")


def _intended(row: Row) -> str:
    meta = json.loads(str(row.get("metadata") or "{}"))
    return str(cast("Row", meta).get("value") or "")


def permit_stale(c: Any, row: Row) -> str:
    """At a sync write's final permit (outbound_actions `_permit`), why it may no longer go ('' when it may): the pair
    no longer active or on another generation, its link gone, its task a Counsel page copy, its status now release
    close-out's, its owner without Read and write on the connection's key, or the value no longer what the field
    intends. Such a write is canceled, its ask with it."""
    from . import counsel as _counsel

    counsel: Any = _counsel
    meta = cast("Row", json.loads(str(row.get("metadata") or "{}")))
    pair = _one(c, "SELECT * FROM issue_sync_pairs WHERE id=?", (meta.get("pair"),))
    if not pair or pair["state"] != "active":
        return STALE + "the sync is no longer active"
    if int(pair["generation"]) != int(meta.get("generation") or 0):
        return STALE + "the sync was confirmed again or resolved since"
    link = _one(c, "SELECT * FROM task_links WHERE id=? AND task_id=?", (pair["link_id"], pair["task_id"]))
    provider = P.get(str(pair["provider"]))
    if not link or provider is None or not _names_issue(c, provider, pair, link):
        return STALE + "the link it syncs through is gone"
    if counsel.page_copies(c).get(pair["task_id"]):
        return STALE + "the task is a Counsel page copy"
    task: Row = H.task(c, pair["task_id"]) or {}
    if _audience_moved(c, pair, task):  # before the engine's own wake sees it: paused here, nothing goes
        pause(c, str(pair["id"]), AUDIENCE_LINE)
        return STALE + "who can see the task changed since its sync was confirmed"
    if not provider.writable(c, str(pair["connection_id"])):
        return STALE + "the connection is no longer a record integration"
    field = str(meta.get("field") or "")
    if field == "status" and closeout_owned(c, provider, str(pair["tenant_id"]), _pair_ids(c, provider, pair)):
        return STALE + "release close-out owns this issue's status"
    if _write_level(c, provider, str(pair["connection_id"]), str(pair["owner"])) != "read_write":
        return STALE + "the sync's owner no longer holds Read and write on the connection"
    state = _one(c, "SELECT * FROM issue_sync_fields WHERE pair_id=? AND field=?", (pair["id"], field))
    if not state or state["action_id"] != row["id"]:
        return STALE + "the field no longer waits on this write"
    if field == "title":
        sync = sync_of(str(pair["provider"]))
        now = sync.normalize_title(str(task.get("title") or "")) if sync is not None else str(task.get("title"))
        if now != str(meta.get("value")):
            return STALE + "the task's title changed since"
    else:
        rows = _map_table(c, pair)
        want = _outbound(rows, task, _stage(c, str(task.get("stage_id") or "")))
        if want is None or str(want["status_id"]) != str(meta.get("value")):
            return STALE + "the task's stage changed since"
    return ""


def _names_issue(c: Any, provider: P.Provider, pair: Row, link: Row) -> bool:
    """Whether the link the pair syncs through still names its issue: under the pair's key now or any id Tico knows the
    issue by, never compared with the raw id alone (a promoted pair's id is a UUID or a number no link carries). An
    issue moved to another project or team since consent leaves the link under the key it was consented by while the
    pair follows the new one: that key still names it while the link's own URL does and Tico read no other issue
    under it."""
    key = str(link.get("item_key") or "")
    if key and key in {str(pair.get("external_key") or ""), *_pair_ids(c, provider, pair)}:
        return True
    from . import item_sources

    parse = getattr(item_sources.source(provider.name), "match_link", None)  # a tracker that reads no URL: never
    if parse is None or parse(str(link.get("url") or "")) != (provider.item_type, key):
        return False
    read = known_ids(c, provider, str(pair["connection_id"]), [key]) - {key}
    return not read or bool(read & _pair_ids(c, provider, pair))


def deliver(store: Any, row: Row) -> Row:
    """What a provider's outbound adapter calls to dispatch `set_title` or `set_status`: its echo first (the issue
    already shows the value: done with no write), then the one write through its `SYNC`. A receipt; anything raised
    is the adapter's to answer as the gate's contract says."""
    sync = sync_of(str(row["channel"]))
    if sync is None:
        raise _oa().Refused(f"{_label(str(row['channel']))} has no sync")
    conn = Connection(store, str(row["connection_id"]), lambda ids: _last_permit(store, row, ids))
    field, value = str(row["operation"]).removeprefix("set_"), _intended(row)
    if sync.reconcile(conn, str(row["destination"]), field) == value:
        return {"already": True, field: value}
    if field == "title":
        payload = json.loads(str(row.get("payload") or "{}"))
        return dict(sync.set_title(conn, str(row["destination"]), str(cast("Row", payload).get("title") or value)))
    return dict(sync.set_status(conn, str(row["destination"]), value))


def _last_permit(store: Any, row: Row, live: list[str]) -> str:
    """The final permit again, just before the provider call that writes (a task may have been filed for the issue,
    or the issue moved, since the gate's permit): `permit_stale`, and for a status write release close-out's claim on
    any id the issue answers by now. '' when the write may go."""
    with store.transaction() as c:
        why = permit_stale(c, row)
        if why or not str(row["operation"]).endswith("status"):
            return why
        pair = _one(
            c, "SELECT * FROM issue_sync_pairs WHERE id=?", (json.loads(str(row.get("metadata") or "{}")).get("pair"),)
        )
        provider = P.get(str(row["channel"]))
        if (
            pair
            and provider is not None
            and closeout_owned(c, provider, str(pair["tenant_id"]), _pair_ids(c, provider, pair, live))
        ):
            return STALE + "release close-out owns this issue's status"
        return ""


def look_up(store: Any, row: Row) -> Any:
    """What a provider's outbound adapter calls to reconcile an unknown `set_title` or `set_status`: done when the
    issue shows the value, else None (no record proves nothing)."""
    sync = sync_of(str(row["channel"]))
    if sync is None:
        return None
    field = str(row["operation"]).removeprefix("set_")
    found = sync.reconcile(Connection(store, str(row["connection_id"])), str(row["destination"]), field)
    return _oa().Settled("done", {field: found, "reconciled": True}) if found == _intended(row) else None


# ----------------------------------------------------------------------------- applying: Tico's own task commands


def _apply(c: Any, pair: Row, field: str, value: str, actor: str | None = None, why: str | None = None) -> Row | None:
    """Make the change in Tico through its task commands, as `actor` (the integration, or the owner's "Move it as me")
    under every gate a person or bot meets. None when it landed; what held it otherwise (nothing it wrote is kept)."""
    actor = actor or integration_actor(str(pair["connection_id"]))
    after: list[Any] | None = getattr(c, "after_commit", None)
    before = len(after) if after is not None else 0
    c.execute("SAVEPOINT issue_sync_apply")
    via = H.VIA.set("sync") if actor.startswith(INTEGRATION) else None
    try:
        if field == "title":
            H.task_update(c, actor, pair["task_id"], title=value)
        else:
            _engine().move(c, pair["task_id"], value, actor, why)
    except (H.Refused, Problem) as exc:
        refused: Any = exc
        c.execute("ROLLBACK TO issue_sync_apply")
        c.execute("RELEASE issue_sync_apply")
        if after is not None:
            del after[before:]
        extra = cast("Row", getattr(refused, "extra", None) or {})
        return {
            "rule": str(getattr(refused, "rule", "") or getattr(refused, "code", "")),
            "said": str(getattr(refused, "detail", "") or refused),
            "missing": list(extra.get("missing") or []),
        }
    finally:
        if via is not None:
            H.VIA.reset(via)
    c.execute("RELEASE issue_sync_apply")
    H.event(
        c,
        actor,
        "issue_sync.applied",
        pair["task_id"],
        {
            "pair": pair["id"],
            "field": field,
            "to": value,
            "line": audit_line(str(pair["provider"]), str(pair.get("external_key") or pair["external_id"])),
        },
    )
    return None


# ----------------------------------------------------------------------------- deciding each field


def _map_table(c: Any, pair: Row) -> list[Row]:
    if not pair.get("map_id"):
        return []
    return _rows(c, "SELECT * FROM issue_sync_map_rows WHERE map_id=?", (pair["map_id"],))


def _inbound(rows: list[Row], status_id: str | None) -> str | None:
    """The stage a status maps in to (many statuses may map to one stage), or None."""
    return next((str(r["stage_id"]) for r in rows if r["inbound"] and str(r["status_id"]) == str(status_id)), None)


def _outbound(rows: list[Row], task: Row, stage: Row | None) -> Row | None:
    """The status the task's stage maps out to (DONE's when the task is done and its stage has none), or None."""
    here = str(task.get("stage_id") or "")
    found = next((r for r in rows if r["outbound"] and r["stage_id"] == here), None)
    if found is None and stage is not None and stage.get("kind") == "done":
        found = next((r for r in rows if r["outbound"] and r["stage_id"] == DONE), None)
    return found


def _agrees(rows: list[Row], task: Row, stage: Row | None, status_id: str | None) -> bool:
    """The status agrees with the task iff it maps in to the task's stage, or to DONE while the task is done."""
    target = _inbound(rows, status_id)
    done = stage is not None and stage.get("kind") == "done"
    return target is not None and (target == task.get("stage_id") or (target == DONE and done))


def _pending(c: Any, pair: Row, field: str, state: Row, far: str, raw: str) -> str:
    """The write the field waits on, read: 'confirmed' (the gate finished it, or the issue already shows its value),
    'free' (canceled as stale: decide again), 'held' (it failed or its outcome is unknown: the owner is told), or
    'waiting'."""
    OA = _oa()
    row = OA.get(c, str(state["action_id"]))
    if row is None:
        return "free"
    value = _intended(row)
    if row["state"] == "done" or far == value:  # done, or the provider's echo of it
        return "confirmed"
    if row["state"] == "canceled" and str(row["last_error"] or "").startswith(STALE):
        return "free"
    label = _label(str(pair["provider"]))
    if row["state"] == "unknown":
        meta = cast("Row", json.loads(str(row.get("metadata") or "{}")))
        if cast("Row", meta.get("_tico") or {}).get("superseded"):
            return "free"
        _hold(
            c,
            pair,
            field,
            "unknown",
            f"Tico can't tell whether the change reached {label}: confirm it went, or pick the side that wins",
            {"action": row["id"], "value": value, "remote": raw},
        )
        return "held"
    if row["state"] in ("failed", "canceled", "blocked"):
        _hold(
            c,
            pair,
            field,
            "failed",
            f"The change to {label} did not go ({row['state']}): retry it or pick the side that wins",
            {"action": row["id"], "value": value, "remote": raw, "error": str(row["last_error"] or "")[:300]},
        )
        return "held"
    return "waiting"


def _title(c: Any, settings: Any, pair: Row, sync: Any, task: Row, state: Row, remote: Remote) -> bool:
    """Decide the title. True when a write was just confirmed: the read in hand may predate it, so nothing else is
    decided from it and the issue is read again."""
    if remote.title is None:
        return False
    raw_local, raw_far = str(task.get("title") or ""), str(remote.title)
    local, far = str(sync.normalize_title(raw_local)), str(sync.normalize_title(raw_far))
    if state["action_id"]:
        went = _pending(c, pair, "title", state, far, raw_far)
        if went in ("held", "waiting"):
            return False
        if went == "confirmed":
            value = _intended(_oa().get(c, str(state["action_id"])) or {})
            _settle(c, pair, "title", value, value, value)
            return True
        else:
            _clear(c, str(pair["id"]), "title")
            state = {**state, "state": "synced", "action_id": None}
    base = str(sync.normalize_title(str(state["base"]))) if state["base"] is not None else None
    if state["state"] == "conflict":
        if local == far:
            _settle(c, pair, "title", local, local, far)
            return False
        hold = _one(c, "SELECT * FROM issue_sync_holds WHERE pair_id=? AND field='title'", (pair["id"],)) or {}
        detail = cast("Row", json.loads(str(hold.get("detail") or "{}")))
        if hold.get("code") == "too_long" and detail.get("local") != local:
            _clear(c, str(pair["id"]), "title")  # the title was shortened (or changed): decide again
        else:
            _observed(c, str(pair["id"]), "title", hold, {"remote": raw_far})
            return False  # frozen until it agrees or the owner resolves it
    if local == far:
        _settle(c, pair, "title", local, local, far)
        return False
    if base is None:
        _hold(
            c,
            pair,
            "title",
            "start_differs",
            "The title differs on each side: pick the one that wins",
            {"local": local, "remote": raw_far},
        )
        return False
    moved_here, moved_there = local != base, far != base
    if moved_here and moved_there:
        _hold(
            c,
            pair,
            "title",
            "conflict",
            "The title changed on both sides: pick the one that wins",
            {"local": local, "remote": raw_far, "base": base},
        )
    elif moved_here:
        _send_title(c, settings, pair, sync, local, raw_far)
    elif moved_there:
        held = _apply(c, pair, "title", raw_far)
        if held:
            _hold(
                c, pair, "title", "held", f"Tico could not take the title: {held['said']}", {**held, "remote": raw_far}
            )
        else:
            _settle(c, pair, "title", far, far, far)
    return False


def _observed(c: Any, pair_id: str, field: str, hold: Row, seen: Row) -> None:
    """Keep a frozen hold's view of the issue current, without telling anyone again: the owner's answer acts on what
    the issue shows now."""
    if not hold:
        return
    detail = cast("Row", json.loads(str(hold.get("detail") or "{}")))
    if all(detail.get(k) == v for k, v in seen.items()):
        return
    c.execute(
        "UPDATE issue_sync_holds SET detail=? WHERE pair_id=? AND field=?",
        (json.dumps({**detail, **seen}, sort_keys=True, default=str), pair_id, field),
    )
    task = _one(c, "SELECT task_id FROM issue_sync_pairs WHERE id=?", (pair_id,))
    if task:  # an open view shows the newer value before anyone answers it
        _shown(c, str(task["task_id"]))


def _send_title(c: Any, settings: Any, pair: Row, sync: Any, local: str, remote: str | None = None) -> None:
    over = len(local) - int(sync.max_title)
    if over > 0:  # never cut short: its owner shortens it, or keeps the issue's
        _hold(
            c,
            pair,
            "title",
            "too_long",
            TOO_LONG.format(provider=_label(str(pair["provider"])), over=over),
            {"local": local, "over": over, "remote": remote},
        )
        return
    _send(c, settings, pair, "title", local, {"title": local})


def _status(c: Any, settings: Any, pair: Row, task: Row, state: Row, remote: Remote) -> bool:
    """Decide the status. True when a write was just confirmed: the read in hand may predate it, so the issue is read
    again before anything else is decided."""
    far = remote.status_id
    if far is None:
        return False
    stage = _stage(c, str(task.get("stage_id") or ""))
    here = str(task.get("stage_id") or "")
    maps = _one(c, "SELECT * FROM issue_sync_maps WHERE id=?", (pair.get("map_id") or "",))
    rows = _map_table(c, pair)
    label = _label(str(pair["provider"]))
    lock = (
        not maps
        or maps["pipeline_id"] != (task.get("pipeline_id") or "")
        or bool(maps["scope"] and remote.scope and maps["scope"] not in (remote.scope, remote.scope_key))
    )
    if lock:  # its pipeline, or the issue's project or team, changed: nothing maps the status now
        if state["action_id"]:  # a write queued under the old map no longer goes
            OA = _oa()
            queued = OA.get(c, str(state["action_id"]))
            if queued and queued["state"] in OA.OPEN:
                OA.settle(c, queued, "canceled", error=STALE + "the issue left the project its status map is for")
            c.execute("UPDATE issue_sync_fields SET action_id=NULL WHERE pair_id=? AND field='status'", (pair["id"],))
        pipeline = str(task.get("pipeline_id") or "")
        _hold(
            c,
            pair,
            "status",
            "remap",
            f"The status stopped syncing: map this task's stages to {label} again",
            {"remap": f"/tasks/{pipeline}/edit", "pipeline": pipeline, "scope": remote.scope},
        )
        return False
    if state["action_id"]:
        went = _pending(c, pair, "status", state, str(far), str(far))
        if went in ("held", "waiting"):
            return False
        if went == "confirmed":
            row: Row = _oa().get(c, str(state["action_id"])) or {}
            value, sent_for = _intended(row), _sent_for(row) or here
            # The baseline is the stage the write was sent for: a move since then is decided on the next read.
            _settle(c, pair, "status", _status_base(sent_for, value), sent_for, value)
            return True
        _clear(c, str(pair["id"]), "status")
        state = {**state, "state": "synced", "action_id": None}
    if state["state"] == "conflict":
        if _agrees(rows, task, stage, far):
            _settle(c, pair, "status", _status_base(here, far), here, far)
            return False
        hold = _one(c, "SELECT * FROM issue_sync_holds WHERE pair_id=? AND field='status'", (pair["id"],)) or {}
        detail = cast("Row", json.loads(str(hold.get("detail") or "{}")))
        if hold.get("code") == "remap" or (hold.get("code") == "unmapped_status" and detail.get("remote") != far):
            _clear(c, str(pair["id"]), "status")  # the lock lifted, or the issue moved on: decide again
        else:
            seen: Row = {"remote": far}
            target = _inbound(rows, far)
            if hold.get("code") == "held":  # the move follows the issue; a status that maps nowhere leaves none
                seen["target"] = None if target is None else _engine().DONE if target == DONE else target
            _observed(c, str(pair["id"]), "status", hold, seen)
            return False  # frozen, against both directions, until it agrees or the owner resolves it
    if _agrees(rows, task, stage, far):
        _settle(c, pair, "status", _status_base(here, far), here, far)
        return False
    base = _parse_status_base(state["base"])
    if base is None:
        _hold(
            c,
            pair,
            "status",
            "start_differs",
            "The status differs on each side: pick the one that wins",
            {"local": here, "remote": far},
        )
        return False
    moved_here, moved_there = here != base.get("stage"), _moved_there(rows, base, str(far))
    if moved_here and moved_there:
        _hold(
            c,
            pair,
            "status",
            "conflict",
            "The status changed on both sides: pick the one that wins",
            {"local": here, "remote": far, "base": base},
        )
    elif moved_here:
        want = _outbound(rows, task, stage)
        if want is None:  # this stage is not shown in the provider: nothing goes, and the baseline follows the task
            _settle(c, pair, "status", _status_base(here, str(base.get("status") or "")), here, far, "not_shown")
            return False
        _send(
            c,
            settings,
            pair,
            "status",
            str(want["status_id"]),
            {"status_id": str(want["status_id"]), "status_name": str(want["status_name"] or "")},
            here,
        )
    elif moved_there:
        target = _inbound(rows, far)
        if target is None:  # mapped scope, unmapped status: said once, until the issue moves on
            _hold(
                c,
                pair,
                "status",
                "unmapped_status",
                f"{label}'s status {remote.status_name or far} maps to no stage: map it",
                {"remote": far, "remap": f"/tasks/{task.get('pipeline_id') or ''}/edit"},
            )
            return False
        _status_in(c, pair, task, str(far), target)
    elif str(far) != str(base.get("status") or ""):  # an equivalent status: the baseline takes it, nothing moves
        _settle(c, pair, "status", _status_base(here, str(far)), here, str(far), state.get("reason"))
    return False


def _moved_there(rows: list[Row], base: Row, far: str) -> bool:
    """Whether the issue's status moved since the baseline, by the stage each maps in to (many statuses may map to one
    stage, so a move between them is no change). A baseline with no status id (consented by status name) counts by
    its stage; an unmapped status on either side, by id."""
    was, now = str(base.get("status") or ""), _inbound(rows, far)
    if not was or (now is not None and now == base.get("stage")):
        return now != base.get("stage")
    then = _inbound(rows, was)
    if then is not None and now is not None:
        return then != now
    return far != was


def _status_in(
    c: Any, pair: Row, task: Row, far: str, target: str, actor: str | None = None, why: str | None = None
) -> Row | None:
    """Move the task to the stage the issue's status maps in to; held (a gate, room, a PR queue, a reopen that needs a
    reason) it waits on the owner and the status is frozen both ways. What held it, or None."""
    to = _engine().DONE if target == DONE else target
    held = _apply(c, pair, "status", to, actor, why)
    if held:
        _hold(
            c,
            pair,
            "status",
            "held",
            f"Tico held the move from {_label(str(pair['provider']))}: {held['said']}",
            {**held, "remote": far, "target": to},
        )
        return held
    moved: Row = H.task(c, pair["task_id"]) or {}
    here = str(moved.get("stage_id") or "")
    _settle(c, pair, "status", _status_base(here, far), here, far)
    return None


def _later_pairs(c: Any, provider: P.Provider, pair: Row, remote: Remote) -> list[str]:
    """The live pairs on the issue the read names (by any id it answers to now), this one included, but the one
    consented first: what ends so one task syncs with the issue. Seen from whichever pair is read."""
    ids = _pair_ids(c, provider, pair, remote.aliases)
    group = [pair, *_pairs_on(c, provider, str(pair["tenant_id"]), str(pair["connection_id"]), ids, str(pair["id"]))]
    if len(group) < 2:
        return []
    first = min(group, key=lambda p: (str(p["consented_at"]), str(p["id"])))
    return [str(p["id"]) for p in group if p["id"] != first["id"]]


def _promote(c: Any, pair: Row, remote: Remote) -> Row | None:
    """Key the pair on the issue's immutable id and the key it has now, as this read named them (a pair consented by
    key, an issue moved to another project or team), in the caller's transaction and under the same generation, so a
    write queued for it before stays valid. Should another live pair hold that id already (one `_later_pairs` could
    not see), the later consented of them ends. The pair as it is now; None when it is the one that ended."""
    want = (remote.external_id, remote.key or str(pair.get("external_key") or ""))
    if not remote.external_id or want == (str(pair["external_id"]), str(pair.get("external_key") or "")):
        return pair
    promote = "UPDATE issue_sync_pairs SET external_id=?, external_key=? WHERE id=?"
    try:
        c.execute(promote, (*want, pair["id"]))
    except sqlite3.IntegrityError:  # the partial unique index: one live pair per issue
        holders = _rows(
            c,
            f"SELECT * FROM issue_sync_pairs WHERE provider=? AND tenant_id=? AND external_id=? AND {LIVE} AND id<>?",
            (pair["provider"], pair["tenant_id"], remote.external_id, pair["id"]),
        )
        first = min([pair, *holders], key=lambda p: (str(p["consented_at"]), str(p["id"])))
        later = {str(p["id"]) for p in [pair, *holders] if p["id"] != first["id"]}
        _detach(c, H.TICO_ACTOR, f"id IN ({_marks(later)})", tuple(later), "issue_already_paired")
        if str(pair["id"]) in later:
            return None
        c.execute(promote, (*want, pair["id"]))  # the later pairs ended: the id is this pair's
    if want[1] != str(pair.get("external_key") or ""):
        _shown(c, str(pair["task_id"]))  # an open view shows the issue's key
    return {**pair, "external_id": want[0], "external_key": want[1]}


def settle_pair(c: Any, settings: Any, pair_id: str, generation: int, remote: Remote) -> str:
    """Settle the pair against the issue as `remote` read it, in the caller's transaction: pause it when its task's
    audience changed, then each field on its own. What happened: 'gone' (not active, or another generation now),
    'paused', 'unsynced' (no SYNC), 'again' (a write was confirmed: read the issue again before deciding from it) or
    'settled'."""
    pair = _one(c, "SELECT * FROM issue_sync_pairs WHERE id=?", (pair_id,))
    if not pair or pair["state"] != "active" or int(pair["generation"]) != generation:
        return "gone"
    task: Row | None = H.task(c, pair["task_id"])
    if not task:
        return "gone"
    if _audience_moved(c, pair, task):
        pause(c, str(pair["id"]), AUDIENCE_LINE)
        return "paused"
    sync = sync_of(str(pair["provider"]))
    if sync is None:
        return "unsynced"
    provider = P.get(str(pair["provider"]))
    later = _later_pairs(c, provider, pair, remote) if provider is not None and remote.aliases else []
    if later:
        # The issue answers to keys more than one live pair was consented on (it moved before Tico read the new key,
        # so consent could not see the other): every pair but the first ends, before it writes anything.
        _detach(c, H.TICO_ACTOR, f"id IN ({_marks(set(later))})", tuple(set(later)), "issue_already_paired")
        if str(pair["id"]) in later:
            return "gone"
    promoted = _promote(c, pair, remote)
    if promoted is None:
        return "gone"
    pair = promoted
    states = {str(r["field"]): r for r in _rows(c, "SELECT * FROM issue_sync_fields WHERE pair_id=?", (pair_id,))}
    if "title" in states and states["title"]["state"] != "off":
        if _title(c, settings, pair, sync, task, states["title"], remote):
            return "again"  # the read may be older than the write just confirmed: decide the status on a fresh one
    pair = _one(c, "SELECT * FROM issue_sync_pairs WHERE id=?", (pair_id,)) or pair  # a send may raise its generation
    moved: Row = H.task(c, pair["task_id"]) or task
    if "status" in states and states["status"]["state"] != "off":
        if provider is not None and closeout_owned(
            c, provider, str(pair["tenant_id"]), _pair_ids(c, provider, pair, remote.aliases)
        ):
            # A task was filed for this issue since consent: its status is release close-out's, never sync's.
            _closeout_off(c, pair, H.TICO_ACTOR)
        elif _status(c, settings, pair, moved, states["status"], remote):
            return "again"
    return "settled"


# ----------------------------------------------------------------------------- reading: wake and sweep


def read(store: Any, pairs: list[Row]) -> dict[str, Remote]:
    """Each pair's issue read through its provider (outside any transaction), a call per connection: {pair id:
    Remote} for those read."""
    out: dict[str, Remote] = {}
    groups: dict[tuple[str, str], list[Row]] = {}
    for pair in pairs:
        groups.setdefault((str(pair["provider"]), str(pair["connection_id"])), []).append(pair)
    for (provider, connection_id), group in groups.items():
        sync = sync_of(provider)
        if sync is None:
            continue
        try:
            found = cast(
                "dict[str, Remote]",
                sync.read_many(Connection(store, connection_id), [str(p["external_id"]) for p in group]),
            )
        except Exception:  # noqa: BLE001 - a read that fails tells nothing: the next wake or sweep reads again
            continue
        for pair in group:
            if str(pair["external_id"]) in found:
                out[str(pair["id"])] = found[str(pair["external_id"])]
    return out


def reconcile(store: Any, pair_ids: list[str], again: bool = True) -> int:
    """Read and settle these pairs: one provider read per connection, then one transaction per pair. A pair whose
    write was just confirmed is read once more, so what is decided next comes from a read taken after the write.
    How many settled."""
    if not pair_ids:
        return 0
    with store.read() as c:
        pairs = _rows(
            c,
            "SELECT * FROM issue_sync_pairs WHERE state='active' AND id IN (SELECT value FROM json_each(?))",
            (json.dumps(sorted(set(pair_ids))),),
        )
    found = read(store, pairs)
    done = 0
    reread: list[str] = []
    for pair in pairs:
        if str(pair["id"]) not in found:
            continue
        with store.transaction() as c:
            went = settle_pair(c, store.settings, str(pair["id"]), int(pair["generation"]), found[str(pair["id"])])
        if went in ("settled", "again"):
            done += 1
        if went == "again":
            reread.append(str(pair["id"]))
    if again and reread:
        reconcile(store, reread, again=False)
    return done


def _cursor(c: Any, name: str) -> Row | None:
    return _one(c, "SELECT * FROM issue_sync_cursor WHERE name=?", (name,))


def _set_cursor(c: Any, name: str, seq: int = 0, after_id: str = "") -> None:
    c.execute(
        "INSERT INTO issue_sync_cursor(name, seq, after_id, updated_at) VALUES (?,?,?,?) ON CONFLICT(name) DO UPDATE "
        "SET seq=excluded.seq, after_id=excluded.after_id, updated_at=excluded.updated_at",
        (name, seq, after_id, H.now()),
    )


def wake(store: Any) -> tuple[list[str], bool]:
    """The change log since the engine's cursor (any write to a paired task, a direct SQL write too: the log is fed by
    triggers): pause each pair whose party snapshot shows its audience changed, and answer the active pairs to settle,
    and whether a sweep is due (the log was pruned past the cursor, a bulk change named no task, or no cursor yet)."""
    with store.read() as c:
        cursor = _cursor(c, "changes")
        # Two seeks on the rowid: MIN and MAX in one aggregate walk the whole log, on every turn of an idle server.
        low, high = c.execute(
            "SELECT COALESCE((SELECT MIN(seq) FROM changes), 0), COALESCE((SELECT MAX(seq) FROM changes), 0)"
        ).fetchone()
        live = c.execute("SELECT 1 FROM issue_sync_pairs WHERE state='active' LIMIT 1").fetchone()
        if cursor is None or not live:
            rows: list[Row] = []
        else:
            rows = _rows(
                c,
                "SELECT seq, kind, subject_id, ref, created_at FROM changes WHERE topic='tasks' AND seq>? "
                "ORDER BY seq LIMIT ?",
                (int(cursor["seq"]), WAKE_PAGE),
            )
    if cursor is None or not live:
        if cursor is not None and int(cursor["seq"]) == int(high):
            return [], False  # nothing new in the log: an idle turn writes nothing
        with store.transaction() as c:
            if cursor is None:  # what the log kept since each consent, before the cursor skips past it
                for pair in _rows(c, "SELECT * FROM issue_sync_pairs WHERE state='active'", ()):
                    found = H.task(c, pair["task_id"])
                    if found and _audience_moved(c, pair, found):
                        pause(c, str(pair["id"]), AUDIENCE_LINE)
            _set_cursor(c, "changes", int(high))
        return [], cursor is None
    seen = int(cursor["seq"])
    gap = bool(seen and low and int(low) > seen + 1)
    bulk = any(r["kind"] == "bulk" for r in rows)
    to = int(rows[-1]["seq"]) if len(rows) == WAKE_PAGE else max(int(high), seen)
    touched = sorted({str(r["subject_id"]) for r in rows if r["subject_id"]})
    if not touched and to == seen:
        return [], gap or bulk
    out: list[str] = []
    with store.transaction() as c:
        pairs = _rows(
            c,
            "SELECT * FROM issue_sync_pairs WHERE state='active' AND task_id IN (SELECT value FROM json_each(?))",
            (json.dumps(touched),),
        )
        for pair in pairs:
            task: Row = H.task(c, pair["task_id"]) or {}
            consented = _audience(c, str(pair["id"]), task) if task else ""
            was = [  # each snapshot since consent: who read the task just before that write
                _snapshot_audience(r["ref"])
                for r in rows
                if r["subject_id"] == pair["task_id"] and r["ref"] and str(r["created_at"]) >= str(pair["consented_at"])
            ]
            if any(w is not None and w != consented for w in was) or (task and audience_of(task) != consented):
                pause(c, str(pair["id"]), AUDIENCE_LINE)
            else:
                out.append(str(pair["id"]))
        _set_cursor(c, "changes", to)
    return out, gap or bulk


def settled(store: Any) -> list[str]:
    """Active pairs with a field whose write the outbound gate has finished since (done, failed, canceled, blocked or
    unknown), or whose held write was confirmed later: to settle now."""
    with store.read() as c:
        return [
            str(r[0])
            for r in c.execute(
                "SELECT DISTINCT f.pair_id FROM issue_sync_fields f JOIN issue_sync_pairs p ON p.id=f.pair_id "
                "JOIN outbound_actions a ON a.id=f.action_id WHERE p.state='active' AND ("
                "(f.state='pending' AND a.state IN ('done','failed','canceled','blocked','unknown')) "
                "OR (f.state='conflict' AND a.state='done'))"
            )
        ]


def pairs_named(c: Any, provider: P.Provider, tenant: str, connection_id: str, ids: Any) -> list[str]:
    """The active pairs on the issue `ids` name (its id, its keys) on this tenant, every id Tico knows it by included."""
    found = _pairs_on(c, provider, tenant, connection_id, known_ids(c, provider, connection_id, ids))
    return sorted(str(p["id"]) for p in found if p["state"] == "active")


def mark(c: Any, pair_ids: list[str]) -> int:
    """Mark these pairs to be read again on the engine's next turn (a webhook call named their issues). How many."""
    now = H.now()
    for pair_id in pair_ids:
        c.execute(
            "INSERT INTO issue_sync_dirty(pair_id, rung, marked_at) VALUES (?,1,?) ON CONFLICT(pair_id) DO UPDATE "
            "SET rung=rung+1, marked_at=excluded.marked_at",
            (pair_id, now),
        )
    return len(pair_ids)


def rung(store: Any) -> list[Row]:
    """The marks to read now, oldest first: [{pair_id, rung}]."""
    with store.read() as c:
        return _rows(c, "SELECT pair_id, rung FROM issue_sync_dirty ORDER BY marked_at, pair_id LIMIT ?", (RUNG_PAGE,))


def unmark(store: Any, marks: list[Row]) -> None:
    """Clear the marks just read, each only if no call marked its pair again since (that one is read next turn),
    and any mark left on a pair no longer active."""
    with store.transaction() as c:
        for m in marks:
            c.execute("DELETE FROM issue_sync_dirty WHERE pair_id=? AND rung=?", (m["pair_id"], m["rung"]))
        c.execute(
            "DELETE FROM issue_sync_dirty WHERE pair_id NOT IN (SELECT id FROM issue_sync_pairs WHERE state='active')"
        )


def sweep(store: Any) -> tuple[int, bool]:
    """One page of the active pairs, read and settled, from where the last page stopped: (how many, whether the sweep
    has more pages)."""
    with store.read() as c:
        at = _cursor(c, "sweep")
        after = str(at["after_id"]) if at else ""
        ids = [
            str(r[0])
            for r in c.execute(
                "SELECT id FROM issue_sync_pairs WHERE state='active' AND id>? ORDER BY id LIMIT ?", (after, SWEEP_PAGE)
            )
        ]
    done = reconcile(store, ids)
    more = len(ids) == SWEEP_PAGE
    after_next = ids[-1] if more else ""
    if at is None or int(at["seq"]) != 0 or after != after_next:
        with store.transaction() as c:
            _set_cursor(c, "sweep", 0, after_next)
    return done, more


# ----------------------------------------------------------------------------- the worker

_state: dict[str, Any] = {"store": None, "swept": None, "sweeping": False}


def step(store: Any, clock: Any = None) -> int:
    """One worker turn: the change log, the gate's finished writes, the pairs a webhook call marked, then a sweep page
    when one is due (every SWEEP_S, and at once after a restart or a gap in the log). How many pairs settled."""
    import time

    now = float(clock() if clock is not None else time.monotonic())
    woke, due = wake(store)
    marks = rung(store)
    done = reconcile(store, sorted(set(woke) | set(settled(store)) | {str(m["pair_id"]) for m in marks}))
    if marks:
        unmark(store, marks)
    fresh = due or _state["swept"] is None  # after a restart or a gap: from the first pair, not where a sweep stopped
    if fresh or _state["sweeping"] or now - float(_state["swept"] or 0.0) >= SWEEP_S:
        if fresh:
            with store.transaction() as c:
                _set_cursor(c, "sweep", 0, "")
        if fresh or not _state["sweeping"]:
            _state["swept"] = now
        swept, _state["sweeping"] = sweep(store)
        done += swept
    return done


def _bell() -> Any:
    from . import background

    if "bell" not in _state:
        _state["bell"] = background.Bell()
        _state["loop"] = background.Loop("issue-sync", _state["bell"].ring)
    return _state


def _has_active_pairs(store: Any) -> bool:
    with store.read() as c:
        return c.execute("SELECT 1 FROM issue_sync_pairs WHERE state='active' LIMIT 1").fetchone() is not None


def _refresh(c: Any) -> None:
    if hasattr(c, "after_commit"):
        c.after_commit.append(ring)
    else:
        ring()


def _run(store: Any, halt: Any) -> None:
    import logging

    found = _bell()
    while not halt.is_set():
        seen = found["bell"].rung
        wait = WAKE_S
        try:
            done = step(store)
            if not done and not _has_active_pairs(store):
                wait = IDLE_WAKE_S
        except Exception:  # one failed turn is logged; the next one tries again
            logging.getLogger(__name__).exception("issue sync step failed")
        found["bell"].wait(seen, wait)


def start(store: Any) -> None:
    """Start (or restart, when it died) the engine's worker. Safe to call again."""
    if _state["store"] is not store:
        _state["swept"], _state["sweeping"] = None, False  # a restart sweeps at once
    _state["store"] = store
    _bell()["loop"].start(_run, store)


def ensure() -> None:
    """The scheduler's tick: a worker that died comes back. Nothing before the first `start`."""
    if _state["store"] is not None and not _bell()["loop"].stopped():
        start(_state["store"])


def ring() -> None:
    if "bell" in _state:
        _state["bell"].ring()


# ----------------------------------------------------------------------------- the owner's answers

CHOICES = ("move_as_me", "keep_tico", "keep_external", "wait", "retry")


def _answerer(c: Any, who: Any, task: Row) -> tuple[str, Row]:
    """The person answering for the task's active pair: whoever may work the task as Tico's own task commands judge it
    (the sync's owner too: owning the sync gives no rights over a task they may no longer work)."""
    from . import task_calls as _task_calls

    calls: Any = _task_calls
    actor = person(who)
    H._task_private_writer(c, actor, task)
    pair = _one(c, "SELECT * FROM issue_sync_pairs WHERE task_id=? AND state='active'", (task["id"],))
    if not pair:
        raise Problem("not_found", "This task does not sync now", 404)
    if not calls.can_work(c, actor, task):
        raise Problem("forbidden", "Only someone who may work this task answers its sync", 403)
    return actor, pair


def _fresh(c: Any, pair: Row) -> Row:
    """A new generation for the pair: what was queued under the old one no longer goes."""
    c.execute("UPDATE issue_sync_pairs SET generation=generation+1 WHERE id=?", (pair["id"],))
    return _one(c, "SELECT * FROM issue_sync_pairs WHERE id=?", (pair["id"],)) or pair


def resolve(c: Any, who: Any, settings: Any, task: Row, field: str, choice: str, why: str = "", seen: str = "") -> Row:
    """The owner's answer to a field that waits on them: "Move it as me" (the held move, as them, under every gate
    they meet), "Keep Tico's", "Keep external", "Wait" (stop asking; it stays frozen) or "Retry" (decide again)."""
    if field not in FIELDS or choice not in CHOICES:
        raise Problem("validation", f"Answer {' or '.join(FIELDS)} with one of {', '.join(CHOICES)}", 422)
    actor, pair = _answerer(c, who, task)
    state = _one(c, "SELECT * FROM issue_sync_fields WHERE pair_id=? AND field=?", (pair["id"], field)) or {}
    hold = _one(c, "SELECT * FROM issue_sync_holds WHERE pair_id=? AND field=?", (pair["id"], field))
    if state.get("state") != "conflict" or not hold:
        raise Problem("state", "This field does not wait on anyone", 409)
    if seen and seen != _seen(hold):
        raise Problem("hold_changed", "This changed since you looked. Read it again", 409)
    detail = cast("Row", json.loads(str(hold["detail"] or "{}")))
    if hold["code"] == "unknown" and choice in ("keep_tico", "keep_external"):
        row = _oa().get(c, str(detail.get("action") or ""))
        if row and row["state"] == "unknown":
            return supersede(c, who, settings, row, "tico" if choice == "keep_tico" else "external")
    H.event(c, actor, "issue_sync.resolved", task["id"], {"pair": pair["id"], "field": field, "choice": choice})
    if choice == "wait":
        c.execute("UPDATE issue_sync_holds SET waited_at=? WHERE pair_id=? AND field=?", (H.now(), pair["id"], field))
        c.execute("UPDATE issue_sync_fields SET needs_owner=0 WHERE pair_id=? AND field=?", (pair["id"], field))
        _shown(c, str(task["id"]))
    elif choice == "retry":
        if hold["code"] == "failed":
            pair = _fresh(c, pair)  # the failed write's key would answer the failed row
        _clear(c, str(pair["id"]), field)
        if hold["code"] == "failed" and detail.get("value") is not None:
            _resend(c, settings, pair, field, str(detail["value"]), str(detail.get("action") or ""))
        _oa().after_commit(c, ring)
    elif choice == "move_as_me":
        if field != "status" or not detail.get("target"):
            raise Problem("state", "Only a held move is moved as you", 409)
        # Through the task command a person's own move takes: every check it makes (who may work the task, its gates,
        # room, a reason to push past) is theirs to meet, and a refusal writes nothing.
        from . import task_calls as _task_calls

        calls: Any = _task_calls
        calls.task_move(c, actor, task["id"], str(detail["target"]), why or None)
        moved: Row = H.task(c, task["id"]) or {}
        here = str(moved.get("stage_id") or "")
        _settle(
            c,
            pair,
            "status",
            _status_base(here, str(detail.get("remote") or "")),
            here,
            str(detail.get("remote") or ""),
        )
    elif choice == "keep_tico":
        _keep_tico(c, settings, pair, task, field)
    else:
        _keep_external(c, pair, task, field, detail)
    return {"pair": pair_view(c, str(pair["id"]))}


def _resend(c: Any, settings: Any, pair: Row, field: str, value: str, action_id: str) -> None:
    """The failed write again, under the pair's new generation: what the field chose is kept (its final permit still
    cancels it when the task has moved on since)."""
    if field == "title":
        _send(c, settings, pair, "title", value, {"title": value})
        return
    failed: Row = _oa().get(c, action_id) or {}
    rule = next((r for r in _map_table(c, pair) if str(r["status_id"]) == value), None) or {}
    payload: Row = {"status_id": value, "status_name": str(rule.get("status_name") or "")}
    _send(c, settings, pair, "status", value, payload, _sent_for(failed))


def _keep_tico(c: Any, settings: Any, pair: Row, task: Row, field: str) -> None:
    sync = sync_of(str(pair["provider"]))
    if sync is None:
        raise Problem("state", f"{_label(str(pair['provider']))} cannot be written to yet", 409)
    if field == "title":
        local = str(sync.normalize_title(str(task.get("title") or "")))
        over = len(local) - int(sync.max_title)
        if over > 0:
            raise Problem("too_long", TOO_LONG.format(provider=_label(str(pair["provider"])), over=over), 409)
        _send(c, settings, pair, "title", local, {"title": local})
        return
    want = _outbound(_map_table(c, pair), task, _stage(c, str(task.get("stage_id") or "")))
    if want is None:
        raise Problem("not_mapped", NOT_SHOWN.format(provider=_label(str(pair["provider"]))), 409)
    _send(
        c,
        settings,
        pair,
        "status",
        str(want["status_id"]),
        {"status_id": str(want["status_id"]), "status_name": str(want["status_name"] or "")},
        str(task.get("stage_id") or ""),
    )


def _keep_external(c: Any, pair: Row, task: Row, field: str, detail: Row) -> None:
    far = detail.get("remote")
    if far is None:
        raise Problem("state", "Tico has not read the issue's side yet: retry instead", 409)
    if field == "title":
        sync = sync_of(str(pair["provider"]))
        held = _apply(c, pair, "title", str(far))
        if held:
            _hold(c, pair, "title", "held", f"Tico could not take the title: {held['said']}", {**held, "remote": far})
            return
        value = str(sync.normalize_title(str(far))) if sync is not None else str(far)
        _settle(c, pair, "title", value, value, value)
        return
    target = _inbound(_map_table(c, pair), str(far))
    if target is None:
        raise Problem("not_mapped", "The issue's status maps to no stage: map it first", 409)
    _status_in(c, pair, task, str(far), target)


def may_supersede(c: Any, who: Any, row: Row) -> None:
    """Before anything about a sync write is told: the caller may answer for its task's sync, or it is not found to
    them (404, as for an action they cannot see)."""
    meta = cast("Row", json.loads(str(row.get("metadata") or "{}")))
    pair = _one(c, "SELECT task_id FROM issue_sync_pairs WHERE id=?", (meta.get("pair") or "",))
    task: Row | None = H.task(c, pair["task_id"]) if pair else None
    try:
        if not task:
            raise Problem("not_found", "No such outbound action", 404)
        _answerer(c, who, task)
    except (Problem, H.Refused):
        raise Problem("not_found", "No such outbound action", 404) from None


def supersede(c: Any, who: Any, settings: Any, row: Row, winner: str) -> Row:
    """The third way out of a sync write whose outcome is unknown, beside confirm-sent: the owner picks the side that
    wins. The unknown row stays as it is, marked superseded (it is audited, never looked up or asked about again); a
    new generation's write goes, or the issue's side is taken."""
    if winner not in ("tico", "external"):
        raise Problem("validation", "The winner is tico or external", 422)
    meta = cast("Row", json.loads(str(row.get("metadata") or "{}")))
    pair = _one(c, "SELECT * FROM issue_sync_pairs WHERE id=?", (meta.get("pair") or "",))
    task: Row | None = H.task(c, pair["task_id"]) if pair else None
    if not pair or not task:
        raise Problem("not_found", "The sync this write was for is gone", 404)
    actor, pair = _answerer(c, who, task)
    field = str(meta.get("field") or "")
    state = _one(c, "SELECT * FROM issue_sync_fields WHERE pair_id=? AND field=?", (pair["id"], field)) or {}
    if state.get("action_id") != row["id"]:
        raise Problem("state", "This write no longer decides the field", 409)
    now = H.now()
    c.execute(
        "UPDATE outbound_actions SET metadata=json_set(metadata, '$._tico.superseded', json(?)), updated_at=? WHERE id=?",
        (json.dumps({"by": actor, "at": now, "winner": winner}), now, row["id"]),
    )
    asked = cast("Row", meta.get("_tico") or {}).get("ask")
    if asked:
        from . import owner_asks as _owner_asks

        owner_asks: Any = _owner_asks
        owner_asks.withdraw(c, asked, "Its owner picked the side that wins", row.get("task_id"))
    H.event(c, actor, "issue_sync.superseded", task["id"], {"pair": pair["id"], "action": row["id"], "winner": winner})
    hold = _one(c, "SELECT detail FROM issue_sync_holds WHERE pair_id=? AND field=?", (pair["id"], field))
    detail = cast("Row", json.loads(str((hold or {}).get("detail") or "{}")))
    pair = _fresh(c, pair)
    _clear(c, str(pair["id"]), field)
    if winner == "tico":
        _keep_tico(c, settings, pair, task, field)
    else:
        _keep_external(c, pair, task, field, detail)
    return {"pair": pair_view(c, str(pair["id"]))}
