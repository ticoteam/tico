"""Permissions Wave 1a-3: SQL-first visibility, surgical acl_epoch, No Privacy Sanctuary (Guards S1-S4/S11),
active coworker/group visibility, unified Meetings visibility, and cross-surface parity (REST == SQL == SSE == Needs-you).
"""

import asyncio
import importlib
import json
import sqlite3
from types import SimpleNamespace

import pytest
from starlette.responses import JSONResponse

from backend import auth as AuthMod
from backend import events as E
from backend import (
    live_privacy,
    media,
    needs_cache,
    rooms,
    shared_reads,
    sql as hubsql,
    teammate_access as TA,
    threads,
    visibility,
)
from backend.auth import Identity
from backend.store import H, encode
from backend.tests.helpers.api import get, headers, post
from backend.tests.helpers.bot_access import bot as make_bot


def _setup_org(api):
    """Build a multi-level company org chart:
    - ana (owner, top)
    - ben (admin, reports_to ana)
    - mgr (non-admin manager, reports_to ana)
    - cara (IC, reports_to mgr)
    - eve (peer IC, reports_to ana)
    - departed (offboarded hidden=1, formerly reports_to mgr)
    """
    store = api.app.state.store
    with store.transaction() as c:
        people = [
            {"id": "ana", "name": "Ana", "email": "ana@acme.example", "reports_to": "", "hidden": False},
            {"id": "ben", "name": "Ben", "email": "ben@acme.example", "reports_to": "ana", "hidden": False},
            {
                "id": "mgr",
                "name": "Morgan",
                "email": "mgr@acme.example",
                "reports_to": "ana",
                "team": "eng",
                "hidden": False,
            },
            {
                "id": "cara",
                "name": "Cara",
                "email": "cara@acme.example",
                "reports_to": "mgr",
                "team": "eng",
                "hidden": False,
            },
            {"id": "eve", "name": "Eve", "email": "eve@acme.example", "reports_to": "ana", "hidden": False},
            {
                "id": "departed",
                "name": "Dana",
                "email": "departed@acme.example",
                "reports_to": "mgr",
                "hidden": True,
            },
        ]
        roster = {
            "people": people,
            "org_groups": {
                "eng": {"id": "eng", "name": "Engineering", "reports_to": "ana", "parent": "", "lead": "person:mgr"},
            },
        }
        c.execute("INSERT OR REPLACE INTO registry_metadata VALUES('people',?)", (encode(roster),))
        H.sync_registry(c, {}, {"people": people})
        c.execute(
            "INSERT OR REPLACE INTO registry_metadata VALUES('access',?)",
            (encode({"admins": ["ben@acme.example"], "allowed": [], "allowed_domains": []}),),
        )
        c.execute("UPDATE humans SET teams=? WHERE id IN ('mgr','cara')", (json.dumps(["eng"]),))

    # Register live browser sessions (direct_human=True) AND non-browser identities (direct_human=False)
    ids = store.settings.test_identities
    ids["ana-browser"] = Identity("human:ana", "owner", "ana@acme.example", via_proxy=True, direct_human=True)
    ids["ben-browser"] = Identity("human:ben", "human", "ben@acme.example", via_proxy=True, direct_human=True)
    ids["mgr-browser"] = Identity("human:mgr", "human", "mgr@acme.example", via_proxy=True, direct_human=True)
    ids["cara-browser"] = Identity("human:cara", "human", "cara@acme.example", via_proxy=True, direct_human=True)
    ids["eve-browser"] = Identity("human:eve", "human", "eve@acme.example", via_proxy=True, direct_human=True)
    ids["ana-token"] = Identity("human:ana", "owner", "ana@acme.example", via_token=True, direct_human=False)
    ids["mgr-token"] = Identity("human:mgr", "human", "mgr@acme.example", via_token=True, direct_human=False)
    ids["ben-token"] = Identity("human:ben", "human", "ben@acme.example", via_token=True, direct_human=False)
    ids["mgr-assistant"] = Identity("human:mgr", "human", "mgr@acme.example", via="assistant", via_token=True)
    ids["support-app"] = Identity("human:tico-support", "human", "", support="app", direct_human=False)
    ids["support-full"] = Identity("human:tico-support", "owner", "", support="full", direct_human=False)


def _sql_ids(api, table, token):
    r = api.post("/api/v2/sql", json={"sql": f"SELECT id FROM {table}"}, headers=headers(token))
    assert r.status_code == 200, r.text
    return {row[0] for row in r.json()["rows"]}


# ----------------------------------------------------------------------------- 1. Surgical acl_epoch
def test_acl_epoch_triggers_and_cache_invalidation(api):
    _setup_org(api)
    store = api.app.state.store
    with store.read() as c:
        e0 = visibility.acl_epoch(c)
    assert isinstance(e0, int) and e0 >= 0

    # Mutating a task's privacy/readers bumps acl_epoch.
    with store.transaction() as c:
        task = H.task_create(c, "human:cara", "Private work", "secret", "human:cara", private=True)
        c.execute("UPDATE tasks SET readers=? WHERE id=?", (json.dumps(["human:eve"]), task["id"]))
    with store.read() as c:
        e1 = visibility.acl_epoch(c)
    assert e1 > e0

    # Mutating thread_members bumps acl_epoch.
    with store.transaction() as c:
        room = H.open_conversation(c, "human:cara", ["human:cara"], kind="chat", scope="direct")
        c.execute("UPDATE conversations SET audience='members' WHERE id=?", (room["id"],))
        c.execute(
            "INSERT INTO thread_members(id,thread_id,actor,role,added_by,created_at,updated_at) "
            "VALUES(?,?,?,'member',?,?,?)",
            (H.new_id(), room["id"], "human:eve", "human:cara", H.now(), H.now()),
        )
    with store.read() as c:
        e2 = visibility.acl_epoch(c)
    assert e2 > e1

    # Mutating personal_tainted bumps acl_epoch.
    with store.transaction() as c:
        visibility.taint_conversation(c, room["id"], actor="human:cara", source="personal_mail")
    with store.read() as c:
        e3 = visibility.acl_epoch(c)
    assert e3 > e2

    # SharedReads stamps acl_epoch so an ACL change immediately misses the old slot.
    sr = shared_reads.of(store)
    calls = {"n": 0}

    async def run_shared():
        req = SimpleNamespace(
            method="GET",
            url=SimpleNamespace(path="/api/v2/tasks"),
            scope={"query_string": b""},
            headers={},
            path_params={},
            state=SimpleNamespace(identity=store.settings.test_identities["mgr-browser"]),
        )

        async def compute():
            calls["n"] += 1
            return JSONResponse({"n": calls["n"]})

        shared_reads.clock = lambda: 100.0
        r1 = await shared_reads.answer(store, req, "/api/v2/tasks", compute)
        assert r1.status_code == 200 and calls["n"] == 1
        # Bump acl_epoch via an ACL change: next request within the same second MUST compute fresh!
        with store.transaction() as c:
            c.execute("UPDATE tasks SET private=0 WHERE id=?", (task["id"],))
        r2 = await shared_reads.answer(store, req, "/api/v2/tasks", compute)
        assert r2.status_code == 200 and calls["n"] == 2

    orig_clock = shared_reads.clock
    try:
        asyncio.run(run_shared())
    finally:
        shared_reads.clock = orig_clock
        sr._slots.clear()

    # NeedsCache stores acl_epoch via BeginCacheBuild.
    nc = needs_cache.NeedsCache()
    nc.keep("viewer-1", "v1", [], None, needs_cache.begin(), acl_epoch=e3)
    built = nc.get("viewer-1", "v1")
    assert built is not None and built.acl_epoch == e3


# ----------------------------------------------------------------------------- 2. Guard S4: direct_human=True browser-only
def test_guard_s4_direct_human_stamped_only_for_live_browser_sessions(api, tmp_path):
    _setup_org(api)
    auth = api.app.state.auth
    store = api.app.state.store

    # 1. Local browser cookie -> direct_human=True
    secret = "s" * 48
    tok_file = tmp_path / "local-token"
    tok_file.write_text(secret)
    tok_file.chmod(0o600)
    store.settings.local_owner_token_file = tok_file
    cookie_who = auth.authenticate({"cookie": f"{auth.local_cookie()}={secret}"}, "/api/v2/tasks", "GET")
    assert cookie_who.direct_human is True and visibility.is_direct_human(cookie_who)

    # 2. Local bearer token (non-cookie) -> direct_human=False
    bearer_who = auth.authenticate({"authorization": f"Bearer {secret}"}, "/api/v2/tasks", "GET")
    assert bearer_who.direct_human is False and not visibility.is_direct_human(bearer_who)

    # 3. Personal API token (tico_pt_*) -> direct_human=False
    pt_raw = "tico_pt_" + "a" * 40
    with store.transaction() as c:
        c.execute(
            "INSERT INTO human_tokens(id,human,label,token_hash,created_by,created_at) VALUES(?,?,?,?,?,?)",
            (H.new_id(), "mgr", "cli", AuthMod.digest(pt_raw), "human:mgr", H.now()),
        )
    pt_who = auth.authenticate({"authorization": f"Bearer {pt_raw}"}, "/api/v2/tasks", "GET")
    assert pt_who.via_token is True and pt_who.direct_human is False and not visibility.is_direct_human(pt_who)

    # 4. Proxy browser session -> direct_human=True
    orig_proxy = auth.proxy
    try:
        auth.proxy = SimpleNamespace(name="test", sessions=False, email=lambda _h: "mgr@acme.example")
        proxy_who = auth.authenticate({}, "/api/v2/tasks", "GET")
        assert proxy_who.via_proxy is True and proxy_who.direct_human is True and visibility.is_direct_human(proxy_who)
    finally:
        auth.proxy = orig_proxy

    # 5. identity_for_actor, run_viewer, owner_identity, _viewer_for -> NEVER direct_human=True
    with store.read() as c:
        assert auth.identity_for_actor(c, "human:ana").direct_human is False
        assert auth.identity_for_actor(c, "human:mgr").direct_human is False
        assert auth.owner_identity(c).direct_human is False
        assert TA._viewer_for(c, "human:ana").direct_human is False

    # 6. Support ("app" and "full"), bots, delegated assistant -> NEVER direct_human
    make_bot(api, "s4-bot")
    bot_tok = post(api, "bots/s4-bot/agent-credential", {}, token="ana-browser")["token"]
    bot_who = auth.authenticate({"authorization": f"Bearer {bot_tok}"}, "/api/v2/tasks", "GET")
    assert bot_who.role == "bot" and bot_who.direct_human is False and not visibility.is_direct_human(bot_who)
    for key in ("support-app", "support-full", "mgr-assistant", "mgr-token", "ana-token"):
        assert not visibility.is_direct_human(store.settings.test_identities[key]), key

    # Even if someone manually sets direct_human=True alongside via/via_token/support, is_direct_human rejects it.
    spoofed_token = Identity("human:ana", "owner", "ana@acme.example", via_token=True, direct_human=True)
    spoofed_support = Identity("human:ana", "owner", "ana@acme.example", support="full", direct_human=True)
    spoofed_via = Identity("human:ana", "owner", "ana@acme.example", via="assistant", direct_human=True)
    assert not visibility.is_direct_human(spoofed_token)
    assert not visibility.is_direct_human(spoofed_support)
    assert not visibility.is_direct_human(spoofed_via)


# ----------------------------------------------------------------------------- 3. Guard S1: sticky personal-integration taint & pre-cutover migration
def test_guard_s1_pre_cutover_assistant_chats_marked_tainted_by_migration():
    """A pre-cutover Assistant conversation existing before the migration is marked personal_tainted=1."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE conversations (
            id TEXT PRIMARY KEY,
            kind TEXT,
            subject TEXT,
            task_id TEXT,
            participants TEXT,
            created_at TEXT,
            last_message_at TEXT,
            closed_at TEXT,
            scope TEXT,
            owner_id TEXT,
            room_key TEXT,
            audience TEXT,
            audience_group_id TEXT,
            parent_id TEXT,
            parent_message_id TEXT,
            root_id TEXT,
            deleted_at TEXT
        );
        INSERT INTO conversations(id, kind, scope, owner_id, room_key, audience, created_at)
        VALUES ('pre-assist', 'chat', 'personal', 'human:cara', 'assistant', 'personal', '2026-01-01T00:00:00Z');
        INSERT INTO conversations(id, kind, scope, owner_id, room_key, audience, parent_id, root_id, created_at)
        VALUES ('pre-sub', 'chat', 'personal', NULL, NULL, 'personal', 'pre-assist', 'pre-assist', '2026-01-02T00:00:00Z');
        INSERT INTO conversations(id, kind, scope, owner_id, room_key, audience, created_at)
        VALUES ('pre-dm', 'chat', 'personal', 'human:cara', NULL, 'personal', '2026-01-03T00:00:00Z');
        """
    )
    mig = importlib.import_module("backend.migrations.20261204220000_acl_epoch_and_personal_taint")
    mig.up(conn)
    rows = {r["id"]: r["personal_tainted"] for r in conn.execute("SELECT id, personal_tainted FROM conversations")}
    assert rows["pre-assist"] == 1
    assert rows["pre-sub"] == 1
    assert rows["pre-dm"] == 0
    assert conn.execute("SELECT value FROM acl_epoch WHERE id=1").fetchone()[0] == 0


def test_guard_s1_sticky_taint_on_personal_mail_calendar_granola_not_shared_mail(api):
    _setup_org(api)
    store = api.app.state.store
    # Create post-cutover Assistant room for Cara + a live Assistant attempt in that room.
    with store.transaction() as c:
        room = H.open_conversation(
            c,
            "human:cara",
            ["human:cara", "bot:assistant"],
            kind="chat",
            subject="Assistant",
            scope=rooms.PERSONAL,
            owner_actor="human:cara",
            room_key=rooms.ASSISTANT_ROOM,
        )
        c.execute("UPDATE conversations SET audience='personal' WHERE id=?", (room["id"],))
        msg = H._write_message(
            c, "human:cara", "bot:assistant", "Check my mail", room, "say", {"assistant": True}, None, None
        )
        job_row = c.execute("SELECT id FROM jobs WHERE message_id=?", (msg["id"],)).fetchone()
        if job_row:
            job_id = job_row[0]
        else:
            job_id = H.new_id()
            c.execute(
                "INSERT INTO jobs(id,bot_id,message_id,state,created_at) VALUES(?,?,?,'running',?)",
                (job_id, "assistant", msg["id"], H.now()),
            )
        c.execute(
            "INSERT OR IGNORE INTO runners(id,label,owner_id,token_hash,created_at) VALUES('r1','r1','ana','th',?)",
            (H.now(),),
        )
        attempt_id = H.new_id()
        c.execute(
            "INSERT INTO attempts(id,job_id,bot_id,runner_id,generation,state,lease_until,token_hash,created_at) "
            "VALUES(?,?,?,?,1,'running',?,?,?)",
            (attempt_id, job_id, "assistant", "r1", H.shift(H.now(), seconds=300), "h", H.now()),
        )
        c.execute(
            "INSERT INTO mailboxes(id,address,kind,person_id,status,created_by,created_at,updated_at) "
            "VALUES(?,'cara@acme.example','personal','cara','active','human:cara',?,?)",
            (H.new_id(), H.now(), H.now()),
        )
        c.execute(
            "INSERT INTO mailboxes(id,address,kind,person_id,status,created_by,created_at,updated_at) "
            "VALUES(?,'support@acme.example','shared',NULL,'active','human:ana',?,?)",
            (H.new_id(), H.now(), H.now()),
        )

    rid = room["id"]
    turn_who = Identity(
        "human:cara",
        "human",
        "cara@acme.example",
        via="assistant",
        via_token=True,
        task_actor="bot:assistant",
        attempt_id=attempt_id,
    )

    # Before taint: untainted Assistant room shows chain-read visibility chip, and mgr/ben/ana (browser) can read it.
    view_before = get(api, f"threads/{rid}", "cara-browser")
    assert view_before["personal_tainted"] is False
    assert view_before["visibility_label"] == visibility.CHAIN_READ_VISIBLE_LABEL
    for tok in ("mgr-browser", "ben-browser", "ana-browser"):
        assert api.get(f"/api/v2/threads/{rid}", headers=headers(tok)).status_code == 200, tok
    # Non-browser tokens, support, and peers cannot read it!
    for tok in ("mgr-token", "ana-token", "eve-browser", "mgr-assistant"):
        assert api.get(f"/api/v2/threads/{rid}", headers=headers(tok)).status_code == 404, tok
    # Support sessions cannot chain-read untainted Assistant chats (401/403/404 depending on live session gate).
    for tok in ("support-app", "support-full"):
        assert api.get(f"/api/v2/threads/{rid}", headers=headers(tok)).status_code in (401, 403, 404), tok
        with store.read() as c:
            assert (
                threads.denial(c, threads.Viewer(api.app.state.auth, store.settings.test_identities[tok]), rid)
                is not None
            )

    # Reading a SHARED mailbox does NOT taint!
    with store.read() as c:
        assert not visibility.mailbox_is_personal(c, "support@acme.example")
        assert visibility.mailbox_is_personal(c, "cara@acme.example")
    from backend.modules.channels.mail import mail as mail_mod

    mail_mod._taint_if_personal(store, turn_who, "support@acme.example")
    assert get(api, f"threads/{rid}", "cara-browser")["personal_tainted"] is False
    assert api.get(f"/api/v2/threads/{rid}", headers=headers("mgr-browser")).status_code == 200

    # Reading Cara's PERSONAL mailbox permanently taints the Assistant conversation!
    mail_mod._taint_if_personal(store, turn_who, "cara@acme.example")
    view_after = get(api, f"threads/{rid}", "cara-browser")
    assert view_after["personal_tainted"] is True
    assert view_after["visibility_label"] == visibility.TAINTED_VISIBLE_LABEL

    # After taint: Owner, Admin, AND Manager (even direct_human=True!) are ALL denied across REST, SQL, and SSE!
    for tok in ("mgr-browser", "ben-browser", "ana-browser", "eve-browser"):
        assert api.get(f"/api/v2/threads/{rid}", headers=headers(tok)).status_code == 404, tok
        assert rid not in _sql_ids(api, "conversations", tok), tok
        with store.read() as c:
            tv = threads.Viewer(api.app.state.auth, store.settings.test_identities[tok])
            assert rid not in threads.readable_ids(c, tv, [rid]), tok
    # Cara (owner of the Assistant chat) still reads it everywhere!
    assert api.get(f"/api/v2/threads/{rid}", headers=headers("cara-browser")).status_code == 200
    assert rid in _sql_ids(api, "conversations", "cara-browser")

    # Calendar personal-source taint and Granola taint also permanently taint Assistant rooms.
    from backend.modules.channels.calendar import calendar_api as cal_mod

    for label, person, trigger in (
        ("calendar", "eve", lambda tw: cal_mod._taint_personal_calendar(store, tw, ["person:eve"])),
        ("granola", "mgr", lambda tw: visibility.taint_assistant_turn(store, tw, source="granola")),
    ):
        owner_actor = f"human:{person}"
        with store.transaction() as c:
            r2 = H.open_conversation(
                c,
                owner_actor,
                [owner_actor, "bot:assistant"],
                kind="chat",
                subject=f"Assistant {label}",
                scope=rooms.PERSONAL,
                owner_actor=owner_actor,
                room_key=rooms.ASSISTANT_ROOM,
            )
            c.execute("UPDATE conversations SET audience='personal' WHERE id=?", (r2["id"],))
            m2 = H._write_message(
                c, owner_actor, "bot:assistant", f"Check {label}", r2, "say", {"assistant": True}, None, None
            )
            j2 = c.execute("SELECT id FROM jobs WHERE message_id=?", (m2["id"],)).fetchone()
            jid2 = j2[0] if j2 else H.new_id()
            if not j2:
                c.execute(
                    "INSERT INTO jobs(id,bot_id,message_id,state,created_at) VALUES(?,?,?,'running',?)",
                    (jid2, "assistant", m2["id"], H.now()),
                )
            att2 = H.new_id()
            c.execute(
                "INSERT INTO attempts(id,job_id,bot_id,runner_id,lane,generation,state,lease_until,token_hash,created_at) "
                "VALUES(?,?,?,?,?,1,'running',?,?,?)",
                (att2, jid2, "assistant", "r1", f"lane-{label}", H.shift(H.now(), seconds=300), f"h-{label}", H.now()),
            )
        tw2 = Identity(
            owner_actor,
            "human",
            f"{person}@acme.example",
            via="assistant",
            via_token=True,
            task_actor="bot:assistant",
            attempt_id=att2,
        )
        assert api.get(f"/api/v2/threads/{r2['id']}", headers=headers("ana-browser")).status_code == 200, label
        trigger(tw2)
        assert get(api, f"threads/{r2['id']}", f"{person}-browser")["personal_tainted"] is True, label
        assert api.get(f"/api/v2/threads/{r2['id']}", headers=headers("ana-browser")).status_code == 404, label


# ----------------------------------------------------------------------------- 4. Guard S2: reports_to authority & notification
def test_guard_s2_reports_to_requires_owner_or_admin_and_notifies_moved_person(api):
    _setup_org(api)
    store = api.app.state.store

    # Non-admin manager (mgr) CANNOT change cara's reports_to even though mgr manages cara!
    r = api.post("/api/v2/humans/cara", json={"reports_to": "eve"}, headers=headers("mgr-browser"))
    assert r.status_code == 403, r.text

    # Support session CANNOT change reports_to!
    r_sup = api.post("/api/v2/humans/cara", json={"reports_to": "eve"}, headers=headers("support-app"))
    assert r_sup.status_code in (401, 403), r_sup.text

    # Unconfirmed Assistant delegation CANNOT change reports_to!
    r_asst = api.post("/api/v2/humans/cara", json={"reports_to": "eve"}, headers=headers("mgr-assistant"))
    assert r_asst.status_code == 403, r_asst.text

    # Admin (ben) CAN change cara's reports_to -> audited + moved person notified!
    ok = api.post("/api/v2/humans/cara", json={"reports_to": "eve"}, headers=headers("ben-browser"))
    assert ok.status_code == 200, ok.text
    assert ok.json()["reports_to"] == "eve"

    with store.read() as c:
        audit = c.execute("SELECT actor, before, after FROM audit_log WHERE object='human:cara:reports_to'").fetchall()
        assert len(audit) == 1 and audit[0]["actor"] == "human:ben"
        assert json.loads(audit[0]["before"]) == {"reports_to": "mgr"}
        assert json.loads(audit[0]["after"]) == {"reports_to": "eve"}
        evt = c.execute(
            "SELECT detail FROM events WHERE action='person.reports_to_changed' AND target='cara'"
        ).fetchone()
        assert evt is not None and json.loads(evt["detail"])["notified"] == "human:cara"
        notice = c.execute(
            "SELECT body FROM messages WHERE recipient_id='human:cara' AND kind='notice' "
            "AND json_extract(refs,'$.reports_to_changed.to')='eve'"
        ).fetchone()
        assert notice is not None and "Eve" in notice["body"]


# ----------------------------------------------------------------------------- 5. Guard S3 & S11 & Cross-Surface Parity (REST == SQL == SSE)
def test_cross_surface_parity_and_guards_s3_s11(api):
    _setup_org(api)
    store = api.app.state.store
    auth = api.app.state.auth

    with store.transaction() as c:
        # 1. Cara's private task (active report of mgr)
        cara_task = H.task_create(c, "human:cara", "Cara private task", "secret body", "human:cara", private=True)
        # 2. Cara's private members thread with nobody above mgr
        cara_dm = H.open_conversation(c, "human:cara", ["human:cara"], kind="chat", subject="Cara DM", scope="direct")
        c.execute("UPDATE conversations SET audience='members' WHERE id=?", (cara_dm["id"],))
        c.execute(
            "INSERT INTO thread_members(id,thread_id,actor,role,added_by,created_at,updated_at) "
            "VALUES(?,?,?,'owner',?,?,?)",
            (H.new_id(), cara_dm["id"], "human:cara", "human:cara", H.now(), H.now()),
        )
        # 3. Departed (hidden=1, formerly under mgr) private task & untainted private thread (Guard S11!)
        dep_task = H.task_create(
            c, "human:departed", "Departed private task", "old secret", "human:departed", private=True
        )
        dep_dm = H.open_conversation(
            c,
            "human:departed",
            ["human:departed"],
            kind="chat",
            subject="Departed notes",
            scope="personal",
            owner_actor="human:departed",
            room_key="assistant",
        )
        c.execute("UPDATE conversations SET audience='personal' WHERE id=?", (dep_dm["id"],))

    ctid, cdid = cara_task["id"], cara_dm["id"]
    dtid, ddid = dep_task["id"], dep_dm["id"]

    # Mint a real agent credential for a real bot (proving real bot credentials have direct_human=False).
    make_bot(api, "parity-bot")
    ops_tok = post(api, "bots/parity-bot/agent-credential", {}, token="ana-browser")["token"]
    ops_who = auth.authenticate({"authorization": f"Bearer {ops_tok}"}, "/api/v2/tasks", "GET")
    assert ops_who is not None and ops_who.direct_human is False and ops_who.role == "bot"

    # Expected readability matrix across ALL callers:
    # (token -> (reads cara_task, reads cara_dm, reads dep_task, reads dep_dm))
    matrix = {
        "ana-browser": (
            True,
            True,
            True,
            True,
        ),  # Owner + direct_human -> reads all untainted Tico-native including departed
        "ben-browser": (
            True,
            True,
            True,
            True,
        ),  # Admin + direct_human -> reads all untainted Tico-native including departed
        "mgr-browser": (
            True,
            True,
            False,
            False,
        ),  # Manager + direct_human -> reads active report Cara, NOT departed (S11)!
        "cara-browser": (True, True, False, False),  # Direct owner of her own items only
        "eve-browser": (False, False, False, False),  # Peer -> denied everything private
        "ana-token": (False, False, False, False),  # Guard S4: API token denied chain-only reads!
        "ben-token": (False, False, False, False),  # Guard S4: API token denied chain-only reads!
        "mgr-token": (False, False, False, False),  # Guard S4: API token denied chain-only reads!
        "mgr-assistant": (False, False, False, False),  # Guard S4: Assistant turn denied chain-only reads!
        ops_tok: (False, False, False, False),  # Guard S4: Real bot agent credential denied chain-only reads!
    }

    for tok, (exp_ct, exp_cd, exp_dt, exp_dd) in matrix.items():
        who = ops_who if tok == ops_tok else store.settings.test_identities[tok]
        # REST task & thread checks
        assert (api.get(f"/api/v2/tasks/{ctid}", headers=headers(tok)).status_code == 200) is exp_ct, (tok, "REST ct")
        assert (api.get(f"/api/v2/tasks/{dtid}", headers=headers(tok)).status_code == 200) is exp_dt, (tok, "REST dt")
        assert (api.get(f"/api/v2/threads/{cdid}", headers=headers(tok)).status_code == 200) is exp_cd, (tok, "REST cd")
        assert (api.get(f"/api/v2/threads/{ddid}", headers=headers(tok)).status_code == 200) is exp_dd, (tok, "REST dd")

        # SQL parity (tico sql; delegated assistant is refused /api/v2/sql by person_only, so check hubsql directly)
        if tok == "mgr-assistant":
            assert (
                api.post("/api/v2/sql", json={"sql": "SELECT id FROM tasks"}, headers=headers(tok)).status_code == 403
            )
            with store.read() as sc:
                tconn = hubsql.connect(store.settings.db_path, sc, auth, who, statement="SELECT id FROM tasks")
                try:
                    sql_tasks = {r[0] for r in hubsql.run(tconn, "SELECT id FROM tasks", [], 1000, 5.0)["rows"]}
                finally:
                    tconn.close()
                cconn = hubsql.connect(store.settings.db_path, sc, auth, who, statement="SELECT id FROM conversations")
                try:
                    sql_convs = {r[0] for r in hubsql.run(cconn, "SELECT id FROM conversations", [], 1000, 5.0)["rows"]}
                finally:
                    cconn.close()
        else:
            sql_tasks = _sql_ids(api, "tasks", tok)
            sql_convs = _sql_ids(api, "conversations", tok)
        assert (ctid in sql_tasks) is exp_ct, (tok, "SQL ct")
        assert (dtid in sql_tasks) is exp_dt, (tok, "SQL dt")
        assert (cdid in sql_convs) is exp_cd, (tok, "SQL cd")
        assert (ddid in sql_convs) is exp_dd, (tok, "SQL dd")

        # SSE parity (`threads.readable_ids` + `auth.task_sql`)
        with store.read() as c:
            tv = threads.Viewer(auth, who)
            sse_threads = threads.readable_ids(c, tv, [cdid, ddid])
            assert (cdid in sse_threads) is exp_cd, (tok, "SSE cd")
            assert (ddid in sse_threads) is exp_dd, (tok, "SSE dd")
            sse_tasks = {
                r[0]
                for r in c.execute(
                    f"SELECT id FROM tasks WHERE id IN (?,?) AND ({auth.task_sql(c, who)})", (ctid, dtid)
                )
            }
            assert (ctid in sse_tasks) is exp_ct, (tok, "SSE/Needs ct")
            assert (dtid in sse_tasks) is exp_dt, (tok, "SSE/Needs dt")

    # Guard S3: Chain-only reads MUST have written durable audit_log rows; direct participant (cara) MUST NOT!
    with store.read() as c:
        task_audits = {
            r["actor"]
            for r in c.execute("SELECT actor FROM audit_log WHERE object=? AND via='org_chain'", (f"task:{ctid}",))
        }
        thread_audits = {
            r["actor"]
            for r in c.execute("SELECT actor FROM audit_log WHERE object=? AND via='org_chain'", (f"thread:{cdid}",))
        }
        dep_audits = {
            r["actor"]
            for r in c.execute("SELECT actor FROM audit_log WHERE object=? AND via='org_chain'", (f"task:{dtid}",))
        }
    assert {"human:ana", "human:ben", "human:mgr"} <= task_audits
    assert "human:cara" not in task_audits
    assert {"human:ana", "human:ben", "human:mgr"} <= thread_audits
    assert "human:cara" not in thread_audits
    assert {"human:ana", "human:ben"} <= dep_audits
    assert "human:mgr" not in dep_audits


# ----------------------------------------------------------------------------- 6. Drop See hiding for active humans & groups; Private bots stay hidden
def test_active_humans_and_groups_always_visible_while_private_bots_stay_hidden(api):
    _setup_org(api)
    store = api.app.state.store
    auth = api.app.state.auth

    # Store a legacy narrowed `see` on Cara and Engineering group, plus a Private bot `secret-bot`.
    make_bot(api, "secret-bot")
    cur_bot = get(api, "bots/secret-bot/access", "ana-browser")
    r_bot = api.put(
        "/api/v2/bots/secret-bot/access",
        json={
            "see": {"everyone": False, "people": ["ana"], "teams": [], "bots": []},
            "read": {"everyone": False, "people": ["ana"], "teams": [], "bots": []},
            "write": {"everyone": False, "people": ["ana"], "teams": [], "bots": []},
            "revision": cur_bot["revision"],
        },
        headers=headers("ana-browser"),
    )
    assert r_bot.status_code == 200, r_bot.text
    with store.transaction() as c:
        # Even if raw DB has restricted `see` for human:cara and group:eng, active humans & groups stay visible!
        narrow = encode(
            {
                "see": {"everyone": False, "people": ["cara"], "teams": [], "bots": []},
                "read": {"everyone": False, "people": ["cara"], "teams": [], "bots": []},
                "write": {"everyone": False, "people": ["cara"], "teams": [], "bots": []},
            }
        )
        c.execute(
            "INSERT INTO teammate_accesses(id,target_type,target_id,access,revision,updated_by,created_at,updated_at) "
            "VALUES(?,'human','cara',?,1,'human:ana',?,?)",
            (H.new_id(), narrow, H.now(), H.now()),
        )
        c.execute(
            "INSERT INTO teammate_accesses(id,target_type,target_id,access,revision,updated_by,created_at,updated_at) "
            "VALUES(?,'group','eng',?,1,'human:ana',?,?)",
            (H.new_id(), narrow, H.now(), H.now()),
        )

    # Eve (peer, not in eng) still SEES Cara and Engineering on the org chart, groups list, and SQL!
    org = get(api, "org", "eve-browser")
    assert any(p["id"] == "cara" for p in org["people"])
    assert not any(p["id"] == "departed" for p in org["people"])  # Guard S11: hidden=1 offboarded stays off org chart!
    assert any(g["id"] == "eng" for g in org["org_groups"])
    assert not any(b["id"] == "secret-bot" for b in org["bots"])  # Private bot stays hidden!
    assert api.get("/api/v2/bots/secret-bot", headers=headers("eve-browser")).status_code == 404

    # Simplified group visibility (Everyone vs Members only) controls content/Read while keeping See=True.
    saved = api.put(
        "/api/v2/groups/eng/access",
        json={"visibility": "members", "revision": 1},
        headers=headers("ana-browser"),
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["visibility"] == "members" and saved.json()["see"]["everyone"] is True
    with store.read() as c:
        eve_lvl = TA.levels_for(c, store.settings.test_identities["eve-browser"], "group:eng", auth)
        cara_lvl = TA.levels_for(c, store.settings.test_identities["cara-browser"], "group:eng", auth)
        assert eve_lvl["see"] is True and eve_lvl["read"] is False
        assert cara_lvl["see"] is True and cara_lvl["read"] is True


# ----------------------------------------------------------------------------- 7. Unified Meetings Visibility (`company` vs `private`, `guest:<email>` scoped to Meetings only)
def test_meetings_visibility_company_vs_private_and_guest_scoped_to_meetings_only(api):
    _setup_org(api)
    store = api.app.state.store
    auth = api.app.state.auth

    # Live meeting created with unified `company` visibility is readable by teammates, NOT by external guests.
    comp = post(api, "live-meetings", {"title": "All Hands", "visibility": "company"}, token="ana-browser")
    assert visibility.normalize_meeting_visibility(comp["visibility"]) == "company"
    assert api.get(f"/api/v2/live-meetings/{comp['id']}", headers=headers("eve-browser")).status_code == 200

    # Private live meeting with explicit `guest:ext@partner.example` access!
    priv = post(api, "live-meetings", {"title": "Partner Sync", "visibility": "private"}, token="ana-browser")
    added = post(api, f"live-meetings/{priv['id']}/access", {"add": ["guest:ext@partner.example"]}, token="ana-browser")
    assert any(row["actor"] == "guest:ext@partner.example" for row in added["access"])

    guest_who = Identity("guest:ext@partner.example", "guest", "ext@partner.example")
    with store.read() as c:
        comp_row = c.execute("SELECT * FROM live_meetings WHERE id=?", (comp["id"],)).fetchone()
        priv_row = c.execute("SELECT * FROM live_meetings WHERE id=?", (priv["id"],)).fetchone()
        # Guest reads ONLY the private meeting they were explicitly added to — NOT the company meeting!
        assert live_privacy.member(c, "guest:ext@partner.example", priv_row) is True
        assert live_privacy.member(c, "guest:ext@partner.example", comp_row) is False
        assert live_privacy.member(c, "guest:other@partner.example", priv_row) is False
        # Eve (teammate) reads company meeting, NOT private meeting!
        assert live_privacy.member(c, "human:eve", comp_row) is True
        assert live_privacy.member(c, "human:eve", priv_row) is False
        # Guest has ZERO access outside Meetings (tasks & threads return "0" / denied)!
        assert auth.task_sql(c, guest_who) == "0"
        assert threads.readable_sql(c, threads.Viewer(auth, guest_who)) == "0"

        # Saved meeting parity for `guest:<email>`:
        saved_priv = {
            "id": "m-priv",
            "owner": "ana@acme.example",
            "review_state": "live",
            "metadata": {"kind": "meeting", "private": True, "audience_emails": ["guest:ext@partner.example"]},
        }
        saved_comp = {
            "id": "m-comp",
            "owner": "ana@acme.example",
            "review_state": "live",
            "metadata": {"kind": "meeting", "audience": "company", "private": False},
        }
        assert media.shared_meeting(saved_priv, guest_who) is True
        assert media.shared_meeting(saved_comp, guest_who) is False
        assert media.shared_meeting(saved_comp, store.settings.test_identities["eve-browser"]) is True
        assert media.shared_meeting(saved_priv, store.settings.test_identities["eve-browser"]) is False
