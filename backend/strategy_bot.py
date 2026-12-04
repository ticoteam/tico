"""The Strategy Owner: every install has one, at the top of its org chart (docs/strategy-bot.md; spec: Head of Product,
Strategy Owner v3).

Its slug stays `strategy-owner` (actor `bot:strategy-owner`), so its KPI readings, goal events and old messages stay
attached. It is named "Strategy Owner" unless the owner renames it (`name`); the names it had before are read only by
`migrate`.

- `migrate` (every start, backend/store.py) names the bot "Strategy Owner" where it still had an old name. It records
  `on` in this install's `registry_metadata` row, which says the one-time part ran; no person sees it or turns it off.
- The org chart (`chart_entries`) shows it under the owner, and under it the bots that would hang straight under the
  owner and are a Head or have no manager, and (`chart_groups`) the top-level groups those Heads are in. Built-in bots,
  helpers and message bots stay where they are. The chart is the only thing that moves: `bot_config.reports_to` is never
  written, so who manages whom (the access chain in backend/auth.py, goal rights in backend/goals.py, `bot_contact`) is
  exactly what it was.
- "Hide from my chart" (`hidden_for`, preference `chart.hide_strategy_bot` in the caller's own `preferences` row) is one
  person's view: on their chart the Strategy Owner is not drawn and nothing moves under it. Everyone else's chart, and the
  bot itself (its config, `reports_to`, access, Goals, chat), are as they were.

It proposes and never decides: what stays a person's (spending, publishing, people, goal targets, the vision) is held on
the server for every bot it covers (backend/person_only.py). Only the owner changes its name, on their own click
(backend/settings_admin.py); a bot never does, the Strategy Owner included."""

import json

from . import hubdb as H
from . import people as P
from . import bot_settings as BS


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


KEY = "strategy-bot"
SLUG = "strategy-owner"
NAME = "Strategy Owner"
# The names the bot had before, and "" when it had none: `migrate` renames these, and `name` treats them as no name.
OLD_NAMES = ("Goal Manager", "CEO Bot", "Strategy Bot")


def _record(c):
    row = c.execute("SELECT value FROM registry_metadata WHERE key=?", (KEY,)).fetchone()
    try:
        value = json.loads(row[0]) if row else {}
    except ValueError:
        value = {}
    return value if isinstance(value, dict) else {}


def name(c):
    """What a person sees it called: the name the owner gave it, else "Strategy Owner"."""
    current = ((H.bot(c, SLUG) or {}).get("display_name") or "").strip()
    return current if current and current not in OLD_NAMES else NAME


def view(c):
    return {"name": name(c)}


def _rename(c, actor, display_name):
    """The name in both places `SettingsAdmin.update_bot` keeps it, with a new revision so a form opened before
    cannot save the old name back over it."""
    c.execute("UPDATE bots SET display_name=? WHERE id=?", (display_name, SLUG))
    row = BS.one(c, SLUG)
    if not row:
        return
    try:
        declared = json.loads(row["config"] or "{}")
    except ValueError:
        declared = None
    if isinstance(declared, dict):
        declared["display_name"] = display_name
        BS.write(c, SLUG, declared)
    c.execute(
        "UPDATE bot_config SET revision=revision+1,definition_updated_at=?,definition_updated_by=? WHERE bot=?",
        (H.now(), actor, SLUG),
    )


def migrate(c):
    """Every start, once the tables are renamed (backend/hubdb.py `migrate`). The bot's name becomes "Strategy Owner"
    where it had none or an old one; a name the owner chose stays. Also run where the bot is built in later
    (backend/onboarding.py names it with `name`)."""
    bot = H.bot(c, SLUG)
    if bot and (bot.get("display_name") or "").strip() in ("", *OLD_NAMES):
        _rename(c, H.TICO_ACTOR, NAME)
    record = _record(c)
    if record.get("on") is True:
        return False
    record.update(on=True, migrated_at=H.now())
    _save(c, record)
    H.event(c, H.TICO_ACTOR, "strategy_bot.migrated", SLUG, {})
    return True


def _outside(slug, entry, assistant, helpers):
    return (
        slug
        in (
            "assistant",
            "botops",
            "librarian",
            H.RULES_OWNER,
            SLUG,
            "health-monitor",
            "general-manager",
            "finance-owner",
            H.DESIGN_OWNER,
        )
        or slug == assistant
        or str((entry or {}).get("template") or "") in helpers
    )


# "Hide from my chart" on the Strategy Owner (its menu on the Team sidebar, Settings > Bots > Strategy Owner): one person's
# own preference, kept like their other view settings in `preferences` (actor, key). True hides it; anything else shows
# it.
HIDE_PREF = "chart.hide_strategy_bot"


def hidden_for(c, who):
    """Whether the caller, a person, chose Hide from my chart on the Strategy Owner. A bot's or a token's view is never
    hidden. Only the chart reads it (`chart_entries`, `chart_groups`, `chart_hidden_row`)."""
    if getattr(who, "role", "") not in ("owner", "human") or getattr(who, "via_token", False):
        return False
    row = c.execute("SELECT value FROM preferences WHERE actor=? AND key=?", (who.actor, HIDE_PREF)).fetchone()
    return bool(row) and json.loads(row[0]) is True


def chart_hidden_row(slug, hidden):
    """What a bot's row says on a chart the caller hid the Strategy Owner from: the Strategy Owner's row carries
    `chart_hidden`, so the Team sidebar leaves it off while Goals, its chat and Settings > Bots still list it."""
    return {"chart_hidden": True} if hidden and slug == SLUG else {}


def chart_entries(c, settings, roster, entries, archived=(), hidden=False):
    """`entries` as the org chart draws them. The Strategy Owner reports to the owner, and so do on the chart the bots
    that hang straight under the owner and are a Head (a `lead: true` card) or have no manager at all. Built-in bots,
    helpers and message bots stay where they are, and so does anyone under a group or another person. A copy; with no
    Strategy Owner (or no owner on the roster) yet, or on the chart of a person who hid it (`hidden`, from `hidden_for`),
    `entries` itself; and when the Strategy Owner reports to a bot, as it does to the General Manager in a company
    started on the Manager chart, `entries` itself too: nothing is re-hung. Only for drawing the chart: permission checks read the stored `reports_to`."""
    archived = set(archived or ())
    if hidden or SLUG not in (entries or {}) or SLUG in archived:
        return entries
    line = P._clean((entries[SLUG] or {}).get("reports_to"))
    if line and not line.startswith("human:"):
        return entries  # it reports to a bot (the General Manager): the chart is the reporting lines as they are
    owner = P.person((roster or {}).get("default_user"), roster)
    if not owner or owner.get("hidden"):
        return entries
    from . import onboarding as O

    helpers, leads = O.helper_templates(settings), O.lead_templates(settings)
    inboxes = {p.get("inbox_bot") for p in (roster or {}).get("people") or [] if p.get("inbox_bot")}
    top = "p:" + owner["id"]
    out = dict(entries)
    for slug, entry in entries.items():
        if slug in archived or slug in inboxes or _outside(slug, entry, settings.assistant_bot, helpers):
            continue
        entry = entry or {}
        if (P._clean(entry.get("reports_to")) and str(entry.get("template") or "") not in leads) or P.org_parent(
            "bot", slug, roster, entries, archived, True
        ) != top:
            continue
        out[slug] = {**entry, "reports_to": SLUG}
    out[SLUG] = {**(entries[SLUG] or {}), "reports_to": "human:" + owner["id"]}
    return out


def chart_groups(roster, entries, chart, groups, archived=(), hidden=False):
    """`groups` (`org_view` rows) as the chart draws them. A Head is usually in a group of its own department, which
    sits at the top of the chart: a top-level group that holds a bot the Strategy Owner heads on the chart (`chart`, from
    `chart_entries`) hangs under the Strategy Owner, so the department sits in its subtree. Never the group the owner is
    in, since the Strategy Owner hangs under the owner. With nothing moved, or on the chart of a person who hid the
    Strategy Owner (`hidden`), `groups` itself."""
    if hidden or chart is entries:
        return groups
    archived = set(archived or ())
    owner = P.person((roster or {}).get("default_user"), roster) or {}
    mine = set(P.group_chain(owner.get("team"), roster))
    led = set()
    for slug, entry in chart.items():
        if slug != SLUG and slug not in archived and P._clean((entry or {}).get("reports_to")) == SLUG:
            chain = P.group_chain(P.team_of(slug, entries, roster), roster)
            if chain:
                led.add(chain[-1])
    return [
        {**g, "org_parent": "b:" + SLUG} if g["id"] in led and not g.get("parent") and g["id"] not in mine else g
        for g in groups
    ]


def _save(c, record):
    c.execute(
        "INSERT INTO registry_metadata VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (KEY, encode(record)),
    )
