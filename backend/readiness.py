"""Can this bot run this runtime on this computer: the one check behind a model change, a move and Health.

    can_run(c, bot, runtime, runner=None, harness="", model="") -> dict
    own_harness(c, bot, runtime) -> str       the bot's own harness for `runtime`, to pass as `harness`
    agents(c, settings, readable) -> list     every active agent's verdict in short (GET /api/v2/health/agents)

`runner` is a computer id (default: the computer the bot is on). The answer is judged from that computer's last
heartbeat **for this bot** and its Paid by selection for the tool. With Paid by unset, the check uses the bot's
API-key Credential for harnesses that take one (`api_keys = "bot"`: pi), the computer's own sign-in, or
the Gateway where configured.

    can_run      True, False, or None when nothing says (offline, an older computer, not checked yet, not applicable)
    applicable   False for a bot an external agent runs (Hermes, OpenClaw, Grok Bot): no computer check applies
    problem      one plain sentence when can_run is not True
    warning      an API-key computer login bills separately from a subscription; can_run stays True
    fix, link    what the person does and where (a relative `#/...` link), only when can_run is False or the bot has no
                 computer
    computer     {"id", "label"} or None; online
    reported     whether the bot's own readiness row already reflects this runtime (and model): after the next heartbeat
    bot_ready, bot_problems   that row's verdict, which describes the previous runtime until `reported` is true

Callers refuse only on can_run False; None never blocks.
"""

from clients import harness_manifests as manifests

from . import model_subscriptions, models_preset, providers, read_cache, runner_online
from .harnesses import EXTERNAL_HARNESSES, bot_key, harness_caps, resolve_harness, runtime_of
from .store import H
from . import bot_settings as BS

SIGNED_OUT = ("missing", "failed", "rejected")


CONFIG_SQL = BS.ONE_SQL
# One computer's row, and the row of the computer a bot is on: read through read_cache, so a page that judges the same
# bot for many harnesses and moves (backend/health.py runtime_choice) reads each once per snapshot, not once per check.
RUNNER_SQL = "SELECT id,label,last_seen_at,revoked_at,readiness,capabilities FROM runners_with_state WHERE id=?"
PLACED_SQL = (
    "SELECT r.id,r.label,r.last_seen_at,r.revoked_at,r.readiness,r.capabilities FROM assignments a "
    "JOIN runners_with_state r ON r.id=a.runner_id WHERE a.bot=?"
)
HELD_SQL = (
    "SELECT id,env FROM credentials WHERE ciphertext IS NOT NULL AND env!='' AND (tool_id IS NULL OR tool_id NOT IN "
    "(SELECT id FROM tools WHERE delivery='proxy'))"
)
# A stored key whose tool goes through the proxy: a run gets a proxy token under its name, which signs no model in.
PROXIED_SQL = (
    "SELECT k.id,k.tool_id FROM credentials k JOIN tools t ON t.id=k.tool_id "
    "WHERE k.ciphertext IS NOT NULL AND t.delivery='proxy' AND k.env=?"
)


def prime_runners(c, ids):
    """RUNNER_SQL for many computers in one read per 500 (read_cache.prime), so each can_run check on one of them
    reads none of them again. Outside a snapshot nothing is kept."""
    from .read_cache import cache, prime

    if cache(c) is None:
        return
    ids = sorted(set(ids))
    for part in H.chunks(ids):
        found = {
            r["id"]: r
            for r in c.execute(
                "SELECT id,label,last_seen_at,revoked_at,readiness,capabilities FROM runners_with_state "
                f"WHERE id IN ({','.join('?' * len(part))})",
                part,
            )
        }
        prime(c, RUNNER_SQL, {(rid,): found.get(rid) for rid in part})


def prime_placed(c, bots):
    """PLACED_SQL for many bots in one read per 500 (read_cache.prime): the computer each bot is on."""
    from .read_cache import cache, prime, projected

    if cache(c) is None:
        return
    cols = ("id", "label", "last_seen_at", "revoked_at", "readiness", "capabilities")
    for part in H.chunks(sorted(set(bots))):
        found = {
            r["bot"]: projected(r, cols)
            for r in c.execute(
                "SELECT a.bot,r.id,r.label,r.last_seen_at,r.revoked_at,r.readiness,r.capabilities FROM assignments a "
                f"JOIN runners_with_state r ON r.id=a.runner_id WHERE a.bot IN ({','.join('?' * len(part))})",
                part,
            )
        }
        prime(c, PLACED_SQL, {(bot,): found.get(bot) for bot in part})


def _config(c, bot):
    from .read_cache import one

    row = one(c, CONFIG_SQL, (bot,))
    return H._json(row["config"], {}) or {} if row else {}


def computer_login(readiness, runtime):
    """The physical default's report, never a dormant subscription's aggregate verdict."""
    state = (readiness.get("runtimes") or {}).get(runtime) or {}
    profile = (state.get("profiles") or {}).get(readiness.get("computer_profile") or "") or {}
    # Account/key metadata lives on the runtime row; per-home rows carry only the sign-in check.
    return {**state, **profile}


def local_sign_ins(ready):
    """Exclude a legacy shared key while the runner clears its cached copy."""
    if not isinstance(ready, dict):
        return ready
    runtimes = ready.get("runtimes") or {}
    shared = {
        runtime: {**state, "authenticated": "missing"}
        for runtime, state in runtimes.items()
        if (state.get("key") or {}).get("source") == "shared"
    }
    return {**ready, "runtimes": {**runtimes, **shared}} if shared else ready


def api_key_login(state):
    """Whether a runtime's login is an API key rather than a plan: the account the runner read says so, or it reports a
    key. An account the runner has not read yet is not known to be a key."""
    return (
        (state.get("account") or {}).get("kind") == "api_key"
        or bool(state.get("key"))
        or "api key" in str(state.get("detail") or "").lower()
    )


def login_warning(readiness, runtime, harness=""):
    """An API login has separate billing; a missing plan reading says nothing about its API credit."""
    caps = harness_caps(harness, runtime)
    if not caps.get("subscription_profiles") or caps.get("api_keys") != "computer":
        return ""
    state = computer_login(readiness, runtime)
    if state.get("authenticated") != "ready":
        return ""
    if api_key_login(state):
        return (
            "This computer uses an API key, not a subscription allowance. API credit is not checked here. "
            "Check the provider's API billing, or switch this computer to the intended subscription "
            "in Settings > Computers before running its bots."
        )
    return ""


def own_harness(c, bot, runtime):
    """The bot's own harness when it runs `runtime`, else '': what a check of the runtime the bot already runs passes
    as `harness`, the way the model picker passes the harness it offers."""
    harness = resolve_harness(_config(c, bot), runtime)
    return harness if runtime and runtime_of(harness) == runtime else ""


def _held_back(c, bot, found):
    """can_run's yes for `bot`, checked against its computer's own report on it, as the claim does (execution_claims):
    what to change in it when the computer cannot start the bot's turns ({} when it can). can_run answers for a model
    the bot may move to, so it leaves out what that report says of the bot as it is set now."""
    label = found["computer"]["label"] or "its computer"
    if not found["reported"]:
        return {"can_run": None, "problem": f"{label} has not reported on this agent as it is set now"}
    if found["bot_ready"]:
        return {}
    from . import agent_subscriptions

    row = read_cache.one(c, PLACED_SQL, (bot,))
    report = read_cache.readiness(c, row["id"], row["readiness"])["bots"][bot]
    if (
        report.get("repository_present") is True
        and report.get("configuration_valid") is True
        and agent_subscriptions.loaded_picks(c, bot)
    ):
        return {}  # The plan chosen for it signs each turn in, so only its checkout and its settings hold it.
    return {
        "can_run": False,
        "problem": "; ".join(map(str, found["bot_problems"])) or f"{label} says it is not ready",
        "fix": f"See the agent's Computer tab, and check that {label} can reach its repository",
    }


def agents(c, settings, readable):
    """Whether each active agent `readable` allows has something to run on, for `tico-setup doctor`: can_run on the
    runtime and model it is set to, and its computer's report that it can start there. An agent with no provider to run
    on cannot run; one an external agent runs is left out, as no computer check applies to it."""
    record, out = providers.load(c, settings), []
    for row in c.execute("SELECT id,display_name,slug FROM bots WHERE state='active' ORDER BY slug").fetchall():
        bot = row["id"]
        if not readable(bot):
            continue
        config = _config(c, bot)
        runtime, model = providers.bot_choice(c, settings, config, record)
        found = can_run(c, bot, runtime, harness=own_harness(c, bot, runtime), model=model)
        if not found["applicable"]:
            continue
        if not runtime and found["computer"]:
            found |= {
                "can_run": False,
                "problem": "No AI provider is chosen yet",
                "fix": "Connect one in Settings > Providers",
            }
        elif found["can_run"] is True:
            found |= _held_back(c, bot, found)
        out.append(
            {
                "bot": bot,
                "name": row["display_name"] or row["slug"],
                "can_run": found["can_run"],
                "online": bool(found.get("online")),
                "computer": (found["computer"] or {}).get("label"),
                "problem": found.get("problem") or "",
                "fix": found.get("fix") or "",
            }
        )
    return out


def _held(c, bot):
    """The variable names of the stored Credentials granted to `bot` whose own value its computer is handed: never one
    of a proxied tool, whose runs get a proxy token under the name."""
    from .credentials import granted

    held = granted(c, "bot:" + bot)
    return {r["env"] for r in read_cache.rows(c, HELD_SQL) if r["id"] in held}


def can_run(c, bot, runtime, runner=None, harness="", model="", *, manages=False, loads=None):
    config = _config(c, bot)
    if resolve_harness({**config, **({"harness": harness} if harness else {})}, runtime or None) in EXTERNAL_HARNESSES:
        return {
            "can_run": None,
            "applicable": False,
            "computer": None,
            "runtime": runtime,
            "problem": "An external agent runs this bot outside Tico, so no computer check applies",
        }
    if runner:
        row = read_cache.one(c, RUNNER_SQL, (runner,))
    else:
        row = read_cache.one(c, PLACED_SQL, (bot,))
    if not row or row["revoked_at"]:
        return {
            "can_run": None,
            "applicable": True,
            "computer": None,
            "runtime": runtime,
            "problem": "The bot is not on a computer",
            "fix": "Put it on a computer from its More tab",
            "link": "#/bot/" + bot + "/more",
        }
    label = row["label"] or "its computer"
    online = runner_online.is_online(row["last_seen_at"])
    readiness = read_cache.readiness(c, row["id"], row["readiness"])
    detail = readiness.get("bots", {}).get(bot)
    detail = models_preset.as_served(c, bot, readiness, detail) if isinstance(detail, dict) else {}
    out = {
        "applicable": True,
        "computer": {"id": row["id"], "label": row["label"]},
        "online": online,
        "runtime": runtime,
        "bot_ready": detail.get("ready") is True,
        "bot_problems": list(detail.get("problems") or [])[:5],
        "reported": (
            str(detail.get("runtime") or "") == str(runtime or "")
            and (not model or str(detail.get("model") or "") == str(model))
        ),
    }
    state = (readiness.get("runtimes") or {}).get(runtime) or {}

    def verdict(can, problem="", fix="", link="#/settings", sign_in=False):
        out.update(can_run=can)
        if sign_in:
            out["sign_in"] = True  # The model has no working sign-in on this computer.
        if can is not True:
            out["problem"] = problem
        if can is False:
            out.update(fix=fix, link=link)
        return out

    if not online:
        return verdict(None, label + " is offline, so it has not checked " + str(runtime))
    from .subscriptions import login_upgrade

    if problem := login_upgrade(row, readiness, bot=bot):
        return verdict(False, problem, "Update the runner in Settings > Computers")
    if readiness.get("schema_version") != 1 or harness_caps(harness, runtime).get("readiness") is False:
        return verdict(None, label + " does not report its AI tools; update it to check")
    if not state.get("installed"):
        # A computer installs a bot's harness when the bot is put there (runner-rs/src/harness_tools.rs), so a harness it
        # can install is no reason to refuse the move or the model: it says so while it installs.
        tool = next(
            (
                t
                for t in (readiness.get("harnesses") or {}).values()
                if isinstance(t, dict) and t.get("runtime") == runtime
            ),
            None,
        )
        if tool and tool.get("state") == "failed":
            return verdict(
                False,
                (tool.get("name") or str(runtime))
                + " could not be installed on "
                + label
                + (": " + str(tool["detail"])[:200] if tool.get("detail") else ""),
                "Check " + label + " in Settings > Computers, or choose a model it already runs",
            )
        # One the runner does not install (no [install] method) waits for the operator, not an install.
        own = manifests.get(runtime)
        if tool and (own is None or own["installable"] or tool.get("state") in ("queued", "installing")):
            return verdict(None, (tool.get("name") or str(runtime)) + " is installing on " + label)
        return verdict(
            False,
            str(runtime) + " is not installed on " + label,
            "Install " + str(runtime) + " on " + label + ", or choose a model it already runs",
        )
    from . import agent_subscriptions

    payer_model = model or (config.get("model") if config.get("runtime") == runtime else "")
    if (
        payment := agent_subscriptions.for_runner(
            c, row, bot, {**config, "runtime": runtime, "model": payer_model}, loads=loads, enforce_live_limit=False
        )
    ) is not None:
        if payment.subscription:
            return verdict(True)
        out["bot_problems"] = [payment.reason]
        if payment.until:
            out["until"] = payment.until.isoformat()
        if payment.update:
            return verdict(False, payment.reason, payment.reason, "#/computers/" + row["id"])
        return verdict(
            False, payment.reason, "Check the provider or change Paid by on this agent", "#/settings/providers"
        )

    # A Tico model is signed in by the company's Tico AI Gateway connection, which its run is handed; no grant of its own.
    from . import gateway_connection

    if gateway_connection.is_tico(model or config.get("model")):
        if not gateway_connection.connected(c):
            return verdict(
                False,
                "The Tico AI Gateway is not connected",
                "Save the gateway key in Settings > Providers",
                "#/settings",
            )
        # Only a computer that says it runs bots as their own user, or a cloud machine's trust group, runs a Tico turn
        # (runner-rs/src/gateway_relay.rs, models_preset.runs_gateway); the claim holds the work anywhere else
        # (execution.claim_refusal). One that says it does not (a Mac, a server without Tico's Docker runner) is
        # refused plainly, and an older runner that does not say is asked to update.
        if models_preset.runs_gateway(readiness):
            return verdict(True)
        if readiness.get("isolated") is False:
            return verdict(
                False,
                label + " can't run Tico Gateway work (it needs Tico's Docker runner)",
                "Sign in to Claude or ChatGPT in Settings > Providers, or add a Docker runner",
                "#/settings",
            )
        return verdict(
            False,
            label + " hasn't said it can run Tico Gateway work",
            "Update its runner in Settings > Computers",
            "#/settings",
        )
    # A harness whose key each bot holds (`api_keys = "bot"`): the bot's own grant is its sign-in.
    own = harness or config.get("harness") or runtime
    name = bot_key({**config, "harness": own if runtime_of(own) == runtime else runtime}, runtime)
    if name:
        if name not in _held(c, bot):
            from .credentials import granted

            held = granted(c, "bot:" + bot)
            proxied = next((r["tool_id"] for r in read_cache.rows(c, PROXIED_SQL, (name,)) if r["id"] in held), "")
            if proxied:
                return verdict(
                    False,
                    f"This bot's {name} goes through Tico's proxy, and its model needs the key itself",
                    f"Run `tico tool edit {proxied} --delivery computer`, or add the tool again in Library > Apps",
                )
            return verdict(
                False,
                "This bot has no " + name + " Credential",
                "Give the bot the " + name + " Credential in Library > Apps",
                "#/tools/keys?show=credentials",
            )
        return verdict(True)
    # Every bot runs each tool on its computer's one login for it: a bot has no sign-in of its own.
    shared = computer_login(local_sign_ins(readiness), runtime)
    signed = str(shared.get("authenticated") or "unknown")
    if signed == "ready":
        if warning := login_warning(readiness, runtime, harness):
            out["warning"] = warning
        return verdict(True)
    key_caps = harness_caps(own if runtime_of(own) == runtime else runtime, runtime)
    if (
        signed != "rejected"
        and key_caps.get("api_key_in_turn")
        and (set(key_caps.get("api_key_env") or ()) - providers.MODEL_KEY_NAMES) & _held(c, bot)
    ):
        # A granted per-turn key does not depend on the computer's subscription login.
        return verdict(True)
    if signed in SIGNED_OUT and (
        line := models_preset.gateway_line(
            c, bot, readiness, config={"runtime": runtime, "model": model or config.get("model")}
        )
    ):
        # Its turns run on the Gateway until it is signed in (backend/models_preset.py): say so, never "login required".
        out["gateway"] = line
        return verdict(True)
    if signed in SIGNED_OUT:
        problem = shared.get("detail") or (str(runtime) + " is not signed in on " + label)
        if plan := model_subscriptions.company_plan(c, runtime):
            return verdict(
                False,
                problem,
                f"Choose a {plan} under Paid by on the agent, or sign in from its Computer tab",
                "#/settings/providers",
                sign_in=True,
            )
        return verdict(
            False,
            problem,
            f"Sign in {runtime} on {label} from the agent’s Computer tab, or choose a model it already runs",
            sign_in=True,
        )
    return verdict(None, label + " has not checked the " + str(runtime) + " sign-in yet")


def absolute(answer, base=""):
    """`answer` with a relative `#/...` link made absolute under the team's address, when it has one."""
    link = (answer or {}).get("link") or ""
    if base and link.startswith("#/"):
        return {**answer, "link": base.rstrip("/") + "/" + link}
    return answer
