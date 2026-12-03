"""Finance per store (backend/store_hooks.py): two stores in one process each reach their own Finance and their own
step for a Finance OK, never the other's, and the org chart's changes reach Finance through backend/org_hooks.py."""

import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

from backend import api_routing, area_hooks, execution, org_hooks, store_hooks, task_asks
from backend.store import H
from backend.tests.helpers import engine as X
from backend.tests.helpers.company import company_store

ANA = X.ANA


class Books:
    """A Finance that records what reached it, by name: one per store."""

    def __init__(self, name, refuses=False):
        self.name, self.refuses, self.heard = name, refuses, []

    def run_hold(self, c, bot, job_id):
        self.heard.append(("hold", bot, job_id))
        return self.refuses

    def run_ended(self, c, job_id, turn_id, at):
        self.heard.append(("ended", job_id, turn_id))

    def revalidate_org(self, c):
        self.heard.append(("org",))

    def is_set_up(self, c):
        return self.name == "on"


@pytest.fixture
def fresh(monkeypatch):
    """Nothing bound to any store but what the test binds, and its own org chart subscribers."""
    monkeypatch.setattr(area_hooks, "_finance_stores", store_hooks.StoreHooks())
    monkeypatch.setattr(task_asks, "_ON_OK_STORES", store_hooks.StoreHooks())
    monkeypatch.setattr(org_hooks, "_subscribers", [])


@pytest.fixture
def two(tmp_path, api_database, fresh):
    (tmp_path / "one").mkdir()
    (tmp_path / "other").mkdir()
    one = company_store(tmp_path / "one", api_database)
    other = company_store(tmp_path / "other", api_database)
    yield one, other
    one.close()
    other.close()


def test_each_store_holds_and_settles_runs_on_its_own_finance_and_one_that_registered_none_on_the_process(
    two, tmp_path, monkeypatch
):
    one, other = two
    process, on, off = Books("process"), Books("on", refuses=True), Books("off")
    monkeypatch.setattr(area_hooks, "_finance", process)
    area_hooks.register_finance(on, store=one)
    area_hooks.register_finance(off, store=other)
    area_hooks.register_finance(off, store=other)  # registering again for one store changes no other store's
    with one.transaction() as c:
        assert execution.finance_run_hold(c, "coder", "job-1") is True
        execution.finance_run_ended(c, "job-1", "turn-1")
    with other.transaction() as c:
        assert execution.finance_run_hold(c, "coder", "job-2") is False
    with closing(sqlite3.connect(tmp_path / "third.sqlite", isolation_level=None)) as c:
        execution.finance_run_hold(c, "coder", "job-3")
    assert on.heard == [("hold", "coder", "job-1"), ("ended", "job-1", "turn-1")]
    assert off.heard == [("hold", "coder", "job-2")]
    assert process.heard == [("hold", "coder", "job-3")]


def test_every_connection_to_a_stores_file_reaches_that_stores_finance(two):
    one, _ = two
    area_hooks.register_finance(Books("on"), store=one)
    with closing(H.connect(one.settings.db_path)) as c:
        assert area_hooks.finance().is_set_up(c) is True


def test_a_store_with_finance_off_reaches_its_own_and_is_no_lookup_error_while_the_process_has_none(two, monkeypatch):
    one, other = two
    monkeypatch.setattr(area_hooks, "_finance", None)
    off = Books("off")
    area_hooks.register_finance(off, store=one)
    with one.transaction() as c:
        assert area_hooks.finance().run_hold(c, "coder", "job-1") is False
        assert execution.finance_run_hold(c, "coder", "job-2") is False
    assert off.heard == [("hold", "coder", "job-1"), ("hold", "coder", "job-2")]
    with other.transaction() as c, pytest.raises(LookupError, match="register_modules"):
        area_hooks.finance().is_set_up(c)  # a store that registered none has no Finance to reach


def test_a_finance_refusal_holds_nothing_and_refuses_no_run(two, monkeypatch):
    from backend.modules.finance.finance.core.errors import INVALID, FinanceError
    from backend.modules.finance import registration as finance_reg

    def refuses(c, bot, job_id, at=None):
        c.execute("CREATE TABLE half_made_hold(x)")  # what it wrote before refusing goes with it
        raise FinanceError(INVALID, "No budget covers this run")

    monkeypatch.setattr(finance_reg, "_finance_actions", SimpleNamespace(run_hold=refuses, FinanceError=FinanceError))
    one, _ = two
    area_hooks.register_finance(finance_reg.FINANCE, store=one)
    with one.transaction() as c:
        assert execution.finance_run_hold(c, "coder", "job-1") is False
        assert not c.execute("SELECT 1 FROM sqlite_master WHERE name='half_made_hold'").fetchone()


def _asked(store, subject):
    """A bot asks Ana for an OK of `subject` in `store`, and she opens its preview: (requirement id, shown hash)."""
    content = {"amount_cents": 1200, "payee": "Acme Paper"}
    with store.transaction() as c:
        for slug in ("builder", "reviewer", "manager"):
            X.bot(c, slug)
        X.pipeline(c, manager="bot:manager")
        asked = task_asks.ask_ok(
            c, "bot:builder", ANA, "Pay this bill?", shows=[subject], subject=subject, content=content
        )
        rid = asked["requirement_id"]
        return rid, task_asks.show(c, ANA, rid, content, own_click=True)


def test_a_finance_ok_runs_only_its_own_stores_step_and_a_store_with_finance_off_refuses_it(two, monkeypatch):
    one, other = two
    ran = []
    monkeypatch.setitem(task_asks.ON_OK, "finance", lambda conn, grant, ctx: ran.append(("process", grant["subject"])))
    task_asks.register_on_ok("finance", lambda conn, grant, ctx: ran.append(("one", grant["subject"])), store=one)
    task_asks.register_on_ok("finance", None, store=other)
    first, shown = _asked(one, "finance:act-1")
    with one.transaction() as c:
        task_asks.give_ok(c, ANA, first, shown, own_click=True, ctx=task_asks.Context())
        assert task_asks.standing(c, first) == task_asks.OK
    second, shown = _asked(other, "finance:act-2")
    with other.transaction() as c, pytest.raises(H.Refused, match="not running here"):
        task_asks.give_ok(c, ANA, second, shown, own_click=True, ctx=task_asks.Context())
    with other.read() as c:
        assert task_asks.standing(c, second) == task_asks.WAITING
    assert ran == [("one", "finance:act-1")]


def test_only_a_store_turns_a_kinds_step_off():
    with pytest.raises(ValueError, match="store"):
        task_asks.register_on_ok("finance", None)


def test_finance_registers_its_ok_step_and_core_names_none_of_its_own():
    from backend.modules.finance import registration as finance_reg

    api_routing.register_modules()
    assert task_asks.ON_OK["finance"] is finance_reg.finance_ok


def test_an_org_change_tells_nobody_until_finance_subscribes_and_then_its_stores_finance(two, monkeypatch):
    from backend.modules.finance import registration as finance_reg

    one, other = two
    revalidated = []
    monkeypatch.setattr(
        finance_reg, "_finance_actions", SimpleNamespace(revalidate_org=lambda c: revalidated.append(c))
    )
    monkeypatch.setattr(area_hooks, "_finance", finance_reg.FINANCE)
    monkeypatch.setattr(org_hooks, "_subscribers", [])  # after the stores' initialize, which registers the modules
    with one.transaction() as c:
        org_hooks.changed(c)  # nobody subscribed: nothing to tell, and no error
    assert revalidated == []
    finance_reg.register()
    finance_reg.register()  # once a process: a second registration subscribes nothing twice
    off = Books("off")
    area_hooks.register_finance(off, store=other)
    with one.transaction() as c:
        org_hooks.changed(c)
        assert revalidated == [c]
    with other.transaction() as c:
        org_hooks.changed(c)
    assert len(revalidated) == 1 and off.heard == [("org",)]


def test_a_finance_ok_with_no_step_stays_waiting_until_a_click_runs_the_restored_step(two, monkeypatch):
    one, _ = two
    ran = []
    monkeypatch.delitem(task_asks.ON_OK, "finance", raising=False)
    rid, shown = _asked(one, "finance:act-1")
    with one.transaction() as c, pytest.raises(H.Refused, match="not running here"):
        task_asks.give_ok(c, ANA, rid, shown, own_click=True, ctx=task_asks.Context())
    with one.read() as c:
        assert task_asks.standing(c, rid) == task_asks.WAITING
    monkeypatch.setitem(task_asks.ON_OK, "finance", lambda conn, grant, ctx: ran.append(grant["subject"]))
    with one.transaction() as c:
        task_asks.give_ok(c, ANA, rid, shown, own_click=True, ctx=task_asks.Context())
        assert task_asks.standing(c, rid) == task_asks.OK
    assert ran == ["finance:act-1"]


def test_a_store_reopened_on_its_file_starts_with_none_of_the_old_stores_hooks(two, monkeypatch):
    from backend.store import Store

    one, _ = two
    process = Books("process")
    monkeypatch.setattr(area_hooks, "_finance", process)
    old = Books("off")
    area_hooks.register_finance(old, store=one)
    task_asks.register_on_ok("finance", None, store=one)
    one.close()  # closed, though still referenced here
    with closing(H.connect(one.settings.db_path)) as c:
        assert area_hooks.finance_of(c) is process  # its hooks went with the close
    reopened = Store(one.settings)
    try:
        with reopened.transaction() as c:
            area_hooks.finance().run_hold(c, "coder", "job-1")
            assert task_asks.on_ok(c, "finance") is task_asks.ON_OK.get("finance")
    finally:
        reopened.close()
    assert old.heard == [] and process.heard == [("hold", "coder", "job-1")]


def test_a_new_store_on_a_live_stores_file_starts_with_none_and_two_open_stores_never_share_a_files_hooks(
    two, monkeypatch
):
    from backend.store import Store

    one, _ = two
    monkeypatch.setattr(area_hooks, "_finance", Books("process"))
    area_hooks.register_finance(Books("off"), store=one)
    task_asks.register_on_ok("finance", None, store=one)
    second = Store(one.settings)  # the first is still open and referenced
    try:
        with second.transaction() as c:
            assert area_hooks.finance_of(c) is area_hooks._finance
            assert not isinstance(task_asks.on_ok(c, "finance"), store_hooks.Off)
        task_asks.register_on_ok("finance", None, store=second)
        with pytest.raises(ValueError, match="Another open Store"):
            task_asks.register_on_ok("finance", None, store=one)  # never mixed into the second store's hooks
        area_hooks.register_finance(Books("off"), store=second)
        with pytest.raises(ValueError, match="Another open Store"):
            area_hooks.register_finance(Books("on"), store=one)
        with second.transaction() as c:
            assert isinstance(task_asks.on_ok(c, "finance"), store_hooks.Off)
            assert area_hooks.finance_of(c).name == "off"
    finally:
        second.close()


def test_a_files_hooks_have_one_owner_across_every_kind_of_hook(two, monkeypatch):
    from backend.store import Store

    one, _ = two
    monkeypatch.setattr(area_hooks, "_finance", Books("process"))
    second = Store(one.settings)  # the first is still open and referenced
    try:
        area_hooks.register_finance(Books("off"), store=one)
        with pytest.raises(ValueError, match="Another open Store"):
            task_asks.register_on_ok(
                "finance", None, store=second
            )  # never one file's Finance from one, its step from the other
        task_asks.register_on_ok("finance", None, store=one)  # one owner binds as many kinds as it has
        with closing(H.connect(one.settings.db_path)) as c:
            assert area_hooks.finance_of(c).name == "off"
            assert isinstance(task_asks.on_ok(c, "finance"), store_hooks.Off)
    finally:
        second.close()


def test_an_ok_already_given_stays_given_after_its_stores_step_is_turned_off(two):
    one, _ = two
    ran = []
    task_asks.register_on_ok("finance", lambda conn, grant, ctx: ran.append(grant["subject"]), store=one)
    rid, shown = _asked(one, "finance:act-1")
    with one.transaction() as c:
        given = task_asks.give_ok(c, ANA, rid, shown, own_click=True, ctx=task_asks.Context())
    task_asks.register_on_ok("finance", None, store=one)
    with one.transaction() as c:
        assert task_asks.give_ok(c, ANA, rid, shown, own_click=True, ctx=task_asks.Context()) == given
        assert task_asks.standing(c, rid) == task_asks.OK
    assert ran == ["finance:act-1"]
