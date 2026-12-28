"""The Tools row on a bot's page: the route's shape, that no secret can reach it, that a runner from
before the report still gets a row, and that a private bot's tools stay private (docs/creating-bots.md)."""

import json

from backend import views
from backend.store import H
from backend.tests.helpers.api import assign, get, headers, post, ready, restrict, runner  # noqa: F401  (fixtures)
from backend.tests.helpers.credentials import setup
from backend.tests.helpers.model_subscriptions import add, company, machine, on, pick
from backend.tests.helpers.bot_tools import configure, report

TOOLS = [
    {
        "service": "posthog",
        "identity": "PostHog project 12345 (US), personal key",
        "can": ["read"],
        "scope": {"project": "12345"},
        "env": "POSTHOG_KEY",
        "note": "funnels only",
        "credential": "missing",
    },
    {
        "service": "slack",
        "identity": "Acme workspace",
        "can": ["read", "post"],
        "scope": {"channels": ["#ops", "#launch"]},
        "env": "SLACK_TOKEN",
        "credential": "present",
    },
    {"service": "meeting-notes", "can": ["use"], "credential": "not-declared"},
]


def tools_of(api, bot="ops", who="ana-test"):
    return get(api, f"bots/{bot}/tools", token=who)


def test_the_row_lists_the_model_the_repository_and_each_declared_tool(api):
    configure(api)
    machine = runner(api)
    assign(api, machine, "ops")
    assert report(api, machine, "ops", TOOLS).status_code == 200
    page = tools_of(api)
    assert set(page) == {"bot", "tools", "computer", "online", "reported_at"}
    assert page["computer"] == "Test Mac" and page["online"] is True
    by_id = {t["id"]: t for t in page["tools"]}
    assert [t["id"] for t in page["tools"]] == ["model", "repo", "posthog", "slack", "meeting-notes"]
    assert all(
        {"id", "service", "name", "logo_key", "identity", "can", "scope", "note", "status"} <= set(t)
        for t in page["tools"]
    )
    model = by_id["model"]
    assert (model["name"], model["identity"], model["logo_key"], model["status"]) == (
        "Codex",
        "openai/gpt-6-luna",
        "openai",
        "ready",
    )
    assert model["scope"] == {"effort": "high"}
    assert (
        by_id["repo"]["identity"] == "acme-co/emp-ops" and by_id["repo"]["url"] == "https://github.com/acme-co/emp-ops"
    )
    assert by_id["repo"]["status"] == "ready"
    posthog = by_id["posthog"]
    assert (posthog["name"], posthog["logo_key"], posthog["status"]) == ("PostHog", "posthog", "problem")
    assert posthog["problem"] == "Credential missing on Test Mac" and posthog["env"] == "POSTHOG_KEY"
    assert posthog["scope"] == {"project": "12345"} and posthog["note"] == "funnels only" and posthog["can"] == ["read"]
    assert (by_id["slack"]["status"], by_id["slack"]["scope"]) == ("ready", {"channels": ["#ops", "#launch"]})
    assert by_id["meeting-notes"]["logo_key"] is None and by_id["meeting-notes"]["status"] == "unknown"
    assert "problem" not in by_id["slack"]


def test_no_value_can_reach_the_row(api):
    configure(api)
    machine = runner(api)
    assign(api, machine, "ops")
    # A runner reports names and verbs; a field that could carry a value is refused, not stored.
    leaky = [{**TOOLS[1], "value": "xoxb-not-a-real-token"}]
    assert report(api, machine, "ops", leaky).status_code == 422
    assert (
        report(api, machine, "ops", [{**TOOLS[1], "env": {"SLACK_TOKEN": "xoxb-not-a-real-token"}}]).status_code == 422
    )
    assert report(api, machine, "ops", TOOLS).status_code == 200
    with api.app.state.store.read() as c:
        stored = c.execute("SELECT readiness FROM runners_with_state").fetchone()[0]
    for text in (
        api.get("/api/v2/bots/ops/tools", headers=headers()).text,
        stored,
        api.get("/api/v2/operations", headers=headers()).text,
        api.get("/api/v2/bots", headers=headers()).text,
    ):
        assert "xoxb-not-a-real-token" not in text
    # The heartbeat copy other pages read does not carry the list at all.
    assert (
        "tools"
        not in json.loads(api.get("/api/v2/operations", headers=headers()).text)["computers"][0]["readiness"]["bots"][
            "ops"
        ]
    )


def test_a_runner_from_before_the_report_yields_the_model_and_repository_only(api):
    configure(api)
    machine = runner(api)
    assign(api, machine, "ops")
    ready(api, machine, ["ops"])  # the oldest heartbeat: a map of booleans
    page = tools_of(api)
    assert [t["id"] for t in page["tools"]] == ["model", "repo"]
    assert page["tools"][0]["status"] == "unknown"  # no runtime report to say
    assert report(api, machine, "ops", None).status_code == 200  # a structured report with no `tools` key
    assert [t["id"] for t in tools_of(api)["tools"]] == ["model", "repo"]
    assert tools_of(api)["tools"][0]["status"] == "ready"
    # A bot with no computer at all still answers.
    bare = tools_of(api, "assistant")
    assert bare["computer"] is None and bare["online"] is False and bare["tools"][0]["id"] == "model"


def test_a_bots_selected_plan_signs_its_runtime_in(api):
    setup(api)
    company(api)
    on(api, "ops", "claude", "claude-sonnet-5-5")
    m = machine(api)  # Claude not signed in on the computer itself
    model = tools_of(api)["tools"][0]
    assert (model["status"], model["problem"]) == ("problem", "Runtime is not signed in on Test Mac")
    sid = add(api)["id"]
    pick(api, "ops", "claude", sid)
    model = tools_of(api)["tools"][0]
    assert model["status"] == "ready" and "problem" not in model
    store = api.app.state.store
    with store.transaction() as c:
        # A heartbeat can report the agent ready via its payer even though the local login is missing.
        c.execute(
            "UPDATE runner_states SET readiness=json_set(readiness,'$.bots.ops.sign_in','ready') WHERE runner_id=?",
            (m["runner_id"],),
        )
    with store.read_transaction() as c:
        views.prime_machines(c, ["ops"])
        assert views.machine(c, "ops")["ready"] is True
    # Not installed is still a problem, plan or not.
    post(
        api,
        "runners/heartbeat",
        {
            "version": "test",
            "platform": "test",
            "capabilities": ["model_subscriptions_v1"],
            "readiness": {
                "schema_version": 1,
                "bots": {"ops": {"ready": True, "runtime": "claude"}},
                "runtimes": {"claude": {"installed": False, "authenticated": "missing"}},
            },
        },
        token=m["token"],
    )
    model = tools_of(api)["tools"][0]
    assert model["status"] == "problem" and model["problem"] == "Runtime is not installed on Test Mac"


def test_a_private_bots_tools_stay_with_the_people_who_can_see_it(api):
    machine = runner(api)
    assign(api, machine, "inbox")
    assert report(api, machine, "inbox", TOOLS).status_code == 200
    assert api.get("/api/v2/bots/inbox/tools", headers=headers("cara-test")).status_code == 404  # cannot even see it
    with api.app.state.store.transaction() as c:
        restrict(c, "inbox", see={"everyone": True}, read=dict(people=["ana"]), write=dict(people=["ana"]))
    assert (
        api.get("/api/v2/bots/inbox/tools", headers=headers("cara-test")).status_code == 403
    )  # sees it, may not read it
    assert len(tools_of(api, "inbox")["tools"]) >= 3
    assert len(tools_of(api, "inbox", "ben-test")["tools"]) >= 3  # an Admin has full access
    assert api.get("/api/v2/bots/nobody/tools", headers=headers("ana-test")).status_code == 404


# ----------------------------------------------------------------------------- registering
ENTRY = {
    "service": "PostHog",
    "identity": "PostHog project 340585 (US), personal key",
    "can": ["read"],
    "scope": {"project": "340585"},
    "env": "POSTHOG_KEY",
    "note": "funnels only",
}


def agent_ops(api, state="active"):
    with api.app.state.store.transaction() as c:
        H.sync_registry(c, {"botops": {"name": "botops", "status": state}}, None)


def register(api, bot="ops", who="ana-test", entry=None, expected=200):
    r = api.post(f"/api/v2/bots/{bot}/tools", json=entry or ENTRY, headers=headers(who))
    assert r.status_code == expected, r.text
    return r.json()


def agent_ops_tasks(api):
    return api.get("/api/v2/tasks", params={"owner": "botops"}, headers=headers()).json()["tasks"]


def test_a_manager_registers_a_tool_and_agent_ops_gets_the_exact_entry(api):
    agent_ops(api)
    register(api, who="cara-test", expected=403)  # a member who does not manage ops
    checked = register(api, entry={**ENTRY, "can": ["qa-custom-verb"], "dry_run": True})
    assert checked["ok"] and "qa-custom-verb" in checked["yaml"] and agent_ops_tasks(api) == []
    made = register(api, entry={**ENTRY, "title_prefix": "QA "})
    assert made["tool"]["status"] == "pending" and made["tool"]["pending"] == "add"
    assert made["tool"]["service"] == "posthog" and made["tool"]["logo_key"] == "posthog"
    assert "Credentials or its chat card" in made["credentials"] and "grant it to this bot" in made["credentials"]
    task = agent_ops_tasks(api)[0]
    assert task["id"] == made["task_id"] and task["title"] == "QA Add PostHog access to ops"
    with api.app.state.store.read() as c:  # what Tico gave Agent Ops: its instructions (a task has no description)
        body = H.task_words(c, task["id"])
    assert made["yaml"] in body and "- service: posthog" in body and "env: POSTHOG_KEY" in body
    assert "can: [read]" in body and "project: '340585'" in body
    assert "bot.yaml" in body and "never commit it" in body
    assert "tico bot check ops" in body and "publishes its own repository" in body
    assert "commit and push" not in body and "scripts/preflight.sh" not in body
    # It is visible, pending, until the computer reports the entry.
    page = tools_of(api)
    assert [t["status"] for t in page["tools"] if t["id"].startswith("pending-")] == ["pending"]
    register(api, expected=409)  # asking twice does not open a second task
    machine = runner(api)
    assign(api, machine, "ops")
    listed = {**ENTRY, "service": "posthog", "can": ["read"], "credential": "missing", "scope": {"project": "340585"}}
    listed.pop("note")
    assert report(api, machine, "ops", [listed]).status_code == 200
    page = tools_of(api)
    row = next(t for t in page["tools"] if t["service"] == "posthog")
    assert (row["status"], row["problem"]) == ("problem", "Credential missing on Test Mac")
    assert not any(t["id"].startswith("pending-") for t in page["tools"])
    with api.app.state.store.read() as c:
        assert c.execute("SELECT state FROM bot_tool_requests").fetchone()[0] == "done"
    listed["credential"] = "present"
    assert report(api, machine, "ops", [listed]).status_code == 200
    assert next(t for t in tools_of(api)["tools"] if t["service"] == "posthog")["status"] == "ready"


def test_a_tool_note_longer_than_500_characters_is_kept_whole_through_add_and_change(api):
    """A tool's note has no cap of its own (backend/models.py ToolRegister, ToolUpdate): what is accepted is what
    Agent Ops is handed and what the tool shows while pending. The runner still reports 500 characters of it
    (runner-rs/src/declared_access.rs), and that report settles the request."""
    import yaml

    agent_ops(api)
    note = " ".join(["Funnels and retention for the launch dashboards only."] * 17)
    assert len(note) > 900
    made = register(api, entry={**ENTRY, "note": note})
    assert yaml.safe_load(made["yaml"])[0]["note"] == note
    with api.app.state.store.read() as c:
        assert json.loads(c.execute("SELECT entry FROM bot_tool_requests").fetchone()[0])["note"] == note
        assert made["yaml"] in H.task_words(c, made["task_id"])  # what Agent Ops pastes into bot.yaml
    assert next(t for t in tools_of(api)["tools"] if t["id"].startswith("pending-"))["note"] == note
    machine = runner(api)
    assign(api, machine, "ops")
    listed = {**ENTRY, "service": "posthog", "credential": "present", "note": note[:500]}
    assert report(api, machine, "ops", [listed]).status_code == 200
    tool = next(t for t in tools_of(api)["tools"] if t["service"] == "posthog")
    changed = " ".join(["Funnels, retention and the weekly revenue board."] * 18)
    assert len(changed) > 800
    update = post(api, f"bots/ops/tools/{tool['id']}/update", {"note": changed}, "ana-test")
    with api.app.state.store.read() as c:
        (entry,) = c.execute("SELECT entry FROM bot_tool_requests WHERE state='pending'").fetchone()
        assert json.loads(entry)["note"] == changed
        body = H.task_words(c, update["task_id"])
    assert yaml.safe_load(body[body.index("- service: posthog") :].split("```")[0])[0]["note"] == changed
    assert report(api, machine, "ops", [{**listed, "note": changed[:500]}]).status_code == 200
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM bot_tool_requests WHERE state='pending'").fetchone()[0] == 0


def test_a_slack_entry_with_no_can_takes_a_scope_change_and_the_task_keeps_it_without_can(api):
    agent_ops(api)
    machine = runner(api)
    assign(api, machine, "ops")
    # What the runner reports for a bot.yaml Slack entry with no `can`: an empty list.
    reported = {"service": "slack", "identity": "Acme workspace", "can": [], "scope": {"channels": ["#ops"]}}
    assert report(api, machine, "ops", [{**reported, "credential": "present"}]).status_code == 200
    slack = next(t for t in tools_of(api)["tools"] if t["service"] == "slack")
    post(api, f"bots/ops/tools/{slack['id']}/update", {"scope": {"dms": "no"}}, "ana-test")  # not a 422
    [task] = agent_ops_tasks(api)
    with api.app.state.store.read() as c:
        body = H.task_words(c, task["id"])
    assert "- service: slack" in body and "dms:" in body and "can:" not in body


def test_a_credential_value_is_refused_and_nothing_is_kept(api):
    agent_ops(api)
    secrets = [
        {"env": "sk-proj-1234567890abcdef"},
        {"identity": "postgresql://reader:hunter2@db.internal/app"},
        {"note": "use Zx9Qw3Er7Ty1Ui5Op2As6Df0Gh4Jk8Lm"},
    ]
    for extra in secrets:
        answer = register(api, entry={**ENTRY, **extra}, expected=422)
        assert answer["error"]["code"] in ("secret", "entry"), extra
        assert "never" in answer["error"]["detail"].lower() or "not accepted" in answer["error"]["detail"], answer
    for bad in ({"env": "HUB_TOKEN"}, {"scope": {"token": "x"}}):
        register(api, entry={**ENTRY, **bad}, expected=422)
    assert agent_ops_tasks(api) == []
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM bot_tool_requests").fetchone()[0] == 0
    assert register(api, entry={**ENTRY, "identity": "Acme workspace, marketing@acme.example", "env": "SLACK_TOKEN"})[
        "task_id"
    ]


MCP_JIRA = {
    "service": "jira",
    "can": ["read", "write"],
    "env": "JIRA_API_TOKEN",
    "note": "issues only",
    "mcp": {
        "url": "https://mcp.atlassian.com/v2/mcp",
        "transport": "http",
        "headers": {"Authorization": "Bearer ${JIRA_API_TOKEN}"},
    },
}


def test_an_mcp_tool_shows_its_host_and_the_runners_check_never_its_headers(api):
    configure(api)
    machine = runner(api)
    assign(api, machine, "ops")
    for state, status, problem in (("reachable", "ready", None), ("auth_failed", "problem", "refused the credential")):
        row = {**MCP_JIRA, "credential": "present", "mcp": {**MCP_JIRA["mcp"], "status": state}}
        assert report(api, machine, "ops", [row]).status_code == 200
        tool = {t["id"]: t for t in tools_of(api)["tools"]}["jira"]
        assert (tool["kind"], tool["status"]) == ("mcp", status)
        assert tool["mcp"] == {"host": "mcp.atlassian.com", "transport": "http", "status": state}
        assert problem is None or problem in tool["problem"]
        assert "Bearer" not in json.dumps(tool)


def test_a_github_gh_token_counts_present_when_the_github_app_mints_it(api):
    from backend.health import _missing_tool_credentials

    configure(api)
    machine = runner(api)
    assign(api, machine, "ops")
    declared = {
        "service": "github",
        "identity": "Acme issues",
        "can": ["read"],
        "env": "GH_TOKEN",
        "credential": "missing",
    }
    assert report(api, machine, "ops", [declared]).status_code == 200
    store = api.app.state.store

    def status():
        tool = next(t for t in tools_of(api)["tools"] if t.get("env") == "GH_TOKEN")
        with store.read() as c:
            missing = _missing_tool_credentials(c, {r[0] for r in c.execute("SELECT id FROM runners")})
        return tool["status"], missing

    assert status() == ("problem", [("GitHub", "Test Mac")])
    with store.transaction() as c:
        c.execute(
            "INSERT INTO github_app(id,app_id,slug,client_id,org,administration,installation_id,html_url,ciphertext,nonce,"
            "created_at,created_by) VALUES('app',1,'s','c','Acme-Co',0,NULL,'',x'00',x'00','t','ana')"
        )
    assert status() == ("ready", [])
    with store.transaction() as c:
        c.execute("UPDATE github_app SET org='elsewhere'")  # the App mints only inside its own org
    assert status() == ("problem", [("GitHub", "Test Mac")])


def test_a_bot_repository_is_named_as_not_backed_up_until_github_is_connected(api):
    configure(api)
    machine = runner(api)
    assign(api, machine, "ops")
    assert report(api, machine, "ops", TOOLS).status_code == 200

    def repo_detail():
        return next(t for t in tools_of(api)["tools"] if t["id"] == "repo")["detail"]

    assert "not backed up" in repo_detail()
    with api.app.state.store.transaction() as c:
        # Connected but never installed: the App reaches no repository, so the bot's repository is still not backed up.
        c.execute(
            "INSERT INTO github_app(id, app_id, slug, client_id, org, administration, installation_id, html_url,"
            " ciphertext, nonce, created_at, created_by) VALUES('app',1,'s','c','Acme-Co',0,NULL,'',x'00',x'00','t','ana')"
        )
    assert "not backed up" in repo_detail()
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE github_app SET installation_id=77")
    assert "not backed up" not in repo_detail()
