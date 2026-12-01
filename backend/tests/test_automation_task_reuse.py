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
            "keys": [
                "alarm:{{webhook.data.alarm}}",
                "green:{{webhook.data.green}}",
                "release:{{webhook.data.release}}",
            ],
            "through": ["alarm", "green"],
            "event": "{{webhook.data.attempt}}",
            "comment": "Failed again: {{webhook.data.attempt}}",
            "title_has": " as {{webhook.data.version}} from ",
        },
    },
}
RUNS = "https://github.com/ticoteam/tico/actions/runs/"


def automation(api, owner="person:ana"):
    trigger = {"type": "webhook", "id": "release-ci"}
    body = {"name": "Release path", "owner": owner, "trigger": trigger, "steps": [STEP]}
    return post(api, "automations", body)["id"]


GREEN = RUNS + "100"  # the last green validation before the break


def red(run, version="v0.6.254", alarm="", kind="validation-red", green=GREEN):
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
        "green": green if kind == "validation-red" else "",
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


def reopened(api, task_id):
    with api.app.state.store.read() as c:
        return c.execute(
            "SELECT count(*) FROM history_events WHERE subject_type='task' AND subject_id=? AND kind='move' "
            "AND json_extract(data,'$.move')='reopen'",
            (task_id,),
        ).fetchone()[0]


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
    deliver(api, "3-1-validation-red", red(3, version="v0.6.255", green=""))  # no alarm or green run: the version
    deliver(api, "4-1-validation-red", red(4, alarm="5200"))
    first, second, third = tasks(api)
    assert comments(api, first["id"]) == []
    assert comments(api, second["id"]) == [f"Failed again: {RUNS}4/attempts/1"]
    assert "v0.6.255" in third["title"] and comments(api, third["id"]) == []


def close(api, task_id, why="Fixed on main."):
    with api.app.state.store.transaction() as c:
        H.task_close(c, "bot:ops", task_id, why, H.task(c, task_id)["version"])


def test_once_main_recovers_the_next_break_files_a_new_task_even_at_the_same_version(api):
    automation(api)
    deliver(api, "1-1-validation-red", red(1, alarm="5115"))
    [first] = tasks(api)
    close(api, first["id"])
    after = RUNS + "200"  # main went green on run 200, then broke again before the release shipped
    deliver(api, "2-1-validation-red", red(2, green=after))
    deliver(api, "3-1-validation-red", red(3, alarm="5130", green=after))
    first, second = tasks(api)
    assert [first["status"], second["status"]] == ["closed", "open"]
    assert comments(api, first["id"]) == []
    assert comments(api, second["id"]) == [f"Failed again: {RUNS}3/attempts/1"]


def test_a_new_break_never_joins_the_last_breaks_task_left_open_at_the_same_version(api):
    """Before the green run was named, the release alone joined a new break to an open task of the last one."""
    automation(api)
    deliver(api, "1-1-validation-red", red(1))
    deliver(api, "2-1-validation-red", red(2, green=RUNS + "200"))  # main recovered on run 200; the task stayed open
    assert len(tasks(api)) == 2


def test_failures_after_an_early_close_reopen_the_breaks_task_with_their_run_links(api):
    """Nov 30: the Release Owner closed the break's task before main recovered, and each later failed run of the same
    break filed a new task. The first failure has no alarm yet; the green run before it ties it to the later ones."""
    automation(api)
    deliver(api, "1-1-validation-red", red(1))  # no alarm yet
    [first] = tasks(api)
    close(api, first["id"], "Handed the fix to Engineering.")
    deliver(api, "2-1-validation-red", red(2, alarm="5721"))
    assert tasks(api)[0]["status"] == "open"  # back in front of its owner: main is still red
    close(api, first["id"], "Closed again before main recovered.")
    deliver(api, "3-1-validation-red", red(3, alarm="5721", green=""))  # the run lookup failed: the alarm decides
    deliver(api, "2-1-validation-red:replay:1", red(2, alarm="5721"))  # a person re-runs a delivery: nothing new
    assert [(t["id"], t["status"]) for t in tasks(api)] == [(first["id"], "open")]
    assert comments(api, first["id"]) == [f"Failed again: {RUNS}2/attempts/1", f"Failed again: {RUNS}3/attempts/1"]
    assert reopened(api, first["id"]) == 2


def test_the_bots_own_automation_reopens_its_task_but_never_one_a_person_closed(api):
    """As in production: the Release Owner's automation acts as the Release Owner, who owns the tasks it files."""
    automation(api, owner="bot:ops")
    deliver(api, "1-1-validation-red", red(1))
    [first] = tasks(api)
    close(api, first["id"], "Handed the fix to Engineering.")
    deliver(api, "2-1-validation-red", red(2, alarm="5721"))
    assert [(t["id"], t["status"]) for t in tasks(api)] == [(first["id"], "open")] and reopened(api, first["id"]) == 1
    with api.app.state.store.transaction() as c:
        H.task_close(c, "human:ana", first["id"], "Known; handled.", H.task(c, first["id"])["version"])
    deliver(api, "3-1-validation-red", red(3, alarm="5721"))  # a person's close stands; the run link still lands
    assert [(t["id"], t["status"]) for t in tasks(api)] == [(first["id"], "closed")] and reopened(api, first["id"]) == 1
    assert comments(api, first["id"]) == [f"Failed again: {RUNS}2/attempts/1", f"Failed again: {RUNS}3/attempts/1"]


def test_without_an_alarm_or_a_green_run_the_version_decides_for_an_open_task_only(api):
    automation(api)
    deliver(api, "1-1-validation-red", red(1, green=""))
    deliver(api, "2-1-validation-red", red(2, green=""))
    [first] = tasks(api)
    assert comments(api, first["id"]) == [f"Failed again: {RUNS}2/attempts/1"]
    close(api, first["id"])
    deliver(api, "3-1-validation-red", red(3, green=""))  # nothing ties it to the ended task's break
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
    deliver(api, "1-1-validation-red", red(1, green=""))  # v0.6.254, no alarm yet and no green run found
    deliver(api, "2-1-validation-red", red(2, version="v0.6.255", alarm="5115", green=""))
    deliver(api, "3-1-validation-red", red(3, alarm="5115", green=""))  # v0.6.254, but alarm 5115 is the second's
    first, second = tasks(api)
    assert comments(api, first["id"]) == []
    assert comments(api, second["id"]) == [f"Failed again: {RUNS}3/attempts/1"]


def test_a_replay_after_the_task_ends_files_nothing_but_a_new_failure_does(api):
    automation(api)
    deliver(api, "1-1-validation-red", red(1, alarm="5115"))
    [first] = tasks(api)
    close(api, first["id"])
    deliver(api, "1-1-validation-red:replay:1", red(1, alarm="5115"))  # the same failure, re-run by a person
    assert [t["id"] for t in tasks(api)] == [first["id"]] and comments(api, first["id"]) == []
    deliver(api, "2-1-validation-red", red(2, alarm="5130", green=RUNS + "200"))  # after recovery: a new break
    assert [t["status"] for t in tasks(api)] == ["closed", "open"]


def test_a_call_an_org_rule_warns_on_files_its_own_task_with_the_warning(api):
    """The warning goes on the body (automations._warned_args), which a reuse comment would not carry."""
    from backend import automations as AU

    args = {"title": "T", "body": "B", "owner": "ops", "reuse": STEP["args"]["reuse"]}
    warned = AU._warned_args(None, None, {"warn": "Warning: careful."}, "create_task", args, "body", {})
    assert "reuse" not in warned and warned["body"] == "Warning: careful.\n\nB"
    assert AU._warned_args(None, None, {}, "create_task", args, "body", {}) == args  # no warning: reuse stays
