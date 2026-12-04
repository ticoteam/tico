"""Add surgical trigger-bumped acl_epoch and sticky conversations.personal_tainted (Permissions Wave 1a-3).

1. `acl_epoch` holds a single monotonically increasing integer counter bumped by SQLite triggers
   whenever ACL-relevant state changes (roles, roster, teammate access, bot access/org links,
   thread membership/audience/taint, task privacy/readers/parties, live meeting access, humans).
   Existing data clocks (`row_clock`, `roster_clock`, `provenance_clock`, `fin_view_versions`)
   remain untouched.
2. `conversations.personal_tainted` (sticky 0 -> 1 flag) permanently removes an Assistant thread
   from org-chain / Owner / Admin reads once it reads any `kind=personal` mailbox, calendar, or
   Granola source (Guard S1). All pre-cutover Assistant conversations existing at migration time
   are marked `personal_tainted = 1` so existing private Assistant history stays personal.
"""


def _tables(conn):
    return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _columns(conn, table):
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def up(conn):
    tables = _tables(conn)

    # 1. Surgical acl_epoch table (single row id=1).
    conn.execute("CREATE TABLE IF NOT EXISTS acl_epoch(id INTEGER PRIMARY KEY CHECK (id = 1), value INTEGER NOT NULL)")
    conn.execute("INSERT OR IGNORE INTO acl_epoch(id, value) VALUES (1, 0)")

    # 2. Sticky personal_tainted column on conversations + pre-cutover Assistant backfill (Guard S1).
    if "conversations" in tables:
        if "personal_tainted" not in _columns(conn, "conversations"):
            conn.execute("ALTER TABLE conversations ADD COLUMN personal_tainted INTEGER NOT NULL DEFAULT 0")
        # Mark all pre-cutover Assistant chats (and any sub-threads rooted in them) as personal_tainted=1.
        conn.execute(
            "UPDATE conversations SET personal_tainted = 1 "
            "WHERE scope = 'personal' AND room_key = 'assistant' AND personal_tainted = 0"
        )
        conn.execute(
            "UPDATE conversations SET personal_tainted = 1 "
            "WHERE personal_tainted = 0 AND root_id IN ("
            "  SELECT id FROM conversations WHERE scope = 'personal' AND room_key = 'assistant'"
            ")"
        )

    # 3. Trigger-bumped acl_epoch on every ACL-relevant table present in this database.
    bump = "UPDATE acl_epoch SET value = value + 1 WHERE id = 1"
    trigger_specs = []

    if "registry_metadata" in tables:
        keys = "('owner', 'access', 'people', 'bot_access', 'rules')"
        trigger_specs += [
            ("acl_epoch_meta_insert", f"AFTER INSERT ON registry_metadata WHEN NEW.key IN {keys}"),
            ("acl_epoch_meta_delete", f"AFTER DELETE ON registry_metadata WHEN OLD.key IN {keys}"),
            (
                "acl_epoch_meta_update",
                f"AFTER UPDATE OF key, value ON registry_metadata WHEN OLD.key IN {keys} OR NEW.key IN {keys}",
            ),
        ]

    if "teammate_accesses" in tables:
        for op in ("INSERT", "UPDATE", "DELETE"):
            trigger_specs.append((f"acl_epoch_teammate_access_{op.lower()}", f"AFTER {op} ON teammate_accesses"))

    if "bot_config" in tables:
        trigger_specs += [
            ("acl_epoch_bot_config_insert", "AFTER INSERT ON bot_config"),
            ("acl_epoch_bot_config_delete", "AFTER DELETE ON bot_config"),
            (
                "acl_epoch_bot_config_update",
                "AFTER UPDATE OF owner_id, bot_owners, reports_to, access ON bot_config "
                "WHEN OLD.owner_id IS NOT NEW.owner_id OR OLD.bot_owners IS NOT NEW.bot_owners "
                "OR OLD.reports_to IS NOT NEW.reports_to OR OLD.access IS NOT NEW.access",
            ),
        ]

    if "thread_members" in tables:
        for op in ("INSERT", "UPDATE", "DELETE"):
            trigger_specs.append((f"acl_epoch_thread_members_{op.lower()}", f"AFTER {op} ON thread_members"))

    if "conversations" in tables:
        trigger_specs += [
            ("acl_epoch_conversations_delete", "AFTER DELETE ON conversations"),
            (
                "acl_epoch_conversations_update",
                "AFTER UPDATE OF audience, audience_group_id, owner_id, participants, personal_tainted, deleted_at "
                "ON conversations "
                "WHEN OLD.audience IS NOT NEW.audience OR OLD.audience_group_id IS NOT NEW.audience_group_id "
                "OR OLD.owner_id IS NOT NEW.owner_id OR OLD.participants IS NOT NEW.participants "
                "OR OLD.personal_tainted IS NOT NEW.personal_tainted OR OLD.deleted_at IS NOT NEW.deleted_at",
            ),
        ]

    if "tasks" in tables:
        trigger_specs += [
            ("acl_epoch_tasks_delete", "AFTER DELETE ON tasks"),
            (
                "acl_epoch_tasks_update",
                "AFTER UPDATE OF private, owner_id, requester_id, assignee_id, readers ON tasks "
                "WHEN OLD.private IS NOT NEW.private OR OLD.owner_id IS NOT NEW.owner_id "
                "OR OLD.requester_id IS NOT NEW.requester_id OR OLD.assignee_id IS NOT NEW.assignee_id "
                "OR OLD.readers IS NOT NEW.readers",
            ),
        ]

    if "live_meetings" in tables:
        trigger_specs += [
            ("acl_epoch_live_meetings_delete", "AFTER DELETE ON live_meetings"),
            (
                "acl_epoch_live_meetings_update",
                "AFTER UPDATE OF visibility, owner_actor, discarded_at ON live_meetings "
                "WHEN OLD.visibility IS NOT NEW.visibility OR OLD.owner_actor IS NOT NEW.owner_actor "
                "OR OLD.discarded_at IS NOT NEW.discarded_at",
            ),
        ]

    if "live_meeting_access" in tables:
        for op in ("INSERT", "UPDATE", "DELETE"):
            trigger_specs.append((f"acl_epoch_live_meeting_access_{op.lower()}", f"AFTER {op} ON live_meeting_access"))

    if "live_meeting_bots" in tables:
        for op in ("INSERT", "UPDATE", "DELETE"):
            trigger_specs.append((f"acl_epoch_live_meeting_bots_{op.lower()}", f"AFTER {op} ON live_meeting_bots"))

    if "humans" in tables:
        trigger_specs += [
            ("acl_epoch_humans_insert", "AFTER INSERT ON humans"),
            ("acl_epoch_humans_delete", "AFTER DELETE ON humans"),
            ("acl_epoch_humans_update", "AFTER UPDATE OF email ON humans WHEN OLD.email IS NOT NEW.email"),
        ]

    for name, when in trigger_specs:
        conn.execute(f"DROP TRIGGER IF EXISTS {name}")
        conn.execute(f"CREATE TRIGGER {name} {when} BEGIN {bump}; END")
