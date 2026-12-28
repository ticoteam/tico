"""Inbound mail's loop (backend/inbound.py `Inbound.periodic`, backend/loops.py): a pass at once, then one every 15 s,
each a real tick against the test's own store. Retention runs with no key; a failed pass is dropped silently and the
next one runs; the lifespan's stop ends a rest at once. Rests are scripted, or ended by the stop, never waited out."""

import asyncio
import dataclasses
import logging
import time

import pytest

from backend import inbound, loops
from backend.app import create_app
from backend.loops import Periodic
from backend.tests.helpers.api import api_settings
from backend.tests.helpers.loops import HANG, Script, offload, run


def built(tmp_path, monkeypatch, **settings):
    """An app that is never served, so no loop of its own runs: the test drives the inbound loop. No inbound key, so
    nothing is pulled from HQ and a pass is retention alone."""
    monkeypatch.delenv("TICO_INBOUND_KEY", raising=False)
    monkeypatch.setenv("TICO_INBOUND_URL", "https://hq.example.test")
    app = create_app(dataclasses.replace(api_settings(tmp_path), **settings))
    app.state.store.initialize()
    return app


@pytest.fixture
def app(tmp_path, monkeypatch):
    return built(tmp_path, monkeypatch)


def old_message(svc):
    """One delivered message, received past the retention cutoff, with its body and code still stored."""
    with svc.store.transaction() as c:
        inbound.save_inbox(
            c,
            {
                "inbox_id": "ibx_b",
                "kind": "email",
                "name": "ibx_b",
                "address": "ibx_b@example.test",
                "state": "active",
                "created_by": "human:ana",
                "period_end": None,
                "cancel_pending": 0,
            },
        )
    svc.ingest(
        {
            "deliveries": [
                {
                    "hq_seq": 1,
                    "delivery_id": "ses:old:ibx_b",
                    "inbox_id": "ibx_b",
                    "kind": "email",
                    "received_at": time.time(),
                    "from": "Login <login@example.test>",
                    "subject": "Sign in",
                    "text": "Your verification code is 123456.",
                }
            ],
            "gaps": [],
            "cursor": 1,
        }
    )
    # Received past the cutoff: an ingest purges too, so the message is backdated after it.
    with svc.store.transaction() as c:
        c.execute("UPDATE inbound_messages SET received_at=?", (time.time() - inbound.RETENTION - 60,))
    svc.purged_at = 0.0  # the loop's pass is the next purge


def stored(svc):
    with svc.store.read() as c:
        return dict(c.execute("SELECT body,code,retention_removed,subject FROM inbound_messages").fetchone())


def failed_runs(store):
    with store.read() as c:
        return [row[0] for row in c.execute("SELECT job FROM system_runs WHERE ok=0")]


def test_inbound_passes_at_once_then_every_fifteen_seconds(app):
    svc = app.state.inbound
    assert svc.off, "no key: a pass never calls HQ"
    periodic = svc.periodic()
    assert (periodic.name, periodic.wait_first, periodic.interval()) == ("inbound", False, 15)
    assert periodic.on_error is Periodic.on_error, "a failed pass is dropped, as before"
    log = []
    periodic.rest = Script(log, stop_at=3)
    run(periodic)
    assert log == [("rest", 15)] * 3
    assert (periodic.passes, periodic.failures, periodic.running) == (3, 0, False)


def test_a_real_pass_purges_expired_content_with_no_key_and_keeps_its_metadata(app):
    svc = app.state.inbound
    old_message(svc)
    assert stored(svc)["body"] is not None, "seeded with its body"
    periodic = svc.periodic()
    periodic.rest = Script([], stop_at=1)
    run(periodic)
    row = stored(svc)
    assert (row["body"], row["code"], row["retention_removed"]) == (None, None, 1)
    assert row["subject"] == "Sign in", "metadata stays"
    assert periodic.passes == 1


def break_retention(svc):
    """The next purge fails where a broken database would fail it: its table is gone."""
    with svc.store.transaction() as c:
        c.execute("ALTER TABLE inbound_messages RENAME TO gone_inbound_messages")
    svc.purged_at = 0.0


def test_a_failed_pass_is_dropped_silently_and_the_next_pass_runs(app, caplog):
    svc = app.state.inbound
    break_retention(svc)
    periodic = svc.periodic()
    log = []
    periodic.rest = Script(log, stop_at=2)
    with caplog.at_level(logging.DEBUG):
        run(periodic)
    # The first pass's purge fails; the second runs (its purge is not due again for PURGE_EVERY seconds) and passes.
    assert (periodic.passes, periodic.failures, periodic.last_error) == (2, 1, "OperationalError")
    assert log == [("rest", 15)] * 2, "a failure keeps the pace"
    said = [r for r in caplog.records if r.name in ("tico.loops", "tico.inbound") or "inbound" in r.getMessage()]
    assert said == [], "nothing is logged: the stable error code is in Settings, as on main"
    assert failed_runs(app.state.store) == [], "a server whose timers are off records no run"


def test_with_timers_on_each_pass_is_a_run_of_inbound_mail(tmp_path, monkeypatch):
    app = built(tmp_path, monkeypatch, scheduler_enabled=True)
    svc = app.state.inbound
    break_retention(svc)
    periodic = svc.periodic()
    periodic.rest = Script([], stop_at=1)
    run(periodic)
    assert (periodic.passes, periodic.failures) == (1, 1)
    assert failed_runs(app.state.store) == ["inbound_mail"], "the failed pass is its run in Automations > Routines"


def test_the_lifespan_stop_ends_a_rest_at_once(app):
    """The rest is an hour long here: only the stop can end it before the test's own deadline."""
    periodic = app.state.inbound.periodic()
    periodic.every = 3600

    async def go():
        stop, resting = asyncio.Event(), asyncio.Event()

        async def rest(stop, seconds):
            resting.set()
            return await loops.rest(stop, seconds)

        periodic.rest = rest
        task = asyncio.create_task(periodic.run(stop, offload))
        await asyncio.wait_for(resting.wait(), HANG)
        stop.set()
        await asyncio.wait_for(task, HANG)

    asyncio.run(go())
    assert (periodic.passes, periodic.running) == (1, False), "no pass after the stop"
