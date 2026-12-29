"""The goal asks for a stale KPI and for a goal's missing Why line are no longer filed (backend/goal_asks.py RETIRED).
The ❓ each open one put to its person clears now (`cleared_reason` 'retired'), so none is listed in Needs you as an
ordinary question, snoozed or not, while its task waits for the Goal asks job to close it, or for good when that job
is off. A ❓ on such a task that is tagged for another decision (refs.goal_ask `<kind>:<ref>`) stays. Running this
again changes nothing.
"""

from datetime import datetime, timezone

KINDS = ("kpi_stale", "why")


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _tables(conn):
    return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def up(conn):
    if not {"goal_asks", "tasks", "question_marks", "messages"} <= _tables(conn):
        return
    tag = "CASE WHEN json_valid(m.refs) THEN json_extract(m.refs, '$.goal_ask') END"
    retired = " OR ".join(f"substr({tag}, 1, {len(kind) + 1}) = '{kind}:'" for kind in KINDS)
    conn.execute(
        "UPDATE question_marks SET cleared_at = ?, cleared_reason = 'retired', cleared_by_id = 'keeper' "
        "WHERE cleared_at IS NULL AND id IN ("
        "SELECT q.id FROM goal_asks g JOIN tasks t ON t.id = g.task_id AND t.status = 'open' "
        "JOIN question_marks q ON q.task_id = g.task_id AND q.person_id = g.owner "
        "LEFT JOIN messages m ON m.id = q.message_id "
        f"WHERE g.kind IN ({','.join('?' * len(KINDS))}) AND ({tag} IS NULL OR {retired}))",
        (_now(), *KINDS),
    )
