# pyright: strict
"""What people see of cloud machines: a bot's waiting words (`waiting`, `out_of_credit`, `coming`), the machine and
shared views (`view`, `machine_view`, `shared_view`), a person's changes to them (`change`, `change_shared`), removing
one (`removable`, `remove`, `deleted`) and the Health lines (`health`, `disk_words`).

Split out of cloud_machines.py, which re-exports every name here, so `cloud_machines.waiting` and `from .cloud_machines import ...` callers are unchanged. This module imports nothing from cloud_machines at load, so cloud_machines can import it; it reaches cloud_machines' names (its own moved ones too) through `_CM()` when it runs, so a test that patches `cloud_machines.now` patches every caller. Moved code logs on cloud_machines' logger (`CM.log`).
"""

from typing import Any, cast

from .cloud_machines_autoscale import QUIET_DAYS


# What cloud_machines re-exports: the private ones too, which cloud_machines itself and its callers use.
__all__ = [
    "ASLEEP",
    "WAKE_SPENT",
    "problem_words",
    "OUT_OF_CREDIT_WAIT",
    "credit_refused",
    "any_credit_stop",
    "out_of_credit",
    "waiting",
    "_wake_spent",
    "COMING_ON_ITS_WAY",
    "COMING_HELD",
    "coming_status",
    "coming_key",
    "coming",
    "coming_rows",
    "homes",
    "view",
    "shown_note",
    "machine_view",
    "shown",
    "change",
    "size_fields",
    "shared_view",
    "POOL_REASONS",
    "change_summary",
    "pool_view",
    "apply_pool_machine_settings",
    "change_shared",
    "manage",
    "removable",
    "present",
    "deleted",
    "remove",
    "_remove",
    "machine_name",
    "disk_words",
    "health",
]


def _CM() -> Any:
    from . import cloud_machines

    return cloud_machines


def _got(row: dict[str, Any] | None) -> dict[str, Any]:
    """`row` where the code reads it, typed: a missing row raises TypeError there, as subscripting None did before the
    split. It keeps the type checker on every read of a row `CM.row` may not find (`_CM()` is untyped)."""
    if row is None:
        raise TypeError("'NoneType' object is not subscriptable")
    return row


# ----------------------------------------------------------------------------- what people see
ASLEEP = "asleep; starts when work can run"
# How a stopped machine's wait starts when a wake for this work ran nothing (`waiting`): the chat offers Wake now.
WAKE_SPENT = "its cloud machine was woken at"


def problem_words(problem: Any):
    CM = _CM()
    if not problem:
        return ""
    if problem.startswith("hq:"):
        return f"Didn't start ({problem[3:]}): trying again"
    if problem.startswith("error:"):
        return f"Couldn't be made or started ({problem[6:]}): trying again"
    return CM.PROBLEMS.get(problem, problem)


OUT_OF_CREDIT_WAIT = "out of credit: its cloud machine can't start"


def credit_refused(c: Any):
    """Whether HQ refused any of the company's cloud machines for credit (a 402 on a start or a create) in the last
    CREDIT_FRESH, whatever its company-wide word says: HQ's billing can stop machines while its `cloud` answer still
    says open, and then every page would show nothing while the machines cannot start. A machine a bot still wants asks
    HQ again every FROZEN_RETRY, and each 402 renews the mark, so an older one is a machine nothing wants any more: one
    stopped, moved or deleted while refused. Counted forever, it kept "Out of credit" on every TIDY page on Nov 18
    with HQ open and $163 left, as credit that was never short does not come back (cloud_access.recovered)."""
    CM = _CM()
    since = CM.H.shift(CM.H.now(), seconds=-CM.CREDIT_FRESH)
    return bool(
        c.execute(
            "SELECT 1 FROM cloud_machines WHERE problem='out_of_credit' AND mode='cloud' AND problem_at >= ? LIMIT 1",
            (since,),
        ).fetchone()
    )


def any_credit_stop(c: Any):
    """Whether anything in the company is stopped for credit (a machine HQ refused, or the company frozen), read once
    per snapshot: a page of status lines asks for every bot, and nearly always the answer is no."""
    CM = _CM()
    from .read_cache import value

    return value(c, "cloud_credit_stopped", lambda: CM.credit_refused(c) or CM.cloud_access.frozen(c))


def out_of_credit(c: Any, bot: Any):
    """Whether a cloud-mode bot's machine is stopped for credit: HQ refused it (402), or the company is frozen."""
    CM = _CM()
    if not CM.any_credit_stop(c):
        return False
    current = CM.row(c, bot)
    if not current or current["mode"] != "cloud":
        return False
    machine = CM.home(c, bot, current) or current
    return machine["problem"] == "out_of_credit" or CM.cloud_access.frozen(c)


def waiting(c: Any, bot: Any):
    """What a cloud-mode bot's queued work waits for while its machine is not up (views.queued_label), or ''."""
    CM = _CM()
    current = CM.row(c, bot)
    if not current or current["mode"] != "cloud":
        return ""
    machine = CM.home(c, bot, current) or current
    if machine["problem"] == "out_of_credit" or CM.cloud_access.frozen(c):
        return CM.OUT_OF_CREDIT_WAIT
    if machine["problem"].startswith("hq:"):
        return f"its cloud machine didn't start ({machine['problem'][3:]}); trying again"
    if machine["problem"].startswith("error:"):
        return f"its cloud machine couldn't be made or started ({machine['problem'][6:]}); trying again"
    spent = machine["state"] in CM.GOING and CM._wake_spent(c, bot, machine)
    if spent:
        # Woken for this work once and nothing ran, stuck or not: it is not woken for the same work again
        # (`wake_for`), so the words say so rather than promise a start, and the chat offers Wake now (#3967).
        when = CM.datetime.fromtimestamp(machine["woke_at"], CM.timezone.utc).strftime("%H:%M UTC")
        return f"{CM.WAKE_SPENT} {when} and ran nothing; it is not woken again for this work"
    if machine["problem"] == "stuck":
        return "its cloud machine started, but this did not run there"
    if machine["problem"] == "no_enroll":
        return "its cloud machine never connected to this server"
    if machine["state"] in CM.GOING:
        return "its cloud machine is " + CM.ASLEEP
    return "starting its cloud machine"


def _wake_spent(c: Any, bot: Any, machine: Any):
    """Whether `wake_for` will not wake the machine for `bot`'s work again: it is not Always on, it was woken for the
    bot's current want (`bot_want` keys it to the newest unheld queued job, so newer work is woken for afresh), and no
    turn has started or ended on its computer since."""
    CM = _CM()
    if machine["always_on"] or not (machine["wake_key"] and machine["woke_at"]):
        return False
    newest = c.execute(
        "SELECT id FROM jobs WHERE bot_id=? AND state='queued' AND held=0 ORDER BY created_at DESC,id DESC LIMIT 1",
        (bot,),
    ).fetchone()
    if not newest or not CM.covers(machine["wake_key"], "job:" + newest["id"]):
        return False
    if not machine["runner_id"]:
        return True
    found = c.execute(
        "SELECT max(coalesce(finished_at,started_at,created_at)) FROM attempts WHERE runner_id=?",
        (machine["runner_id"],),
    ).fetchone()
    return (CM.epoch(found[0]) or 0 if found and found[0] else 0) <= machine["woke_at"]


# A machine whose computer has not enrolled yet, as `coming` says it: on its way by itself, or held until a person acts.
COMING_ON_ITS_WAY = ("making", "starting", "stopped")
COMING_HELD = ("out_of_credit", "failed")


def coming_status(c: Any, machine: Any) -> tuple[str, str]:
    """(status, words) for a machine whose computer has not enrolled: `making` (HQ has not made it yet), `starting`,
    `stopped`, `out_of_credit` (nothing starts while the company is frozen) or `failed` (it was not made, did not
    start or never connected: its problem's words)."""
    CM = _CM()
    problem = machine["problem"] or ""
    if problem == "out_of_credit" or CM.cloud_access.frozen(c):
        return "out_of_credit", CM.PROBLEMS["out_of_credit"]
    if problem.startswith(("hq:", "error:")) or problem in ("stuck", "no_enroll"):
        return "failed", CM.problem_words(problem) or problem
    if machine["state"] == "failed":
        return "failed", "Didn't start"  # HQ says its start failed, with no problem of ours recorded
    if machine["state"] in CM.GOING:
        return "stopped", "Stopped"
    if not machine["machine_id"] or machine["state"] in ("none", *CM.DEAD):
        return "making", "Being made"
    return "starting", "Starting"


def coming_key(c: Any, bot: str, current: Any = None) -> str | None:
    """The key of the machine a cloud-mode bot with no computer goes on first (`first_home`'s order): its own when that
    has a computer, else the shared one, else its own. None in computer mode."""
    CM = _CM()
    current = current or CM.row(c, bot)
    if not current or current["mode"] != "cloud":
        return None
    own = current if current["placement"] == "own" else None
    if own and own["runner_id"]:
        return bot
    base = (None if own else current.get("base")) or CM.SHARED
    return base if CM.row(c, base) else (bot if own else None)


def coming(c: Any, bot: str) -> dict[str, str] | None:
    """The cloud machine a cloud-mode bot with no computer waits for, or None for a bot in computer mode:
    {key, label, status, words} (`coming_status`). The bot is assigned to its computer when it enrolls (`enrolled`)."""
    CM = _CM()
    key = CM.coming_key(c, bot)
    machine = CM.row(c, key) if key else None
    if not machine:
        return None
    status, words = CM.coming_status(c, machine)
    return {"key": str(key), "label": str(CM.label_for(c, key)), "status": status, "words": words}


def coming_rows(c: Any) -> list[dict[str, Any]]:
    """Settings > Computers' rows for the cloud machines whose computer has not enrolled yet, so a machine being made
    or started is listed before it is a computer: the shared one while any bot is set to run there, and a bot's own
    once HQ has been asked for it. Each {key, label, shared, bot, status, words, replace}: `replace` when deleting it
    and making a fresh one is the way forward (it failed, and HQ has a machine to delete)."""
    CM = _CM()
    found = CM.rows(c)
    out: list[dict[str, Any]] = []
    for key, current in sorted(found.items(), key=lambda item: (item[0] != CM.SHARED, item[0])):
        if current["runner_id"] or current["deleting"] or current["mode"] != "cloud":
            continue
        if CM.shared_key(key):
            if not CM.members(c, key):
                continue
        elif current["placement"] != "own" or not (current["machine_id"] or current["problem"]):
            continue
        status, words = CM.coming_status(c, current)
        out.append(
            {
                "key": key,
                "label": CM.label_for(c, key),
                "shared": CM.shared_key(key),
                "bot": None if CM.shared_key(key) else key,
                "status": status,
                "words": words,
                "replace": status == "failed" and CM.present(current),
            }
        )
    return out


def homes(c: Any):
    """Each cloud-mode bot's machine state, computer and what keeps it from starting."""
    CM = _CM()
    found = CM.rows(c)
    out: dict[str, Any] = {}
    for bot, current in found.items():
        if CM.shared_key(bot) or CM.burst_key(bot) or current["mode"] != "cloud":
            continue
        base = found.get(current.get("base") or CM.SHARED)
        machine = (base if current["placement"] == "shared" else current) or current
        out[bot] = {key: machine[key] for key in ("runner_id", "problem", "state")}
    return out


def view(c: Any, bot: Any, settings: Any = None):
    """The bot's cloud machine as Settings and the bot's page show it, or None off a cloud company."""
    CM = _CM()
    if not CM.offered(c, settings):
        return None
    from . import agents

    if cast(Any, agents).external_harness(c, bot):
        return None
    assigned = bool(
        not CM.hosted_offered(c, settings) or c.execute("SELECT 1 FROM assignments WHERE bot=?", (bot,)).fetchone()
    )
    found = CM.visible_rows(c)
    current = found.get(bot)
    shared = found.get((current or {}).get("base") or CM.SHARED)
    machine = shared if current is None or current["placement"] == "shared" else current
    provider, runtime = CM.cluster.placed(c, machine["bot"] if machine else CM.SHARED, machine)
    return {**CM.shown(bot, current, assigned, shared), "provider": provider, "runtime": runtime}


def shown_note(current: Any):
    """The grow note people see, only while it asks something of them: the disk is nearly full and cannot grow, or a
    size was refused and is not due again yet."""
    CM = _CM()
    until = current.get("grow_blocked_until")
    if current["problem"] == "disk_full" or current.get("grow_refused_size") and not (until and CM.now() >= until):
        return current.get("grow_note") or ""
    return ""


def machine_view(current: Any, shared: Any = None):
    """A machine row as people see it: the size the next start uses (`size`), the one HQ last said it has, Always on,
    its Pause after (the effective minutes, PAUSE_MINUTES when none is set), Grow storage automatically (`grow_storage`,
    its own choice or the company's, the `shared` row's) and the last word on it (`grow_note`), whether it waits for its
    turns to restart at the chosen size (`resizing`), its state, this month's cost and starts, its computer and what keeps
    it from starting."""
    CM = _CM()
    if current is None:
        return {
            "size": "default",
            "always_on": False,
            "pause_minutes": CM.PAUSE_MINUTES,
            "grow_storage": CM.grows(None, shared),
            "grow_note": "",
            "resizing": False,
            "state": "none",
            "machine_size": None,
            "cost_month_usd": 0.0,
            "starts_month": 0,
            "runner_id": None,
            "problem": "",
            "restarting": False,
        }
    return {
        "size": current["size"],
        "always_on": bool(current["always_on"]),
        "pause_minutes": current["pause_minutes"] or CM.PAUSE_MINUTES,
        "grow_storage": CM.grows(current, shared),
        "grow_note": CM.shown_note(current),
        "resizing": CM.resizing(current),
        "state": current["state"],
        "machine_size": current["machine_size"],
        "cost_month_usd": round(current["cost_month_usd"] or 0, 2),
        "starts_month": current["starts_month"],
        "runner_id": current["runner_id"],
        "problem": CM.problem_words(current["problem"]),
        "restarting": current["problem"] == CM.OFFLINE_RESTARTING,
    }


def shown(bot: Any, current: Any, assigned: Any, shared: Any = None):
    """`view` from rows already read. `mode` is where the bot runs: a cloud machine (`cloud`) or another computer;
    `placement` which cloud machine, shared or its own, and the rest is that machine's (machine_view). A bot with no row
    yet runs where it was put (`assigned`), or on a cloud machine once it has work; a self-hosted server's never does
    unless chosen, so its callers pass `assigned` for every bot."""
    CM = _CM()
    if current is None:
        return {"mode": "computer" if assigned else "cloud", "placement": "shared", **CM.machine_view(shared, shared)}
    machine = shared if current["placement"] == "shared" else current
    return {"mode": current["mode"], "placement": current["placement"], **CM.machine_view(machine, shared)}


def change(
    c: Any,
    execution: Any,
    who: Any,
    bot: Any,
    mode: Any = None,
    size: Any = None,
    always_on: Any = None,
    placement: Any = None,
    pause_minutes: Any = None,
    grow_storage: Any = None,
    provider: Any = None,
    runtime: Any = None,
):
    """A person's choice for the bot: a cloud machine (`mode` cloud), which one (`placement` shared or own), its own
    machine's size (a running machine restarts at it once its turns finish), Always on, Pause after (`pause_minutes`,
    whole minutes) and Grow storage automatically (`grow_storage`; until set, the company's), and the provider and runtime its own machine is made
    on (`cluster.choice`). None leaves a choice as it is. Moving to another computer is Execution.assign's (which sets `computer`). Those who manage the bot only."""
    CM = _CM()
    auth = execution.auth
    CM.manage(c, auth, who, bot)
    if not CM.offered(c, execution.store.settings):
        raise CM.Problem("not_cloud", "Cloud machines are for Tico Cloud companies", 409)
    from . import agents

    if cast(Any, agents).external_harness(c, bot):
        raise CM.Problem("harness", "This bot is run by an external agent; it has no computer", 422)
    if mode is not None and mode != "cloud":
        raise CM.Problem("validation", "Choose a computer to move it there; mode only takes cloud", 422)
    if placement is not None and placement not in CM.PLACEMENTS:
        raise CM.Problem("validation", "Choose shared or own", 422)
    if pause_minutes is not None:
        CM.checked_pause(pause_minutes)
    made = c.execute(
        "INSERT OR IGNORE INTO cloud_machines(bot,mode,placement,changed_by,updated_at) VALUES(?,?,?,?,?)",
        (
            bot,
            "computer"
            if not CM.hosted_offered(c, execution.store.settings)
            or c.execute("SELECT 1 FROM assignments WHERE bot=?", (bot,)).fetchone()
            else "cloud",
            placement or CM.default_placement(c, bot),
            who.actor,
            CM.H.now(),
        ),
    ).rowcount
    before: dict[str, Any] | None = CM.row(c, bot)
    moved: dict[str, Any] = {}
    if provider is not None or runtime is not None:
        moved = CM.cluster.choice(c, bot, _got(before), provider, runtime, placement)
        placement = moved.pop("placement", placement)
    # Its size is one of the provider's its machine is on, or is made on next.
    on = CM.cluster.placed(c, bot, {**_got(before), **moved})[0]
    names = CM.size_names(c, on)
    if size is not None and size not in names:
        raise CM.Problem("validation", "Choose one of: " + ", ".join(names), 422)
    if moved and size is None and (_got(before)["size"] not in names or on != CM.cluster.placed(c, bot, before)[0]):
        size = CM.cluster.size_for(c, on)
    if size is not None and on != CM.cluster.BOAT and not _got(before)["provider"] and not moved:
        moved = {"provider": on}  # a size is one provider's: choosing it for the next machine chooses that too
    fields = {"changed_by": who.actor, **moved}
    # The same choice again is no change: a refusal it has (a start HQ said no to) and its wake guard stay, so a repost
    # that only reads the view does not hide why the machine is not running.
    if mode is not None and mode != _got(before)["mode"]:
        fields.update(mode=mode, wake_key=None)
    if placement is not None and placement != _got(before)["placement"]:
        fields.update(placement=placement, wake_key=None)
    if "wake_key" in fields and not _got(before)["deleting"] and _got(before)["problem"] != "no_enroll":
        fields["problem"] = ""
    fields.update(CM.size_fields(c, before, size, grow_storage, on))
    if always_on is not None:
        fields["always_on"] = int(always_on)
    if pause_minutes is not None:
        fields["pause_minutes"] = pause_minutes
    CM.save(c, bot, **fields)
    after = _got(CM.row(c, bot))
    if after["mode"] == "cloud" and after["placement"] == "shared":
        if made or "mode" in fields or "placement" in fields:
            if CM.unrented(c, CM.to_base(c, bot)):
                # Nothing would make that Base, and its Pool's next look empties one that is there.
                raise CM.Problem("conflict", "This Base's Pool rents no Tico machines. Turn them on for it first", 409)
        else:
            CM.ensure_shared(c, after["base"] or CM.SHARED)
    if after["mode"] == "cloud":
        chose = mode is not None or placement is not None
        # onto a machine that is there already; else when it is made. A person's choice of a machine hears a lasting refusal.
        CM.bind(c, execution, bot, lasting=chose)
    CM.H.event(
        c,
        who.actor,
        "cloud_machine.changed",
        bot,
        {
            key: after[key]
            for key in (
                "mode",
                "placement",
                "size",
                "always_on",
                "pause_minutes",
                "grow_storage",
                "provider",
                "runtime",
            )
            if after[key] != _got(before)[key]
        },
    )
    return CM.view(c, bot, execution.store.settings)


def size_fields(c: Any, before: Any, size: Any, grow_storage: Any, provider: Any = "boat"):
    """A person's size and Grow storage choice as row fields. A real change of either clears a refused size (it may be
    asked again) and a fallback's note; the same value again changes nothing. A size HQ says the plan cannot start is
    refused (`size_unavailable`, with the sizes it can), and so is one with less disk than the machine has: a disk
    cannot shrink, so HQ would refuse the restart. The sizes are `provider`'s."""
    CM = _CM()
    fields: dict[str, Any] = {}
    if size is not None and size != before["size"]:
        offered_now = CM.sizes(c, provider)
        why = CM.unavailable(offered_now, size)
        if why:
            # The same answer a person gets in Settings, where the size is greyed out: an agent learns it here.
            can = [s["name"] for s in offered_now if s.get("available") is not False]
            raise CM.Problem(
                "size_unavailable",
                f"{CM.cloud_size_name(size)}: {why}. Choose one of: " + ", ".join(can),
                422,
                extra={"size": size, "reason": why, "available": can},
            )
        disk = {s["name"]: s.get("disk_gb") for s in offered_now}
        have = before["machine_size"] if before["machine_size"] and before["state"] not in CM.DEAD else None
        if have and disk.get(size) and disk.get(have) and disk[size] < disk[have]:
            raise CM.Problem(
                "too_small",
                f"{CM.cloud_size_name(size)} has less disk than this machine has now "
                f"({disk[have]} GB). A disk cannot shrink.",
                422,
            )
        fields.update(size=size)
    if grow_storage is not None and int(grow_storage) != before["grow_storage"]:
        fields.update(grow_storage=int(grow_storage))
    if fields:
        fields.update(grow_refused_size=None, grow_blocked_until=None, grow_note="")
    return fields


def shared_view(c: Any):
    """Base 1 as Settings shows it, with the bots set to run on any shared Base and how many Bases the company runs:
    `bases` now, `bases_mode` auto (Tico adds and removes Bases, never below `bases_min` nor above `bases_max`) or fixed,
    and `bases_change`, the count's last change and why. Base 1's settings are every Base's (`change_shared`)."""
    CM = _CM()
    policy = CM.bases_policy(c)
    return {
        **CM.machine_view(CM.visible_rows(c).get(CM.SHARED)),
        "bots": CM.members(c),
        "bases": CM.bases(c),
        "bases_mode": policy["mode"],
        "bases_min": policy["min"],
        "bases_max": CM.max_bases(c),
        "bases_change": CM.bases_change(c),
        "pool": CM.pool_view(c),
    }


# Why Tico changed the count of Bases (cloud_machines_autoscale), as the pool view's last change says it.
POOL_REASONS = {
    "disk": "every Base was nearly full",
    "disk_critical": "a Base stayed critically low on disk",
    "load": "turns kept waiting for a free place",
    "job": "a job had no room",
    "work": "no computer could take waiting work",
    "off": "its Pool rents no machines",
    "quiet": f"{QUIET_DAYS} quiet days",
    "consolidated": "it was asleep and the others had room for its agents",
    "create_failed": "it couldn't be made",
}


def change_summary(change: Any) -> str:
    """The count's last change (`bases_change`) in words: "Added a Base: turns kept waiting for a free place", "Removed a Base: 3
    quiet days", "Set to 2 Bases by a person"; '' for none."""
    if not change:
        return ""
    was, to = change["from"], change["to"]
    if change["reason"] == "person":
        return f"Set to {to} {'Base' if to == 1 else 'Bases'} by a person"
    step = abs(to - was)
    said = f"{'Added' if to > was else 'Removed'} {'a Base' if step == 1 else f'{step} Bases'}"
    why = POOL_REASONS.get(change["reason"])
    return f"{said}: {why}" if why else said


def _base_number(key: Any) -> int:
    CM = _CM()
    return 1 if key == CM.SHARED else int(key.removeprefix(CM.SHARED_PREFIX))


DRAIN_STUCK = "Waiting to finish moving bots or saving worktrees"
DRAIN_STUCK_AFTER = 3 * 3600  # a Base still being emptied this long after the count went down is on Health


def draining_stuck(c: Any, runner_id: Any, change: Any):
    """Whether a Base being emptied (`cloud_machines_bases.drain`) needs a look: DRAIN_STUCK_AFTER has passed since
    the count's last change, or its computer has used up the fast retries of a moved bot's checkout it cannot save
    (worktrees CLEANUP_TRIES)."""
    from .cloud_machines_bases import left_behind_checkouts
    from .worktrees import CLEANUP_TRIES

    CM = _CM()
    if change and CM.now() - change["at"] > DRAIN_STUCK_AFTER:
        return True
    return bool(runner_id) and any(
        d.get("cleanup_attempts", 0) >= CLEANUP_TRIES for d in left_behind_checkouts(c, runner_id)
    )


def pool_view(c: Any):
    """The company's shared cloud compute as one summary, None while it has no shared Base (off Tico Cloud, or before
    its first bot runs on one): how the count is chosen (`mode`, `min`, `max`, `count`), each Base (at most BASES_MOST:
    its computer's name, state, bots set to run there, free disk and a problem in words; one being emptied is
    `removing`), the overflow computers running now (online or hosting a guest, at most 8), how many bots
    have a turn running on any of them (`working_bots`), whether anything needs a look (`health`, `problem`) and the
    count's last change with its reason in words (`last_change`). A fixed number of reads, whatever the count."""
    CM = _CM()
    found = {key: r for key, r in CM.rows(c).items() if CM.shared_key(key)}
    if CM.SHARED not in found:
        return None
    policy, count = CM.bases_policy(c), CM.bases(c)
    # {slot: whether its Pool is emptying it}. A Base in no Pool is one the company runs, or one on its way out.
    slots = {
        r["bot"]: bool(r["leaving"])
        for r in c.execute(
            "SELECT s.bot,p.tico_machines_mode='off' OR coalesce(x.draining,0) AS leaving FROM cloud_machine_pools s "
            "JOIN compute_pools p ON p.id=s.pool_id JOIN cloud_machines m ON m.bot=s.bot "
            f"LEFT JOIN compute_pool_members x ON x.runner_id=m.runner_id WHERE {CM.BASE_ROW}"
        )
    }
    running = {key for key in CM.base_slots(c) if not slots.get(key)}
    # The row a removed Base leaves behind says nothing: only Base 1's stays on purpose, for the settings it holds.
    listed = running | set(slots) | {key for key, r in found.items() if CM.has_machine(r)}
    keys = sorted(listed, key=_base_number)[: CM.BASES_MOST]
    shown = CM.visible_rows(c)
    disks = CM.base_disks(c, keys)
    bots = {
        r["base"]: r["n"]
        for r in c.execute(
            "SELECT COALESCE(base,?) AS base,count(*) AS n FROM cloud_machines WHERE bot NOT GLOB '_*' "
            "AND mode='cloud' AND placement='shared' GROUP BY 1",
            (CM.SHARED,),
        )
    }
    runner_ids = [r["runner_id"] for r in found.values() if r["runner_id"]]
    labels = (
        {
            r["id"]: r["label"]
            for r in c.execute(
                f"SELECT id,label FROM runners WHERE id IN ({','.join('?' * len(runner_ids))})", runner_ids
            )
        }
        if runner_ids
        else {}
    )
    change = CM.bases_change(c)
    bases, problems = [], []
    for key in keys:
        current = found.get(key)
        runner_id = current["runner_id"] if current and not current["deleting"] else None
        disk = disks.get(key)
        label = labels.get(runner_id) or CM.base_label(key)
        if slots.get(key, key not in running):
            state = "removing"
        elif current and current["machine_id"]:
            state = shown[key]["state"]
        else:
            state = "none"
        problem = problem_words(current["problem"]) if current else ""
        if state == "removing" and not problem and draining_stuck(c, runner_id, change):
            problem = DRAIN_STUCK
        low = CM.low_disk(disk)
        if problem:
            problems.append(f"{label}: {problem}")
        elif low:
            problems.append(f"{label} is nearly out of disk")
        provider, runtime = CM.cluster.placed(c, key, current)
        bases.append(
            {
                "key": key,
                "label": label,
                "provider": provider,
                "runtime": runtime,
                "state": state,
                "runner_id": runner_id,
                "bots": bots.get(key, 0),
                "disk_free_pct": round(disk["free_bytes"] * 100 / disk["total_bytes"]) if disk else None,
                "disk_free_gb": round(disk["free_bytes"] / 1024**3, 1) if disk else None,
                "low_disk": low,
                "problem": problem,
            }
        )
    online = CM.runner_online.cutoff()
    overflow = [
        {
            "key": r["bot"],
            "label": r["label"] or "Overflow",
            "provider": CM.cluster.BOAT,  # overflow is always Boat's (cluster.wanted)
            "runtime": "vm",
            "runner_id": r["runner_id"],
            "guests": r["guests"],
        }
        for r in c.execute(
            "SELECT m.bot,m.runner_id,r.label,(SELECT count(*) FROM burst_guests g WHERE g.runner_id=m.runner_id) AS guests "
            "FROM cloud_machines m LEFT JOIN runners_with_state r ON r.id=m.runner_id "
            "WHERE m.bot GLOB '_burst:[0-9]*' AND m.runner_id IS NOT NULL AND m.state<>'deleted' "
            "AND ((r.revoked_at IS NULL AND r.last_seen_at>?) "
            "OR EXISTS (SELECT 1 FROM burst_guests g WHERE g.runner_id=m.runner_id)) "
            "ORDER BY CAST(substr(m.bot,8) AS INTEGER) LIMIT 8",
            (online,),
        )
        if CM.burst_key(r["bot"])
    ]
    working = c.execute(
        "SELECT count(DISTINCT a.bot_id) FROM cloud_machines m JOIN attempts a ON a.runner_id=m.runner_id "
        "AND a.state IN ('leased','running') WHERE m.runner_id IS NOT NULL "
        f"AND ({CM.BASE_ROW} OR m.bot GLOB '_burst:[0-9]*')"
    ).fetchone()[0]
    return {
        "mode": policy["mode"],
        "min": policy["min"],
        "max": CM.max_bases(c),
        "count": count,
        "always_on": bool(found[CM.SHARED]["always_on"]),
        "pause_minutes": found[CM.SHARED]["pause_minutes"],
        "bases": bases,
        "overflow_running": len(overflow),
        "overflow": overflow,
        "working_bots": working,
        "health": "attention" if problems else "healthy",
        "problem": problems[0] + (f" (and {len(problems) - 1} more)" if len(problems) > 1 else "") if problems else "",
        "last_change": {**change, "summary": change_summary(change)} if change else None,
    }


def apply_pool_machine_settings(
    c: Any,
    actor: Any,
    keys: Any,
    size: Any = None,
    always_on: Any = None,
    pause_minutes: Any = None,
    grow_storage: Any = None,
    told: Any = None,
):
    """Give a Pool's machines `keys` (`cloud_machines.base_slots`: never a bot's own nor an overflow one) the size,
    Always on, Pause after and Grow storage a person chose; what is None stays. Each machine that changed has its event.
    `told` is what else changed with them, for Base 1's event, which is always sent then."""
    CM = _CM()
    for key in keys:
        before: dict[str, Any] | None = CM.row(c, key)
        if before is None:
            continue
        fields = {"changed_by": actor}
        on = CM.cluster.placed(c, key, before)[0]
        # Bases made before the provider changed keep their own provider's size when it has none of this name.
        fitting = size if size in CM.size_names(c, on) else None
        if fitting and on != CM.cluster.BOAT and not _got(before)["provider"]:
            fields["provider"] = on
        fields.update(CM.size_fields(c, before, fitting, grow_storage, on))
        if always_on is not None:
            fields["always_on"] = int(always_on)
        if pause_minutes is not None:
            fields["pause_minutes"] = pause_minutes
        CM.save(c, key, **fields)
        after = _got(CM.row(c, key))
        changed = {
            name: after[name]
            for name in ("size", "always_on", "pause_minutes", "grow_storage")
            if after[name] != _got(before)[name]
        }
        if key == CM.SHARED and told is not None:
            changed.update(told)
        if changed or key == CM.SHARED and told is not None:
            CM.H.event(c, actor, "cloud_machine.changed", key, changed)


def change_shared(
    c: Any,
    auth: Any,
    who: Any,
    size: Any = None,
    always_on: Any = None,
    pause_minutes: Any = None,
    grow_storage: Any = None,
    bases: Any = None,
    bases_mode: Any = None,
    bases_min: Any = None,
):
    """The company's choice for its shared Bases: their size (a running one restarts at it once its turns finish),
    Always on, Pause after and Grow storage automatically, which is also every own machine's until its bot chooses, and
    how many Bases it runs: `bases` alone fixes the count (0 to BASES_MOST); `bases_mode` auto lets Tico choose it, never
    below `bases_min` (raised to it now if under), and fixed keeps the count it has. Owners and admins only: it spends
    the company's credit for every bot on them. The route checks the company is on Tico Cloud."""
    CM = _CM()
    if not auth.bot_admin(who):
        raise CM.Problem("forbidden", "Only owners and admins change the shared cloud machine", 403)
    if pause_minutes is not None:
        CM.checked_pause(pause_minutes)
    CM.ensure_shared(c)
    names = CM.size_names(c, CM.cluster.placed(c, CM.SHARED, CM.row(c, CM.SHARED))[0])
    if size is not None and size not in names:
        raise CM.Problem("validation", "Choose one of: " + ", ".join(names), 422)
    was, policy = CM.bases(c), CM.bases_policy(c)
    mode = bases_mode if bases_mode is not None else "fixed" if bases is not None else policy["mode"]
    floor = bases_min if bases_min is not None else policy["min"]
    if bases is not None or bases_mode is not None or bases_min is not None:
        CM.set_bases_policy(c, mode, floor)
    if mode == "auto" and (was if bases is None else bases) < floor:
        bases = floor
    if bases:
        # A default Pool that was Off keeps the Bases it was still emptying, rather than getting others beside them.
        c.execute(
            "UPDATE compute_pools SET tico_machines_mode=? WHERE id='default' AND tico_machines_mode='off'", (mode,)
        )
    if bases is not None:
        CM.set_bases(c, bases)
    if CM.bases(c) != was:
        CM.record_bases_change(c, was, CM.bases(c), "person", who.actor, CM.now())
    told: dict[str, Any] = {}
    if CM.bases(c) != was:
        told["bases"] = CM.bases(c)
    if CM.bases_policy(c) != policy:
        told.update(bases_mode=CM.bases_policy(c)["mode"], bases_min=CM.bases_policy(c)["min"])
    # Base 1's row holds the company's settings even while it runs no Base. A Base still due has a row only once a count
    # was chosen (`set_bases`): until then the number may still name a removed one.
    keys = list(dict.fromkeys([CM.SHARED, *(CM.base_slots(c) if bases is None else CM.due_bases(c))]))
    CM.apply_pool_machine_settings(c, who.actor, keys, size, always_on, pause_minutes, grow_storage, told)
    return CM.shared_view(c)


def manage(c: Any, auth: Any, who: Any, bot: Any):
    CM = _CM()
    if not (auth.operator(c, who, bot) or auth.bot_manager(c, who, bot)):
        raise CM.Problem("forbidden", "You do not manage this bot's computer", 403)


def removable(c: Any, auth: Any, who: Any, key: Any, replace: Any = False):
    """The row of machine `key`, for deleting; Problem otherwise. A bot's own: owner, admin or the bot's manager, and
    never while the bot is set to run there. The shared one (SHARED): owners and admins, whoever runs there: it is
    deleted to replace a broken one, and the next work of any member makes a fresh one. `replace` permits an own
    machine still chosen by its bot, with the same permission as changing that bot's machine."""
    CM = _CM()
    if key == CM.SHARED:
        if not auth.bot_admin(who):
            raise CM.Problem("forbidden", "Only owners and admins delete the shared cloud machine", 403)
    elif replace:
        CM.manage(c, auth, who, key)
    elif not (auth.bot_admin(who) or auth.bot_manager(c, who, key)):
        raise CM.Problem("forbidden", "You do not manage this bot's computer", 403)
    current = CM.row(c, key)
    if replace:
        if not current or current["mode"] != "cloud":
            raise CM.Problem("not_cloud", "This bot is not on a cloud machine", 409)
        if current["placement"] != "own":
            raise CM.Problem("shared", "Replace the shared cloud machine at DELETE /api/v2/cloud-machines/shared", 409)
    if not current or not (
        CM.present(current) or current["runner_id"] or (replace or key == CM.SHARED) and current["machine_id"]
    ):
        raise CM.Problem(
            "not_found",
            "There is no shared cloud machine" if key == CM.SHARED else "This bot has no cloud machine of its own",
            404,
        )
    if not replace and key != CM.SHARED and current["mode"] == "cloud" and current["placement"] == "own":
        raise CM.Problem("in_use", "Move the bot to another computer or the shared cloud machine first", 409)
    return current


def present(current: Any):
    """Whether the row names a machine HQ may still have: one deleted here keeps its id (HQ keeps it live until boat
    confirms, and a create meanwhile answers with it: `act`), but there is nothing left to delete."""
    return bool(current["machine_id"]) and current["state"] != "deleted"


def deleted(
    c: Any,
    current: Any,
    actor: Any,
    changed_by: Any = None,
    details: Any = None,
    replacing: Any = False,
    *,
    execution: Any = None,
):
    """Finish a deletion under the write lock, revoking the old computer and its codes while keeping fresh attempts.
    `replacing`: the next machine takes this one's place (a Replace, the shared machine, one HQ lost, or an attempt
    that never enrolled), so its computer is kept for the next to carry its plans over (`left`). Any other deletion
    forgets the computers kept: a machine deleted for good gives a later one no plan, a person's included, without a
    new grant."""
    CM = _CM()
    key = current["bot"]
    burst = CM.burst_key(key)
    fails = _got(CM.row(c, key))["enroll_fails"]
    fresh_runner = CM.replacement_runner(c, key, current["machine_id"]) if current["machine_id"] else None
    if not replacing and not burst:
        c.execute("DELETE FROM registry_metadata WHERE key=?", (CM.REPLACES_KEY + key,))
    if current["runner_id"] and current["runner_id"] != fresh_runner:
        CM.mark_revoked(c, current["runner_id"], execution=execution if burst else None)
        if replacing and not burst:
            CM.left(c, key)
    c.execute(
        "DELETE FROM enrollments WHERE code_hash IN (SELECT code_hash FROM cloud_machine_codes "
        "WHERE bot=? AND (replacement_for IS NOT ? OR ? IS NULL))",
        (key, current["machine_id"], current["machine_id"]),
    )
    c.execute(
        "DELETE FROM cloud_machine_codes WHERE bot=? AND (replacement_for IS NOT ? OR ? IS NULL)",
        (key, current["machine_id"], current["machine_id"]),
    )
    # Keep the choices and old id: a create before boat confirms gets this same doomed machine from HQ, which act
    # takes for no new one. A fresh id can run while HQ still settles this old disk's deletion.
    CM.save(
        c,
        key,
        runner_id=fresh_runner,
        state="deleted",
        machine_size=None,
        started_at=None,
        stopped_at=None,
        cost_month_usd=0,
        starts_month=0,
        last_error="",
        active_at=None,
        heartbeat_at=None,
        ttl_s=None,
        next_try_at=None,
        failures=0,
        problem="no_enroll" if fails >= CM.ENROLL_TRIES else "",
        problem_at=CM.H.now() if fails >= CM.ENROLL_TRIES else None,
        wake_key=None,
        woke_at=None,
        enroll_by=None,
        stop_until=None,
        start_asked_at=None,
        burst_launch_at=None,
        grow_note="",
        grow_refused_size=None,
        drain_started_at=None,
        grow_blocked_until=None,
        changed_by=current["changed_by"] if changed_by is None else changed_by,
    )
    CM.H.event(c, actor, "cloud_machine.deleted", key, {"machine": current["machine_id"], **(details or {})})


def remove(service: Any, who: Any, auth: Any, key: Any, request: Any, mutate: Any, replace: Any = False):
    """Delete machine `key` at HQ (its disk; the month's cost stays billed) and the computer it was: a bot's own once
    the bot runs elsewhere (the bot keeps where it runs now), or the shared one (its members' next work makes a new
    one), or an own machine replaced in place. Serialize with the manager's whole look, including its HQ calls and
    completion writes: a start or stop already in flight finishes before the deletion reserves the machine."""
    CM = _CM()
    with service.lock:
        service.calls.settle()  # one the last look left waiting on HQ
        return CM._remove(service, who, auth, key, request, mutate, replace)


def _remove(service: Any, who: Any, auth: Any, key: Any, request: Any, mutate: Any, replace: Any):
    """The successful local deletion and its retry receipt commit together. An uncertain HQ answer holds claims
    until HQ reports deletion or no pending delete; a DELETE response alone cannot release the intent."""
    CM = _CM()
    store = service.store
    token = request.headers.get("idempotency-key")
    if not token or len(token) > 200:
        raise CM.Problem("idempotency_key", "Provide an Idempotency-Key of 1–200 characters", 422)
    explicit = replace or key == CM.SHARED
    # Read below only when this is no replay (a replay returns first): bound here so every path has them.
    current: Any = None
    send_delete, hq, hold = False, None, None
    with store.transaction() as c:
        replay = store.saved(c, who, request.url.path, token)
        if not replay:
            current = CM.removable(c, auth, who, key, replace)
            # The claim takes this same write lock. Hold new work before asking HQ, without holding SQLite over HTTP.
            if c.execute(
                "SELECT 1 FROM attempts WHERE state IN ('leased','running') AND "
                "(runner_id=? OR (bot_id=? AND ?)) LIMIT 1",
                (current["runner_id"], key, replace),
            ).fetchone():
                raise CM.Problem("busy", "Wait for the current turn to finish", 409)
            if not explicit and (current["deleting"] or (current["stop_until"] or 0) > CM.now()):
                raise CM.Problem("busy", "This cloud machine is stopping. Try again shortly", 409)
            # An existing intent owns its retry clock. Recovery must not wait for that old disk or rush its retries.
            send_delete = CM.present(current) and not current["deleting"]
            hq = service.hq(c) if send_delete else None
            if send_delete and hq is None:
                raise CM.Problem("gateway", "Connect Tico Gateway first", 409)
            hold = CM.now() + CM.STOP_HOLD
            CM.save(
                c,
                key,
                stop_until=hold,
                problem="replacing",
                **({"enroll_fails": 0, "create_asked_at": None} if explicit else {}),
            )
            if send_delete:
                CM.intend_delete(c, current)
    if replay:

        def replayed(c: Any) -> dict[str, bool]:
            return {"ok": True}

        return mutate(request, CM.Empty(), replayed)
    if explicit:
        service.relist_until = 0

    def finish(c: Any):
        from . import model_subscriptions as MS

        live = CM.row(c, key)
        if not live or live["machine_id"] != current["machine_id"]:
            raise CM.Problem("changed", "The cloud machine changed. Try again", 409)
        # Enrollment can finish during HQ's call. Revoke the runner found here, under the same lock enrollment takes.
        # A manager's repair preserves an admin's placement for the new computer's first-enrollment plan rule.
        CM.deleted(
            c,
            live,
            who.actor,
            live["changed_by"] if replace and not cast(Any, MS).may_grant(c, auth, who.actor) else who.actor,
            replacing=explicit,
            execution=service.execution,
        )
        return {"ok": True}

    refusal, answer = None, None
    try:
        if hq is not None:  # exactly when send_delete: a delete to send with no HQ was refused above
            try:
                answer = hq.delete(current["machine_id"])
            except CM.Refused as refused:
                refusal = refused
                if not CM.deletion_settled(None, current["machine_id"], refused):
                    raise CM.Problem(
                        "gateway",
                        "Tico did not answer. Try again in a minute."
                        if refused.status == 0
                        else f"Tico refused this ({refused.code}).",
                        502,
                    ) from None
        return mutate(request, CM.Empty(), finish)
    finally:
        with store.transaction() as c:
            if send_delete:
                if CM.deletion_settled(answer, current["machine_id"], refusal):
                    intent = c.execute(
                        "SELECT * FROM cloud_machine_deletions WHERE machine_id=?", (current["machine_id"],)
                    ).fetchone()
                    if intent:
                        service.deletion_done(c, intent)
                else:
                    CM.deletion_retry(c, current["machine_id"], refusal)
                c.execute(
                    "UPDATE cloud_machines SET stop_until=?,problem='delete_unknown',problem_at=? "
                    "WHERE bot=? AND machine_id=? AND stop_until=? AND state<>'deleted'",
                    (CM.now() + CM.STOP_HOLD, CM.H.now(), key, current["machine_id"], hold),
                )
                service.synced = None  # HQ's list first, including after a server restart
            else:
                c.execute(
                    "UPDATE cloud_machines SET stop_until=?,problem=? WHERE bot=? AND machine_id=? AND stop_until=?",
                    (current["stop_until"], current["problem"], key, current["machine_id"], hold),
                )


def machine_name(c: Any, key: Any):
    CM = _CM()
    if CM.shared_key(key):
        return CM.base_label(key)
    found: dict[str, Any] = CM.H.bot(c, key) or {}
    return f"{found.get('slug') or key}'s cloud machine"


def disk_words(c: Any):
    """{computer id: {"disk", "advice"}} for each cloud machine's computer, for Health's disk check: `disk` its reading
    since it last started, or None to say nothing (stopped, or nothing read since a restart: an older reading is of
    the old disk); `advice` what happens next or why it cannot grow, and how to let it."""
    CM = _CM()
    from . import performance

    shared, found = CM.row(c, CM.SHARED), CM.rows(c)
    disks: dict[str, Any] = cast(Any, performance).latest_disks(
        c, [m["runner_id"] for m in found.values() if m["runner_id"]]
    )
    out: dict[str, Any] = {}
    for key, current in found.items():
        if not current["runner_id"]:
            continue
        disk = CM.fresh_disk(current, disks.get(current["runner_id"])) if current["state"] in CM.ON else None
        if disk is None:
            advice = ""
        elif CM.unresized(current, disk, CM.machine_sizes(c, current)):
            advice = f"Its disk was not resized to {CM.cloud_size_name(current['machine_size'])}. Free space on it."
        elif CM.resizing(current):
            advice = f"It restarts at {CM.cloud_size_name(current['size'])} once its turns finish."
        elif current["problem"] == "disk_full":
            note = current["grow_note"] or "It cannot grow"
            # A note from `grow_plan` at RECOMMENDED_TOP already says what to do.
            advice = f"{note}." if " full at " in note else f"{note}. Free space on it."
        elif CM.grows(current, None if key == CM.SHARED else shared):
            advice = "It grows to a bigger size at the next look."
        else:
            advice = "Turn on Grow storage, or choose a bigger size."
        out[current["runner_id"]] = {"disk": disk, "advice": advice}
    return out


def health(c: Any, settings: Any = None, skip: Any = frozenset()):
    """Name active machine problems and old deletion fences, even after the bot has moved to a fresh id, and each machine
    whose disk is nearly full with no bigger size to grow to, or whose restart at a new size has waited DRAIN_WARN or
    more for its turns. Machines whose computer is in `skip` (Check health's stuck updates) are left out."""
    CM = _CM()
    old = c.execute(
        "SELECT d.machine_id,d.bot,b.slug,count(*) OVER() AS total FROM cloud_machine_deletions d "
        "LEFT JOIN bots b ON b.id=d.bot WHERE d.created_at<? "
        "AND (d.runner_id IS NULL OR d.runner_id NOT IN (SELECT value FROM json_each(?))) "
        "ORDER BY d.created_at,d.machine_id LIMIT 5",
        (CM.now() - CM.DELETION_WARN, CM.json.dumps(sorted(skip))),
    ).fetchall()
    if not CM.offered(c, settings) and not old:
        return None
    active = {
        r["id"]
        for r in c.execute(
            "SELECT b.id FROM bots b LEFT JOIN bot_control bc ON bc.bot=b.id "
            "WHERE b.state='active' AND coalesce(bc.draining,0)=0"
        )
    }
    machines = {bot: m for bot, m in CM.homes(c).items() if m["runner_id"] not in skip}
    # A full disk is the machine's, said once below, not once per bot on it.
    stuck = sorted(
        bot
        for bot, machine in machines.items()
        if bot in active
        and machine["problem"]
        and machine["problem"] != "disk_full"
        # Out of credit is one account-wide cause Health names once, with Add credit (health.view, task #423).
        and not (machine["problem"] == "out_of_credit" and CM.cloud_access.access(c) == "frozen")
    )
    machines_by_key = {key: m for key, m in CM.rows(c).items() if m["runner_id"] not in skip}
    shared_row: dict[str, Any] = machines_by_key.get(CM.SHARED) or {}
    shared_stuck = shared_row.get("problem") == "no_enroll"
    lines: list[str] = []
    for key, current in sorted(machines_by_key.items()):
        if current["problem"] == "disk_full" and current["state"] in CM.ON:
            lines.append(f"{CM.machine_name(c, key)}: {current['grow_note'] or CM.PROBLEMS['disk_full']}.")
        elif CM.resizing(current) and current["grow_note"] == CM.STOP_REFUSED:
            lines.append(
                f"{CM.machine_name(c, key)}: Stop refused. It restarts at {CM.cloud_size_name(current['size'])} once "
                f"Tico stops it (try {current['failures']} of {CM.STOP_TRIES})."
            )
        elif (
            CM.resizing(current)
            and current["drain_started_at"]
            and CM.now() - current["drain_started_at"] >= CM.DRAIN_WARN
        ):
            lines.append(
                f"{CM.machine_name(c, key)}: waiting {int(CM.now() - current['drain_started_at']) // 60} minutes for "
                f"its turns to finish before it restarts at {CM.cloud_size_name(current['size'])}."
            )
    for key, current in sorted(machines_by_key.items()):
        failed = (
            CM.update_failed(c, current["runner_id"]) if current["runner_id"] and current["mode"] == "cloud" else None
        )
        if failed and (CM.shared_key(key) or key in active):
            why = str(failed["update_error"] or "").strip()[:120]
            lines.append(
                f"{CM.machine_name(c, key)}: still on Tico {failed['release']}; its update to {failed['update_target']} "
                f"failed{' (' + why + ')' if why else ''}. It tries again when it next starts."
            )
    # An overflow machine is no bot's home, so the bots above never name its stale image: said once for all of them.
    stale = sum(
        1
        for key, current in machines_by_key.items()
        if CM.burst_key(key) and current["problem"] == CM.STALE_IMAGE and current["state"] in CM.ON
    )
    if stale:
        lines.append(f"{CM.PROBLEMS[CM.STALE_IMAGE]} ({stale} overflow machine{'s' if stale != 1 else ''}).")
    if not shared_stuck and not stuck and not old and not lines:
        return None
    names: list[str] = []
    for bot in stuck[:5]:
        named: dict[str, Any] = CM.H.bot(c, bot) or {}
        names.append(f"{named.get('slug') or bot}: {CM.problem_words(machines[bot]['problem'])}")
    summary: list[str] = []
    if shared_stuck:
        summary.append("Shared cloud machine never connected. Its member bots cannot run. Replace it in Computers.")
    if stuck:
        summary.append(
            f"{len(stuck)} bot{'s have' if len(stuck) != 1 else ' has'} a cloud machine problem: {'; '.join(names)}"
        )
    if old:
        names = [
            f"{'shared (_shared)' if r['bot'] == CM.SHARED else r['slug'] or r['bot']}: {r['machine_id']}" for r in old
        ]
        count = old[0]["total"]
        summary.append(
            f"{count} cloud machine deletion{'s' if count != 1 else ''} waiting over 24 hours: {'; '.join(names)}. "
            "Old disks may still cost money."
        )
    summary.extend(lines[:5])
    return {"status": "bad" if shared_stuck else "warn", "summary": " ".join(summary)}
