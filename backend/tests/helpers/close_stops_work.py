"""A bot's turn on a task a person asked for, and who may close that task."""

from backend.tests.helpers.api import assign, claim, post, ready, runner


def task_turn(api, title="Count the words"):
    machine = runner(api)
    assign(api, machine, "ops")
    ready(api, machine, ["ops"])
    task = post(api, "tasks", {"owner": "ops", "title": title, "body": "Count them."})
    attempt = claim(api, machine)
    with api.app.state.store.read() as c:
        conversation = c.execute("SELECT id FROM conversations WHERE task_id=?", (task["id"],)).fetchone()[0]
    return machine, task, attempt, conversation


def requester(api, task_id):
    # Only the requester may close a task a person asked for, so the tests close it as its requester.
    with api.app.state.store.read() as c:
        return c.execute("SELECT requester_id FROM tasks WHERE id=?", (task_id,)).fetchone()[0]
