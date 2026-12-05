"""Backfill NULL/empty conversations.audience rows and stamp any future legacy insert via trigger.

Before Wave 1a-2, conversations written without an explicit `audience` fell through a 5-way
`_legacy_denial` / `_derived_audience` / `_LEGACY_ROOM_BOT` fallback duplicated across threads,
rail, rank, reads, and views. Backfilling every existing row (picking the narrowest matching
audience on ambiguity) and stamping any raw insert lets all thread queries read `conversations.audience`
directly while preserving message-level `restricted` / `legacy_audience` / `hidden_at` and dynamic
`shared` room membership. Running this migration again changes nothing.
"""

from datetime import datetime, timezone
import json
import uuid

MEETING_PREFIX = "live-meeting:"


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _tables(conn):
    return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _participants(raw):
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, list) else []
    except (TypeError, ValueError):
        return []


def _shared_bot(room_key, participants):
    key = str(room_key or "").strip()
    if key:
        return key.split(":", 1)[0]
    for p in participants:
        if isinstance(p, str) and p.startswith("bot:") and len(p) > 4:
            return p[4:]
    return ""


def _first_human(participants):
    for p in participants:
        if isinstance(p, str) and p.startswith("human:") and len(p) > 6:
            return p
    return None


def up(conn):
    tables = _tables(conn)
    if "conversations" not in tables:
        return
    has_members = "thread_members" in tables
    now = _now()

    # 1. Backfill roots with NULL/empty audience (narrowest matching audience on ambiguity).
    roots = conn.execute(
        "SELECT id, kind, task_id, scope, owner_id, room_key, participants, closed_at "
        "FROM conversations WHERE parent_id IS NULL AND COALESCE(audience, '') = ''"
    ).fetchall()
    for row in roots:
        cid, kind, task_id, scope, owner_id, room_key, raw_parts, closed_at = row
        parts = _participants(raw_parts)
        rkey = str(room_key or "")
        if rkey.startswith(MEETING_PREFIX):
            audience, new_owner = "meeting", owner_id
        elif kind == "task" and (task_id or scope == "task"):
            audience, new_owner = "task", owner_id
        elif scope == "personal":
            audience = "personal"
            candidate = owner_id or _first_human(parts)
            collides = (
                owner_id is None
                and candidate is not None
                and closed_at is None
                and room_key is not None
                and conn.execute(
                    "SELECT 1 FROM conversations WHERE id<>? AND scope='personal' AND closed_at IS NULL "
                    "AND owner_id=? AND room_key=? LIMIT 1",
                    (cid, candidate, room_key),
                ).fetchone()
                is not None
            )
            new_owner = None if collides else candidate
            if has_members and not rkey:
                # Preserve legacy owner-only visibility: remove every non-owner member row; with no owner, remove all rows.
                conn.execute(
                    "DELETE FROM thread_members WHERE thread_id=? AND (? IS NULL OR actor<>?)",
                    (cid, candidate, candidate),
                )
            if has_members and not rkey and candidate:
                conn.execute(
                    "INSERT OR IGNORE INTO thread_members"
                    "(id, thread_id, actor, role, added_by, created_at, updated_at) "
                    "VALUES (?, ?, ?, 'owner', ?, ?, ?)",
                    (str(uuid.uuid4()), cid, candidate, candidate, now, now),
                )
        elif scope == "shared":
            bot = _shared_bot(rkey, parts)
            # Preserve an explicit stored owner_id; otherwise infer from bot, or fail-closed with NULL.
            audience = "shared"
            new_owner = owner_id or (("bot:" + bot) if bot else None)
        else:
            audience, new_owner = "participants", owner_id
        conn.execute(
            "UPDATE conversations SET audience=?, owner_id=? WHERE id=?",
            (audience, new_owner, cid),
        )

    # 2. Backfill sub-threads from their root (audience & group only; never copy owner_id onto children
    # to avoid colliding with UNIQUE INDEX one_active_personal_room).
    conn.execute(
        "UPDATE conversations SET "
        "audience = COALESCE("
        "  (SELECT NULLIF(r.audience, '') FROM conversations r WHERE r.id = COALESCE(conversations.root_id, conversations.parent_id)), "
        "  'participants'"
        "), "
        "audience_group_id = COALESCE("
        "  audience_group_id, "
        "  (SELECT r.audience_group_id FROM conversations r WHERE r.id = COALESCE(conversations.root_id, conversations.parent_id))"
        ") "
        "WHERE parent_id IS NOT NULL AND COALESCE(audience, '') = ''"
    )

    # 3. Install trigger so raw SQL inserts omitting `audience` are stamped identically.
    conn.execute("DROP TRIGGER IF EXISTS threads_conversations_audience_stamp")
    first_human_sql = (
        "(SELECT value FROM json_each("
        "CASE WHEN json_valid(NEW.participants) AND json_type(NEW.participants)='array' THEN NEW.participants END"
        ") WHERE value LIKE 'human:%' LIMIT 1)"
    )
    shared_bot_sql = (
        "CASE WHEN COALESCE(NEW.room_key,'')<>'' "
        "THEN substr(NEW.room_key,1,instr(NEW.room_key||':',':')-1) "
        "ELSE (SELECT substr(value,5) FROM json_each("
        "CASE WHEN json_valid(NEW.participants) AND json_type(NEW.participants)='array' THEN NEW.participants END"
        ") WHERE value LIKE 'bot:%' LIMIT 1) END"
    )
    member_stmt = ""
    if has_members:
        member_stmt = (
            "INSERT OR IGNORE INTO thread_members(id,thread_id,actor,role,added_by,created_at,updated_at) "
            f"SELECT 'tm-'||NEW.id, NEW.id, COALESCE(NEW.owner_id,{first_human_sql}), 'owner', "
            f"COALESCE(NEW.owner_id,{first_human_sql}), COALESCE(NEW.created_at,strftime('%Y-%m-%dT%H:%M:%fZ','now')), "
            "COALESCE(NEW.created_at,strftime('%Y-%m-%dT%H:%M:%fZ','now')) "
            "WHERE NEW.parent_id IS NULL AND NOT (NEW.kind='task' AND (NEW.task_id IS NOT NULL OR NEW.scope='task')) "
            f"AND NEW.scope='personal' AND COALESCE(NEW.room_key,'')='' "
            f"AND COALESCE(NEW.owner_id,{first_human_sql}) IS NOT NULL;"
        )
    parent_root_sql = "COALESCE((SELECT COALESCE(p.root_id,p.id) FROM conversations p WHERE p.id=NEW.parent_id),NEW.root_id,NEW.parent_id)"
    conn.execute("DROP TRIGGER IF EXISTS threads_conversations_stamp")
    conn.execute(
        "CREATE TRIGGER threads_conversations_stamp "
        "AFTER INSERT ON conversations WHEN NEW.root_id IS NULL BEGIN "
        "UPDATE conversations SET "
        f"root_id = CASE WHEN NEW.parent_id IS NOT NULL THEN COALESCE({parent_root_sql}, NEW.id) ELSE NEW.id END, "
        "path = CASE WHEN NEW.parent_id IS NOT NULL THEN "
        "  COALESCE((SELECT COALESCE(p.path,'/'||p.id||'/') FROM conversations p WHERE p.id=NEW.parent_id),'/')||NEW.id||'/' "
        "  ELSE '/'||NEW.id||'/' END, "
        "updated_at = COALESCE(NEW.updated_at, NEW.created_at) WHERE id=NEW.id; END;"
    )
    conn.execute(
        "CREATE TRIGGER threads_conversations_audience_stamp "
        "AFTER INSERT ON conversations WHEN COALESCE(NEW.audience,'')='' BEGIN "
        "UPDATE conversations SET "
        "audience = CASE "
        f"  WHEN NEW.parent_id IS NOT NULL THEN COALESCE("
        f"    (SELECT NULLIF(r.audience,'') FROM conversations r WHERE r.id={parent_root_sql}),"
        "    'participants') "
        f"  WHEN substr(COALESCE(NEW.room_key,''),1,{len(MEETING_PREFIX)})='{MEETING_PREFIX}' THEN 'meeting' "
        "  WHEN NEW.kind='task' AND (NEW.task_id IS NOT NULL OR NEW.scope='task') THEN 'task' "
        "  WHEN NEW.scope='personal' THEN 'personal' "
        "  WHEN NEW.scope='shared' THEN 'shared' "
        "  ELSE 'participants' END, "
        "audience_group_id = CASE "
        f"  WHEN NEW.parent_id IS NOT NULL THEN COALESCE(NEW.audience_group_id,"
        f"    (SELECT r.audience_group_id FROM conversations r WHERE r.id={parent_root_sql})) "
        "  ELSE NEW.audience_group_id END, "
        "owner_id = CASE "
        "  WHEN NEW.parent_id IS NOT NULL THEN NEW.owner_id "
        "  WHEN NEW.scope='personal' AND NOT (NEW.kind='task' AND (NEW.task_id IS NOT NULL OR NEW.scope='task')) THEN "
        "    CASE WHEN NEW.owner_id IS NOT NULL THEN NEW.owner_id "
        "    WHEN NEW.closed_at IS NULL AND NEW.room_key IS NOT NULL AND EXISTS ("
        "      SELECT 1 FROM conversations o WHERE o.id<>NEW.id AND o.scope='personal' AND o.closed_at IS NULL "
        f"      AND o.owner_id={first_human_sql} AND o.room_key=NEW.room_key) THEN NULL "
        f"    ELSE {first_human_sql} END "
        f"  WHEN NEW.scope='shared' AND COALESCE({shared_bot_sql},'')<>'' THEN COALESCE(NEW.owner_id,'bot:'||({shared_bot_sql})) "
        "  ELSE NEW.owner_id END "
        "WHERE id=NEW.id; " + member_stmt + " END;"
    )

    # 4. Recreate conversations_open_thread_titles against the simplified explicit-audience predicate.
    conn.execute("DROP INDEX IF EXISTS conversations_open_thread_titles")
    conn.execute(
        "CREATE INDEX conversations_open_thread_titles ON conversations("
        "CASE WHEN TRIM(COALESCE(subject,''))='' THEN 1 ELSE 0 END, lower(COALESCE(subject,'')), id) "
        "WHERE parent_id IS NULL AND archived_at IS NULL AND closed_at IS NULL "
        "AND COALESCE(audience,'participants') IN ('company','team','members','personal','participants')"
    )
