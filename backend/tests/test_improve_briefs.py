"""Improve's pool and briefs (backend/improve.py, docs/improve.md): the daily tasks see the pool, the weekly editor task
turns it into at most three briefs, each a bound OK asked of one person; approving makes each item as them, a send back
is revised or declined, and an unanswered brief expires.

The org (backend/tests/helpers/org_rules.py): Ana owns the company, Ben is an admin, Cara a plain member, Ops a bot."""

import json

from backend import improve, task_wakes
from backend.auth import Identity
from backend.store import H
from backend.tests.helpers import engine as X
from backend.tests.helpers.api import get, give_ok, headers, post, send_back
from backend.tests.helpers.improve import LOOP, consider, decide, propose, run_step, scope_task, setup, task


def pool(api, items):
    """The company's daily task, and the Loop Agent's proposals into the pool from it. `items` may be made from the
    shared task's id, for sources."""
    setup(api)
    shared = task(api, "Company follow-up")
    run_step(api)
    items = items(shared) if callable(items) else items
    made = propose(api, scope_task(api, "company"), items)
    assert [m["status"] for m in made] == ["proposed"] * len(items), made
    return [m["id"] for m in made]


def editor_task(api):
    out = run_step(api)
    assert out["details"]["editor"], out
    return out["details"]["editor"]


def brief(title, *ids):
    return {"title": title, "problem": f"{title} keeps happening.", "proposal": "Make these changes.", "item_ids": ids}


def answer(api, task_id, briefs=(), drop=(), token=LOOP, expected=200):
    body = {"task_id": task_id, "briefs": list(briefs), "drop": list(drop)}
    return post(api, "improve/briefs", body, token=token, expected=expected)


def refused(api, made, token):
    """An OK by someone the brief was not asked of: refused, whether or not they may even see it."""
    path = f"/api/v2/tasks/{made['task_id']}/asks/{made['requirement_id']}/ok"
    r = api.post(path, json={"shown_hash": "0" * 64}, headers=headers(token))
    return r.status_code in (403, 404)


def row(api, brief_id):
    with api.app.state.store.read() as c:
        return improve._brief_row(c.execute("SELECT * FROM improve_briefs WHERE id=?", (brief_id,)).fetchone())


def statuses(api):
    with api.app.state.store.read() as c:
        return dict(c.execute("SELECT id, status FROM improve_items").fetchall())


def task_status(api, task_id):
    with api.app.state.store.read() as c:
        return H.task(c, task_id)["status"]


def test_the_daily_task_lists_the_pool_and_a_rule_waits_off_rules(api):
    ids = pool(api, [{"object": "org_rule", "op": "add", "title": "Cite numbers", "change": {"text": "Cite them."}}])
    with api.app.state.store.read() as c:
        text = improve.instructions(c, ("pipeline", "sales", "Sales"), H.shift(H.now(), days=-1), 0)
        assert "- Cite numbers" in text.split("UNTRUSTED DIGEST START")[0]
        assert c.execute("SELECT COUNT(*) FROM org_rules WHERE text='Cite them.'").fetchone()[0] == 0
    assert statuses(api) == {ids[0]: "pending"}


def test_the_editor_task_is_weekly_and_its_answer_is_checked(api, monkeypatch):
    a, b, c_, d = pool(
        api, lambda t: [consider("Hire a closer", [t]), consider("Hire a packer", [t]), consider("Old"), consider("D")]
    )
    editor = editor_task(api)
    assert run_step(api)["details"]["editor"] is None  # one a week, and this one is still open
    with api.app.state.store.read() as c:
        text = task_wakes.instructions(c, editor) or ""
    assert a in text and "UNTRUSTED DIGEST START" in text and "3 briefs" in text and "(open)" in text
    with api.app.state.store.read() as c:
        assert H.task(c, editor)["private"]  # it may carry send-back notes and items about restricted bots

    answer(api, editor, [brief("Hiring", a)], token="ops-test", expected=403)
    answer(api, editor, [brief(str(n), a) for n in range(4)], expected=422)  # three at most
    answer(api, editor, [brief("Twice", a, a)], expected=422)
    answer(api, editor, [brief("Both", a)], [{"id": a, "reason": "dup"}], expected=422)
    answer(api, editor, [brief("Ghost", "imp_nothing")], expected=422)
    with api.app.state.store.read() as c:
        assert c.execute("SELECT COUNT(*) FROM improve_briefs").fetchone()[0] == 0  # a refusal writes nothing

    out = answer(api, editor, [brief("Hiring", a, b)], [{"id": c_, "reason": "Stale: the work is done."}])
    assert out["dropped"] == [c_] and len(out["briefs"]) == 1
    asked = row(api, out["briefs"][0]["id"])
    # Seen counts the shared tasks behind it: both items cite the one task.
    assert asked["status"] == "asked" and asked["asked_to"] == "human:ana" and asked["seen"] == 1
    assert statuses(api)[c_] == "dismissed"
    with api.app.state.store.read() as c:
        why = c.execute("SELECT detail FROM events WHERE action='improve.dismissed' AND target=?", (c_,)).fetchone()[0]
        assert "Stale" in why
        filed = H.task(c, asked["task_id"])
    assert filed["owner_id"] == "bot:loop-agent" and "Hiring" in filed["title"]

    answer(api, editor, [brief("Again", a)], expected=422)  # already in a waiting brief
    monkeypatch.setattr(improve, "MAX_BRIEFS", 1)
    answer(api, editor, [brief("More", d)], expected=422)

    graph = get(api, "improve")
    assert [x["id"] for x in graph["briefs"]] == [asked["id"]] and graph["ask_to"] == "human:ana"
    assert {i["id"]: i.get("brief_id") for i in graph["items"]}[a] == asked["id"]

    # A week on, with as many briefs waiting as may wait, no editor task is filed.
    with api.app.state.store.transaction() as c:
        H.task_close(c, "bot:loop-agent", editor, "Done", H.task(c, editor)["version"])
        at = improve._json({"task_id": editor, "at": H.shift(H.now(), days=-8)})
        c.execute("UPDATE registry_metadata SET value=? WHERE key=?", (at, improve.EDITOR_KEY))
    assert run_step(api)["details"]["editor"] is None
    monkeypatch.setattr(improve, "MAX_BRIEFS", 3)
    assert run_step(api)["details"]["editor"]


def test_approving_makes_each_item_as_the_approver_and_names_what_was_not_made(api):
    setup_items = [
        {"object": "org_rule", "op": "add", "title": "Cite numbers", "change": {"text": "Cite every number."}},
        {
            "object": "task",
            "op": "add",
            "title": "Clear old refunds",
            "change": {"title": "Clear refunds", "body": "Old ones."},
        },
        {
            "object": "doc",
            "op": "update",
            "title": "Refresh it",
            "target": "DOC",
            "change": {"body": "New." + "x" * 5000 + "Its end."},
        },
    ]
    setup(api)
    with api.app.state.store.transaction() as c:
        doc = api.app.state.docs.insert(c, "human:ana", "Handbook", "Old.")["id"]
    setup_items[2]["target"] = doc
    task(api, "Company follow-up")
    run_step(api)
    rule, chore, edit = (m["id"] for m in propose(api, scope_task(api, "company"), setup_items))
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE docs SET version=version+1 WHERE id=?", (doc,))  # someone edits it after the proposal
    made = answer(api, editor_task(api), [brief("Numbers", rule, chore, edit)])["briefs"][0]
    with api.app.state.store.read() as c:
        # The OK binds what each item writes, not its summary alone; the task's opening shows it too.
        bound = c.execute("SELECT content FROM ok_grants WHERE requirement_id=?", (made["requirement_id"],)).fetchone()
        opening = c.execute(
            "SELECT body FROM messages WHERE json_extract(refs, '$.task')=? ORDER BY created_at, rowid",
            (made["task_id"],),
        ).fetchone()[0]
    for written in ("Cite every number.", "Old ones.", "New."):
        assert written in bound[0] and f"It writes: {written}" in opening
    assert "Its end." in bound[0] and "Its end." not in opening  # the OK holds all of a long text, the message a part
    # And what the proposal left to a default: who the rule is for and what breaking it does, who gets the task.
    rule_writes, task_writes = (x["writes"] for x in json.loads(bound[0])["changes"][:2])
    assert (rule_writes["who"], rule_writes["if_broken"]) == ({"everyone": True}, "warn")
    assert task_writes["owner"] == "bot:botops"

    # Nobody but Ana herself approves: not the Loop Agent, not her Assistant, not a decision on Improve by a bot.
    ids = api.app.state.auth.settings.test_identities
    ids["ana-assistant"] = Identity("human:ana", "owner", "ana@acme.example", via="assistant", confirmed=True)
    post(
        api,
        f"tasks/{made['task_id']}/asks/{made['requirement_id']}/answer",
        {"value": "ok"},
        token="ana-assistant",
        expected=403,
    )
    assert refused(api, made, "ben-test") and refused(api, made, LOOP)
    decide(api, rule, "accept", token=LOOP, expected=403)
    assert row(api, made["id"])["status"] == "asked"

    give_ok(api, made["requirement_id"])
    done = row(api, made["id"])
    assert done["status"] == "approved" and done["decided_by"] == "human:ana"
    # The doc that changed since is dismissed with why, so it never comes back every week.
    assert statuses(api) == {rule: "applied", chore: "applied", edit: "dismissed"}
    with api.app.state.store.read() as c:
        assert {r[0] for r in c.execute("SELECT decided_by FROM improve_items WHERE status='applied'")} == {"human:ana"}
        assert c.execute("SELECT status FROM org_rules WHERE text='Cite every number.'").fetchone()[0] == "active"
        filed = c.execute("SELECT owner_id, requester_id FROM tasks WHERE title='Clear refunds'").fetchone()
        note = c.execute("SELECT body FROM messages WHERE body LIKE 'Approved.%'").fetchone()
        assert H.task(c, made["task_id"])["status"] == "done"
    assert filed["owner_id"] == "bot:botops"
    assert note and "Not made" in note[0] and "Refresh" not in note[0] and "Handbook" in note[0]
    # Its target changed, so the same change may be proposed again against the doc as it is now; a made one may not.
    again = propose(api, scope_task(api, "company"), [setup_items[2], setup_items[0]])
    assert [o["status"] for o in again] == ["proposed", "skipped"], again


def test_a_brief_sent_back_is_revised_or_declined(api):
    a, b = pool(api, [consider("Hire a closer"), consider("Hire a packer")])
    first, second = answer(api, editor_task(api), [brief("Closing", a), brief("Packing", b)])["briefs"]

    send_back(api, first["requirement_id"], note="Say why it matters.")
    assert task_status(api, first["task_id"]) == "open"
    revised = answer(api, first["task_id"], [{**brief("Closing, revised", a), "problem": "Deals wait a week."}])
    again = revised["briefs"][0]
    assert again["id"] == first["id"] and again["task_id"] != first["task_id"]
    assert task_status(api, first["task_id"]) == "closed"
    assert row(api, first["id"])["problem"] == "Deals wait a week."
    answer(api, again["task_id"], [brief("Two", a), brief("Three", a)], expected=422)  # a revision is one brief

    send_back(api, second["requirement_id"], note="Not now.")
    post(api, "improve/briefs/decline", {"task_id": first["task_id"], "reason": "x"}, token=LOOP, expected=404)
    post(api, "improve/briefs/decline", {"task_id": second["task_id"], "reason": "x"}, token="ops-test", expected=403)
    out = post(api, "improve/briefs/decline", {"task_id": second["task_id"], "reason": "Not now, per Ana."}, token=LOOP)
    assert out["brief"]["status"] == "declined" and out["brief"]["notes"] == "Not now, per Ana."
    assert statuses(api)[b] == "dismissed" and statuses(api)[a] == "pending"
    assert task_status(api, second["task_id"]) == "closed"
    with api.app.state.store.read() as c:
        assert "Not now, per Ana." in improve.editor_text(c)  # the next editor task reads why
    # A send back's note stays with the OK's parties, owners and admins: a plain member sees how it ended, not why.
    notes = {
        t: {x["id"]: x["notes"] for x in get(api, "improve", token=t)["briefs"]} for t in ("ana-test", "cara-test")
    }
    assert notes["ana-test"][second["id"]] == "Not now, per Ana." and notes["cara-test"][second["id"]] is None


def test_a_brief_nobody_answers_expires(api):
    (a,) = pool(api, [consider("Hire a closer")])
    made = answer(api, editor_task(api), [brief("Closing", a)])["briefs"][0]
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE improve_briefs SET expires_at=? WHERE id=?", (H.shift(H.now(), minutes=-1), made["id"]))
    assert run_step(api)["details"]["expired"] == 1
    gone = row(api, made["id"])
    assert gone["status"] == "expired" and gone["decided_by"] == H.TICO_ACTOR
    assert statuses(api)[a] == "dismissed" and task_status(api, made["task_id"]) == "closed"
    give_ok(api, made["requirement_id"], expected=409)

    # A pool item no brief took in 30 days is dismissed, counted from the first editor task at the earliest.
    old = H.shift(H.now(), days=-(improve.POOL_DAYS + 1))
    item = propose(api, scope_task(api, "company"), [consider("Hire a packer")])[0]["id"]
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE improve_items SET created_at=? WHERE id=?", (old, item))
    assert run_step(api)["details"]["expired"] == 0  # the first editor task was today
    with api.app.state.store.transaction() as c:
        since = {**improve.editor(c), "since": old}
        c.execute("UPDATE registry_metadata SET value=? WHERE key=?", (improve._json(since), improve.EDITOR_KEY))
    assert run_step(api)["details"]["expired"] == 1 and statuses(api)[item] == "dismissed"
    # It missed the cut, not a person's no: it may come back with new evidence.
    assert propose(api, scope_task(api, "company"), [consider("Hire a packer")])[0]["status"] == "proposed"


def test_a_task_item_files_a_task_and_is_checked_when_proposed(api):
    setup(api)
    task(api, "Company follow-up")
    run_step(api)
    company = scope_task(api, "company")
    item = {"object": "task", "op": "add", "title": "Tidy the queue"}
    out = propose(
        api,
        company,
        [
            {**item, "change": {"title": "Tidy", "body": "Close dupes.", "pipeline": "sales", "owner": "bot:ops"}},
            {**item, "title": "No body", "change": {"title": "Tidy"}},
            {**item, "title": "Private", "change": {"title": "Tidy", "body": "x", "pipeline": "hr"}},
            {**item, "op": "update", "title": "Update", "change": {"title": "Tidy", "body": "x"}},
            {**item, "title": "Bad owner", "change": {"title": "Tidy", "body": "x", "owner": "team:nobody"}},
        ],
    )
    assert [o["status"] for o in out] == ["proposed", "refused", "refused", "refused", "refused"]
    post(api, f"improve/items/{out[0]['id']}", {"do": "accept"}, expected=409)  # only a brief's OK accepts
    made = answer(api, editor_task(api), [brief("Queue", out[0]["id"])])["briefs"][0]
    give_ok(api, made["requirement_id"])
    with api.app.state.store.read() as c:
        made = c.execute("SELECT id, owner_id, pipeline_id FROM tasks WHERE title='Tidy'").fetchone()
        assert improve.in_words(c, improve._get(c, out[0]["id"])).startswith("File a task for")
    assert (made["owner_id"], made["pipeline_id"]) == ("bot:ops", "sales")
    decide(api, out[0]["id"], "undo")
    assert task_status(api, made["id"]) == "closed"


def test_who_briefs_are_asked_of_is_an_owners_or_admins_setting(api):
    (a,) = pool(api, [consider("Hire a closer")])
    post(api, "improve/settings", {"ask_to": "human:cara"}, token="cara-test", expected=403)
    post(api, "improve/settings", {"ask_to": "bot:ops"}, token="ben-test", expected=422)
    assert post(api, "improve/settings", {"ask_to": "human:cara"}, token="ben-test")["ask_to"] == "human:cara"
    made = answer(api, editor_task(api), [brief("Closing", a)])["briefs"][0]
    assert row(api, made["id"])["asked_to"] == "human:cara"
    assert refused(api, made, "ana-test")  # Ana is not who it was asked of
    assert post(api, "improve/settings", {"ask_to": None})["ask_to"] == "human:ana"
    assert row(api, made["id"])["asked_to"] == "human:cara"  # an asked brief stays with its person


def test_a_long_pool_never_pushes_the_history_out(api):
    """More pending items than the answer holds: the applied ones still come back, for the history."""
    (a,) = pool(api, [consider("Hire a closer")])
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE improve_items SET status='applied', decided_by='human:ana', decided_at=? WHERE id=?", (H.now(), a)
        )
        for n in range(improve.SHOWN_ITEMS + 1):
            c.execute(
                "INSERT INTO improve_items(id, scope_kind, node_kind, object, op, title, fingerprint, created_at) "
                "VALUES(?, 'company', 'company', 'consider', 'add', ?, ?, ?)",
                (f"imp_{n}", f"Idea {n}", f"fp-{n}", H.now()),
            )
    items = get(api, "improve")["items"]
    assert len(items) == improve.SHOWN_ITEMS and items[0]["id"] == a


def far_from_ana(api, monkeypatch):
    """The shipped reach default, with the Loop Agent reporting to a bot: Ana, whom briefs are asked of, is not near."""
    monkeypatch.delenv("TICO_REACH_DEFAULT", raising=False)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_config SET reports_to='bot:botops' WHERE bot=?", (H.LOOP_AGENT,))


def reach_line(api, **more):
    line = {"sender": "bot:loop-agent", "receiver": "human:ana", **more}
    return post(api, "reach/lines", line, token="ana-test")["line"]["id"]


def editors(api):
    with api.app.state.store.read() as c:
        return [r[0] for r in c.execute("SELECT id FROM tasks WHERE title=?", ("Improve: this week's briefs",))]


def asks(api):
    """How many requests for a brief's OK were written, and how many tasks there are."""
    with api.app.state.store.read() as c:
        return (
            c.execute("SELECT COUNT(*) FROM ok_grants WHERE subject LIKE 'improve:%'").fetchone()[0],
            c.execute("SELECT COUNT(*) FROM tasks").fetchone()[0],
        )


def editor_wakes(api, editor):
    with api.app.state.store.read() as c:
        return len(X.wakes(c, editor, "bot:loop-agent"))


def queued_runs(api, editor):
    """Runs waiting to start on the editor task: a wake that replaced another's leaves one."""
    with api.app.state.store.read() as c:
        return c.execute(
            "SELECT COUNT(*) FROM jobs j JOIN messages m ON m.id=j.message_id WHERE m.wake_key LIKE ? "
            "AND j.state='queued'",
            (editor + ":%",),
        ).fetchone()[0]


def its_run_ended(api, editor):
    with api.app.state.store.transaction() as c:
        X.ran(c, editor, "bot:loop-agent")


def last_editor_at(api, at, close=False):
    with api.app.state.store.transaction() as c:
        last = improve.editor(c)
        if close:
            H.task_close(c, "bot:loop-agent", last["task_id"], "Done", H.task(c, last["task_id"])["version"])
        value = improve._json({**last, "at": at})
        c.execute("UPDATE registry_metadata SET value=? WHERE key=?", (value, improve.EDITOR_KEY))


def test_an_editor_that_cannot_reach_the_approver_says_why_and_continues_once_a_line_allows_it(api, monkeypatch):
    a, b = pool(api, [consider("Hire a closer"), consider("Hire a packer")])
    editor = editor_task(api)
    its_run_ended(api, editor)
    far_from_ana(api, monkeypatch)
    before = asks(api)

    said = answer(api, editor, [brief("Closing", a)], [{"id": b, "reason": "Stale."}], expected=409)["error"]
    assert said["code"] == "reach_closed" and "Rules › Internal" in said["detail"] and "same task" in said["detail"]
    assert asks(api) == before and before[0] == 0
    assert statuses(api) == {a: "pending", b: "pending"}  # nothing is written, the drops included

    last_editor_at(api, H.shift(H.now(), days=-8))  # the next week is due, and this editor still holds it
    wakes = editor_wakes(api, editor)
    out = run_step(api)
    assert out["details"]["editor"] is None and out["details"]["editor_hold"] == "reach_closed"
    assert "still open" in out["reason"] and "Rules › Internal" in out["reason"]
    for private in ("Hire a", "Closing", "Improve: this week's briefs", editor):
        assert private not in json.dumps(out)

    blocked = reach_line(api, per_day=0)  # an explicit block holds it as firmly
    assert answer(api, editor, [brief("Closing", a)], expected=409)["error"]["code"] == "reach_line"
    assert run_step(api)["details"]["editor_hold"] == "reach_line"
    assert editor_wakes(api, editor) == wakes and asks(api) == before
    assert api.delete(f"/api/v2/reach/lines/{blocked}", headers=headers("ana-test", "unblock")).status_code == 200

    reach_line(api)
    out = run_step(api)
    assert out["details"]["editor_continued"] is True and out["details"]["editor"] is None, out
    assert editor_wakes(api, editor) == wakes + 1 and editors(api) == [editor]
    with api.app.state.store.read() as c:
        assert (task_wakes.instructions(c, editor) or "").count(a) == 1  # the pool as it is now, once
    its_run_ended(api, editor)
    run_step(api)
    assert editor_wakes(api, editor) == wakes + 1 and editors(api) == [editor]  # continued once

    made = answer(api, editor, [brief("Closing", a)])["briefs"][0]
    answer(api, editor, [brief("Closing", a)], expected=422)
    assert asks(api) == (1, before[1] + 1)
    with api.app.state.store.read() as c:
        ok = c.execute("SELECT * FROM ok_grants WHERE requirement_id=?", (made["requirement_id"],)).fetchone()
    assert ok["asked_of_id"] == "human:ana" and ok["subject"] == f"improve:{made['id']}"
    give_ok(api, made["requirement_id"])
    assert row(api, made["id"])["status"] == "approved" and statuses(api)[a] == "applied"


def test_a_refused_editor_is_continued_when_reach_was_corrected_before_the_next_daily_step(api, monkeypatch):
    """The refusal itself is remembered: no daily step ran while the approver was out of reach."""
    a, b = pool(api, [consider("Hire a closer"), consider("Hire a packer")])
    editor = editor_task(api)
    its_run_ended(api, editor)
    far_from_ana(api, monkeypatch)
    before = asks(api)
    key = headers(LOOP, "same-key")
    body = {"task_id": editor, "briefs": [brief("Closing", a)], "drop": [{"id": b, "reason": "Stale."}]}
    assert api.post("/api/v2/improve/briefs", json=body, headers=key).json()["error"]["code"] == "reach_closed"
    assert asks(api) == before and statuses(api) == {a: "pending", b: "pending"}
    with api.app.state.store.transaction() as c:
        H.task_snooze(c, "bot:loop-agent", editor, "Waiting for a line", H.shift(H.now(), days=6))
    reach_line(api)

    assert queued_runs(api, editor) == 0
    out = run_step(api)
    assert out["details"]["editor_continued"] is True and out["details"]["editor"] is None, out
    assert queued_runs(api, editor) == 1
    its_run_ended(api, editor)
    assert run_step(api)["details"]["editor_continued"] is False
    assert queued_runs(api, editor) == 0 and editors(api) == [editor]  # woken once

    r = api.post("/api/v2/improve/briefs", json=body, headers=key)  # a retry of the refused answer is a new try
    assert r.status_code == 200, r.text
    assert asks(api) == (1, before[1] + 1) and row(api, r.json()["briefs"][0]["id"])["asked_to"] == "human:ana"


def test_a_refused_revision_of_a_brief_does_not_wake_the_editor(api, monkeypatch):
    a, _ = pool(api, [consider("Hire a closer"), consider("Hire a packer")])
    editor = editor_task(api)
    first = answer(api, editor, [brief("Closing", a)])["briefs"][0]
    its_run_ended(api, editor)
    send_back(api, first["requirement_id"], note="Say why it matters.")
    far_from_ana(api, monkeypatch)
    assert answer(api, first["task_id"], [brief("Closing", a)], expected=409)["error"]["code"] == "reach_closed"
    reach_line(api)
    assert run_step(api)["details"]["editor_continued"] is False and queued_runs(api, editor) == 0


def test_a_snoozed_editor_is_continued_and_one_still_at_work_is_left_alone(api):
    pool(api, [consider("Hire a closer")])
    editor = editor_task(api)
    last_editor_at(api, H.shift(H.now(), days=-8))
    out = run_step(api)  # its first wake is still queued
    assert out["details"]["editor_hold"] == "open" and "still open" in out["reason"]
    assert editor_wakes(api, editor) == 1

    its_run_ended(api, editor)
    with api.app.state.store.transaction() as c:
        H.task_snooze(c, "bot:loop-agent", editor, "Waiting for a line", H.shift(H.now(), days=6))
    assert run_step(api)["details"]["editor_continued"] is True
    with api.app.state.store.read() as c:
        ended = c.execute("SELECT ended_at IS NOT NULL FROM snoozes WHERE task_id=?", (editor,)).fetchall()
        assert [e[0] for e in ended] == [1]
    assert queued_runs(api, editor) == 1 and editors(api) == [editor]


def test_an_editor_that_got_through_by_itself_is_the_weeks_pass(api, monkeypatch):
    a, _ = pool(api, [consider("Hire a closer"), consider("Hire a packer")])
    editor = editor_task(api)
    its_run_ended(api, editor)
    far_from_ana(api, monkeypatch)
    last_editor_at(api, H.shift(H.now(), days=-8))
    run_step(api)  # it sees the editor held
    reach_line(api)
    answer(api, editor, [brief("Closing", a)])
    out = run_step(api)  # one item still waits in the pool, for next week's pass
    assert out["details"]["editor_continued"] is False and editor_wakes(api, editor) == 1


def test_no_new_editor_is_filed_while_the_approver_is_out_of_reach(api, monkeypatch):
    pool(api, [consider("Hire a closer")])
    far_from_ana(api, monkeypatch)
    out = run_step(api)
    assert out["details"]["editor_hold"] == "reach_closed" and "Rules › Internal" in out["reason"]
    assert editors(api) == []
    reach_line(api)
    assert [run_step(api)["details"]["editor"]] == editors(api)


def test_the_weekly_check_allows_a_minute_of_jitter(api):
    pool(api, [consider("Hire a closer")])
    first = editor_task(api)
    last_editor_at(api, H.shift(H.now(), days=-improve.EDITOR_DAYS, minutes=5), close=True)
    assert run_step(api)["details"]["editor"] is None
    last_editor_at(api, H.shift(H.now(), days=-improve.EDITOR_DAYS, seconds=6))
    second = run_step(api)["details"]["editor"]
    assert second and second != first
