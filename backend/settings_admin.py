"""Audited bot settings, reversible changes, and transitions that apply at once."""

import difflib
import json
import logging
from types import SimpleNamespace

from clients.catalog import free_slug, slug_from_name

from . import access as Access
from . import person_only as CA
from . import strategy_bot
from . import bot_access as BA
from . import models as M
from . import runner_online
from . import placement
from . import providers
from . import rooms
from . import company_pause
from . import shared_bots
from . import profiles, start_places, task_models, task_run_models, update_feeds, wake_presets
from .execution import _reported, stranded
from .harnesses import (
    EXTERNAL_HARNESSES,
    HARNESS_BY_ID,
    normalize_fallback,
    output_style,
    resolve_harness,
    runtime_of,
    verbosity,
)
from .readiness import absolute, can_run
from .statuses import PARKED_SQL
from . import fast_json
from . import gateway_tiers
from . import names as actor_names
from . import read_cache
from . import report_managers
from .store import H, P, Problem, bot_readiness, encode, readiness_document, repo_url
from . import bot_settings as BS


def _json(value, fallback=None):
    try:
        return json.loads(value) if isinstance(value, str) else value
    except (TypeError, ValueError):
        return fallback


def _bytes(value):
    """The bytes `value` takes as the route sends it: fast_json encodes the stable answers (backend/app.py)."""
    return len(fast_json.dumps(value))


def _fit(items, budget):
    """The leading `items` that fit in `budget` bytes with their commas: (those, their bytes, whether any were cut)."""
    kept, used = [], 0
    for item in items:
        cost = _bytes(item) + 1
        if used + cost > budget:
            return kept, used, True
        kept.append(item)
        used += cost
    return kept, used, False


def repository_present(c, bot):
    from .agents import external_harness

    if external_harness(c, bot):
        return True
    row = c.execute(
        "SELECT r.readiness FROM assignments a JOIN runners_with_state r ON r.id=a.runner_id WHERE a.bot=?", (bot,)
    ).fetchone()
    report = bot_readiness(row["readiness"], bot) if row else {}
    return bool(report.get("repository_present"))


def compact_at(config, model=None):
    """Where the bot's conversation compacts, in tokens: its saved size, else the default for `model`, or for the model
    its config names (backend/providers.py compact_default)."""
    value = (config or {}).get("compact_at")
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return providers.compact_default(model or (config or {}).get("model"))


# The fields a manager bot changes on its report (report_managers.SCOPES). Anyone who manages the bot may undo them.
REPORT_UNDO = ("model", "task_model", "identity", report_managers.LIFECYCLE)
# A page of the settings history is at most this many bytes of JSON as it is sent, names included, counted in UTF-8 (an
# emoji is four bytes, not one character). A change past that starts the next page (`next_before`); one bigger than a
# page on its own is sent without its values (`truncated`), so the page still moves on past it.
HISTORY_PAGE_BYTES = 256 * 1024
# The readiness problem a computer reports for a bot it has no checkout of yet (runner-rs/src/readiness.rs); older
# runners name the instruction file AGENT.md.
MISSING_REPOSITORY = ("Missing bot repository or AGENTS.md", "Missing bot repository or AGENT.md")


def _lifecycle_state(c, bot):
    """A bot's state for a `lifecycle` change, or None when there is no such bot."""
    row = H.bot(c, bot)
    return {"state": row["state"]} if row else None


class SettingsAdmin:
    def __init__(self, store, auth, execution, models, reset_sessions):
        self.store, self.auth, self.execution = store, auth, execution
        self.models, self.reset_sessions = models, reset_sessions
        self.settings = store.settings

    @staticmethod
    def _owner(who):
        if who.role != "owner":
            raise Problem("forbidden", "Only the owner may change company bot settings", 403)

    def _creator(self, c, who):
        """Who may register a bot: the owner and Admins always; a member unless their create_bots is switched
        off, and only up to the company's limit of active bots each."""
        if who.role == "owner" or self.auth.bot_admin(who):
            return
        pid = H.actor_id(who.actor)
        from . import team_rules

        members_allowed = team_rules.load(c)["members_add_bots_and_keys"]
        if who.role != "human" or not Access.can_create_bots(
            P.person(pid, self._roster(c)), "member", members_allowed=members_allowed
        ):
            raise Problem("forbidden", "You may not add bots. Ask an owner or an admin to let you", 403)
        limit = Access.load_access(c, self.settings)["member_bot_limit"]
        have = self.counted_bots(c, who.actor)
        if have >= limit:
            raise Problem(
                "bot_limit",
                f"You already have {have} active bots, the most a member may have ({limit}). "
                "Archive one you no longer need, or ask an admin to raise the limit",
                409,
            )

    @staticmethod
    def counted_bots(c, actor, excluding=""):
        """The bots that count toward a member's limit: theirs that are not archived. A starter bot
        that is still `needs_setup` is parked, so it does not count until it is onboarded."""
        return c.execute(
            "SELECT count(*) FROM bot_config bc JOIN bots b ON b.id=bc.bot "
            "WHERE bc.created_by=? AND b.state<>'archived' AND bc.bot<>? "
            "AND COALESCE(bc.onboarding_state,'') NOT IN " + PARKED_SQL,
            (actor, excluding),
        ).fetchone()[0]

    def _manager(self, c, who, bot, agent_ops=False, report=None):
        """The one "may manage this bot" check (`Auth.bot_manager`): the owner, an Admin, one of the bot's
        owners, or a person it reports up to. They are also the people who always have full access to it.
        `agent_ops`: Agent Ops in its own run may also make this change (`Auth.agent_ops_manages`). `report`: the scope a
        manager bot changes on its direct report (`Auth.report_manager`), else None."""
        if (
            who.role == "owner"
            or self.auth.bot_manager(c, who, bot)
            or (agent_ops and self.auth.agent_ops_manages(c, who, bot))
            or (report and self.auth.report_manager(c, who, bot, report))
        ):
            return
        raise Problem("forbidden", "You may change only bots you own or that report up to you", 403)

    def as_report_manager(self, who, bot, scope, fn):
        """`fn(c)` run so that a change a manager bot makes to its direct report is recorded as that bot's own, with
        via `report_manager` (`record` and the events read H.VIA). Anyone else's change is recorded as it always was. The
        event names who turned the manager's switch on, when a person did."""

        def run(c):
            token = H.VIA.set(report_managers.VIA) if self.auth.report_manager(c, who, bot, scope) else None
            try:
                result = fn(c)
            finally:
                if token is not None:
                    H.VIA.reset(token)
            if token is not None:
                H.event(
                    c,
                    who.actor,
                    "bot.report_managed",
                    bot,
                    {
                        "manager": who.actor,
                        "scope": scope,
                        "switch_set_by": self._switch_setter(c, H.actor_id(who.actor)),
                    },
                )
            return result

        return run

    def _switch_setter(self, c, manager):
        """Who last set the manager bot's "manages its reports" switch, or None: the default, nobody set it."""
        row = c.execute(
            "SELECT actor FROM settings_changes WHERE bot=? AND field=? ORDER BY created_at DESC LIMIT 1",
            (manager, report_managers.KEY),
        ).fetchone()
        return row["actor"] if row else None

    def report_change(self, c, who, bot, changed):
        """Whether a manager bot makes this change to its direct report (`Auth.report_manager`, scope `definition`): only
        its name and description are the manager's to change. Anything else is refused before anything is written."""
        if (
            who.role == "owner"
            or self.auth.bot_manager(c, who, bot)
            or not self.auth.report_manager(c, who, bot, "definition")
        ):
            return False
        refused = set(changed) - set(report_managers.NAME_FIELDS)
        if refused:
            raise Problem(
                "forbidden",
                "A bot that manages this one changes only its name and description; "
                + ", ".join(sorted(refused))
                + " is for the people who manage it",
                403,
            )
        return True

    @staticmethod
    def _config(c, bot):
        row = c.execute(BS.ROW_SQL + " WHERE bc.bot=?", (bot,)).fetchone()
        if not row:
            raise Problem("not_found", "Bot not found", 404)
        return row

    # The catalog checks a model's effort and harness go through (backend/task_models.py), shared with a task's
    # own model.
    _effort = staticmethod(task_models.effort_of)
    _harness = staticmethod(task_models.harness_of)

    @staticmethod
    def _entry(row):
        config = _json(row["config"], {}) or {}
        config.update(
            {
                "name": row["bot"],
                "description": row["description"],
                "reports_to": row["reports_to"],
                "repo": row["repo"],
                "thread_mode": row["thread_mode"] or config.get("thread_mode") or "personal",
            }
        )
        return config

    def _entries(self, c):
        return {row["bot"]: self._entry(row) for row in read_cache.configs(c)}

    @staticmethod
    def _roster(c):
        row = read_cache.metadata(c, "people")
        return P.load(_json(row[0], {}) if row else {"people": H.humans(c)})

    def _team(self, c, bot, proposed=None):
        """The group a bot is made in. Its own team wins (`team_of`). A bot that names none, and that `team_of` leaves
        in no group because it reports to a person, takes the group that person is in (`P.manager_team`), and keeps it
        as its own `team` in `proposed` (its config, changed in place) so the chart shows it under that person. The
        company's own bots and helpers stay out of groups (groups.outside), as the groups migration keeps them."""
        from . import groups as Groups

        entries = self._entries(c)
        roster = self._roster(c)
        if proposed is not None:
            entries[bot] = proposed
        team = P.team_of(bot, entries, roster)
        if (
            team is None
            and proposed is not None
            and proposed.get("team") is None
            and not Groups.outside(self.settings, proposed.get("name") or bot, proposed)
        ):
            team = P.manager_team(proposed.get("reports_to"), entries, roster)
            if team:
                proposed["team"] = team
        return team

    @staticmethod
    def _people(c, ids):
        unique = list(dict.fromkeys(ids))
        rows = [H.human(c, pid) for pid in unique]
        missing = [pid for pid, row in zip(unique, rows, strict=True) if not row]
        if missing:
            raise Problem("not_found", "Unknown person: " + ", ".join(missing), 404)
        return unique, rows

    @staticmethod
    def _parent(c, bot, parent):
        """A bot reports to another bot, or to a person (`human:<id>`), never in a circle."""
        if not parent:
            return
        if str(parent).startswith("human:"):
            from . import views

            if not P.person(parent[6:], views.roster(c)):
                raise Problem("not_found", "Reports-to person was not found", 404)
            return
        if not H.bot(c, parent):
            raise Problem("not_found", "Reports-to bot was not found", 404)
        parent_access = c.execute("SELECT access FROM bot_config WHERE bot=?", (parent,)).fetchone()
        if parent_access and BA.is_private_raw(parent_access["access"]):
            raise Problem("private_manager", "A private bot cannot have direct reports", 422)
        seen, current = {bot}, parent
        while current:
            if current in seen:
                raise Problem("hierarchy", "A bot cannot report to itself or one of its descendants", 422)
            seen.add(current)
            row = c.execute(
                f"SELECT bc.reports_to,{BS.CONFIG} AS config FROM bot_config bc {BS.JOIN} WHERE bc.bot=?", (current,)
            ).fetchone()
            if not row:
                break
            current = row["reports_to"] or (_json(row["config"], {}) or {}).get("reports_to")

    def definition(self, c, bot):
        config, row = self._config(c, bot), H.bot(c, bot)
        effective = shared_bots.follow(c, bot, _json(config["config"], {}) or {})
        repo = effective.get("repo") or config["repo"] or ("emp-" + row["slug"])
        return {
            "id": row["id"],
            "slug": row["slug"],
            "display_name": row["display_name"],
            "template": (_json(config["config"], {}) or {}).get("template") or "",
            "description": config["description"] or "",
            "reports_to": config["reports_to"],
            "private_tasks_default": H.private_tasks_default(c, "bot:" + bot),
            "status": row["state"],
            "repo": repo,
            "repo_url": repo_url(repo, self.settings.github_owner),
            # Its checkout's folder on a computer, as recorded: clients find the bot's files by this, never by
            # its slug, which a rename changes (H.bot_folder).
            "folder": H.bot_folder(row["id"], _json(config["config"], {})),
            "thread_mode": config["thread_mode"] or "personal",
            "shared": bool((_json(config["config"], {}) or {}).get("shared")),
            "shared_from": shared_bots.source_of(_json(config["config"], {})),
            "temp": bool((_json(config["config"], {}) or {}).get("temp")),
            "owner_id": config["owner_id"],
            "revision": config["revision"],
            "model": effective.get("model") or "",
            "runtime": effective.get("runtime") or "",
            "effort": effective.get("reasoning_effort") or row["effort"],
            "compact_at": compact_at(effective, providers.bot_choice(c, self.settings, effective)[1]),
            # Claude Code's output style and Codex's verbosity; null is the harness's own (backend/harnesses.py).
            "output_style": output_style(effective),
            "verbosity": verbosity(effective),
            # The bot's own, never its original's: a branch's queue is its own (backend/wake_presets.py).
            "wake": wake_presets.waits(_json(config["config"], {}) or {}),
            "profile": profiles.effective(_json(config["config"], {}) or {}),
            "session": effective.get("session"),
            "subtask_session": effective.get("subtask_session"),
            "task_goal": effective.get("task_goal"),
            "review_model": effective.get("review_model"),
            # What the bot's tasks run on (backend/task_models.py): null when all of it is the same as the bot.
            "task_model": task_models.stored(effective),
            # Most turns at once across every computer (start_places.bot_limit); null is no limit.
            "turns_at_once": start_places.bot_limit(_json(config["config"], {}) or {}),
            "capture_stream": (_json(config["config"], {}) or {}).get("capture_stream"),
            "update_subscriptions": update_feeds.chosen(_json(config["config"], {}) or {}),
            "update_feeds": update_feeds.status(),
            "harness": resolve_harness(effective, effective.get("runtime")),
            "fallback": normalize_fallback(effective.get("fallback")),
        }

    refuse_retired = staticmethod(task_models.refuse_retired)

    def validate_template(self, template):
        if not template:
            return
        from .onboarding import read_cards

        names = [card["template"] for card in read_cards(self.settings)]
        if template not in names:
            closest = difflib.get_close_matches(template, names, n=3)
            hint = " Closest: " + ", ".join(closest) + "." if closest else ""
            raise Problem("template", f"Unknown template {template}. Use tico_template_list.{hint}", 422)

    def template_repo_defaults(self, template):
        """The repository access the template's card declares for a bot made from it (repositories.card_access)."""
        from .repositories import card_access

        return card_access(self.settings.catalog_dir, template)

    def template_private_default(self, template):
        """The `private_tasks_default` the template's card declares: a bot made from it keeps its tasks private unless
        the person says otherwise. False when the card declares none (or is missing), so no slug is named here."""
        from pathlib import Path
        import yaml

        if not template:
            return False
        try:
            manifest = yaml.safe_load((Path(self.settings.catalog_dir) / template / "card.yaml").read_text()) or {}
        except (OSError, yaml.YAMLError):
            return False
        return isinstance(manifest, dict) and manifest.get("private_tasks_default") is True

    def template_gateway(self, template):
        """The template's bot.yaml `gateway:` block ({level, fast}, docs/creating-bots.md), kept in the new bot's settings
        so a Gateway bot with no model of its own starts on that level; {} when it names none."""
        from pathlib import Path
        import yaml

        if not template:
            return {}
        try:
            manifest = yaml.safe_load((Path(self.settings.catalog_dir) / template / "bot.yaml").read_text()) or {}
        except (OSError, yaml.YAMLError):
            return {}
        block = gateway_tiers.clean_block(manifest.get("gateway") if isinstance(manifest, dict) else None)
        return {"gateway": block} if block else {}

    def _template_gateway_model(self, c, slug, config):
        """A new bot that got the company's Gateway default only because it named no model of its own: its template's
        `gateway:` block (level, fast) picks the tier, as for any Gateway bot with no model."""
        from . import models_preset
        from .gateway_connection import is_tico

        if not is_tico(config.get("model")):
            return
        model = models_preset.model_for_bot(c, self.settings, slug, config)
        choice = providers.MODEL_BY_ID.get(model)
        if not choice or model == config["model"]:
            return
        effort = self._effort(choice, None, config.get("reasoning_effort"))
        config.update(model=model, reasoning_effort=effort)
        c.execute("UPDATE bots SET effort=? WHERE id=?", (effort, slug))
        BS.write(c, slug, config)

    def pick_slug(self, c, name, fallback="bot"):
        """A free slug from the bot's name: never one in use, archived or reserved for the company's own bots."""
        return free_slug(
            name,
            lambda slug: (
                bool(H.resolve_bot(c, slug)) or self.auth.system_bot(slug) or slug in ("assistant", H.AGENT_OPS_SLUG)
            ),
            fallback,
        )

    def template_name(self, template):
        from .onboarding import read_cards

        return next((card["name"] for card in read_cards(self.settings) if card["template"] == template), template)

    def create_report(self, c, who, body):
        """A manager bot's new report, made by Agent Ops on the manager's ask (`Auth.report_lifecycle`). It is made as a
        member's bot under the person above the manager, so the same rules hold as for a member: that person's limit,
        the computers that take members' bots, and their credentials. It reports to the manager and nothing else."""
        manager = H.actor_id(who.actor)
        label = (H.bot(c, manager) or {}).get("slug", manager)
        if body.template:
            raise Problem(
                "template", "A manager bot's new report starts without a template; ask Agent Ops for one", 422
            )
        reports_to = (H.resolve_bot(c, body.reports_to) or {}).get("id", body.reports_to)
        if reports_to not in (None, "", manager):
            raise Problem("forbidden", f"{label} makes only its own reports: this one must report to {label}", 403)
        if not body.slug:
            body = body.model_copy(update={"slug": self.pick_slug(c, body.display_name)})
        if not self.auth.report_lifecycle(c, who, body.slug, "create", parent=manager):
            raise Problem(
                "forbidden",
                "A manager bot adds a report only by asking Agent Ops, and only while its managing is on",
                403,
            )
        self._report_cap(c, who, "create", f"add a report, {body.display_name},")
        person = report_managers.person_above(c, manager)
        if not person:
            raise Problem("forbidden", f"No person manages {label}, so no one can add a report under it", 403)
        created = self._report_act(
            c,
            who,
            body.slug,
            "create",
            lambda: self.create_bot(
                c, self.auth.identity_for_actor(c, person), body.model_copy(update={"reports_to": manager})
            ),
        )
        return created

    def _report_cap(self, c, who, op, what):
        """Refuse a manager bot's create, archive or restore once this week's team limit is used up (report_managers.CAPS).
        The refusal is a Needs you task for the person above the manager, so Agent Ops relays it and does not retry."""
        manager = H.actor_id(who.actor)
        used, limit = report_managers.cap_used(c, manager, op, H.now()), report_managers.cap_limit(c, op)
        if used < limit:
            return
        row = H.bot(c, manager) or {}
        name = row.get("display_name") or row.get("slug") or manager
        person = report_managers.person_above(c, manager)
        title = f"{name} is at its weekly limit: asked to {what}"
        # The first paragraph is the ask itself (one or two plain sentences, under 40 words): the task lint reads only that.
        # The refusal rolls the write back, so the ask rides on it (`ask`) and the route files it after the rollback.
        body = (
            f"{name} has made {used} of its {limit} report changes this week. Decide this yourself in Settings, or raise "
            "the limit in the team rules.\n\n"
            f"It asked Agent Ops to {what}. The count covers the last seven days."
        )
        refusal = Problem(
            "report_cap",
            f"{name} has made its {limit} of these changes this week, so Agent Ops asked "
            f"{H.person_name(c, H.actor_id(person)) or 'the person above it'} to decide. Do not ask again this week.",
            429,
        )
        if person:
            refusal.ask = {
                "actor": who.actor,
                "title": title,
                "body": body,
                "person": person,
                "question": f"Can you {what} for me?",
            }
        raise refusal

    def _report_act(self, c, who, bot, op, do):
        """Run `do()` for a manager bot's change to its report: recorded as a `lifecycle` change on the report with via
        `report_manager`, and an event naming the manager. The change is the person's own when Agent Ops is the one asked."""
        before = _lifecycle_state(c, bot)
        token = H.VIA.set(report_managers.VIA)
        try:
            result = do()
            bot = (H.resolve_bot(c, bot) or {}).get("id", bot)  # a create passes the slug: its id exists only now
            self.record(c, who.actor, bot, report_managers.LIFECYCLE, before, _lifecycle_state(c, bot))
        finally:
            H.VIA.reset(token)
        H.event(c, who.actor, report_managers.EVENT, bot, {"op": op, "manager": H.actor_id(who.actor)})
        return result

    @staticmethod
    def _private_pipelines(c):
        """Legal and Finance are made the moment their owner bot is (pipeline_settings.ensure_private). Best effort in
        its own savepoint: making a bot never fails on it, and the next start tries again."""
        from . import pipeline_settings

        c.execute("SAVEPOINT private_pipelines")
        try:
            pipeline_settings.ensure_private(c)
        except Exception:
            c.execute("ROLLBACK TO private_pipelines")
            logging.getLogger(__name__).exception("private pipelines")
        c.execute("RELEASE private_pipelines")

    def create_bot(self, c, who, body):
        CA.gate(c, who.actor, "bots", "add a bot")
        self.validate_template(body.template)
        if body.template == H.AGENT_OPS_SLUG:  # one Agent Ops: never a second under -2
            body = body.model_copy(update={"slug": H.agent_ops_slug(c)})
        elif body.slug == H.AGENT_OPS_SLUG:
            raise Problem("duplicate", "That slug is Agent Ops'", 409)  # held for the built-in, made or not
        if not body.slug:
            body = body.model_copy(update={"slug": self.pick_slug(c, body.display_name)})
        if body.template and "shared" not in body.model_fields_set:
            from .onboarding import read_cards

            card = next((card for card in read_cards(self.settings) if card["template"] == body.template), {})
            body = body.model_copy(update={"shared": bool(card.get("shared"))})
        self._creator(c, who)
        privileged = who.role == "owner" or self.auth.bot_admin(who)
        pid = H.actor_id(who.actor)
        existing = H.resolve_bot(c, body.slug)
        if existing and existing["state"] == "archived" and body.slug == self.settings.assistant_bot:
            # First run set the assistant aside; adding it later brings the same bot back.
            return self._restore(c, who, body)
        bot_id = H.new_bot_id(body.slug)
        if existing or (bot_id != body.slug and H.bot(c, bot_id)):  # Agent Ops' slug names its first id
            raise Problem("duplicate", "That bot slug already exists", 409)
        if not privileged and (
            self.auth.system_bot(body.slug) or body.slug == "assistant" or body.template == H.AGENT_OPS_SLUG
        ):
            # The company's own bots (the Assistant, Agent Ops, the Librarian, the COO) are added by an owner or an Admin.
            raise Problem(
                "forbidden", "That name is reserved for the company's own bots; ask an owner or an admin", 403
            )
        manager = self._default_manager(c, body)
        if not manager and not privileged and not body.reports_to and body.slug != self.settings.assistant_bot:
            manager = "human:" + pid  # a member's bot hangs under them until they say otherwise
        if manager:
            body = body.model_copy(update={"reports_to": manager})
        body = body.model_copy(
            update={"reports_to": (H.resolve_bot(c, body.reports_to) or {}).get("id", body.reports_to)}
        )
        default = providers.load(c, self.settings) if not body.model else {}
        # No model named and no Team default: the Gateway's default (General, Medium), so a bot is never refused for it.
        choice = self.models.get(body.model or default.get("model") or gateway_tiers.default_model())
        if not choice:
            raise Problem(
                "model",
                "Choose a Team default in Settings > Computers"
                if not body.model
                else "Choose one of the supported models",
                422,
            )
        if body.model:
            # A Team default saved before its model retired still makes bots: only a fresh pick is refused.
            self.refuse_retired(choice)
        effort = self._effort(choice, body.effort or default.get("effort") or None)
        harness = self._harness(choice, getattr(body, "harness", None))
        self._parent(c, bot_id, body.reports_to)
        runner = None
        if body.runner_id and harness in EXTERNAL_HARNESSES:
            raise Problem(
                "harness",
                "A bot run by an external agent has no computer; leave the "
                "computer unassigned and give it an agent credential after saving",
                422,
            )
        if body.runner_id:
            runner = c.execute(
                "SELECT * FROM runners_with_state WHERE id=? AND revoked_at IS NULL", (body.runner_id,)
            ).fetchone()
            if not runner:
                raise Problem("not_found", "Computer is not registered", 404)
        parent = (
            self._config(c, body.reports_to)
            if body.reports_to and not str(body.reports_to).startswith("human:")
            else None
        )
        note = None
        if privileged:
            operator = (
                body.operator or (runner["owner_id"] if runner else None) or (parent["owner_id"] if parent else pid)
            )
        else:
            if body.operator and body.operator != pid:
                raise Problem("forbidden", "You may add bots only under your own name", 403)
            operator = pid
            if parent and not self.auth.bot_manager(c, who, body.reports_to):
                raise Problem("forbidden", "You may put a bot only under a bot you manage, or under yourself", 403)
            if runner and not runner["accepts_member_bots"] and runner["owner_id"] != pid:
                # A member's bot goes on their own computer, or one an admin has opened to members' bots.
                runner, note = (
                    None,
                    (
                        "That computer does not take bots members create, so "
                        + body.display_name
                        + " is registered but not placed. Ask an admin to place it, or to let that "
                        "computer accept members' bots (Settings > Computers)"
                    ),
                )
        if not H.human(c, operator):
            raise Problem("not_found", "Computer operator is not on the roster", 404)
        owners, _ = self._people(c, body.owners or [operator])
        if runner and runner["owner_id"] != operator and privileged:
            raise Problem("operator", "The selected machine belongs to a different operator", 422)
        if note:
            body = body.model_copy(update={"status": "planned"})
        if body.slug == self.settings.assistant_bot and body.thread_mode != "personal":
            raise Problem("thread_mode", self.settings.assistant_name + " must use personal rooms", 422)
        # A bot with a UUID id names its folder on a computer once, from the slug it is made with: a rename keeps the
        # folder (the id is not a name a person reads in a file list). Another bot's checkout may have that name (a bot
        # renamed away from this slug keeps its folder), so it is one no other bot has; its repository is named alike.
        folder = H.free_bot_folder(c, body.slug, bot_id) if bot_id != body.slug else None
        repo = body.repo or folder or ("bot-" + body.slug)
        config = {
            "name": body.slug,
            "display_name": body.display_name,
            "description": body.description,
            "reports_to": body.reports_to,
            "status": body.status,
            "repo": repo,
            "host": "keeper",
            "tasks": "hub",
            "runtime": runtime_of(harness) or choice["runtime"],
            "model": choice["id"],
            "harness": harness,
            "reasoning_effort": effort,
            "thread_mode": body.thread_mode,
            "shared": body.shared,
            "private_tasks_default": (
                body.private_tasks_default
                if "private_tasks_default" in body.model_fields_set
                else self.template_private_default(body.template)
            ),
            "model_managed_by": "cloud",
        }
        if body.compact_at:
            config["compact_at"] = body.compact_at
        if folder:
            config["folder"] = folder
        profiles.apply(config, profiles.DOER, {})
        if body.template:
            config["template"] = body.template
            config.update(self.template_gateway(body.template))
            if privileged:
                config.update(self.template_repo_defaults(body.template))
        if "repo_access_mode" not in config:
            from .repositories import NEW_BOT_ACCESS, new_bot_default

            # A card's access its creator could not give still reaches the bot when it fills a seat (seat_default).
            config.update(NEW_BOT_ACCESS[new_bot_default(c)])
        team = self._team(c, bot_id, config)
        now = H.now()
        c.execute(
            "INSERT INTO bots(id,slug,display_name,effort,state,created_at) VALUES(?,?,?,?,?,?)",
            (bot_id, body.slug, body.display_name, effort, body.status, now),
        )
        if body.status == "paused":
            company_pause.pause_bot(c, who.actor, bot_id)
        c.execute(
            "INSERT INTO bot_config(bot,team,owner_id,owner_ids,description,reports_to,"
            "repo,thread_mode,definition_updated_at,definition_updated_by,bot_owners,created_by) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                bot_id,
                team,
                operator,
                encode(owners),
                body.description,
                body.reports_to,
                repo,
                body.thread_mode,
                now,
                who.actor,
                encode([pid]),
                who.actor,
            ),
        )
        BS.write(c, bot_id, config, now)
        from .agent_subscriptions import seed_owner_pool

        seed_owner_pool(c, bot_id, operator, who.actor, now)
        if body.moved_from.strip():
            from .repositories import note_chosen

            # A bot moving from another server keeps the repository it had there: GitHub made it before this bot, so
            # without this Homes reads it as another company's and the bot commits on its computer only.
            note_chosen(c, repo, self.settings.github_owner)
            H.event(c, who.actor, "bot.moved_in", bot_id, {"from": body.moved_from.strip(), "repo": repo})
        elif body.repo:
            from .repositories import note_named

            # A repository someone named is chosen, as a definition save records it: Tico clones it even when GitHub
            # had it before the bot. The name a form fills in by itself is not (repositories.Homes).
            note_named(c, body.repo, (folder, "bot-" + body.slug), self.settings.github_owner)
        if config.get("repo_access_mode") == "all":
            # The template's repository access (card.yaml), given by default: audited as any change, and not a choice,
            # so a seat's default may still follow it (repositories.untouched).
            access = {"mode": "all", "all_access": config.get("repo_all_access")}
            H.event(c, who.actor, "bot.repos_changed", bot_id, {"before": None, "after": access, "default": True})
        from . import org_hooks

        org_hooks.changed(c)  # a new bot joins the org chart Finance's grants follow (spec 7.5)
        if body.template:
            self._private_pipelines(c)
        if not body.model and config.get("gateway"):
            self._template_gateway_model(c, bot_id, config)
        from .report_order import arrive

        arrive(c, "bot:" + bot_id, body.reports_to)  # a new bot goes last among its manager's reports
        assignment = None
        if runner:
            assignment = self.execution.assign(
                c, who, bot_id, SimpleNamespace(runner_id=runner["id"], expected_generation=0)
            )
        elif body.status == "active" and harness not in EXTERNAL_HARNESSES:
            if placement.auto_place(c, self.execution, bot_id, who):
                assignment = dict(c.execute("SELECT * FROM assignments WHERE bot=?", (bot_id,)).fetchone())
            elif not note:
                note = (
                    "No computer takes "
                    + body.display_name
                    + " yet, so it is on but not running. Add a computer, or ask an "
                    "admin to open one to members' bots (Settings > Computers); it starts on its own when one can take it"
                )
        H.event(
            c,
            who.actor,
            "bot.definition_created",
            bot_id,
            {"operator": operator, "owners": owners, "runner": body.runner_id},
        )
        visible = self.auth.bot_accesses(c, who)
        same_name = [
            r["slug"]
            for r in c.execute(
                "SELECT id,slug FROM bots WHERE display_name=? COLLATE NOCASE AND id<>? AND state<>'archived' ORDER BY slug",
                (body.display_name, bot_id),
            )
            if (visible.get(r["id"]) or {}).get("see")
        ]
        return {
            **self.definition(c, bot_id),
            "owners": owners,
            "assignment": assignment,
            "bot_owners": [pid],
            **({"note": note} if note else {}),
            **(
                {
                    "name_hint": "Also named " + body.display_name + ": " + ", ".join(same_name),
                    "matching_slugs": same_name,
                }
                if same_name
                else {}
            ),
        }

    def register(self, c, who, body):
        """Register a bot with the server, planned, as `who`: the record Agent Ops then builds the repository for.
        Idempotent for the bot's own owners; a slug someone else holds is a 409. The model is the company's
        default until the bot's owner picks one."""
        CA.gate(c, who.actor, "bots", "add a bot")
        self.validate_template(body.template)
        if body.template == H.AGENT_OPS_SLUG:  # one Agent Ops, under its slug: never a second under -2
            if H.bot(c, H.FLEET_MAINTAINER):
                raise Problem("duplicate", "This company has its Agent Ops already", 409)
            body = body.model_copy(update={"slug": H.agent_ops_slug(c)})
        elif body.slug == H.AGENT_OPS_SLUG:
            raise Problem("duplicate", "That slug is Agent Ops'", 409)  # held for the built-in, made or not
        if not body.slug and (asked := self._bot_being_set_up(c, body.template)):
            # Agent Ops left the slug out while working a bot's own "Set up" task: that bot is the one asked for, so it
            # answers (`created: false`, below) and no second one is made under a -2 slug.
            body = body.model_copy(update={"slug": asked})
        if not body.slug:
            name = body.display_name or (self.template_name(body.template) if body.template else "")
            if not name.strip():
                raise Problem("display_name", "Give the bot a name, or a template to take its name from", 422)
            # A name with no Latin letters falls back to the template's name before plain "bot".
            fallback = (slug_from_name(self.template_name(body.template)) if body.template else "") or "bot"
            body = body.model_copy(update={"slug": self.pick_slug(c, name, fallback), "display_name": name})
        existing = H.resolve_bot(c, body.slug)
        if existing:
            if existing["state"] != "archived" and self.auth.bot_manager(c, who, existing["id"]):
                return {
                    **self.definition(c, existing["id"]),
                    "created": False,
                    "bot_owners": BA.owner_ids(self._config(c, existing["id"])["bot_owners"]),
                }
            raise Problem(
                "duplicate",
                "That bot slug already exists"
                + (
                    " and is archived; choose a fresh slug for a new bot. Restore only when asked"
                    if existing["state"] == "archived"
                    else ""
                ),
                409,
            )
        company = providers.load(c, self.settings)
        # `hermes` is the model a bot run by a Hermes profile takes (the profile's own); the record then has a
        # credential instead of a computer (docs/hermes-agents.md).
        named = str(body.model or "").strip().lower()
        wanted = (
            "hermes-profile"
            if named in ("hermes", "hermes-profile")
            else "openclaw-own"
            if named in ("openclaw", "openclaw-own")
            else body.model
        )
        choice = self.models.get(wanted or company.get("model")) or next(
            (m for m in self.models.values() if not m.get("deprecated")), None
        )
        if not choice:
            raise Problem("model", "Choose the company's AI provider first (Settings > Providers)", 422)
        payload = M.BotDefinitionCreate(
            slug=body.slug,
            display_name=body.display_name or body.slug.replace("-", " ").title(),
            description=body.description,
            reports_to=body.reports_to or who.actor,
            status="planned",
            repo="",
            model=choice["id"],
            effort=self._effort(choice, None),
            harness=None,
            owners=[],
            template=body.template,
        )
        result = self.create_bot(c, who, payload)
        bot_id = str(result["id"])  # the bot it made, under the slug it took
        if body.template:
            row = self._config(c, bot_id)
            declared = _json(row["config"], {}) or {}
            declared["template"] = body.template
            from .onboarding import read_cards

            card = next((card for card in read_cards(self.settings) if card["template"] == body.template), {})
            declared["shared"] = bool(card.get("shared"))
            if card.get("session"):
                declared["session"] = card["session"]
            BS.write(c, bot_id, declared)
        self._note_making_task(c, bot_id)
        return {**result, **self.definition(c, bot_id), "created": True}

    @staticmethod
    def _note_making_task(c, bot_id):
        """Agent Ops registering a bot while it works an open task (the one it cites, H.DELEGATION) is making the bot on
        that task: say so in the bot's settings (setup_live.MADE_ON), so the bot counts as being set up and its page
        names the task and any ask on it until it goes live."""
        from .setup_live import MADE_ON

        cited = str((H.DELEGATION.get() or {}).get("cited") or "")
        if not cited or not c.execute("SELECT 1 FROM tasks WHERE id=? AND status='open'", (cited,)).fetchone():
            return
        declared = BS.read(c, bot_id) or {}
        if declared.get("setup_task_id") or declared.get(MADE_ON):
            return
        BS.update(c, bot_id, {MADE_ON: cited})

    @staticmethod
    def _bot_being_set_up(c, template):
        """The slug of the bot whose setup task this call is made for (the task Agent Ops cites, H.DELEGATION), when it is
        still open, the bot is not archived and it is from this template; else None."""
        from .setup_live import bot_of

        cited = str((H.DELEGATION.get() or {}).get("cited") or "")
        bot_id = bot_of(c, cited)[0] if cited else None
        if not bot_id:
            return None
        row = H.bot(c, bot_id)
        if not row or row["state"] == "archived" or (template and BS.read(c, bot_id).get("template") != template):
            return None
        if not c.execute("SELECT 1 FROM tasks WHERE id=? AND status='open'", (cited,)).fetchone():
            return None
        return row["slug"]

    def co_owners(self, c, who, bot, add=(), remove=()):
        """Add or remove co-owners of a bot. Any of its owners may; whoever it reports up to and the Admins
        stay owners whatever this list says."""
        self._manager(c, who, bot)
        config = self._config(c, bot)
        before = BA.owner_ids(config["bot_owners"])
        for pid in add:
            self._people(c, [pid])
        after = [p for p in dict.fromkeys([*before, *add]) if p not in set(remove)]
        if after == before:
            raise Problem("unchanged", "That is already who owns it", 409)
        c.execute("UPDATE bot_config SET bot_owners=?,revision=revision+1 WHERE bot=?", (encode(after), bot))
        self.record(c, who.actor, bot, "co_owners", before, after)
        H.event(c, who.actor, "bot.co_owners_changed", bot, {"before": before, "after": after})
        return {"bot": bot, "bot_owners": self.owner_rows(c, bot), "revision": config["revision"] + 1}

    def owner_rows(self, c, bot, config=None, roster=None):
        """`config` (its bot_config row) and `roster` when the caller has read them already."""
        config = config or self._config(c, bot)
        ids = list(dict.fromkeys([*BA.owner_ids(config["bot_owners"]), config["owner_id"]]))
        roster = roster if roster is not None else self._roster(c)
        return [{"id": i, "name": (P.person(i, roster) or {}).get("name") or i} for i in ids if i]

    def _default_manager(self, c, body):
        """Who a bot with no manager reports to when the company has no assistant to head the
        chart: the owner, so the org chart stays one tree under a person."""
        if body.reports_to or body.slug == self.settings.assistant_bot:
            return None
        assistant = H.bot(c, self.settings.assistant_bot)
        if assistant and assistant["state"] != "archived":
            return None
        owner = self.auth.owner_id(c)
        return "human:" + owner if owner and H.human(c, owner) else None

    def _restore(self, c, who, body):
        """An archived assistant, planned again under the name and description just given. It
        keeps its history; its computer is assigned the way any planned bot's is."""
        bot = (H.resolve_bot(c, body.slug) or {}).get("id", body.slug)
        self.update_bot(
            c,
            who,
            bot,
            M.BotDefinitionUpdate(
                display_name=body.display_name,
                description=body.description,
                status="planned",
                expected_revision=self._config(c, bot)["revision"],
            ),
        )
        return {**self.definition(c, bot), "owners": self._people(c, body.owners)[0], "assignment": None}

    def archive(self, c, who, bot, body):
        CA.gate(c, who.actor, "bots", f"remove {(H.bot(c, bot) or {}).get('slug', bot)}")
        # The assistant, Agent Ops, the Librarian, the Strategy Owner, the General Manager, the Finance Owner, the Design Owner, the Updates
        # Owner, the Automations Owner, the Tools Owner and the Loop Agent are built in: nobody archives them, the owner included.
        if bot in (
            self.settings.assistant_bot,
            "botops",
            "librarian",
            "strategy-owner",
            "general-manager",
            "finance-owner",
            H.DESIGN_OWNER,
            "updates-owner",
            "automations-owner",
            H.TOOLS_OWNER,
            H.LOOP_AGENT,
        ):
            raise Problem(
                "system_bot",
                (
                    self.settings.assistant_name
                    if bot == self.settings.assistant_bot
                    else "Agent Ops"
                    if bot == "botops"
                    else "The Librarian"
                    if bot == "librarian"
                    else "The General Manager"
                    if bot == "general-manager"
                    else "The Finance Owner"
                    if bot == "finance-owner"
                    else "The Design Owner"
                    if bot == H.DESIGN_OWNER
                    else "The Updates Owner"
                    if bot == "updates-owner"
                    else "The Automations Owner"
                    if bot == "automations-owner"
                    else "The Tools Owner"
                    if bot == H.TOOLS_OWNER
                    else "The Loop Agent"
                    if bot == H.LOOP_AGENT
                    else "The " + strategy_bot.name(c)
                )
                + " is built in to every team and cannot be archived or deleted; you can pause or rename it",
                409,
            )
        lifecycle = self.auth.report_lifecycle(c, who, bot, "archive")
        if not lifecycle:
            self._manager(c, who, bot)
        if self._config(c, bot)["revision"] != body.expected_revision:
            raise Problem("version_conflict", "Bot configuration changed; refresh before saving", 409)
        if lifecycle:
            if body.successor:
                raise Problem("forbidden", "A manager bot archives its report without a successor", 403)
            self._report_cap(c, who, "archive", f"archive {(H.bot(c, bot) or {}).get('slug', bot)}")
            return self._report_act(
                c, who, bot, "archive", lambda: archive_bot(c, who.actor, bot, "", revoke_agent=True)
            )
        successor = (H.resolve_bot(c, body.successor) or {}).get("id", body.successor) or ""
        if successor:
            self._manager(c, who, successor)
        return archive_bot(c, who.actor, bot, successor, revoke_agent=getattr(body, "revoke_agent", True))

    def restore(self, c, who, bot):
        """Bring an archived bot back: to the status it had when it was archived (active, paused or planned),
        else planned. Its routines and computer are not restored; an active bot is placed the way any is."""
        lifecycle = self.auth.report_lifecycle(c, who, bot, "restore")
        if not lifecycle:
            CA.gate(c, who.actor, "bots", f"bring back {(H.bot(c, bot) or {}).get('slug', bot)}")
        row = H.bot(c, bot)
        if not row:
            raise Problem("not_found", "Bot not found", 404)
        if not lifecycle:
            self._manager(c, who, bot)
        if row["state"] != "archived":
            raise Problem("not_archived", "This bot is not archived", 409)
        previous = c.execute(
            "SELECT detail FROM events WHERE action='bot.archived' AND target=? ORDER BY created_at DESC LIMIT 1",
            (bot,),
        ).fetchone()
        status = (_json(previous["detail"], {}) or {}).get("previous") if previous else None
        status = status if status in ("active", "paused", "planned") else "planned"
        if lifecycle:
            # The person above the manager brings it back, as their own change: Agent Ops' ask only chose the report.
            self._report_cap(c, who, "archive", f"restore {(H.bot(c, bot) or {}).get('slug', bot)}")
            person = report_managers.person_above(c, H.actor_id(who.actor))
            if not person:
                raise Problem("forbidden", "No person manages this manager bot, so no one can bring a report back", 403)
            person = self.auth.identity_for_actor(c, person)
            return self._report_act(c, who, bot, "restore", lambda: self._restored(c, person, bot, status))
        return self._restored(c, who, bot, status)

    def _restored(self, c, who, bot, status):
        """The restore once its status is chosen: the bot's status back, its shared room and the event."""
        BA.check_live_leaf_invariant(c, bot)
        self.update_bot(
            c, who, bot, M.BotDefinitionUpdate(status=status, expected_revision=self._config(c, bot)["revision"])
        )
        shared_bots.cascade_restore(c, who.actor, bot)
        from . import task_caps

        task_caps.prune_stale(c)
        H.event(c, who.actor, "bot.restored", bot, {"status": status})
        result = {"bot": bot, "status": status, "restored": True}
        from .agents import external_harness, row as agent_row

        if external_harness(c, bot):
            record = agent_row(c, bot)
            result["agent"] = {
                "harness": external_harness(c, bot),
                "credential": bool(record and not record["revoked_at"]),
            }
        return result

    def computer_builds_repository(self, c, bot):
        from .onboarding import read_cards

        declared = _json(self._config(c, bot)["config"], {}) or {}
        return bool(
            declared.get("materialize")
            or any(
                card["template"] == declared.get("template") and card.get("bootstrap")
                for card in read_cards(self.settings)
            )
        )

    def ensure_activation(self, c, who, bot):
        BA.check_live_leaf_invariant(c, bot)
        previous = H.bot(c, bot)["state"]
        c.execute("UPDATE bots SET state='active' WHERE id=?", (bot,))
        try:
            placement.auto_place(c, self.execution, bot, who)
        finally:
            c.execute("UPDATE bots SET state=? WHERE id=?", (previous, bot))
        if bot == H.RELATIONSHIP_WORKER:
            return  # Relationship runs use isolated scratch directories.
        # Branches clone an existing original repository; they never build a separate one.
        branch = shared_bots.source_of(shared_bots.declared(c, bot))
        if not branch and not repository_present(c, bot) and not self.computer_builds_repository(c, bot):
            raise Problem("repository_missing", "Its repository is not built yet. Ask Agent Ops to build it", 409)

    # Agent Ops' own run cannot edit another bot's definition fields directly; the people who manage it do.
    AGENT_OPS_OWN_DEFINITION: frozenset[str] = frozenset()

    def update_bot(self, c, who, bot, body):
        asked = body.model_dump(exclude_unset=True, exclude={"expected_revision", "on_behalf_of"})
        CA.gate(
            c,
            who.actor,
            "instructions",
            f"change {(H.bot(c, bot) or {}).get('slug', bot)}'s instructions or settings: "
            + "; ".join(f"{k} to \"{v}\"" for k, v in asked.items()),
        )
        changed = body.model_fields_set - {"expected_revision", "on_behalf_of"}
        report = self.report_change(c, who, bot, changed)
        own_run = not (who.role == "owner" or self.auth.bot_manager(c, who, bot)) and not report
        if not report:
            self._manager(c, who, bot, agent_ops=True)
        if own_run and changed - self.AGENT_OPS_OWN_DEFINITION:
            raise Problem(
                "forbidden",
                "Agent Ops' own run changes only another bot's contact; "
                + ", ".join(sorted(changed - self.AGENT_OPS_OWN_DEFINITION))
                + " is for the people who manage it",
                403,
            )
        source = shared_bots.source_of(shared_bots.declared(c, bot))
        if source and (H.bot(c, source) or {}).get("state") == "archived":
            raise Problem("original_archived", "Restore the original before changing its branch's status", 409)
        # A branch follows its original's behaviour and controls its own reporting line.
        if body.model_fields_set - {"expected_revision", "on_behalf_of", "status", "reports_to"}:
            shared_bots.refuse_copy(c, bot)
        if "template" in body.model_fields_set:
            self.validate_template(body.template)
        config = self._config(c, bot)
        if config["revision"] != body.expected_revision:
            raise Problem("version_conflict", "Bot configuration changed; refresh before saving", 409)
        before = self.definition(c, bot)
        values = dict(before)
        for field in body.model_fields_set - {"expected_revision", "on_behalf_of"}:
            values[field] = getattr(body, field)
        values["description"] = values.get("description") or ""
        values["repo"] = values.get("repo") or ""
        values["reports_to"] = (H.resolve_bot(c, values.get("reports_to")) or {}).get("id", values.get("reports_to"))
        # Lifting a quarantine has its own route and rules (status_set, quarantine/clear).
        if before.get("status") == "quarantined" and values.get("status") != "quarantined":
            raise Problem("quarantined", "This bot is quarantined; clear the quarantine first", 409)
        self._parent(c, bot, values.get("reports_to"))
        if (
            not own_run
            and not report
            and who.role != "owner"
            and values.get("reports_to")
            and not str(values["reports_to"]).startswith("human:")
        ):
            parent = self._config(c, values["reports_to"])
            if parent["owner_id"] != H.actor_id(who.actor) and not self.auth.manages(
                c, who, "bot", values["reports_to"]
            ):
                raise Problem("forbidden", "The parent bot belongs to a different operator", 403)
        if bot == self.settings.assistant_bot and values["thread_mode"] != "personal":
            raise Problem("thread_mode", self.settings.assistant_name + " must use personal rooms", 422)
        mode_changed = values["thread_mode"] != before["thread_mode"]
        if (
            mode_changed
            and c.execute("SELECT 1 FROM attempts WHERE bot_id=? AND state IN ('leased','running')", (bot,)).fetchone()
        ):
            raise Problem("busy", "Wait for the current bot turn before changing its room type", 409)
        declared = _json(config["config"], {}) or {}
        if values["status"] == "active" and before.get("status") != "active":
            self.ensure_activation(c, who, bot)
        if "session" in body.model_fields_set:
            # Cleared means the default: every task its own session (clients/sessions.py).
            if body.session:
                declared["session"] = body.session
            else:
                declared.pop("session", None)
        if "subtask_session" in body.model_fields_set:
            # Cleared means the default: a subtask continues its parent's session (hubdb.session_root).
            if body.subtask_session:
                declared["subtask_session"] = body.subtask_session
            else:
                declared.pop("subtask_session", None)
        if "review_model" in body.model_fields_set:
            # Cleared or `own` means the default: its own model (check_models.review_default).
            if body.review_model == "check":
                declared["review_model"] = "check"
            else:
                declared.pop("review_model", None)
        if "task_goal" in body.model_fields_set:
            # Cleared means the default: off (execution.task_goal).
            if body.task_goal:
                declared["task_goal"] = body.task_goal
            else:
                declared.pop("task_goal", None)
        if "capture_stream" in body.model_fields_set:
            # A raw provider stream can hold customer text: only an owner turns it on (backend/stream_capture.py).
            if body.capture_stream == "on" and who.role != "owner":
                raise Problem("forbidden", "Only an owner turns on a bot's stream capture", 403)
            if body.capture_stream == "on":
                declared["capture_stream"] = "on"
            else:
                declared.pop("capture_stream", None)
                from .stream_capture import forget_bot

                forget_bot(c, bot)
        if "update_subscriptions" in body.model_fields_set:
            # Its cursors live beside the definition: delivering an update never rewrites the bot (update_feeds).
            picked = [name for name in update_feeds.CATEGORIES if name in (body.update_subscriptions or [])]
            update_feeds.subscribe(c, bot, update_feeds.chosen(declared), picked)
            declared["update_subscriptions"] = picked
        if "shared" in body.model_fields_set:
            declared["shared"] = bool(body.shared)
        if "template" in body.model_fields_set:
            declared["template"] = body.template or ""
        if body.slug and body.slug != before["slug"]:
            self.rename(c, who, bot, body.slug)
        declared.update(
            {
                "name": (H.bot(c, bot) or {}).get("slug", bot),
                "display_name": values["display_name"],
                "description": values["description"],
                "reports_to": values.get("reports_to"),
                "private_tasks_default": values.get("private_tasks_default") is True,
                "status": values["status"],
                "repo": values["repo"],
                "thread_mode": values["thread_mode"],
                "temp": bool(values.get("temp")),
            }
        )
        if (values.get("reports_to") or "") != (before.get("reports_to") or ""):
            from .report_order import arrive

            arrive(c, "bot:" + bot, values.get("reports_to"))  # a new manager's report goes last there
        c.execute("UPDATE bots SET display_name=?,state=? WHERE id=?", (values["display_name"], values["status"], bot))
        if values["status"] == "paused":
            company_pause.pause_bot(c, who.actor, bot)  # its own pause is a hold (backend/holds.py)
        elif before.get("status") == "paused":
            company_pause.resume_bot(c, who.actor, bot)
        if before.get("status") == "paused" and values["status"] == "active":
            # Settings must lift the control API's pause too. An edit to an already-active
            # bot leaves deployment drains intact.
            c.execute("UPDATE bot_control SET draining=0 WHERE bot=?", (bot,))
            H.status_set(c, who.actor, bot, state="active", focus="", reason="Resumed in Settings")
            H.event(c, who.actor, "bot.resume", bot, {"via": "definition"})
        if values["repo"] and values["repo"] != before.get("repo"):
            from .repositories import note_chosen

            note_chosen(c, values["repo"], self.settings.github_owner)  # a person's choice: Tico uses it
        BS.write(c, bot, declared)
        c.execute(
            "UPDATE bot_config SET description=?,reports_to=?,repo=?,thread_mode=?,"
            "definition_updated_at=?,definition_updated_by=?,revision=revision+1 WHERE bot=?",
            (
                values["description"],
                values.get("reports_to"),
                values["repo"],
                values["thread_mode"],
                H.now(),
                who.actor,
                bot,
            ),
        )
        entries = self._entries(c)
        roster = self._roster(c)
        for slug in entries:
            c.execute("UPDATE bot_config SET team=? WHERE bot=?", (P.team_of(slug, entries, roster), slug))
        from . import org_hooks

        org_hooks.changed(c)  # a bot's manager and team are part of the org chart (spec 7.5)
        from . import groups

        groups.leads_follow(c, "bot:" + bot)  # a new manager can take a bot out of the group it leads
        if (values.get("reports_to") or None) != (before.get("reports_to") or None) or (
            before.get("status") == "archived" and values.get("status") != "archived"
        ):
            from . import task_caps

            task_caps.prune_stale(c)
        after = self.definition(c, bot)
        if report:
            self.record(c, who.actor, bot, "identity", self.identity_of(before), self.identity_of(after))
        else:
            self.record(c, who.actor, bot, "definition", before, after)
        H.event(c, who.actor, "bot.definition_changed", bot, {"before": before, "after": after})
        return {**after, "previous_thread_mode": before["thread_mode"]}

    def rename(self, c, who, bot, slug):
        """Give the bot a new slug. Its id stays, so its actor, its references and its history stay with it. A built-in
        bot keeps its slug (code names it by that), and no bot takes a slug or an id another bot answers to."""
        if bot in H.PRODUCT_BOT_SLUGS or bot == self.settings.assistant_bot or self.auth.system_bot(bot):
            raise Problem("slug", "A built-in bot keeps its slug", 422)
        if slug == H.AGENT_OPS_SLUG:
            raise Problem("duplicate", "That slug is Agent Ops'", 409)  # the built-in's, held for it
        other = H.resolve_bot(c, slug)
        if other and other["id"] != bot:
            raise Problem("duplicate", "That bot slug already exists", 409)
        was = H.bot(c, bot)["slug"]
        H.rename_bot(c, bot, slug)
        H.event(c, who.actor, "bot.renamed", bot, {"from": was, "to": slug})

    @staticmethod
    def identity_of(definition):
        """A bot's name and description, the part a manager bot may change of its report (report_managers.NAME_FIELDS)."""
        return {key: definition.get(key) for key in report_managers.NAME_FIELDS}

    def snapshot(self, c, bot, field):
        config = self._config(c, bot)
        if field == "owners":
            return _json(config["owner_ids"], []) if config["owner_ids"] is not None else None
        if field == "access":
            return BA.document(config["access"])
        if field == "co_owners":
            return BA.owner_ids(config["bot_owners"])
        if field == "model":
            declared, row = _json(config["config"], {}), H.bot(c, bot)
            runtime = declared.get("runtime") or ""
            return {
                "model": declared.get("model") or "",
                "runtime": runtime,
                "harness": resolve_harness(declared, runtime),
                "effort": declared.get("reasoning_effort") or row.get("effort") or "",
            }
        if field == report_managers.LIFECYCLE:
            return _lifecycle_state(c, bot)
        if field == "fallback":
            return normalize_fallback((_json(config["config"], {}) or {}).get("fallback"))
        if field == "task_model":
            return task_models.stored(_json(config["config"], {}) or {})
        if field == "compact_at":
            declared = _json(config["config"], {}) or {}
            return compact_at(declared, providers.bot_choice(c, self.settings, declared)[1])
        if field == "output_style":
            return output_style(_json(config["config"], {}) or {})
        if field == "verbosity":
            return verbosity(_json(config["config"], {}) or {})
        if field == start_places.BOT_KEY:
            return start_places.bot_limit(_json(config["config"], {}) or {})
        if field == "profile":
            return profiles.snapshot(_json(config["config"], {}) or {})
        if field == "placement":
            row = c.execute(
                "SELECT a.runner_id,a.generation,r.label,r.owner_id AS runner_operator "
                "FROM assignments a JOIN runners r ON r.id=a.runner_id WHERE a.bot=?",
                (bot,),
            ).fetchone()
            return {
                "runner_id": row["runner_id"] if row else None,
                "generation": row["generation"] if row else 0,
                "operator": config["owner_id"],
                "label": row["label"] if row else "",
            }
        if field == "definition":
            return self.definition(c, bot)
        if field == "identity":
            return self.identity_of(self.definition(c, bot))
        if field == report_managers.KEY:
            return report_managers.switch_on(_json(config["config"], {}) or {})
        if field == "turn_budget":
            from . import turn_budgets

            return turn_budgets.own_for_bot(c, bot)
        raise ValueError(field)

    def record(self, c, actor, bot, field, before, after, transition_id=None):
        if before == after:
            return None
        change_id = H.new_id()
        # `via` says who really made the change for `actor`: Agent Ops, on their request, or the Assistant.
        c.execute(
            "INSERT INTO settings_changes(id,bot,field,before,after,actor,transition_id,created_at,via) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (change_id, bot, field, encode(before), encode(after), actor, transition_id, H.now(), H.VIA.get() or None),
        )
        return change_id

    @staticmethod
    def execution_assignment(c, bot):
        row = c.execute("SELECT runner_id FROM assignments WHERE bot=?", (bot,)).fetchone()
        return row["runner_id"] if row else ""

    def _target(self, c, who, bot, body, verified_repository=None):
        if body.kind == "model":
            choice = self.models.get(body.model)
            if not choice:
                raise Problem("model", "Choose one of the supported models", 422)
            self.refuse_retired(choice)
            current = self.snapshot(c, bot, "model")
            effort = self._effort(choice, getattr(body, "effort", None), current.get("effort"))
            harness = self._harness(choice, getattr(body, "harness", None), current.get("harness"))
            runtime_name = runtime_of(harness) or choice["runtime"]
            # This bot's own sign-in on its computer (backend/readiness.py), never another bot's.
            can = can_run(c, bot, runtime_name, harness=harness, model=choice["id"])
            if can["can_run"] is False:
                raise Problem("runner_not_ready", can["problem"], 409, extra={"fix": can["fix"], "link": can["link"]})
            return {"model": choice["id"], "runtime": runtime_name, "harness": harness, "effort": effort}
        runner = c.execute(
            "SELECT id,label,owner_id,revoked_at,last_seen_at,readiness FROM runners_with_state WHERE id=?",
            (body.runner_id,),
        ).fetchone()
        if not runner or runner["revoked_at"]:
            raise Problem("not_found", "Computer is not registered", 404)
        if who.role != "owner" and runner["owner_id"] != H.actor_id(who.actor):
            raise Problem("forbidden", "Bot administrators may use only their own registered computers", 403)
        if not runner_online.is_online(runner["last_seen_at"]):
            raise Problem("runner_not_ready", "The destination computer is offline", 409)
        # A runner reports only on bots already assigned to it, so a bot's first placement has
        # nothing to be ready yet: assigning it is what makes the runner set its repository up.
        if c.execute("SELECT 1 FROM assignments WHERE bot=?", (bot,)).fetchone():
            readiness = readiness_document(runner["readiness"])
            if readiness.get("schema_version") != 1:
                raise Problem("runner_not_ready", "Update the destination runner before moving this bot", 409)
            # The runner reports what the bot runs on, not what is stored: a bot on the company
            # default stores neither.
            desired = providers.fill(providers.load(c, self.settings), _json(self._config(c, bot)["config"], {}) or {})
            detail = readiness.get("bots", {}).get(bot)
            if not isinstance(detail, dict):
                # A computer that does not host the bot has no report on it, so it is judged by whether it can
                # run the bot's runtime. The move is what makes its runner clone the repository from GitHub,
                # which is refused when GitHub does not hold that history.
                if not readiness.get("runtimes"):
                    raise Problem("runner_not_ready", "Update the destination runner before moving this bot", 409)
                can = can_run(
                    c,
                    bot,
                    str(desired.get("runtime") or ""),
                    runner=runner["id"],
                    harness=str(desired.get("harness") or ""),
                    model=str(desired.get("model") or ""),
                )
                if can["can_run"] is False:
                    raise Problem(
                        "runner_not_ready", can["problem"], 409, extra={"fix": can["fix"], "link": can["link"]}
                    )
                source = self.execution_assignment(c, bot)
                blocked = (
                    stranded(c, self.store.settings, bot, source, runner["id"], verified_repository) if source else ""
                )
                if blocked:
                    raise Problem("repository_unpublished", blocked, 409)
                return {"runner_id": runner["id"], "label": runner["label"], "owner_id": runner["owner_id"]}
            if str(detail.get("runtime") or "") != str(desired.get("runtime") or "") or str(
                detail.get("model") or ""
            ) != str(desired.get("model") or ""):
                raise Problem(
                    "runner_not_ready",
                    "The destination configuration differs from the server; wait for its next heartbeat",
                    409,
                )
            if detail.get("ready") is not True:
                # A destination with no checkout has nothing to report ready until it is assigned: assigning is what
                # makes its runner clone the repository. That is fine when GitHub holds the history, and a
                # refusal that names the cause when it does not.
                source = self.execution_assignment(c, bot)
                other = [p for p in detail.get("problems") or [] if p not in MISSING_REPOSITORY]
                if source and detail.get("repository_present") is False and not other:
                    blocked = stranded(c, self.store.settings, bot, source, runner["id"], verified_repository)
                    if blocked:
                        raise Problem("repository_unpublished", blocked, 409)
                    from .execution import revoked_repository

                    if _reported(c, source, bot)[1].get("published") is True or (
                        verified_repository and verified_repository == revoked_repository(c, self.store.settings, bot)
                    ):
                        return {"runner_id": runner["id"], "label": runner["label"], "owner_id": runner["owner_id"]}
                raise Problem(
                    "runner_not_ready",
                    (detail.get("problems") or ["The destination computer is not ready for this bot"])[0],
                    409,
                )
        return {"runner_id": runner["id"], "label": runner["label"], "owner_id": runner["owner_id"]}

    def begin(self, c, who, bot, body, undo_change_id=None, *, verified_repository=None):
        CA.gate(c, who.actor, "cost", f"change {(H.bot(c, bot) or {}).get('slug', bot)}'s model or harness")
        self._manager(c, who, bot, report="model" if body.kind == "model" else None)
        if body.kind == "model":
            shared_bots.refuse_copy(c, bot)
        config = self._config(c, bot)
        if config["revision"] != body.expected_revision:
            raise Problem("version_conflict", "Bot configuration changed; refresh before preparing the change", 409)
        target = self._target(c, who, bot, body, verified_repository)
        field = "model" if body.kind == "model" else "placement"
        current = self.snapshot(c, bot, field)
        unchanged = (field == "model" and current == target) or (
            field == "placement" and current["runner_id"] == target["runner_id"]
        )
        if unchanged:
            raise Problem("unchanged", "That setting is already selected", 409)
        if field == "placement" and current["generation"] != body.expected_generation:
            raise Problem("version_conflict", "Machine assignment changed; refresh before preparing the move", 409)

        transition_id, now = H.new_id(), H.now()
        c.execute(
            "INSERT INTO bot_transitions(id,bot,kind,target,requested_by,expected_revision,"
            "expected_generation,state,undo_change_id,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                transition_id,
                bot,
                body.kind,
                encode(target),
                who.actor,
                body.expected_revision,
                body.expected_generation,
                "preparing",
                undo_change_id,
                now,
                now,
            ),
        )

        # The change applies at once. The bot's session is the bot's runtime's business: the
        # hub asks for no checkpoint turn and rebuilds nothing; a bot that wants what was said
        # before reads it with `tico conversation show`.
        c.execute("UPDATE bot_transitions SET state='prepared',updated_at=? WHERE id=?", (H.now(), transition_id))
        self._apply(
            c,
            who,
            c.execute("SELECT * FROM bot_transitions WHERE id=?", (transition_id,)).fetchone(),
            verified_repository=verified_repository,
        )
        return self.get(c, who, transition_id)

    def _apply(self, c, who, transition, *, verified_repository=None):
        self._manager(c, who, transition["bot"], report=self._transition_scope(transition))
        # begin checked the revision in this same write, just before it made the transition.
        config = self._config(c, transition["bot"])
        self.execution.expire(c)
        target, bot, field = _json(transition["target"], {}), transition["bot"], transition["kind"]
        field = "model" if field == "model" else "placement"
        # A move takes the bot's turns off their computer, so it waits for them. A model change does not: a turn that
        # is out finishes on the model its claim handed it, and the next turn runs on the new one. A person must be
        # able to move a rate-limited bot off its spent model while a retry is running (Dev 334).
        if (
            field == "placement"
            and c.execute("SELECT 1 FROM attempts WHERE bot_id=? AND state IN ('leased','running')", (bot,)).fetchone()
        ):
            raise Problem("busy", "Wait for the current bot turn to finish", 409)
        before = self.snapshot(c, bot, field)
        c.execute("SAVEPOINT apply_bot_transition")
        try:
            if field == "model":
                from .execution import lift_after_model_change, model_choice

                was = model_choice(c, self.settings, bot)
                declared = _json(config["config"], {})
                # A Settings choice is the live authority. The checked-in manifest remains
                # the bootstrap default, but must not make the runner reject an intentional
                # model change on its next heartbeat.
                declared.update(
                    {
                        "model": target["model"],
                        "runtime": target["runtime"],
                        "harness": target.get("harness") or runtime_of(target["runtime"]) or target["runtime"],
                        "reasoning_effort": target["effort"],
                        "model_managed_by": "cloud",
                    }
                )
                BS.write(c, bot, declared)
                c.execute("UPDATE bot_config SET revision=revision+1 WHERE bot=?", (bot,))
                c.execute("UPDATE bots SET effort=? WHERE id=?", (target["effort"], bot))
                from .model_login import hold_removals

                hold_removals(c, self.settings)
                # The limit was the old model's: the new one starts on the queued work now, unless it waits on the
                # same spent login or Gateway key.
                lift_after_model_change(c, self.settings, who.actor, bot, was)
            else:
                runner = c.execute(
                    "SELECT * FROM runners_with_state WHERE id=? AND revoked_at IS NULL", (target["runner_id"],)
                ).fetchone()
                if not runner:
                    raise Problem("not_found", "The destination computer is no longer registered", 409)
                current = c.execute("SELECT * FROM assignments WHERE bot=?", (bot,)).fetchone()
                generation = current["generation"] if current else 0
                if generation != transition["expected_generation"]:
                    raise Problem(
                        "version_conflict", "Machine assignment changed while the change was being prepared", 409
                    )
                c.execute("UPDATE bot_config SET owner_id=? WHERE bot=?", (runner["owner_id"], bot))
                self.execution.assign(
                    c,
                    who,
                    bot,
                    SimpleNamespace(runner_id=runner["id"], expected_generation=generation),
                    verified_repository=verified_repository,
                )
                c.execute("UPDATE bot_config SET revision=revision+1 WHERE bot=?", (bot,))
            reset = self.reset_sessions(c, bot)
            after = self.snapshot(c, bot, field)
            self.record(c, who.actor, bot, field, before, after, transition["id"])
            if transition["undo_change_id"]:
                c.execute(
                    "UPDATE settings_changes SET undone_by=?,undone_at=? WHERE id=? AND undone_at IS NULL",
                    (who.actor, H.now(), transition["undo_change_id"]),
                )
            now = H.now()
            c.execute(
                "UPDATE bot_transitions SET state='applied',error=NULL,updated_at=?,applied_at=? WHERE id=?",
                (now, now, transition["id"]),
            )
            H.event(
                c,
                who.actor,
                "bot.transition_applied",
                bot,
                {
                    "transition": transition["id"],
                    "kind": transition["kind"],
                    "sessions_reset": reset,
                },
            )
            c.execute("RELEASE apply_bot_transition")
        except Exception:
            c.execute("ROLLBACK TO apply_bot_transition")
            c.execute("RELEASE apply_bot_transition")
            raise

    def get(self, c, who, transition_id):
        transition = c.execute("SELECT * FROM bot_transitions WHERE id=?", (transition_id,)).fetchone()
        if not transition:
            raise Problem("not_found", "Prepared change not found", 404)
        self._manager(c, who, transition["bot"], report=self._transition_scope(transition))
        value = dict(transition)
        value["target"] = _json(value.pop("target"), {})
        if value["state"] == "applied":
            # What the bot runs on now, checked on the computer it is on now (a model change or a move).
            effective = providers.fill(
                providers.load(c, self.settings), _json(self._config(c, transition["bot"])["config"], {}) or {}
            )
            value["readiness"] = absolute(
                can_run(
                    c,
                    transition["bot"],
                    effective.get("runtime") or "",
                    harness=effective.get("harness") or "",
                    model=effective.get("model") or "",
                ),
                self.settings.public_url,
            )
        return value

    def history(self, c, who, limit=100, bot="", before=""):
        """One page of the settings changes the caller may see, newest first, and `next_before` for the page after it.
        The owner sees every change. A person who manages a bot sees only the changes its manager bots made to the bots
        they manage (via `report_manager`). Anyone else sees none. `bot` keeps to one bot; `before` (a page's
        `next_before`) keeps to older changes. The page is at most HISTORY_PAGE_BYTES as it is sent; a change too big
        for a page comes without its values."""
        if who.role not in ("owner", "human"):
            raise Problem(
                "forbidden", "Only the owner, or a person who manages the bot, sees its settings changes", 403
            )
        bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
        owner = who.role == "owner"
        limit = max(1, min(int(limit), 200))
        # The bots first: a caller who manages none reads no change at all, and anyone else reads only theirs.
        bots = None if owner and not bot else self._history_bots(c, who, bot)
        rows = self._history_rows(c, owner, bots, before, limit)
        changes = [self._history_change(c, row, owner) for row in rows[:limit]]
        actor_names.annotate(c, changes)
        # What the page takes besides its changes: its keys, and a cursor as long as an id.
        room = HISTORY_PAGE_BYTES - _bytes({"changes": [], "next_before": H.new_id()})
        for value in changes:
            if _bytes(value) + 1 > room:
                # Bigger than a page on its own (a long list of people, say): sent without its values. It is still
                # taken, so the page moves on past it.
                value.update(before=None, after=None, truncated=True)
        changes = _fit(changes, room)[0]
        return self._page(c, rows, changes)

    def _history_change(self, c, row, owner):
        """A settings change with what the page says about it (`can_undo`); `history` fits it afterwards."""
        value = dict(row)
        value["before"], value["after"] = _json(value.pop("before")), _json(value.pop("after"))
        try:
            current = self.snapshot(c, row["bot"], row["field"])
        except (ValueError, Problem, TypeError, KeyError):
            # A field an older release wrote, or a bot deleted since: history still shows it.
            current = None
        # The owner's own list, and a change a manager bot made to its report (anyone who manages the bot may undo it).
        owners_undo = (
            row["field"] in ("owners", "co_owners", "model", "placement", "fallback", "access", "profile")
            # A profile change from a bot that had none has nothing to go back to (undo: 409).
            and (row["field"] != "profile" or bool((value["before"] or {}).get("profile")))
        )
        value["can_undo"] = bool(
            not row["undone_at"] and current == value["after"] and ((owner and owners_undo) or self._report_undo(row))
        )
        value["truncated"] = False
        return value

    def _page(self, c, rows, changes):
        """The page as it is sent: its names are added (they are bytes too), then, while it is over a page, its last
        change goes to the next page. A lone change still over a page comes without its values."""
        while True:
            page = {
                "changes": changes,
                "next_before": changes[-1]["id"] if len(rows) > len(changes) else None,
            }
            actor_names.annotate(c, page)
            if _bytes(page) <= HISTORY_PAGE_BYTES:
                return page
            if len(changes) > 1:
                changes.pop()
            elif changes[0]["truncated"]:
                return page
            else:
                changes[0].update(before=None, after=None, truncated=True)

    @staticmethod
    def _history_rows(c, owner, bots, before, limit):
        """The newest `limit` + 1 changes the caller may see, newest first (`bots` None: every bot's). Each bot is its
        own query, an index seek (`settings_changes_bot_id`, or `settings_changes_bot_via_id` for a person's view) in
        id order within a timestamp, that reads at most `limit` + 1 rows, so a bot's ordinary history is never read by a
        person who sees none of it."""
        rows = []
        for slug in [None] if bots is None else bots:
            where, args = [], []
            if not owner:
                where.append("via=?")
                args.append(report_managers.VIA)
            if slug is not None:
                where.append("bot=?")
                args.append(slug)
            if before:
                where.append("(created_at,id) < (SELECT created_at,id FROM settings_changes WHERE id=?)")
                args.append(before)
            sql = "SELECT * FROM settings_changes" + (" WHERE " + " AND ".join(where) if where else "")
            rows += c.execute(sql + " ORDER BY created_at DESC, id DESC LIMIT ?", (*args, limit + 1)).fetchall()
        return sorted(rows, key=lambda row: (row["created_at"], row["id"]), reverse=True)[: limit + 1]

    def _history_bots(self, c, who, bot):
        """The bots whose settings changes the caller may see, as a list that may be empty: the one named, else every
        bot, kept to those the caller manages (`Auth.bot_manager`)."""
        slugs = [bot] if bot else [row["bot"] for row in read_cache.configs(c)]
        return [slug for slug in slugs if self.auth.bot_manager(c, who, slug)]

    @staticmethod
    def _report_undo(row):
        """Whether a change is one a manager bot made to its report, which anyone who manages the bot may undo."""
        return row["via"] == report_managers.VIA and row["field"] in REPORT_UNDO

    def may_undo(self, c, who, change):
        """Whether `who` may undo this settings change. The owner undoes any change. A person who manages the bot undoes
        what its manager bot changed on it, and what their own Assistant changed for them as themselves (the same right
        that made it, held now)."""
        if who.role == "owner":
            return True
        if not self.auth.bot_manager(c, who, change["bot"]):
            return False
        return self._report_undo(change) or (change["via"] == "assistant" and change["actor"] == who.actor)

    def _undoer(self, c, who, change):
        if not self.may_undo(c, who, change):
            raise Problem(
                "forbidden",
                "Only the owner may undo this settings change; a person who manages the bot may "
                "undo what its manager bot changed, and what their own Assistant changed for them",
                403,
            )

    def undo(self, c, who, change_id, body):
        change = c.execute("SELECT * FROM settings_changes WHERE id=?", (change_id,)).fetchone()
        if not change:
            raise Problem("not_found", "Settings change not found", 404)
        self._undoer(c, who, change)
        config = self._config(c, change["bot"])
        if config["revision"] != body.expected_revision:
            raise Problem("version_conflict", "Bot settings changed; refresh before undoing", 409)
        before, after = _json(change["before"]), _json(change["after"])
        if change["undone_at"] or self.snapshot(c, change["bot"], change["field"]) != after:
            raise Problem("not_latest", "A newer change replaced this value, so it cannot be undone directly", 409)
        self.execution.expire(c)
        if (
            change["field"] == "placement"
            and c.execute(
                "SELECT 1 FROM attempts WHERE bot_id=? AND state IN ('leased','running')", (change["bot"],)
            ).fetchone()
        ):
            raise Problem("busy", "Wait for the current bot turn to finish before undoing", 409)
        bot = change["bot"]
        if change["field"] == "owners":
            owner_json = None if before is None else encode(before)
            c.execute("UPDATE bot_config SET owner_ids=?,revision=revision+1 WHERE bot=?", (owner_json, bot))
            restored = self.snapshot(c, bot, "owners")
            self.record(c, who.actor, bot, "owners", after, restored)
            c.execute("UPDATE settings_changes SET undone_by=?,undone_at=? WHERE id=?", (who.actor, H.now(), change_id))
            H.event(c, who.actor, "settings.undo", bot, {"change": change_id, "field": change["field"]})
            return {"undone": True, "bot": bot, "field": change["field"], "revision": config["revision"] + 1}
        if change["field"] == "co_owners":
            c.execute("UPDATE bot_config SET bot_owners=?,revision=revision+1 WHERE bot=?", (encode(before), bot))
            self.record(c, who.actor, bot, "co_owners", after, before)
            c.execute("UPDATE settings_changes SET undone_by=?,undone_at=? WHERE id=?", (who.actor, H.now(), change_id))
            H.event(c, who.actor, "settings.undo", bot, {"change": change_id, "field": change["field"]})
            return {"undone": True, "bot": bot, "field": change["field"], "revision": config["revision"] + 1}
        if change["field"] == "access":
            restored_doc = BA.document(before)
            if BA.is_private(restored_doc) and BA.has_reports(c, bot):
                raise Problem(
                    "private_has_reports",
                    "A private bot cannot have direct reports; reparent its reports first",
                    422,
                )
            c.execute("UPDATE bot_config SET access=?,revision=revision+1 WHERE bot=?", (BA.stored(restored_doc), bot))
            restored = self.snapshot(c, bot, "access")
            self.record(c, who.actor, bot, "access", after, restored)
            c.execute("UPDATE settings_changes SET undone_by=?,undone_at=? WHERE id=?", (who.actor, H.now(), change_id))
            H.event(c, who.actor, "settings.undo", bot, {"change": change_id, "field": change["field"]})
            return {"undone": True, "bot": bot, "field": change["field"], "revision": config["revision"] + 1}
        if change["field"] == "model":
            if before.get("model") not in self.models:
                raise Problem("not_reversible", "The previous model is no longer in the supported model list", 409)
            return self.begin(
                c,
                who,
                bot,
                SimpleNamespace(
                    kind="model",
                    model=before["model"],
                    effort=before.get("effort"),
                    harness=before.get("harness"),
                    runner_id=None,
                    expected_revision=body.expected_revision,
                    expected_generation=0,
                ),
                undo_change_id=change_id,
            )
        if change["field"] == "placement":
            if not before.get("runner_id"):
                raise Problem("not_reversible", "There was no previous computer to restore", 409)
            runner = c.execute(
                "SELECT * FROM runners_with_state WHERE id=? AND revoked_at IS NULL", (before["runner_id"],)
            ).fetchone()
            if not runner:
                raise Problem("not_reversible", "The previous computer is no longer registered", 409)
            current = c.execute("SELECT * FROM assignments WHERE bot=?", (bot,)).fetchone()
            return self.begin(
                c,
                who,
                bot,
                SimpleNamespace(
                    kind="machine",
                    model=None,
                    harness=None,
                    runner_id=runner["id"],
                    expected_revision=body.expected_revision,
                    expected_generation=current["generation"] if current else 0,
                ),
                undo_change_id=change_id,
            )
        if change["field"] == "fallback":
            return self.set_fallback(
                c,
                who,
                bot,
                SimpleNamespace(
                    fallback=SimpleNamespace(**before) if before else None, expected_revision=body.expected_revision
                ),
                undo_change_id=change_id,
            )
        if change["field"] == start_places.BOT_KEY:
            return self.set_turns_at_once(
                c,
                who,
                bot,
                SimpleNamespace(turns_at_once=before, expected_revision=body.expected_revision),
                undo_change_id=change_id,
            )
        if change["field"] == "profile":
            if not (before or {}).get("profile"):
                raise Problem("not_reversible", "The bot had no profile before this change", 409)
            if before["profile"] == profiles.CUSTOM and self.snapshot(c, bot, "profile")["profile"] != profiles.CUSTOM:
                raise Problem(
                    "not_reversible",
                    "Its own wake rules were deleted when it left Custom; choose Custom "
                    "again to start from a profile's rows",
                    409,
                )
            return profiles.set_profile(
                self,
                c,
                who,
                bot,
                SimpleNamespace(
                    profile=before["profile"],
                    expected_revision=body.expected_revision,
                    confirm_drop_rules=True,
                    **{k: v for k, v in (before.get("options") or {}).items()},
                ),
                undo_change_id=change_id,
            )
        if change["field"] == "identity":
            self.update_bot(
                c,
                who,
                bot,
                M.BotDefinitionUpdate(
                    display_name=before["display_name"],
                    description=before["description"],
                    expected_revision=body.expected_revision,
                ),
            )
            c.execute("UPDATE settings_changes SET undone_by=?,undone_at=? WHERE id=?", (who.actor, H.now(), change_id))
            H.event(c, who.actor, "settings.undo", bot, {"change": change_id, "field": change["field"]})
            return {"undone": True, "bot": bot, "field": change["field"], "revision": config["revision"] + 1}
        if change["field"] == "turn_budget":
            from . import turn_budgets

            return turn_budgets.set_bot(
                self,
                c,
                who,
                bot,
                SimpleNamespace(
                    model_fields_set=set(turn_budgets.KEYS),
                    expected_revision=body.expected_revision,
                    **{key: (before or {}).get(key) for key in turn_budgets.KEYS},
                ),
                undo_change_id=change_id,
            )
        if change["field"] == report_managers.LIFECYCLE:
            # A manager bot's create or restore is undone by archiving the bot; its archive, by restoring it.
            if not before or before.get("state") == "archived":
                self.archive(
                    c,
                    who,
                    bot,
                    SimpleNamespace(expected_revision=body.expected_revision, successor="", revoke_agent=True),
                )
            else:
                self.restore(c, who, bot)
            c.execute("UPDATE settings_changes SET undone_by=?,undone_at=? WHERE id=?", (who.actor, H.now(), change_id))
            H.event(c, who.actor, "settings.undo", bot, {"change": change_id, "field": change["field"]})
            return {"undone": True, "bot": bot, "field": change["field"], "revision": config["revision"] + 1}
        if change["field"] == "task_model":
            # Every field is named, so the undo restores the record it replaced, nulls included.
            restored = before and SimpleNamespace(
                harness=before.get("harness") or None,
                model=before.get("model") or None,
                effort=before.get("reasoning_effort") or None,
                compact_at=before.get("compact_at"),
                model_fields_set={"harness", "model", "effort", "compact_at"},
            )
            return self.set_task_model(
                c,
                who,
                bot,
                SimpleNamespace(
                    task_model=restored or None,
                    expected_revision=body.expected_revision,
                    model_fields_set={"task_model", "expected_revision"},
                ),
                undo_change_id=change_id,
            )
        raise Problem("not_reversible", "This settings change cannot be undone", 409)

    def team_names(self, c):
        """{group id: name}: the groups a person or bot can be in, and so the ones an access list can name."""
        roster = self._roster(c)
        names = {tid: tid.replace("-", " ").title() for tid in roster.get("teams") or {}}
        for gid, group in (roster.get("org_groups") or {}).items():
            names[gid] = group.get("name") or gid
        for person in roster.get("people") or []:
            if person.get("team"):
                names.setdefault(person["team"], person["team"].replace("-", " ").title())
        return names

    def access(self, c, who, bot):
        """Who may see, read and write to this bot, for the people who manage it."""
        from . import teammate_access

        self._manager(c, who, bot)
        config = self._config(c, bot)
        return {
            "bot": bot,
            **BA.document(config["access"]),
            "revision": config["revision"],
            "you": self.auth.bot_access(c, who, bot),
            "teams": teammate_access.group_choices(c, who, self.team_names(c), self.auth),
        }

    def set_access(self, c, who, bot, body):
        self._manager(c, who, bot)
        config = self._config(c, bot)
        if config["revision"] != body.revision:
            raise Problem("version_conflict", "Bot configuration changed; refresh before saving access", 409)
        roster = self._roster(c)
        people = {p["id"] for p in roster.get("people") or []} | {h["id"] for h in H.humans(c)}
        asked = body.model_dump(exclude={"revision"})
        for level in BA.LEVELS:  # a bot named by slug or by id; the access document keeps ids
            if isinstance(asked.get(level), dict):
                asked[level]["bots"] = [
                    (H.resolve_bot(c, ref) or {}).get("id", ref) for ref in asked[level].get("bots") or []
                ]
        doc = BA.parse(asked, people, set(self.team_names(c)), {row["id"] for row in H.bot_roster(c)})
        if BA.is_private(doc) and BA.has_reports(c, bot):
            raise Problem(
                "private_has_reports",
                "A private bot cannot have direct reports; reparent its reports first",
                422,
            )
        before = self.snapshot(c, bot, "access")
        if before == doc:
            raise Problem("unchanged", "That is already who has access", 409)
        c.execute("UPDATE bot_config SET access=?,revision=revision+1 WHERE bot=?", (BA.stored(doc), bot))
        if rooms.thread_mode(c, bot) == rooms.SHARED:
            rooms.sync_shared_room(c, self.auth, bot)
        self.record(c, who.actor, bot, "access", before, doc)
        H.event(c, who.actor, "bot.access_changed", bot, {"before": BA.summary(before), "after": BA.summary(doc)})
        if who.role == "owner":
            from . import access as owner_access

            owner_access.clear_bot_access_notice(c)
        return {"bot": bot, **doc, "revision": config["revision"] + 1}

    def set_manages_reports(self, c, who, bot, body):
        """Whether this bot changes its direct reports (report_managers). A person who manages the bot turns it on or
        off; with the owner's team rule `managers_manage_reports` off, no bot does, whatever this says."""
        self._manager(c, who, bot)
        config = self._config(c, bot)
        if config["revision"] != body.expected_revision:
            raise Problem("version_conflict", "Bot configuration changed; refresh before saving", 409)
        declared = _json(config["config"], {}) or {}
        before = report_managers.switch_on(declared)
        if before == body.manages_reports:
            raise Problem("unchanged", "That setting is already selected", 409)
        declared[report_managers.KEY] = body.manages_reports
        BS.write(c, bot, declared)
        c.execute("UPDATE bot_config SET revision=revision+1 WHERE bot=?", (bot,))
        self.record(c, who.actor, bot, report_managers.KEY, before, body.manages_reports)
        H.event(c, who.actor, "bot.manages_reports_changed", bot, {"before": before, "after": body.manages_reports})
        return {"bot": bot, "manages_reports": body.manages_reports, "revision": config["revision"] + 1}

    @staticmethod
    def _transition_scope(transition):
        """The scope a manager bot needs for a transition: a model change may be a report's (report_managers); a move is
        never one, so only the people who manage the bot make it."""
        return "model" if transition["kind"] == "model" else None

    def set_fallback(self, c, who, bot, body, undo_change_id=None):
        CA.gate(c, who.actor, "cost", f"change {(H.bot(c, bot) or {}).get('slug', bot)}'s fallback model")
        self._manager(c, who, bot)
        shared_bots.refuse_copy(c, bot)
        config = self._config(c, bot)
        if config["revision"] != body.expected_revision:
            raise Problem("version_conflict", "Bot configuration changed; refresh before saving", 409)
        choice_body = body.fallback
        if choice_body is None:
            target = None
        else:
            if isinstance(choice_body, dict):
                model_id, harness_id = choice_body.get("model"), choice_body.get("harness")
                effort_id = choice_body.get("effort") or choice_body.get("reasoning_effort")
                compact = choice_body.get("compact_at")
            else:
                model_id, harness_id = choice_body.model, choice_body.harness
                effort_id = getattr(choice_body, "effort", None) or getattr(choice_body, "reasoning_effort", None)
                compact = getattr(choice_body, "compact_at", None)
            if not HARNESS_BY_ID.get(harness_id):
                raise Problem("harness", "Choose one of the supported harnesses", 422)
            choice = self.models.get(model_id)
            if not choice:
                raise Problem("model", "Choose one of the supported models", 422)
            self.refuse_retired(choice)
            harness = self._harness(choice, harness_id)
            effort = self._effort(choice, effort_id)
            target = {
                "harness": harness,
                "model": choice["id"],
                "reasoning_effort": effort,
                "runtime": runtime_of(harness),
            }
            if compact:
                # Its own window while on the fallback; none is "Same as bot" (providers.with_compact_default).
                target["compact_at"] = compact
        before = self.snapshot(c, bot, "fallback")
        declared = _json(config["config"], {}) or {}
        # A fallback saved on a retired harness reads as none, but clearing it still deletes what is stored.
        if before == target and not (target is None and declared.get("fallback")):
            raise Problem("unchanged", "That fallback is already selected", 409)
        if target is None:
            declared.pop("fallback", None)
        else:
            declared["fallback"] = target
        BS.write(c, bot, declared)
        c.execute("UPDATE bot_config SET revision=revision+1 WHERE bot=?", (bot,))
        after = self.snapshot(c, bot, "fallback")
        self.record(c, who.actor, bot, "fallback", before, after)
        if undo_change_id:
            c.execute(
                "UPDATE settings_changes SET undone_by=?,undone_at=? WHERE id=? AND undone_at IS NULL",
                (who.actor, H.now(), undo_change_id),
            )
        H.event(c, who.actor, "bot.fallback_changed", bot, {"before": before, "after": after})
        return {"bot": bot, "fallback": after, "revision": config["revision"] + 1}

    def set_task_model(self, c, who, bot, body, undo_change_id=None):
        """What the bot's tasks run on (backend/task_models.py): a harness, model, effort and context length, each
        optional on its own. No model means the bot's own model, so an effort or context length can be set alone; the
        effort is checked against the bot's own model then. Null clears all of it. Only this key changes: the bot's own
        model, and so its sessions, stay as they are. A model the bot's computer cannot run is saved all the same, and
        its tasks run on the bot's model until it can: the answer's `readiness` says so now.

        A saved held model (Dev 693) is the exception: a save with no model, or the same one, keeps it, and a different
        held model is refused. For that model a field the save leaves out (effort, context length) is kept, a context
        length sent as null clears it, a null effort keeps the held model's effort, and a harness with no model is
        refused. Sending `task_model` as null clears the whole setting, held or not; leaving it out names no model, so on
        the held model it keeps it."""
        CA.gate(c, who.actor, "cost", f"change the model {(H.bot(c, bot) or {}).get('slug', bot)}'s tasks run on")
        self._manager(c, who, bot, report="task_model")
        shared_bots.refuse_copy(c, bot)
        config = self._config(c, bot)
        if config["revision"] != body.expected_revision:
            raise Problem("version_conflict", "Bot configuration changed; refresh before saving", 409)
        chosen = body.task_model
        before = self.snapshot(c, bot, "task_model")
        # The saved task model: a held row that is it stays editable (Dev 693). A save that sends no model, or the same
        # one, keeps it; a save that picks another held model is still refused.
        kept = (before or {}).get("model") or ""
        saved = self.models.get(kept) if kept else None
        held = bool(saved and saved.get("held"))
        # An undo restores the record a save replaced. A record that named no model was the bot's own model, not the held
        # one the save added, so the held rule does not keep the held model for it.
        if undo_change_id and chosen is not None and not chosen.model:
            held = False
        # A body that leaves `task_model` out names no model, so on the saved held model it keeps it, as `{}` does. An
        # explicit null still clears the whole setting. The undo below names every field it sends.
        if chosen is None and held and "task_model" not in body.model_fields_set:
            chosen = M.BotTaskChoice()
        if held and chosen is not None and chosen.harness and not chosen.model:
            raise Problem("harness", "Choose a task model to pick a harness for it", 422)
        # A null task model clears all of it. A body that names nothing clears a task model that is not held; on the
        # saved held model it is a save with no model, which keeps it (below).
        if chosen is None or not (chosen.model or chosen.effort or chosen.compact_at or held):
            target = None
        elif chosen.model:
            choice = self.models.get(chosen.model)
            if not choice:
                raise Problem("model", "Choose one of the supported models", 422)
            self.refuse_retired(choice, kept)
            same = before if held and choice["id"] == kept else {}
            harness = self._harness(choice, chosen.harness, same.get("harness"))
            target = {
                "harness": harness,
                "model": choice["id"],
                "reasoning_effort": self._effort(choice, chosen.effort, same.get("reasoning_effort")),
                "runtime": runtime_of(harness) or choice["runtime"],
                "compact_at": task_models.kept_context(chosen, same),
            }
        elif held:
            # An effort or context length alone: the saved held model stays, with the harness, effort and context
            # length it has unless the save names them.
            harness = self._harness(saved, None, before.get("harness"))
            target = {
                "harness": harness,
                "model": kept,
                "reasoning_effort": self._effort(saved, chosen.effort, before.get("reasoning_effort")),
                "runtime": runtime_of(harness) or saved["runtime"],
                "compact_at": task_models.kept_context(chosen, before),
            }
        else:
            if chosen.harness:
                raise Problem("harness", "Choose a task model to pick a harness for it", 422)
            own = self.models.get(self.snapshot(c, bot, "model")["model"]) or {}
            target = {
                "harness": "",
                "model": "",
                "reasoning_effort": self._effort(own, chosen.effort) if chosen.effort else "",
                "runtime": "",
                "compact_at": chosen.compact_at,
            }
        if before == target:
            raise Problem("unchanged", "That task model is already selected", 409)
        declared = _json(config["config"], {}) or {}
        if target is None:
            declared.pop(task_models.KEY, None)
        else:
            declared[task_models.KEY] = target
        BS.write(c, bot, declared)
        c.execute("UPDATE bot_config SET revision=revision+1 WHERE bot=?", (bot,))
        after = self.snapshot(c, bot, "task_model")
        self.record(c, who.actor, bot, "task_model", before, after)
        if undo_change_id:
            c.execute(
                "UPDATE settings_changes SET undone_by=?,undone_at=? WHERE id=? AND undone_at IS NULL",
                (who.actor, H.now(), undo_change_id),
            )
        H.event(c, who.actor, "bot.task_model_changed", bot, {"before": before, "after": after})
        model = task_models.of(declared)
        readiness = task_models.readiness(c, bot, model) if model else None
        warning = task_models.warning(c, self.settings, bot, declared, model) if model else ""
        return {
            "bot": bot,
            "task_model": after,
            "revision": config["revision"] + 1,
            "readiness": readiness,
            "warning": warning,
        }

    def set_task_run_model(self, c, who, task_id, body):
        """The model one task's runs use (backend/task_run_models.py), for the bot that runs it. Whoever may change
        that bot's model may change this, a bot never does, not even on its own task. Only this task changes: its
        bot's task model and own model stay as they are. An absent `model` keeps the task's model and changes only
        the effort or harness it names; a null `model` clears the task's choice, so its runs use the bot's task model
        again. A model the bot's computer cannot run is saved all the same: its runs fall back until it can, and
        `readiness` says so."""
        row = H.task(c, task_id)
        if not row:
            raise Problem("not_found", "Task not found", 404)
        if not H.is_bot(row["owner_id"]):
            raise Problem("owner", "Only a task a bot runs has a model to choose", 422)
        bot = H.actor_id(row["owner_id"])
        what = f"change the model task {task_id} runs on"
        current = task_run_models.of(c, task_id)
        named = body.model_fields_set
        # Its window: the one named (null is the bot's again), else the one it has.
        compact = body.compact_at if "compact_at" in named else (current or {}).get("compact_at")
        if "model" in named and body.model is None:
            # Back to the bot's model: with a window named, the task keeps only that.
            self._task_run_rights(c, who, bot, what)
            target = task_run_models.window(body.compact_at) if body.compact_at else None
        else:
            model = body.model if "model" in named else (current or {}).get("model")
            if not model and (body.effort or body.harness):
                raise Problem("model", "Choose a model for this task first", 422)
            if model:
                target = self.task_run_choice(c, who, bot, what, model, body.effort, body.harness, current)
                target["compact_at"] = compact
            else:
                # A window alone: the task's runs keep the bot's model and compact where it says.
                self._task_run_rights(c, who, bot, what)
                if not compact and "compact_at" not in named:
                    raise Problem("model", "Choose a model for this task first", 422)
                target = task_run_models.window(compact) if compact else None
        keys = ("harness", "model", "reasoning_effort", "compact_at")
        if (target is None and current is None) or (
            target and current and all(target[k] == current.get(k) for k in keys)
        ):
            raise Problem("unchanged", "That task model is already selected", 409)
        saved = task_run_models.set_choice(c, who.actor, task_id, target)
        declared = shared_bots.follow(c, bot, _json(self._config(c, bot)["config"], {}) or {})
        on_model = target if target and target["model"] else None
        readiness = task_models.readiness(c, bot, on_model) if on_model else None
        warning = task_models.warning(c, self.settings, bot, declared, on_model) if on_model else ""
        return {"task": task_id, "run_model": saved, "readiness": readiness, "warning": warning}

    def task_run_window(self, c, who, bot, what, compact_at):
        """A task's own window with no model of its own, for `who` to set on a task `bot` runs: the same rights as its
        model (_task_run_rights)."""
        self._task_run_rights(c, who, bot, what)
        return task_run_models.window(compact_at)

    def _task_run_rights(self, c, who, bot, what):
        """Who may set the model a task of `bot`'s runs on: whoever may change the bot's model (the same gate and check
        as set_task_model). A bot never does, not even on its own task. A branch's model is its original's, so its
        tasks answer to the original's managers; the task's choice does not change the branch's definition."""
        CA.gate(c, who.actor, "cost", what)
        if who.role == "bot":
            raise Problem("forbidden", "A bot does not choose the model its tasks run on", 403)
        self._manager(c, who, shared_bots.model_bot(c, bot))

    def task_run_choice(self, c, who, bot, what, model, effort=None, harness=None, current=None):
        """A task's own model, checked the way a bot's task model is (task_models.choice_of), for `who` to set on a
        task `bot` runs. `current` is the task's choice a change keeps what it does not name."""
        self._task_run_rights(c, who, bot, what)
        return task_models.choice_of(model, effort, harness, current=current)

    def set_compact_at(self, c, who, bot, body):
        """Where the bot's conversation compacts. The runner passes it every turn, so unlike a model change the
        session is kept: the next turn simply compacts at the new size."""
        CA.gate(c, who.actor, "cost", f"change where {(H.bot(c, bot) or {}).get('slug', bot)}'s conversation compacts")
        self._manager(c, who, bot)
        shared_bots.refuse_copy(c, bot)
        config = self._config(c, bot)
        if config["revision"] != body.expected_revision:
            raise Problem("version_conflict", "Bot configuration changed; refresh before saving", 409)
        before = self.snapshot(c, bot, "compact_at")
        declared = _json(config["config"], {}) or {}
        if body.compact_at is None:
            # Null takes the saved size away: the bot compacts at its model's default and moves with the model.
            if declared.get("compact_at") is None:
                return {"bot": bot, "compact_at": None, "compacts_at": before, "revision": config["revision"]}
            declared.pop("compact_at", None)
        else:
            declared["compact_at"] = body.compact_at
        BS.write(c, bot, declared)
        c.execute("UPDATE bot_config SET revision=revision+1 WHERE bot=?", (bot,))
        self.record(c, who.actor, bot, "compact_at", before, body.compact_at)
        H.event(c, who.actor, "bot.compact_at_changed", bot, {"before": before, "after": body.compact_at})
        return {
            "bot": bot,
            "compact_at": body.compact_at,
            "compacts_at": compact_at(declared, providers.bot_choice(c, self.settings, declared)[1]),
            "revision": config["revision"] + 1,
        }

    def set_output_style(self, c, who, bot, body):
        """Claude Code's output style for the bot's turns; null or Default takes it away. Kept on any harness, and only
        a Claude Code turn uses it. The session is kept: the next turn simply starts with it."""
        style = None if body.output_style in (None, "Default") else body.output_style
        return self._set_turn_style(c, who, bot, "output_style", style, body.expected_revision)

    def set_verbosity(self, c, who, bot, body):
        """Codex's verbosity for the bot's turns; null takes it away. Kept on any harness, and only a Codex turn uses
        it. The session is kept."""
        return self._set_turn_style(c, who, bot, "verbosity", body.verbosity, body.expected_revision)

    def _set_turn_style(self, c, who, bot, key, value, expected_revision):
        """Save or clear (None) one of the bot's harness-only turn settings, `output_style` or `verbosity`."""
        self._manager(c, who, bot)
        shared_bots.refuse_copy(c, bot)
        config = self._config(c, bot)
        if config["revision"] != expected_revision:
            raise Problem("version_conflict", "Bot configuration changed; refresh before saving", 409)
        before = self.snapshot(c, bot, key)
        if before == value:
            return {"bot": bot, key: value, "revision": config["revision"]}
        declared = _json(config["config"], {}) or {}
        if value is None:
            declared.pop(key, None)
        else:
            declared[key] = value
        BS.write(c, bot, declared)
        c.execute("UPDATE bot_config SET revision=revision+1 WHERE bot=?", (bot,))
        self.record(c, who.actor, bot, key, before, value)
        H.event(c, who.actor, f"bot.{key}_changed", bot, {"before": before, "after": value})
        return {"bot": bot, key: value, "revision": config["revision"] + 1}

    def set_turns_at_once(self, c, who, bot, body, undo_change_id=None):
        """The most turns the bot runs at once across every computer; null is no limit (start_places.bot_limit)."""
        self._manager(c, who, bot)
        config = self._config(c, bot)
        if config["revision"] != body.expected_revision:
            raise Problem("version_conflict", "Bot configuration changed; refresh before saving", 409)
        declared = _json(config["config"], {}) or {}
        before = start_places.bot_limit(declared)
        declared[start_places.BOT_KEY] = body.turns_at_once
        BS.write(c, bot, declared)
        c.execute("UPDATE bot_config SET revision=revision+1 WHERE bot=?", (bot,))
        self.record(c, who.actor, bot, start_places.BOT_KEY, before, body.turns_at_once)
        if undo_change_id:
            c.execute(
                "UPDATE settings_changes SET undone_by=?,undone_at=? WHERE id=? AND undone_at IS NULL",
                (who.actor, H.now(), undo_change_id),
            )
        H.event(c, who.actor, "bot.turns_at_once_changed", bot, {"before": before, "after": body.turns_at_once})
        return {"bot": bot, "turns_at_once": body.turns_at_once, "revision": config["revision"] + 1}


def archive_bot(c, actor, bot, successor="", revoke_agent=True):
    """Take a bot off the org chart and out of work (#535). Its routines are deleted, queued
    turns canceled and its computer released; open tasks it owns or requested go to `successor`
    (a bot id) or else its operator; bots reporting to it move up to its own parent. A bot that
    roots a team hands the team to `successor`, which then reports to nobody. Nothing is
    deleted: the rows, tasks and history stay, and the repository is untouched."""
    config = c.execute(BS.ROW_SQL + " WHERE bc.bot=?", (bot,)).fetchone()
    if not config or not H.bot(c, bot):
        raise Problem("not_found", "Bot not found", 404)
    if successor and (successor == bot or not H.bot(c, successor) or H.bot(c, successor).get("state") == "archived"):
        raise Problem("not_found", "Successor bot not found", 404)
    moving_reports = [
        r["bot"]
        for r in c.execute(
            "SELECT bc.bot FROM bot_config bc JOIN bots b ON b.id=bc.bot "
            "WHERE b.state<>'archived' AND (bc.reports_to=? OR bc.reports_to=?)",
            (bot, "bot:" + bot),
        ).fetchall()
    ]
    if successor and BA.is_private_bot(c, successor) and (moving_reports or BA.has_reports(c, bot)):
        raise Problem(
            "private_manager", "A Private bot cannot have direct reports; choose a non-Private successor", 422
        )
    shared_bots.cascade_archive(c, actor, bot)
    ts, parent = H.now(), config["reports_to"]
    previous = H.bot(c, bot)["state"]
    declared = _json(config["config"], {}) or {}
    declared.pop("branch_previous_status", None)
    declared["status"] = "archived"
    c.execute("UPDATE bots SET state='archived' WHERE id=?", (bot,))
    from . import access_requests, issue_sync, pages

    pages.forget_audience_member(c, actor, "bots", bot)
    access_requests.withdraw_for_bot(c, bot, actor=actor)
    BS.write(c, bot, declared, ts)
    c.execute(
        "UPDATE bot_config SET revision=revision+1,definition_updated_at=?,definition_updated_by=? WHERE bot=?",
        (ts, actor, bot),
    )
    c.execute("DELETE FROM assignments WHERE bot=?", (bot,))
    from . import task_reads

    task_reads.status_moved(c, [bot])  # no computer now: its tasks say Paused
    c.execute("UPDATE jobs SET state='canceled' WHERE bot_id=? AND state='queued'", (bot,))
    for row in c.execute("SELECT id FROM schedules WHERE bot=? AND deleted_at IS NULL", (bot,)).fetchall():
        c.execute(
            "INSERT INTO schedule_config(schedule_id,enabled) VALUES(?,0) "
            "ON CONFLICT(schedule_id) DO UPDATE SET enabled=0",
            (row["id"],),
        )
    c.execute("UPDATE schedules SET deleted_at=COALESCE(deleted_at,?),updated_at=? WHERE bot=?", (ts, ts, bot))
    # Its routines are automations it owns (a template's `routines:`, seeded as the bot is built): they go the same way,
    # as a delete retires an automation, so none stays listed under a bot that is gone.
    from . import automations

    if H._has_table(c, "automations"):
        for row in c.execute(
            "SELECT * FROM automations WHERE owner_id=? AND deleted_at IS NULL AND builtin=0", ("bot:" + bot,)
        ).fetchall():
            automations.remove(c, actor, row, via="bot.archived")

    # The team it rooted passes to the successor, which now heads it.
    people = read_cache.metadata(c, "people")
    roster = _json(people["value"], {}) if people else {}
    rooted = [
        name for name, team in (roster.get("teams") or {}).items() if isinstance(team, dict) and team.get("root") == bot
    ]
    if rooted and successor:
        for name in rooted:
            roster["teams"][name]["root"] = successor
        _set_parent(c, actor, successor, None, ts)
    # People whose notes or mail went to it fall back to the defaults (the COO), never to the
    # successor: a successor is someone else's bot as often as not.
    cleared = [p for p in roster.get("people") or [] if bot in (p.get("bot"), p.get("inbox_bot"))]
    for p in cleared:
        for key in ("bot", "inbox_bot"):
            if p.get(key) == bot:
                p[key] = None
    if (rooted and successor) or cleared:
        c.execute("UPDATE registry_metadata SET value=? WHERE key='people'", (encode(roster),))
    fallback_parent = parent
    if BA.is_private_bot(c, fallback_parent) or (successor and fallback_parent in (successor, "bot:" + successor)):
        seen = {b for b in (bot, successor) if b}
        cur = str(fallback_parent or "").strip()
        fallback_parent = None
        while cur:
            if cur.startswith("human:"):
                fallback_parent = cur
                break
            ref = cur[4:] if cur.startswith("bot:") else cur
            if ref in seen:
                break
            seen.add(ref)
            if not BA.is_private_bot(c, ref):
                fallback_parent = ref
                break
            nxt = c.execute("SELECT reports_to FROM bot_config WHERE bot=?", (ref,)).fetchone()
            cur = str((nxt["reports_to"] if nxt else "") or "").strip()
    if successor and not rooted:
        succ_row = c.execute("SELECT reports_to FROM bot_config WHERE bot=?", (successor,)).fetchone()
        if succ_row and succ_row["reports_to"] in (bot, "bot:" + bot):
            _set_parent(c, actor, successor, fallback_parent, ts)
    for row in c.execute(
        "SELECT bot FROM bot_config WHERE reports_to=? OR reports_to=?", (bot, "bot:" + bot)
    ).fetchall():
        if row["bot"] != successor:
            _set_parent(c, actor, row["bot"], successor or fallback_parent, ts)

    heir = "bot:" + successor if successor else H.human_actor(config["owner_id"])
    gone = "bot:" + bot
    why = f"{H.actor_name(c, gone)} was removed"
    # Tico gives each open task it owns or is for to the person's pick, else the pipeline's next builder, else its
    # operator: owner and assignee together, so later stages follow (backend/task_handover.py). One it cannot give
    # stays where it is and says Paused ("was removed") in the list of whoever can fix it.
    from . import task_handover

    heirs = task_handover.archived(c, actor, bot, "bot:" + successor if successor else None)
    # Who asked for a task is not the engine's: it changes here, with its line in the task's history.
    # The shared Assistant is never a private task's requester (hubdb.refuse_shared_assistant): there its owner asks.
    owner_heir = H.human_actor(config["owner_id"] or H.default_human(c))
    for task in c.execute("SELECT * FROM tasks WHERE requester_id=? AND status='open'", (gone,)).fetchall():
        asker = owner_heir if heir == H.assistant_actor(c) and H.task_private(c, task) else heir
        H._task_event(c, task["id"], actor, "requester", gone, asker, why)
        c.execute("UPDATE tasks SET requester_id=?,updated_at=? WHERE id=?", (asker, ts, task["id"]))
    # A sync it answered for passes to someone still here: after its tasks went to the heir, so the heir comes first.
    issue_sync.owner_gone(c, gone)
    H._recount(c, "bot:" + bot)
    for who in sorted({heir, *heirs}):
        H._recount(c, who)
    # Its tasks' reconnect cards retired as they changed hands; a card for its own account on another bot's task too.
    from . import reconnects

    reconnects.bot_gone(c, bot)

    entries = {row["bot"]: SettingsAdmin._entry(row) for row in read_cache.configs(c)}
    loaded = P.load(roster or {"people": H.humans(c)})
    for slug in entries:
        c.execute("UPDATE bot_config SET team=? WHERE bot=?", (P.team_of(slug, entries, loaded), slug))
    from . import task_caps

    task_caps.prune_stale(c)
    from . import org_hooks

    org_hooks.changed(c)  # an archived bot leaves the org chart and its reports move (spec 7.5)
    H.event(c, actor, "bot.archived", bot, {"successor": successor or None, "heir": heir, "previous": previous})
    H.setup_finished(c, bot, archived=True)
    result = {"bot": bot, "status": "archived", "successor": successor or None}
    from .agents import external_harness, revoke_credential, row as agent_row

    harness = external_harness(c, bot)
    if harness:
        # An external agent is not stopped by archiving: it keeps its credential and keeps reporting in to a
        # bot that no longer answers. Say so, and revoke the credential unless the person chose not to.
        record = agent_row(c, bot)
        live = bool(record and not record["revoked_at"])
        revoked = bool(live and revoke_agent)
        if revoked:
            revoke_credential(c, SimpleNamespace(actor=actor), bot)
        named = H.bot(c, bot) or {}
        name = named.get("display_name") or named.get("slug") or bot
        label = {"hermes": "Hermes", "openclaw": "OpenClaw"}.get(harness, harness)
        result["agent"] = {
            "harness": harness,
            "stopped": True,
            "credential_revoked": revoked,
            "detail": (
                name
                + "'s "
                + label
                + " agent will stop"
                + (
                    ": its credential is revoked."
                    if revoked
                    else (
                        ", but its credential still works and it keeps reporting in until you revoke it."
                        if live
                        else "."
                    )
                )
            ),
        }
    return result


def _set_parent(c, actor, bot, parent, ts):
    if BA.is_private_bot(c, parent):
        raise Problem("private_manager", "A Private bot cannot have direct reports", 422)
    row = BS.one(c, bot)
    declared = _json(row["config"], {}) or {}
    declared["reports_to"] = parent
    from .report_order import arrive

    arrive(c, "bot:" + bot, parent)
    BS.write(c, bot, declared, ts)
    c.execute(
        "UPDATE bot_config SET reports_to=?,revision=revision+1,"
        "definition_updated_at=?,definition_updated_by=? WHERE bot=?",
        (parent, ts, actor, bot),
    )
    from . import org_hooks

    org_hooks.changed(c)  # a bot's manager is part of the org chart Finance's grants follow (spec 7.5)
