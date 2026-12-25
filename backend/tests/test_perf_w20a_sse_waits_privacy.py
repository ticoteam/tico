"""What one snapshot has read of a task's waits and a run's provenance is not read again, and no reader's answer comes
from another's:

- a list's dependencies come from the ones its waits read;
- one round's streams share the stored rows behind a task's waits, each stream deciding for its own reader;
- a run whose provenance other requests share is primed without its messages and events;
- a blob one snapshot has primed is not looked up twice.
"""

import json
from contextlib import contextmanager

import pytest

from backend import events as E
from backend import read_cache, task_list_routes, task_relations
from backend import task_depends as D
from backend import task_privacy as privacy
from backend import waiting_on as W
from backend.store import H
from backend.tests.helpers import engine as X
from backend.tests.helpers.read_batches import privacy_parties  # noqa: F401 - fixture
from backend.tests.helpers.thread_events import who

ANA, BEN = X.ANA, "human:ben"
SECRET = "Quiet renewal"


@contextmanager
def _statements(c):
    """What `c` runs. Setting a trace starts the read cache again, so each test primes and reads inside one."""
    seen = []
    c.set_trace_callback(seen.append)
    try:
        yield seen
    finally:
        c.set_trace_callback(None)


def _count(seen, *marks):
    return sum(any(mark in s for mark in marks) for s in seen)


# ----------------------------------------------------------------------------- the waits of a round's tasks
def _blocked_tasks(c):
    """Ana's public "Ship the cart" waits on her private task and on a public one; the private task waits on the public
    one too. Both waiting tasks have an open PR that conflicts."""
    X.pipeline(
        c,
        "eng",
        "Engineering",
        stages=(
            {"name": "Build", "owner": "bot:ops", "requirements": [X.github("pr_open")]},
            {
                "name": "Merge",
                "owner": "bot:cpo",
                "on_enter": {"act": "github.queue"},
                "requirements": [X.github("pr_merged")],
            },
        ),
    )
    cart = X.new_task(c, ANA, "Ship the cart", "eng")["id"]
    copy = X.new_task(c, ANA, "Checkout copy", "eng")["id"]
    secret = H.task_create(c, ANA, SECRET, "Terms.", ANA, private=True, lint=False)["id"]
    for waiting, blocker in ((cart, secret), (cart, copy), (secret, copy)):
        task_relations.relate(c, ANA, waiting, blocker, "depends_on")
    for number, task in enumerate((cart, secret), 1):
        c.execute(
            "INSERT INTO task_links(id,task_id,kind,url,title,state,repo,number,mergeable,created_at) "
            "VALUES(?,?,'pr',?,'PR','open','acme/app',?,'conflict',?)",
            (H.new_id(), task, f"https://github.com/acme/app/pull/{number}", number, H.now()),
        )
    return cart, copy, secret


def test_a_lists_dependencies_come_from_the_ones_its_waits_read(api):
    store = api.app.state.store
    with store.transaction() as c:
        cart, copy, secret = _blocked_tasks(c)
    ids = [cart, copy, secret]
    opened = "SELECT dep.from_task, dep.to_task, dep.created_at"
    with store.read() as c:  # no snapshot: read as it stands, each time
        with _statements(c) as seen:
            alone = D.blockers_of(c, ids)
            assert D.blockers_of(c, ids) == alone
            assert _count(seen, opened) == 2
    assert {t: {b for b, _since in found} for t, found in alone.items()} == {
        cart: {secret, copy},
        copy: set(),
        secret: {copy},
    }
    for prime in (W.prime, D.prime):
        with store.read_transaction() as c, _statements(c) as seen:
            prime(c, [cart, copy])
            assert _count(seen, opened) == 1
            seen.clear()
            got = D.blockers_of(c, [cart, copy, cart, None])
            assert seen == [] and got == {cart: alone[cart], copy: []}
            got[cart].clear()  # the caller's own lists: what the snapshot keeps does not change with them
            got[copy].append(("other", "now"))
            assert D.blockers_of(c, [copy, cart]) == {cart: alone[cart], copy: []}
            assert D.blockers(c, cart) == alone[cart] and seen == []
            assert D.blockers_of(c, ids) == alone and _count(seen, opened) == 1  # the one not read yet
            assert D.blockers_of(c, ids) == alone and _count(seen, opened) == 1
    with store.transaction() as c:  # a write in the same transaction is seen at once
        assert D.blockers_of(c, ids) == alone
        c.execute("DELETE FROM task_relations WHERE kind='depends_on' AND to_task=?", (secret,))
        assert [b for b, _since in D.blockers_of(c, ids)[cart]] == [copy]


SHARED = {
    "parties": "SELECT id,private,owner_id,requester_id,assignee_id,readers,live_meeting_id FROM tasks",
    "visits": "SELECT * FROM visits",
    "blockers": "SELECT dep.from_task, dep.to_task, dep.created_at",
    "blocker names": D._NAMED.split("WHERE")[0],
    "conflicts": "AND mergeable='conflict'",
}


def test_a_rounds_streams_share_a_tasks_stored_rows_and_never_its_private_details(api):
    store, auth = api.app.state.store, api.app.state.auth
    with store.read() as c:
        after = E.latest(c)
    with store.transaction() as c:
        cart, copy, secret = _blocked_tasks(c)
    task_views = task_list_routes.readers(auth)[2]
    people = {token: who(api, token) for token in ("ana-test", "ben-test", "cara-test")}

    def stream(c, person):
        """One stream's turn in a round (events.Rounds): the task events it is sent, which tasks it opens, their waits."""
        sent = E.read_in(c, E._Snapshot(c), auth, person, after, topics=("tasks",), task_views=task_views)[0]
        opens = {task: privacy.readable(c, person.actor, {task}) for task in (cart, copy, secret)}
        return json.loads(json.dumps(sent)), opens, W.waiting_on_many(c, [cart, copy, secret])

    alone, apart = {}, {}
    for token, person in people.items():
        with store.read_transaction() as c, _statements(c) as seen:
            alone[token] = stream(c, person)
            apart[token] = {name: _count(seen, mark) for name, mark in SHARED.items()}
    print("statements of a stream on its own:", apart)
    for token in people:
        assert all(apart[token].values()), (token, apart[token])  # each mark still finds its statement

    # Whoever's stream is first, what each reader gets is what they get on their own.
    for order in (("ana-test", "ben-test", "cara-test"), ("ben-test", "ana-test", "cara-test")):
        with store.read_transaction() as c, _statements(c) as seen:
            for turn, token in enumerate(order):
                E._between_viewers(c)
                seen.clear()
                assert stream(c, people[token]) == alone[token], (order, token)
                counts = {name: _count(seen, mark) for name, mark in SHARED.items()}
                print("statements of stream", turn + 1, token, counts)
                if turn and order[0] == "ana-test":  # the owner's stream read every task the others may be sent
                    assert not any(counts.values()), (token, counts)

    def cards(token):
        return {data["id"]: data["task"] for _seq, _topic, data in alone[token][0] if "task" in data}

    assert set(cards("ana-test")) == {cart, copy, secret}
    assert {b["title"] for b in cards("ana-test")[cart]["blocked_by"]} == {SECRET, "Checkout copy"}
    assert alone["ana-test"][1] == {cart: True, copy: True, secret: True}
    for token in ("ben-test", "cara-test"):
        assert set(cards(token)) == {cart, copy}
        hidden = {"id": None, "number": None, "label": None, "title": None}
        assert hidden in cards(token)[cart]["blocked_by"] and len(cards(token)[cart]["blocked_by"]) == 2
        sent = json.dumps(alone[token][0])
        assert SECRET not in sent and secret not in sent
        assert alone[token][1] == {cart: True, copy: True, secret: False}


# ----------------------------------------------------------------------------- a run's provenance
def _run(c, aid, task, message, *inputs):
    c.execute(
        "INSERT INTO jobs(id,message_id,bot_id,state,created_at,attempt_id) VALUES(?,?,'ops','completed',?,?)",
        ("job-" + aid, message, H.now(), aid),
    )
    c.execute(
        "INSERT INTO attempts(id,job_id,bot_id,runner_id,generation,token_hash,state,lease_until,created_at,trigger,"
        "task_id,exit) VALUES(?,?,'ops','rn',0,?,'completed',?,?,'task',?,'ok')",
        (aid, "job-" + aid, aid, H.now(), H.now(), task),
    )
    for said in inputs:
        c.execute("INSERT INTO attempt_inputs(attempt_id,message_id) VALUES(?,?)", (aid, said))


PROVENANCE = ("primed_attempt", "FROM messages", "FROM events", "FROM attempts")


class _Undone(Exception):
    pass


def test_a_run_whose_provenance_is_shared_is_primed_without_its_messages(api):
    store = api.app.state.store
    with store.transaction() as c:
        task = H.task_create(c, ANA, "Release", "Checklist", "bot:ops", lint=False)["id"]
        hidden = H.task_create(c, BEN, SECRET, "Terms.", BEN, private=True, lint=False)["id"]
        asked, again = (H.task_comment(c, ANA, task, text, wake=False)["id"] for text in ("Please do it", "And this"))
        said = H.task_comment(c, BEN, hidden, "Input", wake=False)["id"]
        _run(c, "run-open", task, asked)
        _run(c, "run-hidden", task, again, said)
        for n in range(4):  # each names a page of its own, which its check looks up
            note = H.task_comment(c, ANA, task, f"See page {n}", wake=False)["id"]
            page = json.dumps(X.shown(c, f"Page {n}", bot="ops"))
            c.execute("UPDATE messages SET refs=json_set(refs,'$.body_sources',json(?)) WHERE id=?", (page, note))
            _run(c, f"run-page-{n}", task, note)
    runs = ["run-open", "run-hidden", *(f"run-page-{n}" for n in range(4))]

    def primed(c, seen):
        """(statements that read the runs' provenance while priming, those of the checks after, the answers)."""
        seen.clear()
        privacy.prime_attempts(c, runs)
        provenance = _count(seen, *PROVENANCE)
        kept = read_cache.cache(c)[("task_privacy_rows",)]
        assert {task, hidden} <= set(kept)
        seen.clear()
        answers = {(actor, aid): privacy.attempt_readable(c, actor, aid) for actor in (ANA, BEN) for aid in runs}
        parties = [s for s in seen if SHARED["parties"] in s]
        assert not any(tid in s for s in parties for tid in (task, hidden))
        return provenance, len(seen), answers

    with store.read_transaction() as c, _statements(c) as seen:
        cold, cold_checks, answers = primed(c, seen)
    assert cold and answers[ANA, "run-open"] and not answers[ANA, "run-hidden"]
    assert answers[BEN, "run-open"] and answers[BEN, "run-hidden"]
    with store.read_transaction() as c, _statements(c) as seen:
        warm, warm_checks, shared = primed(c, seen)
    print(f"provenance statements: {cold} -> {warm}; the checks after: {cold_checks} -> {warm_checks}")
    assert warm == 0 and shared == answers
    assert warm_checks <= cold_checks  # the pages the runs name are primed too, not looked up one run at a time

    # A write that moves the clock: its own transaction reads the runs again and shares nothing it may take back.
    move = "UPDATE attempts SET task_id=? WHERE id='run-open'"
    with pytest.raises(_Undone), store.transaction() as c, _statements(c) as seen:
        c.execute(move, (hidden,))
        rebuilt, _, moved = primed(c, seen)
        assert rebuilt and not moved[ANA, "run-open"] and moved[BEN, "run-open"]
        raise _Undone
    with store.read_transaction() as c, _statements(c) as seen:
        assert primed(c, seen)[::2] == (0, answers)
    with store.transaction() as c:
        c.execute(move, (hidden,))
    with store.read_transaction() as c, _statements(c) as seen:
        rebuilt, _, now = primed(c, seen)
    assert rebuilt and now == {**answers, (ANA, "run-open"): False}


# ----------------------------------------------------------------------------- a blob's links
LINKS = (
    "FROM blob_media",
    "FROM task_assets",
    "JOIN bot_file_versions",
    "FROM message_assets",
    "FROM task_trash_assets",
    "FROM mail_items",
    "FROM letters",
)


def test_a_snapshot_looks_up_a_blobs_links_once(api):
    store = api.app.state.store
    with store.transaction() as c:
        hidden = H.task_create(c, BEN, SECRET, "Terms.", BEN, private=True, lint=False)["id"]
        for bid in ("b-poster", "b-video", "b-other"):
            c.execute(
                "INSERT INTO blobs(id,owner,digest,size,name,content_type,created_at) "
                "VALUES(?,?,?,1,'note.md','text/markdown',?)",
                (bid, BEN, bid, H.now()),
            )
        c.execute("INSERT INTO blob_media(blob_id,poster_blob_id,media_state) VALUES('b-video','b-poster','ready')")
        c.executemany(
            "INSERT INTO task_assets(task_id,blob_id) VALUES(?,?)", [(hidden, "b-video"), (hidden, "b-other")]
        )
    blobs = ["b-poster", "b-video", "b-other"]

    def answers(c):
        return {(actor, bid): privacy.blob_readable(c, actor, bid) for actor in (ANA, BEN) for bid in blobs}

    expected = {(actor, bid): actor == BEN for actor in (ANA, BEN) for bid in blobs}
    with store.read_transaction() as c, _statements(c) as seen:
        privacy.prime_blobs(c, ["b-poster"])  # and the video it is the poster of
        first = _count(seen, *LINKS)
        seen.clear()
        privacy.prime_blobs(c, ["b-poster", "b-video", None])
        print(f"blob link statements: {first} -> {_count(seen, *LINKS)}")
        assert first and _count(seen, *LINKS) == 0
        privacy.prime_blobs(c, blobs)  # one of them is new: only its links are read
        read = [s for s in seen if _count([s], *LINKS)]
        assert read and all("'b-poster'" not in s and "'b-video'" not in s for s in read)
        seen.clear()
        assert answers(c) == expected and _count(seen, *LINKS) == 0
    with store.read_transaction() as c, _statements(c) as seen:
        # A refusal stops before it has read every link, so a blob checked on its own is still primed whole.
        assert not privacy.blob_readable(c, ANA, "b-poster")
        seen.clear()
        privacy.prime_blobs(c, ["b-poster"])
        assert _count(seen, *LINKS) == first
        seen.clear()
        assert privacy.blob_readable(c, BEN, "b-poster") and _count(seen, *LINKS) == 0
