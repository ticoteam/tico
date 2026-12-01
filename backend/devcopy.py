"""A dev server's database: a pruned copy of a real install that cannot act on the world.

    python -m backend.devcopy --from <database | s3://bucket/backups/<name>.sqlite> --to <path> [--days 30]
        [--keep-automations]

The source is only read. Every table is classified: EMPTY (it queues work, schedules it, lets a machine or a person
in, or reaches an outside service: emptied), HISTORY (cut to the last `--days`) or KEEP. A table in none of them, one
added after this list, is emptied and named in the output: a new table is safe until someone decides about it.

Runs stay for realism: finished attempts in the window keep their events, conversations and inputs (inputs are
message links, no text, and decide who may see a run). Unfinished jobs and attempts go. The tokens on kept rows are
replaced by values no token hashes to: external agents, runners (also revoked) and attempts (lease ended).
The key files that sit beside a database (backup.KEY_FILES) are never copied, so a credential row missed here still
opens nothing. Beside the copy go a `server.env` with TICO_REHEARSAL=1 (nothing runs on a timer, nothing leaves the
server, and runners are refused), a fresh local sign-in token, and empty registry and attachment folders.

`--keep-automations` keeps what the team set up to run (AUTOMATIONS: routines, incoming triggers,
outgoing webhooks and automations; wake rules are always kept) so the one-time move to automations can be rehearsed on it.
Their queues, deliveries and runs are still emptied, and their secrets replaced: no trigger URL, webhook signature or
header of the live install works on the copy. Rehearsal mode still holds every timer.
"""

import argparse
import json
import os
import secrets
import shlex
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing
from pathlib import Path

from . import backup, custody_hooks
from .hubdb import now, shift

# Emptied, never pruned: one surviving row is one thing the copy could do.
EMPTY = (
    # Customer facts a team loaded into Growth (backend/modules/growth/growth_customers.py): its customers' keys never leave the install.
    "growth_customers",
    "growth_customer_loads",
    # A file from before the Pipelines v3 cut-over still has the old OKs; the copy's first start drops the table.
    "approvals",
    # Questions from before ❓ marks, waiting for a start to post them as ❓ (backend/old_questions.py).
    "old_questions",
    # Provider jobs and send grants never become actionable in a rehearsal copy.
    "letter_sources",
    "letter_proofs",
    "letters",
    "letter_outbox_grants",
    # Maintenance's working state: its listings, its handoffs, and the Idempotency-Key receipts of its runs
    "maintenance_listings",
    "maintenance_handoffs",
    "maintenance_requests",
    # queued work
    "job_recovery",
    "wake_retries",  # a person's Retry of a stopped run (backend/wake_retry.py): the copy retries nothing
    "service_jobs",
    "doc_source_jobs",
    "update_queue",
    "task_reminders",
    "calendar_actions",
    # The Google calendar watcher's sync tokens and what it saw: a copy's watcher learns its calendars again quietly.
    "calendar_watches",
    "calendar_watch_events",
    "suggestions",  # each waiting one is an Update turn the copy would give, and each outcome a report to HQ
    "meeting_deliveries",
    "worktree_waits",
    "effects",  # a source action a task's move still owes (backend/source_actions.py): the copy makes none
    "github_deliveries",  # webhook deliveries already taken: a copy hears none of them again
    "ok_grants",  # an OK bound to an email, a letter or a page (backend/task_asks.py): the copy acts on none
    "ok_shown",  # what a person was shown of one
    "idempotency",  # bindings too
    "idempotency_messages",
    "blob_media_retries",
    "seat_requests",  # a cloud agent request's key: a replay re-files
    # reconnect cards: an open one is a wake the copy could send; the refusals only settle those
    "task_reconnects",
    "google_signin_refusals",
    # The retired Nightly memory tidy pilot's ledger: history only.
    "memory_tidy_passes",
    "memory_tidy_packets",
    # routines and watchers
    "webhooks",
    "webhook_events",
    "webhook_sends",
    "webhook_attempts",  # outgoing: a copy never sends an event out
    "outbound_actions",  # the outbound gate's queue: a copy sends nothing and keeps none of its payloads
    # A task paired with an outside issue (backend/issue_sync.py) and each field's baseline: a copy syncs nothing.
    "issue_sync_pairs",
    "issue_sync_fields",
    "schedules",
    "schedule_config",
    "schedule_occurrences",
    "triggers",
    "trigger_deliveries",
    "trigger_bodies",
    "trigger_seen",
    "growth_source_secrets",  # a file source's signing key: the live install's would let a copy post as it
    "rule_events_seen",
    "rule_task_runs",
    "rule_task_state",
    "stage_rule_marks",  # a stage rule timer's ledger: a pending row is a manager's wake the copy would send
    "trigger_relays",
    "hook_relay_state",
    "sleep_idle_state",
    "tico_notices",
    "mail_items",
    "mail_intake",
    "mail_reads",
    "watcher_runs",
    "watcher_items",
    "watcher_refs",
    "task_manager_seen",
    "task_manager_reports",  # the General Manager's repeat ledger and last checks: the copy starts its hourly report fresh
    "bookkeeper_seen",
    "bookkeeper_watch_listed",  # the Finance Owner's ledgers: the copy starts its checks fresh
    "org_rule_holds",  # org rules: a held output could still be sent anyway from the copy
    "org_rule_verdicts",  # org rule checks: the model's verdicts, a cache
    "org_rule_late",  # org rule checks still to run after a write: the copy has its own judge, and never re-warns
    "watcher_pending",
    "watcher_triage",  # support triage: tickets waiting for their check (customer text), and its verdicts
    "screening_pending",
    "screening_verdicts",  # screening: outside text waiting for its check, and the model's verdicts
    # runner and bot sessions
    "enrollments",
    "hosting_enrollments",
    "assignments",
    "assignment_pins",
    "burst_guests",  # an agent borrowed by a Burst worker: placement, like assignments
    "cloud_machines",
    "burst_launches",
    "cloud_machine_codes",
    "agent_pairings",
    "bot_sessions",
    "session_epochs",
    "bot_session_epochs",
    "session_computers",
    "compact_first",
    "model_logins",
    "model_login_cleared",
    "claude_logins",
    "claude_login_leases",
    "plan_exit_bindings",
    "claude_login_parks",  # full Claude logins' refresh leases and parked turns: the copy refreshes nothing
    # Deletion retries and enrollment failures belong to live HQ machines; a copy must never resume them.
    "cloud_machine_deletions",
    "cloud_machine_enrollment_failures",
    "computer_profiles",
    "subscription_assignments",
    "runner_harness_actions",
    "runner_harness_choices",
    "runner_entries",
    "runner_versions",
    "start_places",
    "org_turn_waits",
    # Browse through: a computer's sharing and a bot's choice open tunnels through a real person's internet; the relay's
    # batch marks only settle that relay's usage reports (backend/browser_exit.py)
    "browser_exits",
    "bot_browser_exits",
    "browser_exit_marks",
    # A bot's read-only view of the app: the setting is an admin's grant on the source, and a view is a way in
    # (backend/app_view.py); a copy keeps neither.
    "bot_app_view",
    "app_views",
    # Open windows and their heartbeats belong to the source, not the rehearsal.
    "presences",
    # human sign-in and service keys
    "skill_devices",
    "skill_device_codes",  # the skills helper's token hashes and sign-in codes: a copy never keeps a way in
    "human_tokens",
    "oidc_sessions",
    "oidc_codes",
    "oauth_grants",
    "oauth_clients",
    "service_keys",
    "service_key_tasks",
    "owner_links",
    "setup_handoffs",
    # credentials
    "credentials",
    "credential_keys",
    "credential_grants",
    "credential_uses",
    "credential_requests",
    "credential_imports",
    "access_requests",  # an open one posts cards and grants: a copy starts with none
    "directory_credentials",
    "company_storage",
    "tico_storage",
    # Refresh claims on OAuth sign-ins (backend/oauth_refresh.py): transient. A copy starts with none, so a claim the
    # source holds never blocks the copy's refresh.
    "oauth_refresh_claims",
    # API tools: emptied with their keys, so a copy never calls a vendor or shows a real vendor's call log
    "tools",
    "tool_checks",
    "tool_calls",
    "tool_oauth_states",  # an MCP tool's sign-in on its way: its sealed PKCE verifier
    "tool_settings",
    # Saved providers, per-agent choices, compatibility bindings and the payer recorded for each attempt
    "model_subscriptions",
    "plan_exits",
    "computer_subscriptions",
    "agent_subscriptions",
    "attempt_subscriptions",
    "pending_subscription_fallbacks",
    "subscription_connects",
    # A frozen outbox, its operation receipts and preview proofs can authorize delivery on the source only.
    "email_sends",  # the legacy email audit from before cutover
    "email_send_operations",
    "email_send_previews",
    "email_legacy_automations",
    "mail_unsubscribes",  # one-click unsubscribes sent from the source: a copy sends none
    "mail_drafts",  # ids of the source's Gmail drafts
    # mail, Slack, GitHub, Granola, meeting bots, support
    "mailboxes",
    "mailbox_accesses",
    "google_connects",
    "slack_credentials",
    "slack_posts",
    "slack_requests",  # bots' Slack reads waiting on the gateway (backend/modules/channels/slack/slack_requests.py): a copy answers none
    "slack_events",
    "slack_threads",
    # Tools > Settings > Email: the Workspace key (sealed), setup codes and the OAuth client secret (sealed). A copy holds
    # none of them (google_connects.client_id goes with its table).
    "google_workspaces",
    "google_setup_codes",
    "google_oauth_clients",
    "github_app",
    "github_app_states",
    # The owner's GitHub user token (sealed, for a personal account) and its single-use states: a copy holds neither.
    "github_user_token",
    "github_user_states",
    "github_installation_tokens",  # the bots' installation tokens, sealed: a copy mints its own
    "granola_connections",
    "meeting_importers",
    "live_meeting_bots",
    "support_tickets",
    "support_access",
    "support_access_log",
    # Agent inbox bodies/codes and delivery cursors never enter a rehearsal copy (the cursor restarts: RESEEDED).
    "inbound_inboxes",
    "inbound_messages",
    "inbound_sync",
    # Personal phone consent and paid dispatch queues belong to the source install.
    "alert_preferences",
    "personal_alerts",
    # Browsers that take Web Push (backend/web_push.py): a copy pushes to none of the live install's.
    "push_subscriptions",
    "bills_inbound",  # emailed bills: senders, subjects and HQ delivery ids
    "usage_alerts",
    "task_requesters",
    # raw provider streams: customer text, and whatever the secret scrub missed
    "attempt_captures",
    "attempt_capture_drops",
    "attempt_diagnostics",
    # Subscribe to updates: a part-way catch-up, where each bot is in a feed and what it was sent. Without a
    # cursor a subscriber starts again from the newest update, so the copy owes no bot a backlog.
    "feed_walks",
    "feed_cursors",
    "feed_deliveries",
    # Which history rows are settled for SQL reads: the copy's own sweep settles its pruned history again.
    "read_index",
    "read_deps",
    "read_dirty",
    # The redesign's automations act on a timer or a trigger (--keep-automations keeps the definitions); their runs,
    # mail actions, effect keys, spend holds, held turn answers, daily counts and inbox send switches never; nor a
    # migration snapshot (restoring it would act).
    "automations",
    "automation_versions",
    "automation_runs",
    "automation_mail_actions",
    "automation_daily",
    "automation_inboxes",
    "automation_effects",
    "automation_holds",
    # The break keys a create_task with `reuse` filed its tasks under. Without them a kept automation's next call files
    # a task, or, when the step sets `title_has`, joins an open copied task whose title holds it, as before rollout.
    "automation_task_keys",
    # A listening's sources are part of its automation (kept with it); the posts they saved never.
    "listening_sources",
    "listening_items",
    # The run guard's holds before migration 20261117112358_holds_automation_guard moves them into `holds` (after it,
    # prune deletes the automations' holds there): the copy's runs are gone, so nothing is held.
    "automation_guard_holds",
    "automation_turn_answers",
    # Task cap counts are today's sends; the caps themselves are kept.
    "task_cap_log",
    # A hard delete's queue of bytes still to remove from storage: the copy never deletes from the source's stores.
    "blob_purges",
    # Calls: a live call's room and recorder are on the source's LiveKit, so the copy holds no live call. Its
    # transcripts and action items are thread messages, kept with the history.
    "calls",
    "call_participants",
    "call_holds",
    "call_bot_notes",
    "call_voice_options",
    "call_follow_ups",
    # Who waits on an agent's reply to their Assistant's ask: live state of the source's runs, answered or not there.
    "awaiting_replies",
    # Slack links: an active link posts to Slack both ways; its queue and message map only serve that link.
    "slack_thread_links",
    "slack_link_members",
    "slack_message_links",
    "slack_inbound_events",
    # The Heartbeat's step stats, beat log and counts (backend/heartbeat.py): the copy's own beats start them again.
    "heartbeat_steps",
    "heartbeat_beats",
    "heartbeat_states",
    # Litestream's own bookkeeping, present in a database restored from its replica: the copy is not replicated.
    "_litestream_lock",
    "_litestream_seq",
)
# Emptied tables that hold one row from the start (baseline.sql seeds it) and whose readers expect it: the copy gets
# that starting row back.
RESEEDED = {"inbound_sync": "INSERT INTO inbound_sync(singleton) VALUES(1)"}
# A module's own tables (Finance's) are classified by its custody (backend/custody_hooks.py: dev_copy_kept, and
# dev_copy_emptied which the module empties in its scrub), registered whether or not it runs, so none is named here.
# Definitions `--keep-automations` keeps (out of EMPTY, or unclassified): never their queues, deliveries or secrets.
AUTOMATIONS = (
    "schedules",
    "schedule_config",
    "triggers",
    "webhooks",
    "automations",
    "automation_versions",
    "listening_sources",
)
# Cut to `--days`, in this order: {table: its time column}. A row a kept row still points at stays.
HISTORY = {
    "attempts": "created_at",
    "jobs": "created_at",
    "messages": "created_at",
    "events": "created_at",
    "deltas": "created_at",
    "bot_status_history": "started_at",
    "audit_log": "created_at",
    "browser_exit_usage": "day",
    "skill_usages": "used_at",
    "skill_usage_dailies": "used_on",
    "unlisted_skill_usage_dailies": "used_on",
    "skill_suggestions": "created_at",
    # A manager action points at its run: the action is cut first.
    "factory_manager_actions": "created_at",
    "factory_manager_runs": "started_at",
    # Run steps before their runs: a step row points at its run.
    "maintenance_run_steps": "started_at",
    "maintenance_runs": "started_at",
    # The Directory's logs: a value's past values, what happened with an entity, and the mentions a message or evidence made.
    "entity_value_history": "active_from",
    "entity_activities": "occurred_at",
    "entity_mentions": "created_at",
    # The linker's run trace: the entities a bot run looked up.
    "entity_lookups": "created_at",
    # CI build time (backend/ci_runs.py): the repository's workflow runs and builder permits, priced into Finance.
    "ci_runs": "created_at",
    # The pages each person opened (backend/page_history.py): kept 30 days anyway.
    "page_visits": "created_at",
}
# Kept whole, except rows whose parent went (a pruned attempt's events). Tokens on runners are replaced.
KEEP = (
    frozenset(
        (
            "skills",
            "skill_versions",
            "skill_proposals",
            "skill_screenings",
            "skill_installs",
            "skill_receipts",  # the company's approved skills
            "email_sending_policies",
            "email_suppressed_recipients",  # retain the team's send restrictions
            "letter_outboxes",
            "letter_bot_settings",
            "alert_company_settings",  # the company's spend cap is safe without phones or queued alerts
            "postal_mail_grants",
            "postal_mail_settings",  # access and routing settings cannot send in rehearsal mode
            "maintenance_steps",  # each step's switch, "How often" and cursor: a copy keeps the team's settings
            # Tico's calendar: events (a rule, never instances), who attends, time away, levels and links send nothing
            "calendars",
            "calendar_events",
            "calendar_event_attendees",
            "calendar_event_search_keys",
            "calendar_accesses",
            "calendar_event_links",
            "absences",
            "factories",
            "agents",
            "archives",
            "assistant_actions",
            "attempt_conversations",
            "attempt_events",
            "attempt_event_briefs",  # an event's status-line fields: its triggers drop it with its event
            "attempt_load_snapshots",
            "attempt_inputs",
            "attempt_notes",  # which notes lists a run was offered and what its prompt did with them
            "backup_verified_blobs",
            "batches",
            "blob_locations",
            "blob_media",
            "blobs",
            "bot_agent_instructions",
            # Computer keys before migration 20261117085930_drop_computer_keys moves the ones in use into subscriptions
            # and drops both tables: a copy is pruned before its first start runs it, so emptied here they would be lost.
            "computer_keys",
            "model_login_key_off",
            # Run-budget holds before migration 20261117061834_holds_runaway moves them into `holds`: a copy is pruned
            # before its first start runs that migration, so an unlisted table here would be emptied and its holds lost.
            "bot_budget",
            # Quarantines on one task or chat before migration 20261117072054_holds_quarantine moves them into `holds`,
            # kept for the same reason.
            "quarantine_holds",
            "bot_config",
            "bot_settings",
            "bot_control",
            "bot_file_activity",
            "bot_file_versions",
            "file_signings",  # who signed which file version in Tico: a record, it reaches nothing
            "signatures",  # each person's saved signature, placed only by that person
            "bot_files",
            "file_tags",  # the company's tags on a file (backend/file_details.py)
            "file_metadata",  # a file's own fields, one JSON object
            "bot_memory_documents",
            "bot_memory_oversized",
            "bot_memory_seen",
            "bot_memory_updates",
            "bot_repo_access",
            "bot_status",
            "bot_task_tabs",
            "bot_tool_requests",
            "cards",
            "deferrals",
            "pin_places",
            "pins",
            "bot_transition_checkpoints",
            "bot_transitions",
            "bots",
            "strategy_actions",
            "ask_ingest_items",
            "ask_ingest_settings",
            "changes",
            "chat_goals",
            "schema_migrations",
            "company_profile",
            "conversations",
            "doc_sources",
            "doc_versions",
            "docs",
            "external_documents",
            "file_deletions",
            "external_sections",
            "external_snapshot_docs",
            "external_snapshots",
            "external_versions",
            "feed_sources",
            "feed_updates",
            "flight_db",
            "flight_events",
            "flight_process",
            "flight_requests",
            "flight_slow",
            "flight_sql",
            "flight_web",
            "provenance_clock",
            "roster_clock",
            "row_clock",
            "goal_asks",
            "goal_checkins",
            "goal_kpis",
            "goal_proposals",
            "goals",
            "health_findings",
            "health_reports",
            "holds",  # why a bot may not start work: the copy holds what the source held (runaway runs, quarantines)
            "humans",
            "principals",
            "import_refs",
            "invariant_state",
            "kpi_definitions",
            "kpi_readings",
            "kpis",
            "learning_cursors",
            # Threads: the search index (its triggers follow the messages kept), and the digest and follow-up ledgers, which
            # stop the copy emailing or nudging again what the source already did.
            "thread_digests",
            "thread_followups",
            "thread_earlier_notices",
            "thread_rankings",
            "learning_deliveries",
            "learning_items",
            "learning_runs",
            "learnings",
            # The Tools registry's guides and each agent's list (backend/tool_guides.py): words and names, no key.
            "tool_guides",
            "bot_tool_guides",
            "lens_runs",
            "learned_entries",
            "assistant_shares",  # who a person lets view their Assistant chat: a choice, it sends nothing
            "assistant_share_settings",
            "assistant_ok_settings",  # whether a person lets their Assistant give OKs for them: a choice
            "assistant_ok_uses",  # which of a person's messages lent an OK: ids, it sends nothing
            "linked_docs",
            "live_meeting_chat",
            "live_meeting_chat_routes",
            "live_meeting_access",
            "live_meeting_chunk_versions",
            "live_meeting_chunks",
            "live_meeting_events",
            "live_meeting_humans",
            "live_meeting_turns",
            "live_meeting_windows",
            "live_meetings",
            "mail_agent_instructions",
            "main_pushes",
            "market_citations",
            "entity_links",
            "entities",
            "entity_identifiers",
            # The Directory's tables (the store's own; backend/entities/store.py): the types, attributes and values
            # the team set, what each entity is known from, notes, views, merges and external references.
            "entity_types",
            "link_types",
            "entity_attributes",
            "entity_values",
            "entity_external_refs",
            "hq_company_refs",
            "hq_help_tasks",
            "entity_connections",
            "entity_notes",
            "entity_views",
            "entity_suppressions",
            "entity_sources",
            "entity_merges",
            "market_evidence",
            "market_figures",
            "market_insights",
            "market_sizes",
            "market_sources",
            "entity_watches",
            "market_briefings",
            "market_pages",
            "market_docs",
            "market_turn_sources",
            "media_assets",
            "media_control",
            "meeting_brain",
            "meeting_comments",
            "meeting_items",
            "meeting_task_links",
            "meeting_versions",
            "meetings",
            "message_assets",
            "message_links",
            "message_links_dirty",
            "message_links_seen",
            "notes",
            "pages",
            "page_app_rows",
            "page_identities",
            "runner_load_samples",
            "perf_overloads",
            "perf_points",
            "perf_usage",
            "preferences",
            "rate_limits",
            "recording_source_refs",
            "recording_transcripts",
            "org_rules",
            "org_rule_breaks",  # each Warn rule break and the answer a person gave, kept with its rule
            "matters",  # a risk's facts on a task, kept with its task (backend/risk.py)
            "matter_dates",  # a matter's key dates, kept with its task (backend/risk.py)
            "risk_links",  # the rules and documents linked to a risk (a tag)
            "redesign_migrated",
            "refusals",
            "registry_metadata",
            "repositories",
            "rule_due_dates",
            "rule_due_status",
            "rule_reads",
            "rules",
            "stage_rules",
            "pipeline_notes",  # a pipeline's and its stages' notes: settings, nothing in them acts
            "pipeline_note_changes",  # each note's edit history, kept with its note
            "stage_pick_turns",
            # Keep-warm's old per-stage setting (removed): unread, left until every install ran the migration that made it.
            "stage_keep_warm",
            # Failed-run holds before migration 20261117072000_holds_failing moves them into `holds`: a copy is pruned
            # before its first start runs that migration, so an unlisted table here would be emptied and its holds lost.
            "run_backoff",
            "runners",
            "runner_states",
            "seats",
            "service_health",
            "settings_changes",
            "slack_channels",
            "slack_digests",
            "memory_tidy_cards",
            "memory_tidy_keeps",
            "storage_moves",
            "strategy_bets",
            "strategy_versions",
            "system_runs",
            "tags",
            "task_assets",
            "task_check_models",
            "task_delegations",
            "history_events",
            "page_links",
            "task_documents",
            "task_file_reviews",
            "task_links",
            "task_relations",
            "task_roles",
            "task_run_models",
            "task_tags",
            "task_trash",
            "task_trash_assets",
            "task_wait_spans",  # how long each task waited on what (backend/wait_spans.py): history, kept with its task
            "tasks",
            # The one task engine (backend/task_engine.py): what a pipeline is, where each task stands and how it got
            # there. task_move_guards is the one row the tasks_move_only trigger reads.
            "pipelines",
            "stages",
            "requirements",
            "visits",
            "answers",
            "snoozes",
            "links",
            "task_move_guards",
            # How a pipeline's stages map to an outside provider's statuses (backend/issue_sync.py): settings.
            "issue_sync_maps",
            "issue_sync_map_rows",
            # What Product and Engineering read (backend/item_sources/github.py, backend/task_pages.py): saved copies of PRs and
            # releases, pages attached to a requirement and Jev's verdicts on them.
            "item_metadata",
            "github_releases",
            "github_release_reads",
            "github_release_commits",
            "github_pr_diffs",
            "requirement_pages",
            "page_verdicts",
            # Jev's duplicate check on each idea filed into Product's Ideas (backend/idea_checks.py): kept with its tasks.
            "idea_checks",
            # Jev's related bots for a task at a Related input stage (backend/related_input.py): kept with its tasks.
            "related_inputs",
            # Flow's opinion on each ask (backend/flow_opinions.py): kept with its tasks.
            "ask_opinions",
            # A person's snooze of one ask in their own Needs you (backend/ask_snoozes.py): kept with its tasks.
            "ask_snoozes",
            # Tico's order of each person's Needs you (backend/needs_order.py): kept with its tasks.
            "needs_you_orders",
            # Tico's order of a stage's tasks for each person (backend/stage_order.py): kept with its tasks.
            "stage_orders",
            # Flow's suggested rules (removed): the old rows, read by nothing, kept with their pipelines.
            "flow_suggestions",
            "flow_suggestion_runs",
            # The order runs started in (backend/task_wakes.py): kept with the runs it orders.
            "run_starts",
            "update_archive_overrides",
            "update_reads",
            "update_settings",
            "updates",
            "usage_facts",
            "usage_meter_reads",
            "budget_nodes",
            "task_caps",
            "ci_run_extensions",  # a ticket's one extension of its CI minutes (backend/ci_runs.py)
            "reach_settings",
            "reach_lines",
            "feedbacks",  # 👍/👎 on bot work (backend/modules/feedback/feedback.py)
            # Shared records (backend/records): locations, items and projects
            "items",
            "locations",
            "projects",
            "record_aliases",
            # Growth and brand (backend/modules/growth/growth.py, backend/brand.py)
            "brand_drafts",
            "brand_versions",
            "gtm_sources",
            "growth_channels",
            "growth_cohort_rows",  # counts per cohort cell (backend/modules/growth/growth_core.py): no customer keys
            "growth_cohorts",
            "growth_costs",  # costs by month, channel, kind and purpose: no customer keys
            "growth_computed_choices",  # which of a typed and a computed number a channel's owner kept: no customer keys
            "growth_line_uses",  # who used the Growth line on which day: the measure's counts, no content
            "growth_origins",
            "growth_segments",  # who the team sells to and each one's rules: no customer keys
            "growth_settings",
            "growth_sync_runs",
            "growth_setup",  # the first-run dates the activation rate is read from: the team's history, not work
            "growth_alert_state",  # which line each channel was last on (backend/modules/growth/growth_brief.py): history, no customer keys
            "growth_crossings",  # each crossing and how its owner was told: history, no customer keys
            "growth_view_reads",  # how many times agents read a scoped view each day: counts only
            # Native threads (backend/threads.py) and teammate permissions (backend/teammate_access.py). A delivery to an
            # outside destination that has not gone is made moot below, so the copy never sends it.
            "message_deliveries",
            "message_mentions",
            "message_reactions",
            "message_revisions",
            # A ❓ on a bot's chat message (backend/question_marks.py): kept with its message.
            "question_marks",
            "sequences",
            # A task made from a setup draft and whether its person said Send (backend/setup_drafts.py).
            "setup_drafts",
            "teammate_accesses",
            "thread_followers",
            "thread_members",
            "thread_pins",
            "message_routes",
            "message_search_keys",  # the search index's keys (thread_search.py); its FTS table is copied whole too, and search joins messages
            "home_merges",
            "home_merge_messages",  # where each person's old chat with a bot went (backend/bot_home_merge.py)
            # The Google Workspace generation counter (backend/google_workspace.py): no secrets, and kept so a copy never issues
            # a number that an older setup code already holds.
            "google_setup_generations",
        )
    )
)
# Work still to do: a job or attempt in any other state is finished and kept as history.
# Rows that belong to their attempt: they go with it and never hold an old attempt back.
OWNED = frozenset(
    ("attempt_events", "attempt_conversations", "attempt_inputs", "attempt_load_snapshots", "attempt_notes")
)
OPEN_JOBS = ("queued", "leased", "running", "input", "uncertain")
OPEN_ATTEMPTS = ("queued", "leased", "running", "input")


def tables(c):
    return {row[0] for row in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def data_tables(c):
    """Every ordinary table: not SQLite's own, not a full-text index or its shadow tables (they follow their source)."""
    virtual = [
        row[0]
        for row in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND sql LIKE 'CREATE VIRTUAL TABLE%'")
    ]
    return {
        t
        for t in tables(c)
        if not t.startswith("sqlite_") and not any(t == v or t.startswith(v + "_") for v in virtual)
    }


def unclassified(c, keep_automations=False):
    kept = AUTOMATIONS if keep_automations else ()
    modules = custody_hooks.dev_copy_kept() | custody_hooks.dev_copy_emptied()
    return sorted(
        t
        for t in data_tables(c)
        if t not in KEEP and t not in HISTORY and t not in EMPTY and t not in kept and t not in modules
    )


def quote(name):
    return '"' + name.replace('"', '""') + '"'


def emptied(c, keep_automations=False):
    """The tables this module empties that exist in `c`: EMPTY and every unclassified one;
    with `keep_automations`, not the definitions in AUTOMATIONS."""
    present, kept = tables(c), AUTOMATIONS if keep_automations else ()
    return [t for t in EMPTY if t in present and t not in kept] + unclassified(c, keep_automations)


def children(c, parent):
    """(child table, its column, the parent's column) for every foreign key that points at `parent`."""
    found = []
    for table in sorted(tables(c)):
        for fk in c.execute(f"PRAGMA foreign_key_list({quote(table)})"):
            if fk[2] == parent:
                found.append((table, fk[3], fk[4] or "rowid"))
    return found


def in_use(path):
    """Whether another connection holds `path` open: leaving WAL needs every other connection gone."""
    try:
        with closing(sqlite3.connect(path, timeout=0)) as c:
            mode = c.execute("PRAGMA journal_mode").fetchone()[0]
            if mode == "wal":
                return c.execute("PRAGMA journal_mode=DELETE").fetchone()[0] != "delete"
            c.execute("BEGIN EXCLUSIVE")
            c.rollback()
            return False
    except sqlite3.Error:
        return True


def ignored_by_git(directory):
    """False only when `directory` is inside a git checkout that would track it: copies never become fixtures."""
    probe = directory
    while not probe.exists():
        probe = probe.parent
    try:
        top = subprocess.run(
            ["git", "-C", str(probe), "rev-parse", "--show-toplevel"], capture_output=True, text=True, timeout=10
        )
    except (OSError, subprocess.SubprocessError):
        return True
    if top.returncode != 0:
        return True  # not in a checkout
    check = subprocess.run(
        ["git", "-C", top.stdout.strip(), "check-ignore", "-q", str(directory / "devcopy-probe")],
        capture_output=True,
        timeout=10,
    )
    return check.returncode == 0


def check_destination(source, dest, force):
    """Refuse a destination that is the source, a database in use, an existing file without --force, a folder
    holding key files, or a folder git would track."""
    if dest == source or (dest.exists() and os.path.samefile(dest, source)):
        raise SystemExit("devcopy: the destination is the source database")
    for name in backup.KEY_FILES + backup.OLD_KEY_FILES:
        if (dest.parent / name).exists():
            raise SystemExit(f"devcopy: {dest.parent} holds {name}; put the copy in a folder of its own")
    if not ignored_by_git(dest.parent):
        raise SystemExit(
            f"devcopy: {dest.parent} is inside a git checkout and not ignored; use a gitignored "
            "folder (runtime/ in this repository) or one outside any checkout"
        )
    leftovers = [Path(str(dest) + suffix) for suffix in ("", "-wal", "-shm", "-journal")]
    if any(p.exists() for p in leftovers) or (dest.parent / "server.env").exists():
        if not force:
            raise SystemExit(f"devcopy: {dest} or its server.env already exists; pass --force to replace them")
        if dest.exists() and in_use(dest):
            raise SystemExit(f"devcopy: {dest} is in use (a server has it open); stop it first")
        for p in leftovers:
            p.unlink(missing_ok=True)


def fetch_bundle(url, directory, profile=None, region=None):
    """The database of a backup bundle (backup.upload_bundle), downloaded and checked against its manifest. Only the
    snapshot is read: the bundle's key files and attachments are left in the bucket."""
    import json
    import boto3

    bucket, _, key = url.removeprefix("s3://").partition("/")
    if not key.startswith("backups/") or not key.endswith(".sqlite"):
        raise SystemExit("devcopy: name the exact s3://<bucket>/backups/<name>.sqlite recovery point")
    s3 = boto3.Session(profile_name=profile, region_name=region).client("s3")
    with s3.get_object(Bucket=bucket, Key=key + ".manifest.json")["Body"] as stream:
        manifest = json.loads(stream.read(64 * 1024 * 1024))
    if manifest.get("format") != "tico-backup-v1" or manifest.get("database", {}).get("key") != key:
        raise SystemExit("devcopy: not a complete Tico backup manifest for that key")
    local = Path(directory) / "bundle.sqlite"
    s3.download_file(bucket, key, str(local))
    local.chmod(0o600)
    if {"key": key, **backup.inspect(local)} != manifest["database"]:
        raise SystemExit("devcopy: the downloaded database does not match its manifest")
    return local


def revoke_automation_secrets(c):
    """Kept definitions open nothing: a trigger's URL secret hashes to no value, a listening's push address is gone, a signing secret and an outgoing
    webhook's secret and headers are blank (the live install's would let the copy sign as it)."""
    present = tables(c)
    if "triggers" in present:
        c.execute("UPDATE triggers SET secret_hash='devcopy-revoked:'||id")
        c.execute("UPDATE triggers SET signing_secret=NULL")
    if "listening_sources" in present:
        c.execute("UPDATE listening_sources SET token_hash=NULL")  # a push address of the live install opens nothing
    if "webhooks" in present:
        c.execute("UPDATE webhooks SET secret='', secret_prev='', secret_prev_until=NULL, headers='[]'")


def open_attempts(c):
    """(WHERE clause, args) for the attempts a copy removes as still open. A run with no job has no lease, so it is open
    until settled_at; a job-backed attempt is open until finished_at, or while its state is open."""
    open_state = "finished_at IS NULL OR state IN (%s)" % ",".join("?" * len(OPEN_ATTEMPTS))
    return "(job_id IS NULL AND settled_at IS NULL) OR (job_id IS NOT NULL AND (%s))" % open_state, OPEN_ATTEMPTS


def prune(c, days, keep_automations=False):
    """Empty what can act, revoke every token, cut history to `days`. Returns {table: rows removed}."""
    removed = {}
    present = tables(c)

    def delete(table, where="", args=()):
        count = c.execute(f"DELETE FROM {quote(table)}" + (" WHERE " + where if where else ""), args).rowcount
        removed[table] = removed.get(table, 0) + count

    gone = emptied(c, keep_automations)
    for table in gone:
        delete(table)
    for table, seed in RESEEDED.items():
        if table in gone:
            c.execute(seed)
    if keep_automations:
        revoke_automation_secrets(c)
    # A deleted task's snapshot holds copies of its own rows; an emptied table's copies (requesters' contacts and
    # token hashes, delivery bookkeeping) go too, so neither a read of the trash nor a restore brings them back.
    # A module's emptied tables are in this set too, though the module deletes them (in its scrub, below).
    gone_all = set(gone) | custody_hooks.dev_copy_emptied() | {"slack_posts"}  # pre-cutover task trash
    if "task_trash" in present:
        for task_id, raw in c.execute("SELECT task_id,rows FROM task_trash").fetchall():
            snapshot = json.loads(raw or "{}")
            rows = snapshot.get("rows") if isinstance(snapshot, dict) else None
            if isinstance(rows, dict) and set(rows) & gone_all:
                snapshot["rows"] = {t: r for t, r in rows.items() if t not in gone_all}
                c.execute("UPDATE task_trash SET rows=? WHERE task_id=?", (json.dumps(snapshot), task_id))
    if "registry_metadata" in present:
        # The Web Push key pair is the live install's; the copy makes its own on first need.
        c.execute("DELETE FROM registry_metadata WHERE key='web_push_vapid'")
    # Each module makes its tables inert itself (its custody, backend/custody_hooks.py), whether or not it runs: Finance's
    # pending actions, undrained events, links to emptied holds, and the rows that move money or call a provider (its
    # dev_copy_emptied). Any of a module's tables present means its scrub runs: a copy missing one table still has the
    # rest made inert (the scrub skips the tables a copy does not have).
    for custody in custody_hooks.registered():
        if present & (set(custody.dev_copy_kept) | set(custody.dev_copy_emptied)):
            for table, count in custody.scrub_dev_copy(c, now()).items():
                if count:
                    removed[table] = removed.get(table, 0) + count
    if "holds" in present:
        delete("holds", "holdable_type='automation'")  # the run guard's: the runs it held are emptied above
    if "jobs" in present:
        delete("jobs", "state IN (%s)" % ",".join("?" * len(OPEN_JOBS)), OPEN_JOBS)
    if "attempts" in present:
        delete("attempts", *open_attempts(c))
    stamp = now()
    if days:
        cutoff = shift(stamp, days=-days)
        cleared = set(emptied(c, keep_automations)) | OWNED
        for table, column in HISTORY.items():
            if table not in present:
                continue
            refs = [(child, col, key) for child, col, key in children(c, table) if child not in cleared]
            where = f"{quote(column)} < ?" + "".join(
                f" AND {quote(key)} NOT IN (SELECT {quote(col)} FROM {quote(child)} WHERE {quote(col)} IS NOT NULL)"
                for child, col, key in refs
            )
            delete(table, where, (cutoff,))
    # Kept rows keep no way in: a value no token hashes to (the columns are NOT NULL UNIQUE where not nullable).
    if "agents" in present:
        c.execute(
            "UPDATE agents SET token_hash='devcopy-revoked:'||bot, revoked_at=coalesce(revoked_at,?), "
            "revoked_by=coalesce(revoked_by,'devcopy')",
            (stamp,),
        )
    if "runners" in present:
        c.execute("UPDATE runners SET token_hash='devcopy-revoked:'||id, revoked_at=coalesce(revoked_at,?)", (stamp,))
    if "attempts" in present:
        c.execute(
            "UPDATE attempts SET token_hash='devcopy-revoked:'||id, lease_until=coalesce(finished_at,created_at) "
            "WHERE job_id IS NOT NULL"
        )
        # A run with no job can still hold a token (a chat run's, or one older rows kept): it goes too.
        c.execute(
            "UPDATE attempts SET token_hash='devcopy-revoked:'||id WHERE job_id IS NULL AND token_hash IS NOT NULL"
        )
    # A row that points at one just removed goes too (attempt_events of an attempt, oauth_grants of a token):
    # repeated until no foreign key is broken by what this run removed.
    touched, frontier = set(removed), set(removed)
    while frontier:
        suspects = {child for parent in frontier for child, _, _ in children(c, parent)}
        frontier = set()
        for child in sorted(suspects):
            broken = [
                rowid
                for _, rowid, parent, _ in c.execute(f"PRAGMA foreign_key_check({quote(child)})")
                if parent in touched and rowid is not None
            ]
            if broken:
                c.executemany(f"DELETE FROM {quote(child)} WHERE rowid=?", [(r,) for r in broken])
                removed[child] = removed.get(child, 0) + len(broken)
                touched.add(child)
                frontier.add(child)
    if "messages" in present:
        for table in (
            "message_links",
            "message_links_dirty",
            "message_links_seen",
            "message_deliveries",
            "message_mentions",
            "message_reactions",
            "message_revisions",
            "question_marks",
        ):
            if table in present:
                delete(table, "message_id NOT IN (SELECT id FROM messages)")
    if "message_deliveries" in present:
        c.execute(
            "UPDATE message_deliveries SET state='moot' WHERE state IN ('pending','capped','held') "
            "AND recipient LIKE 'slack:%'"
        )
    return {t: n for t, n in removed.items() if n}


def build(source, dest, days=30, force=False, keep_automations=False):
    """Copy `source` (read-only) to `dest`, pruned. Returns ({table: rows removed}, [unclassified tables emptied])."""
    source, dest = Path(source).resolve(), Path(dest).resolve()
    if not source.is_file():
        raise SystemExit(f"devcopy: {source} is not a database file")
    check_destination(source, dest, force)
    dest.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    work = dest.parent / f".{dest.name}.devcopy-{secrets.token_hex(4)}"
    try:
        backup.copy_pages(source, work)  # opens the source ?mode=ro; the work file is created 0600
        with closing(sqlite3.connect(work, isolation_level=None)) as c:
            c.execute("PRAGMA journal_mode=DELETE")
            c.execute("PRAGMA foreign_keys=OFF")
            # Triggers would queue jobs and write change rows for every deleted row: off while pruning, then back.
            triggers = c.execute(
                "SELECT name, sql FROM sqlite_master WHERE type='trigger' AND sql IS NOT NULL"
            ).fetchall()
            c.execute("BEGIN IMMEDIATE")
            for name, _ in triggers:
                c.execute(f"DROP TRIGGER {quote(name)}")
            loose = unclassified(c, keep_automations)
            removed = prune(c, days, keep_automations)
            for _, sql in triggers:
                c.execute(sql)
            c.execute("COMMIT")
            fd = os.open(dest, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.close(fd)
            os.environ.setdefault("SQLITE_TMPDIR", str(dest.parent))
            c.execute("VACUUM INTO ?", (str(dest),))
    finally:
        for suffix in ("", "-journal", "-wal", "-shm"):
            Path(str(work) + suffix).unlink(missing_ok=True)
    dest.chmod(0o600)
    with closing(sqlite3.connect(dest.as_uri() + "?mode=ro", uri=True)) as c:
        if c.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise SystemExit(f"devcopy: {dest} failed its integrity check")
        left = [
            t
            for t in emptied(c, keep_automations)
            if c.execute(f"SELECT count(*) FROM {quote(t)}").fetchone()[0] > (1 if t in RESEEDED else 0)
        ]
        if left:
            raise SystemExit("devcopy: tables not empty after pruning: " + ", ".join(left))
        where, args = open_attempts(c)
        live = (
            c.execute(
                f"SELECT count(*) FROM attempts WHERE token_hash NOT LIKE 'devcopy-revoked:%' OR ({where})", args
            ).fetchone()[0]
            if "attempts" in tables(c)
            else 0
        )
        if live:
            raise SystemExit("devcopy: an unfinished or unrevoked attempt survived pruning")
        present = tables(c)
        if keep_automations and (
            (
                "triggers" in present
                and c.execute(
                    "SELECT 1 FROM triggers WHERE secret_hash NOT LIKE 'devcopy-revoked:%' LIMIT 1"
                ).fetchone()
            )
            or (
                "webhooks" in present
                and c.execute("SELECT 1 FROM webhooks WHERE secret<>'' OR secret_prev<>'' LIMIT 1").fetchone()
            )
        ):
            raise SystemExit("devcopy: a kept trigger or webhook still has its secret")
    return removed, loose


def owner_email(path):
    import json

    with closing(sqlite3.connect(Path(path).as_uri() + "?mode=ro", uri=True)) as c:
        row = (
            c.execute("SELECT value FROM registry_metadata WHERE key='owner'").fetchone()
            if "registry_metadata" in tables(c)
            else None
        )
        if row:
            email = str((json.loads(row[0]) or {}).get("email") or "")
            if email:
                return email
        row = (
            c.execute("SELECT email FROM humans WHERE email LIKE '%@%' ORDER BY id LIMIT 1").fetchone()
            if "humans" in tables(c)
            else None
        )
        return row[0] if row else ""


def write_environment(dest, port, email):
    """server.env, the loopback sign-in token and the empty folders the dev server runs with, all owner-only."""
    folder = Path(dest).parent
    token = folder / "local-owner.token"
    token.unlink(missing_ok=True)
    fd = os.open(token, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(secrets.token_urlsafe(32) + "\n")
    for name in ("registry", "blobs"):
        (folder / name).mkdir(mode=0o700, exist_ok=True)
    url = f"http://127.0.0.1:{port}"
    lines = {
        "TICO_REHEARSAL": "1",
        "TICO_SCHEDULER": "0",
        "TICO_DB": str(dest),
        "TICO_BLOB_DIR": str(folder / "blobs"),
        "TICO_REGISTRY_DIR": str(folder / "registry"),
        "TICO_PUBLIC_URL": url,
        "TICO_RUNNER_URL": url,
        "TICO_PORT": str(port),
        "TICO_LOCAL_OWNER_TOKEN_FILE": str(token),
        "TICO_OWNER_EMAIL": email,
    }
    env = folder / "server.env"
    env.unlink(missing_ok=True)
    fd = os.open(env, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write("# A dev copy (python -m backend.devcopy): rehearsal mode, loopback only. No key files.\n")
        # Quoted only where needed, so `. server.env` keeps a path with spaces whole (dotenv reads the same quoting).
        handle.writelines(f"{key}={shlex.quote(value)}\n" for key, value in lines.items())
    return env, token, url


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m backend.devcopy", description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--from",
        dest="source",
        required=True,
        help="a database file (a live one is read, never written) or s3://<bucket>/backups/<name>.sqlite",
    )
    parser.add_argument("--to", dest="dest", required=True, type=Path, help="the copy's database file (a new one)")
    parser.add_argument("--days", type=int, default=30, help="history kept, in days (0 keeps all of it)")
    parser.add_argument("--port", type=int, default=8879, help="the loopback port written to server.env")
    parser.add_argument("--owner-email", default="", help="who signs in as owner (default: the copy's own owner)")
    parser.add_argument("--force", action="store_true", help="replace an existing copy that is not in use")
    parser.add_argument(
        "--keep-automations",
        action="store_true",
        help="keep routines, triggers, webhooks and automations (queues and secrets still go)",
    )
    parser.add_argument("--profile", help="AWS profile for an s3:// bundle")
    parser.add_argument("--region", default="us-west-2", help="AWS region for an s3:// bundle")
    args = parser.parse_args(argv)
    from .api_routing import register_modules

    register_modules()  # each module's custody classifies and scrubs its own tables (backend/custody_hooks.py)
    dest = args.dest.expanduser().resolve()
    if args.days < 0:
        parser.error("--days must be 0 or more")
    dest.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".tico-devcopy-", dir=dest.parent) as scratch:
        os.chmod(scratch, 0o700)
        source = (
            fetch_bundle(args.source, scratch, args.profile, args.region)
            if args.source.startswith("s3://")
            else Path(args.source).expanduser()
        )
        removed, loose = build(source, dest, days=args.days, force=args.force, keep_automations=args.keep_automations)
    email = args.owner_email or owner_email(dest)
    env, token, url = write_environment(dest, args.port, email)
    if not email:
        print(f"No owner found in the copy: set TICO_OWNER_EMAIL in {env} to someone on its roster.")
    for table, count in sorted(removed.items()):
        print(f"  {table}: {count} removed")
    for table in loose:
        print(f"Emptied {table}: not classified in backend/devcopy.py (KEEP, HISTORY or EMPTY); decide and add it.")
    print(f"Copy: {dest} ({dest.stat().st_size // 1024} KB, rehearsal mode, no key files)")
    print(
        f"Start it from this checkout:\n"
        f"  set -a; . {shlex.quote(str(env))}; set +a; python -m backend.server --host 127.0.0.1 "
        f"--port {args.port}\n"
        f"Sign in: {url}/api/v2/local-signin?token=$(cat {shlex.quote(str(token))})"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
