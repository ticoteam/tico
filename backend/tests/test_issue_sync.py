"""Two-way issue sync, wave B0 (backend/issue_sync.py): the pair tables' uniqueness, a person's consent through a preview,
the refusals before any pair is made, and the changes that end a pair in their own transaction (unlink, delete, merge,
a Counsel scrub, an HTML file published as a page under a Counsel read, a removed connection) and pass it on when its
owner is gone."""

import json
import sqlite3

import pytest

from backend import counsel
from backend import issue_sync as S
from backend.auth import Identity
from backend.store import H, Problem
from backend.tests.helpers.api import headers, post
from backend.tests.helpers.credentials import setup

SITE = "acme.atlassian.net"
ISSUE = f"https://{SITE}/browse/HM-12"
TOKEN = "jira-synthetic-acme-5566778899"


def _store(api):
    return api.app.state.store


def _tool(api, name="Jira Acme", record=True):
    """A Jira connection on SITE with a read and write key; a record integration unless `record` is False."""
    made = post(api, "api-tools", {"name": name, "base_url": f"https://{SITE}", "auth_scheme": "basic_password"})
    key = {"name": "Jira key", "value": TOKEN, "username": "ops@acme.example", "access_level": "read_write"}
    post(api, f"api-tools/{made['id']}/keys", key)
    if record:
        r = api.patch(f"/api/v2/api-tools/{made['id']}", json={"record_owner": "outside"}, headers=headers("ana-test"))
        assert r.status_code == 200, r.text
    return made["id"]


def _grant(api, tool, subject, level="read_write"):
    with _store(api).transaction() as c:
        key = c.execute("SELECT id FROM credentials WHERE tool_id=?", (tool,)).fetchone()[0]
        api.app.state.vault.grant(c, Identity("human:ana", "owner", "ana@acme.example"), key, subject)
        c.execute(
            "UPDATE credential_grants SET access_level=? WHERE credential_id=? AND subject=? AND revoked_at IS NULL",
            (level, key, subject),
        )


@pytest.fixture
def jira(api):
    """One Jira record integration Ben may write through, and a pipeline Eng (Build, Review) for its status maps."""
    from backend.tests.helpers.engine import pipeline

    setup(api)
    with _store(api).transaction() as c:
        pipeline(
            c, "eng", "Eng", stages=({"name": "Build", "owner": "assignee"}, {"name": "Review", "owner": "assignee"})
        )
    tool = _tool(api)
    _grant(api, tool, "human:ben")
    return tool


def _task(api, title="Fix the login page", token="ben-test", url=ISSUE, connection=None, **more):
    task = post(api, "tasks", {"owner": "ops", "title": title, "body": "Login fails.", **more}, token=token)
    links = post(api, f"tasks/{task['id']}/links", {"url": url, "connection_id": connection}, token=token)["links"]
    return task["id"], next(link["id"] for link in links if link["url"] == url)


def _sync(api, tid, lid, token="ben-test", **body):
    return api.post(f"/api/v2/tasks/{tid}/links/{lid}/sync", json=body, headers=headers(token))


def _consent(api, tid, lid, token="ben-test", **more):
    preview = _sync(api, tid, lid, token, dry_run=True, **more)
    assert preview.status_code == 200, preview.text
    done = _sync(api, tid, lid, token, consent_hash=preview.json()["preview"]["consent_hash"], **more)
    assert done.status_code == 200, done.text
    return done.json()["pair"]


def _pairs(api, tid):
    with _store(api).read() as c:
        return [
            dict(r) for r in c.execute("SELECT * FROM issue_sync_pairs WHERE task_id=? ORDER BY generation", (tid,))
        ]


def _map(api, jira, rows=None, token="ana-test"):
    stages = ["eng-build", "eng-review"]
    rows = rows or [
        {"stage_id": stages[0], "status_id": "1", "status_name": "To Do", "inbound": True, "outbound": True}
    ]
    body = {"pipeline_id": "eng", "provider": "jira", "connection_id": jira, "rows": rows}
    r = api.post("/api/v2/issue-sync/maps", json=body, headers=headers(token))
    return r, stages


# ----------------------------------------------------------------------------- the tables


def test_one_live_pair_per_task_and_per_issue_across_connections_and_a_detached_one_frees_both(api):
    def pair(c, pid, task, connection, state="active", generation=1):
        c.execute(
            "INSERT INTO issue_sync_pairs(id, task_id, provider, connection_id, tenant_id, external_id, state, "
            "generation, owner, consented_at, consent_hash, created_at) VALUES (?,?,'jira',?,?,'HM-12',?,?,"
            "'human:ben','2026-11-30','h','2026-11-30')",
            (pid, task, connection, SITE, state, generation),
        )

    with _store(api).transaction() as c:
        pair(c, "p1", "t1", "jira-a")
        with pytest.raises(sqlite3.IntegrityError):
            pair(c, "p2", "t2", "jira-b")  # the same issue through a second connection on its site
        c.execute("UPDATE issue_sync_pairs SET external_id='HM-13' WHERE id='p1'")
        pair(c, "p2", "t2", "jira-b")
        with pytest.raises(sqlite3.IntegrityError):
            c.execute("UPDATE issue_sync_pairs SET task_id='t1' WHERE id='p2'")  # a second live pair on one task
        c.execute("UPDATE issue_sync_pairs SET state='detached' WHERE id='p2'")
        pair(c, "p3", "t2", "jira-a", generation=2)  # detached frees the task and the issue
        pair(c, "p4", "t3", "jira-b", state="detached")
        pair(c, "p5", "t4", "jira-b", state="detached")


def test_a_status_map_maps_one_stage_out_and_one_status_in(api):
    with _store(api).transaction() as c:
        c.execute(
            "INSERT INTO issue_sync_maps(id, pipeline_id, provider, connection_id, created_by, updated_at) "
            "VALUES ('m', 'eng', 'jira', 'jira-a', 'human:ana', '2026-11-30')"
        )
        row = "INSERT INTO issue_sync_map_rows(map_id, stage_id, status_id, inbound, outbound) VALUES ('m',?,?,?,?)"
        c.execute(row, ("build", "1", 1, 1))
        c.execute(row, ("review", "1", 0, 1))  # a second stage may map out to the same status
        c.execute(row, ("build", "2", 1, 0))  # and a second status may map in to the same stage
        with pytest.raises(sqlite3.IntegrityError):
            c.execute(row, ("build", "3", 0, 1))
        with pytest.raises(sqlite3.IntegrityError):
            c.execute(row, ("qa", "2", 1, 0))


def test_the_migration_adds_no_trigger(api):
    with _store(api).read() as c:
        triggers = c.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger' AND sql LIKE '%issue_sync%'"
        ).fetchall()
    assert triggers == []


# ----------------------------------------------------------------------------- consent


def test_a_preview_names_both_audiences_and_offers_only_the_title_without_a_status_map(api, jira):
    tid, lid = _task(api, connection=jira, private=True)
    r = _sync(api, tid, lid, dry_run=True)
    assert r.status_code == 200, r.text
    view = r.json()["preview"]
    assert view["provider"] == "jira" and view["tenant_id"] == SITE and view["external_id"] == "HM-12"
    assert view["readers"]["tico"]["private"] is True and "human:ben" in view["readers"]["tico"]["readers"]
    assert view["readers"]["outside"] == {
        "provider": "jira",
        "site": SITE,
        "scope": "HM",
        "estimate": True,
        "who": "everyone who can see this issue's project on its site",
    }
    assert view["fields"] == ["title"] and view["status_locked"] == "no_status_map"
    assert view["start"]["title"] == {"tico": "Fix the login page", "remote": None, "differs": None}
    assert _pairs(api, tid) == []  # a preview writes nothing


def test_with_a_status_map_both_fields_sync_and_a_starting_difference_waits_on_the_owner(api, jira):
    made, stages = _map(api, jira)
    assert made.status_code == 200, made.text
    tid, lid = _task(api, connection=jira, pipeline="eng")
    from backend.item_sources import jira as JS

    asked = []

    def read(url, headers, params, seconds):  # Jira at the network edge: the issue as its read gets it
        asked.append(params["fields"])
        status = {"name": "To Do", "statusCategory": {"key": "new"}}
        return 200, {
            "fields": {"summary": "Login is broken", "status": status, "updated": "2026-11-30T10:00:00.000+0000"}
        }

    assert JS.refresh(_store(api), api.app.state.vault, sender=read) == 1
    assert "summary" in asked[0].split(",")
    view = _sync(api, tid, lid, dry_run=True).json()["preview"]
    assert view["fields"] == ["title", "status"] and view["status_locked"] is None
    assert view["map_id"] == made.json()["map"]["id"]
    assert view["start"]["title"]["differs"] is True and view["start"]["status"]["differs"] is False
    pair = _consent(api, tid, lid)
    assert pair["generation"] == 1 and pair["owner"] == "human:ben" and pair["state"] == "active"
    assert pair["consent_hash"] == view["consent_hash"] and pair["consented_at"] and pair["map_id"] == view["map_id"]
    fields = {f["field"]: f for f in pair["fields"]}
    assert fields["title"]["state"] == "conflict" and fields["title"]["needs_owner"] == 1
    # The status's baseline is both sides that agreed: the stage, and the status by id (this read named none).
    assert fields["status"]["state"] == "synced" and fields["status"]["shown"] == "matching"
    assert json.loads(fields["status"]["base"]) == {"stage": "eng-build", "status": ""}


def test_an_open_task_hears_when_its_sync_waits_on_its_owner_pauses_or_stops(api, jira):
    # The task view reads its pair under its own key, which the task's row leaves out: each change to what that view
    # shows (a hold put or answered, a pause, a stop) is a `sync` change on the task's stream.
    assert _map(api, jira)[0].status_code == 200
    tid, lid = _task(api, connection=jira, pipeline="eng")
    from backend.item_sources import jira as JS

    def read(url, headers, params, seconds):
        status = {"name": "To Do", "statusCategory": {"key": "new"}}
        return 200, {
            "fields": {"summary": "Login is broken", "status": status, "updated": "2026-11-30T10:00:00.000+0000"}
        }

    assert JS.refresh(_store(api), api.app.state.vault, sender=read) == 1

    def heard():
        with _store(api).read() as c:
            sql = "SELECT COUNT(*) FROM changes WHERE topic='tasks' AND kind='sync' AND subject_id=?"
            return c.execute(sql, (tid,)).fetchone()[0]

    assert heard() == 0
    pair = _consent(api, tid, lid)  # on, and the titles differ: the title waits on Ben
    assert heard() == 2
    waited = api.post(
        f"/api/v2/tasks/{tid}/sync/resolve", json={"field": "title", "choice": "wait"}, headers=headers("ben-test")
    )
    assert waited.status_code == 200, waited.text
    assert heard() == 3
    with _store(api).transaction() as c:
        assert S.pause(c, pair["id"], "The connection was lost")
    assert heard() == 4
    assert api.delete(f"/api/v2/tasks/{tid}/links/{lid}/sync", headers=headers("ben-test")).status_code == 200
    assert heard() == 5


def test_a_sent_value_that_lands_is_heard_and_a_turn_that_changes_nothing_is_quiet(api, jira):
    tid, lid = _task(api, connection=jira)
    pair = _consent(api, tid, lid)

    def heard():
        with _store(api).read() as c:
            sql = "SELECT COUNT(*) FROM changes WHERE topic='tasks' AND kind='sync' AND subject_id=?"
            return c.execute(sql, (tid,)).fetchone()[0]

    with _store(api).transaction() as c:
        row = dict(c.execute("SELECT * FROM issue_sync_pairs WHERE id=?", (pair["id"],)).fetchone())
        c.execute("UPDATE issue_sync_fields SET state='pending' WHERE pair_id=? AND field='title'", (pair["id"],))
    before = heard()
    with _store(api).transaction() as c:  # the write landed: the task stops showing "sending"
        S._settle(c, row, "title", "Fix the login page", "Fix the login page", "Fix the login page")
    assert heard() == before + 1
    with _store(api).transaction() as c:  # both sides agree again on a later turn: nothing to tell
        S._settle(c, row, "title", "Fix the login page", "Fix the login page", "Fix the login page")
    assert heard() == before + 1


def test_a_status_hold_names_the_stage_and_the_tracker_s_status_a_person_picks_between(api, jira):
    assert _map(api, jira)[0].status_code == 200
    tid, lid = _task(api, connection=jira, pipeline="eng")
    pair = _consent(api, tid, lid)
    with _store(api).transaction() as c:
        row = c.execute("SELECT * FROM issue_sync_pairs WHERE id=?", (pair["id"],)).fetchone()
        detail = {"local": "eng-review", "remote": "1", "target": S.DONE}
        S._hold(c, dict(row), "status", "conflict", "The status changed on both sides", detail)
        S._hold(c, dict(row), "title", "conflict", "The title changed on both sides", {"local": "a", "remote": "b"})
        view = S.pair_view(c, pair["id"])
    fields = {f["field"]: f for f in view["fields"]}
    assert fields["status"]["hold"]["names"] == {"local": "Review", "remote": "To Do", "target": "Finish task"}
    assert "names" not in fields["title"]["hold"]  # a title is its own name
    with _store(
        api
    ).transaction() as c:  # a status the map does not name, a stage gone: no name, the screen says the id
        S._hold(
            c, dict(row), "status", "conflict", "The status changed on both sides", {"local": "gone", "remote": "77"}
        )
        view = S.pair_view(c, pair["id"])
    assert {f["field"]: f for f in view["fields"]}["status"]["hold"]["names"] == {}
    from backend.item_sources import jira as JS

    def read(url, headers, params, seconds):  # the issue's own status as Jira gives it, which the map does not name
        status = {"id": "77", "name": "In Review", "statusCategory": {"key": "indeterminate"}}
        return 200, {
            "fields": {"summary": "Fix the login page", "status": status, "updated": "2026-11-30T10:00:00.000+0000"}
        }

    assert JS.refresh(_store(api), api.app.state.vault, sender=read) == 1
    with _store(api).read() as c:
        view = S.pair_view(c, pair["id"])
    assert {f["field"]: f for f in view["fields"]}["status"]["hold"]["names"] == {"remote": "In Review"}


def test_an_answer_is_to_the_hold_shown_and_a_newer_one_is_shown_before_it_is_answered(api, jira):
    tid, lid = _task(api, connection=jira)
    from backend.item_sources import jira as JS

    said = {"title": "Login is broken"}

    def read(url, headers, params, seconds):
        status = {"name": "To Do", "statusCategory": {"key": "new"}}
        return 200, {"fields": {"summary": said["title"], "status": status, "updated": "2026-11-30T10:00:00.000+0000"}}

    assert JS.refresh(_store(api), api.app.state.vault, sender=read) == 1
    pair = _consent(api, tid, lid)  # the titles differ: Ben picks one
    shown = {f["field"]: f for f in pair["fields"]}["title"]["hold"]
    assert shown["detail"]["remote"] == "Login is broken" and shown["seen"]

    def heard():
        with _store(api).read() as c:
            sql = "SELECT COUNT(*) FROM changes WHERE topic='tasks' AND kind='sync' AND subject_id=?"
            return c.execute(sql, (tid,)).fetchone()[0]

    before = heard()
    with _store(api).transaction() as c:  # the issue's title changes again while Ben looks at the first one
        hold = dict(
            c.execute("SELECT * FROM issue_sync_holds WHERE pair_id=? AND field='title'", (pair["id"],)).fetchone()
        )
        S._observed(c, pair["id"], "title", hold, {"remote": "Login is broken on Safari"})
    assert heard() == before + 1  # the open task reads the hold again
    answer = {"field": "title", "choice": "keep_external", "seen": shown["seen"]}
    stale = api.post(f"/api/v2/tasks/{tid}/sync/resolve", json=answer, headers=headers("ben-test"))
    assert stale.status_code == 409 and stale.json()["error"]["code"] == "hold_changed", stale.text
    with _store(api).read() as c:
        task = c.execute("SELECT title FROM tasks WHERE id=?", (tid,)).fetchone()
    assert task["title"] == "Fix the login page"  # nothing was applied
    now = {f["field"]: f for f in S_view(api, pair["id"])["fields"]}["title"]["hold"]
    assert now["detail"]["remote"] == "Login is broken on Safari" and now["seen"] != shown["seen"]
    fresh = api.post(
        f"/api/v2/tasks/{tid}/sync/resolve", json={**answer, "seen": now["seen"]}, headers=headers("ben-test")
    )
    assert fresh.status_code == 200, fresh.text


def test_an_answer_to_a_stopped_pair_s_hold_does_not_act_on_a_new_pair_with_the_same_hold(api, jira):
    tid, lid = _task(api, connection=jira)
    from backend.item_sources import jira as JS

    def read(url, headers, params, seconds):
        status = {"name": "To Do", "statusCategory": {"key": "new"}}
        return 200, {
            "fields": {"summary": "Login is broken", "status": status, "updated": "2026-11-30T10:00:00.000+0000"}
        }

    assert JS.refresh(_store(api), api.app.state.vault, sender=read) == 1
    old = _consent(api, tid, lid)  # the titles differ: Ben sees the hold, then the sync stops and starts again
    seen = {f["field"]: f for f in old["fields"]}["title"]["hold"]["seen"]
    assert api.delete(f"/api/v2/tasks/{tid}/links/{lid}/sync", headers=headers("ben-test")).status_code == 200
    new = _consent(api, tid, lid)
    assert new["id"] != old["id"]
    shown = {f["field"]: f for f in new["fields"]}["title"]["hold"]
    assert shown["detail"]["remote"] == "Login is broken"  # the same hold, word for word, on the new pair
    answer = {"field": "title", "choice": "keep_tico", "seen": seen}
    stale = api.post(f"/api/v2/tasks/{tid}/sync/resolve", json=answer, headers=headers("ben-test"))
    assert stale.status_code == 409 and stale.json()["error"]["code"] == "hold_changed", stale.text
    assert shown["seen"] != seen


def S_view(api, pair_id):
    with _store(api).read() as c:
        return S.pair_view(c, pair_id)


def test_a_status_mapped_by_id_alone_starts_the_same_as_jira_s_status_with_that_id(api, jira):
    _map(api, jira, rows=[{"stage_id": "eng-build", "status_id": "1", "inbound": True, "outbound": True}])
    tid, lid = _task(api, connection=jira, pipeline="eng")
    from backend.item_sources import jira as JS

    def read(url, headers, params, seconds):
        status = {"id": "1", "name": "To Do", "statusCategory": {"key": "new"}}
        return 200, {"fields": {"summary": "Fix the login page", "status": status, "updated": "2026-11-30T10:00:00Z"}}

    assert JS.refresh(_store(api), api.app.state.vault, sender=read) == 1
    assert _sync(api, tid, lid, dry_run=True).json()["preview"]["start"]["status"]["differs"] is False
    fields = {f["field"]: f for f in _consent(api, tid, lid)["fields"]}
    assert fields["status"]["state"] == "synced" and fields["status"]["needs_owner"] == 0


def test_consent_is_to_the_preview_shown(api, jira):
    tid, lid = _task(api, connection=jira)
    shown = _sync(api, tid, lid, dry_run=True).json()["preview"]["consent_hash"]
    post(api, f"tasks/{tid}", {"title": "Fix the sign-in page"}, token="ben-test")  # the title changed since
    r = _sync(api, tid, lid, consent_hash=shown)
    assert r.status_code == 409 and r.json()["error"]["code"] == "preview_changed"
    assert _sync(api, tid, lid).json()["error"]["code"] == "preview_changed"  # no hash, no consent
    assert _pairs(api, tid) == []


def test_a_change_to_the_status_map_rules_needs_a_new_preview(api, jira):
    made, stages = _map(api, jira)
    tid, lid = _task(api, connection=jira, pipeline="eng")
    shown = _sync(api, tid, lid, dry_run=True).json()["preview"]
    assert [r["status_id"] for r in shown["map_rules"]] == ["1"]
    rows = [
        {"stage_id": stages[0], "status_id": "1", "status_name": "To Do", "outbound": True},  # Build still sends To Do
        {"stage_id": stages[1], "status_id": "1", "status_name": "To Do", "inbound": True},  # To Do now moves to Review
    ]
    mid = made.json()["map"]["id"]
    assert (
        api.put(f"/api/v2/issue-sync/maps/{mid}", json={"rows": rows}, headers=headers("ana-test")).status_code == 200
    )
    now = _sync(api, tid, lid, dry_run=True).json()["preview"]
    assert now["map_id"] == shown["map_id"] and now["start"] == shown["start"]  # what is shown at the start is the same
    r = _sync(api, tid, lid, consent_hash=shown["consent_hash"])
    assert r.status_code == 409 and r.json()["error"]["code"] == "preview_changed"


def test_title_only_is_its_own_preview_and_keeps_the_status_off(api, jira):
    _map(api, jira)
    tid, lid = _task(api, connection=jira, pipeline="eng")
    both = _sync(api, tid, lid, dry_run=True).json()["preview"]
    title = _sync(api, tid, lid, dry_run=True, title_only=True).json()["preview"]
    assert both["fields"] == ["title", "status"] and title["fields"] == ["title"]
    assert title["status_locked"] == "title_only" and title["consent_hash"] != both["consent_hash"]
    for shown, title_only in ((both["consent_hash"], True), (title["consent_hash"], False)):  # a preview of the other
        r = _sync(api, tid, lid, consent_hash=shown, title_only=title_only)
        assert r.status_code == 409 and r.json()["error"]["code"] == "preview_changed"
    pair = _consent(api, tid, lid, title_only=True)
    assert pair["map_id"] is None
    fields = {f["field"]: f for f in pair["fields"]}
    assert fields["title"]["state"] == "pending" and fields["status"] == {
        "field": "status",
        "base": None,
        "state": "off",
        "reason": "title_only",
        "needs_owner": 0,
        "action_id": None,
        "shown": "off",
        "line": "",
    }


def test_release_closeout_owns_the_status_of_the_issue_a_task_was_filed_for(api, jira):
    _map(api, jira)
    tid, lid = _task(api, connection=jira)
    with _store(api).transaction() as c:
        c.execute("UPDATE task_links SET is_primary=1 WHERE id=?", (lid,))
    view = _sync(api, tid, lid, dry_run=True).json()["preview"]
    assert view["fields"] == ["title"] and view["status_locked"] == "release_closeout"


def test_a_detached_pair_lets_the_task_consent_again_with_the_next_generation(api, jira):
    tid, lid = _task(api, connection=jira)
    shown = _sync(api, tid, lid, dry_run=True).json()["preview"]
    assert shown["generation"] == 1
    first = _sync(api, tid, lid, consent_hash=shown["consent_hash"]).json()["pair"]
    stopped = api.delete(f"/api/v2/tasks/{tid}/links/{lid}/sync", headers=headers("ben-test"))
    assert stopped.status_code == 200, stopped.text
    assert stopped.json()["pair"]["state"] == "detached" and stopped.json()["pair"]["detached_reason"] == "stopped"
    again = _sync(api, tid, lid, consent_hash=shown["consent_hash"])  # the stop ended that consent too
    assert again.status_code == 409 and again.json()["error"]["code"] == "preview_changed"
    second = _consent(api, tid, lid)
    assert [p["generation"] for p in _pairs(api, tid)] == [2, 3] and second["id"] != first["id"]
    other, other_link = _task(api, title="Another task on it", connection=jira, url=f"https://{SITE}/browse/HM-12?x=1")
    assert _sync(api, other, other_link, dry_run=True).json()["error"]["code"] == "issue_already_paired"


# ----------------------------------------------------------------------------- refusals


def test_a_counsel_page_copy_never_syncs(api, jira):
    tid, lid = _task(api, connection=jira)
    with _store(api).transaction() as c:
        c.execute(
            "INSERT INTO bot_files(id, bot_id, scope, identity, title, kind, mime, locator, current_version, "
            "first_activity_at, last_activity_at) VALUES ('terms', 'ops', 'bot', 'terms', 'Terms', 'page', "
            "'text/html', 'tico_blob', 1, '2026-11-30', '2026-11-30')"
        )
        c.execute("INSERT INTO pages(file_id, created_at, updated_at) VALUES ('terms', '2026-11-30', '2026-11-30')")
        c.execute(
            "INSERT INTO rule_reads(task_id, file_id, version, requested_by, created_at) "
            "VALUES (?, 'terms', 1, 'human:ben', '2026-11-30')",
            (tid,),
        )
        assert counsel.page_copies(c).get(tid)
    r = _sync(api, tid, lid, dry_run=True)
    assert r.status_code == 409 and r.json()["error"]["code"] == "counsel_page_copy"


@pytest.mark.parametrize("held", ["no_record_owner", "bot_held_key", "personal_key"])
def test_only_a_company_record_integration_syncs(api, held):
    setup(api)
    tool = _tool(api, record=held != "no_record_owner")
    _grant(api, tool, "human:ben")
    with _store(api).transaction() as c:
        if held == "bot_held_key":
            c.execute("UPDATE credentials SET holder='bot:ops' WHERE tool_id=?", (tool,))
        if held == "personal_key":
            c.execute("UPDATE tools SET created_by='bot:ops' WHERE id=?", (tool,))  # a bot's own connection
    tid, lid = _task(api, connection=tool)
    r = _sync(api, tid, lid, dry_run=True)
    assert r.status_code == 422 and r.json()["error"]["code"] == "record_integration"


def test_syncing_needs_task_authority_connection_write_and_a_person(api, jira):
    tid, lid = _task(api, connection=jira)
    stranger = _sync(api, tid, lid, token="cara-test", dry_run=True)  # neither a party nor a mover
    assert stranger.status_code in (403, 404) and stranger.json()["error"]["code"] in ("forbidden", "not_found")
    mine, mine_link = _task(api, title="Cara's own task", token="cara-test", connection=jira, url=ISSUE + "?c=1")
    r = _sync(api, mine, mine_link, token="cara-test", dry_run=True)  # her task, but no write on the connection
    assert r.status_code == 403 and "Read and write" in r.json()["error"]["detail"]
    _grant(api, jira, "human:cara", "read")
    assert _sync(api, mine, mine_link, token="cara-test", dry_run=True).status_code == 403
    _grant(api, jira, "human:cara")
    assert _sync(api, mine, mine_link, token="cara-test", dry_run=True).status_code == 200
    stranger = _sync(api, tid, lid, token="cara-test", dry_run=True)  # she may write through it, not edit Ben's task
    assert stranger.status_code == 403 and "edit and move" in stranger.json()["error"]["detail"]
    from backend.tests.helpers.api import runner, assign, ready, claim

    machine = runner(api, "ana")
    assign(api, machine, "ops")
    ready(api, machine, ["ops"])
    post(api, "chat/ops", {"text": "Sync it"}, "ben-test")
    attempt = claim(api, machine, "ops")
    bot = _sync(api, tid, lid, token=attempt["token"], dry_run=True)
    assert bot.status_code == 403 and bot.json()["error"]["detail"] == S.NOT_A_PERSON


@pytest.mark.parametrize(
    "acting",
    [
        {"role": "bot"},
        {"via": "assistant"},
        {"task_actor": "bot:assistant"},
        {"support": "app"},
        {"view": "view-1"},
    ],
)
def test_only_a_person_signed_in_as_themselves_consents(acting):
    assert S.person(Identity("human:ben", "human")) == "human:ben"
    who = Identity("human:ben", acting.pop("role", "human"), **acting)
    with pytest.raises(Problem) as refused:
        S.person(who)
    assert (refused.value.status, refused.value.detail) == (403, S.NOT_A_PERSON)


def test_a_link_on_another_site_than_its_connection_is_refused(api, jira):
    tid, lid = _task(api, connection=jira)
    with _store(api).transaction() as c:
        c.execute("UPDATE tools SET base_url='https://globex.atlassian.net', sites=NULL WHERE id=?", (jira,))
    r = _sync(api, tid, lid, dry_run=True)
    assert r.status_code == 409 and r.json()["error"]["code"] == "tenant_mismatch"


def test_a_task_or_an_issue_already_paired_is_refused(api, jira):
    second = _tool(api, "Jira Acme again")
    _grant(api, second, "human:ben")
    tid, lid = _task(api, connection=jira)
    _consent(api, tid, lid)
    other = post(
        api, f"tasks/{tid}/links", {"url": f"https://{SITE}/browse/HM-40", "connection_id": jira}, token="ben-test"
    )
    other_link = next(link["id"] for link in other["links"] if link["url"].endswith("HM-40"))
    assert _sync(api, tid, other_link, dry_run=True).json()["error"]["code"] == "already_paired"
    twin, twin_link = _task(api, title="The same issue elsewhere", connection=second)
    r = _sync(api, twin, twin_link, dry_run=True)  # the same issue through the site's second connection
    assert r.status_code == 409 and r.json()["error"]["code"] == "issue_already_paired"


def test_a_plain_link_is_not_an_issue(api, jira):
    tid, lid = _task(api, url="https://acme.example/specs/login")
    r = _sync(api, tid, lid, dry_run=True)
    assert r.status_code == 422 and r.json()["error"]["code"] == "not_an_issue"


# ----------------------------------------------------------------------------- what ends a pair


def _detached(api, pair_id):
    with _store(api).read() as c:
        return dict(c.execute("SELECT * FROM issue_sync_pairs WHERE id=?", (pair_id,)).fetchone())


def test_unlinking_detaches_and_raises_the_generation(api, jira):
    tid, lid = _task(api, connection=jira)
    pair = _consent(api, tid, lid)
    post(api, f"tasks/{tid}/links", {"remove": lid}, token="ben-test")
    after = _detached(api, pair["id"])
    assert after["state"] == "detached" and after["detached_reason"] == "unlinked" and after["generation"] == 2
    assert after["link_id"] is None and after["detached_at"]


def test_deleting_the_task_detaches_and_a_restore_does_not_bring_the_sync_back(api, jira):
    tid, lid = _task(api, connection=jira)
    pair = _consent(api, tid, lid)
    assert post(api, f"tasks/{tid}/delete", {}, token="ana-test") == {"deleted": tid}
    assert _detached(api, pair["id"])["detached_reason"] == "task_deleted"
    post(api, f"tasks/{tid}/restore", {}, token="ana-test")
    with _store(api).read() as c:
        assert c.execute("SELECT 1 FROM task_links WHERE id=?", (lid,)).fetchone()  # the link came back
        assert S.live_pair(c, tid) is None


def test_a_merge_detaches_the_merged_away_task_and_the_kept_task_inherits_no_consent(api, jira):
    gone, link = _task(api, connection=jira)
    pair = _consent(api, gone, link)
    kept = post(api, "tasks", {"owner": "ops", "title": "Login page work", "body": "Same."}, token="ben-test")["id"]
    r = api.post(f"/api/v2/tasks/{gone}/merge", json={"into": kept}, headers=headers("ben-test"))
    assert r.status_code == 200, r.text
    assert _detached(api, pair["id"])["detached_reason"] == "merged"
    with _store(api).read() as c:
        copied = c.execute("SELECT id FROM task_links WHERE task_id=? AND item_key='HM-12'", (kept,)).fetchone()
        assert copied and S.live_pair(c, kept) is None
    assert _sync(api, kept, copied[0], dry_run=True).status_code == 200  # the kept task may ask for its own consent


def test_a_merge_that_hands_the_kept_task_the_issue_it_was_filed_for_turns_its_status_sync_off(api, jira):
    _map(api, jira)
    kept, kept_link = _task(api, connection=jira, pipeline="eng")
    pair = _consent(api, kept, kept_link)
    assert {f["field"]: f["state"] for f in pair["fields"]}["status"] != "off"
    gone = post(
        api,
        "tasks",
        {"owner": "ops", "title": "Filed from HM-12", "body": "Jira.", "pipeline": "eng"},
        token="ben-test",
    )
    links = post(api, f"tasks/{gone['id']}/links", {"url": ISSUE, "connection_id": jira}, token="ben-test")["links"]
    with _store(api).transaction() as c:  # the issue the merged-away task was filed for
        c.execute("UPDATE task_links SET is_primary=1 WHERE id=?", (links[0]["id"],))
    r = api.post(f"/api/v2/tasks/{gone['id']}/merge", json={"into": kept}, headers=headers("ben-test"))
    assert r.status_code == 200, r.text
    with _store(api).read() as c:
        assert c.execute("SELECT is_primary FROM task_links WHERE id=?", (kept_link,)).fetchone()[0] == 1
        status = dict(
            c.execute("SELECT * FROM issue_sync_fields WHERE pair_id=? AND field='status'", (pair["id"],)).fetchone()
        )
    assert (status["state"], status["reason"]) == ("off", "release_closeout")
    assert _detached(api, pair["id"])["state"] == "active"  # the title still syncs


def test_a_counsel_scrub_detaches_in_its_own_transaction(api, jira):
    tid, lid = _task(api, connection=jira)
    pair = _consent(api, tid, lid)

    class Undone(Exception):
        pass

    with pytest.raises(Undone):
        with _store(api).transaction() as c:
            counsel.scrub_page_task(c, tid)
            assert S.live_pair(c, tid) is None
            raise Undone  # the scrub is undone, and the detach with it
    assert _detached(api, pair["id"])["state"] == "active"
    with _store(api).transaction() as c:
        counsel.scrub_page_task(c, tid)
    assert _detached(api, pair["id"])["detached_reason"] == "counsel_scrub"


def test_an_html_file_published_as_a_page_under_a_counsel_read_detaches_its_task(api, jira):
    from backend.tests.helpers.files import publish, turn
    from backend.tests.helpers.pages import page

    _, attempt = turn(api)
    made = publish(api, attempt, name="terms.html", text="<html><body><p>Terms</p></body></html>")
    assert made.status_code == 200, made.text
    fid = made.json()["file"]["id"]
    tid, lid = _task(api, connection=jira)
    with _store(api).transaction() as c:
        c.execute(
            "INSERT INTO rule_reads(task_id, file_id, version, requested_by, created_at) "
            "VALUES (?, ?, 1, 'human:ben', '2026-11-30')",
            (tid, fid),
        )
        assert not counsel.page_copies(c).get(tid)  # an HTML file is no page copy yet
    pair = _consent(api, tid, lid)
    r = page(api, attempt, name="terms.html")
    assert r.status_code == 200, r.text
    with _store(api).read() as c:
        assert counsel.page_copies(c).get(tid)
    assert _detached(api, pair["id"])["detached_reason"] == "counsel_page_copy"


def test_a_removed_connection_detaches_its_pairs(api, jira):
    tid, lid = _task(api, connection=jira)
    pair = _consent(api, tid, lid)
    r = api.delete(f"/api/v2/api-tools/{jira}", headers=headers("ana-test"))
    assert r.status_code == 200, r.text
    assert _detached(api, pair["id"])["detached_reason"] == "connection_removed"


# ----------------------------------------------------------------------------- the owner


@pytest.mark.parametrize("change", ["record_owner", "only_listed", "key_read_only", "key_deleted"])
def test_a_connection_that_stops_being_a_record_integration_detaches_its_pairs(api, jira, change):
    tid, lid = _task(api, connection=jira)
    pair = _consent(api, tid, lid)
    tool = f"/api/v2/api-tools/{jira}"
    with _store(api).read() as c:
        key = c.execute("SELECT id FROM credentials WHERE tool_id=?", (jira,)).fetchone()[0]
    r = {
        "record_owner": lambda: api.patch(tool, json={"record_owner": ""}, headers=headers("ana-test")),
        "only_listed": lambda: api.patch(
            tool, json={"audience": {"everyone": False, "people": ["ana"]}}, headers=headers("ana-test")
        ),
        "key_read_only": lambda: api.patch(
            f"{tool}/keys/{key}", json={"access_level": "read"}, headers=headers("ana-test")
        ),
        "key_deleted": lambda: api.delete(f"{tool}/keys/{key}", headers=headers("ana-test")),
    }[change]()
    assert r.status_code == 200, r.text
    gone = _detached(api, pair["id"])
    assert gone["state"] == "detached" and gone["detached_reason"] == "not_a_record_integration"


def test_renaming_a_connection_keeps_its_pairs(api, jira):
    tid, lid = _task(api, connection=jira)
    pair = _consent(api, tid, lid)
    r = api.patch(f"/api/v2/api-tools/{jira}", json={"name": "Jira Acme HQ"}, headers=headers("ana-test"))
    assert r.status_code == 200, r.text
    assert _detached(api, pair["id"])["state"] == "active"


def test_a_gone_owner_passes_the_pair_to_the_task_owner_then_the_requester_then_an_admin(api, jira):
    tid, lid = _task(api, connection=jira)
    pair = _consent(api, tid, lid)
    with _store(api).transaction() as c:
        c.execute("DELETE FROM humans WHERE id='ben'")
        assert S.owner_gone(c, "human:ben") == 1
        assert S.live_pair(c, tid)["owner"] == "bot:ops"  # the task's owner
        c.execute("UPDATE tasks SET requester_id='human:cara' WHERE id=?", (tid,))
        c.execute("UPDATE bots SET state='archived' WHERE id='ops'")
        S.owner_gone(c, "bot:ops")
        assert S.live_pair(c, tid)["owner"] == "human:cara"  # its requester
        c.execute("DELETE FROM humans WHERE id='cara'")
        S.owner_gone(c, "human:cara")
        assert S.live_pair(c, tid)["owner"] == "human:ana"  # the company owner
        c.execute("DELETE FROM humans WHERE id='ana'")
        S.owner_gone(c, "human:ana")
        assert S.live_pair(c, tid)["state"] == "paused"  # no one is left to answer for it
    assert _detached(api, pair["id"])["state"] == "paused"


@pytest.mark.parametrize("how", [("humans/ben", {"left": True}), ("access/humans/ben", {"sign_in": False})])
def test_a_person_who_leaves_passes_the_pair_on_and_is_never_its_heir(api, jira, how):
    tid, lid = _task(api, connection=jira, owner="cara")  # Cara owns the task, Ben asked for it and consents
    pair = _consent(api, tid, lid)
    left = api.post("/api/v2/humans/cara", json={"left": True}, headers=headers("ana-test"))
    assert left.status_code == 200, left.text
    assert _detached(api, pair["id"])["owner"] == "human:ben"  # still Ben's: Cara left, but not the pair
    gone = api.post(f"/api/v2/{how[0]}", json=how[1], headers=headers("ana-test"))
    assert gone.status_code == 200, gone.text
    # Not Cara, the task's owner still on the roster after she left: Ana, the company owner.
    assert _detached(api, pair["id"])["owner"] == "human:ana"


def test_archiving_the_owning_bot_passes_the_pair_on(api, jira):
    tid, lid = _task(api, connection=jira)
    pair = _consent(api, tid, lid)
    with _store(api).transaction() as c:
        c.execute("UPDATE issue_sync_pairs SET owner='bot:cpo' WHERE id=?", (pair["id"],))
    from backend.tests.helpers.shared_bots import revision

    post(api, "bots/cpo/archive", {"expected_revision": revision(api, "cpo")})
    assert _detached(api, pair["id"])["owner"] == "bot:ops"


def test_archiving_the_owning_bot_passes_the_pair_to_the_heir_of_its_task_before_the_requester(api, jira):
    tid, lid = _task(api, connection=jira, owner="cpo")  # Ben asked; the bot owns the task and the pair
    pair = _consent(api, tid, lid)
    with _store(api).transaction() as c:
        c.execute("UPDATE issue_sync_pairs SET owner='bot:cpo' WHERE id=?", (pair["id"],))
    from backend.tests.helpers.shared_bots import revision

    post(api, "bots/cpo/archive", {"expected_revision": revision(api, "cpo"), "successor": "ops"})
    with _store(api).read() as c:
        assert c.execute("SELECT owner_id FROM tasks WHERE id=?", (tid,)).fetchone()[0] == "bot:ops"
    assert _detached(api, pair["id"])["owner"] == "bot:ops"  # the task's new owner, not Ben


# ----------------------------------------------------------------------------- status maps


def test_status_maps_are_for_who_may_change_the_pipeline_and_keep_its_stages(api, jira):
    made, stages = _map(api, jira, token="cara-test")
    assert made.status_code == 403
    made, stages = _map(api, jira, rows=[{"stage_id": "nowhere", "status_id": "1", "outbound": True}])
    assert made.status_code == 422 and "nowhere" in made.json()["error"]["detail"]
    twice = [{"stage_id": stages[0], "status_id": s, "outbound": True} for s in ("1", "2")]
    assert _map(api, jira, rows=twice)[0].status_code == 422
    made, _ = _map(api, jira)
    mid = made.json()["map"]["id"]
    assert _map(api, jira)[0].json()["error"]["code"] == "map_exists"
    listed = api.get("/api/v2/issue-sync/maps?pipeline_id=eng", headers=headers("ben-test")).json()["maps"]
    assert [m["id"] for m in listed] == [mid] and listed[0]["rows"][0]["status_name"] == "To Do"
    rows = [
        {"stage_id": stages[1], "status_id": "3", "status_name": "In Review", "inbound": True, "outbound": True},
        {"stage_id": stages[0], "status_id": "2", "status_name": "In Progress", "outbound": True},
    ]
    put = api.put(f"/api/v2/issue-sync/maps/{mid}", json={"rows": rows}, headers=headers("ana-test"))
    assert put.status_code == 200 and [r["status_id"] for r in put.json()["map"]["rows"]] == ["2", "3"]
    tid, lid = _task(api, connection=jira, pipeline="eng")
    pair = _consent(api, tid, lid)
    assert pair["map_id"] == mid
    assert _sync(api, tid, lid, dry_run=True).json()["error"]["code"] == "already_paired"
    used = api.delete(f"/api/v2/issue-sync/maps/{mid}", headers=headers("ana-test"))
    assert used.status_code == 409 and used.json()["error"]["code"] == "map_in_use"
    changed = api.put(f"/api/v2/issue-sync/maps/{mid}", json={"rows": rows[:1]}, headers=headers("ana-test"))
    assert changed.status_code == 409 and changed.json()["error"]["code"] == "map_in_use"
    assert [
        r["status_id"]
        for r in api.get("/api/v2/issue-sync/maps?pipeline_id=eng", headers=headers("ben-test")).json()["maps"][0][
            "rows"
        ]
    ] == ["2", "3"]
    api.delete(f"/api/v2/tasks/{tid}/links/{lid}/sync", headers=headers("ben-test"))
    assert api.delete(f"/api/v2/issue-sync/maps/{mid}", headers=headers("ana-test")).json() == {"deleted": mid}


# ----------------------------------------------------------------------------- any tracker


@pytest.fixture
def tracker(api, jira, monkeypatch):
    """A second tracker the engine has never heard of, registered as an adapter would register Linear: its issues are
    links of source `acme_tracker` on workspace `acme-hq`. Its record integration is the Jira fixture's tool (`jira`),
    whose shared key decides who may write. `allowed` is what it accepts as a record integration."""
    from backend import issue_sync_providers as P

    allowed = {jira}
    fake = P.Provider(
        name="acme_tracker",
        label="Acme Tracker",
        item_type="issue",
        writable=lambda c, cid: cid in allowed,
        tenant=lambda c, cid: "acme-hq" if cid in allowed else "",
        tenant_of=lambda link: str(link["url"]).split("/")[3],
        write_key=P.JIRA.write_key,
        scope=lambda key: key.partition("-")[0],
        audience="everyone in the Acme Tracker workspace",
    )
    monkeypatch.setitem(P._REGISTRY, fake.name, fake)
    return {"connection": jira, "allowed": allowed}


def _tracked(api, tracker, key="ENG-7", workspace="acme-hq", **more):
    url = f"https://tracker.acme.example/{workspace}/issue/{key}"
    tid, lid = _task(api, url=url, **more)
    with _store(api).transaction() as c:  # what its item source would store for the link
        c.execute(
            "UPDATE task_links SET source='acme_tracker', item_type='issue', item_key=?, connection_id=? WHERE id=?",
            (key, tracker["connection"], lid),
        )
    return tid, lid


def test_any_registered_tracker_pairs_with_no_change_to_the_engine(api, tracker):
    _map(api, tracker["connection"])  # Jira's map: another tracker's status needs its own
    tid, lid = _tracked(api, tracker, pipeline="eng")
    view = _sync(api, tid, lid, dry_run=True).json()["preview"]
    assert (view["provider"], view["tenant_id"], view["external_id"]) == ("acme_tracker", "acme-hq", "ENG-7")
    assert view["readers"]["outside"]["who"] == "everyone in the Acme Tracker workspace"
    assert view["readers"]["outside"]["scope"] == "ENG" and view["status_locked"] == "no_status_map"
    body = {
        "pipeline_id": "eng",
        "provider": "acme_tracker",
        "connection_id": tracker["connection"],
        "rows": [
            {"stage_id": "eng-build", "status_id": "s1", "status_name": "Doing", "inbound": True, "outbound": True}
        ],
    }
    made = api.post("/api/v2/issue-sync/maps", json=body, headers=headers("ana-test"))
    assert made.status_code == 200, made.text
    with _store(api).transaction() as c:  # a primary link: close-out owns only Jira's status, not this tracker's
        c.execute("UPDATE task_links SET is_primary=1 WHERE id=?", (lid,))
    pair = _consent(api, tid, lid)
    assert pair["provider"] == "acme_tracker" and pair["map_id"] == made.json()["map"]["id"]
    assert {f["field"] for f in pair["fields"] if f["state"] != "off"} == {"title", "status"}
    other, other_link = _tracked(api, tracker, title="Same issue again")
    assert _sync(api, other, other_link, dry_run=True).json()["error"]["code"] == "issue_already_paired"
    elsewhere, elsewhere_link = _tracked(api, tracker, key="ENG-8", workspace="globex", title="Another workspace")
    assert _sync(api, elsewhere, elsewhere_link, dry_run=True).json()["error"]["code"] == "tenant_mismatch"
    tracker["allowed"].clear()  # no longer a record integration it accepts: the next change to the connection ends it
    r = api.patch(f"/api/v2/api-tools/{tracker['connection']}", json={"name": "Renamed"}, headers=headers("ana-test"))
    assert r.status_code == 200, r.text
    assert _detached(api, pair["id"])["detached_reason"] == "not_a_record_integration"


def test_a_status_map_names_a_registered_tracker(api, jira):
    body = {"pipeline_id": "eng", "provider": "nowhere", "connection_id": jira, "rows": []}
    r = api.post("/api/v2/issue-sync/maps", json=body, headers=headers("ana-test"))
    assert r.status_code == 422 and r.json()["error"]["code"] == "provider"


def test_an_idle_engine_turn_writes_nothing_until_the_log_moves(api, monkeypatch):
    store = _store(api)
    S.wake(store)  # the first cursor, and the first sweep's
    S.sweep(store)
    real = store.transaction
    writes: list[int] = []
    monkeypatch.setattr(store, "transaction", lambda *a, **k: writes.append(1) or real(*a, **k))
    assert S.wake(store) == ([], False)
    S.sweep(store)
    assert writes == []
    with real() as c:
        c.execute("INSERT INTO changes(topic, kind, created_at) VALUES ('threads', 'x', ?)", (H.now(),))
        high = c.execute("SELECT MAX(seq) FROM changes").fetchone()[0]
    S.wake(store)
    assert len(writes) == 1
    with store.read() as c:
        assert c.execute("SELECT seq FROM issue_sync_cursor WHERE name='changes'").fetchone()[0] == high
