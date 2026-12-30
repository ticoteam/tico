# pyright: strict
"""The answers of the Health routes (backend/openapi_v2.py gathers them)."""

from ..api_contract import ref
from ._base import SCHEMAS, items, merge, obj

# The Heartbeat (backend/heartbeat.py): one short beat of ordered steps, every 10 s by default.
INT_N = {"type": ["integer", "null"]}
_OBJ_N = {"type": ["object", "null"]}
_OPEN = {"type": "object", "additionalProperties": True}
# A fix's label and link: an address (href), a Settings tab, or a control to click.
_FIX = obj({"label": "s", "href": "s", "tab": "s", "click": "s"})


SCHEMAS.update(
    {
        "Storage": obj(
            {
                "mode": {"type": "string", "enum": ["local", "s3"]},
                "bucket": "s",
                "region": "s",
                "files": "i",
                "bytes": "i",
                "copy": obj({"done": "i", "total": "i", "failed": "i"}),
            }
        ),
        "TurnCounts": obj(
            {
                "running": "i",
                "starting": "i",
                "waiting": "i",
                "queued": "i",
                "start_seconds": "i",
                "waits": items(obj({"reason": "s", "count": "i", "oldest": "s"})),
            }
        ),
        "HealthFix": _FIX,
        "HealthCheck": obj(
            {
                "id": "s",
                "label": "s",
                "status": {"enum": ["ok", "info", "warn", "bad", "unknown"]},
                "summary": "s",
                "fixes": items(ref("HealthFix")),
                "counts": {"type": "object", "additionalProperties": {"type": "integer"}},
                "items": items({"type": "object", "additionalProperties": True}),
            },
            required=["id", "label", "status", "summary", "fixes"],
        ),
        "HealthStuck": obj(
            {
                "bot": "s",
                "slug": "s",
                "name": "s",
                "reason": "s",
                "why": "s",
                "queued": "i",
                "oldest": "n",
                "computer": "n",
                "since": "s",
                "dead": "i",
                "held": "i",
                "quarantine_held": "i",
                "fix": {"anyOf": [merge(_FIX, finish=_OPEN, move=_OPEN, login=_OPEN), {"type": "null"}]},
                "queue_reasons": items({"type": "object", "additionalProperties": True}),
                "oldest_queued": "n",
            },
            required=["bot", "name", "reason", "why", "fix"],
        ),
        "HealthSessionWorktrees": obj({"bot": "s", "name": "s", "count": "i", "bytes": "i"}),
        "HealthComputer": obj(
            {
                "id": "s",
                "label": "s",
                "turn_counts": ref("TurnCounts"),
                "turn_summary": "s",
                "disk": {
                    "anyOf": [
                        # Each part only when the computer sent it (health._disk_row); a bot reader loses the worktrees.
                        obj(
                            {
                                "total_bytes": "i",
                                "free_bytes": "i",
                                "cleanup": obj(
                                    {
                                        "at": "s",
                                        "free_before_bytes": "i",
                                        "free_after_bytes": "i",
                                        "low_bytes": "i",
                                        "freed_bytes": "i",
                                        "classes": items(obj({"kind": "s", "count": "i", "bytes": "i"})),
                                        "still_low": "b",
                                    }
                                ),
                            },
                            required=[],
                            session_worktrees=items(ref("HealthSessionWorktrees")),
                        ),
                        {"type": "null"},
                    ],
                    "description": "Its disk (total_bytes, free_bytes, cleanup) and each bot's session worktrees on it, "
                    "largest first; a bot reading it gets no session_worktrees",
                },
            },
            required=["id"],
        ),
        "Health": obj(
            {"audience": "s", "checks": items(ref("HealthCheck")), "attention": "i", "unknown": "i", "checked": "s"},
            computers=items(ref("HealthComputer")),
            services=items(
                obj(
                    {
                        "service": "s",
                        "scope": "s",
                        "name": "s",
                        "text": "s",
                        "fix": "s",
                        "last_succeeded_at": "n",
                        "last_error": "n",
                    }
                )
            ),
            stalled_runs=items(
                obj(
                    {
                        "run": "s",
                        "bot": "s",
                        "stalled": "b",
                        "stalled_at": "s",
                        "last_event": {"type": ["string", "null"]},
                        "last_event_at": {"type": ["string", "null"]},
                        "stall_minutes": "i",
                    }
                )
            ),
            required=["audience", "checks", "attention", "unknown", "checked"],
            storage={
                **ref("Storage"),
                "description": "Read-only file storage usage and copy progress; Team owners only",
            },
            stuck={
                **items(ref("HealthStuck")),
                "description": "Bots with queued work that is not starting, or left in setup for over a day (the caller may "
                "read them): bot, name, queued, oldest, computer, reason (not_ready, computer_offline, no_computer, "
                "slow, limit, updating, restarting, setup, or a reason the claim holds the work: draining, computer_closed, maintaining, "
                "lane_held, uncertain, scoped, bot_limit, cooling_off, run_hold, budget, backoff, "
                "readiness_unknown, "
                "sign_in_rejected, not_isolated, "
                "isolation_unknown, profile, config, check_model, unreadable), why, drain_progress (counts of running "
                "and handed-back turns on update holds), since (setup only: when the "
                "bot was added), and fix (label plus href/tab, login, move or finish; null unless the caller "
                "administers bots, or for setup may manage the bot: finish is POST /api/v2/bots/{bot}/onboarded)",
            },
            on_fallback={
                "type": "array",
                "items": {"type": "object"},
                "description": "Bots whose latest run in the last day ran on something other than what they are set to "
                "(the caller may read them): bot, harness (what ran it), model (the model that did the work, or null), "
                "waiting_for_sign_in (the runtime it is set to, when a Tico model ran it because that runtime is not signed "
                "in on its computer, else null), set_to {runtime, model}, line (one plain sentence), changed_at (when the "
                "unbroken run of such turns began)",
            },
            limited={
                "type": "array",
                "items": {"type": "object"},
                "description": "Bots a usage limit holds now (the caller may read them): bot, since",
            },
            update={
                **obj(
                    {},
                    history=items(
                        obj(
                            {
                                "version": "s",
                                "since": {
                                    "type": "string",
                                    "description": "When this server first started on it (UTC)",
                                },
                            },
                            required=["version", "since"],
                        )
                    ),
                ),
                "description": "This server's release and the update notice (current, latest, ...), and history: the "
                "releases it ran, oldest first, up to 500, each {version, since}; a restart on the same release adds "
                "none and a rollback adds its own (the since query limits it)",
            },
        ),
        "AgentRunnable": obj(
            {
                "bot": "s",
                "name": "s",
                "can_run": {
                    "type": ["boolean", "null"],
                    "description": "null when nothing says yet: no computer, an offline one, or a tool still installing",
                },
                "online": "b",
                "computer": "n",
                "problem": "s",
                "fix": "s",
            }
        ),
        "AgentsRunnable": obj({"agents": items(ref("AgentRunnable"))}),
        "HeartbeatStep": obj(
            {
                "key": "s",
                "name": "s",
                "kind": {"enum": ["due", "recovery", "poll"]},
                "kind_name": "s",
                "every_s": INT_N,
                "every": "s",
                "switch": "b",
                "on": "b",
                "can_change": "b",
                "last_run_at": "n",
                "last_ms": INT_N,
                "last_result": "n",
                "last_did_at": "n",
                "last_did": "n",
                "last_error": "n",
                "last_error_at": "n",
                "failing": "b",
                "runs_24h": "i",
                "did_24h": "i",
                "failed_24h": "i",
            }
        ),
        # A beat whose failures repeat the newest row's is folded into it: `repeats` beats, the last at `last_repeated_at`.
        "HeartbeatBeat": obj(
            {
                "id": "s",
                "started_at": "s",
                "total_ms": "i",
                "did": "i",
                "failed": "i",
                "repeats": "i",
                "last_repeated_at": "n",
                "steps": items(
                    obj({"key": "s", "name": "s", "text": "n", "ms": "i", "error": "n"}, required=["key", "ms"])
                ),
            }
        ),
        "HeartbeatView": obj(
            {
                "interval_s": "i",
                "interval_min": "i",
                "interval_max": "i",
                "last_beat_at": "n",
                "beats_24h": "i",
                "quiet_beats": "i",
                "quiet_since_at": "n",
                "kinds": items(obj({"key": "s", "name": "s"})),
                "steps": items(ref("HeartbeatStep")),
                "beats": items(ref("HeartbeatBeat")),
                "next": "n",
                "can_change": "b",
            }
        ),
        "Maintenance": obj(
            {
                "settings": obj({"schedule": "s", "paused": "b"}, required=["schedule", "paused"]),
                "steps": items(
                    obj(
                        {
                            "key": "s",
                            "name": "s",
                            "enabled": "b",
                            "frequency": "s",
                            "fixed": "b",
                            "last_started_at": "n",
                            "last_ran_at": "n",
                        },
                        required=["key", "name", "enabled", "fixed"],
                    )
                ),
                "last_run": {"anyOf": [ref("MaintenanceRun"), {"type": "null"}]},
                "live_run_id": "n",
                "next_run_at": "n",
                "can_change": "b",
            }
        ),
        "MaintenanceRun": obj(
            {
                "id": "s",
                "trigger": "s",
                "step": "n",
                "started_at": "s",
                "finished_at": "n",
                "ok": {
                    "type": ["integer", "null"],
                    "description": "1 when it went well, 0 when it failed; null while running",
                },
                "result": "s",
                "steps": items({"type": "object"}),
            },
            required=["id", "started_at", "finished_at", "ok", "result", "steps"],
        ),
        "MaintenanceRuns": obj({"runs": items(ref("MaintenanceRun")), "next": "n"}),
        "MaintenanceRunStarted": {
            **obj({"run": ref("MaintenanceRun"), "started": "b"}),
            "description": "The run now: `started` is false when a live run, or the one this Idempotency-Key made, came back instead",
        },
        "SystemRoutines": obj(
            {
                "jobs": items(
                    obj(
                        {
                            "key": "s",
                            "name": "s",
                            "what": "s",
                            "schedule": "s",
                            "controllable": "b",
                            "switch": "b",
                            "on": "b",
                            "preset": "n",
                            "at": "n",
                            "presets": items(obj({"key": "s", "label": "s"})),
                            "can_change": "b",
                            "last": _OBJ_N,
                            "next": "n",
                        },
                        required=["key", "name", "on"],
                    )
                ),
                "now": "s",
            },
            required=["jobs"],
        ),
        "SystemRoutineRun": {
            "anyOf": [
                obj({"job": {"type": "object"}, "running": "b"}),
                obj({"run": {"type": ["object", "null"]}, "started": "b"}),
            ],
            "description": "The job's row and whether it is running; the retired jobs that run a Maintenance step "
            "answer that run instead",
        },
        "SystemRoutineSaved": obj(
            {
                "job": {
                    "anyOf": [ref("HeartbeatStep"), obj({"key": "s", "name": "s"})],
                    "description": "The saved routine's row: a HeartbeatStep for ask_deadlines, "
                    "else its GET /system-routines row",
                }
            }
        ),
        "WeeklyStats": obj(
            {
                "metric": "s",
                "rows": items(_OPEN),
                "truncated": "b",
                # snooze_refusals only: whether every refused snooze in the range is on record (no rows is a genuine
                # zero), and from when (null: since the database was made, or no record of when).
                "covered": "b",
                "covered_since": {"type": ["string", "null"]},
            },
            required=("metric", "rows", "truncated"),
        ),
    }
)
