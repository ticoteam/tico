"""A create_task step with `reuse` keeps one open task per break (backend/automation_actions.py `_create_task`): a later
call for the same break adds one comment to the open task instead of filing another. The Release Owner's CI hand-off
(scripts/ci/tell_release_owner.sh) is the case: one break of main filed 21 validation-red tasks before this."""

from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import subprocess
import threading

import pytest

from backend import automations
from backend import hubdb as H
from backend.tests.helpers import engine as X
from backend.tests.helpers.api import post
from backend.tests.helpers.triggers import hook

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
                "green:{{webhook.data.green}}",
                "alarm:{{webhook.data.alarm}}",
                "release:{{webhook.data.release}}",
            ],
            "through": ["green", "alarm"],
            "since": "{{webhook.data.green_at}}",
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


GREEN, GREEN_AT = RUNS + "100", "2000-01-01T00:00:00Z"  # the last green validation before the break, and its end


def red(run, version="v0.6.254", alarm="", kind="validation-red", green=GREEN, green_at=None):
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
        "green_at": (green_at if green_at is not None else GREEN_AT if green else "")
        if kind == "validation-red"
        else "",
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
    deliver(api, "1-1-validation-red", red(1, alarm="5115", green=""))  # no green run read: the alarm decides
    deliver(api, "2-1-validation-red", red(2, alarm="5200", green=""))
    deliver(api, "3-1-validation-red", red(3, version="v0.6.255", green=""))  # no alarm or green run: the version
    deliver(api, "4-1-validation-red", red(4, alarm="5200", green=""))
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
    after, ended = RUNS + "200", H.now()  # main went green on run 200, then broke again before the release shipped
    deliver(api, "2-1-validation-red", red(2, green=after, green_at=ended))
    deliver(api, "3-1-validation-red", red(3, alarm="5130", green=after, green_at=ended))
    first, second = tasks(api)
    assert [first["status"], second["status"]] == ["closed", "open"]
    assert comments(api, first["id"]) == []
    assert comments(api, second["id"]) == [f"Failed again: {RUNS}3/attempts/1"]


def test_a_new_break_never_joins_the_last_breaks_task_left_open_at_the_same_version(api):
    """Before the green run was named, the release alone joined a new break to an open task of the last one."""
    automation(api)
    deliver(api, "1-1-validation-red", red(1))
    deliver(api, "2-1-validation-red", red(2, green=RUNS + "200", green_at=H.now()))  # recovered; the task stayed open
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


@pytest.mark.parametrize("closed_by_a_person", [False, True])
def test_a_stale_alarm_never_joins_a_new_break_to_the_last_breaks_task(api, closed_by_a_person):
    """Reviewer 2: main-red.yml closes the alarm in its own job, so the first red run after recovery can still read the
    last break's alarm open. Its newer green run, and the time that run ended, keep it apart; and once a newer task
    names that green run, a later failure whose green run could not be read does not reach the old task either."""
    automation(api)
    deliver(api, "1-1-validation-red", red(1, alarm="5721"))
    [last] = tasks(api)
    if closed_by_a_person:
        with api.app.state.store.transaction() as c:
            H.task_close(c, "human:ana", last["id"], "Known.", H.task(c, last["id"])["version"])
    deliver(api, "2-1-validation-red", red(2, alarm="5721", green=RUNS + "200", green_at=H.now()))
    old, new = tasks(api)
    assert new["status"] == "open" and comments(api, last["id"]) == []
    deliver(api, "3-1-validation-red", red(3, alarm="5721", green=""))  # no green run read: the alarm decides
    assert comments(api, old["id"]) == [] and comments(api, new["id"]) == [f"Failed again: {RUNS}3/attempts/1"]


def test_a_late_failure_of_the_last_break_stays_on_its_task_and_never_splits_the_new_one(api):
    """CodeRabbit: an older break's failure delivered after the new break's task exists (a re-run of an old failed run,
    a delayed delivery) named a green run no open task held, so it filed a task, and that task's older green run then
    ended the new break's task by filing order: the next failure filed a third. Its own green run names its break."""
    automation(api)
    deliver(api, "1-1-validation-red", red(1, alarm="5721"))
    [last] = tasks(api)
    close(api, last["id"])
    after, ended = RUNS + "200", H.now()
    deliver(api, "2-1-validation-red", red(2, green=after, green_at=ended))
    deliver(api, "9-1-validation-red", red(9, alarm="5721"))  # the last break's, late
    deliver(api, "3-1-validation-red", red(3, alarm="5730", green=after, green_at=ended))
    old, new = tasks(api)
    assert old["status"] == "closed" and reopened(api, old["id"]) == 0  # main recovered since: a link, not a reopen
    assert comments(api, old["id"]) == [f"Failed again: {RUNS}9/attempts/1"]
    assert new["status"] == "open" and comments(api, new["id"]) == [f"Failed again: {RUNS}3/attempts/1"]


def test_a_task_filed_before_the_last_green_run_ended_never_takes_a_later_failure(api):
    """A task whose green run could not be read holds only the release, and its owner left it open. Main recovered;
    the next break at the same version names when its green run ended, after that task was filed."""
    automation(api)
    deliver(api, "1-1-validation-red", red(1, green=""))
    deliver(api, "2-1-validation-red", red(2, green=RUNS + "200", green_at=H.now()))
    old, new = tasks(api)
    assert old["status"] == "open" and comments(api, old["id"]) == [] and comments(api, new["id"]) == []


def test_a_first_failure_without_its_green_run_is_still_the_breaks_task_after_an_early_close(api):
    """Reviewer 2: the first failure's green lookup failed and it had no alarm yet, so its task holds only the release.
    The next failure names the green run and when it ended; the task was filed after that, so it is this break's."""
    automation(api)
    deliver(api, "1-1-validation-red", red(1, green=""))
    [first] = tasks(api)
    close(api, first["id"], "Handed the fix to Engineering.")
    deliver(api, "2-1-validation-red", red(2, alarm="5721"))
    assert [(t["id"], t["status"]) for t in tasks(api)] == [(first["id"], "open")]
    assert comments(api, first["id"]) == [f"Failed again: {RUNS}2/attempts/1"]


def test_a_reopen_tico_refuses_still_leaves_the_run_link_on_the_task(api):
    """CodeRabbit: a move can be refused for a reason checked nowhere before it. Here the task went private and its
    stage now asks a person who cannot read it, so the engine refuses the reopen (task_engine.shut_out); the run link
    must still land, and the refused move must leave nothing behind."""
    automation(api)
    deliver(api, "1-1-validation-red", red(1))
    [first] = tasks(api)
    close(api, first["id"])
    with api.app.state.store.transaction() as c:
        stage = c.execute(
            "SELECT v.stage_id FROM visits v JOIN stages s ON s.id=v.stage_id WHERE v.task_id=? AND s.kind='work' "
            "ORDER BY v.rowid DESC LIMIT 1",
            (first["id"],),
        ).fetchone()[0]
        X.requirement(c, stage, "ok", person="human:cara")
        c.execute("UPDATE tasks SET private=1 WHERE id=?", (first["id"],))
        before = c.execute("SELECT count(*) FROM refusals").fetchone()[0]
        assert not H.task_private_readable(c, "human:cara", H.task(c, first["id"]))
    deliver(api, "2-1-validation-red", red(2, alarm="5721"))
    [only] = tasks(api)
    assert only["status"] == "closed" and comments(api, first["id"]) == [f"Failed again: {RUNS}2/attempts/1"]
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM refusals").fetchone()[0] == before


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


def test_an_open_task_filed_before_reuse_and_before_the_last_green_run_is_not_the_new_breaks(api):
    """CodeRabbit: the title fallback also keeps to `since`, so a legacy task left open is not joined after recovery."""
    with api.app.state.store.transaction() as c:
        H.task_create(
            c, "human:ana", "validation-red: Validate " + "0" * 40 + " as v0.6.254 from v0.6.253", "1", "bot:ops"
        )
    automation(api)
    deliver(api, "2-1-validation-red", red(2, green=RUNS + "200", green_at=H.now()))
    legacy, new = tasks(api)
    assert comments(api, legacy["id"]) == [] and comments(api, new["id"]) == []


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


class FakeGitHub:
    """GitHub's API as the hand-off script reads it (the open main-red issues, this run, the workflow's green runs), and
    Tico's hook address, which keeps each call the script makes so the test can hand it to Tico as it was sent."""

    def __init__(self):
        self.issues, self.greens, self.sent, self.runs_fail = [], [], [], False
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if "/issues?" in self.path:
                    return self.answer(fake.issues)
                if fake.runs_fail:
                    return self.answer({}, 503)
                if "/actions/runs/" in self.path:
                    run_id = int(self.path.rsplit("/", 1)[1])
                    return self.answer({"id": run_id, "workflow_id": 7, "created_at": "2999-01-01T00:00:00Z"})
                return self.answer({"workflow_runs": fake.greens})

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                fake.sent.append(({k: v for k, v in self.headers.items()}, body))
                self.answer({})

            def answer(self, data, status=200):
                raw = json.dumps(data).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *args):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def green(self, run, ended):
        self.greens.insert(0, {"id": run, "created_at": ended, "updated_at": ended, "html_url": f"{RUNS}{run}"})

    def hand_off(self, run, version="v0.6.426"):
        """Run scripts/ci/tell_release_owner.sh as ci.yml's main-red job does, and return what it posted."""
        port = self.server.server_port
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("GITHUB_", "GH_", "TICO_RELEASE_OWNER", "OPS_ISSUES_"))
        }
        env.update(
            TICO_RELEASE_OWNER_HOOK=f"http://127.0.0.1:{port}/hook",
            TICO_RELEASE_OWNER_HOOK_SECRET=SECRET,
            GITHUB_API_URL=f"http://127.0.0.1:{port}",
            GITHUB_SERVER_URL="https://github.com",
            GITHUB_REPOSITORY="ticoteam/tico",
            GITHUB_REF="refs/heads/main",
            GITHUB_RUN_ID=str(run),
            GITHUB_RUN_ATTEMPT="1",
        )
        title = f"Validate {run:0>40} as {version} from v0.6.425"
        done = subprocess.run(
            ["bash", str(ROOT / "scripts/ci/tell_release_owner.sh"), "validation-red", title],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert done.returncode == 0 and "not told" not in done.stdout, done.stdout + done.stderr
        return self.sent[-1]


SECRET = "release-hook-secret-0123456789"
ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.slow  # a real HTTP server and the hand-off script in a subprocess
def test_the_signed_hand_off_keeps_one_task_through_an_early_close_and_files_anew_after_recovery(api):
    """The normal hand-off, end to end: the CI script reads the fake GitHub and posts a signed call; Tico's webhook
    checks it and runs the Release Owner's step. Nov 30's sequence, with the first green lookup failing, then a
    recovery whose alarm main-red.yml has not closed yet."""
    trigger = post(api, "triggers", {"name": "Release CI"})["trigger"]
    post(api, f"triggers/{trigger['id']}/signing", {"preset": "hmac", "secret": SECRET})
    STEP_ON = {"type": "webhook", "id": trigger["id"]}
    post(api, "automations", {"name": "Release path", "owner": "person:ana", "trigger": STEP_ON, "steps": [STEP]})
    github = FakeGitHub()

    def hand_off(run):
        headers, body = github.hand_off(run)
        answer = hook(api, trigger["url"], body, headers)
        assert answer.status_code in (200, 202), answer.text
        api.app.state.store.automations.drain()
        return headers, body

    try:
        github.green(100, "2000-01-01T00:00:00Z")
        github.runs_fail = True  # the first run's green lookup fails, and the alarm does not exist yet
        hand_off(1)
        [first] = tasks(api)
        close(api, first["id"], "Handed the fix to Engineering.")
        github.runs_fail = False
        github.issues = [{"number": 5721, "created_at": "2000-01-01T01:00:00Z"}]  # main-red.yml opened the alarm
        resent = hand_off(2)
        close(api, first["id"], "Closed again before main recovered.")
        hand_off(3)
        assert hook(api, trigger["url"], resent[1], resent[0]).json().get("duplicate") is True  # CI's retry
        assert [(t["id"], t["status"]) for t in tasks(api)] == [(first["id"], "open")]
        assert comments(api, first["id"]) == [f"Failed again: {RUNS}2/attempts/1", f"Failed again: {RUNS}3/attempts/1"]

        github.green(200, H.now())  # main recovered; its alarm is still open
        _, body = hand_off(4)
        assert json.loads(body)["alarm"] == ""  # the open alarm is older than the green run: the last break's
        hand_off(5)
        old, new = tasks(api)
        assert old["id"] == first["id"] and comments(api, old["id"])[-1].endswith("3/attempts/1")
        assert comments(api, new["id"]) == [f"Failed again: {RUNS}5/attempts/1"]
    finally:
        github.server.shutdown()
