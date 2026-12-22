"""Wave 6B: a task's relations, its subtask counts and its runs' steps, each the same as the read it replaced and
without that read's cost. The replaced statements are kept here as the oracle."""

import random
import re
from pathlib import Path

import pytest

from backend import migrations, run_view, turns
from backend import task_relations as TR
from backend.store import H, encode

AT = "2026-12-01T00:00:00.000Z"
INDEX = Path(migrations.__file__).with_name("20261222020500_perf_attempt_events_step_index.sql")
COUNTS = ("total", "open", "done", "prs_total", "prs_merged", "direct_total", "direct_done")


def _steps(c, read, of=""):
    """What `read()` gives, and how many steps SQLite took for its statements that hold the text `of`: work that does not
    depend on the computer."""
    taken, counting = [0], [False]

    def began(sql):
        counting[0] = of in sql

    def step():
        taken[0] += counting[0]

    c.set_trace_callback(began)
    c.set_progress_handler(step, 1)
    try:
        return read(), taken[0]
    finally:
        c.set_progress_handler(None, 0)
        c.set_trace_callback(None)


def _said(c, read):
    """What `read()` gives, and the statements it ran."""
    ran = []
    c.set_trace_callback(ran.append)
    try:
        return read(), ran
    finally:
        c.set_trace_callback(None)


def _grouped_with_the_rule_in_each_statement(c, ids, visible):
    out, marks = {tid: {} for tid in ids}, ",".join("?" * len(ids))
    for row in c.execute(
        "SELECT * FROM (SELECT r.from_task AS here, CASE WHEN r.kind='related' THEN 'both' ELSE 'out' END AS direction,"
        "r.kind, r.created_at AS at, r.rowid AS rid, r.until, t.id, t.title, t.status, t.owner_id, t.number,"
        "s.name AS stage FROM task_relations r JOIN tasks t ON t.id=r.to_task LEFT JOIN stages s ON s.id=t.stage_id "
        f"WHERE r.from_task IN ({marks}) UNION ALL SELECT r.to_task, CASE WHEN r.kind='related' THEN 'both' ELSE 'in' "
        "END, r.kind, r.created_at, r.rowid, r.until, t.id, t.title, t.status, t.owner_id, t.number, s.name "
        "FROM task_relations r JOIN tasks t ON t.id=r.from_task LEFT JOIN stages s ON s.id=t.stage_id "
        f"WHERE r.to_task IN ({marks}) AND r.kind<>'parent') x "
        f"WHERE EXISTS (SELECT 1 FROM tasks WHERE tasks.id=x.id AND ({visible})) ORDER BY at, rid",
        (*ids, *ids),
    ):
        entry = {k: row[k] for k in ("id", "title", "status", "owner_id", "direction")}
        if row["kind"] in ("after", "depends_on"):
            entry.update(number=row["number"], stage=row["stage"])
        if row["kind"] == "depends_on":
            entry["since"] = row["at"]
        if row["until"]:
            entry["until"] = row["until"]
        out[row["here"]].setdefault(row["kind"], []).append(entry)
    for row in c.execute(
        "SELECT r.from_task FROM task_relations r JOIN tasks c ON c.id=r.from_task JOIN tasks p ON p.id=r.to_task "
        f"WHERE r.from_task IN ({marks}) AND r.kind='parent' AND c.private=0 AND (p.private IS NULL OR p.private<>0) "
        f"AND NOT EXISTS (SELECT 1 FROM tasks WHERE tasks.id=r.to_task AND ({visible}))",
        ids,
    ):
        hidden = dict.fromkeys(("id", "status", "owner_id"))
        out[row["from_task"]]["parent"] = [{**hidden, "title": TR.PRIVATE_PARENT, "direction": "out", "private": True}]
    return out


def _summaries_with_the_rule_in_the_recursion(c, ids, visible):
    marks, seen = ",".join("?" * len(ids)), f"EXISTS (SELECT 1 FROM tasks WHERE tasks.id=r.from_task AND ({visible}))"
    out = {tid: dict.fromkeys(COUNTS, 0) for tid in ids}
    for row in c.execute(
        "WITH RECURSIVE tree(root,id,live,direct) AS ("
        f"SELECT r.to_task,r.from_task,1,1 FROM task_relations r WHERE r.to_task IN ({marks}) AND r.kind='parent' "
        f"AND {seen} UNION SELECT tree.root,r.from_task,tree.live AND parent.status='open',0 "
        "FROM tree JOIN tasks parent ON parent.id=tree.id "
        f"JOIN task_relations r ON r.to_task=tree.id AND r.kind='parent' WHERE {seen}), "
        "prs AS (SELECT task_id,count(*) total,sum(state IN ('merged','shipped')) merged FROM task_links "
        "WHERE kind='pr' AND coalesce(state,'open')!='closed' GROUP BY task_id) "
        "SELECT tree.root,count(*) total,sum(t.status IN ('done','closed')) done,sum(tree.live AND t.status='open') open,"
        "sum(tree.direct) direct_total,sum(tree.direct AND t.status IN ('done','closed')) direct_done,"
        "sum(coalesce(prs.total,0)) prs_total,sum(coalesce(prs.merged,0)) prs_merged "
        "FROM tree JOIN tasks t ON t.id=tree.id LEFT JOIN prs ON prs.task_id=t.id GROUP BY tree.root",
        ids,
    ):
        out[row["root"]] = {key: row[key] for key in COUNTS}
    return out


def _any_task_goes(c):
    """Rows as an old database may hold them: the triggers refuse some of them to a new task."""
    for name in [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='tasks'")]:
        c.execute(f'DROP TRIGGER "{name}"')


def _random_tasks(c, rnd, prefix, size):
    """`size` tasks at random: private and not, with and without an owner, open and ended, with pull requests."""
    ids = [f"{prefix}-{n:03}" for n in range(size)]
    stages = [row[0] for row in c.execute("SELECT id FROM stages LIMIT 3")] + [None]
    people = ("human:ana", "human:ben", "human:cara", "bot:ops", None)
    for n, tid in enumerate(ids):
        c.execute(
            "INSERT INTO tasks(id,title,status,owner_id,requester_id,private,number,stage_id,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,(SELECT coalesce(max(number),0)+1 FROM tasks),?,?,?)",
            (tid, f"Task {n}", rnd.choice(("open", "open", "open", "done", "closed")), rnd.choice(people),
             rnd.choice(people), rnd.randrange(2), rnd.choice(stages), AT, AT),
        )  # fmt: skip
        for link in range(rnd.choice((0, 0, 1, 3))):
            c.execute(
                "INSERT INTO task_links(id,task_id,kind,url,state,created_at) VALUES(?,?,?,'https://acme.example',?,?)",
                (f"{tid}-{link}", tid, rnd.choice(("pr", "pr", "url")),
                 rnd.choice((None, "open", "closed", "merged", "shipped")), AT),
            )  # fmt: skip
    return ids


def _relate(c, rnd, ids, kinds, rows):
    for _ in range(rows):
        kind, pair = rnd.choice(kinds), rnd.sample(ids, 2)
        if kind == "related":
            pair.sort()
        until = "released" if kind == "depends_on" and rnd.random() < 0.5 else None
        c.execute(
            "INSERT OR IGNORE INTO task_relations(from_task,to_task,kind,created_at,until) VALUES(?,?,?,?,?)",
            (*pair, kind, f"2026-12-{rnd.randrange(1, 4):02}", until),
        )


def _rules(api, c):
    """Everyone, nobody, a rule that is NULL for a task with no owner, and three real readers' own rules."""
    auth = api.app.state.auth
    real = [auth.task_sql(c, auth.identity_for_actor(c, f"human:{who}")) for who in ("ana", "ben", "cara")]
    return ["1", "0", "private=0", "owner_id<>'human:ben'", *real]


def test_relations_are_what_the_rule_in_each_statement_gave(api):
    rnd = random.Random(61)
    placeholders = shown = 0
    with api.app.state.store.transaction() as c:
        rules = _rules(api, c)
        _any_task_goes(c)
        for case in range(25):
            ids = _random_tasks(c, rnd, f"r{case}", 14)
            _relate(c, rnd, ids, TR.KINDS, rnd.choice((0, 6, 40)))
            for visible in rules:
                for asked in (ids, ids[:1], rnd.sample(ids, 5)):
                    got = TR.grouped(c, asked, visible)
                    assert got == _grouped_with_the_rule_in_each_statement(c, asked, visible), (case, visible, asked)
                    parents = [r for kinds in got.values() for r in kinds.get("parent", ())]
                    placeholders += sum(r["id"] is None for r in parents)
                    shown += sum(r["id"] is not None for r in parents)
    assert placeholders and shown


@pytest.mark.parametrize("one_parent", (True, False), ids=("one-parent", "many-parents"))
def test_subtask_counts_are_what_the_rule_in_the_recursion_gave(api, one_parent):
    """Loops and, without the index that allows a task one parent, the same task reached at several depths, both below
    open tasks only and below an ended one, which the old statement counted once each."""
    rnd = random.Random(62)
    counted = hidden = 0
    with api.app.state.store.transaction() as c:
        rules = _rules(api, c)
        _any_task_goes(c)
        if not one_parent:
            c.execute("DROP INDEX task_relations_one_parent")
        for case in range(25):
            ids = _random_tasks(c, rnd, f"s{case}", 12)
            _relate(c, rnd, ids, ("parent", "parent", "parent", "follow_up"), rnd.choice((0, 8, 30)))
            everyone = H.children_summaries(c, ids)
            for visible in rules:
                for asked in (ids, ids[:1], tuple(rnd.sample(ids, 5))):
                    got = H.children_summaries(c, asked, visible)
                    assert got == _summaries_with_the_rule_in_the_recursion(c, asked, visible), (case, visible, asked)
                    assert list(got) == list(asked)
                    counted += sum(one["total"] for one in got.values())
                    hidden += sum(everyone[tid]["total"] - got[tid]["total"] for tid in asked)
    assert counted and hidden


def test_nothing_below_a_hidden_subtask_is_counted_nor_open_below_an_ended_one(api):
    with api.app.state.store.transaction() as c:
        _any_task_goes(c)
        for tid, status, private in (
            ("root", "open", 0), ("hidden", "open", 1), ("below-hidden", "open", 0),
            ("ended", "done", 0), ("below-ended", "open", 0),
        ):  # fmt: skip
            c.execute(
                "INSERT INTO tasks(id,title,status,private,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                (tid, tid, status, private, AT, AT),
            )
        for child, parent in (
            ("hidden", "root"), ("below-hidden", "hidden"), ("ended", "root"), ("below-ended", "ended"),
        ):  # fmt: skip
            c.execute("INSERT INTO task_relations(from_task,to_task,kind,created_at) VALUES(?,?,'parent',?)", (child, parent, AT))  # fmt: skip
        got = H.children_summary(c, "root", "private=0")
        assert {k: got[k] for k in ("total", "open", "done", "direct_total", "direct_done")} == {
            "total": 2, "open": 0, "done": 1, "direct_total": 1, "direct_done": 1,
        }  # fmt: skip
        assert TR.grouped(c, ["below-hidden"], "private=0")["below-hidden"]["parent"][0]["id"] is None


def test_the_readers_rule_is_asked_once_and_only_when_there_is_someone_to_ask_about(api):
    marker = "'the-rule'='the-rule'"
    with api.app.state.store.transaction() as c:
        _any_task_goes(c)
        rnd = random.Random(63)
        ids = _random_tasks(c, rnd, "t", 40)
        _relate(c, rnd, ids[1:], TR.KINDS, 200)
        for read in (TR.grouped, H.children_summaries):
            _, ran = _said(c, lambda read=read: read(c, ids[:1], marker))
            assert ran and not any(marker in sql for sql in ran), read
            _, ran = _said(c, lambda read=read: read(c, ids, marker))
            assert sum(sql.count(marker) for sql in ran) == 1, read


def test_subtask_counts_do_not_walk_every_pull_request(api):
    with api.app.state.store.transaction() as c:
        _any_task_goes(c)
        rnd = random.Random(64)
        ids = _random_tasks(c, rnd, "u", 10)
        _relate(c, rnd, ids, ("parent",), 20)
        want, few = _steps(c, lambda: H.children_summaries(c, ids, "private=0"))
        _random_tasks(c, rnd, "other", 1500)
        got, many = _steps(c, lambda: H.children_summaries(c, ids, "private=0"))
    assert got == want
    assert many < few * 1.2, (few, many)


def _run(c, aid, tid, words):
    """A finished run of ops on task `tid` that streamed `words` pieces of its reply around the same few steps. Returns
    its reply as the task's page has it."""
    c.execute("INSERT OR IGNORE INTO runners(id,label,owner_id,token_hash,created_at) VALUES('rn','Mac','ana','th',?)", (AT,))  # fmt: skip
    asked = H.task_comment(c, "human:ana", tid, "Please ship it", wake=False)
    c.execute(
        "INSERT INTO jobs(id,message_id,bot_id,state,created_at,attempt_id) VALUES(?,?,'ops','completed',?,?)",
        ("job-" + aid, asked["id"], AT, aid),
    )
    c.execute(
        "INSERT INTO attempts(id,job_id,bot_id,runner_id,generation,token_hash,state,lease_until,created_at,"
        "started_at,finished_at,trigger,task_id,exit) VALUES(?,?,'ops','rn',0,?,'completed',?,?,?,?,'task',?,'ok')",
        (aid, "job-" + aid, aid, AT, AT, AT, AT, tid),
    )
    steps = [
        ("delta", {"delta_kind": "thought", "text": "Look first"}),
        ("tool", {"tool": "Task", "item_id": "a", "status": "started", "subagent": {"type": "Explore"}}),
        ("status", {"text": "Working"}),
        ("tool", {"tool": "Bash", "item_id": "b", "status": "completed"}),
        ("error", {"text": "It broke"}),
        ("message", {"text": "Done", "final": True}),
    ]
    typed = [("delta", {"text": f"word {n} "}) for n in range(words)]
    events = [event for n, step in enumerate(steps) for event in (step, *typed[n :: len(steps)])]
    c.executemany(
        "INSERT INTO attempt_events(attempt_id,seq,kind,payload,created_at) VALUES(?,?,?,?,?)",
        [(aid, seq, kind, encode(payload), AT) for seq, (kind, payload) in enumerate(events, 1)],
    )
    said = H.task_comment(c, "bot:ops", tid, "Shipped", wake=False, extra_refs={"turn_id": aid})
    return H.message(c, said["id"])


def _steps_sql(aid):
    return f"SELECT seq,kind,payload FROM attempt_events WHERE attempt_id='{aid}' AND {turns.STEP_EVENTS} ORDER BY seq"


def test_a_runs_steps_cost_the_same_however_long_its_streamed_reply(api):
    auth, taken, found = api.app.state.auth, {}, {}
    with api.app.state.store.transaction() as c:
        who = auth.identity_for_actor(c, "human:ana")
        for size in (6, 3000):
            tid = H.task_create(c, "human:ana", f"Release {size}", "Checklist", "bot:ops", lint=False)["id"]
            reply = _run(c, f"run-{size}", tid, size)
            [read], taken["reply", size] = _steps(
                c, lambda r=reply: turns.annotate(c, auth, who, [r]), turns.STEP_EVENTS
            )
            page, taken["page", size] = _steps(c, lambda tid=tid: run_view.run_view(c, auth, who, tid), "'$.subagent'")
            rows, taken["steps", size] = _steps(c, lambda size=size: c.execute(_steps_sql(f"run-{size}")).fetchall())
            found[size] = (
                read["run"]["steps"],
                read["run"]["tool_calls"],
                [len(run["subagents"]) for run in page["runs"]],
                [row["kind"] for row in rows],
            )
    assert found[6] == found[3000]
    assert found[6][2:] == ([1], ["delta", "tool", "tool", "error", "message"])
    for read in ("reply", "page", "steps"):
        assert 0 < taken[read, 3000] < taken[read, 6] * 1.2, taken


def test_a_stored_event_that_is_not_json_stops_neither_the_index_nor_a_rewrite(api):
    """Taking a pasted secret out of a run rewrites its stored events as text, so one may no longer be JSON."""
    with api.app.state.store.transaction() as c:
        tid = H.task_create(c, "human:ana", "Release", "Checklist", "bot:ops", lint=False)["id"]
        _run(c, "run-odd", tid, 4)
        want = [tuple(row) for row in c.execute(_steps_sql("run-odd"))]
        streamed = [
            row[0]
            for row in c.execute(
                "SELECT seq FROM attempt_events WHERE attempt_id='run-odd' AND kind='delta' "
                "AND json_extract(payload,'$.delta_kind') IS NULL ORDER BY seq"
            )
        ]
        for seq, payload in zip(streamed, ("", '{"delta_kind":"thought"', "[]"), strict=False):
            c.execute("UPDATE attempt_events SET payload=? WHERE attempt_id='run-odd' AND seq=?", (payload, seq))
        assert [tuple(row) for row in c.execute(_steps_sql("run-odd"))] == want
        c.execute("DROP INDEX attempt_events_steps")
        assert [tuple(row) for row in c.execute(_steps_sql("run-odd"))] == want
        c.execute(re.sub(r"--.*", "", INDEX.read_text()))
        assert [tuple(row) for row in c.execute(_steps_sql("run-odd"))] == want
