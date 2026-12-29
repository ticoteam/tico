"""The holds table (backend/holds.py): one writer that keeps one open hold of a kind on a thing, a release that keeps it
as history, and the one backoff and probe."""

from backend import claim_loads, company_pause, holds, login_holds, turn_budgets
from backend.store import H
from backend.tests.helpers.api import get, post, setup_attempt  # noqa: F401  (the api fixture)

HELD = "2026-10-24T12:00:00.000000Z"


def test_put_keeps_one_open_hold_and_release_keeps_it_as_history(api):
    with api.app.state.store.transaction() as c:
        assert holds.release(c, holds.RUNAWAY, "bot", "ops", actor="human:ana", how="person") is None
        first = holds.put(c, holds.RUNAWAY, "bot", "ops", actor=H.TICO_ACTOR, details={"runs": 300})
        assert first["bot_id"] == "ops"  # a bot's own hold names it: every open hold of a bot is one read (holds_bot)
        again = holds.put(c, holds.RUNAWAY, "bot", "ops", actor=H.TICO_ACTOR, reason="Again.", details={"runs": 301})
        assert again["id"] == first["id"] and again["reason"] == "Again." and again["details"] == '{"runs": 301}'
        # The same kind on one bot's task is another hold.
        other = holds.put(c, holds.RUNAWAY, "task", "task-1", actor=H.TICO_ACTOR, bot_id="ops")
        assert other["id"] != first["id"]
        assert holds.get(c, holds.RUNAWAY, "task", "task-1", "ops")["id"] == other["id"]
        ended = holds.release(c, holds.RUNAWAY, "bot", "ops", actor="human:ana", how="person")
        assert ended and ended["id"] == first["id"] and ended["released_how"] == "person"
        assert holds.get(c, holds.RUNAWAY, "bot", "ops") is None
        assert holds.put(c, holds.RUNAWAY, "bot", "ops", actor=H.TICO_ACTOR)["id"] != first["id"]  # a new hold
        kept = c.execute("SELECT count(*) FROM holds WHERE holdable_id='ops' AND released_at IS NOT NULL").fetchone()
        assert kept[0] == 1


def test_a_budget_raised_above_the_count_releases_the_hold_as_raised(api):
    from backend import limits as RL

    with api.app.state.store.transaction() as c:
        holds.put(
            c, holds.RUNAWAY, "bot", "ops", actor=H.TICO_ACTOR, details={"window": "hour", "runs": 3, "budget": 3}
        )
        RL.set_override(c, turn_budgets.scope("ops"), turn_budgets.RUNAWAY_ACTION, "hr", 50, "human:ana")
        assert turn_budgets._release_if_room(c, "human:ana", "ops")
        how = c.execute("SELECT released_how, released_by_id FROM holds WHERE holdable_id='ops'").fetchone()
        assert tuple(how) == ("raised", "human:ana")
        assert turn_budgets.release(c, "bot:ops", "ops") is False  # nothing open now


def test_every_way_a_bot_is_paused_or_resumed_opens_or_releases_its_hold_and_the_api_still_says_paused(api):
    def hold():
        with api.app.state.store.read() as c:
            return holds.get(c, holds.PAUSED, "bot", "ops")

    setup_attempt(api)  # a computer with the bot's repository, so resuming may activate it
    revision = get(api, "bots/ops/pause-state")["revision"]
    post(api, "bots/ops/control", {"action": "pause", "expected_revision": revision})
    assert hold()["created_by_id"] == "human:ana"
    assert get(api, "bots/ops/pause-state")["state"] == "paused"
    post(api, "bots/ops/control", {"action": "resume", "expected_revision": revision + 1})
    assert hold() is None and get(api, "bots/ops/pause-state")["state"] == "active"
    with api.app.state.store.read() as c:
        how = c.execute("SELECT released_how FROM holds WHERE kind='paused' AND holdable_id='ops'").fetchone()[0]
    assert how == "person"

    with api.app.state.store.transaction() as c:  # the status route, and what Tico sets itself
        H.status_set(c, "bot:ops", "ops", state="paused", reason="Paused for upkeep")
    assert hold()["reason"] == "Paused for upkeep" and hold()["created_by_id"] == "bot:ops"
    with api.app.state.store.transaction() as c:
        H.status_set(c, "bot:ops", "ops", state="active")
        assert H.bot(c, "ops")["state"] == "active"
    assert hold() is None

    for status in ("paused", "planned"):  # a definition's status, as Settings saves it
        revision = get(api, "bots/ops/pause-state")["revision"]
        post(api, "bots/ops/definition", {"status": status, "expected_revision": revision})
        assert bool(hold()) == (status == "paused")
    with api.app.state.store.read() as c:
        assert H.bot(c, "ops")["state"] == "planned"


def test_a_bots_pause_hold_is_its_state_switch_but_never_wakes_an_archived_or_quarantined_bot(api):
    """holds.STATE_KINDS: the open hold sets bots.state 'paused' on an active bot only, and its release sets it active
    only while the bot is still 'paused'."""
    with api.app.state.store.transaction() as c:
        for bot, state in (("ops", "active"), ("cpo", "archived"), ("finance", "quarantined")):
            c.execute("UPDATE bots SET state=? WHERE id=?", (state, bot))
            company_pause.pause_bot(c, "human:ana", bot)
        states = {bot: H.bot(c, bot)["state"] for bot in ("ops", "cpo", "finance")}
        assert states == {"ops": "paused", "cpo": "archived", "finance": "quarantined"}
        for bot in states:
            company_pause.resume_bot(c, "human:ana", bot)
            assert not holds.get(c, holds.PAUSED, "bot", bot)
        assert {bot: H.bot(c, bot)["state"] for bot in states} == {
            "ops": "active",
            "cpo": "archived",
            "finance": "quarantined",
        }
        company_pause.resume_bot(c, "human:ana", "ops")  # nothing open: nothing changes
        assert H.bot(c, "ops")["state"] == "active"

        assert turn_budgets.release(c, "bot:botops", "ops") is False  # nothing open now


def test_a_quarantine_wins_over_a_pause_and_the_bot_is_active_only_once_neither_is_open(api):
    """holds.STATE_KINDS: a release sets bots.state to the stopping hold still open on the bot, quarantine over pause,
    and active only when none is; it never touches an archived or planned bot."""

    def state(c, bot="ops"):
        return H.bot(c, bot)["state"]

    def pause(c, bot="ops"):
        company_pause.pause_bot(c, "human:ana", bot)

    def quarantine(c, bot="ops"):
        holds.put(c, holds.QUARANTINE, "bot", bot, actor="bot:ops", reason="too many refusals")

    def lift(c, bot="ops"):
        holds.release(c, holds.QUARANTINE, "bot", bot, actor="human:ana", how="person")

    with api.app.state.store.transaction() as c:
        pause(c)
        quarantine(c)
        assert state(c) == "quarantined"
        lift(c)  # a quarantine released while paused: still paused
        assert state(c) == "paused"

        quarantine(c)
        company_pause.resume_bot(c, "human:ana", "ops")  # a pause released while quarantined: still quarantined
        assert state(c) == "quarantined"
        lift(c)  # both released: active
        assert state(c) == "active"

        quarantine(c)
        pause(c)  # a pause never covers a quarantine
        assert state(c) == "quarantined"
        lift(c)
        company_pause.resume_bot(c, "human:ana", "ops")
        assert state(c) == "active"

        for bot, kept in (("cpo", "archived"), ("finance", "planned")):
            c.execute("UPDATE bots SET state=? WHERE id=?", (kept, bot))
            pause(c, bot)
            quarantine(c, bot)
            lift(c, bot)
            company_pause.resume_bot(c, "human:ana", bot)
            assert state(c, bot) == kept


LIMIT = "You've hit your session limit · resets 2:40am (UTC)"


def test_a_cleared_login_hold_is_kept_as_history_and_the_next_limit_opens_another(api):
    with api.app.state.store.transaction() as c:
        first = login_holds.record(c, "r1", "", "claude", HELD, attempt_id="att-1", bot="ops", error=LIMIT)
        assert login_holds.get(c, "r1", "", "claude") == first
        login_holds.take_probe(c, "r1", "", "claude", "job-1", now=first["until"])
        assert login_holds.get(c, "r1", "", "claude")["probe_job"] == "job-1"
        login_holds.clear(c, "r1", "", "claude")
        assert login_holds.get(c, "r1", "", "claude") == {} and login_holds.for_attempt(c, "att-1") == {}
        how = c.execute("SELECT released_how FROM holds WHERE holdable_id='r1||claude'").fetchall()
        assert [r[0] for r in how] == ["probe_passed"]
        again = login_holds.record(c, "r1", "", "claude", first["until"], bot="ops", error=LIMIT)
        assert again["streak"] == 1  # a new run of limits: the cleared one is history
        loads = claim_loads.Loads(None, None, None, {}, {}, {}, {}, {}, claim_loads.open_holds(c))
        assert login_holds.get(c, "r1", "", "claude", loads) == again
        assert login_holds.get(c, "r2", "", "claude", loads) == {}


LATER = "2026-10-24T12:30:00.000000Z"


def test_the_one_backoff_doubles_to_its_cap_and_a_held_kind_probes_at_its_own_gap():
    assert [holds.wait(holds.FAILING, n) for n in range(1, 5)] == [15, 30, 60, 120]
    assert [holds.wait(holds.FAILING, n) for n in range(5, 12)] == [1800, 3600, 7200, 14400, 28800, 28800, 28800]


def test_a_probe_is_taken_once_and_never_while_a_run_of_the_bot_is_out(api, monkeypatch):
    monkeypatch.setattr(H, "now", lambda: LATER)
    with api.app.state.store.transaction() as c:
        hold = holds.put(c, holds.FAILING, "bot", "ops", actor=H.TICO_ACTOR, streak=5, probe_at=HELD)
        c.execute("INSERT INTO attempts(id,bot_id,state,created_at) VALUES('a-out','ops','running',?)", (HELD,))
        assert not holds.take_probe(c, hold, "job-1")  # a run of the bot is still out
        c.execute("DELETE FROM attempts WHERE id='a-out'")
        assert holds.take_probe(c, hold, "job-1")
        taken = holds.get(c, holds.FAILING, "bot", "ops")
        assert (taken["probe_job_id"], taken["probe_at"]) == ("job-1", H.shift(LATER, seconds=3600))
        assert not holds.take_probe(c, taken, "job-2")  # the next try is an hour out
