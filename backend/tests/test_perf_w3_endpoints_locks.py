"""Wave 3 slow-endpoint and WriterGate hold-reduction regressions.

Guards:
- GET /api/v2/tasks?brief=true skips detail-only rollups and drops SQL count vs brief=false, while brief=false
  keeps `parts` and `parent_id` without duplicate queries; task_reads.brief and waiting_on.on_person_many reuse
  primed read_cache visits/snoozes.
- SSE `_was` carries `requester` and `assignee` (redacting hidden actors) and `_tasks` emits brief task payloads.
- GET /api/v2/inbox/count shares `needs_share` builds with `/needs-you`, runs `count_only=True` even with Inbox
  Rules enabled (applying cached verdicts by ref), skips chain-read audit writes on counts, and uses a mark-keyed
  cache that invalidates immediately on writes.
- Catch up leaves out unrevived finished tasks while keeping revived ones, and paginated `catch_up` walks
  only once.
- POST /api/v2/tasks/{tid}/done replays the original task after edits and refuses replay after ACL revocation;
  `task_engine._closed_with` seeks `INTEGER PRIMARY KEY (rowid>?)`.
- POST /api/v2/jobs/claim runs prompt assembly and `privacy.require_payload` outside WriterGate on a pooled read
  snapshot while preserving idempotency replay and privacy rollback.
- GET /api/v2/notes uses `notes_created_id` and primes `attempt_messages` + tasks in O(1) SQL.
- GET /api/v2/bots batches `bot_control`, primes `agents`, batches `chat_goals.readable_active_many`, and CLI tools
  pass `?fields=`.
- GET /api/v2/pages batches `replaced_by_id` and `approved_current` and starts `file_library.scan` with a bounded
  first chunk.
"""

import contextlib
import json

from backend import events as E
from backend import hubdb as H
from backend import inbox_cache as IC
from backend import needs_share
from backend import task_list_routes
from backend import thread_rail
from backend import threads
from backend.auth import Identity
from backend.tests.helpers.api import get, headers, post, put, restrict
from backend.tests.helpers.assistant import assistant_turn, say as assistant_say
from backend.tests.helpers.thread_seed import members_thread, say


def _trace_get(api, monkeypatch, path, token="ana-test"):
    """Run GET /api/v2/<path> and collect all SQL statements executed on read/read_transaction connections."""
    store = api.app.state.store
    seen: list[str] = []

    def wrap(orig):
        @contextlib.contextmanager
        def borrowed(*args, **kwargs):
            with orig(*args, **kwargs) as c:
                c.set_trace_callback(seen.append)
                try:
                    yield c
                finally:
                    c.set_trace_callback(None)

        return borrowed

    with monkeypatch.context() as patched:
        patched.setattr(store, "read_transaction", wrap(store.read_transaction))
        patched.setattr(store, "read", wrap(store.read))
        r = api.get("/api/v2/" + path, headers=headers(token))
        assert r.status_code == 200, r.text
    return r.json(), seen


def test_tasks_brief_skips_detail_rollups_and_reuses_primed_visits_and_snoozes(api, monkeypatch):
    parent = post(api, "tasks", {"owner": "ben", "title": "Parent launch", "body": "Full body."})
    child = post(
        api,
        "tasks",
        {"owner": "ben", "title": "Child step", "body": "Child body.", "parent": parent["id"]},
    )
    post(api, f"tasks/{child['id']}/done", {"note": "Finished."})
    for k in range(5):
        made = post(api, "tasks", {"owner": "ops", "title": f"Brief check {k}", "body": "Body text."})
        post(api, f"tasks/{made['id']}/asks", {"to": "ana", "line": "OK?", "kind": "ok"})

    # Warm one-time connection metadata checks.
    get(api, "tasks?status=open&brief=true")
    get(api, "tasks?status=open")

    full_body, full_sql = _trace_get(api, monkeypatch, "tasks?status=all")
    brief_body, brief_sql = _trace_get(api, monkeypatch, "tasks?status=all&brief=true")

    full_by_id = {t["id"]: t for t in full_body["tasks"]}
    brief_by_id = {t["id"]: t for t in brief_body["tasks"]}

    assert full_by_id[parent["id"]]["parts"] == {"total": 1, "done": 1}
    assert full_by_id[child["id"]]["parent_id"] == parent["id"]
    assert brief_by_id[child["id"]]["parent_id"] == parent["id"]

    # Brief omits detail-only rollups and runs strictly fewer SQL statements.
    for omitted in (
        "attachments",
        "relations",
        "children_summary",
        "parts",
        "roles",
        "cover",
        "origin_actor",
        "filer",
        "pr_state",
        "routine_id",
    ):
        assert omitted not in brief_by_id[parent["id"]], omitted
    assert len(brief_sql) < len(full_sql), (len(brief_sql), len(full_sql))

    # Neither path re-queries open visits/snoozes inside task_reads.brief or waiting_on.on_person_many after priming.
    assert not [s for s in brief_sql if "FROM visits v WHERE v.left_at IS NULL AND v.task_id IN" in s]
    assert not [s for s in brief_sql if "SELECT task_id FROM snoozes WHERE ended_at IS NULL" in s]
    assert not [s for s in brief_sql if "EXISTS (SELECT 1 FROM snoozes s WHERE s.task_id = t.id" in s]


def test_sse_was_includes_requester_and_assignee_and_emits_brief_task_rows(api):
    store, auth = api.app.state.store, api.app.state.auth
    task_views = task_list_routes.readers(auth)[2]
    made = post(api, "tasks", {"owner": "ben", "title": "Ship release", "body": "Details."})
    with store.transaction() as c:
        c.execute("UPDATE tasks SET assignee_id='bot:finance' WHERE id=?", (made["id"],))
    with store.read() as c:
        cursor = E.latest(c)
    with store.transaction() as c:
        H.task_reassign(c, H.TICO_ACTOR, made["id"], "human:ana", "Reassigned for test")
        c.execute("UPDATE tasks SET assignee_id='human:ben' WHERE id=?", (made["id"],))

    # Ana sees all actors; Cara cannot see private bot:finance once restricted.
    ana = Identity("human:ana", "owner", "ana@acme.example")
    with store.read() as c:
        events = E.read(c, auth, ana, cursor, topics=("tasks",), task_views=task_views)[0]
    [ev] = [d for _, _, d in events if d.get("id") == made["id"]]
    assert ev["was"]["requester"] == "human:ana"
    assert ev["was"]["assignee"] == "bot:finance"
    assert "children_summary" not in ev["task"] and "attachments" not in ev["task"]

    with store.transaction() as c:
        restrict(c, "finance", see={"people": ["ana"]}, read={"people": ["ana"]}, write={"people": ["ana"]})
    cara = Identity("human:cara", "human", "cara@acme.example")
    with store.read() as c:
        cara_events = E.read(c, auth, cara, cursor, topics=("tasks",), task_views=task_views)[0]
    [cara_ev] = [d for _, _, d in cara_events if d.get("id") == made["id"]]
    assert cara_ev["was"]["assignee"] is None, "hidden bot must be redacted from was.assignee"
    assert cara_ev["was"]["requester"] == "human:ana"


def test_inbox_count_shares_needs_build_and_stays_fast_with_rules(api, monkeypatch):
    from backend import judge
    from clients import judge as J

    IC.CACHE.clear()
    needs_share.clear()

    class FakeDecide:
        model, provider = J.GATEWAY_MODEL, J.GATEWAY_PROVIDER

        def __call__(self, state, questions, label=None):
            from backend import decide_groups as DG

            parts = DG.split(state, questions)
            items = [(one, mine) for _, one, mine in parts] if parts else [(state, {q: q for q in questions})]
            answers = {}
            for one, mine in items:
                hide = one["item"].get("title") == "Hide me"
                answers[mine["priority"]] = {"score": 0.0 if hide else 3.0, "confidence": 0.9}
                answers[mine["needs_me"]] = {"noul": 0.1 if hide else 0.9}
                answers[mine["hide"]] = {"noul": 0.95 if hide else 0.05}
            return {
                "model": self.model,
                "provider": self.provider,
                "usage": {"input_tokens": 100},
                "ms": 2,
                "answers": answers,
            }

    monkeypatch.setattr(judge, "primary_engine", lambda settings, store=None, vault=None: FakeDecide())
    with api.app.state.store.transaction() as c:
        for title in ("Hide me", "Keep me"):
            t = H.task_create(c, "human:ana", title, "Details.", "human:ana", lint=False)
            H.task_ask(
                c, "human:ana", t["id"], "human:ben", "OK?", kind="ok", seen_version=H.task(c, t["id"])["version"]
            )
    put(api, "inbox/rules", {"rules": "Hide 'Hide me'."}, token="ben-test")
    get(api, "inbox", token="ben-test")
    assert IC.idle(10)

    # First, needs-you populates needs_share ("keep"); inbox/count reuses that build with 0 new needs builds!
    needs_share.clear()
    before_builds = needs_share.builds
    get(api, "needs-you", token="ben-test")
    assert needs_share.builds - before_builds == 1

    count_body, count_sql = _trace_get(api, monkeypatch, "inbox/count", token="ben-test")
    assert needs_share.builds - before_builds == 1, "inbox/count must reuse needs_share's cached keep build"
    assert count_body["hidden"] == 1 and count_body["main"] == 1
    assert len(count_sql) < 50, f"expected <50 SQL on cold inbox/count with rules, got {len(count_sql)}"

    # Second call at the same mark hits the count cache (no needs_you/inbox_threads work).
    cached_body, cached_sql = _trace_get(api, monkeypatch, "inbox/count", token="ben-test")
    assert cached_body == count_body
    assert len(cached_sql) <= 20 and len(cached_sql) < len(count_sql), (len(cached_sql), len(count_sql))
    IC.CACHE.clear()


def test_catch_up_lists_a_finished_task_only_when_someone_posts_after_and_a_later_page_walks_once(api, monkeypatch):
    store = api.app.state.store
    with store.transaction() as c:
        quiet = H.task_create(c, "human:ana", "Quiet done", "x", "human:ben", lint=False)
        threads.post(c, "human:ana", quiet["conversation_id"], "Before done")
        H.task_done(c, "human:ben", quiet["id"], "Done.", seen_version=H.task(c, quiet["id"])["version"])

        revived = H.task_create(c, "human:ana", "Revived done", "x", "human:ben", lint=False)
        H.task_done(c, "human:ben", revived["id"], "Done.", seen_version=H.task(c, revived["id"])["version"])
        threads.post(c, "human:ana", revived["conversation_id"], "Follow-up after done")

    with store.read_transaction() as c:
        ben = threads.actor_viewer(c, "human:ben")
        roots = {item["thread"]["id"] for item in thread_rail.catch_up(c, ben)["items"]}
    assert quiet["conversation_id"] not in roots
    assert revived["conversation_id"] in roots

    # Paginated catch-up must call _walk only once per request.
    for n in range(4):
        tid = members_thread(api, members=("human:ana", "human:ben"), title=f"Topic {n}")
        say(api, tid, f"Update {n}")
    first = get(api, "threads/catch-up?limit=1", token="ben-test")
    assert first["next_cursor"]

    walks = []
    real_walk = thread_rail._walk

    def counted_walk(*args, **kwargs):
        walks.append(1)
        return real_walk(*args, **kwargs)

    monkeypatch.setattr(thread_rail, "_walk", counted_walk)
    second = get(api, f"threads/catch-up?limit=1&cursor={first['next_cursor']}", token="ben-test")
    assert second["count"] == first["count"]
    assert len(walks) == 1, f"paginated catch-up walked {len(walks)} times"


def test_task_done_replays_original_answer_and_closed_with_uses_rowid_pk(api):
    store = api.app.state.store
    # Verify _closed_with seeks rowid PK (no history_events_kind scan).
    with store.read() as c:
        plan = " ".join(
            str(r[-1])
            for r in c.execute(
                "EXPLAIN QUERY PLAN SELECT subject_id, id FROM history_events WHERE rowid>? "
                "AND +subject_type='task' AND +kind='move' AND json_extract(data, '$.consequence')='cascade' "
                "AND json_extract(data, '$.move')='closed' ORDER BY rowid",
                (0,),
            )
        )
    assert "INTEGER PRIMARY KEY (rowid>?)" in plan and "history_events_kind" not in plan, plan

    made = post(api, "tasks", {"owner": "ben", "title": "Close cleanly", "body": "Details.", "private": True})
    key = "done-replay"
    first = api.post(
        f"/api/v2/tasks/{made['id']}/done", json={"note": "All set."}, headers=headers("ben-test", key=key)
    )
    assert first.status_code == 200 and first.json()["task"]["status"] == "done"
    edited = post(api, f"tasks/{made['id']}", {"title": "Reviewed after completion"})
    assert edited["title"] == "Reviewed after completion"

    # The receipt still shows the completed task as it appeared before the edit.
    replay = api.post(
        f"/api/v2/tasks/{made['id']}/done", json={"note": "All set."}, headers=headers("ben-test", key=key)
    )
    assert replay.status_code == 200 and replay.json() == first.json(), replay.text

    # A receipt from a version that only saved the id still replays without running done again.
    legacy_key = "done-compact"
    with store.transaction() as c:
        c.execute(
            "INSERT INTO idempotency(actor,operation,key,request_hash,response,created_at) "
            "SELECT actor,operation,?,request_hash,?,created_at FROM idempotency WHERE key=?",
            (legacy_key, json.dumps({"task": made["id"]}), key),
        )
    legacy = api.post(
        f"/api/v2/tasks/{made['id']}/done", json={"note": "All set."}, headers=headers("ben-test", key=legacy_key)
    )
    assert legacy.status_code == 200, legacy.text
    assert legacy.json()["task"]["title"] == edited["title"]
    assert legacy.json()["task"]["version"] == edited["version"]

    with store.transaction() as c:
        c.execute("UPDATE task_move_guards SET open=1, task_id=? WHERE id=1", (made["id"],))
        c.execute(
            "UPDATE tasks SET owner_id='human:ana', assignee_id='human:ana', readers='[]' WHERE id=?", (made["id"],)
        )
        c.execute("UPDATE task_move_guards SET open=0, task_id=NULL WHERE id=1")
    for saved_key in (key, legacy_key):
        denied = api.post(
            f"/api/v2/tasks/{made['id']}/done", json={"note": "All set."}, headers=headers("ben-test", key=saved_key)
        )
        assert denied.status_code in (403, 404), denied.text


def test_jobs_claim_runs_prompt_assembly_outside_writer_gate(api, monkeypatch):
    machine, first = assistant_turn(api, "ana-test", "First turn")
    post(api, f"attempts/{first['id']}/started", {"thread_id": "t-1"}, token=machine["token"])
    post(
        api,
        f"attempts/{first['id']}/complete",
        {"outcome": "completed", "last_seq": 0, "text": "Done."},
        token=machine["token"],
    )
    assistant_say(api, "Second turn", "ana-test")

    exec_svc = api.app.state.execution
    real_finalize = exec_svc.finalize_claim_prompt
    seen_write_flags: list[bool] = []

    def wrapped_finalize(c, *args, **kwargs):
        seen_write_flags.append(bool(getattr(c, "write_transaction", False)))
        return real_finalize(c, *args, **kwargs)

    monkeypatch.setattr(exec_svc, "finalize_claim_prompt", wrapped_finalize)
    claimed = post(api, "jobs/claim", {}, token=machine["token"], key="claim-w3-1")
    assert claimed["attempt"] is not None and claimed["attempt"]["history"]
    assert "_deferred" not in claimed["attempt"]
    assert seen_write_flags == [False], f"prompt assembly ran under WriterGate: {seen_write_flags}"

    # Replay also works cleanly and runs prompt assembly outside WriterGate.
    replayed = post(api, "jobs/claim", {}, token=machine["token"], key="claim-w3-1")
    assert replayed["attempt"]["id"] == claimed["attempt"]["id"]
    assert "_deferred" not in replayed["attempt"]
    assert seen_write_flags == [False, False]


def test_a_replay_checks_its_saved_answer_on_a_read_snapshot_and_still_refuses(api, monkeypatch):
    from backend import rooms, task_context
    from backend import task_privacy as privacy

    machine, attempt = assistant_turn(api, "ana-test", "Plan the launch")
    post(api, f"attempts/{attempt['id']}/started", {"thread_id": "t-1"}, token=machine["token"])
    path = f"/api/v2/attempts/{attempt['id']}/complete"
    done = {"outcome": "completed", "last_seq": 0, "text": "Acme's plan is ready."}
    first = api.post(path, json=done, headers=headers(machine["token"], key="done-1"))
    assert first.status_code == 200, first.text
    assistant_say(api, "Second turn", "ana-test")
    claimed = post(api, "jobs/claim", {}, token=machine["token"], key="claim-l4")["attempt"]
    with api.app.state.store.transaction() as c:  # a compact receipt that still lists a task the run may not read
        hidden = H.task_create(c, "human:ben", "Pay run", "Ben's.", "bot:finance", private=True, lint=False)["id"]
        saved = c.execute(
            "SELECT rowid,response FROM idempotency WHERE operation='/api/v2/jobs/claim' AND key='claim-l4'"
        ).fetchone()
        receipt = json.loads(saved["response"])
        assert receipt["attempt"]["_deferred"]
        refs = {**(receipt["attempt"]["message"].get("refs") or {}), "reconcile": {"active": [{"id": hidden}]}}
        receipt["attempt"]["message"].update(refs=refs, refs_json=json.dumps(refs))
        c.execute("UPDATE idempotency SET response=? WHERE rowid=?", (json.dumps(receipt), saved["rowid"]))

    ran = []

    def watch(module, name):
        real = getattr(module, name)

        def watched(c, *args, **kwargs):
            ran.append((name, bool(getattr(c, "write_transaction", False))))
            return real(c, *args, **kwargs)

        monkeypatch.setattr(module, name, watched)

    for module, name in ((privacy, "require_payload"), (rooms, "scoped_wake"), (task_context, "for_turn")):
        watch(module, name)
    replayed = post(api, "jobs/claim", {}, token=machine["token"], key="claim-l4")["attempt"]
    assert replayed["id"] == claimed["id"] and "_deferred" not in replayed
    assert hidden not in json.dumps(replayed)
    names = [name for name, _ in ran]
    assert {"require_payload", "scoped_wake"} <= set(names)
    assert names.count("for_turn") <= 1, "the saved answer's task context is built once, with the prompt"
    assert not [name for name, writing in ran if writing], "a replay was checked under the write lock"

    ran.clear()
    again = api.post(path, json=done, headers=headers(machine["token"], key="done-1"))
    assert again.status_code == 200 and again.json() == first.json()
    assert ("require_payload", False) in ran and not [name for name, writing in ran if writing]
    other = api.post(path, json={**done, "text": "Other"}, headers=headers(machine["token"], key="done-1"))
    assert (other.status_code, other.json()["error"]["code"]) == (409, "idempotency_conflict")
    with (
        api.app.state.store.transaction() as c
    ):  # the bot's assignment is renewed: this run is no longer its computer's
        c.execute("UPDATE assignments SET generation=generation+1 WHERE runner_id=?", (machine["runner_id"],))
    refused = api.post(path, json=done, headers=headers(machine["token"], key="done-1"))
    assert refused.status_code == 403 and "Acme's plan" not in refused.text


def test_notes_uses_created_id_index_and_primes_message_checks(api, monkeypatch):
    store = api.app.state.store
    with store.read() as c:
        plan = " ".join(
            str(r[-1])
            for r in c.execute(
                "EXPLAIN QUERY PLAN SELECT n.* FROM notes n ORDER BY n.created_at DESC, n.id DESC LIMIT 50"
            )
        )
    assert "notes_created_id" in plan, plan

    # Create several notes copied from messages and verify attempt_messages is queried O(1) times, not per note.
    tid = members_thread(api, members=("human:ana", "bot:ops"), title="Notes source")
    with store.transaction() as c:
        for k in range(8):
            m = threads.post(c, "human:ana", tid, f"Note message {k}")
            note = H.note_create(c, "human:ana", "bot:ops", f"Copied {k}")
            c.execute("UPDATE notes SET message_id=? WHERE id=?", (m["id"], note["id"]))

    body, sqls = _trace_get(api, monkeypatch, "notes?limit=50")
    assert len(body["notes"]) >= 8
    attempt_msg_reads = [s for s in sqls if "attempt_messages" in s]
    assert len(attempt_msg_reads) <= 2, f"attempt_messages N+1: {len(attempt_msg_reads)}"


def test_bots_batches_control_and_goals_and_cli_passes_fields(api, monkeypatch):
    from clients import hubtools

    # Verify CLI tools pass `?fields=` when calling GET /api/v2/bots.
    calls: list[tuple[str, dict]] = []

    class FakeApi:
        def get(self, path, **params):
            calls.append((path, params))
            if path == "tasks":
                return {"tasks": []}
            return []

    hubtools.BY_NAME["tico_bot_status_list"]["fn"](FakeApi(), {})
    hubtools.BY_NAME["tico_task_list"]["fn"](FakeApi(), {"all": True})
    bot_calls = [params for path, params in calls if path == "bots"]
    assert len(bot_calls) == 2 and all("fields" in p and "task_flow" not in p["fields"] for p in bot_calls), bot_calls

    # Verify GET /api/v2/bots merges bot_control into one query and skips task_flow when excluded by fields=.
    _, full_sql = _trace_get(api, monkeypatch, "bots")
    _, slim_sql = _trace_get(api, monkeypatch, "bots?fields=id,slug,status,draining,claim_scoped")
    control_queries = [s for s in full_sql if "FROM bot_control" in s]
    assert len(control_queries) == 1, f"expected 1 merged bot_control query, got {len(control_queries)}"
    assert len(slim_sql) < len(full_sql), (len(slim_sql), len(full_sql))


def test_pages_scan_uses_small_initial_chunk_and_batches_replacements(api, monkeypatch):
    from backend import file_library
    from backend.tests.helpers.files import turn
    from backend.tests.helpers.pages import page

    _, attempt = turn(api)
    # Publish 3 distinct pages where page 1 and page 2 are replaced by page 3.
    p3 = page(api, attempt, name="new.html", title="New page").json()["page"]
    p1 = page(api, attempt, name="old1.html", title="Old page 1").json()["page"]
    p2 = page(api, attempt, name="old2.html", title="Old page 2").json()["page"]
    for old in (p1, p2):
        r = api.patch(
            f"/api/v2/pages/{old['file_id']}",
            json={"replaced_by": p3["file_id"]},
            headers=headers(attempt["token"]),
        )
        assert r.status_code == 200, r.text

    body, sqls = _trace_get(api, monkeypatch, "pages?limit=10", token="ben-test")
    by_id = {p["file_id"]: p for p in body["pages"]}
    assert by_id[p1["file_id"]]["replaced_by_id"] == p3["file_id"]
    assert by_id[p2["file_id"]]["replaced_by_title"] == "New page"
    # No per-page replacement lookups (`WHERE id=?`) once primed in batch.
    per_row_replaced = [s for s in sqls if "FROM bot_files WHERE id=" in s]
    assert not per_row_replaced, per_row_replaced
    # Initial scan chunk is capped below SCAN_CHUNK (200) for limit=10.
    scan_limits = [s for s in sqls if "FROM pages p JOIN bot_files f" in s and "LIMIT 40" in s]
    assert scan_limits and file_library.SCAN_CHUNK == 200
