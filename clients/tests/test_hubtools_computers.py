"""The computer tools (clients/commands/computer_upkeep.py) through the table and the `tico` CLI, with a stubbed API: restart
a computer's runner, who runs which release, the installation's own update, the shared cloud machine, subscriptions."""

import json

import pytest

from clients import hubcli, hubtools, remotecli
from clients.commands import computer_upkeep as hubtools_computers
from clients.tico import APIError


class Api:
    """A person's token against stubbed routes; `routes` maps (METHOD, path) to an answer or an APIError."""

    def __init__(self, routes=None, actor="human:ana"):
        self.routes, self.calls = dict(routes or {}), []
        self.actor = actor

    def answer(self, method, path, body=None):
        self.calls.append((method, path, body))
        found = self.routes.get((method, path))
        if isinstance(found, Exception):
            raise found
        if found is None:
            raise AssertionError(f"unexpected {method} {path}")
        return found(body) if callable(found) else json.loads(json.dumps(found))

    def get(self, path, **query):
        if path == "me":
            return {"actor": self.actor, "role": "owner", "kind": "owner"}
        return self.answer("GET", path, {k: v for k, v in query.items() if v is not None} or None)

    def post(self, path, body=None, key=None):
        return self.answer("POST", path, body)

    def call(self, method, path, body=None, key=None, query=None, delegate=False):
        return self.answer(method, path, body)


def tool(name, api, **args):
    return hubtools.BY_NAME[name]["fn"](api, args)


def cli(monkeypatch, api, *argv):
    """Run `tico <argv>` through the parser and remotecli against `api`; (exit code, printed JSON)."""
    printed = []
    monkeypatch.setattr(remotecli, "Client", lambda *a, **k: api)
    monkeypatch.setenv("HUB_API_URL", "https://acme.example")
    monkeypatch.setattr("builtins.print", lambda *a, **k: printed.append(a[0]) if not k.get("file") else None)
    code = remotecli.main(hubcli.parser().parse_args(list(argv)))
    return code, json.loads(printed[-1]) if printed else None


def test_every_computer_tool_is_registered_with_a_command_and_offered_to_people_and_the_assistant():
    names = {t["name"] for t in hubtools_computers.MINE}
    from clients.cli_spec import Command
    from clients.commands.computers import COMPUTER

    assert names <= {c.tool for c in (*hubtools_computers.UPKEEP, *COMPUTER) if isinstance(c, Command)}
    for name in names:
        entry = hubtools.BY_NAME[name]
        kinds = hubtools.offered_to(entry)
        assert "owner" in kinds and "assistant" in kinds and "bot" not in kinds, name
    assert "botops" not in hubtools.offered_to(hubtools.BY_NAME["tico_upgrade_start"])
    assert "botops" in hubtools.offered_to(hubtools.BY_NAME["tico_computer_restart"])


COMPUTERS = {
    "computers": [
        {
            "id": "r1",
            "label": "Shared cloud machine",
            "online": True,
            "release": "0.6.0-rc.3",
            "version": "0.5.4",
            "update": {"state": "current", "wanted_release": "0.6.0-rc.3", "error": ""},
        },
        {
            "id": "r2",
            "label": "Ana's Mac",
            "online": False,
            "release": "0.5.9",
            "version": "0.5.1",
            "update": {"state": "failed", "target": "0.6.0-rc.3", "error": "disk full"},
        },
    ]
}


def test_computer_restart_finds_the_computer_by_name_and_versions_says_who_runs_what(monkeypatch):
    api = Api(
        {
            ("GET", "computers"): COMPUTERS,
            ("POST", "computers/r2/restart"): {"requested": True, "running": True},
            ("GET", "system/update"): {"running": "0.6.0-rc.3", "state": "idle", "from": "", "to": ""},
        }
    )
    code, got = cli(monkeypatch, api, "computer", "restart", "ana's mac")
    assert code == 0 and got["id"] == "r2" and got["requested"] and "a turn is running now" in got["detail"]
    code, got = cli(monkeypatch, api, "computer", "restart", "ana's mac", "--interrupt")
    assert code == 0 and got["detail"] == "Its running turns stop and its runner restarts on the latest code"
    with pytest.raises(APIError, match="tico computer list"):
        tool("tico_computer_restart", api, computer="nowhere")

    code, got = cli(monkeypatch, api, "computer", "versions")
    assert got["summary"] == (
        "Server 0.6.0-rc.3 (idle); computers: 1 current, 1 failed. Starts through the old runner package: 0; "
        "through runner_support: 0; not reported: 2."
    )
    assert got["computers"][1] == {
        "computer": "Ana's Mac",
        "id": "r2",
        "online": False,
        "release": "0.5.9",
        "runner_version": "0.5.1",
        "state": "failed",
        "wanted": "0.6.0-rc.3",
        "starts": "Not reported",
        "error": "disk full",
    }
    # Only the Owner reads the server's own update; an admin still sees the computers.
    api.routes[("GET", "system/update")] = APIError("forbidden", "Only the owner sees update progress", 403)
    got = tool("tico_computer_versions", api)
    assert got["server"] is None and got["summary"].startswith("computers: 1 current, 1 failed. ")


def test_computer_versions_counts_which_computers_still_start_through_the_old_runner_package(monkeypatch):
    def computer(n, starts):
        update = {"state": "current"} | ({"starts": starts} if starts else {})
        return {"id": f"r{n}", "label": f"C{n}", "online": True, "release": "0.6.341", "update": update}

    rows = [computer(1, "old_package"), computer(2, "runner_support"), computer(3, "runner_support"), computer(4, "")]
    api = Api({("GET", "computers"): {"computers": rows}, ("GET", "system/update"): APIError("no", "Owner only", 403)})
    got = tool("tico_computer_versions", api)
    assert [line["starts"] for line in got["computers"]] == [
        "Starts through the old runner package",
        "Starts through runner_support",
        "Starts through runner_support",
        "Not reported",  # a server from before the report sends no `starts`
    ]
    assert got["starts"] == {"old_package": 1, "runner_support": 2, "not_reported": 1}
    assert got["summary"] == (
        "computers: 4 current. Starts through the old runner package: 1; through runner_support: 2; not reported: 1."
    )


def test_upgrade_commands_reach_the_installation_routes(monkeypatch):
    api = Api(
        {
            ("GET", "system/update"): {"running": "0.6.0-rc.3", "state": "idle"},
            ("POST", "system/update/check"): {"current": "0.6.0-rc.3", "latest": "0.6.0", "available": True},
            ("POST", "system/update"): lambda body: {"started": True, "to": body["version"]},
        }
    )
    assert cli(monkeypatch, api, "upgrade", "status")[1]["running"] == "0.6.0-rc.3"
    assert cli(monkeypatch, api, "upgrade", "check")[1]["latest"] == "0.6.0"
    code, got = cli(monkeypatch, api, "upgrade", "start", " 0.6.0 ")
    assert code == 0 and got == {"started": True, "to": "0.6.0"}


CLOUD = {
    "offered": True,
    "sizes": [{"name": "default", "cpu": 4, "memory_gb": 8, "disk_gb": 51, "usd_per_hour": 0.045, "idle_stop_s": 1}],
    "caps": {"max_running": 8},
    "shared": {"size": "default", "always_on": False, "pause_minutes": 30, "runner_id": "r1", "bots": ["b-1", "b-2"]},
}


def test_cloud_show_names_bots_and_the_computer_and_set_sends_only_what_changed(monkeypatch):
    api = Api(
        {
            ("GET", "cloud-machines"): CLOUD,
            ("GET", "bots"): [{"id": "b-1", "slug": "builder"}, {"id": "b-2", "slug": "reviewer-1"}],
            ("GET", "computers"): COMPUTERS,
            ("POST", "cloud-machines/shared"): lambda body: {"shared": {**CLOUD["shared"], **body}},
        }
    )
    code, got = cli(monkeypatch, api, "cloud", "show")
    assert got["shared"]["bots"] == ["builder", "reviewer-1"] and got["shared"]["computer"] == "Shared cloud machine"
    assert got["sizes"] == [{"name": "default", "cpu": 4, "memory_gb": 8, "disk_gb": 51, "usd_per_hour": 0.045}]
    # Which sizes Tico recommends, and why not, reach the agent as the server said them.
    api.routes[("GET", "cloud-machines")] = {
        **CLOUD,
        "sizes": [
            {"name": "large", "recommended": True},
            {"name": "xlarge", "recommended": False, "note": "Costs more"},
        ],
    }
    code, got = cli(monkeypatch, api, "cloud", "show")
    assert got["sizes"][1] == {"name": "xlarge", "recommended": False, "note": "Costs more"}
    assert "summary" not in got  # no shared Base yet: no pool line
    # The pool's one line, as Settings heads it: overflow only while some runs.
    pool = {"mode": "auto", "count": 2, "health": "healthy", "problem": "", "working_bots": 3, "overflow_running": 0}
    api.routes[("GET", "cloud-machines")] = {**CLOUD, "shared": {**CLOUD["shared"], "pool": pool}}
    summary = cli(monkeypatch, api, "cloud", "show")[1]["summary"]
    assert summary == "Cloud compute · Automatic — healthy · 3 bots working · 2 Bases"
    pool.update(mode="fixed", health="attention", problem="Base 2 is nearly out of disk", overflow_running=1)
    summary = cli(monkeypatch, api, "cloud", "show")[1]["summary"]
    assert (
        summary
        == "Cloud compute · Fixed 2 — Base 2 is nearly out of disk · 3 bots working · 2 Bases, 1 overflow running"
    )

    code, got = cli(monkeypatch, api, "cloud", "set", "--no-always-on", "--pause-minutes", "60")
    assert api.calls[-1] == ("POST", "cloud-machines/shared", {"always_on": False, "pause_minutes": 60})
    with pytest.raises(ValueError, match="Name something to change"):
        tool("tico_cloud_set", api)
    # An agent over MCP sends a number or the word auto: a number fixes the count, auto hands it to Tico.
    tool("tico_cloud_set", api, bases=3)
    assert api.calls[-1] == ("POST", "cloud-machines/shared", {"bases": 3})
    tool("tico_cloud_set", api, bases="auto", min=2)
    assert api.calls[-1] == ("POST", "cloud-machines/shared", {"bases_mode": "auto", "bases_min": 2})
    with pytest.raises(ValueError, match="--bases takes auto or a number"):
        tool("tico_cloud_set", api, bases="many")

    assert tool("tico_cloud_show", Api({("GET", "cloud-machines"): {"offered": False}}))["offered"] is False


def test_cloud_show_and_set_the_compute_providers(monkeypatch):
    provider = lambda pid, label, enabled, available: {  # noqa: E731 - one row of the answer, named
        "id": pid,
        "label": label,
        "enabled": enabled,
        "available": available,
    }
    rows = [
        provider("boat", "Boat", True, True),
        provider("agent37", "Agent37", True, True),
        provider("aws", "AWS", False, False),
    ]
    cluster = {
        "default_provider": "agent37",
        "providers": rows,
        "sandboxes": {"provider": "agent37", "awake": 4, "asleep": 82, "total": 86},
    }
    api = Api(
        {
            ("GET", "cloud-machines"): {**CLOUD, "cluster": cluster},
            ("GET", "bots"): [],
            ("GET", "computers"): [],
            ("POST", "cloud-machines/cluster"): lambda body: {"cluster": body},
            ("POST", "cloud-machines/shared"): lambda body: {"shared": body},
        }
    )
    got = cli(monkeypatch, api, "cloud", "show")[1]["cluster"]
    assert got["summary"] == "Providers · Boat, Agent37 · default Agent37 · Agent37 sandboxes: 4 awake, 82 asleep"
    assert [p["id"] for p in got["providers"]] == ["boat", "agent37"]  # HQ offers no AWS, so there is none to enable
    code, got = cli(
        *(monkeypatch, api, "cloud", "set", "--enable-provider", "agent37", "--default-provider", "agent37"),
        *("--disable-provider", "aws", "--size", "large"),
    )
    providers = {"agent37": {"enabled": True}, "aws": {"enabled": False}}
    assert [call for call in api.calls if call[0] == "POST"] == [
        ("POST", "cloud-machines/cluster", {"default_provider": "agent37", "providers": providers}),
        ("POST", "cloud-machines/shared", {"size": "large"}),
    ]
    assert code == 0 and set(got) == {"cluster", "shared"}
    with pytest.raises(ValueError, match="both name aws"):
        tool("tico_cloud_set", api, enable_provider="aws", disable_provider="aws")


def test_cloud_replace_needs_the_machines_exact_name():
    api = Api(
        {
            ("GET", "cloud-machines"): CLOUD,
            ("GET", "computers"): COMPUTERS,
            ("DELETE", "cloud-machines/shared"): {"removed": True},
        }
    )
    with pytest.raises(APIError, match="--confirm 'Shared cloud machine'"):
        tool("tico_cloud_replace", api, confirm="shared")
    assert not [c for c in api.calls if c[0] == "DELETE"]
    assert tool("tico_cloud_replace", api, confirm="Shared cloud machine") == {"replaced": True, "removed": True}
    empty = Api({("GET", "cloud-machines"): {**CLOUD, "shared": {"size": "default"}}})
    assert tool("tico_cloud_replace", empty, confirm="x")["replaced"] is False


def test_subscription_tools_read_and_change_the_agents_paid_by():
    current = {"subscriptions": {"claude": {"kind": "pool", "person": "human:ana"}}}
    api = Api(
        {
            ("GET", "model-subscriptions"): {
                "subscriptions": [{"id": "s1", "name": "Team Max", "owner_id": "human:ana"}]
            },
            ("GET", "bots/ops/subscriptions"): current,
            ("PUT", "bots/ops/subscriptions"): {"subscriptions": {}},
        }
    )
    assert tool("tico_subscription_list", api)["subscriptions"][0]["id"] == "s1"
    assert tool("tico_subscription_show", api, bot="ops") == current
    assert tool("tico_subscription_set", api, bot="ops", runtime="claude", kind="unset")["subscriptions"] == {}
    assert api.calls[-1][:3] == ("PUT", "bots/ops/subscriptions", {"subscriptions": {"claude": None}})


def test_over_mcp_a_required_key_sent_as_null_resets_where_its_schema_allows_null_and_integers_read_as_json_numbers():
    """A required key present with null is not a missing key: the turns-at-once limit and a task cap are reset with
    null over MCP, as their schemas say. An absent key, or null where the schema has no null, is still refused before
    any request. 1.0 is an integer in JSON Schema and is sent as 1, since the server's strict fields refuse a float;
    1.5 is not an integer."""
    api = Api(
        {
            ("POST", "computers/c1/turns-at-once"): lambda body: {"computer": "c1", **body},
            ("PUT", "task-caps"): lambda body: {"cap": body},
        }
    )
    protocol = hubtools.Protocol(api, api_error=APIError, kind="owner")

    def call(name, args):
        return protocol.handle(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}
        )["result"]

    reset = call("tico_computer_turns_at_once", {"computer": "c1", "limit": None})
    assert not reset["isError"] and api.calls[-1] == ("POST", "computers/c1/turns-at-once", {"turns_at_once": None})
    uncapped = call("tico_task_cap_set", {"sender": "bot:seo", "receiver": "person:p1", "per_day": None})
    assert not uncapped["isError"] and api.calls[-1][2]["per_day"] is None
    assert not call("tico_computer_turns_at_once", {"computer": "c1", "limit": 1.0})["isError"]
    assert api.calls[-1][2] == {"turns_at_once": 1} and type(api.calls[-1][2]["turns_at_once"]) is int
    assert not call("tico_computer_turns_at_once", {"computer": "c1", "limit": 0})["isError"]
    assert api.calls[-1][2] == {"turns_at_once": 0}, "0 pauses the computer; it is not a missing limit"
    assert not call("tico_task_cap_set", {"sender": "bot:seo", "receiver": "person:p1", "per_day": 3.0})["isError"]
    assert type(api.calls[-1][2]["per_day"]) is int

    sent = len(api.calls)
    absent = call("tico_computer_turns_at_once", {"computer": "c1"})["structuredContent"]
    assert absent["error"] == "usage" and "needs limit" in absent["detail"]
    no_computer = call("tico_computer_turns_at_once", {"computer": None, "limit": 4})["structuredContent"]
    assert no_computer["error"] == "usage" and "needs computer" in no_computer["detail"]
    half = call("tico_computer_turns_at_once", {"computer": "c1", "limit": 1.5})["structuredContent"]
    assert half["error"] == "validation" and "expected integer" in half["detail"]
    assert call("tico_computer_turns_at_once", {"computer": "c1", "limit": True})["isError"]
    assert len(api.calls) == sent


def test_the_computer_list_names_why_queued_work_waits_with_its_code():
    """#3967 AC-4: `tico computer list` said nothing of the Turns line, so "checkout is on <computer>" was only on
    Health. Each computer's summary carries its Turns line and each wait's words and code."""
    from clients.commands.computers import computer_summary

    wait = {"reason": "checkout is on Shared cloud machine", "count": 23, "code": "worktree_home", "oldest": "x"}
    row = {"id": "pc_1", "label": "Builder Mac", "turn_counts": {"waits": [wait]}}
    row["turn_summary"] = "0 running · 0 starting · 23 waiting: checkout is on Shared cloud machine (oldest 2 h)"
    summary = computer_summary(row)
    assert summary["turns"] == row["turn_summary"]
    assert summary["waits"] == [{"words": "checkout is on Shared cloud machine", "count": 23, "code": "worktree_home"}]
