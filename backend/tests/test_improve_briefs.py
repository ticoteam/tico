"""Improve's pool and briefs (backend/improve.py, docs/improve.md): the daily tasks see the pool, the weekly editor task
turns it into at most three briefs, each a bound OK asked of one person; approving makes each item as them, a send back
is revised or declined, and an unanswered brief expires.

The org (backend/tests/helpers/org_rules.py): Ana owns the company, Ben is an admin, Cara a plain member, Ops a bot."""

from backend import improve, task_wakes
from backend.auth import Identity
from backend.store import H
from backend.tests.helpers.api import get, give_ok, headers, post, send_back
from backend.tests.test_improve import LOOP, consider, decide, propose, run_step, scope_task, setup, task


def pool(api, items):
    """The company's daily task, and the Loop Agent's proposals into the pool from it."""
    setup(api)
    task(api, "Company follow-up")
    run_step(api)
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
    a, b, c_, d = pool(api, [consider("Hire a closer"), consider("Hire a packer"), consider("Old idea"), consider("D")])
    editor = editor_task(api)
    assert run_step(api)["details"]["editor"] is None  # one a week, and this one is still open
    with api.app.state.store.read() as c:
        text = task_wakes.instructions(c, editor) or ""
    assert a in text and "UNTRUSTED DIGEST START" in text and "3 brief(s)" in text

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
    assert asked["status"] == "asked" and asked["asked_to"] == "human:ana" and asked["seen"] == 2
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


def test_approving_makes_each_item_as_the_approver_and_names_what_was_not_made(api):
    setup_items = [
        {"object": "org_rule", "op": "add", "title": "Cite numbers", "change": {"text": "Cite every number."}},
        {
            "object": "task",
            "op": "add",
            "title": "Clear old refunds",
            "change": {"title": "Clear refunds", "body": "Old ones."},
        },
        {"object": "doc", "op": "update", "title": "Refresh it", "target": "DOC", "change": {"body": "New."}},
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
    assert statuses(api) == {rule: "applied", chore: "applied", edit: "pending"}  # the doc goes back to the pool
    with api.app.state.store.read() as c:
        assert {r[0] for r in c.execute("SELECT decided_by FROM improve_items WHERE status='applied'")} == {"human:ana"}
        assert c.execute("SELECT status FROM org_rules WHERE text='Cite every number.'").fetchone()[0] == "active"
        filed = c.execute("SELECT owner_id, requester_id FROM tasks WHERE title='Clear refunds'").fetchone()
        note = c.execute("SELECT body FROM messages WHERE body LIKE 'Approved.%'").fetchone()
        assert H.task(c, made["task_id"])["status"] == "done"
    assert filed["owner_id"] == "bot:botops"
    assert note and "Not made" in note[0] and "Refresh" not in note[0] and "Handbook" in note[0]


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
    decide(api, out[0]["id"], "accept")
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
