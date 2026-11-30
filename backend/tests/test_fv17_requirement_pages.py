"""FV-17 bug 4: a page taken off a document approval (replaced by another page, unlinked, archived or deleted) no longer
counts as submitted: its `requirement_pages` row is marked replaced, so the Jev step stops judging it for the task and
its rounds show it replaced (backend/task_pages.py, backend/file_library.py purge_rows). Synthetic rows only; Jev is
recorded directly, never a model."""

from backend import file_library
from backend import page_verdicts as V
from backend.tests.helpers.api import headers
from backend.tests.test_stage_approvals import SPEC, _attach_second_spec, _flow, _write


def _open_rows(api, tid):
    """{file id: version} of the task's requirement_pages rows not marked replaced, on its open visit."""
    with api.app.state.store.read() as c:
        return {
            r["file_id"]: r["version"]
            for r in c.execute(
                "SELECT p.file_id, p.version FROM requirement_pages p JOIN visits v ON v.id=p.visit_id "
                "WHERE v.task_id=? AND v.left_at IS NULL AND p.replaced_at IS NULL",
                (tid,),
            )
        }


def _waited_on(api, tid, file_id):
    """Whether the Jev step still finds a task waiting on this page's verdict."""
    with api.app.state.store.read() as c:
        page = c.execute(
            "SELECT p.* FROM requirement_pages p JOIN visits v ON v.id=p.visit_id WHERE v.task_id=? AND p.file_id=? "
            "ORDER BY p.created_at DESC LIMIT 1",
            (tid, file_id),
        ).fetchone()
        return bool(V._waiting(c, {"file_id": file_id, "version": page["version"], "rubric_hash": page["rubric_hash"]}))  # pyright: ignore[reportPrivateUsage] - the Jev step's own read


def test_a_page_replaced_on_its_approval_is_marked_replaced(api):
    _, row = _flow(api, "QA report", who_oks="none")
    first = _write(api, row["id"], SPEC, "ana-test", "QA report")
    second = _attach_second_spec(api, row, "rebuilt.html", add=False)
    assert second["attached"]["replaced"] == [f"page:{first['file_id']}@1"]
    assert _open_rows(api, row["id"]) == {second["file_id"]: 1}
    assert not _waited_on(api, row["id"], first["file_id"])


def test_a_page_archived_off_its_approval_is_marked_replaced(api):
    _, row = _flow(api)
    first = _write(api, row["id"], SPEC, "ana-test")
    second = _attach_second_spec(api, row)
    assert _open_rows(api, row["id"]) == {first["file_id"]: 1, second["file_id"]: 1}
    r = api.patch("/api/v2/files/" + second["file_id"], json={"archived": True}, headers=headers())
    assert r.status_code == 200, r.text
    assert _open_rows(api, row["id"]) == {first["file_id"]: 1}
    assert not _waited_on(api, row["id"], second["file_id"])


def test_a_page_unlinked_from_its_approval_is_marked_replaced(api):
    _, row = _flow(api)
    first = _write(api, row["id"], SPEC, "ana-test")
    second = _attach_second_spec(api, row)
    r = api.delete(
        f"/api/v2/pages/{second['file_id']}/links",
        params={"target": "task:" + row["id"], "role": "Spec"},
        headers=headers(),
    )
    assert r.status_code == 200, r.text
    assert _open_rows(api, row["id"]) == {first["file_id"]: 1}
    assert not _waited_on(api, row["id"], second["file_id"])


def test_a_deleted_page_is_marked_replaced_and_its_tasks_list_it_again(api):
    _, row = _flow(api)
    first = _write(api, row["id"], SPEC, "ana-test")
    second = _attach_second_spec(api, row)
    store = api.app.state.store
    with store.transaction() as c:
        mark = c.execute("SELECT coalesce(max(seq), 0) FROM changes").fetchone()[0]
        file_row = c.execute("SELECT * FROM bot_files WHERE id=?", (second["file_id"],)).fetchone()
        file_library.purge_rows(c, "human:ana", file_row)
    assert _open_rows(api, row["id"]) == {first["file_id"]: 1}
    assert not _waited_on(api, row["id"], second["file_id"])
    with store.read() as c:
        listed = c.execute(
            "SELECT subject_id FROM changes WHERE seq>? AND topic='tasks' AND kind='files' AND ref=?",
            (mark, second["file_id"]),
        ).fetchall()
    assert {r[0] for r in listed} == {row["id"]}


def test_a_deleted_page_on_a_plain_page_requirement_is_marked_replaced(company):
    """A page attached to a requirement with no document role has no task link for submit_linked to follow: its row
    is marked replaced by the delete itself."""
    from backend import task_pages as P
    from backend.blobs import Blobs
    from backend.tests.helpers import engine as X
    from backend.tests.helpers.page_requirement import _page, _pipeline, _task, _v

    company.blobs = Blobs(company.settings)
    with company.transaction() as c:
        for slug in ("writer", "manager"):
            X.bot(c, slug)
        _pipeline(c)
        row = _task(c)
        fid, _ = _page(c, company)
        P.attach(c, row["id"], "Spec page", "page:" + fid, "bot:writer", seen_version=_v(c, row))
        file_library.purge_rows(c, "human:ana", c.execute("SELECT * FROM bot_files WHERE id=?", (fid,)).fetchone())
        left = c.execute("SELECT replaced_at FROM requirement_pages WHERE file_id=?", (fid,)).fetchall()
    assert [r[0] is not None for r in left] == [True]


def test_deleting_the_page_that_failed_moves_the_task_on_the_one_that_passed(api):
    """Two pages on an approval the decision model decides alone: one passed, one did not. Deleting the one that did
    not leaves the approval met, and the task moves on in the same write."""
    from backend import task_engine as E
    from backend.tests.test_stage_approvals import _say_on

    _, row = _flow(api, "QA report", who_oks="none")
    first = _write(api, row["id"], SPEC, "ana-test", "QA report")
    second = _attach_second_spec(api, row, "second.html")
    _say_on(api, row["id"], first["file_id"], "met")
    _say_on(api, row["id"], second["file_id"], "not_met")
    store = api.app.state.store
    with store.transaction() as c:
        assert E.task(c, row["id"])["stage_id"] != "approvals-build"
        file_row = c.execute("SELECT * FROM bot_files WHERE id=?", (second["file_id"],)).fetchone()
        file_library.purge_rows(c, "human:ana", file_row)
        assert E.task(c, row["id"])["stage_id"] == "approvals-build"
