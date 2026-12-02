"""A task list page reads its rows once: the turn and late columns take them from the page's own read."""

from backend import hubdb, hubdb_reads
from backend.tests.helpers import engine as X
from backend.tests.helpers.status_reads import page


def test_task_list_page_reads_its_tasks_once_and_answers_the_same(api, monkeypatch):
    # TIDY, Nov 19: GET /api/v2/tasks read its 500 rows, then waiting_on.prime read the same 500 rows again for each
    # row's turn (SELECT * FROM tasks WHERE id IN json_each), 0.7-1.3 s of a busy server. The page's read now serves
    # the engine's one-task reads of them.
    store = api.app.state.store
    with store.transaction() as c:
        X.bot(c, "builder", computer=False)
        X.pipeline(c)
        for k in range(12):
            X.new_task(c, X.ANA, f"Open task {k}", assignee="bot:builder" if k % 2 else X.ANA)
    for path in ("/api/v2/tasks?status=open", "/api/v2/tasks?status=open&sort=finished"):
        page(api, monkeypatch, path)  # warm: the table checks each connection keeps
        kept, statements = page(api, monkeypatch, path)
        reread = [sql for sql in statements_of(api, monkeypatch, path) if rereads_tasks(sql)]
        assert len(kept["tasks"]) == 12 and reread == [], (path, reread)
        with monkeypatch.context() as patched:
            # The page's rows kept for no one-task read.
            patched.setattr(hubdb, "_kept_task_rows", lambda conn, found, partial=False: [dict(r) for r in found])
            plain, more = page(api, monkeypatch, path)
            assert any(rereads_tasks(sql) for sql in statements_of(api, monkeypatch, path)), (
                "the control reads the rows again"
            )
        assert {k: v for k, v in plain.items() if k != "cursor"} == {k: v for k, v in kept.items() if k != "cursor"}
        assert more > statements


def test_a_list_page_reads_no_task_text_it_never_shows_and_answers_the_same(api, monkeypatch):
    # TIDY, Dec 1: GET /api/v2/tasks read `SELECT *` of every row on the page, each task's checkpoint (up to a page of
    # text) and body with it, then dropped both: 13,610 s a day in that one read. A brief page drops the criteria too.
    from backend import task_list_routes

    store = api.app.state.store
    with store.transaction() as c:
        X.bot(c, "builder", computer=False)
        X.pipeline(c)
        for k in range(6):
            task = X.new_task(c, X.ANA, f"Open task {k}", assignee="bot:builder" if k % 2 else X.ANA)
            c.execute(
                "UPDATE tasks SET checkpoint=?, acceptance=? WHERE id=?",
                ("Where I am. " * 500, '[{"text": "It ships"}]', task["id"]),
            )
    for path, left in (
        ("/api/v2/tasks?status=open", ("body", "checkpoint")),
        ("/api/v2/tasks?status=open&brief=true", ("body", "checkpoint", "acceptance")),
        ("/api/v2/tasks?status=open&sort=finished", ("body", "checkpoint")),
    ):
        page(api, monkeypatch, path)  # warm: the table checks each connection keeps
        slim, _ = page(api, monkeypatch, path)
        reads = [sql for sql in statements_of(api, monkeypatch, path) if " FROM tasks tasks" in sql]
        assert reads and all(f'"{column}"' not in sql and "SELECT *" not in sql for sql in reads for column in left)
        with monkeypatch.context() as patched:
            patched.setattr(task_list_routes, "LIST_LEAVE_OUT", ())
            patched.setattr(hubdb_reads, "_task_columns", lambda conn, leave_out: "*")
            whole, _ = page(api, monkeypatch, path)
        assert len(slim["tasks"]) == 6
        assert {k: v for k, v in slim.items() if k != "cursor"} == {k: v for k, v in whole.items() if k != "cursor"}
        assert ("acceptance_criteria" in slim["tasks"][0]) == ("acceptance" not in left)


def rereads_tasks(sql):
    """A read of task rows by id: all columns, or the waits' slim columns (waiting_on.SLIM_TASK_COLUMNS)."""
    return sql.startswith("SELECT ") and " FROM tasks WHERE id" in sql


def statements_of(api, monkeypatch, path):
    """The statements one read of `path` runs, as text."""
    import contextlib

    from backend.tests.helpers.api import headers
    from backend.tests.helpers.statement_scope import measuring, recorder

    store, seen = api.app.state.store, []
    with monkeypatch.context() as patched:

        def traced(opened=store.read_transaction):
            @contextlib.contextmanager
            def borrowed():
                with opened() as c:
                    c.set_trace_callback(recorder(seen))
                    try:
                        yield c
                    finally:
                        c.set_trace_callback(None)

            return borrowed()

        patched.setattr(store, "read_transaction", traced)
        with measuring(seen):
            assert api.get(path, headers=headers("ana-test")).status_code == 200
    return [" ".join(sql.split()) for sql in seen]
