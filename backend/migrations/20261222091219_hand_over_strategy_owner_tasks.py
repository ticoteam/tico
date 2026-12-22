"""Repair open work left behind when the Strategy Owner was archived by SQL."""

from backend import hubdb as H
from backend import task_handover, waiting_on


def up(conn):
    bots = conn.execute(
        "SELECT id FROM bots WHERE state='archived' AND (id='strategy-owner' OR slug='strategy-owner')"
    ).fetchall()
    for (bot,) in bots:
        actor = H.bot_actor(bot)
        if not conn.execute(
            "SELECT 1 FROM tasks WHERE status='open' AND (owner_id=? OR assignee_id=? OR requester_id=?) LIMIT 1",
            (actor, actor, actor),
        ).fetchone():
            continue

        fallback = waiting_on.company_person(conn)
        heirs = task_handover.archived(conn, H.TICO_ACTOR, bot, None, fallback_person=fallback)
        requester = task_handover.operator(conn, actor) or fallback
        if requester:
            task_handover.requested(conn, H.TICO_ACTOR, bot, requester, requester)
        H.recount(conn, [actor, requester, *sorted(heirs)])
