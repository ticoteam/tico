"""The Health System Monitor (backend/health_monitor.py) under Check health (backend/maintenance_steps/check_health.py).

One signal a signature, a resting rule that files no pause or wait with an end ahead, a watermark that asks Decide
nothing when nothing moved, a floor that files bad, production and urgent problems whatever Decide says, the
`health.file` limits with a deferred signature filed once its day has passed, the out-of-band `worker_died` filing
outside those limits, positive clears only, a person's close acknowledging the signal it showed, the scan and Decide
fences, the page twins left to their code checks, the carried-over registry, and no Health preview.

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

PRIVATE = "Acme payroll: move the Q3 salary file"  # a private task's words: never in a signal or a blob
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


# ----------------------------------------------------------------------------- signals
def signals_now(api, found):
    with api.app.state.store.read() as c:
        return HM.signals(c, found, H.now())


def test_places_of_one_signature_are_one_signal_and_decide_reads_no_private_text(install, found, monkeypatch):
    found[:] = [item("runner_outdated", title="Computer A is outdated"), item("runner_outdated")]
    found[1] = found[1] | {"key": "runner_outdated:B"}
    decide = Decide("no")
    step(install, monkeypatch, decide)
    step(install, monkeypatch, decide)
    (signal,) = signals_now(install, found).values()
    assert signal["affected_count"] == 2 and "keys" not in signal
    assert signal["title"] == MH.MEANING["runner_outdated"]  # the fixed meaning, never a computer's name
    assert decide.blobs and not any(PRIVATE in b or "Computer A" in b or "runner_outdated:B" in b for b in decide.blobs)


def test_a_signal_title_is_its_checks_fixed_words_never_a_bot_computer_or_task_name(install, found, monkeypatch):
    found[:] = [
        item("queue_refused", "assistant", title="Morgan's oldest queued job has been refused for over 12 hours"),
        item("check_limited", "task-1", title="Morgan's check on Codex is held by its usage limit"),
        item("page:turns", "runner-1", title="Acme Payroll Mac: 3 turns waiting"),
        item("acme_check", "A", title="Pushes stuck on Acme Payroll"),
    ]
    decide = Decide("no")
    step(install, monkeypatch, decide)
    step(install, monkeypatch, decide)  # the second run asks Decide about each plain warning
    signals = {s["check_id"]: s for s in signals_now(install, found).values()}
    assert signals["queue_refused"]["title"] == MH.MEANING["queue_refused"]
    assert signals["check_limited"]["title"] == MH.MEANING["check_limited"]
    assert signals["page:turns"]["title"] == "Health page check: turns"
    assert signals["acme_check"]["title"] == "acme_check"  # no meaning on record: the check id, not its title
    kept = "".join(decide.blobs)
    assert decide.blobs and "Morgan" not in kept and "Acme Payroll" not in kept
    assert "assistant" not in kept and "runner-1" not in kept and "task-1" not in kept
    # Filed, the task's title is those fixed words too; where it is stays in its body.
    found[:] = [item("queue_refused", "assistant", severity=MH.BAD, title="Morgan's oldest queued job is refused")]
    step(install, monkeypatch, decide)
    (task,) = tasks(install)
    assert task["title"] == "Health: " + MH.MEANING["queue_refused"]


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


def _runner(api):
    with api.app.state.store.read() as c:
        return c.execute("SELECT id FROM runners ORDER BY created_at LIMIT 1").fetchone()[0]


def _login_hold(c, login, until):
    c.execute(
        "INSERT INTO holds(id, kind, holdable_type, holdable_id, until_at, created_by_id, created_at, updated_at) "
        "VALUES(?, 'usage_limit', 'login', ?, ?, 'keeper', ?, ?)",
        ("hold-" + H.new_id(), login, until, H.now(), H.now()),
    )


def _company_paused(api, c):
    c.execute(
        "INSERT INTO holds(id, kind, holdable_type, holdable_id, created_by_id, created_at, updated_at) "
        "VALUES('hold-company', 'paused', 'company', '', 'keeper', ?, ?)",
        (H.now(), H.now()),
    )
    return item("queue_idle", "assistant", severity=MH.BAD) | {"key": "queue_idle:assistant"}


def _bots_login_limited(api, c):
    c.execute(
        "INSERT OR REPLACE INTO assignments(bot, runner_id, generation, updated_at, updated_by) "
        "VALUES('assistant', ?, 1, ?, 't')",
        (_runner(api), H.now()),
    )
    _login_hold(c, f"{_runner(api)}||claude", H.shift(H.now(), hours=2))
    return item("limited_no_fallback", "assistant", severity=MH.BAD) | {"key": "limited_no_fallback:assistant"}


def _check_held(api, c):
    task = H.task_create(c, H.TICO_ACTOR, "Review the launch copy on Codex", "x", "bot:assistant", lint=False)
    c.execute(
        "INSERT INTO registry_metadata(key, value) VALUES(?, ?)",
        ("check-limited:" + task["id"], json.dumps({"runtime": "codex", "until": H.shift(H.now(), hours=2)})),
    )
    return item("check_limited", "x", severity=MH.BAD) | {"key": "check_limited:" + task["id"]}


@pytest.mark.parametrize("wait", [_company_paused, _bots_login_limited, _check_held])
def test_a_company_pause_a_login_limit_and_a_held_check_rest(install, found, monkeypatch, wait):
    with install.app.state.store.transaction() as c:
        found[:] = [wait(install, c)]
    result = step(install, monkeypatch, Decide("yes"))
    assert result["details"]["resting"] == [found[0]["signature"]]
    assert tasks(install) == [] and result["woke"] == 0


def _page(monkeypatch, *checks, offline=None):
    page = {"checks": list(checks), **({"offline": offline} if offline is not None else {})}
    monkeypatch.setattr(health, "view", lambda c, *a, **k: page)


def test_a_page_check_waiting_on_a_login_limit_rests_until_the_hold_ends(install, found, monkeypatch):
    rid = _runner(install)
    plans = {"id": "computer_plan_held", "label": "Computer plans at their limit", "status": "bad"}
    turns = {"id": "turns:" + rid, "label": "Turns", "status": "warn"}
    _page(monkeypatch, plans | {"summary": "1 computer(s) wait for a model plan."}, turns | {"summary": "3 waiting."})
    with install.app.state.store.transaction() as c:
        _login_hold(c, "sub:plan-1|claude", H.shift(H.now(), hours=2))
        _login_hold(c, f"{rid}||claude", H.shift(H.now(), hours=2))
    step(install, monkeypatch)
    rested = step(install, monkeypatch)
    assert len(rested["details"]["resting"]) == 2 and tasks(install) == []
    with install.app.state.store.transaction() as c:
        c.execute("UPDATE holds SET until_at=? WHERE kind='usage_limit'", (H.shift(H.now(), minutes=-1),))
    step(install, monkeypatch)
    assert len(tasks(install)) == 2


def test_a_limited_bot_rests_until_its_providers_reset(install, found, monkeypatch):
    from backend import providers

    store = install.app.state.store
    ahead = H.shift(H.now(), hours=2)
    with store.transaction() as c:
        providers.save(
            c,
            "human:test",
            {
                "expected_revision": providers.load(c)["revision"],
                "enabled": ["anthropic"],
                "runtime": "claude",
                "auto_fallback": True,
            },
            H.now(),
        )
        H.sync_registry(c, {"acme-bot": {"name": "acme-bot", "status": "active"}}, None)
        H.event(
            c,
            H.TICO_ACTOR,
            "attempt.limited",
            "a-1",
            {"bot": "acme-bot", "retry_after": ahead, "provider_reset": True},
        )
        found[:] = [i for i in MH._bot_checks(c, store.settings) if i["check_id"] == "limited_no_fallback"]
    assert found and found[0]["until_at"] == ahead
    step(install, monkeypatch)
    assert step(install, monkeypatch)["details"]["resting"] and tasks(install) == []


def test_a_default_login_past_its_reset_with_no_turn_since_stops_resting_and_files(install, found, monkeypatch):
    from backend.tests.helpers.maintenance_health import turn

    store, rid = install.app.state.store, _runner(install)
    reset = H.shift(H.now(), hours=1)
    quota = {"outcome": "failed", "limited": True, "profile_used": None, "check": "codex", "limit_resets_at": reset}
    for ago in (30, 20):
        turn(install, rid, quota, ago)

    def read():
        with store.read() as c:
            found[:] = [i for i in MH._login_checks(c, store.settings) if rid in i["key"]]

    read()
    step(install, monkeypatch)
    read()
    assert len(found) == 1 and found[0]["until_at"] == reset[:19] + "Z"
    assert step(install, monkeypatch)["details"]["resting"] and tasks(install) == []
    with store.transaction() as c:  # the provider's reset passes, and no turn on the login has completed since
        c.execute(
            "UPDATE attempts SET result=json_set(result, '$.limit_resets_at', ?) WHERE runner_id=?",
            (H.shift(H.now(), minutes=-5), rid),
        )
    read()
    assert len(found) == 1, "the finding stays past the reset, no longer a wait"
    after = step(install, monkeypatch)
    assert after["details"]["resting"] == [] and len(tasks(install)) == 1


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
    # A second computer with it: once it files (its second run), the signal moved, Decide is asked again and files it.
    found.append(item("runner_outdated", "A") | {"key": "runner_outdated:B"})
    decide.word = "yes"
    assert step(install, monkeypatch, decide)["details"]["asked"] == 0  # B's first run: pending, nothing moved yet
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
    assert [t["title"] for t in tasks(install)] == ["Health: " + MH.MEANING["runner_outdated"]]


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


def test_a_signature_with_a_place_still_pending_is_not_cleared(install, found, monkeypatch):
    found[:] = [item("acme_check", "A", severity=MH.BAD)]
    step(install, monkeypatch)
    (task,) = tasks(install)
    # The filed place is gone, but another place of the same signature was just seen (pending, not yet filed).
    found[:] = [item("acme_check", "A") | {"key": "acme_check:B"}]
    result = step(install, monkeypatch)
    assert result["details"]["pending"] == ["acme_check:B"]
    assert result["details"]["cleared"] == ["acme_check:A"] and tasks(install)[0]["status"] == "open"
    assert tasks(install)[0]["id"] == task["id"]


def test_an_offline_finding_held_for_a_silent_computer_keeps_its_task_deferral_and_verdict(install, found, monkeypatch):
    computers = {"id": "computers", "label": "Computers", "status": "bad", "summary": "2 computers offline."}
    _page(monkeypatch, computers, offline={"silent": [], "computers": ["comp-x", "comp-y"], "waiting": []})
    step(install, monkeypatch)
    (task,) = tasks(install)
    with install.app.state.store.read() as c:
        sig = c.execute("SELECT signature FROM health_findings WHERE key='page:computers'").fetchone()[0]
    with install.app.state.store.transaction() as c:
        HM._set(c, HM.DEFERRED_KEY, {sig: {"retry_after": H.shift(H.now(), days=1), "since": H.now()}})
        HM._set(c, HM.VERDICTS_KEY, {sig: {"action": HM.FILE, "mark": "m", "at": H.now()}})
    # comp-x is silent (its own outage) and neither named computer is stuck updating: the aggregate is held for comp-x.
    monkeypatch.setattr(check_health.runner_versions, "stuck", lambda c: {"comp-z": {}})
    _page(monkeypatch, offline={"silent": ["comp-x"], "computers": [], "waiting": []})
    result = step(install, monkeypatch)
    assert result["details"]["held"] == ["page:computers"] and result["details"]["cleared"] == []
    assert tasks(install)[0]["status"] == "open" and tasks(install)[0]["id"] == task["id"]
    assert sig in state(install, HM.DEFERRED_KEY, {}) and sig in state(install, HM.VERDICTS_KEY, {})


def test_two_signatures_that_share_a_title_each_get_their_own_task(install, found, monkeypatch):
    found[:] = [
        item("push_stuck", "A", severity=MH.BAD, title="Pushes are stuck on A"),
        item("push_stuck", "B", severity=MH.BAD, title="Pushes are stuck on B"),
    ]
    step(install, monkeypatch)
    assert [t["title"] for t in tasks(install)] == ["Health: " + MH.MEANING["push_stuck"]] * 2


# ----------------------------------------------------------------------------- the wake and the report limit
def test_a_take_counts_its_day_from_the_runs_clock(install):
    store, now = install.app.state.store, H.now()
    with store.transaction() as c:
        for n in range(HM_LIMIT):
            assert HM.take(c, f"hm-{n:012d}", now)[1] is None
        assert HM.take(c, "hm-later", now)[1] is not None
        assert HM.take(c, "hm-later-2", H.shift(now, days=2))[1] is None


def test_the_wake_says_how_many_wait_for_the_limit_now(install, found, monkeypatch):
    found[:] = [item("push_stuck", "A", severity=MH.BAD)]
    step(install, monkeypatch)
    (task,) = tasks(install)
    with install.app.state.store.transaction() as c:
        HM._set(c, HM.DEFERRED_KEY, {f"hm-{n}": {"retry_after": H.shift(H.now(), days=1)} for n in range(3)})
        text = check_health._wake_text(c, [task["id"]])
    assert text.endswith("3 more findings waiting for tomorrow's limit.")


def test_a_waiting_wake_for_a_task_whose_signal_now_rests_waits_on(install, found, monkeypatch):
    found[:] = [item("run_hold", "assistant", severity=MH.BAD) | {"key": "run_hold:assistant"}]
    step(install, monkeypatch)
    (task,) = tasks(install)
    before = len(wakes(install))
    with install.app.state.store.transaction() as c:
        c.execute("UPDATE bots SET state='paused' WHERE id='assistant'")
        c.execute(
            "INSERT OR REPLACE INTO registry_metadata(key, value) VALUES('health-wake:pending', ?)",
            (json.dumps([task["id"]]),),
        )
    result = step(install, monkeypatch)
    assert result["woke"] == 0 and len(wakes(install)) == before
    assert state(install, "health-wake:pending", None) == [task["id"]]


def test_a_health_reports_room_is_one_per_ok_and_one_a_day_old_is_taken_again(install):
    store, day = install.app.state.store, limits.CEILINGS[HM.REPORT]["day"]

    def charged():
        with store.read() as c:
            return c.execute("SELECT count(*) FROM limit_hits WHERE action=?", (HM.REPORT,)).fetchone()[0]

    with store.transaction() as c:
        assert MH.reserve_report(c, "ok-1") is None and MH.reserve_report(c, "ok-1") is None  # a retry: one charge
    assert charged() == 1
    with store.transaction() as c:  # a day on, the day's room is full: ok-1's old room does not pass
        c.execute("UPDATE limit_hits SET at=at-? WHERE action_id=?", (25 * 3600 * 1000, MH.report_action("ok-1")))
        for n in range(day):
            limits.record(c, f"seed-{n}", {HM.SCOPE: HM.REPORT})
        assert MH.reserve_report(c, "ok-1") is not None


# ----------------------------------------------------------------------------- a person's close, clears and fences
def filed(api, monkeypatch):
    """A plain warning filed as Decide-off files it (its second run), and its task."""
    step(api, monkeypatch)
    step(api, monkeypatch)
    (task,) = [t for t in tasks(api) if t["status"] == "open"]
    return task


def close(api, task_id, who):
    with api.app.state.store.transaction() as c:
        H.task_close(c, who, task_id, "Seen; nothing to do.")


def reg(api, found_item):
    return state(api, HM.TASK_PREFIX + found_item["signature"], {})


def test_a_person_closing_a_health_task_acknowledges_it_until_it_changes_and_a_reopen_takes_it_back(
    install, found, monkeypatch
):
    found[:] = [item("runner_outdated", "A")]
    task = filed(install, monkeypatch)
    assert reg(install, found[0])["fp"] and reg(install, found[0])["gen"] == 0
    close(install, task["id"], owner(install))
    acked = reg(install, found[0])
    assert acked["acked_at"] and acked["acked_fp"] == acked["fp"] and acked["acked_gen"] == 0
    a_day_on(install)
    decide = Decide("yes")
    result = step(install, monkeypatch, decide)
    assert result["details"]["acked"] == [found[0]["signature"]] and decide.calls == []  # not even asked
    assert len(tasks(install)) == 1 and result["woke"] == 0
    with install.app.state.store.transaction() as c:
        H.task_move(c, owner(install), task["id"], "reopen", "Not done after all.")
    assert not {"acked_at", "acked_fp", "acked_gen"} & set(reg(install, found[0]))


@pytest.mark.parametrize("ending", ["bot_close", "done"])
def test_a_bot_close_or_done_acknowledges_nothing(install, found, monkeypatch, ending):
    found[:] = [item("runner_outdated", "A")]
    task = filed(install, monkeypatch)
    with install.app.state.store.transaction() as c:
        if ending == "bot_close":
            seen = c.execute("SELECT version FROM tasks WHERE id=?", (task["id"],)).fetchone()[0]
            H.task_close(c, "bot:" + MH.AGENT_OPS, task["id"], "Looks fine.", seen)
        else:
            H.task_move(c, owner(install), task["id"], "done", "Fixed by hand.")
    assert "acked_at" not in reg(install, found[0])
    a_day_on(install)
    step(install, monkeypatch)
    assert len(tasks(install)) == 2


def test_a_pause_and_a_resume_keep_the_acknowledgment(install, found, monkeypatch):
    found[:] = [item("queue_idle", "assistant") | {"key": "queue_idle:assistant"}]
    task = filed(install, monkeypatch)
    close(install, task["id"], owner(install))
    a_day_on(install)
    with install.app.state.store.transaction() as c:
        c.execute("UPDATE bots SET state='paused' WHERE id='assistant'")
    assert step(install, monkeypatch)["details"]["resting"] == [found[0]["signature"]]
    with install.app.state.store.transaction() as c:
        c.execute("UPDATE bots SET state='active' WHERE id='assistant'")
    resumed = step(install, monkeypatch)
    assert resumed["details"]["acked"] == [found[0]["signature"]] and len(tasks(install)) == 1


def test_one_place_swapped_for_another_files_again_though_the_count_is_the_same(install, found, monkeypatch):
    found[:] = [item("runner_outdated", "A")]
    task = filed(install, monkeypatch)
    close(install, task["id"], owner(install))
    a_day_on(install)
    found[:] = [item("runner_outdated", "A") | {"key": "runner_outdated:B"}]  # A recovered, B started: one place
    step(install, monkeypatch)  # B's first run: pending
    again = step(install, monkeypatch)
    assert again["details"]["acked"] == [] and len(tasks(install)) == 2
    assert reg(install, found[0])["gen"] == 0  # no clear came between: the same incident, a different fingerprint


def test_a_clear_ends_the_acknowledgment_and_a_recurrence_files_again(install, found, monkeypatch):
    found[:] = [item("runner_outdated", "A")]
    task = filed(install, monkeypatch)
    close(install, task["id"], owner(install))
    kept = found[:]
    found[:] = []
    step(install, monkeypatch)
    cleared = reg(install, kept[0])
    assert cleared["gen"] == 1 and cleared["cleared"] and "acked_at" not in cleared
    a_day_on(install)
    found[:] = kept
    step(install, monkeypatch)
    filed_again = step(install, monkeypatch)
    (task_two,) = [t for t in tasks(install) if t["status"] == "open"]
    assert filed_again["details"]["acked"] == [] and task_two["id"] != task["id"]
    assert reg(install, kept[0])["gen"] == 1 and reg(install, kept[0])["task"] == task_two["id"]


def test_the_floor_files_whatever_a_person_acknowledged(install, found, monkeypatch):
    found[:] = [item("inv:lease_overdue")]
    step(install, monkeypatch)
    (task,) = tasks(install)
    close(install, task["id"], owner(install))
    assert reg(install, found[0])["acked_at"]
    a_day_on(install)
    step(install, monkeypatch)
    assert len(tasks(install)) == 2


def test_an_unread_reader_neither_clears_nor_ends_the_acknowledgment(install, found, monkeypatch):
    found[:] = [item("runner_outdated", "A")]
    task = filed(install, monkeypatch)
    close(install, task["id"], owner(install))

    def broken(c, settings, stuck=None):
        raise RuntimeError("the reader failed")

    with monkeypatch.context() as m:
        m.setattr(MH, "findings", broken)
        unread = step(install, monkeypatch)
    assert unread["details"]["cleared"] == []
    assert reg(install, found[0])["acked_at"] and reg(install, found[0])["gen"] == 0
    a_day_on(install)
    back = step(install, monkeypatch)
    assert back["details"]["acked"] == [found[0]["signature"]] and len(tasks(install)) == 1


def test_a_close_while_a_scan_is_in_flight_stands_over_that_scans_clear(install, found, monkeypatch):
    found[:] = [item("runner_outdated", "A")]
    task = filed(install, monkeypatch)
    sig, kept = found[0]["signature"], found[:]
    real = HM.ask

    def closing(store, asked, **kw):  # between the scan's read and its write
        close(install, task["id"], owner(install))
        return real(store, asked, **kw)

    found[:] = []  # the scan reads the problem gone
    monkeypatch.setattr(HM, "ask", closing)
    stale = step(install, monkeypatch)
    monkeypatch.setattr(HM, "ask", real)
    assert stale["details"]["fenced"] == [sig]
    held = reg(install, kept[0])
    assert held["acked_at"] and held["gen"] == 0 and not held["cleared"]
    later = step(install, monkeypatch)  # a scan that read after the close clears it
    assert later["details"]["fenced"] == [] and reg(install, kept[0])["gen"] == 1


def test_a_scan_another_scan_wrote_after_writes_nothing(install, found, monkeypatch):
    found[:] = [item("push_stuck", "A")]
    real, store = HM.ask, install.app.state.store

    def overtaken(store_, asked, **kw):  # a diagnostic pass reads and writes while this scan waits on Decide
        check_health.run_once(store, install.app.state.auth, store.settings)
        return real(store_, asked, **kw)

    monkeypatch.setattr(HM, "ask", overtaken)
    result = step(install, monkeypatch)
    assert result["status"] == "skipped" and result["details"]["stale"]
    assert len(tasks(install)) == 1  # the diagnostic pass filed it once; the overtaken scan wrote nothing


def test_a_decide_answer_about_a_signal_that_moved_since_is_not_kept(install, found, monkeypatch):
    found[:] = [item("queue_idle", "assistant") | {"key": "queue_idle:assistant"}]
    decide = Decide("no")
    step(install, monkeypatch, decide)
    real = HM.ask

    def pausing(store, asked, **kw):  # the bot is paused while Decide judges it active
        answers = real(store, asked, **kw)
        with store.transaction() as c:
            c.execute("UPDATE bots SET state='paused' WHERE id='assistant'")
        return answers

    monkeypatch.setattr(HM, "ask", pausing)
    moved = step(install, monkeypatch, decide)
    assert len(decide.calls) == 1 and moved["details"]["resting"] == [found[0]["signature"]]
    assert found[0]["signature"] not in state(install, HM.VERDICTS_KEY, {})


def test_the_page_twins_clear_and_leave_the_code_task_and_the_bug_report(install, found, monkeypatch):
    refused = {"id": "queue_refused", "label": "Queued work refused", "status": "bad", "summary": "Queued jobs."}
    latency = {"id": "runner_route_latency", "label": "Runner requests", "status": "bad", "summary": "Slow."}
    _page(monkeypatch, refused, latency)
    found[:] = [
        item("queue_refused", severity=MH.BAD) | {"key": "queue_refused:assistant"},
        item("runner_route_latency", kind=MH.BUG, severity=MH.BAD),
    ]
    with monkeypatch.context() as m:  # an older version read both page lines too
        m.setattr(check_health, "PAGE_LEFT_OUT", {"invariant"})
        legacy = step(install, monkeypatch)
    assert legacy["details"]["reports_due"] == [found[1]["signature"]]
    assert set(legacy["details"]["filed"]) >= {"page:queue_refused", "page:runner_route_latency"}
    assert len(tasks(install)) == 3
    now = step(install, monkeypatch)
    assert sorted(now["details"]["cleared"]) == ["page:queue_refused", "page:runner_route_latency"]
    (still,) = [t for t in tasks(install) if t["status"] == "open"]
    assert still["id"] == reg(install, found[0])["task"]  # the code check's queue_refused task
    with install.app.state.store.read() as c:
        row = c.execute("SELECT present, pending FROM health_findings WHERE key='runner_route_latency'").fetchone()
    assert tuple(row) == (1, 0)  # the bug report's finding stays, and with it the report path


def test_closing_a_task_whose_problem_already_cleared_acknowledges_no_recurrence(install, found, monkeypatch):
    found[:] = [item("runner_outdated", "A")]
    task = filed(install, monkeypatch)
    person = owner(install)
    with install.app.state.store.transaction() as c:  # a person wrote on it: a clear leaves it open for them
        H.task_comment(c, person, task["id"], "Looking at this.")
    kept, found[:] = found[:], []
    step(install, monkeypatch)
    assert tasks(install)[0]["status"] == "open" and reg(install, kept[0])["cleared"]
    close(install, task["id"], person)
    assert "acked_at" not in reg(install, kept[0])
    a_day_on(install)
    found[:] = kept
    step(install, monkeypatch)
    step(install, monkeypatch)
    assert len(tasks(install)) == 2


def test_a_swapped_place_the_task_never_showed_is_not_acknowledged_by_its_close(install, found, monkeypatch):
    found[:] = [item("runner_outdated", "A", title="Computer A is outdated")]
    task = filed(install, monkeypatch)
    shown_a = reg(install, found[0])["fp"]
    found[:] = [item("runner_outdated", "A", title="Computer B is outdated") | {"key": "runner_outdated:B"}]
    step(install, monkeypatch)  # A gone, B pending: nothing filed changes on the task
    with monkeypatch.context() as m:  # B filed, but the comment that would show it cannot be written
        m.setattr(check_health, "_comment", lambda *a, **k: False)
        step(install, monkeypatch)
    assert reg(install, found[0])["fp"] == shown_a
    close(install, task["id"], owner(install))
    a_day_on(install)
    step(install, monkeypatch)
    assert len(tasks(install)) == 2


def test_a_swapped_place_is_shown_on_the_open_task_before_its_close_can_acknowledge_it(install, found, monkeypatch):
    found[:] = [item("runner_outdated", "A", title="Computer A is outdated")]
    task = filed(install, monkeypatch)
    found[:] = [item("runner_outdated", "A", title="Computer B is outdated") | {"key": "runner_outdated:B"}]
    step(install, monkeypatch)
    step(install, monkeypatch)
    with install.app.state.store.read() as c:
        said = [
            r[0]
            for r in c.execute(
                "SELECT body FROM messages WHERE json_extract(refs,'$.task')=? AND body LIKE 'Now on 1 place%'",
                (task["id"],),
            )
        ]
    assert len(said) == 1 and "Computer B is outdated" in said[0]
    close(install, task["id"], owner(install))
    a_day_on(install)
    assert step(install, monkeypatch)["details"]["acked"] == [found[0]["signature"]] and len(tasks(install)) == 1


def test_a_reopen_while_a_scan_is_in_flight_keeps_the_reopened_task_and_its_finding(install, found, monkeypatch):
    found[:] = [item("runner_outdated", "A")]
    task = filed(install, monkeypatch)
    with install.app.state.store.transaction() as c:
        seen = c.execute("SELECT version FROM tasks WHERE id=?", (task["id"],)).fetchone()[0]
        H.task_close(c, "bot:" + MH.AGENT_OPS, task["id"], "Looks fine.", seen)
    sig, real = found[0]["signature"], HM.ask

    def reopening(store, asked, **kw):  # between the scan's read (problem gone) and its write
        with store.transaction() as c:
            H.task_move(c, owner(install), task["id"], "reopen", "Still broken.")
        return real(store, asked, **kw)

    found[:] = []
    monkeypatch.setattr(HM, "ask", reopening)
    stale = step(install, monkeypatch)
    monkeypatch.setattr(HM, "ask", real)
    assert stale["details"]["fenced"] == [sig] and stale["details"]["cleared"] == []
    assert tasks(install)[0]["status"] == "open"
    with install.app.state.store.read() as c:
        assert c.execute("SELECT present FROM health_findings WHERE key='runner_outdated:A'").fetchone()[0] == 1


def test_a_diagnostic_pass_that_sees_a_warning_clear_drops_its_verdict(install, found, monkeypatch):
    found[:] = [item("runner_outdated", "A")]
    decide = Decide("no")
    step(install, monkeypatch, decide)
    assert step(install, monkeypatch, decide)["details"]["left_alone"] and len(decide.calls) == 1
    kept, found[:] = found[:], []
    store = install.app.state.store
    check_health.run_once(store, install.app.state.auth, store.settings)
    assert state(install, HM.VERDICTS_KEY, {}) == {}
    found[:] = kept
    step(install, monkeypatch, decide)
    step(install, monkeypatch, decide)
    assert len(decide.calls) == 2  # asked again, not left alone on the old answer


def test_a_swapped_place_beyond_ten_is_named_on_the_open_task(install, found, monkeypatch):
    def place(n):
        return item("runner_outdated", "A", title=f"Computer {n:02d} is outdated") | {
            "key": f"runner_outdated:C{n:02d}"
        }

    found[:] = [place(n) for n in range(1, 12)]
    task = filed(install, monkeypatch)
    found[:] = [place(n) for n in range(1, 11)] + [place(12)]
    step(install, monkeypatch)  # C12 pending
    step(install, monkeypatch)  # C12 filed -> comment names every place, including C12
    with install.app.state.store.read() as c:
        said = [
            r[0]
            for r in c.execute(
                "SELECT body FROM messages WHERE json_extract(refs,'$.task')=? AND body LIKE 'Also on 11 places%'",
                (task["id"],),
            )
        ]
    assert len(said) == 1 and "Computer 12 is outdated" in said[0] and "more" not in said[0]


def test_a_fenced_pass_keeps_offline_aggregate_computer_list(install, found, monkeypatch):
    page_finding = {
        **item("page:computers", "A", title="Computer runner-a is offline"),
        "key": "page:computers",
        "signature": "page:computers",
        "check_id": "page:computers",
    }
    found[:] = [page_finding]
    store, auth = install.app.state.store, install.app.state.auth
    ctx = check_health.context(auth, store.settings, store)
    notes_seen = {"offline": {"silent": [], "named": {"page:computers": ["runner-a"]}, "stuck": []}}
    with store.transaction() as c:
        check_health.apply(c, ctx, 1, [page_finding], notes_seen, record=True)
        check_health.apply(c, ctx, 1, [page_finding], notes_seen, record=True)
    (task,) = tasks(install)
    with store.transaction() as c:
        seen = c.execute("SELECT version FROM tasks WHERE id=?", (task["id"],)).fetchone()[0]
        H.task_close(c, "bot:" + MH.AGENT_OPS, task["id"], "Looks fine.", seen)
        read = HM.fence(c)
        # Reopen after the scan read -> signature is fenced on this pass while runner-a is silent.
        H.task_move(c, owner(install), task["id"], "reopen", "Still offline.")
        notes_silent = {"offline": {"silent": ["runner-a"], "named": {}, "stuck": []}}
        fenced_res = check_health.apply(c, ctx, 1, [], notes_silent, record=True, read=read)
        assert fenced_res["details"]["fenced"] == ["page:computers"]
        # Next scan (un-fenced) still knows page:computers named runner-a and holds it instead of clearing.
        next_res = check_health.apply(c, ctx, 1, [], notes_silent, record=True)
        assert next_res["details"]["held"] == ["page:computers"] and next_res["details"]["cleared"] == []
    assert tasks(install)[0]["status"] == "open"


def test_a_source_that_clears_during_decide_does_not_save_a_leave_alone_verdict(install, found, monkeypatch):
    found[:] = [item("runner_outdated", "A")]
    decide = Decide("no")
    step(install, monkeypatch, decide)  # pass 1: pending (not asked yet)
    real_ask = HM.ask

    def clearing_during_decide(store, asked, **kw):
        answers = real_ask(store, asked, **kw)
        found[:] = []  # source recovers while Decide is in flight
        return answers

    monkeypatch.setattr(HM, "ask", clearing_during_decide)
    res = step(install, monkeypatch, decide)
    monkeypatch.setattr(HM, "ask", real_ask)
    assert res["details"]["left_alone"] == [] and state(install, HM.VERDICTS_KEY, {}) == {}
    with install.app.state.store.read() as c:
        assert c.execute("SELECT present FROM health_findings WHERE key='runner_outdated:A'").fetchone()[0] == 0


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


def test_health_monitor_owns_tags_wake_queue_and_registry_state(install):
    assert HM.tag_of("push_stuck") == "urgent"
    assert HM.tag_of("inv:worker_died") == "urgent"
    assert HM.tag_of("page:disk:runner-1") == "noisy"
    assert HM.tag_of("unknown_check") == "noisy"
    assert check_health.TAGS is HM.TAGS and check_health.tag_of is HM.tag_of and check_health.WAKE_KEY == HM.WAKE_KEY
    with install.app.state.store.transaction() as c:
        assert HM.wake_waiting(c) == []
        HM.set_wake_waiting(c, ["t1", "t2"])
        assert HM.wake_waiting(c) == ["t1", "t2"]
        HM.set_wake_waiting(c, [])
        assert HM.wake_waiting(c) == []
        assert c.execute("SELECT 1 FROM registry_metadata WHERE key=?", (HM.WAKE_KEY,)).fetchone() is None
        HM.save_registry(c, "sig:a", {"task": "t1", "count": 2})
        assert HM.registry(c, "sig:a") == {"task": "t1", "count": 2}
        assert "sig:a" in HM.registered_signatures(c)
        HM.save_offline_state(c, {"page:computers": ["c1"]})
        assert HM.offline_state(c) == {"page:computers": ["c1"]}


# ----------------------------------------------------------------------------- the API
def test_the_health_monitor_is_listed_to_teammates_and_has_no_preview(api, monkeypatch):
    store = api.app.state.store
    for token, editable in (("ana-test", True), ("cara-test", False)):
        listed = api.get("/api/v2/monitors?on=system:health", headers=headers(token))
        assert listed.status_code == 200, listed.text
        ((group,),) = [listed.json()["groups"]]
        (monitor,) = group["monitors"]
        assert group["level"] == "system" and monitor["id"] == HM.HEALTH_ID and monitor["can_edit"] is editable
    company = api.get("/api/v2/monitors?on=company:", headers=headers("ana-test")).json()
    assert HM.HEALTH_ID not in json.dumps(company)
    monkeypatch.setattr(T, "_engine", lambda store: Decide("no"))
    for token in ("ana-test", "cara-test"):
        refused = api.post("/api/v2/monitors/system:health/preview", json={}, headers=headers(token))
        assert refused.status_code == 422 and refused.json()["error"]["code"] == "not_previewable", refused.text
    with store.read() as c:
        assert c.execute("SELECT count(*) FROM events WHERE action='monitor.preview'").fetchone()[0] == 0
    saved = api.post("/api/v2/monitors/system:health", json={"questions": []}, headers=headers("ana-test"))
    assert saved.status_code in (403, 422), saved.text
