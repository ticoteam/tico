"""Company permission rules (8 toggles) and operational rule compatibility shims.

One record, `rules`, holds only what the owner (or an admin for ADMIN_RULES) changed.

The 8 real company permission toggles (`PERMISSION_RULES`):
  1. `delegated_bots_direct`     Assistant, Agent Ops, and Tools Owner run safe Direct writes without a Confirm card
                                 (merges legacy `assistant_direct`, `assistant_approvals`, `agent_ops_direct` via AND)
  2. `agent_ops_manages_bots`    Agent Ops, in its own scheduled runs, manages every non-built-in bot
  3. `managers_manage_reports`   Manager bots manage their direct reports' model, task model, name and description
  4. `members_add_bots_and_keys` Members add bots (within Limits) and store vault keys for bots they manage
  5. `support_access`            An owner or admin may let Tico support in from a ticket
  6. `personal_token_approvals` A person may give their own OK using a personal API credential
  7. `bot_owners_give_access`    Whoever manages a bot gives it repositories in use and tools they can see (off by default)
  8. `repository_write_when_asked`  Write on a repository in use is granted when a bot asks, as Read is (off by default)

Non-permission operational settings (`RELOCATED_DEFAULTS`, `NUMBERS`) remain stored here as compatibility shims for
their owning surfaces (Tasks, Rules, Limits, Support outbound) so nothing breaks while those surfaces own them.

Retired restrictive keys (`RETIRED_KEYS`: `admin_credentials`, `admin_sql`, `member_tokens`): any stored `False` value
is still enforced AND surfaced as a visible removable row (`retired_overrides`) until an owner explicitly clears it.
"""

import json
import os

from . import read_cache
from .store import H, Problem

KEY = "rules"
PERSONAL_TOKEN_APPROVALS = "personal_token_approvals"
# What ends when the owner turns Support access off, fn(c, actor, reason): every live support session
# (backend/modules/support/registration.py).
SUPPORT_ACCESS_OFF = []


def register_support_access_off(end):
    if end not in SUPPORT_ACCESS_OFF:
        SUPPORT_ACCESS_OFF.append(end)


# The 8 real company permission toggles.
PERMISSION_RULES = {
    "delegated_bots_direct": True,  # Assistant, Agent Ops, and Tools Owner run safe Direct writes without a Confirm card
    "agent_ops_manages_bots": True,  # Agent Ops, in its own runs, manages every bot that is not built in
    "managers_manage_reports": True,  # a bot changes its direct reports' model, task model, name and description
    "members_add_bots_and_keys": True,  # members add bots and store credentials for bots they manage
    "support_access": True,  # an owner or admin may let Tico support in from a ticket
    PERSONAL_TOKEN_APPROVALS: True,
    "bot_owners_give_access": False,  # whoever manages a bot gives it repositories in use and tools they can see
    "repository_write_when_asked": False,  # an access request for Write on a repository in use is granted at once
}

# Non-permission operational toggles kept as compatibility shims for their owning surfaces.
RELOCATED_DEFAULTS = {
    # On only where the Tico team runs the server (HOSTED_DEFAULTS).
    "health_monitor_reports": False,  # Support outbound: Health Monitor files Tico bug reports without a card
    "bot_reports_direct": False,  # Support outbound: a bot's report to the Tico team goes without a card
    "topic_fresh": False,  # Rules: a direct chat starts fresh when the topic changes
    "org_rule_checks": True,  # Rules: a bot's outputs are checked against the org rules that apply to them
}

# Legacy keys consolidated into the 6 canonical permission toggles.
DELEGATED_DIRECT_LEGACY = ("assistant_direct", "assistant_approvals", "agent_ops_direct")
MEMBERS_BOTS_KEYS_LEGACY = ("members_store_credentials",)
# Every pre-consolidation name a stored record may still hold: read, never written (`save` refuses them).
LEGACY_ALIASES = (*DELEGATED_DIRECT_LEGACY, *MEMBERS_BOTS_KEYS_LEGACY)

# Rules removed outright (nothing read them): AccessRules still parses them so an old retry finds its receipt, and
# `save` refuses them.
REMOVED_RULES = ("bots_go_ahead", "go_ahead_days")

# Retired restrictive keys: never silently widen a stored False; enforce and surface as `retired_overrides`.
RETIRED_KEYS = ("admin_credentials", "admin_sql", "member_tokens")
RETIRED_META = {
    "admin_credentials": {
        "label": "Admins store credentials",
        "restriction": "Admins cannot store credentials",
    },
    "admin_sql": {
        "label": "Admins see SQL",
        "restriction": "Admins cannot see SQL",
    },
    "member_tokens": {
        "label": "Members make personal tokens",
        "restriction": "Members cannot make personal tokens",
    },
}

# Active boolean rules (8 permission toggles + relocated operational shims).
DEFAULTS = {**PERMISSION_RULES, **RELOCATED_DEFAULTS}

# Rules an admin may change too, not only the owner (Settings > General / Rules).
ADMIN_RULES = ("topic_fresh", "org_rule_checks")

# Rules that grant access to credentials, personal tokens, the SQL page, or Tico support: an Assistant turn puts them on a card.
CREDENTIAL_RULES = (
    "members_add_bots_and_keys",
    "members_store_credentials",
    "admin_credentials",
    "member_tokens",
    "admin_sql",
    "support_access",
)

# Rules controlling delegated bots' own powers, or what a bot reaches by asking: always require the owner's own tap (never direct for Agent Ops or Assistant).
OWN_POWER_RULES = (
    "delegated_bots_direct",
    "assistant_direct",
    "assistant_approvals",
    "agent_ops_direct",
    "agent_ops_manages_bots",
    "managers_manage_reports",
    "bot_owners_give_access",
    "repository_write_when_asked",
)

# A rule whose default the server's environment sets (`TICO_TOPIC_FRESH=1` on Tico Team's own server).
ENV_DEFAULTS = {"topic_fresh": "TICO_TOPIC_FRESH"}

# Rules on by default only on a server the Tico team runs (`hosted`). On a self-hosted one nothing a bot writes leaves
# for the Tico team until a person approves it in Needs you, or the owner turns the rule on.
HOSTED_DEFAULTS = ("health_monitor_reports", "bot_reports_direct")

# Relocated operational numbers (Tasks and Limits), with their default and bounds.
NUMBERS = {
    "task_stale_hours": (6, 1, 168),  # Tasks: hours without an update before an open task shows stale
    "report_creates_per_week": (3, 0, 50),  # Limits: reports a manager bot may add each rolling week
    "report_archives_per_week": (3, 0, 50),  # Limits: reports a manager bot may archive/restore each rolling week
}


def hosted():
    """Whether the Tico team runs this server: a hosted install (TICO_HOSTED own or invited) or a Tico Cloud cell
    (TICO_CELL)."""
    from .cloud_access import strict_cell
    from .hosted_updates import HOSTED

    return os.environ.get("TICO_HOSTED", "").strip().lower() in HOSTED or strict_cell()


def default_of(name):
    """A rule's default: DEFAULTS (or True for legacy/retired aliases), ENV_DEFAULTS when set, or whether the server is
    hosted (HOSTED_DEFAULTS)."""
    if name in HOSTED_DEFAULTS:
        return hosted()
    value = os.environ.get(ENV_DEFAULTS.get(name, ""), "").strip()
    if value in ("0", "1"):
        return value == "1"
    return DEFAULTS.get(name, True)


def _stored(c):
    row = read_cache.metadata(c, KEY)  # once a snapshot; a write in it reads again
    try:
        stored = json.loads(row[0]) if row else {}
    except ValueError:
        stored = {}
    return stored if isinstance(stored, dict) else {}


def _resolve_delegated_direct(stored):
    """Strictest AND of legacy direct-delegation keys when `delegated_bots_direct` is not yet stored."""
    if "delegated_bots_direct" in stored:
        return bool(stored["delegated_bots_direct"])
    legacy = [bool(stored[k]) for k in DELEGATED_DIRECT_LEGACY if k in stored]
    return all(legacy) if legacy else PERMISSION_RULES["delegated_bots_direct"]


def _resolve_members_add_bots_and_keys(stored):
    if "members_add_bots_and_keys" in stored:
        return bool(stored["members_add_bots_and_keys"])
    if "members_store_credentials" in stored:
        return bool(stored["members_store_credentials"])
    return PERMISSION_RULES["members_add_bots_and_keys"]


def load(c):
    """Every rule with its effective value: the 8 canonical toggles, relocated operational keys, legacy aliases, and
    any still-enforced retired restrictive keys."""
    stored = _stored(c)
    delegated_direct = _resolve_delegated_direct(stored)
    members_bots_keys = _resolve_members_add_bots_and_keys(stored)
    rules = {name: bool(stored[name]) if name in stored else default_of(name) for name in DEFAULTS}
    rules["delegated_bots_direct"] = delegated_direct
    rules["members_add_bots_and_keys"] = members_bots_keys
    # Compatibility aliases for existing callers reading the pre-consolidation names.
    rules["assistant_direct"] = delegated_direct
    rules["assistant_approvals"] = delegated_direct
    rules["agent_ops_direct"] = delegated_direct
    rules["members_store_credentials"] = members_bots_keys
    # Retired restrictive keys: any stored False remains enforced until explicitly cleared.
    for key in RETIRED_KEYS:
        rules[key] = False if stored.get(key) is False else True
    for name, (default, low, high) in NUMBERS.items():
        value = stored.get(name)
        rules[name] = (
            value if isinstance(value, int) and not isinstance(value, bool) and low <= value <= high else default
        )
    return rules


def company_rules(c):
    """The 8 real company permission toggles."""
    loaded = load(c)
    return {name: loaded[name] for name in PERMISSION_RULES}


def retired_overrides(c):
    """Stored False overrides for retired restrictive keys, surfaced as visible removable rows until cleared."""
    stored = _stored(c)
    return [
        {
            "key": key,
            "value": False,
            "label": RETIRED_META[key]["label"],
            "restriction": RETIRED_META[key]["restriction"],
            "removable": True,
        }
        for key in RETIRED_KEYS
        if stored.get(key) is False
    ]


def migrate_stored_dict(stored):
    """Pure migration of a stored `rules` dict: collapses legacy direct keys via strictest AND into
    `delegated_bots_direct`, migrates `members_store_credentials` -> `members_add_bots_and_keys`, preserves
    relocated operational keys and any stored False retired keys."""
    if not isinstance(stored, dict):
        return {}
    out = dict(stored)
    if "delegated_bots_direct" not in out and any(k in out for k in DELEGATED_DIRECT_LEGACY):
        out["delegated_bots_direct"] = _resolve_delegated_direct(out)
    for k in DELEGATED_DIRECT_LEGACY:
        out.pop(k, None)
    if "members_add_bots_and_keys" not in out and "members_store_credentials" in out:
        out["members_add_bots_and_keys"] = bool(out["members_store_credentials"])
    out.pop("members_store_credentials", None)
    # Retired keys: keep False (never silently widen!), drop redundant True values.
    for key in RETIRED_KEYS:
        if key in out and out[key] is not False:
            out.pop(key, None)
    return out


def save(c, actor, changes):
    """Set the rules named in `changes` (canonical or relocated names; a retired override is only kept or cleared);
    returns all effective rules. A legacy alias, or a retired override not already stored, is refused: reads still
    understand them (`load`, `migrate_stored_dict`), writes never make them."""
    raw = dict(changes or {})
    clear_retired = raw.pop("clear_retired", None) or ()
    legacy = sorted(k for k in LEGACY_ALIASES if raw.get(k) is not None)
    if legacy:
        raise Problem(
            "validation",
            "Old rule names: "
            + ", ".join(legacy)
            + ". Use delegated_bots_direct, members_add_bots_and_keys or agent_ops_manages_bots",
            422,
        )
    removed = sorted(k for k in REMOVED_RULES if raw.get(k) is not None)
    if removed:
        raise Problem("validation", "Removed rules: " + ", ".join(removed), 422)
    before = load(c)
    stored = migrate_stored_dict(_stored(c))
    added = sorted(k for k in RETIRED_KEYS if raw.get(k) is False and stored.get(k) is not False)
    if added:
        raise Problem(
            "validation",
            "Retired rules: " + ", ".join(added) + ". An override is only kept or cleared, never added",
            422,
        )

    for name in DEFAULTS:
        if raw.get(name) is not None:
            stored[name] = bool(raw[name])

    for name, (_, low, high) in NUMBERS.items():
        value = raw.get(name)
        if value is not None:
            stored[name] = min(high, max(low, int(value)))

    # Retired restrictive keys: a stored False stays until True or clear_retired removes it.
    for key in RETIRED_KEYS:
        if key in clear_retired or raw.get(key) is True:
            stored.pop(key, None)

    kept = {
        name: value
        for name, value in stored.items()
        if name not in ENV_DEFAULTS or name in stored or raw.get(name) is not None
    }
    c.execute(
        "INSERT INTO registry_metadata VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (KEY, json.dumps(kept, sort_keys=True)),
    )
    after = load(c)
    if after != before:
        H.event(c, actor, "access.rules_updated", "", {"before": before, "after": after})
    if before["support_access"] and not after["support_access"]:
        for end in SUPPORT_ACCESS_OFF:
            end(c, actor, "turned_off")
    return after


def clear_retired_override(c, actor, key):
    """Explicitly clear one stored retired override (`admin_credentials`, `admin_sql`, `member_tokens`)."""
    if key not in RETIRED_KEYS:
        raise Problem("not_found", f"Unknown retired rule override {key!r}", 404)
    return save(c, actor, {"clear_retired": [key]})
