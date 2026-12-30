# pyright: strict
"""The answers of the Bots routes (backend/openapi_v2.py gathers them)."""

from ..api_contract import ref
from ._base import SCHEMAS, items, obj, scalar

# The capabilities a harness may declare (backend/harnesses.py HARNESS_CATALOG), by the type of their value.
_HARNESS_FLAGS = (
    "api_key_check",
    "api_key_in_turn",
    "api_key_login",
    "browser_sign_in",
    "compaction",
    "compaction_events",
    "goal_runs_across_turns",
    "isolated_user",
    "own_compaction",
    "own_config_home",
    "paste_code",
    "persistent_session",
    "readiness",
    "repo_commands",
    "repo_permission_lint",
    "resume_after_interrupt",
    "serial_cold_start",
    "sign_out",
    "skill_events",
    "steer",
    "subscription_connect",
    "subscription_profiles",
    "tool_events",
    "voice_session",
)
_HARNESS_WORDS = (
    "account",
    "api_keys",
    "container_login",
    "mcp_unsupported",
    "model_list",
    "model_report",
    "profile_home",
    "resume_command",
    "sign_in_status",
    "subscription_marker",
    "terminal_login",
    "voice_session_runner",
    "weekly_usage",
)
_HARNESS_LISTS = ("api_key_env", "mcp_transports", "profile_home_overrides", "switch_unavailable_on")

SCHEMAS.update(
    {
        "TaskFlow": obj({"going": "i", "waiting": "i"}, required=["going", "waiting"]),
        # What a bot's tasks run on (backend/task_models.py stored): an empty model is the bot's own model.
        "TaskModelSetting": obj(
            {
                "harness": {"type": "string", "description": "Empty without a model, or for the model's own"},
                "model": {"type": "string", "description": "Empty: the bot's own model runs its tasks"},
                "reasoning_effort": "s",
                "runtime": {"type": "string", "description": "Empty without a model"},
                "compact_at": {
                    "type": ["integer", "null"],
                    "description": "Where a task's conversation compacts, in tokens; null is the model's default",
                },
            }
        ),
        # Whether a bot's computer can run a runtime and model now (backend/readiness.py can_run, task_models.readiness).
        "ModelReadiness": obj(
            {
                "can_run": {"type": ["boolean", "null"], "description": "null: not known yet (offline, no report)"},
                "applicable": {"type": "boolean", "description": "false for a bot an external agent runs"},
                "computer": {"anyOf": [obj({"id": "s", "label": "n"}), {"type": "null"}]},
                "runtime": "n",
                "online": "b",
                "bot_ready": "b",
                "bot_problems": items("s"),
                "reported": {
                    "type": "boolean",
                    "description": "The computer reports this runtime and model for the bot",
                },
                "problem": {"type": "string", "description": "Why it cannot run, or cannot be told yet"},
                "fix": {"type": "string", "description": "With can_run false: what a person does"},
                "link": {"type": "string", "description": "With can_run false: where they do it"},
                "sign_in": {"type": "boolean", "description": "The model has no working sign-in on this computer"},
                "until": {"type": "string", "description": "When the provider's hold on its payer ends"},
                "warning": {"type": "string", "description": "A sign-in that works now but needs attention"},
                "gateway": {"type": "string", "description": "Its turns run on Tico models until it is signed in"},
            },
            required=["can_run", "applicable", "computer", "runtime"],
        ),
        "BotTaskModelSaved": obj(
            {
                "bot": {"type": "string", "description": "The bot's id"},
                "task_model": {"oneOf": [ref("TaskModelSetting"), {"type": "null"}]}
                | {"description": "What its tasks run on now; null: the same as the bot"},
                "revision": {"type": "integer", "description": "The bot's configuration revision after the save"},
                "readiness": {
                    "anyOf": [ref("ModelReadiness"), {"type": "null"}],
                    "description": "With a task model: whether the bot's computer can run it now (its tasks run on the "
                    "bot's own model until it can); else null",
                },
                "warning": {
                    "type": "string",
                    "description": "Plain words for a cheaper task model on a bot that sends, spends, publishes or "
                    "writes; it saved all the same. Empty otherwise",
                },
            }
        ),
        "Bot": obj(
            {
                "id": {
                    "type": "string",
                    "description": "The bot's stable id (its slug for a bot made before ids, else a UUIDv7); the slug is a renameable label. "
                    "Absent on a bot the caller may only see: match that one by its slug",
                },
                "slug": "s",
                "display_name": "s",
                "state": {"enum": ["active", "paused", "planned", "quarantined", "archived"]},
                "online": "b",
                "queued": "i",
                "description": "s",
                "folder": {
                    "type": "string",
                    "description": "Its checkout's folder on a computer; clients find its files by this, never by its slug.",
                },
                "reports_to": "n",
                "team": "n",
                "owner_id": "n",
                "owners": {
                    **items(
                        obj(
                            {"id": "s", "name": "s", "email": "s", "photo": "s", "photo_url": "s"},
                            required=["id", "name", "email"],
                        )
                    ),
                    "description": "The people it works for (its primary users)",
                },
                "bot_owners": {
                    **items(obj({"id": "s", "name": "s"})),
                    "description": "Its creator and co-owners, who may manage it",
                },
                "created_at": "n",
                "last_turn_at": "n",
                "revision": {
                    "type": ["integer", "null"],
                    "description": "Its settings' revision; null with none saved",
                },
                "model": "s",
                "runtime": "s",
                "host": "s",
                "effort": "n",
                "harness": "s",
                "repo": "s",
                "repo_url": "s",
                "private_tasks_default": "b",
                "template": "s",
                "template_version": "s",
                "update_subscriptions": items("s"),
                "shared": "b",
                "shared_from": {"type": "string", "description": "The bot this one is a shared copy of, else empty"},
                "session": {
                    "type": ["object", "null"],
                    "description": "On a shared copy: the original's session settings",
                },
                "fallback": {
                    "type": ["object", "null"],
                    "description": "The stored fallback, inherited on shared copies",
                },
                "temp": "b",
                "output_style": {"enum": ["Concise", "Explanatory", "Learning", "Proactive", None]},
                "verbosity": {"enum": ["low", "medium", "high", None]},
                "task_model_warning": "s",
                "manages_reports": "b",
                "wake": {"type": "object", "description": "Its waits (backend/wake_presets.py waits)"},
                "profile": {
                    "type": "object",
                    "description": "Its profile and the values it runs on (backend/profiles.py)",
                },
                "thread_mode": "s",
                "draining": "b",
                "claim_scoped": {"type": "boolean", "description": "Its claims are limited to one task"},
                "claim_task": {"type": ["string", "null"], "description": "That task, when the caller may read it"},
                "assignment": {"type": ["object", "null"], "description": "The computer it is on, or null"},
                "notes": "i",
                "agent": {"type": ["object", "null"], "description": "An external agent's presence, or null"},
                "goal_active": "b",
                "status": {"type": ["object", "null"]},
                "turns_at_once": {"type": ["integer", "null"]},
                "task_model": {"oneOf": [ref("TaskModelSetting"), {"type": "null"}]}
                | {
                    "description": "On a bot whose configuration the caller may read: what its tasks run on; null is "
                    "the same as the bot"
                },
                "compact_at": {
                    "type": ["integer", "null"],
                    "description": "On a bot whose configuration the caller may read: where its conversation "
                    "compacts, in tokens (its saved size, else its model's default)",
                },
                "task_flow": ref("TaskFlow"),
                "access": ref("Access"),
                "onboarding_state": "s",
                "stage": {
                    "enum": ["onboarding", "active"],
                    "description": "Onboarding (learns only: no tasks, routines or sends) until a person above it marks onboarding complete, then active",
                },
                "can_complete_onboarding": {
                    "type": "boolean",
                    "description": "While onboarding: whether the caller may mark its onboarding complete",
                },
                "onboarding_ready": {
                    "type": ["object", "null"],
                    "description": "While onboarding: the bot's \"I'm ready\" ({at, summary}), or null",
                },
            },
            required=["slug", "display_name", "state", "owners", "access"],
        ),
        "BotFallbackSetting": obj(
            {"harness": "s", "model": "s", "reasoning_effort": "s", "runtime": "s", "compact_at": "i"},
            required=["harness", "model", "reasoning_effort", "runtime"],
        ),
        "BotDetail": obj(
            {
                "id": {
                    "type": "string",
                    "description": "The bot's stable id (its slug for a bot made before ids, else a UUIDv7); the slug is a renameable label",
                },
                "slug": "s",
                "display_name": "s",
                "description": "s",
                "state": "s",
                "online": "b",
                "queued": "i",
                "status": {"type": ["object", "null"]},
                "reports_to": "n",
                "reports_to_name": "s",
                "owner_id": "n",
                "owner_name": "s",
                "team": "n",
                "owners": "a",
                "goals": "s",
                "turns_at_once": {"type": ["integer", "null"]},
                "revision": {
                    "type": ["integer", "null"],
                    "description": "Its settings' revision (null with none saved): a definition write sends it back",
                },
                "shared_from": {"type": "string", "description": "The original bot id for a shared copy, else empty"},
                "fallback": {"oneOf": [ref("BotFallbackSetting"), {"type": "null"}]},
                "compact_at": {
                    "type": ["integer", "null"],
                    "description": "For a caller who can read it: where its conversation compacts, in tokens",
                },
                "task_flow": ref("TaskFlow"),
                "routines": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {"id": {"type": "string"}, "name": {"type": "string"}, "on": {"type": "boolean"}},
                    },
                    "description": "For a caller who can read it: the bot's routines (its automations, the first 20) and "
                    "whether each is on now",
                },
                "cant_run": {
                    "type": ["object", "null"],
                    "properties": {
                        "cause": {"type": "string"},
                        "fix": {
                            "enum": [
                                "resume",
                                "release_quarantine",
                                "finish_setup",
                                "assign_computer",
                                "release_hold",
                                "resume_company",
                                "unlock_cloud",
                                "add_credit",
                                "open_computers",
                                "open_ask",
                                None,
                            ]
                        },
                        "task": {
                            "type": "object",
                            "properties": {"id": {"type": "string"}, "title": {"type": "string"}},
                            "description": "The task a planned bot is being made on, for a caller who may open it",
                        },
                        "ask": {
                            "type": "object",
                            "properties": {
                                # An OK (an approval): org_routes._making.
                                "kind": {"enum": ["ok"]},
                                "mine": {"type": "boolean"},
                                "line": {"type": "string"},
                            },
                            "description": "The ask on that task the bot waits on: whether it is the caller's, and its "
                            "words for a caller who may open the task",
                        },
                    },
                    "description": "For a caller who can read it: why the bot can't run (a sentence) and the one fix, "
                    "or null while it can run. A bot being made on a task names it (`task`) and the ask it waits on "
                    "(`ask`); `open_ask` opens that ask on its task",
                },
                "wait": {
                    "type": ["object", "null"],
                    "properties": {
                        "detail": {"type": "string"},
                        "code": {"type": "string"},
                        "fix": {
                            "type": ["object", "null"],
                            "properties": {
                                "label": {"type": "string"},
                                "href": {"type": ["string", "null"]},
                                "post": {"type": "string"},
                            },
                        },
                        "until": {"type": ["string", "null"]},
                    },
                    "description": "For a caller who can read it: what stops the bot's queued work, in the words its "
                    "chat says (backend/wait_reasons.py), with the claim's `code`, the one fix (a page to open, or "
                    "`post` for an action such as Wake now) and, at a usage limit, `until` its reset. Null when it has "
                    "no queued work or nothing stops it. The plan and the computer holding its work are named only to a "
                    "caller who may change the bot",
                },
                "access": ref("Access"),
                "onboarding_state": "s",
                "template": "s",
                "template_version": "s",
                "stage": {
                    "enum": ["onboarding", "active"],
                    "description": "Onboarding (learns only: no tasks, routines or sends) until a person above it marks onboarding complete, then active",
                },
                "can_complete_onboarding": {
                    "type": "boolean",
                    "description": "While onboarding: whether the caller may mark its onboarding complete",
                },
                "onboarding_ready": {
                    "type": ["object", "null"],
                    "description": "While onboarding: the bot's \"I'm ready\" ({at, summary}), or null",
                },
            },
            required=["slug", "display_name", "state", "owners", "access"],
        ),
        "BotAccessView": obj(
            {
                "bot": "s",
                "see": ref("Audience"),
                "read": ref("Audience"),
                "write": ref("Audience"),
                "revision": "i",
                "you": ref("Access"),
                "teams": {
                    **items(obj({"id": "s", "name": "s"})),
                    "description": "On a read: the teams an Access editor may name (the ones the caller may see)",
                },
            },
            required=["bot", "see", "read", "write", "revision"],
        ),
        "BotList": {
            **items(ref("Bot")),
            "description": "Each bot as Bot; with ?fields=, each row holds only the named fields it has, none required. A bot "
            "the caller may only see has its profile fields only (id, slug, names, team, owners, access, stage)",
        },
        "BotInstructions": obj({"bot": "s", "content": "s", "published": "b", "updated_at": "n", "source": "s"}),
        "BotOnboarded": obj(
            {
                "bot": "s",
                "onboarding_state": "s",
                "stage": "s",
                "changed": "b",
                "ready": {
                    "type": ["object", "null"],
                    "description": "The bot's own call: its \"I'm ready\" ({at, summary})",
                },
                "routine": {
                    "type": ["string", "null"],
                    "description": "The first of the template's routines this call turned on (one a person "
                    "turned off stays off); null when it turned none on",
                },
            },
            required=["bot", "onboarding_state", "changed"],
        ),
        "BotTool": obj(
            {
                "id": "s",
                "service": "s",
                "name": "s",
                "logo_key": "n",
                "identity": "s",
                "can": items({"type": "string"}),
                "scope": {
                    "type": "object",
                    "description": "Service-specific fields, a string or a list of strings each: "
                    "database, channels, project, mailbox, sites, repo, page, effort ... (any short lowercase name)",
                },
                "note": "s",
                "status": {"enum": ["ready", "problem", "unknown", "pending"]},
            },
            required=["id", "service", "name", "logo_key", "identity", "can", "scope", "note", "status"],
            env={"type": "string", "description": "The environment variable's name, never its value"},
            detail={"type": "string", "description": "One sentence on what the tool is or how it was checked"},
            problem={"type": "string", "description": "Why status is `problem`, in words a person can act on"},
            url={"type": "string", "description": "Where the tool opens, when it has an address (the repository)"},
            pending={
                "enum": ["add", "remove", "update"],
                "description": "A request Agent Ops has not finished: `add` on a tool that is "
                "not on the bot yet (status `pending`), `remove` on a declared one being taken out, `update` on "
                "one whose can, scope or note is being changed",
            },
            task_id={"type": "string", "description": "The Agent Ops task carrying the request"},
            granted={
                "type": "object",
                "description": "The bot can use this tool through a grant in Tools: `level` (read or read_write), `kind` "
                "(api, mcp, website, or key for a key on no tool), `href` (where it opens in Tools), `tool_id`, and `default` "
                "true when it reads the tool because Everyone can read, with no grant of its own. A tool both declared in "
                "bot.yaml and granted is one row with this set",
            },
            kind={"enum": ["mcp"], "description": "`mcp` when the tool is a remote MCP server (see `mcp`)"},
            choose={
                "type": "array",
                "items": {"type": "string"},
                "description": "Several tools anyone can read give this variable (`env`), so the bot gets none of them "
                "until a person grants one: their ids. Shown to the bot, its managers and credential admins",
            },
            mcp={
                "type": "object",
                "description": "A remote MCP server: `host` (its URL's host), `transport` (http or sse) and "
                "`status` from the runner's cheap check (reachable, auth_failed, unreachable, unchecked). Never the headers",
            },
        ),
        "BotToolRegistered": obj(
            {"tool": ref("BotTool"), "task_id": "n", "yaml": "s", "credentials": "s"},
            granted={
                "type": "boolean",
                "description": "The bot already holds this tool through a grant in Tools: no entry is needed, so no task "
                "was opened (`task_id` null) and `tool` is the granted row",
            },
        ),
        "BotToolUpdated": obj(
            {"task_id": "s", "yaml": "s", "credentials": "s"},
            required=["task_id"],
            update={"type": "boolean"},
            tool={"type": "string"},
        ),
        "BotToolRemoval": obj(
            {"task_id": "s"},
            required=[],
            canceled={"type": "boolean"},
            removal={"type": "boolean"},
            tool={"type": "string"},
            detail={"type": "string"},
        ),
        "BotTools": obj(
            {"bot": "s", "tools": items(ref("BotTool")), "computer": "n", "online": "b", "reported_at": "n"},
            required=["bot", "tools", "computer", "online", "reported_at"],
        ),
        "Recent": obj({"actor": "s", "since": "s", "bots": "a"}),
        "BotBrowserExitView": obj(
            {
                "browser_exit": {
                    "type": ["object", "null"],
                    "properties": {"runner_id": {"type": "string"}, "name": {"type": "string"}},
                }
            },
            choices=items(obj({"runner_id": "s", "label": "s", "owner_id": "s"})),
            may_change=scalar("b"),
            required=["browser_exit"],
        ),
        # Failed-run back-off and run budgets (backend/run_failures.py, backend/turn_budgets.py).
        "BotBudgetState": obj(
            {
                "bot": "s",
                "turns_per_hour": "i",
                "turns_per_day": "i",
                "own": {"type": "object"},
                "team": {"type": "object"},
                "runs": {"type": "object"},
                "held": {"type": ["object", "null"]},
                "run_hold": {"type": ["object", "null"]},
                "revision": "i",
                "released": "b",
            }
        ),
        "BotReleased": obj({"bot": "s", "released": {"type": "object"}}),
        "TeamBudgetState": obj({"turns_per_hour": "i", "turns_per_day": "i", "defaults": {"type": "object"}}),
        # Bot profiles (backend/profiles.py).
        "ProfileChoice": obj(
            {
                "name": "s",
                "label": "s",
                "description": "s",
                "digest_hour": {"type": ["integer", "null"]},
                "pulls": "s",
                "sweeps": "b",
                "takes": "s",
                "rules": {"type": "array", "items": {"type": "object"}},
            }
        ),
        "ProfileChoices": obj({"profiles": items(ref("ProfileChoice"))}),
        "BotProfileState": obj(
            {"bot": "s", "profile": {"type": "object"}, "wake": {"type": "object"}, "rules": "i", "revision": "i"}
        ),
    }
)

# A bot's Dream (backend/dream.py): a cleanup task over its own memory, with up to three questions to its requester.
SCHEMAS['BotDreamView'] = obj(
    {
        'dream': {
            'oneOf': [
                obj(
                    {
                        'task': 's',
                        'status': 's',
                        'state': {'enum': ['starting', 'dreaming', 'asking', 'done', 'stopped']},
                        'questions': {
                            'oneOf': [
                                obj(
                                    {
                                        'task_id': 's',
                                        'message_id': {
                                            'type': 'string',
                                            'description': "The bot's comment on the task's chat that @mentions its requester",
                                        },
                                        'text': 's',
                                        'mine': {
                                            'type': 'boolean',
                                            'description': "The question is put to the caller, who answers it with a reply on the task's chat",
                                        },
                                    }
                                ),
                                {'type': 'null'},
                            ]
                        },
                        'summary': 'n',
                        'doing': {
                            'type': ['string', 'null'],
                            'description': "While dreaming: the bot's one line on what it is doing now (the task note)",
                        },
                        'closed_at': 'n',
                        'started_at': 's',
                        'auto': {
                            'type': 'boolean',
                            'description': 'Started by the nightly run (Auto dream), not by a person',
                        },
                        'reason': {
                            'type': ['string', 'null'],
                            'description': "An auto dream's reason: the first line of its body",
                        },
                    }
                ),
                {'type': 'null'},
            ]
        }
    }
)

# The Slack messages a bot read (backend/messaging.py `_slack_message`): the owner only, from the channels it reads.
SCHEMAS["SlackMessage"] = obj(
    {
        "event_id": "s",
        "channel": "s",
        "thread_ts": "s",
        "ts": "s",
        "author": "s",
        "text": {"type": "string", "description": "Empty for a deleted message"},
        "deleted": "b",
        "edited": "b",
        "state": "s",
        "reason": "n",
        "url": {"type": "string", "description": "The message in Slack: its permalink, or Slack's channel redirect"},
    }
)

SCHEMAS["SlackThread"] = obj({"channel": "s", "thread_ts": "s", "messages": items(ref("SlackMessage"))})

SCHEMAS["SlackPass"] = obj(
    {"id": "s", "created_at": "s", "count": "i", "skipped": "i", "messages": items(ref("SlackMessage"))}
)

# A bot's sidebar (backend/bot_task_tabs.py read): its widgets in order and its fixed task tabs. The Assistant's is
# the caller's own.
SCHEMAS["BotSidebar"] = obj(
    {
        "bot": "s",
        "widgets": items(
            obj(
                {
                    "id": {
                        "type": "string",
                        "description": "A built-in (updates, tasks, files, tools) or a pinned page (page:<file id>), "
                        "whose content GET /api/v2/places/bot:<bot> gives the caller",
                    },
                    "hidden": "b",
                    "height": {
                        "type": ["integer", "null"],
                        "description": "The most it grows to, in pixels; null is its natural height",
                    },
                },
                required=["id", "hidden", "height"],
            )
        ),
        "tabs": items(
            obj(
                {
                    "key": {"enum": ["needs", "active", "blocked", "others"]},
                    "builtin": {"enum": ["needs", "active", "blocked", "done", None]},
                    "name": "s",
                    "show_count": "b",
                    "conditions": items(
                        obj(
                            {
                                "field": "s",
                                "value": {"type": ["integer", "string", "array"], "items": {"type": "string"}},
                            },
                            required=["field", "value"],
                        )
                    ),
                },
                required=["key", "name", "show_count"],
            )
        ),
        "saved": "b",
        "personal": {"type": "boolean", "description": "The Assistant's: each person keeps their own"},
        "can_edit": "b",
        "updated_at": "n",
        "updated_by": "n",
    }
)

SCHEMAS.update(
    {
        # backend/bot_settings_routes.py bot_pause_state.
        "BotPauseState": obj(
            {
                "state": "s",
                "revision": {
                    "type": ["integer", "null"],
                    "description": "Its settings' revision (null with none saved): a pause or resume sends it back",
                },
                "can_control": "b",
                "owner_id": {"type": "string", "description": "Its operator's name (or id)"},
                "paused_by": {
                    "type": ["object", "null"],
                    "properties": {"name": {"type": "string"}, "at": {"type": "string"}},
                    "description": "The person who paused it and when, or null",
                },
                "open_tasks": "i",
            },
            required=["state", "revision", "can_control", "open_tasks"],
        ),
        # backend/people_routes.py models: the model catalog (providers.MODEL_CATALOG with harnesses attached) and the
        # harnesses (harnesses.HARNESS_CATALOG).
        "ModelChoice": obj(
            {
                "id": "s",
                "label": "s",
                "runtime": "s",
                "provider": "s",
                "context_tokens": "i",
                "efforts": items("s"),
                "default_effort": "s",
                "deprecated": "b",
                "recommended": "b",
                "harnesses": items("s"),
                "compact_default": {"type": ["integer", "null"]},
                "served": {
                    "type": "boolean",
                    "description": "A provider the company turned on runs it (OpenRouter runs every pi model). A Tico model only where the company already uses one",
                },
                "maker": "s",
                "description": "s",
                "meeting": {"type": "boolean", "description": "Meetings may reply on it"},
                "codex_min_version": {
                    "type": "string",
                    "description": "A Codex model's oldest Codex release that runs it",
                },
                "tier": {
                    **obj({"level": "n", "fast": "b", "version": "s", "auto": "b"}),
                    "description": "A Tico model tier's version: its level (gateway.levels), fast or not",
                },
            },
            required=["id", "label"],
        ),
        "ModelHarness": obj(
            {
                "id": "s",
                "label": "s",
                "name": "s",
                "runtime": "s",
                "offered": "b",
                "external": "b",
                "capabilities": {
                    **obj(
                        {
                            **{flag: "b" for flag in _HARNESS_FLAGS},
                            **{word: "s" for word in _HARNESS_WORDS},
                            **{name: items("s") for name in _HARNESS_LISTS},
                        },
                        required=[],
                    ),
                    "description": "What the harness can do (backend/harnesses.py): each set only where it applies",
                },
            },
            required=["id", "name"],
        ),
        "ModelChoices": obj(
            {
                "models": items(ref("ModelChoice")),
                "harnesses": items(ref("ModelHarness")),
                "gateway": obj(
                    {
                        "as_of": "s",
                        "levels": items(obj({"id": "s", "name": "s"})),
                        "tiers": {
                            "type": "object",
                            "description": "Each Tico model tier by id",
                            "additionalProperties": obj(
                                {
                                    "name": "s",
                                    "level": "s",
                                    "fast": "b",
                                    "current": "s",
                                    "versions": items(
                                        obj(
                                            {
                                                "version": "s",
                                                "id": "s",
                                                "model": "s",
                                                "price": obj(
                                                    {"input": "f", "output": "f", "cached_input": "f"}, required=[]
                                                ),
                                                "context": "i",
                                            },
                                            required=["version", "id", "model", "price"],
                                        )
                                    ),
                                }
                            ),
                        },
                    }
                ),
                "enabled_providers": items("s"),
                "default": obj({"runtime": "n", "model": "n"}, required=[]),
            },
            required=["models", "harnesses", "enabled_providers", "default"],
        ),
    }
)
