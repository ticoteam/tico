"""Deleting a person (backend/entities/erase.py) on the API fixture's team: ana is the owner, ben an Admin (bot_admins in the
fixture), cara a member. What these pin: the erase leaves no row that names the person in any table of the database (the
test scans every column of every table, so a table added later is covered too); the company's own rows stay; an erased
identifier is not created again by upsert, and the
suppression keeps only a salted hash; only the owner or an Admin may erase, a bot or a member may not, self is never erased,
and the audit row keeps a reason code, never the name.
"""

import json
import sqlite3

import pytest

from backend import hubdb as H
from backend.entities import erase as ER
from backend.entities import store as ES
from backend.tests.helpers.api import get, headers  # noqa: F401

ANA, BEN, CARA, BOT = "human:ana", "human:ben", "human:cara", "bot:ops"
# What names the person in the database: her id, names, addresses and CRM id. A scan for any of them must find nothing.
NEEDLES = ("person/jane-ortiz", "Jane Ortiz", "Jane O.", "jane@example.test", "j.ortiz@example.test", "cl_4411")


def tx(api):
    return api.app.state.store.transaction()


def refused(fn, *args, **kwargs):
    with pytest.raises(H.Refused) as error:
        fn(*args, **kwargs)
    return error.value


def _setup(c):
    ES.add_attribute(c, ANA, "person", "title", "Title", "text", "The job title the person holds.")
    ES.add_attribute(c, ANA, "person", "work_email", "Work email", "email", "A work address the person uses.")
    ES.ensure_self(c, company_name="Acme Lights", domain="acme.example")


def _rows_naming(c, needles):
    """Every table, every column: the tables and columns that hold a needle, with how many rows. The whole database is
    scanned, so a table nobody listed here still fails the test."""
    hits = []
    for (table,) in c.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
        columns = [row[1] for row in c.execute(f'PRAGMA table_info("{table}")').fetchall()]
        for column in columns:
            for needle in needles:
                count = c.execute(
                    f'SELECT count(*) FROM "{table}" WHERE instr(lower(CAST("{column}" AS TEXT)), ?) > 0',
                    (needle.lower(),),
                ).fetchone()[0]
                if count:
                    hits.append(f"{table}.{column} ({needle}): {count}")
    return hits


def _a_person_with_everything(c):
    """Jane, with a row in every table an erase must clear: values and their history, identifiers, links, notes, activities,
    connections, mentions, external refs, sources, and a merged-away duplicate."""
    harbor = ES.upsert(c, ANA, "organization", match={"domain": "harbor.example"}, name="Harbor Works")["id"]
    jane = ES.upsert(
        c, ANA, "person", match={"email": "jane@example.test"}, name="Jane Ortiz", values={"title": "CFO"}
    )["id"]
    ES.upsert(c, ANA, "person", match={"id": jane}, values={"title": "Chief Financial Officer"})
    ES.add_source(c, ANA, jane, "sync", "contacts-sheet")
    ES.link(c, ANA, jane, "works_at", harbor)
    ES.note(c, ANA, jane, "Asked for the old price list")
    ES.note(c, ANA, harbor, "Harbor's account note")
    drop = ES.upsert(c, ANA, "person", match={"email": "j.ortiz@example.test"}, name="Jane O.")["id"]
    ES.merge(c, ANA, jane, drop)
    now = H.now()
    c.execute(
        "INSERT INTO entity_activities (id, entity_id, kind, occurred_at, summary) VALUES ('act_jane', ?, 'email', ?, 'Replied')",
        (jane, now),
    )
    c.execute(
        "INSERT INTO entity_connections (id, entity_id, actor_type, actor_id, interactions_count, strength) "
        "VALUES ('conn_jane', ?, 'human', 'ben', 3, 0.5)",
        (jane,),
    )
    c.execute(
        "INSERT INTO entity_mentions (id, mentionable_type, mentionable_id, entity_id, role, quote, created_at) "
        "VALUES ('men_jane', 'task', 'task_jane', ?, 'mentioned', 'Jane asked for terms', ?)",
        (jane, now),
    )
    c.execute(
        "INSERT INTO entity_lookups (id, attempt_id, entity_id, created_at) VALUES ('look_jane', 'att_jane', ?, ?)",
        (jane, now),
    )
    c.execute(
        "INSERT INTO entity_external_refs (id, entity_id, connection_id, system, external_type, external_id, url, revision, "
        "synced_at, status) VALUES ('ext_jane', ?, 'conn_close', 'close', 'contact', 'cl_4411', '', '', ?, 'active')",
        (jane, now),
    )
    return jane, harbor


def test_an_erase_leaves_no_row_that_names_the_person(api):
    with tx(api) as c:
        _setup(c)
        jane, harbor = _a_person_with_everything(c)
        # The scan sees the person before the erase; without that the empty scan below would prove nothing.
        assert _rows_naming(c, NEEDLES)

        result = ER.erase(c, ANA, jane, "request")

        assert result["type"] == "person"
        assert result["removed"]["entities"] == 2  # Jane and the duplicate merged into her
        assert _rows_naming(c, NEEDLES) == []
        assert ES.card(c, ANA, jane) is None
        assert ES.get(c, ANA, "jane@example.test") == []
        # The company's own rows stay: Harbor and its note.
        assert ES.card(c, ANA, harbor)["notes"][0]["body"] == "Harbor's account note"


def test_an_erased_identifier_is_not_created_again(api):
    with tx(api) as c:
        _setup(c)
        jane, _harbor = _a_person_with_everything(c)
        ER.erase(c, ANA, jane, "request")

        assert ES.is_suppressed(c, "email", "Jane@Example.Test")
        assert not ES.is_suppressed(c, "email", "ana.marsh@example.test")
        # A new entity from the erased address is refused, whatever its name; so is the merged duplicate's address.
        err = refused(ES.upsert, c, ANA, "person", match={"email": "jane@example.test"}, name="Jane Ortiz")
        assert err.rule == "suppressed"
        err = refused(ES.upsert, c, ANA, "person", match={"email": "j.ortiz@example.test"}, name="Jane O.")
        assert err.rule == "suppressed"
        # A value that sets the address on a new entity is refused the same way.
        err = refused(
            ES.upsert, c, ANA, "person", match={"name": "J. Ortiz"}, values={"work_email": "JANE@example.test"}
        )
        assert err.rule == "suppressed"
        # Everyone else is unaffected.
        assert ES.upsert(c, ANA, "person", match={"email": "ana.marsh@example.test"}, name="Ana Marsh")["created"]
        # The suppression keeps a salted hash, never the address.
        stored = c.execute("SELECT kind, value_hash, reason FROM entity_suppressions").fetchall()
        assert stored and all("jane" not in repr(row).lower() for row in stored)
        assert {row[2] for row in stored} == {"request"}


def test_only_the_owner_or_an_admin_erases_a_person(api):
    with tx(api) as c:
        _setup(c)
        jane, _harbor = _a_person_with_everything(c)
        assert refused(ER.erase, c, CARA, jane, "request").rule == "forbidden"
        assert refused(ER.erase, c, BOT, jane, "request").rule == "forbidden"
        assert ES.card(c, ANA, jane) is not None
        # The owner's own company is never erased, whoever asks.
        assert refused(ER.erase, c, ANA, ES.SELF_ID, "request").rule == "kind"
        # An Admin may erase.
        ER.erase(c, BEN, jane, "request")
        assert ES.card(c, ANA, jane) is None


def test_the_reason_is_a_short_code_so_the_audit_keeps_no_name(api):
    with tx(api) as c:
        _setup(c)
        jane, _harbor = _a_person_with_everything(c)
        assert refused(ER.erase, c, ANA, jane, "Jane Ortiz asked to be forgotten").rule == "kind"
        assert refused(ER.erase, c, ANA, jane, "").rule == "kind"
        assert ES.card(c, ANA, jane) is not None

        ER.erase(c, ANA, jane, "request")
        audit = c.execute("SELECT actor, after FROM audit_log WHERE object LIKE 'directory_erase:%'").fetchall()
        assert len(audit) == 1 and audit[0][0] == ANA
        after = json.loads(audit[0][1])
        assert after["reason"] == "request"
        assert all(needle.lower() not in audit[0][1].lower() for needle in NEEDLES)


def test_an_entity_a_project_names_is_kept_for_the_books(api):
    """An organization no contact holds, but a project's customer: the erase is refused with a 409 that names what keeps
    it, and nothing goes. The check reads every table with a key to entities, so a business table added later counts."""
    from backend.store import Problem

    with tx(api) as c:
        _setup(c)
        acme = ES.upsert(c, ANA, "organization", match={"domain": "builders.example"}, name="Acme Builders")["id"]
        c.execute(
            "INSERT INTO projects (id, name, customer_id, created_at, created_by_id) "
            "VALUES ('prj-roof', 'Roof', ?, '2026-11-01T00:00:00Z', ?)",
            (acme, ANA),
        )
        with pytest.raises(Problem) as error:
            ER.erase(c, ANA, acme, "request")
        assert (error.value.status, error.value.code) == (409, "kept_for_books")
        assert error.value.detail == (
            "Kept for the books: Acme Builders has Finance records (projects). Erase them in Finance first."
        )
        assert c.execute("SELECT 1 FROM entities WHERE id = ?", (acme,)).fetchone()
        assert c.execute("SELECT customer_id FROM projects WHERE id = 'prj-roof'").fetchone()[0] == acme
