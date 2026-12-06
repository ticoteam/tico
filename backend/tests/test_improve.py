"""Improve (backend/improve.py): the cutover migration, the old memory report kept as a no-op, the digest's privacy
boundary, and an item's whole life: the daily step files the Loop Agent's task, the agent proposes, the chart shows it,
a person accepts each kind of object, undoes it (409 once the target moved on) and dismisses it for good.

The org (backend/tests/helpers/org_rules.py): Ana owns the company, Ben is an admin, Cara a plain member, Ops a bot."""

import importlib

from backend import improve
from backend.maintenance_steps import improve as step
from backend.store import H
from backend.tests.helpers import engine as X
from backend.tests.helpers.api import get, post, runner
from backend.tests.helpers.org_rules import as_bot, org

LOOP = "loop-test"
MIGRATION = "backend.migrations.20261206003339_improve_cutover"


def setup(api):
    org(api)
    with api.app.state.store.transaction() as c:
        X.bot(c, H.LOOP_AGENT)
        X.bot(c, "botops")
        X.pipeline(c, "sales", "Sales", stages=({"name": "Qualify"},))
        X.pipeline(c, "hr", "People", stages=({"name": "Review"},))
        c.execute("UPDATE pipelines SET private=1 WHERE id='hr'")
        c.execute("UPDATE stages SET owner='bot:ops' WHERE id='sales-qualify'")
    as_bot(api, H.LOOP_AGENT, LOOP)


def task(api, title, pipeline=None, private=False, meeting=None):
    with api.app.state.store.transaction() as c:
        made = H.task_create(c, "human:ana", title, "", "bot:ops", pipeline=pipeline, private=private, lint=False)
        if meeting:
            c.execute("UPDATE tasks SET live_meeting_id=? WHERE id=?", (meeting, made["id"]))
        return made["id"]


def run_step(api):
    store = api.app.state.store
    now = H.now()
    ctx = {"store": store, "auth": api.app.state.auth, "now": now, "window_start": H.shift(now, days=-1), "cap": 0}
    with store.read() as c:
        return step.run(c, ctx)


def scope_task(api, kind, ident=""):
    with api.app.state.store.read() as c:
        return improve.filed(c)[f"{kind}:{ident}"]["task_id"]


def propose(api, task_id, items, token=LOOP, expected=200):
    return post(api, "improve", {"task_id": task_id, "items": items}, token=token, expected=expected)["items"]


def decide(api, item_id, do, token="ana-test", expected=200):
    return post(api, f"improve/items/{item_id}", {"do": do}, token=token, expected=expected)


def test_the_migration_drops_the_learning_tables_and_adds_improve_once(api):
    with api.app.state.store.transaction() as c:
        names = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "improve_items" in names
        assert not names & {
            "learning_runs",
            "learnings",
            "bot_memory_updates",
            "bot_memory_documents",
            "skill_suggestions",
        }
        assert tuple(c.execute("SELECT frequency, enabled FROM maintenance_steps WHERE key='improve'").fetchone()) == (
            "day",
            1,
        )
        # A run naming the step is stored: its CHECK takes it.
        c.execute(
            "INSERT INTO maintenance_runs(id, occurrence_key, trigger, step, started_at, heartbeat_at) "
            "VALUES('r', 'k', 'run_now', 'improve', ?, ?)",
            (H.now(), H.now()),
        )
        before = c.execute("SELECT sql FROM sqlite_master WHERE name='maintenance_steps'").fetchone()[0]
        importlib.import_module(MIGRATION).up(c)  # a second run changes nothing
        assert c.execute("SELECT sql FROM sqlite_master WHERE name='maintenance_steps'").fetchone()[0] == before
        assert c.execute("SELECT COUNT(*) FROM maintenance_steps WHERE key='improve'").fetchone()[0] == 1


def test_a_computers_memory_report_is_taken_and_kept_nowhere(api):
    r = runner(api)
    body = {"commits": [{"sha": "a" * 40, "subject": "Rule", "author": "ops", "committed": H.now(), "files": []}]}
    assert post(api, "bots/ops/memory/report", body, token=r["token"]) == {"recorded": 0}
    post(api, "bots/ops/memory/report", body, expected=403)


def test_the_digest_reads_only_what_every_member_may_read(api):
    setup(api)
    shared = task(api, "Shared follow-up", pipeline="sales")
    secret = task(api, "Secret salary review", pipeline="sales", private=True)
    hidden = task(api, "Private pipeline work", pipeline="hr")
    live = task(api, "Meeting notes", pipeline="sales", meeting="mtg-1")
    with api.app.state.store.read() as c:
        scopes = improve.active_scopes(c, H.shift(H.now(), days=-1))
        text = improve.digest(c, "pipeline", "sales", H.shift(H.now(), days=-1))
        company = improve.digest(c, "company", "", H.shift(H.now(), days=-1))
    assert ("pipeline", "hr", "People") not in scopes
    assert shared in text and shared in company
    for kept_out in (secret, hidden, live):
        assert kept_out not in text and kept_out not in company
    assert "Secret salary" not in text + company and "Private pipeline" not in company

    assert run_step(api)["woke"] == 2  # the company and Sales, never the private People pipeline
    tid = scope_task(api, "pipeline", "sales")
    out = propose(
        api,
        tid,
        [
            {
                "object": "consider",
                "op": "add",
                "title": "Add a second qualifier",
                "why": "The queue waits.",
                "source_refs": [f"task:{shared}", f"task:{secret}", f"task:{hidden}"],
                "change": {"kind": "add_bot", "detail": "One more bot on Qualify."},
            }
        ],
    )
    item = get(api, "improve")["items"][0]
    assert out[0]["status"] == "proposed"
    # A source that is not shared is never stored, so nobody sees even that it existed.
    assert [s["ref"] for s in item["sources"]] == [f"task:{shared}"]

    # A shared source a viewer may not read now (its task went private) shows only that there is one.
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE tasks SET private=1 WHERE id=?", (shared,))
    seen = get(api, "improve", token="cara-test")["items"][0]["sources"][0]
    assert seen["hidden"] and seen["title"] is None and seen["excerpt"] is None


def test_every_object_accepts_through_its_own_path_undoes_and_dismisses_for_good(api):
    setup(api)
    task(api, "Company follow-up")
    task(api, "Deal stuck", pipeline="sales")
    with api.app.state.store.transaction() as c:
        doc = api.app.state.docs.insert(c, "human:ana", "Handbook", "Old words.")["id"]
    assert run_step(api)["woke"] == 3  # the company, General (the company task's pipeline) and Sales
    company, sales = scope_task(api, "company"), scope_task(api, "pipeline", "sales")
    post(api, "improve", {"task_id": company, "items": []}, token="ops-test", expected=403)

    made = propose(
        api,
        company,
        [
            {
                "object": "org_rule",
                "op": "add",
                "title": "Cite the source",
                "change": {"text": "Cite the source of every number."},
            },
            {
                "object": "doc",
                "op": "update",
                "title": "Refresh the handbook",
                "target": doc,
                "change": {"body": "New words."},
            },
            {
                "object": "doc",
                "op": "add",
                "title": "Write a refund guide",
                "change": {"title": "Refunds", "body": "How."},
            },
            {
                "object": "setting",
                "op": "update",
                "title": "Let Ops run two",
                "target": "ops",
                "change": {"field": "turns_at_once", "value": 2},
            },
            {
                "object": "consider",
                "op": "add",
                "title": "Hire a closer",
                "change": {"kind": "add_bot", "detail": "Closing waits."},
            },
        ],
    )
    assert [m["status"] for m in made] == ["proposed"] * 5
    rule_item = made[0]["id"]
    rule = {
        "object": "stage_rule",
        "op": "add",
        "title": "No long snoozes in Sales",
        "change": {
            "name": "No long snoozes",
            "event": "bot_snoozes",
            "cond": {"snooze_hours_over": 48},
            "then": "block",
            "reason": "Two days at most.",
        },
    }
    stage_item = propose(api, sales, [rule])[0]["id"]

    with api.app.state.store.read() as c:
        native = c.execute("SELECT native_id FROM improve_items WHERE id=?", (rule_item,)).fetchone()[0]
        # The rule suggestion is written natively when proposed, so Rules shows it as well.
        assert c.execute("SELECT status FROM org_rules WHERE id=?", (native,)).fetchone()[0] == "suggested"
    graph = get(api, "improve")
    assert graph["pending"] == 6
    nodes = {f"{n['kind']}:{n['id']}": n for n in graph["nodes"]}
    assert nodes["bot:ops"]["pending"] == 1 and nodes["pipeline:sales"]["pending"] == 1
    assert nodes["bot:ops"]["parents"] == ["stage:sales-qualify"] and nodes["bot:finance"]["parents"] == ["group:bots"]

    decide(api, made[0]["id"], "accept", token="cara-test", expected=403)
    for item in (*(m["id"] for m in made), stage_item):
        assert decide(api, item, "accept")["item"]["status"] == "applied"
    with api.app.state.store.read() as c:
        assert c.execute("SELECT status FROM org_rules WHERE id=?", (native,)).fetchone()[0] == "active"
        assert c.execute("SELECT body FROM docs WHERE id=?", (doc,)).fetchone()[0] == "New words."
        ops_task = c.execute("SELECT owner_id FROM tasks WHERE title='Hire a closer'").fetchone()[0]
        assert ops_task == "bot:botops"
    assert get(api, "improve")["pending"] == 0

    # Undo writes the inverse while the target is as Accept left it...
    assert decide(api, made[1]["id"], "undo")["item"]["status"] == "undone"
    with api.app.state.store.read() as c:
        assert c.execute("SELECT body FROM docs WHERE id=?", (doc,)).fetchone()[0] == "Old words."
    for item in (made[0]["id"], made[3]["id"], made[4]["id"], stage_item):
        assert decide(api, item, "undo")["item"]["status"] == "undone"
    with api.app.state.store.read() as c:
        assert c.execute("SELECT status FROM org_rules WHERE id=?", (native,)).fetchone()[0] == "retired"
    # ...and answers 409 once someone changed it since.
    with api.app.state.store.transaction() as c:
        added = c.execute("SELECT native_id FROM improve_items WHERE id=?", (made[2]["id"],)).fetchone()[0]
        c.execute("UPDATE docs SET version=version+1 WHERE id=?", (added,))
    decide(api, made[2]["id"], "undo", expected=409)

    # A dismissed change never comes back, however it is cased.
    post(api, "improve", {"task_id": company, "items": [rule]}, token=LOOP, expected=422)  # five a task at most
    fresh = propose(api, sales, [{**rule, "title": "Shorter snoozes"}])[0]["id"]
    decide(api, fresh, "dismiss", token="ben-test")
    decide(api, fresh, "accept", expected=409)
    with api.app.state.store.transaction() as c:
        c.execute("DELETE FROM improve_items WHERE task_id=? AND status<>'dismissed'", (sales,))
    assert propose(api, sales, [{**rule, "title": "shorter  SNOOZES!"}])[0]["status"] == "skipped"


def test_the_pre_pass_proposes_retiring_a_rule_nothing_used(api):
    setup(api)
    old = H.shift(H.now(), days=-(improve.UNUSED_DAYS + 5))
    with api.app.state.store.transaction() as c:
        for rid, text in (("r-idle", "Never used"), ("r-busy", "Checked daily")):
            c.execute(
                "INSERT INTO org_rules(id, kind, text, who, with_scope, where_terms, if_broken, status, suggested_by, "
                "version, created_at, updated_at) VALUES(?, 'internal', ?, '{\"everyone\":true}', '{}', '[]', 'warn', "
                "'active', 'human:ana', 1, ?, ?)",
                (rid, text, old, old),
            )
        H.event(c, H.TICO_ACTOR, "judge.call", "rule-check@3", {"rules": ["r-busy"]})
    run_step(api)
    run_step(api)  # the second day proposes nothing twice
    with api.app.state.store.read() as c:
        rows = c.execute("SELECT native_id, op FROM improve_items WHERE object='org_rule'").fetchall()
    assert [tuple(r) for r in rows] == [("r-idle", "retire")]
    item = get(api, "improve")["items"][0]
    assert item["diff"] == {"before": "Never used", "after": None}
    decide(api, item["id"], "accept")
    with api.app.state.store.read() as c:
        assert c.execute("SELECT status FROM org_rules WHERE id='r-idle'").fetchone()[0] == "retired"
    decide(api, item["id"], "undo")
    with api.app.state.store.read() as c:
        assert c.execute("SELECT status FROM org_rules WHERE id='r-idle'").fetchone()[0] == "active"
