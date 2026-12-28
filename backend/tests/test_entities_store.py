"""The Directory's store (backend/entities/store.py) and the one read rule (backend/entities/visible.py), on the API fixture's
team: ana is the owner, ben and cara are members, all at acme.example.

What these pin: one entity per email; a changed value keeps its old one in history and an unchanged one does not; a field
a connection owns is refused to a person; an ambiguous match is refused, never guessed; a merge unmerges exactly; and the
read rule holds across get, find and card: a teammate's mailbox source hides an entity from everyone else (the owner
included), a `me` note hides its entity from everyone but its author, and a sensitive attribute shows to the system only.
"""

import pytest

from backend import hubdb as H
from backend.modules.channels.mail import mailbox_access as MA
from backend.entities import store as ES
from backend.entities import visible as V
from backend.tests.helpers.api import get, headers  # noqa: F401

ANA, BEN, CARA = "human:ana", "human:ben", "human:cara"


def tx(api):
    return api.app.state.store.transaction()


def refused(fn, *args, **kwargs):
    with pytest.raises(H.Refused) as error:
        fn(*args, **kwargs)
    return error.value


def _setup_types(c):
    ES.add_attribute(c, ANA, "person", "title", "Title", "text", "The job title the person holds.")
    ES.add_attribute(c, ANA, "person", "tax_id", "Tax ID", "text", "The tax identifier.", sensitive=True)
    ES.add_attribute(
        c, ANA, "organization", "crm_stage", "CRM stage", "text", "The stage the CRM holds.", owner="connection:close"
    )


def test_an_email_is_one_entity_and_a_changed_value_keeps_its_history(api):
    with tx(api) as c:
        _setup_types(c)
        first = ES.upsert(
            c, ANA, "person", match={"email": "Jane@Example.Test"}, name="Jane Ortiz", values={"title": "CFO"}
        )
        again = ES.upsert(c, ANA, "person", match={"email": "jane@example.test"}, values={"title": "CFO"})
        assert again["id"] == first["id"] and again["created"] is False

        # An unchanged value refreshes its source and writes no history; a changed one moves the old value to history.
        assert ES.history(c, ANA, first["id"], "title")["rows"] == []
        ES.upsert(c, ANA, "person", match={"id": first["id"]}, values={"title": "Chief Financial Officer"})
        past = ES.history(c, ANA, first["id"], "title")["rows"]
        assert [row["value"] for row in past] == ["CFO"]
        assert ES.card(c, ANA, first["id"])["values"]["title"]["value"] == "Chief Financial Officer"


def test_a_connection_owned_field_is_refused_to_a_person(api):
    with tx(api) as c:
        _setup_types(c)
        ES.upsert(c, ANA, "organization", match={"domain": "acme.example"}, name="Acme Lights")
        err = refused(ES.upsert, c, ANA, "organization", match={"domain": "acme.example"}, values={"crm_stage": "Won"})
        assert err.rule == "owner"


def test_an_identifier_two_entities_share_is_ambiguous_for_get_and_for_upsert(api):
    with tx(api) as c:
        _setup_types(c)
        parent = ES.upsert(c, ANA, "organization", match={"domain": "shared.example"}, name="Parent Co")
        child = ES.upsert(c, ANA, "organization", match={"name": "Child Co"})
        c.execute(
            "INSERT INTO entity_identifiers (entity_id, kind, value, normalized_value, primary_identifier, derived) "
            "VALUES (?, 'domain', 'shared.example', 'shared.example', 0, 0)",
            (child["id"],),
        )
        assert sorted(e["id"] for e in ES.get(c, ANA, "shared.example")) == sorted([parent["id"], child["id"]])
        err = refused(ES.upsert, c, ANA, "organization", match={"domain": "shared.example"}, values={})
        assert err.rule == "ambiguous"


def test_a_merge_redirects_and_an_unmerge_puts_every_row_back(api):
    with tx(api) as c:
        _setup_types(c)
        ES.ensure_self(c, company_name="Acme Lights", domain="acme.example")
        # Not our company: a domain of ours resolves to the self row now, and a merge into self is a self-loop.
        keep = ES.upsert(c, ANA, "organization", match={"domain": "acme-group.example"}, name="Acme Group")["id"]
        drop = ES.upsert(c, ANA, "organization", match={"domain": "old.example"}, name="Acme Old")["id"]
        ES.link(c, ANA, drop, "customer_of", ES.SELF_ID)
        ES.note(c, ANA, drop, "Asked for the old price list")
        before = c.execute("SELECT count(*) FROM entity_identifiers WHERE entity_id = ?", (drop,)).fetchone()[0]

        ES.merge(c, ANA, keep, drop)
        assert [e["id"] for e in ES.get(c, ANA, drop)] == [keep]
        assert c.execute("SELECT count(*) FROM entity_identifiers WHERE entity_id = ?", (drop,)).fetchone()[0] == 0
        assert "customer_of" in c.execute("SELECT self_link_keys FROM entities WHERE id = ?", (keep,)).fetchone()[0]

        ES.unmerge(c, ANA, drop)
        assert [e["id"] for e in ES.get(c, ANA, drop)] == [drop]
        assert c.execute("SELECT count(*) FROM entity_identifiers WHERE entity_id = ?", (drop,)).fetchone()[0] == before
        assert c.execute("SELECT self_link_keys FROM entities WHERE id = ?", (keep,)).fetchone()[0] == ""
        assert c.execute("SELECT from_entity_id FROM entity_links WHERE link_key = 'customer_of'").fetchone()[0] == drop
        assert c.execute("SELECT count(*) FROM entity_notes WHERE entity_id = ?", (drop,)).fetchone()[0] == 1


def _mention(c, entity_id, text_id):
    row = {"entity_id": entity_id, "role": "mentioned", "quote": "x", "occurrence": 0, "confidence": 1.0}
    ES.replace_link_mentions(c, "message", text_id, "r1", [{**row, "method": "exact", "status": "linked"}])


def _owner(c, table, row_id):
    return c.execute(f"SELECT entity_id FROM {table} WHERE id = ?", (row_id,)).fetchone()[0]


def test_an_unmerge_waits_for_the_later_merge_of_its_kept_entity_to_be_undone_first(api):
    with tx(api) as c:
        _setup_types(c)
        a = ES.upsert(c, ANA, "organization", match={"domain": "a.example"}, name="A Co")["id"]
        b = ES.upsert(c, ANA, "organization", match={"domain": "b.example"}, name="B Co")["id"]
        cc = ES.upsert(c, ANA, "organization", match={"domain": "c.example"}, name="C Co")["id"]
        note_a = ES.note(c, ANA, a, "A's own note")
        ES.merge(c, ANA, b, a)
        ES.merge(c, ANA, cc, b)

        # A's rows now sit on C through B: undoing A first would hand them back while B's undo still claims them.
        assert refused(ES.unmerge, c, ANA, a).rule == "merged"
        assert _owner(c, "entity_notes", note_a) == cc

        ES.unmerge(c, ANA, b)
        ES.unmerge(c, ANA, a)
        assert _owner(c, "entity_notes", note_a) == a
        statuses = dict(c.execute("SELECT id, status FROM entities WHERE id IN (?, ?, ?)", (a, b, cc)).fetchall())
        assert statuses == {a: "active", b: "active", cc: "active"}


def test_an_unmerge_leaves_rows_that_moved_on_since_and_recounts_from_the_rows(api):
    with tx(api) as c:
        _setup_types(c)
        keep = ES.upsert(c, ANA, "organization", match={"domain": "keep.example"}, name="Keep Co")["id"]
        drop = ES.upsert(c, ANA, "organization", match={"domain": "drop.example"}, name="Drop Co")["id"]
        other = ES.upsert(c, ANA, "organization", match={"domain": "other.example"}, name="Other Co")["id"]
        moved_on = ES.note(c, ANA, drop, "Later filed under Other Co")
        _mention(c, drop, "msg_before")
        ES.merge(c, ANA, keep, drop)
        before = c.execute("SELECT last_activity_at FROM entities WHERE id = ?", (keep,)).fetchone()[0]

        # After the merge, a person moves one of the drop's notes elsewhere, and the kept entity is mentioned again.
        c.execute("UPDATE entity_notes SET entity_id = ? WHERE id = ?", (other, moved_on))
        _mention(c, keep, "msg_after")
        later = c.execute("SELECT last_activity_at FROM entities WHERE id = ?", (keep,)).fetchone()[0]
        assert later > before

        ES.unmerge(c, ANA, drop)
        assert _owner(c, "entity_notes", moved_on) == other
        row = c.execute("SELECT mentions_count, last_activity_at FROM entities WHERE id = ?", (keep,)).fetchone()
        assert (row[0], row[1]) == (1, later)
        assert c.execute("SELECT mentions_count FROM entities WHERE id = ?", (drop,)).fetchone()[0] == 1


def test_an_unmerge_keeps_the_last_activity_of_a_mention_a_later_merge_brought(api):
    with tx(api) as c:
        _setup_types(c)
        keep = ES.upsert(c, ANA, "organization", match={"domain": "keep.example"}, name="Keep Co")["id"]
        drop = ES.upsert(c, ANA, "organization", match={"domain": "drop.example"}, name="Drop Co")["id"]
        other = ES.upsert(c, ANA, "organization", match={"domain": "other.example"}, name="Other Co")["id"]
        _mention(c, other, "msg_other")  # created before the merge that is undone
        ES.merge(c, ANA, keep, drop)
        ES.merge(c, ANA, keep, other)
        held = c.execute("SELECT last_activity_at FROM entities WHERE id = ?", (keep,)).fetchone()[0]

        ES.unmerge(c, ANA, drop)
        assert c.execute("SELECT last_activity_at FROM entities WHERE id = ?", (keep,)).fetchone()[0] == held


def test_a_mailbox_source_is_company_visible_while_note_me_remains_restricted(api):
    with tx(api) as c:
        _setup_types(c)
        ana_box = MA.ensure_mailbox(c, "ana@acme.example", person_id="ana", created_by=ANA)
        shared = ES.upsert(c, ANA, "organization", match={"domain": "quiet.example"}, name="Quiet Co")["id"]
        ES.add_source(c, ANA, shared, "mailbox", ana_box["id"], visibility="company")
        theirs = ES.upsert(c, ANA, "organization", match={"domain": "other.example"}, name="Other Co")["id"]
        ES.add_source(c, ANA, theirs, "note_me", BEN, visibility="restricted")

        assert [e["id"] for e in ES.get(c, CARA, "quiet.example")] == [shared]
        assert ES.card(c, CARA, shared)["name"] == "Quiet Co"
        # A restricted note_me source still hides its entity from everyone else (including the workspace owner).
        assert [e["id"] for e in ES.get(c, ANA, "other.example")] == []
        assert ES.card(c, CARA, theirs) is None
        listed = ES.find(c, CARA, "organization", name="other")
        assert listed["rows"] == [] and listed["count"] == 0


def test_mailbox_feed_toggle_stop_and_finance_migration_respect_privacy(api):
    from pathlib import Path
    from backend.entities import ingest as ING

    migration = (
        Path(__file__).resolve().parents[1] / "migrations" / "20261211163500_keep_finance_book_orgs_restricted.sql"
    ).read_text()
    with tx(api) as c:
        _setup_types(c)
        ana_box = MA.ensure_mailbox(c, "ana@acme.example", person_id="ana", created_by=ANA)
        ben_box = MA.ensure_mailbox(c, "ben@acme.example", person_id="ben", created_by=ANA)
        shared_box = MA.ensure_mailbox(c, "support@acme.example", kind="shared", created_by=ANA)

        shared = ES.upsert(c, ANA, "organization", match={"domain": "mailbox-only.example"}, name="Mailbox Only")["id"]
        ES.add_source(c, ANA, shared, "mailbox", ana_box["id"], visibility="company")

        # S2: Finance-first org (finance_book older than mailbox) vs mail-first org reused by Finance (mailbox older).
        fin_first = ES.upsert(c, ANA, "organization", match={"domain": "fin-first.example"}, name="Fin First")["id"]
        c.execute(
            "INSERT INTO entity_sources (id, entity_id, source_type, source_id, visibility, created_at) "
            "VALUES ('s-fin-1', ?, 'finance_book', 'book-1', 'restricted', '2026-01-01T00:00:00Z'), "
            "       ('s-fin-2', ?, 'mailbox', ?, 'company', '2026-01-02T00:00:00Z')",
            (fin_first, fin_first, ana_box["id"]),
        )
        mail_first = ES.upsert(c, ANA, "organization", match={"domain": "mail-first.example"}, name="Mail First")["id"]
        c.execute(
            "INSERT INTO entity_sources (id, entity_id, source_type, source_id, visibility, created_at) "
            "VALUES ('s-mail-1', ?, 'mailbox', ?, 'company', '2026-01-01T00:00:00Z'), "
            "       ('s-mail-2', ?, 'finance_book', 'book-1', 'restricted', '2026-01-02T00:00:00Z')",
            (mail_first, ana_box["id"], mail_first),
        )

        # S4: Shared inbox with feeds_directory=0 and a bot grant effectively feeds the Directory.
        bot_shared = ES.upsert(c, ANA, "organization", match={"domain": "bot-shared.example"}, name="Bot Shared")["id"]
        ES.add_source(c, ANA, bot_shared, "mailbox", shared_box["id"], visibility="company")
        grant = MA.grant(c, ANA, shared_box["id"], "bot", "cpo", "read")
        MA.set_feeds_directory(c, ANA, shared_box["id"], False)

        # Migration re-restricts finance-first org, keeps mail-first and bot-granted shared inbox visible.
        c.executescript(migration)
        assert [e["id"] for e in ES.get(c, CARA, "mailbox-only.example")] == [shared]
        assert [e["id"] for e in ES.get(c, CARA, "fin-first.example")] == []
        assert [e["id"] for e in ES.get(c, CARA, "mail-first.example")] == [mail_first]
        assert [e["id"] for e in ES.get(c, CARA, "bot-shared.example")] == [bot_shared]

        # S4: Revoking the bot grant on a shared inbox with feeds_directory=0 hides its contacts; re-granting restores.
        MA.revoke(c, ANA, shared_box["id"], grant["id"])
        assert [e["id"] for e in ES.get(c, CARA, "bot-shared.example")] == []
        MA.grant(c, ANA, shared_box["id"], "bot", "cpo", "read")
        assert [e["id"] for e in ES.get(c, CARA, "bot-shared.example")] == [bot_shared]

        # S2: Turning ana_box off hides mailbox-only and mail-first; turning it back on restores both, never fin-first.
        MA.set_feeds_directory(c, ANA, ana_box["id"], False)
        assert [e["id"] for e in ES.get(c, CARA, "mailbox-only.example")] == []
        assert [e["id"] for e in ES.get(c, CARA, "mail-first.example")] == []
        # S3: While ana_box is off, mail from that contact to feeding ben_box makes it visible via ben_box.
        ING.from_mail(c, ben_box["id"], {"from_addr": "pat@mailbox-only.example", "from_header": "Pat"})
        assert [e["id"] for e in ES.get(c, CARA, "mailbox-only.example")] == [shared]

        MA.set_feeds_directory(c, ANA, ana_box["id"], True)
        assert [e["id"] for e in ES.get(c, CARA, "mail-first.example")] == [mail_first]
        assert [e["id"] for e in ES.get(c, CARA, "fin-first.example")] == []

        # Stopping a mailbox hides contacts known only from it; turning feed on while stopped does not republish them.
        MA.stop(c, ANA, ana_box["id"])
        assert [e["id"] for e in ES.get(c, CARA, "mail-first.example")] == []
        MA.set_feeds_directory(c, ANA, ana_box["id"], False)
        MA.set_feeds_directory(c, ANA, ana_box["id"], True)
        assert [e["id"] for e in ES.get(c, CARA, "mail-first.example")] == []
        # Reactivating a stopped mailbox republishes when feeds_directory is effectively on.
        c.execute("UPDATE mailboxes SET status='active' WHERE id=?", (ana_box["id"],))
        MA.sync_directory_visibility(c, ana_box["id"])
        assert [e["id"] for e in ES.get(c, CARA, "mail-first.example")] == [mail_first]
        assert [e["id"] for e in ES.get(c, CARA, "fin-first.example")] == []


def test_a_me_note_shows_only_to_its_author_and_never_hides_its_entity(api):
    with tx(api) as c:
        _setup_types(c)
        shared = ES.upsert(c, BEN, "organization", match={"domain": "shared.example"}, name="Shared Co")["id"]
        ES.note(c, BEN, shared, "Prefers phone; the CFO decides", audience="me")

        assert [e["id"] for e in ES.get(c, ANA, "shared.example")] == [shared]
        assert ES.card(c, CARA, shared)["notes"] == []
        notes = ES.card(c, BEN, shared)["notes"]
        assert [note["body"] for note in notes] == ["Prefers phone; the CFO decides"]


def test_a_sensitive_attribute_shows_to_the_system_and_to_no_teammate(api):
    with tx(api) as c:
        _setup_types(c)
        jane = ES.upsert(
            c, ANA, "person", match={"email": "jane@example.test"}, name="Jane Ortiz", values={"tax_id": "12-3456789"}
        )["id"]
        assert "tax_id" not in ES.card(c, CARA, jane)["values"]
        assert "tax_id" not in ES.card(c, ANA, jane)["values"]
        assert ES.card(c, V.SYSTEM, jane)["values"]["tax_id"]["value"] == "12-3456789"


def test_find_pages_by_name_with_a_cursor_and_says_its_count(api):
    with tx(api) as c:
        for n, name in enumerate(("Kilo One", "Kilo Two", "Kilo Three")):
            ES.upsert(c, ANA, "organization", match={"domain": f"kilo{n}.example"}, name=name)
        page = ES.find(c, ANA, "organization", name="kilo", limit=2)
        assert [row["name"] for row in page["rows"]] == ["Kilo One", "Kilo Three"]  # by name_key, then id
        assert page["count"] == 3 and page["approximate"] is False
        rest = ES.find(c, ANA, "organization", name="kilo", limit=2, after=page["next"])
        assert [row["name"] for row in rest["rows"]] == ["Kilo Two"] and rest["next"] is None


def test_add_link_type_normalizes_blank_endpoints_to_none(api):
    with tx(api) as c:
        key = ES.add_link_type(
            c,
            ANA,
            "blank_end_link",
            "Blank End",
            "Blank End Inv",
            "Allows any endpoint when blank",
            from_type="",
            to_type="   ",
        )
        row = c.execute("SELECT from_entity_type, to_entity_type FROM link_types WHERE key=?", (key,)).fetchone()
        assert (row["from_entity_type"], row["to_entity_type"]) == (None, None)
