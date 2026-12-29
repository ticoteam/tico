"""What a watcher's report does on the server: one task per key, a wake for a new message, only from the host."""

from backend.tests.helpers.api import post, runner
from backend.tests.helpers.watchers import hosted, report, task, tasks, wakes


def test_a_task_is_opened_once_per_key_and_a_message_wakes_the_bot_once_per_ref(api):
    r = hosted(api)
    first = report(api, r, task("hq:TK-1"))
    assert len(first["tasks"]) == 1
    (only,) = tasks(api)
    assert (
        only["title"] == "Support: the board is empty"
        and only["body"].startswith("Ticket text")
        and first["tasks"]["hq:TK-1"] == only["id"]
    )
    assert wakes(api) >= 1
    report(api, r, task("hq:TK-1"))  # the same key again: nothing new
    assert len(tasks(api)) == 1
    comment = {"op": "comment", "key": "hq:TK-1", "ref": "msg:2", "text": "It still fails after the restart."}
    report(api, r, comment)
    report(api, r, comment)  # a retry of the same report adds nothing
    # One run: the bot's wake still queued carries the message (task_wakes.add folds it in).
    assert len(tasks(api)) == 1 and wakes(api) == 1
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM messages WHERE body LIKE '%It still fails%'").fetchone()[0] == 1
        assert c.execute(
            "SELECT count(*) FROM jobs j JOIN messages m ON m.id=j.message_id "
            "WHERE j.state='queued' AND m.body LIKE '%It still fails%'"
        ).fetchone()[0]
    # Hostile text is stored as text, and a protected path is redacted without losing the event.
    body = "<script>alert(1)</script> read secrets/prod.env and emp-agent-ops/AGENTS.md"
    report(api, r, task("hq:TK-9", title="Support: <b>hi</b>", body=body))
    hostile = tasks(api)[-1]
    assert "<script>alert(1)</script>" in hostile["body"] and "secrets/prod.env" not in hostile["body"]


def test_only_the_computer_that_hosts_the_bot_may_report_for_it(api):
    mine, other = hosted(api), runner(api, label="Other Mac")
    report(api, other, task("hq:TK-1"), expected=403)
    report(api, mine, task("hq:TK-1"), bot="cpo", expected=403)  # not assigned anywhere
    assert tasks(api) == []
    post(
        api,
        "runners/watchers",
        {
            "bot": "ops",
            "name": "x",
            "started": "s",
            "finished": "f",
            "exit": 0,
            "every": 300,
            "events": [{"op": "shout", "key": "k"}],
        },
        token=mine["token"],
        expected=422,
    )
