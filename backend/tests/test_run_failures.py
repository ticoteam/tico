"""Run failure holds, turn budgets and structured provider limits."""

from datetime import datetime, timezone

import pytest

from backend import holds, maintenance_health, login_holds, run_failures, turn_budgets
from backend.store import H
from backend.tests.helpers.api import claim, get, post, ready
from backend.tests.helpers.run_failures import TOO_BIG, at, complete, fail, hold_bot, setup

FAILING = holds.KINDS[holds.FAILING]
PROBE_FIRST, MAX_WAIT = FAILING.probe_first, FAILING.cap
WRAPPED = "Prompt is too long · automatic compaction failed: You've hit your weekly limit · resets Oct 26, 8pm (UTC)"


@pytest.mark.parametrize(("code", "kind"), [("api_error_429", "usage_limit"), ("api_error_401", "permission_error")])
def test_structured_provider_failures_hold_the_login_for_at_most_half_an_hour(api, monkeypatch, code, kind):
    machine = setup(api, monkeypatch, tasks=2)
    attempt = claim(api, machine)
    fail(
        api,
        machine,
        attempt,
        f"Provider failure {code}",
        failure={"kind": kind, "code": code},
        limit_resets_at="2026-10-26T20:00:00Z",
    )
    with api.app.state.store.read() as c:
        hold = login_holds.get(c, machine["runner_id"], "", "fake")
        assert hold["until"] == "2026-10-24T12:30:00.000000Z"
    assert claim(api, machine) is None
    at(monkeypatch, api, "2026-10-24T12:30:01.000000Z")
    ready(api, machine, ["ops"])
    assert claim(api, machine)


def test_a_proven_turn_memory_kill_gets_its_own_diagnostic(api, monkeypatch):
    machine = setup(api, monkeypatch, tasks=1)
    attempt = claim(api, machine)
    fail(api, machine, attempt, "process exited with code 143", failure={"kind": "turn_memory_limit"})
    with api.app.state.store.read() as c:
        assert run_failures.get(c, "ops")["details"]["error_class"] == "turn_memory_limit"
        assert not login_holds.get(c, machine["runner_id"], "", "fake")


@pytest.mark.parametrize(
    ("text", "old_runner_flag"),
    [(WRAPPED, False), (WRAPPED, True), ("401 Unauthorized: please sign in again", False)],
)
def test_stderr_cannot_hold_the_login_even_with_a_legacy_limit_guess(api, monkeypatch, text, old_runner_flag):
    machine = setup(api, monkeypatch, tasks=2)
    first = claim(api, machine)
    fail(api, machine, first, text, summary=text, limited=old_runner_flag)
    with api.app.state.store.read() as c:
        assert not login_holds.get(c, machine["runner_id"], "", "fake")


def test_a_prompt_too_large_to_send_compacts_first_then_starts_a_fresh_session_and_five_fast_failures_hold_the_bot(
    api, monkeypatch
):
    machine = setup(api, monkeypatch)
    now = "2026-10-24T12:00:00.000000Z"
    for fails in range(1, 6):
        attempt = claim(api, machine)
        assert attempt, f"run {fails} should have started"
        if fails <= 2:  # the second run is the first one's thread again, told to compact first
            assert bool(attempt["config"].get("compact_first")) == (fails == 2)
        done = fail(api, machine, attempt, TOO_BIG)
        assert done["outcome"] == "failed"
        with api.app.state.store.read() as c:
            epoch = c.execute("SELECT epoch FROM session_epochs").fetchone()
            if fails == 1:
                # The thread is marked to compact first; its session is kept, not cleared.
                assert epoch is None and c.execute("SELECT count(*) FROM compact_first").fetchone()[0] == 1
            elif fails == 2:
                # The run that compacted first failed the same way: now the next run starts a new provider session,
                # as a Clear does, and the failed run says why.
                assert epoch["epoch"] == 1 and c.execute("SELECT count(*) FROM compact_first").fetchone()[0] == 0
                assert tuple(
                    c.execute("SELECT session_kind,session_why FROM attempts WHERE id=?", (attempt["id"],)).fetchone()
                ) == ("new", "prompt_too_long_after_compact")
            state = run_failures.get(c, "ops")
        assert state["streak"] == fails and state["details"]["error_class"] == run_failures.PROMPT_TOO_LONG
        if fails < 5:
            wait = holds.wait(holds.FAILING, fails)
            assert wait == 15 * 2 ** (fails - 1)
            at(monkeypatch, api, H.shift(now, seconds=wait - 1))
            ready(api, machine, ["ops"])
            assert claim(api, machine) is None  # still pausing after the failed run
            if fails == 1:
                # The pages see the wait beside the bot's state, which a back-off leaves alone.
                line = get(api, "status?bot=ops")["status"]
                assert line["backoff"] and line.get("stopped") is None and line["state"] != "paused"
            now = H.shift(now, seconds=wait + 1)
            at(monkeypatch, api, now)
            ready(api, machine, ["ops"])
    # Automatic work waits for a probe. A person's own message can run immediately.
    at(monkeypatch, api, H.shift(now, seconds=PROBE_FIRST - 1))
    ready(api, machine, ["ops"])
    assert claim(api, machine) is None
    said = post(api, "chat/ops", {"text": "Are you there?"})
    assert said["id"]
    with api.app.state.store.read() as c:
        assert H.status(c, "ops") is not None
        task = c.execute("SELECT title,owner_id,status FROM tasks WHERE title LIKE '%failed runs in a row'").fetchone()
        assert task["owner_id"] == "human:ana" and task["status"] in H.ACTIVE_STATUSES
        found = [f for f in maintenance_health.findings(c, api.app.state.store.settings) if f["check_id"] == "run_hold"]
        assert len(found) == 1 and "ops" in found[0]["title"]
    post(api, "bots/ops/release", {}, token="cara-test", expected=403)
    resumed = claim(api, machine)
    assert resumed and "Are you there?" in resumed["message"]["body"]
    complete(api, machine, resumed)
    with api.app.state.store.read() as c:
        assert run_failures.get(c, "ops") == {}
        assert (
            c.execute("SELECT status FROM tasks WHERE title LIKE '%failed runs in a row'").fetchone()["status"]
            == "closed"
        )


def test_compact_first_is_spent_by_the_run_that_takes_it_and_given_back_by_one_that_does_not_finish(api, monkeypatch):
    machine = setup(api, monkeypatch)
    fail(api, machine, claim(api, machine), TOO_BIG)
    at(monkeypatch, api, "2026-10-24T12:01:00.000000Z")
    ready(api, machine, ["ops"])
    # A run that took the mark and failed for another reason did not compact: the next claim carries it again.
    taken = claim(api, machine)
    assert taken["config"]["compact_first"] is True
    fail(api, machine, taken, "Connection reset by peer")
    at(monkeypatch, api, "2026-10-24T12:02:00.000000Z")
    ready(api, machine, ["ops"])
    again = claim(api, machine)
    assert again["config"]["compact_first"] is True
    # A run that completes spent it, and the session was never cleared.
    complete(api, machine, again)
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM compact_first").fetchone()[0] == 0
        assert c.execute("SELECT count(*) FROM session_epochs").fetchone()[0] == 0
    ready(api, machine, ["ops"])
    assert "compact_first" not in claim(api, machine)["config"]


def test_a_new_session_after_a_prompt_too_large_to_send_is_in_the_tasks_history(api, monkeypatch):
    machine = setup(api, monkeypatch, tasks=1)
    first = claim(api, machine)
    task = first["task"]["id"]
    fail(api, machine, first, TOO_BIG)
    at(monkeypatch, api, "2026-10-24T12:01:00.000000Z")
    ready(api, machine, ["ops"])
    second = claim(api, machine)
    assert second["task"]["id"] == task and second["config"]["compact_first"] is True
    with api.app.state.store.read() as c:
        assert (
            c.execute(
                "SELECT count(*) FROM history_events WHERE subject_type='task' AND subject_id=? AND kind='session'",
                (task,),
            ).fetchone()[0]
            == 0
        )
    fail(api, machine, second, TOO_BIG)
    with api.app.state.store.read() as c:
        row = c.execute(
            "SELECT kind AS field,new,note FROM history_events WHERE subject_type='task' AND subject_id=? AND kind='session'",
            (task,),
        ).fetchone()
        assert tuple(row) == (
            "session",
            "new",
            "Started a new session: the old one was still too large to send after compacting",
        )


def tick(api, machine, monkeypatch, when):
    at(monkeypatch, api, when)
    ready(api, machine, ["ops"])


def test_a_held_bot_takes_one_try_when_it_is_due_and_a_failed_try_doubles_the_gap_up_to_eight_hours(api, monkeypatch):
    machine = setup(api, monkeypatch, tasks=12)
    held = hold_bot(api, machine, monkeypatch)
    items = "SELECT count(*) FROM tasks WHERE title LIKE '%failed runs in a row'"
    with api.app.state.store.read() as c:
        assert run_failures.get(c, "ops")["probe_at"] == H.shift(held, seconds=PROBE_FIRST)
        assert c.execute(items).fetchone()[0] == 1
    tick(api, machine, monkeypatch, H.shift(held, seconds=PROBE_FIRST - 1))
    assert claim(api, machine) is None  # not yet
    gap, when = PROBE_FIRST, H.shift(held, seconds=PROBE_FIRST)
    for fails in range(6, 14):
        tick(api, machine, monkeypatch, when)
        probe = claim(api, machine)
        assert probe, f"the try after {fails - 1} failures is due"
        with api.app.state.store.read() as c:
            taken = run_failures.get(c, "ops")
            assert taken["probe_at"] > when and taken["probe_job_id"] == probe["job_id"]  # the next try is already out
        assert claim(api, machine) is None  # a second claim in the window gets nothing
        fail(api, machine, probe, TOO_BIG)
        gap = min(gap * 2, MAX_WAIT)
        with api.app.state.store.read() as c:
            state = run_failures.get(c, "ops")
            assert state["details"]["held_at"] == held and state["streak"] == fails
            assert state["probe_at"] == H.shift(when, seconds=gap)
            assert c.execute(items).fetchone()[0] == 1  # one Needs-you item, never a second
        tick(api, machine, monkeypatch, H.shift(when, seconds=gap - 1))
        assert claim(api, machine) is None
        when = H.shift(when, seconds=gap)
    assert gap == MAX_WAIT == 8 * 3600


def test_a_try_that_completes_releases_the_bot_and_closes_its_item_and_a_person_can_release_mid_try(api, monkeypatch):
    machine = setup(api, monkeypatch, tasks=8)
    held = hold_bot(api, machine, monkeypatch)
    post(api, "chat/ops", {"text": "Are you there?"})
    tick(api, machine, monkeypatch, H.shift(held, seconds=PROBE_FIRST + 1))
    probe = claim(api, machine)
    assert probe and probe["message"]["sender_id"] == "human:ana"  # the person's message rides the first try
    complete(api, machine, probe)
    with api.app.state.store.read() as c:
        assert run_failures.get(c, "ops") == {}
        released = c.execute("SELECT released_how FROM holds WHERE kind='failing' AND holdable_id='ops'").fetchone()
        assert released["released_how"] == "probe_passed"
        item = c.execute("SELECT status FROM tasks WHERE title LIKE '%failed runs in a row'").fetchone()
        assert item["status"] == "closed"
        assert c.execute("SELECT 1 FROM events WHERE action='bot.run_recovered'").fetchone()
    assert claim(api, machine)  # the rest of the queue runs again


def test_releasing_a_held_bot_while_its_try_is_out_starts_the_count_over_and_a_slow_failure_changes_nothing(
    api, monkeypatch
):
    machine = setup(api, monkeypatch, tasks=8)
    held = hold_bot(api, machine, monkeypatch)
    due = H.shift(held, seconds=PROBE_FIRST)
    tick(api, machine, monkeypatch, due)
    slow = claim(api, machine)
    post(api, f"attempts/{slow['id']}/started", {"thread_id": "slow"}, machine["token"])
    tick(api, machine, monkeypatch, H.shift(due, seconds=run_failures.FAST + 5))
    post(
        api,
        f"attempts/{slow['id']}/complete",
        {"outcome": "failed", "last_seq": 0, "text": "Gave up."},
        machine["token"],
    )
    with api.app.state.store.read() as c:
        state = run_failures.get(c, "ops")
        assert state["details"]["held_at"] == held and state["streak"] == 5  # a failure after real work counts nothing
        assert state["probe_at"] > due
    tick(api, machine, monkeypatch, H.shift(held, hours=2))
    probe = claim(api, machine)
    assert probe
    assert post(api, "bots/ops/release", {})["released"]["run_hold"] is True  # a person acts while the try is out
    fail(api, machine, probe, TOO_BIG)
    with api.app.state.store.read() as c:
        state = run_failures.get(c, "ops")
        assert state["details"]["held_at"] is None and state["streak"] == 1  # an ordinary first failure now
        assert state["until_at"] == H.shift(H.now(), seconds=FAILING.first)
        assert holds.why(c, "ops", kinds=holds.CLAIM_BOT, claim=True) == holds.BACKOFF
        how = c.execute("SELECT released_how FROM holds WHERE kind='failing' AND released_at IS NOT NULL").fetchone()
        assert how["released_how"] == "person"


def test_a_bot_over_its_run_budget_is_held_but_a_persons_message_still_runs_until_it_is_released(api, monkeypatch):
    machine = setup(api, monkeypatch, tasks=12)
    budget = get(api, "bots/ops/budget")
    assert (budget["turns_per_hour"], budget["turns_per_day"]) == (900, 7500)
    assert budget["held"] is None
    get(api, "bots/ops/budget", token="cara-test", expected=403)
    post(
        api,
        "bots/ops/budget",
        {"turns_per_hour": 3, "expected_revision": budget["revision"]},
        token="cara-test",
        expected=403,
    )
    set_ = post(api, "bots/ops/budget", {"turns_per_hour": 3, "expected_revision": budget["revision"]})
    assert set_["turns_per_hour"] == 3 and set_["own"] == {"turns_per_hour": 3, "turns_per_day": None}
    for _ in range(3):
        complete(api, machine, claim(api, machine))
    assert claim(api, machine) is None  # the fourth task run is the runaway
    held = get(api, "bots/ops/budget")["held"]
    assert held["words"] == (
        "Tico stopped ops: 3 runs in the last hour. This looks like a runaway loop, not normal "
        "work. Check its last runs, then release it or raise its budget."
    )
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM jobs WHERE bot_id='ops' AND state='queued'").fetchone()[0] >= 3  # kept
        assert c.execute("SELECT status FROM tasks WHERE title LIKE '%runs in the last hour'").fetchone()
    post(api, "chat/ops", {"text": "Please look at this now."})
    person = claim(api, machine)
    assert person, "a person's message is never refused by the budget"
    complete(api, machine, person)
    assert claim(api, machine) is None
    assert post(api, "bots/ops/release", {})["released"]["budget"] is True
    at(monkeypatch, api, "2026-10-24T12:00:05.000000Z")  # the count starts from the release
    ready(api, machine, ["ops"])
    again = claim(api, machine)
    assert again  # the held queue starts after the release
    complete(api, machine, again)
    # Raising the budget above the runs that held the bot lets it go as well.
    for _ in range(2):
        complete(api, machine, claim(api, machine))
    assert claim(api, machine) is None and get(api, "bots/ops/budget")["held"]
    revision = get(api, "bots/ops/budget")["revision"]
    freed = post(api, "bots/ops/budget", {"turns_per_hour": 50, "expected_revision": revision})
    assert freed["released"] is True and freed["held"] is None


def test_a_persons_message_runs_through_the_wait_and_its_failure_counts(api, monkeypatch):
    machine = setup(api, monkeypatch, tasks=2)
    fail(api, machine, claim(api, machine), TOO_BIG)
    ready(api, machine, ["ops"])
    assert claim(api, machine) is None  # the bot's own work waits out the 15 s
    at(monkeypatch, api, "2026-10-24T12:00:05.000000Z")
    post(api, "chat/ops", {"text": "Are you there?"})
    ready(api, machine, ["ops"])
    mine = claim(api, machine)
    assert mine and mine["message"]["sender_id"] == "human:ana"  # the person's retry does not wait
    fail(api, machine, mine, TOO_BIG)
    with api.app.state.store.read() as c:
        assert run_failures.get(c, "ops")["streak"] == 2
    at(monkeypatch, api, "2026-10-24T12:00:10.000000Z")
    ready(api, machine, ["ops"])
    assert claim(api, machine) is None  # re-queued, the message now waits too


def test_raising_the_team_budget_lets_go_a_bot_that_follows_it(api, monkeypatch):
    machine = setup(api, monkeypatch, tasks=6)
    post(api, "settings/turn-budgets", {"turns_per_hour": 2})
    for _ in range(2):
        complete(api, machine, claim(api, machine))
    assert claim(api, machine) is None and get(api, "bots/ops/budget")["held"]
    assert post(api, "settings/turn-budgets", {"turns_per_hour": 50})["released"] == ["ops"]
    ready(api, machine, ["ops"])
    assert claim(api, machine) and get(api, "bots/ops/budget")["held"] is None


def test_a_stopped_agents_notice_names_it_and_offers_release_in_place(api, monkeypatch):
    """TIDY's walkthrough: a stopped agent's Needs-you task said "Settings > Bots > … or `tico bot release <uuid>`" and
    had no Release. Now its words name the agent with no id or command, and the task read names the stopped agent to
    whoever may release it, so the page puts Release in place; nobody else is told."""
    machine = setup(api, monkeypatch)
    hold_bot(api, machine, monkeypatch)
    with api.app.state.store.read() as c:
        task = c.execute("SELECT * FROM tasks WHERE title LIKE '%failed runs in a row'").fetchone()
        bot_id = H.bot(c, "ops")["id"]
    assert task["owner_id"] == "human:ana", task["owner_id"]  # its words stay hers to read, in its chat
    with api.app.state.store.read() as c:
        said = " ".join(
            r[0] or ""
            for r in c.execute("SELECT body FROM messages WHERE conversation_id=?", (task["conversation_id"],))
        )
    assert "press Release here" in said and "tico bot" not in said and "Settings >" not in said, said
    page = get(api, f"tasks/{task['id']}")
    assert page["stopped_agent"] == {"id": bot_id, "slug": "ops", "name": page["stopped_agent"]["name"]}, page
    assert get(api, f"tasks/{task['id']}", token="cara-test").get("stopped_agent") is None  # may not release it
    other = post(api, "tasks", {"owner": "ops", "title": "Something else", "body": "Not a notice."})
    assert get(api, f"tasks/{other['task']['id']}")["stopped_agent"] is None
    # The Release the page puts in place is the bot's release: the notice closes with it.
    assert post(api, f"bots/{bot_id}/release", {})["released"]["run_hold"] is True
    with api.app.state.store.read() as c:
        assert c.execute("SELECT status FROM tasks WHERE id=?", (task["id"],)).fetchone()["status"] == "closed"
    assert get(api, f"tasks/{task['id']}")["stopped_agent"] is None


def test_a_held_bots_due_try_is_not_spent_on_a_job_the_claim_drops(api, monkeypatch):
    """The one try a held bot gets is spent only by a run that is handed out. A job the claim drops (here unreadable
    at the last check, refuse_unreadable) used to take it, so the bot waited out the next gap (1 h up to 8 h) having tried nothing."""
    from backend import execution

    machine = setup(api, monkeypatch, tasks=12)
    held = hold_bot(api, machine, monkeypatch)
    due = H.shift(held, seconds=PROBE_FIRST)
    tick(api, machine, monkeypatch, due)
    with monkeypatch.context() as m:
        m.setattr(execution.privacy, "attempt_readable", lambda c, principal, aid: False)
        assert claim(api, machine) is None
    with api.app.state.store.read() as c:
        kept = run_failures.get(c, "ops")
        assert (kept["probe_at"], kept["probe_job_id"]) == (due, None)
    probe = claim(api, machine)
    assert probe, "the try is still due"
    with api.app.state.store.read() as c:
        assert run_failures.get(c, "ops")["probe_job_id"] == probe["job_id"]


def test_a_reset_hint_in_an_ordinary_error_holds_no_login_but_an_antigravity_quota_holds_until_its_reset(
    api, monkeypatch
):
    # A server error or an outage may carry google.rpc.RetryInfo, or a summary may name a time something "resets at":
    # neither is a usage limit, so neither holds the login every bot on it shares.
    machine = setup(api, monkeypatch, tasks=5)
    ordinary = [
        (
            "Error 503, Message: busy., Status: UNAVAILABLE, Details: [map[@type:type.googleapis.com/google.rpc.RetryInfo"
            " retryDelay:30s]]",
            "",
        ),
        ("Error 500, Message: internal error., Status: INTERNAL, Details: [map[retryDelay:30s]]", ""),
        ("The deploy failed.", "Maintenance resets at 2026-10-24T13:00:00Z"),
    ]
    for error, summary in ordinary:
        ready(api, machine, ["ops"])
        fail(api, machine, claim(api, machine), error, summary=summary)
        with api.app.state.store.read() as c:
            assert not login_holds.get(c, machine["runner_id"], "", "fake"), error
            assert run_failures.get(c, "ops")["details"]["error_class"] != run_failures.USAGE_LIMIT, error
        with api.app.state.store.transaction() as c:
            c.execute("DELETE FROM holds")  # the failed-runs wait, so the next run starts at once
    # A genuine Antigravity quota (the runner's words) and a rate limit with its RetryInfo: each holds until its reset.
    quota = (
        "Antigravity usage limit: you have reached your Antigravity quota for this period (QUOTA_EXHAUSTED); "
        "it resets at 2026-10-24T15:05:00Z"
    )
    ready(api, machine, ["ops"])
    fail(api, machine, claim(api, machine), quota, failure={"kind": "usage_limit", "code": "api_error_429"})
    with api.app.state.store.transaction() as c:
        assert login_holds.get(c, machine["runner_id"], "", "fake")["until"].startswith("2026-10-24T12:30:00")
        c.execute("DELETE FROM holds")
    rate = "Error 429, Message: Too many requests., Status: RESOURCE_EXHAUSTED, Details: [map[retryDelay:90s]]"
    ready(api, machine, ["ops"])
    fail(
        api,
        machine,
        claim(api, machine),
        rate,
        failure={"kind": "usage_limit", "code": "api_error_429"},
        limit_resets_at="2026-10-24T12:01:30Z",
    )
    with api.app.state.store.read() as c:
        hold = login_holds.get(c, machine["runner_id"], "", "fake")
        assert hold and hold["until"].startswith("2026-10-24T12:01:30"), hold


def test_clearing_bot_runaway_override_inherits_company_even_with_stale_bot_settings(api):
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_settings SET turns_per_hour=7 WHERE bot_id='ops'")
        c.execute("DELETE FROM registry_metadata WHERE key='turn-budget-defaults'")
    team_after = post(api, "settings/turn-budgets", {"turns_per_hour": 120})
    assert team_after["turns_per_hour"] == 120
    with api.app.state.store.read() as c:
        assert c.execute("SELECT 1 FROM registry_metadata WHERE key='turn-budget-defaults'").fetchone() is None

    rev = get(api, "bots/ops/budget")["revision"]
    set_ = post(api, "bots/ops/budget", {"turns_per_hour": 25, "expected_revision": rev})
    assert set_["turns_per_hour"] == 25 and set_["own"]["turns_per_hour"] == 25
    with api.app.state.store.read() as c:
        assert c.execute("SELECT turns_per_hour FROM bot_settings WHERE bot_id='ops'").fetchone()["turns_per_hour"] == 7

    cleared = post(api, "bots/ops/budget", {"turns_per_hour": None, "expected_revision": set_["revision"]})
    assert cleared["turns_per_hour"] == 120 and cleared["own"]["turns_per_hour"] is None
    with api.app.state.store.read() as c:
        assert turn_budgets.limits(c, "ops")["turns_per_hour"] == 120
        # Clearing also scrubs legacy bot_settings so a rollback to pre-cutover code cannot revive stale 7.
        assert (
            c.execute("SELECT turns_per_hour FROM bot_settings WHERE bot_id='ops'").fetchone()["turns_per_hour"] is None
        )


def test_legacy_bot_settings_turn_budget_without_override_row_is_ignored_by_enforce(api, monkeypatch):
    machine = setup(api, monkeypatch, tasks=4)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_settings SET turns_per_hour=1 WHERE bot_id='ops'")
        c.execute("DELETE FROM limit_overrides WHERE scope='bot:ops' AND action='runaway'")
        assert turn_budgets.own_for_bot(c, "ops")["turns_per_hour"] is None
        assert turn_budgets.limits(c, "ops")["turns_per_hour"] == turn_budgets.DEFAULTS["turns_per_hour"]
    for _ in range(2):
        complete(api, machine, claim(api, machine))
    assert claim(api, machine) is not None and get(api, "bots/ops/budget")["held"] is None


def test_store_seed_preserves_imported_turn_budgets_in_limit_overrides(tmp_path):
    import yaml
    from backend.config import Settings
    from backend.store import Store

    reg = tmp_path / "reg"
    reg.mkdir()
    (reg / "employees.yaml").write_text(
        yaml.safe_dump(
            {
                "employees": [
                    {"name": "ops", "turns_per_hour": 7},
                    {"name": "helper"},
                ]
            }
        )
    )
    (reg / "people.yaml").write_text(
        yaml.safe_dump(
            {
                "default_user": "ana",
                "people": [{"id": "ana", "name": "Ana", "email": "ana@acme.example", "role": "owner"}],
            }
        )
    )
    store = Store(
        Settings(
            db_path=tmp_path / "hub.sqlite",
            registry_dir=reg,
            owner_email="ana@acme.example",
        )
    )
    try:
        store.seed()
        with store.read() as c:
            assert turn_budgets.own_for_bot(c, "ops") == {"turns_per_hour": 7, "turns_per_day": None}
            assert turn_budgets.limits(c, "ops") == {
                "turns_per_hour": 7,
                "turns_per_day": turn_budgets.DEFAULTS["turns_per_day"],
            }
            assert turn_budgets.own_for_bot(c, "helper") == {"turns_per_hour": None, "turns_per_day": None}
    finally:
        store.close()


def test_budget_auto_expires_only_when_both_windows_have_room(api, monkeypatch):
    machine = setup(api, monkeypatch, tasks=5)
    post(api, "settings/turn-budgets", {"turns_per_hour": 1, "turns_per_day": 2})
    complete(api, machine, claim(api, machine))
    assert claim(api, machine) is None
    first = "2026-10-24T12:00:00.000000Z"
    at(monkeypatch, api, H.shift(first, minutes=30))
    post(api, "chat/ops", {"text": "Still there?"})
    complete(api, machine, claim(api, machine))

    at(monkeypatch, api, H.shift(first, hours=2))
    with api.app.state.store.transaction() as c:
        turn_budgets.release_due(c)
        assert turn_budgets.get(c, "ops")

    at(monkeypatch, api, H.shift(first, hours=24))
    with api.app.state.store.transaction() as c:
        turn_budgets.release_due(c)
        assert not turn_budgets.get(c, "ops")
        assert turn_budgets.counts(c, "ops")["day"] == 1
        assert (
            c.execute("SELECT released_how FROM holds WHERE kind='runaway' AND holdable_id='ops'").fetchone()[0]
            == "expired"
        )
    ready(api, machine, ["ops"])
    assert claim(api, machine)


def test_an_agent_working_at_its_limit_is_told_about_once_not_at_every_stop(api, monkeypatch):
    """TIDY's agent at 12 runs an hour: each run that aged out let it go, the next one stopped it again half a minute
    later, and its operator got a Needs-you item every time, 125 in two weeks."""
    machine = setup(api, monkeypatch, tasks=8)
    post(api, "settings/turn-budgets", {"turns_per_hour": 2})
    first = "2026-10-24T12:00:00.000000Z"

    def run_until_stopped(when):
        at(monkeypatch, api, when)
        with api.app.state.store.transaction() as c:
            turn_budgets.release_due(c)
        ready(api, machine, ["ops"])
        ran = 0
        while job := claim(api, machine):
            complete(api, machine, job)
            ran += 1
        assert get(api, "bots/ops/budget")["held"]
        return ran

    def told():
        with api.app.state.store.read() as c:
            items = c.execute("SELECT status FROM tasks WHERE title LIKE '%runs in the last hour' ORDER BY number")
            stops = c.execute("SELECT count(*) FROM holds WHERE kind='runaway' AND holdable_id='ops'").fetchone()[0]
            return [row["status"] for row in items], stops

    complete(api, machine, claim(api, machine))
    assert run_until_stopped(H.shift(first, minutes=20)) == 1
    assert told() == (["open"], 1)
    # The first run is an hour old: one more may start, and the next stop goes on from the last.
    assert run_until_stopped(H.shift(first, minutes=61)) == 1
    assert run_until_stopped(H.shift(first, minutes=81)) == 1
    assert told() == (["closed"], 3)
    # It has stayed under its limit for a whole hour since: a stop now is news.
    at(monkeypatch, api, H.shift(first, minutes=142))
    with api.app.state.store.transaction() as c:
        turn_budgets.release_due(c)
    assert run_until_stopped(H.shift(first, minutes=203)) == 2
    assert told() == (["closed", "open"], 4)
