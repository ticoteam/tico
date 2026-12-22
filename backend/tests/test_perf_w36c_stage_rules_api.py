"""Wave 36C: the stage rules list reads its rules' pipelines, stages and replaced rules together, in one snapshot, and
gives each rule as reading everything it names on its own does; the Rules page counts stage rules without reading them.

The org (backend/tests/helpers/org_rules.py): Ana owns the company, Ben manages Engineering, Cara is a plain member, Ops
is a bot, which manages the Desk."""

import json

import pytest

from backend import stage_rules as SR
from backend import stage_rules_api as A
from backend.tests.helpers import engine as X
from backend.tests.helpers.api import as_member, get, unrelated_task_managers
from backend.tests.helpers.org_rules import org
from backend.tests.helpers.pins import task
from backend.tests.helpers.task_privacy_reads import traced

ANA, BEN, OPS = "human:ana", "human:ben", "bot:ops"
AT = "2026-01-10T10:00:00.000Z"
CALLERS = ("ana-test", "ben-test", "cara-test", "ops-test")
REPLACES = (
    "id name pipeline_id pipeline_name stages stage_names event timer cond jev then reason scope revision retired_at"
).split()


def rule(c, rid, pipeline="", stages=(), **fields):
    row = {
        "id": rid,
        "name": f"Rule {rid}",
        "pipeline_id": pipeline,
        "stages": json.dumps(stages),
        "event": "enters",
        "then_do": "block",
        "created_by": ANA,
        "created_at": AT,
        "updated_at": AT,
        **fields,
    }
    c.execute(f"INSERT INTO stage_rules({','.join(row)}) VALUES({','.join('?' * len(row))})", tuple(row.values()))


def suggestion(c, rid, pipeline, suggests="", params=None, **fields):
    then = json.dumps(params or {})
    rule(c, rid, pipeline, status="suggested", suggests=suggests, then_params=then, created_by=OPS, **fields)


def pipelines(api):
    org(api)
    as_member(api, "ben@acme.example")
    with api.app.state.store.transaction() as c:
        unrelated_task_managers(c)
        X.pipeline(c, "eng", "Engineering", stages=({"name": "Build"}, {"name": "Fixes"}), manager=BEN)
        X.pipeline(c, "prod", "Product", stages=({"name": "Spec"},))
        X.pipeline(c, "desk", "Desk", stages=({"name": "Inbox"},), manager=OPS)


@pytest.fixture
def tasks(api):
    """Every kind of rule, and the two tasks some of them watch: one anybody reads, one Cara does not."""
    pipelines(api)
    found = {"open": task(api, OPS, "Open"), "hidden": task(api, OPS, "Private", private=True)}
    with api.app.state.store.transaction() as c:
        rule(c, "whole", "eng", created_at="2026-01-12T10:00:00.000Z")
        rule(c, "company", on_kind="company")
        rule(c, "build", "eng", ["eng-build"], created_at="2026-01-11T10:00:00.000Z")
        rule(c, "gone-stage", "eng", ["eng-build", "eng-gone"])
        rule(c, "spec", "prod", ["prod-spec"])
        rule(c, "inbox", "desk", ["desk-inbox"])
        rule(c, "lost", "nowhere", ["nowhere-stage"])
        rule(c, "retired", "eng", retired_at=AT)
        rule(c, "blank-retired", "eng", retired_at="")
        rule(c, "system", on_kind="system")
        rule(c, "task-1", "eng", target_id=found["hidden"], on_kind="task")
        rule(c, "task-2", "eng", target_id=found["hidden"], on_kind="task")
        rule(c, "task-3", "eng", target_id=found["open"], on_kind="task")
        suggestion(c, "new", "eng")
        suggestion(c, "skipped", "eng", retired_at=AT)
        suggestion(c, "takes-company", "eng", "company")
        suggestion(c, "takes-build", "prod", "build")
        suggestion(c, "retires-build", "eng", "build", {"retire": "Covered elsewhere."})
        suggestion(c, "retires-inbox", "desk", "inbox", {"retire": True})
        suggestion(c, "names-lost", "eng", "lost")
        suggestion(c, "names-retired", "eng", "retired")
        suggestion(c, "names-nothing", "eng", "nothing")
    return found


def one_by_one(c, actor, row):
    """A rule as its caller reads it, with a read of its own for each thing it names."""

    def named(r):
        pid = r["pipeline_id"]
        found = c.execute("SELECT name FROM pipelines WHERE id=?", (pid,)).fetchone()
        stages = dict(c.execute("SELECT id, name FROM stages WHERE pipeline_id=?", (pid,)).fetchall())
        return r | {
            "pipeline_name": found["name"] if found else pid,
            "stage_names": [stages.get(s, s) for s in r["stages"]],
        }

    out = named(row)
    may = A.may_change(c, actor, row["pipeline_id"])
    if row["status"] == "suggested" and row["suggests"]:
        why = row["then_params"].get("retire")
        out |= {"retires": why is not None, "retire_why": why if isinstance(why, str) else ""}
        old = SR.get(c, row["suggests"])
        if old:
            old = named(old)
            out["replaces"] = {k: old[k] for k in REPLACES}
            may = may and A.may_change(c, actor, old["pipeline_id"])
    return out | {"can_edit": may and not row["retired_at"]}


def expected(api, c, token, status="active", pipeline=None, stage=None, mine=False):
    who = api.app.state.store.settings.test_identities[token]
    rows = SR.listed(c, pipeline_id=pipeline, stage_id=stage, retired=True)
    if status == "retired":
        rows = [r for r in rows if r["retired_at"]]
    elif status != "any":
        rows = [r for r in rows if r["status"] == status and not r["retired_at"]]
    rows = [r for r in rows if not mine or r["created_by"] == who.actor]
    rows = [r for r in rows if not r["target_id"] or A._reads_task(c, api.app.state.auth, who, r["target_id"])]
    items = [one_by_one(c, who.actor, r) for r in rows]
    return {
        "items": sorted(items, key=lambda r: (A.SCOPES.index(r["scope"]), r["created_at"], r["id"])),
        "built_in": SR.BUILT_IN,
        "may_add": bool(pipeline) and A.may_change(c, who.actor, pipeline),
        "may_suggest": token == "ops-test",
    }


@pytest.mark.parametrize("token", CALLERS)
def test_a_list_reads_each_rule_as_reading_it_on_its_own_does(api, tasks, token):
    asked = [{"status": s} for s in ("active", "suggested", "retired", "any")]
    asked += [{"status": "any", **on} for on in ({"pipeline": "eng"}, {"pipeline": "eng", "stage": "eng-build"})]
    asked.append({"status": "any", "mine": True})
    for query in asked:
        got = get(api, "stage-rules?" + "&".join(f"{k}={v}" for k, v in query.items()), token)
        with api.app.state.store.read_transaction() as c:
            assert got == expected(api, c, token, **query), query
    for item in get(api, "stage-rules?status=any", token)["items"]:
        assert get(api, f"stage-rules/{item['id']}", token) == item


def test_who_may_change_a_rule_and_what_is_gone(api, tasks):
    seen = {t: {i["id"]: i for i in get(api, "stage-rules?status=any", t)["items"]} for t in CALLERS}
    ana, ben = seen["ana-test"], seen["ben-test"]
    assert "system" not in ana
    assert {i for i, r in ana.items() if not r["can_edit"]} == {"lost", "names-lost", "retired", "skipped"}
    # Ben manages Engineering alone: a suggestion there that takes a company rule or a lost one is not his to accept.
    for mine in ("whole", "build", "blank-retired", "new", "retires-build", "names-nothing"):
        assert ben[mine]["can_edit"], mine
    for other in ("company", "spec", "lost", "takes-company", "takes-build", "names-lost", "retired"):
        assert not ben[other]["can_edit"], other
    assert not any(r["can_edit"] for t in ("cara-test", "ops-test") for r in seen[t].values())

    assert ana["lost"]["pipeline_name"] == "nowhere" and ana["lost"]["stage_names"] == ["nowhere-stage"]
    assert ana["gone-stage"]["stage_names"] == ["Build", "eng-gone"]
    assert ana["takes-build"]["replaces"]["pipeline_name"] == "Engineering"
    assert ana["retires-build"]["retires"] and ana["retires-build"]["retire_why"] == "Covered elsewhere."
    assert ana["retires-inbox"]["retires"] and ana["retires-inbox"]["retire_why"] == ""
    assert ana["names-nothing"]["retires"] is False and "replaces" not in ana["names-nothing"]
    # A task's own rules show to its readers only.
    assert {"task-1", "task-2", "task-3"} <= set(ana)
    assert "task-3" in seen["cara-test"] and not {"task-1", "task-2"} & set(seen["cara-test"])


def test_a_task_that_two_rules_watch_is_checked_once(api, tasks):
    asked = []

    def reads(task_id):
        asked.append(task_id)
        return task_id == tasks["open"]

    with api.app.state.store.read_transaction() as c:
        ids = {i["id"] for i in A.listing(c, ANA, reads=reads)["items"]}
    assert "task-3" in ids and not {"task-1", "task-2"} & ids
    assert sorted(asked) == sorted(tasks.values())


def test_stage_names_the_caller_has_are_not_read_again(api, tasks):
    with api.app.state.store.read_transaction() as c:
        got = A.view(c, ANA, SR.get(c, "build"), {"eng": {"eng-build": "As read"}})
    assert got["stage_names"] == ["As read"] and got["pipeline_name"] == "Engineering" and got["can_edit"]


def test_more_rules_take_no_more_statements(api):
    pipelines(api)
    store, made, totals = api.app.state.store, 0, []
    for each in (1, 5):
        with store.transaction() as c:
            for n in range(made, each):
                rule(c, f"on-{n}", "eng", ["eng-build"])
                suggestion(c, f"move-{n}", "prod", f"on-{n}")
                suggestion(c, f"retire-{n}", "desk", f"on-{n}", {"retire": True})
        made = each
        for measured in (False, True):  # the first read fills what later snapshots share
            seen = []
            with store.read_transaction() as c:
                c.set_trace_callback(seen.append if measured else None)
                try:
                    items = A.listing(c, BEN, status="any")["items"]
                finally:
                    c.set_trace_callback(None)
            assert len([i for i in items if i["id"].startswith(("on-", "move-", "retire-"))]) == each * 3
        totals.append(len(seen))
        _, seen = traced(api, lambda: get(api, "stage-rules?status=any", "ben-test"))
        assert len([s for s in seen if "FROM pipelines" in s]) == 1
        assert len([s for s in seen if "FROM stages" in s]) == 1
        # The rules, and the ones the suggestions name.
        assert len([s for s in seen if "FROM stage_rules" in s]) == 2
        # A pipeline and stage already checked are not read again for the rules on them.
        _, seen = traced(api, lambda: get(api, "stage-rules?pipeline=eng&stage=eng-build", "ben-test"))
        assert len([s for s in seen if "FROM pipelines" in s]) == len([s for s in seen if "FROM stages" in s]) == 1
    assert totals[0] == totals[1]


def test_a_list_is_one_snapshot(api, tasks, monkeypatch):
    listed = SR.listed

    def then_renamed(c, **on):
        found = listed(c, **on)
        with api.app.state.store.transaction() as other:
            other.execute("UPDATE pipelines SET name='Renamed' WHERE id='eng'")
        return found

    with monkeypatch.context() as patched:
        patched.setattr(SR, "listed", then_renamed)
        items = get(api, "stage-rules")["items"]
    assert {i["pipeline_name"] for i in items if i["pipeline_id"] == "eng"} == {"Engineering"}
    assert get(api, "stage-rules/build")["pipeline_name"] == "Renamed"


def test_the_rules_page_counts_stage_rules_in_one_read(api, tasks):
    def counts():
        got, seen = traced(api, lambda: get(api, "rule-groups", "cara-test"))
        reads = [s for s in seen if "FROM stage_rules" in s]
        assert len(reads) == 1 and reads[0].startswith("SELECT status, COUNT(*)")
        found = {g["key"]: g["count"] for g in got["groups"]}
        with api.app.state.store.read_transaction() as c:
            org_suggested = c.execute("SELECT count(*) FROM org_rules WHERE status='suggested'").fetchone()[0]
            assert found["stages"] == len(SR.listed(c, status="active"))
            assert found["suggested"] - org_suggested == len(SR.listed(c, status="suggested"))
        return found["stages"], found["suggested"] - org_suggested

    live, suggested = counts()
    assert live >= 11 and suggested == 8
    with api.app.state.store.transaction() as c:
        c.execute("DELETE FROM stage_rules")
    assert counts() == (0, 0)
    got = get(api, "stage-rules?pipeline=eng", "ben-test")
    assert got["items"] == [] and got["may_add"] is True
    assert get(api, "stage-rules", "ben-test")["may_add"] is False


def test_a_list_names_a_real_pipeline_and_a_stage_of_it(api, tasks):
    get(api, "stage-rules?pipeline=nope", expected=404)
    get(api, "stage-rules?pipeline=nope&stage=eng-build", expected=404)
    get(api, "stage-rules?pipeline=eng&stage=prod-spec", expected=404)
    get(api, "stage-rules?stage=eng-build", expected=422)
