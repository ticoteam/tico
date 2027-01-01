"""First run: the catalog people pick bots from, and the record of what they chose.

A company starts with its required built-in bots: the assistant, which is each person's private Assistant
chat (backend/assistant.py) and works in the background (Slack routing, meetings' Auto delivery),
Agent Ops, which builds every other bot, the Librarian, which answers questions from the company's
docs (backend/librarian.py), and the General Manager, Rules Owner, Tools Owner and Loop Agent. Onboarding
names the company, asks the first-run questions, and on completion defines the built-in bots. Every other teammate
is added later from scratch on the org chart. A starter is created at once, `needs_setup`, and its repository is
materialized by the computer; every other template is still a task for Agent Ops. Nothing here reaches a machine: it
writes definitions and tasks.
"""

import ipaddress
import json
import logging
import os
import re
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import yaml

from clients import doc_fetch as F
from clients.manifest import manifest_path, routines_of
from . import area_hooks
from . import models as M
from . import providers, runner_online, setup_tools
from . import beta, census, changelog, hosted_updates, releases, replication, runner_versions
from .config import ASSISTANT_NAME
from . import lifecycle, rooms, routines, statuses
from . import access as Access
from . import groups as Groups
from .store import H, Problem, encode, readiness_document
from . import bot_settings as BS
from . import read_cache
from .execution_machines import can_run

log = logging.getLogger(__name__)

KEY = "onboarding"
# A module's own fields on the first-run page, fn(c, settings, who) -> dict: Support's feedback question and whether
# support is on (backend/modules/support/registration.py).
PAGE_FIELDS = []


def register_page_fields(fields):
    if fields not in PAGE_FIELDS:
        PAGE_FIELDS.append(fields)


def normalize_url(value):
    """A website as typed ("acme.example", "https://acme.example/") as an http(s) address, "" for none. Raises
    ValueError for anything that is not one."""
    text = "".join(str(value or "").split())
    if not text:
        return ""
    if "://" not in text:
        text = "https://" + text
    try:
        parts = urlsplit(text)
        host = parts.hostname or ""
        _ = parts.port  # "acme.example:abc" raises here
    except ValueError:
        parts, host = None, ""
    if (
        not parts
        or parts.scheme.lower() not in ("http", "https")
        or "@" in parts.netloc
        or ("." not in host and not _literal(host))
    ):
        raise ValueError("a website is an http or https address, like https://acme.example")
    return text


def _literal(host):
    try:
        ipaddress.ip_address(host.strip("[]"))
        return True
    except ValueError:
        return False


def refuse_unsafe(url):
    """The refusals that need no DNS, answered at once: a scheme, port or user name doc_fetch never fetches, and a
    host that is this computer or an internal address."""
    try:
        _, host, _ = F.Fetcher(env={}).check_url(url)
    except F.FetchError as exc:
        raise Problem("validation", exc.message, 422, extra={"reason": exc.code}) from None
    internal = host == "localhost" or host.endswith((".localhost", ".local", ".internal", ".lan", ".home.arpa"))
    if internal or (_literal(host) and not F.public_address(host.strip("[]"))):
        raise Problem(
            "validation",
            "That address is this computer or an internal one; give the team's public website",
            422,
            extra={"reason": "private_address"},
        )


AGENT_OPS = "botops"
LIBRARIAN = "librarian"
ASSISTANT_TEMPLATE_SLUG = "assistant"
CARD_FILE = "card.yaml"
INSTRUCTIONS_FILE = "AGENTS.md"
# Filled wherever a person reads a card: a template names itself after the assistant, and
# its AGENTS.md is written against the company that is about to adopt it. The wizard no longer
# asks for assistant_name; an empty one falls back to TICO_ASSISTANT_NAME (display_names).
PLACEHOLDERS = ("company_name", "app_name", "assistant_name", "bot_name")
NEEDS_SETUP = statuses.NEEDS_SETUP
ONBOARDED = "onboarded"
EMPTY_NAMES = {
    "company_name": "",
    "app_name": "",
    "assistant_name": "",
    "owner_name": "",
    "team_domain": "",
    "website": "",
}
# `pains`, `pains_text` and `tools` are no longer asked. An older record keeps them and a client may still send them;
# nothing reads them. `building` is setup's first step: the owner's one line, or a new idea in a few sentences.
EMPTY_ANSWERS = {
    "building": "",
    "what_we_do": "",
    "customers": "",
    "team_size": "",
    "work_arrives": [],
    "repetitive_work": "",
    "pains": [],
    "pains_text": "",
    "tools": [],
    "software_product": "",
    # Where the company serves; [] is none given.
    "regions": [],
}
# The retired org builder's and starter chart's answers: an older record may hold them, and nothing reads them.
RETIRED_ANSWERS = ("never_without_person", "departments", "briefings", "teams_off", "first_job")
ANSWER_LABELS = (
    ("building", "What we're building"),
    ("what_we_do", "What we do"),
    ("regions", "Serves"),
    ("customers", "Customers"),
    ("team_size", "Team size"),
    ("work_arrives", "Work arrives by"),
    ("repetitive_work", "Repetitive work"),
    ("software_product", "Software is the product"),
)


def _json(value, fallback=None):
    try:
        return json.loads(value) if isinstance(value, str) else value
    except (TypeError, ValueError):
        return fallback


def _line(item):
    """One list entry as a sentence. YAML reads `- The watchlist: names, queries` as a mapping;
    a card author meant the sentence, so it is put back together rather than shown as a dict."""
    if isinstance(item, dict):
        return "; ".join(f"{key}: {text}" for key, text in item.items())
    return str(item)


def _strings(value, limit=50):
    return [line for line in map(_line, value) if line][:limit] if isinstance(value, list) else []


def fill(text, names, bot_name=""):
    """Replace the four template placeholders with this company's own words."""
    values = {**names, "bot_name": bot_name}
    for key in PLACEHOLDERS:
        text = str(text).replace("{{" + key + "}}", str(values.get(key) or ""))
    return text


def render(card, names, bot_name=""):
    """One card as a person reads it. A card is written for whichever company adopts it, so
    every word it shows carries the placeholders, not only its AGENTS.md."""
    name = fill(bot_name or card["name"], names)
    instructions = fill(card["instructions"], names, name)
    return {
        **card,
        "name": name,
        "summary": fill(card["summary"], names, name),
        "instructions": instructions,
        "onboarding": [
            {key: fill(text, names, name) for key, text in item.items()} for item in card.get("onboarding", [])
        ],
        "first_routine": {
            key: fill(value, names, name) if isinstance(value, str) else value
            for key, value in card.get("first_routine", {}).items()
        },
        "example": fill(card.get("example", ""), names, name),
        "owns": [fill(item, names, name) for item in card["owns"]],
        "never": [fill(item, names, name) for item in card["never"]],
    }


def _prerequisites(value):
    """`{tool, why, required}` rows; anything else in the list is left out rather than guessed at."""
    rows = []
    for item in value if isinstance(value, list) else []:
        if isinstance(item, dict) and str(item.get("tool") or "").strip():
            rows.append(
                {
                    "tool": str(item["tool"]).strip(),
                    "why": str(item.get("why") or ""),
                    "required": bool(item.get("required")),
                }
            )
    return rows[:12]


def _routine(value):
    value = value if isinstance(value, dict) else {}
    return (
        {
            "title": str(value.get("title") or ""),
            "cadence": str(value.get("cadence") or ""),
            "output": str(value.get("output") or ""),
            "draft_only": bool(value.get("draft_only")),
        }
        if value
        else {}
    )


def _card(document, instructions):
    """One card.yaml as the API serves it: every field present, nothing extra."""
    template = str(document.get("template") or "").strip()
    return {
        "template": template,
        "slug": str(document.get("slug") or template).strip(),
        "name": str(document.get("name") or template),
        "required": bool(document.get("required")),
        "bootstrap": bool(document.get("bootstrap")),
        "shared": bool(document.get("shared")),
        # Unset follows the default (every task its own session); a card names `task` or `bot` only to differ.
        "session": document.get("session") if document.get("session") in ("task", "bot") else None,
        # Its Material Symbols icon.
        "icon": str(document.get("icon") or ""),
        # A helper sits outside the org chart and is offered on its own.
        "kind": "helper" if document.get("kind") == "helper" else "role",
        # A retired card is offered nowhere; a bot already built from it keeps it (`Onboarding.catalog`).
        "retired": bool(document.get("retired")),
        # Checked when the wizard first shows the card, and `when` says who wants it.
        "default": bool(document.get("default")),
        "when": str(document.get("when") or ""),
        "summary": str(document.get("summary") or ""),
        "owns": _strings(document.get("owns")),
        "never": _strings(document.get("never")),
        "runtime": str(document.get("runtime") or ""),
        "model": str(document.get("model") or ""),
        "reasoning_effort": str(document.get("reasoning_effort") or ""),
        "recommend_when": _strings(document.get("recommend_when")),
        # A card with a first routine and an onboarding conversation is a starter (docs/starter-bots.md);
        # the others are built by Agent Ops.
        "pack": str(document.get("pack") or ""),
        "pains": _strings(document.get("pains")),
        "prerequisites": _prerequisites(document.get("prerequisites")),
        "first_routine": _routine(document.get("first_routine")),
        "onboarding": [
            {"ask": str(item.get("ask") or ""), "why": str(item.get("why") or "")}
            for item in (document.get("onboarding") if isinstance(document.get("onboarding"), list) else [])
            if isinstance(item, dict)
        ],
        "example_output": str(document.get("example_output") or ""),
        # A bot from this card goes live at the end of its own setup (`Onboarding.onboarded`), as a seat bot does: the
        # growth channel packs, whose setup files their first ideas.
        "live_after_setup": bool(document.get("live_after_setup")),
        "approval_required": [],  # compatibility field; sending follows the sending policy
        "starter": bool(document.get("first_routine")) and bool(document.get("onboarding")),
        "instructions": instructions,
    }


# A template's avatar symbol: a Material Symbols name (card.yaml `icon`). Read on every bot list, so
# the names are parsed again only when a card file changes.
ICON_NAME = re.compile(r"^[a-z0-9_]{1,48}$")
_icon_cache = {"key": None, "icons": {}, "helpers": frozenset()}


def template_icons(settings):
    """{template: icon name} for every card that names a well-formed icon."""
    return _template_marks(settings)["icons"]


def helper_templates(settings):
    """The templates whose card says `kind: helper`: a bot made from one serves a person and sits outside the org chart."""
    return _template_marks(settings)["helpers"]


def _template_marks(settings):
    root = Path(settings.catalog_dir)
    try:
        files = sorted(root.glob("*/" + CARD_FILE))
        key = (str(root), tuple((p.name, p.parent.name, p.stat().st_mtime_ns) for p in files))
    except OSError:
        return {"icons": {}, "helpers": frozenset()}
    if _icon_cache["key"] != key:
        icons, helpers = {}, set()
        for path in files:
            try:
                document = yaml.safe_load(path.read_text())
            except (OSError, yaml.YAMLError):
                continue
            if not isinstance(document, dict):
                continue
            template, icon = str(document.get("template") or "").strip(), str(document.get("icon") or "").strip()
            if template and ICON_NAME.match(icon):
                icons[template] = icon
            if template and document.get("kind") == "helper":
                helpers.add(template)
        _icon_cache.update(key=key, icons=icons, helpers=frozenset(helpers))
    return _icon_cache


_card_cache = {"key": None, "cards": []}


def _load_yaml(text):
    """A card's YAML with the safe loader: libyaml's when the wheel has it, ten times faster on a card."""
    if hasattr(yaml, "CSafeLoader"):
        return yaml.load(text, Loader=yaml.CSafeLoader)
    return yaml.safe_load(text)  # pragma: no cover - fallback when PyYAML is built without libyaml


def read_cards(settings):
    """Every template on disk, unrendered. A missing or half-written catalog yields the cards
    that do parse: onboarding still runs, it just has less to offer. A save asks once per bot it holds, so the cards
    are parsed again only when a file changes."""
    root = Path(settings.catalog_dir)
    try:
        folders = sorted(p for p in root.iterdir() if p.is_dir())
        key = (
            str(root),
            tuple((f.name, *(_mtime(f / name) for name in (CARD_FILE, INSTRUCTIONS_FILE))) for f in folders),
        )
    except OSError:
        return []
    if _card_cache["key"] != key:
        cards = []
        for folder in folders:
            try:
                document = _load_yaml((folder / CARD_FILE).read_text())
            except (OSError, yaml.YAMLError):
                continue
            if not isinstance(document, dict) or not str(document.get("template") or "").strip():
                continue
            try:
                instructions = (folder / INSTRUCTIONS_FILE).read_text()
            except OSError:
                instructions = ""
            card = _card(document, instructions)
            example = card["example_output"]
            path = (folder / example).resolve()
            try:
                card["example"] = path.read_text() if example and path.is_relative_to(folder.resolve()) else ""
            except (OSError, UnicodeError):
                card["example"] = ""
            cards.append(card)
        _card_cache.update(key=key, cards=cards)
    return [dict(card) for card in _card_cache["cards"]]


def _mtime(path):
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return None


# What the owner says to Tico when the app's first run hands the setup over (web/src/features/start/actions.ts HAND_OFF,
# the Assistant's AGENTS.md routing row).
SETUP_HAND_OFF = "Set up my company."


def assistant_ready(c, settings):
    """Whether the Assistant has a model of the company's own that can run its turns: a plan or API key
    (model_subscriptions.plan_ready); a model that runs on a key of its own it was given (pi's OPENROUTER_API_KEY); or
    an outside agent with a live credential (OpenClaw or Hermes, which bring their model, a local one included). Tico
    Gateway alone never counts."""
    from . import agents, harnesses, model_subscriptions, readiness

    if model_subscriptions.plan_ready(c):
        return True
    bot = settings.assistant_bot
    if agents.external_harness(c, bot):
        paired = agents.row(c, bot)
        return bool(paired and not paired["revoked_at"])
    row = BS.one(c, bot)
    config = _json(row["config"], {}) if row else {}
    runtime, model = providers.bot_choice(c, settings, config)
    if not harnesses.bot_keyed(runtime) or providers.gateway_model(model):
        return False
    key = harnesses.bot_key({"harness": config.get("harness") or runtime}, runtime)
    return key in readiness._held(c, bot)


def hand_off(c, settings, auth, build=None):
    """The owner's "Set up my company." in their Assistant chat, as the owner: its turn runs Tico's setup playbook
    (templates/catalog/assistant/skills/set-up-the-company). One self-contained step any caller just calls (the end of a
    completion, every start, an enrollment, a move onto cloud machines, a plan or key saved, a key given to the Assistant,
    its model changed, its outside agent paired): it reads the setup record in this write and says it only while the
    app's first run owes it (`hand_off_owed`), the Assistant is active, and it has a model that can run it
    (`assistant_ready`, never Gateway alone); otherwise it stays owed.
    The record stops owing it in the same write, so it is said once. The app's own words: no rule check reads them.
    A company given a brief has it built first (`build`, Onboarding.build_brief), so Tico confirms it; built or not,
    the hand-off is said. Only a caller with no builder (none in the app) leaves a pending brief's hand-off owed."""
    from . import assistant, setup_brief_apply

    record = load(c)
    bot = settings.assistant_bot
    owner = auth.owner_id(c)
    if not record["hand_off_owed"] or not owner or (H.bot(c, bot) or {}).get("state") != "active":
        return None
    if not assistant_ready(c, settings):
        return None
    if setup_brief_apply.pending(c):
        if build is None:
            return None
        build(c)
    actor = "human:" + owner
    room = assistant.ensure_room(c, actor, bot)
    H.say(c, actor, "bot:" + bot, SETUP_HAND_OFF, conversation_id=room["id"], kind="say", refs={"assistant": True})
    # Read again: the build may have saved the brief's company name and site to the record.
    Onboarding._store(c, {**load(c), "hand_off_owed": False}, actor)
    return True


def load(c):
    """The stored record, with every field a client reads present even before a first save."""
    row = c.execute("SELECT value FROM registry_metadata WHERE key=?", (KEY,)).fetchone()
    stored = (_json(row[0], {}) if row else {}) or {}
    return {
        "names": {**EMPTY_NAMES, **(stored.get("names") or {})},
        "answers": {
            **EMPTY_ANSWERS,
            **{k: v for k, v in (stored.get("answers") or {}).items() if k not in RETIRED_ANSWERS},
        },
        "selected": dict(stored.get("selected") or {}),
        "completed": stored.get("completed") or None,
        "assigned_to": stored.get("assigned_to") or None,
        # The app's first run handed the setup to Tico: the owner's "Set up my company." waits for the Assistant to run
        # (`Onboarding.hand_off`).
        "hand_off_owed": bool(stored.get("hand_off_owed")),
        # A setup file made the company and its owner has not gone live in the app yet. Only an install from before
        # setup files were retired holds it; the owner's finish clears it (`Onboarding.complete`).
        "live_owed": bool(stored.get("live_owed")),
        # Setup's "What tools do you use?" step: the names, and what finishing made of them (backend/setup_tools.py).
        "tools": setup_tools.held(stored),
        "updated_at": stored.get("updated") or "",
        "updated_by": stored.get("updated_by") or "",
    }


def regions(c):
    """Where the company serves (the setup page's answer): [] when none is given."""
    return list(load(c)["answers"].get("regions") or [])


def display_names(settings, record):
    """The environment's configured names, with whatever onboarding saved on top."""
    configured = {
        "company_name": settings.company_name,
        "app_name": settings.app_name,
        "assistant_name": settings.assistant_name,
    }
    names = {key: str(record["names"].get(key) or "") or value for key, value in configured.items()}
    # An assistant named after the company was the default of an earlier release (name_default_assistant renames the bot).
    if names["assistant_name"].strip().lower() == names["company_name"].strip().lower():
        names["assistant_name"] = ASSISTANT_NAME
    return names


def needed(c, who, record):
    """Whether the owner still owes us the first run: Tico's setup in its chat (web/src/features/start).

    A company a setup file made (`live_owed`) owes it until the owner finishes it, though the file completed setup. A
    company that already runs active bots is past its first run even if nobody ever finished the wizard: deployments
    older than onboarding, or one set up by hand, must not be sent back to screen one.
    """
    if who is None or who.role != "owner":
        return False
    if record["live_owed"]:
        return True
    if record["completed"]:
        return False
    active = c.execute("SELECT 1 FROM bots WHERE state='active' LIMIT 1").fetchone()
    return active is None


def running_in_docker():
    """Whether this server is a container (Docker or Podman), which is how nearly every install runs."""
    return bool(os.environ.get("TICO_IN_DOCKER")) or any(
        Path(marker).exists() for marker in ("/.dockerenv", "/run/.containerenv")
    )


def client_features(app):
    """What this server can do that a client draws differently: in GET /api/me's config and GET /api/v2/config alike,
    so a page drawn at start already knows. tico_meet: whether this server runs Tico Meet (backend/modules/channels/calls/calls.py), the only
    calls a bot can join. finance: false only where the company runs Finance off (backend/module_state.py), so the web
    app, the CLI and the MCP list hide it; a server running Finance answers as it always did, without the key."""
    features = {
        "task_files_multipart": True,
        "file_media_stream": True,
        "tico_meet": getattr(app.state, "call_media", None) is not None,
    }
    if (getattr(app.state, "module_boot", None) or {}).get("finance") == "off":
        features["finance"] = False
    return features


def config_view(c, settings, who=None):
    """What every client needs to name this environment: the env settings, the names
    onboarding saved over them, and whether the owner still owes us the first-run wizard."""
    record = load(c)
    value = {**settings.environment(), **display_names(settings, record)}
    value["onboarding_needed"] = needed(c, who, record)
    if who is not None and who.role in ("owner", "human"):
        from . import company_server

        value["administration_url"] = company_server.administration_url(c, settings)
    chosen = providers.load(c, settings)
    value["providers_configured"] = providers.configured(chosen)
    # The model a computer's sign-in is for; empty until a provider is chosen, so no sign-in is asked before then. A
    # computer with no bots yet installs this one's harness (runner-rs/src/commands.rs want_harnesses).
    value["default_runtime"] = providers.default_runtime(chosen)
    if who is not None:
        value["enabled_providers"] = list(chosen["enabled"])  # older runners install these providers' harnesses
        # The team icon's digest, empty when none is set: Settings asks GET /api/v2/team/icon only for one that is there.
        from . import team_icon

        value["team_icon"] = team_icon.current_digest(c) or ""
        # Where a runner sends a turn whose subscription hit its limit, when the bot names no fallback.
        value["fallback_models"] = providers.default_fallbacks(chosen)
        from . import team_rules

        value["task_stale_hours"] = team_rules.load(c)["task_stale_hours"]  # when a status dot shows a task stale
        if getattr(who, "runner_id", None):
            # The Gateway also runs turns before subscription sign-in under the recommended choice,
            # even when automatic quota fallback is off. Its harness must be installed before a claim
            # can pass readiness; it is an optional computer default, not the bot's saved runtime.
            from . import models_preset

            value["gateway_runtime"] = (models_preset.fallback_row(chosen) or {}).get("runtime", "")
            # This computer's logins a usage limit holds (backend/login_holds.py): a runner that restarted, and so
            # forgot the limits it met, still skips them in its fallback choice until they end.
            from . import login_holds
            from .store import H

            value["login_holds"] = [
                {"profile": h["profile"], "runtime": h["runtime"], "until": h["until"]}
                for h in login_holds.on_runner(c, who.runner_id)
                if (h.get("until") or "") > H.now()
            ]
        # A runner names a folder its turns can't write (a CLI's sessions) apart from its sign-in only to a server
        # that takes the field (runner-rs/src/fallback.rs server_takes_data_problem).
        value["readiness_data_problem"] = True
        value["computer_logins_v1"] = True
        # Likewise whether a tool's turns run as their own OS user (runner-rs/src/fallback.rs server_takes_turn_user).
        value["readiness_turn_user"] = True
        # And whether it is a cloud machine's trust group (`trust`, runner-rs/src/fallback.rs server_takes_trust).
        value["readiness_trust"] = True
        # And Chrome for website tools (`browser`, runner-rs/src/fallback.rs server_takes_browser).
        value["readiness_browser"] = True
        # And a clean-up's volumes, blockers and measured gains (runner-rs/src/fallback.rs server_takes_cleanup_details).
        value["readiness_disk_cleanup_details"] = True
        value["readiness_relationship_lanes"] = True
        # And the models a CLI lists itself (`listed_models`, runner-rs/src/fallback.rs server_takes_listed_models).
        value["readiness_listed_models"] = True
        # And a listed model's `legacy` (runner-rs/src/fallback.rs server_takes_listed_legacy).
        value["readiness_listed_legacy"] = True
        # And what it proved about Pool jobs, with the jobs it holds and the newer capability (`compute`,
        # `compute_running`, `compute_jobs_v2`; runner-rs/src/fallback.rs server_takes_compute_jobs).
        value["readiness_compute_jobs"] = True
        # Where a bucket's objects open (TICO_S3_VIEW_URLS): the UI links s3:// URIs, `hub` rewrites them before sending.
        value["s3_view_urls"] = dict(settings.s3_view_urls)
        # Pages and SVG from Tico file hosting: the desktop app follows a frame to this origin, only on its signed
        # visual paths (desktop/src/main/shell.ts filesOrigin), when the install has no visual address of its own.
        from . import tico_storage, visuals

        value["visuals"] = visuals.shown(settings, c)
        value["visual_files"] = "" if settings.visual_origin else tico_storage.visual_address(c)[0]
    value["in_docker"] = running_in_docker()  # the first run offers a Linux computer first when the server is one
    value["version"] = releases.version()
    value["update"] = hosted_updates.notice(c, settings)  # with the release Tico support scheduled, if any
    if who is not None and who.role in ("owner", "human"):
        value["changelog"] = changelog.summary(c, settings, who.actor)
    value["usage_count_notice"] = census.notice_due(c, settings, who)
    # "How is Tico working for you?", when this person is due to be asked, and whether support is on: the page hides
    # "Want help setting up?" without it. Support fills them in (backend/modules/support/support_asks.py page_fields).
    value["feedback_question"], value["support_on"] = None, False
    for fields in PAGE_FIELDS:
        value.update(fields(c, settings, who))
    value["backup"] = replication.status()
    value["runner_compat"] = runner_versions.desired()
    value["beta"] = beta.listing()  # the Beta pill and Help's Beta list (ui/app/state.ts betaPill)
    from . import update_feeds

    value["update_feeds"] = update_feeds.status()  # what Subscribe to updates can send (settings-bot-editor.js)
    return value


def _answer_lines(answers):
    lines = []
    for key, label in ANSWER_LABELS:
        value = answers.get(key)
        if key == "regions" and not value:
            continue  # a team that names no places gets the setup text it always had
        joiner = "; " if key == "regions" else ", "  # places are free text, so they are split by a semicolon
        text = joiner.join(str(item) for item in value) if isinstance(value, list) else str(value or "")
        lines.append("- " + label + ": " + (text or "not answered"))
    return lines


def setup_body(slug, choice, answers):
    """What Agent Ops needs to build one bot without asking: the names, the reviewed
    instructions verbatim, and what the team said about itself."""
    return "\n".join(
        [
            "Create bot-"
            + slug
            + " from the "
            + choice["template"]
            + " template and bring "
            + choice["display_name"]
            + " up.",
            "",
            "- slug: "
            + slug
            + " (already registered: pass it, `tico bot create "
            + slug
            + " --template "
            + choice["template"]
            + "`, or a second bot is made)",
            "- template: " + choice["template"],
            "- display name: " + choice["display_name"],
            "- requested description and limits: " + (choice.get("description") or "not specified"),
            "Use this request's scope. Do not inherit a previous bot's tools, repository or Routines.",
            *(
                [
                    "",
                    "This bot is a seat on the company chart: take it live yourself once its repository is committed "
                    f"(`tico bot go-live {slug}`). If go-live says it is waiting for the repository, Tico finishes "
                    "it by itself within a minute or two. This task is done only once the bot is active.",
                ]
                if choice.get("goes_live")
                else []
            ),
            "",
            "Instructions the owner reviewed, for AGENTS.md:",
            "",
            "```markdown",
            choice["instructions"].strip(),
            "```",
            "",
            "What the team told us during Setup:",
            *_answer_lines(answers),
        ]
    )


class Onboarding:
    def __init__(self, store, auth, settings_admin, execution, models):
        self.store, self.auth, self.admin = store, auth, settings_admin
        self.execution, self.models = execution, models
        self.settings = store.settings
        self.files = None  # the Files service, set once media is wired (backend/app.py): a brief's pages need it

    # ------------------------------------------------------------------ access
    @staticmethod
    def _owner(who):
        if who.role != "owner":
            raise Problem("forbidden", "Only the owner may set this company up", 403)

    def require_reader(self, who):
        """The owner and bot administrators run onboarding; runners and bots read the answers
        so they can write knowledge/company.md into the repositories they materialize."""
        if who.role in ("runner", "bot") or self.auth.bot_admin(who):
            return
        raise Problem("forbidden", "Only the owner or a bot administrator may read onboarding", 403)

    # ------------------------------------------------------------------ catalog
    def catalog(self, c, rendered=True):
        cards = [card for card in read_cards(self.settings) if not card["retired"] or H.resolve_bot(c, card["slug"])]
        if rendered:
            record = load(c)
            names = display_names(self.settings, record)
            # A bot the person already named and renamed reads under that name, not the card's. Setup keeps each pick
            # under its bot's id (`complete`), which for Agent Ops is not its card's slug.
            picked = record["selected"]
            cards = [
                render(
                    card,
                    names,
                    (picked.get(self._bot_slug(card["slug"])) or picked.get(card["slug"]) or {}).get("display_name")
                    or "",
                )
                for card in cards
            ]
        # What the company must have comes first; the rest reads as an alphabetical menu.
        cards.sort(key=lambda card: (not card["required"], card["name"].lower()))
        return cards

    def _template(self, name):
        card = next((card for card in read_cards(self.settings) if card["template"] == name), None)
        if not card:
            raise Problem("template", "No such template in the catalog: " + str(name), 422)
        return card

    # ------------------------------------------------------------------ reads
    def view(self, c, who):
        from . import setup_brief_apply

        record = load(c)
        owner = self.auth.owner_id(c)
        # Where every department head reports: the owner, at the top of the chart.
        home = "human:" + owner if owner and H.human(c, owner) else ""
        return {
            **record,
            "tools": setup_tools.shown(record),
            "brief": setup_brief_apply.summary(c),
            "home": home,
            "bots": self._bots(c),
            "machine": self._machine(c, self.settings),
            "needed": needed(c, who, record),
        }

    def _bots(self, c):
        rows = []
        labels = {r["id"]: r["slug"] for r in c.execute("SELECT id,slug FROM bots")}  # one read: a manager's label
        for row in sorted(read_cache.configs(c), key=lambda r: r["bot"]):
            declared = _json(row["config"], {}) or {}
            bot = H.bot(c, row["bot"]) or {}
            if bot.get("state") == "archived":  # the assistant a company chose not to have
                continue
            machine, present = self._placement(c, row["bot"])
            rows.append(
                {
                    "id": row["bot"],
                    "slug": bot.get("slug") or row["bot"],
                    "display_name": bot.get("display_name") or bot.get("slug") or row["bot"],
                    "status": bot.get("state") or "",
                    "template": declared.get("template") or "",
                    "setup_task_id": declared.get("setup_task_id") or None,
                    "onboarding_state": row["onboarding_state"] or "",
                    "reports_to": row["reports_to"] or "",
                    "reports_to_slug": labels.get(row["reports_to"] or "", row["reports_to"] or ""),
                    "assigned_to": machine,
                    "repository_present": present,
                }
            )
        return rows

    @staticmethod
    def _placement(c, slug):
        """The machine this bot runs on, and what it last said about the repository. A null
        repository report means no machine has looked yet, not that the repository is missing."""
        row = c.execute(
            "SELECT r.id,r.label,r.readiness FROM assignments a "
            "JOIN runners_with_state r ON r.id=a.runner_id WHERE a.bot=?",
            (slug,),
        ).fetchone()
        if not row:
            return None, None
        reported = readiness_document(row["readiness"]).get("bots", {}).get(slug)
        return (
            {"runner_id": row["id"], "label": row["label"]},
            bool(reported.get("repository_present")) if isinstance(reported, dict) else None,
        )

    @staticmethod
    def _machine(c, settings=None):
        from . import cloud_machines

        runners = [
            {
                "id": row["id"],
                "label": row["label"],
                "online": runner_online.is_online(row["last_seen_at"]),
            }
            for row in c.execute(
                "SELECT id,label,last_seen_at FROM runners_with_state WHERE revoked_at IS NULL ORDER BY created_at"
            )
        ]
        # A Tico Cloud company's bots get a cloud computer each, so setup asks for none.
        return {
            "runners": runners,
            "enrolled": bool(runners),
            "cloud": bool(cloud_machines.hosted_offered(c, settings)),
        }

    # ------------------------------------------------------------------ writes
    def save(self, c, who, body):
        self._owner(who)
        record = load(c)
        selected = {}
        known = {card["template"] for card in read_cards(self.settings)}
        for slug, choice in body.selected.items():
            if choice.template not in known:
                raise Problem("template", "No such template in the catalog: " + str(choice.template), 422)
            selected[slug] = {
                "template": choice.template,
                "display_name": choice.display_name,
                "instructions": choice.instructions,
                "reports_to": choice.reports_to,
            }
            self._reports_to_valid(c, slug, choice.reports_to)
        names = body.names.model_dump()
        if "team_domain" in body.names.model_fields_set:
            names["team_domain"] = Access.team_domain(names["team_domain"])
        else:
            names["team_domain"] = record["names"].get("team_domain") or ""  # a client that never asks keeps it
        if "website" in body.names.model_fields_set:
            try:
                names["website"] = normalize_url(names["website"])
            except ValueError as exc:
                raise Problem("validation", str(exc), 422) from None
            if names["website"]:
                refuse_unsafe(names["website"])
        else:
            names["website"] = record["names"].get("website") or ""
        answers = body.answers.model_dump()
        answers["building"] = (
            answers["building"].strip()
            if "building" in body.answers.model_fields_set
            else record["answers"].get("building") or ""
        )
        if "regions" not in body.answers.model_fields_set:  # a client that never asks keeps where the company serves
            answers["regions"] = record["answers"].get("regions") or []
        record.update(names=names, answers=answers, selected=selected)
        # The owner's name goes on their roster entry (first run only knew their email).
        owner = self.auth.owner_id(c)
        if owner and body.names.owner_name.strip():
            Access.rename_person(c, rooms.roster(c), owner, body.names.owner_name)
        self._store(c, record, who.actor)
        H.event(c, who.actor, "onboarding.saved", "", {"selected": sorted(selected)})
        return self.view(c, who)

    def refuse_tool_keys(self, who, body):
        """Before `name_tools`' write starts: a key among the names (setup_tools.refuse_keys), told to the owner alone."""
        self._owner(who)
        if not body.skip:
            setup_tools.refuse_keys([item.model_dump() for item in body.named])

    def name_tools(self, c, who, body):
        """Setup's "What tools do you use?" step: Done with the names, or Skip (backend/setup_tools.py)."""
        self._owner(who)
        record = load(c)
        saved = setup_tools.save(record, [item.model_dump() for item in body.named], body.skip)
        if saved is not record:
            self._store(c, saved, who.actor)
            H.event(c, who.actor, "onboarding.tools", "", {"named": [t["id"] for t in saved["tools"]["named"]]})
        return self.view(c, who)

    def give_brief(self, c, who, brief):
        """The owner's onboarding brief, kept for setup (setup_brief_apply.give)."""
        from . import setup_brief_apply

        self._owner(who)
        setup_brief_apply.give(c, who.actor, brief)
        return self.view(c, who)

    def _reports_to_valid(self, c, slug, reports_to):
        """A person on the chart (`human:<id>`), or a bot that exists now or is being created with it."""
        if not reports_to:
            return
        if reports_to.startswith("human:"):
            if not H.human(c, reports_to[6:]):
                raise Problem("not_found", "Reports-to person was not found: " + reports_to[6:], 404)
        elif reports_to == slug:
            raise Problem("hierarchy", "A bot cannot report to itself", 422)

    def complete(self, c, who, hand_off=False):
        """Deploy what setup picked (docs/onboarding.md): the built-ins (Agent Ops, the Librarian,
        the Assistant and the helpers) are created as bots, Active from day one. Every other teammate is added later, on
        the org chart, from scratch. A pick whose template the catalog no longer has (a retired role) makes no bot.
        Every completion ends with what a start does to complete a company (complete_company), so nothing waits for a
        restart.

        `hand_off` (the app's first run): a new company's first completion also owes the owner's "Set up my company." to
        their Assistant, kept in this write and said once the Assistant runs (`hand_off`), so a reload, a lost answer or
        a company with no computer yet never leaves it live with Tico not asked; Tico's set-up-the-company skill takes
        it from there."""
        from . import setup_brief_apply

        self._owner(who)
        record = load(c)
        # If startup could not read or commit a staged plan, retry before marking setup complete.
        if (
            not record["completed"]
            and not setup_brief_apply.held(c)
            and setup_brief_apply.ingest(c, self.settings.db_path.parent / setup_brief_apply.STAGED)
        ):
            record = load(c)
        if record["completed"] and record["live_owed"]:
            # A setup file already made the team: the owner's finish only says they are live; nothing is laid out again.
            record["live_owed"] = False
            # The tools the owner named in this first run still get their Connect tasks and rule (backend/setup_tools.py).
            record = setup_tools.finish(c, self.auth, who, record)
            self._store(c, record, who.actor)
            H.event(c, who.actor, "onboarding.live", "", {})
            return self.view(c, who)
        first = not record["completed"]
        names = display_names(self.settings, record)
        cards = {card["template"]: card for card in read_cards(self.settings)}
        picked = self._plan(record, cards, names)
        plan = {
            slug: choice for slug, choice in picked.items() if choice.get("template") in cards or H.resolve_bot(c, slug)
        }
        # A pick that reported to a dropped one (its retired role made no bot) loses that line and takes the one a pick
        # naming no manager gets: the owner for a starter, the General team's for a built-in.
        dropped = set(picked) - set(plan)
        for slug, choice in plan.items():
            if str(choice.get("reports_to") or "") in dropped:
                plan[slug] = {**choice, "reports_to": ""}
        owner = self.auth.owner_id(c)
        home = "human:" + owner if owner and H.human(c, owner) else ""
        rank, parents, ids = 0, {}, {}
        for slug, choice in plan.items():
            raw = cards.get(choice["template"])
            if not raw:
                # A bot made before its role was retired: it keeps its definition and gets no setup task for a
                # template the catalog no longer has (a retry would otherwise blank its description).
                ids[slug] = H.resolve_bot(c, slug)["id"]
                continue
            card = render(raw, names, choice["display_name"])
            starter = bool(card.get("starter")) and not card.get("bootstrap")
            reports_to = str(choice.get("reports_to") or "") or (home if starter else "")
            found = H.resolve_bot(c, reports_to) if reports_to and not reports_to.startswith("human:") else None
            now = reports_to if reports_to.startswith("human:") else (found or {}).get("id", "")
            bot_id = self._define(c, who, slug, choice, card, reports_to=now)
            ids[slug] = bot_id
            if reports_to and not found and not reports_to.startswith("human:"):
                parents[bot_id] = reports_to  # it reports to a bot that is created later in this plan
            if starter:
                # A starter is created whole, now: parked until its first conversation, no Agent Ops task.
                self._make_starter(c, who, bot_id, choice["template"], rank)
                rank += 1
            else:
                self._setup_task(c, who, bot_id, choice, card, record["answers"])
            if card.get("bootstrap"):
                self._seed_routines(c, who, bot_id, choice["template"])
        for bot_id, parent in parents.items():
            parent = ids.get(parent, parent)
            row = c.execute("SELECT revision,reports_to FROM bot_config WHERE bot=?", (bot_id,)).fetchone()
            if row["reports_to"] != parent:
                self.admin.update_bot(
                    c, who, bot_id, M.BotDefinitionUpdate(reports_to=parent, expected_revision=row["revision"])
                )
        if first:
            # A new company's built-ins take their lines from setup, not from the seed roster: each one whose pick
            # names no manager gets the built-ins' own (ensure_general_team).
            self.ensure_general_team(c, laid=[slug for slug, choice in plan.items() if not choice.get("reports_to")])
        Groups.place(c, self.settings, [ids[slug] for slug in plan])
        if not record["completed"]:
            # A new company starts caught up: the releases shipped before it existed are not news to its owner.
            changelog.mark_read(
                c, self.settings, who.actor, [row["id"] for row in changelog.products(c, self.settings)]
            )
        # Completing twice keeps the moment the company actually finished.
        record.update(selected=plan, completed=record["completed"] or H.now())
        if hand_off and first:
            record["hand_off_owed"] = True  # said to Tico once it runs (`hand_off`, a step of complete_company)
        self._wire(c, record, who.actor)
        # The tools the owner named: a Connect task each and the Tasks-tool rule, made once (backend/setup_tools.py).
        record = setup_tools.finish(c, self.auth, who, record)
        self._store(c, record, who.actor)
        H.event(c, who.actor, "onboarding.completed", "", {"bots": sorted(plan)})
        self.complete_company(c)  # what the next start would do, now
        return self.view(c, who)

    def _make_starter(self, c, who, slug, template, rank=None):
        """A starter template's bot, as first run creates it: it records the template and its version,
        waits for the computer to materialize its repository (`materialize`), seeds its first routine
        off, and is `needs_setup` until it says its setup is done. Starting the setup turns that
        routine on (`arm_routines`). Nothing claims work for it before then except a message from
        a person (execution.candidate)."""
        declared = self._declared(c, slug)
        declared.update(template=template, template_version=releases.version(), materialize=True)
        if rank is not None:
            declared["setup_rank"] = rank
        self._write_config(c, slug, declared)
        c.execute(
            "UPDATE bot_config SET onboarding_state=? WHERE bot=? AND COALESCE(onboarding_state,'')<>?",
            (NEEDS_SETUP, slug, ONBOARDED),
        )
        self._seed_routines(c, who, slug, template)
        H.event(c, who.actor, "bot.needs_onboarding", slug, {"template": template})

    def onboarded(self, c, who, slug, summary=""):
        """Mark onboarding complete: a person above the bot on the org chart (its manager, their managers, the owner)
        says it is done learning, so it becomes Active, its routines run and its work is claimed (backend/lifecycle.py).
        The bot's own call is its "I'm ready" (`lifecycle.ready`) and changes no stage, except for a bot whose card
        goes live after its setup (`live_after_setup`, the growth channel packs): its own call completes onboarding, as
        a seat bot goes live with no person step, so the ideas its setup files next are not refused. A member's bot
        counts toward their limit from here on, so the limit is checked now."""
        slug = (H.resolve_bot(c, slug) or {}).get("id", slug)
        if not H.bot(c, slug):
            raise Problem("not_found", "Bot not found", 404)
        row = c.execute("SELECT onboarding_state,created_by FROM bot_config WHERE bot=?", (slug,)).fetchone()
        if who.role == "bot" and H.actor_id(who.actor) == slug:
            if not statuses.is_parked(row["onboarding_state"]):
                return {
                    "bot": slug,
                    "onboarding_state": row["onboarding_state"] or "",
                    "stage": lifecycle.ACTIVE,
                    "changed": False,
                    "routine": self._arm_on_own_setup(c, who, slug),
                }
            # Its own setup-done says no summary: the one it gave with `tico bot ready --summary` stays, as it was
            # (no new ready event, `at` unchanged).
            given = str(summary or "").strip()
            earlier = lifecycle.ready_of(self._declared(c, slug))
            live = bool((self._card_of(c, slug) or {}).get("live_after_setup"))
            if live:
                if given:
                    lifecycle.ready(c, who, slug, given)
            elif not given and earlier:
                return {
                    "bot": slug,
                    "stage": lifecycle.ONBOARDING,
                    "ready": earlier,
                    "onboarding_state": row["onboarding_state"],
                    "changed": False,
                }
            else:
                return {
                    **lifecycle.ready(c, who, slug, given),
                    "onboarding_state": row["onboarding_state"],
                    "changed": False,
                }
        elif not lifecycle.may_complete(self.auth, c, who, slug):
            raise Problem(
                "forbidden",
                "Only a person above this bot on the org chart (its manager, their managers or "
                "the owner) marks its onboarding complete",
                403,
            )
        if not statuses.is_parked(row["onboarding_state"]):
            return {
                "bot": slug,
                "onboarding_state": row["onboarding_state"] or "",
                "stage": lifecycle.ACTIVE,
                "changed": False,
                "routine": self._arm_on_own_setup(c, who, slug),
            }
        if self.auth.member_bot(c, slug):
            limit = Access.load_access(c, self.settings)["member_bot_limit"]
            if self.admin.counted_bots(c, row["created_by"], excluding=slug) >= limit:
                raise Problem(
                    "bot_limit",
                    "The person who owns this bot already has the most active bots a member may "
                    f"have ({limit}). Archive one they no longer need, or ask an admin to raise the limit",
                    409,
                )
        declared = self._declared(c, slug)
        declared.update(onboarded_at=H.now(), onboarded_by=who.actor)
        self._write_config(c, slug, declared)
        c.execute("UPDATE bot_config SET onboarding_state=? WHERE bot=?", (ONBOARDED, slug))
        H.event(c, who.actor, "bot.onboarded", slug, {})
        H.setup_finished(c, slug)
        # A bot whose setup was never started (Finish with defaults on Health) gets its routines as Start setup
        # would have given them; once only, so ones already armed or turned off by a person are left alone.
        armed = self.arm_routines(c, who, slug)
        return {
            "bot": slug,
            "onboarding_state": ONBOARDED,
            "stage": lifecycle.ACTIVE,
            "changed": True,
            "routine": armed[0]["id"] if armed else None,
        }

    def _arm_on_own_setup(self, c, who, slug):
        """A bot that is never parked arms its routines at its own setup-done when nothing armed them before
        (`arm_routines`: once; one a person turned off stays off). A starter card that is also built in (`bootstrap`, the
        Design Owner) waits for it, so its routine runs only once the setup it needs (the brand book) exists; a seat bot's
        go-live armed them already, unless they were not built yet then. Returns the first armed routine's key or None."""
        from .setup_live import GOES_LIVE

        declared = self._declared(c, slug)
        card = self._card_of(c, slug, declared)
        if not card:
            return None
        if not (card.get("bootstrap") and card.get("starter")) and not declared.get(GOES_LIVE):
            return None
        armed = self.arm_routines(c, who, slug)
        return armed[0]["id"] if armed else None

    def _card_of(self, c, slug, declared=None):
        """The card of the template the bot was built from, or None."""
        template = (declared if declared is not None else self._declared(c, slug)).get("template")
        if not template:
            return None
        return next((card for card in read_cards(self.settings) if card["template"] == template), None)

    def attach_template(self, c, who, slug, template, instructions, *, queue_build=False, title_prefix=""):
        """Starters are built by their Computer; custom bots get an Agent Ops task."""
        slug = (H.resolve_bot(c, slug) or {}).get("id", slug)
        record = load(c)
        row = H.bot(c, slug) or {}
        display = row.get("display_name") or row.get("slug") or slug
        card = render(self._template(template), display_names(self.settings, record), display)
        declared = self._declared(c, slug)
        choice = {
            "template": template,
            "display_name": display,
            "instructions": instructions or card["instructions"],
            "description": self.admin.definition(c, slug).get("description") or "",
            "title_prefix": title_prefix,
        }
        if choice["description"]:
            choice["instructions"] += "\n\n## Requested scope\n" + choice["description"] + "\n"
        declared.update(template=template, instructions=choice["instructions"])
        self._write_config(c, slug, declared)
        if card.get("starter") and not card.get("bootstrap"):
            self._make_starter(c, who, slug, template)
            return {"template": template, "setup_task_id": None, "onboarding_state": NEEDS_SETUP}
        if queue_build and not card.get("bootstrap") and not H.bot(c, AGENT_OPS):
            raise Problem("not_found", "Add Agent Ops from Templates to build this bot", 409)
        declared["template_version"] = releases.version()
        self._write_config(c, slug, declared)
        return {"template": template, "setup_task_id": self._setup_task(c, who, slug, choice, card, record["answers"])}

    def assign_pending(self, c, runner_id):
        """Give every catalog bot without a machine to this one. The runner bootstraps only
        the bots assigned to it, so a bot nobody placed never gets its repository. This is the
        same call Settings makes, so generations, refusals and audit events are identical."""
        who = self.auth.owner_identity(c)
        placed = []
        computer = c.execute(
            "SELECT * FROM runners_with_state WHERE id=? AND revoked_at IS NULL", (runner_id,)
        ).fetchone()
        for row in c.execute(
            f"SELECT bc.bot,{BS.CONFIG} AS config FROM bot_config bc {BS.JOIN} "
            "LEFT JOIN bots b ON b.id=bc.bot WHERE COALESCE(b.state,'active')<>'archived' "
            "ORDER BY bc.bot"
        ).fetchall():
            if not (_json(row["config"], {}) or {}).get("template"):
                continue
            if c.execute("SELECT 1 FROM assignments WHERE bot=?", (row["bot"],)).fetchone():
                continue  # a bot a person already placed is never moved
            if c.execute("SELECT 1 FROM cloud_machines WHERE bot=? AND mode='cloud'", (row["bot"],)).fetchone():
                continue  # it runs on a cloud machine (backend/cloud_machines.py)
            if not computer or not can_run(c, row["bot"], computer, automatic=True):
                continue  # a member's bot on a computer closed to it, another Pool's bot, or a private computer
            try:
                asked = SimpleNamespace(runner_id=runner_id, expected_generation=0)
                self.execution.assign(c, who, row["bot"], asked, automatic=True)
            except Problem as refusal:
                if refusal.code not in ("inbox_isolation", "shared_runner", "browser_host"):
                    raise
                continue  # an inbox or a shared checkout cannot take a second bot here
            placed.append(row["bot"])
        return placed

    def turn_on_assistant(self, c, who):
        """The owner's one click on the Assistant tab: bring the company's assistant back (the v0.2.1
        restore of an archived one) or add it from the catalog, put it on the computer Agent Ops runs
        on and activate it. With no computer yet it is left planned, and the answer says so."""
        return self._turn_on(
            c, who, self.settings.assistant_bot, "assistant", self.settings.assistant_name, "assistant.turned_on"
        )

    def turn_on_librarian(self, c, who):
        """The Docs page's Turn on Librarian: the same for the built-in docs bot (docs/librarian.md)."""
        return self._turn_on(c, who, LIBRARIAN, LIBRARIAN, "Librarian", "librarian.turned_on")

    def name_default_assistant(self, c):
        """An assistant named after the company (the old default) becomes "Assistant", once. Idempotent:
        a name anyone chose since, or the one already set, is left alone."""
        slug = self.settings.assistant_bot
        row = H.bot(c, slug)
        company = display_names(self.settings, load(c))["company_name"].strip().lower()
        if not row or not company or (row["display_name"] or "").strip().lower() != company:
            return False
        c.execute("UPDATE bots SET display_name='Assistant' WHERE id=?", (slug,))
        config = BS.one(c, slug)
        if config and config["config"]:
            try:
                declared = json.loads(config["config"])
                declared["display_name"] = "Assistant"
                BS.write(c, slug, declared)
            except ValueError:
                pass
        return True

    def hand_off(self, c):
        """The first run's hand-off to Tico (module `hand_off`), the setup brief built first."""
        return hand_off(c, self.settings, self.auth, self.build_brief)

    def key_granted(self, c, who, bot, env):
        """A key given to the Assistant may be the model it waits for. When an admin gives it, the key's own provider is
        turned on, as saving a plan does, so its models can be picked; what the company's other bots run on stays, since
        only the Assistant holds the key. Then the hand-off."""
        from . import harnesses, model_subscriptions, readiness

        if bot != self.settings.assistant_bot:
            return
        runtime = harnesses.bot_key_runtime(env)
        held = runtime and env in readiness._held(c, bot)  # a grant may come before the key's value
        if held and self.auth.bot_admin(who):
            model_subscriptions.tick_provider(c, self.settings, who.actor, runtime, "agent key", keep_default=True)
            self._leave_gateway(c, who, bot, runtime)
        self.hand_off(c)

    def _leave_gateway(self, c, who, bot, runtime):
        """An Assistant whose first run is still owed and that runs on Tico Gateway only because nobody chose its model
        moves to the recommended model its new key pays for: the hand-off never runs on Gateway alone. One a person put
        on a model, or whose first run is over, stays where it is."""
        from . import harnesses, plan_models

        config = BS.read(c, bot)
        was = providers.bot_choice(c, self.settings, config)[1]
        if (
            not load(c)["hand_off_owed"]
            or not providers.gateway_model(was)
            or plan_models.set_by_person(c, bot)
            or not (choice := providers.recommended(providers.runtime_provider(runtime), runtime))
        ):
            return
        model, harness = choice["id"], harnesses.harnesses_for_runtime(runtime)[0]
        effort = self.admin._effort(choice, None, config.get("reasoning_effort"))
        moved = {"model": model, "runtime": runtime, "harness": harness, "reasoning_effort": effort}
        BS.write(c, bot, {**config, **moved})
        c.execute("UPDATE bot_config SET revision=revision+1 WHERE bot=?", (bot,))
        c.execute("UPDATE bots SET effort=? WHERE id=?", (effort, bot))
        reset = self.admin.reset_sessions(c, bot)
        H.event(
            c,
            who.actor,
            "bot.model_changed",
            bot,
            {
                "from": was,
                "to": model,
                "runtime": runtime,
                "harness": harness,
                "effort": effort,
                "sessions_reset": reset,
                "why": "agent key",
            },
        )

    def model_changed(self, c, bot):
        """The Assistant moved onto another model, which may be the one its hand-off waits for."""
        if bot == self.settings.assistant_bot:
            self.hand_off(c)

    def build_brief(self, c, manager_first=False):
        """The company built from its setup brief, once (setup_brief_apply.apply), in its own savepoint: a failure is
        logged, rolled back and marked failed for good (`failed_at`: never built later onto a company already set up; GET
        /api/v2/setup says `applied: false`), never the hand-off or the step that called it.
        `manager_first`: wait for the General Manager (complete_company); the hand-off builds it with or without one."""
        from . import setup_brief_apply

        c.execute("SAVEPOINT build_brief")
        try:
            built = setup_brief_apply.apply(self, c, manager_first)
        except Exception:  # the brief never breaks the hand-off or the setup: logged, left unbuilt
            c.execute("ROLLBACK TO build_brief")
            log.exception("The setup brief was not built")
            setup_brief_apply.mark_failed(c)
            built = None
        c.execute("RELEASE build_brief")
        return built

    def complete_company(self, c, failed=None):
        """What makes a set-up company whole once its bots can run: the built-ins it is missing (`_ensure_builtin`: the
        Librarian, the General Manager, the Rules Owner, the Tools Owner, the Loop Agent, and the Finance Owner
        once Finance is set up), the constitution at the root of Rules (org_rules.ensure_constitution), the Assistant's
        routines it never had, General's manager once the General Manager exists
        (pipeline_settings.ensure_presets), the models of the bots that follow the company's plans (plan_models.follow),
        the company the onboarding brief describes, once, after the General Manager's team (setup_brief_apply.apply),
        and the hand-off to Tico the app's first run owes (`hand_off`). Every start
        runs it (start_jobs), and so do the end of every first run (complete(), a company file's import) and a
        computer's enrollment, so none of it waits for the next start. Each step is idempotent and leaves
        what a person changed alone.

        Each step runs in its own savepoint. `failed(step, exc)` takes a step's failure and the next step runs; with no
        `failed` the failure is raised (the caller's transaction then keeps nothing)."""
        from . import org_rules, pipeline_settings, plan_models

        # In order: a later step reads a bot an earlier one makes (General's manager is the General Manager).
        steps = (
            ("librarian", self.ensure_librarian),
            ("general_manager", self.ensure_general_manager),
            ("counsel", self.ensure_counsel),
            ("constitution", lambda c: org_rules.ensure_constitution(c) if load(c)["completed"] else None),
            ("tools_owner", self.ensure_tools_owner),
            ("loop_agent", self.ensure_loop_agent),
            ("bookkeeper", lambda c: area_hooks.finance().ensure_owner(c, self, self.auth)),
            ("general_team", self.ensure_general_team),
            ("brief", lambda c: self.build_brief(c, manager_first=True)),
            ("builtin_routines", self.ensure_builtin_routines),
            ("seat_routines", self.arm_live_seats),
            ("seat_repositories", self.seat_repositories),
            ("pipelines", pipeline_settings.ensure_presets),
            ("plan_models", lambda c: plan_models.follow(c, self.settings, H.TICO_ACTOR)),
            ("hand_off", self.hand_off),
        )
        for name, step in steps:
            c.execute("SAVEPOINT complete_company")
            try:
                step(c)
            except Exception as exc:
                c.execute("ROLLBACK TO complete_company")
                c.execute("RELEASE complete_company")
                if failed is None:
                    raise
                failed(name, exc)
                continue
            c.execute("RELEASE complete_company")

    def ensure_librarian(self, c):
        """A company set up before the Librarian was built in gets it without anyone clicking, once
        it can run: the owner is on the roster, a model is chosen and a computer is enrolled. Called
        when the server starts (an update) and when a computer enrolls; with any of those missing it
        does nothing, and the owner's Turn on Librarian stays available. An owner who paused it
        keeps it paused: only a missing or unplaced one is touched."""
        return self._ensure_builtin(c, LIBRARIAN, "Librarian", "librarian.turned_on")

    def ensure_general_manager(self, c):
        """The same for the General Manager (docs/general-manager.md): a company from before it was built in gets it once it can
        run it. Its team and lines are `ensure_general_team`'s."""
        return self._ensure_builtin(c, "general-manager", "General Manager", "task_manager.turned_on")

    def ensure_bookkeeper(self, c):
        """The same for the Finance Owner (docs/bookkeeper.md), once Finance is set up (backend/modules/finance/bookkeeper.py `ensure`
        checks that and adds its defaults). A helper outside the org chart, like the General Manager."""
        return self._ensure_builtin(c, "finance-owner", "Finance Owner", "bookkeeper.turned_on")

    def ensure_counsel(self, c):
        """The same for the Rules Owner (docs/dev/rules-plan.md §5): the helper that reads documents for Rules. A company from before it
        was built in gets it once it can run it, and it is outside the org chart."""
        return self._ensure_builtin(c, H.RULES_OWNER, "Rules Owner", "counsel.turned_on")

    def ensure_tools_owner(self, c):
        """The same for the Tools Owner: a company from before it was built in gets it once it can run it, and
        `ensure_general_team` then puts it under the General Manager. It owns the Tools page (backend/page_owners.py)."""
        return self._ensure_builtin(c, H.TOOLS_OWNER, "Tools Owner", "tools_owner.turned_on")

    def ensure_loop_agent(self, c):
        """The same for the Loop Agent: the stateless helper that reads each scope's Improve digest and proposes changes
        (backend/improve.py). It sits under the General Manager."""
        return self._ensure_builtin(c, H.LOOP_AGENT, "Loop Agent", "loop_agent.turned_on")

    def ensure_general_team(self, c, laid=()):
        """Every built-in has one manager: the General Manager's team (Groups.GENERAL_TEAM) reports to it, and it, the
        Assistant and the Finance Owner report to the owner. Only a line nobody set is filled, so a built-in added in a later release
        gets its manager on the next start and a line a person changed stays. `laid` names the built-ins a new company's
        setup lays out now (complete()): theirs replaces the line the seed roster gave (Agent Ops is seeded under the
        Assistant, before the General Manager exists), which nobody chose. The General group gets no lead: a
        lead sets its group's reach and limits (backend/reach.py, backend/usage.py), which stay with people."""
        manager, owner = H.bot(c, Groups.GENERAL_MANAGER), self.auth.owner_id(c)
        if not owner or not manager or manager["state"] == "archived":
            return
        who, top = self.auth.owner_identity(c), "human:" + owner
        lines = {slug: manager["id"] for slug in Groups.GENERAL_TEAM}
        lines |= {Groups.GENERAL_MANAGER: top, self.settings.assistant_bot: top, "finance-owner": top}
        for slug, line in lines.items():
            bot = H.bot(c, slug)
            row = c.execute("SELECT revision, reports_to FROM bot_config WHERE bot=?", (slug,)).fetchone()
            if not bot or bot["state"] == "archived" or not row:
                continue
            if row["reports_to"] == line or (row["reports_to"] and slug not in laid):
                continue
            self.admin.update_bot(
                c, who, slug, M.BotDefinitionUpdate(reports_to=line, expected_revision=row["revision"])
            )

    def turn_on_general_manager(self, c, who):
        """Bring the General Manager back after it was paused or archived: the tasks the never-stuck check hands it need
        the bot to be active."""
        return self._turn_on(c, who, "general-manager", "general-manager", "General Manager", "task_manager.turned_on")

    def _ensure_builtin(self, c, slug, name, event):
        if not load(c)["completed"] or not providers.configured(providers.load(c, self.settings)):
            return None
        if not c.execute("SELECT 1 FROM runners WHERE revoked_at IS NULL").fetchone():
            return None
        found = H.resolve_bot(c, slug)
        if found and found["id"] != slug:
            # The company's own bot answers to this slug (one hired before it was built in): it stays theirs.
            return None
        row = H.bot(c, slug)
        if row and (
            row["state"] != "planned" or c.execute("SELECT 1 FROM assignments WHERE bot=?", (slug,)).fetchone()
        ):
            return None
        if row and row["state"] == "archived":
            return None
        if not any(card["template"] == slug for card in read_cards(self.settings)):
            return None
        # Best effort and all or nothing: an update or an enrollment never fails because of this.
        c.execute("SAVEPOINT ensure_" + slug.replace("-", "_"))
        try:
            who = self.auth.owner_identity(c)
            done = self._turn_on(c, who, slug, slug, name, event)
        except Problem:
            c.execute("ROLLBACK TO ensure_" + slug.replace("-", "_"))
            done = None
        c.execute("RELEASE ensure_" + slug.replace("-", "_"))
        return done

    def _turn_on(self, c, who, slug, template, name, event):
        row = H.bot(c, slug)
        if row and row["state"] == "active":
            return {"bot": slug, "state": "active", "restored": False}
        if row and row["state"] not in ("archived", "planned", "paused"):
            raise Problem("state", "The " + name + " is " + row["state"] + "; a person changes that in Settings", 409)
        record = load(c)
        card = render(self._template(template), display_names(self.settings, record), name)
        choice = {"template": card["template"], "display_name": card["name"], "instructions": card["instructions"]}
        restored = bool(row and row["state"] == "archived")
        if restored:
            # The restore keeps the bot's own model and settings; only the name and description are renewed. The model
            # is in the bot's declaration (bot_settings): bots has no model column since migration 0043.
            kept_model = BS.read(c, slug).get("model")
            self.admin.create_bot(
                c,
                who,
                M.BotDefinitionCreate(
                    slug=slug,
                    display_name=choice["display_name"],
                    description=str(card.get("summary") or ""),
                    status="planned",
                    repo=self._recorded_repo(c, slug),
                    thread_mode="personal",
                    model=kept_model or "restore",
                    effort=row.get("effort") or "high",
                    owners=[H.actor_id(who.actor)],
                ),
            )
        elif not row:
            self._define(c, who, slug, choice, card)
        if not c.execute("SELECT 1 FROM assignments WHERE bot=?", (slug,)).fetchone():
            # Agent Ops' computer first, then the oldest; one an inbox bot keeps to itself, or one that may not
            # host this bot (another member's), is skipped.
            agent_ops = c.execute("SELECT runner_id FROM assignments WHERE bot=?", (AGENT_OPS,)).fetchone()
            machines = [
                r["id"] for r in c.execute("SELECT id FROM runners WHERE revoked_at IS NULL ORDER BY created_at")
            ]
            if agent_ops and agent_ops["runner_id"] in machines:
                machines.remove(agent_ops["runner_id"])
                machines.insert(0, agent_ops["runner_id"])
            refusal = None
            for runner_id in machines:
                try:
                    self.execution.assign(c, who, slug, SimpleNamespace(runner_id=runner_id, expected_generation=0))
                    break
                except Problem as problem:
                    if problem.code not in (
                        "inbox_isolation",
                        "shared_runner",
                        "forbidden",
                        "computer_closed",
                        "browser_host",
                    ):
                        raise
                    refusal = refusal or problem
            else:
                if refusal:
                    raise refusal
        placed = bool(c.execute("SELECT 1 FROM assignments WHERE bot=?", (slug,)).fetchone())
        if placed and H.bot(c, slug)["state"] != "active":
            self.admin.update_bot(
                c,
                who,
                slug,
                M.BotDefinitionUpdate(status="active", expected_revision=self.admin._config(c, slug)["revision"]),
            )
        self._seed_routines(c, who, slug, template)
        H.event(c, who.actor, event, slug, {"restored": restored, "placed": placed})
        return {"bot": slug, "state": H.bot(c, slug)["state"], "restored": restored, "placed": placed}

    @staticmethod
    def _recorded_repo(c, slug):
        """A restored bot keeps the repository its record names (`emp-<slug>` for one made before `bot-<slug>`)."""
        row = c.execute("SELECT repo FROM bot_config WHERE bot=?", (slug,)).fetchone()
        return (row["repo"] if row and row["repo"] else "") or "bot-" + ((H.bot(c, slug) or {}).get("slug") or slug)

    def _template_routines(self, c, template):
        """The template's `routines:` (older: `schedules:`) as validated routines, or [] when it declares none."""
        from clients import catalog
        from clients.routines import validate_schedules

        folder = Path(self.settings.catalog_dir) / template
        try:
            declared = routines_of(yaml.safe_load(manifest_path(folder).read_text()) or {})
            names = display_names(self.settings, load(c))
            try:  # a routine's playbook may be one the template shares (templates/catalog/_shared), not its own
                given = catalog.files(template, self.settings.catalog_dir)
            except ValueError:
                given = {}
            return validate_schedules(declared, lambda rel: fill(given.get(rel, folder / rel).read_text(), names))
        except (OSError, ValueError, TypeError, yaml.YAMLError):
            return []

    def _seed_routines(self, c, who, slug, template):
        """The template's `routines:` (older: `schedules:`) become the bot's first routines, once. A routine a person
        changed or deleted is never put back: only a key the bot has never had is created. The bot's config names every
        key it has had (`routines_seeded`), and a key the bot had as an automation or an old routine row
        (`routines.had`, deleted or changed ones included) counts as seeded too. (A bot Agent Ops builds gets these from
        `tico bot create`; a built-in one is made here.) Returns the keys it created."""
        row = c.execute("SELECT 1 FROM bot_config WHERE bot=?", (slug,)).fetchone()
        declared = BS.read(c, slug)
        had = list(declared.get("routines_seeded") or [])
        seeded, made = list(had), []
        for entry in self._template_routines(c, template):
            key = entry["id"]
            if key in seeded:
                continue
            if routines.had(c, slug, key):
                seeded.append(key)
                continue
            routines.create(
                c,
                who.actor,
                slug,
                {
                    "title": entry["title"],
                    "text": entry["instructions"],
                    "cron": entry["cron"],
                    "on": entry["on"],
                    "timezone": entry["timezone"],
                    "enabled": entry["enabled"],
                },
                key=key,
            )
            seeded.append(key)
            made.append(key)
        if row and seeded != had:
            declared["routines_seeded"] = seeded
            self._write_config(c, slug, declared)
        return made

    def ensure_builtin_routines(self, c):
        """At startup (an update): the active Assistant gets its template's routines it has never had, its daily sweep,
        which a company from before it existed never had, and so does the active Tools Owner (its daily learn-from-use, a
        cheap read of how tools are used). Only keys the bot has never had are created (`_seed_routines`), so a routine a
        person deleted or changed stays so. No other built-in bot is backfilled: its routines are set up with the bot
        (`_turn_on`), and a backfill would switch on what nobody asked for (a bookkeeper's monthly report).
        A planned bot gets them when it is set up; a paused or archived bot is a person's stop and is left alone. Returns
        the (bot, key) pairs it created."""
        # Only the Assistant and the Tools Owner (bootstrap cards), whose routines every company should run.
        boot = {card["template"] for card in read_cards(self.settings) if card.get("bootstrap")} & {
            "assistant",
            H.TOOLS_OWNER,
        }
        if not boot:
            return []
        try:
            who = self.auth.owner_identity(c)
        except Problem:
            return []
        made = []
        for bot in c.execute(
            f"SELECT bc.bot, {BS.CONFIG} AS config FROM bot_config bc {BS.JOIN} JOIN bots b ON b.id=bc.bot "
            "WHERE b.state='active'"
        ).fetchall():
            declared = _json(bot["config"], {}) or {}
            if declared.get("template") not in boot:
                continue
            # Best effort per bot: one bot's failure does not stop the others (the same savepoint pattern as _ensure_builtin).
            c.execute("SAVEPOINT builtin_routines")
            try:
                keys = self._seed_routines(c, who, bot["bot"], declared["template"])
                c.execute("RELEASE builtin_routines")
                made += [(bot["bot"], key) for key in keys]
            except (Problem, ValueError):
                c.execute("ROLLBACK TO builtin_routines")
                c.execute("RELEASE builtin_routines")
        return made

    def arm_live_seats(self, c):
        """At startup (an update): a seat bot that went live while going live armed none of its routines (0.6 rc.4 and
        before looked for them where only built-ins keep them) gets them on now, as `arm_routines` turns them on, once:
        it records that, so the next start does nothing. Only a routine nobody changed since Agent Ops made it goes on
        (routines.untouched: every switch or edit is on the automation's audit trail), so one a person turned off stays
        off. A paused or archived bot is a person's stop and is left alone. Returns the (bot, key) pairs it turned on."""
        from .setup_live import GOES_LIVE

        try:
            who = self.auth.owner_identity(c)
        except Problem:
            return []
        armed = []
        for bot in c.execute(
            f"SELECT bc.bot, {BS.CONFIG} AS config FROM bot_config bc {BS.JOIN} JOIN bots b ON b.id=bc.bot "
            "WHERE b.state='active'"
        ).fetchall():
            declared = _json(bot["config"], {}) or {}
            if not declared.get(GOES_LIVE) or declared.get("routine_armed"):
                continue
            # Best effort per bot, as ensure_builtin_routines: one bot's failure does not stop the others.
            c.execute("SAVEPOINT seat_routines")
            try:
                armed += [(bot["bot"], routine["id"]) for routine in self.arm_routines(c, who, bot["bot"])]
                c.execute("RELEASE seat_routines")
            except (Problem, ValueError):
                c.execute("ROLLBACK TO seat_routines")
                c.execute("RELEASE seat_routines")
        return armed

    def seat_repositories(self, c):
        """At startup (an update) and at the end of a first run: each bot that fills a seat and whose repository access
        nobody has chosen gets what its template's card declares (repositories.seat_default). A bot a person changed, or one the company's New bots get put on All repos in use, is left as it is, so this does something
        once per bot at most. An archived bot is left alone. Audited as the system's. Returns the bots it changed."""
        from . import repositories

        changed = []
        for (bot,) in c.execute(
            "SELECT DISTINCT s.filled_by FROM seats s JOIN bots b ON b.id=s.filled_by "
            "WHERE s.filled_by<>'' AND b.state<>'archived' ORDER BY s.filled_by"
        ).fetchall():
            # Best effort per bot, as arm_live_seats: one bot's failure does not stop the others.
            c.execute("SAVEPOINT seat_repositories")
            try:
                if repositories.seat_default(c, self.settings.catalog_dir, bot, "system"):
                    changed.append(bot)
                c.execute("RELEASE seat_repositories")
            except (Problem, ValueError):
                c.execute("ROLLBACK TO seat_repositories")
                c.execute("RELEASE seat_repositories")
        return changed

    def start_setup(self, c, who, slug):
        """A person who manages a parked starter says anything to it: its setup has begun, so its routines go on
        (`arm_routines`). Anyone else's message to it changes nothing. Returns the first armed routine's key or None."""
        slug = (H.resolve_bot(c, slug) or {}).get("id", slug)
        row = c.execute("SELECT onboarding_state FROM bot_config WHERE bot=?", (slug,)).fetchone()
        if (
            row
            and statuses.is_parked(row["onboarding_state"])
            and who.role in ("owner", "human")
            and (self.auth.bot_manager(c, who, slug) or self.auth.operator(c, who, slug))
        ):
            armed = self.arm_routines(c, who, slug)
            return armed[0]["id"] if armed else None
        return None

    def arm_routines(self, c, who, slug):
        """Setting a bot up turns on the routines its template came with: the template seeds them off, and starting the
        setup (Start setup, go-live) is the go-ahead, so nobody approves them separately. Once per bot, and only a
        routine nobody has changed since it was made (routines.untouched): one a person turned off, edited or left as a
        draft stays as it is. A built-in bot's routines are started by the server's own rules, so going live starts none
        of them, unless it is a starter (the Design Owner). Returns the routines it turned on, `{id, name}` each (the id
        is the template's key)."""
        declared = self._declared(c, slug)
        template = declared.get("template")
        if declared.get("routine_armed") or not template:
            return []
        card = next((card for card in read_cards(self.settings) if card["template"] == template), {})
        if card.get("bootstrap") and not card.get("starter"):
            return []
        found = [
            (entry, where)
            for entry in self._template_routines(c, template)
            if (where := routines.seeded(c, slug, entry))
        ]
        if not found:
            return []  # not built yet: a later go-live or setup turns them on
        declared["routine_armed"] = [entry["id"] for entry, _ in found]
        self._write_config(c, slug, declared)
        armed = []
        for entry, (sid, row) in found:
            if row["enabled"] or not routines.untouched(c, sid, row):
                continue
            routines.switch_on(c, who.actor, row)
            H.event(
                c, who.actor, "bot.routine_armed", slug, {"routine": entry["id"], "automation": row.get("automation")}
            )
            armed.append({"id": entry["id"], "name": row.get("name") or row.get("title") or entry["title"]})
        return armed

    def on_runner_enrolled(self, c, runner_id, operator):
        """Enrolling the owner's Mac after the wizard finishes wires it up too, so the order
        the company happens to do things in does not decide whether its bots ever start."""
        from .shared_bots import place_pending

        branches = place_pending(c, operator, runner_id, self.admin, self.execution, self.settings.github_owner)
        if operator != self.auth.owner_id(c):
            return branches
        if not load(c)["completed"]:
            return branches
        self.complete_company(c)  # the built-ins it can run now, and what they complete
        record = load(c)  # as complete_company left it (its hand-off step writes the record)
        placed = self._wire(c, record, "human:" + operator, runner_id)
        self._store(c, record, "human:" + operator)
        self.hand_off(c)  # the Assistant may run only now (_wire activated it)
        return branches + placed

    def _wire(self, c, record, actor, runner_id=None):
        """Hand the unplaced bots to a machine and record which one took them. With several
        enrolled, the newest wins: it is the one the person just set up."""
        if runner_id:
            row = c.execute("SELECT id,label FROM runners WHERE id=? AND revoked_at IS NULL", (runner_id,)).fetchone()
        else:
            row = c.execute(
                "SELECT id,label FROM runners WHERE owner_id=? AND revoked_at IS NULL "
                "ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (self.auth.owner_id(c),),
            ).fetchone()
            if not row:
                # The owner changed after the machine enrolled; a lone online machine is still
                # the one this company's bots belong on.
                online = c.execute(
                    "SELECT id,label FROM runners_with_state WHERE revoked_at IS NULL AND last_seen_at>?",
                    (runner_online.cutoff(),),
                ).fetchall()
                row = online[0] if len(online) == 1 else None
                if row:
                    # Only the owner's machines may host every bot, so this one becomes the owner's.
                    c.execute("UPDATE runners SET owner_id=? WHERE id=?", (self.auth.owner_id(c), row["id"]))
                    H.event(c, actor, "runner.adopted", row["id"], {"owner": self.auth.owner_id(c)})
        if not row:
            self._adopt_cloud(c, actor)
            return []
        placed = self.assign_pending(c, row["id"])
        self._activate_bootstrap(c, actor)
        if placed:
            # Only a machine that actually took bots is the one onboarding wired things to.
            record["assigned_to"] = {"runner_id": row["id"], "label": row["label"]}
            H.event(c, actor, "onboarding.assigned", row["id"], {"bots": placed})
        return placed

    def _adopt_cloud(self, c, actor):
        """Tico Cloud with no computer yet: bots run on cloud machines (shared, or their own by role), made for work,
        and the bootstrap bots are activated on them. Nothing until HQ has listed its sizes (`on_cloud_offered`)."""
        from . import cloud_machines

        if not cloud_machines.hosted_offered(c, self.settings):
            return False
        for found in c.execute(
            "SELECT bc.bot FROM bot_config bc JOIN bots b ON b.id=bc.bot LEFT JOIN "
            "assignments a ON a.bot=bc.bot WHERE a.bot IS NULL AND b.state<>'archived' "
            "ORDER BY bc.bot"
        ).fetchall():
            cloud_machines.adopt(c, found["bot"], actor)
        self._activate_bootstrap(c, actor)
        return True

    def on_cloud_offered(self, c):
        """HQ has just listed its machine sizes (the cloud machines manager's sync). A setup finished before then, with
        no computer, left its bots unplaced and its bootstrap bots planned: they go on cloud machines now, the same way
        as had the sizes been known when it finished."""
        if load(c)["completed"]:
            self._adopt_cloud(c, H.TICO_ACTOR)
            self.hand_off(c)

    def _activate_bootstrap(self, c, actor):
        """Activate the bootstrap bots (the assistant, Agent Ops) and the starters once a machine hosts
        them. Every other bot is set up by Agent Ops, and Agent Ops cannot be handed a task while it is
        planned, so leaving these to a separate click strands the whole setup."""
        cards = {card["template"]: card for card in read_cards(self.settings)}
        who = self.auth.owner_identity(c)
        for row in c.execute(
            f"SELECT bc.bot,bc.revision,{BS.CONFIG} AS config FROM bot_config bc {BS.JOIN} JOIN bots b ON b.id=bc.bot "
            "WHERE b.state='planned' AND (EXISTS(SELECT 1 FROM assignments a WHERE a.bot=bc.bot) OR "
            "EXISTS(SELECT 1 FROM cloud_machines m WHERE m.bot=bc.bot AND m.mode='cloud')) "
            "ORDER BY bc.bot"
        ).fetchall():
            declared = _json(row["config"], {}) or {}
            # A starter is parked (`needs_setup`), so activating it lets it answer a person and nothing else.
            if not ((cards.get(declared.get("template")) or {}).get("bootstrap") or declared.get("materialize")):
                continue
            self.admin.update_bot(
                c, who, row["bot"], M.BotDefinitionUpdate(status="active", expected_revision=row["revision"])
            )
            H.event(c, actor, "onboarding.activated", row["bot"], {})

    # ------------------------------------------------------------------ internals
    @staticmethod
    def _store(c, record, actor):
        record = {**record, "updated_at": H.now(), "updated_by": actor}
        # The document holds `updated`, as it always has; only what the code hands out calls it `updated_at`.
        stored = {**{k: v for k, v in record.items() if k != "updated_at"}, "updated": record["updated_at"]}
        c.execute(
            "INSERT INTO registry_metadata VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (KEY, encode(stored)),
        )
        return record

    def _plan(self, record, cards, names):
        """What onboarding builds: the templates the product requires first (Agent Ops), so it exists
        before anything asks it for work, then everything the person picked. The assistant is a
        pick like any other; its card slug is the environment's assistant bot."""
        plan = {}
        for card in sorted(cards.values(), key=lambda card: card["slug"]):
            if not card["required"]:
                continue
            card = render(card, names)
            plan[self._bot_slug(card["slug"])] = {
                "template": card["template"],
                "display_name": card["name"],
                "instructions": card["instructions"],
            }
        for slug, choice in record["selected"].items():
            bot = self._bot_slug(slug)
            if bot == AGENT_OPS:
                # Agent Ops' entry is reserved: a pick may rename it or write its instructions, never make it another
                # template (a pick saved before the rename names the old one).
                if choice.get("template") not in (H.AGENT_OPS_SLUG, AGENT_OPS):
                    continue
                choice = {**choice, "template": H.AGENT_OPS_SLUG}
            plan[bot] = dict(choice)
        return plan

    def _bot_slug(self, card_slug):
        """The id of the bot a card makes: the install's Assistant, Agent Ops by its first id, else the card's slug."""
        if card_slug == H.AGENT_OPS_SLUG:
            return AGENT_OPS
        return self.settings.assistant_bot if card_slug == ASSISTANT_TEMPLATE_SLUG else card_slug

    @staticmethod
    def _declared(c, slug):
        row = BS.one(c, slug)
        if not row:
            raise Problem("not_found", "Bot not found: " + str(slug), 404)
        return _json(row["config"], {}) or {}

    @staticmethod
    def _write_config(c, slug, declared):
        BS.write(c, slug, declared)

    def _runtime(self, c, card):
        """The model a bot built from this card runs on: the card's own pick when it names a
        current model of an enabled provider, else the company default, else the first enabled
        provider's recommended model. With no provider chosen it is None, never a vendor: the
        bot follows the company default and runs once one is chosen."""
        company = providers.load(c, self.settings)
        models = providers.accepted(c)
        named = models.get(str(card.get("model") or ""))
        own = {}
        if named and not named.get("deprecated") and named.get("provider") in company["enabled"]:
            own = {"model": named["id"], "runtime": named["runtime"]}
        try:
            runtime, model = providers.resolve(company, own, what="Onboarding")
        except providers.NoProvider:
            return None
        # A company default on a model only a harness reported, since unreported, still saves as it is.
        choice = models.get(model) or {"id": model}
        effort = str(card.get("reasoning_effort") or "").strip().lower()
        return choice["id"], (
            effort if effort in tuple(choice.get("efforts") or ()) else choice.get("default_effort") or ""
        )

    def _define(self, c, who, slug, choice, card, reports_to=""):
        """Create the bot, or bring an existing definition up to the chosen name. A bot that
        is already running is never demoted back to planned."""
        summary = str(card.get("summary") or "")
        found = H.resolve_bot(c, slug)
        bot_id = (found or {}).get("id", slug)
        existing = c.execute("SELECT revision FROM bot_config WHERE bot=?", (bot_id,)).fetchone()
        if not existing:
            slug = H.agent_ops_slug(c) if slug == AGENT_OPS else slug  # made under its slug; new_bot_id keeps its id
            picked = self._runtime(c, card)
            # No provider yet: a stand-in model satisfies the definition, then the bot is left to follow the company default.
            model, effort = picked or next(
                (row["id"], row.get("default_effort") or "")
                for row in providers.accepted(c).values()
                if row.get("provider") and not row.get("deprecated")
            )
            self.admin.create_bot(
                c,
                who,
                M.BotDefinitionCreate(
                    slug=slug,
                    display_name=choice["display_name"],
                    description=summary,
                    status="planned",
                    repo="bot-" + slug,
                    thread_mode="personal",
                    reports_to=reports_to or None,
                    shared=bool(card.get("shared")),
                    template=choice["template"],
                    model=model,
                    effort=effort,
                    owners=[H.actor_id(who.actor)],
                ),
            )
            bot_id = H.resolve_bot(c, slug)["id"]  # the id create_bot gave it
            if card.get("session") == "task":
                BS.update(c, bot_id, {"session": "task"})
            if not picked:
                self._follow_default(c, bot_id)
        else:
            before = self.admin.definition(c, bot_id)
            if (before["display_name"], before["description"]) != (choice["display_name"], summary):
                self.admin.update_bot(
                    c,
                    who,
                    bot_id,
                    M.BotDefinitionUpdate(
                        display_name=choice["display_name"], description=summary, expected_revision=existing["revision"]
                    ),
                )
        declared = self._declared(c, bot_id)
        declared.update(
            template=choice["template"], instructions=choice["instructions"], template_version=releases.version()
        )
        self._write_config(c, bot_id, declared)
        return bot_id

    def _follow_default(self, c, slug):
        """Leave a bot's runtime and model unnamed, so it runs on the company's default once one is chosen
        (providers.fill), the way a bot from the registry with none does."""
        declared = self._declared(c, slug)
        for key in ("runtime", "model", "harness", "reasoning_effort"):
            declared.pop(key, None)
        self._write_config(c, slug, declared)
        c.execute("UPDATE bots SET effort='' WHERE id=?", (slug,))

    def _setup_task(self, c, who, slug, choice, card, answers):
        """Agent Ops builds every bot people picked. A bootstrap template (the assistant, Agent Ops
        itself) is materialized by the machine at first run, so it gets no task."""
        if card.get("bootstrap") or not H.bot(c, AGENT_OPS) or slug == AGENT_OPS:
            return None
        declared = self._declared(c, slug)
        if declared.get("setup_task_id"):
            return declared["setup_task_id"]  # completing twice never reopens the work
        title = "Set up " + choice["display_name"] + " from the " + choice["template"] + " template"
        if choice.get("title_prefix"):
            title = choice["title_prefix"].strip() + " " + title
        from .agent_ops_act import request_task

        # The setup's steps are Agent Ops' working instructions: they reach it through its run, not the task's chat.
        task = request_task(
            c,
            self.auth,
            who,
            title,
            instructions=setup_body((H.bot(c, slug) or {}).get("slug", slug), choice, answers),
        )
        declared["setup_task_id"] = task["id"]
        self._write_config(c, slug, declared)
        return task["id"]
