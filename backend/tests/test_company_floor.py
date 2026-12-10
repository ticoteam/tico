"""Company › Floor (GET /api/v2/company/floor, backend/company_floor.py): each live pipeline and each work stage's open
tasks by who holds them, how many are in the reader's Needs you, and the pipelines' in and out rates. Only what
the reader may read is counted, and a private pipeline they may not read is not there at all."""

import pytest

from backend import hubdb as H
from backend.tests.helpers.api import get, headers, post
from backend.tests.helpers.teammate_access import acme, set_access  # noqa: F401  (the fixture)


def pipeline(api, ident, private=False, stages=("spec", "build"), manager=None):
    """A pipeline of work stages, each left when its owner is done with it."""
    stage = {"owner": "assignee", "requirements": [{"kind": "owner_done"}]}
    record = {
        "name": ident.title(),
        "goal": "Ship it",
        "private": private,
        "manager_id": manager,
        "stages": [{"id": f"{ident}-{s}", "name": s.title(), **stage} for s in stages],
    }
    return post(api, f"pipelines/{ident}", record)["pipeline"]


def task(api, title, owner, pipe, token="ana-test", private=False):
    body = {"title": title, "body": "As discussed.", "owner": owner, "pipeline": pipe}
    return post(api, "tasks", {**body, "private": True} if private else body, token=token)


def floor(api, token="ana-test"):
    return get(api, "company/floor", token=token)["pipelines"]


def find(pipelines, ident):
    return next(p for p in pipelines if p["id"] == ident)


def test_each_stage_counts_its_open_tasks_by_holder_and_what_waits_on_the_reader(api):
    pipeline(api, "product")
    carts = [task(api, f"Saved carts {n}", "ben", "product") for n in range(3)]
    mine = task(api, "Order export", "ana", "product")
    moved = task(api, "Gift receipts", "ops", "product")
    # Needs you holds what is asked of a person: an OK on each of Ben's, and one on Ana's.
    from backend import task_engine as E

    with api.app.state.store.transaction() as c:
        for row, person in [*((t, "human:ben") for t in carts), (mine, "human:ana")]:
            version = H.task(c, row["id"])["version"]
            E.add_requirement(c, row["id"], "human:cara", "ok", person, "Ready to ship?", seen_version=version)
    post(api, f"tasks/{moved['id']}/move", {"to": "product-build", "why": "The spec is in the PR"})
    pipe = find(floor(api), "product")
    assert pipe["name"] == "Product" and pipe["manager_id"] is None
    spec, build = pipe["stages"]
    assert (spec["name"], spec["count"], build["name"], build["count"]) == ("Spec", 4, "Build", 1)
    # The most loaded holder first; only what is asked of Ana is in her Needs you.
    assert spec["owners"] == [
        {"actor": "human:ben", "count": 3, "needs_you": 0},
        {"actor": "human:ana", "count": 1, "needs_you": 1},
    ]
    assert spec["needs_you"] == 1 and spec["more"] == {"owners": 0, "count": 0}
    # Ops cannot run here (no computer): Ana's Needs you holds its task up as a paused agent's, so it counts as hers too
    assert build["owners"] == [{"actor": "bot:ops", "count": 1, "needs_you": 1}] and build["needs_you"] == 1
    # Ben's Needs you holds his three, not Ana's.
    assert find(floor(api, "ben-test"), "product")["stages"][0]["needs_you"] == 3
    # Done leaves the stage's count.
    post(api, f"tasks/{mine['id']}/move", {"to": "done", "why": "Shipped"})
    assert find(floor(api), "product")["stages"][0]["count"] == 3


def test_a_stage_counts_the_tasks_a_paused_agent_holds_up_for_the_reader_as_the_dot_marks_them(api):
    """A bot Paused on Connect GitHub holds up each task in its stage: one Needs you row names them all (`task_ids`), and
    the app dots each one, so the stage counts each one too."""
    from backend.item_sources import github as F
    from backend.tests.helpers import engine as X

    stage = {"name": "Build", "owner": "bot:builder", "requirements": [X.github("pr_open")]}
    with api.app.state.store.transaction() as c:
        X.bot(c, "builder")
        X.pipeline(c, "eng", "Engineering", (stage,))
        held = [X.new_task(c, X.ANA, title, "eng")["id"] for title in ("Add a login page", "Fix the footer")]
    [row] = [i for i in get(api, "needs-you")["items"] if i["kind"] == "paused"]
    assert row["line"] == F.CONNECT and sorted(row["task_ids"]) == sorted(held)
    [build] = find(floor(api), "eng")["stages"]
    assert (build["count"], build["needs_you"]) == (2, 2)


def test_a_stage_lists_its_twelve_most_loaded_holders_and_sums_the_rest(api):
    pipeline(api, "help", stages=("triage",))
    tids = [task(api, f"Question {n}", "ops", "help")["id"] for n in range(17)]
    # Fifteen holders: the first holds three tasks, the rest one each (the grouping reads owner_id as it stands).
    holders = ["bot:big"] * 3 + [f"bot:b{n:02d}" for n in range(14)]
    with api.app.state.store.transaction() as c:
        for tid, who in zip(tids, holders):
            c.execute("UPDATE task_move_guards SET open=1, task_id=? WHERE id=1", (tid,))
            c.execute("UPDATE tasks SET owner_id=? WHERE id=?", (who, tid))
        c.execute("UPDATE task_move_guards SET open=0, task_id=NULL WHERE id=1")
    [stage] = find(floor(api), "help")["stages"]
    assert stage["count"] == 17
    # none of these agents can run here: each task is in the reader's Needs you, held up by a paused agent
    assert len(stage["owners"]) == 12 and stage["owners"][0] == {"actor": "bot:big", "count": 3, "needs_you": 3}
    assert [o["actor"] for o in stage["owners"][1:]] == [f"bot:b{n:02d}" for n in range(11)]
    assert stage["more"] == {"owners": 3, "count": 3}


def test_in_and_out_count_each_task_once_in_the_last_day_and_week(api):
    pipeline(api, "product")
    today = task(api, "Saved carts", "ben", "product")
    days_ago = task(api, "Order export", "ben", "product")
    long_ago = task(api, "Gift receipts", "ben", "product")
    shipped = task(api, "Guest checkout", "ben", "product")
    post(api, f"tasks/{shipped['id']}/move", {"to": "done", "why": "Shipped"})
    # Sent back and done again: still one task out.
    post(api, f"tasks/{shipped['id']}/move", {"to": "product-spec", "why": "One more fix"})
    post(api, f"tasks/{shipped['id']}/move", {"to": "done", "why": "Shipped again"})
    now = H.now()
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE visits SET entered_at=? WHERE task_id=?", (H.shift(now, days=-3), days_ago["id"]))
        c.execute("UPDATE visits SET entered_at=? WHERE task_id=?", (H.shift(now, days=-10), long_ago["id"]))
    pipe = find(floor(api), "product")
    assert pipe["in"] == {"day": 2, "week": 3} and pipe["out"] == {"day": 1, "week": 1}
    assert today["id"] and pipe["stages"][0]["count"] == 3


@pytest.mark.parametrize(("destination", "arrivals"), [({}, 1), ({"to": "product-spec"}, 2)])
def test_a_refiled_done_task_counts_as_new_work_only_when_reopened(api, destination, arrivals):
    pipeline(api, "product")
    pipeline(api, "backlog", stages=("ice",))
    parked = task(api, "Saved carts", "ben", "backlog")
    shipped = task(api, "Guest checkout", "ben", "backlog")
    post(api, f"tasks/{shipped['id']}/move", {"to": "done", "why": "Shipped"})
    post(api, f"tasks/{parked['id']}/move", {"to_pipeline": "product", "why": "Picked up"})
    post(api, f"tasks/{shipped['id']}/move", {"to_pipeline": "product", "why": "Refiled", **destination})
    pipe = find(floor(api), "product")
    assert pipe["in"] == {"day": arrivals, "week": arrivals} and pipe["out"] == {"day": 0, "week": 0}


def test_a_private_pipeline_a_reader_cannot_read_is_not_there(api):
    pipeline(api, "product")
    pipeline(api, "deals", private=True, manager="human:ben")
    task(api, "Saved carts", "cara", "product")
    task(api, "Quiet acquisition", "ben", "deals", token="ben-test", private=True)
    # Ana is the company's person: every private pipeline adds her as a reader.
    assert find(floor(api), "deals")["stages"][0]["count"] == 1
    assert find(floor(api, "ben-test"), "deals")["stages"][0]["count"] == 1
    # Cara reads none of its tasks: the pipeline is not drawn.
    theirs = floor(api, "cara-test")
    assert "deals" not in {p["id"] for p in theirs}
    assert find(theirs, "product")["stages"][0]["count"] == 1


def test_a_stage_that_hands_off_names_the_pipeline_it_files_into_when_the_reader_sees_it(api):
    pipeline(api, "deals", private=True, manager="human:ben")
    task(api, "Quiet deal", "ben", "deals", token="ben-test", private=True)
    handoff = {"owner": "assignee", "requirements": [{"kind": "linked_done"}], "on_enter": {"file_into": "deals"}}
    record = {
        "name": "Leads",
        "goal": "Qualify",
        "stages": [
            {"id": "leads-new", "name": "New", "owner": "assignee", "requirements": [{"kind": "owner_done"}]},
            {"id": "leads-qualified", "name": "Qualified", **handoff},
        ],
    }
    post(api, "pipelines/leads", record)
    task(api, "Acme", "cara", "leads")
    assert [s["into"] for s in find(floor(api), "leads")["stages"]] == [None, "deals"]
    assert [s["into"] for s in find(floor(api), "deals")["stages"]] == [None, None]
    # Cara reads none of the private pipeline's tasks: it is not on her Floor, so nothing hands off to it there.
    assert [s["into"] for s in find(floor(api, "cara-test"), "leads")["stages"]] == [None, None]


def test_a_pipeline_names_the_ones_its_tasks_were_moved_into_lately(api):
    pipeline(api, "ideas")
    pipeline(api, "builds")
    first = task(api, "Saved carts", "cara", "ideas")
    task(api, "Dark mode", "cara", "ideas")
    assert find(floor(api), "ideas")["moved_into"] == []
    post(api, f"tasks/{first['id']}/move", {"to": "builds-spec", "to_pipeline": "builds", "version": first["version"]})
    assert find(floor(api), "ideas")["moved_into"] == ["builds"]
    assert find(floor(api), "builds")["moved_into"] == []


def test_a_person_the_reader_may_not_see_holds_tasks_counted_but_not_named(acme):
    """Wave 1a-3: active coworkers stay visible on the Floor (`see=True`), while a hidden/Private bot's tasks stay
    out of both count and owners for viewers who cannot see that bot."""
    api, _ = acme
    legal = {"teams": ["legal"]}
    set_access(api, "humans/cara", token="cara-test", see=legal, read=legal, write=legal)
    set_access(api, "bots/analyst", see=legal, read=legal, write=legal)
    pipeline(api, "contracts", stages=("review",))
    task(api, "Vendor terms", "cara", "contracts")
    task(api, "NDA", "ben", "contracts")
    task(api, "Private bot review", "analyst", "contracts")
    # Eve sees active coworkers Cara and Ben, and sees nothing of hidden bot `analyst`.
    [stage] = find(floor(api, "eve-test"), "contracts")["stages"]
    assert stage["count"] == 2
    assert {o["actor"] for o in stage["owners"]} == {"human:ben", "human:cara"}
    # Owner Ana sees all three holders.
    with api.app.state.store.read() as c:
        analyst_actor = "bot:" + H.resolve_bot(c, "analyst")["id"]
    [ana_stage] = find(floor(api), "contracts")["stages"]
    assert ana_stage["count"] == 3
    assert {o["actor"] for o in ana_stage["owners"]} == {"human:ben", "human:cara", analyst_actor}


def test_every_live_pipeline_is_drawn_flat_in_the_order_it_was_made_empty_ones_included(api):
    pipeline(api, "product")
    pipeline(api, "errands")
    pipeline(api, "ideas")
    pipeline(api, "quiet", private=True, manager="human:ben")
    r = api.post("/api/v2/pipelines/ideas/retire", json={}, headers=headers())
    assert r.status_code == 200, r.text
    task(api, "Book the venue", "ben", "errands")
    # General and Product hold nothing and are drawn all the same; the retired one is not.
    assert [p["id"] for p in floor(api)] == ["general", "product", "errands", "quiet"]
    assert find(floor(api), "errands")["stages"][0]["count"] == 1
    # Cara reads no task of the private one and neither manages nor owns it: it is not on her Floor.
    assert [p["id"] for p in floor(api, "cara-test")] == ["general", "product", "errands"]
    task(api, "Quiet errand", "ben", "quiet", token="ben-test", private=True)
    assert "quiet" not in {p["id"] for p in floor(api, "cara-test")}


def test_a_pipeline_record_that_still_names_a_factory_saves_and_leaves_it_out(api):
    """A client that still sends `factory_id` is not refused: the field is no longer part of a pipeline."""
    stage = {"owner": "assignee", "requirements": [{"kind": "owner_done"}]}
    record = {
        "name": "Old",
        "goal": "Ship it",
        "factory_id": "nowhere",
        "stages": [{"id": "old-a", "name": "A", **stage}],
    }
    saved = post(api, "pipelines/old", record)["pipeline"]
    assert "factory_id" not in saved
    with api.app.state.store.read() as c:
        assert c.execute("SELECT factory_id FROM pipelines WHERE id='old'").fetchone()[0] is None
    assert "old" in {p["id"] for p in floor(api)}


def test_the_floor_reads_in_the_same_number_of_queries_however_many_pipelines(api, monkeypatch):
    """Its own reads are a fixed handful, never one per pipeline or stage. Needs you is read the one way every
    screen reads it, and the task access filter keeps its own caches: both are held still here."""
    from backend import company_floor

    store, auth = api.app.state.store, api.app.state.auth
    who = auth.authenticate({"authorization": "Bearer ana-test"})
    monkeypatch.setattr(company_floor, "_needs_task_ids", lambda c, auth, who: [])

    def queries():
        with store.read() as c:
            company_floor.floor(c, auth, who)  # the access filter's caches, warmed
            seen: list[str] = []
            c.set_trace_callback(seen.append)
            try:
                company_floor.floor(c, auth, who)
            finally:
                c.set_trace_callback(None)
        return len(seen)

    pipeline(api, "ops0")
    task(api, "Rotate keys 0", "ops", "ops0")
    one = queries()
    for n in range(1, 6):
        pipeline(api, f"ops{n}", stages=("triage", "fix", "check"))
        task(api, f"Rotate keys {n}", "ops", f"ops{n}")
    assert queries() == one


def test_the_floor_answers_as_the_served_document_says(api):
    from backend.tests.helpers.openapi_v2 import conforms

    pipeline(api, "product")
    task(api, "Saved carts", "ana", "product")
    document = api.get("/api/v2/openapi.json", headers=headers()).json()
    [op] = [op for ops in document["paths"].values() for op in ops.values() if op["operationId"] == "getCompanyFloor"]
    schema = op["responses"]["200"]["content"]["application/json"]["schema"]
    response = api.get("/api/v2/company/floor", headers=headers())
    assert response.status_code == 200 and conforms(response.json(), schema, document) is None, response.text[:300]
