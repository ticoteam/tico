"""Jira's two-way sync (item_sources/jira.py `SYNC`, outbound_jira.py `set_title`, `set_status`, `read_back`) against a
fake Jira at its network seam (backend/tests/helpers/jira_sync_fake.py), and release close-out's hold on the status of
an issue any task was filed for (issue_sync.py `closeout_owned`). The engine's own behaviour, Jira included, is
backend/tests/test_issue_sync_conformance.py's: these are what only Jira, or only the canonical-issue lock, does."""

import httpx
import pytest

from backend import issue_sync as S
from backend import item_sources
from backend import outbound_actions as OA
from backend import outbound_jira as OJ
from backend.item_sources import jira as JS
from backend.tests.helpers import issue_sync_fake as F
from backend.tests.helpers import jira_sync_fake as J
from backend.tests.helpers.api import headers
from backend.tests.helpers.issue_sync_conformance import MAP, World, field, move, paired, resolve, task, turn


@pytest.fixture
def world(api, monkeypatch):
    """The conformance suite's world (pipeline Eng, a status map for it), on a Jira Cloud site."""
    from backend.tests.helpers.engine import pipeline

    monkeypatch.setattr(S, "_state", {"store": None, "swept": None, "sweeping": False})
    with F.store(api).transaction() as c:
        pipeline(
            c,
            "eng",
            "Eng",
            stages=({"name": "Build", "owner": "assignee"}, {"name": "Review", "owner": "assignee"}),
        )
    tool = F.connection(api, F.JIRA)
    site = F.register(monkeypatch, F.JIRA, {tool})
    body = {"pipeline_id": "eng", "provider": "jira", "connection_id": tool, "rows": MAP[:3] + MAP[4:]}
    made = api.post("/api/v2/issue-sync/maps", json=body, headers=headers("ana-test"))
    assert made.status_code == 200, made.text
    return World(api, site, F.JIRA, tool, made.json()["map"]["id"])


def on(w: World) -> S.Connection:
    return S.Connection(w.store, w.tool)


def posted(w: World) -> list[str]:
    """The status ids Jira moved the issue to, one per transition it was asked for."""
    return [c[2] for c in w.fake.calls if c[0] == "set_status"]


# ----------------------------------------------------------------------------- titles


def test_a_jira_title_is_one_line_and_never_cut_short(world):
    w = world
    w.fake.issues["ENG-7"] = F.Issue("Old", "s-doing")
    assert JS.SYNC.max_title == 255
    assert JS.SYNC.normalize_title("  Fix the\nlogin\r\n\tpage  ") == "Fix the login page"
    with pytest.raises(OJ.Blocked, match="Too long for Jira by 1 characters"):
        OJ.set_title(on(w), "ENG-7", "x" * 256)
    assert w.fake.writes() == [] and w.fake.issues["ENG-7"].title == "Old"
    assert OJ.set_title(on(w), "ENG-7", "y" * 255) == {"title": "y" * 255}
    assert w.fake.writes() == [("set_title", "ENG-7", "y" * 255)]


def test_a_256_character_title_waits_on_the_owner_and_255_goes(world):
    w = paired(world)
    turn(w)
    long = "Fix the login page " + "x" * (256 - 19)
    r = w.api.post(f"/api/v2/tasks/{w.tid}", json={"title": long}, headers=headers("ben-test"))
    assert r.status_code == 200, r.text
    turn(w)
    assert w.fake.writes() == [] and field(w, "title")["shown"] == "needs_you"
    r = w.api.post(f"/api/v2/tasks/{w.tid}", json={"title": long[:255]}, headers=headers("ben-test"))
    assert r.status_code == 200, r.text
    turn(w)
    assert w.fake.writes() == [("set_title", "ENG-7", long[:255])]


# ----------------------------------------------------------------------------- statuses


def test_a_status_is_reached_through_the_transition_to_its_id_not_its_name(world):
    w = paired(world)
    turn(w)
    w.fake.transitions["s-doing"] = [  # two workflows' "In review": only one is the mapped status
        {"id": "21", "name": "Ask", "to": {"id": "s-review-other", "name": "In review"}, "fields": {}},
        {"id": "22", "name": "Review", "to": {"id": "s-review", "name": "In review"}, "fields": {}},
    ]
    move(w, "eng-review")
    turn(w)
    assert posted(w) == ["s-review"] and w.fake.issues["ENG-7"].status_id == "s-review"
    assert field(w, "status")["shown"] == "matching"


def test_no_transition_to_the_status_blocks_the_write_with_jira_s_reason(world):
    w = paired(world)
    turn(w)
    w.fake.transitions["s-doing"] = [{"id": "31", "name": "Finish", "to": {"id": "s-done", "name": "Done"}}]
    move(w, "eng-review")
    S.reconcile(w.store, [w.pair])
    row_id = field(w, "status")["action_id"]
    assert F.deliver(w.api) == ["blocked"]
    with w.store.read() as c:
        row = OA.get(c, row_id)
    assert row is not None and row["state"] == "blocked"
    assert "no transition to status s-review" in row["last_error"] and "Done" in row["last_error"]
    S.reconcile(w.store, [w.pair])
    assert posted(w) == [] and field(w, "status")["shown"] == "needs_you"


def test_a_transition_that_needs_a_field_is_blocked_and_no_value_is_invented(world):
    w = paired(world)
    turn(w)
    needs = {"resolution": {"required": True, "hasDefaultValue": False, "name": "Resolution"}}
    w.fake.transitions["s-doing"] = [{"id": "41", "name": "Review", "to": {"id": "s-review"}, "fields": needs}]
    move(w, "eng-review")
    S.reconcile(w.store, [w.pair])
    assert F.deliver(w.api) == ["blocked"]
    with w.store.read() as c:
        row = OA.get(c, field(w, "status")["action_id"])
    assert "needs fields Tico never fills in: Resolution" in row["last_error"]
    assert posted(w) == []  # nothing was sent: no transition with a made-up resolution


def test_a_required_field_jira_fills_itself_does_not_block(world):
    w = paired(world)
    turn(w)
    filled = {"resolution": {"required": True, "hasDefaultValue": True, "name": "Resolution"}}
    w.fake.transitions["s-doing"] = [{"id": "41", "name": "Review", "to": {"id": "s-review"}, "fields": filled}]
    move(w, "eng-review")
    turn(w)
    assert posted(w) == ["s-review"]


def test_a_transition_jira_refuses_for_what_it_needs_is_blocked(world, monkeypatch):
    w = paired(world)
    turn(w)
    move(w, "eng-review")
    S.reconcile(w.store, [w.pair])
    real = w.fake.__call__

    def refuse(request):
        if request.method == "POST" and request.url.path.endswith("/transitions"):
            return httpx.Response(
                400, json={"errorMessages": [], "errors": {"customfield_1": "Root cause is required"}}
            )
        return real(request)

    monkeypatch.setattr(JS, "TRANSPORT", httpx.MockTransport(refuse))
    assert F.deliver(w.api) == ["blocked"]
    with w.store.read() as c:
        row = OA.get(c, field(w, "status")["action_id"])
    assert "customfield_1: Root cause is required" in row["last_error"]


# ----------------------------------------------------------------------------- reading


def test_a_done_issue_is_still_read_and_its_reopen_in_jira_moves_the_task_back(world):
    w = paired(world)
    turn(w)
    move(w, "eng-done")
    turn(w)
    assert w.fake.issues["ENG-7"].status_id == "s-done" and task(w)["status"] == "done"
    w.fake.issues["ENG-7"].status_id = "s-doing"  # reopened in Jira
    S.reconcile(w.store, [w.pair])
    assert w.fake.searches[-1]["jql"] == "id in (ENG-7)"  # no status in the query: Done and Closed are read too
    status = field(w, "status")  # seen: Tico's reopen asks why, so the move waits on the sync's owner
    assert (status["shown"], status["hold"]["detail"]["target"]) == ("needs_you", "eng-build")
    assert resolve(w, "status", "move_as_me", why="Reopened in Jira: the fix regressed").status_code == 200
    assert task(w)["stage_id"] == "eng-build" and task(w)["status"] == "open"


def test_read_many_asks_100_ids_a_page(world):
    w = world
    keys = [f"ENG-{n}" for n in range(1, 151)]
    for k in keys:
        w.fake.issues[k] = F.Issue(f"Issue {k}", "s-doing")
    found = JS.SYNC.read_many(on(w), keys)
    assert sorted(found) == sorted(keys)
    assert [len(s["jql"].split(",")) for s in w.fake.searches] == [100, 50]
    one = found["ENG-9"]
    assert (one.title, one.status_id, one.scope, one.revision) == ("Issue ENG-9", "s-doing", "ENG", J.UPDATED)


def test_read_many_follows_jira_s_pages_and_stops_at_the_pass_budget(world, monkeypatch):
    w = world
    keys = [f"ENG-{n}" for n in range(1, 151)]
    for k in keys:
        w.fake.issues[k] = F.Issue(f"Issue {k}", "s-doing")
    w.fake.search_pages = 60  # Jira answers fewer than asked: the rest come under its nextPageToken
    assert len(JS.SYNC.read_many(on(w), keys[:100])) == 100
    assert [s.get("nextPageToken") for s in w.fake.searches] == [None, "60"]
    w.fake.search_pages = 0
    w.fake.searches.clear()
    # The pass's budget is spent once its first page is answered.
    monkeypatch.setattr(JS.SYNC, "clock", lambda: JS.PASS_BUDGET_S + 1 if w.fake.searches else 0.0)
    found = JS.SYNC.read_many(on(w), keys)
    assert len(w.fake.searches) == 1 and len(found) == 100


def test_a_page_jira_refuses_for_an_issue_it_no_longer_has_is_read_issue_by_issue(world):
    w = world
    w.fake.issues["ENG-1"] = F.Issue("One", "s-doing")
    w.fake.issues["ENG-3"] = F.Issue("Three", "s-done")
    found = JS.SYNC.read_many(on(w), ["ENG-1", "ENG-2", "ENG-3"])
    assert sorted(found) == ["ENG-1", "ENG-3"] and found["ENG-3"].status_id == "s-done"


def test_an_issue_moved_to_another_project_is_matched_to_the_key_it_was_asked_by(world):
    w = world
    w.fake.issues["OPS-3"] = F.Issue("Moved", "s-doing", scope="OPS")
    w.fake.moved["ENG-7"] = "OPS-3"
    found = JS.SYNC.read_many(on(w), ["ENG-7"])
    assert list(found) == ["ENG-7"] and found["ENG-7"].scope == "OPS"


def test_resolve_answers_the_issue_s_immutable_id_and_what_sync_compares(world):
    w = world
    w.fake.issues["ENG-12"] = F.Issue("Fix it", "s-review", "In review")
    numeric = w.fake.id_of("ENG-12")
    by_url = JS.SYNC.resolve(on(w), f"https://{J.HOST}/browse/eng-12")
    assert by_url == {
        "external_id": numeric,
        "key": "ENG-12",
        "url": f"https://{J.HOST}/browse/ENG-12",
        "title": "Fix it",
        "status_id": "s-review",
        "status_name": "In review",
        "scope": "ENG",
        "project_id": str(10000 + sum(map(ord, "ENG"))),
        "revision": J.UPDATED,
    }
    assert JS.SYNC.resolve(on(w), "ENG-12") == by_url == JS.SYNC.resolve(on(w), numeric)
    assert JS.SYNC.resolve(on(w), "ENG-99") is None and JS.SYNC.resolve(on(w), "not an issue") is None
    assert JS.SYNC.tenant(on(w)) == J.HOST


def test_statuses_names_each_status_once_by_its_id(world):
    statuses = JS.SYNC.statuses(on(world), "ENG")
    assert [s["id"] for s in statuses] == list(J.STATUSES)
    assert statuses[-1] == {"id": "s-done", "name": "s-done", "category": "done"}


def test_read_back_answers_the_field_as_jira_shows_it(world):
    w = world
    w.fake.issues["ENG-7"] = F.Issue("Two\nlines", "s-ship")
    assert OJ.read_back(on(w), "ENG-7", "title") == "Two lines"
    assert OJ.read_back(on(w), "ENG-7", "status") == "s-ship"
    assert OJ.read_back(on(w), "ENG-8", "status") is None


def test_only_two_way_sync_sets_a_jira_title_or_status(world):
    w = world
    with w.store.transaction() as c, pytest.raises(Exception, match="Only two-way sync"):
        OA.enqueue(
            c,
            w.store.settings,
            actor="human:ben",
            channel="jira",
            operation="set_title",
            destination="ENG-7",
            occurrence_key="mine-1",
            payload={"title": "Mine"},
            connection_id=w.tool,
        )


# ----------------------------------------------------------------------------- release close-out's canonical issue


def filed_for(w: World, key="ENG-7", claim=True) -> str:
    """Another task, filed for the issue: its link to it is its primary link (through `claim`, or written directly)."""
    tid, lid = F.linked_task(w.api, w.flavor, w.tool, key=key, title="Release ENG-7")
    with w.store.transaction() as c:
        if claim:
            item_sources.claim(c, tid, ("jira", "issue", key, w.tool))
        else:
            c.execute("UPDATE task_links SET is_primary=1 WHERE id=?", (lid,))
    return tid


def test_a_task_linking_an_issue_another_task_was_filed_for_syncs_its_title_only(world):
    w = world
    w.fake.issues["ENG-7"] = F.Issue("Fix the login page", "s-doing")
    filed_for(w)
    w.tid, w.lid = F.linked_task(w.api, w.flavor, w.tool, key="ENG-7", title="Fix the login page", pipeline="eng")
    r = w.api.post(f"/api/v2/tasks/{w.tid}/links/{w.lid}/sync", json={"dry_run": True}, headers=headers("ben-test"))
    assert r.status_code == 200, r.text
    view = r.json()["preview"]
    assert (view["fields"], view["status_locked"]) == (["title"], "release_closeout")


def test_a_task_filed_for_the_issue_after_consent_turns_off_status_on_every_pair(world):
    w = paired(world)
    turn(w)
    assert field(w, "status")["shown"] == "matching"
    filed_for(w)
    status = field(w, "status")
    assert (status["state"], status["reason"]) == ("off", "release_closeout")
    move(w, "eng-review")
    w.fake.issues["ENG-7"].status_id = "s-done"  # close-out's move in Jira: never comes into this task either
    S.reconcile(w.store, [w.pair])
    F.deliver(w.api)
    assert task(w)["stage_id"] == "eng-review" and posted(w) == []
    S.reconcile(w.store, [w.pair])
    w.fake.issues["ENG-7"].title = "Renamed in Jira"  # the title still syncs
    turn(w)
    assert task(w)["title"] == "Renamed in Jira"


def test_a_status_write_queued_before_the_issue_was_claimed_is_canceled_at_its_permit(world):
    w = paired(world)
    turn(w)
    move(w, "eng-review")
    S.reconcile(w.store, [w.pair])
    queued = field(w, "status")["action_id"]
    filed_for(w, claim=False)  # the primary link written without the claim's hook: the permit still sees it
    assert F.deliver(w.api) == ["canceled"]
    with w.store.read() as c:
        row = OA.get(c, queued)
    assert row["last_error"] == S.STALE + "release close-out owns this issue's status" and posted(w) == []
    S.reconcile(w.store, [w.pair])  # the engine's next settle turns the status off too
    status = field(w, "status")
    assert (status["state"], status["reason"]) == ("off", "release_closeout")
    with w.store.read() as c:
        assert (
            c.execute(
                "SELECT COUNT(*) FROM events WHERE action='issue_sync.status_off' AND target=?", (w.tid,)
            ).fetchone()[0]
            == 1
        )


def test_a_primary_link_on_another_jira_site_does_not_lock_the_status(world):
    w = paired(world)
    turn(w)
    tid, lid = F.linked_task(w.api, w.flavor, w.tool, key="ENG-7", title="Elsewhere")
    with w.store.transaction() as c:
        c.execute(
            "UPDATE task_links SET is_primary=1, url=? WHERE id=?", ("https://other.atlassian.net/browse/ENG-7", lid)
        )
        assert S.primary_claimed(c, tid) is False
    move(w, "eng-review")
    turn(w)
    assert posted(w) == ["s-review"] and field(w, "status")["state"] != "off"
