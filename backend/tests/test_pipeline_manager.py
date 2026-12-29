"""One Manager per pipeline (backend/pipeline_settings.py, backend/waiting_on.py): the migration makes a pipeline's
owner its Manager only when it had none, a stuck task's ladder runs whoever works it, the Manager, the person above
the Manager on the org chart, then the company's person, each once, and `owner_id` in a saved record is the old name
of `manager_id`.

Synthetic rows only (backend/tests/helpers/engine.py): Ana owns the company, Ben is an Admin, Cara is a member.
"""

from pathlib import Path

import pytest

from backend import access as Access
from backend import pipeline_settings as PS
from backend import waiting_on as W
from backend.tests.helpers import engine as X
from backend.tests.helpers.pipeline_settings import ops as _ops
from backend.views import roster

ROOT = Path(__file__).resolve().parents[2]
MIGRATION = ROOT / "backend/migrations/20261207023326_pipeline_manager_from_owner.sql"
ANA, BEN, CARA, DI = X.ANA, "human:ben", "human:cara", "human:di"


@pytest.fixture
def c(company):
    with company.transaction() as conn:
        for slug in ("builder", "manager"):
            X.bot(conn, slug)
        conn.execute("INSERT INTO humans(id,name,email) VALUES('di','Di','di@acme.example')")
        whole = roster(conn)
        Access.save_roster(conn, {**whole, "people": [*whole["people"], {"id": "di", "name": "Di"}]})
        yield conn


def _reports_to(c, person, above):
    whole = roster(c)
    people = [dict(p, reports_to=above) if p["id"] == person else p for p in whole["people"]]
    Access.save_roster(c, {**whole, "people": people})


def test_the_migration_keeps_a_manager_and_makes_the_owner_manager_only_where_there_was_none(c):
    rows = {"kept": ("bot:manager", None), "copied": (None, CARA), "blank": ("", CARA), "both": ("bot:manager", CARA)}
    rows["neither"] = (None, None)
    for pid, (manager, owner) in rows.items():
        X.pipeline(c, pid, pid.title(), ({"name": "Do", "requirements": [{"kind": "owner_done"}]},))
        c.execute("UPDATE pipelines SET manager_id=?, owner_id=? WHERE id=?", (manager, owner, pid))
    c.execute(MIGRATION.read_text())
    got = dict(c.execute("SELECT id, manager_id FROM pipelines WHERE id IN (?,?,?,?,?)", tuple(rows)).fetchall())
    assert got == {"kept": "bot:manager", "copied": CARA, "blank": CARA, "both": "bot:manager", "neither": None}
    # owner_id stays in the table for a person to drop later.
    assert c.execute("SELECT owner_id FROM pipelines WHERE id='both'").fetchone()[0] == CARA


def test_the_ladder_is_whoever_works_it_then_the_manager_then_the_person_above_them_then_the_company(c):
    _reports_to(c, "cara", "di")
    row = {"owner_id": BEN, "assignee_id": "bot:builder", "pipeline": {"manager_id": CARA}}
    assert list(W._people_for(c, row)) == [BEN, CARA, DI, ANA]
    # A bot step is passed over; the same person is named once, where they first come.
    row = {"owner_id": "bot:builder", "assignee_id": CARA, "pipeline": {"manager_id": CARA}}
    assert list(W._people_for(c, row)) == [CARA, DI, ANA]
    # An agent Manager is represented by the person above it on the org chart.
    c.execute("UPDATE bot_config SET reports_to='human:di' WHERE bot='manager'")
    row = {"owner_id": None, "assignee_id": None, "pipeline": {"manager_id": "bot:manager"}}
    assert list(W._people_for(c, row)) == [DI, ANA]
    # Empty steps pass: no Manager, nobody working it, the company's person.
    assert list(W._people_for(c, {"pipeline": {}})) == [ANA]
    X.no_sign_in(c, DI)  # someone who cannot act is passed over
    assert list(W._people_for(c, row)) == [ANA]


def test_the_person_above_a_human_manager_sees_the_pipeline_on_their_ladder(c):
    PS.save(c, BEN, _ops(manager_id=CARA))
    assert W._ladder_people(c, DI)[1] == set()
    _reports_to(c, "cara", "di")
    pid = c.execute("SELECT id FROM pipelines WHERE manager_id=?", (CARA,)).fetchone()[0]
    assert pid in W._ladder_people(c, DI)[1] and pid in W._ladder_people(c, CARA)[1]


def test_owner_id_in_a_saved_record_is_the_old_name_of_manager_id(c):
    alias = {k: v for k, v in _ops(owner_id=CARA).items() if k != "manager_id"}
    saved = PS.save(c, BEN, alias)
    assert saved["manager_id"] == CARA and "owner_id" not in saved
    both = PS.save(c, BEN, dict(saved, manager_id="bot:manager", owner_id=CARA))
    assert both["manager_id"] == "bot:manager"


def test_board_rights_go_to_the_first_person_above_an_agent_manager_never_the_next_one_up(c):
    """Escalation passes over someone who cannot act; rights do not: with the first person above the manager bot unable
    to sign in, the next one up is who a stuck task goes to, and still may not change the board."""
    board = PS.save(c, BEN, _ops())
    c.execute("UPDATE bot_config SET reports_to=? WHERE bot='manager'", (CARA,))
    _reports_to(c, "cara", "di")
    assert PS.may_change(c, CARA, board) and not PS.may_change(c, DI, board)
    X.no_sign_in(c, CARA)
    assert W.person_above(c, "bot:manager") == DI
    assert not PS.may_change(c, DI, board)
