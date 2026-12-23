"""Wave 40C: the Rules inventory and a Rule's preview check the tasks they name together, in one snapshot, and answer as
checking each task on its own does, the audit of a private task read only through the org chain included.

The org (backend/tests/helpers/org_rules.py): Ana owns the company, Ben manages Engineering, Cara is a plain member, Ops
is a bot."""

import json
from dataclasses import replace

import pytest

from backend import groups, stage_rules_api, waiting_on
from backend import stage_rules as SR
from backend.tests.helpers import engine as X
from backend.tests.helpers.api import as_member, get, post, unrelated_task_managers
from backend.tests.helpers.org_rules import org
from backend.tests.helpers.task_privacy_reads import traced

ANA, BEN, CARA = "human:ana", "human:ben", "human:cara"
AT = "2026-01-10T10:00:00.000Z"
READABLE = "SELECT id, private, owner_id, requester_id, assignee_id, readers, live_meeting_id FROM tasks WHERE id IN ("
OPEN_WORK = "SELECT t.id, t.title, t.number, t.owner_id"


def insert(c, table, row):
    c.execute(f"INSERT INTO {table}({','.join(row)}) VALUES({','.join('?' * len(row))})", tuple(row.values()))


def stage_rule(c, rid, pipeline="", stages=(), **fields):
    row = {"id": rid, "name": rid, "pipeline_id": pipeline, "stages": json.dumps(stages), "event": "enters"}
    made = {"then_do": "block", "created_by": ANA, "created_at": AT, "updated_at": AT}
    insert(c, "stage_rules", {**row, **made, **fields})


def wake_rule(c, rid, kind, target):
    row = {"id": rid, "scope_kind": kind, "scope_id": target, "event": "comment", "condition": "{}", "params": "{}"}
    made = {"then_outcome": "wake", "enabled": 1, "position": 1, "note": rid, "created_by": ANA}
    insert(c, "rules", {**row, **made, "created_at": AT, "updated_at": AT, "revision": 1, "ask": ""})


def new_task(c, by, title, pipeline="eng", stage=None, private=0):
    tid = X.new_task(c, by, title, pipeline)["id"]
    c.execute("UPDATE tasks SET private=? WHERE id=?", (private, tid))
    if stage:
        c.execute("UPDATE task_move_guards SET open=1, task_id=? WHERE id=1", (tid,))
        c.execute("UPDATE tasks SET stage_id=? WHERE id=?", (stage, tid))
        c.execute("UPDATE task_move_guards SET open=0, task_id=NULL WHERE id=1")
        c.execute("UPDATE visits SET stage_id=? WHERE task_id=?", (stage, tid))
    return tid


@pytest.fixture
def tasks(api):
    """Two pipelines and five open tasks: Ana's private one is not Ben's or Cara's to read, and Cara's is Ana's only
    through the org chain, in her own browser session (`ana-direct`)."""
    org(api)
    as_member(api, "ben@acme.example")
    known = api.app.state.store.settings.test_identities
    known["ana-direct"] = replace(known["ana-test"], direct_human=True)
    with api.app.state.store.transaction() as c:
        unrelated_task_managers(c)
        c.execute("UPDATE bots SET display_name='Ops Desk' WHERE slug='ops'")
        X.pipeline(c, "eng", "Engineering", stages=({"name": "Build"}, {"name": "Fixes"}), manager=BEN)
        X.pipeline(c, "prod", "Product", stages=({"name": "Spec"},))
        return {
            "build": new_task(c, ANA, "Build it"),
            "fixes": new_task(c, ANA, "Fix it", stage="eng-fixes"),
            "spec": new_task(c, ANA, "Spec it", "prod"),
            "anas": new_task(c, ANA, "Ana's own", private=1),
            "caras": new_task(c, CARA, "Cara's own", private=1),
        }


@pytest.fixture
def rules(api, tasks):
    with api.app.state.store.transaction() as c:
        stage_rule(c, "company", on_kind="company")
        stage_rule(c, "whole", "eng", on_kind="pipeline")
        stage_rule(c, "build", "eng", ["eng-build", "eng-fixes"])
        stage_rule(c, "spec", "prod", ["prod-spec"])
        wake_rule(c, "wake-ops", "bot", "ops")
        wake_rule(c, "wake-support", "department", "support")
        for name, tid in {**tasks, "gone": "no-such-task"}.items():
            stage_rule(c, f"on-{name}", "eng", target_id=tid, on_kind="task")
            wake_rule(c, f"wake-{name}", "task", tid)
    return tasks


def audits(api, tid):
    with api.app.state.store.read() as c:
        found = c.execute("SELECT count(*) FROM audit_log WHERE actor=? AND object=?", (ANA, f"task:{tid}"))
        return found.fetchone()[0]


def counted(monkeypatch, owner, name, note):
    """What `note(*args)` gives for each call of `owner.name`, as they are made."""
    seen, plain = [], getattr(owner, name)

    def call(*args, **kwargs):
        seen.append(note(*args))
        return plain(*args, **kwargs)

    monkeypatch.setattr(owner, name, call)
    return seen


def inventory(api, token, query=""):
    """{rule id: (where, may edit)} of the rules made here."""
    items = get(api, f"monitors?scope=all&limit=200{query}", token)["items"]
    made = ("company", "whole", "build", "spec")
    return {
        i["id"]: (i["where"], i["can_edit"]) for i in items if i["id"] in made or i["id"].startswith(("on-", "wake-"))
    }


def test_the_inventory_shows_each_caller_the_rules_on_tasks_they_read(api, rules):
    def expected(readable, company, eng):
        on_tasks = {f"on-{name}": (f"Task {rules[name]}", eng) for name in readable}
        wakes = {f"wake-{name}": (f"Task {rules[name]}", company) for name in readable}
        return {
            "company": ("All pipelines", company),
            "whole": ("Engineering", eng),
            "build": ("Engineering · Build, Fixes", eng),
            "spec": ("Product · Spec", company),
            "wake-ops": ("Ops Desk", company),
            "wake-support": ("Support", company),
            **on_tasks,
            **wakes,
        }

    shared = ["build", "fixes", "spec"]
    assert inventory(api, "ana-test") == expected([*shared, "anas"], True, True)
    assert inventory(api, "ben-test") == expected(shared, False, True)
    assert inventory(api, "cara-test") == expected([*shared, "caras"], False, False)
    # One party's rules: its own pipelines' and the company's, and no wake rule on a task.
    bens = inventory(api, "ana-test", "&who=human:ben")
    assert set(bens) == {"company", "whole", "build", *(f"on-{name}" for name in (*shared, "anas"))}


def test_the_inventory_audits_a_task_read_through_the_org_chain_once(api, rules):
    assert "on-caras" not in inventory(api, "ana-test")
    assert audits(api, rules["caras"]) == 0
    shown = inventory(api, "ana-direct")
    assert {"on-caras", "wake-caras", "on-anas"} <= set(shown)
    assert audits(api, rules["caras"]) == 1 and audits(api, rules["anas"]) == 0


def test_more_rules_take_no_more_reads(api, rules, monkeypatch):
    checked = counted(monkeypatch, api.app.state.auth, "task", lambda c, who, tid: tid)
    named = counted(monkeypatch, groups, "names", lambda c: 1)
    changes = counted(monkeypatch, stage_rules_api, "may_change", lambda c, actor, pid: pid)
    store, totals = api.app.state.store, []
    for more in (0, 6):
        with store.transaction() as c:
            for n in range(more):
                tid = new_task(c, ANA, f"More {n}", private=n % 2)
                stage_rule(c, f"on-more-{n}", "eng", target_id=tid, on_kind="task")
                stage_rule(c, f"spec-more-{n}", "prod", ["prod-spec"])
                wake_rule(c, f"wake-more-{n}", "task", tid)
        inventory(api, "ana-test")  # the first read fills what later snapshots share
        named.clear()
        changes.clear()
        shown, seen = traced(api, lambda: inventory(api, "ana-test"))
        assert len([rid for rid in shown if "-more-" in rid]) == more * 2
        assert len([s for s in seen if s.startswith(READABLE)]) == 1 and checked == []
        assert [s for s in seen if s.endswith("FROM pipelines")] == ["SELECT id, name, manager_id FROM pipelines"]
        assert not [s for s in seen if s.startswith("SELECT id, slug, display_name FROM bots")]
        assert len(named) == 1
        assert None in changes and len(changes) == len(set(changes)) and {"eng", "prod"} <= set(changes)
        totals.append(len(changes))
    assert totals[0] == totals[1]


def test_the_inventory_is_one_snapshot(api, rules, monkeypatch):
    listed = SR.listed

    def then_changed(c, **on):
        found = listed(c, **on)
        with api.app.state.store.transaction() as other:
            other.execute("UPDATE rules SET note='Changed' WHERE id='wake-ops'")
        return found

    with monkeypatch.context() as patched:
        patched.setattr(SR, "listed", then_changed)
        items = get(api, "monitors?scope=agents&limit=200")["items"]
    assert {i["name"] for i in items if i["id"] == "wake-ops"} == {"wake-ops"}


def preview(api, on, token, cond=None, expected=200):
    draft = {"name": "Free", "ask": "", "timer": {"kind": "quiet", "hours": 2}, "cond": cond or {}}
    got = post(api, f"monitors/{on}/preview", {"draft": draft}, token, expected=expected)
    return {r["task_id"] for r in got["results"]} if expected == 200 else None


def test_a_preview_tries_the_readable_tasks_of_its_place(api, tasks):
    def of(*names):
        return {tasks[name] for name in names}

    assert preview(api, "pipeline:eng", "ben-test") == of("build", "fixes")
    assert preview(api, "stage:eng-build", "ben-test") == of("build")
    assert preview(api, "stage:eng-fixes", "ben-test") == of("fixes")
    assert preview(api, f"task:{tasks['build']}", "ben-test") == of("build")
    preview(api, f"task:{tasks['anas']}", "ben-test", expected=404)
    assert preview(api, "stage:eng-build", "ana-test") == of("build", "anas")
    assert preview(api, "pipeline:prod", "ana-test") == of("spec")
    assert preview(api, "company:", "ana-test") == of("build", "fixes", "spec", "anas")
    assert audits(api, tasks["caras"]) == 0
    assert preview(api, "company:", "ana-direct") == set(tasks.values())
    assert audits(api, tasks["caras"]) == 1 and audits(api, tasks["anas"]) == 0


def test_a_preview_checks_its_tasks_together_in_one_snapshot(api, tasks, monkeypatch):
    checked = counted(monkeypatch, api.app.state.auth, "task", lambda c, who, tid: tid)
    began = counted(monkeypatch, stage_rules_api, "may_change", lambda c, actor, pid: c.in_transaction)
    primed, prime = [], waiting_on.prime

    def recorded(c, ids, **how):
        found = prime(c, ids, **how)
        primed.append(set(found))
        return found

    monkeypatch.setattr(waiting_on, "prime", recorded)
    _, seen = traced(api, lambda: preview(api, "pipeline:eng", "ben-test", {"turn": "person"}))
    assert began == [True] and checked == []
    assert len([s for s in seen if s.startswith(READABLE)]) == 1
    (work,) = [s for s in seen if s.startswith(OPEN_WORK)]
    assert " AND t.pipeline_id=" in work
    assert primed[0] == {tasks["build"], tasks["fixes"]}
