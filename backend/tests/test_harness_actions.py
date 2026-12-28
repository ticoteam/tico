"""Keeping a computer's model CLIs current from Settings: owner-only, audited, and relayed to the
runner the way the browser sign-in is."""

from backend.tests.helpers.api import assign, get, post, put, runner  # noqa: F401
from backend.tests.helpers.model_login import stored  # noqa: F401  (a row reader shared with the sign-in tests)
from backend import bot_settings as BS

HARNESS = {
    "name": "Codex",
    "runtime": "codex",
    "installed": True,
    "version": "0.158.0",
    "managed": True,
    "source": "tools",
    "pinned": False,
    "pin": "",
    "authenticated": "ready",
    "update_available": True,
    "latest": "0.160.0",
    "wanted": True,
    "state": "idle",
    "detail": "",
}


def beat(api, r, **harnesses):
    body = {
        "version": "test",
        "platform": "test",
        "readiness": {"schema_version": 1, "runtimes": {}, "bots": {}, "harnesses": harnesses},
    }
    return post(api, "runners/heartbeat", body, token=r["token"])


def online(api, **overrides):
    r = runner(api)
    beat(api, r, codex={**HARNESS, **overrides})
    return r


def ask(api, r, action="update", harness="codex", **kw):
    return post(api, f"computers/{r['runner_id']}/harness-actions", {"harness": harness, "action": action}, **kw)


def events(api, action):
    with api.app.state.store.read() as c:
        return [dict(row) for row in c.execute("SELECT * FROM events WHERE action=?", (action,))]


def rows(api):
    with api.app.state.store.read() as c:
        return [dict(row) for row in c.execute("SELECT * FROM runner_harness_actions")]


def test_only_the_owner_asks_and_a_runner_cannot_ask_for_itself(api):
    r = online(api)
    ask(api, r, token="ben-test", expected=403)
    ask(api, r, token=r["token"], expected=403)
    assert rows(api) == []
    # Nor may another person read the pending requests through the owner's page.
    # (An admin sees the company's computers, but only the owner sees or asks for their tool actions.)
    assert [m["harness_actions"] for m in get(api, "operations", token="ben-test")["computers"]] == [[]]


def test_an_action_is_relayed_to_the_runner_reported_and_audited(api):
    r = online(api)
    first = ask(api, r)
    assert (first["state"], first["action"], first["harness"]) == ("requested", "update", "codex")
    assert ask(api, r)["id"] == first["id"]  # one at a time per action
    assert get(api, "runner-harness-actions", token=r["token"])["actions"] == [
        {"id": first["id"], "harness": "codex", "action": "update"}
    ]
    post(api, f"runner-harness-actions/{first['id']}/report", {"state": "running"}, token=r["token"])
    assert get(api, "operations")["computers"][0]["harness_actions"][0]["state"] == "running"
    post(
        api,
        f"runner-harness-actions/{first['id']}/report",
        {"state": "done", "message": "Codex is at 0.160.0"},
        token=r["token"],
    )
    assert get(api, "runner-harness-actions", token=r["token"])["actions"] == []
    # Final: a late report cannot reopen it.
    assert (
        post(api, f"runner-harness-actions/{first['id']}/report", {"state": "failed"}, token=r["token"])["state"]
        == "done"
    )
    done = get(api, "operations")["computers"][0]["harness_actions"][0]
    assert (done["state"], done["message"]) == ("done", "Codex is at 0.160.0")
    assert [e["actor"] for e in events(api, "runner.harness.update")] == ["human:ana"]
    assert [e["actor"] for e in events(api, "runner.harness.done")] == ["runner:" + r["runner_id"]]


def test_one_runner_cannot_report_on_or_read_anothers_requests(api):
    r, other = online(api), online(api)
    request = ask(api, r)
    post(api, f"runner-harness-actions/{request['id']}/report", {"state": "done"}, token=other["token"], expected=404)
    assert get(api, "runner-harness-actions", token=other["token"])["actions"] == []


def test_the_owners_on_off_per_harness_is_kept_per_computer_and_handed_to_its_runner(api):
    r, other = runner(api), online(api)
    beat(
        api,
        r,
        codex=HARNESS,
        antigravity={**HARNESS, "name": "Antigravity", "runtime": "antigravity", "installed": False},
    )
    assert get(api, "runner-harness-actions", token=r["token"])["choices"] == {}
    choose = lambda harness, enabled, **kw: post(
        api, f"computers/{r['runner_id']}/harness-choices", {"harness": harness, "enabled": enabled}, **kw
    )
    choose("antigravity", True, token="ben-test", expected=403)
    choose("nothing", True, expected=404)  # a harness the computer never reported
    for loose in ("yes", "off", 1, 0, None):  # a real true/false only, never "off" read as off
        choose("antigravity", loose, expected=422)
    assert choose("antigravity", True)["enabled"] is True
    choose("codex", False)
    choose("antigravity", False)
    assert get(api, "runner-harness-actions", token=r["token"])["choices"] == {"antigravity": False, "codex": False}
    assert get(api, "runner-harness-actions", token=other["token"])["choices"] == {}
    machine = next(m for m in get(api, "operations")["computers"] if m["id"] == r["runner_id"])
    assert machine["harness_choices"] == {"antigravity": False, "codex": False}
    assert [e["actor"] for e in events(api, "runner.harness.off")] == ["human:ana", "human:ana"]


def company(api, **record):
    from backend.store import encode

    with api.app.state.store.transaction() as c:
        c.execute("DELETE FROM registry_metadata WHERE key='providers'")
        c.execute("INSERT INTO registry_metadata VALUES('providers',?)", (encode({"revision": 1, **record}),))


def machine(api, r):
    return next(m for m in get(api, "operations")["computers"] if m["id"] == r["runner_id"])


def test_what_a_bot_there_runs_on_its_fallback_included_cannot_be_turned_off(api):
    from backend.store import encode

    company(api, enabled=["openai", "moonshot", "google"], runtime="codex", model="gpt-6-sol")
    r = runner(api)
    assign(api, r, "cpo")
    # A branch bot: its fallback is its original's (shared_bots.follow), as the runner reads it.
    with api.app.state.store.transaction() as c:
        BS.write(
            c,
            'finance',
            {
                'name': 'finance',
                'fallback': {'harness': 'pi', 'model': 'kimi-k3'},
                'task_model': {'harness': 'antigravity', 'runtime': 'antigravity', 'model': 'gemini-4-neon'},
            },
        )
        BS.write(c, 'cpo', {'name': 'cpo', 'shared_from': 'finance'})
    beat(
        api,
        r,
        codex=HARNESS,
        pi={**HARNESS, "name": "pi", "runtime": "pi"},
        antigravity={**HARNESS, "name": "Antigravity", "runtime": "antigravity"},
    )
    choose = lambda harness, enabled, **kw: post(
        api, f"computers/{r['runner_id']}/harness-choices", {"harness": harness, "enabled": enabled}, **kw
    )
    choose("codex", False, expected=409)  # the bot's own
    choose("pi", False, expected=409)  # its fallback
    assert choose("pi", True)["enabled"] is True
    choose("antigravity", False, expected=409)  # its inherited task model
    assert get(api, "runner-harness-actions", token=r["token"])["choices"] == {"pi": True}
    # All three are required installs; only the primary is needed for the computer to be ready (tasks can fall back).
    assert (machine(api, r)["bot_runtimes"], machine(api, r)["needed_runtimes"]) == (
        ["antigravity", "codex", "pi"],
        ["codex"],
    )
    assert machine(api, runner(api))["bot_runtimes"] == []


def test_a_computer_with_no_bots_needs_only_the_one_default_it_installs(api):
    # No company default: the runner installs one runtime (config default_runtime), not every enabled provider's.
    company(api, enabled=["google", "openai"], runtime="", model="")
    r = runner(api)
    with api.app.state.store.transaction() as c:
        c.execute("DELETE FROM assignments WHERE runner_id=?", (r["runner_id"],))  # the first computer's built-in bots
    assert get(api, "config")["default_runtime"] == "antigravity"
    assert machine(api, r)["needed_runtimes"] == ["antigravity"]
    company(api, enabled=["openai"], runtime="codex", model="gpt-6-sol")
    assert machine(api, r)["needed_runtimes"] == ["codex"]
    company(api, enabled=[], runtime="", model="")
    assert machine(api, r)["needed_runtimes"] == []
    # With a bot, what it runs on: here the company's first provider's.
    company(api, enabled=["google", "openai"], runtime="", model="")
    with api.app.state.store.transaction() as c:
        BS.write(c, "cpo", {"name": "cpo"})
    assign(api, r, "cpo")
    assert machine(api, r)["needed_runtimes"] == ["antigravity"]


def test_a_move_to_a_computer_without_the_harness_is_not_refused_it_installs_there(api):
    from backend.readiness import can_run
    from backend.tests.helpers.settings_transitions import _company_default

    _company_default(api, "cpo")
    there = runner(api, "ben", "Ben Mac")
    missing = {**HARNESS, "installed": False, "version": "", "managed": False, "source": "", "wanted": False}

    def verdict(**codex):
        post(
            api,
            "runners/heartbeat",
            {
                "version": "test",
                "platform": "test",
                "readiness": {
                    "schema_version": 1,
                    "runtimes": {"codex": {"installed": False, "authenticated": "missing"}},
                    "bots": {},
                    "harnesses": {"codex": {**missing, **codex}},
                },
            },
            token=there["token"],
        )
        with api.app.state.store.read() as c:
            return can_run(c, "cpo", "codex", runner=there["runner_id"])

    answer = verdict()
    assert (answer["can_run"], answer["problem"]) == (None, "Codex is installing on Ben Mac")
    answer = verdict(state="failed", detail="npm is not installed on this computer")
    assert answer["can_run"] is False and "could not be installed" in answer["problem"]


def test_antigravity_without_agy_reads_installing(api):
    # Antigravity's [install] fetches agy from Google's updater, so a computer without it waits for that install.
    from backend.readiness import can_run
    from backend.tests.helpers.settings_transitions import _company_default

    _company_default(api, "cpo")
    there = runner(api, "ben", "Ben Mac")
    agy = {
        **HARNESS,
        "name": "Antigravity",
        "runtime": "antigravity",
        "installed": False,
        "version": "",
        "wanted": False,
    }
    post(
        api,
        "runners/heartbeat",
        {
            "version": "test",
            "platform": "test",
            "readiness": {
                "schema_version": 1,
                "runtimes": {"antigravity": {"installed": False, "authenticated": "missing"}},
                "bots": {},
                "harnesses": {"antigravity": agy},
            },
        },
        token=there["token"],
    )
    with api.app.state.store.read() as c:
        answer = can_run(c, "cpo", "antigravity", runner=there["runner_id"])
    assert (answer["can_run"], answer["problem"]) == (None, "Antigravity is installing on Ben Mac")
