"""Helpers that other tests share, moved out of test_check_models.py so they import no test file."""

from backend.store import encode
from backend.tests.helpers.api import assign, claim, post, runner
from backend import bot_settings as BS


NEON = {"model": "gemini-4-neon", "runtime": "antigravity", "harness": "antigravity", "billing": "api"}


def company(api, *enabled):
    with api.app.state.store.transaction() as c:
        c.execute("DELETE FROM registry_metadata WHERE key='providers'")
        c.execute(
            "INSERT INTO registry_metadata VALUES('providers',?)",
            (encode({"revision": 1, "enabled": list(enabled), "runtime": "claude", "model": "claude-sonnet-5-5"}),),
        )


def heartbeat(api, machine, antigravity="ready"):
    post(
        api,
        "runners/heartbeat",
        {
            "version": "test",
            "platform": "test",
            "capabilities": ["task_lanes_v2", "session_roots_v1"],
            "readiness": {
                "schema_version": 1,
                "runtimes": {
                    "claude": {"installed": True, "authenticated": "ready"},
                    "antigravity": {"installed": True, "authenticated": antigravity},
                },
                "bots": {"ops": {"runtime": "claude", "ready": True}},
            },
        },
        token=machine["token"],
    )


def grant_openrouter(api, bot="ops"):
    """The bot holds an OpenRouter key, pi's sign-in (a harness whose key each bot holds)."""
    from backend.tests.helpers import credentials

    credentials.setup(api)
    key = credentials.create(api, name="OpenRouter", env="OPENROUTER_API_KEY", secret="openrouter-synthetic-key-4410")
    post(api, f"credentials/{key['id']}/grants", {"subject": "bot:" + bot})


def check_row(api, task_id):
    with api.app.state.store.read() as c:
        return c.execute("SELECT runtime,model,role FROM task_check_models WHERE task_id=?", (task_id,)).fetchone()


def computer(api, machine, antigravity="ready"):
    """Every runtime installed and signed in, Antigravity as given."""
    runtimes = {name: {"installed": True, "authenticated": "ready"} for name in ("claude", "codex", "pi")}
    post(
        api,
        "runners/heartbeat",
        {
            "version": "test",
            "platform": "test",
            "capabilities": ["task_lanes_v2", "session_roots_v1"],
            "readiness": {
                "schema_version": 1,
                "runtimes": {**runtimes, "antigravity": {"installed": True, "authenticated": antigravity}},
                "bots": {"ops": {"runtime": "claude", "ready": True}},
            },
        },
        token=machine["token"],
    )


def parent_turn(api):
    """ops on Claude, working a person's task: its claimed turn."""
    company(api, "anthropic", "google")
    with api.app.state.store.transaction() as c:
        config = BS.read(c, 'ops')
        config.update(
            runtime="claude",
            harness="claude",
            model="claude-sonnet-5-5",
            fallback={"harness": "codex", "model": "gpt-6.2-sol"},
        )
        BS.write(c, 'ops', config)
    machine = runner(api)
    assign(api, machine, "ops")
    heartbeat(api, machine)
    parent = post(
        api, "tasks", {"owner": "ops", "title": "Ship the import fix", "body": "Open the PR and get it reviewed."}
    )
    turn = claim(api, machine)
    assert turn["task"]["id"] == parent["id"] and turn["config"]["runtime"] == "claude"
    start(api, machine, turn)  # a run files its sub-tasks once it has started
    return machine, parent, turn


def start(api, machine, turn):
    post(api, f"attempts/{turn['id']}/started", {"thread_id": "t-" + turn["id"][:8]}, machine["token"])


def finish(api, machine, turn, segment=None, during=None):
    """Start the turn (unless it has started) and complete it; `during` runs while it is running."""
    with api.app.state.store.read() as c:
        state = c.execute("SELECT state FROM attempts WHERE id=?", (turn["id"],)).fetchone()
    if state and state[0] == "leased":
        start(api, machine, turn)
    if during:
        during()
    usage = (
        {
            **segment,
            "input_tokens": 30,
            "output_tokens": 30,
            "segments": [{**segment, "input_tokens": 30, "output_tokens": 30}],
        }
        if segment
        else None
    )
    post(
        api,
        f"attempts/{turn['id']}/complete",
        {"outcome": "completed", "last_seq": 0, "text": "Done.", **({"usage": usage} if usage else {})},
        machine["token"],
    )
