"""Task list routes: task filters, notes, labels."""

from . import teammate_access
from . import sources as SRC
from . import task_relations as TR
from . import task_roles as TRo

import base64
import json
import re
import sqlite3
from urllib.parse import urlsplit, urlunsplit
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, cast

from .store import H
from . import models as M
from .store import Problem
from fastapi import Request
from fastapi.responses import Response
from . import api_routing
from . import delivery
from . import flight
from . import lifecycle
from . import org_rule_check
from . import task_privacy as privacy
from . import reach
from . import views
from .api_contract import api_v2
from .api_answers.tasks import TaskList
from .deps import Injected

if TYPE_CHECKING:
    from .auth import Auth


# Which of the tables a task's full view reads have a row for it. Most tasks, and nearly every new one, have none in
# most of them, so one statement answers for the lookups it saves; each is found by an index that leads with the task.
TASK_HAS_SQL = (
    "SELECT EXISTS(SELECT 1 FROM task_requesters WHERE task_id=:id) AS requesters,"
    "EXISTS(SELECT 1 FROM schedule_occurrences WHERE task_id=:id) AS routine,"
    "EXISTS(SELECT 1 FROM task_assets WHERE task_id=:id) AS attachments,"
    "EXISTS(SELECT 1 FROM bot_files WHERE task_id=:id) AS files,"
    "EXISTS(SELECT 1 FROM task_links WHERE task_id=:id) AS links,"
    "EXISTS(SELECT 1 FROM task_relations WHERE to_task=:id AND kind='parent') AS children,"
    "EXISTS(SELECT 1 FROM matters WHERE task_id=:id) AS matter"
)


# The query parameters GET /api/v2/tasks takes: its own filters (the handler's keywords below, kept equal by
# test_task_reads) and `on_behalf_of`, which the Agent Ops middleware reads on every v2 route. Any other name is refused:
# FastAPI drops unknown query parameters, so a misspelled or unsupported filter (`assignee=`) used to answer the
# whole list instead of the filtered one.
LIST_FILTERS = frozenset(
    {
        "owner",
        "requester",
        "assignee",
        "status",
        "lane",
        "label",
        "limit",
        "per_stage_limit",
        "offset",
        "sort",
        "number",
        "updated_since",
        "brief",
        "member",
        "role",
        "changed_after",
        "ids",
        "snoozed",
        "q",
        "pipeline",
        "stage",
        "waiting_on",
        "pushed_past",
        "search",
        "owners",
        "stages",
        "requesters",
        "labels",
        "turn",
        "due",
        "after",
        "counts",
        "exact",
        "link",
        "link_url",
        "links",
        "entity",
        "claimable",
        "rank",
        "thread",
    }
)
# `on_behalf_of`, read by the Agent Ops middleware (above).
_LIST_PASSED = frozenset({"on_behalf_of"})


def unknown_filters(names):
    """Refuse a list read naming a filter it does not take (422 `filter`), with the filters it does take."""
    unknown = sorted(set(names) - LIST_FILTERS - _LIST_PASSED)
    if unknown:
        raise Problem(
            "filter", f"Unknown filter: {', '.join(unknown)}. Filters: {', '.join(sorted(LIST_FILTERS))}.", 422
        )


def claimable_match(c, auth, who):
    """The reader's team work or public Support work whose assignee is absent or off."""
    from . import people
    from .task_requirements import active_person

    reader = auth.run_viewer(c, who)
    actor = reader.actor
    if reader.role not in ("owner", "human") or not active_person(c, actor):
        return "0", ()
    roster = views.roster(c, shared=True)
    person = people.person(actor.removeprefix("human:"), roster) or {}
    hidden = teammate_access.Known(c, reader, auth).people
    team = person.get("team")
    members = teammate_access.group_member_actors(c, team, roster) if team else set()
    members = sorted(members - hidden)

    # Outside working hours is async. Only a current, explicit off setting counts as off.
    off = [
        "human:" + row[0]
        for row in c.execute(
            "SELECT id FROM humans WHERE availability='off' "
            "AND (COALESCE(availability_until,'')='' OR availability_until>?)",
            (H.now(),),
        )
        if "human:" + row[0] not in hidden
    ]
    return (
        "tasks.owner_id IN (SELECT value FROM json_each(?)) OR (tasks.private=0 AND "
        "EXISTS (SELECT 1 FROM pipelines p WHERE p.id=tasks.pipeline_id AND p.preset='support' "
        "AND p.retired_at IS NULL AND p.private=0) AND (COALESCE(tasks.assignee_id,'')='' OR "
        "tasks.assignee_id IN (SELECT value FROM json_each(?))))",
        (json.dumps(members), json.dumps(off)),
    )


def stages_named(c, stage):
    """A stage named without its pipeline: the rowids of the live stages of that name in any live pipeline (an
    Only if check's `tasks?stage=Release ready`), or none when `stage` is a stage's id or names none."""
    if c.execute("SELECT 1 FROM stages WHERE id=?", (stage,)).fetchone():
        return []
    return [
        int(r[0])
        for r in c.execute(
            "SELECT s.rowid FROM stages s JOIN pipelines p ON p.id=s.pipeline_id WHERE lower(s.name)=lower(?) "
            "AND s.retired_at IS NULL AND p.retired_at IS NULL",
            (str(stage).strip(),),
        )
    ]


def stage_ids(c, stage):
    """The ids of the stages `stage` names: its id, or its name in any live pipeline; none when it names none."""
    if c.execute("SELECT 1 FROM stages WHERE id=?", (stage,)).fetchone():
        return [stage]
    named = stages_named(c, stage)
    return (
        [r[0] for r in c.execute(f"SELECT id FROM stages WHERE rowid IN ({','.join('?' * len(named))})", named)]
        if named
        else []
    )


@dataclass(frozen=True)
class Services:
    """What the task list's and notes' routes take that Deps (backend/deps.py) does not carry: the org-rule check and
    the task filters, idents and visible-task reader built in create_app and task_actions_routes.core."""

    rule_check: Callable[..., Any]
    rule_target: Callable[..., Any]
    task_filters: Callable[..., Any]
    task_idents: Callable[..., Any]
    visible_tasks: Callable[..., Any]


def wire(
    app: Any,
    *,
    rule_check: Callable[..., Any],
    rule_target: Callable[..., Any],
    task_filters: Callable[..., Any],
    task_idents: Callable[..., Any],
    visible_tasks: Callable[..., Any],
) -> None:
    """The task list routes' services on `app`, where their old register call stood, and Send anyway's replay of a
    held note."""
    auth: Auth = app.state.deps.auth
    app.state.task_list_routes_services = Services(
        rule_check=rule_check,
        rule_target=rule_target,
        task_filters=task_filters,
        task_idents=task_idents,
        visible_tasks=visible_tasks,
    )

    @org_rule_check.replayer("note")
    def rule_replay_note(c, bot, hold, replay, ingest, gate=None):
        body = M.NoteCreate.model_validate(replay["body"])
        # The note's reader must read what the run it came from carries, as for any write to them.
        privacy.require_destination(c, bot, auth.target(c, bot, body.to, need="write"), None, {})
        return _note_write(c, auth, bot, body, org_rule_check.decided(gate))


def _services(request: Request) -> Services:
    return request.app.state.task_list_routes_services


router = api_routing.router()


@router.get(
    "/api/v2/tasks",
    **api_v2(
        "Tasks",
        "listTasks",
        "Tasks the caller can see, brief: each row's version, pipeline_id, stage_id, owner, turn (whose turn it is, and why) and snoozed. q matches title words or #N; status (open, done, closed), number and updated_since filter, member=<actor> keeps the tasks that person or bot is on in some role (role=<name> narrows it to one), assignee=<actor|me> the tasks for that person or bot (who they are for, kept across stage moves; owner= is who has it now), brief=true leaves out bodies. Snoozed tasks are left out unless snoozed=only|all, status=all, or asked for by ids or number. Each answer carries a `cursor`; changed_after=<cursor> with the same filters answers only the tasks changed since (`tasks`) and the ids that left (`gone`), or `reset: true` to read in full. A full read has an ETag: If-None-Match answers 304 when nothing changed. A query parameter that is not one of these filters answers 422 `filter` naming it. counts=stage also answers `counts`: how many tasks the same filters select in each stage, across every page",
        TaskList,
        parameters={
            "counts": "stage: also answer `counts`, the number of tasks these filters select in each stage across "
            "every page (the rows a reader may not read are never counted). Not with changed_after",
            "per_stage_limit": "Cap each stage independently (1–200 rows per stage in the chosen sort) instead of "
            "a single global limit across stages, so busy stages never hide quieter stages on a board. Not with "
            "after, offset, changed_after or sort=priority",
            "exact": "true: an owner or requester that names nobody answers 422, never the list without that "
            "filter (a client asking for one person's tasks must not get every task)",
            "link": "<source>:<type>:<key>[@<connection_id>] (jira:issue:PROJ-12@tool_1, github:pr:acme/app#7) or "
            "the item's URL: only the tasks linking that item through that connection. Use a typed reference "
            "with @<connection_id> for a Jira or Close URL served by several connections",
            "link_url": "An http(s) URL of any page (a Trello card, a doc): only the tasks with a link to it, "
            "compared without case and with or without one trailing slash on its path (not its query). A page "
            "the caller may not open matches nothing. For an item a connection serves, "
            "`link` follows the item itself",
            "links": "false: leave out each row's `links` (its pull requests, pages and sessions), for a list that "
            "shows none of them. They are included by default",
            "entity": "A Contacts entity (an id, email or domain you can see; a merged one is the one it went "
            "into): only the tasks for it. One you cannot see is refused (422 entity)",
            "assignee": "Who the tasks are for (a person or a bot; `me` is the caller), which a stage move does not "
            "change, where owner is who has it now. Empty, or one that names nobody, answers 422",
            "sort": "queue (the default: each owner's queue place, then oldest made), newest or oldest (by when "
            "the task was made), finished (most recently finished first), or priority, with stage: the stage's "
            "tasks in the reader's order from Tico (POST "
            "/api/v2/stages/{stage_id}/sort), each task that order does not hold placed by a quick rule: the "
            "reader's own (they have it) first, then due within two days, above it; the rest below it, newest "
            "first. A priority read is whole, one answer of up to `limit` (500) rows with `truncated: true` past "
            "them, never paged (not with after, offset or changed_after: 422), and adds `sorting` and "
            "`sorting_until`. `after` pages in the same sort",
            "stage": "A stage's id, or its name: within `pipeline` when given, else in every pipeline (the tasks in "
            "any stage of that name)",
            "rank": "search: the search palette's read of `search`, one page of up to `limit`, best match first: open "
            "tasks before done and closed, and within each an exact #number, then an exact title, a title that "
            "starts with the search, a word match in the title, number or labels, and last a match in the task's "
            "request (its first message, each word a prefix) that the reader may read. Snoozed tasks are included "
            "unless `snoozed` says otherwise. No `next_after` or `next_offset`; not with after, offset, "
            "changed_after, counts or sort=priority (422)",
            "claimable": "The person's team work and public Support work with no assignee or an off assignee. "
            "Use a full read because team membership and availability can change independently of tasks",
            "thread": "One of the caller's own Assistant threads, by id: only the tasks made from it "
            "(`origin_thread_id`). `main`, or the Main thread's id (their oldest open Assistant chat), also keeps the "
            "tasks made from no thread. Any other id answers 422 `thread`",
        },
    ),
)
def tasks(
    request: Request,
    response: Response,
    deps: Injected,
    owner: str | None = None,
    requester: str | None = None,
    assignee: str | None = None,
    status: str | None = None,
    lane: str | None = None,
    label: str | None = None,
    limit: int = 500,
    per_stage_limit: int | None = None,
    offset: int = 0,
    sort: str = "queue",
    number: int | None = None,
    updated_since: str | None = None,
    brief: bool = False,
    member: str | None = None,
    role: str | None = None,
    changed_after: str | None = None,
    ids: str | None = None,
    snoozed: str | None = None,
    q: str = "",
    pipeline: str | None = None,
    stage: str | None = None,
    waiting_on: str | None = None,
    pushed_past: bool | None = None,
    search: str = "",
    owners: str | None = None,
    stages: str | None = None,
    requesters: str | None = None,
    labels: str | None = None,
    turn: str | None = None,
    due: str | None = None,
    after: str | None = None,
    counts: str | None = None,
    exact: bool = False,
    link: str | None = None,
    link_url: str | None = None,
    links: bool = True,
    entity: str | None = None,
    claimable: bool = False,
    rank: str | None = None,
    thread: str | None = None,
):
    """Tasks this reader may read. `pipeline` (an id) and `stage` (an id, or a name: in `pipeline`, else in any
    pipeline) keep a pipeline's or a stage's tasks;
    `waiting_on` (a person or a bot) keeps the open tasks with a wait on them (waiting_on.py: a person's or a
    bot's turn, or a bot that can't run); `pushed_past=true` keeps the tasks that entered their stage pushed past
    a requirement (false, the rest). `search`, `owners`, `stages`, `requesters`, `labels`, `turn` and `due`
    are the Tasks page's search and filters, with its meaning (backend/task_match.py). Every page answers
    `next_after` when there is more: pass it back as `after` for the next page (a keyset page, which a task added
    or removed meanwhile does not shift); `next_offset` stays for offset paging. `counts=stage` adds how many tasks
    the filters select in each stage, all pages together, so a board shows a stage's count with one page loaded.
    `link` keeps the tasks that link one outside item (backend/item_sources `parse_ref`), through its connection;
    `link_url` the tasks with a link to one URL, whatever it is."""
    flight.handler_started()
    store = deps.store
    auth = deps.auth
    task_filters = _services(request).task_filters
    task_idents = _services(request).task_idents
    visible_tasks = _services(request).visible_tasks
    from . import task_match
    from . import task_reads as reads
    from . import teammate_access

    who = request.state.identity
    auth.domain(who)
    unknown_filters(request.query_params.keys())
    with store.read_transaction() as c:
        if limit < 1 or limit > 500:
            raise Problem("limit", "limit is between 1 and 500", 422)
        if per_stage_limit is not None:
            if per_stage_limit < 1 or per_stage_limit > 200:
                raise Problem("per_stage_limit", "per_stage_limit is between 1 and 200", 422)
            if pipeline is None:
                raise Problem("per_stage_limit", "per_stage_limit is a pipeline board read: pass pipeline", 422)
            if changed_after is not None or after is not None or offset or sort == "priority":
                raise Problem(
                    "per_stage_limit",
                    "per_stage_limit is a whole board read: not with after, offset, changed_after or sort=priority",
                    422,
                )
        if offset < 0:
            raise Problem("offset", "offset is zero or greater", 422)
        if sort not in ("queue", "finished", "priority", "newest", "oldest"):
            raise Problem("sort", "sort is queue, finished, priority, newest or oldest", 422)
        if sort == "priority" and stage is None:
            raise Problem("sort", "sort=priority is a stage's order: pass stage", 422)
        if sort == "priority" and (changed_after is not None or after is not None or offset):
            # One answer holds the whole order: a page or a delta of it could skip or repeat a row it moved.
            raise Problem("sort", "sort=priority is read whole: not with after, offset or changed_after", 422)
        # Priority is ordered here, in Python (backend/stage_order.py), over the rows the queue order selects.
        order = "queue" if sort == "priority" else sort
        if counts not in (None, "stage"):
            raise Problem("counts", "counts is stage", 422)
        if counts and changed_after is not None:
            raise Problem("counts", "counts is a full read's: not with changed_after", 422)
        if claimable and changed_after is not None:
            raise Problem("claimable", "claimable needs a full read", 422)
        if rank not in (None, "search"):
            raise Problem("rank", "rank is search", 422)
        if rank and (not any(task_match.words(search)) or after is not None or offset or changed_after is not None):
            raise Problem(
                "rank", "rank=search is one page of a search: pass search, not after, offset or changed_after", 422
            )
        if rank and (counts or sort == "priority"):
            raise Problem("rank", "rank=search is its own order: not with counts or sort=priority", 422)
        owner, requester, filters = task_filters(
            c,
            owner=owner,
            requester=requester,
            assignee=who.actor if assignee == "me" else assignee,
            sees=lambda actor: _seen(c, auth, who, actor),
            status=status,
            lane=lane,
            label=label,
            number=number,
            updated_since=updated_since,
            member=member,
            role=role,
            # The palette finds a snoozed task too: it is still open work, only set aside.
            snoozed="all" if rank and snoozed is None else snoozed,
            exact=exact,
            # A snoozed task is off every list until its date unless asked for by id, number or filter.
            by_id=ids is not None or number is not None or bool(re.fullmatch(r"#\d+", q.strip())),
        )
        # One read: the visibility, the rows, the cursor and the ETag agree (backend/task_reads.py).
        visible_sql = auth.task_sql(c, who)
        # Several tasks by id in one read (an agent's "show these"), instead of one GET each.
        typed = None
        if ids is not None:
            typed, found = task_idents(c, who, ids, visible_sql)
            if changed_after is not None:
                raise Problem("ids", "ids and changed_after are separate reads", 422)
        filters.update(order=order, visible_sql=visible_sql, q=q)
        if typed is not None:
            filters["ids"] = [tid for tid in found.values() if tid]
        narrow = _narrowing(c, pipeline, stage, pushed_past)
        if narrow:
            filters["narrow"] = narrow
        if waiting_on is not None:
            waits_on = _waited_on(c, waiting_on, visible_sql, narrow)
            filters["ids"] = [t for t in filters["ids"] if t in waits_on] if "ids" in filters else sorted(waits_on)
        hidden = frozenset(teammate_access.Known(c, who, auth).people if (owners or requesters or turn) else ())
        match = task_match.parse(H.now(), search, owners, stages, requesters, labels, turn, due, hidden=hidden)
        if match.sql:
            filters["match"] = [*filters.get("match", ()), *match.sql]
        if link is not None:
            filters["match"] = [*filters.get("match", ()), _linked_to(c, link)]
        if link_url is not None:
            filters["match"] = [*filters.get("match", ()), _linked_url(c, auth, who, link_url)]
        if claimable:
            filters["match"] = [*filters.get("match", ()), claimable_match(c, auth, who)]
        if thread is not None:
            filters["match"] = [*filters.get("match", ()), _from_thread(c, who, thread)]
        if entity is not None:
            from . import page_links
            from .entities import store as ES

            reader = page_links.entity_reader(c, auth, who)
            entities = ES.get(c, reader, entity) if reader is not None else []
            exact = len(entities) == 1 and str(entities[0]["id"]) == entity
            if changed_after is not None and not exact:
                # A changes read follows one visible entity by its id: an alias (one entity or several), a
                # merged-away id, or one the reader no longer sees could change under it. The client reads in full.
                raise Problem("entity", "Use the entity's id, one you see, with changed_after", 422)
            if not entities:
                # Refused, not an empty list with a cursor: a cache of nothing would outlive a later grant.
                raise Problem("entity", f"No entity {entity} that you can see", 422)
            if len(entities) > 1:
                raise Problem("ambiguous", f"More than one entity matches {entity}; name one by id", 409)
            # tasks.entity_id<>'' lets the partial index tasks_entity serve it.
            fragment = ("tasks.entity_id=? AND tasks.entity_id<>''", (str(entities[0]["id"]),))
            filters["match"] = [*filters.get("match", ()), fragment]
        if after is not None:
            if changed_after is not None or offset:
                raise Problem("after", "after is a page's start: not with changed_after or offset", 422)
            filters["after"] = _keyset_start(after, sort)
        if brief:
            # A brief row leaves out its criteria (`trim_rows`): they are not read. Its public text and size stay
            # read: files.readable_page_refs hides the whole row when one of its plain fields names a page the
            # reader may not open.
            filters["leave_out"] = (*LIST_LEAVE_OUT, "acceptance")

        # How each row is built, never which rows. A row says how many files its task has, not their names: hundreds on
        # some, and half of the answer.
        shape = {"brief": brief, "include_links": links, "include_attachments": False}

        def candidates_of(restrict=None, more=(), first=None):
            """Every row the filters other than the search and Waiting on leave (all of the view's, or `restrict`'s),
            and the WHERE fragments `more` too: [(id, title, number, status)] in the list's order (the `first` ones)."""
            kw = {k: v for k, v in filters.items() if k not in ("visible_sql", "narrow", "order", "after")}
            if more:
                kw["match"] = [*kw.get("match", ()), *more]
            if restrict is not None:
                chosen = set(restrict)
                kw["ids"] = [t for t in kw["ids"] if t in chosen] if "ids" in kw else list(restrict)
            candidates: Any = H.tasks(
                c,
                owner=owner,
                requester=requester,
                limit=first,
                order=order,
                visible=f"({visible_sql}) AND ({narrow})" if narrow else visible_sql,
                keys_only=True,
                **kw,
            )
            return candidates

        def matched(restrict=None):
            """The search's and Waiting on's ids among the rows the other filters leave (all of the view's, or
            `restrict`'s); None when neither is set."""
            if not (match.words or match.turn is not None):
                return None
            with flight.part("select"):
                return task_match.kept(c, match, candidates_of(restrict), visible_sql)

        def palette_rows():
            """rank=search's page (task_match.ranked): Waiting on first narrows the rows, then the search ranks them."""
            from . import thread_search, threads

            requests = thread_search.Requests(c, search)

            def group(done, *more, first=None):
                # Waiting on keeps open tasks alone (its `status='open'` is in match.sql).
                if done and match.turn is not None:
                    return []
                rows = candidates_of(
                    more=(("tasks.status IS NOT 'open'" if done else "tasks.status='open'", []), *more), first=first
                )
                if match.turn is not None and first is None:
                    waited = set(task_match.kept(c, replace(match, words=[]), rows, visible_sql))
                    rows = [row for row in rows if str(row[0]) in waited]
                return rows

            class Groups:
                """The palette's rows a group at a time, Done and Closed read only when Open leaves the page room, and
                each narrowed in SQL first: by the words (task_match.text_sql), and to the tasks whose request matches
                when the index says which (thread_search.Requests.tasks)."""

                def texts(self, done):
                    return group(done, task_match.text_sql(c, match.words))

                def rest(self, done, taken):
                    # The index is read only when the group holds a row past its title hits (one row, read before
                    # Waiting on, which only narrows).
                    others = ("tasks.id NOT IN (SELECT value FROM json_each(?))", [json.dumps(sorted(taken))])
                    if not group(done, others, first=1):
                        return []
                    found = requests.tasks()
                    if found is None:
                        return group(done)
                    if not found:
                        return []
                    return group(done, ("tasks.id IN (SELECT value FROM json_each(?))", [json.dumps(sorted(found))]))

            viewer = threads.viewer(auth, who)
            stored = {}

            def prime(message_ids):
                # A batch of matching requests read together in this snapshot (H.message's lookups seeded too), with
                # the rooms and provenance their checks read, so each check below takes no statement of its own.
                found = H.prime_messages(c, message_ids)
                stored.update(found)
                rows = [dict(row) for row in found.values()]
                privacy.prime_messages(c, [row for row in rows if row.get("restricted") != 0])
                privacy.prime_rooms(c, {row["conversation_id"] for row in rows})

            def readable(message_id):
                # The message's row as primed with its batch (read alone only outside a snapshot); words past what
                # the index was asked are checked on its text.
                row = stored.get(message_id)
                if row is None:
                    row = c.execute(H.MESSAGE_SQL, (message_id,)).fetchone()
                return (
                    row is not None
                    and thread_search.has_words(row["body"], search)
                    and threads.message_readable(c, viewer, dict(row))
                )

            with flight.part("select"):
                ranked = task_match.ranked(
                    c, match, search, Groups(), limit, requests=requests, readable=readable, prime=prime
                )
            if not ranked:
                return []
            filters["ids"] = ranked
            found = visible_tasks(c, who, owner, requester, limit=len(ranked), **shape, **filters)[0]
            place = {tid: i for i, tid in enumerate(ranked)}
            return sorted(found, key=lambda row: place[row["id"]])

        def trim_rows(rows):
            for row in rows:
                if not links:
                    row.pop("links", None)
            # A board or a bot's task list polling many tasks needs neither their text nor their criteria.
            if brief:
                for row in rows:
                    for field in (
                        "body",
                        "acceptance_criteria",
                        "public_title",
                        "public_summary",
                        "requester_count",
                        "external_requesters",
                        "internal_requesters",
                        "important_requesters",
                        "organization",
                        "size",
                    ):
                        row.pop(field, None)
                    for field in ("done_at", "closed_at", "closed_by_id", "assignee_id", "came_from"):
                        if row.get(field) is None:
                            row.pop(field, None)

        if changed_after is not None:
            found = reads.changed(c, changed_after, visible_sql)
            changed_ids = reads.around(c, found[0]) if found else []
            if found is None or len(changed_ids) > reads.CAP:
                return {
                    "tasks": [],
                    "gone": [],
                    "reset": True,
                    "cursor": reads.cursor(c, visible_sql),
                    "next_offset": None,
                }
            was, cursor = found
            # A waiting-on (or ids) selection already in the filters keeps only the changed tasks it holds.
            chosen = set(filters.pop("ids")) if "ids" in filters else None
            changed_ids = [tid for tid in changed_ids if chosen is None or tid in chosen]
            kept = matched(changed_ids) if changed_ids else None
            if kept is not None:
                changed_ids = [tid for tid in changed_ids if tid in set(kept)]
            rows = (
                visible_tasks(c, who, owner, requester, limit=len(changed_ids), ids=changed_ids, **shape, **filters)[0]
                if changed_ids
                else []
            )
            trim_rows(rows)
            gone = reads.gone(c, visible_sql, was, {row["id"] for row in rows})
            result = {"tasks": rows, "gone": gone, "cursor": cursor, "next_offset": None}
        else:
            # Unchanged anywhere: a 304 without reading a row. Changed elsewhere but not in these rows: a 304
            # after reading them, so an idle list on a busy team still sends no body.
            reader = (
                reads.access(visible_sql),
                who.actor,
                who.task_actor,
                sorted(request.query_params.multi_items()),
            )
            # Nothing a row shows moved since the client's copy (`_fast_mark`): a 304 before any row is read.
            fast = None if rank else _fast_mark(c, reader)
            if fast is not None and (held := _held_fast(request, fast)):
                return reads.not_modified(held)
            kept = None if rank else matched()
            if kept is not None:
                filters["ids"] = [t for t in filters["ids"] if t in set(kept)] if "ids" in filters else kept
            sorting = None
            if rank:
                rows = palette_rows()
                last = next_offset = None
            elif sort == "priority":
                named = stages_named(c, stage) if pipeline is None and stage is not None else []
                if len(named) > 1:
                    raise Problem(
                        "stage", "That stage name is in more than one pipeline: give its pipeline or its id", 422
                    )
                stage_id = (
                    cast(sqlite3.Row, c.execute("SELECT id FROM stages WHERE rowid=?", (named[0],)).fetchone())[0]
                    if named
                    else _stage_row(c, pipeline, stage)["id"]
                )
                rows, sorting = _priority_list(
                    c, visible_tasks, who, owner, requester, stage_id, filters, limit, **shape
                )
                last = next_offset = None
            elif per_stage_limit is not None:
                rows, last = visible_tasks(
                    c, who, owner, requester, per_stage_limit=per_stage_limit, **shape, **filters
                )
                next_offset = None
            else:
                rows, last = visible_tasks(
                    c, who, owner, requester, limit=limit, offset=offset, keyset=True, **shape, **filters
                )
                next_offset = offset + limit if last is not None else None
            next_after = _keyset_token(last) if last is not None else None
            trim_rows(rows)
            # The same call as the rows' with the same filters, grouped: the counts and the list cannot select
            # differently. A task in no stage counts in the total only.
            with flight.part("counts"):
                per_stage = visible_tasks(c, who, owner, requester, per_stage=True, **filters) if counts else None
            tallies = (
                {
                    "total": sum(per_stage.values()),
                    "stage": dict(sorted((stage_id, n) for stage_id, n in per_stage.items() if stage_id)),
                }
                if per_stage is not None
                else None
            )
            # The validator is the answer itself and the reader's access. A change this reader cannot read (a
            # hidden ticket, another team's) leaves it as it was, so it sends no new ETag for identical data.
            with flight.part("etag"):
                tag = reads.etag(
                    "tasks",
                    rows,
                    next_offset,
                    next_after,
                    *reader,
                    *([tallies] if tallies is not None else []),
                    *([sorting] if sorting is not None else []),
                )
            if fast is not None:
                tag = f'W/"{fast}.{tag.removeprefix("W/").strip(chr(34))}"'
            if reads.fresh(request, tag) or _held_answer(request, tag):
                return reads.not_modified(tag)
            response.headers["ETag"] = tag
            result = {
                "tasks": rows,
                "next_offset": next_offset,
                "next_after": next_after,
                "cursor": reads.cursor(c, visible_sql),
            }
            if tallies is not None:
                result["counts"] = tallies
            if sorting is not None:
                result.update(sorting)
            if typed is not None:
                # What was asked for and is not here: unknown, ambiguous, outside the filters or not readable.
                returned = {row["id"] for row in rows}
                result["missing"] = [ident for ident in typed if found[ident] not in returned]
        return result


# What can move a task list's rows without moving the reader's access: a `tasks` change, which every write a row
# shows makes (its triggers, and task_reads.run_moved and status_moved for runs, holds, computers and paid shots), a
# pipeline's setup, a bot's or person's row and the roster clock (names, pauses), the team's access settings and each
# teammate's access (backend/teammate_access.py: the people a reader may not see), as needs_share.MARK_SQL reads them.
_FAST_TOPICS = ("tasks", "setup", "bots", "people")
_FAST_SQL = (
    "SELECT "
    + ", ".join(f"(SELECT MAX(seq) FROM changes WHERE topic='{topic}')" for topic in _FAST_TOPICS)
    + ", (SELECT value FROM roster_clock WHERE id=1)"
    + ", (SELECT group_concat(key || '=' || value, char(10)) FROM registry_metadata"
    + " WHERE key IN ('owner', 'access', 'bot_access', 'people'))"
    + ", (SELECT COUNT(*) || ':' || TOTAL(revision) || ':' || IFNULL(MAX(updated_at), '') FROM teammate_accesses)"
)
# A row's words that move with the clock alone (a due date passing, a filter by date) are read again at most this
# long after: the mark carries the minute.
FAST_SECONDS = 60


def _fast_mark(c, reader):
    """The first part of a full list read's ETag: the change marks above, the minute and the reader's access and
    query. The second part is the answer's own hash, so a list whose rows a change elsewhere left as they were is still
    a 304 after it is read. None on a file made before these tables: the answer's hash alone."""
    import hashlib
    import time

    try:
        found = c.execute(_FAST_SQL).fetchone()
    except sqlite3.OperationalError:
        return None
    at = int(time.time() // FAST_SECONDS)
    return hashlib.sha256(json.dumps([tuple(found), at, reader], default=str).encode()).hexdigest()[:12]


def _validators(request):
    """The bare validators of the request's If-None-Match."""
    wanted = request.headers.get("if-none-match") or ""
    return [item.strip().removeprefix("W/").strip('"') for item in wanted.split(",") if item.strip()]


def _held_fast(request, fast):
    """The client's tag whose first part is `fast`, or None."""
    for item in _validators(request):
        first, dot, _ = item.partition(".")
        if dot and first == fast:
            return f'W/"{item}"'
    return None


def _held_answer(request, tag):
    """Whether the client holds this answer under an older first part."""
    answer = tag.removeprefix("W/").strip('"').partition(".")[2]
    return bool(answer) and any(item.partition(".")[2] == answer for item in _validators(request))


def _seen(c, auth, who, actor):
    """Whether `who` may see this person or bot (teammate_access): one they may not is refused as one that is not
    there, so a filter never tells them it exists."""
    if actor == who.actor:
        return True
    if H.is_bot(actor):
        slug = H.actor_id(actor)
        return bool(auth.bot_accesses(c, who, [slug]).get(slug, {}).get("see"))
    return actor not in teammate_access.Known(c, who, auth).people


def _linked_to(c, ref):
    """The list's `link` filter: a WHERE fragment, with its arguments, keeping the tasks that link the outside item
    `ref` names. 422 `link` for a reference that names no source's item."""
    from . import item_sources as IS

    try:
        item = IS.parse_ref(c, ref)
    except ValueError as error:
        raise Problem("link", str(error), 422) from None
    # Item first: the item's few links by task_links_item_key, then only their tasks.
    return (
        "tasks.id IN (SELECT task_id FROM task_links WHERE source=? AND item_type=? AND item_key=? "
        "AND connection_id=?)",
        item,
    )


LINK_URL_MAX = 2000


def _linked_url(c, auth, who, url):
    """The list's `link_url` filter: the tasks with a link to `url`, any kind, compared without case and with or
    without one trailing slash on its path (task_links_url). A URL naming a page the reader may not open matches
    nothing, as one no task links: the list and its counts never say which tasks link it (files.page_ref_denials, the
    check that hides such a link's row). 422 `link_url` for anything but an http(s) URL."""
    from . import files

    url = url.strip()
    try:
        parts = urlsplit(url)
    except ValueError:
        parts = None
    if (
        parts is None
        or len(url) > LINK_URL_MAX
        or parts.scheme.lower() not in ("http", "https")
        or not parts.netloc
        or re.search(r"\s", url)
    ):
        raise Problem("link_url", f"link_url is an http:// or https:// URL of at most {LINK_URL_MAX} characters", 422)
    if files.page_ref_denials(c, auth, auth.run_viewer(c, who), url):
        return ("0", ())
    bare = parts.path.removesuffix("/")
    forms = (url, urlunsplit(parts._replace(path=bare)), urlunsplit(parts._replace(path=bare + "/")))
    return ("tasks.id IN (SELECT task_id FROM task_links WHERE url COLLATE NOCASE IN (?, ?, ?))", forms)


def _from_thread(c, who, thread):
    """The list's `thread` filter: the tasks made from one of the caller's own Assistant threads
    (`tasks.origin_thread_id`). `main`, or the Main thread's id (the oldest open one, assistant.find_room), also keeps
    the tasks made from none: theirs from before threads, and every task no thread made. 422 `thread` for any room that
    is not the caller's own Assistant thread, so the list never says which tasks another person's thread made."""
    from . import assistant, rooms

    main = assistant.find_room(c, who.actor)
    if thread == "main" or (main and thread == main["id"]):
        return ("(tasks.origin_thread_id IS NULL OR tasks.origin_thread_id=?)", ((main or {}).get("id") or "",))
    room = H.conversation(c, thread) or {}
    if (
        room.get("scope") != rooms.PERSONAL
        or room.get("room_key") != rooms.ASSISTANT_ROOM
        or room.get("owner_id") != who.actor
    ):
        raise Problem("thread", "thread is main or the id of one of your own Assistant threads", 422)
    return ("tasks.origin_thread_id=?", (room["id"],))


def _keyset_token(key):
    return base64.urlsafe_b64encode(json.dumps(key, separators=(",", ":")).encode()).decode().rstrip("=")


def _keyset_start(token, sort):
    """The sort key a page's `next_after` carries, checked: four parts in queue order, two in finished order, and
    in made order its order's name, then two (so a page start from another order is refused, not misread)."""
    try:
        key = (
            json.loads(base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)).decode())
            if len(token) < 2000
            else None
        )
    except (ValueError, UnicodeDecodeError):
        key = None
    shapes = {"queue": (int, (int, float), str, str), "finished": (str, str)}.get(sort, (str, str, str))
    if (
        not isinstance(key, list)
        or len(key) != len(shapes)
        or any(isinstance(v, bool) or not isinstance(v, kind) for v, kind in zip(key, shapes, strict=True))
        or (sort in ("newest", "oldest") and key[0] != sort)
    ):
        raise Problem("after", "after is a page's next_after, in the same sort", 422)
    return key


def _stage_row(c, pipeline, stage):
    """The list's stage (its rowid and id), by id, or by its name within `pipeline`; 422 `stage` for none."""
    found = c.execute("SELECT rowid, id FROM stages WHERE id=?", (stage,)).fetchone()
    if not found and pipeline is not None:
        # A stage by its name within the pipeline, as a move takes it (`tico task move <id> Slipping`): a bot
        # that lists "Watching" by name is not refused (Initech, Nov 11).
        found = c.execute(
            "SELECT rowid, id FROM stages WHERE pipeline_id=? AND lower(name)=lower(?) AND retired_at IS NULL",
            (pipeline, str(stage).strip()),
        ).fetchone()
    if not found:
        raise Problem(
            "stage",
            "No such stage in this pipeline"
            if pipeline is not None
            else "No such stage. Give its id, or its name with the pipeline",
            422,
        )
    return found


def _priority_list(c, visible_tasks, who, owner, requester, stage_id, filters, limit, **shape):
    """A stage's list in the reader's priority order (backend/stage_order.py), whole in one answer: every row the
    filters select, by id, arranged by the reader's saved order (the person's own only: a delegated read, an
    agent's or a view's has none, and gets the quick rule) and the quick rule, then its first `limit` rows (at most
    500, as a pipeline page). (rows, {sorting, sorting_until, truncated when rows were left out})."""
    from . import stage_order

    selected = visible_tasks(c, who, owner, requester, ids_only=True, **filters)
    held = stage_order.saved(c, who, stage_id) if stage_order.person_of(who) else None
    ordered = stage_order.arrange(c, str(who.actor), selected, held)
    page = ordered[:limit]
    found = (
        visible_tasks(c, who, owner, requester, limit=len(page), **shape, **{**filters, "ids": page})[0] if page else []
    )
    by_id = {row["id"]: row for row in found}
    state = stage_order.state(held)
    if len(ordered) > len(page):
        state["truncated"] = True
    return [by_id[t] for t in page if t in by_id], state


def _narrowing(c, pipeline, stage, pushed_past):
    """The list's pipeline, stage and pushed-past filters as one WHERE fragment over the task's own columns, or
    None. A pipeline or stage is matched by its rowid, so nothing a caller typed is ever part of the SQL."""
    parts = []
    if pipeline is not None:
        found = c.execute("SELECT rowid FROM pipelines WHERE id=?", (pipeline,)).fetchone()
        if not found:
            raise Problem("pipeline", "No such pipeline", 422)
        parts.append(f"pipeline_id=(SELECT id FROM pipelines WHERE rowid={int(found[0])})")
    if stage is not None:
        named = [] if pipeline is not None else stages_named(c, stage)
        if named:
            parts.append(f"stage_id IN (SELECT id FROM stages WHERE rowid IN ({','.join(str(n) for n in named)}))")
        else:
            rowid = int(_stage_row(c, pipeline, stage)["rowid"])
            parts.append(f"stage_id=(SELECT id FROM stages WHERE rowid={rowid})")
    if pushed_past is not None:
        parts.append(
            ("" if pushed_past else "NOT ")
            + "EXISTS (SELECT 1 FROM visits v WHERE v.task_id=tasks.id AND v.left_at IS NULL "
            "AND v.entered_how='pushed_past')"
        )
    return " AND ".join(parts) or None


WAITING_ON_CAP = 500


def _waited_on(c, actor, visible_sql, narrow):
    """The ids of the open tasks this reader may read that wait on `actor`: a person's or a bot's turn, or a bot
    that can't run. Each task's waits are its own read (waiting_on.py), so at most WAITING_ON_CAP open tasks are
    looked at: a wider ask is refused, to be narrowed by pipeline or stage first."""
    from . import waiting_on as W

    found = H.resolve_actor(c, actor)
    if not found:
        raise Problem("waiting_on", "waiting_on is a person or a bot on the roster", 422)
    where = f"status='open' AND pipeline_id IS NOT NULL AND ({visible_sql})" + (f" AND ({narrow})" if narrow else "")
    ids = [r[0] for r in c.execute(f"SELECT id FROM tasks WHERE {where} LIMIT ?", (WAITING_ON_CAP + 1,))]
    if len(ids) > WAITING_ON_CAP:
        raise Problem(
            "waiting_on",
            f"waiting_on looks at {WAITING_ON_CAP} open tasks at most: add a pipeline or a stage",
            422,
        )
    return {
        tid
        for tid, waits in W.waiting_on_many(c, ids).items()
        if any(w.who == found and w.state in (W.PERSON, W.PAUSED, W.BOT) for w in waits)
    }


# ------------------------------------------------------------------ quiet notes
def _note_view(row, c):
    waiting = H.note_waiting(c, row)
    return {
        "id": row["id"],
        "from": row["from_actor"],
        "to": row["to_actor"],
        "text": row["body"],
        "created_at": row["created_at"],
        "waiting": waiting,
        "carried": bool(row.get("carried_by")) and not waiting and not row.get("canceled_at"),
        "carried_by": row.get("carried_by"),
        "canceled_at": row.get("canceled_at"),
    }


def _note_bots(row):
    return [H.actor_id(a) for a in (row["from_actor"], row["to_actor"]) if str(a).startswith("bot:")]


def _note_levels(c, auth, who, rows):
    """The caller's access to every bot `_note_visible` asks about for `rows`, in one pass (Auth.bot_accesses decides
    each bot on its own, so it answers a page as it answers one note)."""
    if who.role == "bot":
        return {}
    asked = [bot for row in rows if who.actor != row["from_actor"] for bot in _note_bots(row)]
    return auth.bot_accesses(c, who, asked) if asked else {}


def _prime_notes(c, auth, who, rows):
    """What `_note_view` and `_note_visible` read of a page of notes, read for the whole page: each copied note's source
    message, its thread and root, whether the asker and each recipient bot are members of those roots, and the runs
    that carry notes. The checks that follow still decide each note; they read none of these rows again."""
    from . import live_privacy, read_cache, thread_views, threads

    stored = H.prime_messages(c, [r["message_id"] for r in rows if r.get("message_id")])
    carried = sorted({str(r["carried_by"]) for r in rows if r.get("carried_by")})
    if carried:
        from .hubdb_quiet_notes import NOTE_CARRIER_SQL

        held = {
            str(r[0])
            for r in c.execute(
                "SELECT id FROM attempts WHERE id IN (SELECT value FROM json_each(?)) "
                "AND state IN ('leased','running','completed')",
                (json.dumps(carried),),
            )
        }
        # As hubdb._one reads it: a row as a dict, or None.
        read_cache.prime(c, NOTE_CARRIER_SQL, {(aid,): {"1": 1} if aid in held else None for aid in carried})
    if not stored:
        return
    threads_of = {str(m["conversation_id"]) for m in stored.values() if m["conversation_id"]}
    H.prime_conversations(c, threads_of)
    roots = set()
    task_ids = set()
    for tid in threads_of:
        row = threads.thread_row(c, tid)
        if row and row.get("task_id"):
            task_ids.add(str(row["task_id"]))
        roots.add(str((row or {}).get("root_id") or tid))
    H.prime_conversations(c, roots)
    for rid in roots:
        row = threads.thread_row(c, rid)
        if row and row.get("task_id"):
            task_ids.add(str(row["task_id"]))
    if task_ids:
        H.prime_tasks(c, task_ids, with_tags=False)
    # Prime attempt_messages, message refs and provenance checks together instead of per-note queries.
    threads.prime_checks(c, list(stored.values()))
    # Each room's meeting provenance, otherwise read room by room by the read checks below.
    live_privacy.sources(c).prime_conversations(threads_of | roots)
    viewers = [threads.viewer(auth, who)]
    viewers += [threads.actor_viewer(c, bot) for bot in sorted({r["to_actor"] for r in rows if r.get("message_id")})]
    for v in viewers:
        if v is not None:
            thread_views.prime_viewer_members(c, v, roots)


def _note_visible(c, auth, who, row, levels=None):
    # A note copied from a message is read only while its recipient still reads that message (the same check a
    # run's claim makes, threads.revalidate_notes), whoever asks, and only by who may read that message themselves.
    from . import threads

    if not threads.note_readable(c, row, row["to_actor"]):
        return False
    # A bot sees the notes it left and the ones left for it; a person, the ones they left and
    # every note between bots whose activity they may read.
    if who.role == "bot":
        allowed = who.actor in (row["from_actor"], row["to_actor"])
    elif who.actor == row["from_actor"]:
        allowed = True
    else:
        bots = _note_bots(row)
        found = levels if levels is not None else auth.bot_accesses(c, who, bots)
        allowed = all(found[bot]["read"] for bot in bots)
    return allowed and threads.note_source_shown(c, auth, who, row)


def _note_write(c, auth, who, body, rc=None):
    to = auth.target(c, who, body.to, need="write")
    reach.check(c, who, to, "chat")
    lifecycle.refuse_send(c, who, to, what="a note")
    rule = org_rule_check.apply(c, rc, body.text, {"body": body.model_dump(mode="json", by_alias=True)})
    if rule and rule.get("held"):
        return org_rule_check.answer(rule)
    # A note is a deferred message to the bot's next run of any kind; `defer_for` wakes it by then.
    made = H.note_create(c, who.actor, to, org_rule_check.warned_text(rule, body.text))
    due = delivery.defer(c, made["to_actor"], "note", made["id"], defer_for=body.defer_for)
    return {
        "note": {**_note_view(made, c), "sent_as": delivery.sent_as("defer", due)},
        **org_rule_check.answer(rule),
    }


@router.post("/api/v2/notes")
def create_note(request: Request, body: M.NoteCreate, deps: Injected):
    store = deps.store
    auth = deps.auth
    mutate = deps.mutate
    rule_check = _services(request).rule_check
    rule_target = _services(request).rule_target
    who = request.state.identity
    reach.precheck(store, who, lambda c: reach.check(c, who, auth.target(c, who, body.to, need="write"), "chat"))
    rc = rule_check(who, "note", body.text, lambda c: [rule_target(c, who, body.to)])
    return mutate(request, body, lambda c: _note_write(c, auth, who, body, rc))


@router.get("/api/v2/notes")
def notes(
    request: Request,
    deps: Injected,
    to: str | None = None,
    sender: str | None = None,
    since: str | None = None,
    waiting: bool = False,
    limit: int = 200,
):
    store = deps.store
    auth = deps.auth
    who = request.state.identity
    auth.domain(who)
    if limit < 1 or limit > 500:
        raise Problem("limit", "limit is between 1 and 500", 422)
    # One snapshot: the page's source messages are read together once, for both checks each copied note makes.
    with store.read_transaction() as c:
        where, args = [], []
        if to:
            where.append("n.to_actor=?")
            args.append(H.resolve_actor(c, to) or to)
        if sender:
            where.append("n.from_actor=?")
            args.append(H.resolve_actor(c, sender) or sender)
        if since:
            where.append("n.created_at>=?")
            args.append(views.since_time(since))
        if waiting:
            where.append(H.NOTE_WAITING_SQL)
        if who.role == "bot":
            where.append("(n.from_actor=? OR n.to_actor=?)")
            args += [who.actor, who.actor]
        elif who.role == "human":
            hidden = ["bot:" + slug for slug in sorted(auth.unreadable_bots(c, who))]
            if hidden:
                marks = "(" + ",".join("?" * len(hidden)) + ")"
                where.append(f"(n.from_actor=? OR NOT (n.from_actor IN {marks} OR n.to_actor IN {marks}))")
                args += [who.actor, *hidden, *hidden]
        sql = (
            "SELECT n.* FROM notes n"
            + (" WHERE " + " AND ".join(where) if where else "")
            + " ORDER BY n.created_at DESC, n.id DESC LIMIT ?"
        )
        rows = [dict(r) for r in c.execute(sql, (*args, limit))]
        _prime_notes(c, auth, who, rows)
        levels = _note_levels(c, auth, who, rows)
        return {"notes": [_note_view(r, c) for r in rows if _note_visible(c, auth, who, r, levels)]}


@router.post("/api/v2/notes/{nid}/cancel")
def cancel_note(request: Request, nid: str, body: M.Empty, deps: Injected):
    auth = deps.auth
    mutate = deps.mutate

    def work(c):
        who = request.state.identity
        row = H.note(c, nid)
        if not row or not _note_visible(c, auth, who, row):
            raise Problem("not_found", "Note not found", 404)
        return {"note": _note_view(H.note_cancel(c, who.actor, nid, human=who.role in ("human", "owner")), c)}

    return mutate(request, body, work)


@router.get(
    "/api/v2/tasks/labels",
    **api_v2("Tasks", "listTaskLabels", "Labels in use (ETag: If-None-Match answers 304 when unchanged)"),
)
def task_labels(request: Request, response: Response, deps: Injected):
    store = deps.store
    auth = deps.auth
    from . import task_reads as reads

    who = request.state.identity
    auth.domain(who)
    with store.read() as c:
        visible_sql = auth.task_sql(c, who)
        # The tag is of the labels this reader sees, not of the newest task change: an edit to a task it cannot
        # read leaves the tag, and the answer, as they were.
        keys = H.labels_in_use(c, visible_sql)
        tags = [H.tag_by_key(c, key) for key in keys]
        tag = reads.etag("labels", reads.access(visible_sql), reads.names(c), who.actor, keys, tags)
        if reads.fresh(request, tag):
            return reads.not_modified(tag)
        response.headers["ETag"] = tag
        return {"labels": keys, "tags": tags}


# A tag on a list row: what a chip shows (its label, metadata) and who owns its area. The task's own read and
# GET /api/v2/tags/{id} carry the rest (its notes, writers, template and dates), the same for every task it is on.
LIST_TAG_FIELDS = ("id", "key", "label", "kind", "owner", "metadata")


# The task columns a list row never shows, each up to pages of text: `body` is a server column (SERVER_COLUMNS) and
# `checkpoint` is the full task view's alone. A list page reads its rows without them.
LIST_LEAVE_OUT = ("body", "checkpoint", "delegation_origin", "origin_thread_id")


def readers(auth):

    # The columns of a task's row that are the server's own, never in a view. `prefix` is read as the task's label
    # (hubdb.ticket_refs); a list of 500 rows carries no copy of it. `body` is the description tasks no longer have:
    # what was asked is the first message on the task's chat. `human_id` is the retired Human, frozen for a rolled-back
    # server: its people are the assignee or the `human` role now. `origin_thread_id` names a person's own Assistant
    # thread: a list reads it only through its `thread` filter, which takes the caller's own threads alone.
    SERVER_COLUMNS = (
        "checkpoint_state",
        "work_revision",
        "occurrence_step",
        "rule_due_id",
        "prefix",
        "body",
        "human_id",
        "delegation_origin",
        "origin_thread_id",
    )

    def plain_view(row, c=None):
        """A task's plain fields, as every view of it starts: the row, without the server's own columns."""
        value = {
            "id": row["id"],
            "short_id": row["id"][:8],
            **{k: v for k, v in row.items() if k not in SERVER_COLUMNS},
            "acceptance_criteria": json.loads(row.get("acceptance") or "[]"),
            "labels": H.task_labels(row),
            "lane": row.get("lane") or "company",
            "came_from": row.get("came_from"),
            "private": H.task_private(c, row),
            "cover": None,
        }
        value.pop("acceptance", None)
        value["readers"] = H.task_readers(row) if value["private"] else []
        if not value.get("occurrence"):
            value.pop("occurrence", None)  # only a due-date routine's task has one: a board of 500 carries none
        if value.get("routine"):
            value["routine"] = True
        else:
            value.pop("routine", None)  # present only on housekeeping (H.task_create): most rows are not
        return value

    def task_view(row, c=None, visible_sql="1", who=None, *, parts=None, has_children=None):
        """The task as JSON, full (docs/dev/pipelines-v3-cutover.md, "The task as JSON"): its plain fields with the
        engine's (H.task_view: where it is, whose turn it is, what it takes to leave its stage, for this reader) laid
        over them. Without a connection, the plain fields alone. `has_children`: TR.has_children's answer, when the
        caller has it from this snapshot."""
        if c is not None and "tags" not in row:  # H.task's row has its own
            H.hydrate_task_tags(c, [row])
        value = plain_view(row, c)
        if c is None:
            return value
        # What it reads (the tasks it filed, its stage inputs) as the request reads (task_privacy.actor: a lease of the
        # shared Assistant by its run's scope); what it may do stays the acting identity's (`who`).
        principals = privacy.actor(who) if who is not None else None
        viewer = principals[-1] if isinstance(principals, tuple) else principals
        # Another task it names is shown under the reader's whole rule, the one a direct read of that task uses.
        rule = auth.task_sql(c, who) if who is not None and visible_sql == "1" else visible_sql
        from . import waiting_on

        turn_for = waiting_on.turn_viewer(who)
        value.update(H.task_view(c, row["id"], viewer, rule, inputs=True, turn_for=turn_for) or {"stage_since": None})
        value["relations"] = TR.grouped(c, [row["id"]], rule)[row["id"]]
        # The task above it by id only to a reader of that task: anyone else sees "a private task" there, whose id is
        # None, or nothing.
        above = value["relations"].get("parent")
        value["parent_id"] = above[-1]["id"] if above else None
        value["roles"] = TRo.roles_of(c, row["id"])
        from .task_publication import stats, EMPTY_STATS

        has = c.execute(TASK_HAS_SQL, {"id": row["id"]}).fetchone()
        value.update(EMPTY_STATS)
        if has["requesters"]:
            value.update(stats(c, [row["id"]]).get(row["id"], {}))
        if has["routine"]:
            routine = c.execute("SELECT schedule_id FROM schedule_occurrences WHERE task_id=?", (row["id"],)).fetchone()
            value.update(routine_id=routine["schedule_id"])
        value["origin_actor"] = H.task_origin(c, row)
        value["request"] = H.task_request(c, row["id"])
        if filed := SRC.filers(c, [row["id"]]).get(row["id"]):
            value["filer"] = filed
        from . import channel_hooks

        if sent := channel_hooks.mail().sends_for_tasks(c, [row["id"]]).get(row["id"]):
            value["email_send"] = sent
        if who is not None and visible_sql != "1":
            value["from_person"] = views.person_origin(c, row, visible_sql, who.actor)
        # The Assistant thread it was made from, to the person whose own chat that is and nobody else (sql.HIDDEN).
        if who is not None and (origin := row.get("origin_thread_id")):
            room = c.execute(
                "SELECT id, subject FROM conversations WHERE id=? AND owner_id=?", (origin, who.actor)
            ).fetchone()
            if room:
                value["origin_thread"] = {"id": room["id"], "title": room["subject"] or ""}
        from . import task_reads

        from .blobs import brief

        attachments = (
            [
                brief(r)
                for r in c.execute(
                    "SELECT b.* FROM blobs b JOIN task_assets a ON a.blob_id=b.id WHERE a.task_id=?", (row["id"],)
                )
            ]
            if has["attachments"]
            else []
        )
        pictured = {row["id"]} if has_media(attachments) else set()
        if pictured or has["files"]:  # else it has no picture, and `cover` is already None
            value["cover"] = task_reads.covers(c, [row["id"]], asset_ids=pictured).get(row["id"])
        value["attachments"] = attachments
        value["links"] = H.task_links(c, row["id"]) if has["links"] else []
        children = bool(has["children"]) if has_children is None else has_children
        summary = H.children_summary(c, row["id"], visible_sql, has_children=children)
        value["children_summary"] = summary
        value["pr_state"] = H.pr_state(value["links"])
        # Its own children that the reader may see: the summary counts them under the same rule.
        value["parts"] = parts or {"total": summary["direct_total"], "done": summary["direct_done"]}
        from . import risk

        # Its facts as a matter, when it carries a risk's.
        matter = risk.matter_of(c, who, row["id"]) if has["matter"] else None
        if matter:
            value["matter"] = matter
        if who is not None:
            from .files import readable_earlier, readable_page_refs

            if (entity := value.get("entity_id")) and task_reads.hidden_help_links(c, auth, who, {row["id"]: entity}):
                value["entity_id"] = ""
            # An OK's page from an earlier stage may live on another task: the file's own read check decides it. Pages
            # are read as the request reads (auth.run_viewer: a lease of the shared Assistant as its run's person).
            reader = auth.run_viewer(c, who)
            for entry in value.get("to_leave") or []:
                readable_earlier(c, auth, reader, entry)
            value = readable_page_refs(c, auth, reader, value)
            value = teammate_access.Known(c, who, auth).task(value)  # people the reader may not see
            from . import goal_routes

            if value.get("goal_id") and goal_routes.hidden_goal_ids(c, auth, who, [value["goal_id"]]):
                value["goal_id"] = None  # a goal of a bot the reader may not Read is not named, not even by id
        # `readers` by its newer name (docs/tasks.md); a list row carries only `readers`.
        value["shared_with"] = value["readers"]
        return value

    def list_tags(c, who, rows):
        """{tag id: what a list row shows of it}: LIST_TAG_FIELDS, or the whole tag's placeholder when a page it names
        is one the reader may not open. Each distinct tag on the page is checked whole, in one pass, before it is cut
        down, so a denied page in its notes still hides it (files.readable_page_refs, as a full read does)."""
        from .files import readable_page_refs

        distinct = {tag["id"]: tag for row in rows for tag in row.get("tags") or ()}
        checked = cast(
            "list[dict[str, Any]]", readable_page_refs(c, auth, auth.run_viewer(c, who), list(distinct.values()))
        )
        return {
            tag_id: shown if shown.get("removed") is True else {k: shown[k] for k in LIST_TAG_FIELDS if k in shown}
            for tag_id, shown in zip(distinct, checked, strict=True)
        }

    def links_of(c, ids):
        """{task id: its links as a list row shows them}, oldest first. Read once a snapshot for each task, the same for
        every reader; each caller gets dicts of its own, which it then cuts to what its reader may open."""
        from . import read_cache

        values = read_cache.cache(c)
        kept = {} if values is None else values
        unread = [tid for tid in ids if ("task_links", tid) not in kept]
        if unread:
            found = {tid: [] for tid in unread}
            for link in c.execute(
                f"SELECT id,task_id,kind,url,title,state,added_by,created_at,pr_sha,pr_merged_at,repo,number,branch,"
                f"computer_id,path,checks,mergeable,review_state,pending_comments,updated_at "
                f"FROM task_links WHERE task_id IN ({','.join('?' * len(unread))}) ORDER BY created_at",
                unread,
            ):
                # Not a link's record, its empty columns or its own write time (a computer's heartbeat rewrites that
                # every minute): the task's read and its /links have them, and every open tab gets each list change.
                skipped = ("detail", "pr_sha", "updated_at")
                found[link["task_id"]].append(
                    {k: v for k, v in dict(link).items() if v is not None and k not in skipped}
                )
            kept.update({("task_links", tid): shown for tid, shown in found.items()})
        return {tid: [dict(link) for link in kept[("task_links", tid)]] for tid in ids}

    def has_media(files):
        """Whether one of these attachments is an image or a video, as task_reads.covers finds them: lowercased, as
        SQLite's LIKE ignores case."""
        return any(str(f["content_type"] or "").lower().startswith(("image/", "video/")) for f in files)

    def whole_parts(c, ids, include_attachments=True):
        """{task id: (requester stats, roles, attachments, routine id, origin actor, filer)}: what a whole list row adds
        as stored, with no condition on who reads it. Read once a snapshot for each task, the same for every reader;
        each caller gets dicts and lists of its own, which it then cuts to what its reader may open. Without
        `include_attachments`, (how many it has, whether one is an image or a video) stands in their place, kept apart
        so a caller that needs them never gets the count."""
        from . import read_cache
        from .task_publication import EMPTY_STATS, stats

        values = read_cache.cache(c)
        kept = {} if values is None else values
        kind = "task_whole_neutral" if include_attachments else "task_whole_counts"
        unread = [tid for tid in ids if (kind, tid) not in kept]
        if unread:
            marks = ",".join("?" * len(unread))
            requesters, roles, filed = stats(c, unread), TRo.grouped(c, unread), SRC.filers(c, unread)
            routines = {
                row["task_id"]: row["schedule_id"]
                for row in c.execute(
                    f"SELECT task_id,schedule_id FROM schedule_occurrences WHERE task_id IN ({marks})", unread
                )
            }
            attachments: dict[str, Any] = {tid: [] if include_attachments else (0, False) for tid in unread}
            if include_attachments:
                # Each without its URL, /api/v2/files/<id> (the task's own read has it): a task can carry hundreds.
                for asset in c.execute(
                    f"SELECT a.task_id,b.id,b.name,b.size,b.content_type FROM task_assets a "
                    f"JOIN blobs b ON b.id=a.blob_id WHERE a.task_id IN ({marks})",
                    unread,
                ):
                    attachments[asset["task_id"]].append({k: asset[k] for k in ("id", "name", "size", "content_type")})
            else:
                for tid, count, media in c.execute(
                    f"SELECT a.task_id,COUNT(*),MAX(b.content_type LIKE 'image/%' OR b.content_type LIKE 'video/%') "
                    f"FROM task_assets a JOIN blobs b ON b.id=a.blob_id WHERE a.task_id IN ({marks}) "
                    f"GROUP BY a.task_id",
                    unread,
                ):
                    attachments[tid] = (count, bool(media))
            origins = {}
            for event in c.execute(
                f"SELECT target,detail FROM events WHERE actor=? AND action='task.origin' "
                f"AND target IN ({marks}) ORDER BY target,created_at DESC",
                (H.TICO_ACTOR, *unread),
            ):
                if event["target"] in origins:
                    continue
                origin = (H._json(event["detail"], {}) or {}).get("bot")
                origins[event["target"]] = origin if H.is_bot(origin) else None
            for tid in unread:
                kept[(kind, tid)] = (
                    {**EMPTY_STATS, **requesters.get(tid, {})},
                    roles[tid],
                    attachments[tid],
                    routines.get(tid),
                    origins.get(tid),
                    filed.get(tid),
                )
        found = {}
        for tid in ids:
            counts, roles, files, *plain = kept[(kind, tid)]
            own_roles = {role: list(actors) for role, actors in roles.items()}
            files = [dict(file) for file in files] if include_attachments else files
            found[tid] = (dict(counts), own_roles, files, *plain)
        return found

    def task_views(rows, c, who, visible_sql="1", brief=False, include_links=True, include_attachments=True):
        """One task-list page (docs/dev/pipelines-v3-cutover.md, "The task as JSON"): each row's plain fields
        and the engine's brief ones (turn, snoozed), with a fixed number of reads for the whole page. `rows`
        were read on `c` under `visible_sql`, the reader's rule, as every list does. With `brief=True`, skips
        detail-only rollups (requester stats, covers, relations, roles, attachments, children_summary, parts,
        origin_actor, filer, routine_id, pr_state) that board/list and live-stream callers do not read. A brief row
        with `include_links=False` has no `links`, and they are not read; a whole row's pr_state is made from them.
        A whole row with `include_attachments=False` has `files`, how many attachments it has, in their place."""
        if not rows:
            return []
        H.hydrate_task_tags(c, [row for row in rows if "tags" not in row])  # H.tasks' rows have theirs
        ids = [row["id"] for row in rows]
        from . import task_engine

        task_engine.prime_places(c, rows)  # each row's stage and pipeline, read together for the waits below
        marks = ",".join("?" * len(ids))
        from . import task_reads

        if brief:
            # The task above each row, by id only where this reader reads it (the rows' own rule).
            parents = {
                r[0]: r[1]
                for r in c.execute(
                    f"SELECT r.from_task, r.to_task FROM task_relations r INDEXED BY task_relations_from "
                    f"WHERE r.kind='parent' AND r.from_task IN ({marks}) "
                    f"AND EXISTS (SELECT 1 FROM tasks WHERE tasks.id=r.to_task AND ({visible_sql}))",
                    ids,
                )
            }
            covers = relations = stored = summaries = {}
        else:
            stored = whole_parts(c, ids, include_attachments)
            for row in rows:
                row.update(stored[row["id"]][0])
            pictured = {tid for tid in ids if (has_media(stored[tid][2]) if include_attachments else stored[tid][2][1])}
            covers = task_reads.covers(c, ids, asset_ids=pictured)
            relations = TR.grouped(c, ids, visible_sql)
            # Parent ids come straight from `relations`, which already checked `visible_sql` (private placeholders carry id=None).
            parents = {}
            for tid, grouped_rel in relations.items():
                rel_parents = grouped_rel.get("parent")
                if rel_parents and rel_parents[-1]["id"] is not None:
                    parents[tid] = rel_parents[-1]["id"]
            summaries = H.children_summaries(c, ids, visible_sql)

        with_links = include_links or not brief
        links = links_of(c, ids) if with_links else {}

        from . import channel_hooks

        email_sends = channel_hooks.mail().sends_for_tasks(c, ids)
        # The rows each row's from_person reads, read for the whole page first; each row is still decided one at a
        # time by the same code below.
        views.prime_list_origins(c, visible_sql, rows)
        from . import waiting_on

        task_reads.brief(c, rows, visible_sql, waiting_on.turn_viewer(who))
        tags = list_tags(c, who, rows)
        linked = {row["id"]: row["entity_id"] for row in rows if row.get("entity_id")}
        hidden = task_reads.hidden_help_links(c, auth, who, linked)
        from . import goal_routes

        hidden_goals = goal_routes.hidden_goal_ids(c, auth, who, [row.get("goal_id") for row in rows])
        result = []
        for row in rows:
            tid = row["id"]
            value = plain_view(row, c)
            if tid in hidden:
                value["entity_id"] = ""
            if value.get("goal_id") in hidden_goals:
                value["goal_id"] = None
            value.pop("checkpoint", None)  # up to a page of text per task; the full task view carries it
            value["tags"] = [dict(tags[tag["id"]]) for tag in value["tags"]]
            value["parent_id"] = parents.get(tid)
            if with_links:
                value["links"] = links[tid]
            value["from_person"] = views.person_origin(c, row, visible_sql, who.actor)
            if brief:
                value.pop("cover", None)
            else:
                summary = summaries[tid]
                _, roles, attachments, routine_id, origin_actor, filer = stored[tid]
                value.update(
                    {
                        "relations": relations[tid],
                        "roles": roles,
                        "parts": {"total": summary["direct_total"] or 0, "done": summary["direct_done"] or 0},
                        "children_summary": summary,
                        "pr_state": H.pr_state(links[tid]),
                        **({"attachments": attachments} if include_attachments else {}),
                        "cover": covers.get(tid),
                        "origin_actor": origin_actor,
                    }
                )
                if routine_id is not None:
                    value["routine_id"] = routine_id
                if filer is not None:
                    value["filer"] = filer
            if tid in email_sends:
                value["email_send"] = email_sends[tid]
            if stored and not include_attachments:
                value["files"] = stored[tid][2][0]
            result.append(value)
        from .files import readable_page_refs

        result = readable_page_refs(c, auth, auth.run_viewer(c, who), result)
        return teammate_access.Known(c, who, auth).tasks(result)  # people the reader may not see

    cast(Any, task_views)._supports_brief = True

    def mover(c, who):
        """Whether this person may move any task: the Owner or an Admin."""
        return who.role == "owner" or who.role == "human" and H.can_move(c, who.actor)

    def visible_tasks(
        c,
        who,
        owner=None,
        requester=None,
        status=None,
        lane=None,
        label=None,
        limit=500,
        offset=0,
        order="queue",
        visible_sql=None,
        narrow=None,
        keyset=False,
        per_stage=False,
        per_stage_limit=None,
        ids_only=False,
        brief=False,
        include_links=True,
        include_attachments=True,
        **more,
    ):
        """A page of the tasks `who` may read. `narrow` is a further WHERE fragment over the task's own columns (a
        list's pipeline, stage or pushed-past filter, task_list_routes._narrowing): it picks the rows only, while the
        rows are still read with the reader's own visibility. With `keyset`, the second value is the last row's sort
        key when there is more (the next page's `after`), not an offset. With `per_stage`, the answer is instead
        {stage_id: count} of every task the same filters select, across all pages, from one grouped read
        (H.tasks per_stage): a list's counts go through here so they never select differently from its rows. With
        `ids_only`, the ids of every task they select, in queue order (a priority list's, ordered in Python)."""
        auth.domain(who)
        visible_sql = visible_sql or auth.task_sql(c, who)
        more.setdefault("leave_out", LIST_LEAVE_OUT)
        selection: dict[str, Any] = dict(
            owner=owner,
            requester=requester,
            status=status,
            lane=lane,
            label=label,
            order=order,
            visible=f"({visible_sql}) AND ({narrow})" if narrow else visible_sql,
            **more,
        )
        if per_stage:
            return H.tasks(c, per_stage=True, **selection)

        def views_of(rows):
            with flight.part("views"):
                return task_views(
                    rows,
                    c,
                    who,
                    visible_sql,
                    brief=brief,
                    include_links=include_links,
                    include_attachments=include_attachments,
                )

        if per_stage_limit is not None:
            with flight.part("select"):
                rows = H.tasks(c, per_stage_limit=per_stage_limit, **selection)
            return views_of(rows), None
        if ids_only:
            with flight.part("select"):
                return [row[0] for row in H.tasks(c, limit=None, keys_only=True, **selection)]
        with flight.part("select"):
            rows = H.tasks(c, limit=limit + 1, offset=offset, **selection)
        page, has_more = rows[:limit], len(rows) > limit
        shown = views_of(page)
        if keyset:
            return shown, H.task_sort_key(page[-1], order) if has_more else None
        return shown, offset + limit if has_more else None

    return mover, task_view, task_views, visible_tasks
