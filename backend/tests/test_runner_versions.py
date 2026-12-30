"""Runner versions: comparison, the range a server accepts, claim gating and what Health and Computers show."""

import pytest

from backend import releases, runner_online, runner_versions
from backend.tests.helpers.api import assign, get, post, ready, runner  # noqa: F401
from backend.tests.helpers.events import live  # noqa: F401


@pytest.fixture(autouse=True)
def server_release(monkeypatch):
    monkeypatch.setenv("TICO_VERSION", "0.3.0")
    monkeypatch.setattr(runner_versions, "MIN_RUNNER_RELEASE", "0.2.0")
    monkeypatch.setattr(releases, "CHECKER", releases.Checker())


def report(api, r, release, kind="mac", update=None, **extra):
    body = {
        "version": "test",
        "platform": "test",
        "readiness": {"ops": True},
        "release": release,
        "kind": kind,
        **extra,
    }
    if update:
        body["update"] = update
    return post(api, "runners/heartbeat", body, token=r["token"])


def queue_work(api):
    r = runner(api)
    assign(api, r, "ops")
    ready(api, r, ["ops"])
    post(api, "chat/ops", {"text": "Work for the runner"})
    return r


def test_states_against_the_servers_release():
    state = runner_versions.state
    assert state("0.3.0") == "current" and state("0.4.0") == "current"  # a newer runner still works
    assert state("0.2.5", server="0.2.9") == "needs_update" and state("0.2.0", server="0.2.9") == "needs_update"
    assert state("0.1.9") == "incompatible" and state("0.1.9", "updating") == "incompatible"
    assert state("0.2.5", "updating", server="0.2.9") == "updating"
    assert state("dev") == "unknown" and state("") == "unknown"  # not on a release: never paused
    assert state("0.3.0-rc.1") == "needs_update"  # a release outranks its candidates
    assert state("0.2.5", server="dev") == "unknown"
    assert not runner_versions.incompatible("dev") and not runner_versions.incompatible("")


def test_a_runner_more_than_the_window_behind_the_server_is_paused_until_it_updates(monkeypatch):
    """The standing window (MAX_RUNNER_LAG patch releases on the server's minor line) pauses a runner that stopped
    updating, so no compatibility path has to outlive it; MIN_RUNNER_RELEASE still holds below it."""
    lag, incompatible, floor = runner_versions.MAX_RUNNER_LAG, runner_versions.incompatible, runner_versions.floor
    monkeypatch.setattr(runner_versions, "MIN_RUNNER_RELEASE", "0.6.450")
    server = "0.6.%d" % (470 + lag)
    assert floor(server) == "0.6.470" and not incompatible("0.6.470", server) and incompatible("0.6.469", server)
    assert not incompatible("0.7.2", server)  # newer than the server
    assert incompatible("0.5.999", "0.6.3") and incompatible("0.6.999", "1.0.0")  # an older minor or major line
    assert floor("0.6.452") == "0.6.450" and incompatible("0.6.449", "0.6.452")  # the fixed floor is later
    assert incompatible("0.6.450-rc.1", "dev") and not incompatible("0.6.450", "dev")  # a dev server: the floor alone
    # A candidate of the floor release is below the floor, but a server on that candidate takes its own runner.
    assert not incompatible("0.6.450-rc.1", "0.6.450-rc.1") and incompatible("0.6.450-rc.1", "0.6.450-rc.2")
    assert not incompatible("", server) and not incompatible("dev", server)  # a runner on no release
    # A release candidate server takes a runner on its own candidate, and the window ignores candidates' order.
    assert not incompatible("0.7.0-rc.1", "0.7.0-rc.1") and not incompatible("0.7.0-rc.2", "0.7.0")
    assert runner_versions.state("0.6.469", server=server) == "incompatible"
    assert runner_versions.view({"release": "0.6.469"}, server)["min_runner"] == "0.6.470"


def test_the_window_counts_on_into_the_line_before_a_new_one():
    """A company that moves from v0.6.618 to v0.7.0 keeps its computers working while they update."""
    incompatible, floor = runner_versions.incompatible, runner_versions.floor
    assert not incompatible("0.6.618", "0.7.0") and runner_versions.state("0.6.618", server="0.7.0") == "needs_update"
    assert floor("0.7.0") == "0.6.604" and not incompatible("0.6.604", "0.7.0") and incompatible("0.6.603", "0.7.0")
    assert floor("0.7.14") == "0.6.618" and not incompatible("0.6.618", "0.7.14")  # its last release that takes one
    assert floor("0.7.15") == "0.7.0" and incompatible("0.6.618", "0.7.15") and not incompatible("0.7.0", "0.7.15")
    assert incompatible("0.7.99", "0.8.0")  # a line with no entry takes only its own runners


def test_an_incompatible_runner_does_not_claim(api, monkeypatch):
    monkeypatch.setenv("TICO_VERSION", "0.2.9")
    r = queue_work(api)
    report(api, r, "0.1.0")
    reply = post(api, "jobs/claim", {"bot": None}, token=r["token"])
    assert reply["attempt"] is None and "0.2.0 or later" in reply["paused"] and "paused" in reply["paused"]
    report(api, r, "0.2.1")  # it updated
    assert post(api, "jobs/claim", {"bot": None}, token=r["token"])["attempt"]["bot"] == "ops"


def test_outdated_is_behind_the_servers_release_or_unknown():
    outdated = runner_versions.outdated
    assert outdated("0.2.9") and outdated("0.3.0-rc.1")  # older
    assert not outdated("0.3.0") and not outdated("0.4.0")  # equal or newer
    assert outdated("dev") and outdated("")  # unknown
    assert not outdated("dev", server="dev") and not outdated(
        "0.1.0", server="dev"
    )  # a dev server has nothing to compare


def test_heartbeat_stores_release_and_commit_and_nudges_the_owner_once_per_server_release(api, monkeypatch):
    r = runner(api, operator="ben", label="Ben's Mac")
    commit = "a" * 40

    def notices():
        with api.app.state.store.read() as c:
            return [
                row["body"]
                for row in c.execute(
                    "SELECT body FROM messages WHERE recipient_id='human:ben' AND kind='notice' ORDER BY created_at"
                )
            ]

    report(api, r, "0.3.0", commit=commit)
    machine = next(m for m in get(api, "operations", token="ben-test")["computers"] if m["id"] == r["runner_id"])
    assert machine["update"]["release"] == "0.3.0" and machine["update"]["commit"] == commit
    assert machine["update"]["outdated"] is False and notices() == []

    report(api, r, "0.2.5", commit=commit)
    assert notices() == []  # it gets time to update itself first
    monkeypatch.setattr(runner_versions, "NUDGE_AFTER_S", 0)
    report(api, r, "0.2.5", commit=commit)
    report(api, r, "0.2.5", commit=commit)  # every heartbeat after: no repeat
    assert len(notices()) == 1 and "Ben's Mac" in notices()[0] and "0.3.0" in notices()[0]
    machine = next(m for m in get(api, "operations", token="ben-test")["computers"] if m["id"] == r["runner_id"])
    assert machine["update"]["outdated"] is True and machine["update"]["server_release"] == "0.3.0"

    monkeypatch.setenv("TICO_VERSION", "0.4.0")  # a new server release: one more nudge
    report(api, r, "0.2.5")
    report(api, r, "0.2.5")
    assert len(notices()) == 2 and "0.4.0" in notices()[1]


def ben_notices(api):
    with api.app.state.store.read() as c:
        return [
            row["body"]
            for row in c.execute(
                "SELECT body FROM messages WHERE recipient_id='human:ben' AND kind='notice' ORDER BY created_at"
            )
        ]


def behind_for_two_hours(api, r):
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE runner_versions SET outdated_since=? WHERE runner_id=?",
            (runner_versions.H.shift(runner_versions.H.now(), seconds=-7200), r["runner_id"]),
        )


def test_a_new_server_release_restarts_the_wait_before_a_nudge(api, monkeypatch):
    r = runner(api, operator="ben", label="Ben's Mac")
    report(api, r, "0.2.5")
    behind_for_two_hours(api, r)
    report(api, r, "0.2.5")
    assert len(ben_notices(api)) == 1
    monkeypatch.setenv("TICO_VERSION", "0.4.0")  # it gets its hour to take this one by itself too
    report(api, r, "0.2.5")
    assert len(ben_notices(api)) == 1
    behind_for_two_hours(api, r)
    report(api, r, "0.2.5")
    assert len(ben_notices(api)) == 2 and "0.4.0" in ben_notices(api)[1]


def test_a_pinned_computer_shows_outdated_but_its_owner_is_not_nudged(api):
    r = runner(api, operator="ben", label="Ben's Mac")
    pinned = {"state": "pinned", "target": "0.3.0", "error": "pinned to this release; the server runs 0.3.0"}
    report(api, r, "0.2.5", update=pinned)
    behind_for_two_hours(api, r)
    report(api, r, "0.2.5", update=pinned)
    assert ben_notices(api) == []
    machine = next(m for m in get(api, "operations", token="ben-test")["computers"] if m["id"] == r["runner_id"])
    assert machine["update"]["outdated"] is True and machine["update"]["update_state"] == "pinned"


def test_repeated_update_deferrals_show_the_blocked_cause_in_health_and_release_the_hold(api, tmp_path, monkeypatch):
    monkeypatch.setenv("TICO_VERSION", "0.2.9")  # inside the window: still given work
    from runner_support import release_update as ru

    r = queue_work(api)
    report(api, r, "0.2.5", update={"state": "updating", "target": "0.2.9", "error": ""})
    reason = "the runner binary is not published yet"
    for _ in range(ru.MAX_DEFERRALS):
        outcome = ru.defer_update(tmp_path, "0.2.9", reason)
        report(api, r, "0.2.5", update=outcome)
        with api.app.state.store.read() as c:
            assert not runner_versions.holding_since(c, r["runner_id"])
    body = get(api, "health")
    machine = next(m for m in body["computers"] if m["id"] == r["runner_id"])
    assert machine["update"]["update_state"] == "blocked"
    assert machine["update"]["error"] == outcome["error"] and reason in outcome["error"]
    check = next(c for c in body["checks"] if c["id"] == "runners")
    assert check["status"] == "warn" and outcome["error"] in check["summary"]
    assert post(api, "jobs/claim", {"bot": None}, token=r["token"])["attempt"]["bot"] == "ops"


def test_transient_update_retries_never_report_a_hold_or_blocked_in_health(api, tmp_path, monkeypatch):
    monkeypatch.setenv("TICO_VERSION", "0.2.9")  # inside the window: still given work
    from runner_support import release_update as ru

    r = queue_work(api)
    for reason in ("active work", "checkout lock busy", "Git gate busy") * 3:
        outcome = ru.defer_update(tmp_path, "0.2.9", reason, transient=True)
        report(api, r, "0.2.5", update=outcome)
        with api.app.state.store.read() as c:
            assert not runner_versions.holding_since(c, r["runner_id"])
        machine = next(m for m in get(api, "health")["computers"] if m["id"] == r["runner_id"])
        assert machine["update"]["update_state"] == "idle"
    assert post(api, "jobs/claim", {"bot": None}, token=r["token"])["attempt"]["bot"] == "ops"


def test_queued_work_says_it_waits_for_the_computer_to_update_only_once_the_computer_stops_taking_work(api):
    """A computer due an update keeps claiming for 20 minutes, then takes no new work until its running turns end.
    Chat and task said only "Queued" for that hold; now they say why, and only while it lasts."""
    from backend import health, maintenance_health
    from backend.store import H

    r = runner(api, label="Team box")
    assign(api, r, "ops")
    chat = post(api, "chat/ops", {"text": "Are you there?"})
    task = post(api, "tasks", {"owner": "ops", "title": "Check the invoices", "body": "Today."})
    store = api.app.state.store
    queued, held = (
        ("Saved — queued", "Queued"),
        ("Saved — waiting for the computer to update", "Waiting for the computer to update"),
    )

    def shown():
        label = get(api, f"conversations/{chat['conversation_id']}/snapshot")["execution"]["label"]
        return label, get(api, f"tasks/{task['id']}")["waiting_for"]

    def update(state, target="0.3.0", release="0.2.5"):
        report(api, r, release, update={"state": state, "target": target, "error": ""})

    def began(minutes):  # the reported state began this long ago
        with store.transaction() as c:
            c.execute(
                "UPDATE runner_versions SET update_since=? WHERE runner_id=?",
                (H.shift(H.now(), minutes=-minutes), r["runner_id"]),
            )

    report(api, r, "0.3.0")
    assert shown() == queued  # claiming as usual
    update("waiting")
    began(19)
    update("waiting")
    assert shown() == queued  # due an update, still claiming
    began(21)
    update("waiting", target="0.3.1")  # a newer target keeps the drain's start
    assert shown() == held
    # Health names the hold and how long it has run; it is still not a queue_idle Tico bug (PR 623).
    with store.transaction() as c:
        c.execute("UPDATE jobs SET created_at=? WHERE bot_id='ops'", (H.shift(H.now(), minutes=-30),))
        online = {x["id"] for x in runner_online.online_rows(c)}
        assert {row["reason"] for row in health._waiting(c, online)[2]} == {"updating"}
        found = {f["check_id"]: f for f in maintenance_health.findings(c, store.settings)}
    assert "queue_idle" not in found
    assert "UTC (1 min), waiting to update." in found["runner_outdated"]["detail"]
    update("updating")  # the hold goes on into the update itself
    with store.read() as c:
        assert runner_versions.holding_since(c, r["runner_id"]) < H.shift(H.now(), seconds=-50)
    assert shown() == held
    # Its update failed: it claims again, and a retry waits a fresh drain time before it holds anything.
    update("failed")
    began(25)
    update("failed")
    assert shown() == queued
    update("waiting")
    assert shown() == queued
    report(api, r, "0.2.5", update={"state": "pinned", "target": "0.3.0", "error": "pinned"})
    assert shown() == queued
    # A Docker update still settling reports `updating` on the server's own release: it claims nothing.
    update("updating", release="0.3.0")
    assert shown() == held
    report(api, r, "0.3.0")  # settled: the label goes on its own
    assert shown() == queued


def check_health(api):
    """One Check health pass (check_health.run_once): its result and the findings it left stored, present or not."""
    from backend.maintenance_steps import check_health as step

    store = api.app.state.store
    result = step.run_once(store, api.app.state.auth, store.settings)
    with store.read() as c:
        stored = {r["key"]: dict(r) for r in c.execute("SELECT * FROM health_findings")}
    return result, stored


def present(stored, runner_id=""):
    return sorted(k for k, f in stored.items() if f["present"] and runner_id in k)


def ago(api, table, column, minutes, runner_id):
    from backend.store import H

    with api.app.state.store.transaction() as c:
        c.execute(f"UPDATE {table} SET {column}=? WHERE runner_id=?", (H.shift(H.now(), minutes=-minutes), runner_id))


def test_a_healthy_update_moving_from_its_drain_to_the_switch_files_nothing(api):
    """A drain behind a turn that worked during the hold, then the switch: the switch keeps the hold's start for
    Health's duration, but it is a move, and an event from a turn that has since finished is one too."""
    from backend.store import H

    r = queue_work(api)
    aid = post(api, "jobs/claim", {"bot": None}, token=r["token"])["attempt"]["id"]
    report(api, r, "0.2.5", update={"state": "waiting", "target": "0.3.0", "error": "", "running": 1})
    for column in ("update_since", "update_changed_at"):
        ago(api, "runner_versions", column, 20, r["runner_id"])
    with api.app.state.store.transaction() as c:  # the turn wrote a minute ago, then finished
        c.execute(
            "INSERT INTO attempt_events(attempt_id,seq,kind,payload,created_at) VALUES(?,1,'tool','{}',?)",
            (aid, H.shift(H.now(), minutes=-1)),
        )
        c.execute("UPDATE attempts SET state='completed',finished_at=? WHERE id=?", (H.now(), aid))
        assert runner_versions.stuck(c) == {}
    report(api, r, "0.2.5", update={"state": "updating", "target": "0.3.0", "error": ""})
    with api.app.state.store.read_transaction() as c:
        row = c.execute("SELECT update_since FROM runner_versions WHERE runner_id=?", (r["runner_id"],)).fetchone()
        assert row["update_since"] < H.shift(H.now(), minutes=-19)  # the hold's start, kept
    result, stored = check_health(api)
    assert not [k for k in result["details"]["filed"] if k.startswith("update_stuck")]
    assert not [k for k in stored if k.startswith("update_stuck")]


def test_a_hung_docker_updater_that_keeps_heartbeating_is_one_finding(api):
    """The sidecar stopped moving while the runner kept its heartbeat: one finding, filed on its first pass, with the
    queued work assigned to the computer and the Docker hold recovery; no other finding says it again. A row from
    before update_changed_at counts an unchanged report from its state's start; a revoked computer is never stuck."""
    r = queue_work(api)
    report(api, r, "0.2.5", kind="docker", update={"state": "updating", "target": "0.3.0", "error": ""})
    ago(api, "runner_versions", "update_since", 16, r["runner_id"])  # it switched 16 minutes ago
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE runner_versions SET update_changed_at=NULL WHERE runner_id=?", (r["runner_id"],))
    report(api, r, "0.2.5", kind="docker", update={"state": "updating", "target": "0.3.0", "error": ""})
    with api.app.state.store.transaction() as c:  # its queued work is old enough for the queue check
        c.execute(
            "UPDATE jobs SET created_at=? WHERE bot_id='ops'",
            (runner_versions.H.shift(runner_versions.H.now(), minutes=-30),),
        )
    result, stored = check_health(api)
    key = "update_stuck:" + r["runner_id"]
    assert key in result["details"]["filed"] and present(stored, r["runner_id"]) == [key]
    # The whole fleet is stuck: no "No computer is set up", no queue, no version line; its own finding speaks for it.
    fleet = ("page:computers", "page:waiting", "page:queue", "page:runners", "page:cloud")
    assert not [k for k in present(stored) if k.split(":", 2)[0] + ":" + k.split(":", 2)[1] in fleet]
    finding = stored[key]
    assert (
        finding["severity"] == "bad"
        and finding["title"] == "Test Mac's update has made no progress for at least 15 min"
    )
    assert "1 queued job is assigned to this computer (ops)." in finding["detail"]
    assert "`docker compose -f runner.compose.yaml logs updater`" in finding["fix"]
    assert "end the hold by hand as docs/updates.md says (A Docker runner)" in finding["fix"]
    report(api, r, "0.2.6", kind="docker", update={"state": "updating", "target": "0.3.0", "error": ""})
    with api.app.state.store.read_transaction() as c:  # a new release reported is progress: the hold goes on
        assert (
            runner_versions.stuck(c) == {}
            and runner_versions.holding_since(c, r["runner_id"]) < finding["first_seen_at"]
        )
    ago(api, "runner_versions", "update_changed_at", 16, r["runner_id"])
    with api.app.state.store.transaction() as c:
        assert set(runner_versions.stuck(c)) == {r["runner_id"]}
        c.execute("UPDATE runners SET revoked_at=? WHERE id=?", (finding["last_seen_at"], r["runner_id"]))
        assert runner_versions.stuck(c) == {}


def test_a_stuck_computer_is_its_own_finding_while_the_fleet_aggregates_go_on_without_it(api):
    """A's update is stuck and B is offline: A's update_stuck, and an aggregate about B alone (A is in neither its count
    nor its total). B comes back: the aggregate clears and A's finding stays. A moves on: its finding clears."""
    a, b = runner(api, label="Mac A"), runner(api, label="Mac B")
    report(api, b, "0.3.0")
    ago(api, "runner_states", "last_seen_at", 30, b["runner_id"])
    report(api, a, "0.2.5", update={"state": "updating", "target": "0.3.0", "error": ""})
    for column in ("update_since", "update_changed_at"):
        ago(api, "runner_versions", column, 16, a["runner_id"])
    check_health(api)
    result, stored = check_health(api)  # the aggregate files on its second pass
    assert present(stored, a["runner_id"]) == ["update_stuck:" + a["runner_id"]]
    assert stored["page:computers"]["present"] and stored["page:computers"]["detail"] == "Every computer is offline."
    report(api, b, "0.3.0")  # B recovers
    result, stored = check_health(api)
    assert "page:computers" in result["details"]["cleared"] and not stored["page:computers"]["present"]
    assert present(stored, a["runner_id"]) == ["update_stuck:" + a["runner_id"]]
    report(api, a, "0.3.0")  # A updated
    result, stored = check_health(api)
    assert "update_stuck:" + a["runner_id"] in result["details"]["cleared"] and not present(stored, a["runner_id"])


def test_a_drain_behind_a_turn_that_stopped_moving_points_at_the_turn(api):
    """A turn still runs but nothing moved for 15 minutes: the finding asks for a look at the stalled run, not patience."""
    r = queue_work(api)
    post(api, "jobs/claim", {"bot": None}, token=r["token"])
    report(api, r, "0.2.5", update={"state": "waiting", "target": "0.3.0", "error": "", "running": 1})
    for column in ("update_since", "update_changed_at"):
        ago(api, "runner_versions", column, 16, r["runner_id"])
    result, stored = check_health(api)
    fix = stored["update_stuck:" + r["runner_id"]]["fix"]
    assert "turns still run on Test Mac but nothing has moved" in fix and "Nothing to do" not in fix
    report(api, r, "0.2.5", update={"state": "waiting", "target": "0.3.0", "error": "", "running": 0})
    ago(api, "runner_versions", "update_since", 16, r["runner_id"])
    ago(api, "runner_versions", "update_changed_at", 16, r["runner_id"])
    _, stored = check_health(api)  # the runner says none runs: its 0 stands over the server's live count
    assert "still run there" not in stored["update_stuck:" + r["runner_id"]]["fix"]


def test_a_stuck_updates_way_out_changing_wakes_its_task_once(api):
    """Its drain waits on a turn that still works (wait), then the turn stops moving (look at it): the same Agent Ops
    task hears the new way out, once, and is woken through the batched wake."""
    from backend import bot_settings as BS
    from backend.store import H

    with api.app.state.store.transaction() as c:
        c.execute("INSERT INTO bots(id,slug,display_name,state) VALUES('botops','botops','Agent Ops','active')")
        c.execute("INSERT INTO bot_config(bot,owner_id) VALUES('botops','ana')")
        BS.write(c, "botops", {"name": "botops", "runtime": "fake", "status": "active"})
    r = queue_work(api)
    aid = post(api, "jobs/claim", {"bot": None}, token=r["token"])["attempt"]["id"]
    report(api, r, "0.2.5", update={"state": "waiting", "target": "0.3.0", "error": "", "running": 1})
    for column in ("update_since", "update_changed_at"):
        ago(api, "runner_versions", column, 46, r["runner_id"])

    def wrote(minutes):  # the turn's event, and the change every event writes, that long ago
        at = H.shift(H.now(), minutes=-minutes)
        with api.app.state.store.transaction() as c:
            c.execute(
                "INSERT OR REPLACE INTO attempt_events(attempt_id,seq,kind,payload,created_at) "
                "VALUES(?,1,'tool','{}',?)",
                (aid, at),
            )
            c.execute("UPDATE changes SET created_at=? WHERE topic='runs' AND subject_id=?", (at, aid))

    def said(task_id):
        with api.app.state.store.read() as c:
            return [
                row[0]
                for row in c.execute(
                    "SELECT m.body FROM messages m JOIN tasks t ON t.conversation_id=m.conversation_id "
                    "WHERE t.id=? AND m.body LIKE 'Now:%'",
                    (task_id,),
                )
            ]

    wrote(1)
    first, stored = check_health(api)
    key = "update_stuck:" + r["runner_id"]
    assert stored[key]["fix"].startswith("Nothing to do by hand") and first["woke"] == 1
    (task,) = first["details"]["tasks"].values()
    wrote(16)
    worse, stored = check_health(api)
    assert stored[key]["fix"].startswith("Agent Ops: turns still run")
    # Its wake goes through the batched wake: out now, or waiting for the wake cap to allow it.
    assert task in worse["details"].get("woke_tasks", []) + worse["details"].get("wake_waiting", [])
    (note,) = said(task)
    assert "Fix:\nAgent Ops: turns still run on Test Mac but nothing has moved" in note
    check_health(api)
    assert len(said(task)) == 1  # said once
    with api.app.state.store.transaction() as c:  # a person took it on: a clear leaves it open for them
        H.task_comment(c, "human:ana", task, "I am watching this computer.", wake=False)
    report(api, r, "0.3.0")  # it updated: the finding clears
    assert key in check_health(api)[0]["details"]["cleared"]
    report(api, r, "0.3.0", update={"state": "updating", "target": "0.3.1", "error": ""})
    for column in ("update_since", "update_changed_at"):
        ago(api, "runner_versions", column, 16, r["runner_id"])
    check_health(api)  # stuck again: the same task hears it is back, with the fix it has now
    with api.app.state.store.read() as c:
        (back,) = [
            row[0]
            for row in c.execute(
                "SELECT m.body FROM messages m JOIN tasks t ON t.conversation_id=m.conversation_id "
                "WHERE t.id=? AND m.body LIKE 'Back:%'",
                (task,),
            )
        ]
    assert "\n\nFix:\n" in back


def test_an_offline_aggregate_that_named_a_now_stuck_computer_clears(api):
    """The Computers aggregate named A and B. B is silent with work queued, so the aggregate would be held for it, but A's
    update is now stuck: the aggregate's text names a computer it no longer speaks for, so it clears."""
    a, b = runner(api, label="Mac A"), runner(api, label="Mac B")
    assign(api, b, "ops")
    for r in (a, b):
        report(api, r, "0.3.0")
        ago(api, "runner_states", "last_seen_at", 30, r["runner_id"])
    check_health(api)
    result, stored = check_health(api)
    assert stored["page:computers"]["present"]
    post(api, "chat/ops", {"text": "Work for B"})  # B is silent now: computer_silent speaks for it
    report(api, a, "0.2.5", update={"state": "updating", "target": "0.3.0", "error": ""})
    for column in ("update_since", "update_changed_at"):
        ago(api, "runner_versions", column, 16, a["runner_id"])
    result, stored = check_health(api)
    assert "page:computers" in result["details"]["cleared"] and "page:computers" not in result["details"]["held"]
    assert present(stored, a["runner_id"]) == ["update_stuck:" + a["runner_id"]]


def test_a_stuck_computers_full_disk_still_shows(api):
    """Only the checks update_stuck speaks for leave a stuck computer out: its full disk is still a Disk space line."""
    import json

    r = runner(api, label="Team box")
    report(api, r, "0.2.5", update={"state": "updating", "target": "0.3.0", "error": ""})
    for column in ("update_since", "update_changed_at"):
        ago(api, "runner_versions", column, 16, r["runner_id"])
    gb = 1024**3
    readiness = {
        "schema_version": 1,
        "runtimes": {},
        "bots": {},
        "disk": {"total_bytes": 100 * gb, "free_bytes": 2 * gb},
    }
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE runner_states SET readiness=? WHERE runner_id=?", (json.dumps(readiness), r["runner_id"]))
    _, stored = check_health(api)
    assert "update_stuck:" + r["runner_id"] in present(stored)
    assert "page:disk:" + r["runner_id"] in present(stored)


def test_computers_show_which_start_through_the_old_runner_package(api):
    """R-2 deletes runner/ only once no computer starts through it: each computer says which package started it, and a
    computer that cannot say (a release from before the report, or offline now) is never counted as clear."""
    old, new, before, gone = (runner(api, label=name) for name in ("Old Mac", "New Mac", "Before", "Gone"))
    assert get(api, "runners/desired", token=old["token"])["features"]["runner_entry"] is True
    report(api, old, "0.3.0", entry="runner")
    report(api, new, "0.3.0", entry="runner_support")
    report(api, before, "0.3.0")  # a runner from before this change sends no entry
    report(api, gone, "0.3.0", entry="runner_support")
    ago(api, "runner_states", "last_seen_at", 10, gone["runner_id"])
    starts = {
        row["label"]: (row["update"]["starts"], row["update"]["starts_label"])
        for row in get(api, "computers")["computers"]
    }
    assert starts == {
        "Old Mac": ("old_package", "With an old start command"),
        "New Mac": ("runner_support", "With the current start command"),
        "Before": ("not_reported", "Not reported"),
        "Gone": ("not_reported", "Not reported"),
    }
    # The Computers page reads the operations list: it says the same.
    assert {
        row["label"]: (row["update"]["starts"], row["update"]["starts_label"])
        for row in get(api, "operations")["computers"]
    } == starts
    # A later report without the field (the runner went back to an older release) is not reported again, not stale.
    report(api, new, "0.3.0")
    assert (
        next(r for r in get(api, "computers")["computers"] if r["label"] == "New Mac")["update"]["starts"]
        == "not_reported"
    )
    # A heartbeat with no release report at all (a runner that has not yet read runners/desired) is not reported either.
    report(api, old, "0.3.0", entry="runner_support")
    post(
        api,
        "runners/heartbeat",
        {"version": "test", "platform": "test", "readiness": {"ops": True}},
        token=old["token"],
    )
    assert next(r for r in get(api, "computers")["computers"] if r["label"] == "Old Mac")["update"]["starts"] == (
        "not_reported"
    )
    # Only the exact clear value is clear: anything else stored (a value from a later release) is not reported.
    assert runner_versions.starts("x", True)["starts"] == "not_reported"
    # A value the server does not know is refused, not stored.
    refused = api.post(
        "/api/v2/runners/heartbeat",
        json={"version": "test", "platform": "test", "readiness": {}, "release": "0.3.0", "kind": "mac", "entry": "x"},
        headers={"Authorization": f"Bearer {old['token']}"},
    )
    assert refused.status_code == 422


def test_a_bot_reads_each_computers_release_and_how_it_starts(api):
    """`tico computer versions` run by a bot listed a computer closed to it (a bot's own cloud computer, owned by its
    operator) with no release, no update state and "Not reported", although the computer reported both (#4374). A bot
    sees each computer's release, runner version, update state and how it starts; the update's error text, its owner,
    repositories and bots stay with the people who may read them."""
    from backend.tests.helpers.tasks_board import bot_token

    closed = runner(api, operator="ben", label="Builder (cloud)")
    update = {"state": "failed", "target": "0.3.0", "error": "cannot write /home/ben/tico"}
    report(api, closed, "0.3.0", kind="linux", entry="runner", update=update)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE runners SET accepts_member_bots=0 WHERE id=?", (closed["runner_id"],))
    bot = bot_token(api)
    row = next(r for r in get(api, "computers", token=bot)["computers"] if r["id"] == closed["runner_id"])
    assert row["release"] == "0.3.0" and row["version"] == "test"
    assert row["update"]["starts"] == "old_package"
    assert row["update"]["starts_label"] == "With an old start command"
    assert row["update"]["state"] == "current" and row["update"]["update_state"] == "failed"
    assert row["update"]["wanted_release"] == "0.3.0"
    assert "error" not in row["update"]
    assert not {"owner_id", "bots", "repositories", "readiness"} & set(row)


def test_a_checkout_runner_below_the_transitional_release_is_told_that_release_first(api, monkeypatch):
    """R-2 deletes the legacy runner/ package. A checkout computer's update runs on its old release's code, and its
    supervisor then starts whatever command its units name; one from before the units moved (v0.6.315, v0.6.351) that
    jumped straight past the deletion would start the old command, fail, roll back and stay stuck. So a Mac or Linux
    runner below TRANSITIONAL_RUNNER_RELEASE, or one that reported no release, is told that release first, and the
    server's own once it is on it. A Docker runner is image based and follows the server's release."""
    monkeypatch.setenv("TICO_VERSION", "0.6.400")
    via = runner_versions.TRANSITIONAL_RUNNER_RELEASE
    assert via == "0.6.351"
    linux, docker, unreported = (runner(api, label=name) for name in ("Linux", "Docker", "Unreported"))
    report(api, linux, "0.6.300", kind="linux")
    report(api, docker, "0.6.300", kind="docker")
    told = lambda r: get(api, "runners/desired", token=r["token"])["version"]
    assert told(linux) == via
    assert told(docker) == "0.6.400"
    assert told(unreported) == via  # never a jump past it
    report(api, linux, via, kind="linux", entry="runner_support")
    assert told(linux) == "0.6.400"
    # A server not yet past the transitional release names its own, as before.
    monkeypatch.setenv("TICO_VERSION", "0.6.340")
    report(api, linux, "0.6.300", kind="linux")
    assert told(linux) == "0.6.340"


def test_a_checkout_that_does_not_start_through_runner_support_is_held_on_its_own_release(api, monkeypatch):
    """`python -m runner` is deleted. A Mac whose launchd job still runs it (v0.6.351 rewrote the plist on disk but cannot
    reload its own job) would update, be started by the old command, fail and roll back. So a Mac or Linux checkout past
    the transitional release that does not report runner_support stays on its own release until it does, and Computers
    says why. Docker starts through its image and follows the server."""
    monkeypatch.setenv("TICO_VERSION", "0.6.400")
    monkeypatch.setattr(runner_versions, "MAX_RUNNER_LAG", 100)  # these computers are far behind on purpose
    old, newer, silent, clear, docker = (
        runner(api, label=name) for name in ("Old job", "Newer", "Silent", "Clear", "Docker")
    )
    report(api, old, "0.6.351", kind="mac", entry="runner")
    report(api, newer, "0.6.360", kind="mac", entry="runner")
    report(api, silent, "0.6.351", kind="linux")
    report(api, clear, "0.6.351", kind="mac", entry="runner_support")
    report(api, docker, "0.6.351", kind="docker")
    told = lambda r: get(api, "runners/desired", token=r["token"])["version"]
    assert [told(r) for r in (old, newer, silent, clear, docker)] == [
        "0.6.351",
        "0.6.360",
        "0.6.351",
        "0.6.400",
        "0.6.400",
    ]
    rows = {row["label"]: row["update"] for row in get(api, "computers")["computers"]}
    assert rows["Old job"]["label"] == runner_versions.HELD_LABEL.format("0.6.351")
    assert rows["Old job"]["wanted_release"] == "0.6.351" and rows["Old job"]["through"] == ""
    assert rows["Clear"]["label"] == "Needs update" and rows["Clear"]["wanted_release"] == "0.6.400"
    # Reloading the job (scripts/tico-computer install) starts it through runner_support: the next ask moves it on.
    report(api, old, "0.6.351", kind="mac", entry="runner_support")
    assert told(old) == "0.6.400"


def test_the_event_stream_names_the_same_release_as_runners_desired(api, live, monkeypatch):
    """A runner also reads the release from its event stream's `ready` frame, and moves when the two differ: the stream
    names the transitional release to a computer below it, as runners/desired does."""
    from backend.tests.helpers.events import topic

    monkeypatch.setenv("TICO_VERSION", "0.6.400")
    old, new = runner(api, label="Old"), runner(api, label="New")
    report(api, old, "0.6.300", kind="mac")
    report(api, new, "0.6.351", kind="mac", entry="runner_support")
    said = lambda r: live(r["token"], path="/api/v2/runners/me/events").until(topic("ready"))["data"]["release"]
    assert (said(old), said(new)) == ("0.6.351", "0.6.400")


def test_computers_say_a_computer_is_updating_through_the_transitional_release_first(api, monkeypatch):
    """So nobody reads a computer held on the transitional release as stuck, Computers, the operations list the web
    reads and Health say it is updating through that release first."""
    from backend import health

    monkeypatch.setenv("TICO_VERSION", "0.6.400")
    monkeypatch.setattr(runner_versions, "MAX_RUNNER_LAG", 100)  # these computers are far behind on purpose
    old, docker = runner(api, label="Old Mac"), runner(api, label="Docker")
    report(api, old, "0.6.300", kind="mac", update={"state": "updating", "target": "0.6.351"})
    report(api, docker, "0.6.300", kind="docker")
    rows = {row["label"]: row["update"] for row in get(api, "computers")["computers"]}
    assert rows["Old Mac"]["through"] == "0.6.351"
    assert rows["Old Mac"]["label"] == "Updating through 0.6.351 first"
    assert rows["Old Mac"]["wanted_release"] == "0.6.351"
    assert rows["Docker"]["through"] == "" and rows["Docker"]["label"] == "Needs update"
    web = {row["label"]: row["update"] for row in get(api, "operations")["computers"]}
    assert web["Old Mac"]["label"] == "Updating through 0.6.351 first"
    line = runner_versions.health_check([{"online": True, "label": "Old Mac", "update": rows["Old Mac"]}])
    assert "Old Mac (updating through 0.6.351 first)" in line["summary"]


def test_fresh_installs_are_offered_the_servers_release_not_the_transitional_one(api, monkeypatch):
    """Add computer builds its installer and plain Docker image tag from GET config's runner_compat: a fresh install
    must get the server's release, never be pinned to the transitional one."""
    monkeypatch.setenv("TICO_VERSION", "0.6.400")
    assert get(api, "config")["runner_compat"]["version"] == "0.6.400"


def test_a_docker_runner_is_not_held_before_it_reports_a_release(api, live, monkeypatch):
    """A runner asks for its release before its first report: a Docker runner says its kind on that first ask (and its
    event stream), and a heartbeat that names Docker without a release keeps that kind, so Docker is never held."""
    from backend.tests.helpers.events import topic

    monkeypatch.setenv("TICO_VERSION", "0.6.400")
    first, later, checkout = runner(api, label="First"), runner(api, label="Later"), runner(api, label="Checkout")
    assert get(api, "runners/desired?kind=docker", token=first["token"])["version"] == "0.6.400"
    stream = live(first["token"], path="/api/v2/runners/me/events?kind=docker")
    assert stream.until(topic("ready"))["data"]["release"] == "0.6.400"
    assert get(api, "runners/desired?kind=linux", token=checkout["token"])["version"] == "0.6.351"
    post(
        api,
        "runners/heartbeat",
        {"version": "test", "platform": "test", "readiness": {"ops": True}, "kind": "docker"},
        token=later["token"],
    )
    assert get(api, "runners/desired", token=later["token"])["version"] == "0.6.400"


def test_computers_explain_the_transitional_step_whenever_a_computer_is_given_it(api, monkeypatch):
    """A checkout given the transitional release says so on Computers even when it reported no release, and one below
    the oldest accepted release keeps its paused state while saying it too."""
    monkeypatch.setenv("TICO_VERSION", "0.6.400")
    monkeypatch.setattr(runner_versions, "MIN_RUNNER_RELEASE", "0.6.200")
    silent, ancient = runner(api, label="Silent"), runner(api, label="Ancient")
    post(
        api,
        "runners/heartbeat",
        {"version": "test", "platform": "test", "readiness": {"ops": True}, "kind": "linux"},
        token=silent["token"],
    )
    report(api, ancient, "0.6.100", kind="linux")
    assert get(api, "runners/desired", token=silent["token"])["version"] == "0.6.351"
    rows = {row["label"]: row["update"] for row in get(api, "computers")["computers"]}
    assert rows["Silent"]["through"] == "0.6.351"
    assert rows["Silent"]["label"] == "Updating through 0.6.351 first"
    assert rows["Ancient"]["through"] == "0.6.351" and rows["Ancient"]["state"] == "incompatible"
    assert rows["Ancient"]["label"] == "Incompatible (agents paused); updating through 0.6.351 first"
