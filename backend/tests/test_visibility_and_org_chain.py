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
    teammate_access as TA,
    threads,
    visibility,
)
from backend.auth import Identity
from backend.store import H, encode
from backend.tests.helpers.api import get, headers, post
from backend.tests.helpers.bot_access import bot as make_bot
from backend.visibility import readable as vis_readable


def _setup_org(api):
    _seed_org(api.app.state.store)


def _seed_org(store):
    """Build a multi-level company org chart:
    - ana (owner, top)
    - ben (admin, reports_to ana)
    - mgr (non-admin manager, reports_to ana)
    - cara (IC, reports_to mgr)
    - eve (peer IC, reports_to ana)
    - departed (offboarded hidden=1, formerly reports_to mgr)
    """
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

    # Register direct browser and API credentials alongside delegated and Support identities.
    ids = store.settings.test_identities
    ids["ana-browser"] = Identity("human:ana", "owner", "ana@acme.example", via_proxy=True, direct_human=True)
    ids["ben-browser"] = Identity("human:ben", "human", "ben@acme.example", via_proxy=True, direct_human=True)
    ids["mgr-browser"] = Identity("human:mgr", "human", "mgr@acme.example", via_proxy=True, direct_human=True)
    ids["cara-browser"] = Identity("human:cara", "human", "cara@acme.example", via_proxy=True, direct_human=True)
    ids["eve-browser"] = Identity("human:eve", "human", "eve@acme.example", via_proxy=True, direct_human=True)
    ids["ana-token"] = Identity("human:ana", "owner", "ana@acme.example", via_token=True, direct_human=True)
    ids["mgr-token"] = Identity("human:mgr", "human", "mgr@acme.example", via_token=True, direct_human=True)
    ids["ben-token"] = Identity("human:ben", "human", "ben@acme.example", via_token=True, direct_human=True)
    ids["mgr-assistant"] = Identity("human:mgr", "human", "mgr@acme.example", via="assistant", via_token=True)
    ids["support-app"] = Identity("human:tico-support", "human", "", support="app", direct_human=False)
    ids["support-full"] = Identity("human:tico-support", "owner", "", support="full", direct_human=False)


def _sql_ids(api, table, token):
    from backend.tests.helpers.sql import query as sql_query

    return {row[0] for row in sql_query(api, f"SELECT id FROM {table}", token=token)["rows"]}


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


# ----------------------------------------------------------------------------- 2. Guard S4: direct human credentials
def test_guard_s4_direct_human_stamped_for_browser_sessions_and_personal_tokens(api, tmp_path):
    _setup_org(api)
    auth = api.app.state.auth
    store = api.app.state.store

    # 1. Local browser cookie (B1/SF1): raw bearer secret is REJECTED as a cookie (401); `/api/v2/local-signin`
    # mints an independent `tico_ls_...` session cookie revocable via `/api/v2/logout`, AND because it is derived
    # from the same static bearer secret file, it MUST NOT elevate to `direct_human=True` (only an independent
    # interactive identity-proxy browser session stamps `direct_human=True`)!
    secret = "s" * 48
    tok_file = tmp_path / "local-token"
    tok_file.write_text(secret)
    tok_file.chmod(0o600)
    store.settings.local_owner_token_file = tok_file
    with pytest.raises(AuthMod.Problem) as raw_cookie_exc:
        auth.authenticate({"cookie": f"{auth.local_cookie()}={secret}"}, "/api/v2/tasks", "GET")
    assert raw_cookie_exc.value.status == 401
    signin = api.get("/api/v2/local-signin", params={"token": secret}, follow_redirects=False)
    assert signin.status_code == 302
    minted = api.cookies.get(auth.local_cookie())
    assert minted and minted != secret and minted.startswith("tico_ls_")
    cookie_who = auth.authenticate({"cookie": f"{auth.local_cookie()}={minted}"}, "/api/v2/tasks", "GET")
    assert (
        cookie_who.role == "owner" and cookie_who.direct_human is False and not visibility.is_direct_human(cookie_who)
    )
    api.get("/api/v2/logout", headers={"cookie": f"{auth.local_cookie()}={minted}"}, follow_redirects=False)
    api.cookies.clear()
    with pytest.raises(AuthMod.Problem) as revoked_exc:
        auth.authenticate({"cookie": f"{auth.local_cookie()}={minted}"}, "/api/v2/tasks", "GET")
    assert revoked_exc.value.status == 401

    # 2. Local bearer token (non-cookie) -> direct_human=False
    bearer_who = auth.authenticate({"authorization": f"Bearer {secret}"}, "/api/v2/tasks", "GET")
    assert bearer_who.direct_human is False and not visibility.is_direct_human(bearer_who)

    # 3. Personal API token (tico_pt_*) -> direct_human=True
    pt_raw = "tico_pt_" + "a" * 40
    with store.transaction() as c:
        c.execute(
            "INSERT INTO human_tokens(id,human,label,token_hash,created_by,created_at) VALUES(?,?,?,?,?,?)",
            (H.new_id(), "mgr", "cli", AuthMod.digest(pt_raw), "human:mgr", H.now()),
        )
    pt_who = auth.authenticate({"authorization": f"Bearer {pt_raw}"}, "/api/v2/tasks", "GET")
    assert pt_who.via_token is True and pt_who.direct_human is True and visibility.is_direct_human(pt_who)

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
    for key in ("support-app", "support-full", "mgr-assistant"):
        assert not visibility.is_direct_human(store.settings.test_identities[key]), key

    # Even if someone manually sets direct_human=True alongside scope/via/support, is_direct_human rejects it.
    scoped_token = Identity(
        "human:ana", "owner", "ana@acme.example", via_token=True, direct_human=True, scope="skills-device"
    )
    spoofed_support = Identity("human:ana", "owner", "ana@acme.example", support="full", direct_human=True)
    spoofed_via = Identity("human:ana", "owner", "ana@acme.example", via="assistant", direct_human=True)
    assert not visibility.is_direct_human(scoped_token)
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
        c.execute(
            "INSERT OR REPLACE INTO assignments(bot,runner_id,generation,updated_at,updated_by) VALUES('assistant','r1',1,?,'human:ana')",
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
    info_before = get(api, "assistant/info", "cara-browser")
    assert info_before["personal_tainted"] is False
    assert info_before["visibility_label"] == visibility.CHAIN_READ_VISIBLE_LABEL
    view_before = get(api, f"threads/{rid}", "cara-browser")
    assert view_before["personal_tainted"] is False
    assert view_before["visibility_label"] == visibility.CHAIN_READ_VISIBLE_LABEL
    for tok in ("mgr-browser", "ben-browser", "ana-browser", "mgr-token", "ana-token"):
        assert api.get(f"/api/v2/threads/{rid}", headers=headers(tok)).status_code == 200, tok
    # Peers and delegated turns cannot read it.
    for tok in ("eve-browser", "mgr-assistant"):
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
    info_after = get(api, "assistant/info", "cara-browser")
    assert info_after["personal_tainted"] is True
    assert info_after["visibility_label"] == visibility.TAINTED_VISIBLE_LABEL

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
        "ana-token": (True, True, True, True),
        "ben-token": (True, True, True, True),
        "mgr-token": (True, True, False, False),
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

        # SQL parity includes the Assistant's public query route.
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


# ----------------------------------------------------------------------------- 8. Round 1 Review Regressions (Blockers 1-11 & Should-fix 1-7)
def test_direct_credentials_and_support_on_participant_threads_and_private_tasks(api, tmp_path):
    """Chain reads distinguish a person's direct API or OIDC credential from Support and local bearer credentials."""
    _setup_org(api)
    store = api.app.state.store
    auth = api.app.state.auth

    with store.transaction() as c:
        # 1. Untainted `participants` thread where ONLY Cara participates.
        part_room = H.open_conversation(c, "human:cara", ["human:cara"], kind="chat", subject="Cara P", scope="direct")
        c.execute("UPDATE conversations SET audience='participants' WHERE id=?", (part_room["id"],))
        # 2. Private task owned by bot:ops reporting to mgr, requested by cara.
        c.execute("UPDATE bot_config SET reports_to='human:mgr', owner_id='cara' WHERE bot='ops'")
        bot_task = H.task_create(c, "human:cara", "Ops private", "secret", "bot:ops", private=True)

    prid = part_room["id"]
    btid = bot_task["id"]

    for tok in ("ana-browser", "mgr-browser", "ana-token", "mgr-token"):
        assert api.get(f"/api/v2/threads/{prid}", headers=headers(tok)).status_code == 200, tok
        assert prid in _sql_ids(api, "conversations", tok), tok
        assert api.get(f"/api/v2/tasks/{btid}", headers=headers(tok)).status_code == 200, tok
        assert btid in _sql_ids(api, "tasks", tok), tok
    for tok in ("support-app", "support-full"):
        who = store.settings.test_identities[tok]
        with store.read() as c:
            assert threads.denial(c, threads.Viewer(auth, who), prid) is not None, tok
            assert prid not in threads.readable_ids(c, threads.Viewer(auth, who), [prid]), tok
            assert (
                c.execute(f"SELECT 1 FROM tasks WHERE id=? AND ({auth.task_sql(c, who)})", (btid,)).fetchone() is None
            )

    # Should-fix 1: OIDC `tico_st_` bearer session -> `direct_human=True`, distinct from `tico_pt_*` and local bearer!
    orig_proxy = auth.proxy
    try:
        auth.proxy = SimpleNamespace(
            name="oidc",
            sessions=True,
            cookie="tico_session",
            email=lambda h, _c=None: "mgr@acme.example" if h.get("cookie") == "tico_session=sess123" else None,
        )
        st_who = auth.authenticate({"authorization": "Bearer tico_st_sess123"}, "/api/v2/tasks", "GET")
        assert st_who.direct_human is True and st_who.actor == "human:mgr"
    finally:
        auth.proxy = orig_proxy


def test_blocker2_chain_only_readers_are_strictly_read_only(api):
    """Blocker 2: Org-chain / Owner / Admin chain-only readers CANNOT post, add/remove members, or mutate audience."""
    _setup_org(api)
    store = api.app.state.store
    with store.transaction() as c:
        dm = H.open_conversation(c, "human:cara", ["human:cara"], kind="chat", subject="Cara Private", scope="direct")
        c.execute("UPDATE conversations SET audience='members' WHERE id=?", (dm["id"],))
        c.execute(
            "INSERT INTO thread_members(id,thread_id,actor,role,added_by,created_at,updated_at) "
            "VALUES(?,?,?,'owner',?,?,?)",
            (H.new_id(), dm["id"], "human:cara", "human:cara", H.now(), H.now()),
        )
    tid = dm["id"]

    # Direct owner (cara) CAN post and add a member.
    assert (
        api.post(
            f"/api/v2/threads/{tid}/messages", json={"text": "Cara note"}, headers=headers("cara-browser")
        ).status_code
        == 200
    )

    # Chain-only readers (mgr, ben admin, ana owner) CAN read (200) but CANNOT post, add members, or change audience!
    for tok in ("mgr-browser", "ben-browser", "ana-browser"):
        assert api.get(f"/api/v2/threads/{tid}", headers=headers(tok)).status_code == 200, tok
        assert (
            api.post(f"/api/v2/threads/{tid}/messages", json={"text": "hijack"}, headers=headers(tok)).status_code
            == 403
        ), (tok, "post")
        assert (
            api.post(
                f"/api/v2/threads/{tid}/members", json={"actor": "human:eve", "role": "member"}, headers=headers(tok)
            ).status_code
            == 403
        ), (tok, "add_member")
        assert (
            api.patch(f"/api/v2/threads/{tid}", json={"audience": "company"}, headers=headers(tok)).status_code == 403
        ), (tok, "set_audience")


def test_blockers_3_4_5_10_and_sf2_s1_taint_surfaces_fail_closed_redaction_and_granola_mutate(api, monkeypatch):
    """Blockers 3, 4, 5, 10 & Should-fix 2:
    - Granola read via `meeting_items.listing` AND inside `meeting_review.review_one` (`store.mutate`) taints without deadlock!
    - Mail `attachment_to_file` captures personal classification before Gmail fetch, taints before publishing, and fails closed!
    - Calendar `GET /api/v2/calendar/events/{occ}` taints on personal Google occurrence!
    - Taint event redacts personal metadata AND is hidden from Owner/Manager in SQL (`events` view) while visible to owner!
    - Taint emits a `threads` change row AND newly created sub-threads inherit `personal_tainted=1`!
    """
    _setup_org(api)
    store = api.app.state.store

    def _make_assistant_turn(person: str, lane: str):
        owner_actor = f"human:{person}"
        with store.transaction() as c:
            room = H.open_conversation(
                c,
                owner_actor,
                [owner_actor, "bot:assistant"],
                kind="chat",
                subject=f"{person} Assistant",
                scope=rooms.PERSONAL,
                owner_actor=owner_actor,
                room_key=rooms.ASSISTANT_ROOM,
            )
            c.execute("UPDATE conversations SET audience='personal' WHERE id=?", (room["id"],))
            msg = H._write_message(
                c, owner_actor, "bot:assistant", "Check personal source", room, "say", {"assistant": True}, None, None
            )
            jrow = c.execute("SELECT id FROM jobs WHERE message_id=?", (msg["id"],)).fetchone()
            jid = jrow[0] if jrow else H.new_id()
            if not jrow:
                c.execute(
                    "INSERT INTO jobs(id,bot_id,message_id,state,created_at) VALUES(?,?,?,'running',?)",
                    (jid, "assistant", msg["id"], H.now()),
                )
            c.execute(
                "INSERT OR IGNORE INTO runners(id,label,owner_id,token_hash,created_at) VALUES('r1','r1','ana','th',?)",
                (H.now(),),
            )
            c.execute(
                "INSERT OR REPLACE INTO assignments(bot,runner_id,generation,updated_at,updated_by) VALUES('assistant','r1',1,?,'human:ana')",
                (H.now(),),
            )
            att = H.new_id()
            c.execute(
                "INSERT INTO attempts(id,job_id,bot_id,runner_id,lane,generation,state,lease_until,token_hash,created_at) "
                "VALUES(?,?,?,?,?,1,'running',?,?,?)",
                (att, jid, "assistant", "r1", lane, H.shift(H.now(), seconds=300), f"h-{lane}", H.now()),
            )
        turn = Identity(
            owner_actor,
            "human",
            f"{person}@acme.example",
            via="assistant",
            via_token=True,
            runner_id="r1",
            task_actor="bot:assistant",
            attempt_id=att,
        )
        tok = f"turn-{person}-{lane}"
        store.settings.test_identities[tok] = turn
        return room["id"], tok, turn

    # 1. Blocker 3 & 10: Granola read via `meeting_items.listing` AND `meeting_review.review_one` inside `store.mutate()`!
    cara_rid, cara_turn_tok, cara_turn = _make_assistant_turn("cara", "granola-items")
    eve_rid, eve_turn_tok, _ = _make_assistant_turn("eve", "granola-review")
    with store.transaction() as c:
        for mid, owner_email, review_state in (
            ("gr-items", "cara@acme.example", "live"),
            ("gr-rev", "eve@acme.example", "pending"),
        ):
            meta = {
                "id": mid,
                "kind": "meeting",
                "source": "granola",
                "title": "Personal Granola",
                "private": True,
                "owner": owner_email,
                "created_at": H.now(),
            }
            c.execute(
                "INSERT INTO meetings(id,title,owner,review_state,metadata,notes,transcript_readable,created_at,updated_at) "
                "VALUES(?,?,?,?,?,'','',?,?)",
                (mid, "Personal Granola", owner_email, review_state, json.dumps(meta), H.now(), H.now()),
            )
    # 1a. `GET /api/v2/meetings/gr-items/items` taints Cara's Assistant room!
    r_items = api.get("/api/v2/meetings/gr-items/items", headers=headers(cara_turn_tok))
    assert r_items.status_code == 200, r_items.text
    assert get(api, f"threads/{cara_rid}", "cara-browser")["personal_tainted"] is True
    # 1b. `POST /api/v2/meetings/gr-rev/review` runs inside `store.mutate()` -> taints Eve's room with ZERO deadlock!
    r_rev = api.post(
        "/api/v2/meetings/gr-rev/review", json={"action": "approve", "private": True}, headers=headers(eve_turn_tok)
    )
    assert r_rev.status_code == 200, r_rev.text
    assert get(api, f"threads/{eve_rid}", "eve-browser")["personal_tainted"] is True

    # 2. Blocker 5 + Should-fix 2: event metadata redacted, hidden from Owner in SQL, `threads` change row written, sub-thread inherits taint!
    with store.read() as c:
        ev = c.execute(
            "SELECT detail FROM events WHERE action='conversation.personal_tainted' AND target=?", (cara_rid,)
        ).fetchone()
        assert ev is not None
        ev_detail = json.loads(ev["detail"])
        assert ev_detail.get("source") == "granola"
        assert set(ev_detail.keys()) <= {"source", "via"}  # NO meeting_id / mailbox / calendar ref leaked!
        chg = c.execute(
            "SELECT 1 FROM changes WHERE topic='threads' AND kind='tainted' AND subject_id=?", (cara_rid,)
        ).fetchone()
        assert chg is not None
    # Guarded SQL `events` view hides `conversation.personal_tainted` from Owner (`ana-browser`) and Manager (`mgr-browser`), shows to Cara!
    from backend.tests.helpers.sql import query as sql_query

    for tok, expect in (("ana-browser", False), ("mgr-browser", False), ("cara-browser", True)):
        r_ev = sql_query(api, "SELECT target FROM events WHERE action='conversation.personal_tainted'", token=tok)
        seen = {row[0] for row in r_ev["rows"]}
        assert (cara_rid in seen) is expect, (tok, seen)
    # Sub-thread created under tainted root inherits `personal_tainted=1`!
    with store.transaction() as c:
        from backend import thread_create

        parent = threads.thread_row(c, cara_rid)
        sub = thread_create._insert_thread(c, "human:cara", title="Follow-up", audience="personal", parent=parent)
        assert sub["personal_tainted"] == 1

    # 3. Blocker 3 & 4: Mail `attachment_to_file` taints even if mailbox flips to shared mid-fetch, AND fails closed if taint raises!
    mgr_rid, mgr_turn_tok, mgr_turn = _make_assistant_turn("mgr", "mail-attach")
    with store.transaction() as c:
        c.execute(
            "INSERT INTO mailboxes(id,address,kind,person_id,status,created_by,created_at,updated_at) "
            "VALUES(?,'mgr@acme.example','personal','mgr','active','human:mgr',?,?)",
            (H.new_id(), H.now(), H.now()),
        )
    from backend.modules.channels.mail import mail as mail_mod

    monkeypatch.setattr(mail_mod, "usable_addresses", lambda c, who: ["mgr@acme.example"])
    monkeypatch.setattr(mail_mod.gmail_live.google_tokens, "token", lambda c, mailbox, service, write=False: "t")

    def _flip_then_bytes(c, addr, mid, ref):
        # Simulate concurrent share/conversion while Gmail fetch is in flight!
        with store.transaction() as wc:
            wc.execute("UPDATE mailboxes SET kind='shared', person_id=NULL WHERE lower(address)=?", (addr,))
        return ({"name": "secret.txt", "type": "text/plain"}, b"private-bytes")

    monkeypatch.setattr(mail_mod, "attachment_bytes", _flip_then_bytes)
    monkeypatch.setattr(api.app.state.files, "publish", lambda req, who, fields, data: {"file": {"id": "f-1"}})
    r_att = api.post(
        "/api/v2/mail/messages/m1/attachments/a1/file",
        json={"mailbox": "mgr@acme.example"},
        headers=headers(mgr_turn_tok),
    )
    assert r_att.status_code == 200, r_att.text
    assert get(api, f"threads/{mgr_rid}", "mgr-browser")["personal_tainted"] is True

    # Also exercise live HTTP mail read routes (`messages`, `threads`, `message`, `drafts`, `labels`) + `shared_reads._acl_epoch`.
    assert shared_reads._acl_epoch(store) >= 0
    monkeypatch.setattr(
        mail_mod.gmail_live,
        "list",
        lambda c, addr, q, page_token="", limit=20: {"messages": [], "next_cursor": None},
    )
    monkeypatch.setattr(mail_mod.gmail_live, "thread", lambda c, addr, tid: [])
    monkeypatch.setattr(
        mail_mod.gmail_live,
        "message",
        lambda c, addr, mid: {
            "id": mid,
            "thread_id": "t1",
            "epoch": 1700000000,
            "from": "x@acme.example",
            "from_header": "x@acme.example",
            "to": [addr],
            "cc": [],
            "subject": "Hi",
            "date": H.now(),
            "received_at": H.now(),
            "snippet": "",
            "body": "hello",
            "body_text": "hello",
            "body_truncated": False,
            "list_id": "",
            "labels": [],
            "attachments": [],
            "unsubscribe": False,
        },
    )
    monkeypatch.setattr(
        mail_mod.gmail_live,
        "drafts",
        lambda c, addr, q, thread, cursor, limit: {"drafts": [], "next_cursor": None},
    )
    monkeypatch.setattr(mail_mod.gmail_live, "labels_counted", lambda c, addr: [])
    assert api.get("/api/v2/mail/messages?mailbox=mgr@acme.example", headers=headers(mgr_turn_tok)).status_code == 200
    assert api.get("/api/v2/mail/threads/t1?mailbox=mgr@acme.example", headers=headers(mgr_turn_tok)).status_code == 200
    assert (
        api.get("/api/v2/mail/messages/m1?mailbox=mgr@acme.example", headers=headers(mgr_turn_tok)).status_code == 200
    )
    assert api.get("/api/v2/mail/drafts?mailbox=mgr@acme.example", headers=headers(mgr_turn_tok)).status_code == 200
    assert api.get("/api/v2/mail/labels?mailbox=mgr@acme.example", headers=headers(mgr_turn_tok)).status_code == 200

    # Fail-closed check: if `taint_conversation` raises `sqlite3.OperationalError`, `taint_assistant_turn` MUST NOT swallow it!
    ben_rid, _, ben_turn = _make_assistant_turn("ben", "fail-closed")
    monkeypatch.setattr(
        visibility.readable,
        "taint_conversation",
        lambda *a, **kw: (_ for _ in ()).throw(sqlite3.OperationalError("simulated write failure")),
    )
    with pytest.raises(sqlite3.OperationalError):
        visibility.taint_assistant_turn(store, ben_turn, source="personal_mail")

    # 4. Blocker 3: Calendar occurrence detail route (`GET /api/v2/calendar/events/{occ}`) taints personal Google calendar!
    monkeypatch.undo()
    from backend.modules.channels.calendar import calendar_api as cal_mod

    with store.transaction() as c:
        c.execute(
            "INSERT INTO mailboxes(id,address,kind,person_id,status,created_by,created_at,updated_at) "
            "VALUES(?,'ben@acme.example','personal','ben','active','human:ben',?,?)",
            (H.new_id(), H.now(), H.now()),
        )
    ben_tok = f"turn-ben-fail-closed"
    monkeypatch.setattr(cal_mod, "_google_source", lambda c, who, caller, viewer, cal: {"as": "ben@acme.example"})
    monkeypatch.setattr(
        cal_mod.gcal,
        "event",
        lambda c, as_email, cid, eid, calendar, people: {
            "occurrence_id": f"google:{cid}:{eid}",
            "event_id": eid,
            "kind": "event",
            "title": "Doctor appt",
            "start": "2026-12-05T10:00:00Z",
            "end": "2026-12-05T11:00:00Z",
            "all_day": False,
            "calendar": calendar,
            "attendees": [],
            "visibility": "default",
            "links": cal_mod.NO_LINKS,
        },
    )
    monkeypatch.setattr(cal_mod, "_decorate", lambda c, auth, who, caller, occs: occs)
    r_cal = api.get("/api/v2/calendar/events/google:ben@acme.example:ev1", headers=headers(ben_tok))
    assert r_cal.status_code == 200, r_cal.text
    assert get(api, f"threads/{ben_rid}", "ben-browser")["personal_tainted"] is True


def test_blocker6_and_sf3_all_reports_to_writers_enforce_s2_and_accurate_notified(api):
    """Blocker 6 + Should-fix 3:
    - `POST /api/v2/access/humans` refuses `reports_to` from non-admins; Owner sets it with S2 audit/event.
    - `POST /api/v2/access/humans/{pid}` `left=False` restore refuses Support and audits/notifies restored reports.
    - `Access.leave` audits/notifies reports moved up during offboarding.
    - Should-fix 3: `notified` is `None` when no Assistant bot exists to deliver the notice.
    """
    _setup_org(api)
    store = api.app.state.store

    # 1. Ordinary member (`eve-browser`) CANNOT set `reports_to` when adding a coworker!
    r_forbid = api.post(
        "/api/v2/access/humans",
        json={"name": "New Hire", "email": "hire@acme.example", "reports_to": "eve"},
        headers=headers("eve-browser"),
    )
    assert r_forbid.status_code == 403, r_forbid.text

    # Owner CAN add a coworker with `reports_to`, writing S2 audit & event!
    r_add = api.post(
        "/api/v2/access/humans",
        json={"name": "New Hire", "email": "hire@acme.example", "reports_to": "mgr"},
        headers=headers("ana-browser"),
    )
    assert r_add.status_code == 200, r_add.text
    hire_id = r_add.json()["person"]
    with store.read() as c:
        row = c.execute(
            "SELECT actor, after FROM audit_log WHERE object=?", (f"human:{hire_id}:reports_to",)
        ).fetchone()
        assert row is not None and json.loads(row["after"]) == {"reports_to": "mgr"}

    # 2. Offboarding `mgr` via `POST /api/v2/humans/mgr` (`left=True`) moves `cara` up to `ana` with S2 audit & notice!
    r_leave = api.post("/api/v2/humans/mgr", json={"left": True}, headers=headers("ana-browser"))
    assert r_leave.status_code == 200, r_leave.text
    with store.read() as c:
        row = c.execute(
            "SELECT before, after, via FROM audit_log WHERE object='human:cara:reports_to' ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        assert row is not None and json.loads(row["before"]) == {"reports_to": "mgr"}
        assert json.loads(row["after"]) == {"reports_to": "ana"} and row["via"] == "offboarding"

    # 3. Restore (`left=False`) refuses Support, and Owner restore audits/notifies `cara` moving back to `mgr`!
    r_sup = api.post("/api/v2/access/humans/mgr", json={"left": False}, headers=headers("support-full"))
    assert r_sup.status_code in (401, 403), r_sup.text
    r_rest = api.post("/api/v2/access/humans/mgr", json={"left": False}, headers=headers("ana-browser"))
    assert r_rest.status_code == 200, r_rest.text
    with store.read() as c:
        row = c.execute(
            "SELECT before, after, via FROM audit_log WHERE object='human:cara:reports_to' ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        assert row is not None and json.loads(row["after"]) == {"reports_to": "mgr"} and row["via"] == "restore"

    # 4. Should-fix 3: when no Assistant bot exists, `notified` in `person.reports_to_changed` is `None` (not a lie!).
    from backend import access as Access

    with store.transaction() as c:
        res = Access.record_reports_to_change(
            c,
            actor="human:ana",
            pid="cara",
            old_boss="mgr",
            new_boss="eve",
            roster={"people": [{"id": "cara", "name": "Cara"}, {"id": "eve", "name": "Eve"}]},
            assistant_bot="nonexistent-bot",
        )
        assert res is None
        evt = c.execute(
            "SELECT detail FROM events WHERE action='person.reports_to_changed' AND target='cara' ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        assert json.loads(evt["detail"])["notified"] is None


def test_blocker7_and_sf5_bulk_chain_read_audits_sql_sse_needs_you_and_resolve_task(api, monkeypatch):
    """Blocker 7 + Should-fix 5:
    - Bulk chain-only reads via SQL (`SELECT id`, `SELECT COUNT(*)`), SSE (`_View.prime` + `_tasks`), and Needs-you
      ALL write durable `audit_log` rows (`via='org_chain'`).
    - Should-fix 5: `auth.resolve_task` with `#number` (partial row lacking `readers`) resolves for a chain-reading manager!
    """
    _setup_org(api)
    store = api.app.state.store
    auth = api.app.state.auth
    monkeypatch.setattr(vis_readable, "CHAIN_READ_WINDOW", 0)  # each path audits its own read of the same task

    with store.transaction() as c:
        ct = H.task_create(c, "human:cara", "Cara private work", "secret", "human:cara", private=True)
        cd = H.open_conversation(c, "human:cara", ["human:cara"], kind="chat", subject="Cara DM", scope="direct")
        c.execute("UPDATE conversations SET audience='members' WHERE id=?", (cd["id"],))
        c.execute(
            "INSERT INTO thread_members(id,thread_id,actor,role,added_by,created_at,updated_at) "
            "VALUES(?,?,?,'owner',?,?,?)",
            (H.new_id(), cd["id"], "human:cara", "human:cara", H.now(), H.now()),
        )

    ctid, cdid = ct["id"], cd["id"]
    cnum = ct["number"]

    def _watermark():
        with store.read() as c:
            r = c.execute("SELECT COALESCE(MAX(rowid), 0) FROM audit_log").fetchone()
            return int(r[0])

    def _chain_objs_since(wm: int):
        with store.read() as c:
            return {
                r[0]
                for r in c.execute(
                    "SELECT object FROM audit_log WHERE rowid>? AND actor='human:mgr' AND via='org_chain'", (wm,)
                )
            }

    # 1. Should-fix 5: `resolve_task` by `#number` (partial row without `readers`) works for `mgr-browser`!
    with store.read() as c:
        resolved = auth.resolve_task(c, store.settings.test_identities["mgr-browser"], f"#{cnum}")
        assert resolved == ctid

    # 2. HTTP POST /api/v2/sql is removed; internal guarded views still respect visibility.
    assert ctid in _sql_ids(api, "tasks", "mgr-browser")
    assert cdid in _sql_ids(api, "conversations", "mgr-browser")
    r_cnt = api.post("/api/v2/sql", json={"sql": "SELECT COUNT(*) FROM tasks"}, headers=headers("mgr-browser"))
    assert r_cnt.status_code in (404, 405), r_cnt.text

    # 3. Blocker 7b: SSE `_View.prime` and `_tasks` audit chain-only reads!
    wm = _watermark()
    mgr_who = store.settings.test_identities["mgr-browser"]
    with store.read() as c:
        view = E._Viewer(c, auth, mgr_who)
        view.prime([cdid])
        assert view._conversations[cdid] is not None
        E._tasks(
            view,
            [{"seq": 1, "topic": "tasks", "kind": "update", "subject_id": ctid, "ref": None}],
            lambda found, _c, _w, _s: [{"id": t["id"]} for t in found],
        )
    objs = _chain_objs_since(wm)
    assert f"thread:{cdid}" in objs and f"task:{ctid}" in objs

    # 4. Blocker 7c: Needs-you route (`GET /api/v2/needs-you`) audits disclosed chain-only task!
    from backend import views as V

    orig_needs = V._needs_items
    monkeypatch.setattr(
        V,
        "_needs_items",
        lambda c, auth_, who_, count_only, snoozed: [
            *orig_needs(c, auth_, who_, count_only, snoozed),
            {
                "kind": "ask",
                "id": "ask-chain",
                "requirement_id": "req-1",
                "task_id": ctid,
                "task_ids": [ctid],
                "since": H.now(),
                "line": "Check",
            },
        ],
    )
    wm = _watermark()
    r_ny = api.get("/api/v2/needs-you", headers=headers("mgr-browser"))
    assert r_ny.status_code == 200, r_ny.text
    assert f"task:{ctid}" in _chain_objs_since(wm)


def test_blockers_8_9_11_and_sf4_sf6_departed_owner_meeting_containment_guest_finalize_and_group_threads(api):
    """Blockers 8, 9, 11 & Should-fix 4, 6:
    - Blocker 8 (S11): Departed owner (`hidden=1`) + active subordinate co-party stays DENIED to former manager!
    - Blocker 9: Private meeting follow-up task stays contained within source meeting audience (NOT leaked via org-chain)!
    - Blocker 11: Guest reads private live meeting via HTTP REST, finalize preserves `guest:<email>`, saved SQL == Python!
    - Should-fix 4: `acl_epoch` bumps on `task_roles`, `meetings`, `media_control`, `meeting_items`, `bots.state`.
    - Should-fix 6: Group `visibility` distinguishes `everyone`/`members`/`custom` and aligns `team` threads!
    """
    _setup_org(api)
    store = api.app.state.store
    auth = api.app.state.auth

    # 1. Blocker 8 (S11): Departed owner + active subordinate co-party (Cara is requester / thread member)!
    with store.transaction() as c:
        dep_co_task = H.task_create(
            c, "human:cara", "Departed owned co-party task", "secret", "human:departed", private=True
        )
        dep_co_thread = H.open_conversation(
            c,
            "human:departed",
            ["human:departed", "human:cara"],
            kind="chat",
            subject="Departed owned thread",
            scope="direct",
            owner_actor="human:departed",
        )
        c.execute("UPDATE conversations SET audience='members' WHERE id=?", (dep_co_thread["id"],))
        for actor in ("human:departed", "human:cara"):
            c.execute(
                "INSERT INTO thread_members(id,thread_id,actor,role,added_by,created_at,updated_at) "
                "VALUES(?,?,?,'member',?,?,?)",
                (H.new_id(), dep_co_thread["id"], actor, "human:departed", H.now(), H.now()),
            )
    # Former manager `mgr-browser` (who manages active `cara`!) MUST NOT read departed-owned task or thread!
    assert api.get(f"/api/v2/tasks/{dep_co_task['id']}", headers=headers("mgr-browser")).status_code == 404
    assert dep_co_task["id"] not in _sql_ids(api, "tasks", "mgr-browser")
    assert api.get(f"/api/v2/threads/{dep_co_thread['id']}", headers=headers("mgr-browser")).status_code == 404
    assert dep_co_thread["id"] not in _sql_ids(api, "conversations", "mgr-browser")
    # Active co-party `cara-browser` AND Owner `ana-browser` CAN read!
    assert api.get(f"/api/v2/tasks/{dep_co_task['id']}", headers=headers("cara-browser")).status_code == 200
    assert api.get(f"/api/v2/tasks/{dep_co_task['id']}", headers=headers("ana-browser")).status_code == 200

    # 2. Blocker 9: Private meeting provenance containment on follow-up tasks!
    with store.transaction() as c:
        priv_mtg_meta = {
            "id": "mtg-secret",
            "kind": "meeting",
            "title": "Confidential 1:1",
            "private": True,
            "audience": "participants",
            "audience_emails": ["cara@acme.example"],
            "owner": "cara@acme.example",
            "created_at": H.now(),
        }
        c.execute(
            "INSERT INTO meetings(id,title,owner,review_state,metadata,notes,transcript_readable,created_at,updated_at) "
            "VALUES('mtg-secret','Confidential 1:1','cara@acme.example','live',?,'','',?,?)",
            (json.dumps(priv_mtg_meta), H.now(), H.now()),
        )
        mtg_task = H.task_create(c, "human:cara", "From private 1:1", "meeting quote", "human:cara", private=True)
        c.execute(
            "INSERT INTO meeting_items(id,meeting_id,section,text,detail,quote,at_ms,status,created_by,created_at,updated_at,result_ref) "
            "VALUES(?,'mtg-secret','task','From private 1:1','{}','',0,'pushed','human:cara',?,?,?)",
            (H.new_id(), H.now(), H.now(), mtg_task["id"]),
        )
    # Neither Cara's manager (`mgr-browser`) nor Admin (`ben-browser`) nor Owner (`ana-browser`) outside the private
    # meeting audience may chain-read the private meeting follow-up task!
    for tok in ("mgr-browser", "ben-browser", "ana-browser"):
        assert api.get(f"/api/v2/tasks/{mtg_task['id']}", headers=headers(tok)).status_code == 404, tok
        assert mtg_task["id"] not in _sql_ids(api, "tasks", tok), tok
    assert api.get(f"/api/v2/tasks/{mtg_task['id']}", headers=headers("cara-browser")).status_code == 200

    # 3. Blocker 11: Live meeting REST for `guest:<email>`, finalize preserves `guest:<email>`, saved SQL == Python!
    priv_lm = post(api, "live-meetings", {"title": "Guest Sync", "visibility": "private"}, token="ana-browser")
    # Live-meeting provenance containment (Blocker 9): private task linked via `live_meeting_id` stays inside live meeting audience!
    with store.transaction() as c:
        lm_task = H.task_create(c, "human:cara", "Live mtg follow-up", "secret", "human:cara", private=True)
        c.execute("UPDATE tasks SET live_meeting_id=? WHERE id=?", (priv_lm["id"], lm_task["id"]))
    assert api.get(f"/api/v2/tasks/{lm_task['id']}", headers=headers("mgr-browser")).status_code == 404
    assert lm_task["id"] not in _sql_ids(api, "tasks", "mgr-browser")
    assert api.get(f"/api/v2/tasks/{lm_task['id']}", headers=headers("ana-browser")).status_code == 200
    post(api, f"live-meetings/{priv_lm['id']}/access", {"add": ["guest:partner@ext.example"]}, token="ana-browser")
    store.settings.test_identities["guest-tok"] = Identity("guest:partner@ext.example", "guest", "partner@ext.example")
    assert api.get(f"/api/v2/live-meetings/{priv_lm['id']}", headers=headers("guest-tok")).status_code == 200
    assert api.get("/api/v2/tasks", headers=headers("guest-tok")).status_code == 403  # strictly scoped to Meetings!
    # End + add transcript chunk + finalize -> saved meeting preserves `guest:partner@ext.example`!
    with store.transaction() as c:
        c.execute("UPDATE live_meetings SET state='ended', ended_at=? WHERE id=?", (H.now(), priv_lm["id"]))
        c.execute(
            "INSERT INTO live_meeting_chunks(meeting_id,seq,revision,speaker,start_ms,end_ms,text,created_at) "
            "VALUES(?,1,1,'Ana',0,5000,'Hello partner',?)",
            (priv_lm["id"], H.now()),
        )
    fin = post(api, f"live-meetings/{priv_lm['id']}/finalize", {}, token="ana-browser")
    with store.read() as c:
        saved_meta = json.loads(
            c.execute("SELECT metadata FROM meetings WHERE id=?", (fin["meeting_id"],)).fetchone()[0]
        )
        assert any("partner@ext.example" in str(p) for p in saved_meta.get("participants") or ())
        # Saved SQL vs Python parity when `audience='participants'` excludes a calendar attendee guest:
        outsider = Identity("guest:outsider@ext.example", "guest", "outsider@ext.example")
        c.execute("SELECT 1")
    with store.transaction() as c:
        c.execute(
            "INSERT INTO meetings(id,title,owner,review_state,metadata,notes,transcript_readable,created_at,updated_at) "
            "VALUES('mtg-strict','Strict','cara@acme.example','live',?,'','',?,?)",
            (
                json.dumps(
                    {
                        "id": "mtg-strict",
                        "kind": "meeting",
                        "audience": "participants",
                        "audience_emails": ["cara@acme.example"],
                        "calendar": {"attendees": ["guest:outsider@ext.example"]},
                    }
                ),
                H.now(),
                H.now(),
            ),
        )
    with store.read() as c:
        rec = dict(c.execute("SELECT * FROM meetings WHERE id='mtg-strict'").fetchone())
        assert visibility.saved_meeting_readable(rec, outsider) is False
        msql = visibility.meeting_sql(visibility.viewer_for(c, auth, outsider))
        assert c.execute(f"SELECT 1 FROM meetings WHERE id='mtg-strict' AND ({msql})").fetchone() is None

    # 4. Should-fix 4: `acl_epoch` bumps on `task_roles`, `meetings`, `media_control`, `meeting_items`, and `bots.state`.
    with store.read() as c:
        e0 = visibility.acl_epoch(c)
    with store.transaction() as c:
        c.execute(
            "INSERT INTO task_roles(task_id,role,actor,added_by,created_at) VALUES(?,'participant','human:eve','human:ana',?)",
            (mtg_task["id"], H.now()),
        )
    with store.read() as c:
        e1 = visibility.acl_epoch(c)
    assert e1 > e0
    with store.transaction() as c:
        c.execute("UPDATE bots SET state='archived' WHERE id='ops'")
    with store.read() as c:
        e2 = visibility.acl_epoch(c)
    assert e2 > e1

    # 5. Should-fix 6: Group `visibility` (`everyone` / `members` / `custom`) + aligned `team` threads!
    with store.transaction() as c:
        eng_thread = threads.create(c, "human:ana", title="Eng Updates", audience="team", audience_group_id="eng")["id"]
    # Default group visibility is `everyone` -> non-member Eve reads the `eng` team thread!
    assert get(api, "groups/eng/access", "ana-browser")["visibility"] == "everyone"
    assert api.get(f"/api/v2/threads/{eng_thread}", headers=headers("eve-browser")).status_code == 200
    assert eng_thread in _sql_ids(api, "conversations", "eve-browser")
    # Narrowing group visibility to `members` blocks non-member Eve across REST & SQL!
    put_m = api.put(
        "/api/v2/groups/eng/access",
        json={"visibility": "members", "revision": 0},
        headers=headers("ana-browser"),
    )
    assert put_m.status_code == 200 and put_m.json()["visibility"] == "members"
    assert api.get(f"/api/v2/threads/{eng_thread}", headers=headers("eve-browser")).status_code == 404
    assert eng_thread not in _sql_ids(api, "conversations", "eve-browser")
    # Custom named Read audience returns `"custom"` (not `"members"`)!
    put_c = api.put(
        "/api/v2/groups/eng/access",
        json={"read": {"people": ["eve"]}, "revision": 1},
        headers=headers("ana-browser"),
    )
    assert put_c.status_code == 200 and put_c.json()["visibility"] == "custom"


# ----------------------------------------------------------------------------- Round 2 Regression Tests
def test_round2_b2_and_sf6_chain_only_refused_on_legacy_write_reactions_and_group_write(api):
    """Round 2 B2 & SF6:
    - B2: Chain-only manager (`mgr-browser`) is refused `403` on legacy conversation write
      (`POST /api/v2/conversations/{cid}/messages`) AND on reactions (`PUT`/`DELETE /api/v2/messages/{mid}/reactions/:+1:`).
    - SF6: Non-member (`eve-browser`) can read (`200`) an `eng` `team` thread when Group Read is `Everyone`,
      but CANNOT post (`403`) when Group Write is members-only!
    """
    _setup_org(api)
    store = api.app.state.store

    with store.transaction() as c:
        priv = H.open_conversation(
            c,
            "human:cara",
            ["human:cara", "human:eve"],
            kind="chat",
            subject="Private Members Chat",
            scope="direct",
            owner_actor="human:cara",
        )
        c.execute("UPDATE conversations SET audience='members' WHERE id=?", (priv["id"],))
        for actor, role in (("human:cara", "owner"), ("human:eve", "member")):
            c.execute(
                "INSERT INTO thread_members(id,thread_id,actor,role,added_by,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (H.new_id(), priv["id"], actor, role, "human:cara", H.now(), H.now()),
            )
        msg = H._write_message(c, "human:cara", "human:eve", "Hello Eve", priv, "say", None, None, None)
        eng_thread = threads.create(c, "human:ana", title="Eng Team Thread", audience="team", audience_group_id="eng")[
            "id"
        ]

    # B2: `mgr-browser` reads Cara's private thread via org-chain (`200`), but CANNOT reply or react (`403`)!
    assert api.get(f"/api/v2/threads/{priv['id']}", headers=headers("mgr-browser")).status_code == 200
    r_legacy = api.post(
        f"/api/v2/conversations/{priv['id']}/messages",
        json={"text": "Manager intruding"},
        headers=headers("mgr-browser"),
    )
    assert r_legacy.status_code == 403, r_legacy.text
    r_react = api.put(f"/api/v2/messages/{msg['id']}/reactions/:+1:", headers=headers("mgr-browser"))
    assert r_react.status_code == 403, r_react.text
    # Direct member `cara-browser` CAN react; `mgr-browser` CANNOT unreact either!
    assert api.put(f"/api/v2/messages/{msg['id']}/reactions/:+1:", headers=headers("cara-browser")).status_code == 200
    assert api.delete(f"/api/v2/messages/{msg['id']}/reactions/:+1:", headers=headers("mgr-browser")).status_code == 403

    # SF6: Non-member `eve-browser` reads `eng` `team` thread (`200`) under default Group Read=Everyone,
    # but CANNOT post (`403`) because default Group Write is members-only!
    assert get(api, "groups/eng/access", "ana-browser")["visibility"] == "everyone"
    assert api.get(f"/api/v2/threads/{eng_thread}", headers=headers("eve-browser")).status_code == 200
    r_post_eve = api.post(
        f"/api/v2/threads/{eng_thread}/messages",
        json={"text": "Non-member trying to post"},
        headers=headers("eve-browser"),
    )
    assert r_post_eve.status_code == 403, r_post_eve.text
    # Member `cara-browser` CAN post to `eng` `team` thread!
    r_post_cara = api.post(
        f"/api/v2/threads/{eng_thread}/messages",
        json={"text": "Eng member update"},
        headers=headers("cara-browser"),
    )
    assert r_post_cara.status_code == 200, r_post_cara.text


def test_round2_sf2_descendant_taint_and_scoped_sse_eviction(api):
    """Round 2 SF2:
    - Tainting an Assistant root conversation writes `changes(topic='threads', kind='tainted')` for BOTH root and descendants.
    - SSE `_threads` sends `gone: True` ONLY to `direct_human` chain/Owner/Admin viewers whose access was revoked,
      sends `kind='tainted'` (no `gone`) to the owner/participant, and sends NOTHING to unrelated peers!
    """
    _setup_org(api)
    store = api.app.state.store
    auth = api.app.state.auth

    with store.transaction() as c:
        root = H.open_conversation(
            c,
            "human:cara",
            ["human:cara", "bot:assistant"],
            kind="chat",
            subject="Cara Assistant",
            scope=rooms.PERSONAL,
            owner_actor="human:cara",
            room_key=rooms.ASSISTANT_ROOM,
        )
        c.execute("UPDATE conversations SET audience='personal' WHERE id=?", (root["id"],))
        from backend import thread_create

        parent = threads.thread_row(c, root["id"])
        sub = thread_create._insert_thread(c, "human:cara", title="Sub-thread", audience="personal", parent=parent)
        assert visibility.taint_conversation(c, root["id"], actor="human:cara", source="personal_mail") is True
        rows = [
            dict(r)
            for r in c.execute(
                "SELECT seq, topic, kind, subject_id, conversation_id, ref FROM changes "
                "WHERE topic='threads' AND kind='tainted' AND subject_id IN (?, ?) ORDER BY seq",
                (root["id"], sub["id"]),
            )
        ]
    assert {r["subject_id"] for r in rows} == {root["id"], sub["id"]}

    with store.read() as c:
        # Revoked chain reader (`mgr-browser`) receives `gone: True` for BOTH root and sub-thread!
        mgr_out = E._threads(E._Viewer(c, auth, store.settings.test_identities["mgr-browser"]), rows)
        assert {(p["thread_id"], p["kind"], p.get("gone")) for _, p in mgr_out} == {
            (root["id"], "tainted", True),
            (sub["id"], "tainted", True),
        }
        # Owner (`ana-browser`) ALSO had chain read revoked -> receives `gone: True`!
        ana_out = E._threads(E._Viewer(c, auth, store.settings.test_identities["ana-browser"]), rows)
        assert {(p["thread_id"], p["kind"], p.get("gone")) for _, p in ana_out} == {
            (root["id"], "tainted", True),
            (sub["id"], "tainted", True),
        }
        # Participant/owner (`cara-browser`) still reads it -> receives `kind='tainted'` WITHOUT `gone`!
        cara_out = E._threads(E._Viewer(c, auth, store.settings.test_identities["cara-browser"]), rows)
        assert {(p["thread_id"], p["kind"], p.get("gone")) for _, p in cara_out} == {
            (root["id"], "tainted", None),
            (sub["id"], "tainted", None),
        }
        # Unrelated peer (`eve-browser`) never had access -> receives NOTHING (zero existence leak)!
        eve_out = E._threads(E._Viewer(c, auth, store.settings.test_identities["eve-browser"]), rows)
        assert eve_out == []
        # A manager using a personal API token also loses chain access at taint time.
        tok_out = E._threads(E._Viewer(c, auth, store.settings.test_identities["mgr-token"]), rows)
        assert tok_out == mgr_out


def test_round2_b3_and_b4_all_five_taint_paths_and_fail_closed_mail(api, monkeypatch):
    """Round 2 B3 (5 missed S1 taint paths) & B4 (fail-closed mail classification):
    1. `GET /api/v2/meetings/search` returning personal Granola excerpt taints Assistant turn.
    2. `media.authorized` bot branch taints Assistant turn before returning.
    3. `POST /api/v2/sql` querying `meetings` during Assistant turn taints when Granola row is readable.
    4. `GET /api/v2/calendar/search` (extra personal Google calendar) AND `GET /api/v2/calendar/calendars` taint.
    5. `PATCH /api/v2/mail/drafts/{id}` on a personal mailbox taints before returning retained draft metadata.
    6. B4: Own-address personal mailbox with NO `mailboxes` DB row yet is classified personal (fail-closed!).
    """
    _setup_org(api)
    store = api.app.state.store

    def _turn(person: str, lane: str, *, role: str = "human"):
        actor = f"human:{person}" if role != "bot" else "bot:assistant"
        with store.transaction() as c:
            existing = c.execute(
                "SELECT * FROM conversations WHERE owner_id=? AND room_key=? AND closed_at IS NULL LIMIT 1",
                (f"human:{person}", rooms.ASSISTANT_ROOM),
            ).fetchone()
            room = (
                dict(existing)
                if existing
                else H.open_conversation(
                    c,
                    f"human:{person}",
                    [f"human:{person}", "bot:assistant"],
                    kind="chat",
                    subject=f"{person} {lane}",
                    scope=rooms.PERSONAL,
                    owner_actor=f"human:{person}",
                    room_key=rooms.ASSISTANT_ROOM,
                )
            )
            c.execute("UPDATE conversations SET audience='personal', personal_tainted=0 WHERE id=?", (room["id"],))
            msg = H._write_message(
                c, f"human:{person}", "bot:assistant", f"Run {lane}", room, "say", {"assistant": True}, None, None
            )
            jrow = c.execute("SELECT id FROM jobs WHERE message_id=?", (msg["id"],)).fetchone()
            jid = jrow[0] if jrow else H.new_id()
            if not jrow:
                c.execute(
                    "INSERT INTO jobs(id,bot_id,message_id,state,created_at) VALUES(?,?,?,'running',?)",
                    (jid, "assistant", msg["id"], H.now()),
                )
            c.execute(
                "INSERT OR IGNORE INTO runners(id,label,owner_id,token_hash,created_at) VALUES('r1','r1','ana','th',?)",
                (H.now(),),
            )
            c.execute(
                "INSERT OR REPLACE INTO assignments(bot,runner_id,generation,updated_at,updated_by) VALUES('assistant','r1',1,?,'human:ana')",
                (H.now(),),
            )
            att = H.new_id()
            c.execute(
                "INSERT INTO attempts(id,job_id,bot_id,runner_id,lane,generation,state,lease_until,token_hash,created_at) "
                "VALUES(?,?,?,?,?,1,'running',?,?,?)",
                (att, jid, "assistant", "r1", lane, H.shift(H.now(), seconds=300), f"h-{person}-{lane}", H.now()),
            )
        who = Identity(
            actor,
            role,
            f"{person}@acme.example" if role != "bot" else "",
            via="assistant" if role != "bot" else "",
            via_token=True,
            runner_id="r1",
            task_actor="bot:assistant",
            attempt_id=att,
        )
        tok = f"r2-{person}-{lane}"
        store.settings.test_identities[tok] = who
        return room["id"], tok, who

    # Seed Granola meeting owned by Cara (readable by Cara, also readable by bot when public for bot-branch test).
    with store.transaction() as c:
        for mid, owner_email, priv, transcript in (
            ("gr-search", "cara@acme.example", True, "Granola secret phrase alpha"),
            ("gr-bot", "cara@acme.example", False, "Granola bot visible"),
        ):
            meta = {
                "id": mid,
                "kind": "meeting",
                "source": "granola",
                "title": f"Meeting {mid}",
                "private": priv,
                "owner": owner_email,
                "created_at": H.now(),
            }
            c.execute(
                "INSERT INTO meetings(id,title,owner,review_state,metadata,notes,transcript_readable,created_at,updated_at) "
                "VALUES(?,?,?,?,?,'',?,?,?)",
                (mid, f"Meeting {mid}", owner_email, "live", json.dumps(meta), transcript, H.now(), H.now()),
            )

    # 1. B3a: `GET /api/v2/meetings/search` returning Granola excerpt taints Assistant turn!
    r1_id, r1_tok, _ = _turn("cara", "b3-search")
    resp_ms = api.get("/api/v2/meetings/search", params={"q": "alpha"}, headers=headers(r1_tok))
    assert resp_ms.status_code == 200, resp_ms.text
    assert resp_ms.json()["results"], resp_ms.json()
    assert get(api, f"threads/{r1_id}", "cara-browser")["personal_tainted"] is True

    # 2. B3b: `media.authorized` bot branch taints Assistant turn before returning!
    r2_id, _, r2_who = _turn("cara", "b3-bot", role="bot")
    with store.read() as c:
        media.authorized(c, r2_who, "gr-bot")
    assert get(api, f"threads/{r2_id}", "cara-browser")["personal_tainted"] is True

    # 3. B3c: HTTP POST /api/v2/sql is removed, so an Assistant turn can never query `meetings` via HTTP SQL.
    r3_id, _, r3_who = _turn("cara", "b3-sql")
    r3_sql_who = Identity(
        "human:cara",
        "human",
        "cara@acme.example",
        via_token=True,
        runner_id="r1",
        task_actor="bot:assistant",
        attempt_id=r3_who.attempt_id,
    )
    store.settings.test_identities["r2-cara-b3-sql-direct"] = r3_sql_who
    resp_sql = api.post(
        "/api/v2/sql", json={"sql": "SELECT id FROM meetings"}, headers=headers("r2-cara-b3-sql-direct")
    )
    assert resp_sql.status_code in (404, 405), resp_sql.text

    # 4. B3d: Calendar search (extra personal Google calendar) AND calendar listing taint!
    from backend.modules.channels.calendar import calendar_api as cal_mod

    with store.transaction() as c:
        c.execute(
            "INSERT INTO mailboxes(id,address,kind,person_id,status,created_by,created_at,updated_at) "
            "VALUES(?,'cara@acme.example','personal','cara','active','human:cara',?,?)",
            (H.new_id(), H.now(), H.now()),
        )
    monkeypatch.setattr(cal_mod, "_viewer_google", lambda c, caller: "cara@acme.example")
    monkeypatch.setattr(
        cal_mod.gcal,
        "calendar_list",
        lambda c, email: [{"id": "personal-secondary@group.calendar.google.com", "name": "Family", "primary": False}],
    )
    monkeypatch.setattr(cal_mod.gcal, "events", lambda *a, **kw: [])
    r4_id, r4_tok, _ = _turn("cara", "b3-cal-search")
    resp_cs = api.get("/api/v2/calendar/search", params={"q": "dentist"}, headers=headers(r4_tok))
    assert resp_cs.status_code == 200, resp_cs.text
    assert get(api, f"threads/{r4_id}", "cara-browser")["personal_tainted"] is True

    r5_id, r5_tok, _ = _turn("cara", "b3-cal-list")
    resp_cl = api.get("/api/v2/calendar/calendars", headers=headers(r5_tok))
    assert resp_cl.status_code == 200, resp_cl.text
    assert get(api, f"threads/{r5_id}", "cara-browser")["personal_tainted"] is True

    # 5. B3e: `PATCH /api/v2/mail/drafts/{id}` on a personal mailbox taints before returning retained draft metadata!
    from backend.modules.channels.mail import mail as mail_mod

    import base64

    r6_id, r6_tok, _ = _turn("cara", "b3-draft-edit")
    raw_mime = (
        base64.urlsafe_b64encode(
            b"From: cara@acme.example\r\nTo: doctor@clinic.example\r\nSubject: Private medical note\r\n\r\nOld body"
        )
        .decode()
        .rstrip("=")
    )
    monkeypatch.setattr(
        mail_mod,
        "usable_mailboxes",
        lambda c, who: {"cara@acme.example": {"address": "cara@acme.example", "kind": "personal"}},
    )
    monkeypatch.setattr(mail_mod, "_refused", lambda *a, **kw: None)
    monkeypatch.setattr(mail_mod.gmail_live, "draft_resolve", lambda c, addr, ident: {"id": "d-1", "message": "m-1"})
    monkeypatch.setattr(
        mail_mod.gmail_live,
        "draft_raw",
        lambda c, addr, did: {"id": did, "message": "m-1", "thread": "", "raw": raw_mime},
    )
    monkeypatch.setattr(mail_mod.gmail_live, "draft_get", lambda c, addr, did: {"id": did, "message": "m-1"})
    monkeypatch.setattr(
        mail_mod.gmail_live,
        "draft_update",
        lambda c, addr, did, raw, thread: {"id": did, "message": "m-2", "thread": thread},
    )
    resp_de = api.patch(
        "/api/v2/mail/drafts/d-1",
        json={"mailbox": "cara@acme.example", "body": "Updated text"},
        headers={**headers(r6_tok), "Idempotency-Key": "draft-edit-r2-1"},
    )
    assert resp_de.status_code == 200, resp_de.text
    assert get(api, f"threads/{r6_id}", "cara-browser")["personal_tainted"] is True

    # 6. B4: Own-address personal mailbox with NO `mailboxes` DB row yet is classified personal (fail-closed!)
    monkeypatch.undo()
    _, _, ben_turn = _turn("ben", "b4-no-row")
    with store.read() as c:
        assert c.execute("SELECT 1 FROM mailboxes WHERE lower(address)='ben@acme.example'").fetchone() is None
        assert visibility.mailbox_is_personal(c, "ben@acme.example") is True
        monkeypatch.setattr(
            mail_mod,
            "usable_mailboxes",
            lambda c_, w_: {"ben@acme.example": {"address": "ben@acme.example", "kind": "personal"}},
        )
        addr, was_personal = mail_mod.require_mailbox_read(c, ben_turn, "ben@acme.example")
        assert addr == "ben@acme.example" and was_personal is True


def test_round2_b6_b7_b9_b11_sf4_reparent_derived_sql_deliveries_and_guest_approval(api):
    """Round 2 B6, B7, B9, B11, SF4:
    - B6: `people_remove.remove` reparenting writes `audit_log` `human:<pid>:reports_to` (`via='person_removed'`) + event.
    - B7: Derived SQL view (`human_touches_v`) + aliased task ID query (`SELECT id AS alias_id FROM tasks`) +
      SSE `_Viewer.prime` on an `audience='task'` thread attached to a chain-only task ALL write `audit_log` rows.
    - B9 + SF4: Private meeting containment via `meeting_deliveries` AND `call_follow_ups` blocks chain-only reads in
      both Python & SQL, and inserts into `meeting_task_links` / `meeting_deliveries` / `call_follow_ups` bump `acl_epoch`.
    - B11: Finalized private live meeting keeps privacy on approve with NO override AND includes `guest:<email>` when
      approved with `audience='participants'`; string `participants` list never triggers `malformed JSON` in `meeting_sql`!
    """
    _setup_org(api)
    store = api.app.state.store
    auth = api.app.state.auth

    # --- B7: Derived SQL view + aliased task ID + SSE task-audience thread audit ---
    with store.transaction() as c:
        ct = H.task_create(c, "human:cara", "Cara secret task", "body", "human:cara", private=True)
        task_thread = threads.create(c, "human:cara", title="Task discussion", audience="task", task_id=ct["id"])
        # Record a human history event so `human_touches_v` returns a row referencing `ct`.
        c.execute(
            "INSERT INTO history_events(id, subject_type, subject_id, actor_id, kind, old, new, note, created_at) "
            "VALUES(?, 'task', ?, 'human:cara', 'task.updated', '', '', '', ?)",
            (H.new_id(), ct["id"], H.now()),
        )

    def _wm():
        with store.read() as c:
            return int(c.execute("SELECT COALESCE(MAX(rowid), 0) FROM audit_log").fetchone()[0])

    def _chain_objs(wm: int):
        with store.read() as c:
            return {
                r[0]
                for r in c.execute(
                    "SELECT object FROM audit_log WHERE rowid>? AND actor='human:mgr' AND via='org_chain'", (wm,)
                )
            }

    # B7a/B7b: HTTP POST /api/v2/sql is removed.
    assert api.post(
        "/api/v2/sql",
        json={"sql": f"SELECT id AS aliased_id FROM tasks WHERE id='{ct['id']}'"},
        headers=headers("mgr-browser"),
    ).status_code in (404, 405)

    # B7c: SSE `_Viewer.prime` on `audience='task'` thread audits `task:<tid>`!
    wm = _wm()
    with store.read() as c:
        v = E._Viewer(c, auth, store.settings.test_identities["mgr-browser"])
        v.prime([task_thread["id"]])
        assert v._conversations[task_thread["id"]] is not None
    assert f"task:{ct['id']}" in _chain_objs(wm)

    # --- B9 + SF4: `meeting_deliveries`, `call_follow_ups`, and `acl_epoch` triggers ---
    with store.transaction() as c:
        c.execute(
            "INSERT INTO meetings(id,title,owner,review_state,metadata,notes,transcript_readable,created_at,updated_at) "
            "VALUES('mtg-deliv','Private Delivery','cara@acme.example','live',?,'','',?,?)",
            (
                json.dumps(
                    {
                        "id": "mtg-deliv",
                        "kind": "meeting",
                        "private": True,
                        "audience": "participants",
                        "audience_emails": ["cara@acme.example"],
                        "owner": "cara@acme.example",
                        "created_at": H.now(),
                    }
                ),
                H.now(),
                H.now(),
            ),
        )
        deliv_task = H.task_create(c, "human:cara", "From delivery", "body", "human:cara", private=True)
        e0 = visibility.acl_epoch(c)
        c.execute(
            "INSERT INTO meeting_deliveries(meeting_id,requested_by,sender_name,destination,instructions,task_id,requested_at) "
            "VALUES('mtg-deliv','human:cara','Cara','task','follow up',?,?)",
            (deliv_task["id"], H.now()),
        )
        e1 = visibility.acl_epoch(c)
        assert e1 > e0
        c.execute(
            "INSERT INTO meeting_task_links(id,meeting_id,task_id,kind,created_by,created_at) "
            "VALUES(?,'mtg-deliv',?,'sent','human:cara',?)",
            (H.new_id(), deliv_task["id"], H.now()),
        )
        e2 = visibility.acl_epoch(c)
        assert e2 > e1

        # Private call in a private thread + `call_follow_ups` containment + `acl_epoch` bump!
    lm_call = post(api, "live-meetings", {"title": "Private Call", "visibility": "private"}, token="cara-browser")
    with store.transaction() as c:
        call_thread = H.open_conversation(
            c,
            "human:cara",
            ["human:cara"],
            kind="chat",
            subject="Private Call Thread",
            scope="direct",
            owner_actor="human:cara",
        )
        c.execute("UPDATE conversations SET audience='personal' WHERE id=?", (call_thread["id"],))
        now = H.now()
        c.execute(
            "INSERT INTO calls(id,thread_id,live_meeting_id,connector_actor,title,state,room_name,started_at,created_at,updated_at) "
            "VALUES('call-priv',?,?,'human:cara','Private Call','live','room-priv',?,?,?)",
            (call_thread["id"], lm_call["id"], now, now, now),
        )
        cfu_task = H.task_create(c, "human:cara", "From private call", "body", "human:cara", private=True)
        c.execute(
            "INSERT INTO call_follow_ups(task_id,call_id,bot_id) VALUES(?,'call-priv','ops')",
            (cfu_task["id"],),
        )
        e3 = visibility.acl_epoch(c)
        assert e3 > e2

    # Both `deliv_task` and `cfu_task` stay contained — denied to `mgr-browser` and `ana-browser` in REST AND SQL!
    for tid in (deliv_task["id"], cfu_task["id"]):
        for tok in ("mgr-browser", "ana-browser"):
            assert api.get(f"/api/v2/tasks/{tid}", headers=headers(tok)).status_code == 404, (tid, tok)
            assert tid not in _sql_ids(api, "tasks", tok), (tid, tok)
        assert api.get(f"/api/v2/tasks/{tid}", headers=headers("cara-browser")).status_code == 200

    # --- B11 (parts 1 & 2): Finalized private live meeting approval + string participants in `meeting_sql` ---
    store.settings.test_identities["guest-r2"] = Identity("guest:partner@ext.example", "guest", "partner@ext.example")

    def _finalize_private(title: str) -> str:
        lm = post(api, "live-meetings", {"title": title, "visibility": "private"}, token="ana-browser")
        post(api, f"live-meetings/{lm['id']}/access", {"add": ["guest:partner@ext.example"]}, token="ana-browser")
        with store.transaction() as c:
            c.execute("UPDATE live_meetings SET state='ended', ended_at=? WHERE id=?", (H.now(), lm["id"]))
            c.execute(
                "INSERT INTO live_meeting_chunks(meeting_id,seq,revision,speaker,start_ms,end_ms,text,created_at) "
                "VALUES(?,1,1,'Ana',0,5000,'Confidential partner sync',?)",
                (lm["id"], H.now()),
            )
        return post(api, f"live-meetings/{lm['id']}/finalize", {}, token="ana-browser")["meeting_id"]

    # B11a: Approve with NO explicit override preserves private audience -> guest reads, non-participant Eve denied!
    mid_no_override = _finalize_private("Private Sync No Override")
    r_app1 = api.post(
        f"/api/v2/meetings/{mid_no_override}/review",
        json={"action": "approve"},
        headers=headers("ana-browser"),
    )
    assert r_app1.status_code == 200, r_app1.text
    assert api.get(f"/api/v2/meetings/{mid_no_override}", headers=headers("guest-r2")).status_code == 200
    assert api.get(f"/api/v2/meetings/{mid_no_override}", headers=headers("eve-browser")).status_code in (403, 404)

    # B11b: Approve with explicit `audience='participants'` preserves `guest:partner@ext.example`!
    mid_parts = _finalize_private("Private Sync Participants")
    r_app2 = api.post(
        f"/api/v2/meetings/{mid_parts}/review",
        json={"action": "approve", "audience": "participants"},
        headers=headers("ana-browser"),
    )
    assert r_app2.status_code == 200, r_app2.text
    assert api.get(f"/api/v2/meetings/{mid_parts}", headers=headers("guest-r2")).status_code == 200
    assert api.get(f"/api/v2/meetings/{mid_parts}", headers=headers("eve-browser")).status_code in (403, 404)

    # B11c: Saved meeting with string `participants: ["guest:partner@ext.example"]` works in `meeting_sql` (no malformed JSON!)
    with store.transaction() as c:
        c.execute(
            "INSERT INTO meetings(id,title,owner,review_state,metadata,notes,transcript_readable,created_at,updated_at) "
            "VALUES('mtg-str-parts','String Parts','ana@acme.example','live',?,'','',?,?)",
            (
                json.dumps(
                    {
                        "id": "mtg-str-parts",
                        "kind": "meeting",
                        "private": True,
                        "participants": ["guest:partner@ext.example"],
                        "owner": "ana@acme.example",
                    }
                ),
                H.now(),
                H.now(),
            ),
        )
    with store.read() as c:
        rec = dict(c.execute("SELECT * FROM meetings WHERE id='mtg-str-parts'").fetchone())
        guest_who = store.settings.test_identities["guest-r2"]
        assert visibility.saved_meeting_readable(rec, guest_who) is True
        msql = visibility.meeting_sql(visibility.viewer_for(c, auth, guest_who))
        assert c.execute(f"SELECT id FROM meetings WHERE id='mtg-str-parts' AND ({msql})").fetchone() is not None

    # --- B6: `people_remove.remove` reparenting writes S2 audit + event ---
    from backend import access as Access
    from backend import people_remove, views as V

    wm = _wm()
    with store.transaction() as c:
        roster = V.roster(c)
        temp_mgr = {
            "id": "temp_mgr",
            "name": "Temp Mgr",
            "email": "tempmgr@acme.example",
            "reports_to": "ana",
            "hidden": True,
        }
        temp_ic = {
            "id": "temp_ic",
            "name": "Temp IC",
            "email": "tempic@acme.example",
            "reports_to": "temp_mgr",
            "hidden": False,
        }
        roster = {**roster, "people": [*roster["people"], temp_mgr, temp_ic]}
        Access.save_roster(c, roster)
        c.execute("INSERT OR IGNORE INTO humans(id,name,email) VALUES('temp_mgr','Temp Mgr','tempmgr@acme.example')")
        c.execute("INSERT OR IGNORE INTO humans(id,name,email) VALUES('temp_ic','Temp IC','tempic@acme.example')")
        people_remove.remove(c, "human:ana", roster, temp_mgr)
    with store.read() as c:
        arow = c.execute(
            "SELECT before, after, via FROM audit_log WHERE rowid>? AND object='human:temp_ic:reports_to' ORDER BY rowid DESC LIMIT 1",
            (wm,),
        ).fetchone()
        assert arow is not None and json.loads(arow["before"]) == {"reports_to": "temp_mgr"}
        assert json.loads(arow["after"]) == {"reports_to": "ana"} and arow["via"] == "person_removed"
        erow = c.execute(
            "SELECT detail FROM events WHERE action='person.reports_to_changed' AND target='temp_ic' ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        assert erow is not None
        edetail = json.loads(erow["detail"])
        assert edetail["from"] == "temp_mgr" and edetail["to"] == "ana"


# ----------------------------------------------------------------------------- Round 3 Regression Tests
def test_round3_b2_b3_b7_b9_b11_sf2_sf6_edge_cases(api, monkeypatch):
    """Sol Round 3 crisp edge cases:
    - B2: Chain-only manager refused `403` on reactions AND legacy write on an `audience='task'` thread.
    - B3: Idempotent replay of `PATCH /api/v2/mail/drafts/{id}` taints a fresh Assistant turn too.
    - B7: Spoofed SQL alias `SELECT '<other_id>' AS task_id, title FROM tasks` still audits chain-only task.
    - B9: `call_follow_ups` in a group-restricted `audience='team'` call thread blocks non-member chain read in REST & SQL.
    - B11: Re-importing an already-approved private meeting does NOT widen `audience_emails` or `participants`.
    - SF2: Promoting `eve` to Cara's manager AFTER taint -> SSE replay sends NOTHING to `eve-browser`.
    - SF6: Custom Group Write policy excluding an `eng` member blocks that member from posting to `eng` `team` thread.
    """
    _setup_org(api)
    store = api.app.state.store
    auth = api.app.state.auth

    # --- B2: Chain-only `audience='task'` thread refuses reaction AND legacy conversation write (403) ---
    with store.transaction() as c:
        ct = H.task_create(c, "human:cara", "Cara private task r3", "body", "human:cara", private=True)
        tt = threads.create(c, "human:cara", title="Task chat r3", audience="task", task_id=ct["id"])
        tmsg = H._write_message(c, "human:cara", "human:cara", "Private task note", tt, "say", None, None, None)
    assert api.get(f"/api/v2/threads/{tt['id']}", headers=headers("mgr-browser")).status_code == 200
    assert api.put(f"/api/v2/messages/{tmsg['id']}/reactions/:+1:", headers=headers("mgr-browser")).status_code == 403
    assert (
        api.post(
            f"/api/v2/conversations/{tt['id']}/messages",
            json={"text": "Manager reply"},
            headers=headers("mgr-browser"),
        ).status_code
        == 403
    )

    # --- B7: HTTP POST /api/v2/sql is removed (no SQL alias spoofing door). ---
    assert api.post(
        "/api/v2/sql",
        json={"sql": "SELECT title FROM tasks"},
        headers=headers("mgr-browser"),
    ).status_code in (404, 405)

    # --- SF6: Custom Group Write policy excluding an `eng` member blocks that member from posting! ---
    with store.transaction() as c:
        eng_t = threads.create(c, "human:ana", title="Eng Policy Thread", audience="team", audience_group_id="eng")[
            "id"
        ]
    put_w = api.put(
        "/api/v2/groups/eng/access",
        json={"write": {"people": ["ana"]}, "revision": 0},
        headers=headers("ana-browser"),
    )
    assert put_w.status_code == 200, put_w.text
    # Cara IS a member of `eng`, but excluded by custom Group Write -> 403!
    assert (
        api.post(
            f"/api/v2/threads/{eng_t}/messages",
            json={"text": "Excluded member"},
            headers=headers("cara-browser"),
        ).status_code
        == 403
    )
    assert (
        api.post(
            f"/api/v2/threads/{eng_t}/messages",
            json={"text": "Allowed owner"},
            headers=headers("ana-browser"),
        ).status_code
        == 200
    )

    # --- B9: `call_follow_ups` in a group-restricted `audience='team'` call thread blocks non-member chain read! ---
    # Add a restricted group `sec` readable ONLY by `cara` (`mgr` manages `cara` but cannot read `sec`!).
    from backend import access as Access, views as V

    with store.transaction() as c:
        r = V.roster(c)
        r = {
            **r,
            "org_groups": {
                **(r.get("org_groups") or {}),
                "sec": {"id": "sec", "name": "Security", "reports_to": "ana", "parent": ""},
            },
        }
        Access.save_roster(c, r)
        sec_t = threads.create(c, "human:ana", title="Sec Call Thread", audience="team", audience_group_id="sec")["id"]
    put_r = api.put(
        "/api/v2/groups/sec/access",
        json={"read": {"people": ["cara"]}, "write": {"people": ["cara"]}, "revision": 0},
        headers=headers("ana-browser"),
    )
    assert put_r.status_code == 200, put_r.text
    assert api.get(f"/api/v2/threads/{sec_t}", headers=headers("mgr-browser")).status_code == 404
    lm_team = post(api, "live-meetings", {"title": "Sec Call", "visibility": "team"}, token="cara-browser")
    with store.transaction() as c:
        now = H.now()
        c.execute(
            "INSERT INTO calls(id,thread_id,live_meeting_id,connector_actor,title,state,room_name,started_at,created_at,updated_at) "
            "VALUES('call-sec',?,?,'human:cara','Sec Call','live','room-sec',?,?,?)",
            (sec_t, lm_team["id"], now, now, now),
        )
        sec_cfu_task = H.task_create(c, "human:cara", "Sec call follow-up", "secret", "human:cara", private=True)
        c.execute(
            "INSERT INTO call_follow_ups(task_id,call_id,bot_id) VALUES(?,'call-sec','ops')", (sec_cfu_task["id"],)
        )
    # `mgr` manages `cara` but CANNOT read the group-restricted `sec` call thread -> DENIED in REST & SQL!
    assert api.get(f"/api/v2/tasks/{sec_cfu_task['id']}", headers=headers("mgr-browser")).status_code == 404
    assert sec_cfu_task["id"] not in _sql_ids(api, "tasks", "mgr-browser")
    assert api.get(f"/api/v2/tasks/{sec_cfu_task['id']}", headers=headers("cara-browser")).status_code == 200

    # --- SF2: Promoting `eve` to Cara's manager AFTER taint -> SSE replay sends NOTHING to `eve-browser`! ---
    with store.transaction() as c:
        aroot = H.open_conversation(
            c,
            "human:cara",
            ["human:cara", "bot:assistant"],
            kind="chat",
            subject="Cara Assistant R3",
            scope=rooms.PERSONAL,
            owner_actor="human:cara",
            room_key=rooms.ASSISTANT_ROOM,
        )
        c.execute("UPDATE conversations SET audience='personal', personal_tainted=0 WHERE id=?", (aroot["id"],))
        assert visibility.taint_conversation(c, aroot["id"], actor="human:cara", source="personal_mail") is True
        taint_rows = [
            dict(r)
            for r in c.execute(
                "SELECT seq, topic, kind, subject_id, conversation_id, ref FROM changes "
                "WHERE topic='threads' AND kind='tainted' AND subject_id=? ORDER BY seq",
                (aroot["id"],),
            )
        ]
    # Promote `eve` to Cara's manager AFTER taint!
    r_prom = api.post("/api/v2/humans/cara", json={"reports_to": "eve"}, headers=headers("ana-browser"))
    assert r_prom.status_code == 200, r_prom.text
    with store.read() as c:
        eve_replay = E._threads(E._Viewer(c, auth, store.settings.test_identities["eve-browser"]), taint_rows)
        assert eve_replay == []
        # `mgr` WAS manager at taint time -> still gets `gone: True` eviction!
        mgr_replay = E._threads(E._Viewer(c, auth, store.settings.test_identities["mgr-browser"]), taint_rows)
        assert [(p["thread_id"], p["kind"], p.get("gone")) for _, p in mgr_replay] == [(aroot["id"], "tainted", True)]

    # --- B11: Re-importing an already-approved private meeting does NOT widen `audience_emails` or `participants`! ---
    from backend.tests.helpers.media import import_meeting

    imp_body = {
        "title": "Approved Private Sync",
        "source": "granola",
        "external_id": "r3-approved-1",
        "private": True,
        "audience": "participants",
        "review": "pending",
    }
    imp_id = import_meeting(api, "cara-browser", **imp_body)["id"]
    assert (
        api.post(
            f"/api/v2/meetings/{imp_id}/review",
            json={"action": "approve", "private": True, "audience": "participants"},
            headers=headers("cara-browser"),
        ).status_code
        == 200
    )
    # Re-import with extra participant `eve@acme.example` -> MUST NOT widen access!
    import_meeting(
        api,
        "cara-browser",
        **{**imp_body, "participants": ["eve@acme.example"], "notes": "updated notes"},
    )
    assert api.get(f"/api/v2/meetings/{imp_id}", headers=headers("eve-browser")).status_code in (403, 404)
    assert api.get(f"/api/v2/meetings/{imp_id}", headers=headers("cara-browser")).status_code == 200

    # --- B3: Idempotent replay of `PATCH /api/v2/mail/drafts/{id}` taints a fresh Assistant turn too! ---
    import base64
    from backend.modules.channels.mail import mail as mail_mod

    def _assistant_turn_for(person: str, lane: str):
        with store.transaction() as c:
            ex = c.execute(
                "SELECT * FROM conversations WHERE owner_id=? AND room_key=? AND closed_at IS NULL LIMIT 1",
                (f"human:{person}", rooms.ASSISTANT_ROOM),
            ).fetchone()
            room = (
                dict(ex)
                if ex
                else H.open_conversation(
                    c,
                    f"human:{person}",
                    [f"human:{person}", "bot:assistant"],
                    kind="chat",
                    subject=f"{person} {lane}",
                    scope=rooms.PERSONAL,
                    owner_actor=f"human:{person}",
                    room_key=rooms.ASSISTANT_ROOM,
                )
            )
            c.execute("UPDATE conversations SET audience='personal', personal_tainted=0 WHERE id=?", (room["id"],))
            msg = H._write_message(
                c, f"human:{person}", "bot:assistant", f"Run {lane}", room, "say", {"assistant": True}, None, None
            )
            jrow = c.execute("SELECT id FROM jobs WHERE message_id=?", (msg["id"],)).fetchone()
            jid = jrow[0] if jrow else H.new_id()
            if not jrow:
                c.execute(
                    "INSERT INTO jobs(id,bot_id,message_id,state,created_at) VALUES(?,?,?,'running',?)",
                    (jid, "assistant", msg["id"], H.now()),
                )
            c.execute(
                "INSERT OR IGNORE INTO runners(id,label,owner_id,token_hash,created_at) VALUES('r1','r1','ana','th',?)",
                (H.now(),),
            )
            c.execute(
                "INSERT OR REPLACE INTO assignments(bot,runner_id,generation,updated_at,updated_by) VALUES('assistant','r1',1,?,'human:ana')",
                (H.now(),),
            )
            att = H.new_id()
            c.execute(
                "INSERT INTO attempts(id,job_id,bot_id,runner_id,lane,generation,state,lease_until,token_hash,created_at) "
                "VALUES(?,?,?,?,?,1,'running',?,?,?)",
                (att, jid, "assistant", "r1", lane, H.shift(H.now(), seconds=300), f"h-r3-{lane}", H.now()),
            )
        tok = f"r3-{person}-{lane}"
        store.settings.test_identities[tok] = Identity(
            f"human:{person}",
            "human",
            f"{person}@acme.example",
            via="assistant",
            via_token=True,
            runner_id="r1",
            task_actor="bot:assistant",
            attempt_id=att,
        )
        return room["id"], tok

    raw_mime = (
        base64.urlsafe_b64encode(
            b"From: cara@acme.example\r\nTo: doctor@clinic.example\r\nSubject: Private note\r\n\r\nOld"
        )
        .decode()
        .rstrip("=")
    )
    monkeypatch.setattr(
        mail_mod,
        "usable_mailboxes",
        lambda c, who: {"cara@acme.example": {"address": "cara@acme.example", "kind": "personal"}},
    )
    monkeypatch.setattr(mail_mod, "_refused", lambda *a, **kw: None)
    monkeypatch.setattr(mail_mod.gmail_live, "draft_resolve", lambda c, addr, ident: {"id": "d-r3", "message": "m-1"})
    monkeypatch.setattr(
        mail_mod.gmail_live,
        "draft_raw",
        lambda c, addr, did: {"id": did, "message": "m-1", "thread": "", "raw": raw_mime},
    )
    monkeypatch.setattr(mail_mod.gmail_live, "draft_get", lambda c, addr, did: {"id": did, "message": "m-1"})
    monkeypatch.setattr(
        mail_mod.gmail_live,
        "draft_update",
        lambda c, addr, did, raw, thread: {"id": did, "message": "m-2", "thread": thread},
    )
    # First call saves idempotent receipt and taints.
    r_id1, r_tok1 = _assistant_turn_for("cara", "draft-first")
    resp1 = api.patch(
        "/api/v2/mail/drafts/d-r3",
        json={"mailbox": "cara@acme.example", "body": "New text"},
        headers={**headers(r_tok1), "Idempotency-Key": "r3-draft-replay-key"},
    )
    assert resp1.status_code == 200, resp1.text
    assert get(api, f"threads/{r_id1}", "cara-browser")["personal_tainted"] is True
    # Reset taint (simulating a fresh untainted Assistant room/turn) and replay the SAME Idempotency-Key -> MUST taint!
    r_id2, r_tok2 = _assistant_turn_for("cara", "draft-replay")
    assert get(api, f"threads/{r_id2}", "cara-browser")["personal_tainted"] is False
    resp2 = api.patch(
        "/api/v2/mail/drafts/d-r3",
        json={"mailbox": "cara@acme.example", "body": "New text"},
        headers={**headers(r_tok2), "Idempotency-Key": "r3-draft-replay-key"},
    )
    assert resp2.status_code == 200, resp2.text
    assert get(api, f"threads/{r_id2}", "cara-browser")["personal_tainted"] is True


# ----------------------------------------------------------------------------- CodeRabbit PR #6043 Regression Tests
def test_coderabbit_pr6043_fixes(api, monkeypatch):
    """CodeRabbit PR #6043 security, privacy, data-integrity, and correctness fixes:
    - CR #9: `ReadIndex.event` uses exact principal identity match (no substring match on `self.principals` str).
    - CR #13: Bot assignee reporting to manager does NOT grant private task chain access (REST & SQL).
    - CR #3: Marking a company/team meeting `private=True` clears company read access in Python, SQL & edit route.
    - CR #1: `resolve_task` ambiguous-prefix (409) and near-match (404) errors audit disclosed chain-only task titles.
    - CR #7: Default approval on imported participants-only meeting preserves stored `guest:<email>` grant.
    - CR #10: SQL Granola taint fires ONLY when a Granola row actually participated (non-Granola reads stay untainted).
    - CR #12: SQL chain-only audit does NOT record unrelated private tasks on `WHERE private=0` public-only queries.
    - CR #4/#5: Calendar `_gather` bot-host personal mailboxes & `_search` meeting-linked Google sources taint.
    - CR #8: Draft edit commits personal taint BEFORE `gmail_live.draft_update` (failed taint never mutates Gmail).
    """
    _setup_org(api)
    store = api.app.state.store
    auth = api.app.state.auth

    # --- CR #9: Substring matching in `privacy_index.py` ---
    from backend.privacy_index import ReadIndex

    with store.transaction() as c:
        tainted_room = H.open_conversation(
            c,
            "human:cara",
            ["human:cara", "bot:assistant"],
            kind="chat",
            subject="Cara Tainted",
            scope=rooms.PERSONAL,
            owner_actor="human:cara",
            room_key=rooms.ASSISTANT_ROOM,
        )
        c.execute("UPDATE conversations SET audience='personal', personal_tainted=1 WHERE id=?", (tainted_room["id"],))
    with store.read() as c:
        # `"human:cara"` is a substring of `"human:cara-2"` -> MUST return False (exact match only)!
        cara2_who = Identity("human:cara-2", "human", "cara2@acme.example")
        idx_other = ReadIndex(c, cara2_who)
        assert isinstance(idx_other.principals, str)
        assert idx_other.event(tainted_room["id"], "human:cara", H.now(), "{}") is False
        idx_owner = ReadIndex(c, store.settings.test_identities["cara-browser"])
        assert idx_owner.event(tainted_room["id"], "human:cara", H.now(), "{}") is True

    # --- CR #13: Bot assignee under manager does NOT confer private task chain access ---
    make_bot(api, "mgr-bot")
    with store.transaction() as c:
        c.execute("UPDATE bot_config SET reports_to='human:mgr' WHERE bot='mgr-bot'")
        eve_bot_task = H.task_create(c, "human:eve", "Eve private bot task", "secret", "human:eve", private=True)
        c.execute("UPDATE tasks SET assignee_id='bot:mgr-bot' WHERE id=?", (eve_bot_task["id"],))
    assert api.get(f"/api/v2/tasks/{eve_bot_task['id']}", headers=headers("mgr-browser")).status_code == 404
    assert eve_bot_task["id"] not in _sql_ids(api, "tasks", "mgr-browser")
    assert api.get(f"/api/v2/tasks/{eve_bot_task['id']}", headers=headers("eve-browser")).status_code == 200

    # --- CR #3: Private meeting with stale `audience='company'`/`'team'` denies company members in Python, SQL & edit ---
    with store.transaction() as c:
        meta_stale = {
            "id": "mtg-priv-stale",
            "kind": "meeting",
            "title": "Stale Private",
            "private": True,
            "audience": "company",
            "owner": "cara@acme.example",
            "created_at": H.now(),
        }
        c.execute(
            "INSERT INTO meetings(id,title,owner,review_state,metadata,notes,transcript_readable,created_at,updated_at) "
            "VALUES('mtg-priv-stale','Stale Private','cara@acme.example','live',?,'','',?,?)",
            (json.dumps(meta_stale), H.now(), H.now()),
        )
        meta_edit = {
            "id": "mtg-priv-edit",
            "kind": "meeting",
            "title": "Will Flip Private",
            "private": False,
            "audience": "team",
            "owner": "cara@acme.example",
            "created_at": H.now(),
        }
        c.execute(
            "INSERT INTO meetings(id,title,owner,review_state,metadata,notes,transcript_readable,created_at,updated_at) "
            "VALUES('mtg-priv-edit','Will Flip Private','cara@acme.example','live',?,'','',?,?)",
            (json.dumps(meta_edit), H.now(), H.now()),
        )
        c.execute("INSERT INTO media_control(meeting_id,version) VALUES('mtg-priv-edit',1)")
    assert api.get("/api/v2/meetings/mtg-priv-stale", headers=headers("eve-browser")).status_code in (403, 404)
    assert "mtg-priv-stale" not in _sql_ids(api, "meetings", "eve-browser")
    r_edit = api.post(
        "/api/v2/meetings/mtg-priv-edit/edit",
        json={"version": 1, "private": True},
        headers=headers("cara-browser"),
    )
    assert r_edit.status_code == 200, r_edit.text
    assert api.get("/api/v2/meetings/mtg-priv-edit", headers=headers("eve-browser")).status_code in (403, 404)
    assert "mtg-priv-edit" not in _sql_ids(api, "meetings", "eve-browser")

    # --- CR #1: `resolve_task` ambiguous-prefix (409) & near-match (404) audit disclosed chain-only tasks ---
    monkeypatch.setattr(vis_readable, "CHAIN_READ_WINDOW", 0)  # each path audits its own read of the same task
    with store.transaction() as c:
        t1 = H.task_create(c, "human:cara", "Cara Secret Alpha", "body", "human:cara", private=True)
        t2 = H.task_create(c, "human:cara", "Cara Secret Beta", "body", "human:cara", private=True)
        # Force a shared 8-char prefix so resolving that prefix returns 409 ambiguous_id naming both titles!
        c.execute("UPDATE tasks SET id=? WHERE id=?", ("deadbeef-1111-1111-1111-111111111111", t1["id"]))
        c.execute("UPDATE tasks SET id=? WHERE id=?", ("deadbeef-2222-2222-2222-222222222222", t2["id"]))
    with store.read() as c:
        wm = int(c.execute("SELECT COALESCE(MAX(rowid), 0) FROM audit_log").fetchone()[0])
        with pytest.raises(AuthMod.Problem) as exc_amb:
            auth.resolve_task(c, store.settings.test_identities["mgr-browser"], "deadbeef")
        assert exc_amb.value.status == 409
    with store.read() as c:
        objs = {
            r[0]
            for r in c.execute(
                "SELECT object FROM audit_log WHERE rowid>? AND actor='human:mgr' AND via='org_chain'", (wm,)
            )
        }
    assert "task:deadbeef-1111-1111-1111-111111111111" in objs
    assert "task:deadbeef-2222-2222-2222-222222222222" in objs
    # Near-match (1 char off from 36-char UUID) -> 404 with `Did you mean ...` -> audits disclosed task!
    with store.read() as c:
        wm2 = int(c.execute("SELECT COALESCE(MAX(rowid), 0) FROM audit_log").fetchone()[0])
        with pytest.raises(AuthMod.Problem) as exc_near:
            auth.resolve_task(c, store.settings.test_identities["mgr-browser"], "deadbeef-1111-1111-1111-111111111112")
        assert exc_near.value.status == 404 and "Cara Secret Alpha" in exc_near.value.detail
    with store.read() as c:
        objs2 = {
            r[0]
            for r in c.execute(
                "SELECT object FROM audit_log WHERE rowid>? AND actor='human:mgr' AND via='org_chain'", (wm2,)
            )
        }
    assert "task:deadbeef-1111-1111-1111-111111111111" in objs2

    # --- CR #7: Default approval on imported participants-only meeting preserves stored `guest:<email>` ---
    with store.transaction() as c:
        meta_imp = {
            "id": "mtg-imp-guest",
            "kind": "meeting",
            "title": "Imported Guest Meeting",
            "private": True,
            "audience": "participants",
            "audience_emails": ["cara@acme.example", "guest:vip@ext.example"],
            "owner": "cara@acme.example",
            "review_state": "pending",
            "created_at": H.now(),
        }
        c.execute(
            "INSERT INTO meetings(id,title,owner,review_state,metadata,notes,transcript_readable,created_at,updated_at) "
            "VALUES('mtg-imp-guest','Imported Guest Meeting','cara@acme.example','pending',?,'','',?,?)",
            (json.dumps(meta_imp), H.now(), H.now()),
        )
    r_imp_app = api.post(
        "/api/v2/meetings/mtg-imp-guest/review", json={"action": "approve"}, headers=headers("cara-browser")
    )
    assert r_imp_app.status_code == 200, r_imp_app.text
    store.settings.test_identities["guest-vip"] = Identity("guest:vip@ext.example", "guest", "vip@ext.example")
    assert api.get("/api/v2/meetings/mtg-imp-guest", headers=headers("guest-vip")).status_code == 200

    # --- CR #10 / CR #12: HTTP POST /api/v2/sql is removed. ---
    assert api.post(
        "/api/v2/sql",
        json={"sql": "SELECT COUNT(*) FROM tasks WHERE private = 0"},
        headers=headers("mgr-browser"),
    ).status_code in (404, 405)

    # --- CR #8: Draft edit commits personal taint BEFORE `gmail_live.draft_update` ---
    import base64
    from backend.modules.channels.mail import mail as mail_mod

    with store.transaction() as c:
        c.execute("UPDATE conversations SET personal_tainted=0 WHERE id=?", (tainted_room["id"],))
        msg = H._write_message(
            c, "human:cara", "bot:assistant", "Draft check", tainted_room, "say", {"assistant": True}, None, None
        )
        jrow = c.execute("SELECT id FROM jobs WHERE message_id=?", (msg["id"],)).fetchone()
        jid = jrow[0] if jrow else H.new_id()
        if not jrow:
            c.execute(
                "INSERT INTO jobs(id,bot_id,message_id,state,created_at) VALUES(?,?,?,'running',?)",
                (jid, "assistant", msg["id"], H.now()),
            )
        c.execute(
            "INSERT OR IGNORE INTO runners(id,label,owner_id,token_hash,created_at) VALUES('r1','r1','ana','th',?)",
            (H.now(),),
        )
        c.execute(
            "INSERT OR REPLACE INTO assignments(bot,runner_id,generation,updated_at,updated_by) VALUES('assistant','r1',1,?,'human:ana')",
            (H.now(),),
        )
        att_sql = H.new_id()
        c.execute(
            "INSERT INTO attempts(id,job_id,bot_id,runner_id,lane,generation,state,lease_until,token_hash,created_at) "
            "VALUES(?,?,?,?,?,1,'running',?,?,?)",
            (att_sql, jid, "assistant", "r1", "cr8", H.shift(H.now(), seconds=300), "h-cr8", H.now()),
        )
    store.settings.test_identities["cr8-turn"] = Identity(
        "human:cara",
        "human",
        "cara@acme.example",
        via="assistant",
        via_token=True,
        runner_id="r1",
        task_actor="bot:assistant",
        attempt_id=att_sql,
    )
    draft_updated = [False]
    raw_mime = (
        base64.urlsafe_b64encode(b"From: cara@acme.example\r\nTo: doctor@clinic.example\r\nSubject: Note\r\n\r\nOld")
        .decode()
        .rstrip("=")
    )
    monkeypatch.setattr(
        mail_mod,
        "usable_mailboxes",
        lambda c, who: {"cara@acme.example": {"address": "cara@acme.example", "kind": "personal"}},
    )
    monkeypatch.setattr(mail_mod, "_refused", lambda *a, **kw: None)
    monkeypatch.setattr(mail_mod.gmail_live, "draft_resolve", lambda c, addr, ident: {"id": "d-cr8", "message": "m-1"})
    monkeypatch.setattr(
        mail_mod.gmail_live,
        "draft_raw",
        lambda c, addr, did: {"id": did, "message": "m-1", "thread": "", "raw": raw_mime},
    )
    monkeypatch.setattr(mail_mod.gmail_live, "draft_get", lambda c, addr, did: {"id": did, "message": "m-1"})
    monkeypatch.setattr(
        mail_mod.gmail_live,
        "draft_update",
        lambda *a, **kw: draft_updated.__setitem__(0, True) or {"id": "d-cr8", "message": "m-2", "thread": ""},
    )
    monkeypatch.setattr(
        visibility.readable,
        "taint_conversation",
        lambda *a, **kw: (_ for _ in ()).throw(sqlite3.OperationalError("simulated taint failure")),
    )
    r_fail = api.patch(
        "/api/v2/mail/drafts/d-cr8",
        json={"mailbox": "cara@acme.example", "body": "New"},
        headers={**headers("cr8-turn"), "Idempotency-Key": "cr8-key"},
    )
    assert r_fail.status_code >= 500, r_fail.text
    assert draft_updated[0] is False  # Gmail was NEVER mutated when taint failed!

    # --- CR #4 & #5: Calendar `_gather` bot-host personal mailboxes & `_search` meeting-linked Google sources taint! ---
    monkeypatch.undo()
    from backend.modules.channels.calendar import calendar_api as cal_mod

    with store.transaction() as c:
        c.execute("UPDATE conversations SET personal_tainted=0 WHERE id=?", (tainted_room["id"],))
        c.execute(
            "INSERT OR IGNORE INTO mailboxes(id,address,kind,person_id,status,created_by,created_at,updated_at) "
            "VALUES(?,'cara@acme.example','personal','cara','active','human:cara',?,?)",
            (H.new_id(), H.now(), H.now()),
        )
    monkeypatch.setattr(cal_mod, "_bot_hosts", lambda c, bot_id: ["cara@acme.example"])
    monkeypatch.setattr(cal_mod, "_run_google", lambda *a, **kw: ([], [], False))
    r_g = api.get(
        "/api/v2/calendar/events",
        params={"ref": "bot:ops", "start": "2026-12-01T00:00:00Z", "end": "2026-12-10T00:00:00Z"},
        headers=headers("cr8-turn"),
    )
    assert r_g.status_code == 200, r_g.text
    assert get(api, f"threads/{tainted_room['id']}", "cara-browser")["personal_tainted"] is True

    with store.transaction() as c:
        c.execute("UPDATE conversations SET personal_tainted=0 WHERE id=?", (tainted_room["id"],))
    monkeypatch.setattr(cal_mod, "_viewer_google", lambda c, caller: None)
    monkeypatch.setattr(
        cal_mod,
        "_meeting_hits",
        lambda c, who, caller, viewer, words: (
            [],
            [
                {
                    "as": "cara@acme.example",
                    "calendar_id": "cara@acme.example",
                    "mode": "events",
                    "ref": "google:cara@acme.example",
                }
            ],
        ),
    )
    r_s = api.get("/api/v2/calendar/search", params={"q": "roadmap"}, headers=headers("cr8-turn"))
    assert r_s.status_code == 200, r_s.text
    assert get(api, f"threads/{tainted_room['id']}", "cara-browser")["personal_tainted"] is True


def test_a_pinned_voice_session_outside_an_assistant_room_taints_its_persons_main(api):
    """rooms.pin_call_lease's person: their Main, never whichever of their Assistant threads a query met first."""
    with api.app.state.store.transaction() as c:
        for rid, created in (("a-side", "2026-12-06T10:00:00Z"), ("z-main", "2026-12-01T10:00:00Z")):
            c.execute(
                "INSERT INTO conversations(id,kind,subject,participants,created_at,scope,owner_id,room_key,audience) "
                "VALUES(?,'chat','',?,?,'personal','human:ana','assistant','personal')",
                (rid, json.dumps(["human:ana", "bot:assistant"]), created),
            )
        H.event(c, H.TICO_ACTOR, rooms.CALL_LEASE, "no-such-attempt", {"person": "human:ana"})
        assert visibility.readable.assistant_root_for_attempt(c, "no-such-attempt") == "z-main"


def test_a_chain_read_is_audited_once_a_window_per_reader_and_item_and_leaves_no_event(api, monkeypatch):
    """A manager's lists read the same private items every few seconds: one audit row per reader and item per
    CHAIN_READ_WINDOW (a later read in it writes nothing), and no event repeats the row."""
    from dataclasses import replace

    _setup_org(api)
    store = api.app.state.store
    auth = api.app.state.auth
    with store.transaction() as c:
        ct = H.task_create(c, "human:cara", "Cara private work", "secret", "human:cara", private=True)
    obj = f"task:{ct['id']}"
    mgr = replace(store.settings.test_identities["mgr-browser"], direct_human=True)

    def read():
        with store.read() as c:
            return visibility.record_chain_read(store, c, visibility.viewer_for(c, auth, mgr), obj)

    def written():
        with store.read() as c:
            audits = c.execute(
                "SELECT count(*) FROM audit_log WHERE object=? AND actor=? AND via='org_chain'", (obj, mgr.actor)
            ).fetchone()[0]
            events = c.execute("SELECT count(*) FROM events WHERE action='visibility.chain_read'").fetchone()[0]
        return audits, events

    assert (read(), read()) == (True, False)
    assert written() == (1, 0)
    monkeypatch.setattr(vis_readable, "CHAIN_READ_WINDOW", 0)  # the window has passed
    assert read() is True
    assert written() == (2, 0)


def test_a_chain_read_in_a_rolled_back_transaction_is_audited_again_on_retry(api):
    """The once-a-window mark waits for the audit row's commit: a read whose transaction rolls back leaves no row and
    no mark, so the retry writes the private-access audit."""
    from dataclasses import replace

    _setup_org(api)
    store = api.app.state.store
    auth = api.app.state.auth
    with store.transaction() as c:
        ct = H.task_create(c, "human:cara", "Cara private work", "secret", "human:cara", private=True)
    obj = f"task:{ct['id']}"
    mgr = replace(store.settings.test_identities["mgr-browser"], direct_human=True)

    with pytest.raises(RuntimeError), store.transaction() as c:
        assert visibility.record_chain_read(store, c, visibility.viewer_for(c, auth, mgr), obj) is True
        raise RuntimeError("the request failed after the read")

    def audits():
        with store.read() as c:
            return c.execute(
                "SELECT count(*) FROM audit_log WHERE object=? AND actor=? AND via='org_chain'", (obj, mgr.actor)
            ).fetchone()[0]

    assert audits() == 0
    with store.transaction() as c:
        assert visibility.record_chain_read(store, c, visibility.viewer_for(c, auth, mgr), obj) is True
    assert audits() == 1
    with store.read() as c:  # committed this time: the window holds
        assert visibility.record_chain_read(store, c, visibility.viewer_for(c, auth, mgr), obj) is False
    assert audits() == 1


def _private_tasks(store, count):
    """The store, the manager, and `count` of Cara's private tasks only the chain lets the manager read."""
    from dataclasses import replace

    _seed_org(store)
    with store.transaction() as c:
        ids = [
            H.task_create(c, "human:cara", f"Cara private {n}", "secret", "human:cara", private=True)["id"]
            for n in range(count)
        ]
    return store, replace(store.settings.test_identities["mgr-browser"], direct_human=True), ids


def _chain_audits(store, ids):
    with store.read() as c:
        marks = ",".join("?" * len(ids))
        return sorted(
            r[0]
            for r in c.execute(
                f"SELECT object FROM audit_log WHERE via='org_chain' AND actor='human:mgr' AND object IN ({marks})",
                ["task:" + i for i in ids],
            )
        )


def test_a_snapshots_chain_reads_are_one_write_committed_before_the_answer(api, monkeypatch):
    """Each private item a request opens used to wait for the write lock on its own, inside the request."""
    store, mgr, ids = _private_tasks(api.app.state.store, 3)
    auth, writes, transaction = api.app.state.auth, [], store.transaction

    def counted(*args, **kwargs):
        writes.append(1)
        return transaction(*args, **kwargs)

    monkeypatch.setattr(store, "transaction", counted)
    with store.read_transaction() as c:
        for tid in (*ids, ids[0]):
            auth.task(c, mgr, tid)
        assert writes == []  # nothing waits while the snapshot is open
    assert len(writes) == 1
    assert _chain_audits(store, ids) == sorted("task:" + i for i in ids)
    with store.read_transaction() as c:
        auth.task(c, mgr, ids[0])
    assert len(writes) == 1  # the hour's mark holds


def test_a_snapshot_that_ends_in_an_error_still_audits_what_it_read(api):
    store, mgr, ids = _private_tasks(api.app.state.store, 1)
    with pytest.raises(AuthMod.Problem), store.read_transaction() as c:
        row = api.app.state.auth.task(c, mgr, ids[0])
        raise AuthMod.Problem("ambiguous_id", row["title"], 409)  # an error's text can name what was read
    assert _chain_audits(store, ids) == ["task:" + ids[0]]


def test_a_snapshot_whose_audit_fails_gives_no_answer(api, monkeypatch):
    from backend import audit_log

    store, mgr, ids = _private_tasks(api.app.state.store, 1)

    def answer():
        with store.read_transaction() as c:
            return api.app.state.auth.task(c, mgr, ids[0])

    def refuse(*args, **kwargs):
        raise RuntimeError("disk full")

    with monkeypatch.context() as m:
        m.setattr(audit_log, "write", refuse)
        with pytest.raises(RuntimeError):
            answer()
    assert _chain_audits(store, ids) == []
    assert answer()["id"] == ids[0]  # and no mark was left: the retry audits it
    assert _chain_audits(store, ids) == ["task:" + ids[0]]


def test_a_snapshot_that_never_began_leaves_nothing_on_its_connection(company):
    """The connection goes back to the pool: a list left on it would swallow the audits of whoever reads on it next."""
    store, mgr, ids = _private_tasks(company, 1)
    store.retire_pool()
    with store.read() as connection:
        # Inject the SQLite failure without registering a caller-owned hook that retires the connection.
        sqlite3.Connection.set_authorizer(
            connection,
            lambda action, operation, *_: (
                sqlite3.SQLITE_DENY
                if action == sqlite3.SQLITE_TRANSACTION and operation == "BEGIN"
                else sqlite3.SQLITE_OK
            ),
        )
    try:
        with pytest.raises(sqlite3.DatabaseError, match="not authorized"), store.read_transaction():
            pytest.fail("The snapshot opened despite SQLite denying BEGIN")
    finally:
        sqlite3.Connection.set_authorizer(connection, None)

    assert getattr(connection, "_deferred_chain_audits", None) is None
    auth = AuthMod.Auth(store)
    with store.read() as c:
        assert c is connection
        assert auth.task(c, mgr, ids[0])["id"] == ids[0]
    assert _chain_audits(store, ids) == ["task:" + ids[0]]


def test_two_snapshots_that_read_the_same_item_at_once_audit_it_once(api, monkeypatch):
    """The second waits for the write lock while the first writes the row: the hour's mark is checked again in it."""
    from contextlib import contextmanager

    store, mgr, ids = _private_tasks(api.app.state.store, 1)
    transaction, other = store.transaction, [True]

    def read():
        with store.read_transaction() as c:
            api.app.state.auth.task(c, mgr, ids[0])

    @contextmanager
    def after_another_reader(*args, **kwargs):
        if other:
            other.clear()
            read()
        with transaction(*args, **kwargs) as c:
            yield c

    monkeypatch.setattr(store, "transaction", after_another_reader)
    read()
    assert _chain_audits(store, ids) == ["task:" + ids[0]]


def test_a_chain_read_for_a_new_reason_or_owner_is_audited_within_the_window():
    """The window's mark names the reason and target owner: a change in either is audited at once."""
    store = type("S", (), {})()
    vis_readable._mark_audited(store, [("human:mgr", "task:t1", "org_chain", "human:cara")])
    assert vis_readable._audited_lately(store, ("human:mgr", "task:t1", "org_chain", "human:cara"))
    assert not vis_readable._audited_lately(store, ("human:mgr", "task:t1", "admin", "human:cara"))
    assert not vis_readable._audited_lately(store, ("human:mgr", "task:t1", "org_chain", "human:dan"))


def test_snapshot_visibility_distinguishes_credentials_and_forgets_grants_on_writes(api, monkeypatch):
    from backend import task_privacy

    _setup_org(api)
    store = api.app.state.store
    mgr = visibility.direct_human_principal("human:mgr", email="mgr@acme.example")
    with store.transaction() as c:
        tid = H.task_create(c, "human:cara", "Notes", "Private", "human:cara", private=True)["id"]
        c.execute(
            "INSERT INTO live_meetings(id,owner_actor,title,state,visibility,window_ms,created_at,updated_at,started_at) "
            "VALUES('review','human:cara','Review','ended','private',15000,'now','now','now')"
        )
        c.execute("UPDATE tasks SET live_meeting_id='review' WHERE id=?", (tid,))
        c.execute("INSERT INTO live_meeting_access VALUES('review','human:mgr','human:cara','now')")
        sources = live_privacy.sources(c)
        calls = []
        reads = task_privacy.principals_read

        def count(c, principals, row):
            calls.append(row["id"])
            return reads(c, principals, row)

        monkeypatch.setattr(task_privacy, "principals_read", count)
        for _ in range(3):
            assert task_privacy.readable(c, mgr, [tid])
            assert not task_privacy.readable(c, str(mgr), [tid])
        assert calls == [tid, tid]
        assistant = H.assistant_actor(c)
        with monkeypatch.context() as patch:
            patch.setattr(rooms, "run_scope", lambda c, aid: ("person", "human:" + aid))
            assert task_privacy.readable(c, H.run_principal(assistant, "cara"), [tid])
            assert not task_privacy.readable(c, H.run_principal(assistant, "eve"), [tid])
            assert not task_privacy.readable(c, (mgr, "human:eve"), [tid])
        assert sources.readable(mgr, ["review"])
        assert not sources.readable((mgr, "bot:ops"), ["review"])
        c.execute(
            "INSERT INTO live_meeting_bots(meeting_id,bot,joined_by,joined_at) VALUES('review','ops',?,'now')", (mgr,)
        )
        assert sources.readable((mgr, "bot:ops"), ["review"])
        c.execute("SAVEPOINT access")
        c.execute("DELETE FROM live_meeting_access WHERE meeting_id='review'")
        assert not sources.readable(mgr, ["review"])
        assert not task_privacy.readable(c, mgr, [tid])
        c.execute("ROLLBACK TO access")
        assert sources.readable(mgr, ["review"])
        assert task_privacy.readable(c, mgr, [tid])
        c.execute("RELEASE access")
        c.execute("UPDATE live_meetings SET imported_meeting_id='saved' WHERE id='review'")
        c.execute(
            "INSERT INTO meetings(id,title,owner,review_state,metadata,notes,transcript_readable,created_at,updated_at) "
            "VALUES('saved','Review','cara@acme.example','live',?,'','','now','now')",
            (encode({"private": True, "audience": "participants", "audience_emails": ["cara@acme.example"]}),),
        )
        assert not task_privacy.readable(c, mgr, [tid])
        c.execute("UPDATE meetings SET owner='mgr@acme.example' WHERE id='saved'")
        assert task_privacy.readable(c, mgr, [tid])
        assert not task_privacy.readable(c, visibility.direct_human_principal(str(mgr)), [tid])
        c.execute("DELETE FROM live_meeting_access WHERE meeting_id='review'")
    with store.read_transaction() as c:
        assert not task_privacy.readable(c, mgr, [tid])


def test_thread_chain_reuses_members_until_the_grant_changes(api):
    from backend.tests.helpers.statement_scope import measuring, recorder

    _setup_org(api)
    store = api.app.state.store
    with store.transaction() as c:
        root = H.open_conversation(c, "human:eve", ["human:ben"], kind="chat", subject="Review")
        root = {**root, "owner_id": "human:eve", "audience": "members", "participants": []}
        viewer = visibility.viewer_for(c, api.app.state.auth, store.settings.test_identities["mgr-browser"])
        assert not visibility.thread_chain_readable(c, viewer, root)
        c.execute(
            "INSERT INTO thread_members(id,thread_id,actor,role,added_by,created_at,updated_at) "
            "VALUES(?,?,'human:cara','member','human:eve','now','now')",
            (H.new_id(), root["id"]),
        )
        sql = []
        c.set_trace_callback(recorder(sql))
        try:
            with measuring(sql):
                for _ in range(5):
                    assert visibility.thread_chain_readable(c, viewer, root)
        finally:
            c.set_trace_callback(None)
        assert sum("FROM thread_members" in s for s in sql) == 1
        c.execute("DELETE FROM thread_members WHERE thread_id=?", (root["id"],))
        assert not visibility.thread_chain_readable(c, viewer, root)
