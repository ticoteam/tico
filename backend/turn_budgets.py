"""Turn budgets: a bot that starts too many runs is held (quiet task flow, section 8).

Every bot has a budget of runs per hour and per day, `turns_per_hour` (default 300) and `turns_per_day` (default 2500).
The team sets the defaults (Settings API, owner and admins); a bot's owner, operator or Agent Ops may override either on
the bot, and a bot with no override of its own follows the team. 0 is no limit for that window; `null`/"default" on a
bot clears its override.

The claim counts the bot's runs (its `bot.run` hits in backend/limits.py, one per run it handed out) in the last hour and
day before it hands out work nobody asked for.
At the limit the bot is held: its queued work is kept, none of it starts, and what every page says is

    Tico stopped <bot>: <n> runs in the last hour. This looks like a runaway loop, not normal work. Check its last runs,
    then release it or raise its budget.

(`in the last day` for the day's). A person's own message is never refused by the budget, and still counts. The bot's
operator gets one Needs-you item and Health a finding. One release clears the hold (`bot_stops.release`, POST
/api/v2/bots/{bot}/release); the count starts over from the release, so a bot released while still over the limit
is not held again by the runs that held it. Raising the budget above the count releases it too.

Below the hour and the day, `bot.run` also paces a bot's starts per minute (limits.CEILINGS): a run over it is
deferred, not held (`charge`), and starts when the minute has room. The claim charges that and the task's own
`task.auto_run` in one take, by the run's id, so the run is counted once. A message in a person's name that they did
not type (the Assistant, Agent Ops, a token) is charged like any automatic run; only their own typed words pass, and
those count toward `bot.run` alone, never the task's automatic runs.
"""

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from fastapi import Request
from pydantic import Field

from . import api_routing
from .batch_work import shared_check
from .models import Contract
from .store import H, Problem
from . import bot_settings as BS, holds
from . import limits as RL  # `limits` below is the budget in force
from .api_contract import api_v2
from .deps import Injected

if TYPE_CHECKING:
    from .settings_admin import SettingsAdmin

MAX = 100_000
KEYS = ("turns_per_hour", "turns_per_day")
DEFAULTS = {"turns_per_hour": 300, "turns_per_day": 2500}
WINDOWS = (("hour", "turns_per_hour", 3600, "hour"), ("day", "turns_per_day", 86400, "day"))
TEAM_KEY = "turn-budget-defaults"
RUNAWAY_ACTION = "runaway"
_KEY_TO_WINDOW = {"turns_per_hour": "hr", "turns_per_day": "day"}


class BotBudget(Contract):
    """Fields left out stay as they are; null clears the bot's own value so it follows the team; 0 is no limit."""

    turns_per_hour: int | None = Field(default=None, ge=0, le=MAX)
    turns_per_day: int | None = Field(default=None, ge=0, le=MAX)
    expected_revision: int = Field(ge=1)


class TeamBudgets(Contract):
    """The team defaults for bots with no budget of their own. Fields left out stay as they are; 0 is no limit."""

    turns_per_hour: int | None = Field(default=None, ge=0, le=MAX)
    turns_per_day: int | None = Field(default=None, ge=0, le=MAX)


class ReleaseBot(Contract):
    """Release a bot from every hold Tico put on it (failed runs, run budget, queued runs it could not start)."""


# ---------------------------------------------------------------------------------------------------- the numbers
def _whole(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= MAX else None


def team(c):
    """The team defaults: stored in `limit_overrides` under ('company', 'runaway'), over DEFAULTS."""
    rows = RL.get_overrides(c, "company", RUNAWAY_ACTION)
    out = {}
    for key in KEYS:
        win = _KEY_TO_WINDOW[key]
        val = _whole(rows[win]["ceiling"]) if win in rows else None
        out[key] = val if val is not None else DEFAULTS[key]
    return out


def own(declared):
    """The bot's own values from its config, None for a key it does not set."""
    declared = declared if isinstance(declared, dict) else {}
    return {key: _whole(declared.get(key)) for key in KEYS}


def own_for_bot(c, bot, declared=None):
    """The bot's own runaway overrides from `limit_overrides` ('bot:<slug>', 'runaway'), falling back to `declared`."""
    rows = RL.get_overrides(c, scope(bot), RUNAWAY_ACTION)
    fallback = own(declared) if declared is not None else {key: None for key in KEYS}
    out = {}
    for key in KEYS:
        win = _KEY_TO_WINDOW[key]
        if win in rows:
            out[key] = _whole(rows[win]["ceiling"])
        else:
            out[key] = fallback[key]
    return out


def limits(c, declared, *, bot=None):
    """The limits in force for a bot: its own override (`limit_overrides` / declared), else the team's. 0 is no limit."""
    mine = own_for_bot(c, bot, declared) if bot else own(declared)
    shared = team(c)
    return {key: mine[key] if mine[key] is not None else shared[key] for key in KEYS}


def sync_team_overrides(c, values, actor):
    """Mirror legacy `turn-budget-defaults` writes (e.g. startup cutover) into `limit_overrides`."""
    for key in KEYS:
        if key not in (values or {}):
            continue
        win = _KEY_TO_WINDOW[key]
        val = values[key]
        if val is None:
            RL.clear_override(c, "company", RUNAWAY_ACTION, win, actor=actor)
        else:
            RL.set_override(c, "company", RUNAWAY_ACTION, win, int(val), actor)


def sync_bot_overrides(c, bot, values, actor):
    """Mirror legacy `bot_settings` runaway writes (e.g. startup cutover) into `limit_overrides`."""
    for key in KEYS:
        if key not in (values or {}):
            continue
        win = _KEY_TO_WINDOW[key]
        val = values[key]
        if val is None:
            RL.clear_override(c, scope(bot), RUNAWAY_ACTION, win, actor=actor)
        else:
            RL.set_override(c, scope(bot), RUNAWAY_ACTION, win, int(val), actor)


# The bot's last release from a budget hold: its count starts over there.
RELEASED_SQL = (
    "SELECT max(released_at) FROM holds WHERE holdable_type='bot' AND holdable_id=? AND kind='runaway' "
    "AND released_at IS NOT NULL"
)
RUN = "bot.run"


def scope(bot):
    return f"bot:{bot}"


def counts(c, bot, now=None):
    """The bot's runs in the last hour and the last day, counted from its last release at the earliest."""
    now = now or H.now()
    released = c.execute(RELEASED_SQL, (bot,)).fetchone()[0]
    floor = RL.ms(released) if released else 0
    at = RL.ms(now)
    return {window: RL.count(c, scope(bot), RUN, max(at - seconds * 1000, floor)) for window, _, seconds, _ in WINDOWS}


def charge(c, job, message, attempt_id, task_id=None, now_ms=None):
    """Charge the run the claim is about to hand out, in its write transaction: the bot's `bot.run` and, for a run
    about a task, the task's `task.auto_run`, both or neither, by the run's id (limits.take). The hour and the day are
    `enforce`'s (a held bot waits for a person); here the minute and the task's windows defer the run. A person's own
    typed message always passes and counts toward the bot's `bot.run`, but takes none of the task's `task.auto_run`:
    that quota is the task's automatic runs, and a person chatting on a task must not defer the automatic work that
    resumes after them. Answers limits.Admit or limits.Limited."""
    person = H.typed_by_person(message)
    wants = {scope(job["bot_id"]): RUN}
    if task_id and not person:
        wants[f"task:{task_id}"] = "task.auto_run"
    return RL.take(
        c,
        attempt_id,
        wants,
        person=person,
        now_ms=now_ms,
    )


# ---------------------------------------------------------------------------------------------------- the hold
# The hold is a `runaway` hold on the bot (backend/holds.py), its window, runs and budget in its details.
def _shape(row):
    if not row:
        return {}
    details = _declared(row["details"])
    return {
        "hold_id": str(row["id"]),
        "bot": row["holdable_id"],
        "held_at": row["created_at"],
        "window": details.get("window") or "hour",
        "runs": details.get("runs"),
        "budget": details.get("budget"),
        "task_id": row["upkeep_task_id"],
        "reason": row["reason"],
    }


def get(c, bot):
    """The bot's open hold ({} when none), read once per snapshot: a status page primes every bot's (holds.prime)."""
    return _shape(holds.get(c, holds.RUNAWAY, "bot", bot))


def held(c):
    """Every bot held on its budget: the rows Health lists."""
    found = c.execute(
        "SELECT * FROM holds WHERE kind=? AND holdable_type='bot' AND released_at IS NULL ORDER BY created_at",
        (holds.RUNAWAY,),
    )
    return [_shape(row) for row in found]


def refusal(c, bot, message):
    """Why the claim passes over one queued job for the bot's runaway hold: "runaway" while the bot is held, for any job
    but a person's message, else None. Read only (execution.job_refusal)."""
    if H.typed_by_person(message):
        return None
    return holds.RUNAWAY if get(c, bot).get("held_at") else None


def enforce(c, settings, job, message, now=None):
    """Called by the claim, in its write transaction, with the job it is about to hand out: True when it must pass the
    job over because the bot is over its budget. The first time it records the hold, files the operator's Needs-you
    item and tells the events; after that `refusal` keeps the other jobs from being chosen. A person's message is
    never refused; one written in their name by the Assistant, Agent Ops or a token is."""
    if H.typed_by_person(message):
        return False
    bot = job["bot_id"]
    state = get(c, bot)
    if state.get("held_at"):
        return True
    row = BS.one(c, bot)
    declared = _declared(row["config"] if row else None)
    # The team's defaults are read here: one failure there is every bot's, not this one's.
    with shared_check("team"):
        cap = limits(c, declared, bot=bot)
    now = now or H.now()
    seen = counts(c, bot, now)
    for window, key, _, _ in WINDOWS:
        if cap[key] and seen[window] >= cap[key]:
            _hold(c, settings, bot, window, seen[window], cap[key], now)
            return True
    return False


def _declared(raw):
    import json

    try:
        value = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _hold(c, settings, bot, window, runs, budget, now):
    from . import bot_stops

    name = bot_stops.name_of(c, bot)
    task_id = bot_stops.raise_item(
        c,
        settings,
        bot,
        f"{name} stopped: {runs} runs in the last {window}",
        f"{_sentence(name, runs, window)}\n\nIts runaway guard is {budget} runs per {window}. If those runs were needed, "
        f"press Release here, or raise its limit in Limits. Everything queued for it is kept and starts after "
        f"the release.",
    )
    holds.put(
        c,
        holds.RUNAWAY,
        "bot",
        bot,
        actor=H.TICO_ACTOR,
        reason=_sentence(name, runs, window),
        details={"window": window, "runs": runs, "budget": budget},
        upkeep_task_id=task_id,
    )
    H.event(
        c, H.TICO_ACTOR, "bot.budget_held", bot, {"window": window, "runs": runs, "budget": budget, "task": task_id}
    )
    H.hook(
        c,
        "bot.held",
        bot,
        lambda: {"bot": bot, "reason": "budget", "window": window, "runs": runs, "budget": budget, "task": task_id},
        H.TICO_ACTOR,
        revision=now,
    )
    # One notice each to Agent Ops and Health when the guard trips (CONTRACT §1 run guard); the hold itself is the same.
    words = (
        f"{name} is held: {runs} runs in the last {window} against a budget of {budget}. It takes no new turns "
        "until a person releases it."
    )
    for slug in ("botops", "health-monitor"):
        if H.bot(c, slug):
            H.say(c, H.TICO_ACTOR, H.bot_actor(slug), words, kind="notice", refs={"held": bot})


def _sentence(name, runs, window):
    return (
        f"Tico stopped {name}: {runs} runs in the last {window}. This looks like a runaway loop, not normal work. "
        "Check its last runs, then release it or raise its budget."
    )


def words(c, bot):
    """What every page says about a budget hold: the sentence written with it."""
    return get(c, bot).get("reason") or ""


def release(c, actor, bot, how=None, *, hold_id=None):
    """Lift the hold; the count starts over from now. `how` is "raised" for a budget raised above the count, else a
    person's (or a bot's, Agent Ops') release. When `hold_id` is passed, only releases if the currently open runaway
    hold matches `hold_id` so a stale UI click never releases a newer incident. Answers whether the bot was held."""
    if hold_id is not None:
        current = holds.get(c, holds.RUNAWAY, "bot", bot)
        if not current or str(current["id"]) != str(hold_id):
            return False
    ended = holds.release(
        c,
        holds.RUNAWAY,
        "bot",
        bot,
        actor=actor,
        how=how or ("botops" if str(actor).startswith("bot:") else "person"),
    )
    if not ended:
        return False
    state = _shape(ended)
    from . import bot_stops

    bot_stops.close_item(c, state.get("task_id"), "Released.")
    H.event(c, actor, "bot.budget_released", bot, {"window": state.get("window"), "runs": state.get("runs")})
    H.hook(
        c, "bot.released", bot, lambda: {"bot": bot, "reason": "budget", "released_by": actor}, actor, revision=H.now()
    )
    return True


# ---------------------------------------------------------------------------------------------------- the settings
def view(c, bot, config):
    """The bot's budget as the API and the tools show it: in force, its own, the team's, the runs so far and the holds."""
    from . import run_failures

    declared = _declared(config["config"])
    state, failing = get(c, bot), run_failures.get(c, bot)
    now = H.now()
    return {
        "bot": bot,
        **limits(c, declared, bot=bot),
        "own": own_for_bot(c, bot, declared),
        "team": team(c),
        "runs": counts(c, bot, now),
        "held": (
            {
                "window": state["window"],
                "runs": state["runs"],
                "budget": state["budget"],
                "since": state["held_at"],
                "words": words(c, bot),
            }
            if state.get("held_at")
            else None
        ),
        "run_hold": (
            {
                "fails": failing["streak"],
                "error_class": failing["details"].get("error_class"),
                "since": failing["details"].get("held_at"),
                "next_try": failing["probe_at"],
                "words": run_failures.words(c, bot),
            }
            if run_failures.is_held(failing)
            else None
        ),
        "revision": config["revision"],
    }


def set_bot(admin, c, who, bot, body, undo_change_id=None):
    """Set the bot's own budget (SettingsAdmin's pattern: manager check, revision check, audit row, undo)."""
    admin._manager(c, who, bot, agent_ops=True)
    config = admin._config(c, bot)
    if config["revision"] != body.expected_revision:
        raise Problem("version_conflict", "Bot configuration changed; refresh before saving", 409)
    from .store import encode

    declared = _declared(config["config"])
    before = own_for_bot(c, bot, declared)
    after = {key: (getattr(body, key) if key in body.model_fields_set else before[key]) for key in KEYS}
    for key in KEYS:
        win = _KEY_TO_WINDOW[key]
        if after[key] is None:
            declared.pop(key, None)
            RL.clear_override(c, scope(bot), RUNAWAY_ACTION, win, actor=who.actor)
        else:
            declared[key] = after[key]
            RL.set_override(c, scope(bot), RUNAWAY_ACTION, win, int(after[key]), who.actor)
    BS.write(c, bot, declared)
    c.execute("UPDATE bot_config SET revision=revision+1 WHERE bot=?", (bot,))
    admin.record(c, who.actor, bot, "turn_budget", before, after)
    if undo_change_id:
        c.execute(
            "UPDATE settings_changes SET undone_by=?,undone_at=? WHERE id=? AND undone_at IS NULL",
            (who.actor, H.now(), undo_change_id),
        )
    H.event(c, who.actor, "bot.turn_budget_changed", bot, {"before": before, "after": after})
    freed = _release_if_room(c, who.actor, bot, declared)
    return {**view(c, bot, {"config": encode(declared), "revision": config["revision"] + 1}), "released": freed}


def _release_if_room(c, actor, bot, declared):
    """A budget raised above the runs that held the bot (or turned off) lets it go: the person has answered the hold."""
    state = get(c, bot)
    if not state.get("held_at"):
        return False
    cap = limits(c, declared, bot=bot)[next(key for window, key, _, _ in WINDOWS if window == state["window"])]
    runs = counts(c, bot)[state["window"]]
    return release(c, actor, bot, "raised") if not cap or runs < cap else False


def set_team(c, actor, body):
    """Save the team defaults (owner and admins; the route checks) into `limit_overrides`. Answers defaults in force."""
    from .repositories import metadata, save_metadata

    stored = metadata(c, TEAM_KEY)
    before = team(c)
    for key in KEYS:
        if key in body.model_fields_set:
            win = _KEY_TO_WINDOW[key]
            val = getattr(body, key)
            if val is None:
                stored.pop(key, None)
                RL.clear_override(c, "company", RUNAWAY_ACTION, win, actor=actor)
            else:
                stored[key] = val
                RL.set_override(c, "company", RUNAWAY_ACTION, win, int(val), actor)
    save_metadata(c, TEAM_KEY, stored)
    after = team(c)
    freed = []
    if after != before:
        H.event(c, actor, "settings.turn_budgets", "team", {"before": before, "after": after})
        # A held bot that follows the team's budget is let go when the new one leaves it room, as its own would.
        for row in c.execute(
            f"SELECT h.holdable_id AS bot, {BS.CONFIG} AS config FROM holds h JOIN bot_config bc ON bc.bot=h.holdable_id "
            f"{BS.JOIN} WHERE h.kind='runaway' AND h.holdable_type='bot' AND h.released_at IS NULL"
        ).fetchall():
            if _release_if_room(c, actor, row["bot"], _declared(row["config"])):
                freed.append(row["bot"])
    return {**after, "defaults": DEFAULTS, "released": freed}


# ---------------------------------------------------------------------------------------------------- the routes
def check_release(c, auth, settings_admin, who, bot):
    """Raise unless `who` may release `bot` (POST /api/v2/bots/{bot}/release): they see it, and manage it or are Agent
    Ops. The task page asks the same (bot_stops.stopped_on) before it offers Release."""
    auth.domain(who)
    if not H.bot(c, bot):
        raise Problem("not_found", "Bot not found", 404)
    auth.require_see(c, who, bot)
    settings_admin._manager(c, who, bot, agent_ops=True)


@dataclass(frozen=True)
class Services:
    settings_admin: "SettingsAdmin"  # create_app's SettingsAdmin: who manages a bot, and its settings


def wire(app: Any, *, settings_admin: "SettingsAdmin") -> None:
    app.state.turn_budgets_services = Services(settings_admin=settings_admin)


def _services(request: Request) -> Services:
    return request.app.state.turn_budgets_services


def _seeing(auth, c, who, bot):
    auth.domain(who)
    if not H.bot(c, bot):
        raise Problem("not_found", "Bot not found", 404)
    auth.require_see(c, who, bot)


def _admin_only(auth, who, what):
    auth.domain(who)
    if not auth.bot_admin(who):
        raise Problem("forbidden", "Only an owner or an admin " + what, 403)


router = api_routing.router()


@router.get(
    "/api/v2/bots/{bot}/budget",
    **api_v2(
        "Bots",
        "getBotBudget",
        "A bot's run budget (runs per hour and per day), the team default, its runs so far and any hold; for the people who manage it",
        "BotBudgetState",
    ),
)
def bot_budget(request: Request, bot: str, deps: Injected):
    """A bot's run budget: in force, its own and the team's, its runs so far and any hold. For the people who
    manage it."""
    store = deps.store
    auth = deps.auth
    settings_admin = _services(request).settings_admin
    who = request.state.identity
    with store.read() as c:
        bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
        _seeing(auth, c, who, bot)
        settings_admin._manager(c, who, bot, agent_ops=True)
        return view(c, bot, settings_admin._config(c, bot))


@router.post(
    "/api/v2/bots/{bot}/budget",
    **api_v2(
        "Bots",
        "setBotBudget",
        "Set the bot's own runs per hour and per day: null follows the team, 0 is no limit; raising it above the runs that held the bot releases it",
        "BotBudgetState",
    ),
)
def bot_budget_set(request: Request, bot: str, body: BotBudget, deps: Injected):
    """Set the bot's own runs per hour and per day; null follows the team, 0 is no limit. Raising it above the
    runs that held the bot releases it."""
    auth = deps.auth
    mutate = deps.mutate
    settings_admin = _services(request).settings_admin
    who = request.state.identity

    def work(c):
        nonlocal bot
        bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
        _seeing(auth, c, who, bot)
        return set_bot(settings_admin, c, who, bot, body)

    return mutate(request, body, work)


@router.post(
    "/api/v2/bots/{bot}/release",
    **api_v2(
        "Bots",
        "releaseBot",
        "Release a bot Tico stopped for failed runs or too many runs, or for queued runs it could not start; its queued work starts again",
        "BotReleased",
    ),
)
def bot_release(request: Request, bot: str, body: ReleaseBot, deps: Injected):
    """Release a bot Tico stopped, for failed runs or for too many runs. Its queued work starts again."""
    auth = deps.auth
    mutate = deps.mutate
    settings_admin = _services(request).settings_admin
    who = request.state.identity

    def work(c):
        nonlocal bot
        bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
        check_release(c, auth, settings_admin, who, bot)
        from . import bot_stops

        return {"bot": bot, "released": bot_stops.release(c, who.actor, bot)}

    return mutate(request, body, work)


@router.get(
    "/api/v2/settings/turn-budgets",
    **api_v2(
        "Bots",
        "getTeamBudgets",
        "The team default runs per hour and per day for bots with no budget of their own (owner and admins)",
        "TeamBudgetState",
    ),
)
def team_budgets(request: Request, deps: Injected):
    """The team defaults for each bot's runs per hour and per day."""
    store = deps.store
    _admin_only(deps.auth, request.state.identity, "sees the team's run budgets")
    with store.read() as c:
        return {**team(c), "defaults": DEFAULTS}


@router.post(
    "/api/v2/settings/turn-budgets",
    **api_v2(
        "Bots",
        "setTeamBudgets",
        "Set the team default runs per hour and per day; 0 is no limit (owner and admins)",
        "TeamBudgetState",
    ),
)
def team_budgets_set(request: Request, body: TeamBudgets, deps: Injected):
    """Set the team defaults; bots with no budget of their own follow them. 0 is no limit."""
    auth = deps.auth
    mutate = deps.mutate
    if not body.model_fields_set & set(KEYS):
        raise Problem("validation", "Give turns_per_hour or turns_per_day", 422)

    def permitted(c):
        auth.sync_access(c)
        who = request.state.identity
        current = auth.identity_for_actor(c, who.actor) if who.role in ("owner", "human") and not who.support else who
        _admin_only(auth, current, "changes the team's run budgets")

    return mutate(request, body, lambda c: set_team(c, request.state.identity.actor, body), check=permitted)
