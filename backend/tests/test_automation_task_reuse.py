"""A create_task step with `reuse` keeps one open task per break (backend/automation_actions.py `_create_task`): a later
call for the same break adds one comment to the open task instead of filing another. The Release Owner's CI hand-off
(scripts/ci/tell_release_owner.sh) is the case: one break of main filed 21 validation-red tasks before this."""

import threading

from backend import automations
from backend import hubdb as H
from backend.tests.helpers.api import post

STEP = {
    "id": "file",
    "type": "action",
    "do": "create_task",
    "args": {
        "title": "{{webhook.data.kind}}: {{webhook.data.detail}}",
        "body": "Run: {{webhook.data.run}}",
        "owner": "ops",
        "reuse": {
            "keys": ["alarm:{{webhook.data.alarm}}", "release:{{webhook.data.release}}"],
            "event": "{{webhook.data.attempt}}",
            "comment": "Failed again: {{webhook.data.attempt}}",
            "title_has": " as {{webhook.data.version}} from ",
        },
    },
}
RUNS = "https://github.com/ticoteam/tico/actions/runs/"


def automation(api):
    trigger = {"type": "webhook", "id": "release-ci"}
    body = {"name": "Release path", "owner": "person:ana", "trigger": trigger, "steps": [STEP]}
    return post(api, "automations", body)["id"]


def red(run, version="v0.6.254", alarm="", kind="validation-red"):
    """What the hand-off sends for one failed validation run (scripts/ci/tell_release_owner.sh)."""
    release = f"ticoteam/tico@refs/heads/main@{version}" if kind == "validation-red" else ""
    return {
        "kind": kind,
        "run": f"{RUNS}{run}",
        "attempt": f"{RUNS}{run}/attempts/1",
        "event": "workflow_dispatch",
        "detail": f"Validate {run:0>40} as {version} from v0.6.253",
        "alarm": alarm,
        "release": release,
        "version": version if kind == "validation-red" else "",
    }


def deliver(api, delivery, payload):
    with api.app.state.store.transaction() as c:
        automations.on_webhook(c, "release-ci", "Release path (CI)", payload["kind"], delivery, payload, "")
    api.app.state.store.automations.drain()


def tasks(api):
    with api.app.state.store.read() as c:
        return [
            dict(r)
            for r in c.execute(
                "SELECT id, title, status FROM tasks WHERE owner_id='bot:ops' AND title LIKE 'validation-red:%' "
                "ORDER BY created_at, rowid"
            )
        ]


def comments(api, task_id):
    with api.app.state.store.read() as c:
        return [
            r[0]
            for r in c.execute(
                "SELECT body FROM messages WHERE json_extract(refs,'$.task')=? AND json_extract(refs,'$.comment') "
                "AND body LIKE 'Failed again:%' ORDER BY seq",
                (task_id,),
            )
        ]


def test_later_failures_of_one_alarm_comment_on_the_first_task_with_their_own_run_links(api):
    automation(api)
    deliver(api, "1-1-validation-red", red(1))  # the alarm is opened after this run, so it names none yet
    deliver(api, "2-1-validation-red", red(2, alarm="5115"))
    deliver(api, "3-1-validation-red", red(3, alarm="5115"))
    [first] = tasks(api)
    assert first["title"].startswith("validation-red: Validate") and first["title"].endswith(
        "as v0.6.254 from v0.6.253"
    )
    assert comments(api, first["id"]) == [f"Failed again: {RUNS}2/attempts/1", f"Failed again: {RUNS}3/attempts/1"]


def test_a_known_different_alarm_is_another_break_even_at_the_same_version(api):
    automation(api)
    deliver(api, "1-1-validation-red", red(1, alarm="5115"))
    deliver(api, "2-1-validation-red", red(2, alarm="5200"))
    deliver(api, "3-1-validation-red", red(3, version="v0.6.255"))  # no alarm: the version decides
    deliver(api, "4-1-validation-red", red(4, alarm="5200"))
    first, second, third = tasks(api)
    assert comments(api, first["id"]) == []
    assert comments(api, second["id"]) == [f"Failed again: {RUNS}4/attempts/1"]
    assert "v0.6.255" in third["title"] and comments(api, third["id"]) == []


def test_once_the_task_ends_the_next_failure_files_a_new_one(api):
    automation(api)
    deliver(api, "1-1-validation-red", red(1, alarm="5115"))
    [first] = tasks(api)
    with api.app.state.store.transaction() as c:
        H.task_close(c, "bot:ops", first["id"], "Fixed on main.", H.task(c, first["id"])["version"])
    deliver(api, "2-1-validation-red", red(2, alarm="5115"))
    assert [t["status"] for t in tasks(api)] == ["closed", "open"]


def test_other_hand_offs_never_join_a_break(api):
    automation(api)
    deliver(api, "1-1-validation-red", red(1, alarm="5115"))
    deliver(api, "2-1-queue-flaky", red(2, kind="queue-flaky"))
    deliver(api, "3-1-queue-flaky", red(3, kind="queue-flaky"))
    with api.app.state.store.read() as c:
        flaky = c.execute("SELECT count(*) FROM tasks WHERE title LIKE 'queue-flaky:%'").fetchone()[0]
    assert flaky == 2 and len(tasks(api)) == 1


def test_an_open_task_filed_before_reuse_takes_the_later_failures(api):
    with api.app.state.store.transaction() as c:
        legacy = H.task_create(
            c, "human:ana", "validation-red: Validate " + "0" * 40 + " as v0.6.254 from v0.6.253", "Run 1", "bot:ops"
        )
    automation(api)
    deliver(api, "2-1-validation-red", red(2, alarm="5115"))
    deliver(api, "3-1-validation-red", red(3, alarm="5115"))
    assert [t["id"] for t in tasks(api)] == [legacy["id"]]
    assert comments(api, legacy["id"]) == [f"Failed again: {RUNS}2/attempts/1", f"Failed again: {RUNS}3/attempts/1"]


def test_a_duplicate_or_replayed_delivery_adds_no_task_or_comment(api):
    automation(api)
    deliver(api, "1-1-validation-red", red(1))
    deliver(api, "1-1-validation-red", red(1))  # the same delivery again: the trigger drops it
    deliver(api, "1-1-validation-red:replay:1", red(1))  # a person re-runs the first delivery
    deliver(api, "2-1-validation-red", red(2, alarm="5115"))
    deliver(api, "2-1-validation-red:replay:1", red(2, alarm="5115"))
    [first] = tasks(api)
    assert comments(api, first["id"]) == [f"Failed again: {RUNS}2/attempts/1"]


def test_failures_delivered_at_once_file_one_task(api):
    automation(api)
    start = threading.Barrier(4)

    def one(n):
        start.wait(10)
        deliver(api, f"{n}-1-validation-red", red(n, alarm="5115"))

    threads = [threading.Thread(target=one, args=(n,), daemon=True) for n in (1, 2, 3, 4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    api.app.state.store.automations.drain()
    [only] = tasks(api)
    said = comments(api, only["id"])
    assert len(said) == 3 and len(set(said)) == 3


def test_an_exact_alarm_match_wins_over_an_older_task_matched_only_by_release(api):
    automation(api)
    deliver(api, "1-1-validation-red", red(1))  # v0.6.254, no alarm yet
    deliver(api, "2-1-validation-red", red(2, version="v0.6.255", alarm="5115"))
    deliver(api, "3-1-validation-red", red(3, alarm="5115"))  # v0.6.254 again, but alarm 5115 is the second task's
    first, second = tasks(api)
    assert comments(api, first["id"]) == []
    assert comments(api, second["id"]) == [f"Failed again: {RUNS}3/attempts/1"]


def test_a_replay_after_the_task_ends_files_nothing_but_a_new_failure_does(api):
    automation(api)
    deliver(api, "1-1-validation-red", red(1, alarm="5115"))
    [first] = tasks(api)
    with api.app.state.store.transaction() as c:
        H.task_close(c, "bot:ops", first["id"], "Fixed on main.", H.task(c, first["id"])["version"])
    deliver(api, "1-1-validation-red:replay:1", red(1, alarm="5115"))  # the same failure, re-run by a person
    assert [t["id"] for t in tasks(api)] == [first["id"]]
    deliver(api, "2-1-validation-red", red(2, alarm="5115"))
    assert [t["status"] for t in tasks(api)] == ["closed", "open"]


def test_a_call_an_org_rule_warns_on_files_its_own_task_with_the_warning(api):
    """The warning goes on the body (automations._warned_args), which a reuse comment would not carry."""
    from backend import automations as AU

    args = {"title": "T", "body": "B", "owner": "ops", "reuse": STEP["args"]["reuse"]}
    warned = AU._warned_args(None, None, {"warn": "Warning: careful."}, "create_task", args, "body", {})
    assert "reuse" not in warned and warned["body"] == "Warning: careful.\n\nB"
    assert AU._warned_args(None, None, {}, "create_task", args, "body", {}) == args  # no warning: reuse stays
