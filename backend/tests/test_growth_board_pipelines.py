"""The Growth page reads tests in the Growth pipelines (backend/modules/growth/growth_numbers.py _markers): a task in
Growth Experiments (Ideas, Building, Running) or Growth Monitoring (Watching, Slipping) marks the charts when it starts
and finishes, with or without the older stage labels. Success Experiments does not count. Examples use Acme, a home-cleaning company; synthetic rows only."""

import json

from backend import pipeline_settings as PS
from backend import task_engine as E
from backend.store import H
from backend.tests.helpers import engine as X
from backend.tests.helpers.api import get, headers, post, put

ANA = "human:ana"
OWNER = "bot:ops"
IDEAS, BUILDING, RUNNING = "growth-experiments-ideas", "growth-experiments-building", "growth-experiments-running"
WATCHING, SLIPPING = "growth-monitoring-watching", "growth-monitoring-slipping"


def _set_up(c):
    """Setup finished and the presets made, so the company has the Growth and Success pipelines."""
    record = {"answers": {"software_product": "no"}, "completed": H.now()}
    c.execute(
        "INSERT INTO registry_metadata VALUES('onboarding',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (json.dumps(record),),
    )
    X.bot(c, "ops")
    PS.ensure_presets(c)


def _filed(c, title, pipeline, stage=None, labels=(), private=None):
    return H.task_create(
        c,
        ANA,
        title,
        "Try it.",
        OWNER,
        pipeline=pipeline,
        stage=stage,
        labels=list(labels),
        private=private,
        lint=False,
    )["id"]


def _move(c, task_id, to, why="Moving it on"):
    return E.move(c, task_id, to, ANA, why, seen_version=E.task(c, task_id)["version"])


def test_a_move_into_running_starts_a_test_and_done_or_closed_finishes_it_with_its_result(api):
    """AC-6, AC-7, AC-8: Building to Running starts (and again after a move back); Done finishes as kept with its
    result tag; Closed finishes as dropped; filing straight into Running starts; a Success task and a restore mark
    nothing."""
    with api.app.state.store.transaction() as c:
        _set_up(c)
        failed = _filed(c, "Pricing headline", "growth-experiments", BUILDING, labels=["channel:cro"])
        _move(c, failed, RUNNING)
        _move(c, failed, BUILDING, "Copy needs another pass")
        _move(c, failed, RUNNING)
        H.task_update(c, ANA, failed, labels=["channel:cro", "result:failed"])
        _move(c, failed, E.DONE, "Measured: no lift")
        stopped = _filed(c, "Door hangers", "growth-experiments", RUNNING)
        _move(c, stopped, E.CLOSED, "Stopped: printer fell through")
        kept = _filed(c, "Weekend discount", "growth-experiments", RUNNING)
        _move(c, kept, E.DONE, "Measured")
        other = _filed(c, "Onboarding call", "success-experiments", "success-experiments-building")
        _move(c, other, "success-experiments-running")
        _move(c, other, E.CLOSED, "Not worth it")
    found = get(api, "growth/numbers")["markers"]
    got = sorted((m["task_id"], m["kind"], m["outcome"], m["result"], tuple(m["channels"])) for m in found)
    assert got == sorted(
        [
            (failed, "started", None, None, ("cro",)),
            (failed, "started", None, None, ("cro",)),
            (failed, "finished", "kept", "failed", ("cro",)),
            (stopped, "started", None, None, ()),
            (stopped, "finished", "dropped", None, ()),
            (kept, "started", None, None, ()),
            (kept, "finished", "kept", None, ()),
        ]
    )


def test_a_test_with_both_a_running_stage_and_a_running_label_starts_once(api):
    """A task with both forms counts once and its pipeline stage wins: filed into Running with growth:running, or
    moved into Running and labelled idea:live later, gives one start. A label-only idea still starts by its label."""
    with api.app.state.store.transaction() as c:
        _set_up(c)
        filed = _filed(c, "Pricing headline", "growth-experiments", RUNNING, labels=["growth:running"])
        moved = _filed(c, "Door hangers", "growth-experiments", BUILDING)
        _move(c, moved, RUNNING)
        H.task_update(c, ANA, moved, labels=["idea:live"])
        labelled = H.task_create(c, ANA, "Weekend discount", "Try it.", OWNER, labels=["idea:on-deck"], lint=False)
        labelled = labelled["id"]
        H.task_update(c, ANA, labelled, labels=["idea:live"])
    found = get(api, "growth/numbers")["markers"]
    starts = sorted(m["task_id"] for m in found if m["kind"] == "started")
    assert starts == sorted([filed, moved, labelled])


def test_a_test_restored_from_the_trash_does_not_finish_or_start_again(api):
    with api.app.state.store.transaction() as c:
        _set_up(c)
        tid = _filed(c, "Pricing headline", "growth-experiments", RUNNING)
        _move(c, tid, E.CLOSED, "Stopped")
    before = [(m["kind"], m["outcome"]) for m in get(api, "growth/numbers")["markers"] if m["task_id"] == tid]
    assert sorted(before) == [("finished", "dropped"), ("started", None)]
    post(api, f"tasks/{tid}/delete", {})
    r = api.post(f"/api/v2/tasks/{tid}/restore", headers=headers("ana-test"), json={})
    assert r.status_code == 200, r.text
    after = [(m["kind"], m["outcome"]) for m in get(api, "growth/numbers")["markers"] if m["task_id"] == tid]
    assert sorted(after) == sorted(before)
