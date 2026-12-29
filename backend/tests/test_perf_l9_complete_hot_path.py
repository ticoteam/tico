"""POST /attempts/{aid}/complete ends every run, and most of it runs under the single write lock. No model is asked
about a reply that goes to nobody, a check of a reply that goes to someone writes once after its answer, and the
completion writes a run's end without reading back what it already holds."""

import json

import pytest

from backend import execution, hubdb_messages, hubdb_schedules, performance, task_text_keys
from backend import org_rule_check as K
from backend.auth import Identity
from backend.entities import rules as DR
from backend.store import H, Problem
from backend.tests.helpers.api import assign, claim, expire, get, headers, post, ready, runner, setup_attempt
from backend.tests.helpers.check_models import NEON, parent_turn, start
from backend.tests.helpers.claim_statements import traced
from backend.tests.helpers.org_rule_check import color_rule, events, ruled, sql  # noqa: F401 - ruled is a fixture

SECRET = "Acme's favorite color is teal."
PLAIN = "The page is ready."
KEY = "".join(["gh", "p_", "aB3dE5fG7hJ9kL1mN3pQ5rS7tU9vW1xY3z"])
USAGE = {
    "input_tokens": 1000,
    "cached_tokens": 200,
    "cache_write_tokens": 50,
    "output_tokens": 300,
    "model": "claude-opus-5-5",
    "runtime": "claude",
    "billing": "api",
}


def machine_for(api, *bots):
    computer = runner(api)
    for bot in bots:
        assign(api, computer, bot)
    ready(api, computer, bots)
    return computer


def complete(api, machine, attempt, text=PLAIN, expected=200, key=None, **body):
    said = {"outcome": "completed", "text": text, "last_seq": 0, **body}
    path = f"/api/v2/attempts/{attempt['id']}/complete"
    answer = api.post(path, json=said, headers=headers(machine["token"], key))
    assert answer.status_code == expected, answer.text
    return answer.json()


def begun(api, machine, attempt):
    post(api, f"attempts/{attempt['id']}/started", {"thread_id": "t-" + attempt["id"][:8]}, machine["token"])
    return attempt


def run_row(api, attempt):
    return sql(api, "SELECT * FROM attempts WHERE id=?", (attempt["id"],))[0]


def claimed_at(api, attempt):
    """When the server handed the run out, in epoch seconds, as a runner reports its own clock."""
    return H.parse_ts(run_row(api, attempt)["created_at"]).timestamp()


def said_by_ops(api):
    return [m["body"] for m in sql(api, "SELECT body FROM messages WHERE sender_id='bot:ops' ORDER BY rowid")]


def nothing_checked(api, judge):
    return (
        judge.calls == []
        and events(api, "judge.call") == []
        and sql(api, "SELECT digest FROM org_rule_verdicts") == []
        and sql(api, "SELECT id FROM org_rule_holds") == []
    )


# Turns whose reply goes to nobody.


def keep_warm(api):
    machine, _, attempt = setup_attempt(api)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE attempts SET purpose='keep warm' WHERE id=?", (attempt["id"],))
    return machine, attempt


def fed_by_tico(api):
    machine = machine_for(api, "ops")
    room = post(api, "chat/ops", {"text": "Hello."})["conversation_id"]
    begun(api, machine, first := claim(api, machine))
    complete(api, machine, first, "", outcome="completed")
    with api.app.state.store.transaction() as c:
        H.feed(c, "bot:ops", "Three new posts in #general.", H.conversation(c, room))
    return machine, claim(api, machine)


def own_task(api):
    """A task the bot filed for itself, whose room holds nobody else: Tico wakes the bot on it."""
    machine, sub, _ = filed_by_ops(api)
    return machine, claim(api, machine)


def filed_by_ops(api, **more):
    machine, parent, turn = parent_turn(api)
    body = {"owner": "ops", "title": "Second look", "body": "Read the draft again.", "parent": parent["id"], **more}
    sub = post(api, "tasks", body, turn["token"])
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE conversations SET participants=? WHERE id=?", ('["bot:ops"]', sub["conversation_id"]))
    complete(api, machine, turn, "", usage={**NEON, "input_tokens": 1, "output_tokens": 1})
    return machine, sub, turn


@pytest.mark.parametrize("turn", [keep_warm, fed_by_tico, own_task])
def test_a_reply_that_goes_to_nobody_asks_no_model_and_writes_nothing_of_a_check(ruled, turn):  # noqa: F811 - the fixture
    api, judge = ruled
    machine, attempt = turn(api)
    color_rule(api)
    begun(api, machine, attempt)
    before = said_by_ops(api)
    complete(api, machine, attempt, SECRET)
    assert nothing_checked(api, judge)
    assert said_by_ops(api) == before
    row = run_row(api, attempt)
    assert row["state"] == "completed" and json.loads(row["result"])["text"] == SECRET  # kept on the run, as ever


def test_a_check_the_bot_filed_for_itself_is_still_checked_and_held(ruled):  # noqa: F811 - the fixture
    api, judge = ruled
    machine, sub, _ = filed_by_ops(api, check_model="antigravity", check_role="review")
    check = claim(api, machine)
    assert check["task"]["id"] == sub["id"]
    color_rule(api)
    start(api, machine, check)
    complete(api, machine, check, SECRET, usage={**NEON, "input_tokens": 30, "output_tokens": 30})
    assert len(judge.calls) == 1 and len(events(api, "judge.call")) == 1
    assert len(sql(api, "SELECT id FROM org_rule_holds")) == 1 and SECRET not in said_by_ops(api)
    assert SECRET not in run_row(api, check)["result"]


def test_a_reply_to_a_person_or_another_bot_is_still_checked_and_held(ruled):  # noqa: F811 - the fixture
    api, judge = ruled
    machine = machine_for(api, "ops")
    color_rule(api)
    for sent_as in ("human:ana", "bot:finance"):
        message = post(api, "chat/ops", {"text": f"Which color, {sent_as}?"})
        with api.app.state.store.transaction() as c:
            c.execute("UPDATE messages SET sender_id=? WHERE id=?", (sent_as, message["id"]))
        begun(api, machine, attempt := claim(api, machine))
        judge.calls.clear()
        complete(api, machine, attempt, SECRET)
        assert len(judge.calls) == 1, sent_as
        assert "teal" not in run_row(api, attempt)["result"], sent_as
    assert SECRET not in said_by_ops(api)


def test_a_reply_that_comes_to_have_a_reader_after_its_check_is_refused_and_checked_on_the_retry(ruled, monkeypatch):  # noqa: F811 - the fixture
    api, judge = ruled
    machine, attempt = fed_by_tico(api)
    color_rule(api)
    begun(api, machine, attempt)
    store = api.app.state.store
    mid = sql(api, "SELECT message_id FROM jobs WHERE id=?", (attempt["job_id"],))[0]["message_id"]

    def readdressed(*_args, **_kwargs):
        with store.transaction() as c:
            c.execute("UPDATE messages SET sender_id='human:ana' WHERE id=?", (mid,))
        return K.UNADDRESSED

    with monkeypatch.context() as m:
        m.setattr("backend.fleet_runner_routes.completion_rule_check", readdressed)
        refused = complete(api, machine, attempt, SECRET, expected=503, key="raced")
    assert refused["error"]["retryable"] is True and run_row(api, attempt)["state"] == "running"
    complete(api, machine, attempt, SECRET, key="raced")
    assert len(judge.calls) == 1 and SECRET not in said_by_ops(api)


@pytest.mark.parametrize("swept", [True, False])
def test_a_late_result_is_checked_whoever_it_is_for(ruled, monkeypatch, swept):  # noqa: F811 - the fixture
    """The verdict of a late reply decides whether its text stays on the run, so no reader is no reason to skip it."""
    api, judge = ruled
    machine, attempt = fed_by_tico(api)
    color_rule(api)
    begun(api, machine, attempt)
    expire(api, attempt["id"])
    bot_id = run_row(api, attempt)["bot_id"]
    with api.app.state.store.transaction() as c:
        if swept:
            c.execute("UPDATE attempts SET state='expired' WHERE id=?", (attempt["id"],))
        c.execute("UPDATE assignments SET generation=generation+1 WHERE bot=?", (bot_id,))
        c.execute("UPDATE jobs SET state='canceled' WHERE id=?", (attempt["job_id"],))
    # A check made before the lease lapsed does not cover the late reply: nothing is filed until one does.
    with monkeypatch.context() as m:
        m.setattr("backend.fleet_runner_routes.completion_rule_check", lambda *a: K.UNADDRESSED)
        complete(api, machine, attempt, SECRET, expected=503, key="late")
    complete(api, machine, attempt, SECRET, key="late")
    assert len(judge.calls) == 1 and "teal" not in (run_row(api, attempt)["result"] or "")


# One check's writes.


def alone(seen):
    """Each statement once: SQLite's trace names a statement again, or as a `--` line, for each trigger it fires."""
    own = [s for s in seen if not s.startswith("--")]
    return [s for n, s in enumerate(own) if n == 0 or s != own[n - 1]]


def writes(seen):
    return len([s for s in seen if s == "BEGIN IMMEDIATE"])


def check(api, text=PLAIN):
    ops = Identity("bot:ops", "bot", attempt_id="attempt-1")
    return K.preflight(api.app.state.store, api.app.state.judge, ops, "reply", text, ["human:ana"])


def test_an_uncached_check_writes_twice_and_a_cached_one_never(ruled):  # noqa: F811 - the fixture
    api, judge = ruled
    color_rule(api)
    with traced(api) as seen:
        first = check(api, SECRET)
    assert first["outcome"] == "broken" and writes(seen) == 2  # the call reserved, then what it left
    assert judge.locked == [False]
    calls = sql(api, "SELECT id FROM events WHERE action='judge.call'")
    assert [first["call"]] == [r["id"] for r in calls]
    assert [r["call_id"] for r in sql(api, "SELECT call_id FROM org_rule_verdicts")] == [first["call"]]
    with traced(api) as seen:
        again = check(api, SECRET)
    assert again["outcome"] == "broken" and again["call"] == first["call"]
    assert writes(seen) == 0 and len(judge.calls) == 1


def test_a_check_whose_verdict_cannot_be_cached_keeps_its_verdict_and_its_record(ruled):  # noqa: F811 - the fixture
    api, _ = ruled
    color_rule(api)
    with api.app.state.store.transaction() as c:
        c.execute(
            "CREATE TRIGGER no_cache BEFORE INSERT ON org_rule_verdicts BEGIN SELECT RAISE(ABORT,'cache is full'); END"
        )
    verdict = check(api, SECRET)
    assert verdict["outcome"] == "broken" and verdict["call"]
    assert len(events(api, "judge.call")) == 1 and sql(api, "SELECT digest FROM org_rule_verdicts") == []


def test_a_check_whose_judge_fails_is_recorded_and_not_cached(ruled):  # noqa: F811 - the fixture
    from clients import judge as J

    api, judge = ruled
    color_rule(api)
    judge.fail = J.JudgeError("unavailable", "The decision model answered with an error")
    with traced(api) as seen:
        verdict = check(api, SECRET)
    assert verdict["outcome"] == "unchecked" and writes(seen) <= 2
    assert len(events(api, "judge.call")) == 1 and sql(api, "SELECT digest FROM org_rule_verdicts") == []


def test_a_check_that_fails_after_its_call_still_records_it_and_refuses_the_write(ruled, monkeypatch):  # noqa: F811 - the fixture
    api, _ = ruled
    color_rule(api)
    settle, tries = K._settle, []

    def broken_once(*args):
        tries.append(args)
        if len(tries) == 1:
            raise RuntimeError("the disk went away")
        return settle(*args)

    monkeypatch.setattr(K, "_settle", broken_once)
    with pytest.raises(Problem) as refused:
        check(api, SECRET)
    assert refused.value.status == 503 and refused.value.retryable
    assert len(events(api, "judge.call")) == 1


def test_old_verdicts_are_never_reused_and_leave_the_cache_a_bounded_batch_at_a_time(ruled, monkeypatch):  # noqa: F811 - the fixture
    api, judge = ruled
    color_rule(api)
    check(api)
    old = H.shift(H.now(), days=-K.CACHE_DAYS - 1)

    def cached():
        return sql(api, "SELECT count(*) AS n FROM org_rule_verdicts")[0]["n"]

    with api.app.state.store.transaction() as c:
        c.execute("UPDATE org_rule_verdicts SET created_at=?", (old,))
        for n in range(4):
            c.execute("INSERT INTO org_rule_verdicts VALUES(?,'[]',NULL,?)", (f"old-{n}", old))
    check(api)
    assert len(judge.calls) == 2, "a verdict past its age is asked again"
    assert cached() == 5  # the first write pruned; the next prune is not due
    monkeypatch.setattr(K, "PRUNE_ROWS", 3)
    K._PRUNED.clear()
    check(api, "The page is live.")
    assert cached() == 3  # 6 less a full batch of 3: more may be left, so the next write goes on
    check(api, "The page is up.")
    assert cached() == 3 and sql(api, "SELECT digest FROM org_rule_verdicts WHERE created_at=?", (old,)) == []


@pytest.mark.parametrize("scope", ["", "[]", "{}"])
def test_whether_a_structured_rule_is_in_force_reads_one_row_and_no_rule_body(ruled, monkeypatch, scope):  # noqa: F811 - the fixture
    api, _ = ruled
    first, second = color_rule(api), color_rule(api, text="Never share the launch date.")
    parsed = []
    monkeypatch.setattr(DR, "_structured", lambda c: parsed.append(c) or [])
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE org_rules SET toward_scope=?", (scope,))
        assert DR.in_force(c) is False
        c.execute("UPDATE org_rules SET toward_scope=? WHERE id=?", ('{"tag":"press"}', second["id"]))
        assert DR.in_force(c) is True
        c.execute("UPDATE org_rules SET status='retired' WHERE id=?", (second["id"],))
        assert DR.in_force(c) is False
    assert parsed == [] and first["id"] != second["id"]


# One completion's writes.


def test_a_completion_writes_its_runs_end_in_few_statements(ruled, monkeypatch):  # noqa: F811 - the fixture
    """The ceilings leave room for a few statements more, and none for a run's end written in parts again."""
    api, _ = ruled
    machine, _, attempt = setup_attempt(api)
    color_rule(api)
    begun(api, machine, attempt)
    timings = {"claimed_at": claimed_at(api, attempt) - 5, "phases": {"claimed": 0, "claude_result": 4000}}
    with traced(api) as seen:
        ran, whole_write = [], execution.Execution.complete

        def cut(self, *args, **kwargs):
            first = len(seen)
            done = whole_write(self, *args, **kwargs)
            ran.extend(seen[first:])
            return done

        monkeypatch.setattr(execution.Execution, "complete", cut)
        complete(api, machine, attempt, usage=USAGE, timings=timings, session={"kind": "resumed", "why": "compacted"})
    whole, ran = alone(seen), alone(ran)
    updates = [s for s in whole if s.startswith("UPDATE attempts")]
    counts = {"complete": len(ran), "request": len(whole), "updates": len(updates), "transactions": writes(seen)}
    assert counts["updates"] <= 4 and counts["transactions"] <= 3, counts
    assert counts["complete"] <= 116 and counts["request"] <= 194, counts
    assert not [s for s in ran if s.startswith("SELECT message_id,slot FROM jobs")]
    row = run_row(api, attempt)
    assert row["state"] == "completed" and row["settled_at"] and row["summary"]
    assert (row["session_kind"], row["session_why"]) == ("resumed", "compacted")
    measured = {k: row[k] for k in ("input_tokens", "cached_tokens", "cache_write_tokens", "output_tokens")}
    assert measured == {k: USAGE[k] for k in measured}
    assert (row["usage_model"], row["billing"]) == (USAGE["model"], "api")
    fact = sql(api, "SELECT * FROM usage_facts WHERE run_id=?", (attempt["id"],))
    assert len(fact) == 1 and fact[0]["created_at"] == row["settled_at"]
    kept = json.loads(row["result"])["timings"]
    assert kept["phases"] == timings["phases"] and kept["send_to_claim_ms"] >= 0
    assert kept["rule_check_ms"] >= 0 and 4000 <= kept["received_ms"] < 60_000
    assert said_by_ops(api) == [PLAIN]


def test_timings_come_from_the_message_an_attempt_names_and_a_late_filed_result_keeps_them(ruled):  # noqa: F811 - the fixture
    api, _ = ruled
    machine, _, attempt = setup_attempt(api)
    begun(api, machine, attempt)
    row = run_row(api, attempt)
    clock = performance.ServerClock(7, claimed_at(api, attempt))
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE attempts SET result=? WHERE id=?", ('{"timings":{"claimed_at":1.0}}', attempt["id"]))
        job = c.execute("SELECT message_id FROM jobs WHERE id=?", (attempt["job_id"],)).fetchone()[0]
        msg = {**H.message(c, job)}
        other = H.feed(c, "bot:ops", "Another.", H.conversation(c, msg["conversation_id"]))["id"]
        c.execute("UPDATE messages SET created_at=? WHERE id=?", (H.shift(row["created_at"], seconds=-90), other))
        for named, waited in ((other, 90_000), ("gone", None)):
            of = {**row, "message_id": named}
            assert performance.completed_timings(c, clock, {}, of, msg).get("send_to_claim_ms") == waited
        performance.note_timings(c, attempt["id"], 7, clock.arrived)
        noted = json.loads(c.execute("SELECT result FROM attempts WHERE id=?", (attempt["id"],)).fetchone()[0])
        assert clock.noted and noted["timings"] == performance.completed_timings(
            c, clock, {"claimed_at": 1.0}, row, msg
        )


def test_a_key_in_a_reply_is_still_masked_and_a_plain_reply_reads_nothing_for_it(ruled, monkeypatch):  # noqa: F811 - the fixture
    api, _ = ruled
    machine = machine_for(api, "ops")
    looked, mask = [], task_text_keys.mask_on_task
    monkeypatch.setattr(task_text_keys, "mask_on_task", lambda *a: looked.append(a) or mask(*a))
    for text in (PLAIN, f"Use {KEY} for now."):
        post(api, "tasks", {"owner": "ops", "title": "Read the page", "body": "Say what is wrong."})
        begun(api, machine, attempt := claim(api, machine))
        complete(api, machine, attempt, text)
        assert len(looked) == (0 if text == PLAIN else 1)
    assert KEY not in run_row(api, attempt)["result"]
    assert len(said_by_ops(api)) == 2 and KEY not in said_by_ops(api)[1]


def test_a_reply_is_rechecked_against_a_held_queue_only_from_a_bot_to_a_bot(ruled, monkeypatch):  # noqa: F811 - the fixture
    api, _ = ruled
    asked = []
    monkeypatch.setattr(H, "_held_queue_admit", lambda *a, **k: asked.append((a[1], a[2])))
    mid = post(api, "chat/ops", {"text": "Hello."})["id"]
    with api.app.state.store.transaction() as c:
        for sender, to, checks in (("bot:ops", "human:ana", 0), ("human:ana", "bot:ops", 0), ("bot:ops", "bot:cmo", 1)):
            c.execute("UPDATE messages SET sender_id=?,recipient_id=?,delivered_at=NULL WHERE id=?", (sender, to, mid))
            asked.clear()
            hubdb_messages.held_queue_recheck(c, mid, H.message(c, mid))
            assert len(asked) == checks, (sender, to)


@pytest.mark.parametrize("held", [True, False])
def test_a_run_ends_the_same_whether_its_caller_hands_over_its_row_or_not(ruled, held):  # noqa: F811 - the fixture
    """`turn_finish` for a completion (`attempt`) and for every other ending."""
    api, _ = ruled
    machine, _, attempt = setup_attempt(api)
    begun(api, machine, attempt)
    row = run_row(api, attempt)
    usage = {k: v for k, v in USAGE.items() if k != "runtime"} | {
        "provider": "anthropic",
        "est_cost_usd": 0.5,
        "prompt_tokens": 1250,
    }
    with api.app.state.store.transaction() as c:
        given = {"attempt": row} if held else {}
        record = H.turn_finish(c, H.TICO_ACTOR, attempt["id"], 0, "Done", usage, **given)
        assert (record is None) is held
        # Its first report stands: a second one changes the end, never the figures its facts were taken from.
        H.turn_finish(c, H.TICO_ACTOR, attempt["id"], 1, "Again", {**usage, "input_tokens": 9}, **given)
    after = run_row(api, attempt)
    assert (after["exit"], after["summary"], after["input_tokens"], after["prompt_tokens"]) == (
        "1",
        "Again",
        1000,
        1250,
    )
    assert after["est_cost_usd"] == 0.5 and after["usage_reason"] is None
    assert len(sql(api, "SELECT id FROM usage_facts WHERE run_id=?", (attempt["id"],))) == 1
    assert sql(api, "SELECT last_turn_at FROM bots WHERE id=?", (row["bot_id"],))[0]["last_turn_at"]
    assert set(hubdb_schedules.USAGE_COLUMNS) <= set(after)


def test_a_resent_completion_answers_from_its_receipt(ruled):  # noqa: F811 - the fixture
    api, judge = ruled
    machine, _, attempt = setup_attempt(api)
    color_rule(api)
    begun(api, machine, attempt)
    timings = {"claimed_at": claimed_at(api, attempt) - 1, "phases": {"claimed": 0}}
    first = complete(api, machine, attempt, key="again", timings=timings)
    kept = get(api, "bots/ops/turns")[0]
    assert complete(api, machine, attempt, key="again", timings=timings) == first
    assert get(api, "bots/ops/turns")[0] == kept and len(judge.calls) == 1
