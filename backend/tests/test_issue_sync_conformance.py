"""Two-way issue sync's engine against any tracker (backend/issue_sync.py "The engine"): one suite every provider's
`SYNC` passes, run here against a fake tracker in two flavors (backend/tests/helpers/issue_sync_fake.py: exact titles
up to 255 characters, and squeezed titles up to 40), and against Jira's own provider, `SYNC` and outbound sender with a
fake Jira at their network seam. Each test drives the real gate (outbound_actions), the real task commands and the real
change log; only the tracker's network is fake."""

import ast
import json
import pathlib
from dataclasses import dataclass
from typing import Any

import pytest

from backend import issue_sync as S
from backend import outbound_actions as OA
from backend import task_engine as E
from backend.store import H
from backend.tests.helpers import issue_sync_fake as F
from backend.tests.helpers.api import headers

# Build <-> Doing, To do -> Build too (many to one), Review <-> In review, QA not shown, Ship <-> Shipping, done <-> Done.
MAP = [
    {"stage_id": "eng-build", "status_id": "s-doing", "status_name": "Doing", "inbound": True, "outbound": True},
    {"stage_id": "eng-build", "status_id": "s-todo", "status_name": "To do", "inbound": True, "outbound": False},
    {"stage_id": "eng-review", "status_id": "s-review", "status_name": "In review", "inbound": True, "outbound": True},
    {"stage_id": "eng-ship", "status_id": "s-ship", "status_name": "Shipping", "inbound": True, "outbound": True},
    {"stage_id": S.DONE, "status_id": "s-done", "status_name": "Done", "inbound": True, "outbound": True},
]


@dataclass
class World:
    api: Any
    fake: F.FakeTracker
    flavor: F.Flavor
    tool: str
    map_id: str
    tid: str = ""
    lid: str = ""
    pair: str = ""

    @property
    def store(self):
        return F.store(self.api)


@pytest.fixture(params=F.FLAVORS, ids=lambda f: f.name)
def world(request, api, monkeypatch):
    """A pipeline Eng (Build, Review, QA, Ship; QA waits on Ana's OK to leave), the fake tracker registered under the
    flavor's name, a record integration Ben writes through, and a status map for Eng on it."""
    from backend.tests.helpers.engine import pipeline

    flavor: F.Flavor = request.param
    monkeypatch.setattr(S, "_state", {"store": None, "swept": None, "sweeping": False})
    with F.store(api).transaction() as c:
        pipeline(
            c,
            "eng",
            "Eng",
            stages=(
                {"name": "Build", "owner": "assignee"},
                {"name": "Review", "owner": "assignee"},
                {"name": "QA", "owner": "assignee", "requirements": [{"kind": "ok", "person": "human:ana"}]},
                {"name": "Ship", "owner": "assignee"},
            ),
        )
    tool = F.connection(api, flavor)
    fake = F.register(monkeypatch, flavor, {tool})
    body = {"pipeline_id": "eng", "provider": flavor.name, "connection_id": tool, "rows": MAP}
    made = api.post("/api/v2/issue-sync/maps", json=body, headers=headers("ana-test"))
    assert made.status_code == 200, made.text
    return World(api, fake, flavor, tool, made.json()["map"]["id"])


def paired(w: World, title="Fix the login page", remote_title=None, status="s-doing", key="ENG-7") -> World:
    """A task in Build linked to the issue, which Tico has read once, and the pair its owner Ben consented to."""
    remote_title = title if remote_title is None else remote_title
    w.fake.issues[key] = F.Issue(remote_title, status)
    w.tid, w.lid = F.linked_task(w.api, w.flavor, w.tool, key=key, title=title, pipeline="eng")
    with w.store.transaction() as c:  # what the item source keeps from its last read of the issue
        now = H.now()
        c.execute(
            "INSERT INTO item_metadata(id, source, item_type, item_key, connection_id, title, fields, "
            "metadata_version, read_at, created_at, updated_at) VALUES (?,?,'issue',?,?,?,?,1,?,?,?)",
            (
                H.new_id(),
                w.flavor.name,
                key,
                w.tool,
                remote_title,
                json.dumps({"status": status, "status_id": status}),
                now,
                now,
                now,
            ),
        )
    w.pair = F.consent(w.api, w.tid, w.lid)["id"]
    return w


def turn(w: World, deliver=True):
    """The engine reads and settles the pair, the gate sends what it queued, and the engine reads the echo."""
    S.reconcile(w.store, [w.pair])
    if deliver:
        F.deliver(w.api)
        S.reconcile(w.store, [w.pair])


def field(w: World, name: str) -> dict[str, Any]:
    with w.store.read() as c:
        view = S.pair_view(c, w.pair)
    return next(f for f in view["fields"] if f["field"] == name)


def task(w: World) -> dict[str, Any]:
    with w.store.read() as c:
        return dict(H.task(c, w.tid) or {})


def retitle(w: World, title: str):
    r = w.api.post(f"/api/v2/tasks/{w.tid}", json={"title": title}, headers=headers("ben-test"))
    assert r.status_code == 200, r.text


def move(w: World, to: str, by="human:ben", why=None):
    with w.store.transaction() as c:
        E.move(c, w.tid, to, by, why)


def writes(w: World):
    return w.fake.writes()


def events(w: World, kind: str):
    with w.store.read() as c:
        return [
            json.loads(r[0] or "{}")
            for r in c.execute("SELECT detail FROM events WHERE action=? AND target=? ORDER BY rowid", (kind, w.tid))
        ]


def resolve(w: World, field_name: str, choice: str, why="", token="ben-test"):
    return w.api.post(
        f"/api/v2/tasks/{w.tid}/sync/resolve",
        json={"field": field_name, "choice": choice, "why": why},
        headers=headers(token),
    )


# ----------------------------------------------------------------------------- titles


def test_a_title_changed_in_tico_goes_out_once_and_its_echo_settles_it(world):
    w = paired(world)
    turn(w)
    assert writes(w) == [] and field(w, "title")["shown"] == "matching"
    retitle(w, "Fix the login page on Safari")
    S.reconcile(w.store, [w.pair])
    assert field(w, "title")["shown"] == "sending"
    with w.store.read() as c:
        row = OA.get(c, field(w, "title")["action_id"])
    assert row is not None and row["occurrence_key"].startswith(f"sync:{w.pair}:")
    assert row["actor"] == H.TICO_ACTOR and row["channel"] == w.flavor.name
    F.deliver(w.api)
    S.reconcile(w.store, [w.pair])
    assert writes(w) == [("set_title", "ENG-7", "Fix the login page on Safari")]
    assert w.fake.issues["ENG-7"].title == "Fix the login page on Safari"
    now = field(w, "title")
    assert now["shown"] == "matching" and now["base"] == "Fix the login page on Safari" and now["action_id"] is None
    turn(w)
    assert len(writes(w)) == 1  # settled: nothing goes again


def test_a_title_changed_on_the_issue_comes_in_through_the_task_commands_as_the_integration(world):
    w = paired(world)
    w.fake.issues["ENG-7"].title = "Login page fails on Safari"
    turn(w)
    assert task(w)["title"] == "Login page fails on Safari" and writes(w) == []
    assert field(w, "title")["shown"] == "matching"
    applied = events(w, "issue_sync.applied")
    assert applied[-1]["line"] == f"{w.flavor.label} ENG-7 (via sync)" and applied[-1]["field"] == "title"
    with w.store.read() as c:
        actor = c.execute(
            "SELECT actor FROM events WHERE action='issue_sync.applied' AND target=?", (w.tid,)
        ).fetchone()[0]
        assert actor == S.integration_actor(w.tool)
        assert S.actor_label(c, actor) == f"{w.flavor.label} (via sync)"


def test_a_title_only_the_tracker_spells_differently_is_no_change(world):
    w = paired(world)
    w.fake.issues["ENG-7"].title = "  Fix the   login page "
    turn(w)
    turn(w)
    if w.flavor.squeeze:  # the tracker's own normalization says the sides agree: nothing moves either way
        assert task(w)["title"] == "Fix the login page" and writes(w) == []
    else:  # a real change: it comes in, and Tico's own spelling of it (trimmed) goes back once
        assert task(w)["title"].strip() == "Fix the   login page" and len(writes(w)) <= 1
    sent = len(writes(w))
    turn(w)
    assert len(writes(w)) == sent and field(w, "title")["shown"] == "matching"


def test_a_title_changed_on_both_sides_waits_on_the_owner_and_keep_external_takes_the_issues(world):
    w = paired(world)
    retitle(w, "Ours")
    w.fake.issues["ENG-7"].title = "Theirs"
    turn(w)
    shown = field(w, "title")
    assert (
        shown["shown"] == "needs_you" and shown["hold"]["code"] == "conflict" and shown["hold"]["owner"] == "human:ben"
    )
    assert writes(w) == [] and task(w)["title"] == "Ours"
    turn(w)
    assert len([e for e in events(w, "issue_sync.needs_you") if e["field"] == "title"]) == 1  # told once
    r = resolve(w, "title", "keep_external")
    assert r.status_code == 200, r.text
    assert task(w)["title"] == "Theirs" and field(w, "title")["shown"] == "matching"
    turn(w)
    assert writes(w) == []


def test_keep_tico_sends_tico_s_title(world):
    w = paired(world)
    retitle(w, "Ours")
    w.fake.issues["ENG-7"].title = "Theirs"
    turn(w)
    r = resolve(w, "title", "keep_tico")
    assert r.status_code == 200, r.text
    turn(w)
    assert writes(w) == [("set_title", "ENG-7", "Ours")] and field(w, "title")["shown"] == "matching"


def test_a_title_that_differs_from_the_start_waits_on_the_owner(world):
    w = paired(world, remote_title="Login broken")
    shown = field(w, "title")
    assert shown["shown"] == "needs_you" and shown["hold"]["code"] == "start_differs"
    turn(w)
    assert writes(w) == [] and task(w)["title"] == "Fix the login page"
    r = resolve(w, "title", "keep_tico")
    assert r.status_code == 200, r.text
    turn(w)
    assert writes(w) == [("set_title", "ENG-7", "Fix the login page")]


def test_a_title_too_long_for_the_tracker_waits_and_is_never_cut_short(world):
    w = paired(world)
    long = "Fix the login page " + "x" * (w.flavor.max_title - 14)
    retitle(w, long)
    turn(w)
    over = len(long) - w.flavor.max_title
    shown = field(w, "title")
    assert shown["shown"] == "needs_you" and shown["line"] == f"Too long for {w.flavor.label} by {over} characters"
    assert writes(w) == [] and w.fake.issues["ENG-7"].title == "Fix the login page"
    assert resolve(w, "title", "keep_tico").status_code == 409  # nor cut short by its owner's answer
    retitle(w, "Fix the login page fast")  # shortened: it goes
    turn(w)
    assert writes(w) == [("set_title", "ENG-7", "Fix the login page fast")]
    assert field(w, "title")["shown"] == "matching"


# ----------------------------------------------------------------------------- statuses


def test_a_stage_moved_in_tico_sends_its_status_and_many_to_one_never_loops(world):
    w = paired(world, status="s-todo")  # To do maps in to Build: the sides agree, nothing goes
    turn(w)
    assert writes(w) == [] and field(w, "status")["shown"] == "matching"
    move(w, "eng-review")
    turn(w)
    assert writes(w) == [("set_status", "ENG-7", "s-review")] and field(w, "status")["shown"] == "matching"
    w.fake.issues["ENG-7"].status_id = "s-todo"  # back to To do on the issue: the task goes back to Build
    turn(w)
    assert task(w)["stage_id"] == "eng-build"
    assert writes(w) == [("set_status", "ENG-7", "s-review")]  # To do already maps in to Build: no write back to Doing
    turn(w)
    assert len(writes(w)) == 1 and field(w, "status")["shown"] == "matching"
    assert json.loads(field(w, "status")["base"]) == {"stage": "eng-build", "status": "s-todo"}


def test_a_status_moved_on_the_issue_moves_the_task_as_the_integration(world):
    w = paired(world)
    w.fake.issues["ENG-7"].status_id = "s-review"
    turn(w)
    assert task(w)["stage_id"] == "eng-review" and writes(w) == []
    assert events(w, "issue_sync.applied")[-1]["field"] == "status"


def test_a_stage_not_shown_in_the_tracker_sends_nothing_and_says_so(world):
    w = paired(world)
    move(w, "eng-review")
    turn(w)
    move(w, "eng-qa")
    turn(w)
    assert writes(w) == [("set_status", "ENG-7", "s-review")]  # QA maps out to nothing: the issue stays In review
    shown = field(w, "status")
    assert shown["shown"] == "matching" and shown["line"] == f"Not shown in {w.flavor.label}"
    assert json.loads(shown["base"]) == {"stage": "eng-qa", "status": "s-review"}
    turn(w)
    assert len(writes(w)) == 1 and task(w)["stage_id"] == "eng-qa"  # nor is the issue's In review taken back in


def test_an_unmapped_status_on_the_issue_is_said_once_with_a_link_to_map_it(world):
    w = paired(world)
    w.fake.issues["ENG-7"].status_id = "s-limbo"
    turn(w)
    turn(w)
    shown = field(w, "status")
    assert shown["shown"] == "needs_you" and shown["hold"]["code"] == "unmapped_status"
    assert shown["hold"]["detail"]["remap"] == "/tasks/eng/edit"
    assert len([e for e in events(w, "issue_sync.needs_you") if e["field"] == "status"]) == 1
    assert task(w)["stage_id"] == "eng-build" and writes(w) == []
    w.fake.issues["ENG-7"].status_id = "s-review"  # the issue moved on to a mapped status: decided again
    turn(w)
    assert task(w)["stage_id"] == "eng-review" and field(w, "status")["shown"] == "matching"


def test_a_status_changed_on_both_sides_waits_on_the_owner(world):
    w = paired(world)
    move(w, "eng-review")
    w.fake.issues["ENG-7"].status_id = "s-ship"
    turn(w)
    shown = field(w, "status")
    assert shown["shown"] == "needs_you" and shown["hold"]["code"] == "conflict"
    assert writes(w) == [] and task(w)["stage_id"] == "eng-review"


def test_a_move_a_gate_holds_freezes_the_status_until_its_owner_moves_it_as_themselves(world):
    w = paired(world)
    move(w, "eng-review")
    turn(w)
    move(w, "eng-qa")
    turn(w)
    w.fake.issues["ENG-7"].status_id = "s-ship"  # QA waits on Ana's OK: the integration's move is held
    turn(w)
    shown = field(w, "status")
    assert shown["shown"] == "needs_you" and shown["hold"]["code"] == "held"
    assert shown["hold"]["owner"] == "human:ben" and shown["hold"]["detail"]["target"] == "eng-ship"
    assert shown["hold"]["detail"]["missing"]  # the unmet checks it was held on
    assert task(w)["stage_id"] == "eng-qa"
    w.fake.issues["ENG-7"].status_id = "s-review"  # frozen both ways: neither taken in nor sent over
    turn(w)
    assert task(w)["stage_id"] == "eng-qa" and writes(w) == [("set_status", "ENG-7", "s-review")]
    assert field(w, "status")["hold"]["code"] == "held"
    assert field(w, "status")["hold"]["detail"]["target"] == "eng-review"  # the hold follows what the issue shows now
    w.fake.issues["ENG-7"].status_id = "s-ship"
    turn(w)
    assert field(w, "status")["hold"]["detail"]["target"] == "eng-ship"
    refused = resolve(w, "status", "move_as_me")  # as Ben, under the gate he meets: past Ana's OK only with a why
    assert refused.status_code >= 400 and task(w)["stage_id"] == "eng-qa", refused.text
    r = resolve(w, "status", "move_as_me", why="Shipped in the tracker; Ana OKs it in the release")
    assert r.status_code == 200, r.text
    assert task(w)["stage_id"] == "eng-ship" and field(w, "status")["shown"] == "matching"
    turn(w)
    assert len(writes(w)) == 1


def test_an_issue_moved_to_another_project_locks_its_status_with_a_link_to_map_it(world):
    w = world
    body = {"pipeline_id": "eng", "provider": w.flavor.name, "connection_id": w.tool, "scope": "ENG", "rows": MAP}
    made = w.api.post("/api/v2/issue-sync/maps", json=body, headers=headers("ana-test"))
    assert made.status_code == 200, made.text
    paired(w)  # the pair takes the ENG project's own map
    with w.store.read() as c:
        assert (
            c.execute("SELECT map_id FROM issue_sync_pairs WHERE id=?", (w.pair,)).fetchone()[0]
            == made.json()["map"]["id"]
        )
    w.fake.issues["ENG-7"].scope = "OPS"
    w.fake.issues["ENG-7"].status_id = "s-review"
    turn(w)
    shown = field(w, "status")
    assert shown["shown"] == "needs_you" and shown["hold"]["code"] == "remap"
    assert shown["hold"]["detail"]["remap"] == "/tasks/eng/edit"
    assert task(w)["stage_id"] == "eng-build" and writes(w) == []
    w.fake.issues["ENG-7"].scope = "ENG"  # back where its map is: the lock lifts and the status is decided again
    turn(w)
    assert task(w)["stage_id"] == "eng-review" and field(w, "status")["shown"] == "matching"


def test_a_task_moved_to_another_pipeline_pauses_the_pair(world):
    from backend.tests.helpers.engine import pipeline

    w = paired(world)
    with w.store.transaction() as c:
        pipeline(c, "ops", "Ops", stages=({"name": "Triage", "owner": "assignee"},))
        E.refile(c, w.tid, "Ops", None, "human:ben", "Ops takes it")
    turn(w)
    with w.store.read() as c:
        view = S.pair_view(c, w.pair)
    assert view["state"] == "paused" and view["paused_line"] == S.AUDIENCE_LINE and writes(w) == []


# ----------------------------------------------------------------------------- who can see it


def test_an_audience_change_pauses_the_pair_cancels_what_it_queued_and_consent_starts_a_new_generation(world):
    w = paired(world)
    retitle(w, "Fix the login page on Safari")
    turn(w, deliver=False)
    action = field(w, "title")["action_id"]
    with w.store.transaction() as c:
        c.execute("UPDATE tasks SET private=1 WHERE id=?", (w.tid,))  # a direct write: no command saw it
    S.reconcile(w.store, [w.pair])
    with w.store.read() as c:
        pair = c.execute("SELECT state, generation FROM issue_sync_pairs WHERE id=?", (w.pair,)).fetchone()
        assert pair["state"] == "paused"
        assert S.pair_view(c, w.pair)["paused_line"] == S.AUDIENCE_LINE
        row = OA.get(c, action)
    assert row is not None and row["state"] == "canceled" and row["last_error"].startswith(S.STALE)
    F.deliver(w.api)
    assert writes(w) == []
    again = F.consent(w.api, w.tid, w.lid)
    assert again["state"] == "active" and again["generation"] > pair["generation"]
    with w.store.read() as c:
        old = c.execute("SELECT state, detached_reason FROM issue_sync_pairs WHERE id=?", (w.pair,)).fetchone()
    assert tuple(old) == ("detached", "consented_again")


def test_an_audience_changed_and_changed_back_still_pauses_from_the_change_log(world):
    w = paired(world)
    S.wake(w.store)  # the cursor starts at the end of the log
    with w.store.transaction() as c:
        c.execute("UPDATE tasks SET private=1 WHERE id=?", (w.tid,))
        c.execute("UPDATE tasks SET private=0 WHERE id=?", (w.tid,))
    woke, _ = S.wake(w.store)
    assert w.pair not in woke
    with w.store.read() as c:
        assert c.execute("SELECT state FROM issue_sync_pairs WHERE id=?", (w.pair,)).fetchone()[0] == "paused"


# ----------------------------------------------------------------------------- the final permit


def test_a_task_that_became_a_counsel_page_copy_is_stopped_at_the_final_permit(world):
    w = paired(world)
    retitle(w, "Fix the login page on Safari")
    turn(w, deliver=False)
    with w.store.transaction() as c:
        c.execute(
            "INSERT INTO bot_files(id, bot_id, scope, identity, title, kind, mime, locator, current_version, "
            "first_activity_at, last_activity_at) VALUES ('terms', 'ops', 'bot', 'terms', 'Terms', 'page', "
            "'text/html', 'tico_blob', 1, '2026-11-30', '2026-11-30')"
        )
        c.execute("INSERT INTO pages(file_id, created_at, updated_at) VALUES ('terms', '2026-11-30', '2026-11-30')")
        c.execute(
            "INSERT INTO rule_reads(task_id, file_id, version, requested_by, created_at) "
            "VALUES (?, 'terms', 1, 'human:ben', '2026-11-30')",
            (w.tid,),
        )
    assert F.deliver(w.api) == ["canceled"]
    assert writes(w) == []
    with w.store.read() as c:
        row = OA.get(c, field(w, "title")["action_id"])
    assert row is not None and "Counsel page copy" in row["last_error"]


def test_a_write_whose_value_changed_before_it_went_is_canceled_and_the_new_one_goes(world):
    w = paired(world)
    retitle(w, "First try")
    turn(w, deliver=False)
    retitle(w, "Second try")
    assert F.deliver(w.api) == ["canceled"]  # the field no longer intends "First try"
    turn(w)
    assert writes(w) == [("set_title", "ENG-7", "Second try")]


def test_a_write_whose_owner_lost_write_access_is_canceled_at_the_permit(world):
    w = paired(world)
    retitle(w, "Fix the login page on Safari")
    turn(w, deliver=False)
    F.grant(w.api, w.tool, "human:ben", level="read")
    assert F.deliver(w.api) == ["canceled"] and writes(w) == []


# ----------------------------------------------------------------------------- unknown outcomes


def test_an_unknown_write_the_issue_shows_is_confirmed_by_its_echo(world):
    w = paired(world)
    w.fake.lost = True  # it lands, but the answer is lost
    retitle(w, "Fix the login page on Safari")
    turn(w)
    assert field(w, "title")["shown"] == "matching" and len(writes(w)) == 1


@pytest.mark.parametrize("winner", ["tico", "external"])
def test_an_unknown_write_is_superseded_by_the_side_its_owner_picks(world, winner):
    w = paired(world)
    w.fake.fail = TimeoutError("no answer")
    retitle(w, "Ours")
    S.reconcile(w.store, [w.pair])
    assert F.deliver(w.api) == ["unknown"]
    S.reconcile(w.store, [w.pair])
    shown = field(w, "title")
    assert shown["shown"] == "needs_you" and shown["hold"]["code"] == "unknown"
    lost = shown["action_id"]
    r = w.api.post(f"/api/v2/outbound-actions/{lost}/superseded", json={"winner": winner}, headers=headers("ben-test"))
    assert r.status_code == 200, r.text
    turn(w)
    if winner == "tico":
        assert w.fake.issues["ENG-7"].title == "Ours" and writes(w)[-1] == ("set_title", "ENG-7", "Ours")
    else:
        assert task(w)["title"] == "Fix the login page" and len(writes(w)) == 1
    assert field(w, "title")["shown"] == "matching"
    with w.store.read() as c:
        row = OA.get(c, lost)
    assert row is not None and row["state"] == "unknown"
    assert json.loads(row["metadata"])["_tico"]["superseded"]["winner"] == winner
    looked = len(w.fake.calls)
    OA.reconcile_pass(w.store)
    assert len(w.fake.calls) == looked  # a superseded row is never looked up again
    again = w.api.post(
        f"/api/v2/outbound-actions/{lost}/superseded", json={"winner": winner}, headers=headers("ben-test")
    )
    assert again.status_code == 409


def test_someone_who_may_work_the_task_supersedes_an_unknown_write_they_were_not_asked_about(world):
    w = paired(world)
    w.fake.fail = TimeoutError("no answer")
    retitle(w, "Ours")
    S.reconcile(w.store, [w.pair])
    assert F.deliver(w.api) == ["unknown"]
    S.reconcile(w.store, [w.pair])
    lost = field(w, "title")["action_id"]
    with w.store.transaction() as c:  # Cara now asked for the task; the outcome question went to Ben
        c.execute("UPDATE tasks SET requester_id='human:cara' WHERE id=?", (w.tid,))
    url = f"/api/v2/outbound-actions/{lost}/superseded"
    r = w.api.post(url, json={"winner": "tico"}, headers=headers("cara-test"))
    assert r.status_code == 200, r.text
    assert w.api.post(url, json={"winner": "tico"}, headers=headers("ben-test")).status_code == 404


def test_a_sync_write_says_nothing_of_its_state_to_someone_who_may_not_work_its_task(world):
    w = paired(world)
    retitle(w, "Ours")
    turn(w)
    with w.store.read() as c:
        done = c.execute("SELECT id FROM outbound_actions WHERE channel=?", (w.flavor.name,)).fetchone()[0]
    r = w.api.post(f"/api/v2/outbound-actions/{done}/superseded", json={"winner": "tico"}, headers=headers("cara-test"))
    assert r.status_code == 404 and "sent" not in r.text, r.text
    missing = w.api.post(
        "/api/v2/outbound-actions/nope/superseded", json={"winner": "tico"}, headers=headers("cara-test")
    )
    assert missing.status_code == 404 and missing.json()["error"] == r.json()["error"]


def test_only_an_unknown_sync_write_is_superseded(world):
    w = paired(world)
    retitle(w, "Ours")
    turn(w)
    with w.store.read() as c:
        done = c.execute("SELECT id FROM outbound_actions WHERE channel=?", (w.flavor.name,)).fetchone()[0]
    r = w.api.post(f"/api/v2/outbound-actions/{done}/superseded", json={"winner": "tico"}, headers=headers("ben-test"))
    assert r.status_code == 409


# ----------------------------------------------------------------------------- waking and sweeping


def test_a_direct_sql_title_write_is_found_in_the_change_log(world):
    w = paired(world)
    assert S.wake(w.store) == ([], True)  # no cursor yet: a sweep is due
    with w.store.transaction() as c:
        c.execute("UPDATE tasks SET title='Fixed by a script' WHERE id=?", (w.tid,))
    woke, due = S.wake(w.store)
    assert woke == [w.pair] and not due
    S.reconcile(w.store, woke)
    F.deliver(w.api)
    assert writes(w) == [("set_title", "ENG-7", "Fixed by a script")]


def test_the_issue_s_own_change_is_read_by_the_sweep_at_once_after_a_gap_in_the_change_log(world):
    w = paired(world)
    S.step(w.store, clock=lambda: 1000.0)  # the first turn after a start sweeps
    w.fake.issues["ENG-7"].title = "Changed in the tracker"
    S.step(w.store, clock=lambda: 1010.0)  # nothing names the task and the sweep is not due
    assert task(w)["title"] == "Fix the login page"
    with w.store.transaction() as c:  # the log was pruned past the engine's cursor
        top = c.execute("SELECT MAX(seq) FROM changes").fetchone()[0]
        c.execute(
            "INSERT INTO changes(topic, kind, subject_id, created_at) VALUES ('setup', 'org', 'org', ?)", (H.now(),)
        )
        c.execute("DELETE FROM changes WHERE seq<=?", (top,))
        c.execute("UPDATE issue_sync_cursor SET seq=? WHERE name='changes'", (top - 5,))
    S.step(w.store, clock=lambda: 1020.0)
    assert task(w)["title"] == "Changed in the tracker"


def test_a_sweep_is_due_every_five_minutes(world):
    w = paired(world)
    S.step(w.store, clock=lambda: 1000.0)
    w.fake.issues["ENG-7"].title = "Changed in the tracker"
    S.step(w.store, clock=lambda: 1299.0)
    assert task(w)["title"] == "Fix the login page"
    S.step(w.store, clock=lambda: 1300.0)
    assert task(w)["title"] == "Changed in the tracker"


# ----------------------------------------------------------------------------- the integration's identity


def test_the_integration_writes_only_the_title_and_only_of_a_paired_task(world):
    w = paired(world)
    actor = S.integration_actor(w.tool)
    other = F.linked_task(w.api, w.flavor, w.tool, key="ENG-8", title="Not paired")[0]
    with w.store.transaction() as c:
        with pytest.raises(H.Refused):
            H.task_update(c, actor, w.tid, private=True)
        with pytest.raises(H.Refused) as refused:
            H.task_update(c, actor, other, title="Not mine")
        assert "not found" in str(refused.value).lower()
    with w.store.transaction() as c:
        assert S.integration_exists(c, actor) and not S.integration_exists(c, S.integration_actor("nowhere"))


# ----------------------------------------------------------------------------- the engine names no provider


def test_the_engine_imports_no_provider_by_name():
    source = pathlib.Path(S.__file__).read_text()
    names: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            names += [f"{node.module or ''}.{a.name}" for a in node.names]
    trackers = ("jira", "linear", "github", "gitlab", "asana", "trello", "shortcut")
    assert not [n for n in names if any(t in n.lower() for t in trackers)], names


def test_a_sync_occurrence_key_is_tico_s_own(world):
    w = world
    with w.store.transaction() as c:
        with pytest.raises(Exception, match="Tico's own"):
            OA.enqueue(
                c,
                w.store.settings,
                actor="human:ben",
                channel=w.flavor.name,
                operation="set_title",
                destination="ENG-7",
                occurrence_key="sync:p:1:title:abc",
                payload={"title": "x"},
                connection_id=w.tool,
            )


# ----------------------------------------------------------------------------- more of the gate and the owner's answers


def test_an_unknown_write_the_gate_looks_up_and_finds_done_settles_the_field(world):
    w = paired(world)
    w.fake.fail = TimeoutError("no answer")
    retitle(w, "Ours")
    S.reconcile(w.store, [w.pair])
    assert F.deliver(w.api) == ["unknown"]
    w.fake.issues["ENG-7"].title = "Ours"  # it went after all
    OA.reconcile_pass(w.store)
    with w.store.read() as c:
        assert OA.get(c, field(w, "title")["action_id"])["state"] == "done"
    assert S.settled(w.store) == [w.pair]
    S.reconcile(w.store, S.settled(w.store))
    assert field(w, "title")["shown"] == "matching" and field(w, "title")["base"] == "Ours"


def test_a_failed_write_waits_on_the_owner_until_they_retry_it(world):
    w = paired(world)
    w.fake.fail = OA.Refused("the tracker said no")
    retitle(w, "Ours")
    turn(w)
    shown = field(w, "title")
    assert shown["shown"] == "needs_you" and shown["hold"]["code"] == "failed"
    waited = resolve(w, "title", "wait")
    assert waited.status_code == 200, waited.text
    assert field(w, "title")["hold"]["waited_at"] and field(w, "title")["needs_owner"] == 0
    turn(w)
    assert len(writes(w)) == 1  # waiting: nothing is tried again
    r = resolve(w, "title", "retry")
    assert r.status_code == 200, r.text
    turn(w)
    assert writes(w) == [("set_title", "ENG-7", "Ours")] * 2  # the refused attempt, then the retry
    assert w.fake.issues["ENG-7"].title == "Ours" and field(w, "title")["shown"] == "matching"


def test_an_answer_to_a_field_that_waits_on_no_one_is_refused(world):
    w = paired(world)
    assert resolve(w, "title", "keep_tico").status_code == 409
    w.fake.issues["ENG-7"].status_id = "s-limbo"
    turn(w)
    assert resolve(w, "status", "move_as_me").status_code == 409  # not a held move
    assert resolve(w, "status", "keep_external").status_code == 409  # its status maps to no stage


def test_the_task_shows_its_sync_and_each_field(world):
    w = paired(world)
    move(w, "eng-review")
    move(w, "eng-qa")
    turn(w)
    r = w.api.get(f"/api/v2/tasks/{w.tid}/sync", headers=headers("ben-test"))
    assert r.status_code == 200, r.text
    fields = {f["field"]: f for f in r.json()["pair"]["fields"]}
    assert fields["title"]["shown"] == "matching"
    assert fields["status"]["line"] == f"Not shown in {w.flavor.label}"


@pytest.mark.parametrize(
    ("change", "said"),
    [
        ("UPDATE issue_sync_pairs SET generation=generation+1 WHERE id=:pair", "confirmed again or resolved"),
        ("UPDATE task_links SET item_key='ENG-99' WHERE id=:link", "link it syncs through is gone"),
        ("UPDATE issue_sync_fields SET action_id=NULL WHERE pair_id=:pair", "no longer waits on this write"),
    ],
)
def test_a_sync_write_made_stale_before_it_went_is_canceled_at_the_permit(world, change, said):
    w = paired(world)
    move(w, "eng-review")
    turn(w, deliver=False)
    with w.store.transaction() as c:
        c.execute(change, {"pair": w.pair, "link": w.lid})
    assert F.deliver(w.api) == ["canceled"] and writes(w) == []
    with w.store.read() as c:
        row = c.execute("SELECT last_error FROM outbound_actions WHERE channel=?", (w.flavor.name,)).fetchone()
    assert said in row[0]


def test_a_status_write_whose_stage_moved_on_is_canceled_and_a_stopped_connection_sends_nothing(world):
    w = paired(world)
    move(w, "eng-review")
    turn(w, deliver=False)
    move(w, "eng-build", why="Not ready")
    assert F.deliver(w.api) == ["canceled"]
    move(w, "eng-review")
    turn(w, deliver=False)
    with w.store.transaction() as c:  # its connection is no longer one the tracker takes as a record integration
        c.execute("UPDATE issue_sync_pairs SET connection_id='elsewhere' WHERE id=?", (w.pair,))
    assert F.deliver(w.api) == ["canceled"] and writes(w) == []


def test_the_worker_starts_once_comes_back_and_rings(api, monkeypatch):
    import threading

    from backend import background

    turned = threading.Event()
    die = {"once": False}

    def step(store, clock=None):
        turned.set()
        if die["once"]:
            die["once"] = False
            raise SystemExit  # the worker's thread ends, as when it dies
        return 0

    monkeypatch.setattr(S, "_state", {"store": None, "swept": None, "sweeping": False})
    monkeypatch.setattr(S, "step", step)
    monkeypatch.setattr(threading, "excepthook", lambda args: None)  # the death below is on purpose
    S.ensure()  # nothing before the first start
    assert "loop" not in S._state
    S.start(F.store(api))
    try:
        assert turned.wait(10)
        turned.clear()
        S.ring()  # a ring is a turn now, not after the worker's wait
        assert turned.wait(10)
        turned.clear()
        die["once"] = True
        S.ring()
        assert turned.wait(10)
        background.join(list(S._state["loop"].threads), 10)  # it has died
        assert not any(t.is_alive() for t in S._state["loop"].threads)
        turned.clear()
        S.ensure()  # the scheduler's tick brings a dead worker back
        S.ring()
        assert turned.wait(10)
    finally:
        S._state["loop"].stop()


# ----------------------------------------------------------------------------- orderings the review found


@pytest.mark.parametrize("changed_back", [False, True])
def test_an_audience_change_the_engine_has_not_read_yet_stops_the_write_at_its_permit(world, changed_back):
    w = paired(world)
    S.wake(w.store)  # the engine has read the log up to here
    retitle(w, "Fix the login page on Safari")
    S.reconcile(w.store, [w.pair])
    with w.store.transaction() as c:  # the outbound worker gets its permit before the engine reads the log again
        c.execute("UPDATE tasks SET private=1 WHERE id=?", (w.tid,))
        if changed_back:
            c.execute("UPDATE tasks SET private=0 WHERE id=?", (w.tid,))
    assert F.deliver(w.api) == ["canceled"] and writes(w) == []
    with w.store.read() as c:
        view = S.pair_view(c, w.pair)
    assert view["state"] == "paused" and view["paused_line"] == S.AUDIENCE_LINE


def test_a_stage_moved_after_its_status_went_out_is_sent_next(world):
    w = paired(world)
    move(w, "eng-review")
    S.reconcile(w.store, [w.pair])
    F.deliver(w.api)  # In review lands; before the engine reads it, the task goes back to Build
    move(w, "eng-build", why="Not ready")
    turn(w)
    assert writes(w) == [("set_status", "ENG-7", "s-review"), ("set_status", "ENG-7", "s-doing")]
    assert task(w)["stage_id"] == "eng-build" and field(w, "status")["shown"] == "matching"


def test_a_read_taken_before_a_title_write_landed_never_takes_the_old_title_back(world):
    w = paired(world)
    retitle(w, "Ours")
    S.reconcile(w.store, [w.pair])
    stale = S.read(
        w.store, [{"id": w.pair, "provider": w.flavor.name, "connection_id": w.tool, "external_id": "ENG-7"}]
    )
    F.deliver(w.api)  # the write lands after that read
    with w.store.read() as c:
        generation = c.execute("SELECT generation FROM issue_sync_pairs WHERE id=?", (w.pair,)).fetchone()[0]
    with w.store.transaction() as c:
        assert S.settle_pair(c, w.store.settings, w.pair, generation, stale[w.pair]) == "again"
    assert task(w)["title"] == "Ours" and field(w, "title")["base"] == "Ours"
    turn(w)
    assert task(w)["title"] == "Ours" and len(writes(w)) == 1


def test_a_read_taken_before_a_status_write_landed_never_moves_the_task_back(world):
    w = paired(world)
    move(w, "eng-review")
    S.reconcile(w.store, [w.pair])
    stale = S.read(
        w.store, [{"id": w.pair, "provider": w.flavor.name, "connection_id": w.tool, "external_id": "ENG-7"}]
    )
    F.deliver(w.api)
    with w.store.read() as c:
        generation = c.execute("SELECT generation FROM issue_sync_pairs WHERE id=?", (w.pair,)).fetchone()[0]
    with w.store.transaction() as c:
        S.settle_pair(c, w.store.settings, w.pair, generation, stale[w.pair])
    assert task(w)["stage_id"] == "eng-review"
    turn(w)
    assert task(w)["stage_id"] == "eng-review" and len(writes(w)) == 1


def test_an_equivalent_status_on_the_issue_while_the_task_moves_is_no_conflict(world):
    w = paired(world)  # Doing, in Build
    w.fake.issues["ENG-7"].status_id = "s-todo"  # To do maps in to Build too
    move(w, "eng-review")
    turn(w)
    assert field(w, "status")["shown"] == "matching"
    assert writes(w) == [("set_status", "ENG-7", "s-review")] and task(w)["stage_id"] == "eng-review"


def test_a_sync_owner_who_may_no_longer_work_the_task_cannot_move_it_as_themselves(world):
    w = paired(world)
    move(w, "eng-review")
    turn(w)
    move(w, "eng-qa")
    turn(w)
    w.fake.issues["ENG-7"].status_id = "s-ship"
    turn(w)
    assert field(w, "status")["hold"]["code"] == "held"
    with w.store.transaction() as c:  # the task changes hands: Ben, who owns its sync, no longer asked for it
        c.execute("UPDATE tasks SET requester_id='human:ana' WHERE id=?", (w.tid,))
    r = resolve(w, "status", "move_as_me", why="Shipped in the tracker")
    assert r.status_code == 403, r.text
    assert task(w)["stage_id"] == "eng-qa"


def test_a_status_write_queued_before_the_issue_left_its_project_never_goes(world):
    w = world
    body = {"pipeline_id": "eng", "provider": w.flavor.name, "connection_id": w.tool, "scope": "ENG", "rows": MAP}
    assert w.api.post("/api/v2/issue-sync/maps", json=body, headers=headers("ana-test")).status_code == 200
    paired(w)
    move(w, "eng-review")
    S.reconcile(w.store, [w.pair])
    w.fake.issues["ENG-7"].scope = "OPS"
    S.reconcile(w.store, [w.pair])
    assert F.deliver(w.api) == [] and writes(w) == []
    assert field(w, "status")["hold"]["code"] == "remap"


def test_keep_external_takes_what_the_issue_shows_now(world):
    w = paired(world)
    retitle(w, "Ours")
    w.fake.issues["ENG-7"].title = "Theirs"
    turn(w)
    w.fake.issues["ENG-7"].title = "Theirs, edited again"
    turn(w)
    assert resolve(w, "title", "keep_external").status_code == 200
    assert task(w)["title"] == "Theirs, edited again"


def test_keep_external_answers_a_title_too_long_for_the_tracker(world):
    w = paired(world)
    retitle(w, "Fix the login page " + "x" * w.flavor.max_title)
    turn(w)
    assert field(w, "title")["hold"]["code"] == "too_long"
    r = resolve(w, "title", "keep_external")
    assert r.status_code == 200, r.text
    assert task(w)["title"] == "Fix the login page" and field(w, "title")["shown"] == "matching"


def test_retry_sends_the_side_its_owner_chose_again(world):
    w = paired(world, remote_title="Login broken")
    w.fake.fail = OA.Refused("the tracker said no")
    assert resolve(w, "title", "keep_tico").status_code == 200
    turn(w)
    assert field(w, "title")["hold"]["code"] == "failed"
    assert resolve(w, "title", "retry").status_code == 200
    turn(w)
    assert w.fake.issues["ENG-7"].title == "Fix the login page" and field(w, "title")["shown"] == "matching"


def test_a_restart_sweeps_from_the_first_pair_not_where_a_sweep_stopped(world):
    w = paired(world)
    w.fake.issues["ENG-7"].title = "Changed in the tracker"
    with w.store.transaction() as c:  # an earlier sweep stopped past every pair
        c.execute(
            "INSERT INTO issue_sync_cursor(name, seq, after_id, updated_at) VALUES ('sweep', 0, '~', ?)", (H.now(),)
        )
    S.step(w.store, clock=lambda: 1000.0)  # the first turn after a start
    assert task(w)["title"] == "Changed in the tracker"


def test_a_held_move_whose_issue_moved_to_an_unmapped_status_has_nowhere_to_move(world):
    w = paired(world)
    move(w, "eng-review")
    turn(w)
    move(w, "eng-qa")
    turn(w)
    w.fake.issues["ENG-7"].status_id = "s-ship"  # held at Ana's OK
    turn(w)
    assert field(w, "status")["hold"]["detail"]["target"] == "eng-ship"
    w.fake.issues["ENG-7"].status_id = "s-qa"  # a status the map has no stage for
    turn(w)
    assert field(w, "status")["hold"]["detail"]["target"] is None
    r = resolve(w, "status", "move_as_me", why="Shipped in the tracker")
    assert r.status_code == 409 and task(w)["stage_id"] == "eng-qa"


def test_an_issue_moved_to_another_status_of_the_baseline_stage_is_no_conflict(world):
    w = world
    with w.store.transaction() as c:  # In review goes out as QA (sent only); In review comes back in as Review
        c.execute("UPDATE issue_sync_map_rows SET outbound=0 WHERE map_id=? AND status_id='s-review'", (w.map_id,))
        c.execute(
            "INSERT INTO issue_sync_map_rows(map_id, stage_id, status_id, status_name, inbound, outbound) "
            "VALUES (?,'eng-review','s-qa','QA',0,1)",
            (w.map_id,),
        )
    paired(w)
    move(w, "eng-review")
    turn(w)
    assert writes(w) == [("set_status", "ENG-7", "s-qa")]
    w.fake.issues["ENG-7"].status_id = "s-review"  # the same stage, by another status
    move(w, "eng-ship", why="Ready")
    turn(w)
    assert field(w, "status")["shown"] == "matching"
    assert writes(w)[-1] == ("set_status", "ENG-7", "s-ship") and task(w)["stage_id"] == "eng-ship"


def test_a_confirmed_title_write_never_lets_a_stale_status_read_move_the_task(world):
    w = paired(world)
    retitle(w, "Ours")
    S.reconcile(w.store, [w.pair])
    w.fake.issues["ENG-7"].status_id = "s-review"  # read now, before the write lands
    stale = S.read(
        w.store, [{"id": w.pair, "provider": w.flavor.name, "connection_id": w.tool, "external_id": "ENG-7"}]
    )
    F.deliver(w.api)
    w.fake.issues["ENG-7"].status_id = "s-doing"  # moved back before the engine looked again
    with w.store.read() as c:
        generation = c.execute("SELECT generation FROM issue_sync_pairs WHERE id=?", (w.pair,)).fetchone()[0]
    with w.store.transaction() as c:
        assert S.settle_pair(c, w.store.settings, w.pair, generation, stale[w.pair]) == "again"
    assert task(w)["stage_id"] == "eng-build"
    with w.store.read() as c:
        moves = c.execute(
            "SELECT COUNT(*) FROM events WHERE target=? AND action LIKE 'task.mov%'", (w.tid,)
        ).fetchone()[0]
    assert moves == 0


def test_an_audience_changed_and_back_before_the_first_wake_pauses_the_pair(world):
    w = paired(world)  # no cursor yet: the engine has never read the log
    with w.store.transaction() as c:
        c.execute("UPDATE tasks SET private=1 WHERE id=?", (w.tid,))
        c.execute("UPDATE tasks SET private=0 WHERE id=?", (w.tid,))
    S.wake(w.store)
    with w.store.read() as c:
        view = S.pair_view(c, w.pair)
    assert view["state"] == "paused" and view["paused_line"] == S.AUDIENCE_LINE


def test_a_first_wake_leaves_a_pair_whose_audience_never_changed_active(world):
    w = paired(world)
    retitle(w, "Ours")
    S.wake(w.store)
    with w.store.read() as c:
        assert S.pair_view(c, w.pair)["state"] == "active"
