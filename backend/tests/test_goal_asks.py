"""A decision the Goals page needs from a person is a Strategy Owner task (backend/goal_asks.py): one per proposal, kind
and person, in Tasks and Decide, closed by itself once resolved. An out-of-date measure is listed, never asked."""

import pytest

from backend import goal_asks as GA
from backend import person_asks
from backend.store import H
from backend.tests.helpers.api import get, post  # noqa: F401
from backend.tests.helpers.company import with_strategy_bot
from backend.tests.helpers.goal_cards import filed_earlier
from backend.tests.helpers.kpis import goal_with_kpi, log
from backend.tests.helpers.goal_asks import MANAGER, asks, goal_manager, needs_tasks, sync
from backend.tests.helpers.strategy import add_bet, publish, write


def manager_tasks(api, status):
    with api.app.state.store.read() as c:
        return [dict(r) for r in c.execute("SELECT * FROM tasks WHERE requester_id=? AND status=?", (MANAGER, status))]


def close_note(c, task_id):
    """Why a task was closed: the reason on the visit its close ended (the engine keeps no note on the task)."""
    found = c.execute(
        "SELECT why FROM visits WHERE task_id=? AND left_at IS NOT NULL ORDER BY left_at DESC, rowid DESC LIMIT 1",
        (task_id,),
    ).fetchone()
    return (found[0] if found else None) or ""


def stale_asks(api, owner="human:ana"):
    return [a for a in asks(api, owner) if a["kind"] == "kpi_stale"]


def test_a_stale_kpi_is_listed_on_the_goals_page_and_files_no_task(api):
    goal_manager(api)
    kpi = post(api, "kpis", {"name": "Unreported measure", "owner": "me", "cadence": "weekly"})["kpi"]
    sync(api)
    assert stale_asks(api) == []
    [item] = [i for i in get(api, "goals/needs-you")["items"] if i["kind"] == "kpi_stale"]
    assert [k["kpi_id"] for k in item["kpis"]] == [kpi["id"]] and "task" not in item


def filed_by_an_older_release(api, kind, ref):
    """An ask of `kind` as an older release filed it: the Strategy Owner's task with its question to Ana."""
    with api.app.state.store.transaction() as c:
        made = person_asks.ask(
            c,
            MANAGER,
            "human:ana",
            "Add a number for Unreported measure",
            "Add it.",
            "Add a number",
            "Why",
            bot=MANAGER,
            lane="company",
        )
        c.execute(
            "INSERT INTO goal_asks (kind, ref, owner, task_id, created_at) VALUES (?, ?, 'human:ana', ?, ?)",
            (kind, ref, made["id"], H.now()),
        )
    return made["id"]


@pytest.mark.parametrize(
    ("kind", "ref", "state"),
    [
        ("kpi_stale", GA.KPIS_REF, "active"),
        ("why", GA.WHY_REF, "active"),
        ("kpi_red", "k1", "active"),
        ("recovery", "k1", "archived"),
        ("kpi_stale", GA.KPIS_REF, "quarantined"),
    ],
)
def test_a_retired_ask_closes_as_tico_with_its_question_even_when_the_strategy_owner_cannot_file_asks(
    api, kind, ref, state
):
    """An ask of a kind nothing files any more (an out-of-date measure, a Why line, an off-track KPI, a recovery) is
    closed by the next pass, with its question, though the Strategy Owner is archived or quarantined."""
    goal_manager(api)
    post(api, "kpis", {"name": "Unreported measure", "owner": "me", "cadence": "weekly"})
    task = filed_by_an_older_release(api, kind, ref)
    with api.app.state.store.read() as c:
        assert person_asks.open_on_task(c, task), "its question waits on Ana"
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bots SET state=? WHERE id=?", (state, MANAGER.removeprefix("bot:")))
    out = sync(api)
    assert out["created"] == [] and task in out["closed"]
    with api.app.state.store.read() as c:
        assert H.task(c, task)["status"] == "closed"
        assert not c.execute("SELECT 1 FROM goal_asks WHERE task_id=?", (task,)).fetchone()
        assert "nothing is waiting on you here any more" in close_note(c, task)
    assert task not in needs_tasks(api, "ana-test")


def bens_proposal(api):
    """A target proposal on Ben's goal, which Ben decides, and its ask."""
    goal_manager(api)
    goal, kpi = goal_with_kpi(api, token="ben-test", owner="ben")
    log(api, kpi["id"], 45, token="ben-test", period_end=H.now())
    with filed_earlier():
        proposal = post(
            api,
            "proposals",
            {
                "kind": "kpi_target",
                "goal_id": goal["id"],
                "kpi_id": kpi["id"],
                "reason": "The deadline cannot be met at this pace",
                "payload": {"kind": "improve", "baseline": 40, "target": 60, "deadline": "2099-12-31"},
            },
            token="ben-test",
        )["proposal"]
    return proposal, proposal_asks(api)


def proposal_asks(api):
    return [a for a in asks(api) if a["kind"] == "proposal"]


def test_a_proposal_asks_whoever_decides_it_and_closes_when_decided(api):
    proposal, [task] = bens_proposal(api)
    assert (task["ref"], task["owner_id"], task["asked"]) == (proposal["id"], MANAGER, "human:ben")
    assert task["id"] in needs_tasks(api, "ben-test")  # its question to him
    assert task["title"] == "Use a new Activation target on Raise activation?"
    [item] = [i for i in get(api, "goals/needs-you", "ben-test")["items"] if i["kind"] == "proposal"]
    assert item["task"]["id"] == task["id"] and item["proposal"]["id"] == proposal["id"]
    assert (item["subject"], item["actions"]) == ({"type": "proposal", "id": proposal["id"]}, ["decide"])
    # The environment owner may decide it too: it stays on their Goals page, without the task, which is Ben's.
    [theirs] = [i for i in get(api, "goals/needs-you")["items"] if i["kind"] == "proposal"]
    assert theirs["proposal"]["id"] == proposal["id"] and "task" not in theirs
    post(api, f"proposals/{proposal['id']}/decide", {"decision": "reject", "note": "Keep it"}, token="ben-test")
    with api.app.state.store.read() as c:
        row = H.task(c, task["id"])
        assert row["status"] == "closed" and "rejected" in close_note(c, task["id"])


def test_a_task_the_person_closed_is_not_asked_again_while_the_cause_stands(api):
    _, [task] = bens_proposal(api)
    with api.app.state.store.transaction() as c:
        H.task_update(c, "human:ana", task["id"], status="closed", note="Not deciding this one")
    sync(api)
    assert [a["id"] for a in proposal_asks(api)] == [task["id"]]
    assert not [i for i in get(api, "goals/needs-you", "ben-test")["items"] if i["kind"] == "proposal"]


def test_a_task_marked_done_while_the_cause_stands_is_asked_again(api):
    _, [task] = bens_proposal(api)
    with api.app.state.store.transaction() as c:
        # The Strategy Owner's task with its question to him: he moves it to Done himself.
        from backend import task_engine as E

        E.move(c, task["id"], E.DONE, "human:ben", "Done", H.task(c, task["id"])["version"])
    sync(api)
    [again] = proposal_asks(api)
    assert again["id"] != task["id"] and again["status"] == "open"
    with api.app.state.store.read() as c:
        assert H.task(c, task["id"])["status"] == "done"  # a Done stands: nothing closes it after it


@pytest.mark.parametrize(
    ("kind", "payload"),
    [
        ("strategy_draft", {"summary": "Acme runs rentals for small landlords."}),
        ("brand_draft", {"sections": {"voice": [{"trait": "plain"}]}}),
    ],
)
def test_a_pending_draft_is_not_asked_again_after_the_strategy_owner_marks_its_task_done(api, kind, payload):
    token = with_strategy_bot(api)
    write(api, vision="Every small landlord runs on bots.")
    proposal = post(api, "proposals", {"kind": kind, "payload": payload}, token=token)["proposal"]
    [task] = proposal_asks(api)
    task_id = task["id"]
    assert (task["ref"], task["owner_id"], task["status"]) == (proposal["id"], MANAGER, "open")
    with api.app.state.store.read() as c:
        version = H.task(c, task_id)["version"]
        [mention] = [m["id"] for m in H.task_comments(c, task_id) if GA._asks(m)]
    post(api, f"tasks/{task_id}/done", {"version": version}, token=token)

    for _ in range(3):
        assert sync(api) == {"created": [], "closed": []}
    [same] = proposal_asks(api)
    assert (same["id"], same["status"]) == (task_id, "done")
    with api.app.state.store.read() as c:
        assert [m["id"] for m in H.task_comments(c, task_id) if GA._asks(m)] == [mention]
    [item] = [i for i in get(api, "goals/needs-you")["items"] if i["kind"] == "proposal"]
    assert (item["proposal"]["id"], item["task"]["id"]) == (proposal["id"], task_id)
    assert task_id in needs_tasks(api, "ana-test")

    post(api, f"proposals/{proposal['id']}/decide", {"decision": "reject"})
    assert not [i for i in get(api, "goals/needs-you")["items"] if i["kind"] == "proposal"]
    assert task_id not in needs_tasks(api, "ana-test")
    assert proposal_asks(api) == []


def test_a_bots_id_never_reaches_the_text_people_read(api):
    """A bot made since ids has a UUID for an id: an ask, a resolved note and a reopen hint name it, not that."""
    bot_id = "0192f0aa-1111-7000-8000-000000000001"
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO bots(id,slug,display_name,state) VALUES(?,'acme-planner','Acme Planner','active')", (bot_id,)
        )
        item = {
            "kind": "proposal",
            "goal_title": "Grow",
            "proposal": {
                "kind": "goal_wording",
                "proposed_by": "bot:" + bot_id,
                "reason": "",
                "payload": {"title": "Grow more"},
            },
        }
        _, body = GA._ask(c, item)
        hint = H.task_reopen_hint(
            c,
            "bot:ops",
            {
                "id": "t1",
                "status": "closed",
                "closed_by_id": "bot:" + bot_id,
                "requester_id": "bot:" + bot_id,
                "owner_id": "bot:ops",
            },
        )
    assert "Acme Planner proposed it" in body and bot_id not in body
    assert "ask Acme Planner to reopen it" in hint and bot_id not in hint


def vision_asks(api):
    return [a for a in asks(api, "human:ana") if a["kind"] == "vision"]


def test_the_vision_ask_closes_once_a_vision_is_saved_not_at_the_next_hourly_pass(api):
    """Acme rc.3 bug 6: "Tell your Strategy Owner what this team is for" stayed in Needs you for up to an hour after
    the owner wrote the vision and published, until the hourly kpi_asks pass."""
    goal_manager(api)
    sync(api)
    [ask] = vision_asks(api)
    assert ask["status"] == "open"
    write(api, sections={"not": "No enterprise deals."})  # the rest of the draft leaves it asked
    assert [a["status"] for a in vision_asks(api)] == ["open"]
    write(api, vision="Every small landlord runs on bots.")
    with api.app.state.store.read() as c:
        row = H.task(c, ask["id"])
        assert (row["status"], row["closed_by_id"]) == ("closed", MANAGER)
        assert close_note(c, ask["id"]) == GA._resolved(c, "vision", "company")
    assert vision_asks(api) == [] and sync(api) == {"created": [], "closed": []}


def test_publishing_a_strategy_with_a_vision_closes_the_vision_ask(api):
    goal_manager(api)
    sync(api)
    [ask] = vision_asks(api)
    add_bet(api)
    write(api, sections={"not": "No enterprise deals."})
    with api.app.state.store.transaction() as c:
        # A vision the draft got without a draft save (an older release, a direct write): publishing settles it.
        c.execute("UPDATE strategy_versions SET vision='Every small landlord runs on bots.' WHERE status='draft'")
    publish(api)
    with api.app.state.store.read() as c:
        assert H.task(c, ask["id"])["status"] == "closed"
    assert vision_asks(api) == []
