"""A company's optional modules (backend/module_state.py): Finance's state is kept in the company's own database
(registry_metadata `modules`), read once at start, and changed by an owner or an admin through
POST /api/v2/modules/{module_id}. A start runs Finance off when its stored state is off (backend/tests/test_finance_off_mode.py
for what that start keeps), and On for `on` and `turning_off`."""

import json
import sqlite3
from contextlib import closing

from fastapi.testclient import TestClient

from backend import backup, devcopy, manage, module_state
from backend.app import create_app
from backend.config import Settings
from backend.store import Store
from backend.tests.helpers.api import api_settings, headers
from backend.tests.helpers.company import seed

ON = {
    "state": "on",
    "off_at_restart": False,
    "requested_by": None,
    "requested_at": None,
    "confirmed_by": None,
    "confirmed_at": None,
}


def stored(path):
    """The `modules` row as it is on disk, or None when there is none."""
    with closing(sqlite3.connect(path)) as c:
        row = c.execute("SELECT value FROM registry_metadata WHERE key='modules'").fetchone()
    return None if row is None else json.loads(row[0])


def closed(store):
    """The store's file with every pooled connection closed, so a copy reads what is committed."""
    store.close()
    return store.settings.db_path


def test_a_database_from_before_modules_reads_finance_on_and_is_not_written(company):
    path = company.settings.db_path
    assert stored(path) is None  # an existing company has no entry
    assert company.module_state() == {"finance": ON}
    assert company.module_state("finance") == ON
    company.initialize()  # the upgrade: a start on the old database
    assert company.module_boot == {"finance": "on"}
    assert stored(path) is None  # reading and starting wrote nothing: zero diff on disk


def test_a_damaged_entry_reads_as_on_and_the_start_still_succeeds(company):
    for value in (
        "not json",
        json.dumps([1, 2]),
        json.dumps({"finance": {"state": "sideways", "off_at_restart": False}}),
        json.dumps({"finance": {"state": "off", "off_at_restart": 1}}),
        "[" * 100_000 + "]" * 100_000,  # nested past the parser's recursion limit
    ):
        with company.transaction() as c:
            c.execute(
                "INSERT INTO registry_metadata VALUES('modules',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (value,),
            )
        assert company.module_state("finance") == ON, value
        company.initialize()
        assert company.module_boot == {"finance": "on"}


def test_a_change_is_kept_across_a_reopen_a_backup_and_a_dev_copy(company, tmp_path):
    changed = company.update_module_state("finance", "human:ana", state="turning_off", off_at_restart=True)
    assert changed["state"] == "turning_off" and changed["off_at_restart"] is True
    assert changed["requested_by"] == "human:ana" and changed["requested_at"]
    path = closed(company)

    reopened = Store(Settings(db_path=path, registry_dir=company.settings.registry_dir))
    assert reopened.module_state("finance") == changed
    reopened.close()

    snapshot = tmp_path / "backup" / "hub.sqlite"
    backup.snapshot(path, snapshot)
    assert stored(snapshot)["finance"] == changed

    copy = tmp_path / "copy" / "hub.sqlite"
    devcopy.build(path, copy, days=30)
    assert stored(copy)["finance"] == changed
    restored = Store(Settings(db_path=copy, registry_dir=company.settings.registry_dir))
    assert restored.module_state("finance") == changed
    restored.close()


def test_a_change_keeps_other_modules_entries_it_does_not_know(company):
    with company.transaction() as c:
        c.execute("INSERT INTO registry_metadata VALUES('modules',?)", (json.dumps({"later": {"state": "off"}}),))
    company.update_module_state("finance", "human:ana", state="turning_off")
    assert stored(company.settings.db_path)["later"] == {"state": "off"}


def test_the_admin_reads_and_moves_finance_and_a_member_may_do_neither(api):
    listed = api.get("/api/v2/modules", headers=headers("ben-test"))
    assert listed.status_code == 200, listed.text
    (finance,) = listed.json()["modules"]
    assert {k: finance[k] for k in ON} == ON
    assert finance["id"] == "finance" and finance["running"] == "on" and finance["restart_pending"] is False
    assert finance["readiness"]["checked"] is True and finance["readiness"]["ready"] is True  # nothing open
    assert finance["phase"] == "on"
    member = api.get("/api/v2/modules", headers=headers("cara-test"))
    assert member.status_code == 403, member.text

    refused = api.post("/api/v2/modules/finance", json={"state": "turning_off"}, headers=headers("cara-test"))
    assert refused.status_code == 403, refused.text
    assert stored(api.app.state.store.settings.db_path) is None  # the refusal wrote nothing

    asked = api.post("/api/v2/modules/finance", json={"state": "turning_off"}, headers=headers("ben-test"))
    assert asked.status_code == 200, asked.text
    assert asked.json()["state"] == "turning_off" and asked.json()["requested_by"] == "human:ben"
    direct = api.post(
        "/api/v2/modules/finance", json={"state": "off", "off_at_restart": True}, headers=headers("ana-test")
    )
    assert direct.status_code == 409, direct.text  # off only at a restart, by its final check (A-6)
    confirmed = api.post("/api/v2/modules/finance", json={"off_at_restart": True}, headers=headers("ana-test"))
    assert confirmed.status_code == 200, confirmed.text
    body = confirmed.json()
    assert body["state"] == "turning_off" and body["phase"] == "ready" and body["requested_by"] == "human:ben"
    assert body["off_at_restart"] is True and body["restart_pending"] is True
    assert body["running"] == "on"  # stored, not yet acted on: the final check runs at the next start
    assert stored(api.app.state.store.settings.db_path)["finance"]["off_at_restart"] is True


def test_going_back_on_clears_off_at_restart_unless_the_same_change_sets_it(company):
    company.update_module_state("finance", "human:ana", state="turning_off", off_at_restart=True)
    back = company.update_module_state("finance", "human:ana", state="on")
    assert back == ON  # a cancelled turn-off leaves nothing pending
    company.update_module_state("finance", "human:ana", state="turning_off", off_at_restart=True)
    kept = company.update_module_state("finance", "human:ana", state="on", off_at_restart=True)
    assert kept["state"] == "on" and kept["off_at_restart"] is True


def test_unknown_modules_bad_states_and_skipped_steps_are_refused(api):
    unknown = api.post("/api/v2/modules/payroll", json={"state": "off"}, headers=headers("ana-test"))
    assert unknown.status_code == 404, unknown.text
    for body in ({"state": "paused"}, {"state": "off", "extra": 1}, {}, {"off_at_restart": "yes"}):
        bad = api.post("/api/v2/modules/finance", json=body, headers=headers("ana-test"))
        assert bad.status_code == 422, (body, bad.text)
    skipped = api.post("/api/v2/modules/finance", json={"state": "off"}, headers=headers("ana-test"))
    assert skipped.status_code == 409, skipped.text  # on goes to off only through turning_off
    assert stored(api.app.state.store.settings.db_path) is None


def test_every_start_reads_the_state_once_and_finance_set_off_boots_off_at_the_next(tmp_path):
    settings = api_settings(tmp_path)
    app = create_app(settings)
    with TestClient(app) as api:
        with app.state.store.transaction() as c:
            seed(c)
        assert app.state.module_boot == {"finance": "on"}
        app.state.store.update_module_state("finance", "human:ana", state="turning_off")
        app.state.store.update_module_state("finance", "human:ana", state="off")
        (finance,) = api.get("/api/v2/modules", headers=headers("ana-test")).json()["modules"]
        assert finance["running"] == "on" and finance["restart_pending"] is True  # a restart would boot it off
        assert app.state.store.boot_modules() == {"finance": "on"}  # read once: this start runs as it began
    again = create_app(settings)
    with TestClient(again) as api:
        assert again.state.store.module_state("finance")["state"] == "off"
        assert again.state.module_boot == {"finance": "off"}
        (finance,) = api.get("/api/v2/modules", headers=headers("ana-test")).json()["modules"]
        assert finance["running"] == "off" and finance["restart_pending"] is False


def test_manage_initialize_reports_the_modules_it_read(tmp_path, capsys):
    database = tmp_path / "hub.sqlite"
    store = Store(Settings(db_path=database, registry_dir=tmp_path))
    store.initialize()
    store.update_module_state("finance", "human:ana", state="turning_off")
    store.update_module_state("finance", "human:ana", state="off")
    store.close()
    registry = tmp_path / "registry"
    registry.mkdir()
    (registry / "employees.yaml").write_text("defaults: {}\nemployees: []\n")
    (registry / "people.yaml").write_text("people: []\n")
    manage.main(["initialize", str(database), "--registry", str(registry), "--projects", str(tmp_path)])
    assert json.loads(capsys.readouterr().out)["modules"] == {"finance": "off"}


def test_a_module_boots_off_only_when_its_stored_state_is_off():
    assert {state: module_state.boot_mode({**ON, "state": state}) for state in module_state.STATES} == {
        "on": "on",
        "turning_off": "on",
        "off": "off",
    }
