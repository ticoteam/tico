"""Tests for Permissions Simplification Wave 2: backend/permissions_view.py and clients/commands/permissions.py.

Covers S13 anti-leak 404 parity (unseen Private bots, non-subordinates, nonexistent actors),
org-chart chain inspection (`Org chart (browser only)`), all 9 resource kinds, explain,
requests & rules views, and `tico permissions` CLI + MCP tools.
"""

from __future__ import annotations

import json
import pytest

from backend.tests.slug_ids import bot_ids_are_their_slugs  # noqa: F401
from backend import bot_settings as BS
from backend import permissions_view as PV
from backend.store import H
from backend.tests.helpers.api import headers
from backend.tests.helpers.bot_access import bot
from backend.tests.helpers.teammate_access import NOBODY, acme, set_access  # noqa: F401
from clients import hubcli, hubtools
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
    # Create a Private bot owned by Ana (invisible to Eve and Cara)
    _private_bot(api, "vault-bot", owner="ana")

    # Self inspection via /me and /subject/me
    r_me = api.get("/api/v2/permissions/me", headers=headers("eve-test"))
    assert r_me.status_code == 200, r_me.text
    me_data = r_me.json()
    assert me_data["subject"]["actor"] == "human:eve"
    assert me_data["inspected_via"] == "self"
    assert me_data["chain_browser_only"] is False
    # Private bot must never appear in Eve's bot list
    assert all(b["bot"] != "vault-bot" for b in me_data["bots"])

    r_sub_me = api.get("/api/v2/permissions/subject/me", headers=headers("eve-test"))
    assert r_sub_me.status_code == 200
    assert r_sub_me.json()["subject"]["actor"] == "human:eve"

    # S13 anti-leak 404 parity: nonexistent actor, unseen private bot, non-subordinate peer, and boss
    # MUST return the exact same 404 status, error code, and detail message (never 403!).
    r_missing = api.get("/api/v2/permissions/subject/bot:does-not-exist", headers=headers("eve-test"))
    r_private = api.get("/api/v2/permissions/subject/bot:vault-bot", headers=headers("eve-test"))
    r_peer = api.get("/api/v2/permissions/subject/human:cara", headers=headers("eve-test"))
    r_boss = api.get("/api/v2/permissions/subject/human:dee", headers=headers("cara-test"))
    r_bad_prefix = api.get("/api/v2/permissions/subject/bogus:123", headers=headers("eve-test"))

    expected = (404, "not_found", "Actor not found")
    assert _err_shape(r_missing) == expected
    assert _err_shape(r_private) == expected
    assert _err_shape(r_peer) == expected
    assert _err_shape(r_boss) == expected
    assert _err_shape(r_bad_prefix) == expected


def test_org_chart_subordinate_and_owner_admin_inspection(acme):
    api, _tokens = acme
    # Dee is Cara's direct manager on Acme's org chart -> Dee can inspect Cara via org chart
    r_dee = api.get("/api/v2/permissions/subject/human:cara", headers=headers("dee-test"))
    assert r_dee.status_code == 200, r_dee.text
    data = r_dee.json()
    assert data["subject"]["actor"] == "human:cara"
    assert data["inspected_via"] == PV.CHAIN_BROWSER_ONLY
    assert data["chain_browser_only"] is True
    # Bare person id and person: prefix also resolve cleanly
    assert api.get("/api/v2/permissions/subject/person:cara", headers=headers("dee-test")).status_code == 200
    assert api.get("/api/v2/permissions/subject/cara", headers=headers("dee-test")).status_code == 200

    # Owner (Ana) and Admin (Ben) can inspect anyone
    for tok in ("ana-test", "ben-test"):
        r = api.get("/api/v2/permissions/subject/human:eve", headers=headers(tok))
        assert r.status_code == 200, r.text
        assert r.json()["inspected_via"] == "owner_or_admin"
        assert r.json()["chain_browser_only"] is False

    # Dee's own /me includes Cara under manages
    r_dee_me = api.get("/api/v2/permissions/me", headers=headers("dee-test"))
    assert r_dee_me.status_code == 200
    managed_ids = {m["actor"] for m in r_dee_me.json()["manages"]}
    assert "human:cara" in managed_ids


def test_private_bot_resource_and_explain_anti_leak_and_chain_label(acme):
    api, _tokens = acme
    # Create a private bot reporting to Dee, owned by Cara (invisible to Eve, visible to Dee via org chart)
    _private_bot(api, "secret-helper", owner="cara", reports_to="human:dee")

    # Eve cannot see secret-helper -> 404 on resource and explain (never 403!)
    r_res_eve = api.get("/api/v2/permissions/resource/bot/secret-helper", headers=headers("eve-test"))
    r_res_missing = api.get("/api/v2/permissions/resource/bot/no-such-bot", headers=headers("eve-test"))
    assert _err_shape(r_res_eve) == (404, "not_found", "Resource not found")
    assert _err_shape(r_res_missing) == (404, "not_found", "Resource not found")

    r_exp_eve = api.get(
        "/api/v2/permissions/explain",
        params={"actor": "me", "kind": "bot", "id": "secret-helper", "action": "read"},
        headers=headers("eve-test"),
    )
    assert _err_shape(r_exp_eve) == (404, "not_found", "Resource not found")

    # Eve inspecting Cara on a visible bot -> 404 because Eve cannot inspect Cara
    r_exp_peer = api.get(
        "/api/v2/permissions/explain",
        params={"actor": "human:cara", "kind": "bot", "id": "analyst", "action": "read"},
        headers=headers("eve-test"),
    )
    assert _err_shape(r_exp_peer) == (404, "not_found", "Actor not found")

    # Dee sits above secret-helper on the org chart -> allowed via Org chart (browser only)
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
    assert PV.CHAIN_BROWSER_ONLY in exp["reason"]

    # Resource view for Ana (owner) lists visible actors and marks chain-only oversight
    r_res_ana = api.get("/api/v2/permissions/resource/bot/secret-helper", headers=headers("ana-test"))
    assert r_res_ana.status_code == 200, r_res_ana.text
    res_data = r_res_ana.json()
    assert res_data["audience_mode"] == "private"
    by_actor = {e["actor"]: e for e in res_data["entries"]}
    assert by_actor["human:cara"]["source"] == "Bot owner"
    assert by_actor["human:dee"]["chain_browser_only"] is True
    assert by_actor["human:dee"]["source"] == PV.CHAIN_BROWSER_ONLY
    assert "human:eve" not in by_actor

    # Open resource viewed by Eve MUST NOT leak the private bot in entries!
    r_group_eve = api.get("/api/v2/permissions/resource/group/legal", headers=headers("eve-test"))
    assert r_group_eve.status_code == 200
    assert all(e["actor"] != "bot:secret-helper" for e in r_group_eve.json()["entries"])


def test_resource_and_explain_across_all_kinds(acme):
    api, _tokens = acme
    store = api.app.state.store
    now = H.now()

    with store.transaction() as c:
        # 1. Company task & private task
        pub_task = H.task_create(c, "bot:analyst", "Public quarterly report", "details", "human:cara")
        priv_task = H.task_create(c, "human:cara", "Private HR note", "secret", "human:cara", private=True)
        # 2. Company thread & private thread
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
        # 3. Page (bot_files)
        page_id = H.new_id()
        c.execute(
            "INSERT INTO bot_files(id,bot_id,scope,identity,title,kind,mime,locator,current_version,state,"
            "first_activity_at,last_activity_at,archived) VALUES(?,?,?,?,?,?,?,?,1,'ready',?,?,0)",
            (page_id, "analyst", "public", "dash.html", "KPI Dashboard", "page", "text/html", "dash.html", now, now),
        )
        # 4. Tool + Credential + Grant + Hidden tool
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
        hidden_cred = "cred-secret-1"
        c.execute(
            "INSERT INTO credentials(id,name,kind,created_at,updated_at,updated_by,created_by,tool_id,access_level) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (hidden_cred, "Secret Key", "api_key", now, now, "human:ana", "human:ana", hidden_tool, "read_write"),
        )
        # 5. Repository
        store.settings.github_owner = "acme"
        c.execute(
            "INSERT INTO repositories(id,full_name,enabled,bot_repo,default_branch,reachable,updated_at) "
            "VALUES(?,?,1,0,'main',1,?)",
            (H.new_id(), "acme/webapp", now),
        )
        c.execute(
            "INSERT INTO bot_repo_access(bot,full_name,access) VALUES('analyst','acme/webapp','read')",
        )
        # Set analyst's repo_access_mode to 'chosen' so chosen grants take effect
        raw_cfg = BS.one(c, "analyst")[0] or "{}"
        BS.write(c, "analyst", {**json.loads(raw_cfg), "repo_access_mode": "chosen"})
        # 6. Live meeting (private to Cara)
        meeting_id = H.new_id()
        c.execute(
            "INSERT INTO live_meetings(id,title,owner_actor,visibility,state,window_ms,started_at,created_at,updated_at) "
            "VALUES(?,?,?,'private','live',30000,?,?,?)",
            (meeting_id, "Cara 1:1", "human:cara", now, now, now),
        )
        # 7. Mailbox & calendar for Cara
        mb_id = H.new_id()
        c.execute(
            "INSERT INTO mailboxes(id,address,person_id,kind,connection,status,created_by,created_at,updated_at) "
            "VALUES(?,?,?,'personal','workspace','active','human:ana',?,?)",
            (mb_id, "cara@acme.test", "cara", now, now),
        )
        cal_id = H.new_id()
        c.execute(
            "INSERT INTO calendars(id,owner_type,owner_id,name,home,created_by,created_at,updated_at) "
            "VALUES(?,'human','cara','Cara Calendar','tico','human:cara',?,?)",
            (cal_id, now, now),
        )

    # Task: Eve reads pub_task, gets 404 on priv_task; Cara reads priv_task
    assert (
        api.get(f"/api/v2/permissions/resource/task/{pub_task['id']}", headers=headers("eve-test")).status_code == 200
    )
    assert (
        api.get(f"/api/v2/permissions/resource/task/{priv_task['id']}", headers=headers("eve-test")).status_code == 404
    )
    r_priv_task = api.get(f"/api/v2/permissions/resource/task/{priv_task['id']}", headers=headers("cara-test"))
    assert r_priv_task.status_code == 200
    assert r_priv_task.json()["audience_mode"] == "private"

    # Thread: Eve reads pub_thread, gets 404 on priv_thread; Cara reads priv_thread
    assert api.get(f"/api/v2/permissions/resource/thread/{pub_thread}", headers=headers("eve-test")).status_code == 200
    assert api.get(f"/api/v2/permissions/resource/thread/{priv_thread}", headers=headers("eve-test")).status_code == 404
    assert (
        api.get(f"/api/v2/permissions/resource/thread/{priv_thread}", headers=headers("cara-test")).status_code == 200
    )

    # Page
    r_page = api.get(f"/api/v2/permissions/resource/page/{page_id}", headers=headers("ana-test"))
    assert r_page.status_code == 200
    assert r_page.json()["title"] == "KPI Dashboard"

    # Tool & Credential: Eve gets 404 on hidden_tool and hidden_cred; Ana sees both
    assert api.get(f"/api/v2/permissions/resource/tool/{hidden_tool}", headers=headers("eve-test")).status_code == 404
    assert (
        api.get(f"/api/v2/permissions/resource/credential/{hidden_cred}", headers=headers("eve-test")).status_code
        == 404
    )
    r_tool = api.get(f"/api/v2/permissions/resource/tool/{tool_id}", headers=headers("ana-test"))
    assert r_tool.status_code == 200
    r_cred = api.get(f"/api/v2/permissions/resource/credential/{cred_id}", headers=headers("ana-test"))
    assert r_cred.status_code == 200
    assert any(e["actor"] == "bot:analyst" and e["read"] for e in r_cred.json()["entries"])

    # Repo (path with slash!)
    r_repo = api.get("/api/v2/permissions/resource/repo/acme/webapp", headers=headers("ana-test"))
    assert r_repo.status_code == 200, r_repo.text
    assert r_repo.json()["id"] == "acme/webapp"

    # Group: unseen group returns 404 (narrow all levels since read/write imply see)
    set_access(
        api,
        "groups/contracts",
        token="ana-test",
        see={"teams": ["legal"]},
        read={"teams": ["legal"]},
        write={"teams": ["legal"]},
    )
    assert api.get("/api/v2/permissions/resource/group/contracts", headers=headers("eve-test")).status_code == 404
    assert api.get("/api/v2/permissions/resource/group/contracts", headers=headers("cara-test")).status_code == 200

    # Meeting: Eve gets 404, Cara gets 200
    assert api.get(f"/api/v2/permissions/resource/meeting/{meeting_id}", headers=headers("eve-test")).status_code == 404
    r_mtg = api.get(f"/api/v2/permissions/resource/meeting/{meeting_id}", headers=headers("cara-test"))
    assert r_mtg.status_code == 200
    assert any(e["actor"] == "human:cara" and e["manage"] for e in r_mtg.json()["entries"])

    # Subject view for Cara herself includes her personal mailbox & calendar; Dee inspecting Cara does NOT see them
    r_cara_self = api.get("/api/v2/permissions/me", headers=headers("cara-test")).json()
    assert any(m["address"] == "cara@acme.test" for m in r_cara_self["mailboxes"])
    assert any(cal["id"] == cal_id for cal in r_cara_self["calendars"])
    r_dee_cara = api.get("/api/v2/permissions/subject/human:cara", headers=headers("dee-test")).json()
    assert all(m["address"] != "cara@acme.test" for m in r_dee_cara["mailboxes"])
    assert all(cal["id"] != cal_id for cal in r_dee_cara["calendars"])

    # Subject view for Analyst (by Ana) includes credentials, tools, pages
    r_bot = api.get("/api/v2/permissions/subject/bot:analyst", headers=headers("ana-test")).json()
    assert any(c["id"] == cred_id for c in r_bot["credentials"])
    assert any(t["id"] == tool_id for t in r_bot["tools"])
    assert any(p["id"] == page_id for p in r_bot["pages"])

    # Explain across kinds (task, thread, page, credential, repo, tool, group, meeting)
    for params, want in (
        ({"actor": "human:cara", "kind": "task", "id": pub_task["id"], "action": "read"}, True),
        ({"actor": "human:eve", "kind": "thread", "id": pub_thread, "action": "read"}, True),
        ({"actor": "human:ana", "kind": "page", "id": page_id, "action": "read"}, True),
        ({"actor": "bot:analyst", "kind": "credential", "id": cred_id, "action": "read"}, True),
        ({"actor": "bot:analyst", "kind": "credential", "id": cred_id, "action": "write"}, False),
        ({"actor": "bot:analyst", "kind": "repo", "id": "acme/webapp", "action": "read"}, True),
        ({"actor": "bot:analyst", "kind": "tool", "id": tool_id, "action": "read"}, True),
        ({"actor": "human:eve", "kind": "group", "id": "legal", "action": "write"}, False),
    ):
        r = api.get("/api/v2/permissions/explain", params=params, headers=headers("ana-test"))
        assert r.status_code == 200, (params, r.text)
        assert r.json()["allowed"] is want, (params, r.json())

    # Private live meeting explain: Ana (not a member) gets 404; Cara (owner) gets 200 allowed=True
    r_mtg_ana = api.get(
        "/api/v2/permissions/explain",
        params={"actor": "human:cara", "kind": "meeting", "id": meeting_id, "action": "manage"},
        headers=headers("ana-test"),
    )
    assert r_mtg_ana.status_code == 404
    r_mtg_cara = api.get(
        "/api/v2/permissions/explain",
        params={"actor": "me", "kind": "meeting", "id": meeting_id, "action": "manage"},
        headers=headers("cara-test"),
    )
    assert r_mtg_cara.status_code == 200 and r_mtg_cara.json()["allowed"] is True

    # Private bot home repo returns 404 to unseen caller
    _private_bot(api, "repo-secret-bot", owner="ana")
    with store.transaction() as c:
        c.execute("UPDATE bot_config SET repo='acme/bot-repo-secret-bot' WHERE bot='repo-secret-bot'")
        c.execute(
            "INSERT INTO repositories(id,full_name,enabled,bot_repo,default_branch,reachable,updated_at) "
            "VALUES(?,?,1,1,'main',1,?)",
            (H.new_id(), "acme/bot-repo-secret-bot", now),
        )
    assert (
        api.get("/api/v2/permissions/resource/repo/acme/bot-repo-secret-bot", headers=headers("eve-test")).status_code
        == 404
    )
    assert (
        api.get("/api/v2/permissions/resource/repo/acme/bot-repo-secret-bot", headers=headers("ana-test")).status_code
        == 200
    )

    assert api.get("/api/v2/permissions/resource/bogus/1", headers=headers("ana-test")).status_code == 422
    assert (
        api.get(
            "/api/v2/permissions/explain",
            params={"actor": "me", "kind": "bot", "id": "analyst", "action": "nuke"},
            headers=headers("ana-test"),
        ).status_code
        == 422
    )


def test_requests_and_rules_endpoints(acme):
    api, _tokens = acme
    _private_bot(api, "hidden-bot", owner="ana")
    now = H.now()
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO access_requests(id,subject,resource_type,resource_id,resource_name,level,kind,reason,"
            "requested_by,state,auto_approved,approvers,cards,repeats,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,'open',0,?,'{}',0,?)",
            (
                "req-open-1",
                "bot:analyst",
                "repository",
                "acme/webapp",
                "acme/webapp",
                "read",
                "repository_read",
                "Need code context",
                "bot:analyst",
                json.dumps(["human:ana"]),
                now,
            ),
        )
        c.execute(
            "INSERT INTO access_requests(id,subject,resource_type,resource_id,resource_name,level,kind,reason,"
            "requested_by,state,auto_approved,approvers,cards,repeats,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,'open',0,?,'{}',0,?)",
            (
                "req-hidden-1",
                "bot:hidden-bot",
                "repository",
                "acme/secret",
                "acme/secret",
                "read",
                "repository_read",
                "Secret",
                "bot:hidden-bot",
                json.dumps(["human:ana"]),
                now,
            ),
        )

    # Owner sees both requests with can_decide=True
    r_ana = api.get("/api/v2/permissions/requests", headers=headers("ana-test")).json()
    assert r_ana["open_count"] == 2
    assert {x["id"] for x in r_ana["requests"]} == {"req-open-1", "req-hidden-1"}
    assert all(x["can_decide"] for x in r_ana["requests"])

    # Eve sees neither (not approver/admin/subordinate, and hidden-bot is invisible!)
    r_eve = api.get("/api/v2/permissions/requests", headers=headers("eve-test")).json()
    assert r_eve["requests"] == []

    # Rules readable by everyone, editable according to role
    owner_rules = api.get("/api/v2/permissions/rules", headers=headers("ana-test")).json()
    admin_rules = api.get("/api/v2/permissions/rules", headers=headers("ben-test")).json()
    member_rules = api.get("/api/v2/permissions/rules", headers=headers("eve-test")).json()
    assert owner_rules["can_edit_all"] is True
    assert admin_rules["can_edit_all"] is False and admin_rules["can_edit_admin_rules"] is True
    assert member_rules["can_edit_all"] is False and member_rules["can_edit_admin_rules"] is False
    assert "agent_ops_manages_bots" in member_rules["rules"]


def test_cli_and_mcp_permissions_commands():
    # MCP tools are registered and read-only
    for name in (
        "tico_permissions_me",
        "tico_permissions_show",
        "tico_permissions_resource",
        "tico_permissions_check",
    ):
        assert name in hubtools.BY_NAME
        assert hubtools.BY_NAME[name]["writes"] is False

    # CLI parser accepts all 4 subcommands
    parser = hubcli.parser()
    assert parser.parse_args(["permissions", "me"]).fn == "permissions me"
    show_args = parser.parse_args(["permissions", "show", "bot:scout"])
    assert show_args.fn == "permissions show" and show_args.actor == "bot:scout"
    res_args = parser.parse_args(["permissions", "resource", "repo", "acme/webapp"])
    assert res_args.fn == "permissions resource" and res_args.kind == "repo" and res_args.id == "acme/webapp"
    chk_default = parser.parse_args(["permissions", "check", "human:dee", "bot", "secret-helper"])
    assert chk_default.fn == "permissions check" and chk_default.action == "read"
    chk_write = parser.parse_args(["permissions", "check", "human:dee", "bot", "secret-helper", "write"])
    assert chk_write.action == "write"

    # Tool handlers call expected REST paths and render marks Org chart (browser only)
    calls = []

    class FakeApi:
        def get(self, path, params=None):
            calls.append((path, params))
            return {"ok": True}

    api = FakeApi()
    perm_cmd.permissions_me(api, {})
    perm_cmd.permissions_show(api, {"actor": "human:cara"})
    perm_cmd.permissions_resource(api, {"kind": "repo", "id": "acme/webapp"})
    perm_cmd.permissions_check(api, {"actor": "human:dee", "kind": "bot", "id": "secret-helper", "action": "read"})
    assert calls == [
        ("permissions/me", None),
        ("permissions/subject/human%3Acara", None),
        ("permissions/resource/repo/acme/webapp", None),
        ("permissions/explain", {"actor": "human:dee", "kind": "bot", "id": "secret-helper", "action": "read"}),
    ]

    rendered_sub = perm_cmd._render_subject(
        None,
        {
            "subject": {"actor": "human:cara", "name": "Cara", "role": "member"},
            "inspected_via": PV.CHAIN_BROWSER_ONLY,
            "chain_browser_only": True,
            "manages": [{"actor": "human:fay"}],
            "bots": [
                {
                    "bot": "secret-helper",
                    "see": True,
                    "read": True,
                    "write": False,
                    "manage": False,
                    "source": PV.CHAIN_BROWSER_ONLY,
                    "chain_browser_only": True,
                }
            ],
            "credentials": [{"id": "c1", "name": "Stripe", "level": "read", "source": "Direct grant"}],
            "tools": [{"id": "t1", "name": "Stripe", "level": "read", "source": "Direct grant"}],
            "repos": [{"full_name": "acme/web", "access": "read", "source": "Repo mode (chosen)"}],
            "pages": [{"id": "p1", "title": "KPI", "source": "Readable page"}],
            "mailboxes": [
                {"address": "cara@acme.test", "kind": "personal", "level": "read_write", "source": "Own mailbox"}
            ],
            "calendars": [{"name": "Cara Cal", "level": "read_write", "source": "Own calendar"}],
        },
    )
    assert PV.CHAIN_BROWSER_ONLY in rendered_sub and "Manages (1)" in rendered_sub and "Stripe" in rendered_sub
    assert "No visible actors" in perm_cmd._render_resource(
        None, {"kind": "bot", "id": "x", "title": "X", "audience_mode": "private", "entries": []}
    )

    rendered_res = perm_cmd._render_resource(
        None,
        {
            "kind": "bot",
            "id": "secret-helper",
            "title": "Secret Helper",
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
    assert PV.CHAIN_BROWSER_ONLY in rendered_res

    rendered_chk = perm_cmd._render_check(
        None,
        {
            "actor": "human:dee",
            "kind": "bot",
            "id": "secret-helper",
            "action": "read",
            "allowed": True,
            "reason": "human:dee may read bot:secret-helper via Org chart (browser only)",
            "source": PV.CHAIN_BROWSER_ONLY,
            "chain_browser_only": True,
        },
    )
    assert rendered_chk.startswith("ALLOW:") and PV.CHAIN_BROWSER_ONLY in rendered_chk
