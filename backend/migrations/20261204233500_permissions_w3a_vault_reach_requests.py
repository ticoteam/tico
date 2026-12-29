"""Permissions Simplification — Wave 3a one-shot migration:

1. Company credentials vault `parent_id` sunset:
   - Revoke dead child grants whose parent is missing/revoked or whose parent holder is not the child bot's
     current `owner_id` (matching pre-upgrade runtime `effective_grant` so cutover never activates inactive grants).
   - Flatten live child grants to direct grants (clamping `access_level` to parent's `read` if needed).
   - Rebuild `credential_grants` without `parent_id`.
2. Merge duplicate repo-creation grant maps (`product-repository-creation-grants` into `repository-creation-grants`).
3. Retire `bot_contact` and add `reach_settings.replies_only` (runs BEFORE Private-bot reparenting):
   - `bot_contact = 'tasks'` -> bot access `Requests only` (narrowing `read` to non-everyone without widening)
     plus `reach_settings.replies_only = 1` so peer-bot notes/chat are not widened on cutover.
   - `bot_contact = 'replies'` -> `reach_settings.replies_only = 1` for that bot.
   - Drop `bot_settings.bot_contact` (updating `changes_runner_bot_settings_update` trigger).
4. Private bot leaf-only reparenting:
   - Reparent any direct reports (bots, open seats including seats beneath closed seats, people/groups) of
     existing Private bots up to the nearest acyclic non-Private manager (or owner if root/cyclic).
5. Migrate `reach_lines.per_day = 0` and `task_caps.per_day = 0` -> synchronous `reach_lines.blocked = 1`
   (preserving all positive `per_day > 0` and `reach_settings.{tasks_per_day,chats_per_day}`).
6. Allow `'page'` in `access_requests.resource_type` CHECK constraint and add `grant_detail TEXT`.

Idempotent: running again changes nothing.
"""

from datetime import datetime, timezone
import json
import uuid

FOREIGN_KEYS_OFF = True

CREDENTIAL_GRANTS_DDL = """
CREATE TABLE credential_grants_new(
 id TEXT PRIMARY KEY, credential_id TEXT NOT NULL REFERENCES credentials(id),
 subject TEXT NOT NULL, granted_by TEXT NOT NULL,
 created_at TEXT NOT NULL, revoked_at TEXT, revoked_by TEXT, access_level TEXT NOT NULL DEFAULT 'read_write')
""".strip()

ACCESS_REQUESTS_DDL = """
CREATE TABLE access_requests_new (
  id TEXT PRIMARY KEY,
  subject TEXT NOT NULL,
  resource_type TEXT NOT NULL CHECK (resource_type IN ('tool','repository','page')),
  resource_id TEXT NOT NULL,
  resource_name TEXT NOT NULL DEFAULT '',
  level TEXT NOT NULL CHECK (level IN ('read','read_write')),
  kind TEXT NOT NULL,
  reason TEXT NOT NULL DEFAULT '',
  requested_by TEXT NOT NULL,
  task_id TEXT,
  state TEXT NOT NULL DEFAULT 'open' CHECK (state IN ('open','granted','declined','withdrawn','revoked')),
  auto_approved INTEGER NOT NULL DEFAULT 0 CHECK (auto_approved IN (0, 1)),
  approvers TEXT NOT NULL DEFAULT '[]',
  cards TEXT NOT NULL DEFAULT '{}',
  repeats INTEGER NOT NULL DEFAULT 0,
  resolved_by TEXT,
  resolved_via TEXT,
  grant_detail TEXT,
  created_at TEXT NOT NULL,
  resolved_at TEXT
)
""".strip()


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _tables(conn):
    return {str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _columns(conn, table):
    return [str(row[1]) for row in conn.execute(f'PRAGMA table_info("{table}")')]


def _json_obj(raw, default):
    if not raw:
        return default
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return default
    return value if isinstance(value, type(default)) else default


def _rebuild_table(conn, table, new_ddl):
    """Rebuild `table` with `new_ddl` (naming `<table_name>_new`), preserving shared columns, indexes, triggers, views."""
    columns = _columns(conn, table)
    indexes = [
        str(row[0])
        for row in conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' AND tbl_name=? AND sql IS NOT NULL", (table,)
        )
    ]
    aside = conn.execute(
        "SELECT type, name, sql FROM sqlite_master WHERE type IN ('trigger', 'view') AND sql IS NOT NULL"
    ).fetchall()
    for kind, name, _sql in aside:
        conn.execute(f'DROP {kind.upper()} IF EXISTS "{name}"')
    tmp = table + "_new"
    conn.execute(f'DROP TABLE IF EXISTS "{tmp}"')
    conn.execute(new_ddl)
    target_cols = _columns(conn, tmp)
    kept = ", ".join(f'"{col}"' for col in columns if col in target_cols)
    conn.execute(f'INSERT INTO "{tmp}" ({kept}) SELECT {kept} FROM "{table}"')
    conn.execute(f'DROP TABLE "{table}"')
    conn.execute(f'ALTER TABLE "{tmp}" RENAME TO "{table}"')
    for stmt in indexes:
        conn.execute(stmt)
    for _kind, _name, stmt in aside:
        conn.execute(stmt)


def _sunset_parent_id(conn, tables, ts):
    if "credential_grants" not in tables:
        return
    cols = _columns(conn, "credential_grants")
    if "parent_id" not in cols:
        return
    bot_owners_map = {}
    if "bot_config" in tables:
        bc_cols = _columns(conn, "bot_config")
        has_owner = "owner_id" in bc_cols
        has_coowners = "bot_owners" in bc_cols
        if has_owner or has_coowners:
            select = (
                "SELECT bot, owner_id, bot_owners FROM bot_config"
                if (has_owner and has_coowners)
                else (
                    "SELECT bot, owner_id, NULL FROM bot_config"
                    if has_owner
                    else "SELECT bot, NULL, bot_owners FROM bot_config"
                )
            )
            for bot, owner_id, raw_coowners in conn.execute(select):
                owners = set()
                clean = str(owner_id or "").strip().removeprefix("human:")
                if clean:
                    owners.add(clean)
                for co in _json_obj(raw_coowners, []):
                    co_clean = str(co or "").strip().removeprefix("human:")
                    if co_clean:
                        owners.add(co_clean)
                if owners:
                    bot_owners_map[str(bot)] = owners
    grants = {
        str(r[0]): {
            "id": str(r[0]),
            "subject": str(r[1] or ""),
            "parent_id": r[2],
            "revoked_at": r[3],
            "access_level": str(r[4] or "read_write"),
        }
        for r in conn.execute("SELECT id, subject, parent_id, revoked_at, access_level FROM credential_grants")
    }
    for gid, row in grants.items():
        pid = row["parent_id"]
        if not pid or row["revoked_at"] is not None:
            continue
        parent = grants.get(str(pid))
        live = False
        if parent is not None and parent["revoked_at"] is None:
            subj = row["subject"]
            psubj = parent["subject"]
            if subj.startswith("bot:") and psubj.startswith("human:"):
                bot_id = subj[4:]
                holder = psubj[6:]
                # Match pre-upgrade _PARENT_OWNER_SQL: parent holder must be the bot's current owner_id or co-owner (bot_owners).
                if holder and holder in bot_owners_map.get(bot_id, ()):
                    live = True
        if not live:
            conn.execute(
                "UPDATE credential_grants SET revoked_at=?, revoked_by='system:migration', parent_id=NULL WHERE id=?",
                (ts, gid),
            )
        else:
            if parent and parent["access_level"] == "read" and row["access_level"] != "read":
                conn.execute("UPDATE credential_grants SET access_level='read', parent_id=NULL WHERE id=?", (gid,))
            else:
                conn.execute("UPDATE credential_grants SET parent_id=NULL WHERE id=?", (gid,))
    conn.execute("UPDATE credential_grants SET parent_id=NULL WHERE parent_id IS NOT NULL")
    _rebuild_table(conn, "credential_grants", CREDENTIAL_GRANTS_DDL)


def _merge_repo_creation_grants(conn, tables):
    if "registry_metadata" not in tables:
        return
    prod_row = conn.execute(
        "SELECT value FROM registry_metadata WHERE key='product-repository-creation-grants'"
    ).fetchone()
    if not prod_row:
        return
    bot_row = conn.execute("SELECT value FROM registry_metadata WHERE key='repository-creation-grants'").fetchone()
    bot_map = _json_obj(bot_row[0], {}) if bot_row else {}
    prod_map = _json_obj(prod_row[0], {})
    merged = {}
    for bot_id in sorted(set(bot_map) | set(prod_map)):
        entry = {}
        raw_bot = bot_map.get(bot_id)
        if isinstance(raw_bot, dict):
            if "bot" in raw_bot:
                entry["bot"] = bool(raw_bot["bot"])
            if "product" in raw_bot:
                entry["product"] = bool(raw_bot["product"])
        elif raw_bot is True:
            entry["bot"] = True
        if bot_id in prod_map and isinstance(prod_map[bot_id], bool):
            entry["product"] = prod_map[bot_id]
        if entry:
            merged[bot_id] = entry
    conn.execute(
        "INSERT OR REPLACE INTO registry_metadata(key, value) VALUES('repository-creation-grants', ?)",
        (json.dumps(merged, sort_keys=True, separators=(",", ":")),),
    )
    conn.execute("DELETE FROM registry_metadata WHERE key='product-repository-creation-grants'")


def _access_doc(raw):
    data = _json_obj(raw, {})
    doc = {}
    for level in ("see", "read", "write"):
        lv = data.get(level)
        if not isinstance(lv, dict) or lv.get("everyone"):
            doc[level] = {"everyone": True, "people": [], "teams": [], "bots": []}
        else:
            doc[level] = {
                "everyone": False,
                "people": [str(x).strip() for x in lv.get("people") or [] if str(x or "").strip()],
                "teams": [str(x).strip() for x in lv.get("teams") or [] if str(x or "").strip()],
                "bots": [str(x).strip() for x in lv.get("bots") or [] if str(x or "").strip()],
            }
    return doc


def _is_private_access(raw):
    if not raw:
        return False
    doc = _access_doc(raw)
    return not (doc["see"]["everyone"] or doc["read"]["everyone"] or doc["write"]["everyone"])


def _reparent_private_bot_reports(conn, tables, ts):
    if "bot_config" not in tables:
        return
    bc_cols = _columns(conn, "bot_config")
    if "access" not in bc_cols or "reports_to" not in bc_cols:
        return
    archived = set()
    if "bots" in tables:
        archived = {str(r[0]) for r in conn.execute("SELECT id FROM bots WHERE state='archived'")}
    rows = {
        str(r[0]): {"reports_to": r[1] or "", "owner_id": r[2] or "", "access": r[3]}
        for r in conn.execute("SELECT bot, reports_to, owner_id, access FROM bot_config")
    }
    private_bots = {bid for bid, info in rows.items() if _is_private_access(info["access"])}
    if not private_bots:
        return

    default_owner = ""
    if "registry_metadata" in tables:
        owner_row = conn.execute("SELECT value FROM registry_metadata WHERE key='owner'").fetchone()
        owner_email = str(_json_obj(owner_row[0], {}).get("email") or "").strip().lower() if owner_row else ""
        if owner_email and "humans" in tables:
            found = conn.execute("SELECT id FROM humans WHERE lower(email)=?", (owner_email,)).fetchone()
            if found:
                default_owner = str(found[0])
        if not default_owner:
            people_row = conn.execute("SELECT value FROM registry_metadata WHERE key='people'").fetchone()
            roster = _json_obj(people_row[0], {}) if people_row else {}
            default_owner = str(roster.get("default_user") or "").strip()

    def _norm_bot(ref):
        text = str(ref or "").strip()
        if text.startswith("bot:"):
            text = text[4:]
        return text if text and not text.startswith(("human:", "person:", "seat:")) else ""

    def _has_cycle_or_hits(start_bot, forbidden):
        seen_chain = set()
        node = start_bot
        while node:
            if node in forbidden or node in seen_chain:
                return True
            seen_chain.add(node)
            nxt = str((rows.get(node) or {}).get("reports_to") or "").strip()
            if not nxt or nxt.startswith(("human:", "person:")):
                return False
            node = nxt[4:] if nxt.startswith("bot:") else nxt
            if node not in rows:
                return False
        return False

    def _safe_parent(private_bot, for_bot=None):
        seen = {private_bot}
        forbidden = {b for b in (for_bot, private_bot) if b}
        cur = str((rows.get(private_bot) or {}).get("reports_to") or "").strip()
        while cur:
            if cur.startswith("human:"):
                return cur
            if cur.startswith("person:"):
                return "human:" + cur[7:]
            bot_ref = cur[4:] if cur.startswith("bot:") else cur
            if bot_ref in seen:
                break
            seen.add(bot_ref)
            if bot_ref not in rows:
                return cur
            if bot_ref not in private_bots and bot_ref not in archived and not _has_cycle_or_hits(bot_ref, forbidden):
                return bot_ref
            cur = str(rows[bot_ref]["reports_to"] or "").strip()
        owner_id = str((rows.get(private_bot) or {}).get("owner_id") or "").strip() or default_owner
        return ("human:" + owner_id) if owner_id else None

    for bid, info in rows.items():
        if bid in archived:
            continue
        parent_bot = _norm_bot(info["reports_to"])
        if parent_bot in private_bots:
            new_parent = _safe_parent(parent_bot, for_bot=bid)
            if new_parent == bid:
                new_parent = None
            rows[bid]["reports_to"] = new_parent or ""
            conn.execute(
                "UPDATE bot_config SET reports_to=?, revision=revision+1 WHERE bot=?",
                (new_parent, bid),
            )

    if "seats" in tables:
        all_seats = {
            str(sid): (str(rep or "").strip(), closed_at)
            for sid, rep, closed_at in conn.execute("SELECT id, reports_to, closed_at FROM seats").fetchall()
        }
        for sid, (rep, closed_at) in all_seats.items():
            if closed_at is not None:
                continue
            # Walk through closed intermediate seats, matching lifecycle.org_parent.
            cur, seen_seats = rep, {sid}
            while cur.startswith("seat:"):
                pid = cur[5:]
                parent_seat = all_seats.get(pid)
                if not parent_seat or pid in seen_seats or parent_seat[1] is None:
                    cur = ""
                    break
                seen_seats.add(pid)
                cur = parent_seat[0]
            parent_bot = _norm_bot(cur)
            if parent_bot in private_bots:
                new_parent = _safe_parent(parent_bot) or ""
                conn.execute("UPDATE seats SET reports_to=?, updated_at=? WHERE id=?", (new_parent, ts, sid))

    if "registry_metadata" in tables:
        people_row = conn.execute("SELECT value FROM registry_metadata WHERE key='people'").fetchone()
        if people_row:
            roster = _json_obj(people_row[0], {})
            changed = False
            for person in roster.get("people") or []:
                parent_bot = _norm_bot(person.get("reports_to"))
                if parent_bot in private_bots:
                    new_parent = _safe_parent(parent_bot) or ""
                    if new_parent.startswith("human:"):
                        new_parent = new_parent[6:]
                    if new_parent == person.get("id"):
                        new_parent = ""
                    person["reports_to"] = new_parent
                    changed = True
            for group in (roster.get("org_groups") or {}).values():
                if not isinstance(group, dict):
                    continue
                parent_bot = _norm_bot(group.get("reports_to"))
                if parent_bot in private_bots:
                    new_parent = _safe_parent(parent_bot) or ""
                    if new_parent.startswith("human:"):
                        new_parent = new_parent[6:]
                    group["reports_to"] = new_parent
                    changed = True
            if changed:
                conn.execute(
                    "UPDATE registry_metadata SET value=? WHERE key='people'",
                    (json.dumps(roster, separators=(",", ":")),),
                )


def _retire_bot_contact(conn, tables, ts):
    if "reach_settings" in tables:
        rs_cols = _columns(conn, "reach_settings")
        if "replies_only" not in rs_cols:
            conn.execute(
                "ALTER TABLE reach_settings ADD COLUMN replies_only INTEGER CHECK (replies_only IS NULL OR replies_only IN (0, 1))"
            )
        if "tasks_only" not in rs_cols:
            conn.execute(
                "ALTER TABLE reach_settings ADD COLUMN tasks_only INTEGER NOT NULL DEFAULT 0 CHECK (tasks_only IN (0, 1))"
            )
    if "bot_settings" not in tables:
        return
    bs_cols = _columns(conn, "bot_settings")
    has_col = "bot_contact" in bs_cols
    has_extra = "extra" in bs_cols
    if has_col or has_extra:
        select = (
            "SELECT bot_id, bot_contact, extra FROM bot_settings"
            if (has_col and has_extra)
            else (
                "SELECT bot_id, bot_contact, NULL FROM bot_settings"
                if has_col
                else "SELECT bot_id, NULL, extra FROM bot_settings"
            )
        )
        for bot_id, col_val, extra_raw in conn.execute(select).fetchall():
            extra = _json_obj(extra_raw, {}) if extra_raw else {}
            mode = str(col_val or extra.get("bot_contact") or "").strip().lower()
            if mode == "tasks" and "bot_config" in tables:
                bc = conn.execute("SELECT access FROM bot_config WHERE bot=?", (bot_id,)).fetchone()
                if bc is not None:
                    doc = _access_doc(bc[0])
                    if doc["read"]["everyone"]:
                        doc["read"] = {"everyone": False, "people": [], "teams": [], "bots": []}
                        conn.execute(
                            "UPDATE bot_config SET access=?, revision=revision+1 WHERE bot=?",
                            (json.dumps(doc, sort_keys=True, separators=(",", ":")), bot_id),
                        )
            if mode == "tasks" and "reach_settings" in tables:
                party = "bot:" + str(bot_id)
                existing = conn.execute("SELECT id FROM reach_settings WHERE party_id=?", (party,)).fetchone()
                if existing:
                    conn.execute(
                        "UPDATE reach_settings SET tasks_only=1, updated_at=?, updated_by_id='system:migration' WHERE party_id=?",
                        (ts, party),
                    )
                else:
                    conn.execute(
                        "INSERT INTO reach_settings(id, party_id, mode, chats_per_day, tasks_per_day, book, replies_only, "
                        "tasks_only, created_at, updated_at, updated_by_id) VALUES(?,?,NULL,NULL,NULL,NULL,NULL,1,?,?,?)",
                        (uuid.uuid4().hex, party, ts, ts, "system:migration"),
                    )
            elif mode == "replies" and "reach_settings" in tables:
                party = "bot:" + str(bot_id)
                existing = conn.execute("SELECT id FROM reach_settings WHERE party_id=?", (party,)).fetchone()
                if existing:
                    conn.execute(
                        "UPDATE reach_settings SET replies_only=1, updated_at=?, updated_by_id='system:migration' WHERE party_id=?",
                        (ts, party),
                    )
                else:
                    conn.execute(
                        "INSERT INTO reach_settings(id, party_id, mode, chats_per_day, tasks_per_day, book, replies_only, "
                        "tasks_only, created_at, updated_at, updated_by_id) VALUES(?,?,NULL,NULL,NULL,NULL,1,0,?,?,?)",
                        (uuid.uuid4().hex, party, ts, ts, "system:migration"),
                    )
            if has_extra and "bot_contact" in extra:
                extra.pop("bot_contact", None)
                conn.execute(
                    "UPDATE bot_settings SET extra=? WHERE bot_id=?",
                    (json.dumps(extra, separators=(",", ":")) if extra else "{}", bot_id),
                )
    if has_col:
        trig = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='trigger' AND name='changes_runner_bot_settings_update'"
        ).fetchone()
        if trig and trig[0]:
            updated_sql = trig[0].replace("OLD.bot_contact IS NOT NEW.bot_contact OR ", "")
            updated_sql = updated_sql.replace(" OR OLD.bot_contact IS NOT NEW.bot_contact", "")
            conn.execute("DROP TRIGGER IF EXISTS changes_runner_bot_settings_update")
            conn.execute(updated_sql)
        conn.execute("ALTER TABLE bot_settings DROP COLUMN bot_contact")


def _migrate_zero_blocks(conn, tables, ts):
    if "reach_lines" in tables:
        rl_cols = _columns(conn, "reach_lines")
        if "blocked" not in rl_cols:
            conn.execute(
                "ALTER TABLE reach_lines ADD COLUMN blocked INTEGER NOT NULL DEFAULT 0 CHECK (blocked IN (0, 1))"
            )
        if "task_blocked" not in rl_cols:
            conn.execute(
                "ALTER TABLE reach_lines ADD COLUMN task_blocked INTEGER NOT NULL DEFAULT 0 CHECK (task_blocked IN (0, 1))"
            )
        if "explicit_line" not in rl_cols:
            conn.execute(
                "ALTER TABLE reach_lines ADD COLUMN explicit_line INTEGER NOT NULL DEFAULT 1 CHECK (explicit_line IN (0, 1))"
            )
        conn.execute("UPDATE reach_lines SET blocked=1, per_day=NULL WHERE per_day=0")
        if "task_caps" in tables:
            zeros = conn.execute(
                "SELECT sender, receiver, updated_at, updated_by FROM task_caps WHERE per_day=0"
            ).fetchall()
            for sender, receiver, updated_at, updated_by in zeros:
                at = updated_at or ts
                by = updated_by or "system:migration"
                existing = conn.execute(
                    "SELECT id FROM reach_lines WHERE sender_id=? AND receiver_id=?", (sender, receiver)
                ).fetchone()
                if existing:
                    # Preserve any independently configured reach_lines row (including explicit unlimited lines).
                    conn.execute(
                        "UPDATE reach_lines SET task_blocked=1, updated_at=?, updated_by_id=? WHERE id=?",
                        (at, by, existing[0]),
                    )
                else:
                    conn.execute(
                        "INSERT INTO reach_lines(id, sender_id, receiver_id, per_day, blocked, task_blocked, "
                        "explicit_line, org_rule_id, created_at, updated_at, created_by_id, updated_by_id) "
                        "VALUES(?,?,?,NULL,0,1,0,NULL,?,?,?,?)",
                        (uuid.uuid4().hex, sender, receiver, at, at, by, by),
                    )
            if zeros:
                conn.execute("DELETE FROM task_caps WHERE per_day=0")


def _allow_page_access_requests(conn, tables):
    if "access_requests" not in tables:
        return
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='access_requests'").fetchone()
    cols = _columns(conn, "access_requests")
    if row and row[0] and "'page'" in row[0] and "grant_detail" in cols:
        return
    _rebuild_table(conn, "access_requests", ACCESS_REQUESTS_DDL)


def up(conn):
    tables = _tables(conn)
    ts = _now()
    _sunset_parent_id(conn, tables, ts)
    _merge_repo_creation_grants(conn, tables)
    # Retire bot_contact BEFORE Private-bot reparenting so any bot narrowed to Private by tasks migration
    # has its reports reparented in the same pass (idempotent on re-run).
    _retire_bot_contact(conn, tables, ts)
    _reparent_private_bot_reports(conn, tables, ts)
    _migrate_zero_blocks(conn, tables, ts)
    _allow_page_access_requests(conn, tables)
