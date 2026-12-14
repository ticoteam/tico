"""Reads a custom frontend builds on (docs/custom-frontend.md): a run's steps a page at a time under the one-step read's
checks, a pipeline's visits as a feed, the task list by any linked URL, a link write that answers its task, and the
reads tagged by their bytes. Fictional people only: ana (owner), cara (human)."""

import json
from urllib.parse import quote

from backend import events as E
from backend import org_rule_check
from backend.tests.helpers.api import get, headers, post, restrict, setup_attempt
from backend.tests.helpers.openapi_v2 import conforms
from backend.tests.helpers.teammate_access import NOBODY, acme, set_access  # noqa: F401

MARKER = "TOOL-OUTPUT-MARKER-51c2"


def write(api, r, aid, *steps):
    post(
        api,
        f"attempts/{aid}/events",
        {"events": [{"seq": seq, "kind": kind, "payload": payload} for seq, kind, payload in steps]},
        token=r["token"],
    )


def started_run(api):
    r, msg, attempt = setup_attempt(api)
    post(api, f"attempts/{attempt['id']}/started", {"thread_id": "t1"}, token=r["token"])
    return r, msg, attempt["id"]


def steps(api, aid, query="", token="ana-test", expected=200):
    got = api.get(f"/api/v2/runs/{aid}/steps?{query}", headers=headers(token))
    assert got.status_code == expected, got.text
    return got.json()


def walk(api, aid, query):
    """Every page of a run's steps, following next_after: the pages, and the seqs in the order they came."""
    pages, after = [], 0
    while True:
        page = steps(api, aid, f"{query}&after={after}")
        pages.append(page)
        if page["next_after"] is None:
            return pages, [s["seq"] for p in pages for s in p["steps"]]
        assert page["next_after"] > after
        after = page["next_after"]


def schema_check(api, operation, value):
    document = api.get("/api/v2/openapi.json", headers=headers()).json()
    by_id = {op["operationId"]: op for ops in document["paths"].values() for op in ops.values()}
    schema = by_id[operation]["responses"]["200"]["content"]["application/json"]["schema"]
    assert conforms(value, schema, document) is None, conforms(value, schema, document)


def test_a_runs_steps_page_is_compact_by_default_and_never_carries_tool_output(api):
    r, msg, aid = started_run(api)
    write(
        api,
        r,
        aid,
        (1, "delta", {"text": "Looking", "delta_kind": "text"}),
        (2, "tool", {"name": "bash", "output": MARKER * 6000}),
        (3, "tool", {"name": "bash", "output": MARKER}),
    )
    post(api, f"attempts/{aid}/complete", {"outcome": "completed", "text": "Done", "last_seq": 3}, token=r["token"])
    page = steps(api, aid)
    schema_check(api, "listRunSteps", page)
    assert (page["run_id"], page["bot"], page["conversation_id"]) == (aid, "ops", msg["conversation_id"])
    assert page["final_text"] == "Done" and page["finished_at"] and page["next_after"] is None
    first, big, small = page["steps"]
    assert first["seq"] == 1 and first["payload"]["text"] == "Looking"  # the reply's own words come whole
    assert big["compact"] and big["bytes"] > 6000 * len(MARKER) and small["compact"]
    assert MARKER not in json.dumps(page)
    # Asked whole, a small step comes whole; one over the step cap stays a signal, read by its own drill-down.
    full = steps(api, aid, "output=full")
    by_seq = {s["seq"]: s for s in full["steps"]}
    assert by_seq[3]["payload"]["output"] == MARKER and by_seq[2]["compact"] and "payload" not in by_seq[2]
    assert api.get(f"/api/v2/runs/{aid}/steps/2", headers=headers()).json()["output"]["payload"]["output"]


def test_a_runs_steps_page_stops_at_its_limit_or_its_bytes_and_resumes_without_a_gap(api):
    r, _, aid = started_run(api)
    # Twelve steps of about 60 KB: whole, five fill a 256 KB page.
    write(api, r, aid, *[(n, "tool", {"output": str(n % 10) * 60_000}) for n in range(1, 13)])
    pages, seqs = walk(api, aid, "output=full&limit=200")
    assert seqs == list(range(1, 13)) and len(pages) > 2
    assert all(len(json.dumps(p)) <= E.RUN_STEPS_BYTES + 4096 for p in pages)
    pages, seqs = walk(api, aid, "limit=5")
    assert seqs == list(range(1, 13)) and [len(p["steps"]) for p in pages] == [5, 5, 2]


def test_a_runs_steps_are_read_only_by_whom_the_one_step_read_serves(api):
    r, _, aid = started_run(api)
    write(api, r, aid, (1, "tool", {"output": "ok"}))
    steps(api, aid, token="cara-test", expected=404)  # cara may not read ana's room with ops
    steps(api, aid, token=r["token"], expected=403)  # a bot's run token is not a person's page
    steps(api, "no-such-run", expected=404)
    for query, code in (("after=-1", "after"), ("limit=0", "limit"), ("limit=201", "limit"), ("output=all", "output")):
        assert steps(api, aid, query, expected=422)["error"]["code"] == code


def test_a_reply_under_an_org_rules_check_leaves_its_words_and_final_text_out(api, monkeypatch):
    r, _, aid = started_run(api)
    write(api, r, aid, (1, "delta", {"text": "Secret draft", "delta_kind": "text"}), (2, "tool", {"output": "ok"}))
    monkeypatch.setattr(org_rule_check, "watched", lambda c, bot: True)
    for output in ("compact", "full"):
        page = steps(api, aid, f"output={output}")
        assert [s["seq"] for s in page["steps"]] == [2] and "Secret draft" not in json.dumps(page)
    monkeypatch.undo()
    post(api, f"attempts/{aid}/complete", {"outcome": "completed", "text": "Held", "last_seq": 2}, token=r["token"])
    assert steps(api, aid)["final_text"] == "Held"
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE attempts SET result=? WHERE id=?", (json.dumps({"held_reply": True}), aid))
    page = steps(api, aid)
    assert page["final_text"] is None and [s["seq"] for s in page["steps"]] == [2]


def product(api):
    stage = {"owner": "assignee", "requirements": [{"kind": "owner_done"}]}
    record = {
        "name": "Product",
        "goal": "Specs that ship",
        "stages": [{"id": "spec", "name": "Spec", **stage}, {"id": "build", "name": "Build", **stage}],
    }
    post(api, "pipelines/product", record)


def task(api, title, private=False):
    body = {"title": title, "body": "As discussed.", "owner": "ana", "pipeline": "product", "private": private}
    return post(api, "tasks", body)


def visits(api, query="", token="ana-test", expected=200):
    got = api.get(f"/api/v2/pipelines/product/visits?{query}", headers=headers(token))
    assert got.status_code == expected, got.text
    return got.json()


def test_a_pipelines_visits_page_oldest_first_and_tail_from_the_cursor(api):
    product(api)
    one, two = task(api, "Saved carts"), task(api, "Guest checkout")
    post(api, f"tasks/{one['id']}/move", {"to": "build", "why": "The spec is in the PR"})
    whole = visits(api)
    schema_check(api, "listPipelineVisits", whole)
    rows = whole["visits"]
    assert [(v["task_id"], v["stage_id"]) for v in rows] == [
        (one["id"], "spec"),
        (two["id"], "spec"),
        (one["id"], "build"),
    ]
    assert rows[0]["how"] == rows[2]["entered_how"] == "pushed_past" and rows[2]["left_at"] is None
    assert rows[0]["number"] == one["number"] and whole["next_after"] is None
    assert [(v["entered_at"], v["id"]) for v in rows] == sorted((v["entered_at"], v["id"]) for v in rows)
    # One at a time, the same visits; then only what came since the last cursor.
    seen, after = [], None
    while True:
        page = visits(api, "limit=1" + (f"&after={after}" if after else ""))
        seen += page["visits"]
        if page["next_after"] is None:
            break
        after = page["next_after"]
    assert seen == rows
    post(api, f"tasks/{two['id']}/move", {"to": "build", "why": "Spec agreed"})
    later = visits(api, f"after={whole['cursor']}")
    assert [(v["task_id"], v["stage_id"]) for v in later["visits"]] == [(two["id"], "build")]
    assert visits(api, f"after={later['cursor']}") == {"visits": [], "next_after": None, "cursor": later["cursor"]}
    assert len(visits(api, "since=" + quote(rows[2]["entered_at"]))["visits"]) == 2


def test_a_pipelines_visits_leave_out_the_tasks_a_reader_may_not_read(api):
    product(api)
    hidden = task(api, "Quiet pricing", private=True)
    shown = task(api, "Saved carts")
    assert api.get(f"/api/v2/tasks/{hidden['id']}", headers=headers("cara-test")).status_code == 404
    assert {v["task_id"] for v in visits(api)["visits"]} == {hidden["id"], shown["id"]}
    assert [v["task_id"] for v in visits(api, token="cara-test")["visits"]] == [shown["id"]]


def test_a_pipelines_visits_refuse_what_they_do_not_take(api):
    product(api)
    for query, code in (
        ("after=not-a-cursor", "after"),
        ("after=WyJhIl0", "after"),  # ["a"]: one part, not two
        ("limit=0", "limit"),
        ("limit=501", "limit"),
        ("since=yesterday", "since"),
    ):
        assert visits(api, query, expected=422)["error"]["code"] == code
    assert api.get("/api/v2/pipelines/nope/visits", headers=headers()).status_code == 404


def pipeline_events(api, query="", token="ana-test", expected=200, pipeline="product"):
    got = api.get(f"/api/v2/pipelines/{pipeline}/events?{query}", headers=headers(token))
    assert got.status_code == expected, got.text
    return got.json()


def test_a_pipelines_events_page_filter_tail_and_omit_non_move_text(api, monkeypatch):
    from backend import task_floor_routes as TFR
    from backend.store import H

    product(api)
    one, two = task(api, "Saved carts"), task(api, "Guest checkout")
    post(api, f"tasks/{one['id']}/move", {"to": "build", "why": "The spec is in the PR"})
    post(api, f"tasks/{one['id']}/links", {"url": "https://github.com/acme/app/pull/42", "title": "PR 42"})
    # Hidden-entity kinds (entity_id, goal_id) are omitted even as metadata.
    with api.app.state.store.transaction() as c:
        H._task_event(c, one["id"], "human:ana", "entity_id", None, "secret-entity", "")
        H._task_event(c, one["id"], "human:ana", "goal_id", None, "secret-goal", "")
    whole = pipeline_events(api)
    schema_check(api, "listPipelineEvents", whole)
    rows = whole["events"]
    assert rows and whole["next_after"] is None
    assert [(e["at"], e["id"]) for e in rows] == sorted((e["at"], e["id"]) for e in rows)
    assert not any(e["kind"] in ("entity_id", "goal_id") for e in rows)
    moves = [e for e in rows if e["kind"] == "move"]
    assert any(
        e["task_id"] == one["id"] and e["old"] == "spec" and e["new"] == "build" and e["actor_id"] == "human:ana"
        for e in moves
    )
    non_moves = [e for e in rows if e["kind"] != "move"]
    assert non_moves, "expected at least one non-move event (e.g. link/create)"
    assert all(e["old"] is None and e["new"] is None for e in non_moves)
    # Filtering by kind=move, stage=build, and tasks works generically for any pipeline/stage.
    only_moves = pipeline_events(api, "kind=move")["events"]
    assert only_moves == moves
    entered_build = pipeline_events(api, "stage=build")["events"]
    assert [(e["task_id"], e["new"]) for e in entered_build] == [(one["id"], "build")]
    one_only = pipeline_events(api, f"tasks={one['id']}")["events"]
    assert one_only and all(e["task_id"] == one["id"] for e in one_only)
    # Combining stage with a non-move kind never probes `new` on non-move rows.
    assert pipeline_events(api, "kind=link&stage=https://github.com/acme/app/pull/42")["events"] == []
    # Keyset paging one at a time reproduces the exact feed, and tailing after cursor gets only new events.
    seen, after = [], None
    while True:
        page = pipeline_events(api, "limit=1" + (f"&after={after}" if after else ""))
        seen += page["events"]
        if page["next_after"] is None:
            break
        after = page["next_after"]
    assert seen == rows
    # Byte-cap truncation stops early with next_after set and paging completes cleanly with no duplicates or gaps.
    monkeypatch.setattr(TFR, "EVENT_BYTES", 450)
    capped, after, pages = [], None, 0
    while True:
        page = pipeline_events(api, "limit=500" + (f"&after={after}" if after else ""))
        capped += page["events"]
        pages += 1
        if page["next_after"] is None:
            break
        after = page["next_after"]
    assert pages > 1 and capped == rows
    monkeypatch.undo()
    post(api, f"tasks/{two['id']}/move", {"to": "build", "why": "Spec agreed"})
    later = pipeline_events(api, f"after={whole['cursor']}")
    assert any(e["task_id"] == two["id"] and e["kind"] == "move" and e["new"] == "build" for e in later["events"])
    assert pipeline_events(api, f"after={later['cursor']}") == {
        "events": [],
        "next_after": None,
        "cursor": later["cursor"],
    }
    # since and until bound created_at.
    cutoff = later["events"][0]["at"]
    assert pipeline_events(api, "until=" + quote(cutoff))["events"] == rows
    assert pipeline_events(api, "since=" + quote(cutoff))["events"] == later["events"]


def test_a_pipelines_events_scope_moves_to_pipeline_stages_across_transfers(api):
    """Moves stay with the pipeline whose stages they touched even after a task transfers to another pipeline."""
    product(api)
    stage = {"owner": "assignee", "requirements": [{"kind": "owner_done"}]}
    post(
        api,
        "pipelines/ops",
        {
            "name": "Ops",
            "goal": "Run ops",
            "stages": [{"id": "triage", "name": "Triage", **stage}, {"id": "active", "name": "Active", **stage}],
        },
    )
    t = task(api, "Cross-pipeline card")
    post(api, f"tasks/{t['id']}/move", {"to": "build", "why": "In product"})
    post(api, f"tasks/{t['id']}/move", {"to_pipeline": "ops", "to": "triage", "why": "Transferred to ops"})
    post(api, f"tasks/{t['id']}/move", {"to": "active", "why": "In ops"})
    prod_pairs = [(e["old"], e["new"]) for e in pipeline_events(api, "kind=move", pipeline="product")["events"]]
    ops_pairs = [(e["old"], e["new"]) for e in pipeline_events(api, "kind=move", pipeline="ops")["events"]]
    assert ("spec", "build") in prod_pairs and ("build", "triage") in prod_pairs
    assert ("triage", "active") not in prod_pairs
    assert ("build", "triage") in ops_pairs and ("triage", "active") in ops_pairs
    assert ("spec", "build") not in ops_pairs


def test_a_pipelines_events_respect_task_privacy_and_hidden_teammates(acme):
    from backend.store import H

    api, _ = acme
    product(api)
    hidden = task(api, "Quiet pricing", private=True)
    shown = task(api, "Saved carts")
    caras = post(
        api,
        "tasks",
        {"title": "Cara owned", "body": "x", "owner": "cara", "pipeline": "product"},
    )
    # Hide bot:analyst from cara; simulate historical moves made by analyst on a public task and Cara's task.
    set_access(api, "bots/analyst", token="ana-test", see=NOBODY, read=NOBODY, write=NOBODY)
    post(api, f"tasks/{hidden['id']}/move", {"to": "build", "why": "Secret"})
    post(api, f"tasks/{shown['id']}/move", {"to": "build", "why": "Public"})
    post(api, f"tasks/{caras['id']}/move", {"to": "build", "why": "For Cara"})
    with api.app.state.store.transaction() as c:
        analyst_actor = "bot:" + str(H.resolve_bot(c, "analyst")["id"])
        c.execute(
            "UPDATE history_events SET actor_id=? WHERE kind='move' AND subject_id IN (?, ?)",
            (analyst_actor, shown["id"], caras["id"]),
        )
    ana_events = {e["task_id"]: e for e in pipeline_events(api, "stage=build")["events"]}
    assert set(ana_events) == {hidden["id"], shown["id"], caras["id"]}
    assert ana_events[shown["id"]]["actor_id"] == analyst_actor
    assert ana_events[caras["id"]]["actor_id"] == analyst_actor
    # Cara never sees private task events (even when explicitly requesting its id in tasks=).
    assert pipeline_events(api, f"tasks={hidden['id']}", token="cara-test")["events"] == []
    cara_events = {e["task_id"]: e for e in pipeline_events(api, "stage=build", token="cara-test")["events"]}
    assert set(cara_events) == {shown["id"], caras["id"]}
    # Hidden teammate actor_id is masked on non-party tasks, kept on tasks where Cara is a party (owner).
    assert cara_events[shown["id"]]["actor_id"] == ""
    assert cara_events[caras["id"]]["actor_id"] == analyst_actor


def test_a_pipelines_events_refuse_invalid_params_and_enforce_timeout(api, monkeypatch):
    from backend import task_floor_routes as TFR

    product(api)
    for query, code in (
        ("after=not-a-cursor", "after"),
        ("after=WyJhIl0", "after"),
        ("limit=0", "limit"),
        ("limit=2001", "limit"),
        ("since=yesterday", "since"),
        ("until=tomorrow", "until"),
        ("kind=,", "kind"),
        ("stage=,", "stage"),
        ("tasks=,", "tasks"),
        ("entered=true", "entered"),
        ("first_entry=true", "first_entry"),
        ("stage=other-stage&entered=true", "stage"),
        ("stage=other-stage&first_entry=true", "stage"),
        ("include=bogus", "include"),
        ("include=tasks,bogus", "include"),
        ("task_fields=title", "fields"),
        ("include=tasks&task_fields=human_id", "fields"),
        ("include=tasks&task_fields=title,bogus", "fields"),
        ("unknown_filter=1", "filter"),
    ):
        assert pipeline_events(api, query, expected=422)["error"]["code"] == code, (query, code)
    # Middleware-consumed `on_behalf_of` is allowed through (matching GET /api/v2/tasks).
    assert pipeline_events(api, "on_behalf_of=human:ana", expected=200)["events"] == []
    assert api.get("/api/v2/pipelines/nope/events", headers=headers()).status_code == 404
    # Progress-handler timeout returns 422 timeout rather than hanging a request worker.
    t = task(api, "Timeout card")
    post(api, f"tasks/{t['id']}/move", {"to": "build", "why": "Move"})
    monkeypatch.setattr(TFR, "EVENT_SECONDS", -1.0)
    monkeypatch.setattr(TFR, "EVENT_PROGRESS_STEPS", 1)
    err = pipeline_events(api, "kind=move", expected=422)
    assert err["error"]["code"] == "timeout"


def test_a_pipelines_events_entered_and_first_entry_filters_and_query_plan(api):
    stage = {"owner": "assignee", "requirements": [{"kind": "owner_done"}]}
    post(
        api,
        "pipelines/delivery",
        {
            "name": "Delivery",
            "goal": "Ship software",
            "stages": [
                {"id": "spec", "name": "Spec", **stage},
                {"id": "build", "name": "Build", **stage},
                {"id": "ship", "name": "Ship", **stage},
                {"id": "released", "name": "Released", **stage},
            ],
        },
    )
    a = post(api, "tasks", {"title": "Task A", "body": "x", "owner": "ana", "pipeline": "delivery"})
    b = post(api, "tasks", {"title": "Task B", "body": "x", "owner": "ana", "pipeline": "delivery"})
    # Task B enters released first, before cutoff; Task A enters ship, moves intra-set ship->released, bounces, re-enters.
    post(api, f"tasks/{b['id']}/move", {"to": "released", "why": "First ship B"})
    after_b_first = pipeline_events(api, "stage=ship,released", pipeline="delivery")["events"][-1]["at"]
    # Move B back out and re-enter after cutoff; move A into ship, then ship->released, then back and re-enter.
    post(api, f"tasks/{a['id']}/move", {"to": "ship", "why": "First ship A"})
    post(api, f"tasks/{a['id']}/move", {"to": "released", "why": "Intra-set A"})
    post(api, f"tasks/{a['id']}/move", {"to": "build", "why": "Reopen A"})
    post(api, f"tasks/{a['id']}/move", {"to": "ship", "why": "Second ship A"})
    post(api, f"tasks/{b['id']}/move", {"to": "build", "why": "Reopen B"})
    post(api, f"tasks/{b['id']}/move", {"to": "ship", "why": "Second ship B"})

    all_ship = pipeline_events(api, "stage=ship,released", pipeline="delivery")["events"]
    assert [(e["task_id"], e["old"], e["new"]) for e in all_ship] == [
        (b["id"], "spec", "released"),
        (a["id"], "spec", "ship"),
        (a["id"], "ship", "released"),
        (a["id"], "build", "ship"),
        (b["id"], "build", "ship"),
    ]
    entered_only = pipeline_events(api, "stage=ship,released&entered=true", pipeline="delivery")["events"]
    assert [(e["task_id"], e["old"], e["new"]) for e in entered_only] == [
        (b["id"], "spec", "released"),
        (a["id"], "spec", "ship"),
        (a["id"], "build", "ship"),
        (b["id"], "build", "ship"),
    ]
    first_only = pipeline_events(api, "stage=ship,released&first_entry=true", pipeline="delivery")["events"]
    assert [(e["task_id"], e["old"], e["new"]) for e in first_only] == [
        (b["id"], "spec", "released"),
        (a["id"], "spec", "ship"),
    ]
    # Same-timestamp intra-set move with a smaller UUID must never shadow a task's real entry under first_entry=true.
    c_task = post(api, "tasks", {"title": "Task C", "body": "x", "owner": "ana", "pipeline": "delivery"})
    with api.app.state.store.transaction() as conn:
        ts = "2026-06-01T12:00:00.000000Z"
        conn.execute(
            "INSERT INTO history_events(id, subject_type, subject_id, created_at, actor_id, kind, old, new, note) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (
                "00000000-0000-0000-0000-000000000001",
                "task",
                c_task["id"],
                ts,
                "human:ana",
                "move",
                "ship",
                "released",
                "",
            ),
        )
        conn.execute(
            "INSERT INTO history_events(id, subject_type, subject_id, created_at, actor_id, kind, old, new, note) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            ("ffffffff-ffff-ffff-ffff-ffffffffffff", "task", c_task["id"], ts, "human:ana", "move", "spec", "ship", ""),
        )
    c_first = pipeline_events(api, f"stage=ship,released&first_entry=true&tasks={c_task['id']}", pipeline="delivery")[
        "events"
    ]
    assert [(e["id"], e["old"], e["new"]) for e in c_first] == [
        ("ffffffff-ffff-ffff-ffff-ffffffffffff", "spec", "ship"),
    ]
    # Also confirm built-in terminal stage id (`delivery-done`) is accepted by entered/first_entry.
    assert pipeline_events(api, "stage=ship,delivery-done&first_entry=true", pipeline="delivery")["events"]
    # Use a timestamp strictly after B's first entry (B's reopen timestamp) to verify B's re-entry stays excluded.
    b_reopen_at = [
        e["at"]
        for e in pipeline_events(api, f"kind=move&tasks={b['id']}", pipeline="delivery")["events"]
        if e["new"] == "build"
    ][0]
    since_reopen = pipeline_events(
        api, "stage=ship,released&first_entry=true&since=" + quote(b_reopen_at), pipeline="delivery"
    )["events"]
    assert all(e["task_id"] != b["id"] for e in since_reopen)

    # Capture the exact SQL the route runs (for both owner and non-owner visibility) and verify its query plan.
    captured: list[tuple[str, tuple]] = []
    real_rt = api.app.state.store.read_transaction

    class _RecordingConn:
        def __init__(self, inner):
            self._inner = inner

        def execute(self, sql, params=()):
            if "FROM history_events e JOIN tasks t" in sql:
                captured.append((sql, tuple(params)))
            return self._inner.execute(sql, params)

        def __getattr__(self, name):
            return getattr(self._inner, name)

    class _RecordingCtx:
        def __enter__(self):
            self._ctx = real_rt()
            return _RecordingConn(self._ctx.__enter__())

        def __exit__(self, *exc):
            return self._ctx.__exit__(*exc)

    api.app.state.store.read_transaction = lambda: _RecordingCtx()
    try:
        for tok in ("ana-test", "cara-test"):
            pipeline_events(
                api,
                "stage=ship,released&first_entry=true&since=" + quote(after_b_first),
                pipeline="delivery",
                token=tok,
            )
    finally:
        api.app.state.store.read_transaction = real_rt
    assert len(captured) == 2
    with api.app.state.store.read() as c:
        for sql, params in captured:
            plan = "\n".join(str(row[-1]) for row in c.execute("EXPLAIN QUERY PLAN " + sql, params))
            assert "history_events_kind_created_id" in plan, plan
            assert "history_events_subject_kind" in plan, plan


def test_a_pipelines_events_include_tasks_projection_and_byte_budget(api, monkeypatch):
    from backend import task_floor_routes as TFR

    product(api)
    one = post(api, "tasks", {"title": "Cart PR", "body": "x", "owner": "ana", "pipeline": "product"})
    two = post(api, "tasks", {"title": "Checkout PR", "body": "x", "owner": "ana", "pipeline": "product"})
    post(api, f"tasks/{one['id']}", {"version": one["version"], "note": "Keep lean"})
    post(api, f"tasks/{two['id']}", {"version": two["version"], "note": "Fast path"})
    post(api, f"tasks/{one['id']}/links", {"url": "https://github.com/acme/app/pull/101", "title": "PR 101"})
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT OR IGNORE INTO task_roles(task_id, role, actor, created_at) VALUES (?,?,?,?)",
            (one["id"], "human", "human:cara", "2026-01-01T00:00:00Z"),
        )
    post(api, f"tasks/{one['id']}/move", {"to": "build", "why": "Ready"})
    post(api, f"tasks/{two['id']}/move", {"to": "build", "why": "Ready too"})

    # Default task_fields projection.
    default_res = pipeline_events(api, "stage=build&include=tasks")
    schema_check(api, "listPipelineEvents", default_res)
    assert set(default_res["tasks"]) == {one["id"], two["id"]}
    for tid in (one["id"], two["id"]):
        t_obj = default_res["tasks"][tid]
        # names.py decorates owner_id with owner_name on all stable v2 responses.
        assert set(t_obj) - {"owner_name"} == set(TFR.EVENT_TASK_DEFAULT_FIELDS)
        assert "note" not in t_obj and "links" not in t_obj and "roles" not in t_obj and "human_id" not in t_obj

    # Custom task_fields projection (id always included even when omitted from task_fields).
    custom_res = pipeline_events(
        api, "stage=build&include=tasks&task_fields=number,title,note,links,roles,requester_id"
    )
    schema_check(api, "listPipelineEvents", custom_res)
    t1 = custom_res["tasks"][one["id"]]
    assert set(t1) - {"requester_name"} == {"id", "number", "title", "note", "links", "roles", "requester_id"}
    assert t1["id"] == one["id"] and t1["note"] == "Keep lean"
    assert [lnk["url"] for lnk in t1["links"]] == ["https://github.com/acme/app/pull/101"]
    assert t1["roles"] == {"human": ["human:cara"]}

    # Byte-budget accounts for embedded tasks: choose a cap where 2 bare events fit on 1 page,
    # while adding embedded tasks pushes the 2nd event onto page 2.
    bare = pipeline_events(api, "stage=build&limit=50")["events"]
    bare_used = 256 + sum(len(json.dumps(e, separators=(",", ":")).encode()) + 1 for e in bare)
    monkeypatch.setattr(TFR, "EVENT_BYTES", bare_used + 64)
    bare_page = pipeline_events(api, "stage=build&limit=50")
    assert len(bare_page["events"]) == 2 and bare_page["next_after"] is None

    seen_events, seen_tasks, pages, after = [], {}, 0, None
    while True:
        page = pipeline_events(
            api,
            "stage=build&include=tasks&task_fields=number,title,note,links,roles&limit=50"
            + (f"&after={after}" if after else ""),
        )
        seen_events.extend(page["events"])
        seen_tasks.update(page["tasks"])
        pages += 1
        if page["next_after"] is None:
            break
        after = page["next_after"]
    assert pages == 2
    assert [e["task_id"] for e in seen_events] == [one["id"], two["id"]]
    assert set(seen_tasks) == {one["id"], two["id"]}

    # Even when a single event + task exceeds EVENT_BYTES, the first item still fits so paging never stalls.
    monkeypatch.setattr(TFR, "EVENT_BYTES", 10)
    tiny_events, tiny_pages, after = [], 0, None
    while True:
        page = pipeline_events(
            api,
            "stage=build&include=tasks&limit=50" + (f"&after={after}" if after else ""),
        )
        tiny_events.extend(page["events"])
        tiny_pages += 1
        if page["next_after"] is None:
            break
        after = page["next_after"]
    assert tiny_pages == 2 and [e["task_id"] for e in tiny_events] == [one["id"], two["id"]]


def test_a_pipelines_events_include_tasks_respects_privacy_and_page_refs(acme, monkeypatch):
    from backend import teammate_access as TA
    from backend.tests.helpers.files import turn
    from backend.tests.helpers.pages import page

    api, _ = acme
    product(api)
    # Create a real page scoped to a private task so cara cannot open it.
    secret_task = post(
        api,
        "tasks",
        {"title": "Private launch", "body": "x", "owner": "ops", "pipeline": "product", "private": True},
    )
    _, ops_attempt = turn(api, bot="ops", who="ana-test")
    secret_page = page(api, ops_attempt, task=secret_task["id"], name="secret.html").json()["page"]
    assert api.get(f"/api/v2/pages/{secret_page['file_id']}", headers=headers("cara-test")).status_code in (403, 404)
    page_url = f"https://tico.acme.example/api/v2/files/{secret_page['file_id']}"

    # Simulate an unseen person in Known.people to exercise Known.tasks party vs non-party masking end-to-end.
    real_unseen = TA.unseen
    monkeypatch.setattr(
        TA,
        "unseen",
        lambda c, viewer, auth=None: (
            ({"ben"}, set()) if getattr(viewer, "actor", "") == "human:cara" else real_unseen(c, viewer, auth)
        ),
    )

    bens_task = post(
        api,
        "tasks",
        {"title": "Ben owned", "body": "x", "owner": "ben", "pipeline": "product"},
    )
    caras_task = post(
        api,
        "tasks",
        {"title": "Cara party with Ben", "body": "x", "owner": "ben", "pipeline": "product"},
    )
    page_task = post(
        api,
        "tasks",
        {"title": "Has secret page", "body": "x", "owner": "ana", "pipeline": "product"},
    )
    pub_page_task = post(
        api,
        "tasks",
        {"title": "Has secret public summary", "body": "x", "owner": "ana", "pipeline": "product"},
    )
    for t in (bens_task, caras_task, page_task, pub_page_task):
        post(api, f"tasks/{t['id']}/move", {"to": "build", "why": "Move"})
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE tasks SET assignee_id='human:cara' WHERE id=?", (caras_task["id"],))
        c.execute("UPDATE tasks SET note=? WHERE id=?", (page_url, page_task["id"]))
        c.execute("UPDATE tasks SET public_summary=? WHERE id=?", (page_url, pub_page_task["id"]))
    post(api, f"tasks/{bens_task['id']}/links", {"url": page_url, "title": "Secret link"})

    ana = pipeline_events(api, "stage=build&include=tasks&task_fields=owner_id,assignee_id,note,links")
    assert set(ana["tasks"]) == {bens_task["id"], caras_task["id"], page_task["id"], pub_page_task["id"]}
    assert ana["tasks"][bens_task["id"]]["owner_id"] == "human:ben"
    assert ana["tasks"][bens_task["id"]]["links"][0]["url"] == page_url

    cara_bare = pipeline_events(api, "stage=build", token="cara-test")
    cara = pipeline_events(
        api, "stage=build&include=tasks&task_fields=owner_id,assignee_id,note,links", token="cara-test"
    )
    # Turning include=tasks on never changes which events come back.
    assert [e["id"] for e in cara["events"]] == [e["id"] for e in cara_bare["events"]]
    # Unreadable page refs in note OR public_summary omit those tasks cleanly from `tasks` (matching GET /api/v2/tasks).
    assert page_task["id"] not in cara["tasks"]
    assert pub_page_task["id"] not in cara["tasks"]
    # Unreadable page ref in task_links is redacted to placeholder matching GET /api/v2/tasks.
    assert cara["tasks"][bens_task["id"]]["links"] == [{"removed": True, "label": "A page you can't open"}]
    # Hidden teammate ben is blanked on bens_task (non-party), preserved on caras_task (Cara is assignee party).
    assert cara["tasks"][bens_task["id"]]["owner_id"] == ""
    assert cara["tasks"][caras_task["id"]]["owner_id"] == "human:ben"


def tasks_linking(api, url, token="ana-test", extra=""):
    return [t["id"] for t in get(api, f"tasks?link_url={quote(url, safe='')}{extra}", token=token)["tasks"]]


def test_a_task_list_finds_the_tasks_linking_any_url(api):
    card = post(api, "tasks", {"title": "Ship the card", "body": "x", "owner": "ana"})
    other = post(api, "tasks", {"title": "Ship another card", "body": "x", "owner": "ana"})
    hidden = post(api, "tasks", {"title": "Ship a quiet card", "body": "x", "owner": "ana", "private": True})
    for t in (card, hidden):
        post(api, f"tasks/{t['id']}/links", {"url": "https://trello.com/c/AbC123/", "title": "Card"})
    post(api, f"tasks/{other['id']}/links", {"url": "https://trello.com/c/AbC1234", "title": "Another"})
    assert set(tasks_linking(api, "https://trello.com/c/AbC123")) == {card["id"], hidden["id"]}
    assert set(tasks_linking(api, "HTTPS://TRELLO.com/c/abc123/", extra="&brief=true")) == {card["id"], hidden["id"]}
    assert tasks_linking(api, "https://trello.com/c/AbC123", token="cara-test") == [card["id"]]
    # A changes read with the filter: a task linked since comes back, the rest do not.
    cursor = get(api, "tasks?link_url=" + quote("https://trello.com/c/AbC123", safe=""))["cursor"]
    post(api, f"tasks/{other['id']}/links", {"url": "https://trello.com/c/AbC123", "title": "Card"})
    changed = get(api, f"tasks?link_url={quote('https://trello.com/c/AbC123', safe='')}&changed_after={cursor}")
    assert [t["id"] for t in changed["tasks"]] == [other["id"]]
    for bad in ("ftp://trello.com/c/AbC123", "trello.com/c/AbC123", " ", "https://x.example/" + "a" * 2000):
        r = api.get("/api/v2/tasks?link_url=" + quote(bad, safe=""), headers=headers())
        assert r.status_code == 422 and r.json()["error"]["code"] == "link_url", (bad, r.text)
    with api.app.state.store.read() as c:
        plan = " ".join(
            str(row[-1])
            for row in c.execute(
                "EXPLAIN QUERY PLAN SELECT task_id FROM task_links WHERE url COLLATE NOCASE IN (?, ?)", ("a", "a/")
            )
        )
    assert "task_links_url" in plan, plan


def test_a_link_write_answers_the_task_as_the_list_shows_it(api):
    t = post(api, "tasks", {"title": "Ship the card", "body": "x", "owner": "ana"})
    added = post(api, f"tasks/{t['id']}/links", {"url": "https://trello.com/c/AbC123", "title": "Card"})
    [link] = added["links"]
    assert added["task"]["id"] == t["id"] and added["task"]["version"] >= t["version"]
    removed = post(api, f"tasks/{t['id']}/links", {"remove": link["id"]})
    assert removed["links"] == [] and removed["task"]["id"] == t["id"]


def test_the_reads_a_page_repeats_answer_304_while_unchanged(api):
    for path in ("/api/v2/me", "/api/v2/groups", "/api/v2/docs", "/api/v2/notes", "/api/v2/updates"):
        first = api.get(path, headers=headers())
        assert first.status_code == 200 and first.headers.get("etag"), (path, first.text[:200])
        again = api.get(path, headers={**headers(), "If-None-Match": first.headers["etag"]})
        assert again.status_code == 304 and again.content == b"", path


def test_a_runs_steps_follow_its_own_message_deleted_or_unreadable(api, monkeypatch):
    """The run's own message must stand and be the reader's, for the page and the one-step read alike."""
    from backend import task_privacy

    r, msg, aid = started_run(api)
    write(api, r, aid, (1, "tool", {"output": "ok"}))
    assert steps(api, aid)["steps"]
    real = task_privacy.message_readable
    monkeypatch.setattr(
        task_privacy,
        "message_readable",
        lambda c, who, m, *a, **k: m.get("id") != msg["id"] and real(c, who, m, *a, **k),
    )
    steps(api, aid, expected=404)
    monkeypatch.undo()
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE messages SET deleted_at=? WHERE id=?", ("2026-12-01T00:00:00.000000Z", msg["id"]))
    steps(api, aid, expected=404)
    assert api.get(f"/api/v2/runs/{aid}/steps/1", headers=headers()).status_code == 404


def test_a_run_that_did_not_complete_has_no_final_text(api):
    """A failed or stopped run's text never went through an org rule's check: only a completed run's is sent."""
    r, _, aid = started_run(api)
    write(api, r, aid, (1, "tool", {"output": "ok"}))
    for state in ("failed", "interrupted", "expired"):
        with api.app.state.store.transaction() as c:
            c.execute(
                "UPDATE attempts SET state=?, final_text='Unchecked words', finished_at=? WHERE id=?",
                (state, "2026-12-01T00:00:00.000000Z", aid),
            )
        assert steps(api, aid)["final_text"] is None, state
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE attempts SET state='completed', final_text=? WHERE id=?", ("é" * 40_000, aid))
    page = steps(api, aid)
    assert page["final_text_clipped"] is True and len(page["final_text"].encode()) <= E.RUN_FINAL_TEXT_MAX


def test_final_text_rides_the_last_page_only(api):
    r, _, aid = started_run(api)
    write(api, r, aid, *[(n, "tool", {"output": str(n)}) for n in range(1, 4)])
    post(api, f"attempts/{aid}/complete", {"outcome": "completed", "text": "Done", "last_seq": 3}, token=r["token"])
    pages, seqs = walk(api, aid, "limit=1")
    assert seqs == [1, 2, 3] and [p["final_text"] for p in pages] == [None, None, "Done"]
    assert steps(api, aid)["final_text"] == "Done"  # one page: at once


def test_a_runs_steps_page_reads_past_steps_it_may_not_show(api, monkeypatch):
    """A page is never empty, nor names a hidden step's seq, while a step the reader may see follows."""
    r, _, aid = started_run(api)
    words = [(n, "delta", {"text": "draft", "delta_kind": "text"}) for n in range(2, 60)]
    write(api, r, aid, (1, "tool", {"output": "a"}), *words, (60, "tool", {"output": "b"}))
    monkeypatch.setattr(org_rule_check, "watched", lambda c, bot: True)
    first = steps(api, aid, "limit=1")
    assert [s["seq"] for s in first["steps"]] == [1] and first["next_after"] == 1
    second = steps(api, aid, "limit=1&after=1")
    assert [s["seq"] for s in second["steps"]] == [60] and second["next_after"] is None


def test_a_runs_steps_page_stops_once_it_has_loaded_its_share_of_stored_steps(api, monkeypatch):
    r, _, aid = started_run(api)
    write(api, r, aid, *[(n, "tool", {"output": "z" * 10_000}) for n in range(1, 4)])
    monkeypatch.setattr(E, "RUN_STEPS_LOAD_BYTES", 15_000)
    pages, seqs = walk(api, aid, "limit=200")
    assert seqs == [1, 2, 3] and [len(p["steps"]) for p in pages] == [2, 1]


def test_out_of_range_numbers_are_refused_not_failed(api):
    r, _, aid = started_run(api)
    assert steps(api, aid, f"after={1 << 63}", expected=422)["error"]["code"] == "after"
    product(api)
    for since in ("99999999999d", "99999-01-01"):
        assert visits(api, f"since={since}", expected=422)["error"]["code"] == "since", since


def test_link_url_toggles_a_trailing_slash_on_the_path_only(api):
    card = post(api, "tasks", {"title": "Ship the card", "body": "x", "owner": "ana"})
    query = post(api, "tasks", {"title": "Ship the query", "body": "x", "owner": "ana"})
    post(api, f"tasks/{card['id']}/links", {"url": "https://trello.com/c/AbC123/?view=full", "title": "Card"})
    post(api, f"tasks/{query['id']}/links", {"url": "https://x.example/p?view=full", "title": "Query"})
    assert tasks_linking(api, "https://trello.com/c/AbC123?view=full") == [card["id"]]
    assert tasks_linking(api, "https://x.example/p/?view=full") == [query["id"]]
    assert tasks_linking(api, "https://x.example/p?view=full/") == []


def test_link_url_of_a_page_the_reader_may_not_open_matches_nothing(api, monkeypatch):
    from backend import files

    page_url = "https://tico.acme.example/api/v2/files/quiet-page"
    t = post(api, "tasks", {"title": "Ship the page", "body": "x", "owner": "ana"})
    post(api, f"tasks/{t['id']}/links", {"url": page_url, "title": "Page"})
    assert tasks_linking(api, page_url, token="cara-test") == [t["id"]]
    real = files.page_ref_denials
    monkeypatch.setattr(
        files,
        "page_ref_denials",
        lambda c, auth, who, refs, cache=None: (
            {"quiet-page": "A page you can't open"}
            if refs == page_url and who.actor == "human:cara"
            else real(c, auth, who, refs, cache)
        ),
    )
    assert tasks_linking(api, page_url, token="cara-test", extra="&counts=stage") == []
    counted = get(api, f"tasks?link_url={quote(page_url, safe='')}&counts=stage", token="cara-test")
    assert counted["counts"]["total"] == 0
    assert tasks_linking(api, page_url) == [t["id"]]


def test_a_link_write_whose_task_names_one_now_unreadable_still_answers(api):
    """The change is made and answered: the task, whose words name a task the caller can no longer read, is left out
    (an answer naming it would be refused after the change was made)."""
    secret = post(api, "tasks", {"title": "Plan the quiet launch", "body": "x", "owner": "ana"})
    mine = post(
        api,
        "tasks",
        {"title": "Write the notes", "body": f"See #/task/{secret['id']}", "owner": "cara"},
        token="cara-test",
    )
    post(api, f"tasks/{secret['id']}", {"version": secret["version"], "private": True})
    assert api.get(f"/api/v2/tasks/{secret['id']}", headers=headers("cara-test")).status_code == 404
    added = post(api, f"tasks/{mine['id']}/links", {"url": "https://x.example/a", "title": "A"}, token="cara-test")
    assert [link["url"] for link in added["links"]] == ["https://x.example/a"] and "task" not in added


def test_run_steps_returns_request_text_on_the_first_page_only_and_clips_long_prompts(api):
    r, msg, aid = started_run(api)
    write(api, r, aid, (1, "tool", {"output": "a"}), (2, "tool", {"output": "b"}))
    pages, seqs = walk(api, aid, "limit=1")
    schema_check(api, "listRunSteps", pages[0])
    assert seqs == [1, 2]
    assert pages[0]["request_text"] == msg["body"] and "request_text_clipped" not in pages[0]
    assert pages[1]["request_text"] is None
    # A prompt over RUN_REQUEST_TEXT_MAX is clipped cleanly on UTF-8 boundaries.
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE messages SET body=? WHERE id=?", ("é" * 40_000, msg["id"]))
    clipped = steps(api, aid)
    schema_check(api, "listRunSteps", clipped)
    assert clipped["request_text_clipped"] is True and len(clipped["request_text"].encode()) <= E.RUN_REQUEST_TEXT_MAX


def test_compact_tool_signals_keep_failure_status_from_allowlist_only(api):
    r, _, aid = started_run(api)
    write(
        api,
        r,
        aid,
        (1, "tool", {"name": "Bash", "summary": "tico task create", "status": "running"}),
        (2, "tool", {"name": "Bash", "summary": "tico task create", "status": "completed"}),
        (3, "tool", {"name": "Bash", "summary": "tico task create", "status": "failed", "output": MARKER}),
        (4, "tool", {"name": "Bash", "status": "error", "parent_id": "p1", "output": MARKER}),
        (5, "tool", {"name": "Bash", "status": "error", "output": MARKER}),
        (6, "tool", {"name": "Bash", "status": "cancelled"}),
        (7, "tool", {"name": "Bash", "status": "declined"}),
        (8, "tool", {"name": "Bash", "status": "interrupted"}),
        (9, "tool", {"name": "Bash", "status": "secret failure detail " + MARKER}),
        (10, "delta", {"text": "Private thought " + MARKER, "delta_kind": "thought"}),
    )
    page = steps(api, aid)
    schema_check(api, "listRunSteps", page)
    assert MARKER not in json.dumps(page)
    by_seq = {s["seq"]: s for s in page["steps"]}
    assert by_seq[1]["label"] == "Filing a task" and "status" not in by_seq[1]
    assert "label" not in by_seq[2] and "status" not in by_seq[2]
    assert [by_seq[n]["status"] for n in (3, 5, 6, 7, 8)] == ["failed", "error", "cancelled", "declined", "interrupted"]
    # a subagent's call carries no label, so no status either: a reader would pin it on the turn's own last step
    assert "status" not in by_seq[4]
    assert all("label" not in by_seq[n] and "payload" not in by_seq[n] for n in (3, 4, 5, 6, 7, 8))
    assert "status" not in by_seq[9]
    assert by_seq[10]["compact"] is True and "payload" not in by_seq[10]
    # Full mode still returns thinking deltas whole.
    full = {s["seq"]: s for s in steps(api, aid, "output=full")["steps"]}
    assert full[10]["payload"]["text"] == "Private thought " + MARKER


def test_automations_owner_filter_resolves_bot_slug_without_leaking_unknown_or_hidden_bots(api):
    from backend.store import H
    from backend.tests.helpers.automation_api import make

    with api.app.state.store.transaction() as c:
        H.rename_bot(c, "ops", "ops-desk")
    made = make(api, owner="bot:ops-desk")
    assert made["owner_id"] == "bot:ops"
    by_slug = get(api, "automations?owner=bot:ops-desk")
    by_id = get(api, "automations?owner=bot:ops")
    assert [a["id"] for a in by_slug["automations"]] == [made["id"]]
    assert [a["id"] for a in by_id["automations"]] == [made["id"]]
    # Unknown bot slug and a bot the caller cannot see both answer an empty list (no 404 existence leak).
    assert get(api, "automations?owner=bot:no-such-bot") == {"automations": [], "next": None}
    with api.app.state.store.transaction() as c:
        restrict(c, "ops", people=["ana"])
    assert get(api, "automations?owner=bot:ops-desk", token="cara-test") == {"automations": [], "next": None}
