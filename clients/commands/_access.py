"""Who sees which tool: AUDIENCE, the Assistant's and the Rules Owner's lists, `offered_to` and `listing`.

Moved from clients/hubtools.py; clients/commands/__init__.py says how the table is put together."""

from clients.commands import computer_upkeep, connections, improve, page_history, pipelines, tools_admin
from clients.commands import org as hubtools_org

from clients.commands._registry import TOOLS, tool
from clients.commands._requester import AGENT_OPS, BOTS, COUNSEL, KINDS, PEOPLE, REQUESTER


# `hub` commands with no tool: they write the Mac's own workspace (`clients/catalog.py`), which
# the hub cannot reach, so Agent Ops runs them in a shell. Everything else is in both doors.
# `tico_db` runs where the database credential is, on the runner; the server's MCP endpoint
# has neither the credential nor any business connecting to a team database. A person makes and
# revokes service keys in their own shell: a new key is shown to them, never to an agent's context.
# `tico_team_icon` streams a local image file; the JSON tool transport cannot open that path.
SHELL_ONLY = {
    "tico_task_worktree_setup",
    "tico_bot_check",
    "tico_db",
    "tico_service_key_create",
    "tico_service_key_list",
    "tico_service_key_revoke",
    "tico_team_icon",
    # This shell's own profiles (clients/profiles.py) and a live stream no MCP call can hold (clients/events_tail.py).
    "tico_auth_add",
    "tico_auth_list",
    "tico_auth_use",
    "tico_auth_remove",
    "tico_events_tail",
}


# ----------------------------------------------------------------------------- calls (Tico Meet: docs/meet.md)
# A call belongs to a thread. Starting, joining, ending and attaching bots are people's acts; Agent Ops acts as the person it
# works for, and the server refuses a bot on each of them. Every read checks the caller's access to the thread.
CALL_TOOLS = (
    "tico_call_list",
    "tico_call_show",
    "tico_call_start",
    "tico_call_join",
    "tico_call_token",
    "tico_call_leave",
    "tico_call_end",
    "tico_call_retry",
    "tico_call_bot_add",
    "tico_call_bot_remove",
)


for _spec in hubtools_org.TOOLS:
    tool(
        _spec["name"],
        _spec["description"],
        _spec["properties"],
        _spec["required"],
        writes=_spec["writes"],
        pack=_spec.get("pack", "unlisted"),
    )(_spec["fn"])


# The email reads are everyone's: a person, the Assistant and a bot, at the mailbox level the server checks
# (backend/modules/channels/mail/mail.py), so they take the default audience (KINDS).
AUDIENCE = {
    "tico_settings_plan_exit_routing": ("owner", "admin"),
    "tico_settings_burst_rehome": ("owner", "admin"),
    "tico_settings_burst_autoscale": ("owner", "admin"),
    "tico_social_connect": ("owner", "admin"),
    "tico_social_post": BOTS,
    # The server also refuses a bot whose own Social posts need an OK.
    **{
        name: ("owner", "admin") + BOTS
        for name in ("tico_social_post_update", "tico_social_post_delete", "tico_social_queue_set")
    },
    "tico_social_upload": PEOPLE + BOTS,
    "tico_social_reply_comment": BOTS,
    "tico_social_reply_dm": BOTS,
    "tico_social_reply_review": BOTS,
    **{
        name: PEOPLE
        for name in (
            "tico_alerts_show",
            "tico_alerts_set",
            "tico_alerts_verify",
            "tico_alerts_confirm",
            "tico_alerts_remove",
            "tico_alerts_test",
            "tico_alerts_company",
        )
    },
    **{
        name: REQUESTER
        for name in (
            "tico_meeting_link",
            "tico_meeting_unlink",
            "tico_task_meetings",
            "tico_task_caps",
            "tico_repo_list",
            "tico_repo_update",
            "tico_bot_repos_get",
            "tico_bot_repos_set",
            # Humans use their own rights; Agent Ops acts through `on_behalf_of`, which the server allows for no other bot.
            "tico_bot_branch",
            "tico_api",
            "tico_group_update",
            "tico_group_delete",
            "tico_org_reports_to",
            "tico_maintenance",
            "tico_maintenance_runs",
            "tico_maintenance_set",
            "tico_maintenance_run",
            "tico_credential_import",
            "tico_credential_list",
            "tico_health_check",
            "tico_health_metrics",
        )
    },
    # A bot or agent that manages the bot changes its name and description, its model and its task model
    # (report_managers); the server refuses any other bot.
    "tico_bot_update": REQUESTER + ("bot", "agent"),
    "tico_bot_model": REQUESTER + ("bot", "agent"),
    "tico_bot_task_model": REQUESTER + ("bot", "agent"),
    # A bot asks for its own credential in the chat or task its turn is on (backend/credential_cards.py); Agent Ops for any.
    "tico_credential_request": ("bot", "botops"),
    # The Tools page's owner bot proposes key grants in its own chat (backend/key_grants.py refuses any other caller); a
    # person grants on the card. Never the Assistant.
    "tico_tools_propose_grant": ("bot", "botops"),
    "tico_credential_set": AGENT_OPS + ("assistant",),
    "tico_message_redact": AGENT_OPS,
    "tico_support_file": AGENT_OPS,
    "tico_bot_repo_create": ("owner", "botops"),
    # Finish setup (backend/onboarding.py): the owner finishes it, and an admin reads it. A person's own agent, handed over
    # from setup (docs/connect-an-agent.md), uses these with their personal token.
    **{name: PEOPLE for name in ("tico_token_list", "tico_token_create", "tico_token_revoke")},  # people's own
    "tico_setup_show": ("owner", "admin"),
    "tico_setup_complete": ("owner",),
    "tico_repo_review": ("bot", "botops"),
    "tico_repo_product_create": ("owner", "bot", "botops"),  # a bot needs Create product repositories (server)
    # The Tools Owner gives and takes back a bot's key with the rights of the person who asked it (the server lends them
    # on Tools changes only, backend/tools_delegation.py); any other bot is refused with who can.
    **{name: REQUESTER + ("bot",) for name in ("tico_credential_grant", "tico_credential_revoke", "tico_tool_level")},
    "tico_credential_delete": REQUESTER + ("bot", "agent"),
    **{
        name: REQUESTER
        for name in (
            "tico_bot_create",
            "tico_bot_restore",
            "tico_bot_turns_at_once",
            "tico_computer_turns_at_once",
            "tico_agent_pair_show",
            "tico_agent_pair_approve",
            "tico_agent_pair_decline",
            "tico_bot_place",
            "tico_bot_go_live",
            "tico_task_model",
            "tico_bot_budget",
            "tico_bot_profile",
            "tico_bot_release",
            "tico_bot_pause",
            "tico_bot_scope",
            "tico_bot_resume",
            "tico_bot_access",
            "tico_human_access",
            "tico_group_access",
            "tico_bot_owners",
            "tico_human_add",
            "tico_bot_copy",
            "tico_skill_copy",
            "tico_bot_archive",
            "tico_meeting_delete",
            "tico_meeting_granola_status",
            "tico_meeting_granola_sync",
            "tico_meeting_pending",
            "tico_meeting_approve",
            "tico_meeting_dismiss",
            "tico_meeting_restore",
        )
    },
    **{name: REQUESTER for name in CALL_TOOLS},  # a person's act; Agent Ops acts as the person it works for
    "tico_call_note": BOTS,
    # The Assistant bot's own background run (a routine, kind `bot`) proposes a card for its person too; the server admits
    # only the Assistant bot, and only with `for` naming an active person (backend/app.py propose).
    "tico_assistant_propose": ("assistant", "bot"),
    # The morning message: the server admits only the Assistant bot's background run, once a company day per person
    # (backend/assistant.py morning). The Assistant's routine calls it, so its listing carries it too.
    "tico_assistant_morning": ("assistant", "bot"),
    # A bot checks its own drafts and appeals its own holds; a person's writes are never checked.
    "tico_rules_check": BOTS,
    "tico_rules_appeal": BOTS,
    # Whoever suggested a rule asks its OK: a bot (a person adds a rule directly).
    "tico_rules_ok": BOTS,
    "tico_rules_make": PEOPLE + ("bot", "agent"),
    # An agent may unsnooze a task it owns or requested; customer waits stay person-only on the server.
    "tico_task_unsnooze": PEOPLE + ("bot", "agent"),
    **{
        name: PEOPLE
        for name in (
            "tico_gateway_reconcile",
            "tico_run_restart",
            "tico_assistant_read",
            "tico_assistant_send",
            "tico_needs_you_show",
            "tico_inbox_show",
            "tico_inbox_mark",
            "tico_inbox_rules_show",
            "tico_inbox_rules_set",
            "tico_screen_show",
            "tico_assistant_learn",
            "tico_assistant_learned",
            "tico_brief",
            "tico_bot_recent",
            "tico_grokbot_sync",
            "tico_external_sync",
            "tico_changelog_list",
            "tico_changelog_mark_read",
            "tico_proposal_decide",
            "tico_bot_mail",
            "tico_feedback_give",
            "tico_feedback_remove",
            "tico_feedback_rule_draft",
            "tico_feedback_rule",
            "tico_seat_create",
            "tico_seat_update",
            "tico_seat_close",
            "tico_bot_app_view",
        )
    },
    "tico_tool_report": ("agent",),
    "tico_update_create": BOTS,  # only a bot posts an update
    "tico_bot_ready": BOTS,  # an onboarding bot's own "I'm ready" (backend/lifecycle.py)
    # Files are a bot's own: only a bot, or the computer running it, publishes them (and the Assistant in chat).
    **{
        name: BOTS + ("assistant",)
        for name in ("tico_file_publish", "tico_file_link", "tico_file_touch", "tico_file_import")
    },
    "tico_email_attachment_file": BOTS,  # an email's attachment saved as a file is a bot's file, as a publish is
    # A hard delete is the owner's alone; Agent Ops asks the owner who asked for it to confirm (backend/agent_ops_act.py).
    "tico_file_delete": ("owner", "botops"),
    "tico_page_card": BOTS,  # only the page's owner bot, for a person who just wrote to it there (the route checks)
    "tico_bot_app_shot": BOTS,
    # Website tools (clients/commands/browser.py, logins.py): a bot's own turn drives the browser as its account; a
    # person opens the browser on the tool's page instead, and the Assistant never signs in anywhere.
    **{t["name"]: BOTS for t in TOOLS if t["name"].startswith(("tico_browser_", "tico_login_"))},
}


# Modules that keep their own AUDIENCE (and SHELL_ONLY) lines next to their tools.
for _module in (hubtools_org, connections, computer_upkeep, improve, page_history, pipelines, tools_admin):
    AUDIENCE.update(_module.AUDIENCE)
SHELL_ONLY |= pipelines.SHELL_ONLY


COUNSEL_TOOLS = frozenset(
    {
        "tico_rules_list",
        "tico_rules_get",
        "tico_rules_add",
        "tico_rules_ok",
        "tico_doc_read",
        "tico_file_read",
        "tico_task_comment",
        "tico_task_close",
        "tico_mail_list",
        "tico_mail_read",
    }
)


# The Assistant's whole tool listing: what its rulebook and playbooks (templates/catalog/assistant) and the runner's prompt
# tell it to run, found by walking clients/hubcli's own command tree for each `tico ...` span (the same tool each command
# runs, `remotecli.tool_name`), plus the rules reads the Rules Owner's answers use. Only these are listed to an Assistant
# turn (`listing`), which keeps the model's tool list short; every tool offered to any person still runs when called by
# name or through `tico_call`, and the server's gate (`backend/route_policy.py`) and routes decide what runs.
# backend/tests/test_assistant_acts_as_you.py checks that every tool the template runs is here.
ASSISTANT_TOOLS = frozenset(
    {
        # Discovery and generic call (still bound by Assistant route middleware).
        "tico_find",
        "tico_call",
        # A key the person gives in chat: stored for a bot and granted, never read back (backend/assistant.py `allowed`).
        "tico_credential_set",
        # Tasks, the person's Needs you and Inbox, and undo (always listed).
        "tico_task_create",
        "tico_task_list",
        "tico_task_show",
        "tico_task_show_many",
        "tico_task_comment",
        "tico_task_close",
        "tico_task_done",
        "tico_task_move",
        "tico_task_reassign",
        "tico_task_answer",
        "tico_task_ask",
        "tico_needs_you_show",
        "tico_inbox_show",
        "tico_inbox_mark",
        "tico_inbox_rules_show",
        "tico_inbox_rules_set",
        "tico_origin_show",
        # Its own proposals, what it learned, and the morning message.
        "tico_assistant_propose",
        "tico_assistant_learn",
        "tico_assistant_learned",
        "tico_assistant_morning",
        # Looking things up.
        "tico_whoami",
        "tico_team_show",
        "tico_mention_search",
        "tico_human_list",
        "tico_brief",
        "tico_health_check",
        "tico_message_list",
        "tico_message_mark_read",
        "tico_message_send",
        "tico_thread_read",
        "tico_conversation_show",
        "tico_run_list",
        "tico_bot_status_list",
        "tico_changelog_list",
        "tico_changelog_mark_read",
        "tico_history_list",
        "tico_doc_search",
        "tico_doc_read",
        "tico_file_search",
        "tico_file_read",
        "tico_meeting_search",
        "tico_meeting_read",
        "tico_meeting_pending",
        "tico_meeting_approve",
        "tico_tool_list",
        "tico_tool_index",
        "tico_tool_google",
        # Goals and strategy (the owner's read-back).
        "tico_goal_list",
        "tico_goal_show",
        "tico_goal_read_back",
        "tico_goal_save",
        "tico_proposal_list",
        "tico_strategy_show",
        # Bots, routines, rules and settings it changes for the person.
        "tico_bot_pause",
        "tico_bot_resume",
        "tico_bot_model",
        "tico_bot_access",
        "tico_bot_owners",
        # Permissions inspection (backend/permissions_view.py): server enforces S13 anti-leak scoping.
        "tico_permissions_me",
        "tico_permissions_show",
        "tico_permissions_resource",
        "tico_permissions_check",
        "tico_automation_list",
        "tico_automation_get",
        "tico_automation_recent_runs",
        "tico_automation_create",
        "tico_automation_update",
        "tico_automation_versions",
        "tico_automation_restore",
        "tico_automation_guide",
        "tico_automation_templates",
        "tico_automation_template",
        "tico_rules_list",
        "tico_rules_add",
        "tico_rules_retire",
        "tico_rules_get",
        "tico_rules_read",
        "tico_rules_ask",
        "tico_rules_history",
        "tico_settings_find",
        "tico_settings_show",
        "tico_settings_set",
        "tico_group_list",
        "tico_group_update",
        # Finance, inboxes and email.
        "tico_finance_report",
        "tico_finance_act",
        "tico_inbound_inboxes",
        "tico_inbound_audience",
        "tico_inbox_send",
        "tico_email_mailboxes",
        "tico_email_inbox",
        "tico_email_search",
        "tico_email_thread",
        "tico_email_message",
        "tico_email_draft",
        "tico_email_archive",
        "tico_email_unarchive",
        "tico_email_label",
        "tico_email_unlabel",
        "tico_email_mark_read",
        "tico_email_mark_unread",
        # Publishing its work, and a page it makes for a task (its context, then the page).
        "tico_task_context",
        "tico_file_publish",
        "tico_file_import",
        "tico_file_link",
        "tico_file_touch",
        "tico_page_publish",
    }
)


# The developer tool list (backend/mcp.py tool_profile): what a code bot (both Reviewers, the QA, Release and Code
# Hygiene Owners, and a Builder a company still has) is told to run in its template, playbooks and skills (templates/catalog/<template>), and in
# the wake and stage text the server sends it. The full list is about 92k tokens of schemas, which a harness without
# tool search carries on every call; this one is a tenth of that. Only the listing shrinks: a call to any other tool the
# caller's kind allows still runs, and the `tico` CLI still reaches every route. backend/tests/test_developer_tools.py
# checks that every tool those files name is here.
DEVELOPER = "developer"
DEVELOPER_TOOLS = frozenset(
    {
        # Tasks: read, work, ask, hand on.
        "tico_task_show",
        "tico_task_list",
        "tico_task_comment",
        "tico_task_update",
        "tico_task_done",
        "tico_task_move",
        "tico_task_ask",
        "tico_task_answer",
        "tico_task_attach",
        "tico_task_create",
        # A sub-task for a teammate, from the task worked on (a QA's bug back to its Builder).
        "tico_task_file",
        # A Reviewer files its second review as a check-model sub-task.
        "tico_task_child_create",
        "tico_task_close",
        "tico_task_link",
        "tico_task_relate",
        "tico_task_label",
        "tico_task_snooze",
        "tico_task_queue",
        # A Reviewer's verdict on the PR, at the head it read (templates/catalog/_shared/.claude/skills/review-code).
        "tico_repo_review",
        # Access to a tool or a repository a code bot needs (backend/access_requests.py), never a task to a person.
        "tico_access_request",
        "tico_permissions_me",
        "tico_permissions_show",
        "tico_permissions_resource",
        "tico_permissions_check",
        "tico_task_release",
        "tico_task_worktree_add",
        "tico_task_worktree_attach",
        "tico_conversation_show",
        # Status and setup.
        "tico_bot_status_set",
        "tico_bot_setup_done",
        "tico_team_show",
        "tico_mention_search",
        # The goals it serves, and a check-in on one: the check-in is what colours a goal.
        "tico_goal_list",
        "tico_goal_checkin",
        # Pages, files and docs: specs, review and QA pages, and the screenshots on them.
        "tico_page_publish",
        "tico_file_publish",
        "tico_file_read",
        "tico_doc_read",
        "tico_doc_search",
        "tico_bot_app_view",
        "tico_bot_app_shot",
        # Agents make and read the automations they may change; the server checks the rights on every save.
        "tico_automation_get",
        "tico_automation_create",
        # Onboarding switches its routines on; the Release Owner tags releases.
        "tico_automation_list",
        "tico_automation_update",
        "tico_tag_create",
        "tico_tag_show",
        "tico_tag_update",
        # Its own sidebar, when someone asks (templates/catalog/_base/.claude/skills/arrange-your-sidebar).
        "tico_card_list",
        "tico_card_add",
        "tico_pin_add",
        "tico_pin_update",
        "tico_pin_remove",
        # The Tools registry before work by hand (templates/catalog/_shared/.claude/skills/work-with-software).
        "tico_tool_find",
        "tico_tool_guide",
        "tico_tool_guide_write",
        "tico_tool_mine",
        "tico_tool_mine_add",
        "tico_tool_mine_remove",
        # Discovery and bridge to unlisted tools.
        "tico_find",
        "tico_call",
    }
)

# The feature tool list: a Feature Owner (templates/catalog/feature-owner) writes code, so it gets the developer list,
# plus the product tools its template names for the weekly area review and the pitch: goals and KPIs, the market
# segments and the strategy, calls and weekly updates. backend/tests/test_developer_tools.py checks it the same way.
FEATURE = "feature"
FEATURE_TOOLS = DEVELOPER_TOOLS | frozenset(
    {
        "tico_goal_list",
        "tico_kpi_log",
        "tico_kpi_show",
        "tico_market_segment_tree",
        "tico_strategy_show",
        "tico_meeting_search",
        "tico_meeting_read",
        "tico_update_list",
    }
)
# Each profile's list. A profile not here (none, or one a newer server names) gets the whole list.
PROFILES = {DEVELOPER: DEVELOPER_TOOLS, FEATURE: FEATURE_TOOLS}


def offered_to(tool_):
    """The kinds a tool is offered to. The Assistant is offered every tool any person kind is offered, plus any tool
    whose AUDIENCE names `assistant`; the server's gate and routes decide what it may do. It is listed only
    ASSISTANT_TOOLS (`listing`)."""
    name = tool_["name"]
    kinds = tuple(AUDIENCE[name]) if name in AUDIENCE else KINDS
    if "assistant" not in kinds and any(p in kinds for p in PEOPLE):
        kinds = (*kinds, "assistant")
    return (*kinds, COUNSEL) if name in COUNSEL_TOOLS else kinds


# Tools no list shows, to anyone: a bot is never offered them, and a call by name still runs (internal code calls them
# through BY_NAME). `tico_finance_card_fill` is a placeholder that only answers "not available yet".
UNLISTED = frozenset({"tico_finance_card_fill"})


# The tools of an optional module a company can turn off (backend/module_state.py), by the module that defines them:
# where the company runs the module off, no list shows them and a call by name is refused.
MODULE_TOOLS = {"finance": "clients.commands.finance"}


def module_of(tool):
    """The optional module (MODULE_TOOLS) a tool belongs to, or None for a tool every company has."""
    defined_in = getattr(tool.get("fn"), "__module__", "")
    return next((module for module, source in MODULE_TOOLS.items() if defined_in == source), None)


def listing(local=False, kind=None, profile=None, off=frozenset(), packs=None):
    """`tools/list` payload: the public fields of every tool this server may offer this kind of caller (all of them
    when the kind is not known), never an UNLISTED one nor one of a module the company runs `off`, the Assistant only
    ASSISTANT_TOOLS, and with `packs` only tools in those packs (else with a profile only its list, PROFILES). Sorted by name, so the order never depends on where a tool is defined (and `tico_<noun>_<verb>`
    names keep a noun's tools together). Only the Assistant's listing is compacted (_advertised): every other caller gets the full schema, which
    a caller checks (backend/tests/test_mcp.py)."""
    compact = kind == "assistant"
    pack_set = None if packs is None else frozenset(packs)
    return [
        {
            "name": t["name"],
            "description": t["description"],
            "inputSchema": _advertised(t["inputSchema"]) if compact else t["inputSchema"],
        }
        for t in sorted(TOOLS, key=lambda t: t["name"])
        if t["name"] not in UNLISTED
        and module_of(t) not in off
        and (local or not t.get("local"))
        and (kind is None or kind in offered_to(t))
        and (kind != "assistant" or t["name"] in ASSISTANT_TOOLS)
        and (
            t["pack"] in pack_set
            if pack_set is not None
            else (profile not in PROFILES or t["name"] in PROFILES[profile])
        )
    ]


def _advertised(schema):
    """Compact the Assistant's listing while retaining argument names, types and validation."""
    advertised = _without_closed_object_flags(schema)
    operation_id = advertised.get("properties", {}).get("operation_id", {})
    # Requiredness is already in the schema. Keep descriptions that explain tool-specific retry behavior.
    if operation_id.get("description") in {"Retry-safe id; optional.", "Retry-safe id; required."}:
        del operation_id["description"]
    return advertised


def _without_closed_object_flags(schema):
    """A copy of a tool's input schema without `additionalProperties: false`, which is about 8.5 KB of the Assistant's
    listing. Only the Assistant's listing drops it (listing, kind "assistant"): TOOLS keeps the full schema, and
    `_mcp.argument_error` still refuses an unknown argument on every call, so a client that sends one is refused as
    before."""
    if isinstance(schema, dict):
        return {
            k: _without_closed_object_flags(v)
            for k, v in schema.items()
            if not (k == "additionalProperties" and v is False)
        }
    if isinstance(schema, list):
        return [_without_closed_object_flags(v) for v in schema]
    return schema
