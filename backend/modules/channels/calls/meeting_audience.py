"""A meeting can only send its words to people who already have them."""

import re

from backend import live_privacy, media, read_cache, task_rights
from backend.bot_access import qlist
from backend.channel_hooks import (
    MEETING_AUDIENCE_REFUSAL as REFUSAL,
)  # Core's words: task_actions_routes refuses with them
from backend.store import H, Problem


def actors(c, auth):
    for row in c.execute("SELECT id FROM humans"):
        actor = 'human:' + row['id']
        try:
            yield actor, auth.identity_for_actor(c, actor)
        except Problem:
            continue
    for row in c.execute("SELECT id FROM bots WHERE state!='archived'"):
        yield 'bot:' + row['id'], None


def audience(c, auth, *, record=None, live=None):
    allowed = set()
    for actor, identity in actors(c, auth):
        if live is not None:
            if live_privacy.member(c, actor, live):
                allowed.add(actor)
        elif identity:
            try:
                media.authorized(c, identity, record['id'])
                allowed.add(actor)
            except Problem:
                continue
    if record is not None:
        allowed.update(
            'bot:' + row[0]
            for row in c.execute(
                "SELECT b.bot FROM live_meeting_bots b JOIN live_meetings m ON m.id=b.meeting_id "
                "WHERE m.imported_meeting_id=? AND m.discarded_at IS NULL",
                (record['id'],),
            )
        )
    return allowed


def check(
    c,
    auth,
    who,
    owner,
    *,
    record=None,
    live_id=None,
    roles=None,
    readers=(),
    requester=None,
    allow_bot=False,
):
    live = None
    if live_id:
        live = c.execute("SELECT * FROM live_meetings WHERE id=?", (live_id,)).fetchone()
        if not live or not live_privacy.member(c, who.actor, live):
            raise Problem('not_found', 'Meeting not found', 404)
    from backend import visibility

    private = bool(record and media.effective_audience(record['metadata']) not in ('company', 'team')) or bool(
        live and visibility.normalize_meeting_visibility(live['visibility']) != 'company'
    )
    if not private:
        return None
    allowed = audience(c, auth, record=record, live=live)
    requester = requester or who.actor
    listed = set(readers or ())
    readers = {
        owner,
        requester,
        *[
            H.resolve_actor(c, a) or a
            for role, values in (roles or {}).items()
            if role.strip().lower() == 'participant'
            for a in values
        ],
    }
    # The task's reader list, each group by its members now.
    readers |= H.reader_actors(c, {"readers": sorted(listed)}) if listed else set()
    parties = {owner, requester}
    readers.update(actor for actor, _ in actors(c, auth) if task_rights.private_subjects(c, actor) & parties)
    # Sending a saved meeting directly to an agent shares it with that agent (and its bot reporting chain);
    # every human who would see the private task must still be in the meeting's audience.
    checked = {a for a in readers if H.is_human(a)} if allow_bot and str(owner).startswith("bot:") else readers
    if not checked <= allowed:
        raise Problem('meeting_audience', REFUSAL, 409)
    return sorted(a for a in allowed if H.is_human(a))


def grant(c, task_id, participants, author):
    # These rows are granted only after the complete audience has passed containment.
    for actor in participants or []:
        c.execute(
            "INSERT OR IGNORE INTO task_roles(task_id,role,actor,added_by,created_at) VALUES(?,'participant',?,?,?)",
            (task_id, actor, author, H.now()),
        )


def record_sent_link(c, meeting_id, task_id, author):
    """Record sent provenance in the same transaction when the links migration is installed."""
    if H._has_table(c, "meeting_task_links"):
        c.execute(
            "INSERT OR IGNORE INTO meeting_task_links(id,meeting_id,task_id,kind,created_by,created_at) "
            "VALUES(?,?,?,'sent',?,?)",
            (H.new_id(), meeting_id, task_id, author, H.now()),
        )


def saved_read_sql(actor_sql):
    # The view holds the source policy so deeply embedded task predicates stay below SQLite's parser limit.
    return (
        "EXISTS (SELECT 1 FROM meeting_participant_readers mr WHERE mr.meeting_id=m.id "
        f"AND mr.human_id=substr({actor_sql},7) AND {actor_sql} LIKE 'human:%')"
    )


def live_read_sql(actor_sql, table='m'):
    # Live grants come from ordinary live rooms, never thread-backed calls.
    from backend import visibility

    return visibility.live_meeting_sql(actor_sql, table=table)


def participant_sql(c, actor_sql, table='tasks'):
    sent = (
        "WHEN EXISTS (SELECT 1 FROM meeting_items i JOIN meeting_participant_readers mr "
        "ON mr.meeting_id=i.meeting_id "
        f"WHERE i.result_ref={table}.id AND i.status='pushed' AND mr.human_id=substr(r.actor,7)) THEN 1 "
    )
    if H._has_table(c, "meeting_task_links"):
        sent += (
            "WHEN EXISTS (SELECT 1 FROM meeting_task_links l JOIN meeting_participant_readers mr "
            "ON mr.meeting_id=l.meeting_id "
            f"WHERE l.task_id={table}.id AND l.kind='sent' AND mr.human_id=substr(r.actor,7)) THEN 1 "
        )
    if H._has_table(c, "meeting_deliveries"):
        sent += (
            "WHEN EXISTS (SELECT 1 FROM meeting_deliveries d JOIN meeting_participant_readers mr "
            "ON mr.meeting_id=d.meeting_id "
            f"WHERE d.task_id={table}.id AND mr.human_id=substr(r.actor,7)) THEN 1 "
        )
    sent += (
        "WHEN EXISTS (SELECT 1 FROM live_meetings lm "
        f"WHERE lm.id={table}.live_meeting_id AND {live_read_sql('r.actor', 'lm')} "
        "AND CASE WHEN lm.imported_meeting_id IS NULL THEN 1 ELSE EXISTS "
        "(SELECT 1 FROM meeting_participant_readers mr WHERE mr.meeting_id=lm.imported_meeting_id "
        "AND mr.human_id=substr(r.actor,7)) END) THEN 1 ELSE 0 END"
    )
    return (
        f"EXISTS (SELECT 1 FROM task_roles r WHERE r.task_id={table}.id AND r.role='participant' "
        f"AND r.actor={actor_sql} AND r.actor LIKE 'human:%' AND CASE {sent})"
    )


def revoke_saved(c, rid):
    sources = "SELECT result_ref FROM meeting_items WHERE meeting_id=? AND status='pushed'"
    sources += " UNION SELECT t.id FROM tasks t JOIN live_meetings lm ON lm.id=t.live_meeting_id WHERE lm.imported_meeting_id=?"
    args = [rid, rid]
    if c.execute("SELECT 1 FROM sqlite_master WHERE name='meeting_task_links'").fetchone():
        sources += " UNION SELECT task_id FROM meeting_task_links WHERE meeting_id=? AND kind='sent'"
        args.append(rid)
    if c.execute("SELECT 1 FROM sqlite_master WHERE name='meeting_deliveries'").fetchone():
        sources += " UNION SELECT task_id FROM meeting_deliveries WHERE meeting_id=? AND task_id IS NOT NULL"
        args.append(rid)
    revoke_unreadable(c, sources, args)


def revoke_unreadable(c, sources, args):
    # A participant keeps the grant while any source still permits their task read.
    c.execute(
        "DELETE FROM task_roles AS revoked WHERE role='participant' AND task_id IN (" + sources + ") "
        "AND NOT EXISTS (SELECT 1 FROM tasks WHERE tasks.id=revoked.task_id AND "
        + participant_sql(c, 'revoked.actor')
        + ")",
        args,
    )


def revoke_live(c, rid):
    revoke_unreadable(c, "SELECT id FROM tasks WHERE live_meeting_id=?", (rid,))


# A quoted actor (bot_access.q), as opposed to a column a caller correlates on.
_ACTOR_LITERAL = re.compile(r"'((?:[^']|'')*)'")
# More ids than this cost more as statement text than the lookup they save.
TASK_LIST_MAX = 500


def participant_access_sql(c, actor_sql):
    """SQL true for a `tasks` row a meeting's participant reads. A named actor's tasks are the snapshot's own set
    (`participant_tasks`), empty for almost everyone; a column, or a longer set, is looked up by id for each candidate.
    Either way it reads only `tasks.id`, so queue reads keep their covering index."""
    named = _ACTOR_LITERAL.fullmatch(actor_sql)
    if named:
        found = participant_tasks(c, named[1].replace("''", "'"))
        if not found:
            return "0"
        if len(found) <= TASK_LIST_MAX:
            return f"tasks.id IN {qlist(sorted(found))}"
    return (
        "EXISTS (SELECT 1 FROM tasks participant_task WHERE participant_task.id=tasks.id AND ("
        + participant_sql(c, actor_sql, table="participant_task")
        + "))"
    )


def participant_query(c, actor_sql):
    # Batch the participant-only fallback used by message and task detail reads.
    return (
        "SELECT tasks.id FROM task_roles audience_role JOIN tasks ON tasks.id=audience_role.task_id "
        f"WHERE audience_role.actor={actor_sql} AND audience_role.role='participant' AND ("
        + participant_sql(c, actor_sql)
        + ")"
    )


def participant_tasks(c, actor):
    # One indexed actor lookup per snapshot, not one query for every task/message in a list. Writes clear it.
    def build():
        if not H.is_human(actor):  # participant_sql admits people alone
            return frozenset()
        return frozenset(row[0] for row in c.execute(participant_query(c, '?'), (actor, actor)))

    return read_cache.value(c, ('meeting_participant_tasks', actor), build, shared=True)
