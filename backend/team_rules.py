"""Team rules: what is open by default and the owner can tighten (Settings > Humans).

One record, `rules`, holds only what the owner changed. Each rule is on by default, the fast way; turning it off puts
back the click or the limit the product had before. They are read wherever the decision is made: the Assistant's
direct writes (backend/assistant.py), what Agent Ops does without a card (backend/agent_ops_act.py), the bots Agent Ops
manages in its own runs and who is a credential administrator (backend/auth.py), who stores a credential for their
own bot (backend/credentials.py), the SQL page and personal tokens, whether a bot goes ahead on its own default when
a person leaves its ask unanswered (backend/ask_deadlines.py), whether a bot's report to the Tico team goes without a card
(backend/modules/support/support.py send_by_rule), whether Tico support may be let in (backend/modules/support/support_access.py), whether a direct
chat starts fresh when the topic changes (backend/topic_change.py), and whether a bot manages its direct reports, and how many it may add or archive a week (backend/report_managers.py).
Fresh topics are off by default; that and the org rule checks an admin may turn too (ADMIN_RULES), and the server's
environment may set its default (ENV_DEFAULTS).
"""

import json
import os

from .store import H

KEY = "rules"
# What ends when the owner turns Support access off, fn(c, actor, reason): every live support session
# (backend/modules/support/registration.py).
SUPPORT_ACCESS_OFF = []


def register_support_access_off(end):
    if end not in SUPPORT_ACCESS_OFF:
        SUPPORT_ACCESS_OFF.append(end)


DEFAULTS = {
    "assistant_direct": True,  # the Assistant makes tasks (for a person or a bot), comments and messages to bots without a card
    "assistant_approvals": True,  # a person may let their own Assistant decide their approvals (backend/assistant.py)
    "agent_ops_direct": True,  # Agent Ops sets AI providers and raises limits without a card
    "agent_ops_manages_bots": True,  # Agent Ops, in its own runs, manages every bot that is not built in (Auth.agent_ops_manages)
    "admin_credentials": True,  # Admins store credentials, not only the owner
    "members_store_credentials": True,  # anyone on the team stores a credential for a bot they manage
    "admin_sql": True,  # Admins see the SQL page
    "member_tokens": True,  # members make personal tokens
    "bots_go_ahead": True,  # an ask with a reversible, internal default goes ahead after `go_ahead_days`
    "health_monitor_reports": True,  # the Health Monitor, once turned on, files Tico bug reports without a card
    "bot_reports_direct": True,  # a bot's report to the Tico team is sent without a card (backend/modules/support/support.py send_by_rule)
    "support_access": True,  # an owner or admin may let Tico support in from a ticket (backend/modules/support/support_access.py)
    "topic_fresh": False,  # a direct chat starts fresh when the topic changes (backend/topic_change.py)
    "managers_manage_reports": True,  # a bot changes its direct reports' model, task model, name and description (backend/report_managers.py)
    "org_rule_checks": True,  # a bot's outputs are checked against the org rules that apply to them (backend/org_rule_check.py)
}
# The names two rules had before the rename to Agent Ops (#4863): a Confirm card saved then still sends them.
OLD_NAMES = {"botops_direct": "agent_ops_direct", "botops_manages_bots": "agent_ops_manages_bots"}
# Rules an admin may change too, not only the owner (Settings > General).
ADMIN_RULES = ("topic_fresh", "org_rule_checks")
# The rules that grant access to credentials, personal tokens, the SQL page or Tico support: a turn never changes them.
CREDENTIAL_RULES = ("admin_credentials", "members_store_credentials", "member_tokens", "admin_sql", "support_access")
# A rule whose default the server's environment sets (`TICO_TOPIC_FRESH=1` on Tico Team's own server). A saved choice wins; until someone sets the rule it is not stored, so it keeps following the environment.
ENV_DEFAULTS = {"topic_fresh": "TICO_TOPIC_FRESH"}
# Numbers the owner sets, with their default and bounds.
NUMBERS = {
    "go_ahead_days": (3, 1, 14),  # days an ask with a default waits for a person before the bot goes ahead
    "task_stale_hours": (6, 1, 168),  # hours without an update before an open task's status dot shows it stale
    # Most reports a manager bot may add, and most it may archive or restore, each rolling week, through Agent Ops
    # (backend/report_managers.py). 0 turns that off.
    "report_creates_per_week": (3, 0, 50),
    "report_archives_per_week": (3, 0, 50),
}


def default_of(name):
    """A rule's default: DEFAULTS, or the server's environment for a rule in ENV_DEFAULTS that sets it."""
    value = os.environ.get(ENV_DEFAULTS.get(name, ""), "").strip()
    return value == "1" if value in ("0", "1") else DEFAULTS[name]


def _stored(c):
    row = c.execute("SELECT value FROM registry_metadata WHERE key=?", (KEY,)).fetchone()
    try:
        stored = json.loads(row[0]) if row else {}
    except ValueError:
        stored = {}
    return stored if isinstance(stored, dict) else {}


def load(c):
    """Every rule with its value: the stored choice, else its default."""
    stored = _stored(c)
    rules = {name: bool(stored[name]) if name in stored else default_of(name) for name in DEFAULTS}
    for name, (default, low, high) in NUMBERS.items():
        value = stored.get(name)
        rules[name] = (
            value if isinstance(value, int) and not isinstance(value, bool) and low <= value <= high else default
        )
    return rules


def save(c, actor, changes):
    """Set the rules named in `changes` (under a rule's old name too, OLD_NAMES); returns all of them."""
    changes = {OLD_NAMES.get(name, name): value for name, value in changes.items()}
    before = load(c)
    after = {
        **before,
        **{name: bool(value) for name, value in changes.items() if name in DEFAULTS and value is not None},
    }
    for name, (_, low, high) in NUMBERS.items():
        value = changes.get(name)
        if value is not None:
            after[name] = min(high, max(low, int(value)))
    stored = _stored(c)
    kept = {
        name: value
        for name, value in after.items()
        if name not in ENV_DEFAULTS or name in stored or changes.get(name) is not None
    }
    c.execute(
        "INSERT INTO registry_metadata VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (KEY, json.dumps(kept, sort_keys=True)),
    )
    if after != before:
        H.event(c, actor, "access.rules_updated", "", {"before": before, "after": after})
    if before["support_access"] and not after["support_access"]:
        for end in SUPPORT_ACCESS_OFF:
            end(c, actor, "turned_off")
    return after
