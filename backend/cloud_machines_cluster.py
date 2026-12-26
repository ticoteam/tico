# pyright: strict
"""Which compute provider makes each cloud machine: the company's cluster policy (`policy`, registry_metadata
CLUSTER_KEY), the provider and runtime a machine has or gets next (`placed`, `wanted`), and the cluster as people see
and change it (`view`, `change`).

Boat is the provider every company starts with, and the only one while the policy is absent: nothing is written to a
row and HQ is asked exactly as before. Another provider makes machines only while the policy enables it and HQ lists
it, so an HQ that does not know the choice is never asked for a machine it would make on Boat instead. Overflow
computers are always Boat's. A live machine keeps its provider whatever the policy says later.

Reaches cloud_machines through `_CM()` when it runs, as cloud_machines_views does."""

import json
from typing import Any

CLUSTER_KEY = "cloud-compute-cluster"
BOAT, AGENT37, AWS = "boat", "agent37", "aws"
LABELS = {BOAT: "Boat", AGENT37: "Agent37", AWS: "AWS"}
RUNTIMES = {BOAT: ("vm",), AGENT37: ("gvisor", "vm"), AWS: ("vm",)}
POOLS = (BOAT, AWS)  # the providers a shared Base can be on: many bots on one VM with a disk of its own
AUTO = "auto"  # a bot's choice: the company's default
# Bots that build, run Docker or render need a VM; under a sandbox default they stay on the pool.
HEAVY_TEMPLATES = ("video-owner",)
HEAVY_DEPARTMENTS = ("engineering",)


def _CM() -> Any:
    from . import cloud_machines

    return cloud_machines


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _metadata(c: Any, key: str) -> dict[str, Any]:
    from .read_cache import metadata

    found = metadata(c, key)
    try:
        return _dict(json.loads(found[0])) if found else {}
    except (ValueError, TypeError):
        return {}


# ----------------------------------------------------------------------------- what HQ offers
def parse_providers(value: Any) -> list[dict[str, Any]]:
    """HQ's `providers`, field by field: the ones this server knows, each {id, enabled, runtimes, sizes} and `max_cpu`,
    the most CPUs the company may use there, when HQ says one. Anything else (an older HQ sends none) is left out."""
    CM = _CM()
    out: dict[str, dict[str, Any]] = {}
    rows: list[Any] = value if isinstance(value, list) else []
    for row in rows:
        found = _dict(row)
        pid = found.get("id")
        if not isinstance(pid, str) or pid not in LABELS or pid in out:
            continue
        listed: list[Any] = found["sizes"] if isinstance(found.get("sizes"), list) else []
        sizes: list[dict[str, Any]] = []
        for size in listed[:20]:
            try:
                sizes.append(CM.parse_size(size))
            except ValueError:
                continue
        runtimes: list[Any] = found["runtimes"] if isinstance(found.get("runtimes"), list) else []
        out[pid] = {
            "id": pid,
            "enabled": found.get("enabled") is True,
            "runtimes": [r for r in RUNTIMES[pid] if r in runtimes],
            "sizes": sizes,
            **({"max_cpu": most} if type(most := found.get("max_cpu")) is int and most > 0 else {}),
        }
    return list(out.values())


def max_cpu(c: Any, provider: str) -> int | None:
    """The most CPUs the company may use on `provider`, or None when HQ lists only the company's own ceiling."""
    rows: list[Any] = _metadata(c, _CM().SIZES_KEY).get("providers") or []
    most = next((row.get("max_cpu") for row in rows if row.get("id") == provider), None)
    return most if type(most) is int else None


def offers(c: Any) -> dict[str, dict[str, Any]]:
    """{provider: what HQ lists of it} for the providers besides Boat that HQ can make a machine on now."""
    rows: list[Any] = _metadata(c, _CM().SIZES_KEY).get("providers") or []
    return {
        row["id"]: row
        for row in rows
        if row.get("id") in LABELS and row["id"] != BOAT and row.get("enabled") and row["runtimes"] and row["sizes"]
    }


# ----------------------------------------------------------------------------- the policy
def policy(c: Any) -> dict[str, Any]:
    """The company's choice: `default_provider`, each provider's `enabled` (and the runtime and size its new machines
    get), and `routing`: `docker_or_heavy_provider` for the shared Bases and the bots that need a VM while the default
    is the sandbox provider. Read field by field: an absent or unreadable one is the default, Boat alone. Boat's count,
    mode and size of Bases are not here but the Bases' own (`bases_policy`)."""
    stored = _metadata(c, CLUSTER_KEY)
    providers: dict[str, dict[str, Any]] = {
        BOAT: {"enabled": True},
        AGENT37: {"enabled": False, "runtime": "gvisor", "size": "small"},
        AWS: {"enabled": False, "runtime": "vm", "size": "aws-large"},
    }
    chosen = _dict(stored.get("providers"))
    for pid in (AGENT37, AWS):
        found = _dict(chosen.get(pid))
        providers[pid]["enabled"] = found.get("enabled") is True
        if found.get("runtime") in RUNTIMES[pid]:
            providers[pid]["runtime"] = found["runtime"]
        size = found.get("size")
        if isinstance(size, str) and 0 < len(size) <= 20:
            providers[pid]["size"] = size
    default, heavy = stored.get("default_provider"), _dict(stored.get("routing")).get("docker_or_heavy_provider")
    return {
        "default_provider": default
        if isinstance(default, str) and default in LABELS and providers[default]["enabled"]
        else BOAT,
        "providers": providers,
        "routing": {
            "docker_or_heavy_provider": heavy if heavy in POOLS and providers[heavy]["enabled"] else BOAT,
            "default_sandbox_provider": AGENT37,
        },
    }


def usable(c: Any, provider: Any, chosen: Any = None) -> bool:
    """Whether a new machine can be made on `provider` now: enabled here and offered by HQ."""
    return provider == BOAT or bool(
        provider in LABELS and (chosen or policy(c))["providers"][provider]["enabled"] and provider in offers(c)
    )


def heavy(c: Any, bot: Any) -> bool:
    """Whether a bot's work needs a VM (builds, Docker, renders): an engineering bot by the team chart, or one made
    from a HEAVY_TEMPLATES template."""
    from . import bot_settings, general_manager

    template = bot_settings.read(c, bot).get("template")
    chart: Any = general_manager.Chart(c)
    return template in HEAVY_TEMPLATES or chart.of(_CM().H.bot_actor(bot)) in HEAVY_DEPARTMENTS


def sandboxed(c: Any, bot: Any) -> bool:
    """Whether a bot nobody placed gets a sandbox of its own: the default provider makes one per bot, and this bot's
    work fits one."""
    return policy(c)["default_provider"] == AGENT37 and usable(c, AGENT37) and not heavy(c, bot)


# ----------------------------------------------------------------------------- a machine's provider
def live(current: Any) -> bool:
    """Whether row `current` has a machine, or asked for one HQ may still make: it keeps that machine's provider."""
    return bool(
        current and (current["machine_id"] and current["state"] not in _CM().DEAD or current["create_asked_at"])
    )


def _runtime(provider: str, chosen: Any, said: Any = None) -> str:
    return said if said in RUNTIMES[provider] else chosen["providers"][provider].get("runtime") or RUNTIMES[provider][0]


def wanted(c: Any, key: Any, current: Any = None) -> tuple[str, str]:
    """(provider, runtime) of the next machine made for row `key`: a bot's own choice, else the company's default; the
    shared Bases, and heavy bots, on the pool provider while the default is the sandbox one. One that cannot make a
    machine now gives way to Boat."""
    CM, chosen = _CM(), policy(c)
    if CM.burst_key(key):
        return BOAT, "vm"
    shared = CM.shared_key(key)
    own = None if shared or not current else current["provider"]
    if own and usable(c, own, chosen):
        return own, _runtime(own, chosen, current["runtime"])
    picked = chosen["default_provider"]
    if picked == AGENT37 and (shared or heavy(c, key)):
        picked = chosen["routing"]["docker_or_heavy_provider"]
    if not usable(c, picked, chosen):
        picked = BOAT
    return picked, _runtime(picked, chosen)


def placed(c: Any, key: Any, current: Any) -> tuple[str, str]:
    """(provider, runtime) of the machine row `key` has (Boat when the row names none: it was made there), else of the
    next one made for it."""
    if live(current):
        provider = current["provider"] if current["provider"] in LABELS else BOAT
        said = current["runtime"]
        return provider, said if said in RUNTIMES[provider] else RUNTIMES[provider][-1]
    return wanted(c, key, current)


def sizes(c: Any, provider: Any) -> list[dict[str, Any]]:
    """The sizes HQ lists for `provider`, or [] before it has said."""
    return _CM().sizes(c) if provider == BOAT else (offers(c).get(provider) or {}).get("sizes") or []


def size_for(c: Any, provider: str) -> str:
    """The size a new machine on `provider` gets when nobody chose one: the policy's, else HQ's first it can start."""
    said = policy(c)["providers"][provider].get("size") or "default"
    offered = sizes(c, provider)
    if not offered or any(s["name"] == said and s.get("available") is not False for s in offered):
        return said
    return next((s["name"] for s in offered if s.get("available") is not False), said)


def prepare(c: Any, current: Any) -> tuple[dict[str, Any], dict[str, str]]:
    """Fix where the machine about to be made for row `current` goes, under the create's write lock: (the row as it is
    now, what HQ is told). Another provider than Boat is written on the row with a size it has, so the machine keeps
    both whatever the policy says later. A Boat row is left as it is and HQ told nothing, as before providers."""
    CM = _CM()
    key = current["bot"]
    provider, runtime = wanted(c, key, current)
    had = current["provider"] or BOAT
    fields: dict[str, Any] = {}
    if provider != had:
        default = CM.BURST_SIZE if CM.shared_key(key) else "default"
        fields["size"] = default if provider == BOAT else size_for(c, provider)
    elif provider != BOAT and current["size"] not in {s["name"] for s in sizes(c, provider)}:
        fields["size"] = size_for(c, provider)
    if provider != BOAT:
        fields.update(provider=provider, runtime=runtime)
    elif had != BOAT:
        fields.update(provider=None, runtime=None)
    fields = {name: value for name, value in fields.items() if current[name] != value}
    if fields:
        if "size" in fields:
            fields.update(grow_refused_size=None, grow_blocked_until=None, grow_note="")
        CM.save(c, key, **fields)
    return {**current, **fields}, {} if provider == BOAT else {"provider": provider, "runtime": runtime}


def choice(c: Any, bot: Any, current: Any, provider: Any, runtime: Any, placement: Any) -> dict[str, Any]:
    """A person's provider and runtime for a bot's own machine, as row fields ({} for no change). `auto` goes back to
    the company's default. A provider that makes a sandbox or a machine per bot puts the bot on its own; one with a
    live machine elsewhere is refused, since a machine does not move between providers with its disk."""
    Problem = _CM().Problem
    if provider is not None and provider != AUTO and provider not in LABELS:
        raise Problem("validation", "Choose a provider: auto, " + ", ".join(LABELS), 422)
    picked = provider if provider is not None else current["provider"] or placed(c, bot, current)[0]
    if picked == AUTO:
        if runtime is not None:
            raise Problem("validation", "Choose a provider for this runtime", 422)
        fields: dict[str, Any] = {"provider": None, "runtime": None}
        to = wanted(c, bot, {**current, **fields})
    else:
        if runtime is not None and runtime not in RUNTIMES[picked]:
            raise Problem("validation", f"{LABELS[picked]} runs: " + ", ".join(RUNTIMES[picked]), 422)
        if not usable(c, picked):
            raise _unavailable(c, picked)
        if runtime is not None and picked != BOAT and runtime not in offers(c)[picked]["runtimes"]:
            raise Problem("provider_unavailable", f"{LABELS[picked]} does not offer {runtime} yet", 409)
        to = picked, _runtime(picked, policy(c), runtime or (current["runtime"] if provider is None else None))
        fields = {"provider": picked, "runtime": to[1]}
    if provider not in (None, AUTO, BOAT):
        if placement == "shared":
            raise Problem("validation", f"A bot on {LABELS[picked]} has its own machine: choose placement own", 422)
        fields["placement"] = "own"
    if live(current):
        now = placed(c, bot, current)
        if to != now:
            raise Problem(
                "machine_exists",
                f"This bot's own machine is on {LABELS[now[0]]}. Put the bot on the shared cloud machine and delete its "
                "own first: a machine does not move between providers with its disk",
                409,
            )
        fields = {name: value for name, value in fields.items() if name == "placement"}
    return {name: value for name, value in fields.items() if current[name] != value}


def _unavailable(c: Any, provider: str) -> Any:
    Problem, label = _CM().Problem, LABELS[provider]
    if provider not in offers(c):
        return Problem("provider_unavailable", f"{label} is not available for this company yet", 409)
    return Problem("provider_disabled", f"{label} is not enabled: an owner or admin enables it first", 409)


# ----------------------------------------------------------------------------- what people see and change
def view(c: Any) -> dict[str, Any]:
    """The cluster as Settings and the CLI show it: the default, every provider (whether it is enabled here, whether HQ
    offers it, the runtime and size its new machines get, its sizes, how many machines it has now), the routing, and
    the one-bot sandboxes counted awake and asleep."""
    CM, chosen, on_offer = _CM(), policy(c), offers(c)
    machines = dict.fromkeys(LABELS, 0)
    awake = asleep = 0
    for key, current in CM.rows(c).items():
        if not current["machine_id"] or not live(current):
            continue
        provider = placed(c, key, current)[0]
        machines[provider] += 1
        if provider == AGENT37:
            awake, asleep = (awake, asleep + 1) if current["state"] == "stopped" else (awake + 1, asleep)
    shared = CM.row(c, CM.SHARED)
    boat_size = shared["size"] if shared and placed(c, CM.SHARED, shared)[0] == BOAT else CM.BURST_SIZE
    return {
        "default_provider": chosen["default_provider"],
        "providers": [
            {
                "id": pid,
                "label": label,
                "enabled": chosen["providers"][pid]["enabled"],
                "available": pid == BOAT or pid in on_offer,
                "runtime": chosen["providers"][pid].get("runtime") or RUNTIMES[pid][0],
                "runtimes": list(RUNTIMES[pid]) if pid == BOAT else (on_offer.get(pid) or {}).get("runtimes") or [],
                "size": boat_size if pid == BOAT else chosen["providers"][pid]["size"],
                "sizes": [s["name"] for s in sizes(c, pid)],
                "machines": machines[pid],
            }
            for pid, label in LABELS.items()
        ],
        "routing": chosen["routing"],
        "sandboxes": {
            "provider": AGENT37,
            "runtime": chosen["providers"][AGENT37]["runtime"],
            "awake": awake,
            "asleep": asleep,
            "total": awake + asleep,
        },
    }


def change(c: Any, auth: Any, who: Any, asked: dict[str, Any]) -> dict[str, Any]:
    """An owner's or admin's change of the cluster: `default_provider`, `providers` ({id: {enabled, runtime, size}}) and
    `routing` (`docker_or_heavy_provider`); what is left out stays. It decides where the next machines are made and
    moves none. What it ends up as has to hold together: the default and the pool provider enabled, every newly enabled
    one offered by HQ, and Boat always on, since overflow runs there."""
    CM = _CM()
    Problem = CM.Problem
    if not auth.bot_admin(who):
        raise Problem("forbidden", "Only owners and admins change the compute providers", 403)
    was = policy(c)
    providers = {pid: dict(found) for pid, found in was["providers"].items()}
    for pid, fields in (asked.get("providers") or {}).items():
        said = {name: value for name, value in fields.items() if value is not None}
        if pid == BOAT:
            if said.get("enabled") is False:
                raise Problem("validation", "Boat stays enabled: overflow computers run there", 422)
            if set(said) - {"enabled"}:
                raise Problem("validation", "Boat's size is the shared cloud machine's: change it there", 422)
            continue
        if "runtime" in said and said["runtime"] not in RUNTIMES[pid]:
            raise Problem("validation", f"{LABELS[pid]} runs: " + ", ".join(RUNTIMES[pid]), 422)
        names = [s["name"] for s in sizes(c, pid)]
        if (said.get("enabled") or "size" in said) and pid not in offers(c):
            raise _unavailable(c, pid)
        if "size" in said and said["size"] not in names:
            raise Problem("validation", "Choose one of: " + ", ".join(names), 422)
        if "runtime" in said and pid in offers(c) and said["runtime"] not in offers(c)[pid]["runtimes"]:
            raise Problem("provider_unavailable", f"{LABELS[pid]} does not offer {said['runtime']} yet", 409)
        providers[pid].update(said)
    default = asked.get("default_provider") or was["default_provider"]
    heavy_on = (asked.get("routing") or {}).get("docker_or_heavy_provider")
    heavy_on = heavy_on or was["routing"]["docker_or_heavy_provider"]
    for pid, use in ((default, "the default"), (heavy_on, "where heavy work runs")):
        if not providers[pid]["enabled"]:
            raise Problem("validation", f"{LABELS[pid]} is {use}: enable it, or choose another for that first", 422)
    now = {
        "default_provider": default,
        "providers": providers,
        "routing": {**was["routing"], "docker_or_heavy_provider": heavy_on},
    }
    if now != was:
        CM.put_meta(c, CLUSTER_KEY, json.dumps(now, separators=(",", ":")))
        changed = {name: now[name] for name in ("default_provider", "providers", "routing") if now[name] != was[name]}
        CM.H.event(c, who.actor, "cloud_machine.cluster_changed", "", changed)
    return view(c)
