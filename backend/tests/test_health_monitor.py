"""The Health System Monitor (backend/health_monitor.py) under Check health (backend/maintenance_steps/check_health.py).

One signal a signature, a resting rule that files no pause or wait with an end ahead, a watermark that asks Decide
nothing when nothing moved, a floor that files bad, production and urgent problems whatever Decide says, the
`health.file` limits with a deferred signature filed once its day has passed, the out-of-band `worker_died` filing
outside those limits, positive clears only, the carried-over registry, and the Owner/Admin preview over allowlisted
snapshots.

Synthetic findings only: the fictional company's install, one computer and a fake Decide.
"""

import importlib.util
import json
from pathlib import Path

import pytest

from backend import decide_groups as DG
from backend import health, health_monitor as HM, hosted_updates, invariants, lifespan_workers, limits
from backend import maintenance as M
from backend import maintenance_health as MH
from backend import replication
from backend import stage_rule_timers as T
from backend.maintenance_steps import check_health
from backend.store import H
from backend.tests.helpers.api import headers
from backend.tests.helpers.goal_manager import BASE
from backend.tests.helpers.onboarding import draft, environment, machine, signed_in  # noqa: F401
from clients import judge as J

PRIVATE = "Acme payroll: move the Q3 salary file"  # a private task's words: never in a signal, snapshot or blob
MIGRATION = Path(__file__).parents[1] / "migrations" / "20261204105251_health_monitor.py"
HM_LIMIT = limits.CEILINGS[HM.FILE_ALL]["day"]


class Decide:
    """A fake Decide: every signal's `file_now` is `word` ("yes", "no"). Notes each call and every blob it was sent."""

    def __init__(self, word="yes", fail=None):
        self.word, self.fail = word, fail
        self.calls, self.blobs = [], []

    def __call__(self, state, questions, label=None):
        self.calls.append(label)
        self.blobs.append(json.dumps(state))
        if self.fail:
            raise self.fail
        parts = DG.split(state, questions)
        mine = [(one, own) for _, one, own in parts] if parts else [(state, {q: q for q in questions})]
        answers = {}
        for _, own in mine:
            for key in own.values():
                answers[key] = {"noul": {"yes": 0.95, "no": 0.05}[self.word]}
        return {"answers": answers, "model": "fake"}


@pytest.fixture
def found(monkeypatch):
    """The code checks' findings for the next runs; the Health page and the production checks read nothing."""
    monkeypatch.setattr(health, "view", lambda c, *a, **k: {"checks": []})
    monkeypatch.setattr(invariants, "CHECKS", [])
    monkeypatch.setattr(hosted_updates, "notice", lambda *a, **k: {})
    monkeypatch.setattr(replication, "status", lambda *a, **k: {})
    items = []
    monkeypatch.setattr(MH, "findings", lambda c, settings, stuck=None: list(items))
    return items


@pytest.fixture
def install(environment):  # noqa: F811 - the onboarding fixture
    api = environment(seed={}, cards=BASE)
    machine(api, label="Acme Mac")
    draft(api)
    api.post("/api/v2/setup/complete", json={}, headers=signed_in())
    return api


def item(check_id, n="", severity=MH.WARN, kind=MH.SETUP, title=None, fix="Agent Ops: fix it.", **extra):
    """A finding as maintenance_health._finding makes it, keyed `<check>:<n>`; `n` is also its signature's subject."""
    key = f"{check_id}:{n}" if n else check_id
    made = MH._finding(key, check_id, kind, title or f"{check_id} finding", PRIVATE, fix, subject=n, severity=severity)
    return made | extra


def step(api, monkeypatch, decide=None):
    """One Check health step as Maintenance runs it, inside a run of its own (Maintenance's wake limits are per run),
    with `decide` as the decision model (None: Decide is off)."""
    store = api.app.state.store
    monkeypatch.setattr(HM, "engine", lambda store: decide)
    ctx = check_health.context(api.app.state.auth, store.settings, store)
    with store.transaction() as c:
        ctx["run_id"] = M._insert(c, "run_now:" + H.new_id(), "run_now", "check_health", H.now())
    try:
        with store.read() as c:
            return check_health.run(c, ctx)
    finally:
        with store.transaction() as c:
            c.execute("UPDATE maintenance_runs SET finished_at=? WHERE id=?", (H.now(), ctx["run_id"]))


def owner(api):
    with api.app.state.store.read() as c:
        return api.app.state.auth.owner_identity(c).actor


def tasks(api):
    with api.app.state.store.read() as c:
        return [
            dict(r)
            for r in c.execute(
                "SELECT id, title, status, owner_id FROM tasks WHERE title LIKE 'Health:%' ORDER BY rowid"
            )
        ]


def wakes(api):
    with api.app.state.store.read() as c:
        return [r[0] for r in c.execute("SELECT body FROM messages WHERE body LIKE 'Health wake:%' ORDER BY rowid")]


def state(api, key, default):
    with api.app.state.store.read() as c:
        row = c.execute("SELECT value FROM registry_metadata WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else default


def a_day_on(api):
    """The Health limits' hits and deferrals moved a day back: what a day's wait leaves."""
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE limit_hits SET at=at-86400001 WHERE action LIKE 'health.%'")
        waiting = {sig: {**d, "retry_after": H.shift(d["retry_after"], days=-1)} for sig, d in HM.deferred(c).items()}
        c.execute("UPDATE registry_metadata SET value=? WHERE key=?", (json.dumps(waiting), HM.DEFERRED_KEY))


# ----------------------------------------------------------------------------- signals and snapshots
def test_places_of_one_signature_are_one_signal_and_snapshots_keep_no_private_text(install, found, monkeypatch):
    found[:] = [item("runner_outdated", title="Computer A is outdated"), item("runner_outdated")]
    found[1] = found[1] | {"key": "runner_outdated:B"}
    decide = Decide("yes")
    step(install, monkeypatch, decide)
    step(install, monkeypatch, decide)
    (snap,) = [s for s in state(install, HM.SNAPSHOTS_KEY, []) if s["signals"] and s["signals"][0].get("task")]
    (signal,) = snap["signals"]
    assert signal["affected_count"] == 2 and signal["keys"] == ["runner_outdated", "runner_outdated:B"]
    assert signal["title"] == MH.MEANING["runner_outdated"]  # the fixed meaning, never a computer's name
    assert set(signal["task"]) == {"id", "signature", "status", "closed_at"}
    kept = json.dumps(state(install, HM.SNAPSHOTS_KEY, []))
    assert PRIVATE not in kept and "Computer A" not in kept
    assert decide.blobs and not any(PRIVATE in blob for blob in decide.blobs)


def test_snapshots_keep_the_newest_ten_each_under_fifty_kb(install, found):
    store = install.app.state.store
    many = [item("acme_check", str(n), title=f"{n:04d} " + "x" * 195) for n in range(400)]
    with store.transaction() as c:
        current = HM.signals(c, many, H.now())
        for n in range(12):
            HM.append_snapshot(c, current, f"mark-{n}", H.now())
    kept = state(install, HM.SNAPSHOTS_KEY, [])
    assert [s["watermark"] for s in kept] == [f"mark-{n}" for n in range(2, 12)]
    assert all(len(json.dumps(s)) <= HM.SNAPSHOT_BYTES for s in kept)
    assert kept[-1]["more"] > 0 and len(kept[-1]["signals"]) + kept[-1]["more"] == 400


# ----------------------------------------------------------------------------- resting
def _paused(api, c):
    c.execute("UPDATE bots SET state='paused' WHERE id='assistant'")
    return item("run_hold", "assistant", severity=MH.BAD) | {"key": "run_hold:assistant"}


def _limited(api, c):
    c.execute(
        "INSERT INTO holds(id, kind, holdable_type, holdable_id, bot_id, action, until_at, created_by_id, created_at, "
        "updated_at) VALUES('hold-1', 'limited', 'bot', 'assistant', 'assistant', 'bot.run', ?, 'keeper', ?, ?)",
        (H.shift(H.now(), hours=2), H.now(), H.now()),
    )
    return item("run_hold", "assistant", severity=MH.BAD) | {"key": "run_hold:assistant"}


def _snoozed(api, c):
    task = H.task_create(c, H.TICO_ACTOR, "Check the launch copy", "x", "bot:assistant", lint=False)
    c.execute(
        "INSERT INTO snoozes(id, task_id, by_id, until_at, created_at) VALUES('snooze-1', ?, 'bot:assistant', ?, ?)",
        (task["id"], H.shift(H.now(), days=1), H.now()),
    )
    return item("check_limited", "x", severity=MH.BAD) | {"key": "check_limited:" + task["id"]}


@pytest.mark.parametrize("pause", [_paused, _limited, _snoozed])
def test_a_pause_or_a_wait_with_an_end_ahead_files_nothing_and_wakes_nobody(install, found, monkeypatch, pause):
    with install.app.state.store.transaction() as c:
        found[:] = [pause(install, c)]
    result = step(install, monkeypatch, Decide("yes"))
    assert result["details"]["resting"] == [found[0]["signature"]]
    assert tasks(install) == [] and result["woke"] == 0 and wakes(install) == []
    with install.app.state.store.read() as c:  # recorded for Health all the same
        assert c.execute("SELECT present FROM health_findings WHERE key=?", (found[0]["key"],)).fetchone()[0] == 1


def test_a_usage_limit_rests_until_its_reset_then_files_and_one_that_outlived_a_reset_files(
    install, found, monkeypatch
):
    ahead = H.shift(H.now(), hours=3)
    found[:] = [item("default_login_limited", "claude", until_at=ahead, outlived=0)]
    step(install, monkeypatch)
    rested = step(install, monkeypatch)  # a noisy check: its second run would file it
    assert rested["details"]["resting"] and tasks(install) == [] and rested["woke"] == 0
    found[:] = [item("default_login_limited", "claude", until_at=H.shift(H.now(), hours=-1), outlived=0)]
    after = step(install, monkeypatch)
    assert len(tasks(install)) == 1 and after["woke"] == 1
    # A reset still ahead, but turns kept stopping on the limit after an earlier reset passed: no wait to trust.
    found[:] = [item("default_login_limited", "codex", until_at=ahead, outlived=MH.LOGIN_LIMITS)]
    step(install, monkeypatch)
    step(install, monkeypatch)
    assert len(tasks(install)) == 2


def test_a_stop_after_an_earlier_reset_passed_counts_as_outliving_it():
    hits = [  # newest first, as out_of_quota_logins reads them
        ("2030-01-07T05:00:00Z", "2030-01-07T09:00:00Z"),
        ("2030-01-07T04:00:00Z", None),
        ("2030-01-07T02:00:00Z", None),
        ("2030-01-07T01:00:00Z", "2030-01-07T03:00:00Z"),
    ]
    assert MH._outlived(hits) == 2  # 04:00 and 05:00 came after the 03:00 reset; 02:00 did not
    assert MH._outlived([("2030-01-07T05:00:00Z", None), ("2030-01-07T01:00:00Z", None)]) == 0


# ----------------------------------------------------------------------------- the watermark
def test_an_unchanged_scan_asks_nothing_and_wakes_nobody_and_a_move_asks_again(install, found, monkeypatch):
    sent = []
    real = MH.file_reports
    monkeypatch.setattr(MH, "file_reports", lambda *a: sent.append(a[-1]) or real(*a))
    found[:] = [item("runner_outdated", "A")]
    decide = Decide("no")
    first = step(install, monkeypatch, decide)  # a noisy check's first run: pending, nothing to ask yet
    second = step(install, monkeypatch, decide)
    assert first["details"]["asked"] == 0 and second["details"]["asked"] == 1 and len(decide.calls) == 1
    assert second["details"]["left_alone"] == [found[0]["signature"]] and tasks(install) == []
    mark = second["details"]["watermark"]
    for _ in range(2):
        same = step(install, monkeypatch, decide)
        assert same["details"]["quiet"] and same["details"]["asked"] == 0 and same["woke"] == 0
        assert same["details"]["watermark"] == mark
    assert len(decide.calls) == 1 and len(sent) == 4  # approved upstream reports are still sent on every run
    # A second computer with it: the signal moved, Decide is asked again, and now files it.
    found.append(item("runner_outdated", "A") | {"key": "runner_outdated:B"})
    decide.word = "yes"
    moved = step(install, monkeypatch, decide)
    assert moved["details"]["asked"] == 1 and len(tasks(install)) == 1 and moved["woke"] == 1
    # A changed fix and a task closed since each move the watermark.
    found[:] = [f | {"fix": "Agent Ops: choose a repository."} for f in found]
    fixed = step(install, monkeypatch, decide)
    assert fixed["details"]["watermark"] != moved["details"]["watermark"]
    person = owner(install)
    with install.app.state.store.transaction() as c:
        H.task_close(c, person, tasks(install)[0]["id"], "Done by hand.")
    closed = step(install, monkeypatch, decide)
    assert closed["details"]["watermark"] != fixed["details"]["watermark"]


# ----------------------------------------------------------------------------- the floor
@pytest.mark.parametrize(
    "decide", [None, Decide(fail=J.JudgeError("unavailable", "down")), Decide("no")], ids=["off", "down", "no"]
)
def test_bad_and_production_problems_file_on_their_first_run_whatever_decide_says(install, found, monkeypatch, decide):
    found[:] = [item("runner_outdated", "A", severity=MH.BAD), item("inv:lease_overdue")]
    result = step(install, monkeypatch, decide)
    assert len(tasks(install)) == 2 and result["woke"] == 1 and result["details"]["asked"] == 0


def test_a_plain_warning_files_when_decide_says_so_or_cannot_say(install, found, monkeypatch):
    found[:] = [item("runner_outdated", "A")]
    step(install, monkeypatch, Decide("no"))
    assert step(install, monkeypatch, Decide("no"))["details"]["left_alone"] and tasks(install) == []
    found[:] = [item("runner_outdated", "B")]
    step(install, monkeypatch, Decide(fail=J.JudgeError("unavailable", "down")))
    step(install, monkeypatch, Decide(fail=J.JudgeError("unavailable", "down")))
    assert [t["title"] for t in tasks(install)] == ["Health: runner_outdated finding"]


# ----------------------------------------------------------------------------- the limits
def test_the_eleventh_problem_waits_for_the_days_limit_and_files_once_it_opens(install, found, monkeypatch):
    found[:] = [item("push_stuck", f"{n:02d}", title=f"Pushes stuck on {n}") for n in range(12)]
    first = step(install, monkeypatch)
    assert len(tasks(install)) == HM_LIMIT and len(first["details"]["deferred"]) == 2
    (wake,) = wakes(install)
    assert wake.endswith("2 more findings waiting for tomorrow's limit.")
    waiting = state(install, HM.DEFERRED_KEY, {})
    assert len(waiting) == 2 and all(d["retry_after"] > H.now() for d in waiting.values())
    again = step(install, monkeypatch)  # the same scan within the day: nothing new, nobody woken
    assert again["details"]["quiet"]
    assert len(tasks(install)) == HM_LIMIT and again["woke"] == 0 and len(wakes(install)) == 1
    a_day_on(install)
    later = step(install, monkeypatch)  # the same scan, nothing in it changed: the waiting two file now
    assert not later["details"]["quiet"]  # their retry_after came, whatever the watermark says
    assert len(tasks(install)) == 12 and state(install, HM.DEFERRED_KEY, {}) == {}


def test_a_dead_worker_files_and_wakes_at_once_with_the_days_health_tasks_used_up(install, found, monkeypatch):
    found[:] = [item("push_stuck", f"{n:02d}", title=f"Pushes stuck on {n}") for n in range(HM_LIMIT + 1)]
    step(install, monkeypatch)
    assert len(tasks(install)) == HM_LIMIT and len(state(install, HM.DEFERRED_KEY, {})) == 1
    store = install.app.state.store
    lifespan_workers.record(store, "inbound", "RuntimeError")
    result = check_health.file_check_now(store, "worker_died")
    assert result["details"]["deferred"] == [] and result["details"]["filed"] == ["inv:worker_died"]
    (died,) = [t for t in tasks(install) if "Background worker stopped" in t["title"]]
    with store.read() as c:  # filing it queued Agent Ops's run on it now, as any task for a bot does
        queued = c.execute(
            "SELECT count(*) FROM jobs j JOIN messages m ON m.id=j.message_id WHERE j.bot_id='botops' "
            "AND json_extract(m.refs, '$.task')=?",
            (died["id"],),
        ).fetchone()[0]
    assert queued >= 1
    # It read that one check only: the problem waiting for the limit is not dropped for it.
    assert len(state(install, HM.DEFERRED_KEY, {})) == 1


# ----------------------------------------------------------------------------- clears
def test_a_task_closes_only_on_a_read_that_found_it_gone(install, found, monkeypatch):
    found[:] = [item("push_stuck", "A")]
    step(install, monkeypatch)
    (task,) = tasks(install)

    def broken(c, settings, stuck=None):
        raise RuntimeError("the reader failed")

    with monkeypatch.context() as m:
        m.setattr(MH, "findings", broken)
        unread = step(install, monkeypatch)
    assert unread["details"]["cleared"] == [] and tasks(install)[0]["status"] == "open"
    found[:] = []
    cleared = step(install, monkeypatch)
    assert tasks(install)[0]["status"] == "closed" and cleared["woke"] == 0
    assert tasks(install)[0]["id"] == task["id"]


# ----------------------------------------------------------------------------- the carried-over registry
def _migrate(api):
    spec = importlib.util.spec_from_file_location("health_monitor_migration", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with api.app.state.store.transaction() as c:
        module.up(c)


def test_an_upgraded_install_keeps_its_open_task_and_its_waiting_wake(install, found, monkeypatch):
    found[:] = [item("push_stuck", "A")]
    step(install, monkeypatch)
    (task,) = tasks(install)
    sig = found[0]["signature"]
    with install.app.state.store.transaction() as c:
        c.execute(
            "INSERT OR REPLACE INTO registry_metadata(key, value) VALUES('health-wake:pending', ?)",
            (json.dumps([task["id"], task["id"], 7]),),
        )
        c.execute("INSERT INTO registry_metadata(key, value) VALUES('health-task:hm-damaged', 'not json')")
    _migrate(install)
    _migrate(install)  # twice changes nothing
    assert state(install, "health-wake:pending", None) == [task["id"]]
    assert state(install, "health-task:hm-damaged", None) is None
    with install.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM stage_rules WHERE id=?", (HM.HEALTH_ID,)).fetchone()[0] == 1
    result = step(install, monkeypatch)
    assert [t["id"] for t in tasks(install)] == [task["id"]] and result["woke"] == 1
    assert len(wakes(install)) == 2 and task["id"] in wakes(install)[-1]
    assert state(install, "health-wake:pending", None) is None
    # A registry row lost: the open task is taken back by its signature, never filed twice.
    with install.app.state.store.transaction() as c:
        c.execute("DELETE FROM registry_metadata WHERE key=?", ("health-task:" + sig,))
    step(install, monkeypatch)
    assert [t["id"] for t in tasks(install)] == [task["id"]]
    assert state(install, "health-task:" + sig, {})["task"] == task["id"]


# ----------------------------------------------------------------------------- the API
def test_the_health_monitor_is_listed_to_teammates_and_previewed_only_by_owner_and_admins(api, monkeypatch):
    store = api.app.state.store
    for token, editable in (("ana-test", True), ("cara-test", False)):
        listed = api.get("/api/v2/monitors?on=system:health", headers=headers(token))
        assert listed.status_code == 200, listed.text
        ((group,),) = [listed.json()["groups"]]
        (monitor,) = group["monitors"]
        assert group["level"] == "system" and monitor["id"] == HM.HEALTH_ID and monitor["can_edit"] is editable
    company = api.get("/api/v2/monitors?on=company:", headers=headers("ana-test")).json()
    assert HM.HEALTH_ID not in json.dumps(company)
    signal = {
        "signature": "hm-000000000001",
        "keys": ["runner_outdated:A"],
        "check_id": "runner_outdated",
        "kind": MH.SETUP,
        "severity": MH.WARN,
        "title": MH.MEANING["runner_outdated"],
        "affected_count": 1,
        "fix_hash": "0" * 12,
        "first_seen": H.now(),
        "last_seen": H.now(),
        "resting": False,
        "urgent": False,
        "is_invariant": False,
    }
    with store.transaction() as c:
        c.execute(
            "INSERT OR REPLACE INTO registry_metadata(key, value) VALUES(?, ?)",
            (HM.SNAPSHOTS_KEY, json.dumps([{"at": H.now(), "watermark": "w1", "signals": [signal], "more": 0}])),
        )
    monkeypatch.setattr(T, "_engine", lambda store: Decide("no"))
    refused = api.post("/api/v2/monitors/system:health/preview", json={}, headers=headers("cara-test"))
    assert refused.status_code == 403, refused.text

    def counts():
        with store.read() as c:
            return [c.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in ("tasks", "messages", "jobs")]

    before = counts()
    r = api.post("/api/v2/monitors/system:health/preview", json={"limit": 10}, headers=headers("ana-test"))
    assert r.status_code == 200, r.text
    (result,) = r.json()["results"]
    assert result["action"] == HM.LEAVE_ALONE and result["signature"] == signal["signature"]
    assert counts() == before
    with store.read() as c:
        (event,) = c.execute("SELECT target, detail FROM events WHERE action='monitor.preview'").fetchall()
    assert event[0] == HM.HEALTH_ID and json.loads(event[1])["on"] == HM.ON
    saved = api.post("/api/v2/monitors/system:health", json={"questions": []}, headers=headers("ana-test"))
    assert saved.status_code in (403, 422), saved.text
