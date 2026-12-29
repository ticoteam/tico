# pyright: strict
"""What a computer is told (`runner` rows, read by `GET /api/v2/runners/me/events`): the kinds, the SQL that finds
the computers a write concerns, the voice-input hint's statements and the triggers that write `runner` rows.

events.py re-exports every name here as the same object and keeps the writers that run this SQL from code
(tell_runners, queue_voice_inputs). Nothing here imports events: it is checked as itself, and has no import cycle.
"""

from . import bot_settings as BS
from .events_triggers import _NEWS, _NOW, Trigger, _changed

# What events re-exports: the private ones too, which events itself and its tests use.
__all__ = [
    "RUNNER_KINDS",
    "RELAY_HINTS",
    "_BOT_RUNNER",
    "_ALL_RUNNERS",
    "_TASK_COMPUTERS",
    "_REFRESH_RUNNER",
    "_PLAN_READ_RUNNER",
    "_PLAN_READ",
    "_MIGRATIONS",
    "_WORKTREE_LINK",
    "_tell",
    "_bot_runner",
    "ALL_RUNNERS",
    "HINTED_RUNNERS",
    "RENEW_HINTS",
    "_RENEWING",
    "_VOICE_HOLDER",
    "_VOICE_HELD",
    "_QUEUE_VOICE_INPUTS",
    "_VOICE_STILL_HELD",
    "RUNNER_TRIGGERS",
]

# ---------------------------------------------------------------- what a computer is told
#
# A runner used to ask a dozen endpoints on timers whether anything was new for it, and almost
# every answer was no. The same log now carries `runner` rows: one per computer a write concerns,
# its id as the subject, naming which of the computer's reads to repeat. A row carries a kind and
# only IDs, never a value (`GET /api/v2/runners/me/events`,
# runner-rs/src/events.rs).
RUNNER_KINDS = (
    "work",
    "assignments",
    "credentials",
    "config",
    "repositories",
    "worktrees",
    "restart",
    "logins",
    "harness_actions",
    "credential_imports",
    "subscription_refresh",
    "screen_open",
    "voice_inputs",
    "browser_exit",
    "pushed",  # only to a computer that takes it (backend/github.py tell_pushed)
    "importers",  # only to a computer that takes relay hints (RELAY_HINTS; backend/modules/channels/calls/meeting_importers.py)
    "kept_sessions",  # only to a computer that reported one, so one that knows the kind (backend/kept_sessions.py)
    "renew",  # only to a computer that takes it (RENEW_HINTS; events.py ask_renewals)
)
# A computer that advertises this capability is told when its meeting importers change (`importers`), and trusts the
# `config` rows below to cover the company config its harness relay reads (the Gateway connection too:
# backend/gateway_connection.py _write). It then reads both every few minutes only, not every minute
# (runner-rs/src/events.rs relays_pushed).
RELAY_HINTS = "relay_hints_v1"
_BOT_RUNNER = "SELECT runner_id AS rid FROM assignments WHERE bot={bot}"
# Credentials and repositories are rare company-wide changes: every computer re-reads its share.
_ALL_RUNNERS = "SELECT id AS rid FROM runners WHERE revoked_at IS NULL"
_TASK_COMPUTERS = "SELECT computer_id AS rid FROM task_links WHERE task_id={task} AND kind='worktree'"
_REFRESH_RUNNER = (
    "SELECT substr(NEW.key,22,instr(substr(NEW.key,22),':')-1) AS rid WHERE NEW.key LIKE 'subscription-refresh:%'"
)
# A Claude plan's week asked of one computer (subscription_refresh.request_plan_read, key `subscription-usage:{sid}`):
# that computer is told while the read is asked, so it polls at once and not on its backup timer, after the read lapsed.
_PLAN_READ_RUNNER = (
    "SELECT json_extract(NEW.value,'$.request.runner_id') AS rid "
    "WHERE json_extract(NEW.value,'$.request.state')='requested'"
)
_PLAN_READ = "NEW.key LIKE 'subscription-usage:%' AND json_valid(NEW.value)"
_MIGRATIONS = "NEW.key IN ('credential-file-migration-v1','credential-file-migration-v2-hub')"
_WORKTREE_LINK = "{row}.kind IN ('worktree','pr')"


def _tell(kind: str, runners: str, bot: str = "NULL") -> str:
    """A `runner` row of `kind` for each computer `runners` (a SELECT of one column, `rid`) yields."""
    return (
        f"INSERT INTO changes(topic,kind,subject_id,bot,created_at) SELECT DISTINCT 'runner','{kind}',rid,{bot},{_NOW} "
        f"FROM ({runners}) WHERE rid IS NOT NULL AND rid<>'';"
    )


def _bot_runner(kind: str, bot: str) -> str:
    return _tell(kind, _BOT_RUNNER.format(bot=bot), bot)


ALL_RUNNERS = _ALL_RUNNERS
# The computers among two ids (`?`, `?`) that take relay hints (RELAY_HINTS): an older one would read every endpoint
# again for a kind it does not know, and polls on its own anyway.
HINTED_RUNNERS = (
    "SELECT id AS rid FROM runners_with_state WHERE id IN (?,?) AND revoked_at IS NULL "
    f"AND '{RELAY_HINTS}' IN (SELECT value FROM json_each(capabilities))"
)

# A computer that advertises this capability renews the leases of a bot's running turns at once when told `renew`, so a
# Stop on one, which only the renewal's answer carries, reaches it before the renewal due every 10 seconds.
RENEW_HINTS = "renew_hints_v1"
# The computers running a turn of bot ?1 that take the hint. Any other keeps to its clock: it would read every endpoint
# again for a kind it does not know.
_RENEWING = (
    "SELECT a.runner_id AS rid FROM attempts a JOIN runners_with_state r ON r.id=a.runner_id "
    "WHERE a.bot_id=?1 AND a.state IN ('leased','running') AND r.revoked_at IS NULL "
    f"AND '{RENEW_HINTS}' IN (SELECT value FROM json_each(r.capabilities))"
)


# A call's resident attempt while it still holds the bot's voice job: attached to the call, leased, and on the bot's
# current assignment. Checked when a hint is written and again when it is sent, so a computer the bot has since moved
# away from is not told about the call.
_VOICE_HOLDER = (
    "FROM calls v JOIN live_meeting_bots b ON b.meeting_id=v.live_meeting_id "
    "JOIN jobs j ON j.id=b.voice_job JOIN attempts a ON a.id=j.attempt_id "
    "JOIN assignments s ON s.bot=b.bot AND s.runner_id=a.runner_id AND s.generation=a.generation "
)
_VOICE_HELD = (
    "v.state='live' AND v.ending_at IS NULL AND a.state IN ('leased','running') "
    f"AND a.stop_requested_at IS NULL AND a.lease_until>{_NOW}"
)
# Only a computer that said it takes the hint (voice_inputs_v1) gets one; any other keeps its own 400 ms poll.
_QUEUE_VOICE_INPUTS = (
    "INSERT INTO changes(topic,kind,subject_id,ref,created_at) "
    f"SELECT 'runner','voice_inputs',a.runner_id,json_object('attempt_id',a.id,'call_id',v.id),{_NOW} "
    + _VOICE_HOLDER
    + "JOIN runners r ON r.id=a.runner_id AND r.revoked_at IS NULL JOIN runner_states p ON p.runner_id=r.id "
    + f"WHERE v.id=? AND b.bot=? AND {_VOICE_HELD} "
    + "AND 'voice_inputs_v1' IN (SELECT value FROM json_each(p.capabilities))"
)
_VOICE_STILL_HELD = (
    f"EXISTS(SELECT 1 {_VOICE_HOLDER}WHERE a.id=json_extract(ch.ref,'$.attempt_id') "
    f"AND v.id=json_extract(ch.ref,'$.call_id') AND a.runner_id=ch.subject_id AND {_VOICE_HELD})"
)


RUNNER_TRIGGERS: list[Trigger] = [
    # Work for a bot this computer runs: a job queued or requeued (a lapsed lease), the bot resumed or undrained.
    ("changes_runner_jobs_insert", "INSERT", "jobs", "NEW.state='queued'", _bot_runner("work", "NEW.bot_id")),
    (
        "changes_runner_jobs_update",
        "UPDATE",
        "jobs",
        "NEW.state='queued' AND OLD.state IS NOT 'queued'",
        _bot_runner("work", "NEW.bot_id"),
    ),
    # A wake preset's held job let go (backend/wake_presets.py tick).
    (
        "changes_runner_jobs_released",
        "UPDATE",
        "jobs",
        "NEW.state='queued' AND OLD.held=1 AND NEW.held=0",
        _bot_runner("work", "NEW.bot_id"),
    ),
    (
        "changes_runner_bots_update",
        "UPDATE",
        "bots",
        _changed("state"),
        _bot_runner("work", "NEW.id") + _bot_runner("assignments", "NEW.id"),
    ),
    ("changes_runner_bot_control_update", "UPDATE", "bot_control", None, _bot_runner("work", "NEW.bot")),
    # A usage limit lifted (its reset passed, or Try now): the held jobs are claimable again.
    (
        "changes_runner_bot_status_update",
        "UPDATE",
        "bot_status",
        "OLD.state='limited' AND NEW.state IS NOT 'limited'",
        _bot_runner("work", "NEW.bot"),
    ),
    ("changes_runner_bot_control_delete", "DELETE", "bot_control", None, _bot_runner("work", "OLD.bot")),
    # A chat goal set, replaced, paused, stopped or edited: the bot's running turn reads its goal again at once
    # (runner-rs/src/drive.rs compares the id and updated_at). `work` naming the bot, the notice that also tells a running
    # turn a follow-up was queued for it; a runner too old to read the bot asks for new work, not for everything.
    ("changes_runner_chat_goals_insert", "INSERT", "chat_goals", None, _bot_runner("work", "NEW.bot")),
    (
        "changes_runner_chat_goals_update",
        "UPDATE",
        "chat_goals",
        _changed("id", "updated_at", "status"),
        _bot_runner("work", "NEW.bot"),
    ),
    ("changes_runner_chat_goals_delete", "DELETE", "chat_goals", None, _bot_runner("work", "OLD.bot")),
    # Which bots it runs, and how they are configured (runners/assignments carries the config).
    (
        "changes_runner_assignments_insert",
        "INSERT",
        "assignments",
        None,
        _tell("assignments", "SELECT NEW.runner_id AS rid", "NEW.bot")
        + _tell("work", "SELECT NEW.runner_id AS rid", "NEW.bot"),
    ),
    (
        "changes_runner_assignments_update",
        "UPDATE",
        "assignments",
        _changed("runner_id", "generation"),
        _tell("assignments", "SELECT OLD.runner_id AS rid UNION SELECT NEW.runner_id", "NEW.bot")
        + _tell("work", "SELECT NEW.runner_id AS rid", "NEW.bot"),
    ),
    (
        "changes_runner_assignments_delete",
        "DELETE",
        "assignments",
        None,
        _tell("assignments", "SELECT OLD.runner_id AS rid", "OLD.bot"),
    ),
    (
        "changes_runner_bot_config_update",
        "UPDATE",
        "bot_config",
        _changed("owner_id", "team"),
        _bot_runner("assignments", "NEW.bot"),
    ),
    # Onboarding marked complete (or begun): the work it held is claimable now, so the computer claims at once rather
    # than on its next poll.
    (
        "changes_runner_bot_onboarding_update",
        "UPDATE",
        "bot_config",
        _changed("onboarding_state"),
        _bot_runner("assignments", "NEW.bot") + _bot_runner("work", "NEW.bot"),
    ),
    # Its declared settings (backend/bot_settings.py): any setting, not the row's write time.
    ("changes_runner_bot_settings_insert", "INSERT", "bot_settings", None, _bot_runner("assignments", "NEW.bot_id")),
    (
        "changes_runner_bot_settings_update",
        "UPDATE",
        "bot_settings",
        _changed(*BS.COLUMNS, "extra"),
        _bot_runner("assignments", "NEW.bot_id"),
    ),
    # A bot's selected connection changes its assignment and readiness even while its old login is signed out.
    (
        "changes_runner_subscription_insert",
        "INSERT",
        "subscription_assignments",
        "NEW.scope='bot'",
        _bot_runner("assignments", "NEW.target") + _bot_runner("work", "NEW.target"),
    ),
    (
        "changes_runner_subscription_update",
        "UPDATE",
        "subscription_assignments",
        f"NEW.scope='bot' AND {_changed('profile')}",
        _bot_runner("assignments", "NEW.target") + _bot_runner("work", "NEW.target"),
    ),
    (
        "changes_runner_subscription_delete",
        "DELETE",
        "subscription_assignments",
        "OLD.scope='bot'",
        _bot_runner("assignments", "OLD.target") + _bot_runner("work", "OLD.target"),
    ),
    # The names of the credentials its bots are granted, and the one-time move of secrets files.
    (
        "changes_runner_credential_grants_insert",
        "INSERT",
        "credential_grants",
        None,
        _tell("credentials", _ALL_RUNNERS),
    ),
    (
        "changes_runner_credential_grants_update",
        "UPDATE",
        "credential_grants",
        _changed("revoked_at", "subject"),
        _tell("credentials", _ALL_RUNNERS),
    ),
    (
        "changes_runner_credential_grants_delete",
        "DELETE",
        "credential_grants",
        None,
        _tell("credentials", _ALL_RUNNERS),
    ),
    # Not a service row (backend/credentials.py SERVICE): no computer is ever handed one, and a subscription's value
    # (one, refreshed by a turn's Codex login) would otherwise send every computer to fetch its credentials again.
    (
        "changes_runner_credentials_insert",
        "INSERT",
        "credentials",
        "NEW.kind<>'service'",
        _tell("credentials", _ALL_RUNNERS),
    ),
    (
        "changes_runner_credentials_update",
        "UPDATE",
        "credentials",
        # A new value too: a model key replaced for every computer is fetched again at once (runner-rs/src/signin.rs).
        f"NEW.kind<>'service' AND ({_changed('env')} OR OLD.ciphertext IS NOT NEW.ciphertext)",
        _tell("credentials", _ALL_RUNNERS),
    ),
    (
        "changes_runner_credentials_delete",
        "DELETE",
        "credentials",
        "OLD.kind<>'service'",
        _tell("credentials", _ALL_RUNNERS),
    ),
    # The company's AI providers (backend/providers.py): a computer installs what is enabled.
    (
        "changes_runner_providers_insert",
        "INSERT",
        "registry_metadata",
        "NEW.key='providers'",
        _tell("config", _ALL_RUNNERS),
    ),
    (
        "changes_runner_providers_update",
        "UPDATE",
        "registry_metadata",
        "NEW.key='providers'",
        _tell("config", _ALL_RUNNERS),
    ),
    ("changes_runner_migration_insert", "INSERT", "registry_metadata", _MIGRATIONS, _tell("credentials", _ALL_RUNNERS)),
    ("changes_runner_migration_update", "UPDATE", "registry_metadata", _MIGRATIONS, _tell("credentials", _ALL_RUNNERS)),
    (
        "changes_runner_refresh_insert",
        "INSERT",
        "registry_metadata",
        "NEW.key LIKE 'subscription-refresh:%'",
        _tell("subscription_refresh", _REFRESH_RUNNER),
    ),
    (
        "changes_runner_refresh_update",
        "UPDATE",
        "registry_metadata",
        "NEW.key LIKE 'subscription-refresh:%'",
        _tell("subscription_refresh", _REFRESH_RUNNER),
    ),
    (
        "changes_runner_plan_read_insert",
        "INSERT",
        "registry_metadata",
        _PLAN_READ,
        _tell("subscription_refresh", _PLAN_READ_RUNNER),
    ),
    (
        "changes_runner_plan_read_update",
        "UPDATE",
        "registry_metadata",
        _PLAN_READ,
        _tell("subscription_refresh", _PLAN_READ_RUNNER),
    ),
    (
        "changes_runner_imports_insert",
        "INSERT",
        "credential_imports",
        "NEW.state='requested'",
        _bot_runner("credential_imports", "NEW.bot"),
    ),
    (
        "changes_runner_imports_update",
        "UPDATE",
        "credential_imports",
        "NEW.state='requested' AND OLD.state IS NOT 'requested'",
        _bot_runner("credential_imports", "NEW.bot"),
    ),
    # Repositories its bots may read: a bot's own list, or the company's.
    ("changes_runner_repo_access_insert", "INSERT", "bot_repo_access", None, _bot_runner("repositories", "NEW.bot")),
    ("changes_runner_repo_access_update", "UPDATE", "bot_repo_access", None, _bot_runner("repositories", "NEW.bot")),
    ("changes_runner_repo_access_delete", "DELETE", "bot_repo_access", None, _bot_runner("repositories", "OLD.bot")),
    ("changes_runner_repositories_insert", "INSERT", "repositories", None, _tell("repositories", _ALL_RUNNERS)),
    (
        "changes_runner_repositories_update",
        "UPDATE",
        "repositories",
        _changed("enabled", "default_branch", "setup_command", "full_name"),
        _tell("repositories", _ALL_RUNNERS),
    ),
    ("changes_runner_repositories_delete", "DELETE", "repositories", None, _tell("repositories", _ALL_RUNNERS)),
    # A worktree action (remove, restore) comes due with its links or its pull requests. One due because its
    # task closed rides on the next heartbeat (at least once a minute): a trigger on tasks reading task_links
    # would break any migration that rebuilds task_links.
    (
        "changes_runner_task_links_insert",
        "INSERT",
        "task_links",
        _WORKTREE_LINK.format(row="NEW"),
        _tell("worktrees", _TASK_COMPUTERS.format(task="NEW.task_id")),
    ),
    (
        "changes_runner_task_links_update",
        "UPDATE",
        "task_links",
        f"({_WORKTREE_LINK.format(row='NEW')} OR {_WORKTREE_LINK.format(row='OLD')}) AND ({_NEWS})",
        _tell("worktrees", _TASK_COMPUTERS.format(task="NEW.task_id") + " UNION SELECT OLD.computer_id"),
    ),
    (
        "changes_runner_task_links_delete",
        "DELETE",
        "task_links",
        _WORKTREE_LINK.format(row="OLD"),
        _tell("worktrees", _TASK_COMPUTERS.format(task="OLD.task_id") + " UNION SELECT OLD.computer_id"),
    ),
    # A Stop on what a finished turn left running: its computer ends it on its next heartbeat, asked for now.
    (
        "changes_runner_kept_sessions_stop",
        "UPDATE",
        "kept_sessions",
        "NEW.stop_requested_at IS NOT NULL AND OLD.stop_requested_at IS NULL",
        _tell("kept_sessions", "SELECT NEW.runner_id AS rid"),
    ),
    # Sign-ins, harness installs and quota reads a person asked this computer for, and Restart.
    ("changes_runner_logins_insert", "INSERT", "model_logins", None, _tell("logins", "SELECT NEW.runner_id AS rid")),
    ("changes_runner_logins_update", "UPDATE", "model_logins", None, _tell("logins", "SELECT NEW.runner_id AS rid")),
    (
        "changes_runner_harness_insert",
        "INSERT",
        "runner_harness_actions",
        None,
        _tell("harness_actions", "SELECT NEW.runner_id AS rid"),
    ),
    (
        "changes_runner_harness_update",
        "UPDATE",
        "runner_harness_actions",
        None,
        _tell("harness_actions", "SELECT NEW.runner_id AS rid"),
    ),
    # The owner turned a model CLI on or off on a computer: its runner reads the choices with its harness actions.
    (
        "changes_runner_harness_choice_insert",
        "INSERT",
        "runner_harness_choices",
        None,
        _tell("harness_actions", "SELECT NEW.runner_id AS rid"),
    ),
    (
        "changes_runner_harness_choice_update",
        "UPDATE",
        "runner_harness_choices",
        None,
        _tell("harness_actions", "SELECT NEW.runner_id AS rid"),
    ),
    (
        "changes_runner_restart",
        "UPDATE",
        "runners",
        "NEW.restart_requested_at IS NOT NULL AND OLD.restart_requested_at IS NULL",
        _tell("restart", "SELECT NEW.id AS rid"),
    ),
]
