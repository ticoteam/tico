"""Computer revocation and retirement of replaced self-hosted computers."""

from .store import H

UNASSIGNED_OFFLINE_RETIRE_SECONDS = 24 * 60 * 60


def mark_revoked(c, runner_id, at=None, *, execution=None):
    from .compute_pool import REVOKING, changed, return_guests
    from .plan_exits import replace_retired

    # Its next heartbeat is refused, so it never says that what its finished turns left running has ended.
    c.execute("DELETE FROM kept_sessions WHERE runner_id=?", (runner_id,))
    if execution is not None:
        first = c.execute(
            "UPDATE burst_guests SET return_pending='revoke' WHERE runner_id=? AND return_pending<>'revoke' RETURNING bot",
            (runner_id,),
        ).fetchall()
        execution.expire(c, lost_runner=runner_id)
        if not return_guests(c, runner_id):
            # Reject runner credentials while its return is pending, including for a deleted machine row.
            c.execute("UPDATE runners SET token_hash=? WHERE id=?", (REVOKING + runner_id, runner_id))
            for (bot,) in first:
                moved = c.execute(
                    "UPDATE assignments SET generation=generation+1,updated_at=?,updated_by=? "
                    "WHERE bot=? AND runner_id=? RETURNING generation",
                    (H.now(), H.TICO_ACTOR, bot, runner_id),
                ).fetchone()
                if moved:
                    changed(c, bot, runner_id, moved[0])
            return False

    if c.execute(
        "UPDATE runners SET revoked_at=? WHERE id=? AND revoked_at IS NULL", (at or H.now(), runner_id)
    ).rowcount:
        # Its Pool finishes it (pool_scheduler.clear_gone, clear_replaced). A machine that still names this runner keeps
        # its row as it is: draining that one would delete the machine.
        c.execute(
            "UPDATE compute_pool_members SET draining=1 WHERE runner_id=? AND (tier=0 OR NOT EXISTS "
            "(SELECT 1 FROM cloud_machines m WHERE m.runner_id=compute_pool_members.runner_id))",
            (runner_id,),
        )
        replace_retired(c, runner_id)
        fresh_starts(c, runner_id)
    return True


def fresh_starts(c, runner_id):
    """A bot that left this removed computer while a queued turn waited for the session saved here (a move off a full
    computer, pool_scheduler.reunite) gets that turn where it is now. One still placed here gets it when it moves."""
    from .execution_machines import keep_sessions

    for row in c.execute(
        """SELECT DISTINCT a.bot,a.runner_id FROM jobs j JOIN assignments a ON a.bot=j.bot_id
        WHERE j.state='queued' AND j.attempt_id IS NOT NULL AND a.runner_id<>?
        AND EXISTS (SELECT 1 FROM attempts t WHERE t.job_id=j.id AND t.runner_id=?)""",
        (runner_id, runner_id),
    ).fetchall():
        home = c.execute("SELECT * FROM runners_with_state WHERE id=?", (row["runner_id"],)).fetchone()
        keep_sessions(c, row["bot"], home, leave=True)


def revoke(c, actor, runner_id, *, reason=None, at=None, execution=None):
    """Keep the audit record and remove the registration."""
    from . import execution_machines

    revoked = mark_revoked(c, runner_id, at, execution=execution)
    c.execute(
        "DELETE FROM registry_metadata WHERE key IN (?,?)",
        ("computer-repositories:" + runner_id, "computer-enrolled-as:" + runner_id),
    )
    c.execute("DELETE FROM registry_metadata WHERE key='browser-host' AND value=?", (runner_id,))
    execution_machines.forget_closed(c, runner_id=runner_id)
    H.event(
        c,
        actor,
        "runner.revoked" if revoked else "runner.revocation_pending",
        runner_id,
        {"reason": reason} if reason else None,
    )
    from . import task_reads

    # Its agents have no computer now: their tasks say Paused.
    task_reads.status_moved(c, [r[0] for r in c.execute("SELECT bot FROM assignments WHERE runner_id=?", (runner_id,))])
    return revoked


def disconnect(store, runner_id):
    """Close screen, browser and model access after revocation commits."""
    from . import browser_commands

    browser_commands.disconnect(runner_id)  # website tools' commands and live view on it end
    sessions = getattr(store, "screen_sessions", None)
    if sessions is None:
        return
    sessions.set_mode(runner_id, "off", "computer removed")
    sessions.push_exit_policy(runner_id)
    sessions.exit_close(exit=runner_id, reason="computer removed")
    with store.read() as c:
        bots = [r[0] for r in c.execute("SELECT bot FROM assignments WHERE runner_id=?", (runner_id,))]
    for bot in bots:
        sessions.push_bot_generation(bot, "computer removed")


def _service_holds(c):
    """Exclusions for services a computer may hold: an enabled meeting importer. Its table is made by its module on
    first use, so it is checked only when present."""
    have = {
        r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name IN ('meeting_importers')")
    }
    sql = ""
    if "meeting_importers" in have:
        sql += " AND NOT EXISTS (SELECT 1 FROM meeting_importers i WHERE i.runner_id=r.id AND i.enabled=1)"
    return sql


def sweep(store, at):
    """Retire unused enrollments of the same device under the heartbeat/assignment write lock."""
    cutoff = H.shift(at, seconds=-UNASSIGNED_OFFLINE_RETIRE_SECONDS)
    with store.transaction() as c:
        replaced = [
            r
            for r in c.execute(
                "SELECT r.id,r.label,(SELECT n.id FROM runners_with_state n "
                "WHERE n.revoked_at IS NULL AND n.owner_id=r.owner_id AND n.label=r.label AND n.platform=r.platform "
                "AND n.device_id=r.device_id "
                # The new enrollment began after the old one's last contact: two that were ever up at once are distinct
                # computers (a cloned VM or a shared image's machine id), however alike their identity reads.
                "AND n.created_at>coalesce(r.last_seen_at,r.created_at) "
                "ORDER BY n.created_at DESC,n.id DESC LIMIT 1) AS replacement_id "
                "FROM runners_with_state r WHERE r.revoked_at IS NULL AND r.device_id IS NOT NULL "
                "AND coalesce(r.last_seen_at,r.created_at)<? "
                "AND NOT EXISTS (SELECT 1 FROM assignments a WHERE a.runner_id=r.id) "
                "AND NOT EXISTS (SELECT 1 FROM cloud_machines m WHERE m.runner_id=r.id) "
                "AND NOT EXISTS (SELECT 1 FROM browser_exits e WHERE e.runner_id=r.id AND e.sharing=1) "
                "AND NOT EXISTS (SELECT 1 FROM computer_subscriptions s WHERE s.runner_id=r.id) "
                "AND NOT EXISTS (SELECT 1 FROM computer_profiles p WHERE p.runner_id=r.id) "
                "AND NOT EXISTS (SELECT 1 FROM model_logins l WHERE l.runner_id=r.id) "
                "AND NOT EXISTS (SELECT 1 FROM json_tree(r.readiness) j "
                "WHERE j.key IN ('signed_in','authenticated','sign_in') AND (j.type='true' OR j.value='ready')) "
                "AND NOT EXISTS (SELECT 1 FROM json_tree(r.capabilities) j "
                "WHERE j.key IN ('signed_in','authenticated','sign_in') AND (j.type='true' OR j.value='ready')) "
                + _service_holds(c),
                (cutoff,),
            )
            if r["replacement_id"]
        ]
        for computer in replaced:
            revoke(
                c,
                H.TICO_ACTOR,
                computer["id"],
                at=at,
                reason="No bots assigned and offline for over 24 hours; "
                f"replaced by {computer['label']} ({computer['replacement_id']})",
            )
    retired = [r["id"] for r in replaced]
    for runner_id in retired:
        disconnect(store, runner_id)
    return retired
