"""A subtask a bot runs on another model: `tico task child --check-model <runtime>[:<model>] --role review|check`.

The subtask stays the bot's own. Its turns run on the named runtime and model, in a session of their own, and
read only the subtask's room. Only the runtime, model, harness and effort change: the bot's repository, tools,
isolation and credentials are its own, so a check never runs with more than the bot has. When the bot finishes
it, the parent's owner is woken on the parent with how it ended (task_engine._ended)."""

from . import hubdb as H
from . import providers
from .harnesses import runtime_of
from .readiness import SIGNED_OUT, can_run
from . import bot_settings as BS

ROLES = ("review", "check")


class CheckModelError(ValueError):
    def __init__(self, code, detail):
        super().__init__(detail)
        self.code = code


def parse(spec, models=None):
    """(runtime, model) from `<runtime>[:<model>]`; a bare model id (of `models`, the company's table) names its own
    runtime."""
    models = providers.MODEL_BY_ID if models is None else models
    text = str(spec or "").strip()
    if not text:
        raise CheckModelError("check_model", "Name the check model as <runtime> or <runtime>:<model>")
    runtime, _, model = text.partition(":")
    runtime, model = runtime.strip(), model.strip()
    if not model and runtime in models and runtime not in providers.PROVIDER_BY_RUNTIME:
        return "", runtime
    return runtime, model


AUTO = "auto"


def authors_of(c, settings, task_id, reviewer=None):
    """The model makers who wrote a task's work: every maker on its runs so far (usage_records.ran_on, so a fallback
    counts as well as the bot's own model), and the provider its owner is set to run on. A run still going has no usage
    yet and adds nothing. Empty when none is known (a person's task with no runs).

    `reviewer` is the bot reviewing that work (a `--role review` check). When another bot has runs on the task too, the
    work is that bot's: the reviewer's own runs, and its own model when it owns the task in a review stage, read the
    work rather than wrote it, so they are no authorship. Else a GPT reviewer of Claude-built work would rule out both
    makers and skip the company's check model. A reviewer alone on the task reviews its own work: its runs count."""
    from .shared_bots import follow
    from .usage_records import ran_on

    task = H.task_untagged(c, task_id) if task_id else None
    if not task:
        return set()
    rows = c.execute("SELECT id,bot_id FROM attempts WHERE task_id=?", (task_id,)).fetchall()
    besides = H.actor_id(reviewer) if reviewer else None
    if besides and not any(row["bot_id"] != besides for row in rows):
        besides = None  # nobody else worked on it: the reviewer's own work
    turns = [row["id"] for row in rows if row["bot_id"] != besides]
    makers = {s["family"] for made in ran_on(c, turns).values() for s in made["segments"] if s["family"]}
    if H.is_bot(task["owner_id"]) and not (besides and H.actor_id(task["owner_id"]) == besides):
        row = BS.one(c, H.actor_id(task["owner_id"]))
        config = follow(c, H.actor_id(task["owner_id"]), H._json(row["config"], {}) or {}) if row else {}
        makers.add(providers.author_provider(providers.bot_choice(c, settings, config)[1]))
    return makers - {""}


def _auto(c, settings, bot, authors):
    """The company's check model for work by `authors` (providers.check_order): the first from a provider none of
    them is, that this bot's computer does not refuse. Another provider is a preference, not a condition: with none
    that can run, the first of the authors' own providers that can, and the third value says so."""
    record = providers.load(c, settings)
    models = providers.accepted(c)
    order = providers.check_order(record, models)
    refused = []
    for row in [r for r in order if r["maker"] not in authors] + [r for r in order if r["maker"] in authors]:
        model = models[row["model"]]
        harnesses = tuple(model.get("harnesses") or (row["runtime"],))
        harness = next((h for h in harnesses if runtime_of(h) == row["runtime"]), harnesses[0])
        can = can_run(c, bot, row["runtime"], harness=harness, model=row["model"])
        if can.get("can_run") is False:
            refused.append(can.get("problem") or row["runtime"])
            continue
        if row["maker"] not in authors:
            return row["runtime"], row["model"], ""
        names = sorted(providers.PROVIDER_BY_ID[p]["label"] for p in authors if p in providers.PROVIDER_BY_ID)
        return (
            row["runtime"],
            row["model"],
            (f"no provider other than {' or '.join(names) or 'the author'} can run it, so it runs on the author's own"),
        )
    raise CheckModelError(
        "runner_not_ready" if refused else "check_model",
        "No check model can run"
        + (
            ": " + "; ".join(refused[:3])
            if refused
            else ": enable an AI provider in Settings > Providers, or name one with --check-model"
        ),
    )


def choose(c, settings, bot, spec, role, authors=()):
    """The check model a subtask of `bot` may name, or CheckModelError. The company must have the provider
    on (Settings > Computers), the model must be current, and the bot's computer must not report that
    runtime signed out. `auto` takes the company's check model for work by `authors`, from another provider when one
    can run it and from theirs when none can; then `note` on the result says so for the task's history."""
    if role not in ROLES:
        raise CheckModelError("role", "Choose --role review or --role check")
    record = providers.load(c, settings)
    models = providers.accepted(c)
    note = ""
    if str(spec or "").strip() == AUTO:
        runtime, model, note = _auto(c, settings, bot, set(authors))
        skipped = "; ".join(f"skipped {entry}: {why}" for entry, why in providers.skipped_check_models(record, models))
        note = "; ".join(part for part in (skipped, note) if part)
    else:
        runtime, model = parse(spec, models)
    try:
        runtime, model = providers.complete_choice(record["enabled"], runtime, model, models=models)
    except providers.ProviderError as exc:
        raise CheckModelError("check_model", str(exc).replace("default model", "check model")) from None
    if not runtime:
        raise CheckModelError("check_model", "Enable an AI provider in Settings before naming a check model")
    if providers.gateway_check_refused(record, model, models):
        raise CheckModelError(
            "check_model",
            f"{model} runs on the Tico AI Gateway, and this company's models choice keeps reviews and checks on "
            "subscriptions: name a subscription model, or add it to the check models",
        )
    row = models.get(model) or {}
    effort = str(row.get("default_effort") or "")
    harnesses = tuple(row.get("harnesses") or (runtime,))
    harness = next((h for h in harnesses if runtime_of(h) == runtime), harnesses[0])
    can = can_run(c, bot, runtime, harness=harness, model=model)
    if can.get("can_run") is False:
        raise CheckModelError("runner_not_ready", can.get("problem") or f"{runtime} cannot run on this bot's computer")
    return {
        "runtime": runtime,
        "model": model,
        "harness": harness,
        "effort": effort,
        "role": role,
        **({"note": note} if note else {}),
    }


def record(c, actor, task_id, check, parent_id=None, request=""):
    """Save the subtask's check model. A review keeps, in its history, the commit of each PR its request asks it to
    read (task_requirements.requested_commits), which the Review stage's gate matches. A request that names no commit
    binds none: the gate never infers one from the PR's head at filing, which may already be newer."""
    c.execute(
        "INSERT INTO task_check_models(task_id,runtime,model,harness,effort,role,created_by,created_at) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (task_id, check["runtime"], check["model"], check["harness"], check["effort"], check["role"], actor, H.now()),
    )
    H._task_event(
        c,
        task_id,
        actor,
        "check_model",
        None,
        f"{check['runtime']}:{check['model']}",
        check["role"] + (f"; {check['note']}" if check.get("note") else ""),
        data=_requested(c, check, parent_id, request),
    )


def _requested(c, check, parent_id, request):
    """{"requested": {pr_ref: commit}} for a review whose request names commits, else None."""
    from .item_sources import github as F
    from .task_requirements import requested_commits

    if check["role"] != "review":
        return None
    refs = list(F.heads(c, parent_id)) if parent_id else []
    named = requested_commits(request, refs)
    return {"requested": named} if named else None


def prime(c, pairs):
    """Seed H.check_model's read for these (task id, bot) pairs that have no check model, one query for all: most
    queued work is no check subtask, and Health asks for every queued job (execution.prime_job_checks). A pair with
    one is left to its own read, which returns exactly the columns check_model selects."""
    from .read_cache import cache, prime as seed

    pairs = {(tid, bot) for tid, bot in pairs if tid and bot}
    if cache(c) is None or not pairs or not H._has_table(c, "task_check_models"):
        return
    have = set()
    for part in H.chunks(sorted({tid for tid, _ in pairs})):
        have.update(
            (row[0], row[1])
            for row in c.execute(
                "SELECT m.task_id,m.created_by FROM task_check_models m JOIN tasks t ON t.id=m.task_id "
                f"WHERE m.task_id IN ({','.join('?' * len(part))}) AND t.owner_id=m.created_by",
                part,
            )
        )
    seed(
        c,
        H.CHECK_MODEL_SQL,
        {(tid, "bot:" + bot, "bot:" + bot): None for tid, bot in pairs if (tid, "bot:" + bot) not in have},
    )


def of(c, task_id, bot, *, loads=None):
    """The check model `bot`'s turns on the task run on, or None: only the bot that filed the check, while it owns it.
    While its first model would run on the default login that move_on found out of quota, and that login still is, the
    next check model it moved to. A bot moved to another computer, or given a subscription for that tool, tries its
    first model again."""
    first = H.check_model(c, task_id, bot)
    if first and _retired(first):
        return None  # saved on a CLI Tico no longer runs: the bot's own model runs it
    from .agent_subscriptions import loaded_picks
    from .repositories import metadata

    moved = (
        metadata(c, "check-moved:" + task_id) if first and first["runtime"] not in loaded_picks(c, bot, loads) else None
    )
    if (
        moved
        and not _retired(moved)
        and _default_login(c, bot, first, moved["runner_id"])
        and _out_of_quota(c, moved["runner_id"], first["runtime"])
        and not _gateway_refused(c, moved)
    ):
        return _current({k: moved[k] for k in ("runtime", "model", "harness", "effort", "role")})
    if first and _gateway_refused(c, first):
        return None  # saved before the company's choice stopped Gateway checks: the bot's own model runs it
    return _current(first)


def _retired(check):
    """A check saved on a runtime or model since retired (providers.retired_default: Muse Code, the Gemini CLI, Grok
    Build, Cursor, Copilot): no computer starts that CLI any more, so the check is not pinned to it."""
    return providers.retired_default(check.get("runtime"), check.get("model"))


def _current(check):
    """A check saved on a retired id (`mercury-3`) with the id it is now (gateway_tiers.new_id), so the turn's config,
    its claim and its run notes all name the model that runs."""
    return {**check, "model": providers.gateway_tiers.new_id(check["model"])} if check else check


def _gateway_refused(c, check):
    """A check saved on a Gateway model the company's choice no longer allows (providers.gateway_check_refused):
    filed or moved there before the choice changed. Only a Gateway model reads the company's record."""
    return providers.gateway_model(check.get("model")) and providers.gateway_check_refused(
        providers.load(c), check["model"]
    )


def _default_login(c, bot, check, runner_id):
    """Whether `bot`'s turns on `check` run on `runner_id`'s default login: every bot assigned to that computer does."""
    row = c.execute("SELECT runner_id FROM assignments WHERE bot=?", (bot,)).fetchone()
    return bool(row) and row[0] == runner_id


def _out_of_quota(c, runner_id, runtime, settings=None):
    """Whether Health's default_login_limited marks `runner_id`'s default `runtime` login out of quota: a turn there
    completing, or the provider's reset passing, ends it (maintenance_health.out_of_quota_logins)."""
    from .maintenance_health import out_of_quota_logins

    return any(x["runner_id"] == runner_id and x["runtime"] == runtime for x in out_of_quota_logins(c, settings))


def move_on(c, settings, bot, task_id, check, runner_id):
    """When a usage limit stops a check on `runner_id`'s default login that Health already marks out of quota, the
    next check model it runs on from its next turn, or None (no next model: the check keeps its hold). The next is the
    first in the company's check order that is not the limited model, not on another login out of quota there, and
    that this bot's computer can run, from a provider other than the work's authors' when one qualifies. It goes back to its first model once
    that model's login is not out of quota any more (of)."""
    from .maintenance_health import out_of_quota_logins
    from .repositories import save_metadata
    from .task_relations import parent_of

    first = H.check_model(c, task_id, bot)
    out = {x["runtime"] for x in out_of_quota_logins(c, settings) if x["runner_id"] == runner_id}
    if not first or check["runtime"] not in out or not _default_login(c, bot, check, runner_id):
        return None
    authors = authors_of(c, settings, parent_of(c, task_id), bot if first["role"] == "review" else None)
    order = providers.check_order(providers.load(c, settings), providers.accepted(c))
    for row in [r for r in order if r["maker"] not in authors] + [r for r in order if r["maker"] in authors]:
        if row["model"] == check["model"] or row["runtime"] in out:
            continue
        try:
            nxt = choose(c, settings, bot, f"{row['runtime']}:{row['model']}", first["role"])
        except CheckModelError:
            continue
        save_metadata(c, "check-moved:" + task_id, {**nxt, "runner_id": runner_id})
        H._task_event(
            c,
            task_id,
            H.TICO_ACTOR,
            "check_model",
            f"{check['runtime']}:{check['model']}",
            f"{nxt['runtime']}:{nxt['model']}",
            f"the computer's default {check['runtime']} login is out "
            f"of quota; back to {first['runtime']}:{first['model']} once it works again",
        )
        return nxt
    return None


def handed(c, attempt_id, task_id, check):
    """Remember that the claim handed this attempt out on the check's model, for its completion."""
    from .repositories import save_metadata

    save_metadata(c, "check-attempt:" + attempt_id, {"task_id": task_id, **dict(check)})


def handed_out(c, attempt_id):
    """(task id, check) the claim handed this attempt out on, or (None, None); forgotten once read."""
    from .repositories import metadata

    found = metadata(c, "check-attempt:" + attempt_id)
    if not found:
        return None, None
    c.execute("DELETE FROM registry_metadata WHERE key=?", ("check-attempt:" + attempt_id,))
    return found.pop("task_id"), found


def signed_out(readiness, check):
    """Whether the computer reports the check's own runtime signed out, which `runs_here` refuses it for."""
    return not runs_here(readiness, check) and not providers.gateway_model(check["model"])


def prime_records(c, task_ids):
    """Seed what `of` and `held` read of these checks (the model each moved to, its limit), one query for all."""
    from .read_cache import prime_metadata

    for part in H.chunks(sorted(set(task_ids))):
        prime_metadata(c, [key + tid for tid in part for key in ("check-moved:", "check-limited:")])


def hold(c, task_id, runtime, until):
    """A usage limit on the check's model holds that check alone until `until`; the bot's own work goes on."""
    from .repositories import save_metadata

    save_metadata(c, "check-limited:" + task_id, {"runtime": runtime, "until": until})


def held(c, task_id):
    """Whether a usage limit on the check's model still holds the check."""
    from .repositories import metadata

    return bool(task_id) and str(metadata(c, "check-limited:" + task_id).get("until") or "") > H.now()


def dropped(c, task_id):
    """Whether a check a usage limit has held has left the board (done, closed or declined): its queued turn is let go
    (Execution.hold_unrunnable) instead of retrying after every reset and running once on a finished task."""
    from .repositories import metadata

    if not task_id or not metadata(c, "check-limited:" + task_id):
        return False
    row = c.execute("SELECT status FROM tasks WHERE id=?", (task_id,)).fetchone()
    return bool(row) and row[0] not in H.ACTIVE_STATUSES


def apply(config, check):
    """The bot's config for a turn on its check subtask: the check's runtime and model, no fallback to another
    provider (a check that ran elsewhere would not be the check asked for), and a session of the subtask's own."""
    if not check:
        return config
    out = {k: v for k, v in config.items() if k not in ("fallback_models",)}
    out.update(
        runtime=check["runtime"],
        model=check["model"],
        harness=check["harness"],
        fallback={"off": True},
        session="task",
        subtask_session="own",
    )
    if check["effort"]:
        out["reasoning_effort"] = check["effort"]
    else:
        out.pop("reasoning_effort", None)
    return out


def runs_here(readiness, check):
    """Gateway checks need an installed runtime. Other checks use the reported sign-in.
    A runtime the computer has yet to report is left for the turn to prepare."""
    state = (readiness.get("runtimes") or {}).get(check["runtime"]) if check else None
    if not isinstance(state, dict):
        return True
    if providers.gateway_model(check["model"]):
        return state.get("installed") is True
    return str(state.get("authenticated") or "unknown") not in SIGNED_OUT


def review_default(c, settings, owner, parent_id):
    """(check, why not) for a subtask whose owner bot is set to review on the company's check model
    (`review_model: check`) and whose parent is someone else's work. The check is None when that does not apply, or
    when the author is unknown or no check model can run it; then `why not` says so for the task's history, and
    the bot works on its own model, as before, rather than the review being refused."""
    from .shared_bots import follow

    parent = H.task_untagged(c, parent_id) if parent_id else None
    if not parent or not H.is_bot(owner) or parent["owner_id"] == owner:
        return None, None
    row = BS.one(c, H.actor_id(owner))
    config = follow(c, H.actor_id(owner), H._json(row["config"], {}) or {}) if row else {}
    if config.get("review_model") != "check":
        return None, None
    authors = authors_of(c, settings, parent_id, owner)
    if not authors:
        return None, "review_model: check, but the parent's author is unknown, so this runs on the bot's own model"
    try:
        return choose(c, settings, H.actor_id(owner), AUTO, "review", authors), None
    except CheckModelError as exc:
        return None, f"review_model: check, but {exc}; this runs on the bot's own model"
