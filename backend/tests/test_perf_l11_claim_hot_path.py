"""Claim rechecks, read-only company data and page redaction on the runner's message paths."""

import json
import sys
from collections import Counter
from contextlib import contextmanager
from copy import deepcopy

import pytest

from backend import execution, groups, learned, org_rules, row_clock, run_header, runner_wire, task_privacy, views
from backend.auth import Identity
from backend.models import Claim
from backend.store import H, encode
from backend.tests.helpers.api import assign, claim, post, ready, runner
from backend.tests.helpers.groups import send
from backend.tests.helpers.page_audience import promoted
from backend.tests.helpers.pages import page
from backend.tests.helpers.statement_scope import belongs, measuring, recorder


@contextmanager
def statements(c):
    with measuring([]) as seen:
        c.set_trace_callback(recorder(seen))
        try:
            yield seen
        finally:
            c.set_trace_callback(None)


def computer(api):
    machine = runner(api)
    assign(api, machine, "ops")
    ready(api, machine, ["ops"])
    rid = machine["runner_id"]
    return machine, Identity("runner:" + rid, "runner", runner_id=rid)


def backlog(c, rid, cid):
    """Another 32 assignments with 16 queued jobs each, outside the requested bot's lane."""
    now = H.now()
    for i in range(32):
        bot = f"other-{i}"
        c.execute("INSERT INTO bots(id,slug,state,created_at) VALUES(?,?,'active',?)", (bot, bot, now))
        c.execute("INSERT INTO assignments VALUES(?,?,1,?,?)", (bot, rid, now, H.TICO_ACTOR))
        for n in range(16):
            mid = f"queued-{i}-{n}"
            c.execute(
                "INSERT INTO messages(id,conversation_id,sender_id,recipient_id,kind,body,created_at,refs) "
                "VALUES(?,?,?,?,'notice',?,?,'{}')",
                (mid, cid, H.TICO_ACTOR, "bot:" + bot, mid, now),
            )
            c.execute("INSERT INTO jobs(id,message_id,bot_id,created_at) VALUES(?,?,?,?)", (mid, mid, bot, now))
    assert (
        c.execute("SELECT count(*) FROM jobs WHERE id LIKE 'queued-%' AND state='queued' AND held=0").fetchone()[0]
        == 512
    )


def obsolete(c):
    task = H.task_create(c, H.TICO_ACTOR, "Export", "Export totals.", "bot:ops", lint=False)
    H.task_done(c, H.TICO_ACTOR, task["id"], "Exported.")
    c.execute("UPDATE jobs SET state='canceled' WHERE bot_id='ops' AND state='queued'")
    return H.say(
        c,
        H.TICO_ACTOR,
        "bot:ops",
        "Checks passed",
        kind="notice",
        conversation_id=task["conversation_id"],
        refs={"task": task["id"], "trigger": "other", "wake": "update"},
    )


@pytest.mark.parametrize("analyzed", [False, True])
def test_notice_seeks_one_job_and_matches_the_sweep(api, analyzed):
    _, who = computer(api)
    with api.app.state.store.transaction() as c:
        old = obsolete(c)
        live = H.say(c, "human:ana", "bot:ops", "Still needed")
        backlog(c, who.runner_id, live["conversation_id"])
        if analyzed:
            c.execute("ANALYZE")
        now = H.now()
        batch = {
            r[0]
            for r in c.execute("SELECT j.id " + execution.obsolete_notices_sql(c), (who.runner_id, H.TICO_ACTOR, now))
        }
        assert batch == {old["id"]}
        with statements(c) as seen:
            for m in (old, live):
                assert execution.Execution.obsolete_notice(c, who, m, now) == (m["id"] in batch)
        plan = [r[3] for r in c.execute("EXPLAIN QUERY PLAN " + seen[0])]
        print("analyzed", analyzed, plan[:5])
        assert plan[0].startswith("SEARCH j USING INDEX sqlite_autoindex_jobs_1 (id=?)"), plan
        assert not any(step.startswith(("SCAN x", "SCAN j")) for step in plan)


def test_prepared_choice_that_becomes_obsolete_is_rejected_then_swept(api, monkeypatch):
    machine, who = computer(api)
    engine, store = api.app.state.execution, api.app.state.store
    with store.transaction() as c:
        old = obsolete(c)
        # It looks like a live message when the idle claim picks it.
        c.execute("UPDATE messages SET sender_id='human:ana' WHERE id=?", (old["id"],))
    original = engine.claim
    writes = []

    def changed(c, *args, **kwargs):
        if not writes:
            assert kwargs["prepared"] and kwargs["selected"]["id"] == old["id"]
            c.execute("UPDATE messages SET sender_id=? WHERE id=?", (H.TICO_ACTOR, old["id"]))
        with statements(c) as seen:
            writes.append(seen)
            return original(c, *args, **kwargs)

    monkeypatch.setattr(engine, "claim", changed)
    assert claim(api, machine) is None
    with store.transaction() as c:

        def state():
            return c.execute("SELECT state FROM jobs WHERE id=?", (old["id"],)).fetchone()[0]

        assert state() == "queued"
        assert any("job_recovery r" in sql and old["id"] in sql for sql in writes[0])
        assert original(c, who, Claim(), prepared=False)["attempt"] is None
        assert state() == "canceled"


def test_fallback_plan_after_idle_finds_a_notice_still_cancels_it(api):
    machine, _ = computer(api)
    with api.app.state.store.transaction() as c:
        old = obsolete(c)
    assert claim(api, machine) is None
    with api.app.state.store.read() as c:
        assert c.execute("SELECT state FROM jobs WHERE id=?", (old["id"],)).fetchone()[0] == "canceled"


class ClaimCounts:
    """The request's SQL and VM instructions, including the portion under BEGIN IMMEDIATE."""

    def __init__(self, monkeypatch):
        self.totals = Counter()
        self.copies = Counter()
        self.writing = False
        for module in (views, row_clock, org_rules):
            monkeypatch.setattr(module, "deepcopy", self.counted)

    def counted(self, value, *args):
        # Include the whole roster and entry maps and each row copied by the active-rule list.
        caller = sys._getframe(1).f_code.co_name
        if caller in ("roster", "entries", "_active") and belongs(self):
            self.copies[caller] += 1
        return deepcopy(value, *args)

    def append(self, sql):
        if sql.startswith("BEGIN IMMEDIATE"):
            self.writing = True
        elif sql in ("COMMIT", "ROLLBACK"):
            self.writing = False
        self.totals["sql"] += 1
        if self.writing:
            self.totals["write_sql"] += 1
            if "FROM assignments x CROSS JOIN jobs j CROSS JOIN message_refs" in sql:
                self.totals["assignment_first"] += 1

    def step(self):
        self.totals["steps"] += 1
        if self.writing:
            self.totals["write_steps"] += 1
        return 0

    def trace(self, store, monkeypatch):
        read = store.read

        @contextmanager
        def measured():
            with read() as c:
                if not belongs(self):
                    yield c
                    return
                c.set_trace_callback(recorder(self))
                c.set_progress_handler(self.step, 1)
                try:
                    yield c
                finally:
                    c.set_progress_handler(None, 0)
                    c.set_trace_callback(None)

        monkeypatch.setattr(store, "read", measured)


def active_rule(c):
    c.execute(
        "INSERT INTO org_rules(id,kind,text,who,status,suggested_by,created_at,updated_at) "
        "VALUES('export','internal','Count totals',?,'active','bot:ops',?,?)",
        (encode({"bots": ["ops"]}), H.now(), H.now()),
    )


def test_claim_and_message_use_shared_company_data(api, monkeypatch):
    machine, who = computer(api)
    store = api.app.state.store
    with store.transaction() as c:
        active_rule(c)
    counts = ClaimCounts(monkeypatch)
    with measuring(counts):
        msg = post(api, "chat/ops", {"text": "Count these"})
    posted = counts.copies.copy()
    with store.transaction() as c:
        backlog(c, who.runner_id, msg["conversation_id"])
    ready(api, machine, ["ops"])
    counts.copies.clear()
    with monkeypatch.context() as patch, measuring(counts):
        counts.trace(store, patch)
        attempt = claim(api, machine, "ops")
    totals = counts.totals
    assert attempt and attempt["job_id"] == msg["id"]
    print("claim", dict(totals), "claim copies", dict(counts.copies), "post copies", dict(posted))
    assert totals["write_steps"] > 0
    assert not totals["assignment_first"]
    assert not counts.copies and not posted


def test_company_reads_leave_group_and_rule_edits_independent(api, monkeypatch):
    send(api, "POST", "groups", {"name": "Export"})
    with api.app.state.store.transaction() as c:
        active_rule(c)
        old = row_clock.roster(c, shared=True)
        counts = ClaimCounts(monkeypatch)
        with measuring(counts):
            learned._direct_boss(c, "ops")
            assert "Count totals" in run_header.org_rules_ranked(c, "ops")
            assert org_rules._ctx(c)["roster"] == old
            assert groups.names(c)["export"] == groups._snapshot(c)["export"]["name"]
            assert not counts.copies
        edit = groups._roster(c)
        edit["org_groups"]["export"]["name"] = "Changed"
        edit["people"].clear()
        assert old["org_groups"]["export"]["name"] == "Export" and old["people"]
        next(r for r in org_rules._active(c) if r["id"] == "export")["who"]["bots"].clear()
        assert "Count totals" in run_header.org_rules_ranked(c, "ops")
    send(api, "PATCH", "groups/export", {"name": "Reports"})
    assert old["org_groups"]["export"]["name"] == "Export"


@pytest.mark.parametrize("wire", [False, True])
def test_page_checks_are_batched_and_isolated_by_viewer(api, monkeypatch, wire):
    public, attempt = promoted(api)
    response = page(api, attempt, name="private.html", title="Draft", data=b"<html>Draft</html>")
    assert response.status_code == 200, response.text
    private = response.json()["page"]["file_id"]
    shared = {"file": public, "title": "Open"}
    secret = {"file": private, "title": "Draft"}
    refs = {"links": [shared, secret]}
    store, auth = api.app.state.store, api.app.state.auth
    cid = post(api, "chat/finance", {"text": "Links"})["conversation_id"]
    rows = [{"id": f"link-{n}", "refs": refs} for n in range(36)]
    with store.transaction() as c:
        # Legacy pages inherit the originating chat's permissions and blob provenance.
        c.execute("UPDATE pages SET own_permissions=0,audience=NULL WHERE file_id=?", (private,))
        c.executemany(
            "INSERT INTO messages(id,conversation_id,sender_id,kind,body,created_at,refs,seq) "
            "VALUES(?,?,'bot:finance','message','Links',?,?,?)",
            [(r["id"], cid, H.now(), encode(refs), 100 + n) for n, r in enumerate(rows)],
        )
    rows[0]["refs"] = {"links": [shared]}  # Only the stored JSON still carries the private page.
    real, checks = task_privacy.blob_readable, []

    def checked(*args, **kwargs):
        checks.append(args[2])
        return real(*args, **kwargs)

    monkeypatch.setattr(task_privacy, "blob_readable", checked)
    with store.read_transaction() as c:
        for name in ("cara", "ben"):
            who = Identity("human:" + name, "human", name + "@acme.example")
            expected = {
                "links": [shared, secret if name == "ben" else {"removed": True, "label": "A page you can't open"}]
            }
            checks.clear()
            with statements(c) as sql:
                if wire:
                    shown = runner_wire.messages(c, deepcopy(rows), who=who, auth=auth)
                else:
                    shown = task_privacy.page(c, who, cid, auth=auth, limit=36)["messages"]
            assert len(shown) == len(rows)
            for m in shown:
                assert m["refs"] == (rows[0]["refs"] if wire and m["id"] == "link-0" else expected)
                if wire:
                    assert json.loads(m["refs_json"]) == expected
            lookups = sum(
                any(t in s for t in ("page_identities", "bot_files", "bot_file_versions", "FROM pages")) for s in sql
            )
            print("wire", wire, name, "page queries", lookups, "blob checks", len(checks))
            assert 0 < len(checks) <= 2
            assert lookups <= 20
