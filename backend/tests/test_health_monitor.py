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


def test_two_signatures_that_share_a_title_each_get_their_own_task(install, found, monkeypatch):
    found[:] = [
        item("push_stuck", "A", severity=MH.BAD, title="Pushes are stuck on A"),
        item("push_stuck", "B", severity=MH.BAD, title="Pushes are stuck on B"),
    ]
    step(install, monkeypatch)
    assert [t["title"] for t in tasks(install)] == ["Health: " + MH.MEANING["push_stuck"]] * 2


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


def test_a_bot_close_acknowledges_nothing(install, found, monkeypatch):
    found[:] = [item("runner_outdated", "A")]
    task = filed(install, monkeypatch)
    with install.app.state.store.transaction() as c:
        seen = c.execute("SELECT version FROM tasks WHERE id=?", (task["id"],)).fetchone()[0]
        H.task_close(c, "bot:" + MH.AGENT_OPS, task["id"], "Looks fine.", seen)
    assert "acked_at" not in reg(install, found[0])
    a_day_on(install)
    step(install, monkeypatch)
    assert len(tasks(install)) == 2


def test_a_completed_health_task_covers_the_same_finding_without_acknowledging_it(install, found, monkeypatch):
    found[:] = [item("runner_outdated", "A")]
    task = filed(install, monkeypatch)
    with install.app.state.store.transaction() as c:
        H.task_move(c, owner(install), task["id"], "done", "Fixed by hand.")
    a_day_on(install)
    result = step(install, monkeypatch)
    assert "acked_at" not in reg(install, found[0])
    assert result["woke"] == 0
    assert [(t["id"], t["status"]) for t in tasks(install)] == [(task["id"], "done")]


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


def test_a_busy_list_a_computer_posts_while_the_step_runs_is_neither_cleared_nor_brought_back(
    install, found, monkeypatch
):
    """A computer's hourly busy list moves no scan fence: what it posts or clears after the step's snapshot stands."""
    store, ask = install.app.state.store, HM.ask

    def post(runner, *names):
        busy = [MH.IdleEntry(name=name, cpu=90, mb=300) for name in names]
        with store.transaction() as c:
            MH.record_idle(c, runner, MH.IdleLoad(sampled_at=H.now(), busy=busy))

    def posted_meanwhile(st, asked):
        post("runner-a")  # runner-a's process is quiet again
        post("runner-b", "process:worker")  # runner-b's is busy now
        return ask(st, asked)

    post("runner-a", "process:worker")
    monkeypatch.setattr(HM, "ask", posted_meanwhile)
    step(install, monkeypatch)
    with store.read() as c:
        rows = c.execute("SELECT key, present FROM health_findings WHERE check_id='local_busy' ORDER BY key").fetchall()
    assert [tuple(r) for r in rows] == [
        ("local_busy:runner-a:process:worker", 0),
        ("local_busy:runner-b:process:worker", 1),
    ]


def test_the_read_again_after_decide_holds_no_write_lock(install, found, monkeypatch):
    """The readers run again after Decide in a snapshot of their own, not inside the write: on a large company they held
    the write lock up to 17 s, with every runner's write waiting behind them."""
    found[:] = [item("queue_idle", "assistant") | {"key": "queue_idle:assistant"}]
    decide = Decide("yes")
    step(install, monkeypatch, decide)  # a plain warning is asked about on its second run
    store, gather, writing = install.app.state.store, check_health.gather, []
    monkeypatch.setattr(
        check_health, "gather", lambda c, ctx: writing.append(len(store.writer.queue)) or gather(c, ctx)
    )
    result = step(install, monkeypatch, decide)
    assert len(decide.calls) == 1 and writing == [0, 0]  # the first read and the read after Decide
    assert result["details"]["asked"] == 1 and len(tasks(install)) == 1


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
