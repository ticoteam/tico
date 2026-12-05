"""A seat bot an older install's setup made goes live with no person step (backend/setup_live.py; Acme on rc.3, bugs 1
and 2).

Setup no longer makes seat bots, but an install from before can still hold one: `planned`, marked `goes_live_on_setup`,
with a "Set up" task for Agent Ops. Agent Ops builds its repository on the computer and takes the bot live. On Acme the
computer had not reported the Builder's repository yet when Agent Ops asked, so go-live answered "building" with nothing
left to finish it (bug 1). Here the setup runs with the doubles the suite has: Agent Ops' turn token, the computer's
heartbeat readiness report and its claim.
"""

import json
import uuid
from backend import bot_settings as BS
from backend import setup_live
from backend.store import H
from backend.tests.helpers.agent_ops_parity import act
from backend.tests.helpers.fresh_install import booted, environment, machine, rows, signed_in  # noqa: F401  (fixtures)


def _post(api, path, body, token):
    return api.post(
        "/api/v2/" + path,
        json=body,
        headers={"Authorization": "Bearer " + token, "Idempotency-Key": str(uuid.uuid4())},
    )


def _report(api, computer, present=()):
    """The computer's heartbeat: every bot assigned to it, Agent Ops' repository and those in `present` there, the rest
    not cloned yet."""
    have = {"botops", *present}
    readiness = {
        row["bot"]: {
            "ready": row["bot"] in have,
            "runtime": "codex",
            "repository_present": row["bot"] in have,
            "configuration_valid": True,
            "problems": [] if row["bot"] in have else ["Missing bot repository or AGENTS.md"],
        }
        for row in rows(api, "SELECT bot FROM assignments WHERE runner_id=?", (computer["runner_id"],))
    }
    done = _post(
        api,
        "runners/heartbeat",
        {"version": "test", "platform": "test", "capacity": 4, "readiness": {"schema_version": 1, "bots": readiness}},
        computer["token"],
    )
    assert done.status_code == 200, done.text


def _claim(api, computer, bot):
    found = _post(api, "jobs/claim", {"bot": bot, "start_places": True}, computer["token"])
    assert found.status_code == 200, found.text
    return found.json()["attempt"]


def _company(environment):
    """A company holding one seat bot from an older install's setup, the way that setup left it: `planned`, marked to go
    live on its setup, and Agent Ops' "Set up" task naming it. Returns the client, the computer and {bot id: (slug,
    setup task id)}."""
    api = environment()
    done = api.post("/api/v2/setup/complete", json={}, headers=signed_in())
    assert done.status_code == 200, done.text
    body = {"slug": "feature-owner", "display_name": "Builder", "description": "Builds", "status": "planned"}
    made = api.post("/api/v2/bots", json=body, headers={**signed_in(), "Idempotency-Key": "feature-owner"})
    assert made.status_code == 200, made.text
    computer = machine(api)
    with api.app.state.store.transaction() as c:
        bot = H.resolve_bot(c, "feature-owner")["id"]
        task = H.task_create(c, "human:owner", "Set up Builder", "Build its repository.", "bot:botops")
        # Its template is a role the catalog no longer ships: the bot still goes live on it.
        BS.update(c, bot, {"template": "feature-owner", setup_live.GOES_LIVE: True, "setup_task_id": task["id"]})
    _report(api, computer)
    return api, computer, {bot: ("feature-owner", task["id"])}


def _seat(seats, slug):
    return next((bot, task) for bot, (name, task) in seats.items() if name == slug)


def _state(api, bot):
    return rows(
        api, "SELECT b.state, bc.onboarding_state FROM bots b JOIN bot_config bc ON bc.bot=b.id WHERE b.id=?", (bot,)
    )[0]


def _turn(api, task_id):
    return api.get(f"/api/v2/tasks/{task_id}", headers=signed_in()).json()["task"]["turn"]


def test_a_seat_bot_goes_live_by_itself_once_its_computer_has_the_repository(environment):
    """Bug 1: Agent Ops takes the seat bot live before the computer has reported its repository. The go-live waits (202)
    and the computer's report finishes it: the bot ends active, not onboarding, with nobody calling go-live again."""
    api, computer, seats = _company(environment)
    attempt = _claim(api, computer, "botops")
    assert attempt, "Agent Ops claims its setup work"
    [(bot, (slug, _))] = seats.items()
    live = act(api, attempt, "POST", f"bots/{slug}/go-live", {})
    assert live.status_code == 202, live.text
    assert live.json()["state"] == "waiting_for_repository" and _state(api, bot)["state"] == "planned"
    _report(api, computer, present=[bot])
    state = _state(api, bot)
    assert state["state"] == "active" and not state["onboarding_state"], state
    assert not rows(api, "SELECT 1 FROM events WHERE action='bot.needs_onboarding'")


def test_agent_ops_cannot_close_a_seat_bots_setup_task_until_the_bot_is_live(environment):
    """Acme case 1, bug 1: Agent Ops marked the Builder's setup done while it was still planned. Done is refused, naming
    the step, before go-live and while it waits for the repository, and taken once the bot is active."""
    api, computer, seats = _company(environment)
    attempt = _claim(api, computer, "botops")
    builder, task = _seat(seats, "feature-owner")
    version = api.get(f"/api/v2/tasks/{task}", headers=signed_in()).json()["task"]["version"]

    def done(note):
        return act(api, attempt, "POST", f"tasks/{task}/done", {"note": note, "version": version})

    early = done("Built.")
    assert early.status_code == 409, early.text
    assert (
        early.json()["error"]["code"] == "bot_not_live"
        and "tico bot go-live feature-owner" in early.json()["error"]["detail"]
    )
    assert act(api, attempt, "POST", "bots/feature-owner/go-live", {}).status_code == 202
    waiting = done("Built.")
    assert waiting.status_code == 409 and "by itself" in waiting.json()["error"]["detail"], waiting.text
    _report(api, computer, present=[builder])
    assert _state(api, builder)["state"] == "active"
    finished = done("Built and live.")
    assert finished.status_code == 200, finished.text
    assert rows(api, "SELECT status FROM tasks WHERE id=?", (task,))[0]["status"] == "done"
