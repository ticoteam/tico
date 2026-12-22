"""The Pages list reads one snapshot: its filters, its rows and their marks, with each current version read once, and the
check on `task=` without the task's tags. A review's default check model reads no tags of the task it is filed under.
What each answers stays as it is."""

import threading
from contextlib import contextmanager

import pytest

from backend import bot_settings as BS
from backend import check_models, pages, task_asks
from backend.auth import Identity
from backend.store import H
from backend.tests.helpers.api import get, headers, post
from backend.tests.helpers.check_models import parent_turn
from backend.tests.helpers.company import bot
from backend.tests.helpers.task_privacy_reads import traced

ANA = Identity("human:ana", "owner", "ana@acme.example")
MARKS = ("has_app", "live", "approved", "stale_days")
EXPECTED = {
    "plain": (False, False, False, None),
    "live": (False, True, False, None),
    "live-before": (False, False, False, None),
    "app": (True, False, False, None),
    "approved": (False, False, True, None),
    "approved-source": (False, False, True, None),
    "approved-before": (False, False, False, None),
    "stale": (False, False, False, 3),
}
VERSIONS = "JOIN bot_files f ON f.id=v.file_id AND f.current_version=v.version"


def tag_reads(seen):
    return [s for s in seen if "task_tags" in s]


def version_reads(seen):
    """The reads of many files' current versions."""
    return [s for s in seen if VERSIONS in s and "v.file_id IN (" in s]


@pytest.fixture
def task(api):
    bot(api, "ops")
    return post(api, "tasks", {"owner": "ops", "title": "Launch", "body": "Work"})["id"]


@pytest.fixture
def made(api, task):
    """{name: file id} of pages on the task, one for each way a mark is worked out."""

    def make(name):
        fields = {"name": name + ".html", "title": name, "text": f"<p>{name}</p>", "task": task}
        r = api.post("/api/v2/pages", json=fields, headers=headers("ops-test"))
        assert r.status_code == 200, r.text
        return r.json()["page"]["file_id"]

    ids = {name: make(name) for name in (*EXPECTED, "no-version")}
    with api.app.state.store.transaction() as c:

        def page(name, columns):
            c.execute(f"UPDATE pages SET {columns} WHERE file_id=?", (ids[name],))

        def version(name, **changed):
            """A second version, now the current one; a stored version never changes."""
            first = c.execute("SELECT * FROM bot_file_versions WHERE file_id=?", (ids[name],)).fetchone()
            row = {**dict(first), "version": 2, **changed}
            marks = ",".join("?" * len(row))
            c.execute(f"INSERT INTO bot_file_versions({','.join(row)}) VALUES({marks})", tuple(row.values()))
            c.execute("UPDATE bot_files SET current_version=2 WHERE id=?", (ids[name],))

        def approve(name, number):
            asked_on = H.task_create(c, ANA.actor, "Review " + name, "Read it.", "bot:ops", lint=False)["id"]
            subject = f"file:{ids[name]}@{number}"
            asked = task_asks.ask_ok(
                c, "bot:ops", ANA.actor, "Is it ready?", shows=[], subject=subject, content={}, task_id=asked_on
            )
            task_asks.give_ok(c, ANA.actor, asked["requirement_id"], None, own_click=True)

        page("live", "live=1,live_version=1")
        page("live-before", "live=1,live_version=1")
        version("live-before")
        version("app", app='{"reads": []}')
        approve("approved", 1)
        version("approved-source", source_digest="a" * 64)  # an OK pins the source's digest when there is one
        approve("approved-source", 2)
        approve("approved-before", 1)
        version("approved-before")
        page("stale", "cadence='daily'")
        version("stale", created_at=H.shift(H.now(), days=-3))
        c.execute("UPDATE bot_files SET current_version=9 WHERE id=?", (ids["no-version"],))
    return ids


@contextmanager
def connections(store, monkeypatch):
    """The read connections the block borrows."""
    seen, read, here = [], store.read, threading.get_ident()

    def counted():
        if threading.get_ident() == here:  # the app's own workers read too
            seen.append(1)
        return read()

    with monkeypatch.context() as patch:
        patch.setattr(store, "read", counted)
        yield seen


def test_the_list_reads_one_snapshot_each_version_once_and_no_tags(api, made, task, monkeypatch):
    listing = api.app.state.pages.listing
    with connections(api.app.state.store, monkeypatch) as borrowed:
        answer, seen = traced(api, lambda: listing(ANA, bot="ops", task=task, limit=50))
    assert {p["file_id"] for p in answer["pages"]} == set(made.values())
    assert len(borrowed) == 1
    assert len(version_reads(seen)) == 1
    # The check on `task=` comes before the pages are read; the tasks they link to are read after, for their names.
    scanned = next(i for i, s in enumerate(seen) if "ORDER BY f.last_activity_at DESC" in s)
    assert any("FROM tasks" in s for s in seen[:scanned]) and not tag_reads(seen[:scanned])


def test_the_marks_are_those_the_query_gives_unprimed(api, made, task):
    listed = {p["file_id"]: p for p in get(api, f"pages?bot=ops&task={task}&limit=50")["pages"]}
    marks = {name: tuple(listed[fid][k] for k in MARKS) for name, fid in made.items() if name in EXPECTED}
    assert marks == EXPECTED
    # A file with no row for its current version is still listed, with none of the marks a version gives.
    assert not {"has_app", "live", "approved"} & set(listed[made["no-version"]])

    service = api.app.state.pages
    want = {made[name]: dict(zip(MARKS, row, strict=True)) for name, row in EXPECTED.items()}

    def read(primed, live_columns):
        with api.app.state.store.read_transaction() as c:
            rows = list(service.rows(c, list(made.values())).values())
            if live_columns:
                live = {r["file_id"]: r for r in c.execute("SELECT file_id,live,live_version FROM pages")}
                rows = [{**dict(r), **dict(live[r["id"]])} for r in rows]
            if primed:
                pages.prime_views(c, rows[:-1] if primed == "some" else rows)
            return pages.list_marks(c, ANA, rows)

    # Reads left to list_marks: one when nothing, or not everything, it needs was read before.
    for primed, live_columns, reads in (("", True, 1), ("some", True, 2), ("all", False, 2), ("all", True, 1)):
        found, seen = traced(api, lambda: read(primed, live_columns))
        assert found == want, (primed, live_columns)
        assert len(version_reads(seen)) == reads, (primed, live_columns)


def test_a_task_the_reader_may_not_read_is_refused_before_any_page(api, task):
    hidden = post(api, "tasks", {"owner": "ops", "title": "Salary review", "body": "Work", "private": True}, "ben-test")
    r = api.get("/api/v2/pages", params={"task": hidden["id"], "page_kind": "wrong"}, headers=headers("cara-test"))
    assert r.status_code == 404 and r.json()["error"]["code"] == "not_found", r.text
    assert "Salary review" not in r.text
    own = api.get("/api/v2/pages", params={"task": hidden["id"]}, headers=headers("ben-test"))
    assert own.status_code == 200 and own.json()["pages"] == []


def test_a_reviews_default_check_model_reads_no_tags_of_its_parent(api, monkeypatch):
    _, parent, _ = parent_turn(api)  # ops's task, on Claude
    store = api.app.state.store

    def ask(owner, parent_id):
        with store.read_transaction() as c:
            return check_models.review_default(c, store.settings, owner, parent_id)

    def review_model(value):
        with store.transaction() as c:
            BS.write(c, "cpo", {**BS.read(c, "cpo"), "review_model": value})

    none = (None, None)
    for value, owner, parent_id, expected in (
        ("own", "bot:cpo", parent["id"], none),
        ("check", "bot:ops", parent["id"], none),  # its own work is no one else's to review
        ("check", "human:ben", parent["id"], none),
        ("check", "bot:cpo", None, none),
        ("check", "bot:cpo", "no-such-task", none),
        ("check", "bot:cpo", parent["id"], ("antigravity", "gemini-4-neon", "review")),
    ):
        review_model(value)
        found, seen = traced(api, lambda: ask(owner, parent_id))
        assert not tag_reads(seen), (value, owner, parent_id)
        got = tuple(found[0][k] for k in ("runtime", "model", "role")) if found[0] else found
        assert got == expected and found[1] is None, (value, owner, parent_id)
        with monkeypatch.context() as patch:
            patch.setattr(H, "task_untagged", H.task)
            tagged, seen = traced(api, lambda: ask(owner, parent_id))
        assert tagged == found
        assert bool(tag_reads(seen)) == (parent_id == parent["id"]), (value, owner, parent_id)
