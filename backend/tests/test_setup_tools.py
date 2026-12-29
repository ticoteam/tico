"""Setup's "What tools do you use?" step (backend/setup_tools.py, docs/onboarding.md): the owner names their tools, names
only, on the setup record; finishing setup gives the owner one "Connect <tool>" task for each named tool not yet
connected, a Tools row under "Named in setup" until it is, and one rule when the team tracks work outside Tico. A
task ends itself once its tool's check passes. A repeat of the finish makes nothing twice."""

import datetime
import json
import threading

from backend import api_tools, setup_tools
from backend.store import H
from backend.tests.helpers.api_tools import key, tool
from backend.tests.helpers.credentials import setup as credentials
from backend.tests.helpers.fresh_install import (  # noqa: F401
    booted,
    environment,
    machine,
    rows,
    signed_in,
)

SLACK = {"id": "slack", "name": "Slack", "row": "chat"}
LINEAR = {"id": "linear", "name": "Linear", "row": "tasks"}
HUBSPOT = {"id": "hubspot", "name": "HubSpot", "row": "crm"}
TICO = {"id": "tico", "name": "Tico", "row": "tasks"}


def name(api, named, skip=False, expected=200):
    done = api.put("/api/v2/setup/tools", json={"named": named, "skip": skip}, headers=signed_in())
    assert done.status_code == expected, done.text
    return done.json()


def finish(api):
    done = api.post("/api/v2/setup/complete", json={"hand_off": True}, headers=signed_in())
    assert done.status_code == 200, done.text
    return done.json()


def connect_tasks(api):
    return rows(
        api,
        "SELECT title, owner_id, requester_id, status FROM tasks WHERE title LIKE 'Connect %' ORDER BY title",
    )


def rule_texts(api):
    return [r["text"] for r in rows(api, "SELECT text FROM org_rules WHERE status='active'")]


def named_rows(api):
    listed = api.get("/api/v2/tool-index", headers=signed_in()).json()["rows"]
    return [(r["name"], r["status"]["text"], r["way"]) for r in listed if r["kind"] == "named"]


def test_done_keeps_the_names_on_the_setup_record_and_tico_or_none_keeps_nothing(environment):
    api = environment()
    record = name(api, [SLACK, LINEAR, HUBSPOT, TICO])
    assert record["tools"]["answered"] == "done"
    assert record["tools"]["named"] == [SLACK, LINEAR, HUBSPOT]
    # Read again, as a reload does.
    assert api.get("/api/v2/setup", headers=signed_in()).json()["tools"]["named"] == [SLACK, LINEAR, HUBSPOT]
    # A Save of the rest of setup (names, answers) leaves the tools as they were.
    body = {"names": {"company_name": "Kiln & Co"}, "answers": {}, "selected": {}}
    assert api.put("/api/v2/setup", json=body, headers=signed_in()).json()["tools"]["named"] == [SLACK, LINEAR, HUBSPOT]


def test_an_other_name_gets_its_own_id_and_more_than_twelve_or_a_long_name_is_refused(environment):
    api = environment()
    record = name(api, [{"id": "", "name": "Shopify", "row": "other"}])
    assert record["tools"]["named"] == [{"id": "shopify", "name": "Shopify", "row": "other"}]
    many = [{"id": "", "name": f"Tool {n}", "row": "other"} for n in range(13)]
    name(api, many, expected=422)
    name(api, [{"id": "", "name": "x" * 41, "row": "other"}], expected=422)
    # A known tool on the wrong row is not that tool.
    name(api, [{"id": "slack", "name": "Slack", "row": "crm"}], expected=422)


def test_a_key_typed_as_a_name_is_refused_and_nothing_is_saved(environment):
    api = environment()
    name(api, [SLACK])
    done = api.put(
        "/api/v2/setup/tools",
        json={
            "named": [{"id": "", "name": "sk_" + "live_" + "51HxQzLkY8aBcDeFgHiJkLmNo", "row": "other"}],
            "skip": False,
        },
        headers=signed_in(),
    )
    assert done.status_code == 422, done.text
    assert done.json()["error"]["code"] == "looks_like_key"
    assert done.json()["error"]["detail"] == "Names only, no keys"
    assert "sk_live" not in done.text  # never repeated, whole or in part
    assert api.get("/api/v2/setup", headers=signed_in()).json()["tools"]["named"] == [SLACK]


def test_a_key_longer_than_a_name_or_among_too_many_names_is_still_refused_as_a_key(environment):
    api = environment()
    long_key = "sk-ant-api03-" + "Zx9Qw7Er5T" * 9  # made up
    typed = lambda text: {"id": "", "name": text, "row": "other"}  # noqa: E731
    for named in (
        [typed(long_key)],
        [typed(f"Tool {n}") for n in range(12)] + [typed(long_key)],
        [typed("our tool " * 1000 + long_key)],
        [typed(f"Tool {n}") for n in range(60)] + [typed(long_key)],
    ):
        done = api.put("/api/v2/setup/tools", json={"named": named, "skip": False}, headers=signed_in())
        assert done.status_code == 422, done.text
        assert done.json()["error"]["code"] == "looks_like_key"
        assert "Zx9Qw7" not in done.text
    assert api.get("/api/v2/setup", headers=signed_in()).json()["tools"] == {"named": [], "answered": ""}


def test_a_key_is_refused_while_another_write_holds_the_store(environment):
    """The key check reads up to a whole request, so it runs before the write starts and never holds other writes."""
    api = environment()
    body = {"named": [{"id": "", "name": "sk-ant-api03-" + "Zx9Qw7Er5T" * 9, "row": "other"}], "skip": False}
    answers = []
    send = threading.Thread(
        target=lambda: answers.append(api.put("/api/v2/setup/tools", json=body, headers=signed_in())), daemon=True
    )
    with api.app.state.store.transaction():
        send.start()
        send.join(20)
        assert [a.json()["error"]["code"] for a in answers] == ["looks_like_key"]


def test_finishing_gives_one_connect_task_each_a_named_row_each_and_the_tasks_tool_rule(environment):
    api = environment()
    machine(api)
    name(api, [LINEAR, HUBSPOT])
    finish(api)
    tasks = connect_tasks(api)
    assert [(t["title"], t["status"]) for t in tasks] == [("Connect HubSpot", "open"), ("Connect Linear", "open")]
    # The owner's own: they asked for it and they hold it.
    assert all(t["owner_id"] == t["requester_id"] and t["owner_id"].startswith("human:") for t in tasks)
    # Each links to its tool's Tools entry, in its first message (a task is a title and a chat).
    body = rows(
        api,
        "SELECT m.body FROM messages m JOIN tasks t ON t.conversation_id=m.conversation_id "
        "WHERE t.title='Connect HubSpot' ORDER BY m.created_at LIMIT 1",
    )[0]["body"]
    assert "/library/tools?tool=named%3Ahubspot" in body
    # Not in the owner's Needs you: a task that is only theirs is not a wait.
    needs = api.get("/api/v2/needs-you", headers=signed_in())
    assert needs.status_code == 200, needs.text
    assert "Connect HubSpot" not in needs.text
    assert sorted(named_rows(api)) == [
        ("HubSpot", "Not connected", "Named in setup"),
        ("Linear", "Not connected", "Named in setup"),
    ]
    assert setup_tools.TASKS_RULE.format(tool="Linear") in rule_texts(api)
    assert not rows(api, "SELECT 1 FROM automations WHERE lower(name) LIKE '%sync%linear%'")


def test_finishing_twice_or_after_a_reload_makes_nothing_twice(environment):
    api = environment()
    machine(api)
    name(api, [LINEAR, HUBSPOT])
    finish(api)
    finish(api)
    name(api, [LINEAR, HUBSPOT])  # Done again after a reload: setup is complete, so it changes nothing
    finish(api)
    assert [t["title"] for t in connect_tasks(api)] == ["Connect HubSpot", "Connect Linear"]
    assert rule_texts(api).count(setup_tools.TASKS_RULE.format(tool="Linear")) == 1


def test_skip_makes_no_name_task_row_or_rule(environment):
    api = environment()
    machine(api)
    record = name(api, [], skip=True)
    assert record["tools"] == {"named": [], "answered": "skipped"}
    finish(api)
    assert connect_tasks(api) == []
    assert named_rows(api) == []
    assert not [text for text in rule_texts(api) if text.startswith("We track work in")]


def test_a_tool_already_connected_at_finish_gets_no_task(environment, monkeypatch):
    api = environment()
    machine(api)
    monkeypatch.setattr(setup_tools, "connected", lambda c, pick: pick == "hubspot")
    name(api, [LINEAR, HUBSPOT])
    finish(api)
    assert [t["title"] for t in connect_tasks(api)] == ["Connect Linear"]


def _stored(api, named, made=None):
    """A completed setup record whose step named `named` (the seeded company is past its first run)."""
    with api.app.state.store.transaction() as c:
        row = c.execute("SELECT value FROM registry_metadata WHERE key='onboarding'").fetchone()
        record = json.loads(row[0]) if row else {}
        record["tools"] = {"named": named, "answered": "done", "made": made or {}}
        c.execute(
            "INSERT INTO registry_metadata VALUES('onboarding',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (json.dumps(record),),
        )


def test_the_connect_task_ends_itself_when_the_tools_check_passes_and_the_row_leaves(api, monkeypatch):
    credentials(api)
    with api.app.state.store.transaction() as c:
        task = H.task_create(c, "human:ana", "Connect HubSpot", "", "human:ana", lint=False)
    _stored(api, [HUBSPOT], {"hubspot": task["id"]})
    listed = lambda: [  # noqa: E731
        r["name"]
        for r in api.get("/api/v2/tool-index", headers={"Authorization": "Bearer ana-test"}).json()["rows"]
        if r["kind"] == "named"
    ]
    assert listed() == ["HubSpot"]

    def answer(url, hdrs, params):
        return answer.reply

    answer.reply = api_tools.Reply(401)
    monkeypatch.setattr(api_tools, "send_check", answer)
    tid = tool(api, "HubSpot", service="hubspot")["id"]
    key(api, tid, "acme-hubspot-synthetic-0011223344")
    api.post(f"/api/v2/api-tools/{tid}/check", json={}, headers={"Authorization": "Bearer ana-test"})
    with api.app.state.store.read() as c:
        assert H.task(c, task["id"])["status"] == "open"  # a rejected key is not connected
    answer.reply = api_tools.Reply(200)
    api.post(f"/api/v2/api-tools/{tid}/check", json={}, headers={"Authorization": "Bearer ana-test"})
    with api.app.state.store.read() as c:
        assert H.task(c, task["id"])["status"] == "done"
    assert listed() == []


def _setup_file_company(api):
    """A company a setup file made before files were retired: setup complete, its owner's first run still owed."""
    with api.app.state.store.transaction() as c:
        row = c.execute("SELECT value FROM registry_metadata WHERE key='onboarding'").fetchone()
        record = {**(json.loads(row[0]) if row else {}), "completed": True, "live_owed": True}
        c.execute(
            "INSERT INTO registry_metadata VALUES('onboarding',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (json.dumps(record),),
        )


def test_a_setup_file_company_answers_the_step_in_its_first_run_and_its_finish_makes_the_tasks_and_rule(environment):
    api = environment()
    machine(api)
    _setup_file_company(api)
    bots = rows(api, "SELECT count(*) AS n FROM bots")[0]["n"]
    assert name(api, [LINEAR, HUBSPOT])["tools"]["answered"] == "done"
    assert finish(api)["live_owed"] is False
    assert [t["title"] for t in connect_tasks(api)] == ["Connect HubSpot", "Connect Linear"]
    assert setup_tools.TASKS_RULE.format(tool="Linear") in rule_texts(api)
    assert rows(api, "SELECT count(*) AS n FROM bots")[0]["n"] == bots  # the company is not laid out again


def test_a_setup_file_company_can_skip_the_step_in_its_first_run(environment):
    api = environment()
    machine(api)
    _setup_file_company(api)
    assert name(api, [], skip=True)["tools"]["answered"] == "skipped"
    finish(api)
    assert connect_tasks(api) == []


def test_connect_slack_ends_itself_when_slacks_own_app_connects(api):
    from backend.modules.channels.slack import slack_app

    with api.app.state.store.transaction() as c:
        task = H.task_create(c, "human:ana", "Connect Slack", "", "human:ana", lint=False)
    _stored(api, [SLACK], {"slack": task["id"]})
    slack_app.report(api.app.state.store, "waiting")
    with api.app.state.store.read() as c:
        assert H.task(c, task["id"])["status"] == "open"
    slack_app.report(api.app.state.store, "connected", team="T0SYNTH")
    with api.app.state.store.read() as c:
        assert H.task(c, task["id"])["status"] == "done"


CALENDAR = {"id": "google-calendar", "name": "Google Calendar", "row": "also"}
DRIVE = {"id": "google-drive", "name": "Google Drive", "row": "also"}


def test_a_working_google_drive_tool_connects_drive_and_never_google_calendar(api, monkeypatch):
    credentials(api)
    with api.app.state.store.transaction() as c:
        cal = H.task_create(c, "human:ana", "Connect Google Calendar", "", "human:ana", lint=False)
        drive = H.task_create(c, "human:ana", "Connect Google Drive", "", "human:ana", lint=False)
    _stored(api, [CALENDAR, DRIVE], {"google-calendar": cal["id"], "google-drive": drive["id"]})
    monkeypatch.setattr(api_tools, "send_check", lambda url, hdrs, params: api_tools.Reply(200))
    tid = tool(
        api, "Google Drive", service="google-drive", base_url="https://www.googleapis.com/drive/v3", check_path="/about"
    )["id"]
    key(api, tid, "acme-gdrive-synthetic-0011223344")
    api.post(f"/api/v2/api-tools/{tid}/check", json={}, headers={"Authorization": "Bearer ana-test"})
    with api.app.state.store.read() as c:
        assert H.task(c, drive["id"])["status"] == "done"
        assert H.task(c, cal["id"])["status"] == "open"
        assert setup_tools.connected(c, "google-drive") and not setup_tools.connected(c, "google-calendar")
    listed = api.get("/api/v2/tool-index", headers={"Authorization": "Bearer ana-test"}).json()["rows"]
    assert [r["name"] for r in listed if r["kind"] == "named"] == ["Google Calendar"]


TEAMS = {"id": "teams", "name": "Microsoft Teams", "row": "chat"}


def test_a_card_tool_typed_under_other_is_that_tool_once_and_its_card_row_wins(environment):
    api = environment()
    machine(api)
    typed = lambda text: {"id": "", "name": text, "row": "other"}  # noqa: E731
    record = name(api, [TEAMS, typed("Microsoft Teams"), typed("Linear"), LINEAR, typed("Team Wiki")])
    assert record["tools"]["named"] == [TEAMS, LINEAR, {"id": "team-wiki", "name": "Team Wiki", "row": "other"}]
    finish(api)  # one Connect Microsoft Teams: a second would be refused as a duplicate and fail the finish
    assert [t["title"] for t in connect_tasks(api)] == [
        "Connect Linear",
        "Connect Microsoft Teams",
        "Connect Team Wiki",
    ]
    assert setup_tools.TASKS_RULE.format(tool="Linear") in rule_texts(api)


def _checked_tool(api, monkeypatch, tool_name, service="", expires_on=None):
    """An API tool whose check passes, checked once."""
    monkeypatch.setattr(api_tools, "send_check", lambda url, hdrs, params: api_tools.Reply(200))
    body = {"base_url": "https://api.example.com", "check_path": "/me", **({"service": service} if service else {})}
    tid = tool(api, tool_name, **body)["id"]
    key(api, tid, "acme-synthetic-0011223344")
    if expires_on:
        with api.app.state.store.transaction() as c:
            c.execute("UPDATE credentials SET expires_on=? WHERE tool_id=?", (expires_on, tid))
    api.post(f"/api/v2/api-tools/{tid}/check", json={}, headers={"Authorization": "Bearer ana-test"})
    return tid


def _utc_today():
    """Today as api_tools reads expiry: in UTC, never the machine's own zone."""
    return datetime.datetime.now(datetime.timezone.utc).date()


def _connect(api, picks):
    made = {}
    with api.app.state.store.transaction() as c:
        for pick in picks:
            made[pick["id"]] = H.task_create(c, "human:ana", "Connect " + pick["name"], "", "human:ana", lint=False)[
                "id"
            ]
    _stored(api, picks, made)
    return made


def _status(api, task_id):
    with api.app.state.store.read() as c:
        return H.task(c, task_id)["status"]


def test_a_passing_check_ends_connect_even_when_the_key_expires_soon(api, monkeypatch):
    credentials(api)
    made = _connect(api, [HUBSPOT])
    soon = (_utc_today() + datetime.timedelta(days=3)).isoformat()
    _checked_tool(api, monkeypatch, "HubSpot", service="hubspot", expires_on=soon)
    assert _status(api, made["hubspot"]) == "done"


def test_a_multi_word_other_tool_with_no_service_connects_by_its_name(api, monkeypatch):
    credentials(api)
    plus = {"id": "shopify-plus", "name": "Shopify Plus", "row": "other"}
    made = _connect(api, [plus])
    _checked_tool(api, monkeypatch, "Shopify Plus")
    assert _status(api, made["shopify-plus"]) == "done"


def test_a_google_workspace_calendar_tool_connects_calendar_and_not_drive(api, monkeypatch):
    credentials(api)
    made = _connect(api, [CALENDAR, DRIVE])
    _checked_tool(api, monkeypatch, "Google Workspace Calendar", service="google-workspace")
    assert (_status(api, made["google-calendar"]), _status(api, made["google-drive"])) == ("done", "open")


def test_one_connect_task_refused_does_not_stop_the_others_ending(api, monkeypatch):
    credentials(api)
    made = _connect(api, [SLACK, HUBSPOT])
    real = H.task_done

    def done(c, actor, task_id, *rest, **kw):
        if task_id == made["slack"]:
            raise H.Refused("task_side_stage", "In a side stage")
        return real(c, actor, task_id, *rest, **kw)

    monkeypatch.setattr(setup_tools, "connected", lambda c, pick: True)
    monkeypatch.setattr(setup_tools.H, "task_done", done)
    with api.app.state.store.transaction() as c:
        assert setup_tools.settle(c) == [made["hubspot"]]
    assert (_status(api, made["slack"]), _status(api, made["hubspot"])) == ("open", "done")


def test_a_passing_check_on_an_already_expired_key_leaves_connect_open(api, monkeypatch):
    credentials(api)
    made = _connect(api, [HUBSPOT])
    gone = (_utc_today() - datetime.timedelta(days=1)).isoformat()
    _checked_tool(api, monkeypatch, "HubSpot", service="hubspot", expires_on=gone)
    assert _status(api, made["hubspot"]) == "open"
