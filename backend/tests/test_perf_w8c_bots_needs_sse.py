"""Wave 8C: the bot list, Needs you's build and the live stream's bot status lines read many rows together.

Each answer is checked against the plain one-at-a-time form it replaces, for readers with different rights, and its
statements against how many rows there are. Synthetic rows only."""

import json
from copy import deepcopy
from types import SimpleNamespace
from typing import Any, cast

import pytest

from backend import bot_rows, needs_share, read_cache, views, waiting_on
from backend import events as E
from backend import task_engine as T
from backend import task_privacy as privacy
from backend.auth import Identity
from backend.blobs import Blobs
from backend.org_routes import bots as list_bots
from backend.store import H
from backend.tests.helpers import engine as X
from backend.tests.helpers.api import unrelated_task_managers
from backend.tests.helpers.page_requirement import _page
from backend.tests.helpers.thread_api import set_bot_access

ANA = Identity("human:ana", "owner", "ana@acme.example")
BEN = Identity("human:ben", "human", "ben@acme.example")
CARA = Identity("human:cara", "human", "cara@acme.example")
WORK = (
    {"name": "Build", "owner": "assignee", "requirements": [{"kind": "owner_done"}]},
    {"name": "Desk", "owner": "assignee", "by_hand": True, "requirements": [{"kind": "owner_done"}]},
    {"name": "Review", "owner": "assignee", "requirements": [{"kind": "ok", "person": X.ANA, "line": "OK it"}]},
)


def _statements(c, read):
    """What `read()` gives, and the statements it ran."""
    seen = []
    c.set_trace_callback(seen.append)
    try:
        return read(), len(seen)
    finally:
        c.set_trace_callback(None)


def _bots(c, prefix, count, **config):
    names = [f"{prefix}{n:02d}" for n in range(count)]
    for slug in names:
        X.bot(c, slug)
        c.execute("INSERT OR REPLACE INTO bot_status(bot,state,updated_at) VALUES(?,'idle',?)", (slug, H.now()))
        for column, value in config.items():
            c.execute(f"UPDATE bot_config SET {column}=? WHERE bot=?", (value, slug))
    return names


# ---- GET /api/v2/bots


def _plain_flow(c, tasks_by_bot, who):
    """task_flow with every readable task's waits worked out, one task at a time."""
    out = {}
    for bot, tasks in tasks_by_bot.items():
        shown = [row for row in tasks if privacy.task_readable(c, who, row)]
        heads = [waiting_on.headline(c, row["id"]) for row in shown]
        waiting = sum(bool(w) and (w.state, w.who) == (waiting_on.BOT, "bot:" + bot) for w in heads)
        out[bot] = {"going": 0, "waiting": waiting}
    return out


def test_a_bots_turns_are_counted_as_each_tasks_own_headline_says(api):
    """A snoozed task and a bot that cannot run are settled without working out what their tasks wait on: every mix of
    the two with a blocker, a by-hand stage, an OK and a private task gives the count the headlines give."""
    store = api.app.state.store
    with store.transaction() as c:
        for slug in ("boss", "runs", "paused"):
            X.bot(c, slug)
        X.bot(c, "nowhere", computer=False)
        stages = X.pipeline(c, "eng", "Engineering", WORK, manager="bot:boss")["stages"]
        unrelated_task_managers(c)
        blocker = X.new_task(c, X.ANA, "The one before", "eng", assignee="bot:boss")
        for slug in ("runs", "paused", "nowhere"):
            for stage in ("Build", "Desk", "Review"):
                for how in ("plain", "snoozed", "blocked", "both", "private", "snooze over"):
                    row = X.new_task(c, X.ANA, f"{slug} {stage} {how}", "eng", assignee="bot:" + slug)
                    if stage != "Build":
                        T.move(c, row["id"], stages[stage], X.ANA, "On to it")
                    if how in ("snoozed", "both", "snooze over"):
                        c.execute(
                            "INSERT INTO snoozes(id,task_id,by_id,why,created_at,ended_at) VALUES(?,?,?,?,?,?)",
                            (H.new_id(), row["id"], X.ANA, "Later", H.now(), H.now() if how == "snooze over" else None),
                        )
                    if how in ("blocked", "both"):
                        c.execute(
                            "INSERT INTO task_relations(from_task,to_task,kind,created_at) VALUES(?,?,'depends_on',?)",
                            (row["id"], blocker["id"], H.now()),
                        )
                    if how == "private":
                        c.execute("UPDATE tasks SET private=1 WHERE id=?", (row["id"],))
        c.execute("UPDATE bots SET state='paused' WHERE id='paused'")
    names = ["boss", "runs", "paused", "nowhere"]
    counts = {}
    for who in (ANA, CARA):
        with store.read_transaction() as c:
            flow = bot_rows.BotRows(c, who, names, set(names), fields=["task_flow"]).task_flow
        with store.read_transaction() as c:
            tasks = {
                slug: [
                    dict(r)
                    for r in c.execute("SELECT * FROM tasks WHERE owner_id=? AND status='open'", ("bot:" + slug,))
                ]
                for slug in names
            }
            assert flow == _plain_flow(c, tasks, who), who.actor
        counts[who.actor] = flow["runs"]["waiting"]
    assert counts["human:ana"] > counts["human:cara"] > 0, "Cara reads none of the private tasks"


def test_a_company_task_a_hidden_bot_asked_for_still_counts_on_the_bot_that_has_it(api):
    """Why the count checks each row (task_readable) and is not cut by the SQL rule of the task list (auth.task_sql):
    that one also hides a company task whose requester is a bot the reader may not read."""
    store = api.app.state.store
    with store.transaction() as c:
        for slug in ("shown", "hidden"):
            X.bot(c, slug)
        X.pipeline(c, "eng", "Engineering", WORK, manager=X.ANA)
        task = X.new_task(c, X.ANA, "Asked by a bot", "eng", assignee="bot:shown")
        c.execute("UPDATE tasks SET private=0, requester_id='bot:hidden' WHERE id=?", (task["id"],))
    set_bot_access(api, "hidden", {"everyone": True}, {"people": ["ana"]}, {"people": ["ana"]})
    with store.read_transaction() as c:
        rule = api.app.state.auth.task_sql(c, CARA)
        assert not c.execute(f"SELECT 1 FROM tasks WHERE id=? AND ({rule})", (task["id"],)).fetchone()
        assert bot_rows.BotRows(c, CARA, ["shown"], {"shown"}).task_flow["shown"]["waiting"] == 1


def _list(api, who, trace=None):
    """GET /api/v2/bots as the route answers it, on the store's own read transaction."""
    store, state = api.app.state.store, api.app.state
    real = store.read_transaction

    class Traced:
        def __enter__(self):
            self.held = real()
            c = self.held.__enter__()
            self.c = c
            c.set_trace_callback(trace.append if trace is not None else None)
            return c

        def __exit__(self, *failed):
            self.c.set_trace_callback(None)
            return self.held.__exit__(*failed)

    deps = SimpleNamespace(store=SimpleNamespace(read_transaction=Traced), auth=state.auth, settings=store.settings)
    request = SimpleNamespace(state=SimpleNamespace(identity=who), app=api.app)
    return list_bots(cast("Any", request), cast("Any", deps), None, None, None)


def test_the_bot_list_costs_the_same_statements_for_more_bots_and_managers(api):
    store = api.app.state.store
    with store.transaction() as c:
        X.pipeline(c, "eng", "Engineering", WORK, manager=X.ANA)

    def add(prefix, count):
        with store.transaction() as c:
            leads = _bots(c, prefix + "lead", count)
            for lead, slug in zip(leads, _bots(c, prefix, count), strict=True):
                c.execute("UPDATE bot_config SET reports_to=?, thread_mode=NULL WHERE bot=?", (lead, slug))
                X.new_task(c, X.ANA, "Work of " + slug, "eng", assignee="bot:" + slug)

    counts = []
    for prefix, count in (("few", 3), ("many", 12)):
        add(prefix, count)
        _list(api, BEN)  # what is shared between requests is read again after a write
        seen = []
        rows = {row["id"]: row for row in _list(api, BEN, seen)}
        assert rows[prefix + "00"]["reports_to"] == prefix + "lead00"
        assert rows[prefix + "00"]["task_flow"] == {"going": 0, "waiting": 1}
        counts.append(len(seen))
    assert counts[1] <= counts[0] + 2, counts


def test_the_bot_list_changes_nothing_of_the_roster_and_configs_it_shares(api):
    store, settings = api.app.state.store, api.app.state.store.settings

    def shared(c):
        return views.roster(c, shared=True), views.entries(c, settings.github_owner, shared=True)

    with store.transaction() as c:
        _bots(c, "worker", 3, owner_ids=None)
    with store.read_transaction() as c:
        kept = shared(c)
        before = deepcopy(kept)
    first = _list(api, CARA)
    for row in first:  # a caller may change its answer
        for owner in row.get("owners") or []:
            owner["name"] = "Someone else"
    assert kept == before
    with store.read_transaction() as c:
        assert shared(c) == before
    assert not any(o["name"] == "Someone else" for row in _list(api, CARA) for o in row.get("owners") or [])


@pytest.mark.parametrize(
    "bot,config,mode", [("cpo", "", "shared"), ("ops", "shared", "shared"), ("ops", "", "personal")]
)
def test_a_bots_thread_mode_reads_the_same_from_its_parsed_config(bot, config, mode):
    from backend import rooms

    raw = {"thread_mode": config} if config else {}
    row = {"thread_mode": None, "config": json.dumps(raw)}
    assert rooms.thread_mode(None, bot, row) == rooms.thread_mode(None, bot, row, raw) == mode


# ---- The live stream's bot rows


def _status_changes(api, names):
    """Every bot's status and sidebar changed: the cursor before it."""
    store = api.app.state.store
    with store.read() as c:
        cursor = E.latest(c)
    with store.transaction() as c:
        for slug in names:
            c.execute("UPDATE bot_status SET focus='Closing May' WHERE bot=?", (slug,))
            c.execute(
                "INSERT INTO changes(topic,kind,subject_id,bot,created_at) VALUES('bots','sidebar',?,?,?)",
                (slug, slug, H.now()),
            )
    return cursor


def _round(api, people, cursor):
    """These people's streams served in one round: each one's {bot: event}, and the statements its turn ran."""
    auth, seen, turns = api.app.state.auth, [], []

    def step(who):
        def turn(c, snapshot, after):
            if not turns:  # once a round: setting it empties the connection's read cache
                c.set_trace_callback(seen.append)
            before = len(seen)
            answer = E.read_in(
                c, snapshot, auth, who, after, topics=("bots",), task_views=lambda *a, **k: {}, task_view=None
            )
            turns.append(len(seen) - before)
            return answer

        return turn

    jobs = [E._Poll(lambda: None, step(who), cursor, ()) for who in people]
    E.Rounds(api.app.state.store)._round(jobs)
    return [{data["bot"]: data for _, _, data in job.future.result()[0]} for job in jobs], turns


def test_a_streams_bot_rows_are_each_bots_own_status_line_and_cost_the_same_for_more_bots(api):
    store = api.app.state.store
    with store.transaction() as c:
        names = _bots(c, "worker", 24)
        X.pipeline(c, "eng", "Engineering", WORK, manager=X.ANA)
        unrelated_task_managers(c)
        for n, slug in enumerate(names):
            task = X.new_task(c, X.ANA, "Work of " + slug, "eng", assignee="bot:" + slug)
            c.execute("UPDATE bot_status SET task_id=? WHERE bot=?", (task["id"], slug))
            c.execute("UPDATE tasks SET private=? WHERE id=?", (n % 2, task["id"]))
        c.execute("UPDATE bots SET slug='renamed' WHERE id='worker03'")
        c.execute("UPDATE bots SET state='paused' WHERE id='worker04'")
    set_bot_access(api, "worker05", {"everyone": True}, {"people": ["ana"]}, {"people": ["ana"]})
    few = _status_changes(api, names[:4])
    _, few_turns = _round(api, [ANA], few)
    cursor = _status_changes(api, names)
    sent, turns = _round(api, [ANA, CARA, BEN], cursor)

    assert "worker05" not in sent[1], "Cara may see that bot and not read it"
    for who, got in zip((ANA, CARA, BEN), sent, strict=True):
        with store.read_transaction() as c:  # one bot at a time, with nothing read ahead
            alone = {slug: E.status_line(c, who, slug, auth=api.app.state.auth) for slug in names}
        assert {slug: data["status"] for slug, data in got.items()} == {
            slug: line for slug, line in alone.items() if slug != "worker05" or who is not CARA
        }, who.actor
    ana, cara, _ = sent
    assert ana["worker03"]["sidebar"] == "renamed" and ana["worker04"]["sidebar"] == "worker04"
    assert ana["worker01"]["status"]["focus"] == "Closing May"
    assert cara["worker01"]["status"]["focus"] == "", "a private task's words stay its readers', whoever read first"
    assert cara["worker00"]["status"]["focus"] == "Closing May"
    assert turns[0] <= few_turns[0] + 4, (few_turns, turns)
    assert max(turns[1:]) < len(names), turns  # the next people's turns read the bots' rows from the round


# ---- Needs you

RELEASE = (
    {"name": "QA", "owner": "bot:writer", "requirements": [{"kind": "page", "line": "QA page", "who_oks": "none"}]},
    {
        "name": "Release",
        "owner": "bot:writer",
        "requirements": [{"kind": "ok", "line": "OK the release", "person": "human:ben", "who_oks": "people_only"}],
    },
)


def _releases(api, first, count, people=None):
    """`count` tasks whose OK shows the page of an earlier stage, each held by its task; with `people`, every other
    page has that audience of its own."""
    store = api.app.state.store
    store.blobs = store.blobs or Blobs(store.settings)
    with store.transaction() as c:
        X.bot(c, "writer")
        if not c.execute("SELECT 1 FROM pipelines WHERE id='rel'").fetchone():
            X.pipeline(c, "rel", "Releases", RELEASE, manager=X.ANA)
        for n in range(first, first + count):
            task = X.new_task(c, X.ANA, f"Release {n}", "rel", assignee="bot:writer")
            fid, version = _page(c, store, f"<h1>QA {n}</h1>")
            c.execute("UPDATE bot_files SET scope=?, task_id=? WHERE id=?", ("task:" + task["id"], task["id"], fid))
            if people is not None and n % 2:
                c.execute(
                    "INSERT INTO pages(file_id, audience, created_at, updated_at) VALUES(?,?,?,?)",
                    (fid, json.dumps({"people": people}), H.now(), H.now()),
                )
            row = cast("Any", T.task(c, task["id"]))
            rid = c.execute("SELECT id FROM requirements WHERE stage_id=?", (row["stage_id"],)).fetchone()[0]
            c.execute(
                "INSERT INTO requirement_pages(id, visit_id, requirement_id, file_id, version, item_versions, "
                "attached_by_id, created_at) VALUES(?,?,?,?,?,'{}','bot:writer',?)",
                (H.new_id(), row["visit"]["id"], rid, fid, version, H.now()),
            )
            T.move(c, task["id"], "rel-release", X.ANA, "QA is done")


def _needs(api, who=BEN):
    needs_share.clear()
    with api.app.state.store.read_transaction() as c:
        return _statements(c, lambda: views.needs_shown(c, api.app.state.auth, who))


def test_the_page_an_ok_shows_is_read_with_the_others_and_still_kept_from_who_may_not_open_it(api, monkeypatch):
    _releases(api, 0, 6, people=["ana"])
    items, _ = _needs(api)
    shown = {item["task"]["title"]: bool(item["ask"].get("earlier")) for item in items}
    # Read one by one, as before: nothing is kept in the snapshot.
    monkeypatch.setattr(read_cache, "cache", lambda c: None)
    plain, _ = _needs(api)
    assert items == plain and len(shown) == 6
    assert shown == {f"Release {n}": not n % 2 for n in range(6)}


def test_each_more_page_an_ok_shows_adds_few_statements(api):
    _releases(api, 0, 4)
    few, few_count = _needs(api)
    _releases(api, 4, 12)
    many, many_count = _needs(api)
    assert (len(few), len(many)) == (4, 16) and all(item["ask"].get("earlier") for item in many)
    # The earlier page of each OK (task_pages.earlier, twice) and its file and version (files.page_refs_readable).
    assert many_count - few_count <= 12 * 4, (few_count, many_count)


@pytest.mark.parametrize(
    "topic,write",
    [
        ("threads", "UPDATE conversations SET audience='members' WHERE id='thread-1'"),
        ("messages", "UPDATE messages SET body='Edited' WHERE id='message-1'"),
    ],
)
def test_a_change_only_a_busy_topic_logs_starts_a_new_list(api, topic, write):
    """A thread closed to a reader closes the pages it holds to them, and an edit changes the words an item quotes. Each
    logs its own topic and no other, so Needs you's mark follows both however often a run moves them."""
    store = api.app.state.store
    with store.transaction() as c:
        c.execute(
            "INSERT INTO conversations(id,kind,subject,created_at,audience) VALUES('thread-1','thread','QA',?,'company')",
            (H.now(),),
        )
        c.execute(
            "INSERT INTO messages(id,conversation_id,sender_id,kind,body,created_at) VALUES('message-1','thread-1',?,"
            "'message','As said',?)",
            (X.ANA, H.now()),
        )
    with store.read_transaction() as c:
        before = needs_share.mark(c)
        newest = c.execute("SELECT MAX(seq) FROM changes").fetchone()[0]
    with store.transaction() as c:
        c.execute(write)
    with store.read_transaction() as c:
        assert {row[0] for row in c.execute("SELECT topic FROM changes WHERE seq>?", (newest,))} == {topic}
        assert before is not None and needs_share.mark(c) != before
