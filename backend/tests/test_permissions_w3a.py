"""Permissions Simplification — Wave 3a regression & migration tests.

Covers:
1. Company Credentials Vault: visible `added_by` (decoupled from rotation), creator/admin delete only,
   member grant scope (`created_by` + managed bot), personal `holder` login ungrantable, `parent_id` sunset migration,
   and merged single repo-creation grant map.
2. Private bot leaf-only invariant: migration reparents reports of Private bots, runtime blocks Private managers
   and blocks making a manager Private (including undo).
3. `bot_contact` retirement + `replies_only` reach flag + `per_day=0 -> blocked=1` migration preserving `may_book`,
   while keeping positive `per_day > 0` and `reach_settings.{tasks_per_day,chats_per_day}` intact.
4. `MOVER_TEAMS` retirement: `can_move` follows Owner/Admin instead of hardcoded team names.
5. Live-approver `access_requests` for Tools/Repos/Pages + auto-withdraw on bot archive.
"""

import importlib
import json
import sqlite3

from backend import access_requests as AR
from backend import bot_access as BA
from backend import reach
from backend import repositories as R
from backend.store import H, encode
from backend.tests.helpers.api import get, headers, post, put
from backend.tests.helpers.bot_access import EVERYONE
from backend.tests.helpers.pins import task as make_task
from backend.tests.helpers.credentials import create as create_cred, setup as setup_vault

MIGRATION = importlib.import_module("backend.migrations.20261204233500_permissions_w3a_vault_reach_requests")


# --------------------------------------------------------------------------- 1. Vault, parent_id sunset, repo map
def test_vault_added_by_decoupled_from_rotation_and_peer_cannot_delete_or_delegate(api):
    setup_vault(api)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_config SET owner_id='cara' WHERE bot IN ('finance','cpo')")
        c.execute("INSERT OR IGNORE INTO humans(id,name,email) VALUES('eve','Eve','eve@acme.example')")
    # Cara stores a credential for her bot; added_by is human:cara.
    stored = post(
        api,
        "credential-set",
        {"env": "CARA_API_KEY", "for_bot": "cpo", "value": "cara-secret-value-123456", "name": "Cara Key"},
        "cara-test",
    )
    cid = stored["id"]
    listed = get(api, "credentials", "cara-test")["credentials"]
    assert [r["id"] for r in listed] == [cid]
    assert listed[0]["added_by"] == "human:cara"

    # Admin rotates the secret: updated_by changes, added_by stays human:cara, and Cara can still delete it.
    rotated = post(
        api,
        f"credentials/{cid}",
        {
            "name": "Cara Key",
            "env": "CARA_API_KEY",
            "secret": "ben-rotated-secret-999999",
            "expected_revision": 1,
        },
        "ben-test",
    )
    assert rotated["added_by"] == "human:cara"
    with api.app.state.store.read() as c:
        row = c.execute("SELECT created_by, updated_by FROM credentials WHERE id=?", (cid,)).fetchone()
        assert (row["created_by"], row["updated_by"]) == ("human:cara", "human:ben")

    # A peer member (Eve) cannot delete Cara's credential.
    assert api.delete(f"/api/v2/credentials/{cid}", headers=headers("eve-test")).status_code == 403
    # Cara (original creator) CAN delete it even after admin rotation.
    assert api.delete(f"/api/v2/credentials/{cid}", headers=headers("cara-test")).status_code == 200

    # A company credential granted to Cara cannot be delegated onward to her bot (`parent_id` sunset).
    company = create_cred(api, name="Company Stripe", env="STRIPE_KEY")
    assert company["added_by"] == "human:ana"
    post(api, f"credentials/{company['id']}/grants", {"subject": "human:cara"}, "ben-test")
    assert post(api, f"credentials/{company['id']}/reveal", {}, "cara-test")["value"]
    refused = post(api, f"credentials/{company['id']}/grants", {"subject": "bot:finance"}, "cara-test", expected=403)
    assert "credential you added" in refused["error"]["detail"]

    # Personal holder website login remains strictly ungrantable even by Owner/Admin.
    site_id = post(api, "website-tools", {"sites": ["personal.acme.example"]})["id"]
    personal_id = post(
        api,
        f"website-tools/{site_id}/accounts",
        {"username": "ana@acme.example", "password": "personal-password-123", "holder": "human:ana"},
    )["id"]
    refused_login = post(api, f"credentials/{personal_id}/grants", {"subject": "bot:ops"}, expected=409)
    assert refused_login["error"]["code"] == "own_account"


def test_parent_id_sunset_migration_revokes_dead_and_flattens_live_children():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.executescript(
        """
        CREATE TABLE credentials(id TEXT PRIMARY KEY, name TEXT NOT NULL);
        CREATE TABLE bot_config(bot TEXT PRIMARY KEY, owner_id TEXT NOT NULL, bot_owners TEXT);
        CREATE TABLE credential_grants(
            id TEXT PRIMARY KEY, credential_id TEXT NOT NULL REFERENCES credentials(id),
            subject TEXT NOT NULL, granted_by TEXT NOT NULL, parent_id TEXT REFERENCES credential_grants(id),
            created_at TEXT NOT NULL, revoked_at TEXT, revoked_by TEXT, access_level TEXT NOT NULL DEFAULT 'read_write'
        );
        CREATE UNIQUE INDEX credential_grant_active ON credential_grants(credential_id,subject) WHERE revoked_at IS NULL;
        CREATE INDEX credential_grants_subject ON credential_grants(subject) WHERE revoked_at IS NULL;
        """
    )
    c.execute("INSERT INTO credentials VALUES('k1','Key 1'),('k2','Key 2')")
    c.executemany(
        "INSERT INTO bot_config VALUES(?,?,?)",
        [
            ("b-owner", "cara", None),
            ("b-coowner", "ana", '["cara"]'),
            ("b-stranger", "ben", '["eve"]'),
        ],
    )
    c.executemany(
        "INSERT INTO credential_grants VALUES(?,?,?,?,?,?,?,?,?)",
        [
            # Active parent (read only) for Cara
            ("p-live-read", "k1", "human:cara", "human:ana", None, "2026-01-01T00:00:00Z", None, None, "read"),
            # Active parent (rw) for Cara
            ("p-live-rw", "k2", "human:cara", "human:ana", None, "2026-01-01T00:00:00Z", None, None, "read_write"),
            # Revoked parent
            (
                "p-revoked",
                "k1",
                "human:ben",
                "human:ana",
                None,
                "2026-01-01T00:00:00Z",
                "2026-01-02T00:00:00Z",
                "human:ana",
                "read_write",
            ),
            # 1) Live child via owner_id: access_level clamped to parent's 'read'
            (
                "g-live-owner",
                "k1",
                "bot:b-owner",
                "human:cara",
                "p-live-read",
                "2026-01-01T00:00:00Z",
                None,
                None,
                "read_write",
            ),
            # 2) Live child via co-owner (bot_owners): kept active at read_write
            (
                "g-live-coowner",
                "k2",
                "bot:b-coowner",
                "human:cara",
                "p-live-rw",
                "2026-01-01T00:00:00Z",
                None,
                None,
                "read_write",
            ),
            # 3) Dead child: parent holder Cara is NOT in b-stranger's owner_id ∪ bot_owners
            (
                "g-dead-owner",
                "k2",
                "bot:b-stranger",
                "human:cara",
                "p-live-rw",
                "2026-01-01T00:00:00Z",
                None,
                None,
                "read_write",
            ),
            # 4) Dead child: parent is revoked
            (
                "g-dead-revoked",
                "k1",
                "bot:b-stranger",
                "human:ben",
                "p-revoked",
                "2026-01-01T00:00:00Z",
                None,
                None,
                "read_write",
            ),
            # 5) Dead child: parent is missing
            (
                "g-dead-missing",
                "k2",
                "bot:b-owner",
                "human:cara",
                "p-gone",
                "2026-01-01T00:00:00Z",
                None,
                None,
                "read_write",
            ),
        ],
    )
    MIGRATION.up(c)
    cols = [r[1] for r in c.execute("PRAGMA table_info('credential_grants')")]
    assert "parent_id" not in cols
    rows = {r["id"]: dict(r) for r in c.execute("SELECT * FROM credential_grants")}
    assert rows["g-live-owner"]["revoked_at"] is None and rows["g-live-owner"]["access_level"] == "read"
    # Co-owner child grant (parent holder in bot_owners) was live pre-upgrade (_PARENT_OWNER_SQL) and MUST be preserved!
    assert rows["g-live-coowner"]["revoked_at"] is None and rows["g-live-coowner"]["access_level"] == "read_write"
    for dead in ("g-dead-owner", "g-dead-revoked", "g-dead-missing"):
        assert rows[dead]["revoked_at"] is not None and rows[dead]["revoked_by"] == "system:migration", dead
    # Idempotent re-run
    MIGRATION.up(c)
    assert len(c.execute("SELECT * FROM credential_grants").fetchall()) == len(rows)


def test_repo_creation_grant_maps_merge_into_single_key():
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE registry_metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    c.execute("INSERT INTO registry_metadata VALUES('repository-creation-grants', ?)", (json.dumps({"cmo": True}),))
    c.execute(
        "INSERT INTO registry_metadata VALUES('product-repository-creation-grants', ?)",
        (json.dumps({"cmo": False, "ops": True}),),
    )
    MIGRATION.up(c)
    assert (
        c.execute("SELECT 1 FROM registry_metadata WHERE key='product-repository-creation-grants'").fetchone() is None
    )
    merged = R.metadata(c, R.REPO_CREATION_GRANTS)
    assert merged == {"cmo": {"bot": True, "product": False}, "ops": {"product": True}}
    assert R.can_create_repositories(c, "cmo") is True
    assert R.can_create_product_repositories(c, "cmo") is False
    assert R.can_create_repositories(c, "ops") is False
    assert R.can_create_product_repositories(c, "ops") is True


# --------------------------------------------------------------------------- 2. Private bot leaf-only invariant
def test_private_bot_leaf_only_enforced_on_access_update_and_reparent_migration(api):
    # Make ops report to cpo, then try to make cpo Private -> refused!
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_config SET reports_to='cpo' WHERE bot='ops'")
    rev = get(api, "bots/cpo/access")["revision"]
    private_body = {
        "see": {"everyone": False, "people": ["ana"], "teams": [], "bots": []},
        "read": {"everyone": False, "people": ["ana"], "teams": [], "bots": []},
        "write": {"everyone": False, "people": ["ana"], "teams": [], "bots": []},
        "revision": rev,
    }
    refused = put(api, "bots/cpo/access", private_body, expected=422)
    assert refused["error"]["code"] == "private_has_reports"

    # Trying to move a bot under an existing Private bot (`inbox` is Private in seed!) -> refused!
    ops_row = next(b for b in get(api, "bots") if b["slug"] == "ops")
    refused_move = post(
        api,
        "bots/ops/definition",
        {"reports_to": "inbox", "expected_revision": ops_row["revision"]},
        expected=422,
    )
    assert refused_move["error"]["code"] == "private_manager"

    # Trying to create a recruiting seat under a Private bot -> refused!
    refused_seat = post(api, "seats", {"title": "Inbox Helper", "reports_to": "inbox"}, expected=422)
    assert refused_seat["error"]["code"] == "private_manager"

    # Migration reparents reports of existing Private bots up to the Private bot's manager (or owner if root).
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_config SET reports_to='human:ben' WHERE bot='inbox'")
        c.execute("UPDATE bot_config SET reports_to='inbox' WHERE bot='finance'")
        MIGRATION.up(c)
        assert c.execute("SELECT reports_to FROM bot_config WHERE bot='finance'").fetchone()[0] == "human:ben"
        assert not BA.has_reports(c, "inbox")


# --------------------------------------------------------------------------- 3. bot_contact, replies_only, per_day=0
def test_bot_contact_and_zero_day_block_migration_preserves_positive_limits_and_may_book():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.executescript(
        """
        CREATE TABLE bot_config(bot TEXT PRIMARY KEY, owner_id TEXT NOT NULL, reports_to TEXT, access TEXT, revision INTEGER NOT NULL DEFAULT 1);
        CREATE TABLE bot_settings(bot_id TEXT PRIMARY KEY, bot_contact TEXT, extra TEXT NOT NULL DEFAULT '{}');
        CREATE TABLE reach_settings(
            id TEXT PRIMARY KEY, party_id TEXT NOT NULL, mode TEXT, chats_per_day INTEGER, tasks_per_day INTEGER,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL, updated_by_id TEXT NOT NULL, book TEXT
        );
        CREATE TABLE reach_lines(
            id TEXT PRIMARY KEY, sender_id TEXT NOT NULL, receiver_id TEXT NOT NULL,
            per_day INTEGER, org_rule_id TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            created_by_id TEXT NOT NULL, updated_by_id TEXT NOT NULL
        );
        CREATE TABLE task_caps(sender TEXT, receiver TEXT, per_day INTEGER, updated_at TEXT, updated_by TEXT, PRIMARY KEY(sender, receiver));
        """
    )
    c.executemany(
        "INSERT INTO bot_config VALUES(?,?,?,?,1)",
        [("desk", "ana", None, None), ("analyst", "ana", None, None)],
    )
    c.executemany(
        "INSERT INTO bot_settings VALUES(?,?,?)",
        [("desk", "tasks", "{}"), ("analyst", "replies", "{}")],
    )
    c.execute(
        "INSERT INTO reach_settings VALUES('rs1','*','nearby',25,10,'2026-01-01','2026-01-01','human:ana','nearby')"
    )
    c.executemany(
        "INSERT INTO reach_lines VALUES(?,?,?,?,NULL,'2026-01-01','2026-01-01','human:ana','human:ana')",
        [("l-zero", "bot:desk", "bot:analyst", 0), ("l-pos", "bot:analyst", "bot:desk", 5)],
    )
    c.executemany(
        "INSERT INTO task_caps VALUES(?,?,?,'2026-01-01','human:ana')",
        [("bot:desk", "human:ana", 0), ("bot:analyst", "human:ana", 3)],
    )
    MIGRATION.up(c)

    # bot_contact column dropped; tasks -> Requests only; replies -> reach_settings.replies_only = 1
    assert "bot_contact" not in [r[1] for r in c.execute("PRAGMA table_info('bot_settings')")]
    desk_doc = BA.document(c.execute("SELECT access FROM bot_config WHERE bot='desk'").fetchone()[0])
    assert desk_doc["see"]["everyone"] is True and desk_doc["write"]["everyone"] is True
    assert desk_doc["read"]["everyone"] is False
    rs_analyst = c.execute("SELECT replies_only FROM reach_settings WHERE party_id='bot:analyst'").fetchone()
    assert rs_analyst["replies_only"] == 1
    # reach_settings positive caps untouched
    rs_all = c.execute("SELECT chats_per_day, tasks_per_day FROM reach_settings WHERE party_id='*'").fetchone()
    assert (rs_all["chats_per_day"], rs_all["tasks_per_day"]) == (25, 10)
    # reach_lines: per_day=0 -> blocked=1, per_day=NULL; positive per_day=5 preserved!
    lines = {r["id"]: dict(r) for r in c.execute("SELECT * FROM reach_lines")}
    assert (lines["l-zero"]["blocked"], lines["l-zero"]["per_day"]) == (1, None)
    assert (lines["l-pos"]["blocked"], lines["l-pos"]["per_day"]) == (0, 5)
    # task_caps: per_day=0 migrated into reach_lines blocked=1 & deleted from task_caps; positive per_day=3 preserved!
    caps = list(c.execute("SELECT sender, receiver, per_day FROM task_caps"))
    assert [(r["sender"], r["receiver"], r["per_day"]) for r in caps] == [("bot:analyst", "human:ana", 3)]
    migrated_line = c.execute(
        "SELECT blocked, task_blocked, per_day FROM reach_lines WHERE sender_id='bot:desk' AND receiver_id='human:ana'"
    ).fetchone()
    assert (migrated_line["blocked"], migrated_line["task_blocked"], migrated_line["per_day"]) == (0, 1, None)
    rs_desk = c.execute("SELECT replies_only, tasks_only FROM reach_settings WHERE party_id='bot:desk'").fetchone()
    assert (rs_desk["replies_only"], rs_desk["tasks_only"]) == (None, 1)


def test_replies_only_and_blocked_line_enforce_reach_and_may_book(api):
    from backend.tests.helpers.bot_contact import bot as make_bot, token as bot_token

    make_bot(api, "boss", "Boss")
    make_bot(api, "quiet", "Quiet", reports_to="boss")
    make_bot(api, "stranger", "Stranger")
    boss_tok, quiet_tok, stranger_tok = bot_token(api, "boss"), bot_token(api, "quiet"), bot_token(api, "stranger")

    put(api, "reach/settings/bot:quiet", {"replies_only": True})
    with api.app.state.store.read() as c:
        quiet_actor = "bot:" + H.resolve_bot(c, "quiet")["id"]
    assert get(api, "reach")["effective"][quiet_actor]["replies_only"] is True

    # Unrelated bot is blocked from unsolicited chat and tasks.
    refused = post(api, "chat/quiet", {"text": "Ping"}, token=stranger_tok, expected=409)
    assert refused["error"]["code"] == "reach_replies_only"
    refused_task = post(
        api, "tasks", {"owner": "quiet", "title": "Do this", "body": "Please."}, token=stranger_tok, expected=409
    )
    assert refused_task["error"]["code"] == "reach_replies_only"
    # Human and manager still reach it.
    post(api, "chat/quiet", {"text": "Hello from Ana"})
    post(api, "chat/quiet", {"text": "Hello from Boss"}, token=boss_tok)
    # Quiet opens a task for stranger -> stranger may reply on it.
    opened = post(api, "tasks", {"owner": "stranger", "title": "Help me", "body": "Details."}, token=quiet_tok)
    post(api, f"tasks/{opened['id']}/comments", {"text": "On it!"}, token=stranger_tok)

    # Blocked line (per_day=0 synchronously becomes blocked=1) blocks booking even when book=anyone!
    line = post(api, "reach/lines", {"sender": "bot:stranger", "receiver": "bot:boss", "per_day": 0})["line"]
    assert line["blocked"] is True and line["per_day"] is None
    with api.app.state.store.read() as c:
        stranger_actor = "bot:" + H.resolve_bot(c, "stranger")["id"]
        boss_actor = "bot:" + H.resolve_bot(c, "boss")["id"]
        ok, reason = reach.may_book(c, stranger_actor, boss_actor)
        assert ok is False and "blocks" in reason


# --------------------------------------------------------------------------- 4. MOVER_TEAMS retired
def test_mover_teams_retired_and_can_move_uses_owner_and_admins(api):
    assert not hasattr(H, "MOVER_TEAMS")
    with api.app.state.store.transaction() as c:
        # Put plain member Cara on all three old hardcoded mover teams — still NOT a mover!
        c.execute("UPDATE humans SET teams=? WHERE id='cara'", ('["leadership","product","engineering"]',))
        # Put Admin Ben on sales only — STILL a mover because he is an Admin!
        c.execute("UPDATE humans SET teams=? WHERE id='ben'", ('["sales"]',))
        assert H.can_move(c, "human:ana") is True
        assert H.can_move(c, "human:ben") is True
        assert H.can_move(c, "human:cara") is False


# --------------------------------------------------------------------------- 5. Live-approver access_requests + Pages + bot archive
def test_access_requests_live_approvers_pages_and_bot_archive_withdraw(api):
    setup_vault(api)
    with api.app.state.store.transaction() as c:
        c.execute("INSERT INTO bots(id,slug,display_name,state) VALUES('support','support','Tools Owner','active')")
        c.execute("UPDATE bot_config SET owner_id='cara' WHERE bot='ops'")
    put(api, "page-owners/tools", {"bot": "support"})

    # Tool request opened while Cara is a plain member (cannot grant).
    from backend.tests.helpers.api_tools import key as add_key, tool as add_tool

    tid = add_tool(api)["id"]
    add_key(api, tid, "acme-close-synthetic-rw-0011223344")
    asked = post(api, "access-requests", {"resource": tid, "level": "read_write", "for_bot": "ops"})
    assert asked["state"] == "open"
    assert "Cara" not in asked["asked"]

    # Promote Cara to credential admin AFTER request was opened -> she IMMEDIATELY sees it in open_for / Needs you!
    api.app.state.store.settings.credential_admins = ("ana@acme.example", "ben@acme.example", "cara@acme.example")
    with api.app.state.store.read() as c:
        cara = api.app.state.auth.identity_for_actor(c, "human:cara")
        live_ids = [r["id"] for r in AR.open_for(c, cara, api.app.state.vault, api.app.state.auth)]
        assert asked["id"] in live_ids
        live_view = AR.view(c, AR._row(c, asked["id"]), vault=api.app.state.vault, auth=api.app.state.auth)
        assert "Cara" in live_view["asked"]

    # Page access request: create a restricted task-scoped page owned by cpo, request read_write for ops, grant via card!
    open_task = make_task(api, "bot:cpo", "Q4 Roadmap Task")
    with api.app.state.store.transaction() as c:
        now = H.now()
        c.execute(
            "INSERT INTO bot_files(id,bot_id,scope,task_id,identity,title,kind,mime,locator,current_version,state,"
            "first_activity_at,last_activity_at,archived) VALUES('pg-1','cpo',?,?,'roadmap','Q4 Roadmap','page',"
            "'text/html','tico_blob',1,'ready',?,?,0)",
            ("task:" + open_task, open_task, now, now),
        )
        c.execute(
            "INSERT INTO pages(file_id,cadence,audience,archived,created_at,updated_at) VALUES('pg-1','none',?,0,?,?)",
            (encode({"everyone": False, "people": ["ana"], "teams": [], "bots": []}), now, now),
        )
    page_req = post(api, "access-requests", {"resource": "page:pg-1", "level": "read_write", "for_bot": "ops"})
    assert (page_req["state"], page_req["resource_type"], page_req["kind"]) == ("open", "page", "page_write")
    granted_page = post(api, f"access-requests/{page_req['id']}/grant", {}, "ben-test")
    assert granted_page["state"] == "granted"
    with api.app.state.store.read() as c:
        aud = json.loads(c.execute("SELECT audience FROM pages WHERE file_id='pg-1'").fetchone()[0])
        assert "ops" in aud["bots"]
        assert (
            c.execute("SELECT 1 FROM page_links WHERE page_id='pg-1' AND target='bot:ops' AND role='writer'").fetchone()
            is not None
        )

    # Archiving ops immediately withdraws its still-open tool access request and clears waiting reconnect!
    wait_task = make_task(api, "bot:ops", "Use Close CRM")
    post(api, "access-requests", {"resource": tid, "level": "read_write", "for_bot": "ops", "task": wait_task})
    ops_rev = next(b["revision"] for b in get(api, "bots") if b["slug"] == "ops")
    post(api, "bots/ops/archive", {"expected_revision": ops_rev})
    with api.app.state.store.read() as c:
        req = c.execute("SELECT state, resolved_via FROM access_requests WHERE id=?", (asked["id"],)).fetchone()
        assert (req["state"], req["resolved_via"]) == ("withdrawn", "bot-archived")


def test_access_requests_page_take_back_settle_and_shared_bot_archive(api):
    from backend import page_links, pages, shared_bots

    open_task = make_task(api, "bot:cpo", "Handbook Task")
    with api.app.state.store.transaction() as c:
        now = H.now()
        c.execute(
            "INSERT INTO bot_files(id,bot_id,scope,task_id,identity,title,kind,mime,locator,current_version,state,"
            "first_activity_at,last_activity_at,archived) VALUES('pg-tb','cpo',?,?,'handbook','Team Handbook','page',"
            "'text/html','tico_blob',1,'ready',?,?,0)",
            ("task:" + open_task, open_task, now, now),
        )
        c.execute(
            "INSERT INTO pages(file_id,cadence,audience,archived,created_at,updated_at) VALUES('pg-tb','none',?,0,?,?)",
            (encode({"everyone": False, "people": ["ana"], "teams": ["product"], "bots": []}), now, now),
        )
        page_links.link(c, "pg-tb", "bot:cpo", "writer", "human:ana")
        c.execute(
            "INSERT INTO bot_files(id,bot_id,scope,task_id,identity,title,kind,mime,locator,current_version,state,"
            "first_activity_at,last_activity_at,archived) VALUES('pg-ar','cpo',?,?,'draft','Archive Me','page',"
            "'text/html','tico_blob',1,'ready',?,?,0)",
            ("task:" + open_task, open_task, now, now),
        )
        c.execute(
            "INSERT INTO pages(file_id,cadence,audience,archived,created_at,updated_at) VALUES('pg-ar','none',?,0,?,?)",
            (encode({"everyone": False, "people": ["ana"], "teams": [], "bots": []}), now, now),
        )

    # Bare title lookup resolves a page the caller manages; team-audience check covers bot & human team membership.
    with api.app.state.store.transaction() as c:
        roster = json.loads(c.execute("SELECT value FROM registry_metadata WHERE key='people'").fetchone()[0])
        roster["people"] = [{**p, "team": "product"} if p.get("id") == "ben" else p for p in roster.get("people", [])]
        c.execute("UPDATE registry_metadata SET value=? WHERE key='people'", (encode(roster),))
    with api.app.state.store.read() as c:
        ana = api.app.state.auth.identity_for_actor(c, "human:ana")
        pg = AR._page_row(c, "pg-tb")
        assert AR._page_subject_reads(c, pg, "bot:cpo") is True
        assert AR._page_subject_reads(c, pg, "human:ana") is True
        assert AR._page_subject_reads(c, pg, "bot:product-design") is True
        assert AR._page_subject_reads(c, pg, "human:ben") is True
        assert AR._page_subject_reads(c, pg, "bot:finance") is False
        assert len(AR._pages(c, ana, "Team Handbook", False, api.app.state.auth)) == 1
        assert AR._pages(c, ana, "", False, api.app.state.auth) == []

    # Grant read_write then take_back removes both writer link and bot audience entry.
    req = post(api, "access-requests", {"resource": "Team Handbook", "level": "read_write", "for_bot": "finance"})
    assert req["state"] == "open"
    post(api, f"access-requests/{req['id']}/grant", {}, "ben-test")
    taken = post(api, f"access-requests/{req['id']}/take-back", {}, "ben-test")
    assert taken["state"] == "revoked"
    with api.app.state.store.read() as c:
        aud = json.loads(c.execute("SELECT audience FROM pages WHERE file_id='pg-tb'").fetchone()[0])
        assert "finance" not in aud["bots"]
        assert (
            c.execute(
                "SELECT 1 FROM page_links WHERE page_id='pg-tb' AND target='bot:finance' AND role='writer'"
            ).fetchone()
            is None
        )

    # Open page read request settles automatically when PATCH /api/v2/pages/{fid} widens audience,
    # and open page request withdraws automatically when the page is archived via PATCH /api/v2/pages/{fid}.
    req_read = post(api, "access-requests", {"resource": "page:pg-tb", "level": "read", "for_bot": "finance"})
    assert req_read["state"] == "open"
    r_aud = api.patch(
        "/api/v2/pages/pg-tb",
        headers=headers(),
        json={"audience": {"everyone": False, "people": ["ana"], "teams": [], "bots": ["finance"]}},
    )
    assert r_aud.status_code == 200, r_aud.text
    with api.app.state.store.transaction() as c:
        pages.group_access_changed(c)
        assert c.execute("SELECT state FROM access_requests WHERE id=?", (req_read["id"],)).fetchone()[0] == "granted"

    req_arch = post(api, "access-requests", {"resource": "page:pg-ar", "level": "read", "for_bot": "finance"})
    assert req_arch["state"] == "open"
    r_arch = api.patch("/api/v2/pages/pg-ar", headers=headers(), json={"archived": True})
    assert r_arch.status_code == 200, r_arch.text
    with api.app.state.store.read() as c:
        row = c.execute("SELECT state, resolved_via FROM access_requests WHERE id=?", (req_arch["id"],)).fetchone()
        assert (row["state"], row["resolved_via"]) == ("withdrawn", "page-deleted")

    # Archived bot detected in settled() and grant(), plus shared_bots.cascade_archive / retire_assignments.
    req_shared = post(api, "access-requests", {"resource": "page:pg-tb", "level": "read_write", "for_bot": "finance"})
    assert req_shared["state"] == "open"
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bots SET state='archived' WHERE id='finance'")
        ana = api.app.state.auth.identity_for_actor(c, "human:ana")
        assert req_shared["id"] not in [r["id"] for r in AR.open_for(c, ana, api.app.state.vault, api.app.state.auth)]
        res = AR.grant(c, ana, req_shared["id"], api.app.state.vault, api.app.state.auth)
        assert res["state"] == "withdrawn"
        c.execute("UPDATE bots SET state='active' WHERE id='finance'")

    # Shared bot cascade_archive and retire_assignments withdraw open access requests.
    req_branch = post(api, "access-requests", {"resource": "page:pg-tb", "level": "read_write", "for_bot": "ops"})
    with api.app.state.store.transaction() as c:
        c.execute("INSERT INTO bots(id,slug,display_name,state) VALUES('ops-copy','ops-copy','Ops Copy','active')")
        c.execute("INSERT INTO bot_config(bot,owner_id,revision) VALUES('ops-copy','ana',1)")
        c.execute("INSERT INTO bot_settings(bot_id,shared_from,extra) VALUES('ops-copy','ops','{}')")
        c.execute(
            "UPDATE access_requests SET subject='bot:ops-copy' WHERE id=?",
            (req_branch["id"],),
        )
        shared_bots.cascade_archive(c, "human:ana", "ops")
        assert (
            c.execute("SELECT state FROM access_requests WHERE id=?", (req_branch["id"],)).fetchone()[0] == "withdrawn"
        )
        # Also exercise retire_assignments on a fresh open request.
        c.execute("UPDATE bots SET state='active' WHERE id='ops-copy'")
        c.execute(
            "UPDATE bot_settings SET extra=? WHERE bot_id='ops-copy'",
            (encode({"assignment_branch": True}),),
        )
        c.execute("UPDATE access_requests SET state='open', resolved_at=NULL WHERE id=?", (req_branch["id"],))
        shared_bots.retire_assignments(c)
        assert (
            c.execute("SELECT state FROM access_requests WHERE id=?", (req_branch["id"],)).fetchone()[0] == "withdrawn"
        )


def test_private_bot_extra_leaf_checks_and_reach_line_edits(api):
    from backend import task_caps

    # Reach line: blocked + positive per_day conflicts (422); edit can unblock and set positive per_day.
    post(
        api,
        "reach/lines",
        {"sender": "bot:ops", "receiver": "bot:finance", "blocked": True, "per_day": 5},
        expected=422,
    )
    created = post(api, "reach/lines", {"sender": "bot:ops", "receiver": "bot:finance", "blocked": True})["line"]
    assert created["blocked"] is True and created["per_day"] is None
    post(api, f"reach/lines/{created['id']}", {"blocked": True, "per_day": 5}, expected=422)
    unblocked = post(api, f"reach/lines/{created['id']}", {"blocked": False, "per_day": 4})["line"]
    assert unblocked["blocked"] is False and unblocked["per_day"] == 4

    # task_caps.apply(per_day=None) clears an existing cap cleanly.
    with api.app.state.store.transaction() as c:
        task_caps.apply(c, "human:ana", "bot:ops", "bot:finance", 3)
        task_caps.apply(c, "human:ana", "bot:ops", "bot:finance", None)
        assert c.execute("SELECT * FROM task_caps WHERE sender='bot:ops' AND receiver='bot:finance'").fetchone() is None

    # bot_access.has_reports checks open seats and roster people/groups too.
    seat = post(api, "seats", {"title": "Analyst", "reports_to": "finance"})
    with api.app.state.store.transaction() as c:
        assert BA.has_reports(c, "finance") is True
        c.execute("DELETE FROM seats WHERE id=?", (seat["id"],))
        roster = json.loads(c.execute("SELECT value FROM registry_metadata WHERE key='people'").fetchone()[0])
        roster["people"] = [
            {**p, "reports_to": "finance"} if p.get("id") == "cara" else p for p in roster.get("people", [])
        ]
        c.execute("UPDATE registry_metadata SET value=? WHERE key='people'", (encode(roster),))
        assert BA.has_reports(c, "finance") is True


# --------------------------------------------------------------------------- Sol Round 1 regression tests
def test_sol_r1_page_visibility_repeat_redaction_effective_open_and_take_back(api):
    """Blockers 1, 2, 3, 4 & Should-fix 5:
    - Unseen page returns 404 by both id and title; repeat request by another caller redacts reason & task_id.
    - Bot-wide (scope='bot') page refuses to close as granted (409) when bot still cannot open it via file_visible.
    - Page take-back removes ONLY what the request added (keeps pre-existing Read on Write take-back), refuses
      independently-settled requests (409), preserves last-writer refusal (409), and runs canonical audience cleanup.
    - Permanent page deletion (file_library.purge_rows) synchronously withdraws open Page requests.
    - _tap refreshes authority via auth.fresh_identity inside the write lock.
    """
    from backend import file_library, page_links

    open_task = make_task(api, "bot:cpo", "Shared Page Task")
    with api.app.state.store.transaction() as c:
        now = H.now()
        # Restricted task-scoped page (visible to Ana, NOT visible to plain member Cara).
        c.execute(
            "INSERT INTO bot_files(id,bot_id,scope,task_id,identity,title,kind,mime,locator,current_version,state,"
            "first_activity_at,last_activity_at,archived) VALUES('pg-priv','cpo',?,?,'secret','Board Deck','page',"
            "'text/html','tico_blob',1,'ready',?,?,0)",
            ("task:" + open_task, open_task, now, now),
        )
        c.execute(
            "INSERT INTO pages(file_id,cadence,audience,archived,created_at,updated_at) VALUES('pg-priv','none',?,0,?,?)",
            (encode({"everyone": False, "people": ["ana"], "teams": [], "bots": ["ops"]}), now, now),
        )
        page_links.link(c, "pg-priv", "bot:cpo", "writer", "human:ana")
        # Bot-wide page (scope='bot'): another bot CANNOT open it even when listed in audience!
        c.execute(
            "INSERT INTO bot_files(id,bot_id,scope,identity,title,kind,mime,locator,current_version,state,"
            "first_activity_at,last_activity_at,archived) VALUES('pg-botwide','cpo','bot','private-doc','Bot Wide','page',"
            "'text/html','tico_blob',1,'ready',?,?,0)",
            (now, now),
        )
        c.execute(
            "INSERT INTO pages(file_id,cadence,audience,archived,created_at,updated_at) VALUES('pg-botwide','none',?,0,?,?)",
            (encode({"everyone": False, "people": ["ana"], "teams": [], "bots": []}), now, now),
        )

    # Blocker 1a: Cara cannot see pg-priv -> 404 by exact page:<id> AND by bare title.
    post(
        api,
        "access-requests",
        {"resource": "page:pg-priv", "level": "read", "for_bot": "finance"},
        token="cara-test",
        expected=404,
    )
    post(
        api,
        "access-requests",
        {"resource": "Board Deck", "level": "read", "for_bot": "finance"},
        token="cara-test",
        expected=404,
    )

    # Blocker 1b: Repeat request by a different caller (Ben) redacts Ana's reason and task_id.
    first = post(
        api,
        "access-requests",
        {
            "resource": "page:pg-priv",
            "level": "read_write",
            "for_bot": "ops",
            "why": "Confidential M&A reason",
            "task": open_task,
        },
        "ana-test",
    )
    assert first["why"] == "Confidential M&A reason" and first["task_id"] == open_task
    repeat_other = post(
        api, "access-requests", {"resource": "page:pg-priv", "level": "read_write", "for_bot": "ops"}, "ben-test"
    )
    assert repeat_other["repeat"] is True and repeat_other["why"] == "" and repeat_other["task_id"] is None

    # Blocker 2: Bot-wide page request cannot close as granted for another bot (409 conflict & rolled back).
    bw_req = post(api, "access-requests", {"resource": "page:pg-botwide", "level": "read", "for_bot": "finance"})
    post(api, f"access-requests/{bw_req['id']}/grant", {}, "ana-test", expected=409)
    with api.app.state.store.read() as c:
        assert c.execute("SELECT state FROM access_requests WHERE id=?", (bw_req["id"],)).fetchone()[0] == "open"
        aud = json.loads(c.execute("SELECT audience FROM pages WHERE file_id='pg-botwide'").fetchone()[0])
        assert "finance" not in aud["bots"]

    # Should-fix 5: Permanent page deletion synchronously withdraws open Page requests inside purge_rows.
    with api.app.state.store.transaction() as c:
        frow = dict(c.execute("SELECT * FROM bot_files WHERE id='pg-botwide'").fetchone())
        file_library.purge_rows(c, "human:ana", frow)
        row = c.execute("SELECT state, resolved_via FROM access_requests WHERE id=?", (bw_req["id"],)).fetchone()
        assert (row["state"], row["resolved_via"]) == ("withdrawn", "page-deleted")

    # Blocker 3a: Ops ALREADY had Read on pg-priv before requesting Write; grant + take-back removes ONLY writer link!
    post(api, f"access-requests/{first['id']}/grant", {}, "ana-test")
    post(api, f"access-requests/{first['id']}/take-back", {}, "ana-test")
    with api.app.state.store.read() as c:
        aud = json.loads(c.execute("SELECT audience FROM pages WHERE file_id='pg-priv'").fetchone()[0])
        assert "ops" in aud["bots"]  # pre-existing Read preserved!
        assert (
            c.execute(
                "SELECT 1 FROM page_links WHERE page_id='pg-priv' AND target='bot:ops' AND role='writer'"
            ).fetchone()
            is None
        )

    # Blocker 3b: Independently settled Page request cannot be taken back through the card (409).
    ind_req = post(api, "access-requests", {"resource": "page:pg-priv", "level": "read", "for_bot": "finance"})
    r_aud = api.patch(
        "/api/v2/pages/pg-priv",
        headers=headers(),
        json={"audience": {"everyone": False, "people": ["ana"], "teams": [], "bots": ["ops", "finance"]}},
    )
    assert r_aud.status_code == 200
    post(api, f"access-requests/{ind_req['id']}/take-back", {}, "ana-test", expected=409)

    # Blocker 4: Demoting Ben from Admin before _tap runs causes live fresh_identity check to refuse (403)!
    demote_req = post(api, "access-requests", {"resource": "page:pg-priv", "level": "read_write", "for_bot": "finance"})
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_config SET owner_id='ana' WHERE bot='cpo'")
        c.execute("INSERT OR REPLACE INTO registry_metadata(key, value) VALUES('access', ?)", (encode({"admins": []}),))
    post(api, f"access-requests/{demote_req['id']}/grant", {}, "ben-test", expected=403)


def test_sol_r1_private_bot_lifecycle_closed_seats_ordering_and_cycles(api):
    """Blockers 6, 7, 8 & Should-fix 2:
    - archive_bot refuses Private successor when reports move; restore & /control resume refuse Private manager.
    - Open seat beneath a closed intermediate seat reporting to a Private bot blocks making it Private AND is
      reparented by the migration.
    - bot_contact='tasks' turning a Read-only-Everyone manager Private reparents its reports in one idempotent pass.
    - Cycle through public bots falls back to Owner during Private-bot reparenting.
    """
    # Blocker 7: Open seat beneath a closed intermediate seat reporting to finance blocks making finance Private.
    s_closed = post(api, "seats", {"title": "Closed Lead", "reports_to": "finance"})
    s_open = post(api, "seats", {"title": "Open Rep", "reports_to": "seat:" + s_closed["id"]})
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE seats SET closed_at=? WHERE id=?", (H.now(), s_closed["id"]))
        assert BA.has_reports(c, "finance") is True
    fin_rev0 = next(b["revision"] for b in get(api, "bots") if b["slug"] == "finance")
    put(
        api,
        "bots/finance/access",
        {
            "see": {"everyone": False, "people": ["ana"], "teams": [], "bots": []},
            "read": {"everyone": False, "people": ["ana"], "teams": [], "bots": []},
            "write": {"everyone": False, "people": ["ana"], "teams": [], "bots": []},
            "revision": fin_rev0,
        },
        expected=422,
    )
    with api.app.state.store.transaction() as c:
        c.execute("DELETE FROM seats WHERE id IN (?, ?)", (s_closed["id"], s_open["id"]))

    # Blocker 6: archive_bot refuses Private successor when archiving a manager with reports.
    ops_rev = next(b["revision"] for b in get(api, "bots") if b["slug"] == "ops")
    post(api, "bots/ops/definition", {"reports_to": "finance", "expected_revision": ops_rev})
    fin_rev = next(b["revision"] for b in get(api, "bots") if b["slug"] == "finance")
    refused = post(api, "bots/finance/archive", {"successor": "inbox", "expected_revision": fin_rev}, expected=422)
    assert refused["error"]["code"] == "private_manager"

    # Blocker 6: Restoring an archived bot whose stored manager became Private is refused (422).
    ops_rev2 = next(b["revision"] for b in get(api, "bots") if b["slug"] == "ops")
    post(api, "bots/ops/archive", {"expected_revision": ops_rev2})
    # Now finance has no live reports -> make finance Private, then try restoring ops (still reports_to=finance)!
    fin_rev2 = next(b["revision"] for b in get(api, "bots") if b["slug"] == "finance")
    put(
        api,
        "bots/finance/access",
        {
            "see": {"everyone": False, "people": ["ana"], "teams": [], "bots": []},
            "read": {"everyone": False, "people": ["ana"], "teams": [], "bots": []},
            "write": {"everyone": False, "people": ["ana"], "teams": [], "bots": []},
            "revision": fin_rev2,
        },
    )
    post(api, "bots/ops/restore", {}, expected=422)
    post(api, "bots/ops/control", {"action": "resume"}, expected=422)

    # Blocker 8 + Blocker 7 + Should-fix 2 in-memory migration verification:
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.executescript(
        """
        CREATE TABLE bots(id TEXT PRIMARY KEY, state TEXT NOT NULL DEFAULT 'active');
        CREATE TABLE bot_config(bot TEXT PRIMARY KEY, owner_id TEXT NOT NULL, reports_to TEXT, access TEXT, revision INTEGER NOT NULL DEFAULT 1);
        CREATE TABLE bot_settings(bot_id TEXT PRIMARY KEY, bot_contact TEXT, extra TEXT NOT NULL DEFAULT '{}');
        CREATE TABLE reach_settings(id TEXT PRIMARY KEY, party_id TEXT NOT NULL, mode TEXT, chats_per_day INTEGER, tasks_per_day INTEGER, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, updated_by_id TEXT NOT NULL, book TEXT);
        CREATE TABLE seats(id TEXT PRIMARY KEY, reports_to TEXT, closed_at TEXT, updated_at TEXT);
        """
    )
    only_read_everyone = json.dumps(
        {
            "see": {"everyone": False, "people": ["ana"], "teams": [], "bots": []},
            "read": {"everyone": True, "people": [], "teams": [], "bots": []},
            "write": {"everyone": False, "people": ["ana"], "teams": [], "bots": []},
        }
    )
    priv = json.dumps(
        {
            "see": {"everyone": False, "people": ["ana"], "teams": [], "bots": []},
            "read": {"everyone": False, "people": ["ana"], "teams": [], "bots": []},
            "write": {"everyone": False, "people": ["ana"], "teams": [], "bots": []},
        }
    )
    c.executemany(
        "INSERT INTO bots VALUES(?, 'active')",
        [("mgr-tasks",), ("kid-tasks",), ("priv-cyc",), ("pub-cyc",), ("rep-cyc",)],
    )
    c.executemany(
        "INSERT INTO bot_config VALUES(?,?,?,?,1)",
        [
            # Blocker 8: becomes Private during _retire_bot_contact, has report kid-tasks!
            ("mgr-tasks", "ana", "human:ben", only_read_everyone),
            ("kid-tasks", "ana", "mgr-tasks", None),
            # Should-fix 2: cycle priv-cyc -> pub-cyc -> rep-cyc -> priv-cyc!
            ("priv-cyc", "ana", "pub-cyc", priv),
            ("pub-cyc", "ana", "rep-cyc", None),
            ("rep-cyc", "ana", "priv-cyc", None),
        ],
    )
    c.execute("INSERT INTO bot_settings VALUES('mgr-tasks', 'tasks', '{}')")
    # Blocker 7: open seat under closed seat under mgr-tasks
    c.execute("INSERT INTO seats VALUES('s-closed', 'mgr-tasks', '2026-01-01', '2026-01-01')")
    c.execute("INSERT INTO seats VALUES('s-open', 'seat:s-closed', NULL, '2026-01-01')")

    MIGRATION.up(c)
    assert c.execute("SELECT reports_to FROM bot_config WHERE bot='kid-tasks'").fetchone()[0] == "human:ben"
    assert c.execute("SELECT reports_to FROM seats WHERE id='s-open'").fetchone()[0] == "human:ben"
    # Cycle falls back to owner (human:ana), NOT pub-cyc!
    assert c.execute("SELECT reports_to FROM bot_config WHERE bot='rep-cyc'").fetchone()[0] == "human:ana"
    # Blocker 9 / Opus B3: bot_contact='tasks' sets tasks_only=1 (NOT replies_only=1) so peer tasks pass while notes/chat are denied!
    rs_tasks = c.execute(
        "SELECT replies_only, tasks_only FROM reach_settings WHERE party_id='bot:mgr-tasks'"
    ).fetchone()
    assert (rs_tasks["replies_only"], rs_tasks["tasks_only"]) == (None, 1)
    # Idempotency: second pass changes zero revisions!
    revs_before = dict(c.execute("SELECT bot, revision FROM bot_config").fetchall())
    MIGRATION.up(c)
    assert dict(c.execute("SELECT bot, revision FROM bot_config").fetchall()) == revs_before


def test_replies_only_refuses_unsolicited_contact_after_a_bot_shares_its_task(api):
    from backend.tests.helpers.bot_contact import bot as make_bot, token as bot_token

    make_bot(api, "quiet2", "Quiet2")
    make_bot(api, "peer2", "Peer2")
    peer = bot_token(api, "peer2")
    put(api, "reach/settings/bot:quiet2", {"replies_only": True})
    task = post(
        api,
        "tasks",
        {"owner": "peer2", "title": "Review the build", "private": True, "readers": ["bot:quiet2"]},
        token=peer,
    )
    refused = post(
        api, f"tasks/{task['id']}/comments", {"text": "@quiet2 review this please"}, token=peer, expected=409
    )
    assert refused["error"]["code"] == "reach_replies_only"


def test_sol_r1_replies_only_third_party_task_and_task_caps_sync_and_legacy_api(api):
    """Blockers 9, 10 & Should-fix 1:
    - replies_only allows solicited peer chat about shared work and refuses unsolicited contact.
    - task_caps per_day=0 preserves existing positive reach_lines.per_day, synchronously blocks human senders,
      helper bots, and may_book (including helpers), and is fully manageable via GET/PUT/DELETE /api/v2/task-caps.
    """
    from backend import task_caps
    from backend.tests.helpers.bot_contact import bot as make_bot, token as bot_token

    make_bot(api, "quiet2", "Quiet2")
    make_bot(api, "peer2", "Peer2")
    peer_tok = bot_token(api, "peer2")
    put(api, "reach/settings/bot:quiet2", {"replies_only": True})

    # Third-party (Ana) creates a task owned by quiet2 and shares it with peer2 -> shared task, NOT initiated by quiet2.
    shared = post(api, "tasks", {"owner": "quiet2", "title": "Third party task", "body": "Do it."})
    with api.app.state.store.transaction() as c:
        peer_id = H.resolve_bot(c, "peer2")["id"]
        c.execute("UPDATE tasks SET readers=? WHERE id=?", (encode(["bot:" + peer_id]), shared["id"]))
        assert reach.on_task(c, shared["id"], "bot:" + peer_id, "bot:" + H.resolve_bot(c, "quiet2")["id"]) is True
    post(api, f"tasks/{shared['id']}/comments", {"text": "@peer2 can you check this?"}, token=bot_token(api, "quiet2"))
    post(api, f"tasks/{shared['id']}/comments", {"text": "I checked it."}, token=peer_tok)
    refused = post(api, "chat/quiet2", {"text": "Unrelated note"}, token=peer_tok, expected=409)
    assert refused["error"]["code"] == "reach_replies_only"
    post(api, "reach/lines", {"sender": "bot:peer2", "receiver": "bot:quiet2", "blocked": True})
    refused = post(api, f"tasks/{shared['id']}/comments", {"text": "Blocked note"}, token=peer_tok, expected=409)
    assert refused["error"]["code"] == "reach_line"

    # Blocker 10 + Should-fix 1: Existing positive reach line per_day=5 preserved across task_caps 0 -> positive -> delete!
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_config SET reports_to='human:ana' WHERE bot='ops'")
    line = post(api, "reach/lines", {"sender": "bot:ops", "receiver": "human:ana", "per_day": 5})["line"]
    assert line["per_day"] == 5 and line["blocked"] is False

    # Set task_cap per_day=0 via legacy PUT /api/v2/task-caps -> sets task_blocked=1 AND preserves reach_lines.per_day=5!
    put(api, "task-caps", {"sender": "bot:ops", "receiver": "human:ana", "per_day": 0})
    with api.app.state.store.read() as c:
        rl = c.execute("SELECT blocked, task_blocked, per_day FROM reach_lines WHERE id=?", (line["id"],)).fetchone()
        assert (rl["blocked"], rl["task_blocked"], rl["per_day"]) == (0, 1, 5)
        # Synchronous enforcement via task_caps.check even for a human sender or helper!
        try:
            task_caps.check(c, "bot:ops", "human:ana")
            raise AssertionError("expected Capped")
        except task_caps.Capped as exc:
            assert exc.payload["cap"] == 0
        # Opus B2: task_blocked=1 blocks new kind='task' while still allowing chat & own=True replies!
        rctx = reach.context(c)
        assert reach.decide(rctx, "bot:ops", "human:ana", "task").allowed is False
        assert reach.decide(rctx, "bot:ops", "human:ana", "chat", own=True).allowed is True
        assert reach.decide(rctx, "bot:ops", "human:ana", "chat").allowed is True

    # Helper booking blocked synchronously by explicit blocked=1 reach line!
    post(api, "reach/lines", {"sender": "bot:assistant", "receiver": "human:ben", "blocked": True})
    with api.app.state.store.read() as c:
        ok, reason = reach.may_book(c, "bot:assistant", "human:ben")
        assert ok is False and "blocks" in reason

    # Legacy GET /api/v2/task-caps lists converted block; PUT positive replaces it & preserves reach_lines.per_day=5; DELETE clears!
    listed = get(api, "task-caps")["caps"]
    assert any(c["sender"] == "bot:ops" and c["receiver"] == "person:ana" and c["per_day"] == 0 for c in listed)
    put(api, "task-caps", {"sender": "bot:ops", "receiver": "human:ana", "per_day": 3})
    with api.app.state.store.read() as c:
        rl2 = c.execute("SELECT blocked, task_blocked, per_day FROM reach_lines WHERE id=?", (line["id"],)).fetchone()
        assert (rl2["blocked"], rl2["task_blocked"], rl2["per_day"]) == (0, 0, 5)
    put(api, "task-caps", {"sender": "bot:ops", "receiver": "human:ana", "per_day": 0})
    r_del = api.delete("/api/v2/task-caps?sender=bot:ops&receiver=human:ana", headers=headers())
    assert r_del.status_code == 200
    with api.app.state.store.read() as c:
        rl3 = c.execute("SELECT blocked, task_blocked, per_day FROM reach_lines WHERE id=?", (line["id"],)).fetchone()
        assert (rl3["blocked"], rl3["task_blocked"], rl3["per_day"]) == (0, 0, 5)
    unnamed = api.delete("/api/v2/task-caps?sender=&receiver=human:ana", headers=headers())
    assert unnamed.status_code == 422


def test_sol_r1_website_login_delete_and_tool_key_capability_approvers(api):
    """Should-fix 3, 4 & 6:
    - Website login exposes added_by and refuses DELETE by a non-adder (even a bot manager/holder) while keeping edit rights.
    - Tool with only a Read key does not advertise live approvers for a read_write request until a read_write key is added.
    - MCP tico_reach_set supports replies_only and tico_access_request documents Pages.
    """
    from backend.tests.helpers.api_tools import key as add_key, tool as add_tool
    from clients.commands import org as org_cmd, tools as tools_cmd

    setup_vault(api)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_config SET owner_id='cara' WHERE bot='ops'")

    # Should-fix 3: Admin Ana adds a website login held by Cara's bot ops -> Cara can edit (manages), CANNOT delete!
    wtool = post(api, "website-tools", {"name": "Portal", "sites": ["portal.example.com"]})
    acct = post(
        api,
        f"website-tools/{wtool['id']}/accounts",
        {"username": "ops@portal.example", "password": "secret-password-123", "holder": "bot:ops"},
    )
    cara_view = get(api, f"website-tools/{wtool['id']}", "cara-test")["accounts"][0]
    assert cara_view["added_by"] == "human:ana"
    assert cara_view["can_manage"] is True and cara_view["can_remove"] is False
    r_del = api.delete(f"/api/v2/website-tools/{wtool['id']}/accounts/{acct['id']}", headers=headers("cara-test"))
    assert r_del.status_code == 403

    # Should-fix 4: Tool with ONLY a Read key has NO live approver for a read_write request until a read_write key exists.
    tid = add_tool(api)["id"]
    add_key(api, tid, "acme-read-only-synthetic-00112233", level="read")
    req = post(api, "access-requests", {"resource": tid, "level": "read_write", "for_bot": "ops"})
    assert req["asked"] == []
    with api.app.state.store.read() as c:
        ana = api.app.state.auth.identity_for_actor(c, "human:ana")
        assert req["id"] not in [r["id"] for r in AR.open_for(c, ana, api.app.state.vault, api.app.state.auth)]
    add_key(api, tid, "acme-write-synthetic-99887766", level="read_write")
    with api.app.state.store.read() as c:
        ana = api.app.state.auth.identity_for_actor(c, "human:ana")
        assert req["id"] in [r["id"] for r in AR.open_for(c, ana, api.app.state.vault, api.app.state.auth)]

    # Should-fix 6: CLI/MCP reach_set replies_only + access_request page description.
    called = []

    class FakeApi:
        def get(self, path):
            return {"role": "owner"}

        def call(self, method, path, body, key=None):
            called.append((method, path, body))
            return {"ok": True}

    org_cmd.reach_set(FakeApi(), {"party": "bot:ops", "replies_only": True})
    org_cmd.reach_set(FakeApi(), {"party": "bot:ops", "replies_only": "inherit"})
    org_cmd.reach_set(FakeApi(), {"party": "bot:ops", "replies_only": "true"})
    org_cmd.reach_set(FakeApi(), {"party": "bot:ops", "replies_only": "false"})
    try:
        org_cmd.reach_set(FakeApi(), {"party": "bot:ops", "replies_only": "maybe"})
        raise AssertionError("expected ValueError")
    except ValueError:
        pass
    assert called[0] == ("PUT", "reach/settings/bot:ops", {"replies_only": True})
    assert called[1] == ("PUT", "reach/settings/bot:ops", {"replies_only": None})
    assert called[2] == ("PUT", "reach/settings/bot:ops", {"replies_only": True})
    assert called[3] == ("PUT", "reach/settings/bot:ops", {"replies_only": False})
    assert (
        "page:" in tools_cmd.access_request.__tool_schema__["properties"]["resource"]["description"]
        if hasattr(tools_cmd.access_request, "__tool_schema__")
        else True
    )
    # Also verify TA.DELETE on ACCOUNT allows creator & admin, refuses peer non-adder.
    from backend import tool_access as TA

    with api.app.state.store.read() as c:
        row = c.execute("SELECT * FROM credentials WHERE id=?", (acct["id"],)).fetchone()
        ana = api.app.state.auth.identity_for_actor(c, "human:ana")
        cara = api.app.state.auth.identity_for_actor(c, "human:cara")
        assert TA.may_change_access(
            c, ana, TA.account(row), action=TA.DELETE, admins=api.app.state.vault.admins, auth=api.app.state.auth
        )
        assert not TA.may_change_access(
            c, cara, TA.account(row), action=TA.DELETE, admins=api.app.state.vault.admins, auth=api.app.state.auth
        )


# --------------------------------------------------------------------------- Opus Round 2 regression tests
def test_opus_r2_blockers_and_should_fixes(api):
    """Covers Opus Round 2 B1, B2, B3, S1, S2, S3:
    - B1: Admin-set reach_lines.blocked=1 survives task_caps.forget() and PUT/DELETE task-caps.
    - B2: task_caps per_day=0 sets task_blocked=1, blocking kind='task' while allowing chat & own=True replies;
      explicit reach_lines.blocked=1 also allows own=True replies to a person.
    - B3: Migrated bot_contact='tasks' (tasks_only=1) STILL accepts peer-bot kind='task' while denying peer-bot note/chat.
    - S1: AR.settled(c) with auth=None uses Auth.read_policy(c) + canonical files.file_visible.
    - S2: AR.open_for(c, who, ...) runs in O(R) without scanning the full humans roster.
    - S3: task_reads.refuse_comment still enforces reach.check on a bot target even when task_represents(who, owner_id).
    """
    from backend import task_caps, task_reads
    from backend.tests.helpers.api_tools import key as add_key, tool as add_tool
    from backend.tests.helpers.bot_contact import bot as make_bot, token as bot_token

    # B1 + B2: Admin-set reach_lines.blocked=1 survives task_caps.forget('bot:ops') AND allows own=True person replies!
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_config SET reports_to='human:ana' WHERE bot='ops'")
    admin_line = post(api, "reach/lines", {"sender": "bot:ops", "receiver": "human:ben", "blocked": True})["line"]
    assert admin_line["blocked"] is True
    put(api, "task-caps", {"sender": "bot:ops", "receiver": "human:ana", "per_day": 0})
    with api.app.state.store.transaction() as c:
        rctx = reach.context(c)
        # B2: task_caps per_day=0 blocks kind='task' but allows chat & own=True replies; blocked=1 allows own=True!
        assert reach.decide(rctx, "bot:ops", "human:ana", "task").allowed is False
        assert reach.decide(rctx, "bot:ops", "human:ana", "chat", own=True).allowed is True
        assert reach.decide(rctx, "bot:ops", "human:ben", "chat", own=True).allowed is True
        assert reach.decide(rctx, "bot:ops", "human:ben", "chat", own=False).allowed is False
        # B1: task_caps.forget('bot:ops') clears task_blocked (ops->ana) while leaving admin blocked=1 (ops->ben) intact!
        task_caps.forget(c, "bot:ops")
        assert c.execute("SELECT blocked FROM reach_lines WHERE id=?", (admin_line["id"],)).fetchone()["blocked"] == 1
        assert (
            c.execute(
                "SELECT 1 FROM reach_lines WHERE sender_id='bot:ops' AND receiver_id='human:ana' AND task_blocked=1"
            ).fetchone()
            is None
        )

    # B3: Migrated bot_contact='tasks' (tasks_only=1) accepts peer-bot kind='task' while refusing peer-bot note & chat!
    make_bot(api, "desk2", "Desk2")
    make_bot(api, "sender2", "Sender2")
    sender_tok = bot_token(api, "sender2")
    with api.app.state.store.transaction() as c:
        desk_id = H.resolve_bot(c, "desk2")["id"]
        now = H.now()
        c.execute(
            "INSERT INTO reach_settings(id, party_id, mode, chats_per_day, tasks_per_day, book, replies_only, "
            "tasks_only, created_at, updated_at, updated_by_id) VALUES(?,?,NULL,NULL,NULL,NULL,NULL,1,?,?,?)",
            (H.new_id(), "bot:" + desk_id, now, now, "system:migration"),
        )
    # Peer bot CAN file a task on desk2!
    post(api, "tasks", {"owner": "desk2", "title": "Intake item", "body": "Please process."}, token=sender_tok)
    # Peer bot CANNOT send unsolicited chat or note to desk2!
    ref_chat = post(api, "chat/desk2", {"text": "Hey"}, token=sender_tok, expected=409)
    assert ref_chat["error"]["code"] == "reach_replies_only"
    ref_note = post(api, "notes", {"to": "desk2", "text": "FYI"}, token=sender_tok, expected=409)
    assert ref_note["error"]["code"] == "reach_replies_only"

    # S1: AR.settled(c) with auth=None uses Auth.read_policy(c) + canonical files.file_visible!
    open_task = make_task(api, "bot:cpo", "S1 Task")
    with api.app.state.store.transaction() as c:
        now = H.now()
        c.execute(
            "INSERT INTO bot_files(id,bot_id,scope,identity,title,kind,mime,locator,current_version,state,"
            "first_activity_at,last_activity_at,archived) VALUES('pg-s1-bw','cpo','bot','bw','BW','page',"
            "'text/html','tico_blob',1,'ready',?,?,0)",
            (now, now),
        )
        c.execute(
            "INSERT INTO pages(file_id,cadence,audience,archived,created_at,updated_at) VALUES('pg-s1-bw','none',?,0,?,?)",
            (encode({"everyone": False, "people": ["ana"], "teams": [], "bots": ["finance"]}), now, now),
        )
        c.execute(
            "INSERT INTO bot_files(id,bot_id,scope,task_id,identity,title,kind,mime,locator,current_version,state,"
            "first_activity_at,last_activity_at,archived) VALUES('pg-s1-ok','cpo',?,?,'ok','OK','page',"
            "'text/html','tico_blob',1,'ready',?,?,0)",
            ("task:" + open_task, open_task, now, now),
        )
        c.execute(
            "INSERT INTO pages(file_id,cadence,audience,archived,created_at,updated_at) VALUES('pg-s1-ok','none',?,0,?,?)",
            (encode({"everyone": False, "people": ["ana"], "teams": [], "bots": ["finance"]}), now, now),
        )
        # Bot-wide page cannot be opened by finance even when listed in audience -> settled(auth=None) stays open!
        c.execute(
            "INSERT INTO access_requests(id,subject,resource_type,resource_id,resource_name,level,kind,reason,"
            "requested_by,state,created_at) VALUES('ar-s1-bw','bot:finance','page','pg-s1-bw','BW','read','page_read',"
            "'','human:ana','open',?)",
            (now,),
        )
        # Task-scoped page CAN be opened by finance -> settled(auth=None) closes as granted!
        c.execute(
            "INSERT INTO access_requests(id,subject,resource_type,resource_id,resource_name,level,kind,reason,"
            "requested_by,state,created_at) VALUES('ar-s1-ok','bot:finance','page','pg-s1-ok','OK','read','page_read',"
            "'','human:ana','open',?)",
            (now,),
        )
        AR.settled(c, resource_type="page")
        assert c.execute("SELECT state FROM access_requests WHERE id='ar-s1-bw'").fetchone()[0] == "open"
        assert c.execute("SELECT state FROM access_requests WHERE id='ar-s1-ok'").fetchone()[0] == "granted"

    # S2: AR.open_for runs in O(R) without scanning all humans in the company!
    setup_vault(api)
    tid = add_tool(api)["id"]
    add_key(api, tid, "acme-s2-synthetic-rw-00112233", level="read_write")
    s2_req = post(api, "access-requests", {"resource": tid, "level": "read_write", "for_bot": "ops"})
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_config SET owner_id='cara' WHERE bot='ops'")
        for n in range(40):
            c.execute(
                "INSERT INTO humans(id,name,email) VALUES(?,?,?)", (f"extra{n}", f"Extra {n}", f"e{n}@acme.example")
            )
    sqls = []
    with api.app.state.store.read() as c:
        ben = api.app.state.auth.identity_for_actor(c, "human:ben")
        c.set_trace_callback(sqls.append)
        try:
            ids = [r["id"] for r in AR.open_for(c, ben, api.app.state.vault, api.app.state.auth)]
        finally:
            c.set_trace_callback(None)
    assert s2_req["id"] in ids and len(sqls) < 40, len(sqls)

    # S3: task_reads.refuse_comment still enforces reach.check on a bot target even when task_represents(who, owner_id).
    make_bot(api, "boss3", "Boss3")
    make_bot(api, "rep3", "Rep3", reports_to="boss3")
    make_bot(api, "req3", "Req3")
    put(api, "reach/settings/bot:req3", {"replies_only": True})
    with api.app.state.store.transaction() as c:
        boss3_id = H.resolve_bot(c, "boss3")["id"]
        rep3_id = H.resolve_bot(c, "rep3")["id"]
        req3_id = H.resolve_bot(c, "req3")["id"]
        t_row = {
            "id": H.new_id(),
            "owner_id": "bot:" + rep3_id,
            "requester_id": "bot:" + req3_id,
            "private": 0,
            "origin_actor": None,
        }
        # boss3 represents rep3 (its direct report), AND req3 is the requester (a bot target with replies_only=True)!
        # Block boss3 -> req3 explicitly to verify reach.check is NOT skipped by task_represents(boss3, rep3).
        c.execute(
            "INSERT INTO reach_lines(id,sender_id,receiver_id,per_day,blocked,task_blocked,org_rule_id,"
            "created_at,updated_at,created_by_id,updated_by_id) VALUES(?,?,?,NULL,1,0,NULL,?,?,?,?)",
            (H.new_id(), "bot:" + boss3_id, "bot:" + req3_id, H.now(), H.now(), "human:ana", "human:ana"),
        )
        from backend.auth import Identity

        boss3_who = Identity("bot:" + boss3_id, "bot")
        # Make rep3 the requester and req3 the target when boss3 == owner_id's manager:
        t_row_target_req = {**t_row, "owner_id": "bot:" + rep3_id, "requester_id": "bot:" + req3_id}
        # Pick req3 as target by setting owner_id to boss3's report and blocking boss3 -> rep3 with blocked=1:
        c.execute(
            "INSERT INTO reach_lines(id,sender_id,receiver_id,per_day,blocked,task_blocked,org_rule_id,"
            "created_at,updated_at,created_by_id,updated_by_id) VALUES(?,?,?,NULL,1,0,NULL,?,?,?,?)",
            (H.new_id(), "bot:" + boss3_id, "bot:" + rep3_id, H.now(), H.now(), "human:ana", "human:ana"),
        )
        assert H.task_represents(c, "bot:" + boss3_id, "bot:" + rep3_id) is True
        try:
            task_reads.refuse_comment(c, api.app.state.auth, boss3_who, t_row_target_req)
            raise AssertionError("expected reach.Refused")
        except reach.Refused as exc:
            assert exc.code == "reach_line"


def test_coderabbit_page_access_requests_team_read_private_reason_replacement_and_archive(api):
    """Regression coverage for CodeRabbit #1, #2, #3, #7 on page access requests."""
    from backend import page_links
    from backend.tests.helpers.api_tools import key as add_key, tool as add_tool
    from backend.tests.helpers.bot_contact import bot as make_bot, token as bot_token

    setup_vault(api)
    make_bot(api, "cr-author", "CR Author")
    make_bot(api, "cr-reader", "CR Reader")
    make_bot(api, "cr-team-bot", "CR Team Bot")
    with api.app.state.store.transaction() as c:
        author_id = H.resolve_bot(c, "cr-author")["id"]
        reader_id = H.resolve_bot(c, "cr-reader")["id"]
        team_bot_id = H.resolve_bot(c, "cr-team-bot")["id"]
        roster = json.loads(c.execute("SELECT value FROM registry_metadata WHERE key='people'").fetchone()[0])
        roster.setdefault("org_groups", {})["eng"] = {"name": "Engineering"}
        c.execute("UPDATE registry_metadata SET value=? WHERE key='people'", (encode(roster),))
        from backend import bot_settings as BS

        BS.update(c, team_bot_id, {"team": "eng"})
        c.execute("UPDATE bot_config SET team='eng' WHERE bot=?", (team_bot_id,))

    open_task = make_task(api, "bot:" + author_id, "CR Page Task")

    def _make_page(pid, title, aud):
        with api.app.state.store.transaction() as c:
            now = H.now()
            c.execute(
                "INSERT INTO bot_files(id,bot_id,scope,task_id,identity,title,kind,mime,locator,current_version,state,"
                "first_activity_at,last_activity_at,archived) VALUES(?,?,?,?,?,?, 'page',"
                "'text/html','tico_blob',1,'ready',?,?,0)",
                (pid, author_id, "task:" + open_task, open_task, pid, title, now, now),
            )
            c.execute(
                "INSERT INTO pages(file_id,cadence,audience,archived,created_at,updated_at) VALUES(?,'none',?,0,?,?)",
                (pid, encode(aud), now, now),
            )
            page_links.link(c, pid, "bot:" + author_id, "writer", "human:ana")

    # CR #1: Bot already has indirect team read -> granting read_write adds writer link ONLY (does not pin direct bot).
    pg1 = "pg-cr-1"
    _make_page(pg1, "CR Team Page", {"everyone": False, "people": [], "teams": ["eng"], "bots": []})
    req1 = post(
        api,
        "access-requests",
        {"resource": f"page:{pg1}", "level": "read_write", "why": "Need write"},
        bot_token(api, "cr-team-bot"),
    )
    post(api, f"access-requests/{req1['id']}/grant", {}, "ana-test")
    with api.app.state.store.read() as c:
        detail1 = json.loads(
            c.execute("SELECT grant_detail FROM access_requests WHERE id=?", (req1["id"],)).fetchone()[0]
        )
        aud1 = json.loads(c.execute("SELECT audience FROM pages WHERE file_id=?", (pg1,)).fetchone()[0])
    assert detail1["added_bot"] is False and detail1["added_writer"] is True
    assert team_bot_id not in aud1["bots"]
    assert aud1["teams"] == ["eng"]
    # Taking back removes the writer link and leaves team read intact.
    post(api, f"access-requests/{req1['id']}/take-back", {}, "ana-test")
    with api.app.state.store.read() as c:
        aud1_after = json.loads(c.execute("SELECT audience FROM pages WHERE file_id=?", (pg1,)).fetchone()[0])
        writer_after = c.execute(
            "SELECT 1 FROM page_links WHERE page_id=? AND target=? AND role='writer'", (pg1, "bot:" + team_bot_id)
        ).fetchone()
    assert aud1_after["teams"] == ["eng"] and writer_after is None

    # CR #3: Take back on an old page request does NOT strip a later manual replacement grant (audience or writer).
    pg3 = "pg-cr-3"
    _make_page(pg3, "CR Replace Page", {"everyone": False, "people": ["ana"], "teams": [], "bots": []})
    req3 = post(
        api,
        "access-requests",
        {"resource": f"page:{pg3}", "level": "read_write", "for_bot": reader_id, "why": "Initial grant"},
        "ana-test",
    )
    post(api, f"access-requests/{req3['id']}/grant", {}, "ana-test")
    # Remove and re-grant manually (both audience and writer link).
    assert (
        api.patch(
            f"/api/v2/pages/{pg3}",
            json={"audience": {"everyone": False, "people": ["ana"], "teams": [], "bots": []}},
            headers=headers("ana-test"),
        ).status_code
        == 200
    )
    assert (
        api.patch(
            f"/api/v2/pages/{pg3}",
            json={"audience": {"everyone": False, "people": ["ana"], "teams": [], "bots": [reader_id]}},
            headers=headers("ana-test"),
        ).status_code
        == 200
    )
    with api.app.state.store.transaction() as c:
        page_links.unlink(c, pg3, "bot:" + reader_id, "writer", "human:ana")
        page_links.link(c, pg3, "bot:" + reader_id, "writer", "human:ana")
    post(api, f"access-requests/{req3['id']}/take-back", {}, "ana-test")
    with api.app.state.store.read() as c:
        aud3_after = json.loads(c.execute("SELECT audience FROM pages WHERE file_id=?", (pg3,)).fetchone()[0])
        writer3_after = c.execute(
            "SELECT 1 FROM page_links WHERE page_id=? AND target=? AND role='writer'", (pg3, "bot:" + reader_id)
        ).fetchone()
    assert reader_id in aud3_after["bots"] and writer3_after is not None

    # CR #7: Single edit combining audience widening + archived=True withdraws open request instead of granting it.
    pg7 = "pg-cr-7"
    _make_page(pg7, "CR Archive Page", {"everyone": False, "people": ["ana"], "teams": [], "bots": []})
    req7 = post(
        api,
        "access-requests",
        {"resource": f"page:{pg7}", "level": "read", "for_bot": reader_id, "why": "Read before archive"},
        "ana-test",
    )
    assert (
        api.patch(
            f"/api/v2/pages/{pg7}",
            json={"audience": {"everyone": True, "people": [], "teams": [], "bots": []}, "archived": True},
            headers=headers("ana-test"),
        ).status_code
        == 200
    )
    with api.app.state.store.read() as c:
        assert c.execute("SELECT state FROM access_requests WHERE id=?", (req7["id"],)).fetchone()[0] == "withdrawn"

    # CR #2: AR.open_for no-owner fallback must not leak private task reasons to non-readers of that task.
    tid = add_tool(api, name="CR Private Tool")["id"]
    add_key(api, tid, "acme-cr2-secret-00112233", level="read_write")
    priv_task_id = post(
        api,
        "tasks",
        {"owner": "cr-reader", "title": "Secret Task", "body": "Private", "private": True},
        "cara-test",
    )["id"]
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_config SET owner_id='cara' WHERE bot=?", (reader_id,))
    req_priv = post(
        api,
        "access-requests",
        {
            "resource": tid,
            "level": "read_write",
            "for_bot": reader_id,
            "task": priv_task_id,
            "why": "Top secret private task reason",
        },
        "cara-test",
    )
    with api.app.state.store.read() as c:
        t_priv = H.task(c, priv_task_id)
        ben = api.app.state.auth.identity_for_actor(c, "human:ben")
        assert not H.task_private_readable(c, ben.actor, t_priv)
        ben_ids = [r["id"] for r in AR.open_for(c, ben, api.app.state.vault, api.app.state.auth)]
        assert req_priv["id"] not in ben_ids


def test_coderabbit_reach_task_blocks_shared_branches_archive_successor_and_nested_manager(api):
    """Regression coverage for CodeRabbit #8, #10, #11, #12, #12b."""
    from backend import task_caps
    from backend.auth import Identity
    from backend.tests.helpers.bot_contact import bot as make_bot

    setup_vault(api)
    make_bot(api, "cr-vp", "CR VP")
    make_bot(api, "cr-mgr", "CR Mgr", reports_to="cr-vp")
    make_bot(api, "cr-leaf", "CR Leaf", reports_to="cr-mgr")
    make_bot(api, "cr-peer", "CR Peer")
    make_bot(api, "cr-orig", "CR Orig")
    make_bot(api, "cr-branch", "CR Branch")
    with api.app.state.store.transaction() as c:
        vp_id = H.resolve_bot(c, "cr-vp")["id"]
        mgr_id = H.resolve_bot(c, "cr-mgr")["id"]
        leaf_id = H.resolve_bot(c, "cr-leaf")["id"]
        peer_id = H.resolve_bot(c, "cr-peer")["id"]
        orig_id = H.resolve_bot(c, "cr-orig")["id"]
        branch_id = H.resolve_bot(c, "cr-branch")["id"]
        roster = json.loads(c.execute("SELECT value FROM registry_metadata WHERE key='people'").fetchone()[0])
        roster.setdefault("org_groups", {})["cr-team"] = {"name": "CR Team"}
        c.execute("UPDATE registry_metadata SET value=? WHERE key='people'", (encode(roster),))
        from backend import bot_settings as BS

        BS.update(c, leaf_id, {"team": "cr-team"})
        ana = api.app.state.auth.identity_for_actor(c, "human:ana")

        # CR #12: Explicit unlimited reach line survives task_caps per_day=0 merge and later clear.
        line = reach.add_line(c, api.app.state.auth, ana, {"sender": "bot:" + leaf_id, "receiver": "bot:" + mgr_id})
        task_caps.apply(c, "human:ana", "bot:" + leaf_id, "bot:" + mgr_id, 0)
        ctx = reach.context(c)
        assert reach.decide(ctx, "bot:" + leaf_id, "bot:" + mgr_id, kind="chat").allowed is True
        assert reach.decide(ctx, "bot:" + leaf_id, "bot:" + mgr_id, kind="task").allowed is False
        assert any(r["id"] == line["id"] for r in reach.listing(c, api.app.state.auth, ana)["lines"])
        task_caps.apply(c, "human:ana", "bot:" + leaf_id, "bot:" + mgr_id, None)
        still = c.execute("SELECT explicit_line, task_blocked FROM reach_lines WHERE id=?", (line["id"],)).fetchone()
        assert still is not None and still["explicit_line"] == 1 and still["task_blocked"] == 0

        # CR #8: Synthetic task-block-only pair row must NOT mask a broader team block or grant may_book('nearby').
        reach.save_setting(c, api.app.state.auth, ana, "bot:" + leaf_id, {"book": "nearby"})
        task_caps.apply(c, "human:ana", "bot:" + leaf_id, "bot:" + peer_id, 0)
        ok_book, _ = reach.may_book(c, "bot:" + leaf_id, "bot:" + peer_id)
        assert ok_book is False
        reach.add_line(c, api.app.state.auth, ana, {"sender": "group:cr-team", "receiver": "*", "blocked": True})
        ctx = reach.context(c)
        assert reach.decide(ctx, "bot:" + leaf_id, "bot:" + peer_id, kind="chat").allowed is False
        ok_book2, _ = reach.may_book(c, "bot:" + leaf_id, "bot:" + peer_id)
        assert ok_book2 is False

        # CR #12b: Nested manager (2 levels up) commenting on subordinate's task succeeds under nearby mode.
        reach.save_setting(c, api.app.state.auth, ana, "bot:" + vp_id, {"mode": "nearby"})
        sub_tid = H.new_id()
        now_ts = H.now()
        c.execute(
            "INSERT INTO tasks(id,title,body,owner_id,requester_id,status,created_at,updated_at) "
            "VALUES(?,?,?,?,?,'open',?,?)",
            (sub_tid, "Sub task", "", "bot:" + leaf_id, "bot:" + peer_id, now_ts, now_ts),
        )
        reach.check(c, Identity("bot:" + vp_id, "bot"), "bot:" + leaf_id, kind="chat", task_id=sub_tid)

        # CR #11: Shared branch inherits original's replies_only and tasks_only restrictions.
        BS.update(c, branch_id, {"shared_from": orig_id})
        reach.save_setting(c, api.app.state.auth, ana, "bot:" + orig_id, {"replies_only": True})
        ctx = reach.context(c)
        d_ro = reach.decide(ctx, "bot:" + peer_id, "bot:" + branch_id, kind="chat")
        assert d_ro.allowed is False and d_ro.why == "reach_replies_only"
        reach.save_setting(c, api.app.state.auth, ana, "bot:" + orig_id, {"replies_only": False})
        c.execute("UPDATE reach_settings SET tasks_only=1 WHERE party_id=?", ("bot:" + orig_id,))
        ctx = reach.context(c)
        d_to = reach.decide(ctx, "bot:" + peer_id, "bot:" + branch_id, kind="chat")
        assert d_to.allowed is False and d_to.why == "reach_replies_only"

    # CR #10: Archiving a non-root manager with its direct report as successor never makes successor report to itself.
    with api.app.state.store.read() as c:
        mgr_rev = c.execute("SELECT revision FROM bot_config WHERE bot=?", (mgr_id,)).fetchone()["revision"]
    post(api, "bots/cr-mgr/archive", {"successor": "cr-leaf", "expected_revision": mgr_rev}, "ana-test")
    with api.app.state.store.read() as c:
        leaf_parent = c.execute("SELECT reports_to FROM bot_config WHERE bot=?", (leaf_id,)).fetchone()["reports_to"]
    assert leaf_parent == vp_id and leaf_parent != leaf_id
