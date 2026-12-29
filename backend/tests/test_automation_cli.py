"""`tico automation ...` and the tico_automation_* tools against the real API (clients/remotecli.py, clients/hubtools.py):
the CLI and MCP run the same tool, so the same rights and the same payloads as the UI."""

import json

import pytest

from backend.tests.helpers.api import get
from backend.tests.helpers.member_bots import agent_ops, finish, turn  # noqa: F401  (fixtures)
from backend.tests.helpers.automation_api import NOTE_STEP, as_bot
from clients import remotecli, hubtools
from backend.tests.helpers.automation_cli import Client, cli


@pytest.fixture
def flow_file(tmp_path):
    path = tmp_path / "flow.json"
    path.write_text(
        json.dumps(
            {
                "name": "Morning check",
                "owner": "person:ana",
                "steps": [NOTE_STEP],
                "trigger": {"type": "schedule", "cron": "0 9 * * *", "tz": "UTC"},
            }
        )
    )
    return path


def test_the_cli_creates_runs_edits_and_restores_as_the_ui_does(api, flow_file):
    made = cli(api, "ana-test", "create", "--file", str(flow_file))
    aid = made["id"]
    assert made["can_edit"] and cli(api, "ana-test", "show", aid)["version"] == 1
    assert cli(api, "ana-test", "run", aid, "--input", '{"task": {"title": "x"}}')["status"] == "ok"
    assert len(cli(api, "ana-test", "runs", aid, "--limit", "1")["runs"]) == 1
    flow_file.write_text(json.dumps({"steps": []}))
    assert cli(api, "ana-test", "update", aid, "--file", str(flow_file), "--disable")["version"] == 2
    assert cli(api, "ana-test", "restore", aid, "1")["version"] == 3
    assert [a["id"] for a in cli(api, "ana-test", "list")["automations"] if not a["builtin"]] == [aid]
    cli(api, "ana-test", "delete", aid)
    assert [a for a in cli(api, "ana-test", "list")["automations"] if not a["builtin"]] == []


def test_a_bot_without_rights_proposes_through_the_tool(api, flow_file):
    aid = cli(api, "ana-test", "create", "--file", str(flow_file))["id"]
    proposed = hubtools.BY_NAME["tico_automation_update"]["fn"](
        Client(api, as_bot(api, "finance")), {"id": aid, "steps": [], "summary": "Drop the wake"}
    )
    assert proposed["pending"] == 2
    assert [v["n"] for v in cli(api, "ana-test", "versions", aid, "--pending")["versions"]] == [2]
    assert cli(api, "ana-test", "show", aid)["version"] == 1


def test_the_inbox_send_switch_from_the_cli(api):
    assert cli(api, "ana-test", "inbox", "ana@acme.example") == {"inbox": "ana@acme.example", "send": True}
    assert cli(api, "ana-test", "inbox", "slack:#general", "--send", "off")["send"] is False
    with pytest.raises(remotecli.APIError):
        cli(api, "ben-test", "inbox", "ana@acme.example", "--send", "off")


def test_agent_ops_acts_with_the_askers_rights(api, agent_ops):
    """Agent Ops over MCP: the owner's ask lets it save; a member's ask is refused what she may not change."""
    from backend.tests.helpers.mcp import call as mcp

    flow = {"name": "Ops", "owner": "bot:ops", "trigger": {"type": "event", "name": "x.y"}, "steps": []}
    attempt = turn(api, agent_ops, person="ana-test", text="Make ops an automation")
    err, made = mcp(api, "tico_automation_create", flow, attempt["token"])
    assert not err and made["can_edit"], made
    err, listed = mcp(api, "tico_automation_list", {}, attempt["token"])
    mine = [a["id"] for a in listed["automations"] if not a["builtin"]]
    assert not err and mine == [made["id"]]
    finish(api, agent_ops, attempt)
    member = turn(api, agent_ops, person="cara-test", text="Pause the ops automation")
    err, refused = mcp(api, "tico_automation_update", {"id": made["id"], "enabled": False}, member["token"])
    assert err, refused


def test_the_cli_discards_a_proposal_and_lists_the_question_sets_and_the_guide(api, flow_file):
    aid = cli(api, "ana-test", "create", "--file", str(flow_file))["id"]
    hubtools.BY_NAME["tico_automation_update"]["fn"](
        Client(api, as_bot(api, "finance")), {"id": aid, "steps": [], "summary": "Drop the wake"}
    )
    assert [v["n"] for v in cli(api, "ana-test", "versions", aid, "--pending")["versions"]] == [2]
    with pytest.raises(remotecli.APIError):
        cli(api, "ana-test", "discard", aid, "1")  # the current version is not a proposal
    cli(api, "ana-test", "discard", aid, "2")
    assert cli(api, "ana-test", "versions", aid, "--pending")["versions"] == []
    assert cli(api, "ana-test", "show", aid)["version"] == 1
    sets = cli(api, "ana-test", "question-sets")["sets"]
    assert sets and all("@" in s["id"] for s in sets)
    guide = cli(api, "ana-test", "guide")["text"]
    assert "tico automation create --file -" in guide and "`send_reply`" in guide and "{{" not in guide


def test_agent_ops_sets_an_email_inboxs_send_switch_for_its_owner_only(api, agent_ops):
    from backend.tests.helpers.mcp import call as mcp

    ana = turn(api, agent_ops, person="ana-test", text="Turn off replies from my inbox")
    err, out = mcp(api, "tico_inbox_send", {"inbox": "ana@acme.example", "send": False}, ana["token"])
    assert not err and out["send"] is False, out
    finish(api, agent_ops, ana)
    cara = turn(api, agent_ops, person="cara-test", text="Turn on Ana's replies")
    err, refused = mcp(api, "tico_inbox_send", {"inbox": "ana@acme.example", "send": True}, cara["token"])
    assert err, refused
    finish(api, agent_ops, cara)


def test_the_cli_releases_a_hold_and_a_peer_bot_cannot(api, flow_file):
    from backend import automations

    aid = cli(api, "ana-test", "create", "--file", str(flow_file))["id"]
    with api.app.state.store.transaction() as c:
        row = dict(c.execute("SELECT * FROM automations WHERE id=?", (aid,)).fetchone())
        automations._hold(c, row, "sustained")
        automations.queue(c, row, {}, "test")
    with pytest.raises(remotecli.APIError) as refused:
        cli(api, as_bot(api, "finance"), "held", aid, "release")
    assert refused.value.status == 403
    out = cli(api, "ana-test", "held", aid, "release")
    assert out["moved"] == 1 and "hold" not in out


def test_list_by_a_bots_bare_name_shows_a_reader_its_automations_and_a_see_only_bot_that_they_are_hidden(api):
    """`tico automation list --owner ops`, the form docs and the spec give: Read lists them read-only, See only is told
    they are hidden (403), never an empty list."""
    from backend.tests.helpers.api import post, restrict

    aid = post(
        api,
        "automations",
        {"name": "Ops", "owner": "bot:ops", "trigger": {"type": "event", "name": "x.y"}, "steps": []},
    )["id"]
    finance = as_bot(api, "finance")
    with api.app.state.store.transaction() as c:
        restrict(c, "ops", see={"everyone": True}, read={"bots": ["finance"]}, write={})
    listed = cli(api, finance, "list", "--owner", "ops")["automations"]
    assert [(a["id"], a["can_edit"]) for a in listed] == [(aid, False)]
    with api.app.state.store.transaction() as c:
        restrict(c, "ops", see={"everyone": True}, read={}, write={})
    with pytest.raises(remotecli.APIError) as refused:
        cli(api, finance, "list", "--owner", "ops")
    assert refused.value.status == 403 and "automations are hidden" in refused.value.detail, refused.value.detail
