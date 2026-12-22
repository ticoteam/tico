"""Wave 21A: what a task row is made from as stored is read once a snapshot, whoever's stream asks.

A round of streams reads one task row for many people. Its links, dependents, last main stage, paid shots and its bot's
live runs and cloud computer are the same for all of them; what each person is shown of them is still theirs alone."""

import json
from contextlib import contextmanager

import pytest

from backend import cloud_machines, paid_renders, read_cache, task_depends, task_list_routes, task_reads
from backend import events as E
from backend import task_engine as T
from backend import task_relations as TR
from backend.auth import Identity
from backend.blobs import Blobs
from backend.store import H
from backend.tests.helpers import engine as X
from backend.tests.helpers.api import unrelated_task_managers
from backend.tests.helpers.page_requirement import _page

ANA = Identity("human:ana", "owner", "ana@acme.example")
BEN = Identity("human:ben", "human", "ben@acme.example")
CARA = Identity("human:cara", "human", "cara@acme.example")
STAGES = (
    {"name": "Build", "owner": "assignee", "requirements": [{"kind": "owner_done"}]},
    {"name": "Hold", "side": True, "owner": "assignee"},
)
BUILD = {"id": "eng-build", "name": "Build"}
# A part of each shared statement that no other read has.
SHARED = {
    "task_links": "SELECT id,task_id,kind,url,title,state,added_by,created_at,pr_sha",
    "task_came_from": "AND here.side=1",
    "bot_live_runs": "FROM attempts a LEFT JOIN messages am",
    "blocking": "SELECT d.to_task, d.from_task, w.number",
    "cloud_machine_state": "JOIN cloud_machines own ON own.bot",
    "paid_renders.cards": "json_extract(s.detail, '$.task'), s.target",
}


@contextmanager
def _statements(c):
    """The statements run in the block. Setting the trace starts the read cache again, so it holds a whole round."""
    seen = []
    c.set_trace_callback(seen.append)
    try:
        yield seen
    finally:
        c.set_trace_callback(None)


def _count(seen, name):
    return sum(SHARED[name] in statement for statement in seen)


def _company(c):
    for slug in ("writer", "cloudy"):
        X.bot(c, slug)
    X.pipeline(c, "eng", "Engineering", STAGES, manager=X.ANA)


def _task(c, title, bot="writer", stage=None):
    tid = X.new_task(c, X.ANA, title, "eng", assignee="bot:" + bot)["id"]
    if stage:
        T.move(c, tid, stage, X.ANA, "Parked")
    return tid


def _cloud(c, bot, state):
    c.execute(
        "INSERT INTO cloud_machines(bot,mode,placement,runner_id,machine_id,state) VALUES(?,'cloud','own','r1',?,?)",
        (bot, "m-" + bot, state),
    )


def _run(c, bot, task_id, state):
    c.execute(
        "INSERT INTO attempts(id,bot_id,state,lease_until,created_at,task_id) VALUES(?,?,?,?,?,?)",
        (H.new_id(), bot, state, H.shift(H.now(), hours=1), H.now(), task_id),
    )


def _rows(c, *ids):
    return [dict(c.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()) for tid in ids]


def _brief(c, *ids):
    return {row["id"]: row for row in task_reads.brief(c, _rows(c, *ids))}


def test_only_a_task_in_a_side_stage_is_asked_where_it_came_from(company):
    with company.transaction() as c:
        _company(c)
        plain, side = _task(c, "Plain"), _task(c, "Parked", stage="eng-hold")
    with company.read_transaction() as c, _statements(c) as seen:
        assert _brief(c, plain)[plain]["came_from"] is None
        assert _count(seen, "task_came_from") == 0
        assert ("task_came_from", plain) not in (read_cache.cache(c) or {})

        both = _brief(c, plain, side)
        assert (both[plain]["came_from"], both[side]["came_from"]) == (None, BUILD)
        assert (read_cache.cache(c) or {})[("task_came_from", side)] == BUILD
        both[side]["came_from"]["name"] = "Changed by a caller"
        assert _brief(c, side)[side]["came_from"] == BUILD
        assert _count(seen, "task_came_from") == 1
        # A row read without its stage is still answered.
        assert task_reads.brief(c, [{"id": side}])[0]["came_from"] == BUILD
    with company.read() as c:  # no snapshot: read as it stands
        kept = _brief(c, plain, side)
        assert (kept[plain]["came_from"], kept[side]["came_from"]) == (None, BUILD)
    with company.transaction() as c:  # a write in the same transaction is seen at once
        assert _brief(c, side)[side]["came_from"] == BUILD
        T.move(c, side, "eng-build", X.ANA, "Back to it")
        assert _brief(c, side)[side]["came_from"] is None


def test_the_tasks_one_blocks_are_read_once_a_snapshot(company):
    with company.transaction() as c:
        _company(c)
        blocker, later, free = (_task(c, title) for title in ("First", "Second", "Free"))
        TR.relate(c, X.ANA, later, blocker, "depends_on")
    with company.read() as c, _statements(c) as seen:  # no snapshot: read each time
        plain = task_depends.blocking(c, [blocker, free])
        assert task_depends.blocking(c, [blocker, free]) == plain
        assert _count(seen, "blocking") == 2
    assert [found[0] for found in plain[blocker]] == [later] and plain[free] == []
    with company.read_transaction() as c, _statements(c) as seen:
        assert task_depends.blocking(c, []) == {} and _count(seen, "blocking") == 0
        first = task_depends.blocking(c, [blocker])
        assert (read_cache.cache(c) or {})[("blocking", blocker)] == plain[blocker]
        first[blocker].clear()
        assert task_depends.blocking(c, [blocker]) == {blocker: plain[blocker]}
        assert _count(seen, "blocking") == 1
        assert task_depends.blocking(c, [blocker, free]) == plain  # reads only the one it has not
        assert _count(seen, "blocking") == 2
    with company.transaction() as c:
        assert task_depends.blocking(c, [free])[free] == []
        TR.relate(c, X.ANA, later, free, "depends_on")
        assert [found[0] for found in task_depends.blocking(c, [free])[free]] == [later]


def test_a_bots_cloud_computer_is_read_once_a_snapshot(company):
    with company.transaction() as c:
        _company(c)
        _cloud(c, "cloudy", "starting")
    name = "cloud_machine_state"
    with company.read() as c, _statements(c) as seen:  # no snapshot: read each time
        for _ in range(2):
            assert cloud_machines.states(c, ["cloudy", "writer"]) == {"cloudy": "waking"}
        assert _count(seen, name) == 2
    with company.read_transaction() as c, _statements(c) as seen:
        assert cloud_machines.states(c, []) == {} and seen == []
        for _ in range(2):
            assert cloud_machines.states(c, {"cloudy", "writer"}) == {"cloudy": "waking"}
        assert _count(seen, name) == 1
        kept = read_cache.cache(c) or {}
        assert (kept[(name, "cloudy")], kept[(name, "writer")]) == ("waking", None)
    with company.transaction() as c:
        assert cloud_machines.states(c, ["cloudy"]) == {"cloudy": "waking"}
        c.execute("UPDATE cloud_machines SET state='failed' WHERE bot='cloudy'")
        assert cloud_machines.states(c, ["cloudy"]) == {"cloudy": "failed"}


def test_a_bots_live_runs_are_read_once_a_snapshot_and_named_only_for_the_tasks_asked(company):
    with company.transaction() as c:
        _company(c)
        mine, other = _task(c, "Mine"), _task(c, "Other")
        _run(c, "writer", mine, "running")
    with company.read_transaction() as c, _statements(c) as seen:
        assert task_reads.live_runs(c, {}) == {} and seen == []
        assert task_reads.live_runs(c, {other: "bot:writer"}) == {}, "its bot is running, on another task"
        assert task_reads.live_runs(c, {mine: "bot:writer", other: "bot:writer"}) == {mine: "running"}
        assert _count(seen, "bot_live_runs") == 1
        assert task_reads.live_runs(c, {mine: "bot:cloudy"}) == {}, "the run is another bot's"
        assert _count(seen, "bot_live_runs") == 2
    with company.transaction() as c:
        assert task_reads.live_runs(c, {mine: "bot:writer"}) == {mine: "running"}
        c.execute("UPDATE attempts SET state='completed' WHERE task_id=?", (mine,))
        assert task_reads.live_runs(c, {mine: "bot:writer"}) == {}


@pytest.fixture
def board(api):
    """A task with a page only Ana may open and a pull request linked, a live run, a shot to reconcile, and a public and
    a private task that depend on it; one in a side stage; and one whose bot's cloud computer is waking."""
    store = api.app.state.store
    store.blobs = store.blobs or Blobs(store.settings)
    with store.transaction() as c:
        _company(c)
        unrelated_task_managers(c)
        ids = {
            "main": _task(c, "Main"),
            "side": _task(c, "Parked", stage="eng-hold"),
            "cloud": _task(c, "On a cloud computer", bot="cloudy"),
            "open": _task(c, "Open dependent"),
            "secret": _task(c, "Secret dependent"),
        }
        main = ids["main"]
        for later in ("open", "secret"):
            TR.relate(c, X.ANA, ids[later], main, "depends_on")
        c.execute("UPDATE tasks SET private=1 WHERE id=?", (ids["secret"],))
        page, _version = _page(c, store)
        c.execute(
            "INSERT INTO pages(file_id,audience,created_at,updated_at) VALUES(?,?,?,?)",
            (page, json.dumps({"people": ["ana"]}), H.now(), H.now()),
        )
        for n, (kind, url) in enumerate((("page", "/files/" + page), ("pr", "https://github.com/acme/shop/pull/7"))):
            c.execute(
                "INSERT INTO task_links(id,task_id,kind,url,title,created_at,pr_sha) VALUES(?,?,?,?,?,?,'abc')",
                (f"link-{n}", main, kind, url, "Pay plan" if kind == "page" else "Shop", f"2026-12-01T10:0{n}:00.000Z"),
            )
        _run(c, "writer", main, "running")
        _cloud(c, "cloudy", "starting")
        H.event(c, "bot:writer", paid_renders.UNKNOWN, "shot-1", {"task": main, "shot": "opening"})
    return ids


def _view(api, c, who):
    """{task id: row} of every task `who` may read, as their stream builds a changed task's row."""
    auth = api.app.state.auth
    visible = auth.task_sql(c, who)
    rows = [dict(r) for r in c.execute(f"SELECT * FROM tasks WHERE pipeline_id='eng' AND ({visible})")]
    task_views = task_list_routes.readers(auth)[2]
    return {row["id"]: row for row in task_views(rows, c, who, visible, brief=True)}


def _round(api, people, spoil=False):
    """These people's rows read in one snapshot, and for each shared read how often each person's turn ran it. With
    `spoil`, each caller then changes what it was given."""
    answers, counts = [], {name: [] for name in SHARED}
    with api.app.state.store.read_transaction() as c, _statements(c) as seen:
        for who in people:
            E._between_viewers(c)
            seen.clear()
            shown = _view(api, c, who)
            for name, ran in counts.items():
                ran.append(_count(seen, name))
            answers.append(json.loads(json.dumps(shown)))
            for row in shown.values() if spoil else ():
                for link in row["links"]:
                    link.clear()
                for field in ("links", "blocks", "came_from", "reconcile"):
                    if row.get(field):
                        row[field].clear()
    return answers, counts


def test_a_rounds_streams_read_a_task_rows_stored_parts_once_and_each_is_shown_only_their_own(api, board, monkeypatch):
    people = [ANA, CARA, ANA, BEN]
    alone = [_round(api, [who])[0][0] for who in people]
    shared, counts = _round(api, people, spoil=True)
    assert counts == {name: [1, 0, 0, 0] for name in SHARED}
    assert shared == alone, "the same rows as each person's own read, whoever read first and whatever they did to it"

    ana, cara = shared[0], shared[1]
    main = board["main"]
    assert {row["id"] for row in ana[main]["blocks"]} == {board["open"], board["secret"]}
    assert board["secret"] in ana and board["secret"] not in cara
    assert [row["id"] for row in cara[main]["blocks"]] == [board["open"]]
    assert board["secret"] not in json.dumps(cara) and "Secret" not in json.dumps(cara)
    assert [link["title"] for link in ana[main]["links"]] == ["Pay plan", "Shop"]
    assert "pr_sha" not in ana[main]["links"][1]
    assert cara[main]["links"][0].get("removed") is True and cara[main]["links"][1]["title"] == "Shop"
    assert "Pay plan" not in json.dumps(cara)
    for rows in shared:
        assert rows[board["side"]]["came_from"] == BUILD and rows[main]["came_from"] is None
        assert (rows[main]["status_line"], rows[main]["turn"]["running"]) == ("working", True)
        assert rows[board["cloud"]]["status_line"] == "starting"
        assert rows[main]["reconcile"]["line"] == "Reconcile 1 shot"

    # With none of these kept between streams, each person's turn reads each of them again.
    monkeypatch.setattr(E, "_NEUTRAL_VALUES", E._NEUTRAL_VALUES - SHARED.keys())
    again, before = _round(api, people)
    assert before == {name: [1, 1, 1, 1] for name in SHARED} and again == alone


def test_a_reader_who_comes_first_hides_nothing_from_the_next(api, board):
    """Cara's turn first: the tasks only Ana reads are read for her then, and what Cara was refused is still Ana's."""
    (cara, ana), counts = _round(api, [CARA, ANA], spoil=True)
    assert cara[board["main"]]["links"][0].get("removed") is True
    assert ana[board["main"]]["links"][0]["title"] == "Pay plan"
    assert board["secret"] in {row["id"] for row in ana[board["main"]]["blocks"]}
    assert (counts["task_links"], counts["blocking"]) == ([1, 1], [1, 1]), "the private task's own"
    assert counts["task_came_from"] == counts["cloud_machine_state"] == counts["paid_renders.cards"] == [1, 0]
