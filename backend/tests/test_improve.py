"""Improve (backend/improve.py): the cutover migration, the old memory report kept as a no-op, the digest's privacy
boundary, and an item's whole life: the daily step files the Loop Agent's task, the agent proposes, the chart shows it,
a person accepts each kind of object, undoes it (409 once the target moved on) and dismisses it for good.

The org (backend/tests/helpers/org_rules.py): Ana owns the company, Ben is an admin, Cara a plain member, Ops a bot."""

import importlib

from backend import improve
from backend.maintenance_steps import improve as step
from backend.stage_rules_api import ON_A_STAGE
from backend.store import H
from backend.tests.helpers import engine as X
from backend.tests.helpers.api import get, post, restrict, runner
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
    """Dismiss and undo through the route; accept as approving a brief does it (improve.ok_given), as the token's
    person: the route itself refuses an accept."""
    if do != "accept":
        return post(api, f"improve/items/{item_id}", {"do": do}, token=token, expected=expected)
    state = api.app.state
    who = state.auth.settings.test_identities[token]
    try:
        with state.store.transaction() as c:
            sa = state.improve_services.settings_admin
            out = improve.decide(c, state.auth, who, sa, state.docs, item_id, improve.Decide(do="accept"))
    except improve.Problem as exc:
        assert exc.status == expected, exc.detail
        return None
    assert expected == 200
    return out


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
            "stages": ["sales-qualify"],
            "event": "bot_snoozes",
            "cond": {"snooze_hours_over": 48},
            "then": "block",
            "reason": "Two days at most.",
        },
    }
    stage_item = propose(api, sales, [rule])[0]["id"]

    with api.app.state.store.read() as c:
        # A rule waits in the pool only: nothing is on Rules until it is accepted.
        assert c.execute("SELECT native_id FROM improve_items WHERE id=?", (rule_item,)).fetchone()[0] is None
        assert c.execute("SELECT COUNT(*) FROM org_rules WHERE text LIKE 'Cite the source%'").fetchone()[0] == 0
        assert c.execute("SELECT COUNT(*) FROM stage_rules WHERE name='No long snoozes'").fetchone()[0] == 0
    graph = get(api, "improve")
    assert graph["pending"] == 6
    nodes = {f"{n['kind']}:{n['id']}": n for n in graph["nodes"]}
    assert nodes["bot:ops"]["pending"] == 1 and nodes["stage:sales-qualify"]["pending"] == 1
    assert nodes["bot:ops"]["parents"] == ["stage:sales-qualify"] and nodes["bot:finance"]["parents"] == ["group:bots"]

    decide(api, made[0]["id"], "accept", token="cara-test", expected=403)
    for item in (*(m["id"] for m in made), stage_item):
        assert decide(api, item, "accept")["item"]["status"] == "applied"
    with api.app.state.store.read() as c:
        native = c.execute("SELECT native_id FROM improve_items WHERE id=?", (rule_item,)).fetchone()[0]
        assert c.execute("SELECT status FROM org_rules WHERE id=?", (native,)).fetchone()[0] == "active"
        assert c.execute("SELECT status FROM stage_rules WHERE name='No long snoozes'").fetchone()[0] == "active"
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


def test_a_rule_retired_moved_or_used_after_the_pre_pass_read_it_is_not_proposed(api):
    """The pre-pass reads the unused rules before its write: a rule retired, moved to a private pipeline or used in
    between is left out of the write, so no shared proposal shows a private pipeline's rule."""
    setup(api)
    old, store = H.shift(H.now(), days=-(improve.UNUSED_DAYS + 5)), api.app.state.store
    with store.transaction() as c:
        for rid in ("r-idle", "r-gone", "r-used"):
            c.execute(
                "INSERT INTO org_rules(id, kind, text, who, with_scope, where_terms, if_broken, status, suggested_by, "
                "version, created_at, updated_at) VALUES(?, 'internal', 'Never used', '{\"everyone\":true}', '{}', "
                "'[]', 'warn', 'active', 'human:ana', 1, ?, ?)",
                (rid, old, old),
            )
        stage_rule(c, "sr-moved", created_at=old)
        stage_rule(c, "sr-fired", created_at=old)
    read_at = H.now()
    with store.read() as c:
        unused = improve.unused_rules(c, H.now())
    assert {r["id"] for r in unused} >= {"r-idle", "r-gone", "r-used", "sr-moved", "sr-fired"}
    with store.transaction() as c:
        c.execute("UPDATE org_rules SET status='retired' WHERE id='r-gone'")
        c.execute("UPDATE stage_rules SET pipeline_id='hr', revision=revision+1 WHERE id='sr-moved'")
        H.event(c, H.TICO_ACTOR, "judge.call", "rule-check@3", {"rules": ["r-used"]})
        H.event(c, H.TICO_ACTOR, "stage_rule.fired", "t1", {"rule": "sr-fired"})
    with store.transaction() as c:
        assert improve.retire_unused(c, H.now(), unused, read_at) == 1
        rows = c.execute("SELECT native_id FROM improve_items").fetchall()
    assert [r[0] for r in rows] == ["r-idle"]


def run_at(api, window_start):
    store = api.app.state.store
    ctx = {"store": store, "auth": api.app.state.auth, "now": H.now(), "window_start": window_start, "cap": 0}
    with store.read() as c:
        return step.run(c, ctx)


def consider(title, refs=()):
    return {
        "object": "consider",
        "op": "add",
        "title": title,
        "source_refs": [f"task:{r}" for r in refs],
        "change": {"kind": "add_bot", "detail": "More hands."},
    }


def stage_rule(c, rule_id, pipeline="sales", target="", created_at=None):
    """A stage rule in force, by a person, as the Rules page saves one (builtin '', the native sentinel)."""
    made = H.now()
    c.execute(
        "INSERT INTO stage_rules(id, name, pipeline_id, event, then_do, cond, created_by, created_at, updated_at, "
        "target_id, on_kind) VALUES(?, ?, ?, 'bot_snoozes', 'block', '{\"snooze_hours_over\": 48}', 'human:ana', ?, ?, "
        "?, ?)",
        (rule_id, f"Rule {rule_id}", pipeline, created_at or made, made, target, "task" if target else "pipeline"),
    )


def test_restricted_bots_letters_and_meetings_stay_out_and_a_source_is_read_by_the_task_check(api):
    """S1, S3: a restricted bot's task, a letter's and a saved meeting's never reach the digest or a proposal's refs;
    a stored source is shown only to a viewer the task route itself would show it to."""
    setup(api)
    shared = task(api, "Shared follow-up", pipeline="sales")
    with api.app.state.store.transaction() as c:
        payroll = H.task_create(c, "human:ana", "Payroll run", "", "bot:finance", lint=False)["id"]
        restrict(c, "finance", people=["ana"])
    letter = task(api, "Letter from the tax office", pipeline="sales")
    meeting = task(api, "Follow up the board meeting", pipeline="sales")
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO mail_items(id, provider, external_id, received_at, task_id, created_at, updated_at) "
            "VALUES('m1', 'test', 'x1', ?, ?, ?, ?)",
            (H.now(), letter, H.now(), H.now()),
        )
        c.execute(
            "INSERT INTO meetings(id, title, owner, metadata, created_at, updated_at) "
            "VALUES('mt1', 'Board', 'human:ana', '{}', ?, ?)",
            (H.now(), H.now()),
        )
        c.execute(
            "INSERT INTO meeting_task_links(id, meeting_id, task_id, kind, created_by, created_at) "
            "VALUES('l1', 'mt1', ?, 'linked', 'human:ana', ?)",
            (meeting, H.now()),
        )
    since = H.shift(H.now(), days=-1)
    with api.app.state.store.read() as c:
        text = improve.digest(c, "pipeline", "sales", since) + improve.digest(c, "company", "", since)
    assert shared in text
    for kept_out in (payroll, letter, meeting):
        assert kept_out not in text
    run_step(api)
    out = propose(
        api, scope_task(api, "pipeline", "sales"), [consider("More hands", (shared, payroll, letter, meeting))]
    )
    assert out[0]["status"] == "proposed"
    assert [s["ref"] for s in get(api, "improve")["items"][0]["sources"]] == [f"task:{shared}"]

    # The shared task's bot is restricted later: Cara may not Read it, so the task route refuses her, and so does this.
    with api.app.state.store.transaction() as c:
        restrict(c, "ops", see={"everyone": True}, read={"people": ["ana"]}, write={"people": ["ana"]})
    hidden = get(api, "improve", token="cara-test")["items"][0]["sources"][0]
    assert hidden["hidden"] and hidden["title"] is None and hidden["excerpt"] is None
    assert get(api, "improve")["items"][0]["sources"][0]["title"] == "Shared follow-up"


def test_a_bot_the_viewer_may_not_see_is_no_node_and_its_items_are_left_out(api):
    """S4: the chart lists only bots the viewer may See; an item on a bot they may not Read (a setting's value) is
    not in their graph or their count."""
    setup(api)
    task(api, "Company follow-up")
    run_step(api)
    out = propose(
        api,
        scope_task(api, "company"),
        [
            {
                "object": "setting",
                "op": "update",
                "title": "Let Finance run two",
                "target": "finance",
                "change": {"field": "turns_at_once", "value": 2},
            }
        ],
    )
    assert out[0]["status"] == "proposed"
    with api.app.state.store.transaction() as c:
        restrict(c, "finance", people=["ana"])
    mine = get(api, "improve")
    theirs = get(api, "improve", token="cara-test")
    assert "bot:finance" in {f"{n['kind']}:{n['id']}" for n in mine["nodes"]} and mine["pending"] == 1
    assert "finance" not in {n["id"] for n in theirs["nodes"]} and theirs["items"] == [] and theirs["pending"] == 0
    assert get(api, "improve/count")["pending"] == 1 and get(api, "improve/count", token="cara-test")["pending"] == 0


def test_a_tasks_own_monitor_is_out_of_the_digest_the_scan_and_proposals(api):
    """S2: a Monitor on one task (target_id) is read only by whoever reads that task: Improve never names it."""
    setup(api)
    private = task(api, "Secret deal", pipeline="sales", private=True)
    task(api, "Deal stuck", pipeline="sales")
    old = H.shift(H.now(), days=-(improve.UNUSED_DAYS + 5))
    with api.app.state.store.transaction() as c:
        stage_rule(c, "mon-private", target=private, created_at=old)
    with api.app.state.store.read() as c:
        assert "mon-private" not in improve.digest(c, "pipeline", "sales", H.shift(H.now(), days=-1))
        assert "mon-private" not in {r["id"] for r in improve.unused_rules(c, H.now())}
    run_step(api)
    out = propose(
        api,
        scope_task(api, "pipeline", "sales"),
        [
            {
                "object": "stage_rule",
                "op": "update",
                "title": "Loosen it",
                "target": "mon-private",
                "change": {"reason": "Looser"},
            }
        ],
    )
    assert out[0]["status"] == "refused"


def test_the_scan_finds_a_native_stage_rule_and_spares_a_monitor_that_acted(api):
    """S8: rules the Rules page saves carry builtin '' and are scanned; a `monitor.acted` event counts as use."""
    setup(api)
    old = H.shift(H.now(), days=-(improve.UNUSED_DAYS + 5))
    with api.app.state.store.transaction() as c:
        stage_rule(c, "sr-idle", created_at=old)
        stage_rule(c, "sr-acting", created_at=old)
        H.event(c, H.TICO_ACTOR, "monitor.acted", "t1", {"monitor": "sr-acting", "outcome": "queued"})
    with api.app.state.store.read() as c:
        found = {r["id"] for r in improve.unused_rules(c, H.now())}
    assert "sr-idle" in found and "sr-acting" not in found


def test_a_stage_rule_update_cannot_retire_and_names_only_its_pipelines_stages(api):
    """S7: the retirement marker belongs to retire items; a stage outside the pipeline, or none on a new rule, is
    refused as natively."""
    setup(api)
    task(api, "Deal stuck", pipeline="sales")
    with api.app.state.store.transaction() as c:
        stage_rule(c, "sr-live")
        c.execute("UPDATE stage_rules SET stages='[\"sales-qualify\"]' WHERE id='sr-live'")
    run_step(api)
    sales = scope_task(api, "pipeline", "sales")
    out = propose(
        api,
        sales,
        [
            {
                "object": "stage_rule",
                "op": "update",
                "title": "Quietly retire",
                "target": "sr-live",
                "change": {"then_params": {"retire": True}},
            },
            {
                "object": "stage_rule",
                "op": "update",
                "title": "Move it",
                "target": "sr-live",
                "change": {"stages": ["hr-review"]},
            },
            {
                "object": "stage_rule",
                "op": "update",
                "title": "Off its stage",
                "target": "sr-live",
                "change": {"stages": []},
            },
            {
                "object": "stage_rule",
                "op": "add",
                "title": "All of Sales",
                "change": {
                    "name": "Everywhere",
                    "event": "bot_snoozes",
                    "cond": {"snooze_hours_over": 48},
                    "then": "block",
                    "reason": "Two days at most.",
                },
            },
        ],
    )
    # A new rule names its stages, as on the native route.
    assert [o["status"] for o in out] == ["refused", "refused", "refused", "refused"]
    assert out[2]["reason"] == out[3]["reason"] == ON_A_STAGE
    with api.app.state.store.read() as c:
        assert c.execute("SELECT COUNT(*) FROM stage_rules WHERE suggests='sr-live'").fetchone()[0] == 0


def test_only_a_person_as_themselves_decides(api):
    """S5: the Assistant acting for the owner is refused in the handler, and the route is person-only by policy."""
    from backend import route_policy
    from backend.auth import Identity

    setup(api)
    task(api, "Company follow-up")
    run_step(api)
    item = propose(api, scope_task(api, "company"), [consider("Hire a closer")])[0]["id"]
    path = f"/api/v2/improve/items/{item}"
    # An external agent's token is not the person themselves, and accept is never the route's: only a brief's OK.
    api.app.state.auth.settings.test_identities["ana-agent"] = Identity(
        "human:ana", "owner", "ana@acme.example", agent_token=True
    )
    decide(api, item, "dismiss", token="ana-agent", expected=403)
    post(api, f"improve/items/{item}", {"do": "accept"}, expected=409)
    assert route_policy.assistant_verdict("POST", path, {}) == "person"
    assert route_policy.agent_ops_person_only("POST", path)
    assert route_policy.support_allowed("full", "POST", path)[0] is False
    assistant = Identity("human:ana", "owner", "ana@acme.example", via="assistant", task_actor="bot:assistant")
    store, auth, docs = api.app.state.store, api.app.state.auth, api.app.state.docs
    sa = api.app.state.improve_services.settings_admin
    with store.transaction() as c:
        try:
            improve.decide(c, auth, assistant, sa, docs, item, improve.Decide(do="accept"))
        except improve.Problem as exc:
            assert exc.status == 403
        else:
            raise AssertionError("the Assistant decided an Improve item")
    assert get(api, "improve")["pending"] == 1


def test_undo_of_a_consider_refuses_once_its_task_changed(api):
    """S6: Accept keeps the Agent Ops task's version; Undo closes it only at that version."""
    setup(api)
    task(api, "Company follow-up")
    run_step(api)
    item = propose(api, scope_task(api, "company"), [consider("Hire a closer")])[0]["id"]
    decide(api, item, "accept")
    with api.app.state.store.transaction() as c:
        made = c.execute("SELECT native_id, after_version FROM improve_items WHERE id=?", (item,)).fetchone()
        assert made["after_version"] is not None
        c.execute("UPDATE tasks SET version=version+1 WHERE id=?", (made["native_id"],))  # someone changed it
    decide(api, item, "undo", expected=409)
    with api.app.state.store.read() as c:
        assert H.task(c, made["native_id"])["status"] == "open"


def test_a_rule_suggestion_decided_on_rules_settles_its_item(api):
    """S10: a rule suggestion written on Rules when it was proposed, before the pool, still settles its Improve item
    when it is accepted or skipped on the Rules pages; Undo then says so."""
    setup(api)
    task(api, "Company follow-up")
    task(api, "Deal stuck", pipeline="sales")
    run_step(api)
    org_item = propose(
        api,
        scope_task(api, "company"),
        [{"object": "org_rule", "op": "add", "title": "Cite", "change": {"text": "Cite every number."}}],
    )[0]["id"]
    stage_item = propose(
        api,
        scope_task(api, "pipeline", "sales"),
        [
            {
                "object": "stage_rule",
                "op": "add",
                "title": "No long snoozes",
                "change": {
                    "name": "No long snoozes",
                    "stages": ["sales-qualify"],
                    "event": "bot_snoozes",
                    "cond": {"snooze_hours_over": 48},
                    "then": "block",
                    "reason": "Two days at most.",
                },
            }
        ],
    )[0]["id"]
    from backend import stage_rules

    with api.app.state.store.transaction() as c:
        rule_id, now = "r-legacy", H.now()
        c.execute(
            "INSERT INTO org_rules(id, kind, text, who, with_scope, where_terms, if_broken, status, suggested_by, "
            "version, created_at, updated_at) VALUES(?, 'internal', 'Cite every number.', '{\"everyone\":true}', "
            "'{}', '[]', 'warn', 'suggested', 'bot:loop-agent', 1, ?, ?)",
            (rule_id, now, now),
        )
        change = improve._get(c, stage_item)["change"]
        stage_id = stage_rules.add(c, "bot:loop-agent", improve._stage_fields(change) | {"pipeline_id": "sales"})["id"]
        for item, native in ((org_item, rule_id), (stage_item, stage_id)):
            c.execute("UPDATE improve_items SET native_id=? WHERE id=?", (native, item))
        version = 1
    post(api, f"rules/{rule_id}/accept", {"version": version, "who": {"everyone": True}})
    post(api, f"stage-rules/{stage_id}/skip", {})
    with api.app.state.store.read() as c:
        statuses = dict(c.execute("SELECT id, status FROM improve_items").fetchall())
    assert statuses[org_item] == "applied" and statuses[stage_item] == "dismissed"
    assert get(api, "improve")["pending"] == 0
    decide(api, org_item, "accept", expected=409)
    decide(api, org_item, "undo", expected=409)


def test_a_scope_skipped_while_its_task_is_open_keeps_its_window(api):
    """S11: the next task of a scope reads from where its last task's reading ended, not from the step's window."""
    setup(api)
    task(api, "First deal", pipeline="sales")
    run_at(api, H.shift(H.now(), days=-1))
    first = scope_task(api, "pipeline", "sales")
    later = task(api, "Second deal", pipeline="sales")
    assert run_at(api, H.shift(H.now(), minutes=-1))["woke"] == 0  # the first task is still open
    with api.app.state.store.transaction() as c:
        H.task_close(c, "bot:loop-agent", first, "Proposed nothing", H.task(c, first)["version"])
        known = improve.filed(c)
        for info in known.values():
            info["day"] = "2000-01-01"  # a later day
        c.execute("UPDATE registry_metadata SET value=? WHERE key=?", (improve._json(known), improve.FILED_KEY))
    run_at(api, H.shift(H.now(), minutes=1))  # a window that starts after the second deal's change
    second = scope_task(api, "pipeline", "sales")
    assert second != first
    from backend import task_wakes

    with api.app.state.store.read() as c:
        assert later in (task_wakes.instructions(c, second) or "")


def test_the_count_is_small_and_a_long_doc_diff_is_cut(api):
    """S12: the side rail reads only a count; a doc's diff is cut at DIFF_CHARS on both sides."""
    setup(api)
    task(api, "Company follow-up")
    long = "x" * (improve.DIFF_CHARS * 3)
    with api.app.state.store.transaction() as c:
        doc = api.app.state.docs.insert(c, "human:ana", "Handbook", long)["id"]
    run_step(api)
    propose(
        api,
        scope_task(api, "company"),
        [{"object": "doc", "op": "update", "title": "Shorter", "target": doc, "change": {"body": long + "y"}}],
    )
    assert get(api, "improve/count") == {"pending": 1}
    diff = get(api, "improve")["items"][0]["diff"]
    assert len(diff["before"]) < improve.DIFF_CHARS + 40 and len(diff["after"]) < improve.DIFF_CHARS + 40


def test_only_whoever_may_accept_undoes_a_doc_add_retire_or_consider(api):
    """N1: Undo checks the same rights as Accept before it reads the target: a plain member gets 403."""
    setup(api)
    task(api, "Company follow-up")
    with api.app.state.store.transaction() as c:
        doc = api.app.state.docs.insert(c, "human:ana", "Old guide", "Outdated.")["id"]
    run_step(api)
    made = propose(
        api,
        scope_task(api, "company"),
        [
            {"object": "doc", "op": "add", "title": "Write a guide", "change": {"title": "Guide", "body": "How."}},
            {"object": "doc", "op": "retire", "title": "Archive the old guide", "target": doc},
            consider("Hire a closer"),
        ],
    )
    for item in made:
        decide(api, item["id"], "accept")
    for item in made:
        decide(api, item["id"], "undo", token="cara-test", expected=403)
    with api.app.state.store.read() as c:
        assert c.execute("SELECT archived FROM docs WHERE id=?", (doc,)).fetchone()[0] == 1
        assert {r[0] for r in c.execute("SELECT status FROM improve_items")} == {"applied"}


def test_improves_own_decision_on_a_rule_writes_one_event(api):
    """N2: Accept or Dismiss through Improve settles the item once: settle_native leaves the item being decided."""
    setup(api)
    task(api, "Company follow-up")
    run_step(api)
    company = scope_task(api, "company")
    accepted, dismissed = (
        i["id"]
        for i in propose(
            api,
            company,
            [
                {"object": "org_rule", "op": "add", "title": "Cite", "change": {"text": "Cite every number."}},
                {"object": "org_rule", "op": "add", "title": "Sign", "change": {"text": "Sign every letter."}},
            ],
        )
    )
    decide(api, accepted, "accept")
    decide(api, dismissed, "dismiss")
    with api.app.state.store.read() as c:
        events = c.execute(
            "SELECT target, action FROM events WHERE action IN ('improve.accepted','improve.dismissed') ORDER BY id"
        ).fetchall()
        undo = c.execute("SELECT undo FROM improve_items WHERE id=?", (accepted,)).fetchone()[0]
    assert sorted(tuple(e) for e in events) == sorted(
        [(accepted, "improve.accepted"), (dismissed, "improve.dismissed")]
    )
    assert "native" not in undo  # Improve's own Accept keeps what its Undo needs
    assert decide(api, accepted, "undo")["item"]["status"] == "undone"
