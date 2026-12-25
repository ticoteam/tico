"""Wave 45D: the bot list reads which bots asked for an OK once for the page, its task counts leave private tasks out
in SQL, and Needs you reads only what a brief shows of each task.

Each answer is checked against the plain form it replaces, for readers with different rights. Synthetic rows only."""

import json
import re
from types import SimpleNamespace
from typing import Any, cast

import pytest

from backend import bot_rows, needs_share, task_models, task_reads, views, waiting_on
from backend import bot_settings as BS
from backend import task_privacy as privacy
from backend.auth import Identity
from backend.org_routes import bots as list_bots
from backend.store import H, encode
from backend.tests.helpers import engine as X
from backend.tests.helpers.api import unrelated_task_managers
from backend.tests.helpers.check_models import company
from backend.tests.helpers.thread_api import set_bot_access

ANA = Identity("human:ana", "owner", "ana@acme.example")
BEN = Identity("human:ben", "human", "ben@acme.example")
CARA = Identity("human:cara", "human", "cara@acme.example")
HAIKU = {"harness": "claude", "model": "claude-haiku-5-5", "reasoning_effort": "low", "runtime": "claude"}
WORK = ({"name": "Build", "owner": "assignee", "requirements": [{"kind": "owner_done"}]},)


@pytest.fixture(autouse=True)
def _own_builds():
    needs_share.clear()
    yield
    needs_share.clear()


def _list(api, who, fields=None):
    """GET /api/v2/bots as the route answers it, by slug, and the statements its read transaction ran."""
    store, state, seen = api.app.state.store, api.app.state, []
    real = store.read_transaction

    class Traced:
        def __enter__(self):
            self.held = real()
            self.c = self.held.__enter__()
            self.c.set_trace_callback(seen.append)
            return self.c

        def __exit__(self, *failed):
            self.c.set_trace_callback(None)
            return self.held.__exit__(*failed)

    deps = SimpleNamespace(store=SimpleNamespace(read_transaction=Traced), auth=state.auth, settings=store.settings)
    request = SimpleNamespace(state=SimpleNamespace(identity=who), app=api.app)
    rows = cast("Any", list_bots(cast("Any", request), cast("Any", deps), None, None, fields))
    return {row.get("slug", at): row for at, row in enumerate(rows)}, seen


def _asked(seen):
    """The statements that read who asked a person for an OK."""
    return [sql for sql in seen if "FROM requirements" in sql and "kind='ok'" in sql and "added_by_id" in sql]


def _cheaper(c, prefix, count):
    """`count` bots on Sonnet whose tasks run on Haiku; every other one has asked Ana for an OK."""
    names = [f"{prefix}{n}" for n in range(count)]
    for n, slug in enumerate(names):
        X.bot(c, slug)
        own = {"name": slug, "status": "active", "runtime": "claude", "harness": "claude"}
        BS.write(c, slug, {**own, "model": "claude-sonnet-5-5", "task_model": HAIKU})
        if n % 2 == 0:
            task = X.new_task(c, X.ANA, "Work of " + slug, "eng", assignee="bot:" + slug)
            X.ok_ask(c, task["id"], "bot:" + slug, X.ANA, "OK the note", shows=X.shown(c, bot=slug))
    return names


# ---- GET /api/v2/bots


def test_the_bot_list_reads_who_asked_for_an_ok_once_and_warns_as_each_bot_alone(api):
    store = api.app.state.store
    company(api, "anthropic")
    with store.transaction() as c:
        X.pipeline(c, "eng", "Engineering", WORK, manager=X.ANA)
    names = []
    for prefix, count in (("few", 2), ("many", 8)):
        with store.transaction() as c:
            names += _cheaper(c, prefix, count)
        rows, seen = _list(api, ANA)
        assert len(_asked(seen)) == 1, (prefix, _asked(seen))
    with store.read_transaction() as c:  # one bot at a time, as its own page asks
        alone = {}
        for slug in names:
            declared = BS.read(c, slug)
            alone[slug] = task_models.warning(c, store.settings, slug, declared, task_models.of(declared))
    assert {slug: rows[slug]["task_model_warning"] for slug in names} == alone
    assert "asks you to OK" in alone["many0"] and "Haiku 5.5 is a cheaper model" in alone["many0"]
    assert "asks you to OK" not in alone["many1"], "it asked nobody"


@pytest.mark.parametrize("fields", ["slug,state", "slug,task_model"])
def test_a_list_without_the_warning_never_works_it_out(api, monkeypatch, fields):
    company(api, "anthropic")
    with api.app.state.store.transaction() as c:
        X.pipeline(c, "eng", "Engineering", WORK, manager=X.ANA)
        names = _cheaper(c, "cheap", 2)
    whole, _ = _list(api, ANA)
    asked = []
    real = task_models.warning
    monkeypatch.setattr(task_models, "warning", lambda *a, **k: asked.append(a) or real(*a, **k))
    rows, seen = _list(api, ANA, fields)
    assert not asked and not _asked(seen)
    for slug in names:
        for name in fields.split(","):
            assert rows[slug][name] == whole[slug][name]
        assert "task_model_warning" not in rows[slug]
    _list(api, ANA, "task_model_warning")
    assert asked, "a list that names it does"


def _plain_flow(c, who, names):
    """Each bot's tasks waiting on it, each open task checked for the reader and worked out alone."""
    out = {}
    for slug in names:
        waiting = 0
        for row in c.execute("SELECT * FROM tasks WHERE owner_id=? AND status='open'", ("bot:" + slug,)).fetchall():
            if privacy.task_readable(c, who, dict(row)):
                head = waiting_on.headline(c, row["id"])
                waiting += bool(head) and (head.state, head.who) == (waiting_on.BOT, "bot:" + slug)
        out[slug] = {"going": 0, "waiting": waiting}
    return out


def test_task_flow_counts_only_what_each_reader_may_read(api):
    """Private tasks by each way in, a company task a hidden bot asked for (auth.task_sql leaves it out, the count does
    not) and a company task that holds a copied page the Rules Owner may no longer read (nobody's count has it)."""
    store = api.app.state.store
    with store.transaction() as c:
        for slug in ("shown", "other", "hidden"):
            X.bot(c, slug)
        X.pipeline(c, "eng", "Engineering", WORK, manager=X.ANA)
        unrelated_task_managers(c)

        def task(title, slug="shown", **columns):
            tid = X.new_task(c, X.ANA, title, "eng", assignee="bot:" + slug)["id"]
            for column, value in columns.items():
                c.execute(f"UPDATE tasks SET {column}=? WHERE id=?", (value, tid))
            return tid

        task("Company", private=0)
        task("Ana's own", private=1)
        task("Cara asked", private=1, requester_id="human:cara")
        task("Cara reads", private=1, readers=json.dumps(["human:cara"]))
        task("Ben's", "other", private=1, requester_id="human:ben")
        task("Asked by a hidden bot", private=0, requester_id="bot:hidden")
        copied = task("Copied page", private=0)
        page = X.shown(c, "Salary bands", bot="hidden")[0].removeprefix("page:")
        c.execute(
            "INSERT INTO pages(file_id,audience,created_at,updated_at) VALUES(?,?,?,?)",
            (page, json.dumps({"people": ["ana"]}), H.now(), H.now()),
        )
        c.execute(
            "INSERT INTO rule_reads(task_id,file_id,version,requested_by,created_at) VALUES(?,?,1,'human:ana',?)",
            (copied, page, H.now()),
        )
    set_bot_access(api, "hidden", {"everyone": True}, {"people": ["ana"]}, {"people": ["ana"]})
    names, counts = ["shown", "other"], {}
    for who in (ANA, BEN, CARA):
        rows, _ = _list(api, who)
        flow = {slug: rows[slug]["task_flow"] for slug in names}
        with store.read_transaction() as c:
            assert flow == _plain_flow(c, who, names), who.actor
        with store.read_transaction() as c:
            assert flow == bot_rows.BotRows(c, who, names, set(names), fields=["task_flow"]).task_flow, who.actor
        with store.read_transaction() as c:
            assert not privacy.task_readable(c, who, H.task(c, copied)), who.actor
        counts[who.actor] = [flow[slug]["waiting"] for slug in names]
    # Of the private ones Cara counts the two they are on; Ben, on none of this bot's, counts the company ones alone.
    assert counts["human:cara"] == [4, 0] and counts["human:ben"] == [2, 1], counts


# ---- GET /api/v2/needs-you


def _whole(seen):
    """The statements that read whole task rows."""
    return [sql for sql in seen if re.search(r"SELECT \* FROM tasks\b", sql)]


def _plain_briefs(c, auth, who, ids, visible, viewer, readable=False):
    """_briefs from whole task rows, each checked for the reader."""
    if not ids:
        return {}
    rows = H.tasks(c, ids=sorted(ids), limit=None, order="finished", visible=visible)
    task_reads.brief(c, rows, visible, viewer)
    briefs = {row["id"]: {k: row.get(k) for k in views.BRIEF_FIELDS} for row in rows}
    for row in rows:
        if row.get("routine"):
            briefs[row["id"]]["routine"] = True
        if row.get("entity_id"):
            briefs[row["id"]]["entity_id"] = row["entity_id"]
    return briefs


def _asks(api):
    """Tagged tasks with an OK asked of Ana or Ben: company and private ones, one from a routine, one due, one snoozed,
    one held by a private task. Gives their ids."""
    with api.app.state.store.transaction() as c:
        X.bot(c, "writer")
        X.pipeline(c, "eng", "Engineering", WORK, manager=X.ANA)
        unrelated_task_managers(c)
        c.execute("INSERT INTO tags(id,key,label,created_at,updated_at) VALUES('t1','q3','Q3',?,?)", (H.now(), H.now()))
        ids = []
        for n in range(8):
            tid = X.new_task(c, X.ANA, f"Note {n}", "eng", assignee="bot:writer")["id"]
            c.execute("INSERT INTO task_tags(task_id,tag_id) VALUES(?,'t1')", (tid,))
            c.execute("UPDATE tasks SET private=? WHERE id=?", (n % 2, tid))
            if n < 6:
                shows = X.shown(c, bot="writer")
                X.ok_ask(c, tid, "bot:writer", X.ANA if n % 3 else "human:ben", f"OK note {n}", shows=shows)
            ids.append(tid)
        c.execute("UPDATE tasks SET routine=1 WHERE id=?", (ids[1],))
        c.execute("UPDATE tasks SET due_at='2027-01-05T00:00:00Z' WHERE id=?", (ids[2],))
        c.execute(
            "INSERT INTO snoozes(id,task_id,by_id,why,created_at) VALUES(?,?,?,'Later',?)",
            (H.new_id(), ids[7], X.ANA, H.now()),
        )
        c.execute(
            "INSERT INTO task_relations(from_task,to_task,kind,created_at) VALUES(?,?,'depends_on',?)",
            (ids[6], ids[7], H.now()),
        )
    return ids


def test_briefs_are_the_whole_rows_briefs_and_read_no_tag_or_whole_task(api):
    ids, auth, shown = _asks(api), api.app.state.auth, {}
    for who in (ANA, BEN, CARA):
        viewer = waiting_on.turn_viewer(who)
        with api.app.state.store.read_transaction() as c:
            visible = auth.task_sql(c, who)
            plain = _plain_briefs(c, auth, who, ids, visible, viewer)
        with api.app.state.store.read_transaction() as c:
            seen = []
            c.set_trace_callback(seen.append)
            briefs = views._briefs(c, auth, who, ids, visible, viewer)
            c.set_trace_callback(None)
        with api.app.state.store.read_transaction() as c:
            checked = views._readable_task_ids(c, visible, ids)
            once = views._briefs(c, auth, who, checked, visible, viewer, readable=True)
        assert {k: json.dumps(v) for k, v in briefs.items()} == {k: json.dumps(v) for k, v in plain.items()}, who.actor
        assert once == plain, who.actor
        assert not [sql for sql in seen if "task_tags" in sql], who.actor
        assert not _whole(seen), who.actor
        shown[who.actor] = set(briefs)
    assert shown["human:ana"] == set(ids)
    assert shown["human:cara"] == {tid for n, tid in enumerate(ids) if n % 2 == 0}, "no private task of others"


def test_needs_you_answers_the_same_and_reads_no_tag(api, monkeypatch):
    _asks(api)

    def shown(who):
        needs_share.clear()
        seen = []
        with api.app.state.store.read_transaction() as c:
            c.set_trace_callback(seen.append)
            items = views.needs_shown(c, api.app.state.auth, who)
            c.set_trace_callback(None)
        return items, seen

    now = {who.actor: shown(who) for who in (ANA, BEN, CARA)}
    monkeypatch.setattr(views, "_briefs", _plain_briefs)
    for who in (ANA, BEN, CARA):
        items, seen = now[who.actor]
        plain, before = shown(who)
        assert json.dumps(items) == json.dumps(plain), who.actor
        assert not [sql for sql in seen if "task_tags" in sql], who.actor
        # An ask's own view still reads its task whole (task_calls.prime_views), together for every ask.
        assert len(_whole(seen)) <= len(_whole(before)), (who.actor, _whole(seen))
    assert {(it.get("task") or {}).get("title") for it in now["human:ana"][0]} >= {
        "Note 1",
        "Note 2",
        "Note 4",
        "Note 5",
    }
    assert now["human:ben"][0] and not now["human:cara"][0]


def test_a_task_read_only_as_a_manager_is_still_audited(api, monkeypatch):
    """The audit reads each row's parties alone, not the whole task."""
    store = api.app.state.store
    people: list[dict[str, Any]] = [
        {"id": "ana", "email": "ana@acme.example", "reports_to": "", "primary_for": ["*"]},
        {"id": "ben", "email": "ben@acme.example", "reports_to": "ana"},
        {"id": "cara", "email": "cara@acme.example", "reports_to": "ben"},
    ]
    with store.transaction() as c:
        c.execute("INSERT OR REPLACE INTO registry_metadata VALUES('people',?)", (encode({"people": people}),))
        H.sync_registry(c, {}, {"people": people})
        theirs = H.task_create(c, "human:cara", "Cara's private work", "secret", "human:cara", private=True)["id"]
        own = H.task_create(c, "human:ben", "Ben's own", "secret", "human:ben", private=True)["id"]
    item = {"kind": "ask", "line": "Check", "since": H.now()}
    items = [{**item, "id": "ask-" + t, "requirement_id": "r-" + t, "task_id": t} for t in (theirs, own, "gone")]
    monkeypatch.setattr(views, "_needs_items", lambda *a: [dict(it) for it in items])
    manager = Identity("human:ben", "human", "ben@acme.example", via_proxy=True, direct_human=True)
    with store.read_transaction() as c:
        views.needs_items(c, api.app.state.auth, manager)
    with store.read() as c:
        rows = c.execute("SELECT actor,object FROM audit_log WHERE via='org_chain'").fetchall()
    assert [tuple(row) for row in rows] == [("human:ben", "task:" + theirs)]
