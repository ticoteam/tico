"""Repair open work left behind when the Strategy Owner was archived by SQL."""

from backend import hubdb as H
from backend import task_handover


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

        requester, heirs = task_handover.work(conn, H.TICO_ACTOR, bot)
        H.recount(conn, [actor, requester, *sorted(heirs)])
