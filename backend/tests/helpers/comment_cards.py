"""A person's comment on a bot's task, starting that bot's next run (backend/tests/test_comment_cards.py)."""

import json

from backend.store import H, encode
from backend.tests.helpers.api import as_member, assign, claim, post, ready
from backend.tests.helpers.member_bots import finish

TURN = {"X-Tico-On-Behalf-Of": "turn"}


def commented(api, machine, text="close this", requester="cara-test", commenter=None, title="Tidy mail"):
    """`requester` files a task for Ops; Ops' first run ends; `commenter` comments on the task to Ops, which starts
    Ops' next run: that attempt is returned with the task."""
    assign(api, machine, "ops")
    ready(api, machine, ["botops", "ops"])
    task = post(api, "tasks", {"owner": "ops", "title": title, "body": "Docs only: " + title}, requester)
    finish(api, machine, claim(api, machine, "ops"))
    post(api, f"tasks/{task['id']}/comments", {"text": text, "to": "bot:ops"}, token=commenter or requester)
    return task, claim(api, machine, "ops")


def task(api, task_id):
    with api.app.state.store.read() as c:
        return H.task(c, task_id)


def demoted(api, machine, **kw):
    """Ben, an admin, comments; then he is a plain member again, who is not on the task: his comment still started
    the run, but he could no longer do what it asks (task_calls.can_work)."""
    task, attempt = commented(api, machine, commenter="ben-test", **kw)
    as_member(api, "ben@acme.example")
    return task, attempt


def roster(api, hide=()):
    """Mark the people in `hide` as having left."""
    with api.app.state.store.transaction() as c:
        found = c.execute("SELECT value FROM registry_metadata WHERE key='people'").fetchone()
        people = json.loads(found[0])["people"] if found else []
        for p in people:
            if p["id"] in hide:
                p["hidden"] = True
        for pid in hide:
            if not any(p["id"] == pid for p in people):
                people.append({"id": pid, "hidden": True})
        c.execute(
            "INSERT OR REPLACE INTO registry_metadata(key,value) VALUES('people',?)", (encode({"people": people}),)
        )
