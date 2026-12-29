"""The General Manager (backend/general_manager.py, docs/general-manager.md): built in for every team, the manager of
General, with narrow task rights that never widen privacy; the owner turns it off and on. Synthetic fixtures."""

import json
import shutil
from pathlib import Path

import pytest

from backend import bot_settings as BS
from backend import general_manager as TM
from backend.onboarding import helper_templates
from backend.store import H
from backend.tests.helpers import engine as X
from backend.tests.helpers.goal_manager import BASE
from backend.tests.helpers.onboarding import draft, environment, machine, signed_in  # noqa: F401

TEMPLATE = Path(__file__).resolve().parents[2] / "templates" / "catalog" / "general-manager"
SECRET = "Acme payroll for March"
ANA = "human:ana"
BUILDER, STALLED = "bot:builder", "bot:stalled"  # STALLED has no computer


@pytest.fixture
def c(company):
    """The company with the General Manager built from its template and managing General, a bot that can run and one
    that cannot."""
    with company.transaction() as conn:
        X.bot(conn, TM.SLUG)
        BS.write(conn, TM.SLUG, {"name": TM.SLUG, "runtime": "fake", "status": "active", "template": "general-manager"})
        conn.execute("UPDATE pipelines SET manager_id=? WHERE id='general'", (TM.ACTOR,))
        X.bot(conn, "builder")
        X.bot(conn, "stalled", computer=False)
        yield conn


def _new(c, title="Reconcile the Acme invoices", owner=STALLED, by=ANA, **more):
    return H.task_create(c, by, title, "Details for " + title, owner, lint=False, **more)["id"]


def _version(c, task_id):
    return H.task(c, task_id)["version"]


def test_it_closes_a_bots_request_with_a_note_but_not_a_persons_a_private_task_or_a_field_beyond_its_grant(c):
    asked_by_bot = _new(c, by=BUILDER)
    secret = _new(c, SECRET, by=BUILDER, private=True)
    persons = _new(c, "Pick the Acme venue")
    with pytest.raises(H.Refused, match="moves, notes and reassigns"):
        H.task_update(c, TM.ACTOR, asked_by_bot, title="Renamed", seen_version=_version(c, asked_by_bot))
    with pytest.raises(H.Refused):
        H.task_close(c, TM.ACTOR, secret, "Done long ago", _version(c, secret))
    with pytest.raises(H.Refused, match="task_why|say why"):
        H.task_close(c, TM.ACTOR, asked_by_bot, "", _version(c, asked_by_bot))  # never without saying why
    with pytest.raises(H.Refused) as refused:
        H.task_close(c, TM.ACTOR, persons, "Not needed", _version(c, persons))
    assert refused.value.rule == "task_needs_person"  # a person's request: it asks them instead
    closed = H.task_close(c, TM.ACTOR, asked_by_bot, "Done long ago", _version(c, asked_by_bot))
    assert closed["status"] == "closed"


def test_it_reassigns_only_within_the_owners_department(c):
    task = _new(c, owner=BUILDER)
    X.bot(c, "botops")
    BS.update(c, "botops", {"team": "sales"})
    groups = {"sales": {"name": "Sales", "parent": ""}, "support": {"name": "Support", "parent": ""}}
    c.execute(
        "INSERT OR REPLACE INTO registry_metadata VALUES('people', ?)",
        (json.dumps({"people": [], "org_groups": groups}),),
    )
    assert TM.same_department(c, BUILDER, BUILDER) and not TM.same_department(c, BUILDER, "bot:botops")
    with pytest.raises(H.Refused, match="department"):
        H.task_reassign(c, TM.ACTOR, task, "bot:botops", "Ops has room", _version(c, task))


def built(environment):
    api = environment(seed={}, cards=BASE)
    shutil.copytree(TEMPLATE, Path(api.app.state.store.settings.catalog_dir) / "general-manager")
    machine(api)
    draft(api)
    api.post("/api/v2/setup/complete", json={}, headers=signed_in())
    return api


def test_it_is_built_in_active_and_outside_the_org_chart(environment):
    api = built(environment)
    with api.app.state.store.read() as conn:
        assert H.bot(conn, TM.SLUG)["state"] == "active"
        assert api.app.state.auth.system_bot(TM.SLUG)
    assert "general-manager" in helper_templates(api.app.state.store.settings)


def test_the_owner_turns_it_off_and_on_and_people_read_whether_it_is_on(environment):
    api = built(environment)
    owner = signed_in  # a fresh Idempotency-Key per write
    assert api.get("/api/v2/general-manager", headers=owner()).json() == {
        "bot": TM.SLUG,
        "name": TM.NAME,
        "state": "active",
        "on": True,
    }
    assert api.post("/api/v2/general-manager/turn-off", json={}, headers=owner()).status_code == 200
    status = api.get("/api/v2/general-manager", headers=owner()).json()
    assert status["state"] == "paused" and not status["on"]
    assert api.post("/api/v2/general-manager/turn-on", json={}, headers=owner()).status_code == 200
    assert api.get("/api/v2/general-manager", headers=owner()).json()["on"]
