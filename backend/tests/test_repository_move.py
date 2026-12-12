"""Placing or moving a bot brings its repository: the server names it on the assignment, refuses a move that
would strand the only copy, forgets the old computer's report, and Health and `tico health check` say why a
bot has no repository on its computer."""

import pytest

from backend import execution
from backend.tests.helpers.api import assign, get, post, runner
from backend.tests.helpers.settings_transitions import _company_default

REPO = "Acme/emp-ops"
GENERIC = "Missing bot repository or AGENTS.md"


def report(api, machine, present, published=None, problems=(), ready=None, repository=""):
    row = {
        "ready": (not problems) if ready is None else ready,
        "runtime": "codex",
        "model": "gpt-6-sol",
        "repository_present": present,
        "repository_revision": "abc" if present else "",
        "configuration_valid": True,
        "problems": list(problems),
        "warnings": [],
    }
    if repository:
        row["repository"] = repository
    if published is not None:
        row["published"] = published
    post(
        api,
        "runners/heartbeat",
        {
            "version": "0.5.4",
            "platform": "linux",
            "capacity": 4,
            "readiness": {
                "schema_version": 1,
                "runtimes": {
                    "codex": {
                        "installed": True,
                        "authenticated": "ready",
                        "models": [],
                        "controls": ["interrupt", "new-session"],
                    }
                },
                "bots": {"ops": row},
            },
        },
        machine["token"],
    )


def stored(api, machine):
    with api.app.state.store.read() as c:
        import json

        return json.loads(
            c.execute("SELECT readiness FROM runners_with_state WHERE id=?", (machine["runner_id"],)).fetchone()[0]
        )


def two_computers(api):
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_config SET repo=? WHERE bot='ops'", (REPO,))
    _company_default(api, "ops")
    old, new = runner(api, "ana", "Old Mac"), runner(api, "ana", "Mail box")
    assign(api, old, "ops")
    return old, new


def test_a_move_that_would_strand_the_only_copy_is_refused_and_names_the_cause(api):
    old, new = two_computers(api)
    report(api, old, present=True, published=False)
    report(api, new, present=False, problems=[GENERIC])
    failure = post(api, "bots/ops/assignment", {"runner_id": new["runner_id"], "expected_generation": 1}, expected=409)
    assert failure["error"]["code"] == "repository_unpublished"
    assert (
        "Old Mac" in failure["error"]["detail"]
        and REPO in failure["error"]["detail"]
        and "GitHub" in failure["error"]["detail"]
    )
    settings_move = post(
        api,
        "bots/ops/transitions",
        {"kind": "machine", "runner_id": new["runner_id"], "expected_revision": 1, "expected_generation": 1},
        expected=409,
    )
    assert settings_move["error"]["code"] == "repository_unpublished"
    with api.app.state.store.read() as c:
        assert c.execute("SELECT runner_id FROM assignments WHERE bot='ops'").fetchone()[0] == old["runner_id"]


def test_a_published_bot_moves_and_the_old_computer_stops_claiming_it(api):
    old, new = two_computers(api)
    report(api, old, present=True, published=True)
    report(api, new, present=False, problems=[GENERIC])
    # The destination has nothing to report ready until the runner there clones it: assigning is what starts that.
    post(
        api,
        "bots/ops/transitions",
        {"kind": "machine", "runner_id": new["runner_id"], "expected_revision": 1, "expected_generation": 1},
    )
    with api.app.state.store.read() as c:
        assert c.execute("SELECT runner_id FROM assignments WHERE bot='ops'").fetchone()[0] == new["runner_id"]
    assert "ops" not in stored(api, old)["bots"]  # dropped at the move
    # Its next heartbeat still lists the bot (it could host it, and an old checkout is there), but that is not
    # this computer running it: the computers view does not show it as ready here.
    report(api, old, present=True, published=True)
    machines = {m["id"]: m for m in get(api, "operations")["machines"]}
    assert "ops" not in machines[old["runner_id"]]["readiness"]["bots"]
    assert "ops" not in machines[old["runner_id"]]["bots"]


def test_a_bot_moves_to_a_computer_that_can_run_it_but_not_to_one_signed_out(api):
    old, new = two_computers(api)
    report(api, old, present=True, published=True)

    def runtimes(authenticated):
        # A computer reports only the bots it hosts: the destination says nothing of `ops`, only its runtimes.
        post(
            api,
            "runners/heartbeat",
            {
                "version": "0.5.4",
                "platform": "linux",
                "capacity": 4,
                "readiness": {
                    "schema_version": 1,
                    "runtimes": {
                        "codex": {
                            "installed": True,
                            "authenticated": authenticated,
                            "models": [],
                            "controls": ["interrupt", "new-session"],
                            "detail": "",
                        }
                    },
                    "bots": {},
                },
            },
            new["token"],
        )

    runtimes("missing")
    refused = post(
        api,
        "bots/ops/transitions",
        {"kind": "machine", "runner_id": new["runner_id"], "expected_revision": 1, "expected_generation": 1},
        expected=409,
    )
    assert refused["error"]["code"] == "runner_not_ready" and "not signed in" in refused["error"]["detail"]
    runtimes("ready")
    post(
        api,
        "bots/ops/transitions",
        {"kind": "machine", "runner_id": new["runner_id"], "expected_revision": 1, "expected_generation": 1},
    )
    with api.app.state.store.read() as c:
        assert c.execute("SELECT runner_id FROM assignments WHERE bot='ops'").fetchone()[0] == new["runner_id"]


@pytest.mark.parametrize("route", ["assignment", "place", "transitions", "placement", "adopt"])
def test_a_revoked_runner_cannot_strand_a_bot_with_verified_github_history(api, monkeypatch, route):
    old, new = two_computers(api)
    report(api, old, present=True, published=False)
    report(api, new, present=False, problems=[GENERIC])
    remove = f"computers/{old['runner_id']}/revoke"
    denied = post(api, remove, {}, expected=409)
    assert denied["error"]["code"] == "computer_has_active_bots"
    with api.app.state.store.read() as c:
        assert c.execute("SELECT revoked_at FROM runners WHERE id=?", (old["runner_id"],)).fetchone()[0] is None
    post(api, remove, {"confirm_assigned": True})

    bodies = {
        "assignment": {"runner_id": new["runner_id"], "expected_generation": 1},
        "place": {"computer": "Mail box"},
        "placement": {"runner_id": new["runner_id"], "expected_generation": 1, "expected_revision": 1},
        "adopt": {"bot": "ops", "expected_generation": 1},
        "transitions": {
            "kind": "machine",
            "runner_id": new["runner_id"],
            "expected_generation": 1,
            "expected_revision": 1,
        },
    }
    path = "runners/adopt" if route == "adopt" else f"bots/ops/{route}"
    token = new["token"] if route == "adopt" else "ana-test"
    body = bodies[route]
    history = False

    def repository_history(repo):
        assert repo == REPO
        return history

    monkeypatch.setattr(api.app.state.github_app, "repository_history", repository_history)
    blocked = post(api, path, body, token, expected=409)
    assert blocked["error"]["code"] == "repository_unpublished"
    assert "Mail box" not in blocked["error"]["detail"]

    history = True
    post(api, path, body, token)
    with api.app.state.store.read() as c:
        assert c.execute("SELECT runner_id FROM assignments WHERE bot='ops'").fetchone()[0] == new["runner_id"]


def test_a_revoked_move_receipt_cannot_be_used_after_the_repository_changes(api):
    old, new = two_computers(api)
    report(api, old, present=True, published=False)
    post(api, f"computers/{old['runner_id']}/revoke", {"confirm_assigned": True})
    store = api.app.state.store
    with store.transaction() as c:
        receipt = execution.revoked_repository(c, store.settings, "ops")
        assert receipt == (old["runner_id"], REPO)
        c.execute("UPDATE bot_config SET repo='Acme/other' WHERE bot='ops'")
        assert execution.stranded(c, store.settings, "ops", old["runner_id"], new["runner_id"], receipt)
