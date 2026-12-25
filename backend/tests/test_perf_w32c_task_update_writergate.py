"""One task edit reads the task's tags once inside the write lock, for the task it answers with, and a private task's
visibility is written only when it changes. What an edit, a move, a model choice, a delete and a rule's Send anyway do
stays the same."""

import contextlib
import sys
from pathlib import Path

import pytest

from backend.store import H
from backend.tests.helpers.api import get, post
from backend.tests.helpers.org_rule_check import color_rule, ruled  # noqa: F401  (ruled is a fixture)
from backend.tests.helpers.statement_scope import belongs, measuring
from backend.tests.helpers.task_models import ops_on_sonnet

TAG_READ = H.TASK_TAGS_SQL.partition("%s")[0]
MADE_PRIVATE = "UPDATE tasks SET visibility='private' WHERE"
READ_THROUGH = {"hydrate_task_tags", "task"}  # H.task and auth.task: who called them is what a test names
READ_FILES = {Path(__file__).name, "read_cache.py", "store.py"}


def reader():
    """The function that asked for the statement running now, past the shared read helpers."""
    frame = sys._getframe(1)
    while frame.f_code.co_name in READ_THROUGH or Path(frame.f_code.co_filename).name in READ_FILES:
        frame = frame.f_back
    return frame.f_code.co_name


@pytest.fixture
def locked(api, monkeypatch):
    """Run a request; answer its result, who read tags under the write lock, and whether visibility was made private."""
    store, original = api.app.state.store, api.app.state.store.transaction
    seen, tags, hidden = [], [], []

    def record(sql):
        if belongs(seen) and sql.startswith(TAG_READ):
            tags.append(reader())
        elif belongs(seen) and sql.startswith(MADE_PRIVATE):
            hidden.append(sql)

    @contextlib.contextmanager
    def transaction(*args, **kwargs):
        with original(*args, **kwargs) as c:
            c.set_trace_callback(record)
            try:
                yield c
            finally:
                c.set_trace_callback(None)

    monkeypatch.setattr(store, "transaction", transaction)

    def run(path, body, token="ana-test", expected=200):
        tags.clear()
        hidden.clear()
        with measuring(seen):
            answer = post(api, path, body, token, expected=expected)
        return answer, list(tags), bool(hidden)  # sqlite traces a write once more per trigger it fires

    return run


def filed(api, title="Write the launch note", owner="ben", **more):
    return post(api, "tasks", {"owner": owner, "title": title, "body": "Two lines.", "labels": ["launch"], **more})


def stored(api, task_id):
    with api.app.state.store.read() as c:
        return H.task(c, task_id)


@pytest.mark.parametrize(
    ("change", "column"),
    [({"title": "Ship it"}, "title"), ({"note": "Soon"}, "note"), ({"due": "2030-01-07T10:00:00Z"}, "due_at")],
)
def test_a_field_edit_reads_the_tags_once_for_its_answer(api, locked, change, column):
    task = filed(api)
    answer, tags, _ = locked(f"tasks/{task['id']}", {"version": task["version"], **change})
    assert tags == ["task_update"]
    row = stored(api, task["id"])
    assert row[column] == next(iter(change.values())) and row["version"] == task["version"] + 1
    assert answer["labels"] == H.task_labels(row) == [tag["key"] for tag in answer["tags"]] == ["launch"]
    assert {k: answer[k] for k in ("title", "note", "due_at", "version")} == {
        k: row[k] for k in ("title", "note", "due_at", "version")
    }


def test_a_private_task_is_not_made_private_again_by_an_edit(api, locked):
    task = filed(api, owner="ops", private=True)
    answer, tags, hidden = locked(f"tasks/{task['id']}", {"version": task["version"], "title": "Salary bands"})
    assert (tags, hidden) == (["task_update"], False)
    assert (answer["title"], answer["private"], answer["visibility"]) == ("Salary bands", True, "private")
    assert answer["labels"] == ["launch"]


def test_making_a_public_task_private_takes_its_public_page_away(api, locked):
    task = filed(api, visibility="public", public_title="Better search")
    assert task["visibility"] == "public"
    # The public text is still saved, checked against the task as it is now: private.
    answer, _, hidden = locked(f"tasks/{task['id']}", {"private": True, "public_title": "Faster search"})
    assert hidden
    assert (answer["private"], answer["visibility"], answer["public_title"]) == (True, "private", "Faster search")
    refused, _, _ = locked(f"tasks/{task['id']}", {"visibility": "public"}, expected=422)
    assert refused["error"]["code"] == "private" and stored(api, task["id"])["visibility"] == "private"


def test_public_text_and_size_are_saved_with_a_field_edit(api, locked):
    task = filed(api)
    change = {"title": "Search", "visibility": "public", "public_title": "Better search", "size": 3}
    answer, tags, hidden = locked(f"tasks/{task['id']}", change)
    assert (tags, hidden) == (["task_update"], False)
    assert {k: answer[k] for k in change} == change and answer["version"] == task["version"] + 1


def test_label_edits_start_from_the_labels_the_task_has(api):
    path = f"tasks/{filed(api)['id']}"
    assert post(api, path, {"labels_add": ["copy"]})["labels"] == ["launch", "copy"]
    assert post(api, path, {"labels_remove": ["launch"]})["labels"] == ["copy"]
    version = get(api, path)["task"]["version"]
    assert post(api, path, {"version": version, "labels": ["press"]})["labels"] == ["press"]


def test_moves_said_as_fields_still_move_the_task_and_answer_its_tags(api):
    task = filed(api, owner="ops")
    with api.app.state.store.transaction() as c:

        def update(actor="human:ana", **fields):
            row = H.task_update(c, actor, task["id"], **fields)
            assert H.task_labels(row) == ["launch"]
            return row

        assert update(title="Ship it", owner="ben")["owner_id"] == "human:ben"
        assert update(owner="ops", note="Back to you")["owner_id"] == "bot:ops"
        assert update(status="done", note="Shipped")["status"] == "done"
        reopened = update(status="open", note="Not yet")
        assert reopened["status"] == "open"
        with pytest.raises(H.Refused) as stale:
            update(title="Too late", seen_version=reopened["version"] - 1)
        assert stale.value.rule == "task_changed"
        with pytest.raises(H.Refused) as unseen:
            update("bot:ops", status="done")
        assert unseen.value.rule == "task_changed"
        assert update(status="closed", note="Not needed")["status"] == "closed"


def test_choosing_a_tasks_model_checks_who_may_read_it_without_its_tags(api, locked):
    ops_on_sonnet(api)
    task = filed(api, owner="ops")
    haiku = {"model": "claude-haiku-5-5", "effort": "low", "harness": "claude"}
    answer, tags, _ = locked(f"tasks/{task['id']}/model", haiku)
    assert answer["run_model"]["model"] == "claude-haiku-5-5" and "work" not in tags


def test_deleting_a_task_checks_who_may_without_its_tags(api, locked):
    task = filed(api)
    refused, tags, _ = locked(f"tasks/{task['id']}/delete", {}, "cara-test", expected=403)
    assert (refused["error"]["code"], tags) == ("forbidden", [])
    answer, tags, _ = locked(f"tasks/{task['id']}/delete", {})
    assert answer["deleted"] == task["id"] and "work" not in tags
    assert stored(api, task["id"]) is None


def test_send_anyway_makes_the_held_edit_at_the_tasks_version(ruled, locked):  # noqa: F811
    api, _ = ruled
    color_rule(api, if_broken="escalate", reviewer="ben")
    task = filed(api, owner="ops")
    title = "Note: our favorite color is red."
    held = post(api, f"tasks/{task['id']}", {"version": task["version"], "title": title}, "ops-test")["held"]
    assert stored(api, task["id"])["title"] == task["title"]
    nonce = get(api, f"rule-holds/{held['id']}", "ben-test")["nonce"]
    sent, tags, _ = locked(f"rule-holds/{held['id']}/send", {"nonce": nonce}, "ben-test")
    assert sent["hold"]["state"] == "sent" and not {"rule_replay_update", "task_update_one"} & set(tags)
    row = stored(api, task["id"])
    assert (row["title"], H.task_labels(row)) == (title, ["launch"])
