"""Computer tools: restart a computer's runner, which release each computer runs, this installation's own update, the
shared Tico Cloud machine and the company's AI subscriptions. Each is a `tico` command and an MCP tool of the same name
(`tico computer restart` is `tico_computer_restart`), registered into the one table like any other module listed in
clients/commands/__init__.py. UPKEEP is their command lines as specs (clients/cli_spec.py).

A computer is the machine (a Mac, a server, a cloud machine); its runner is the Tico software on it. Every tool composes
the ordinary routes with the caller's own token (backend/computers_routes.py, backend/cloud_machines.py,
backend/model_subscriptions.py, the system/update routes). Pure stdlib, like hubtools.
"""

import argparse
from urllib.parse import quote

from clients.cli_spec import Arg, Command, Group
from clients.tico import APIError

from clients.commands._registry import TOOLS, tool
from clients.commands._requester import PEOPLE, REQUESTER, _as_person
from clients.commands._schemas import _key, _s

_FIRST = len(TOOLS)  # the tools below are TOOLS[_FIRST:]

# As in clients/commands/connections.py. Nothing is imported from it at load: either module may be imported first.
ADMINS = REQUESTER
OWNER_ONLY = PEOPLE


def _bots(api):
    rows = api.get("bots", fields="id,slug")  # only the slugs: the bots' activity is not read
    return rows.get("bots", []) if isinstance(rows, dict) else rows or []


def _path(value):
    return quote(str(value), safe="")


# ----------------------------------------------------------------------------- computers and their runners
# A computer is the machine (a Mac, a server, a cloud machine); its runner is the Tico software on it. Renaming one,
# Inbox only, Takes member bots, Turns at once and Revoke are Settings controls: tico settings set computer.label ...
def _computers(api):
    return (api.get("computers") or {}).get("computers") or []


def _computer(rows, wanted):
    """One computer by id or label, as tico computer list names it."""
    wanted = str(wanted or "").strip()
    match = [r for r in rows if r.get("id") == wanted] or [
        r for r in rows if str(r.get("label") or "").strip().lower() == wanted.lower()
    ]
    if not match:
        raise APIError("not_found", f"No computer named {wanted!r}; tico computer list names them", 404)
    if len(match) > 1:
        raise APIError("ambiguous", f"More than one computer is called {wanted!r}; use its id", 409)
    return match[0]


@tool(
    "tico_computer_restart",
    "Restart a computer's runner on the latest code (the Owner, an admin, or the person whose computer it is): it "
    "restarts once no turn is running there, and gives running turns a few minutes to finish before they are paused and "
    "queued to continue. `interrupt` stops them now: their work goes back in the queue, except a run that may already "
    "have merged, sent or paid something, which is held for review. Use it when a stuck turn holds the computer. "
    "Example: tico computer restart 'Shared cloud machine'",
    {
        "computer": _s("The computer's label or id (tico computer list)"),
        "interrupt": {"type": "boolean", "description": "Stop the running turns now instead of waiting for them"},
    },
    required=("computer",),
    writes=True,
)
def computer_restart(api, args):
    person = _as_person(api)
    row = _computer(_computers(person), args["computer"])
    body = {"interrupt": True} if args.get("interrupt") else {}
    done = person.post(f"computers/{_path(row['id'])}/restart", body, key=_key(args))
    return {
        "computer": row.get("label"),
        "id": row["id"],
        **done,
        "detail": "Its running turns stop and its runner restarts on the latest code"
        if body
        else "Its runner restarts on the latest code once no turn is running"
        + (" (a turn is running now)" if done.get("running") else ""),
    }


# How each computer's runner starts (backend/runner_versions.py STARTS); a server from before it says nothing: not reported.
STARTS = {
    "old_package": "Starts through the old runner package",
    "runner_support": "Starts through runner_support",
    "not_reported": "Not reported",
}


def _starts(update):
    found = update.get("starts")
    return found if found in STARTS else "not_reported"


@tool(
    "tico_computer_versions",
    "Which Tico release this server runs and, for each computer, the release and runner version it runs and whether "
    "it is current, updating, behind or failed (with the error), and whether it starts through the old runner package, "
    "through runner_support or has not reported it. The server's own update state is the Owner's. "
    "Example: tico computer versions",
    {},
)
def computer_versions(api, args):
    person = _as_person(api)
    rows, starts = [], {key: 0 for key in STARTS}
    for r in _computers(person):
        update = r.get("update") if isinstance(r.get("update"), dict) else {}
        starts[_starts(update)] += 1
        line = {
            "computer": r.get("label"),
            "id": r.get("id"),
            "online": bool(r.get("online")),
            "release": r.get("release"),
            "runner_version": r.get("version"),
            "state": update.get("state") or "unknown",
            "wanted": update.get("wanted_release") or update.get("target") or r.get("wanted"),
            "starts": STARTS[_starts(update)],
        }
        if update.get("error"):
            line["error"] = update["error"]
        rows.append(line)
    try:
        server = person.get("system/update")
    except APIError as exc:
        if exc.status != 403:
            raise
        server = None
    states = {}
    for line in rows:
        states[line["state"]] = states.get(line["state"], 0) + 1
    words = ", ".join(f"{n} {s}" for s, n in sorted(states.items())) or "no computers"
    return {
        "summary": (f"Server {server.get('running')} ({server.get('state')}); " if server else "")
        + f"computers: {words}. Starts through the old runner package: {starts['old_package']}; "
        f"through runner_support: {starts['runner_support']}; not reported: {starts['not_reported']}.",
        # runner/ is deleted: an old_package cloud machine cannot boot again (backend/runner_versions.py STARTS).
        "starts": starts,
        "server": {k: server.get(k) for k in ("running", "state", "from", "to", "message", "previous") if k in server}
        if server
        else None,
        "computers": rows,
    }


@tool(
    "tico_upgrade_status",
    "This installation's update (the Owner): the release it runs, an update in progress (state, from, to, message), "
    "the last releases it ran and how its computers stand against it. Example: tico upgrade status",
    {},
)
def upgrade_status(api, args):
    return api.get("system/update")


@tool(
    "tico_upgrade_check",
    "Ask now whether a newer Tico release is out (the Owner): current, latest, available (false with `held` when this "
    "server may not move to it) and `managed` when Tico updates this server from outside (Tico Cloud). "
    "Example: tico upgrade check",
    {},
    writes=True,
)
def upgrade_check(api, args):
    return api.post("system/update/check", {}, key=_key(args))


@tool(
    "tico_upgrade_start",
    "Update this installation to a release (the Owner, self-hosted): the server restarts on it and running turns resume "
    "after. Follow it with tico upgrade status. Example: tico upgrade start 0.6.0",
    {"version": _s("The release to move to, e.g. 0.6.0 (tico upgrade check names the latest)", maxLength=64)},
    required=("version",),
    writes=True,
)
def upgrade_start(api, args):
    return api.post("system/update", {"version": str(args["version"]).strip()}, key=_key(args))


# ----------------------------------------------------------------------------- Tico Cloud machines
def _not_cloud():
    return {
        "offered": False,
        "detail": "Cloud machines are for Tico Cloud companies; this one runs on its own computers",
    }


def _plural(n, word):
    return f"{n} {word if n == 1 else word + 's'}"


def pool_line(pool):
    """The shared cloud compute in one line, as Settings heads it: "Cloud compute · Automatic — healthy · 3 bots
    working · 2 Bases, 1 overflow running" (overflow only while some runs)."""
    mode = "Automatic" if pool.get("mode") == "auto" else f"Fixed {pool.get('count')}"
    health = "healthy" if pool.get("health") == "healthy" else pool.get("problem") or "needs a look"
    running = _plural(pool.get("count") or 0, "Base")
    if pool.get("overflow_running"):
        running += f", {pool['overflow_running']} overflow running"
    return f"Cloud compute · {mode} — {health} · {_plural(pool.get('working_bots') or 0, 'bot')} working · {running}"


PROVIDERS = ("boat", "agent37", "aws")


def cluster_shown(cluster):
    """The compute providers new cloud machines are made on, from GET cloud-machines `cluster`: the line, the default
    and the enabled ones, and each other one HQ offers but nobody enabled."""
    rows = cluster.get("providers") or []
    label = {p["id"]: p.get("label") or p["id"] for p in rows}
    default = cluster.get("default_provider")
    on = [p for p in rows if p.get("enabled")]
    boxes = cluster.get("sandboxes") or {}
    line = f"Providers · {', '.join(label[p['id']] for p in on)} · default {label.get(default, default)}"
    if boxes.get("total"):
        name = label.get(boxes.get("provider"), boxes.get("provider"))
        line += f" · {name} sandboxes: {boxes.get('awake') or 0} awake, {boxes.get('asleep') or 0} asleep"
    return {
        "summary": line,
        "default_provider": default,
        "providers": [
            {k: p.get(k) for k in ("id", "label", "enabled", "available", "runtime", "size", "machines") if k in p}
            for p in rows
            if p.get("enabled") or p.get("available")
        ],
        "routing": cluster.get("routing") or {},
        "sandboxes": boxes,
    }


@tool(
    "tico_cloud_show",
    "The default Pool's Tico machines: a one-line `summary` of the shared cloud compute (Automatic or Fixed N, "
    "healthy or what needs a look, bots working, Bases and overflow running), the shared machine's size, state, Always "
    "on, Pause after, Grow storage, this month's cost and starts, the computer it is and the bots set to run there, its "
    "`pool` (each Base's state, free disk and bots, the overflow running and the last change of the count and why); the "
    "`cluster` (the compute providers, Boat, Agent37 and AWS: which are enabled, the default new machines are made on, and "
    "the one-bot sandboxes awake and asleep); the sizes on offer with their price, and the caps. Example: tico cloud show",
    {},
)
def cloud_show(api, args):
    person = _as_person(api)
    seen = person.get("cloud-machines")
    if not seen.get("offered"):
        return _not_cloud()
    shared = dict(seen.get("shared") or {})
    if shared:
        slugs = {b.get("id"): b.get("slug") for b in _bots(person)}
        shared["bots"] = [slugs.get(b, b) for b in shared.get("bots") or []]
        if shared.get("runner_id"):
            try:
                shared["computer"] = _computer(_computers(person), shared["runner_id"]).get("label")
            except APIError:
                pass
    pool, cluster = shared.get("pool"), seen.get("cluster")
    return {
        "offered": True,
        **({"summary": pool_line(pool)} if pool else {}),
        "shared": shared or None,
        **({"cluster": cluster_shown(cluster)} if cluster else {}),
        "sizes": [
            {
                k: s.get(k)
                for k in ("name", "cpu", "memory_gb", "disk_gb", "usd_per_hour", "start_usd", "recommended", "note")
                if k in s
            }
            for s in seen.get("sizes") or []
        ],
        "caps": seen.get("caps") or {},
    }


@tool(
    "tico_cloud_set",
    "Change the default Pool's Tico machines (the Owner or an admin; it spends the company's credit): their `size` (a running "
    "machine restarts at it once its turns finish), `always_on`, `pause_minutes` (5 to 1440 idle minutes before it "
    "pauses), `grow_storage`, and how many shared Bases the company runs: `bases` auto (the default: Tico adds a Base "
    "when they are full or busy every day and removes one after a quiet week, never below `min`) or a fixed 0 to 8 (a new "
    "bot goes on the one with the most room and least load; fewer moves idle bots off the highest and deletes it once "
    "empty). Left out: unchanged. "
    "Large is the size Tico recommends: XLarge costs about as much as three Large machines, so for more room add a "
    "Base or give busy bots their own Large machine; setting XLarge works and the answer's `note` says why it is not "
    "recommended. Also where new machines are made: `enable_provider` and `disable_provider` (boat, agent37 or aws), and "
    "`default_provider`, which must be enabled (the same call may enable it). No machine that exists moves. "
    "Example: tico cloud set --size large --pause-minutes 60",
    {
        "size": _s("small, default, large (recommended at most) or xlarge (tico cloud show lists them)"),
        "always_on": {"type": "boolean", "description": "Keep it running when idle"},
        "pause_minutes": {
            "type": "integer",
            "minimum": 5,
            "maximum": 1440,
            "description": "Idle minutes before it pauses, 5-1440",
        },
        "grow_storage": {"type": "boolean", "description": "Move to the next size with more disk when nearly full"},
        "bases": {
            "type": ["integer", "string"],
            "minimum": 0,
            "maximum": 8,
            "description": "auto (Tico chooses), or a fixed number of shared Bases, 0-8",
        },
        "min": {
            "type": "integer",
            "minimum": 0,
            "maximum": 8,
            "description": "The fewest shared Bases Tico keeps on auto, 0-8",
        },
        "default_provider": {
            "type": "string",
            "enum": list(PROVIDERS),
            "description": "The compute provider new cloud machines are made on",
        },
        "enable_provider": {
            "type": "string",
            "enum": list(PROVIDERS),
            "description": "Let new cloud machines be made on this provider",
        },
        "disable_provider": {
            "type": "string",
            "enum": list(PROVIDERS),
            "description": "Make no new cloud machine on this provider; the ones it has keep running",
        },
    },
    writes=True,
)
def cloud_set(api, args):
    body = {k: args[k] for k in ("size", "always_on", "pause_minutes", "grow_storage") if args.get(k) is not None}
    bases = args.get("bases")
    if isinstance(bases, str) and bases.strip().lower() == "auto":
        body["bases_mode"] = "auto"
    elif bases is not None:
        try:
            body["bases"] = int(bases)
        except ValueError:
            raise ValueError(f"--bases takes auto or a number from 0 to 8, not {bases!r}") from None
    if args.get("min") is not None:
        body["bases_min"] = args["min"]
    on, off = args.get("enable_provider"), args.get("disable_provider")
    if on and on == off:
        raise ValueError(f"--enable-provider and --disable-provider both name {on}")
    cluster = {
        **({"default_provider": args["default_provider"]} if args.get("default_provider") else {}),
        **({"providers": {p: {"enabled": p == on} for p in (on, off) if p}} if on or off else {}),
    }
    if not body and not cluster:
        raise ValueError(
            "Name something to change: --size, --always-on/--no-always-on, --pause-minutes, --grow-storage, --bases, "
            "--min, --default-provider, --enable-provider or --disable-provider"
        )
    person = _as_person(api)
    # Two routes, so the answer holds both. The providers go first: they can refuse, and then nothing has changed.
    answer = person.post("cloud-machines/cluster", cluster, key=_key(args, ":cluster")) if cluster else {}
    return {**answer, **person.post("cloud-machines/shared", body, key=_key(args))} if body else answer


@tool(
    "tico_cloud_replace",
    "Delete the shared cloud machine and its disk to replace a broken one (the Owner or an admin): the next work makes "
    "a new one with the same size and settings. `confirm` must be its computer's exact name. "
    "Example: tico cloud replace --confirm 'Shared cloud machine'",
    {"confirm": _s("The shared machine's computer name, exactly (tico cloud show)")},
    required=("confirm",),
    writes=True,
)
def cloud_replace(api, args):
    person = _as_person(api)
    seen = person.get("cloud-machines")
    if not seen.get("offered"):
        return _not_cloud()
    runner = (seen.get("shared") or {}).get("runner_id")
    if not runner:
        return {"replaced": False, "detail": "There is no shared cloud machine now; the next work makes one"}
    try:
        name = _computer(_computers(person), runner).get("label") or runner
    except APIError:
        name = runner
    if args["confirm"] != name:
        raise APIError(
            "confirmation_required", f"To replace it, confirm its exact name: --confirm '{name}'; nothing changed", 409
        )
    return {"replaced": True, **(person.call("DELETE", "cloud-machines/shared", None, key=_key(args)) or {})}


# ----------------------------------------------------------------------------- subscriptions
@tool(
    "tico_subscription_list",
    "Plans and API keys in the team's provider pools. Add or replace your own in Settings > Providers, "
    "and assign one under Paid by on an agent. Example: tico subscription list",
    {},
)
def subscription_list(api, args):
    return _as_person(api).get("model-subscriptions")


@tool(
    "tico_subscription_show",
    "Read an agent's Paid by per AI tool. Example: tico subscription show ops",
    {"bot": _s("Agent slug or id")},
    required=("bot",),
)
def subscription_show(api, args):
    return _as_person(api).get(f"bots/{_path(args['bot'])}/subscriptions")


@tool(
    "tico_subscription_set",
    "Change an agent's Paid by for one AI tool. Example: tico subscription set ops claude pool ana",
    {
        "bot": _s("Agent slug or id"),
        "runtime": _s("AI tool", enum=["claude", "codex", "antigravity"]),
        "kind": _s("Paid by choice", enum=["pool", "plan", "key", "unset"]),
        "target": _s("Pool owner's person id, plan id or key id. Omit for unset."),
    },
    required=("bot", "runtime", "kind"),
    writes=True,
)
def subscription_set(api, args):
    kind, target = args["kind"], args.get("target")
    if bool(target) == (kind == "unset"):
        raise APIError("validation", "Supply the person or provider id for Paid by, or omit it for unset", 422)
    pick = None if kind == "unset" else {"kind": kind, ("person" if kind == "pool" else "subscription_id"): target}
    return _as_person(api).call(
        "PUT", f"bots/{_path(args['bot'])}/subscriptions", {"subscriptions": {args["runtime"]: pick}}, key=_key(args)
    )


@tool(
    "tico_subscription_exit",
    "Read a person's plan exit and the computers they may select. Example: tico subscription exit ana",
    {"person": _s("The plan owner's person id"), "after": _s("Cursor from the previous page of computers")},
    required=("person",),
)
def subscription_exit(api, args):
    path = f"model-subscriptions/plan-exits/{_path(args['person'])}"
    return _as_person(api).get(path, **({"after": args["after"]} if args.get("after") else {}))


@tool(
    "tico_subscription_set_exit",
    "Change a person's plan exit as the pool owner or an admin. Example: tico subscription set-exit ana <computer-id>",
    {"person": _s("The plan owner's person id"), "computer": _s("Computer id from tico subscription exit")},
    required=("person", "computer"),
    writes=True,
)
def subscription_set_exit(api, args):
    return _as_person(api).call(
        "PUT",
        f"model-subscriptions/plan-exits/{_path(args['person'])}",
        {"runner_id": args["computer"]},
        key=_key(args),
    )


# ----------------------------------------------------------------------------- registration
MINE = TOOLS[_FIRST:]
AUDIENCE = {
    **{t["name"]: ADMINS for t in MINE},
    **{
        name: OWNER_ONLY
        for name in (
            "tico_upgrade_status",
            "tico_upgrade_check",
            "tico_upgrade_start",
            "tico_subscription_list",
            "tico_subscription_show",
            "tico_subscription_set",
            "tico_subscription_exit",
            "tico_subscription_set_exit",
        )
    },
}


# ----------------------------------------------------------------------------- the `tico` commands
# `tico computer restart` and `versions` are in COMPUTER (clients/commands/computers.py).
UPKEEP = (
    Group("upgrade", "update this installation to a newer Tico release (the Owner)"),
    Command("upgrade status", "the release this server runs and any update in progress", example="tico upgrade status"),
    Command("upgrade check", "ask now whether a newer release is out", example="tico upgrade check"),
    Command(
        "upgrade start",
        "update to a release, self-hosted; running turns resume after",
        example="tico upgrade start 0.6.0",
    ),
    Group("cloud", "the default Pool's Tico machines"),
    Command(
        "cloud show",
        "the shared cloud compute in a line, its Bases and overflow, the compute providers, the sizes on offer and the "
        "caps",
        example="tico cloud show",
    ),
    Command(
        "cloud set",
        "change the shared machines' size, Always on, Pause after, Grow storage, how many Bases, or the compute "
        "providers (the Owner or an admin)",
        args=(
            Arg("pause_minutes", metavar="N"),
            Arg("bases", metavar="auto|N", type=str),
            Arg("min", metavar="N"),
            Arg("default_provider", "--default-provider"),
            Arg("enable_provider", "--enable-provider"),
            Arg("disable_provider", "--disable-provider"),
            Arg("always_on", action=argparse.BooleanOptionalAction, default=None),
            Arg("grow_storage", action=argparse.BooleanOptionalAction, default=None),
        ),
        example="tico cloud set --size large --pause-minutes 60",
    ),
    Command(
        "cloud replace",
        "delete the shared machine and its disk; the next work makes a new one (the Owner or an admin)",
        args=(Arg("confirm", "--confirm", metavar="NAME"),),
        example="tico cloud replace --confirm 'Shared cloud machine'",
    ),
    Group("subscription", "the company's AI subscriptions"),
    Command(
        "subscription list",
        "list the team's plans and API keys",
        example="tico subscription list",
    ),
    Command("subscription exit", "read a person's plan exit", example="tico subscription exit ana"),
    Command(
        "subscription set-exit",
        "change a person's plan exit",
        example="tico subscription set-exit ana <computer-id>",
    ),
    Command("subscription show", "read an agent's Paid by", example="tico subscription show ops"),
    Command(
        "subscription set",
        "change Paid by for one AI tool",
        args=(Arg("target", positional=True, nargs="?"),),
        example="tico subscription set ops claude pool ana",
    ),
)
