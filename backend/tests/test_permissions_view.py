"""Tests for Permissions Simplification Wave 2: backend/permissions_view.py and clients/commands/permissions.py.

Covers all S13 anti-leak 404 parity invariants (unseen Private bots, missing vs hidden tools,
non-subordinates, Support & delegated callers), multi-principal live meetings, hidden manager/group
redaction, caller-side credential/mailbox/repo/grant-list scoping, deleted tools & post-filter limits,
`pages` table join + deletion gate, per-action provenance, CLI/MCP flat kwargs & discovery profiles.
"""

from __future__ import annotations

import json

from backend.tests.slug_ids import bot_ids_are_their_slugs  # noqa: F401
from backend import bot_settings as BS
from backend import permissions_view as PV
from backend.auth import Identity
from backend.store import H
from backend.tests.helpers.api import headers
from backend.tests.helpers.bot_access import bot
from backend.tests.helpers.teammate_access import NOBODY, acme, set_access  # noqa: F401
from clients import hubcli, hubtools
from clients.commands import _access as cmd_access
from clients.commands import permissions as perm_cmd


def _err_shape(resp):
    body = resp.json()
    return resp.status_code, body["error"]["code"], body["error"]["detail"]


def _private_bot(api, slug, *, owner="ana", reports_to=None):
    bot(api, slug, reports_to=reports_to)
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE bot_config SET owner_id=?, bot_owners=?, access=? WHERE bot=?",
            (owner, json.dumps([owner]), json.dumps({"see": NOBODY, "read": NOBODY, "write": NOBODY}), slug),
        )


def test_me_and_subject_s13_404_parity(acme):
    api, _tokens = acme
    _private_bot(api, "vault-bot", owner="ana")

    r_me = api.get("/api/v2/permissions/me", headers=headers("eve-test"))
    assert r_me.status_code == 200, r_me.text
    me_data = r_me.json()
    assert me_data["subject"]["actor"] == "human:eve"
    assert me_data["inspected_via"] == "self"
    assert me_data["chain_browser_only"] is False
    assert all(b["bot"] != "vault-bot" for b in me_data["bots"])

    r_sub_me = api.get("/api/v2/permissions/subject/me", headers=headers("eve-test"))
    assert r_sub_me.status_code == 200
    assert r_sub_me.json()["subject"]["actor"] == "human:eve"

    # Blocker 2: Identical canonical 404 across missing actor, private bot, peer, boss, bad prefix,
    # missing resource, and explain failures (actor vs resource).
    expected = (404, "not_found", "Not found")
    for path in (
        "/api/v2/permissions/subject/bot:does-not-exist",
        "/api/v2/permissions/subject/bot:vault-bot",
        "/api/v2/permissions/subject/human:cara",
        "/api/v2/permissions/subject/human:dee",
        "/api/v2/permissions/subject/bogus:123",
        "/api/v2/permissions/resource/bot/no-such-bot",
        "/api/v2/permissions/resource/bot/vault-bot",
        "/api/v2/permissions/resource/tool/no-such-tool",
    ):
        assert _err_shape(api.get(path, headers=headers("eve-test"))) == expected, path

    r_exp_bad_actor = api.get(
        "/api/v2/permissions/explain",
        params={"actor": "human:cara", "kind": "bot", "id": "analyst", "action": "read"},
        headers=headers("eve-test"),
    )
    r_exp_bad_res = api.get(
        "/api/v2/permissions/explain",
        params={"actor": "me", "kind": "bot", "id": "vault-bot", "action": "read"},
        headers=headers("eve-test"),
    )
    assert _err_shape(r_exp_bad_actor) == expected
    assert _err_shape(r_exp_bad_res) == expected


def test_direct_personal_tokens_keep_chain_reads_and_delegated_identities_cannot_elevate(acme):
    """Blocker 3 & Blocker 4: Support and delegated turns cannot use direct org-chain access."""
    api, _tokens = acme
    store = api.app.state.store
    now = H.now()

    store.settings.test_identities["support-full"] = Identity(
        "human:tico-support", "owner", via_token=True, support="full", token_id="sup-1"
    )
    store.settings.test_identities["assistant-as-ana"] = Identity(
        "human:ana", "owner", email="ana@acme.example", via="assistant", task_actor="bot:analyst", agent=True
    )
    store.settings.test_identities["dee-token"] = Identity(
        "human:dee", "human", email="dee@acme.example", via_token=True, direct_human=True, token_label="cli"
    )
    store.settings.test_identities["cara-delegated"] = Identity(
        "human:cara", "human", email="cara@acme.example", via="assistant", task_actor="bot:analyst", agent=True
    )

    # Create an active agent credential for bot:analyst (so delegated task_actor passes validate_identity)
    # and a private live meeting owned by Cara (bot:analyst is NOT a member).
    meeting_id = H.new_id()
    with store.transaction() as c:
        c.execute(
            "INSERT INTO agents(bot,harness,token_hash,created_at,created_by) VALUES(?,?,?,?,?) "
            "ON CONFLICT(bot) DO UPDATE SET revoked_at=NULL",
            ("analyst", "test", "hash-analyst", now, "human:ana"),
        )
        c.execute(
            "INSERT INTO live_meetings(id,title,owner_actor,visibility,state,window_ms,started_at,created_at,updated_at) "
            "VALUES(?,?,?,'private','live',30000,?,?,?)",
            (meeting_id, "Cara 1:1", "human:cara", now, now, now),
        )

    # Support (even full tier, bypassing live-session check directly into permissions_view) cannot inspect
    # other humans, sees no requests, and is refused /permissions/rules with 403.
    sup_ident = store.settings.test_identities["support-full"]
    with store.read_transaction() as c:
        try:
            PV._authorize_subject(c, api.app.state.auth, sup_ident, "human:cara")
            raise AssertionError("Support must not inspect another human")
        except Exception as exc:
            assert getattr(exc, "status", None) == 404 and getattr(exc, "detail", "") == "Not found"
        assert (
            PV._requests_view(c, api.app.state.auth, store.settings, api.app.state.vault, sup_ident)["requests"] == []
        )
        try:
            PV._rules_view(c, api.app.state.auth, store.settings, sup_ident)
            raise AssertionError("Support must not read /permissions/rules")
        except Exception as exc:
            assert getattr(exc, "status", None) == 403

    # Delegated Assistant acting as Owner Ana cannot inspect Cara or read /permissions/rules (403)
    assert _err_shape(api.get("/api/v2/permissions/subject/human:cara", headers=headers("assistant-as-ana"))) == (
        404,
        "not_found",
        "Not found",
    )
    assert api.get("/api/v2/permissions/rules", headers=headers("assistant-as-ana")).status_code == 403

    # Bot identity cannot read /permissions/rules (403); direct humans (owner & member) can
    store.settings.test_identities["bot-analyst"] = Identity("bot:analyst", "bot", agent=True)
    assert api.get("/api/v2/permissions/rules", headers=headers("bot-analyst")).status_code == 403
    ana_rules = api.get("/api/v2/permissions/rules", headers=headers("ana-test"))
    assert ana_rules.status_code == 200 and ana_rules.json()["can_edit_all"] is True
    eve_rules = api.get("/api/v2/permissions/rules", headers=headers("eve-test"))
    assert eve_rules.status_code == 200
    assert eve_rules.json()["can_edit_all"] is False and eve_rules.json()["can_edit_admin_rules"] is False

    # A manager can inspect a report with a direct personal API token.
    report = api.get("/api/v2/permissions/subject/human:cara", headers=headers("dee-token"))
    assert report.status_code == 200 and report.json()["chain_browser_only"] is True

    # Round 2 polish: non-direct-human callers (delegated, CLI/MCP token, bot) only see their own row on /resource
    for tok, own_actor in (
        ("assistant-as-ana", "human:ana"),
        ("dee-token", "human:dee"),
        ("bot-analyst", "bot:analyst"),
    ):
        r_res = api.get("/api/v2/permissions/resource/bot/analyst", headers=headers(tok))
        assert r_res.status_code == 200, (tok, r_res.text)
        actors = [e["actor"] for e in r_res.json()["entries"]]
        assert actors == [own_actor], (tok, actors)

    # Blocker 4: Delegated caller with task_actor=bot:analyst cannot read Cara's private live meeting
    assert (
        api.get(f"/api/v2/permissions/resource/meeting/{meeting_id}", headers=headers("cara-delegated")).status_code
        == 404
    )
    assert (
        api.get(f"/api/v2/permissions/resource/meeting/{meeting_id}", headers=headers("cara-test")).status_code == 200
    )


def test_org_chart_subordinate_owner_admin_and_redaction(acme):
    """Blocker 5: Subordinate inspection works for direct browser humans and redacts hidden managers/groups."""
    api, _tokens = acme
    api.app.state.store.settings.test_identities["dee-browser"] = Identity(
        "human:dee", "human", "dee@acme.example", via_proxy=True, direct_human=True
    )
    # A bare test identity has no direct org-chart inspection.
    assert _err_shape(api.get("/api/v2/permissions/subject/human:cara", headers=headers("dee-test"))) == (
        404,
        "not_found",
        "Not found",
    )
    r_dee = api.get("/api/v2/permissions/subject/human:cara", headers=headers("dee-browser"))
    assert r_dee.status_code == 200, r_dee.text
    data = r_dee.json()
    assert data["subject"]["actor"] == "human:cara"
    assert data["inspected_via"] == PV.CHAIN_BROWSER_ONLY
    assert data["chain_browser_only"] is True
    assert api.get("/api/v2/permissions/subject/person:cara", headers=headers("dee-browser")).status_code == 200
    assert api.get("/api/v2/permissions/subject/cara", headers=headers("dee-browser")).status_code == 200

    for tok in ("ana-test", "ben-test"):
        r = api.get("/api/v2/permissions/subject/human:eve", headers=headers(tok))
        assert r.status_code == 200, r.text
        assert r.json()["inspected_via"] == "owner_or_admin"
        assert r.json()["chain_browser_only"] is False

    # Wave 1a-3: active coworkers (`dee`) and active groups (`contracts`) remain visible on the org chart (`see=True`),
    # while hidden/Private bots stay strictly redacted (404) for non-authorized viewers.
    set_access(api, "humans/dee", token="ana-test", see=NOBODY, read=NOBODY, write=NOBODY)
    set_access(
        api,
        "groups/contracts",
        token="ana-test",
        see={"people": ["ana"]},
        read={"people": ["ana"]},
        write={"people": ["ana"]},
    )
    fay_me = api.get("/api/v2/permissions/me", headers=headers("fay-test")).json()
    assert fay_me["subject"]["group"] == "contracts"
    cara_me = api.get("/api/v2/permissions/me", headers=headers("cara-test")).json()
    assert cara_me["subject"]["reports_to"] == "human:dee"
    _private_bot(api, "hidden-priv-bot", owner="ana", reports_to="human:ana")
    assert api.get("/api/v2/permissions/resource/bot/hidden-priv-bot", headers=headers("fay-test")).status_code == 404
    assert all(b.get("id") != "hidden-priv-bot" for b in fay_me.get("bots") or ())


def test_private_bot_resource_explain_and_per_action_provenance(acme):
    api, _tokens = acme
    _private_bot(api, "secret-helper", owner="cara", reports_to="human:dee")

    # Eve cannot see secret-helper -> canonical 404 everywhere
    expected = (404, "not_found", "Not found")
    assert (
        _err_shape(api.get("/api/v2/permissions/resource/bot/secret-helper", headers=headers("eve-test"))) == expected
    )
    assert (
        _err_shape(
            api.get(
                "/api/v2/permissions/explain",
                params={"actor": "me", "kind": "bot", "id": "secret-helper", "action": "read"},
                headers=headers("eve-test"),
            )
        )
        == expected
    )

    # Dee sits above secret-helper -> allowed via Org chart (direct access); Owner Ana is Owner/Admin (not chain_browser_only!)
    r_exp_dee = api.get(
        "/api/v2/permissions/explain",
        params={"actor": "human:dee", "kind": "bot", "id": "secret-helper", "action": "read"},
        headers=headers("dee-test"),
    )
    assert r_exp_dee.status_code == 200, r_exp_dee.text
    exp = r_exp_dee.json()
    assert exp["allowed"] is True
    assert exp["chain_browser_only"] is True
    assert exp["source"] == PV.CHAIN_BROWSER_ONLY

    r_exp_ana = api.get(
        "/api/v2/permissions/explain",
        params={"actor": "human:ana", "kind": "bot", "id": "secret-helper", "action": "manage"},
        headers=headers("ana-test"),
    )
    assert r_exp_ana.status_code == 200
    assert r_exp_ana.json()["source"] == "Owner/Admin"
    assert r_exp_ana.json()["chain_browser_only"] is False

    # Blocker 8: Requests-only bot (See+Write everyone, Read restricted) restricts /resource matrix for See-only caller
    bot(api, "inbox-bot", reports_to="human:ana")
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE bot_config SET access=? WHERE bot='inbox-bot'",
            (json.dumps({"see": {"everyone": True}, "read": NOBODY, "write": {"everyone": True}}),),
        )
    r_req_bot_eve = api.get("/api/v2/permissions/resource/bot/inbox-bot", headers=headers("eve-test"))
    assert r_req_bot_eve.status_code == 200
    assert r_req_bot_eve.json()["audience_mode"] == "requests_only"
    assert [e["actor"] for e in r_req_bot_eve.json()["entries"]] == ["human:eve"]


def test_the_page_list_reads_access_only_as_far_down_as_it_fills(acme, monkeypatch):
    """The newest pages the person can open, a full list of them: one they cannot open leaves room for the next, and the
    pages below the last one listed are never checked."""
    api, _tokens = acme
    with api.app.state.store.transaction() as c:
        hidden = H.task_create(c, "human:cara", "Private HR note", "secret", "human:cara", private=True)
        for day, title in enumerate(["Oldest", "Older", "Third", "Second", "Hidden"], start=1):
            at, scope = f"2026-01-0{day}T00:00:00Z", f"task:{hidden}" if title == "Hidden" else "public"
            c.execute(
                "INSERT INTO bot_files(id,bot_id,scope,identity,title,kind,mime,locator,current_version,state,task_id,"
                "first_activity_at,last_activity_at,archived) VALUES(?,?,?,?,?,?,?,?,1,'ready',?,?,?,0)",
                (title, "analyst", scope, title, title, "page", "text/html", title, None, at, at),
            )
            c.execute(
                "INSERT INTO pages(file_id,cadence,archived,created_at,updated_at) VALUES(?,'none',0,?,?)",
                (title, at, at),
            )
    primed: list[str] = []
    prime = PV.files.prime_visible

    def noted(c, rows):
        primed.extend(row["title"] for row in rows)
        return prime(c, rows)

    def listed():
        primed.clear()
        answer = api.get("/api/v2/permissions/me", headers=headers("eve-test"))
        assert answer.status_code == 200, answer.text
        return [page["title"] for page in answer.json()["pages"]]

    monkeypatch.setattr(PV.files, "prime_visible", noted)
    assert listed() == ["Second", "Third", "Older", "Oldest"]
    monkeypatch.setattr(PV, "PAGE_LIST_LIMIT", 2)
    assert listed() == ["Second", "Third"] and primed == ["Hidden", "Second", "Third", "Older"]


def test_resource_scoping_grant_lists_pages_join_and_repos(acme):
    """Blockers 6, 7, 8, 10 + Should-fix 2, 3, 4, 6, 7."""
    api, _tokens = acme
    store = api.app.state.store
    now = H.now()

    with store.transaction() as c:
        pub_task = H.task_create(c, "bot:analyst", "Public quarterly report", "details", "human:cara")
        priv_task = H.task_create(c, "human:cara", "Private HR note", "secret", "human:cara", private=True)
        pub_thread = H.new_id()
        c.execute(
            "INSERT INTO conversations(id,kind,subject,participants,audience,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
            (pub_thread, "thread", "All hands", json.dumps(["human:ana"]), "company", now, now),
        )
        priv_thread = H.new_id()
        c.execute(
            "INSERT INTO conversations(id,kind,subject,participants,audience,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
            (priv_thread, "thread", "Cara private", json.dumps(["human:cara"]), "private", now, now),
        )
        # Blocker 10: Real page (bot_files + pages row) vs non-page attachment vs deleted page
        page_id = H.new_id()
        c.execute(
            "INSERT INTO bot_files(id,bot_id,scope,identity,title,kind,mime,locator,current_version,state,"
            "first_activity_at,last_activity_at,archived) VALUES(?,?,?,?,?,?,?,?,1,'ready',?,?,0)",
            (page_id, "analyst", "public", "dash.html", "KPI Dashboard", "page", "text/html", "dash.html", now, now),
        )
        c.execute(
            "INSERT INTO pages(file_id,cadence,archived,created_at,updated_at) VALUES(?,?,0,?,?)",
            (page_id, "weekly", now, now),
        )
        raw_file_id = H.new_id()
        c.execute(
            "INSERT INTO bot_files(id,bot_id,scope,identity,title,kind,mime,locator,current_version,state,"
            "first_activity_at,last_activity_at,archived) VALUES(?,?,?,?,?,?,?,?,1,'ready',?,?,0)",
            (raw_file_id, "analyst", "public", "raw.html", "Not a page", "page", "text/html", "raw.html", now, now),
        )
        deleted_page_id = H.new_id()
        c.execute(
            "INSERT INTO bot_files(id,bot_id,scope,identity,title,kind,mime,locator,current_version,state,"
            "first_activity_at,last_activity_at,archived) VALUES(?,?,?,?,?,?,?,?,1,'deleted',?,?,0)",
            (
                deleted_page_id,
                "analyst",
                "public",
                "old.html",
                "Deleted Page",
                "page",
                "text/html",
                "old.html",
                now,
                now,
            ),
        )
        c.execute(
            "INSERT INTO pages(file_id,cadence,archived,created_at,updated_at) VALUES(?,?,0,?,?)",
            (deleted_page_id, "weekly", now, now),
        )

        # Tool + Credential + Standalone credential + Hidden tool
        tool_id = "tool-stripe"
        c.execute(
            "INSERT INTO tools(id,name,service,base_url,created_by,created_at,updated_at,everyone_reads) "
            "VALUES(?,?,?,?,?,?,?,0)",
            (tool_id, "Stripe", "stripe", "https://api.stripe.com", "human:ana", now, now),
        )
        hidden_tool = "tool-secret"
        c.execute(
            "INSERT INTO tools(id,name,service,base_url,created_by,created_at,updated_at,audience,everyone_reads) "
            "VALUES(?,?,?,?,?,?,?,?,0)",
            (
                hidden_tool,
                "Secret Tool",
                "",
                "https://secret.example",
                "human:ana",
                now,
                now,
                json.dumps({"everyone": False, "people": ["ana"], "teams": [], "bots": []}),
            ),
        )
        cred_id = "cred-stripe-1"
        c.execute(
            "INSERT INTO credentials(id,name,kind,created_at,updated_at,updated_by,created_by,tool_id,access_level) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (cred_id, "Stripe API Key", "api_key", now, now, "human:ana", "human:ana", tool_id, "read"),
        )
        c.execute(
            "INSERT INTO credential_grants(id,credential_id,subject,granted_by,created_at,access_level) "
            "VALUES(?,?,?,?,?,?)",
            (H.new_id(), cred_id, "bot:analyst", "human:ana", now, "read"),
        )
        c.execute(
            "INSERT INTO credential_grants(id,credential_id,subject,granted_by,created_at,access_level) "
            "VALUES(?,?,?,?,?,?)",
            (H.new_id(), cred_id, "human:eve", "human:ana", now, "read"),
        )
        # Standalone credential granted to Cara only (Dee inspecting Cara must NOT see it!)
        standalone_cred = "cred-cara-only"
        c.execute(
            "INSERT INTO credentials(id,name,kind,created_at,updated_at,updated_by,created_by,access_level) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (standalone_cred, "Cara Standalone Key", "api_key", now, now, "human:ana", "human:ana", "read"),
        )
        c.execute(
            "INSERT INTO credential_grants(id,credential_id,subject,granted_by,created_at,access_level) "
            "VALUES(?,?,?,?,?,?)",
            (H.new_id(), standalone_cred, "human:cara", "human:ana", now, "read"),
        )
        hidden_cred = "cred-secret-1"
        c.execute(
            "INSERT INTO credentials(id,name,kind,created_at,updated_at,updated_by,created_by,tool_id,access_level) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (hidden_cred, "Secret Key", "api_key", now, now, "human:ana", "human:ana", hidden_tool, "read_write"),
        )
        # Repositories (enabled + disabled + URL normalization)
        store.settings.github_owner = "acme"
        c.execute(
            "INSERT INTO repositories(id,full_name,enabled,bot_repo,default_branch,reachable,updated_at) "
            "VALUES(?,?,1,0,'main',1,?)",
            (H.new_id(), "acme/webapp", now),
        )
        c.execute(
            "INSERT INTO repositories(id,full_name,enabled,bot_repo,default_branch,reachable,updated_at) "
            "VALUES(?,?,0,0,'main',1,?)",
            (H.new_id(), "acme/disabled-repo", now),
        )
        c.execute("INSERT INTO bot_repo_access(bot,full_name,access) VALUES('analyst','acme/webapp','read')")
        raw_cfg = BS.one(c, "analyst")[0] or "{}"
        BS.write(c, "analyst", {**json.loads(raw_cfg), "repo_access_mode": "chosen"})

        # Mailbox & group calendar grant
        mb_cara = H.new_id()
        c.execute(
            "INSERT INTO mailboxes(id,address,person_id,kind,connection,status,created_by,created_at,updated_at) "
            "VALUES(?,?,?,'personal','workspace','active','human:ana',?,?)",
            (mb_cara, "cara@acme.test", "cara", now, now),
        )
        mb_shared = H.new_id()
        c.execute(
            "INSERT INTO mailboxes(id,address,person_id,kind,connection,status,created_by,created_at,updated_at) "
            "VALUES(?,?,NULL,'shared','workspace','active','human:ana',?,?)",
            (mb_shared, "legal@acme.test", now, now),
        )
        c.execute(
            "INSERT INTO mailbox_accesses(id,mailbox_id,grantee_type,grantee_id,level,granted_by,created_at,updated_at) "
            "VALUES(?,?,'person','cara','read','human:ana',?,?)",
            (H.new_id(), mb_shared, now, now),
        )
        cal_group = H.new_id()
        c.execute(
            "INSERT INTO calendars(id,owner_type,owner_id,name,home,created_by,created_at,updated_at) "
            "VALUES(?,'shared',NULL,'Legal Cal','tico','human:ana',?,?)",
            (cal_group, now, now),
        )
        c.execute(
            "INSERT INTO calendar_accesses(id,calendar_id,grantee_type,grantee_id,level,created_by,created_at,updated_at) "
            "VALUES(?,?,'group','legal','read','human:ana',?,?)",
            (H.new_id(), cal_group, now, now),
        )

    # Blocker 10: Only real non-deleted pages resolve; non-page file & deleted page return 404
    r_page = api.get(f"/api/v2/permissions/resource/page/{page_id}", headers=headers("ana-test"))
    assert r_page.status_code == 200 and r_page.json()["deep_link"] == f"/library/pages?file={page_id}"
    assert api.get(f"/api/v2/permissions/resource/page/{raw_file_id}", headers=headers("ana-test")).status_code == 404
    assert (
        api.get(f"/api/v2/permissions/resource/page/{deleted_page_id}", headers=headers("ana-test")).status_code == 404
    )

    # Blocker 7: Non-manager Eve on page, tool, and credential ONLY sees her own row (never other actors!)
    r_page_eve = api.get(f"/api/v2/permissions/resource/page/{page_id}", headers=headers("eve-test"))
    assert r_page_eve.status_code == 200
    assert [e["actor"] for e in r_page_eve.json()["entries"]] == ["human:eve"]

    r_tool_eve = api.get(f"/api/v2/permissions/resource/tool/{tool_id}", headers=headers("eve-test"))
    assert r_tool_eve.status_code == 200
    assert r_tool_eve.json()["deep_link"] == f"/library/tools?tool=api:{tool_id}"
    assert [e["actor"] for e in r_tool_eve.json()["entries"]] == ["human:eve"]

    r_cred_eve = api.get(f"/api/v2/permissions/resource/credential/{cred_id}", headers=headers("eve-test"))
    assert r_cred_eve.status_code == 200
    assert [e["actor"] for e in r_cred_eve.json()["entries"]] == ["human:eve"]

    # Blocker 6: Dee inspecting Cara does NOT see Cara's standalone credential OR shared inbox Dee lacks access to!
    store.settings.test_identities["dee-browser"] = Identity(
        "human:dee", "human", "dee@acme.example", via_proxy=True, direct_human=True
    )
    r_dee_cara = api.get("/api/v2/permissions/subject/human:cara", headers=headers("dee-browser")).json()
    assert all(c["id"] != standalone_cred for c in r_dee_cara["credentials"])
    assert all(m["address"] != "cara@acme.test" for m in r_dee_cara["mailboxes"])
    assert all(m["address"] != "legal@acme.test" for m in r_dee_cara["mailboxes"])

    # Cara herself sees her standalone credential, personal mailbox, shared mailbox, and group-granted calendar!
    r_cara_self = api.get("/api/v2/permissions/me", headers=headers("cara-test")).json()
    assert any(c["id"] == standalone_cred for c in r_cara_self["credentials"])
    assert any(m["address"] == "cara@acme.test" for m in r_cara_self["mailboxes"])
    assert any(m["address"] == "legal@acme.test" for m in r_cara_self["mailboxes"])
    assert any(cal["id"] == cal_group and cal["source"] == "Group calendar grant" for cal in r_cara_self["calendars"])

    # Blocker 8: Disabled repo returns 404 to member Eve, 200 to Owner Ana; .git suffix normalizes cleanly
    assert (
        api.get("/api/v2/permissions/resource/repo/acme/disabled-repo", headers=headers("eve-test")).status_code == 404
    )
    assert (
        api.get("/api/v2/permissions/resource/repo/acme/disabled-repo", headers=headers("ana-test")).status_code == 200
    )
    assert (
        api.get("/api/v2/permissions/resource/repo/acme/webapp.git", headers=headers("ana-test")).json()["id"]
        == "acme/webapp"
    )

    # Should-fix 3: Un-granted tool has level='none' (never None / 'Direct grant'!)
    r_eve_me = api.get("/api/v2/permissions/me", headers=headers("eve-test")).json()
    assert all(isinstance(t["level"], str) and t["level"] for t in r_eve_me["tools"])

    # Task & Thread sanity + hidden tool/cred 404 parity
    assert (
        api.get(f"/api/v2/permissions/resource/task/{pub_task['id']}", headers=headers("eve-test")).status_code == 200
    )
    assert (
        api.get(f"/api/v2/permissions/resource/task/{priv_task['id']}", headers=headers("eve-test")).status_code == 404
    )
    assert api.get(f"/api/v2/permissions/resource/thread/{pub_thread}", headers=headers("eve-test")).status_code == 200
    assert api.get(f"/api/v2/permissions/resource/thread/{priv_thread}", headers=headers("eve-test")).status_code == 404
    assert _err_shape(api.get(f"/api/v2/permissions/resource/tool/{hidden_tool}", headers=headers("eve-test"))) == (
        404,
        "not_found",
        "Not found",
    )
    assert _err_shape(
        api.get(f"/api/v2/permissions/resource/credential/{hidden_cred}", headers=headers("eve-test"))
    ) == (
        404,
        "not_found",
        "Not found",
    )
    r_group_legal = api.get("/api/v2/permissions/resource/group/legal", headers=headers("ana-test"))
    assert r_group_legal.status_code == 200 and r_group_legal.json()["audience_mode"] == "everyone"
    # a team opens on Alignment, where the team chart is, with the menu on that team (`?team=`)
    assert r_group_legal.json()["deep_link"] == "/alignment?team=legal"
    for params, want in (
        ({"actor": "human:cara", "kind": "task", "id": pub_task["id"], "action": "manage"}, True),
        ({"actor": "human:eve", "kind": "task", "id": pub_task["id"], "action": "write"}, True),
        ({"actor": "human:eve", "kind": "thread", "id": pub_thread, "action": "read"}, True),
        ({"actor": "human:ana", "kind": "page", "id": page_id, "action": "manage"}, True),
        ({"actor": "bot:analyst", "kind": "credential", "id": cred_id, "action": "read"}, True),
        ({"actor": "bot:analyst", "kind": "credential", "id": cred_id, "action": "write"}, False),
        ({"actor": "bot:analyst", "kind": "repo", "id": "acme/webapp", "action": "read"}, True),
        ({"actor": "bot:analyst", "kind": "tool", "id": tool_id, "action": "read"}, True),
        ({"actor": "human:eve", "kind": "group", "id": "legal", "action": "write"}, False),
        ({"actor": "human:cara", "kind": "group", "id": "legal", "action": "write"}, True),
    ):
        r = api.get("/api/v2/permissions/explain", params=params, headers=headers("ana-test"))
        assert r.status_code == 200, (params, r.text)
        assert r.json()["allowed"] is want, (params, r.json())
    assert api.get("/api/v2/permissions/resource/bogus/1", headers=headers("ana-test")).status_code == 422
    assert (
        api.get(
            "/api/v2/permissions/explain",
            params={"actor": "me", "kind": "bot", "id": "analyst", "action": "nuke"},
            headers=headers("ana-test"),
        ).status_code
        == 422
    )
    # Website login tool (holder + group grant) & recorded meeting coverage
    with store.transaction() as c:
        web_tool = "tool-web-slack"
        c.execute(
            "INSERT INTO tools(id,name,service,base_url,kind,created_by,created_at,updated_at,everyone_reads) "
            "VALUES(?,?,?,?,?,?,?,?,0)",
            (web_tool, "Slack Web", "", "https://slack.com", "website", "human:ana", now, now),
        )
        web_cred = "cred-web-slack"
        c.execute(
            "INSERT INTO credentials(id,name,kind,created_at,updated_at,updated_by,created_by,tool_id,access_level,holder) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                web_cred,
                "Slack Login",
                "login",
                now,
                now,
                "human:ana",
                "human:ana",
                web_tool,
                "read_write",
                "human:cara",
            ),
        )
        c.execute(
            "INSERT INTO credential_grants(id,credential_id,subject,granted_by,created_at,access_level) "
            "VALUES(?,?,?,?,?,?)",
            (H.new_id(), web_cred, "group:legal", "human:ana", now, "read_write"),
        )
        rec_mtg = H.new_id()
        c.execute(
            "INSERT INTO meetings(id,title,owner,metadata,created_at,updated_at) VALUES(?,?,?,?,?,?)",
            (
                rec_mtg,
                "Team Sync",
                "human:ana",
                json.dumps({"kind": "meeting", "audience": "team", "private": False}),
                now,
                now,
            ),
        )
    r_web = api.get("/api/v2/permissions/resource/tool/tool-web-slack", headers=headers("ana-test"))
    assert r_web.status_code == 200 and r_web.json()["deep_link"] == "/library/tools?tool=website:tool-web-slack"
    assert (
        api.get(
            "/api/v2/permissions/explain",
            params={"actor": "human:cara", "kind": "tool", "id": "tool-web-slack", "action": "write"},
            headers=headers("ana-test"),
        ).json()["source"]
        == "Account holder"
    )
    assert (
        api.get(
            "/api/v2/permissions/explain",
            params={"actor": "human:fay", "kind": "credential", "id": "cred-web-slack", "action": "read"},
            headers=headers("ana-test"),
        ).json()["source"]
        == "Group grant"
    )
    r_rec = api.get(f"/api/v2/permissions/resource/meeting/{rec_mtg}", headers=headers("ana-test"))
    assert r_rec.status_code == 200 and r_rec.json()["audience_mode"] == "team"
    assert (
        api.get(
            "/api/v2/permissions/explain",
            params={"actor": "bot:analyst", "kind": "meeting", "id": rec_mtg, "action": "read"},
            headers=headers("ana-test"),
        ).json()["allowed"]
        is True
    )

    assert api.get("/api/v2/permissions/subject/bot:analyst", headers=headers("ana-test")).status_code == 200


def test_requests_deleted_tool_and_post_filter_limit(acme):
    """Blocker 9 & Should-fix 8: Deleted tool never crashes /requests; limit applies AFTER scoping; live may_unblock."""
    api, _tokens = acme
    _private_bot(api, "hidden-bot", owner="ana")
    now = H.now()
    with api.app.state.store.transaction() as c:
        # 2 requests for hidden-bot (newest) + 1 request for deleted tool for analyst
        for idx in range(2):
            c.execute(
                "INSERT INTO access_requests(id,subject,resource_type,resource_id,resource_name,level,kind,reason,"
                "requested_by,state,auto_approved,approvers,cards,repeats,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,'open',0,?,'{}',0,?)",
                (
                    f"req-hidden-{idx}",
                    "bot:hidden-bot",
                    "repository",
                    f"acme/secret-{idx}",
                    f"acme/secret-{idx}",
                    "read",
                    "repository_read",
                    "Secret reason",
                    "bot:hidden-bot",
                    json.dumps(["human:ana"]),
                    "2026-12-05T12:00:00Z",
                ),
            )
        c.execute(
            "INSERT INTO access_requests(id,subject,resource_type,resource_id,resource_name,level,kind,reason,"
            "requested_by,state,auto_approved,approvers,cards,repeats,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,'open',0,?,'{}',0,?)",
            (
                "req-deleted-tool",
                "bot:analyst",
                "tool",
                "deleted-tool-id",
                "Old Tool",
                "read_write",
                "tool_write",
                "Need old tool",
                "human:cara",
                json.dumps(["human:ana"]),
                now,
            ),
        )
        c.execute(
            "INSERT INTO access_requests(id,subject,resource_type,resource_id,resource_name,level,kind,reason,"
            "requested_by,state,auto_approved,approvers,cards,repeats,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,'open',0,?,'{}',0,?)",
            (
                "req-repo-cara",
                "bot:analyst",
                "repository",
                "acme/webapp",
                "acme/webapp",
                "read_write",
                "repository_write",
                "Need write",
                "human:cara",
                json.dumps(["human:ana"]),
                now,
            ),
        )

    # Cara requested req-repo-cara; even with limit=1 (while 2 newer hidden-bot rows exist!), Cara still gets her visible row!
    r_cara = api.get("/api/v2/permissions/requests", params={"limit": 1}, headers=headers("cara-test"))
    assert r_cara.status_code == 200, r_cara.text
    assert len(r_cara.json()["requests"]) == 1
    assert r_cara.json()["requests"][0]["id"] in ("req-deleted-tool", "req-repo-cara")

    # Owner Ana sees req-deleted-tool without crashing, with can_decide=False (tool deleted -> may_unblock is False)
    r_ana = api.get("/api/v2/permissions/requests", headers=headers("ana-test"))
    assert r_ana.status_code == 200, r_ana.text
    by_id = {x["id"]: x for x in r_ana.json()["requests"]}
    assert by_id["req-deleted-tool"]["can_decide"] is False
    assert by_id["req-repo-cara"]["can_decide"] is True
    assert by_id["req-repo-cara"]["can_grant_read_only"] is True

    # Eve (non-approver, non-requester, non-unblocker) sees nothing
    assert api.get("/api/v2/permissions/requests", headers=headers("eve-test")).json()["requests"] == []


def test_cli_and_mcp_permissions_flat_kwargs_and_discovery(acme):
    """Blocker 1 & Should-fix 10: Flat kwargs match real tico.py/mcp.py; MCP discovery includes permissions tools."""
    api_client, _tokens = acme

    # The permissions tools are offered to agents and listed to the Assistant
    expected_tools = {
        "tico_permissions_me",
        "tico_permissions_show",
        "tico_permissions_resource",
        "tico_permissions_check",
    }
    for name in expected_tools:
        assert name in hubtools.BY_NAME
        assert hubtools.BY_NAME[name]["writes"] is False
    assert expected_tools <= {t["name"] for t in cmd_access.listing(kind="bot")}
    assert expected_tools <= {t["name"] for t in cmd_access.listing(kind="assistant")}

    # Strict API adapter matching clients/tico.py:315 & backend/mcp.py:192 `get(self, path, /, **query)`
    class StrictRestAdapter:
        def get(self, path, /, **query):
            # Reject accidental `params={...}` dict nesting!
            assert "params" not in query, f"Must pass flat kwargs, not params=: {query}"
            resp = api_client.get("/api/v2/" + path, params=query, headers=headers("ana-test"))
            assert resp.status_code == 200, (path, query, resp.text)
            return resp.json()

    strict = StrictRestAdapter()
    me_res = perm_cmd.permissions_me(strict, {})
    assert me_res["subject"]["actor"] == "human:ana"
    show_res = perm_cmd.permissions_show(strict, {"actor": "human:cara"})
    assert show_res["subject"]["actor"] == "human:cara"
    res_out = perm_cmd.permissions_resource(strict, {"kind": "bot", "id": "analyst"})
    assert res_out["id"] == "analyst"
    chk_out = perm_cmd.permissions_check(
        strict, {"actor": "human:ana", "kind": "bot", "id": "analyst", "action": "read"}
    )
    assert chk_out["allowed"] is True

    # CLI parser & renderer (including groups + Org chart (direct access))
    parser = hubcli.parser()
    assert parser.parse_args(["permissions", "me"]).fn == "permissions me"
    assert parser.parse_args(["permissions", "check", "human:ana", "bot", "analyst"]).action == "read"
    rendered = perm_cmd._render_subject(
        None,
        {
            **show_res,
            "inspected_via": PV.CHAIN_BROWSER_ONLY,
            "chain_browser_only": True,
            "manages": [{"actor": "human:fay"}],
            "credentials": [{"id": "c1", "name": "Stripe", "level": "read", "source": "Direct grant"}],
            "tools": [{"id": "t1", "name": "Stripe", "level": "read", "source": "Direct grant"}],
            "repos": [{"full_name": "acme/web", "access": "read", "source": "Team repository"}],
            "pages": [{"id": "p1", "title": "KPI", "source": "Readable page"}],
            "mailboxes": [
                {"address": "cara@acme.test", "kind": "personal", "level": "read_write", "source": "Own mailbox"}
            ],
            "calendars": [{"name": "Legal Cal", "level": "read", "source": "Group calendar grant"}],
        },
    )
    assert PV.CHAIN_BROWSER_ONLY in rendered
    assert "Groups (" in rendered
    assert PV.CHAIN_BROWSER_ONLY in perm_cmd._render_resource(
        None,
        {
            "kind": "bot",
            "id": "analyst",
            "title": "Analyst",
            "audience_mode": "private",
            "entries": [
                {
                    "actor": "human:dee",
                    "name": "Dee",
                    "see": True,
                    "read": True,
                    "write": False,
                    "manage": False,
                    "source": PV.CHAIN_BROWSER_ONLY,
                    "chain_browser_only": True,
                }
            ],
        },
    )
    assert "No visible actors" in perm_cmd._render_resource(
        None, {"kind": "bot", "id": "x", "title": "X", "audience_mode": "private", "entries": []}
    )
    assert perm_cmd._render_check(None, chk_out).startswith("ALLOW:")


def test_round2_recorded_meeting_bot_private_reason_and_unregistered_repo(acme):
    """Opus Round 2 regressions: recorded-meeting bot private gate, private-task request reason redaction, unregistered bot repo gate."""
    api, _tokens = acme
    store = api.app.state.store
    now = H.now()

    # 1. Recorded meetings: `audience="team"` with `private=True` (bot NOT allowed) vs `private=False` (bot allowed)
    rec_priv = H.new_id()
    rec_pub = H.new_id()
    with store.transaction() as c:
        c.execute(
            "INSERT INTO meetings(id,title,owner,metadata,created_at,updated_at) VALUES(?,?,?,?,?,?)",
            (
                rec_priv,
                "Team Private Note",
                "ana@acme.example",
                json.dumps({"kind": "meeting", "audience": "team", "private": True}),
                now,
                now,
            ),
        )
        c.execute(
            "INSERT INTO meetings(id,title,owner,metadata,created_at,updated_at) VALUES(?,?,?,?,?,?)",
            (
                rec_pub,
                "Team Shared Meeting",
                "ana@acme.example",
                json.dumps({"kind": "meeting", "audience": "team", "private": False}),
                now,
                now,
            ),
        )

    exp_priv = api.get(
        "/api/v2/permissions/explain",
        params={"actor": "bot:analyst", "kind": "meeting", "id": rec_priv, "action": "read"},
        headers=headers("ana-test"),
    )
    assert exp_priv.status_code == 200, exp_priv.text
    assert exp_priv.json()["allowed"] is False

    exp_pub = api.get(
        "/api/v2/permissions/explain",
        params={"actor": "bot:analyst", "kind": "meeting", "id": rec_pub, "action": "read"},
        headers=headers("ana-test"),
    )
    assert exp_pub.status_code == 200, exp_pub.text
    assert exp_pub.json()["allowed"] is True

    # 2. Private-task `reason` redaction in /permissions/requests:
    # Eve owns a private task; a tool request tied to that task has a sensitive reason.
    # Admin Ben can unblock the tool (so Ben sees the request) but is NOT a recipient/party and CANNOT read Eve's private task -> reason must be redacted to ""!
    bot(api, "shared-helper")
    priv_task_id = H.new_id()
    req_id = "req-private-task-reason"
    with store.transaction() as c:
        c.execute(
            "INSERT INTO tools(id,name,service,base_url,auth_scheme,created_by,created_at,updated_at,kind,audience,everyone_reads) "
            "VALUES('tool-reason','Reason Tool','svc','https://reason.example','bearer','human:ana',?,?,'api',?,0)",
            (now, now, json.dumps({"everyone": False, "people": ["eve", "ben"], "teams": [], "bots": []})),
        )
        c.execute(
            "INSERT INTO tasks(id,title,requester_id,owner_id,status,private) "
            "VALUES(?,'Eve Secret Deal','human:eve','human:eve','open',1)",
            (priv_task_id,),
        )
        c.execute(
            "INSERT INTO access_requests(id,subject,resource_type,resource_id,resource_name,level,kind,reason,"
            "requested_by,task_id,state,auto_approved,approvers,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                req_id,
                "bot:shared-helper",
                "tool",
                "tool-reason",
                "Reason Tool",
                "read",
                "api",
                "Confidential M&A term sheet",
                "human:eve",
                priv_task_id,
                "open",
                0,
                json.dumps(["human:ana"]),
                now,
            ),
        )

    ben_reqs = {
        x["id"]: x for x in api.get("/api/v2/permissions/requests", headers=headers("ben-test")).json()["requests"]
    }
    assert req_id in ben_reqs
    assert ben_reqs[req_id]["reason"] == ""

    eve_reqs = {
        x["id"]: x for x in api.get("/api/v2/permissions/requests", headers=headers("eve-test")).json()["requests"]
    }
    assert req_id in eve_reqs
    assert eve_reqs[req_id]["reason"] == "Confidential M&A term sheet"

    # 3. Unregistered bot repo (missing from `repositories` table) is still gated by `_caller_can_see_repo`
    _private_bot(api, "stealth-repo-bot", owner="ana")
    with store.transaction() as c:
        c.execute("UPDATE bot_config SET repo='acme/stealth-only' WHERE bot='stealth-repo-bot'")
    with store.read_transaction() as c:
        eve_ident = store.settings.test_identities["eve-test"]
        ana_ident = store.settings.test_identities["ana-test"]
        synthetic = {"full_name": "acme/stealth-only", "enabled": 1, "bot_repo": 1}
        assert PV._caller_can_see_repo(c, api.app.state.auth, eve_ident, synthetic, "acme") is False
        assert PV._caller_can_see_repo(c, api.app.state.auth, ana_ident, synthetic, "acme") is True


def test_a_read_write_grant_on_a_read_key_reads_as_the_proxy_reads_it(acme):
    """The Permissions page reads a grant's level by the rule the tool's proxy enforces (credentials.grant_level): a
    Read & write grant on a read-only key is Read, on the subject's page and in Explain."""
    api, _ = acme
    now = H.now()
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO credentials(id,name,kind,created_at,updated_at,updated_by,created_by,access_level) "
            "VALUES('cred-read-key','Read Key','api_key',?,?,'human:ana','human:ana','read')",
            (now, now),
        )
        c.execute(
            "INSERT INTO credential_grants(id,credential_id,subject,granted_by,created_at,access_level) "
            "VALUES(?,'cred-read-key','human:eve','human:ana',?,'read_write')",
            (H.new_id(), now),
        )
    me = api.get("/api/v2/permissions/me", headers=headers("eve-test")).json()
    assert [(k["level"], k["source"]) for k in me["credentials"] if k["id"] == "cred-read-key"] == [
        ("read", "Direct grant")
    ]
    for action, allowed in (("read", True), ("write", False)):
        got = api.get(
            "/api/v2/permissions/explain",
            params={"actor": "human:eve", "kind": "credential", "id": "cred-read-key", "action": action},
            headers=headers("ana-test"),
        )
        assert got.status_code == 200, got.text
        assert got.json()["allowed"] is allowed, got.json()


def test_is_direct_human_unified_with_visibility_viewer(acme):
    """permissions_view.is_direct_human and visibility.viewer.is_direct_human are the same Guard S4 predicate."""
    from backend.visibility import viewer as vis_viewer

    api, _ = acme
    assert PV.is_direct_human is vis_viewer.is_direct_human

    browser_dee = Identity("human:dee", "human", "dee@acme.example", via_proxy=True, direct_human=True)
    cases = [
        (browser_dee, True),
        (Identity("human:dee", "human", "dee@acme.example", direct_human=False), False),
        (Identity("human:dee", "human", "dee@acme.example", direct_human=True, via_token=True), True),
        (Identity("human:dee", "human", "dee@acme.example", direct_human=True, via="assistant"), False),
        (Identity("human:dee", "human", "dee@acme.example", direct_human=True, support="full"), False),
        (Identity("human:dee", "human", "dee@acme.example", direct_human=True, view="v1"), False),
        (Identity("human:dee", "human", "dee@acme.example", direct_human=True, agent=True), False),
        (Identity("human:dee", "human", "dee@acme.example", direct_human=True, attempt_id="att-1"), False),
        (Identity("human:dee", "human", "dee@acme.example", direct_human=True, task_actor="bot:analyst"), False),
        (Identity("human:dee", "human", direct_human=True, runner_id="runner-1"), False),
        (Identity("service:test", "service", direct_human=True, scope="tasks"), False),
        (Identity("bot:analyst", "bot", direct_human=True), False),
    ]
    for ident, expected in cases:
        assert PV.is_direct_human(ident) is expected, ident
        assert vis_viewer.is_direct_human(ident) is expected, ident

    api.app.state.store.settings.test_identities["dee-browser"] = browser_dee
    assert api.get("/api/v2/permissions/me", headers=headers("dee-test")).json()["caller_direct_human"] is False
    assert api.get("/api/v2/permissions/me", headers=headers("dee-browser")).json()["caller_direct_human"] is True
    assert _err_shape(api.get("/api/v2/permissions/subject/human:cara", headers=headers("dee-test"))) == (
        404,
        "not_found",
        "Not found",
    )
    assert api.get("/api/v2/permissions/subject/human:cara", headers=headers("dee-browser")).status_code == 200

    # Local loopback owner (`role='owner'`, `direct_human=False`, `via_token=False`) still sees the full
    # resource access roster on `/resource`, while an owner personal API token (`via_token=True`) stays
    # restricted to their own row.
    local_owner = api.get("/api/v2/permissions/resource/bot/analyst", headers=headers("ana-test"))
    assert local_owner.status_code == 200
    assert len(local_owner.json()["entries"]) > 1

    api.app.state.store.settings.test_identities["ana-token"] = Identity(
        "human:ana", "owner", "ana@acme.example", via_token=True, direct_human=True, token_label="cli"
    )
    token_owner = api.get("/api/v2/permissions/resource/bot/analyst", headers=headers("ana-token"))
    assert token_owner.status_code == 200
    assert [e["actor"] for e in token_owner.json()["entries"]] == ["human:ana"]
