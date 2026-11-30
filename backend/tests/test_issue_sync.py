"""Two-way issue sync, wave B0 (backend/issue_sync.py): the pair tables' uniqueness, a person's consent through a preview,
the refusals before any pair is made, and the changes that end a pair in their own transaction (unlink, delete, merge,
a Counsel scrub, an HTML file published as a page under a Counsel read, a removed connection) and pass it on when its
owner is gone."""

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
    preview = _sync(api, tid, lid, token, dry_run=True)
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
        "who": "everyone who can see this issue's project on its site",
    }
    assert view["fields"] == ["title"] and view["status_locked"] == "no_status_map"
    assert view["start"]["title"] == {"tico": "Fix the login page", "remote": None, "differs": None}
    assert _pairs(api, tid) == []  # a preview writes nothing


def test_with_a_status_map_both_fields_sync_and_a_starting_difference_waits_on_the_owner(api, jira):
    made, stages = _map(api, jira)
    assert made.status_code == 200, made.text
    tid, lid = _task(api, connection=jira, pipeline="eng")
    with _store(api).transaction() as c:
        c.execute(
            "INSERT INTO item_metadata(id, source, item_type, item_key, connection_id, title, fields, metadata_version, "
            "created_at, updated_at) VALUES ('md', 'jira', 'issue', 'HM-12', ?, 'Login is broken', "
            "'{\"status\": \"to do\"}', 1, '2026-11-30', '2026-11-30')",
            (jira,),
        )
    view = _sync(api, tid, lid, dry_run=True).json()["preview"]
    assert view["fields"] == ["title", "status"] and view["status_locked"] is None
    assert view["map_id"] == made.json()["map"]["id"]
    assert view["start"]["title"]["differs"] is True and view["start"]["status"]["differs"] is False
    pair = _consent(api, tid, lid)
    assert pair["generation"] == 1 and pair["owner"] == "human:ben" and pair["state"] == "active"
    assert pair["consent_hash"] == view["consent_hash"] and pair["consented_at"] and pair["map_id"] == view["map_id"]
    fields = {f["field"]: f for f in pair["fields"]}
    assert fields["title"]["state"] == "conflict" and fields["title"]["needs_owner"] == 1
    assert fields["status"]["state"] == "synced" and fields["status"]["base"] == "To Do"


def test_consent_is_to_the_preview_shown(api, jira):
    tid, lid = _task(api, connection=jira)
    shown = _sync(api, tid, lid, dry_run=True).json()["preview"]["consent_hash"]
    post(api, f"tasks/{tid}", {"title": "Fix the sign-in page"}, token="ben-test")  # the title changed since
    r = _sync(api, tid, lid, consent_hash=shown)
    assert r.status_code == 409 and r.json()["error"]["code"] == "preview_changed"
    assert _sync(api, tid, lid).json()["error"]["code"] == "preview_changed"  # no hash, no consent
    assert _pairs(api, tid) == []


def test_title_only_keeps_the_status_off(api, jira):
    tid, lid = _task(api, connection=jira)
    pair = _consent(api, tid, lid, title_only=True)
    fields = {f["field"]: f for f in pair["fields"]}
    assert fields["title"]["state"] == "pending" and fields["status"] == {
        "field": "status",
        "base": None,
        "state": "off",
        "reason": "title_only",
        "needs_owner": 0,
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
    first = _consent(api, tid, lid)
    stopped = api.delete(f"/api/v2/tasks/{tid}/links/{lid}/sync", headers=headers("ben-test"))
    assert stopped.status_code == 200, stopped.text
    assert stopped.json()["pair"]["state"] == "detached" and stopped.json()["pair"]["detached_reason"] == "stopped"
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


def test_archiving_the_owning_bot_passes_the_pair_on(api, jira):
    tid, lid = _task(api, connection=jira)
    pair = _consent(api, tid, lid)
    with _store(api).transaction() as c:
        c.execute("UPDATE issue_sync_pairs SET owner='bot:cpo' WHERE id=?", (pair["id"],))
    from backend.tests.helpers.shared_bots import revision

    post(api, "bots/cpo/archive", {"expected_revision": revision(api, "cpo")})
    assert _detached(api, pair["id"])["owner"] == "bot:ops"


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
    api.delete(f"/api/v2/tasks/{tid}/links/{lid}/sync", headers=headers("ben-test"))
    assert api.delete(f"/api/v2/issue-sync/maps/{mid}", headers=headers("ana-test")).json() == {"deleted": mid}
