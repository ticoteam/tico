# pyright: strict
"""Computers as they enrol and report in: when a machine's waking stretch began and whether it has settled, the
enrolment code a person issues and the enrolment that uses it, a runner's heartbeat and the contact a claim or an
event stream stamps, and which bots are assigned to which computer.

These were methods of execution.Execution; the class keeps each as an attribute that is the same function, and
the code reaches execution's names through `_E()` at call time, so a test that patches `execution.<name>` or
`Execution.<name>` still reaches it.
"""

import json
import secrets
from datetime import timezone
from typing import Any, cast

# What execution.Execution binds as its methods.
__all__ = [
    "waking",
    "awake",
    "issue_enrollment",
    "enroll",
    "heartbeat",
    "assigned",
    "assign",
    "stamp",
    "stamp_due",
    "contact",
]


def _E() -> Any:
    from . import execution

    return cast(Any, execution)


# Computers people work at: closed to automatic placement by default once the company has another computer.
PERSONAL_PLATFORMS = ("darwin", "macos", "windows")
# + bot: the closed computer an admin placed a member's bot on, whose own rule would not take it.
CLOSED_PLACEMENT = "closed-computer-placement:"


def _made(c: Any, bot: Any) -> Any:
    """The bot's (operator, creator), from one read of every bot's a snapshot: a claim asks for each of its bots."""
    from . import read_cache

    def read() -> dict[Any, Any]:
        rows = c.execute("SELECT bot,owner_id,created_by FROM bot_config").fetchall()
        return {r["bot"]: (r["owner_id"], r["created_by"]) for r in rows}

    return read_cache.value(c, "execution_machines.made", read, shared=True).get(bot, (None, None))


def _company_owner(c: Any) -> Any:
    """The roster id of the company's owner, whose computers host any bot."""
    from . import access, read_cache

    def read() -> Any:
        email = access.owner_email(c)
        if not email:
            return None
        row = c.execute("SELECT id FROM humans WHERE lower(email)=?", (email,)).fetchone()
        return row["id"] if row else None

    return read_cache.value(c, "execution_machines.company_owner", read)


def _member_made(c: Any, creator: Any) -> bool:
    """Auth.member_bot from the stored records alone, for callers with no Auth at hand (a preview, a claim)."""
    from . import access
    from .auth import standing  # pyright: ignore[reportUnknownVariableType] - untyped module

    if not creator or not str(creator).startswith("human:"):
        return False
    H = _E().H
    human = H.human(c, H.actor_id(creator))
    if not human or cast(Any, standing)(c, human["id"]):
        return True
    return str(human.get("email") or "").lower() not in access.owner_and_admin_emails(c)


def personal(c: Any, runner: Any) -> bool:
    """A Mac or Windows computer a person enrolled themselves, not a machine Tico or a host made."""
    from .plan_exits import PERSONAL_RUNNER

    return str(runner["platform"] or "").lower() in PERSONAL_PLATFORMS and bool(
        c.execute("SELECT 1 FROM runners r WHERE r.id=? AND " + PERSONAL_RUNNER, (runner["id"],)).fetchone()
    )


def _other_host(c: Any, runner_id: Any = None, device_id: Any = None) -> bool:
    """Whether the company has another computer automatic placement may use: not a bot's own cloud machine, an
    overflow computer, or a personal computer closed to it. `device_id`: a computer's earlier registration is not another."""
    from .cloud_machines import BASE_ROW

    return any(
        r["accepts_member_bots"] or not personal(c, r)
        for r in c.execute(
            "SELECT r.id,r.platform,r.accepts_member_bots FROM runners r LEFT JOIN cloud_machines m ON m.runner_id=r.id "
            f"WHERE r.revoked_at IS NULL AND r.id IS NOT ? AND (? IS NULL OR r.device_id IS NOT ?) "
            f"AND (m.bot IS NULL OR {BASE_ROW})",
            (runner_id, device_id, device_id),
        ).fetchall()
    )


def private(c: Any, runner: Any) -> bool:
    """A personal computer closed to automatic placement: outside every Pool (adding it to one offers it to that
    Pool's bots), not taking members' bots, and not the company's only computer."""
    return (
        not runner["accepts_member_bots"]
        and personal(c, runner)
        and not c.execute("SELECT 1 FROM compute_pool_members WHERE runner_id=?", (runner["id"],)).fetchone()
        and _other_host(c, runner["id"])
    )


def can_run(c: Any, bot: Any, runner: Any, *, automatic: Any = False, placed: Any = False, pool: Any = None) -> bool:
    """Whether `bot` may run on `runner`: the one rule that ranking, moves, `assign`, delivery (`assigned`) and the
    claim share. It answers who may host the bot, never whether the computer has room, is online or is paused: load
    decides where work goes first, and must not withdraw an assignment.

    Consent: a computer hosts its owner's bots, the company owner's computer hosts the company's, and a member's bot
    goes on another person's computer only while that one takes members' bots.
    `automatic`: Tico picks the computer, so no admin's right to pass consent applies, and it must also be in the bot's
    Pool (`pool`, when the caller asks about one the bot is not in yet), not reserved for other bots, and not `private`.
    `placed`: the bot is there already. A closed computer an admin chose for it by name keeps it, and so does a machine
    Tico made for it."""
    if runner["revoked_at"]:
        return False
    operator, creator = _made(c, bot)
    own = runner["owner_id"] == operator
    member = (automatic or not own) and _member_made(c, creator)
    takes = own or (bool(runner["accepts_member_bots"]) if member else runner["owner_id"] == _company_owner(c))
    if takes and not automatic:
        return True
    if placed:
        from . import read_cache

        chosen = read_cache.metadata(c, CLOSED_PLACEMENT + bot)
        return bool(chosen and chosen["value"] == runner["id"]) or _made_for(c, bot, runner["id"])
    if not takes:
        return False
    from . import browser_commands, cloud_machines

    home = c.execute("SELECT pool_id FROM compute_pool_members WHERE runner_id=?", (runner["id"],)).fetchone()
    wanted = pool or next(iter(c.execute("SELECT pool_id FROM bot_pools WHERE bot=?", (bot,)).fetchone() or ()), None)
    if (home["pool_id"] if home else None) != wanted:
        return False
    try:
        cast(Any, cloud_machines).check_host(c, bot, runner["id"])
        browser_commands.check_placement(c, bot, runner["id"])
    except _E().Problem:
        return False
    return (own and member) or not private(c, runner)


def _made_for(c: Any, bot: Any, runner_id: Any) -> bool:
    """Whether Tico made this machine for the bot: its own, or an overflow computer that borrows its turns. Both are
    closed to members' bots only so that nobody places another bot there."""
    from .compute_pool import burst_key

    return any(
        r["bot"] == bot or burst_key(r["bot"])
        for r in c.execute("SELECT bot FROM cloud_machines WHERE runner_id=?", (runner_id,))
    )


def keep_closed(c: Any, bot: Any, runner: Any) -> bool:
    """Record an admin's choice of a closed computer for `bot`, whose own rule would not keep it there: delivery and the
    claim read it for as long as the placement lasts. Whether there was anything to record."""
    from . import cloud_machines

    if can_run(c, bot, runner, placed=True):
        return False
    cast(Any, cloud_machines).put_meta(c, CLOSED_PLACEMENT + bot, runner["id"])
    return True


def forget_closed(c: Any, *, bot: Any = None, runner_id: Any = None) -> None:
    """Drop the choice `keep_closed` recorded for this bot, or every one on this computer."""
    if bot:
        c.execute("DELETE FROM registry_metadata WHERE key=?", (CLOSED_PLACEMENT + bot,))
    if runner_id:
        c.execute("DELETE FROM registry_metadata WHERE key GLOB ? AND value=?", (CLOSED_PLACEMENT + "*", runner_id))


def _takes_member_bots(c: Any, body: Any, owner: Any) -> bool:
    """What a computer a person enrolls starts with. A Mac or Windows computer joining a company that has another one
    stays private until an admin opens it; the company's only computer is open, so a team gets going without asking. The
    same person's same device enrolling again keeps what it had."""
    if str(body.platform or "").lower() not in PERSONAL_PLATFORMS:
        return True
    before = (
        body.device_id
        and c.execute(
            "SELECT accepts_member_bots FROM runners WHERE device_id=? AND owner_id=? ORDER BY created_at DESC,id DESC LIMIT 1",
            (body.device_id, owner),
        ).fetchone()
    )
    return bool(before["accepts_member_bots"]) if before else not _other_host(c, device_id=body.device_id)


def waking(row: Any, now: Any):
    """When the machine's current stretch of unbroken contact began, given its last one.

    `last_seen_at` is contact of any kind, a heartbeat or a claim, so a silence between two
    wakes is visible whichever call happens to arrive first. NULL is a machine that has
    been here all along: one enrolling now, and every machine already running when this
    column arrived. Only a real silence starts a new stretch.
    """
    E = _E()
    if row["last_seen_at"] and row["last_seen_at"] <= E.H.shift(now, seconds=-E.AWAKE_GAP):
        return now
    return row["awake_since"]


def awake(awake_since: Any, now: Any, platform: Any = None):
    """Whether a machine has been reporting in long enough to be given work. The settle is for a machine that
    dark-wakes for seconds, a Mac (or one whose platform is unknown). A Linux machine back from a silence is a
    cloud machine started, or a server or runner restarted by an update: it is given work at once. Settling it
    held every turn queued meanwhile, a person's message included, two minutes more after each update."""
    E = _E()
    return platform == "linux" or not awake_since or awake_since <= E.H.shift(now, seconds=-E.AWAKE_SETTLE)


def issue_enrollment(self: Any, c: Any, who: Any, body: Any):
    E = _E()
    self.refuse_in_rehearsal("Enrolments")
    if who.role not in ("owner", "human"):
        raise E.Problem("identity", "A person must enroll a machine", 403)
    operator = body.operator or E.H.actor_id(who.actor)
    if not self.auth.bot_admin(who) and operator != E.H.actor_id(who.actor):
        raise E.Problem("forbidden", "You can enroll only your own machines", 403)
    if not E.H.human(c, operator):
        raise E.Problem("not_found", "Operator is not on the roster", 404)
    code = secrets.token_urlsafe(32)
    expires = E.H.shift(E.H.now(), minutes=15)
    c.execute(
        "INSERT INTO enrollments(code_hash,owner_id,expires_at) VALUES(?,?,?)", (E.digest(code), operator, expires)
    )
    E.H.event(c, who.actor, "runner.enrollment", operator)
    return {"code": code, "expires_at": expires, "owner_id": operator}


def enroll(self: Any, body: Any):
    E = _E()
    self.refuse_in_rehearsal("Enrolments")
    with self.store.transaction() as c:
        row = c.execute("SELECT * FROM enrollments WHERE code_hash=?", (E.digest(body.code),)).fetchone()
        hosted = c.execute("SELECT label FROM hosting_enrollments WHERE code_hash=?", (E.digest(body.code),)).fetchone()
        if hosted and hosted['label'] != body.label:
            raise E.Problem("enrollment", "Enrollment is for another computer", 403)
        if not row or row["expires_at"] <= E.H.now():
            raise E.Problem("enrollment", "Enrollment code is invalid or expired", 401)
        # Deterministic credential makes a lost enrollment response safely retryable.
        token = E.digest("tico-runner:" + body.code)
        # A code minted for a cloud machine (backend/cloud_machines.py): the computer is named for it whatever label
        # the machine sends, and given to the bots set to run there only: a bot's own is closed to other bots, the
        # shared one takes members' bots.
        from . import cloud_machines

        cloud_bot = cast(Any, cloud_machines).enrolling(c, E.digest(body.code))
        label = cast(Any, cloud_machines).label_for(c, cloud_bot) if cloud_bot else body.label
        if row["consumed_at"]:
            runner = c.execute(
                "SELECT * FROM runners_with_state WHERE id=? AND revoked_at IS NULL", (row["runner_id"],)
            ).fetchone()
            # The same machine retrying sends the name it enrolled with, which a person may have renamed since.
            if not runner or (body.label not in (runner["label"], E.enrolled_as(c, runner["id"])) and not cloud_bot):
                raise E.Problem("enrollment", "Enrollment code was already used", 409)
            return {
                "runner_id": runner["id"],
                "token": token,
                "operator": row["owner_id"],
            }  # runner wire: its config keeps it
        rid = E.H.new_id()
        # Whether it takes members' bots is an admin's to change per computer (Settings > Computers). Its Screen
        # starts at Control when it first offers one (backend/screen.py).
        # Computers that existed before these defaults keep what they had.
        c.execute(
            "INSERT INTO runners(id,label,owner_id,token_hash,created_at,platform,device_id,accepts_member_bots,"
            "screen_default_pending) VALUES(?,?,?,?,?,?,?,?,1)",
            (
                rid,
                label,
                row["owner_id"],
                E.digest(token),
                E.H.now(),
                body.platform,
                body.device_id,
                int(
                    cast(Any, cloud_machines).opens(cloud_bot)
                    if cloud_bot
                    else bool(hosted) or _takes_member_bots(c, body, row["owner_id"])
                ),
            ),
        )
        c.execute(
            "UPDATE enrollments SET consumed_at=?,runner_id=? WHERE code_hash=?", (E.H.now(), rid, E.digest(body.code))
        )
        E.H.event(c, "human:" + row["owner_id"], "runner.enrolled", rid)
        if cloud_bot:
            cast(Any, cloud_machines).enrolled(c, self, rid, cloud_bot)  # not onboarding's: only its own bots go on it
        elif self.runner_enrolled:
            self.runner_enrolled(c, rid, row["owner_id"])
        if not cloud_bot and not hosted:
            from .plan_exits import ensure_default

            ensure_default(c, row["owner_id"])
        return {"runner_id": rid, "token": token, "operator": row["owner_id"]}


def prepare_heartbeat(body: Any) -> dict[str, Any]:
    """Normalize readiness, profiles, checkout and repositories off WriterGate."""
    E = _E()
    from .subscriptions import (  # pyright: ignore[reportUnknownVariableType] - untyped module
        WINDOWS,
        prepare_profiles,
        weekly_snapshot,
    )

    readiness = E.readiness_document(body.readiness)
    # Store what the runner actually reported: optional fields a runner left unset,
    # such as the per-profile rows older runners cannot produce, never enter the record.
    # Routines are the hub's own rows now; what a runner before 0.5.4 read from a
    # repository manifest is accepted and dropped.
    for row in readiness.get('bots', {}).values():
        for key in ('schedules', 'schedule_error', 'routine_revisions', 'routine_preparation_error'):
            row.pop(key, None)
        if not row.get('profile'):
            row.pop('profile', None)
        if row.get('sign_in') == 'unknown':
            row.pop('sign_in', None)
        if row.get('published') is None:
            row.pop('published', None)
        if not row.get('tools'):
            row.pop('tools', None)
        if not row.get('mail_request'):
            row.pop('mail_request', None)
    for row in readiness.get('runtimes', {}).values():
        if not row.get('profiles'):
            row.pop('profiles', None)
        if row.get('authenticated') != 'rejected':
            row.pop('rejected_at', None)
            row.pop('rejected_reason', None)
        if not row.get('credential_source'):
            row.pop('credential_source', None)
        # The own login's usage windows, checked as a named profile's are: a reset beyond the window is not its.
        for window in WINDOWS:
            reading = weekly_snapshot(row.get(window), window, keep_attempt=True)
            if reading:
                row[window] = reading
            else:
                row.pop(window, None)
    if readiness.get('worktrees') is None:
        readiness.pop('worktrees', None)
    if not readiness.get('harnesses'):
        readiness.pop('harnesses', None)
    if not readiness.get('mail_key'):
        readiness.pop('mail_key', None)
    return {
        "readiness": readiness,
        "encoded_readiness": E.encode(readiness),
        "encoded_capabilities": E.encode(sorted(set(body.capabilities))),
        "repositories": (
            {'repositories': [r.model_dump() for r in body.repositories]} if body.repositories is not None else None
        ),
        "checkout": body.checkout.model_dump() if body.checkout else None,
        "profiles": prepare_profiles(body.profiles),
    }


def heartbeat(self: Any, c: Any, who: Any, body: Any, *, live_tasks: Any = None, prepared: Any = None):
    E = _E()
    row = self.runner(c, who)
    # An upgraded runner fills a legacy enrollment once. A missing or changed report never erases its identity.
    if body.device_id and row["device_id"] is None:
        c.execute("UPDATE runners SET device_id=? WHERE id=? AND device_id IS NULL", (body.device_id, who.runner_id))
    now = E.H.now()
    awake_since = self.waking(row, now)
    self.record_contact(now)
    offered_before = E.screen.available(row)
    stored = (row["version"], row["platform"], row["capacity"], row["readiness"], row["capabilities"])
    restart_since, checkout_before = row["restart_since"], row["checkout"]
    # Nothing below writes these three before the answer is made, and the write lock keeps every other writer out.
    restart_asked, performance, turns_at_once = row["restart_requested_at"], row["performance"], row["turns_at_once"]
    del row
    from .subscriptions import record  # pyright: ignore[reportUnknownVariableType] - untyped module

    prep = prepare_heartbeat(body) if prepared is None else prepared
    readiness = prep["readiness"]
    from .repositories import save_metadata, metadata  # pyright: ignore[reportUnknownVariableType] - untyped module

    key = 'computer-repositories:' + who.runner_id
    previous = cast(Any, metadata)(c, key)
    report: Any = prep["repositories"] if prep["repositories"] is not None else previous or {'repositories': 'unknown'}
    if report != previous:
        save_metadata(c, key, report)
    # The platform named at enrollment stands: backend/sql.py decides on it (a heartbeat
    # from a stolen credential must not turn a shared server into a personal Mac).
    # Most beats repeat the last report: then only the contact times move (readiness_at too: the page tells a
    # report from one before a change by it).
    reported = (
        body.version,
        stored[1] or body.platform,
        body.capacity,
        prep["encoded_readiness"],
        prep["encoded_capabilities"],
    )
    # The beat's state is one upsert into runner_states (the runner's contact, the restart under way, its checkout and,
    # when the report changed, the report). Identity fields are filled only when still unknown.
    state = {"last_seen_at": now, "awake_since": awake_since, "readiness_at": now}
    # A restart under way is kept until the heartbeat that no longer carries it: the restarted runner's first. A time
    # ahead of the server's clock reads as now.
    if body.restart:
        since = E.H.parse_ts(body.restart.since)
        since = since.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ") if since and since.tzinfo else now
        state["restart_since"] = restart_since if restart_since is not None else min(since, now)
    else:
        state["restart_since"] = None
    if prep["checkout"] is not None:
        # How long it has been behind is the server's to remember: a runner checks every ten minutes.
        checkout = dict(prep["checkout"])
        before: Any = E.H._json(checkout_before, {}) or {}
        if checkout["behind"]:
            checkout["behind_since"] = before.get("behind_since") if before.get("behind") else now
        state["checkout"] = E.encode(checkout)
    elif body.release:
        # A runner that reports its release and no checkout follows the server's release now, not main: an old
        # "behind main" note is stale (backend/runner_versions.py).
        state["checkout"] = None
    if reported[3] != stored[3]:
        from . import health_compute

        health_compute.note_sweep(c, who.runner_id, readiness.get("disk_cleanup"))
    if reported != stored:
        state.update(version=body.version, capacity=body.capacity, readiness=reported[3], capabilities=reported[4])
    E.runner_states.save(c, who.runner_id, **state)
    hosted = record(
        c,
        who.runner_id,
        body.profiles,
        body.readiness,
        readiness_doc=readiness,
        prepared_profiles=prep["profiles"],
    )
    # The same report as last time holds the same runtimes, so most beats skip parsing the stored one to compare them.
    if reported[3] != stored[3] and E.encode(readiness.get("runtimes") or {}) != E.encode(
        E.readiness_document(stored[3]).get("runtimes") or {}
    ):
        E.model_subscriptions.remember_turn_usage(c, who.runner_id, readiness.get("runtimes") or {})
    from . import cloud_machines

    cast(Any, cloud_machines).checked_in(c, who.runner_id, body.release or "")
    if reported != stored:
        if not stored[1] and body.platform:
            c.execute(
                "UPDATE runners SET platform=? WHERE id=? AND coalesce(platform,'')=''",
                (body.platform, who.runner_id),
            )
        # A login it now reports signed in ends the reconnect cards that waited on it (backend/reconnects.py).
        E.reconnects.login_report(c, who.runner_id, readiness)
    if not offered_before and E.screen.CAPABILITY in body.capabilities:
        E.screen.first_offer(c, who.runner_id)
    from . import bot_tools

    cast(Any, bot_tools).reconcile(c, {bot: row.get('tools') for bot, row in readiness.get('bots', {}).items()})
    if self.readiness_reported:
        self.readiness_reported(c, who.runner_id, readiness)
    if body.release:
        E.runner_versions.record(c, who.runner_id, body)
        cast(Any, cloud_machines).release_reported(c, self, who.runner_id, body.release)
    else:
        E.runner_versions.forget_entry(c, who.runner_id)
        E.runner_versions.remember_kind(c, who.runner_id, body.kind)
    # Instructions come for every bot here on each beat: one read says which are assigned, not one per bot.
    assigned_bots: set[str] = (
        (
            set(hosted)
            if hosted is not None
            else {r[0] for r in c.execute("SELECT bot FROM assignments WHERE runner_id=?", (who.runner_id,))}
        )
        if body.mail_agent_instructions or body.agent_instructions
        else set()
    )
    if body.mail_agent_instructions:
        from .views import roster  # pyright: ignore[reportUnknownVariableType] - untyped module

        people = cast(Any, roster)(c)
        for bot, content in body.mail_agent_instructions.items():
            if not E.P.inbox_person(bot, people) or len(content) > 100_000:
                continue
            if bot in assigned_bots:
                c.execute(
                    "INSERT INTO mail_agent_instructions(bot,content,runner_id,updated_at) "
                    "VALUES(?,?,?,?) ON CONFLICT(bot) DO UPDATE SET "
                    "content=excluded.content,runner_id=excluded.runner_id,"
                    "updated_at=excluded.updated_at WHERE "
                    "mail_agent_instructions.content<>excluded.content OR "
                    "mail_agent_instructions.runner_id<>excluded.runner_id",
                    (bot, content, who.runner_id, now),
                )
    instructions = [
        (bot, content, who.runner_id, now)
        for bot, content in body.agent_instructions.items()
        if len(content) <= 100_000 and bot in assigned_bots
    ]
    if instructions:
        c.executemany(
            "INSERT INTO bot_agent_instructions(bot,content,runner_id,updated_at) "
            "VALUES(?,?,?,?) ON CONFLICT(bot) DO UPDATE SET "
            "content=excluded.content,runner_id=excluded.runner_id,"
            "updated_at=excluded.updated_at WHERE "
            "bot_agent_instructions.content<>excluded.content OR "
            "bot_agent_instructions.runner_id<>excluded.runner_id",
            instructions,
        )
    from . import worktrees

    worktree_actions: Any = cast(Any, worktrees).heartbeat(
        c,
        who,
        body.worktrees,
        readiness.get('worktrees', False),
        self.store.settings.github_owner,
        live_tasks=live_tasks,
        preserve_replaced=readiness.get('worktree_preserve_replaced', False),
    )
    # A worktree whose task neither this computer nor its owning bot here can read is left out and counted, so one
    # such task cannot fail the whole readiness report (task_privacy.require_payload refuses the response).
    sendable = E.privacy.readable_worktree_actions(c, who, worktree_actions)
    skipped = len(worktree_actions) - len(sendable)
    # A Restart a person pressed goes to the runner once; it restarts when no turn is running.
    if restart_asked:
        c.execute("UPDATE runners SET restart_requested_at=NULL WHERE id=?", (who.runner_id,))
    from . import compute_jobs, kept_sessions

    takes_jobs = compute_jobs.CAPABILITY in body.capabilities
    end_kept = kept_sessions.report(c, who.runner_id, body.kept_sessions)
    # The assignments are read after the commit (computers_routes.py heartbeat route), off the write lock.
    return {
        "server_time": E.H.now(),
        "start_places": True,
        "runtime_credential_source": True,
        "subscription_accounts": True,
        "subscription_usage_sources": True,
        # A model's own week (`model_weekly`) on a runtime row: an older server refuses the field and the heartbeat.
        "subscription_usage_models": True,
        **({"subscription_usage_attempts": True} if E.plan_exits.enabled(c) else {}),
        **(
            {"model_exit": True}
            if E.plan_exits.MODEL_CAPABILITY in body.capabilities and E.plan_exits.supervised(c, who.runner_id)
            else {}
        ),
        "worktree_record_stamp": True,
        "worktree_actions": sendable,
        # Whether the runner samples its performance (backend/performance.py).
        "performance": performance != "off",
        # Whether this computer's owner shares its internet with bots: the runner holds its exit link open
        # (backend/browser_exit.py).
        "browser_exit": E.browser_exit.sharing(c, who.runner_id),
        # The bots here with an exit set: the runner stops the proxies of the rest.
        "browser_exit_bots": E.browser_exit.bots_on(c, who.runner_id),
        # The owner's "Turns at once" (null: automatic, the computer's own capacity).
        "turns_at_once": turns_at_once,
        **({"worktree_actions_skipped": skipped} if skipped else {}),
        **({"restart": True} if restart_asked else {}),
        # The turns whose kept harness process it ends now, with all it left running (backend/kept_sessions.py).
        **({"end_kept": end_kept} if end_kept else {}),
        **(
            {"compute_jobs": compute_jobs.for_runner(c, who.runner_id, readiness.get("compute"), body.compute_running)}
            if takes_jobs
            else {}
        ),
    }


def assigned(self: Any, c: Any, who: Any):
    E = _E()
    runner = self.runner(c, who)
    from . import read_cache  # pyright: ignore[reportUnknownVariableType] - untyped module

    all_configs = {r["bot"]: r for r in cast(Any, read_cache).configs(c)}
    rows = [
        {
            **dict(row),
            "config": cfg["config"],
            "owner_id": cfg["owner_id"],
            "onboarding_state": cfg["onboarding_state"],
        }
        for row in c.execute(
            "SELECT a.*,b.state,b.slug,"
            # Only a borrowed turn's checkout is published by that turn: a sticky guest's runs like any bot's.
            "g.bot IS NOT NULL AND g.return_pending<>'sticky' AS burst_guest FROM assignments a "
            "JOIN bots b ON b.id=a.bot "
            "LEFT JOIN burst_guests g ON g.bot=a.bot AND g.runner_id=a.runner_id "
            "WHERE a.runner_id=? ORDER BY a.bot",
            (who.runner_id,),
        ).fetchall()
        if (cfg := all_configs.get(row["bot"])) is not None
    ]
    result: list[Any] = []
    from .views import roster  # pyright: ignore[reportUnknownVariableType] - untyped module

    people = cast(Any, roster)(c)
    # The runner gets a concrete runtime and model; a bot that names none runs on the
    # company default, so changing the default moves it without editing the bot.
    company = E.providers.load(c, self.store.settings)
    from .shared_bots import follow  # pyright: ignore[reportUnknownVariableType] - untyped module

    configs = all_configs
    payers = E.agent_subscriptions.read(c, [row["bot"] for row in rows])
    app = (E._github_app(c),)
    from .repositories import Homes

    homes = Homes(c)
    for row in rows:
        if not can_run(c, row['bot'], runner, placed=True):
            continue
        stored = json.loads(row['config'])
        # A runner accepts a checkout whose bot.yaml names the bot's id, its config's name or its named folder
        # (runner-rs readiness.rs configuration_valid). A bot seeded from the catalog stores no name, or its id as
        # its name (a fresh v0.6.200 install stores name botops), and its template's bot.yaml names its slug
        # (agent-ops, while its id stays botops): send the slug as the name, so its fresh checkout is ready on every
        # runner already out there. A bot.yaml naming the id still matches, as the runner also accepts the id.
        original = stored
        stored = E.assignment_name(stored, row["bot"], row["slug"])
        config = E.providers.fill(company, follow(c, row['bot'], dict(stored), configs.get))
        # Runner wire (backend/runner_wire.py): the stored text under its old name, beside the decoded `config`.
        wired = E.runner_wire.assignment(row)
        if stored is not original:
            wired["config_json"] = json.dumps(stored)
        assignment = dict(row)
        burst_guest = assignment.pop("burst_guest")
        result.append(
            {
                **assignment,
                **wired,
                **({"burst_guest": True} if burst_guest else {}),
                'computer_label': runner['label'],
                'computer_logins_v1': True,
                'config': config,
                'repository': E.runner_repository(c, self.store.settings, row['bot'], configs.get, app, homes),
                'mail_agent': bool(E.P.inbox_person(row['bot'], people)),
                # The runtimes its own or its team's subscription signs in: no sign-in needed here for them.
                **(
                    E.model_subscriptions.assignment_fields(c, runner, config, bot=row["bot"], inputs=payers)
                    if row["bot"] != E.relationship_runs.BOT
                    else {}
                ),
            }
        )
    return result


def keep_sessions(c: Any, bot: Any, runner: Any, leave: Any = False, source: Any = None):
    """Refuse a move to computer `runner` away from a session one of the bot's queued turns must go on in: it could
    never start there. Asked where the move is written, so a turn that saved its session while the move was being
    prepared still stops it. A session on a computer that was removed is gone. Its turn starts fresh, or waits for a
    person when the run that saved it had done anything: a fresh start could do that again. `leave`: the computer it is
    on starts no turns, so the bot goes and such a turn waits for it to come back (pool_scheduler.reunite). `source`:
    only a session saved on this computer stops the move; the bot left any other one before."""
    E = _E()
    for job in c.execute(
        "SELECT * FROM jobs WHERE bot_id=? AND state='queued' AND attempt_id IS NOT NULL ORDER BY created_at,id", (bot,)
    ).fetchall():
        saved = E.continuation_run(c, job["id"])
        if not saved or saved["runner_id"] == runner["id"]:
            continue
        if not saved["retired"]:
            if leave or source and saved["runner_id"] != source:
                continue
            home = c.execute("SELECT label FROM runners WHERE id=?", (saved["runner_id"],)).fetchone()
            raise E.Problem(
                "continuation_home",
                f"A queued turn can only go on in the session saved on {home['label'] if home else 'its computer'}. "
                "Let it run there, cancel it, or remove that computer before moving this bot",
                409,
            )
        done = c.execute(
            "SELECT a.id,a.job_id FROM attempts a WHERE a.job_id=? AND (a.writes>0 OR EXISTS "
            "(SELECT 1 FROM attempt_events e WHERE e.attempt_id=a.id AND e.kind='tool')) "
            "ORDER BY a.created_at DESC,a.rowid DESC LIMIT 1",
            (job["id"],),
        ).fetchone()
        if done:
            E.compute_pool.hold_for_recovery(
                c,
                {"id": job["attempt_id"], "job_id": job["id"]},
                session=True,
                reason="The computer that saved this run's session was removed, and the run had already done some work. "
                "Check what it did, then retry it in a fresh session.",
            )
            c.execute("UPDATE jobs SET state='uncertain' WHERE id=?", (job["id"],))
            continue
        E.compute_pool.retire_session(c, job["id"])
        if E.runner_starts_fresh(runner):
            E.compute_pool.ask_fresh(c, job)
        E.H.event(
            c,
            E.H.TICO_ACTOR,
            "job.fresh_session",
            job["id"],
            {"reason": "The computer that saved its session was removed.", "runner": runner["id"]},
        )


def assign(
    self: Any,
    c: Any,
    who: Any,
    bot: Any,
    body: Any,
    *,
    verified_repository: Any = None,
    automatic: Any = False,
    leave_sessions: Any = False,
):
    """Put a bot on a computer. `automatic`: Tico chose it, not `who`, so an admin's right to place a member's bot on a
    closed computer does not apply (can_run). `leave_sessions`: keep_sessions' `leave`."""
    E = _E()
    bot = (E.H.resolve_bot(c, bot) or cast("dict[Any, Any]", {})).get("id", bot)
    from .shared_bots import check_runner  # pyright: ignore[reportUnknownVariableType] - untyped module

    check_runner(c, bot, body.runner_id)
    if not (self.auth.operator(c, who, bot) or self.auth.bot_manager(c, who, bot)):
        raise E.Problem("forbidden", "You do not manage this bot's machines", 403)
    from .agents import external_harness  # pyright: ignore[reportUnknownVariableType] - untyped module

    if external_harness(c, bot):
        raise E.Problem(
            "harness",
            "This bot is run by an external agent; it has no computer to "
            "assign. Give it an agent credential in Settings instead",
            422,
        )
    runner = c.execute(
        "SELECT * FROM runners_with_state WHERE id=? AND revoked_at IS NULL", (body.runner_id,)
    ).fetchone()
    if not runner:
        raise E.Problem("not_found", "Computer is not registered", 404)
    member_bot = self.auth.member_bot(c, bot)
    allowed = can_run(c, bot, runner) or (member_bot and not automatic and self.auth.bot_admin(who))
    if not allowed and member_bot:
        # A member's bot goes on its own operator's computer, or on one an admin has opened to members' bots:
        # never on another member's.
        raise E.Problem(
            "computer_closed",
            "That computer does not take bots members create. Ask an admin to place "
            "this bot, or to let the computer accept members' bots (Settings > Computers)",
            409,
        )
    # A computer hosts its operator's bots and the owner's; a member's bot may also go on a computer an
    # admin has opened to members' bots, and an admin may put a member's bot on any computer.
    if not allowed:
        raise E.Problem("forbidden", "This machine's operator is not authorized to host this bot", 403)
    if automatic and not can_run(c, bot, runner, automatic=True):
        raise E.Problem(
            "computer_private", "That computer takes this bot only when a person chooses it for the bot", 409
        )
    from . import cloud_machines

    cast(Any, cloud_machines).check_host(c, bot, body.runner_id)
    old = c.execute("SELECT * FROM assignments WHERE bot=?", (bot,)).fetchone()
    generation = old["generation"] if old else 0
    if body.expected_generation != generation:
        raise E.Problem("version_conflict", "Assignment changed; refresh before transferring", 409)
    if old and c.execute("SELECT 1 FROM burst_guests WHERE bot=? AND return_pending<>'sticky'", (bot,)).fetchone():
        raise E.Problem("busy", "This bot's Burst turn is waiting to return to Base", 409)
    active = c.execute(
        "SELECT * FROM attempts WHERE bot_id=? AND state IN ('leased','running') AND lease_until>?", (bot, E.H.now())
    ).fetchone()
    if active:
        raise E.Problem("busy", "Drain the current run or wait for its lease to expire before transfer", 409)
    if not old or old["runner_id"] != body.runner_id:
        from .views import roster  # pyright: ignore[reportUnknownVariableType] - untyped module

        people = roster(c)
        E.inbox_isolation.check(c, bot, body.runner_id, people, save=False)
        from . import browser_commands

        browser_commands.check_placement(c, bot, body.runner_id)  # the browser host takes no other bots
        if clash := E.H.folder_clash(c, bot, body.runner_id):
            # Two bots in one folder would run in, and commit to, the same checkout.
            raise E.Problem(
                "folder_taken",
                f"{clash} already works in this bot's folder on that computer; place it on another computer",
                409,
            )
        if old and (
            blocked := E.stranded(c, self.store.settings, bot, old["runner_id"], body.runner_id, verified_repository)
        ):
            raise E.Problem("repository_unpublished", blocked, 409)
        keep_sessions(c, bot, runner, leave_sessions, old["runner_id"] if old and automatic else None)
        # Read from who sits where before this move. Not stored any earlier: a placement refused above writes nothing,
        # so the Pool scheduler can try it each look without taking the writer.
        E.inbox_isolation.inbox_only(c, people, save=True)
    # Written before `expire`, which may use up a server stall's one grace in memory: a pass that may not write
    # (`Store.write_if_due`) is refused here, with that grace left for the run that counts.
    forget_closed(c, bot=bot)
    self.expire(c)
    assigned = c.execute(
        "INSERT INTO assignments VALUES(?,?,?,?,?) ON CONFLICT(bot) DO UPDATE SET "
        "runner_id=excluded.runner_id,generation=assignments.generation+1,updated_at=excluded.updated_at,"
        "updated_by=excluded.updated_by RETURNING *",
        (bot, body.runner_id, generation + 1, E.H.now(), who.actor),
    ).fetchone()
    keep_closed(c, bot, runner)
    if not old or old["runner_id"] != body.runner_id:
        if old:
            c.execute("DELETE FROM burst_guests WHERE bot=? AND runner_id=?", (bot, old["runner_id"]))
        E.task_reads.status_moved(c, [bot])  # a computer now: its tasks are no longer Paused for want of one
        from .model_login import hold_removals  # pyright: ignore[reportUnknownVariableType] - untyped module

        hold_removals(c, self.store.settings, {bot})
        # Another computer is another login: the limit the bot showed was the old one's.
        E.lift_after_connection_change(c, self.store.settings, who.actor, bot)
    pinned = getattr(body, "pinned", None)
    if pinned is True:
        c.execute("INSERT OR IGNORE INTO assignment_pins(bot) VALUES(?)", (bot,))
    elif pinned is False:
        c.execute("DELETE FROM assignment_pins WHERE bot=?", (bot,))
    E.H.event(c, who.actor, "bot.assigned", bot, {"runner": body.runner_id, "generation": assigned["generation"]})
    from . import built_on

    cast(Any, built_on).forget(c, bot)  # placed: its computer reports the checkout from now on
    if old and old["runner_id"] != body.runner_id:
        E.forget_report(c, old["runner_id"], bot)
    cast(Any, cloud_machines).placed(c, bot, body.runner_id, who.actor)
    return dict(assigned)


def stamp(self: Any, c: Any, who: Any, runner: Any, now: Any):
    """Record contact: `last_seen_at`, at most every CONTACT_EVERY, and a new waking period after a silence."""
    E = _E()
    awake_since = self.waking(runner, now)
    if awake_since != runner["awake_since"]:
        E.H.event(
            c,
            E.H.TICO_ACTOR,
            "runner.waking",
            who.runner_id,
            {"last_seen_at": runner["last_seen_at"], "awake_since": awake_since},
        )
    if self.stamp_due(runner, now):
        E.runner_states.save(c, who.runner_id, last_seen_at=now, awake_since=awake_since)
    return awake_since


def stamp_due(self: Any, runner: Any, now: Any):
    E = _E()
    return (
        self.waking(runner, now) != runner["awake_since"]
        or not runner["last_seen_at"]
        or runner["last_seen_at"] <= E.H.shift(now, seconds=-E.CONTACT_EVERY)
    )


def contact(self: Any, c: Any, who: Any, *, check: Any = False):
    """A runner's open event stream is contact, as a claim or a heartbeat is: its keepalives keep
    `last_seen_at` (Health, waking periods) current while the runner sends little else, and keep
    `served_at` current so a lapsed lease is not mistaken for this server's stall. Problem 403
    for a revoked computer. With `check`, on a read connection: whether a write is due, writing nothing."""
    E = _E()
    runner = self.runner(c, who)
    if not runner:
        raise E.Problem("forbidden", "This computer is no longer registered", 403)
    now = E.H.now()
    self.record_contact(now)
    if check:
        return self.stamp_due(runner, now)
    self.stamp(c, who, runner, now)
