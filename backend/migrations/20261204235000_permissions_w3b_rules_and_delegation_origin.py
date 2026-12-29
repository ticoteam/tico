"""Wave 3b migration:
1. Consolidate legacy `rules` keys in `registry_metadata`:
   - `delegated_bots_direct` = strictest AND of any stored `assistant_direct`, `assistant_approvals`, `agent_ops_direct`, `botops_direct`
   - `members_add_bots_and_keys` from `members_store_credentials`
   - Preserve any stored `False` retired overrides (`admin_credentials`, `admin_sql`, `member_tokens`) untouched so
     restrictions are never silently widened.
   - Preserve all relocated operational keys (`bots_go_ahead`, `go_ahead_days`, `task_stale_hours`, `org_rule_checks`,
     `topic_fresh`, `report_creates_per_week`, `report_archives_per_week`, `bot_reports_direct`,
     `health_monitor_reports`).
2. Add nullable `delegation_origin TEXT` provenance columns to `assistant_actions` and `tasks` (when absent).

Idempotent: running more than once changes nothing.
"""

import json


def _tables(conn):
    return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _columns(conn, table):
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def up(conn):
    tables = _tables(conn)
    if "assistant_actions" in tables and "delegation_origin" not in _columns(conn, "assistant_actions"):
        conn.execute("ALTER TABLE assistant_actions ADD COLUMN delegation_origin TEXT")
    if "tasks" in tables and "delegation_origin" not in _columns(conn, "tasks"):
        conn.execute("ALTER TABLE tasks ADD COLUMN delegation_origin TEXT")
    if "registry_metadata" in tables:
        row = conn.execute("SELECT value FROM registry_metadata WHERE key='rules'").fetchone()
        if row and row[0]:
            try:
                stored = json.loads(row[0])
            except ValueError:
                stored = None
            if isinstance(stored, dict):
                from backend.team_rules import migrate_stored_dict

                migrated = migrate_stored_dict(stored)
                if migrated != stored:
                    conn.execute(
                        "UPDATE registry_metadata SET value=? WHERE key='rules'",
                        (json.dumps(migrated, sort_keys=True),),
                    )
