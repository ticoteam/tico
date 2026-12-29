"""The Inbox's count and the planner statistics keep out of everyone's way.

- A count never waits on Gmail for a mailbox read before: it answers from the last known read, less what Tico has
  organized since, while Gmail is read once more beside it. A mailbox that fails is left alone for FAILED_WAIT.
- A count builds the Inbox once when messages moved items Decide had answered about, and places them where the list does.
- Planner statistics hold the write lock half a second at most, and the weekly pass leaves large tables alone.
Fictional people only: ana, ben, cara; finance (a bot)."""

import sqlite3
import threading
import time
from contextlib import closing, contextmanager

import pytest

from backend import gmail_live, gmail_watch, google_tokens, inbox, inbox_cache, judge, planner_stats
from backend.config import Settings
from backend.modules.channels.mail import inbox_mail as M
from backend.modules.channels.mail import mailbox_access
from backend.modules.channels.mail.mail import ORGANIZE_ACTIONS
from backend.store import H, Problem, Store
from backend.tests.helpers.api import get, headers, post, put, setup_attempt
from backend.tests.helpers.inbox_cache import FakeDecide
from backend.tests.helpers.thread_seed import members_thread, say
from backend.tests.slug_ids import bot_ids_are_their_slugs  # noqa: F401 - a fixture, used by its name

ANA, BEN = "human:ana", "human:ben"
BOX = "ben@acme.example"
RULES = "Hide digests."
# An hour old: mail with no new message for days goes to Hidden by itself.
RECENT_MS = int(time.time() * 1000) - 3_600_000


@pytest.fixture(autouse=True)
def fresh_caches():
    def clear():
        M.clear()
        inbox._COUNT_CACHE.clear()

    clear()
    yield
    clear()


class Gmail:
    """Ben's unread INBOX: `messages` as (message id, thread id, subject), newest first. `gate`, when set, holds every
    read until it opens; `fail` raises instead. `reads` counts the reads begun."""

    def __init__(self):
        self.messages: list[tuple[str, str, str]] = []
        self.gate: threading.Event | None = None
        self.fail: Exception | None = None
        self.reads = 0

    def unread(self, c, address, limit=50, token=None):
        self.reads += 1
        if self.gate is not None:
            assert self.gate.wait(10), "a read of Gmail nobody let go"
        if self.fail is not None:
            raise self.fail
        return [
            {
                "id": mid,
                "thread_id": tid,
                "from": "Cara <cara@vendor.example>",
                "subject": subject,
                "label_ids": ["INBOX", "UNREAD"],
                "internal_date": str(RECENT_MS - i),
            }
            for i, (mid, tid, subject) in enumerate(self.messages)
        ]


@pytest.fixture
def gmail(api, monkeypatch):
    fake = Gmail()
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO mailboxes(id, address, person_id, kind, status, created_by, created_at, updated_at) "
            "VALUES ('box-ben',?,'ben','personal','active',?,?,?)",
            (BOX, BEN, H.now(), H.now()),
        )
    monkeypatch.setattr(gmail_watch, "watched", lambda c, address: True)
    monkeypatch.setattr(gmail_live, "_token", lambda c, address, **_k: "token")
    monkeypatch.setattr(gmail_live, "labels", lambda c, address, token=None: [])
    monkeypatch.setattr(gmail_live, "inbox_unread", fake.unread)
    yield fake
    if fake.gate is not None:
        fake.gate.set()
    assert inbox.mail_idle()


@pytest.fixture
def decide(api, monkeypatch):
    inbox_cache.CACHE.clear()
    fake = FakeDecide()
    monkeypatch.setattr(judge, "primary_engine", lambda settings, store=None, vault=None: fake)
    monkeypatch.setattr(api.app.state.store.settings, "rehearsal", False, raising=False)
    yield fake
    assert inbox_cache.idle(10)
    inbox_cache.CACHE.clear()


def count(api):
    return get(api, "inbox/count", token="ben-test")


def ranked_events(api):
    with api.app.state.store.read() as c:
        return c.execute("SELECT COUNT(*) FROM changes WHERE kind='inbox_ranked' AND subject_id=?", (BEN,)).fetchone()[
            0
        ]


def organized(action, ids):
    """What the organize route leaves of the kept read, once Gmail has made the change."""
    add, remove, _ = ORGANIZE_ACTIONS[action]
    M.invalidate(BOX, gone=ids if remove else (), drop_stale=bool(add))


# ---------------------------------------------------------------- the count and Gmail
def test_a_count_after_new_mail_answers_at_once_and_reads_gmail_once_beside_it(api, gmail):
    gmail.messages = [("m1", "t1", "Launch brief")]
    assert count(api)["lanes"]["mail"] == 1
    assert gmail.reads == 1

    gmail.messages.insert(0, ("m2", "t2", "Lease"))
    gmail.gate = threading.Event()
    M.invalidate(BOX)
    before = ranked_events(api)
    # Gmail answers nothing until the gate opens: a count that waited for it would never come back.
    assert [count(api)["lanes"]["mail"] for _ in range(4)] == [1, 1, 1, 1]
    assert gmail.reads <= 2, "one read beside them all"

    gmail.gate.set()
    assert inbox.mail_idle()
    assert gmail.reads == 2
    assert ranked_events(api) == before + 1, "the open Inbox is told to read its badge again"
    assert count(api)["lanes"]["mail"] == 2
    assert gmail.reads == 2, "the read beside the count is kept"


def test_an_expired_read_is_still_answered_from_and_an_unchanged_one_tells_nobody(api, gmail):
    gmail.messages = [("m1", "t1", "Launch brief")]
    count(api)
    with M._LOCK:
        at, threads = M._CACHE[BOX]
        M._CACHE[BOX] = (at - M.TTL - 1, threads)
    gmail.gate = threading.Event()
    before = ranked_events(api)
    assert count(api)["lanes"]["mail"] == 1
    gmail.gate.set()
    assert inbox.mail_idle()
    assert gmail.reads == 2 and ranked_events(api) == before


def test_a_list_and_a_first_count_still_read_gmail_themselves(api, gmail):
    gmail.messages = [("m1", "t1", "Launch brief")]
    count(api)
    gmail.messages.insert(0, ("m2", "t2", "Lease"))
    M.invalidate(BOX)
    listed = get(api, "inbox?lane=mail", token="ben-test")
    assert {i["title"] for i in listed["items"]} == {"Launch brief", "Lease"}
    assert gmail.reads == 2
    M.clear()
    assert count(api)["lanes"]["mail"] == 2 and gmail.reads == 3


def test_organized_mail_leaves_the_count_at_once_and_an_undo_asks_gmail(api, gmail, monkeypatch):
    monkeypatch.setattr(mailbox_access, "may", lambda c, who, address: {"organize": True})
    monkeypatch.setattr(google_tokens, "covered", lambda c, address: True)
    monkeypatch.setattr(api.app.state.store.settings, "rehearsal", False, raising=False)
    changed = []
    monkeypatch.setattr(gmail_live, "organize", lambda c, address, ids, **kw: changed.append((ids, kw)))
    monkeypatch.setattr(gmail_live, "trash", lambda c, address, ids, restore=False: changed.append((ids, restore)))

    def organize(action, ids):
        body = {"mailbox": BOX, "action": action, "ids": ids}
        post(api, "mail/messages/organize", body, token="ben-test")

    gmail.messages = [("m3", "t1", "Launch brief"), ("m2", "t2", "Lease"), ("m1", "t1", "Launch brief")]
    assert count(api)["lanes"]["mail"] == 2
    gmail.gate = threading.Event()  # Gmail answers nothing: only what was organized can move the count
    organize("mark_read", ["m2"])
    assert count(api)["lanes"]["mail"] == 1
    organize("trash", ["m3", "m1"])
    assert count(api)["lanes"]["mail"] == 0
    assert len(changed) == 2

    gmail.gate.set()
    assert inbox.mail_idle()
    gmail.gate = None
    gmail.messages = [("m2", "t2", "Lease")]
    organize("mark_unread", ["m2"])
    assert count(api)["lanes"]["mail"] == 1, "an undo shows at once"


def test_a_thread_that_lost_only_its_newest_message_is_not_counted_from_the_last_known_read(api, gmail):
    gmail.messages = [("m2", "t1", "Now: lease"), ("m1", "t1", "Launch brief")]
    count(api)
    gmail.messages = [("m1", "t1", "Launch brief")]
    organized("mark_read", ["m2"])
    assert BOX not in M._STALE
    assert count(api)["lanes"]["mail"] == 1 and gmail.reads == 2, "Gmail says who sent the one left"
    with M._LOCK:
        assert [(t["item_version"], t["subject"]) for t in M._CACHE[BOX][1]] == [("m1", "Launch brief")]


def test_a_stopped_mailbox_keeps_no_last_known_read(api, gmail):
    gmail.messages = [("m1", "t1", "Launch brief")]
    count(api)
    M.invalidate(BOX)
    assert BOX in M._STALE
    assert api.delete("/api/v2/mailboxes/box-ben", headers=headers("ana-test")).status_code == 200
    assert BOX not in M._CACHE and BOX not in M._STALE


@pytest.mark.parametrize("broken", ["token", "read"])
def test_counts_leave_a_mailbox_that_failed_alone_until_its_wait_is_over(api, gmail, monkeypatch, broken):
    asked = []
    refused = Problem("google_auth", "Google refused the grant", 401)

    def token(c, address, **_k):
        asked.append(address)
        if broken == "token" and gmail.fail is not None:
            raise refused
        return "token"

    monkeypatch.setattr(gmail_live, "_token", token)
    gmail.fail = refused
    for _ in range(5):
        assert count(api)["mail_status"] == "refused"
        assert inbox.mail_idle()
    assert len(asked) == 1, "a badge poll does not ask Google again"

    def wait_over():
        with M._LOCK:
            status, threads, _ = M._STALE[BOX]
            M._STALE[BOX] = (status, threads, 0.0)

    wait_over()
    before = ranked_events(api)
    for _ in range(5):
        assert count(api)["mail_status"] == "refused"
        assert inbox.mail_idle()
    assert len(asked) == 2, "one more try, whose failure starts the wait again"
    assert ranked_events(api) == before

    gmail.fail, gmail.messages = None, [("m1", "t1", "Launch brief")]
    wait_over()
    assert count(api)["mail_status"] == "refused"  # answered from what is known, without waiting for Gmail
    assert inbox.mail_idle()
    assert ranked_events(api) == before + 1
    found = count(api)
    assert found["mail_status"] == "ok" and found["lanes"]["mail"] == 1 and len(asked) == 3


def test_a_list_asks_a_failed_mailbox_again_at_once(api, gmail):
    gmail.fail = Problem("gmail_down", "Gmail did not answer", 503)
    assert count(api)["mail_status"] == "unavailable"
    gmail.fail, gmail.messages = None, [("m1", "t1", "Launch brief")]
    assert get(api, "inbox?lane=mail", token="ben-test")["mail_status"] == "ok"
    assert count(api)["lanes"]["mail"] == 1 and gmail.reads == 2


# ---------------------------------------------------------------- the count's one build
@contextmanager
def watched_builds(api, monkeypatch):
    """[whether each build read its thread cards whole] and [each statement of the request's snapshots] while open."""
    store = api.app.state.store
    builds, statements = [], []
    build, snapshot = inbox.build, store.read_transaction

    def one(*args, **kw):
        found = build(*args, **kw)
        builds.append(any(cd["lane"] == "threads" and cd.get("title") for cd in found.by_ref.values()))
        return found

    @contextmanager
    def traced():
        with snapshot() as c:
            c.set_trace_callback(statements.append)
            yield c

    with monkeypatch.context() as m:
        m.setattr(inbox, "build", one)
        m.setattr(store, "read_transaction", traced)
        inbox._COUNT_CACHE.clear()
        yield builds, statements


def sections(api):
    """Each section's items as the list places them."""
    return {
        name: {i["item_ref"] for i in get(api, f"inbox?section={name}", token="ben-test")["items"]}
        for name in ("main", "hidden")
    }


def test_a_count_with_moved_threads_builds_once_and_agrees_with_the_list(api, decide, monkeypatch):
    setup_attempt(api, "finance")
    titles = [f"Bot digest {i}" for i in range(4)] + ["Payroll", "Lease"]
    tids = {title: members_thread(api, members=(ANA, BEN), title=title) for title in titles}
    for title, tid in tids.items():
        say(api, tid, f"@ben {title} is ready.", actor="bot:finance")
    decide.hidden = set(titles[:4])
    put(api, "inbox/rules", {"rules": RULES}, token="ben-test")
    get(api, "inbox", token="ben-test")
    assert inbox_cache.idle(10)
    with watched_builds(api, monkeypatch) as (builds, plain):
        settled = count(api)
    assert (settled["main"], settled["hidden"]) == (2, 4) and builds == [False]

    # The card's line stays the @, so Decide's input is the same though every one of these moved on.
    moved = [tids["Bot digest 0"], tids["Bot digest 1"], tids["Payroll"]]
    for tid in moved:
        say(api, tid, "Also, no rush.")
    asked = len(decide.calls)
    with watched_builds(api, monkeypatch) as (builds, statements):
        found = count(api)
    assert builds == [True], "the Inbox is built once, its cards whole"
    assert (found["main"], found["hidden"]) == (2, 4)
    assert len(statements) < 2 * len(plain), (len(plain), len(statements))

    listed = sections(api)
    assert {name: len(refs) for name, refs in listed.items()} == {"main": found["main"], "hidden": found["hidden"]}
    assert listed["hidden"] == {"thread:" + tids[t] for t in titles[:4]}
    assert len(decide.calls) == asked, "the count matched the kept answers as the list does"
    with watched_builds(api, monkeypatch) as (builds, again):
        count(api)
    assert builds == [False], "matched once: the next count reads no whole card"


def test_an_answer_whose_input_changed_is_not_applied_by_the_count(api, decide, monkeypatch):
    setup_attempt(api, "finance")
    tid = members_thread(api, members=(ANA, BEN), title="Bot digest")
    say(api, tid, "@ben routine update.", actor="bot:finance")
    decide.hidden = {"Bot digest"}
    put(api, "inbox/rules", {"rules": RULES}, token="ben-test")
    get(api, "inbox", token="ben-test")
    assert inbox_cache.idle(10)
    assert count(api)["hidden"] == 1
    say(api, tid, "@ben the server room is flooding.", actor="bot:finance")
    with watched_builds(api, monkeypatch) as (builds, _):
        found = count(api)
    assert (found["main"], found["hidden"]) == (1, 0) and len(builds) == 1


def test_moved_mail_is_matched_by_the_count_without_another_build(api, gmail, decide, monkeypatch):
    gmail.messages = [("m1", "t1", "Weekly digest"), ("m0", "t0", "Lease")]
    decide.hidden = {"Weekly digest"}
    put(api, "inbox/rules", {"rules": RULES}, token="ben-test")
    get(api, "inbox", token="ben-test")
    assert inbox_cache.idle(10)
    assert (count(api)["main"], count(api)["hidden"]) == (1, 1)
    gmail.messages.insert(0, ("m2", "t1", "Weekly digest"))
    M.clear()
    asked = len(decide.calls)
    with watched_builds(api, monkeypatch) as (builds, _):
        found = count(api)
    assert (found["main"], found["hidden"]) == (1, 1)
    assert len(builds) == 1
    assert len(decide.calls) == asked


# ---------------------------------------------------------------- the planner statistics
def test_the_weekly_pass_leaves_a_large_analysed_table_alone_until_it_is_stale(tmp_path, monkeypatch):
    assert planner_stats.HOLD_MAX <= 0.5
    path = tmp_path / "hub.sqlite"
    with closing(sqlite3.connect(path)) as c:
        c.execute("CREATE TABLE registry_metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        for name, rows in (("large", 2000), ("small", 100)):
            c.execute(f"CREATE TABLE {name}(x INTEGER, y INTEGER)")
            c.execute(f"CREATE INDEX {name}_x ON {name}(x)")
            c.executemany(f"INSERT INTO {name} VALUES(?,?)", [(i, i % 7) for i in range(rows)])
        c.commit()
    s = Store(Settings(db_path=path))
    monkeypatch.setattr(planner_stats, "LARGE_TABLE_ROWS", 1000)
    analysed, analyse = [], planner_stats._analyse

    def noted(store, name, limit, at="", before=None):
        analysed.append((name, limit))
        return analyse(store, name, limit, at, before)

    monkeypatch.setattr(planner_stats, "_analyse", noted)
    planner_stats.refresh(s, every=True, min_bytes=0)
    assert ("large", 0) in analysed, "a table with no statistics yet gets them"
    analysed.clear()
    planner_stats.refresh(s, every=True, min_bytes=0)
    assert ("small", 0) in analysed and "large" not in {name for name, _ in analysed}
    with s.transaction() as c:
        c.execute("CREATE INDEX large_y ON large(y)")
    analysed.clear()
    planner_stats.refresh(s, every=True, min_bytes=0)
    # the new index alone, not the table: ANALYZE of a whole table counts every index under the write lock
    assert [x for x in analysed if x[0].startswith("large")] == [("large_y", planner_stats.LIMITED)]
    with s.read() as c:
        assert c.execute("SELECT stat FROM sqlite_stat1 WHERE idx='large_y'").fetchone()
    s.close()
