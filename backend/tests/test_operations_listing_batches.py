"""Operations reads each computer's harness, sign-in, repository, key and assignment rows once for every computer."""

import json

from backend import bot_settings as BS
from backend.config import ROOT
from backend.tests.helpers.api import get, headers, runner  # noqa: F401
from backend.tests.helpers.chat_goals import setup
from backend.tests.helpers.task_privacy_reads import traced

PER_COMPUTER = (
    "runner_harness_choices",
    "runner_harness_actions",
    "model_login_cleared",
    "computer_subscriptions",
    "assignments",
    "computer-repositories:",
    "subscription:",
)


def counted(api, token):
    page, statements = traced(api, lambda: get(api, "operations", token=token))
    return page, {name: sum(name in s for s in statements) for name in PER_COMPUTER}


def seed(api, labels):
    made = [runner(api, "ana", label) for label in labels]
    with api.app.state.store.transaction() as c:
        for r in made:
            c.execute(
                "INSERT INTO registry_metadata VALUES(?,?)",
                ("computer-repositories:" + r["runner_id"], json.dumps({"repositories": "ready"})),
            )
            c.execute(
                "INSERT INTO model_login_cleared(runner_id,runtime,profile,cleared_at,cleared_by,clear_key) "
                "VALUES(?,?,?,?,?,1)",
                (r["runner_id"], "claude", "", "2026-01-01T00:00:00Z", "human:ana"),
            )
    return made


def test_operations_reads_per_computer_rows_once_however_many_computers(api):
    seed(api, ["A Mac", "B Mac"])
    few = {token: counted(api, token) for token in ("ana-test", "ben-test")}
    seed(api, ["C Mac", "D Mac", "E Mac", "F Mac"])
    many = {token: counted(api, token) for token in ("ana-test", "ben-test")}
    for token in few:
        page = many[token][0]
        assert len(page["computers"]) == 6
        assert {m["repositories"] for m in page["computers"]} == {"ready"}
        assert all(m["key_cleared"] == ["claude"] for m in page["computers"])
        assert many[token][1] == few[token][1], (token, few[token][1], many[token][1])


def test_the_lists_leave_out_what_has_its_own_read(api):
    """Each computer once in full, and no agent's instructions or slash commands: those are read one agent at a time."""
    machine, cid = setup(api)
    with api.app.state.store.transaction() as c:
        BS.write(c, "ops", {"runtime": "codex", "instructions": "Write plainly."})
    page = get(api, "operations")
    assert page["machines"] == [{k: page["computers"][0][k] for k in ("id", "label", "last_seen_at", "revoked_at")}]
    assert page["computers"][0]["id"] == machine["runner_id"]
    # The release checks read each computer's readiness: from the full list, never the short one (v0.6.588 failed so).
    for script in ("docker/smoke.sh", "scripts/journey-test.sh"):
        assert '["machines"]' not in (ROOT / script).read_text(), script
    assert "commands" not in page["computers"][0]["readiness"]["bots"]["ops"]
    ops = next(row for row in api.get("/api/employees", headers=headers()).json() if row["name"] == "ops")
    assert ops["runtime"] == "codex" and "instructions" not in ops
    assert ops["readiness"]["ready"] is True and "commands" not in ops["readiness"]
    assert any(command["kind"] == "harness" for command in get(api, f"conversations/{cid}/goal")["commands"])
