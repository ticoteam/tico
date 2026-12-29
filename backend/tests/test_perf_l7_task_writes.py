"""Filing, moving and finishing a task run fewer statements, answer the same, and hold no database connection while a
model judges the write."""

import contextlib
import sys
from pathlib import Path

from backend import flight
from backend.store import H
from backend.tests.helpers import statement_scope
from backend.tests.helpers.api import headers, post
from backend.tests.helpers.org_rule_check import NEEDLE, color_rule, ruled, sql  # noqa: F401  (ruled is a fixture)
from backend.tests.helpers.task_creation_rule import PlainDecide


@contextlib.contextmanager
def counted(api, monkeypatch):
    """The (in the write, SQL) statements the requests in the block run, whichever thread runs them."""
    seen, pooled = [], api.app.state.store.pooled
    original = pooled.execute

    def execute(self, statement, *args, **kwargs):
        if statement_scope.belongs(seen):
            seen.append((bool(getattr(self, "write_transaction", False)), " ".join(statement.split())))
        return original(self, statement, *args, **kwargs)

    with monkeypatch.context() as patched, statement_scope.measuring(seen):
        patched.setattr(pooled, "execute", execute)
        yield seen


@contextlib.contextmanager
def timed():
    """The parts the requests in the block name, as the flight recorder (off in this app) keeps them."""
    cost, token = flight.request_started()
    try:
        yield cost[4]
    finally:
        flight.request_finished(token)


# The files that read the database for a write before its first model call.
PREFLIGHT = {"app.py", "org_rule_check.py", "task_actions_routes.py", "task_creation_rule.py", "task_rule_gate.py"}


class Decide:
    """Answers company rules through the fixture's judge and the Task Creation Rule itself, and notes at each call the
    store's connections out on loan and whether its write lock is taken."""

    def __init__(self, api, judge, monkeypatch, fyi=0.05):
        self.judge, self.filing = judge, PlainDecide(noul=fyi, reason="Just a status FYI")
        self.out, self.held, self.kinds, self.loans = {}, [], [], []
        store = api.app.state.store
        self.store, take, give = store, store._take, store._give

        def taking():
            c = take()
            caller = sys._getframe(1)
            while caller and caller.f_code.co_filename.endswith(("store.py", "contextlib.py")):
                caller = caller.f_back
            name = Path(caller.f_code.co_filename).name if caller else "?"
            self.out[id(c)] = name
            if name in PREFLIGHT and not self.kinds:
                self.loans.append(name)
            return c

        def giving(c):
            self.out.pop(id(c), None)
            return give(c)

        monkeypatch.setattr(store, "_take", taking)
        monkeypatch.setattr(store, "_give", giving)
        api.app.state.judge = self

    def __call__(self, state, questions, label=None, **more):
        rules = "rules" in state
        self.kinds.append("rule_check" if rules else "task_creation_rule")
        self.held.append((sorted(self.out.values()), bool(self.store.writer.queue)))
        return self.judge(state, questions, label) if rules else self.filing(state, questions, label, **more)

    def clear(self):
        self.held, self.kinds, self.loans = [], [], []


def act(api, task, verb, body, token="ana-test", expected=200):
    r = api.post(f"/api/v2/tasks/{task['id']}/{verb}", json=body, headers=headers(token))
    assert r.status_code == expected, r.text
    return r.json()


def shown(api, task, token="ana-test"):
    r = api.get(f"/api/v2/tasks/{task['id']}", headers=headers(token))
    assert r.status_code == 200, r.text
    return r.json()["task"]


def test_task_writes_stay_under_their_statement_ceilings(ruled, monkeypatch):  # noqa: F811
    """Each ceiling is (all statements, those inside the write) and sits below what the write ran before its reads were
    shared: 311/264, 211/168, 398/320, 364/318, 172/125, 163/116 and 213/165."""
    api, _ = ruled
    color_rule(api, who={"everyone": True})
    for n in range(2):  # the first writes also fill caches the process keeps
        post(api, "tasks", {"owner": "ops", "title": f"Warm up {n}", "body": "Draft it."})
    ran = {}

    def run(name, work):
        with counted(api, monkeypatch) as seen:
            answer = work()
        ran[name] = (len(seen), sum(write for write, _ in seen))
        return answer

    note = {"owner": "ops", "title": "Write the launch note", "body": "Draft it."}
    parent = run("to a bot", lambda: post(api, "tasks", note))
    read = {"owner": "ben", "title": "Read the launch note", "body": "Read it."}
    mine = run("to a person", lambda: post(api, "tasks", read))
    plan = {"owner": "ben", "title": "Check the plan", "body": "Is it right?"}
    run("bot to person", lambda: post(api, "tasks", plan, token="ops-test"))
    child = {**note, "title": "Price it", "parent": parent["id"], "links": ["https://docs.acme.example/x"]}
    run("child", lambda: post(api, "tasks", child))
    other = post(api, "tasks", {"owner": "cara", "title": "Plan the launch", "body": "Pick a date."})
    run("close", lambda: act(api, other, "move", {"to": "closed", "why": "Not needed"}))
    run("reopen", lambda: act(api, other, "move", {"to": "reopen", "why": "Needed"}))
    run("done", lambda: act(api, mine, "done", {"note": "All read"}, "ben-test"))

    ceilings = {
        "to a bot": (292, 254),
        "to a person": (197, 161),
        "bot to person": (365, 308),
        "child": (345, 308),
        "close": (160, 120),
        "reopen": (151, 111),
        "done": (197, 156),
    }
    over = {name: (ran[name], most) for name, most in ceilings.items() if any(map(int.__gt__, ran[name], most))}
    assert not over


def test_a_new_tasks_row_is_written_whole(ruled, monkeypatch):  # noqa: F811
    api, _ = ruled
    body = {
        "owner": "ben",
        "title": "Ship the page",
        "body": "Two lines.",
        "acceptance_criteria": ["It is live"],
        "visibility": "public",
        "public_title": "A new page",
        "public_summary": "Soon",
    }
    with counted(api, monkeypatch) as seen:
        made = post(api, "tasks", body)
    patched = [s for _, s in seen if s.startswith("UPDATE tasks SET") and ("acceptance=" in s or "visibility=" in s)]
    assert patched == []
    [row] = sql(api, "SELECT acceptance,visibility,public_title,public_summary FROM tasks WHERE id=?", (made["id"],))
    assert row == {
        "acceptance": '["It is live"]',
        "visibility": "public",
        "public_title": "A new page",
        "public_summary": "Soon",
    }
    assert [made[k] for k in ("visibility", "public_title", "public_summary")] == ["public", "A new page", "Soon"]

    # A private task keeps its outside words to itself, whatever it asked for.
    secret = post(api, "tasks", {**body, "title": "Ship the secret page", "private": True})
    [row] = sql(api, "SELECT visibility,public_title FROM tasks WHERE id=?", (secret["id"],))
    assert row["visibility"] == "private" and secret["visibility"] == "private"


def test_every_answer_shows_all_a_task_has_and_nothing_a_bare_one_lacks(ruled):  # noqa: F811
    api, _ = ruled
    store = api.app.state.store
    bare = post(api, "tasks", {"owner": "ben", "title": "Bare", "body": "x"})
    full = post(api, "tasks", {"owner": "ben", "title": "Full", "body": "x", "links": ["https://docs.acme.example/x"]})
    kids = [post(api, "tasks", {"owner": "ben", "title": f"Part {n}", "body": "x", "parent": full["id"]}) for n in "ab"]
    act(api, kids[0], "done", {"note": "Sent"}, "ben-test")
    with store.transaction() as c:
        blob, now = H.new_id(), H.now()
        c.execute(
            "INSERT INTO blobs(id,owner,digest,size,name,content_type,created_at) VALUES(?,?,?,1,?,?,?)",
            (blob, "human:ana", "sha256:" + blob, "page.png", "image/png", now),
        )
        c.execute("INSERT INTO task_assets VALUES(?,?)", (full["id"], blob))
        c.execute("INSERT INTO schedules(id,bot,cron,title) VALUES('daily','ops','0 9 * * *','Daily note')")
        c.execute("INSERT INTO schedule_occurrences VALUES('daily','2030-01-01T09:00:00Z',?,'created')", (full["id"],))
        c.execute(
            "INSERT INTO task_requesters(id,task_id,name,source,important,token_hash,created_at,organization) "
            "VALUES(?,?,'Dana','web',1,'h',?,'Acme')",
            (H.new_id(), full["id"], now),
        )
        c.execute(
            "INSERT INTO matters(task_id,kind,claim,created_by_id,created_at,updated_by_id,updated_at) "
            "VALUES(?,'request','A claim','ana',?,'ana',?)",
            (full["id"], now, now),
        )

    def has_all(view, done=1):
        assert [a["id"] for a in view["attachments"]] == [blob] and view["cover"]
        assert [link["url"] for link in view["links"]] == ["https://docs.acme.example/x"]
        assert view["routine_id"] == "daily" and view["requester_count"] == 1
        assert view["parts"] == {"total": 2, "done": done}
        assert (view["children_summary"]["direct_total"], view["children_summary"]["direct_done"]) == (2, done)
        assert view["matter"]["claim"] == "A claim"

    def has_none(view):
        assert (view["attachments"], view["cover"], view["links"], view["requester_count"]) == ([], None, [], 0)
        assert view["parts"] == {"total": 0, "done": 0}
        assert view.get("routine_id") is None
        assert not view.get("matter")

    has_none(bare)
    for task, check in ((full, has_all), (bare, has_none)):
        check(shown(api, task))
        for verb, body in (("done", {"note": "Sent"}), ("move", {"to": "reopen", "why": "Again"})):
            check(act(api, task, verb, body)["task"])
    has_none(act(api, bare, "move", {"to": "closed", "why": "Not needed"})["task"])
    closed = {"to": "closed", "why": "Not needed", "closes_too": [kids[1]["id"]]}
    has_all(act(api, full, "move", closed)["task"], done=2)


def test_no_connection_is_held_while_a_model_judges(ruled, monkeypatch):  # noqa: F811
    api, judge = ruled
    color_rule(api, who={"everyone": True})
    decide = Decide(api, judge, monkeypatch)

    def judged(kinds, work):
        decide.clear()
        with timed() as parts:
            result = work()
        assert decide.kinds == kinds
        assert decide.held == [([], False)] * len(kinds)
        assert set(kinds) <= set(parts)
        return result, decide.loans

    plan = {"owner": "ben", "title": "Check the plan", "body": "Which plan should we choose?"}
    filed, loans = judged(["rule_check", "task_creation_rule"], lambda: post(api, "tasks", plan, token="ops-test"))
    assert loans == ["task_actions_routes.py"]  # one snapshot answers everything asked before the first call
    note = {"owner": "ops", "title": "Write the note", "body": "Draft it."}
    task, _ = judged(["rule_check"], lambda: post(api, "tasks", note))
    _, loans = judged(["rule_check"], lambda: act(api, filed, "done", {"note": "The second plan"}, "ben-test"))
    assert loans == ["task_rule_gate.py"]
    judge.fail = RuntimeError("down")
    judged(["rule_check"], lambda: act(api, task, "move", {"to": "closed", "why": "Not needed"}))


def test_a_held_write_changes_nothing_and_a_retry_is_not_judged_again(ruled, monkeypatch):  # noqa: F811
    api, judge = ruled
    color_rule(api, who={"everyone": True})
    decide = Decide(api, judge, monkeypatch, fyi=0.95)
    task = post(api, "tasks", {"owner": "ben", "title": "Plan the launch", "body": "Pick a date."})
    before = sql(api, "SELECT * FROM tasks ORDER BY id")

    secret = f"Our {NEEDLE} blue."
    post(api, "tasks", {"owner": "ben", "title": "Tell them", "body": secret}, token="ops-test")
    act(api, task, "done", {"note": secret})
    act(api, task, "move", {"to": "closed", "why": secret})
    assert decide.kinds[-3:] == ["rule_check"] * 3  # a held create never reaches the Task Creation Rule
    assert sql(api, "SELECT * FROM tasks ORDER BY id") == before
    assert len(sql(api, "SELECT id FROM org_rule_holds WHERE state='held'")) == 3

    body = {"owner": "ops", "title": "Write the note", "body": "Draft it."}
    first = post(api, "tasks", body, key="note")
    decide.clear()
    assert post(api, "tasks", body, key="note") == first
    assert decide.kinds == [] and decide.held == []
