"""Check health (backend/maintenance_steps/check_health.py) and the Tico bug path (backend/maintenance_health.py).

Each run reads the code checks, the production checks, the Health page's warn and bad checks, and files
what they find as the tags say: an urgent problem at once, a noisy one on its second run. One Agent Ops task per problem however
many computers have it: a repeat adds to its count, a problem that clears closes its task (one a person wrote on gets a cleared
comment that wakes Agent Ops instead), and a closed task is replaced by a new one when the problem returns. A Tico bug goes
to the Tico team once (a comment when it comes back worse), or as a support approval a person reads first while the team
rule is off. Check health never writes to a person.
"""

import calendar
import json
import time
from types import SimpleNamespace
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from backend import (
    bot_settings as BS,
    diagnostics,
    flight,
    health,
    hosted_updates,
    invariants,
    limits,
    maintenance as M,
    maintenance_health as MH,
    maintenance_limits as L,
    providers,
    replication,
    routines,
    task_asks,
    task_engine as TE,
)
from backend.modules.support import support
from backend.enqueue import enqueue_stored
from backend.maintenance_steps import check_health
from backend.store import H, Problem
from backend.tests.helpers.api import get, headers  # noqa: F401  (fixture)
from backend.tests.helpers.goal_manager import BASE
from backend.tests.helpers.onboarding import draft, environment, machine, signed_in  # noqa: F401
from backend.tests.helpers.support import FakeHQ
from backend.tests.helpers.maintenance_health import turn


def test_team_health_is_readable_by_ops_bots_and_reports_by_admins(api, monkeypatch):
    from backend.tests.helpers.automation_api import as_bot

    monitor, botops, peer = (as_bot(api, slug) for slug in ("health-monitor", "botops", "ops"))
    with api.app.state.store.transaction() as c:
        c.execute("INSERT INTO service_health(service,last_error) VALUES('Acme service','Needs attention')")
    for token in (monitor, botops, "ben-test"):
        page = get(api, "health", token)
        assert page["audience"] == "admin"
        assert any(row["service"] == "Acme service" for row in page["services"])
        assert any(row["service"] == "Acme service" for row in get(api, "health/issues", token)["services"])
        assert "findings" in get(api, "health/findings", token)
    assert get(api, "health", peer)["services"] == []
    assert get(api, "health/issues", peer)["services"] == []
    for token in (peer, "cara-test"):
        get(api, "health/findings", token, expected=403)

    # Exercise report authorization without sending a ticket to HQ.
    class Support:
        def require_on(self, settings):
            pass

    monkeypatch.setattr(api.app.state, "support", Support())
    monkeypatch.setattr(MH, "report", lambda store, support, auth, settings, who, key: {"actor": who.actor})
    path = "/api/v2/health/findings/acme/report"
    for token, actor in ((monitor, "bot:health-monitor"), (botops, "bot:botops"), ("ben-test", "human:ben")):
        response = api.post(path, headers=headers(token), json={})
        assert response.status_code == 200 and response.json()["actor"] == actor
    assert api.post(path, headers=headers(peer), json={}).status_code == 403


HM_SLUG = "health-monitor"  # the retired Health Monitor's slug
CANARY = "Acme Payroll Mac"  # a computer's label: local, never in a report
SECRET_BOT = "acme-payroll-bot"


def _readers(monkeypatch):
    monkeypatch.setattr(health, "view", lambda c, *a, **k: {"checks": []})
    monkeypatch.setattr(invariants, "CHECKS", [])
    monkeypatch.setattr(hosted_updates, "notice", lambda *a, **k: {})
    monkeypatch.setattr(replication, "status", lambda *a, **k: {})


def _code_findings(monkeypatch):
    _readers(monkeypatch)
    items = []
    monkeypatch.setattr(MH, "findings", lambda c, settings, stuck=None: list(items))
    return items


@pytest.fixture
def readers(monkeypatch):
    """Only the findings a test sets: the Health page and the production checks read nothing here."""
    _readers(monkeypatch)


@pytest.fixture
def code_findings(monkeypatch, readers):
    """The code checks' findings for the next runs: the test replaces the list's contents."""
    return _code_findings(monkeypatch)


def built(environment):
    """A signed-in install with one computer. Agent Ops is active: the test environment seeds it."""
    api = environment(seed={}, cards=BASE)
    runner = machine(api, label=CANARY)
    draft(api)
    api.post("/api/v2/setup/complete", json={}, headers=signed_in())
    return api, runner


def item(check_id, key=None, title=None, kind=MH.SETUP, severity=MH.WARN, subject=""):
    """A code check's finding as MH._finding makes it, keyed by `key` (default: its check id)."""
    return MH._finding(
        key or check_id,
        check_id,
        kind,
        title or f"{check_id} finding",
        f"{check_id} detail.",
        "Agent Ops: fix it.",
        subject=subject,
        severity=severity,
    )


def run(api, when=None, settings=None):
    """One lifecycle pass inside a claimed Maintenance run. `when` overrides the readers' and lifecycle's time."""
    store, auth = api.app.state.store, api.app.state.auth
    ctx = check_health.context(auth, settings or store.settings, store)
    if when is not None:
        ctx["now"] = when
    with store.transaction() as c:
        ctx["run_id"] = M._insert(c, "run_now:" + H.new_id(), "run_now", "check_health", H.now())
    try:
        with store.read_transaction() as r:
            checked, found, notes = check_health.gather(r, ctx)
        with store.transaction() as c:
            return check_health.apply(c, ctx, checked, found, notes)
    finally:
        with store.transaction() as c:
            c.execute("UPDATE maintenance_runs SET finished_at=? WHERE id=?", (H.now(), ctx["run_id"]))


def file_due(api, result):
    """The Tico bug reports a run asked for, filed outside the lifecycle's transaction."""
    app, store = api.app, api.app.state.store
    return MH.file_reports(store, app.state.auth, store.settings, app.state.support, result["details"]["reports_due"])


def keys(api, settings=None, check=None):
    """The keys of the findings the code checks see now (Check health's reader), all of them or one check's."""
    with api.app.state.store.read() as c:
        found = MH.findings(c, settings or api.app.state.store.settings)
    return sorted(i["key"] for i in found if check is None or i["check_id"] == check)


def agent_ops_tasks(api):
    """The tasks Check health opened: one per problem, owned by Agent Ops."""
    with api.app.state.store.read() as c:
        return [
            dict(r)
            for r in c.execute(
                "SELECT id,title,owner_id,status FROM tasks WHERE title LIKE 'Health:%' ORDER BY created_at"
            )
        ]


def said(api, task_id, start):
    """The messages on a task that begin with `start` (Check health's comments)."""
    with api.app.state.store.read() as c:
        rows = c.execute(
            "SELECT m.body FROM messages m JOIN tasks t ON t.conversation_id=m.conversation_id "
            "WHERE t.id=? AND m.body LIKE ? ORDER BY m.created_at",
            (task_id, start + "%"),
        ).fetchall()
    return [r["body"] for r in rows]


def registry(api, check_id):
    """Check health's record for a finding's signature: its task, its count, when it last commented."""
    with api.app.state.store.read() as c:
        row = c.execute(
            "SELECT value FROM registry_metadata WHERE key=?", ("health-task:" + MH.signature(check_id),)
        ).fetchone()
    return json.loads(row["value"]) if row else {}


def open_approvals(api, kind):
    """The OKs asked for reports of `kind` (support: subject support:<key>) still waiting for their person."""
    with api.app.state.store.read() as c:
        rows = c.execute("SELECT requirement_id FROM ok_grants WHERE subject LIKE ?", (kind + ":%",)).fetchall()
        return [{"id": r[0]} for r in rows if task_asks.standing(c, r[0]) == task_asks.WAITING]


def answer_report(api, rid, ok=True):
    """The owner answers a report's OK through the real routes: OK from its preview, or a send back."""
    from backend import task_asks

    with api.app.state.store.read() as c:
        tid = task_asks.task_of(c, rid)
    if not ok:
        r = api.post(f"/api/v2/tasks/{tid}/asks/{rid}/answer", json={"value": "no", "note": "No."}, headers=signed_in())
        assert r.status_code == 200, r.text
        return
    shown = api.get(f"/api/v2/oks/{rid}", headers=signed_in())
    assert shown.status_code == 200, shown.text
    r = api.post(
        f"/api/v2/tasks/{tid}/asks/{rid}/ok", json={"shown_hash": shown.json()["shown_hash"]}, headers=signed_in()
    )
    assert r.status_code == 200, r.text


def set_rule(api, reports):
    """The team rule: whether a Tico bug goes to the Tico team without a person's approval first."""
    api.put("/api/v2/access/rules", json={"health_monitor_reports": reports}, headers=signed_in())


def set_agent_ops(api, state):
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bots SET state=? WHERE id='botops'", (state,))


def runner_errors(api, runner, lines):
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE runner_states SET readiness=? WHERE runner_id=?",
            (json.dumps({"schema_version": 1, "bots": {}, "recent_errors": lines}), runner["runner_id"]),
        )


STREAM = [
    "2026-10-14T10:0%dZ Tico runner: event stream lost (ReadTimeout); polling until it is back" % i for i in range(3)
]


@pytest.fixture
def hq(monkeypatch):
    fake = FakeHQ()
    monkeypatch.setattr(support, "TRANSPORT", httpx.MockTransport(fake))
    for name in ("TICO_SUPPORT", "TICO_TELEMETRY", "DO_NOT_TRACK", "TICO_HQ_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TICO_VERSION", "0.3.45")
    return fake


def finding(api, key):
    with api.app.state.store.read() as c:
        return dict(c.execute("SELECT * FROM health_findings WHERE key=?", (key,)).fetchone())


def company(api, enabled=("anthropic", "openai"), auto=True):
    """The company's providers, the first one's runtime the default, and whether a bot out of quota falls back to the
    others."""
    with api.app.state.store.transaction() as c:
        providers.save(
            c,
            "human:test",
            {
                "expected_revision": providers.load(c)["revision"],
                "enabled": list(enabled),
                "runtime": providers.PROVIDER_BY_ID[enabled[0]]["runtime"],
                "auto_fallback": auto,
            },
            H.now(),
        )


def limited(api, bot=SECRET_BOT, config=None):
    """A bot whose turn stopped on a usage limit within the day, with its own config when given."""
    with api.app.state.store.transaction() as c:
        H.sync_registry(c, {bot: {"name": bot, "status": "active"}}, None)
        if config is not None:
            c.execute("INSERT OR REPLACE INTO bot_config(bot,owner_id) VALUES(?,'ana')", (bot,))
            BS.write(c, bot, config)
        H.event(c, H.TICO_ACTOR, "attempt.limited", "a-" + bot, {"bot": bot})


def test_a_setup_finding_naming_a_bot_is_never_reported_to_the_tico_team(environment, readers, hq):
    api, runner = built(environment)
    store = api.app.state.store
    with store.transaction() as c:
        H.event(c, H.TICO_ACTOR, "attempt.limited", SECRET_BOT, {"bot": SECRET_BOT})
    runner_errors(api, runner, ["2026-10-14T10:00Z Tico runner: research has unpushed commits and push failed"])
    with store.transaction() as c:  # a computer silent 15 minutes with a request queued for its bot
        H.sync_registry(c, {SECRET_BOT: {"name": SECRET_BOT, "status": "active"}}, None)
        c.execute(
            "INSERT OR REPLACE INTO assignments(bot,runner_id,generation,updated_at,updated_by) VALUES(?,?,1,?,'t')",
            (SECRET_BOT, runner["runner_id"], H.now()),
        )
        c.execute(
            "INSERT INTO messages(id,sender_id,recipient_id,kind,body,created_at) VALUES('m-silent','human:ana',?,'chat','hi',?)",
            ("bot:" + SECRET_BOT, H.now()),
        )
        enqueue_stored(c, 'm-silent')
        c.execute(
            "UPDATE runner_states SET last_seen_at=? WHERE runner_id=?",
            (H.shift(H.now(), minutes=-15), runner["runner_id"]),
        )
    found = keys(api)
    silent = "computer_silent:" + runner["runner_id"]
    assert (
        "limited_no_fallback:" + SECRET_BOT in found
        and "push_stuck:" + runner["runner_id"] in found
        and silent in found
    )
    run(api)  # the step writes the rows the report route reads
    for rule in (True, False):  # neither filed nor put to a person to send
        set_rule(api, rule)
        for key in ("limited_no_fallback:" + SECRET_BOT, "push_stuck:" + runner["runner_id"], silent):
            r = api.post(f"/api/v2/health/findings/{key}/report", json={}, headers=signed_in())
            assert r.status_code == 409 and r.json()["error"]["code"] == "not_a_tico_bug", r.text
    assert hq.seen == []
    with store.read() as c:
        assert c.execute("SELECT count(*) FROM health_reports").fetchone()[0] == 0
        assert c.execute("SELECT count(*) FROM ok_grants WHERE subject LIKE 'support:%'").fetchone()[0] == 0


def queued_for_helper(api, runner, last_seen_minutes_ago, bot="helper"):
    """A computer last heard from that many minutes ago, with one request queued for its bot `bot`."""
    store = api.app.state.store
    with store.transaction() as c:
        H.sync_registry(c, {bot: {"name": bot, "status": "active"}}, None)
        c.execute(
            "INSERT OR REPLACE INTO assignments(bot,runner_id,generation,updated_at,updated_by) VALUES(?,?,1,?,'t')",
            (bot, runner["runner_id"], H.now()),
        )
        c.execute(
            "INSERT OR IGNORE INTO messages(id,sender_id,recipient_id,kind,body,created_at) "
            "VALUES(?,'human:ana',?,'chat','hi',?)",
            (f"m-{bot}", f"bot:{bot}", H.now()),
        )
        enqueue_stored(c, f"m-{bot}")
        c.execute(
            "UPDATE runner_states SET last_seen_at=? WHERE runner_id=?",
            (H.shift(H.now(), minutes=-last_seen_minutes_ago), runner["runner_id"]),
        )


# Health tasks are titled with their check's fixed words; which computer has it is in the task's body.
SILENT = "Health: " + MH.MEANING["computer_silent"]
WAITING, COMPUTERS = "Health: Health page check: waiting", "Health: Health page check: computers"


def test_a_silent_computer_with_queued_work_is_one_agent_ops_task(environment):
    # Health's "Bots waiting" and "Computers" checks say the same outage as computer_silent. Each filed its own task.
    api, runner = built(environment)
    queued_for_helper(api, runner, 15)
    run(api)
    run(api)  # a noisy check files on its second run
    titles = [t["title"] for t in agent_ops_tasks(api)]
    assert [t for t in titles if "not checked in" in t] == [SILENT]
    assert WAITING not in titles and COMPUTERS not in titles
    (silent,) = [t for t in agent_ops_tasks(api) if t["title"] == SILENT]
    with api.app.state.store.read() as c:
        assert f"{CANARY} has not checked in for 15 min" in H.task_words(c, silent["id"])


def fake_check(check_id, hits, label="Runs past their lease"):
    """A production check that reads `hits`: the tests are about what Check health does with a hit, not the read."""
    return SimpleNamespace(
        id=check_id,
        label=label,
        says="Runs whose lease ended over 10 minutes ago.",
        look="The runner that holds each run.",
        owner="botops",
        read=lambda c, ctx: list(hits),
    )


def task_count(api):
    with api.app.state.store.read() as c:
        return c.execute("SELECT count(*) FROM tasks").fetchone()[0]


def test_private_tasks_no_one_can_move_stay_on_owner_health_and_file_nothing(readers, monkeypatch):
    """Health's `no_one` count (private tasks nobody who reads them can move) is for the company's owner and Admins on
    Health only: it never becomes a finding, so no Agent Ops task carries it and no bot is started for it. A rule break
    still files, its words without that count."""

    def tasks(status, **counts):
        summary = "0 waiting on nothing. 2 private tasks have no one to move them."
        if counts.get("broken"):
            summary += " 1 rule break."
        return {"id": "never_stuck", "label": "Tasks", "status": status, "summary": summary, "counts": counts}

    page = {"checks": [tasks("warn", no_one=2, broken=0)]}
    monkeypatch.setattr(health, "view", lambda c, *a, **k: page)
    ctx = {"auth": SimpleNamespace(owner_identity=lambda c: None), "settings": None}
    read, found = check_health._page_findings(None, ctx, {})
    assert read == 1 and found == []
    page["checks"] = [tasks("bad", no_one=2, broken=1)]
    _, found = check_health._page_findings(None, ctx, {})
    assert len(found) == 1 and "private" not in json.dumps(found, default=str)


def test_the_monitor_files_for_agent_ops_and_a_task_for_a_person_is_refused(api):
    # The Health Monitor gives its fixes to Agent Ops only (docs/health-monitor.md): a task for a person, and a hand-off to
    # one, are refused with where to file it and nothing is written; the same task for Agent Ops is accepted.
    with api.app.state.store.transaction() as c:
        for slug in ("health-monitor", "botops"):
            c.execute(
                "INSERT OR IGNORE INTO bots(id,slug,display_name,state) VALUES(?,?,?,'active')", (slug, slug, slug)
            )
            c.execute("UPDATE bots SET state='active' WHERE id=?", (slug,))
            if c.execute("INSERT OR IGNORE INTO bot_config(bot,owner_id) VALUES(?,'ana')", (slug,)).rowcount:
                BS.write(c, slug, {"name": slug, "runtime": "fake", "status": "active"})
        title, body = "Wake Support Agent (cloud) and check it reports in", "Its last check-in was 40 minutes ago."
        with pytest.raises(H.Refused) as refused:
            H.task_create(c, "bot:" + HM_SLUG, title, body, "human:ana", lint=False)
        assert refused.value.rule == "agent-ops-only" and "--owner botops" in str(refused.value)
        assert c.execute("SELECT count(*) FROM tasks WHERE title=?", (title,)).fetchone()[0] == 0
        fix = H.task_create(c, "bot:" + HM_SLUG, title, body, "botops", lint=False)
        assert H.task(c, fix["id"])["owner_id"] == "bot:botops"
        with pytest.raises(H.Refused) as handed:
            H.task_update(c, "bot:" + HM_SLUG, fix["id"], owner="human:ana")
        assert handed.value.rule == "agent-ops-only"
        assert H.task(c, fix["id"])["owner_id"] == "bot:botops"


# ------------------------------------------------------------------------------------- the review fixes (one commit)
@pytest.fixture
def clock(monkeypatch):
    """The store's clock for one test: H.now() reads `clock.at`, so a report's time and a run's time are the same clock."""
    box = SimpleNamespace(at=datetime.now(timezone.utc))
    monkeypatch.setattr(H, "now", lambda: box.at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z")
    return box


@pytest.fixture
def comments(monkeypatch):
    """Every comment the step writes, as (task id, wake, text)."""
    sent = []
    real = H.task_comment

    def spy(conn, actor, task_id, text, wake=True, **kwargs):
        sent.append((task_id, wake, text))
        return real(conn, actor, task_id, text, wake=wake, **kwargs)

    monkeypatch.setattr(H, "task_comment", spy)
    return sent


def three_new_problems(code_findings):
    code_findings[:] = [
        item("push_stuck", key="push_stuck:A", title="Pushes are stuck"),
        item("worktree_error", key="worktree_error:A", title="Worktrees fail"),
        item("event_stream", key="event_stream:A", title="The event stream drops"),
    ]


def a_day_on(api):
    """The Health limits' hits and deferrals moved a day back: what a day's wait leaves."""
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE limit_hits SET at=at-86400001 WHERE action LIKE 'health.%'")
        row = c.execute("SELECT value FROM registry_metadata WHERE key='health-deferred'").fetchone()
        if row:
            waiting = {
                sig: {**d, "retry_after": H.shift(d["retry_after"], days=-1)} for sig, d in json.loads(row[0]).items()
            }
            c.execute("UPDATE registry_metadata SET value=? WHERE key='health-deferred'", (json.dumps(waiting),))


def wake_marker(api):
    with api.app.state.store.read() as c:
        row = c.execute("SELECT value FROM registry_metadata WHERE key=?", ("health-wake:pending",)).fetchone()
    return json.loads(row["value"]) if row else None


def wake_jobs(api):
    with api.app.state.store.read() as c:
        return [
            dict(row)
            for row in c.execute(
                "SELECT j.id, json_extract(m.refs,'$.task') task FROM jobs j JOIN messages m ON m.id=j.message_id "
                "WHERE j.bot_id='botops' AND m.body LIKE 'Health wake: %'"
            )
        ]


# ----------------------------------------------------------------------------------------------------
# Folded stories: one install walks each lifecycle; `_fresh` wipes the findings, tasks and wakes between sections.


def _part_urgent(api, runner, monkeypatch, hq=None, comments=None, clock=None):
    code_findings = _code_findings(monkeypatch)
    key = "event_stream:" + runner["runner_id"]
    code_findings[:] = [item("event_stream", key=key, title="The event stream drops")]
    result = run(api)
    assert result["details"]["filed"] == [key] and result["woke"] == 1
    (task,) = agent_ops_tasks(api)
    assert task["title"] == "Health: " + MH.MEANING["event_stream"] and task["owner_id"] == "bot:botops"
    assert [job["task"] for job in wake_jobs(api)] == [task["id"]]
    assert finding(api, key)["pending"] == 0


def _part_repeat(api, runner, monkeypatch, hq=None, comments=None, clock=None):
    code_findings = _code_findings(monkeypatch)
    now = datetime.now(timezone.utc)
    code_findings[:] = [item("event_stream", key="event_stream:R1", title="The event stream drops")]
    run(api, now)
    (task,) = agent_ops_tasks(api)
    run(api, now + timedelta(minutes=1))
    assert finding(api, "event_stream:R1")["occurrences"] == 2 and registry(api, "event_stream")["count"] == 2
    assert said(api, task["id"], "Still there") == []  # a repeat adds to the count only
    later = run(api, now + timedelta(hours=25))
    # A day on, nothing changed: no "Still there" comment and no wake, only the count.
    assert said(api, task["id"], "Still there") == [] and later["woke"] == 0
    assert registry(api, "event_stream")["count"] == 3 and len(agent_ops_tasks(api)) == 1


def _part_places(api, runner, monkeypatch, hq=None, comments=None, clock=None):
    # Places that share a title (a Health page check has one on every computer) are told apart by what each detail says.
    def disk(computer, free):
        said = f"{computer}: disk is 96% full ({free} GB free). Its own clean-up freed 0.0 GB."
        return item("event_stream", key=f"event_stream:{computer}", title="Disk space") | {"detail": said}

    code_findings = _code_findings(monkeypatch)
    code_findings[:] = [disk("Mac One", 5.2)]
    run(api)
    (task,) = agent_ops_tasks(api)
    with api.app.state.store.read() as c:
        assert "Seen: 1 time on 1 place, first at " in H.task_words(c, task["id"])
    code_findings[:] = [disk("Mac One", 5.2), disk("Mac Two", 1.0)]
    run(api)
    (also,) = said(api, task["id"], "Also on 2 places (last seen ")
    assert "Places now:\n- Mac One: disk is 96% full (5.2 GB free)\n- Mac Two: disk is 96% full (1.0 GB free)\n" in also


def agent_ops_jobs(api):
    with api.app.state.store.read() as c:
        return c.execute("SELECT count(*) FROM jobs WHERE bot_id=?", (check_health.AGENT_OPS,)).fetchone()[0]


def _part_clears(api, runner, monkeypatch, hq=None, comments=None, clock=None):
    # A cleared problem closes its own task as Tico: nobody is woken.
    code_findings = _code_findings(monkeypatch)
    code_findings[:] = [item("push_stuck", key="push_stuck:A", title="Pushes are stuck")]
    run(api)
    (task,) = agent_ops_tasks(api)
    jobs = agent_ops_jobs(api)
    code_findings[:] = []
    cleared = run(api)
    assert cleared["details"]["cleared"] == ["push_stuck:A"] and cleared["woke"] == 0
    (cleared_note,) = said(api, task["id"], "Cleared on")
    assert "the check passes now. " + MH.MEANING["push_stuck"] in cleared_note
    assert agent_ops_tasks(api)[0]["status"] == "closed" and registry(api, "push_stuck")["cleared"] is True
    assert agent_ops_jobs(api) == jobs
    assert run(api)["woke"] == 0 and len(said(api, task["id"], "Cleared on")) == 1  # cleared once
    # The problem coming back opens a new task, the next day (one a signature a day): the closed one stays closed.
    code_findings[:] = [item("push_stuck", key="push_stuck:A", title="Pushes are stuck")]
    assert run(api)["details"]["deferred"] and len(agent_ops_tasks(api)) == 1
    a_day_on(api)
    back = run(api)
    (first, new) = agent_ops_tasks(api)
    assert back["woke"] == 1 and first["id"] == task["id"] and first["status"] == "closed"
    assert new["status"] == "open" and said(api, task["id"], "Back:") == []


def _part_reopens(api, runner, monkeypatch, hq=None, comments=None, clock=None):
    # A completed task still covers the same persistent fingerprint. A new affected place can open another.
    code_findings = _code_findings(monkeypatch)
    code_findings[:] = [item("push_stuck", key="push_stuck:A", title="Pushes are stuck")]
    run(api)
    (first,) = agent_ops_tasks(api)
    with api.app.state.store.transaction() as c:
        TE.move(c, first["id"], TE.DONE, H.TICO_ACTOR, "fixed")
    assert run(api)["woke"] == 0
    a_day_on(api)
    assert run(api)["woke"] == 0
    assert [t["id"] for t in agent_ops_tasks(api)] == [first["id"]]
    code_findings.append(item("push_stuck", key="push_stuck:B", title="Another push is stuck"))
    run(api)
    tasks = agent_ops_tasks(api)
    assert len(tasks) == 2 and tasks[0]["id"] == first["id"]
    assert tasks[1]["status"] not in ("done", "closed", "declined")


def _part_clear_fails(api, runner, monkeypatch, hq=None, comments=None, clock=None):
    code_findings = _code_findings(monkeypatch)
    code_findings[:] = [item("push_stuck", key="push_stuck:A", title="Pushes are stuck")]
    run(api)
    (task,) = agent_ops_tasks(api)
    real = H.task_comment
    failures = []

    def flaky(conn, actor, task_id, text, wake=True, **kwargs):
        if not failures:
            failures.append(text)
            raise RuntimeError("the store is busy")
        return real(conn, actor, task_id, text, wake=wake, **kwargs)

    monkeypatch.setattr(H, "task_comment", flaky)
    code_findings[:] = []
    first = run(api)
    assert len(failures) == 1 and first["woke"] == 0
    assert registry(api, "push_stuck")["cleared"] is False and said(api, task["id"], "Cleared on") == []
    assert agent_ops_tasks(api)[0]["status"] == "open"  # the close went with the comment
    second = run(api)
    assert second["woke"] == 0 and len(said(api, task["id"], "Cleared on")) == 1
    assert registry(api, "push_stuck")["cleared"] is True and agent_ops_tasks(api)[0]["status"] == "closed"


def _part_no_agent_ops(api, runner, monkeypatch, hq=None, comments=None, clock=None):
    code_findings = _code_findings(monkeypatch)
    set_agent_ops(api, "paused")
    code_findings[:] = [item("push_stuck", key="push_stuck:A", title="Pushes are stuck")]
    result = run(api)
    assert agent_ops_tasks(api) == [] and result["woke"] == 0
    assert result["details"]["unrouted"] == [{"signature": MH.signature("push_stuck"), "titles": ["Pushes are stuck"]}]
    assert finding(api, "push_stuck:A")["present"] == 1


def _part_no_person(api, runner, monkeypatch, hq=None, comments=None, clock=None):
    code_findings = _code_findings(monkeypatch)
    code_findings[:] = [item("push_stuck", key="push_stuck:A"), item("runner_outdated", key="runner_outdated:A")]
    run(api)
    run(api)
    tasks = agent_ops_tasks(api)
    assert len(tasks) == 2 and {t["owner_id"] for t in tasks} == {"bot:botops"}


def _part_person_owned(api, runner, monkeypatch, hq=None, comments=None, clock=None):
    code_findings = _code_findings(monkeypatch)
    store = api.app.state.store
    code_findings[:] = [item("push_stuck", key="push_stuck:A", title="Pushes are stuck")]
    run(api)
    (first,) = agent_ops_tasks(api)
    with store.read() as c:
        person = api.app.state.auth.owner_identity(c).actor
    with store.transaction() as c:
        TE.reassign(c, first["id"], person, H.TICO_ACTOR)
    before = len(comments)  # the creation's wake is on the task already: count from here
    code_findings[:] = []
    cleared = run(api)
    assert cleared["woke"] == 0 and [row for row in comments[before:] if row[0] == first["id"]] == []
    code_findings[:] = [item("push_stuck", key="push_stuck:A", title="Pushes are stuck")]
    same_day = run(api)  # one new task a signature a day: it waits for the limit
    assert [d["signature"] for d in same_day["details"]["deferred"]] == [MH.signature("push_stuck")]
    a_day_on(api)
    back = run(api)
    assert back["woke"] == 1 and said(api, first["id"], "Back:") == []
    (new,) = [t for t in agent_ops_tasks(api) if t["id"] != first["id"]]
    assert new["owner_id"] == "bot:botops" and new["status"] not in ("done", "closed", "declined")


def _part_one_ticket(api, runner, monkeypatch, hq=None, comments=None, clock=None):
    code_findings = _code_findings(monkeypatch)
    now, sig = datetime.now(timezone.utc), MH.signature("queue_idle")
    code_findings[:] = [item("queue_idle", key="queue_idle:bot-1", kind=MH.BUG, title="Work waits with no turn")]
    run(api, now)  # noisy: pending
    first = file_due(api, run(api, now + timedelta(minutes=1)))[sig]
    assert first["ticket"] and len(hq.tickets) == 1
    again = file_due(api, run(api, now + timedelta(hours=25)))  # seen a third time, a day on: a comment, not a ticket
    assert again[sig]["comment"] is True and len(hq.tickets) == 1
    # Agent Ops's report is checked on the support link at its one delivery (Rules › Links); the comment is no delivery.
    with api.app.state.store.read() as c:
        rows = c.execute("SELECT actor, action FROM events WHERE target='link:support'").fetchall()
    assert [tuple(r) for r in rows] == [("bot:botops", "rules.passed")]
    (ticket,) = hq.tickets.values()
    assert [m["body"][:37] for m in ticket["messages"]] == ["[Health Monitor] Seen again (3 times)"]


def _part_support_off(api, runner, monkeypatch, hq=None, comments=None, clock=None):
    code_findings = _code_findings(monkeypatch)
    store = api.app.state.store
    sig = MH.signature("push_stuck")
    code_findings[:] = [item("push_stuck", key="push_stuck:A", kind=MH.BUG, title="Pushes are stuck")]
    result = run(api)
    monkeypatch.setenv("TICO_SUPPORT", "off")
    answers = file_due(api, result)
    assert answers[sig]["deferred"] == "support_off"
    assert hq.seen == [] and open_approvals(api, "support") == []
    with store.read() as c:
        assert c.execute("SELECT count(*) FROM health_reports").fetchone()[0] == 0


def _part_one_approval(api, runner, monkeypatch, hq=None, comments=None, clock=None):
    code_findings = _code_findings(monkeypatch)
    set_rule(api, False)
    code_findings[:] = [item("push_stuck", key="push_stuck:A", kind=MH.BUG, title="Pushes are stuck")]
    sig = MH.signature("push_stuck")
    first = file_due(api, run(api))[sig]
    assert first["approval"] and hq.seen == []
    (approval,) = open_approvals(api, "support")
    assert approval["id"] == first["approval"]
    again = api.post("/api/v2/health/findings/push_stuck:A/report", json={}, headers=signed_in()).json()
    assert again == {"signature": sig, "approval": first["approval"], "again": True}  # still waiting for the person
    assert len(open_approvals(api, "support")) == 1 and hq.seen == []


def _part_declined(api, runner, monkeypatch, hq=None, comments=None, clock=None):
    code_findings = _code_findings(monkeypatch)
    set_rule(api, False)
    code_findings[:] = [item("push_stuck", key="push_stuck:A", kind=MH.BUG, title="Pushes are stuck")]
    first = file_due(api, run(api))[MH.signature("push_stuck")]["approval"]
    answer_report(api, first, ok=False)
    second = api.post("/api/v2/health/findings/push_stuck:A/report", json={}, headers=signed_in()).json()
    assert second["approval"] and second["approval"] != first and "again" not in second
    assert hq.seen == []


def _part_sent_as_requester(api, runner, monkeypatch, hq=None, comments=None, clock=None):
    code_findings = _code_findings(monkeypatch)
    store, support, auth, settings = (
        api.app.state.store,
        api.app.state.support,
        api.app.state.auth,
        api.app.state.store.settings,
    )
    set_rule(api, False)
    sig = MH.signature("push_stuck")
    code_findings[:] = [item("push_stuck", key="push_stuck:A", kind=MH.BUG, title="Pushes are stuck")]
    first = file_due(api, run(api))[sig]
    (approval,) = open_approvals(api, "support")
    assert first["approval"] == approval["id"] and hq.seen == []
    with store.read() as c:
        assert task_asks.grant(c, approval["id"])["asked_by_id"] == "bot:botops"
    answer_report(api, approval["id"])

    def unreachable(who, approval_id):
        raise Problem("support_unreachable", "Tico support is out of reach", 503)

    real = support.file_approved
    monkeypatch.setattr(support, "file_approved", unreachable)
    waiting = MH.file_reports(store, auth, settings, support, [])
    assert "deferred" in waiting[sig] and hq.seen == []
    with store.read() as c:
        assert c.execute("SELECT ticket_id FROM health_reports WHERE signature=?", (sig,)).fetchone()[0] is None
    monkeypatch.setattr(support, "file_approved", real)
    sent = MH.file_reports(store, auth, settings, support, [])
    assert sent[sig]["ticket"] and len(hq.tickets) == 1
    assert json.loads(hq.seen[-1].content)["source"] == "health_monitor"
    with store.read() as c:
        assert (
            c.execute("SELECT ticket_id FROM health_reports WHERE signature=?", (sig,)).fetchone()[0]
            == sent[sig]["ticket"]
        )
    assert MH.file_reports(store, auth, settings, support, []) == {}  # sent once: nothing waits any more


def _part_outside_lock(api, runner, monkeypatch, hq=None, comments=None, clock=None):
    # The Health Monitor's scan read every finding inside the write transaction (7.2 s on TIDY, Oct 29): each runner call
    # waited behind it. The reads run in a snapshot now; only the changes take the lock.
    _readers(monkeypatch)
    store = api.app.state.store
    holders = []
    real = MH.findings

    def watched(c, settings, stuck=None):
        holders.append(len(store.writer.queue))  # the write gate: holder plus waiters, 0 when none holds it
        return real(c, settings, stuck)

    monkeypatch.setattr(MH, "findings", watched)
    runner_errors(api, runner, STREAM)
    result = check_health.run_once(store, api.app.state.auth, store.settings)
    assert "event_stream:" + runner["runner_id"] in result["details"]["filed"]
    assert holders == [0]


def _part_read_only(api, runner, monkeypatch, hq=None, comments=None, clock=None):
    code_findings = _code_findings(monkeypatch)
    store, auth = api.app.state.store, api.app.state.auth
    code_findings[:] = [item("push_stuck", key="push_stuck:A", title="Pushes are stuck")]
    ctx = check_health.context(auth, store.settings, store)
    # The readers share the engine's own read connection in one snapshot: no second connection from the pool before
    # the write, and the snapshot has ended when the write begins.
    readers, gather, taken, take, write = [], check_health.gather, [], store._take, store.transaction
    monkeypatch.setattr(check_health, "gather", lambda c, ctx: readers.append((c, c.in_transaction)) or gather(c, ctx))
    with store.read() as r:
        at_write = []

        def transaction(*args, **kwargs):
            if not at_write:
                assert not r.in_transaction, "the read snapshot is still open at the write"
                at_write.append(len(taken))
            return write(*args, **kwargs)

        monkeypatch.setattr(store, "_take", lambda *a, **k: taken.append(1) or take(*a, **k))
        monkeypatch.setattr(store, "transaction", transaction)
        r.execute("PRAGMA query_only=1")  # a write on the read connection fails from here on
        try:
            result = check_health.run(r, ctx)
        finally:
            r.execute("PRAGMA query_only=0")
        assert readers == [(r, True)] and at_write == [0]  # Maintenance's connection was the only one read
    assert result["woke"] == 1 and result["details"]["filed"] == ["push_stuck:A"]
    assert [t["owner_id"] for t in agent_ops_tasks(api)] == ["bot:botops"]


def _part_readers_write_nothing(api, runner, monkeypatch, hq=None, comments=None, clock=None):
    # The real readers, the Health page's own checks included: a reader that wrote would fail on the read connection and
    # be noted here.
    store, auth = api.app.state.store, api.app.state.auth
    runner_errors(api, runner, STREAM)
    monkeypatch.setattr(hosted_updates, "notice", lambda *a, **k: {})
    monkeypatch.setattr(replication, "status", lambda *a, **k: {})
    ctx = check_health.context(auth, store.settings, store)
    with store.read() as r:
        r.execute("PRAGMA query_only=1")
        try:
            _, found, notes = check_health.gather(r, ctx)
        finally:
            r.execute("PRAGMA query_only=0")
    # No reader failed. The page's offline record is a success, not a failure note, and so are its Can't tell rows (a
    # bare install has no backup state, models or never-stuck reading): the page read them.
    assert {key: value for key, value in notes.items() if key not in ("offline", "cant_tell")} == {}, notes
    assert any(row["key"].startswith("event_stream:") for row in found)


def _part_wake_once(api, runner, monkeypatch, hq=None, comments=None, clock=None):
    code_findings = _code_findings(monkeypatch)
    three_new_problems(code_findings)
    result = run(api)
    assert result["woke"] == 1 and len(agent_ops_tasks(api)) == 3
    ((task_id, wake, text),) = [row for row in comments if row[1]]
    assert wake is True and text.startswith("Health wake: ")
    assert task_id in [t["id"] for t in agent_ops_tasks(api)]
    assert all(f"(task {t['id']})" in text for t in agent_ops_tasks(api))
    assert [job["task"] for job in wake_jobs(api)] == [task_id]
    ids = {t["id"] for t in agent_ops_tasks(api)}
    with api.app.state.store.read() as c:
        (wake,) = c.execute("SELECT target,detail FROM events WHERE action=?", (L.BOT_ACTION,)).fetchall()
        assert wake["target"] == MH.AGENT_OPS
        assert set(json.loads(wake["detail"])["task_ids"]) == ids
        assert {r[0] for r in c.execute("SELECT target FROM events WHERE action=?", (L.TASK_ACTION,))} == ids


def _part_held_by_rule(api, runner, monkeypatch, hq=None, comments=None, clock=None):
    from backend import rules

    code_findings = _code_findings(monkeypatch)
    three_new_problems(code_findings)
    real = rules.judge

    def held(conn, actor, target, kind, refs, body, conv, in_reply_to=None, decided=None):
        if (refs or {}).get("trigger_source") == "check_health":
            return rules.Decision(rules.NOTE, rules.MANAGER_NOTE, rules.HOLD_ROW)
        return real(conn, actor, target, kind, refs, body, conv, in_reply_to, decided)

    monkeypatch.setattr(rules, "judge", held)
    assert run(api)["woke"] == 0 and wake_jobs(api) == []
    assert len(wake_marker(api)) == 3
    with api.app.state.store.read() as c:
        assert (
            c.execute("SELECT count(*) FROM events WHERE action IN (?,?)", (L.BOT_ACTION, L.TASK_ACTION)).fetchone()[0]
            == 0
        )
    monkeypatch.setattr(rules, "judge", real)
    assert run(api)["woke"] == 1 and len(wake_jobs(api)) == 1
    assert wake_marker(api) is None


def _part_gate_refuses(api, runner, monkeypatch, hq=None, comments=None, clock=None):
    code_findings = _code_findings(monkeypatch)
    three_new_problems(code_findings)
    monkeypatch.setattr(check_health, "_wake_allowed", lambda c, ids: [])
    refused = run(api)
    assert refused["woke"] == 0 and [row for row in comments if row[1]] == []
    assert len(wake_marker(api)) == 3
    monkeypatch.setattr(check_health, "_wake_allowed", lambda c, ids: ids)
    allowed = run(api)
    assert allowed["woke"] == 1 and len([row for row in comments if row[1]]) == 1
    assert wake_marker(api) is None


def _part_private_title(api, runner, monkeypatch, hq=None, comments=None, clock=None):
    code_findings = _code_findings(monkeypatch)
    code_findings[:] = [item("push_stuck", key="push_stuck:A"), item("worktree_error", key="worktree_error:A")]
    monkeypatch.setattr(check_health, "_wake_allowed", lambda c, ids: [])
    run(api)
    shared, private = wake_marker(api)
    secret = "Confidential merger terms"
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE tasks SET private=0 WHERE id=?", (shared,))
        c.execute("UPDATE tasks SET private=1,title=? WHERE id=?", (secret, private))
    monkeypatch.setattr(check_health, "_wake_allowed", lambda c, ids: ids)
    assert run(api)["woke"] == 1
    (text,) = said(api, shared, "Health wake: ")
    assert f"(task {shared})" in text and "a private health task" in text
    assert secret not in text and private not in text


def _part_one_hit(api, runner, monkeypatch, hq=None, comments=None, clock=None):
    _readers(monkeypatch)
    monkeypatch.setattr(invariants, "CHECKS", [fake_check("lease_overdue", ["r1", "r2"])])
    result = run(api)
    assert [t["title"] for t in agent_ops_tasks(api)] == ["Health: Production check: Runs past their lease"]
    assert result["woke"] == 1 and result["details"]["filed"] == ["inv:lease_overdue"]
    with api.app.state.store.read() as c:
        person = c.execute(
            "SELECT count(*) FROM tasks WHERE title LIKE '%Production check%' AND owner_id NOT LIKE 'bot:%'"
        ).fetchone()[0]
    assert person == 0


def _part_sweep(api, runner, monkeypatch, hq=None, comments=None, clock=None):
    _readers(monkeypatch)
    store, auth = api.app.state.store, api.app.state.auth
    monkeypatch.setattr(invariants, "CHECKS", [fake_check("lease_overdue", ["r1"])])
    before = task_count(api)
    assert invariants.sweep(store, auth, store.settings, datetime.now(timezone.utc)) == {"lease_overdue": 1}
    assert task_count(api) == before
    with store.read() as c:
        assert tuple(
            c.execute("SELECT firing, count, task_id FROM invariant_state WHERE check_id='lease_overdue'").fetchone()
        ) == (1, 1, None)


def _part_warning(api, runner, monkeypatch, hq=None, comments=None, clock=None):
    _readers(monkeypatch)
    page = [
        {
            "id": "disk:acme-mac",
            "label": "Disk space",
            "status": "warn",
            "summary": "92% full.",
            "fixes": [{"label": "Free space"}],
        },
        {"id": "invariant", "label": "Invariants", "status": "warn", "summary": "Read separately.", "fixes": []},
        {"id": "backups", "label": "Backups", "status": "ok", "summary": "", "fixes": []},
    ]
    monkeypatch.setattr(health, "view", lambda c, *a, **k: {"checks": page})
    run(api)
    run(api)
    (task,) = agent_ops_tasks(api)
    with api.app.state.store.read() as c:
        assert task["title"] == "Health: Health page check: disk" and "Free space" in H.task_words(c, task["id"])
        rows = c.execute(
            "SELECT key FROM health_findings WHERE present=1 AND pending=0 AND key LIKE 'page:%'"
        ).fetchall()
    assert [r["key"] for r in rows] == ["page:disk:acme-mac"]


def _part_lists(api, runner, monkeypatch, hq=None, comments=None, clock=None):
    code_findings = _code_findings(monkeypatch)
    code_findings[:] = [item("push_stuck", key="push_stuck:A", title="Pushes are stuck")]
    run(api)
    body = api.get("/api/v2/health/findings", headers=signed_in()).json()
    (row,) = body["findings"]
    assert row["key"] == "push_stuck:A" and row["tag"] == "urgent" and row["task_id"] == agent_ops_tasks(api)[0]["id"]
    assert body["botops"] is True and body["reports_without_asking"] is True


# ------------------------------------------------------------------------------------- the stories
def _fresh(api, hq=None, comments=None):
    """What a section of a story leaves behind, wiped: findings, reports, OKs, wakes, Health tasks (kept, renamed
    and closed) and the Health limits' hits, so the next section starts as on a new install. Agent Ops is active again, the team rule back to its default."""
    with api.app.state.store.transaction() as c:
        for (tid,) in c.execute("SELECT id FROM tasks WHERE title LIKE 'Health:%' AND status='open'").fetchall():
            H.task_close(c, H.TICO_ACTOR, tid, "A new section of the story.")
        c.execute("UPDATE tasks SET title='old: '||title WHERE title LIKE 'Health:%'")
        c.execute("UPDATE messages SET body='old '||body WHERE body LIKE 'Health wake: %'")
        for table in ("health_findings", "health_reports", "invariant_state", "support_tickets"):
            c.execute(f"DELETE FROM {table}")
        c.execute("DELETE FROM ok_grants WHERE subject LIKE 'support:%'")
        c.execute(
            "DELETE FROM registry_metadata WHERE key LIKE 'health-%' OR key LIKE 'health\\_monitor:%' ESCAPE '\\'"
        )
        c.execute("DELETE FROM limit_hits WHERE action LIKE 'health.%'")  # a new install has filed nothing today
        c.execute("DELETE FROM events WHERE action IN (?,?)", (L.BOT_ACTION, L.TASK_ACTION))
        c.execute("UPDATE bots SET state='active' WHERE id='botops'")
    set_rule(api, True)
    if hq is not None:
        hq.tickets.clear()
        hq.seen.clear()
    if comments is not None:
        comments.clear()


def _story(environment, monkeypatch, parts, **fixtures):
    """One install for every part, each in its own monkeypatch scope after `_fresh`."""
    api, runner = built(environment)
    for part in parts:
        _fresh(api, fixtures.get("hq"), fixtures.get("comments"))
        with monkeypatch.context() as scope:
            if isinstance(part, tuple):
                part[0](api, runner, scope, **part[1], **fixtures)
            else:
                part(api, runner, scope, **fixtures)
    return api


def test_a_findings_agent_ops_task_lifecycle_file_repeat_clear_return_reopen(environment, monkeypatch):
    _story(
        environment,
        monkeypatch,
        [
            _part_urgent,
            _part_repeat,
            _part_places,
            _part_clears,
            _part_reopens,
            _part_clear_fails,
        ],
    )


def test_with_no_agent_ops_or_a_person_owned_task_nothing_is_filed_to_a_person(environment, monkeypatch, comments):
    _story(environment, monkeypatch, [_part_no_agent_ops, _part_no_person, _part_person_owned], comments=comments)


def test_a_tico_bug_reaches_hq_ticket_repeat_comment_support_off_and_daily_caps(environment, monkeypatch, hq, clock):
    _story(
        environment,
        monkeypatch,
        [_part_one_ticket, _part_support_off],
        hq=hq,
        clock=clock,
    )


def test_a_fresh_self_hosted_install_files_no_health_report_without_a_persons_yes(
    environment, code_findings, hq, monkeypatch
):
    """Nobody has touched the switch: a self-hosted install asks its owner and sends nothing, one the Tico team runs
    files the ticket."""
    for name in ("TICO_HOSTED", "TICO_CELL"):
        monkeypatch.delenv(name, raising=False)
    api, _ = built(environment)
    code_findings[:] = [item("push_stuck", key="push_stuck:A", kind=MH.BUG, title="Pushes are stuck")]
    asked = file_due(api, run(api))[MH.signature("push_stuck")]
    assert [a["id"] for a in open_approvals(api, "support")] == [asked["approval"]] and hq.seen == []
    monkeypatch.setenv("TICO_HOSTED", "own")
    code_findings[:] = [item("worktree_error", key="worktree_error:A", kind=MH.BUG, title="A worktree failed")]
    assert file_due(api, run(api))[MH.signature("worktree_error")]["ticket"] and len(hq.tickets) == 1


def test_a_copy_run_from_source_files_no_automatic_report_until_it_names_an_hq(
    environment, code_findings, hq, monkeypatch
):
    # The factory simulation ("Tico: dev", the same seeded install id every run) filed a ticket to production HQ each run.
    monkeypatch.setenv("TICO_VERSION", "dev")
    api, _ = built(environment)
    set_rule(api, True)
    app, store, sig = api.app, api.app.state.store, MH.signature("push_stuck")
    code_findings[:] = [item("push_stuck", key="push_stuck:A", kind=MH.BUG, title="Pushes are stuck")]
    assert file_due(api, run(api))[sig] == {"signature": sig, "deferred": "source_copy"}
    assert hq.seen == [] and open_approvals(api, "support") == []
    with store.read() as c:
        assert c.execute("SELECT count(*) FROM health_reports").fetchone()[0] == 0
        (why,) = c.execute("SELECT target, detail FROM events WHERE action='health_monitor.not_reported'").fetchall()
    assert why["target"] == "source_copy" and json.loads(why["detail"])["signatures"] == [sig]
    # Agent Ops asking for the report directly is refused the same way; the owner's own click still reports.
    with pytest.raises(Problem) as refused:
        MH.report(store, app.state.support, app.state.auth, store.settings, SimpleNamespace(actor="bot:botops"), sig)
    assert refused.value.code == "source_copy" and hq.seen == []
    owner = api.post("/api/v2/health/findings/push_stuck:A/report", json={}, headers=signed_in())
    assert owner.status_code == 200 and owner.json()["ticket"] and len(hq.tickets) == 1
    # TICO_HQ_URL set on purpose sends as a release does.
    monkeypatch.setenv("TICO_HQ_URL", "https://updates.tico.team")
    with store.transaction() as c:
        c.execute("DELETE FROM health_reports")
        c.execute("DELETE FROM support_tickets")
    assert file_due(api, run(api))[sig]["ticket"] and len(hq.tickets) == 2


def _claimed_count(api):
    """The Health page's number of OK'd sends a click claimed and Maintenance has not delivered (this file stubs the
    page's view, so its check is read directly)."""
    with api.app.state.store.read() as c:
        return health._claimed_oks_check(c)["counts"]["claimed_not_delivered"]


def _part_claimed_on_click(api, runner, monkeypatch, hq=None, comments=None, clock=None):
    """The lead's rule on Codex's upkeep review, item 2: a background job never claims an OK. The owner's click claims
    a report's OK and queues it in the same transaction; Maintenance only delivers what a click claimed, rechecking
    who gave the OK before the first send, and a retry goes under the same Idempotency-Key, delivered once."""
    from backend.modules.support import support as support_queue

    code_findings = _code_findings(monkeypatch)
    store, support, auth, settings = (
        api.app.state.store,
        api.app.state.support,
        api.app.state.auth,
        api.app.state.store.settings,
    )
    set_rule(api, False)
    checks = ("push_stuck", "worktree_error", "queue_idle")
    code_findings[:] = [item(check, key=check + ":A", kind=MH.BUG) for check in checks]
    now = datetime.now(timezone.utc)
    file_due(api, run(api, now))
    file_due(api, run(api, now + timedelta(minutes=1)))  # queue_idle is noisy: asked on its second sighting
    with store.read() as c:
        unclaimed, claimed, lost = (
            c.execute("SELECT approval_id FROM health_reports WHERE signature=?", (MH.signature(check),)).fetchone()[0]
            for check in checks
        )
    # An OK given without its claim (the click as it was before: no ON_OK step for a report): Maintenance never
    # claims it, and neither does a send.
    with monkeypatch.context() as old_click:
        old_click.setattr(task_asks, "ON_OK", {k: v for k, v in task_asks.ON_OK.items() if k != "support"})
        answer_report(api, unclaimed)
    with store.read() as c:
        assert task_asks.standing(c, unclaimed) == task_asks.OK
    assert MH.file_reports(store, auth, settings, support, []) == {} and hq.seen == []
    with pytest.raises(Problem, match="not claimed"):
        support.file_approved(SimpleNamespace(actor="bot:botops"), unclaimed)
    with store.read() as c:
        assert task_asks.grant(c, unclaimed)["used_at"] is None
    assert _claimed_count(api) == 0
    # The click claims it and queues it: used in the click's transaction, waiting for Maintenance.
    answer_report(api, claimed)
    with store.read() as c:
        assert task_asks.standing(c, claimed) == task_asks.USED
        assert [r["requirement_id"] for r in support_queue.claimed(c)] == [claimed]
    assert _claimed_count(api) == 1 and hq.seen == []
    # HQ out of reach: it stays claimed and queued. Then it goes once, under the same key.
    hq.down = True
    assert "deferred" in MH.file_reports(store, auth, settings, support, [])[MH.signature("worktree_error")]
    assert _claimed_count(api) == 1
    hq.down = False
    sent = MH.file_reports(store, auth, settings, support, [])
    assert sent[MH.signature("worktree_error")]["ticket"] and len(hq.tickets) == 1
    keys = {r.headers.get("idempotency-key") for r in hq.seen if r.url.path == "/v1/support"}
    assert keys == {"tico-support:" + claimed}, keys
    assert MH.file_reports(store, auth, settings, support, []) == {} and len(hq.tickets) == 1
    assert _claimed_count(api) == 0
    # Claimed, and whoever gave it may no longer give it before it first leaves: it is given up on, never sent.
    answer_report(api, lost)
    assert _claimed_count(api) == 1
    real = task_asks._authority
    monkeypatch.setattr(task_asks, "_authority", lambda c, person, row: "Ana can no longer OK this")
    answer = MH.file_reports(store, auth, settings, support, [])[MH.signature("queue_idle")]
    assert answer["deferred"] == "approval" and len(hq.tickets) == 1
    monkeypatch.setattr(task_asks, "_authority", real)
    assert MH.file_reports(store, auth, settings, support, []) == {} and len(hq.tickets) == 1
    assert _claimed_count(api) == 0


def test_a_reports_ok_is_claimed_by_the_click_and_maintenance_only_delivers_it(environment, monkeypatch, hq, clock):
    _story(environment, monkeypatch, [_part_claimed_on_click], hq=hq, clock=clock)


def test_with_the_team_rule_off_an_ok_sent_back_given_and_sent_as_whoever_asked(environment, monkeypatch, hq, clock):
    _story(
        environment,
        monkeypatch,
        [
            _part_one_approval,
            _part_declined,
            _part_sent_as_requester,
        ],
        hq=hq,
        clock=clock,
    )


def test_the_step_reads_outside_the_write_lock_on_a_read_only_connection_with_the_apps_settings(
    environment, monkeypatch
):
    _story(environment, monkeypatch, [_part_outside_lock, _part_read_only, _part_readers_write_nothing])


def test_a_grouped_wake_once_held_by_rule_gate_and_caps_then_wakes_once(environment, monkeypatch, comments, clock):
    _story(
        environment,
        monkeypatch,
        [_part_wake_once, _part_held_by_rule, _part_gate_refuses],
        comments=comments,
        clock=clock,
    )


def test_a_grouped_wake_hides_a_private_title(environment, monkeypatch, clock):
    _story(environment, monkeypatch, [_part_private_title], clock=clock)


def test_a_production_check_is_one_agent_ops_task_and_the_health_page_links_it(environment, monkeypatch):
    _story(environment, monkeypatch, [_part_one_hit, _part_sweep])


def test_the_health_page_feeds_the_lifecycle_lists_findings_and_reads_the_github_app(environment, monkeypatch):
    _story(environment, monkeypatch, [_part_warning, _part_lists])


def test_a_busy_process_is_reported_by_its_tico_name_only(environment, readers, hq):
    api, runner = built(environment)
    for process, shown in [
        ("container:acme-tico-1", "a Tico container"),
        ("container:acme-server-1", "the Tico server container"),
        ("process:AcmePayroll", "a process"),
        ("process:python3", "process python3"),
    ]:
        _fresh(api, hq)
        with api.app.state.store.transaction() as c:
            MH.record_idle(
                c,
                runner["runner_id"],
                MH.IdleLoad(sampled_at=H.now(), busy=[MH.IdleEntry(name=process, cpu=90, mb=300)]),
            )
        result = run(api)
        assert result["details"]["filed"] == [f"local_busy:{runner['runner_id']}:{process}"]
        file_due(api, result)
        message = json.loads(hq.seen[0].content)["message"]
        assert f"Process: {shown}\n" in message and "acme" not in message.lower()


def test_maintenance_runs_health_and_files_reports_after_the_write_transaction(environment, readers, monkeypatch):
    api, _ = built(environment)
    store, auth = api.app.state.store, api.app.state.auth
    reports = []

    def findings(c, settings, stuck=None):
        assert settings is store.settings and not store.writer.queue
        return [item("worktree_error"), item("push_stuck", kind=MH.BUG)]

    def file_reports(store_, auth_, settings, support_, due):
        assert store_ is store and auth_ is auth and settings is store.settings
        assert not store.writer.queue
        reports.append(due)
        return {MH.signature("push_stuck"): {"ticket": "synthetic"}}

    monkeypatch.setattr(MH, "findings", findings)
    monkeypatch.setattr(MH, "file_reports", file_reports)
    for trigger in ("run_now", "schedule"):  # both ways a run starts, each on a clean install
        _fresh(api)
        reports.clear()
        with store.transaction() as c:
            M.save_step(c, "human:test", {"key": "check_health", "enabled": True})
            c.execute("UPDATE maintenance_steps SET cursor_at=NULL WHERE key='check_health'")
        if trigger == "run_now":
            record, started = M.run_now(store, auth, "human:test", step="check_health", wait=True)
            assert started
        else:
            monkeypatch.setattr(
                M, "_start", lambda store, auth, run_id, only, wait: M._execute(store, auth, run_id, only)
            )
            run_id = M.tick(store, auth, datetime.now(timezone.utc))
            record = M.get_run(store, run_id)
        step = next(s for s in record["steps"] if s["step"] == "check_health")
        assert record["ok"] == 1 and step["status"] == "ran" and step["found"] == 2 and step["woke"] == 1
        assert step["details"]["reports"][MH.signature("push_stuck")]["ticket"] == "synthetic"
        assert reports == [[MH.signature("push_stuck")]]
        with store.read() as c:
            assert (
                c.execute("SELECT cursor_at FROM maintenance_steps WHERE key='check_health'").fetchone()[0]
                == step["details"]["window_end"]
            )
        with store.transaction() as c:
            M.save_step(c, "human:test", {"key": "check_health", "enabled": False})
        record, _ = M.run_now(store, auth, "human:test", step="check_health", wait=True)
        assert record["steps"][0]["status"] == "off" and len(reports) == 1


def test_the_live_health_step_skips_rehearsal_and_demo_copies(environment, readers, monkeypatch):
    # Rehearsal and demo take the same `or` branch (check_health.run): one case stands for both.
    api, _ = built(environment)
    store = api.app.state.store
    monkeypatch.setattr(store.settings, "rehearsal", True)

    def unexpected(*args, **kwargs):
        raise AssertionError("A rehearsal or demo copy must not scan or send health reports")

    monkeypatch.setattr(check_health, "gather", unexpected)
    monkeypatch.setattr(MH, "file_reports", unexpected)
    record, _ = M.run_now(store, api.app.state.auth, "human:test", step="check_health", wait=True)
    (step,) = record["steps"]
    assert step["status"] == "skipped" and step["reason"] == "rehearsal or demo copy"
    with store.read() as c:
        assert c.execute("SELECT cursor_at FROM maintenance_steps WHERE key='check_health'").fetchone()[0] is None


def test_a_check_that_cannot_tell_neither_files_nor_clears_its_finding(environment, readers, monkeypatch):
    """Slack's finding is open; Slack then turns Can't tell (its service stopped reporting). The finding stays open and
    no second task is filed: an unread check says nothing about whether the problem went away."""
    api, _ = built(environment)
    slack = {"id": "slack", "label": "Slack", "status": "bad", "summary": "Slack is disconnected.", "fixes": []}
    page = {"checks": [slack]}
    monkeypatch.setattr(health, "view", lambda c, *a, **k: page)
    run(api)
    run(api)  # a noisy check files on its second run
    assert finding(api, "page:slack")["present"] == 1
    tasks = task_count(api)
    assert tasks > 0
    page["checks"] = [dict(slack, status="unknown", summary="The Slack service has not reported since 14:02 UTC.")]
    result = run(api)
    assert finding(api, "page:slack")["present"] == 1
    assert "page:slack" not in result["details"]["cleared"] and task_count(api) == tasks


def test_bots_whose_tools_cannot_be_read_hold_the_harness_permissions_finding(environment, readers, monkeypatch):
    """Harness permissions filed a deny; then the bot's tools cannot be read, so the denies row is gone and a Can't tell
    row stands in. The denies finding stays open and is not cleared: an unread tool list is no fix."""
    api, _ = built(environment)
    denies = {
        "id": "harness_denies",
        "label": "Harness permissions",
        "status": "warn",
        "summary": "Scout cannot push.",
        "fixes": [],
    }
    page = {"checks": [denies]}
    monkeypatch.setattr(health, "view", lambda c, *a, **k: page)
    run(api)
    run(api)
    assert finding(api, "page:harness_denies")["present"] == 1
    tasks = task_count(api)
    page["checks"] = [
        {
            "id": "harness_unread",
            "label": "Harness permissions",
            "status": "unknown",
            "summary": "Could not read the tools of Scout.",
            "fixes": [],
        }
    ]
    result = run(api)
    assert finding(api, "page:harness_denies")["present"] == 1
    assert "page:harness_denies" not in result["details"]["cleared"] and task_count(api) == tasks
