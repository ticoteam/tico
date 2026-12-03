"""FV-17 bug 1: a file kept on a private task stays on that task. Its scope, not only its task column, says so: an edit
keeps it there, it does not become bot-wide, and it is not an entity's shared memory page."""

from backend import task_privacy
from backend.entities import store as ES
from backend.tests.helpers.api import assign, claim, headers, post, ready, runner
from backend.tests.helpers.company import bot

BEN = "ben-test"  # a bot administrator, party to the private task


def private_task(api, title="Private plan"):
    return post(api, "tasks", {"owner": "ops", "title": title, "body": "Work", "private": True}, "ben-test")["id"]


def public_task(api):
    return post(api, "tasks", {"owner": "ops", "title": "Open plan", "body": "Work"}, "ben-test")["id"]


def publish(api, token, task, name="plan.html"):
    r = api.post("/api/v2/pages", json={"name": name, "text": "<p>Plan</p>", "task": task}, headers=headers(token))
    assert r.status_code == 200, r.text
    return r.json()["page"]["file_id"]


def edit(api, fid, body):
    return api.patch(f"/api/v2/files/{fid}", json=body, headers=headers(BEN))


def stored(api, fid):
    with api.app.state.store.read() as c:
        return dict(c.execute("SELECT task_id, scope FROM bot_files WHERE id=?", (fid,)).fetchone())


def test_a_file_scoped_to_a_private_task_keeps_its_task_and_scope_on_edit(api):
    ops = bot(api, "ops")
    task, other = private_task(api), public_task(api)
    fid = publish(api, ops, task)
    for body in ({"task": ""}, {"task": other}, {"promote": True}, {"task": "", "promote": True}):
        refused = edit(api, fid, body)
        assert refused.status_code == 403 and refused.json()["error"]["code"] == "privacy", (body, refused.text)
    assert stored(api, fid) == {"task_id": task, "scope": "task:" + task}
    assert edit(api, fid, {"title": "Renamed plan"}).status_code == 200  # other edits still work


def test_a_file_whose_scope_names_a_private_task_stays_there_even_without_its_task_column(api):
    ops = bot(api, "ops")
    task = private_task(api)
    fid = publish(api, ops, task)
    with api.app.state.store.transaction() as c:  # a row written before the task column was kept with the scope
        c.execute("UPDATE bot_files SET task_id=NULL WHERE id=?", (fid,))
    refused = edit(api, fid, {"promote": True})
    assert refused.status_code == 403 and refused.json()["error"]["code"] == "privacy", refused.text
    assert stored(api, fid)["scope"] == "task:" + task
    with api.app.state.store.transaction() as c:
        acme = ES.upsert(c, "human:ana", "organization", match={"domain": "acme.example"}, name="Acme")["id"]
    linked = api.post(
        f"/api/v2/pages/{fid}/links", json={"target": f"entity:{acme}", "role": "memory"}, headers=headers(BEN)
    )
    assert linked.status_code == 422 and "company-wide" in linked.text, linked.text


def test_a_file_moving_to_a_private_task_is_not_made_bot_wide_in_the_same_edit(api):
    ops = bot(api, "ops")
    task, other = private_task(api), public_task(api)
    fid = publish(api, ops, other)
    refused = edit(api, fid, {"task": task, "promote": True})
    assert refused.status_code == 403 and refused.json()["error"]["code"] == "privacy", refused.text
    assert stored(api, fid) == {"task_id": other, "scope": "task:" + other}


def test_a_file_written_in_a_private_task_run_is_not_made_bot_wide(api):
    bot(api, "ops")
    machine = runner(api)
    assign(api, machine, "ops")
    ready(api, machine, ["ops"])
    task = private_task(api)
    other = public_task(api)
    attempt = claim(api, machine, "ops")
    with api.app.state.store.read() as c:
        assert task in task_privacy.attempt_tasks(c, attempt["id"])
    fid = publish(api, attempt["token"], other)  # kept on the open task, written by the private task's run
    with api.app.state.store.read() as c:
        assert c.execute("SELECT attempt_id FROM bot_file_versions WHERE file_id=?", (fid,)).fetchone()[0]
    refused = edit(api, fid, {"promote": True})
    assert refused.status_code == 403 and refused.json()["error"]["code"] == "privacy", refused.text
    assert stored(api, fid)["scope"] == "task:" + other
    with api.app.state.store.transaction() as c:
        acme = ES.upsert(c, "human:ana", "organization", match={"domain": "acme.example"}, name="Acme")["id"]
    linked = api.post(
        f"/api/v2/pages/{fid}/links", json={"target": f"entity:{acme}", "role": "memory"}, headers=headers(BEN)
    )
    assert linked.status_code == 422 and "company-wide" in linked.text, linked.text


def test_a_file_on_an_open_task_is_still_made_bot_wide(api):
    ops = bot(api, "ops")
    fid = publish(api, ops, public_task(api))
    promoted = edit(api, fid, {"promote": True})
    assert promoted.status_code == 200, promoted.text
    assert stored(api, fid)["scope"] == "bot"
