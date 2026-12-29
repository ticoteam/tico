"""Stage rules (backend/stage_rules.py): a fixed-condition Block on a bot's snooze inside the write, with no decision
model call anywhere (a rule saved before with a decision model question is listed as not acting and never holds); the
retired defaults (Snooze only for a real wait, Quiet bot tasks) are never made again; a bot's rule is only a
suggestion. Owner on the team's tests are with the Engineering preset's (test_product_engineering_presets.py).

Synthetic rows only (backend/tests/helpers/engine.py).
"""

import importlib

import pytest

from backend import judge
from backend import stage_rules as SR
from backend import task_engine as E
from backend.hubdb import Refused
from backend.store import H, Problem
from backend.tests.helpers import engine as X
from backend.tests.helpers.api import get, post
from backend.tests.helpers.stuck import ASK as STUCK_ASK
from backend.tests.helpers.stuck import stuck_check
from backend.tests.helpers.tasks_board import bot_token

ANA = X.ANA
LOOK_AGAIN = "couldn't reproduce, try again Nov 16"
# Snooze only for a real wait as a company has it stored from before: a Block on a bot's snooze with the decision
# model's question.
OLD_REAL_WAIT = (
    "The bot is setting the task aside for something other than looking again on a date. Its reason names a task, a "
    "pull request, a merge, a release (such as rc.23), main or checks that it waits on."
)


@pytest.fixture
def model_calls(monkeypatch):
    """Every ask for the decision model, from any caller: none is expected."""
    calls = []

    def asked(*args, **kwargs):
        calls.append(args)
        raise AssertionError("the decision model was asked")

    monkeypatch.setattr(judge, "server_engine", asked)
    monkeypatch.setattr(judge, "primary_engine", asked)
    return calls


@pytest.fixture
def c(company):
    with company.transaction() as conn:
        X.bot(conn, "ops")
        SR.ensure_defaults(conn)
        yield conn


def _task(c):
    return X.new_task(c, ANA, "Ship the release notes", assignee="bot:ops")


def _stored(c, rule_id, event, cond="{}", then="block", jev="", timer="{}"):
    """A rule as a release before these checks saved it."""
    ts = H.now()
    c.execute(
        "INSERT INTO stage_rules (id, name, pipeline_id, stages, event, timer, cond, jev, then_do, then_params, reason, "
        "status, suggests, created_by, created_at, updated_at) VALUES (?, 'Old', '', '[]', ?, ?, ?, ?, ?, '{}', "
        "'Not now.', 'active', '', ?, ?, ?)",
        (rule_id, event, timer, cond, jev, then, ANA, ts, ts),
    )


def test_the_retired_defaults_are_never_made(c):
    """Snooze only for a real wait, Quiet bot tasks and the company-wide Stuck check are not defaults any more: a start
    makes none of them, so a new company has no stall rule until a stage gets one."""
    assert SR.ensure_defaults(c) == []
    for retired in ("sr_real_wait", "sr_quiet_bot_tasks", SR.STUCK_CHECK):
        assert SR.get(c, retired) is None
    assert {r["id"] for r in SR.DEFAULTS} == {SR.OWNER_ON_TEAM, SR.SUPPORT_WAITS, SR.URGENT_SUPPORT}


def test_a_rule_with_a_decision_model_question_never_acts_and_a_bots_snooze_asks_no_model(c, model_calls):
    """A Block with a decision model question saved before (Snooze only for a real wait, a company's own) is listed as
    not acting, costs nothing and never holds: a bot's snooze that names what it waits on goes, with no model call."""
    _stored(c, "sr_real_wait", "bot_snoozes", jev=OLD_REAL_WAIT)
    _stored(c, "sr_ours", "enters,bot_snoozes", jev="Is the bot blocked?")
    for rule_id in ("sr_real_wait", "sr_ours"):
        rule = SR.get(c, rule_id)
        assert rule["not_acting"] == SR.NO_MODEL and SR.cost(rule) == "free"
    row = _task(c)
    for why in ("waiting for #304 to push its PR", "waiting for rc.23"):
        assert SR.snooze_block(c, row, "bot:ops", why, None) is None
    out = E.snooze(c, row["id"], "bot:ops", "waiting for rc.23", H.shift(H.now(), days=5), row["version"])
    assert out["snooze"]["why"] == "waiting for rc.23"
    assert model_calls == []


def test_a_rule_asking_the_decision_model_is_refused_on_block_and_allowed_on_monitor(c):
    for fields in (
        {"event": "bot_snoozes", "then": "block"},
        {"event": "enters", "then": "block"},
    ):
        with pytest.raises(Problem) as refused:
            SR.add(c, ANA, {"name": "Asks", "jev": "Is it done?", **fields})
        assert refused.value.status == 422 and str(refused.value.detail) == SR.NO_MODEL
    _stored(c, "sr_asks", "bot_snoozes", jev="Is the bot blocked?")
    assert SR.edit(c, ANA, "sr_asks", {"jev": ""})["not_acting"] == ""  # a person takes the question out
    # Plain sweep Rule (then=monitor) keeps its plain-English ask (jev) cleanly.
    monitor = SR.add(
        c,
        ANA,
        {
            "name": "Stuck check custom",
            "event": "timer",
            "timer": {"kind": "quiet", "hours": 6},
            "then": SR.MONITOR,
            "ask": "Is it stuck?",
            "then_params": {"do": "wake_owner"},
        },
    )
    assert (monitor["ask"], monitor["not_acting"], monitor["cost"]) == ("Is it stuck?", "", "decision_model")
    free = SR.add(
        c,
        ANA,
        {
            "name": "Free SLA",
            "event": "timer",
            "timer": {"kind": "quiet", "hours": 24},
            "then": SR.MONITOR,
            "ask": "",
            "then_params": {"do": "tell_manager"},
        },
    )
    assert (free["ask"], free["not_acting"], free["cost"]) == ("", "", "free")


def test_the_snooze_route_asks_no_decision_model_for_a_bot(api, model_calls):
    """Through the route a bot uses: its snooze that names a task, a release or a person goes, and nothing asks the
    decision model before or inside the write."""
    with api.app.state.store.transaction() as c:
        _stored(c, "sr_real_wait", "bot_snoozes", jev=OLD_REAL_WAIT)
    token = bot_token(api, "ops")
    task = post(api, "tasks", {"owner": "ops", "title": "Tidy the roadmap", "body": "Close stale items."})
    version = api.get(f"/api/v2/tasks/{task['id']}", headers={"Authorization": f"Bearer {token}"}).json()["task"][
        "version"
    ]
    post(
        api,
        f"tasks/{task['id']}/snooze",
        {"version": version, "why": "waiting for #304 to merge", "until": H.shift(H.now(), days=5)[:10]},
        token,
    )
    with api.app.state.store.read() as c:
        assert E.task(c, task["id"])["snooze"]["why"] == "waiting for #304 to merge"
        assert not c.execute(
            "SELECT 1 FROM history_events WHERE subject_id=? AND kind='stage_rule'", (task["id"],)
        ).fetchone()
    assert model_calls == []


def test_a_persons_snooze_is_not_judged(c):
    _block = {"name": "No long snoozes", "event": "bot_snoozes", "cond": {"snooze_hours_over": 1}, "then": "block"}
    SR.add(c, ANA, _block)
    row = _task(c)
    assert SR.snooze_block(c, row, ANA, "Back later", "2099-01-05T08:00:00.000000Z") is None
    assert SR.snooze_block(c, row, "bot:ops", "Back later", "2099-01-05T08:00:00.000000Z") is not None


def test_a_fixed_condition_rule_blocks_a_bots_snooze_inside_the_write_naming_the_rule(c, model_calls):
    rule = SR.add(
        c,
        ANA,
        {
            "name": "No long snoozes",
            "event": "bot_snoozes",
            "cond": {"snooze_hours_over": 48},
            "then": "block",
            "reason": "Snooze two days at most.",
        },
    )
    row = _task(c)
    with pytest.raises(Refused) as refused:
        E.snooze(c, row["id"], "bot:ops", "Back later", "2099-01-05T08:00:00.000000Z", row["version"])
    assert f"(rule {rule['id']})" in str(refused.value)
    short = H.shift(H.now(), hours=12)
    assert E.snooze(c, row["id"], "bot:ops", "Back later", short, row["version"]).get("snooze")
    assert model_calls == []


def test_a_retired_rule_does_nothing(c):
    rule = SR.add(c, ANA, {"name": "No snoozes", "event": "bot_snoozes", "then": "block", "reason": "Ask instead."})
    row = _task(c)
    assert SR.snooze_block(c, row, "bot:ops", LOOK_AGAIN, None) is not None
    SR.retire(c, ANA, rule["id"], "Not for us")
    assert SR.snooze_block(c, row, "bot:ops", LOOK_AGAIN, None) is None


def test_a_bots_new_rule_or_change_is_only_suggested_until_a_person_accepts_it(c):
    made = SR.add(c, "bot:ops", {"name": "Quiet", "event": "bot_snoozes", "then": "block", "reason": "Ask."})
    assert made["status"] == "suggested" and made["id"].startswith("sr_")
    assert all(r["id"] != made["id"] for r in SR.applying(c, "general", "general-todo", "bot_snoozes"))
    assert SR.accept(c, ANA, made["id"])["status"] == "active"
    change = SR.edit(c, "bot:ops", made["id"], {"reason": "Ask, don't snooze."})
    assert (change["status"], change["suggests"]) == ("suggested", made["id"])
    assert SR.get(c, made["id"])["reason"] == "Ask."
    SR.accept(c, ANA, change["id"])
    assert SR.get(c, made["id"])["reason"] == "Ask, don't snooze."
    assert SR.get(c, change["id"])["retired_at"]
    asked_out = SR.retire(c, "bot:ops", made["id"], "No longer needed")
    assert SR.skip(c, ANA, asked_out["id"])["retired_at"]
    assert not SR.get(c, made["id"])["retired_at"]
    with pytest.raises(Problem):
        SR.accept(c, "bot:ops", asked_out["id"])


def test_an_edit_on_a_stale_revision_and_a_bad_rule_are_refused(c):
    rule = SR.add(c, ANA, {"name": "No snoozes", "event": "bot_snoozes", "then": "block"})
    SR.edit(c, ANA, rule["id"], {"reason": "Ask first."}, rule["revision"])
    with pytest.raises(Problem) as stale:
        SR.edit(c, ANA, rule["id"], {"reason": "Ask again."}, rule["revision"])
    assert stale.value.status == 409
    with pytest.raises(Problem):
        SR.add(c, ANA, {"name": "Quiet", "event": "timer", "timer": {"kind": "quiet", "hours": 6}, "then": "block"})
    with pytest.raises(Problem):
        SR.add(c, ANA, {"name": "Odd", "event": "bot_snoozes", "cond": {"moon": "full"}, "then": "block"})


def test_the_cli_sends_set_anyway_only_when_asked():
    """`tico task reassign --set-anyway` is a person's way past a refused owner; without the flag nothing is sent."""
    from clients import hubcli, remotecli

    class Recorder:
        def __init__(self):
            self.sent = []

        def post(self, path, body, key=None):
            self.sent.append((path, body))
            return {}

    for argv, anyway in (([], None), (["--set-anyway"], True)):
        args = hubcli.parser().parse_args(["task", "reassign", "t1", "human:ana", "--version", "3", *argv])
        client = Recorder()
        remotecli.via_tool(client, args)
        assert client.sent[0][0] == "tasks/t1/owner"
        assert client.sent[0][1].get("set_anyway") is anyway


def test_tell_manager_on_an_action_when_is_refused_and_legacy_thens_are_rejected(c):
    for event in ("enters", "owner_changes", "bot_snoozes", "enters,owner_changes"):
        with pytest.raises(Problem) as refused:
            SR.add(c, ANA, {"name": "Never acts", "event": event, "then": "tell_manager"})
        assert refused.value.status == 422 and str(refused.value.detail) == SR.NEEDS_TIMER
    for removed in ("tell_owner", "move_back"):
        with pytest.raises(Problem) as refused:
            SR.add(
                c, ANA, {"name": "Removed", "event": "timer", "timer": {"kind": "quiet", "hours": 6}, "then": removed}
            )
        assert refused.value.status == 422
    block = SR.add(c, ANA, {"name": "No snoozes", "event": "bot_snoozes", "then": "block"})
    with pytest.raises(Problem):
        SR.edit(c, ANA, block["id"], {"then": "tell_manager"})
    with pytest.raises(Problem):
        SR.add(c, "bot:ops", {"name": "Never acts", "event": "enters", "then": "tell_manager"})
    # Timer tell_manager normalizes cleanly into plain $0 monitor (do=tell_manager).
    made = SR.add(
        c, ANA, {"name": "Tell mgr", "event": "timer", "timer": {"kind": "quiet", "hours": 6}, "then": "tell_manager"}
    )
    assert (made["then"], made["do"], made["not_acting"], made["cost"]) == (SR.MONITOR, "tell_manager", "", "free")


def test_a_saved_rule_that_never_acts_is_listed_as_not_acting_and_can_still_be_retired(c):
    ts = H.now()
    c.execute(
        "INSERT INTO stage_rules (id, name, pipeline_id, stages, event, timer, cond, jev, then_do, then_params, reason, "
        "status, suggests, created_by, created_at, updated_at) VALUES ('sr_old', 'Old', '', '[]', 'enters', '{}', '{}', "
        "'', 'tell_owner', '{}', '', 'active', '', ?, ?, ?)",
        (ANA, ts, ts),
    )
    fine = SR.add(c, ANA, {"name": "No snoozes", "event": "bot_snoozes", "then": "block"})
    listed = {r["id"]: r for r in SR.listed(c)}
    assert listed["sr_old"]["not_acting"] == SR.NEEDS_TIMER
    assert listed[fine["id"]]["not_acting"] == ""
    # A bot may suggest retiring it, and a person retires it.
    asked = SR.retire(c, "bot:ops", "sr_old", "Never acts")
    assert asked["status"] == "suggested"
    SR.accept(c, ANA, asked["id"])
    assert SR.get(c, "sr_old")["retired_at"]


def test_a_suggestion_of_the_refused_shape_saved_before_is_not_accepted(c):
    ts = H.now()
    c.execute(
        "INSERT INTO stage_rules (id, name, pipeline_id, stages, event, timer, cond, jev, then_do, then_params, reason, "
        "status, suggests, created_by, created_at, updated_at) VALUES ('sr_sg_old', 'Old', '', '[]', 'enters', '{}', "
        "'{}', '', 'tell_manager', '{}', '', 'suggested', '', 'bot:ops', ?, ?)",
        (ts, ts),
    )
    with pytest.raises(Problem) as refused:
        SR.accept(c, ANA, "sr_sg_old")
    assert str(refused.value.detail) == SR.NEEDS_TIMER
    assert SR.get(c, "sr_sg_old")["status"] == "suggested"
    # It can still be skipped.
    assert SR.skip(c, ANA, "sr_sg_old")["retired_at"]


QUIET = {"event": "timer", "timer": {"kind": "quiet", "hours": 6}}


@pytest.mark.parametrize(
    "fields,said",
    [
        ({**QUIET, "cond": {"sent_back": 1}, "then": "tell_manager"}, SR.UNREAD["sent_back"]),
        ({"event": "bot_snoozes", "cond": {"sent_back": 1}, "then": "block"}, SR.UNREAD["sent_back"]),
        ({"event": "enters", "cond": {"turn": "bot"}, "then": "block"}, SR.TIMERS_ONLY["turn"]),
        ({"event": "owner_changes,bot_snoozes", "cond": {"turn": "person"}, "then": "block"}, SR.TIMERS_ONLY["turn"]),
    ],
)
def test_a_condition_nothing_reads_on_its_when_is_refused_when_the_rule_is_saved(c, fields, said):
    # sent_back is read by nothing, so it would hold for every task; turn is read by timers alone.
    with pytest.raises(Problem) as refused:
        SR.add(c, ANA, {"name": "Never as written", **fields})
    assert refused.value.status == 422 and str(refused.value.detail) == said
    with pytest.raises(Problem):
        SR.add(c, "bot:ops", {"name": "Never as written", **fields})
    # A timer reads turn: a new one acts.
    made = SR.add(c, ANA, {"name": "Quiet on a person", **QUIET, "cond": {"turn": "person"}, "then": "tell_manager"})
    assert made["not_acting"] == ""


def _saved(c, rule_id, event, cond, then="block"):
    """A rule as a release before these checks saved it."""
    ts = H.now()
    c.execute(
        "INSERT INTO stage_rules (id, name, pipeline_id, stages, event, timer, cond, jev, then_do, then_params, reason, "
        "status, suggests, created_by, created_at, updated_at) VALUES (?, 'Old', '', '[]', ?, ?, ?, '', ?, '{}', "
        "'Not now.', 'active', '', ?, ?, ?)",
        (rule_id, event, '{"kind": "quiet", "hours": 6}' if event == "timer" else "{}", cond, then, ANA, ts, ts),
    )


def test_a_saved_rule_with_a_condition_nothing_reads_is_not_acting_and_never_holds(c):
    _saved(c, "sr_sent_back", "bot_snoozes", '{"sent_back": 1}')
    _saved(c, "sr_turn", "bot_snoozes", '{"turn": "bot"}')
    _saved(c, "sr_sent_back_timer", "timer", '{"sent_back": 1}', then="tell_manager")
    listed = {r["id"]: r for r in SR.listed(c)}
    assert listed["sr_sent_back"]["not_acting"] == SR.UNREAD["sent_back"]
    assert listed["sr_turn"]["not_acting"] == SR.TIMERS_ONLY["turn"]
    assert listed["sr_sent_back_timer"]["not_acting"] == SR.UNREAD["sent_back"]
    row = _task(c)
    # Neither Block refuses the bot's snooze, and the timer does not tell anyone about every task.
    assert E.snooze(c, row["id"], "bot:ops", "Back later", H.shift(H.now(), days=5), row["version"]).get("snooze")
    assert SR.matches(c, SR.get(c, "sr_sent_back_timer"), row) == (False, "")
    # A person takes the condition out and the rule acts again.
    assert SR.edit(c, ANA, "sr_turn", {"cond": {}})["not_acting"] == ""


def test_the_upgrade_gives_each_stage_a_bot_works_its_own_stuck_check_and_retires_the_companys(c):
    """The company-wide Stuck check a company has in force moves onto each live work stage whose owner is not a person,
    unchanged, so no stall goes unwatched; a person's stage gets none, and the company rule is retired for good."""
    migration = importlib.import_module("backend.migrations.20261206070529_stuck_check_per_stage")
    eng = X.pipeline(
        c,
        "eng",
        "Engineering",
        stages=(
            {"name": "Build", "owner": "bot:ops"},
            {"name": "QA", "owner": "assignee"},
            {"name": "Sign off", "owner": ANA},
        ),
    )
    gone = X.pipeline(c, "old", "Old", stages=({"name": "Spec", "owner": "bot:ops"},))
    c.execute("UPDATE pipelines SET retired_at=? WHERE id='old'", (H.now(),))
    stuck_check(c)
    # a company's own change to it moves with it
    c.execute("UPDATE stage_rules SET timer=? WHERE id=?", ('{"kind": "quiet", "hours": 3}', SR.STUCK_CHECK))

    migration.up(c)
    build, qa, sign_off = (eng["stages"][n] for n in ("Build", "QA", "Sign off"))
    looked = (SR.get(c, f"sr_stall_{s}") for s in (build, qa, sign_off, gone["stages"]["Spec"]))
    made = {r["id"]: r for r in looked if r}
    assert set(made) == {f"sr_stall_{build}", f"sr_stall_{qa}"}
    for stage, rule in ((build, made[f"sr_stall_{build}"]), (qa, made[f"sr_stall_{qa}"])):
        assert (rule["pipeline_id"], rule["stages"], rule["scope"]) == ("eng", [stage], "stage")
        assert rule["retired_at"] is None and rule["status"] == "active"
        assert (rule["timer"], rule["cond"], rule["ask"], rule["do"]) == (
            {"kind": "quiet", "hours": 3},
            {"turn": "bot"},
            STUCK_ASK,
            "wake_owner",
        )
    assert SR.get(c, SR.STUCK_CHECK)["retired_at"]
    # Again, nothing changes; and a stage's copy is its own to edit or remove.
    migration.up(c)
    assert SR.get(c, f"sr_stall_{build}")["revision"] == 1
    assert SR.retire(c, ANA, f"sr_stall_{qa}")["retired_at"]


def test_the_upgrade_makes_no_stuck_check_where_the_company_had_retired_its_own(c):
    migration = importlib.import_module("backend.migrations.20261206070529_stuck_check_per_stage")
    eng = X.pipeline(c, "eng", "Engineering", stages=({"name": "Build", "owner": "bot:ops"},))
    stuck_check(c)
    SR.retire(c, ANA, SR.STUCK_CHECK)
    migration.up(c)
    assert SR.get(c, f"sr_stall_{eng['stages']['Build']}") is None


def _whole(c, rule_id, pipeline_id="", event="timer", status="active", then=SR.MONITOR):
    """A rule on a whole pipeline (or the company, with no pipeline) as a release before this one saved it."""
    rule = {
        "id": rule_id,
        "name": "Quiet a day",
        "event": event,
        "timer": {"kind": "quiet", "hours": 24} if event == "timer" else {},
        "cond": {"label": "urgent"},
        "jev": "",
        "then": then,
        "then_params": {"do": "tell_manager"} if then == SR.MONITOR else {},
        "reason": "A day with no word",
        "builtin": "",
    }
    SR._insert(c, rule, pipeline_id, [])
    if status != "active":
        c.execute("UPDATE stage_rules SET status=? WHERE id=?", (status, rule_id))
    return rule_id


def test_the_upgrade_moves_each_rule_on_a_whole_pipeline_or_the_company_onto_the_stages_it_watched(c):
    """A rule on a whole pipeline becomes the same rule on each of its live work stages, and the company's on each
    stage of every live pipeline; a timer rule skips the stages tasks leave by hand, which its timer never read. The
    whole-pipeline rule is retired. A suggestion and a rule on a retired pipeline are left, and logged."""
    migration = importlib.import_module("backend.migrations.20261206173930_stall_rules_on_stages")
    eng = X.pipeline(
        c,
        "eng",
        "Engineering",
        stages=({"name": "Ideas", "owner": ANA, "by_hand": True}, {"name": "Build", "owner": "bot:ops"}),
    )
    X.pipeline(c, "old", "Old", stages=({"name": "Spec", "owner": "bot:ops"},))
    c.execute("UPDATE pipelines SET retired_at=? WHERE id='old'", (H.now(),))
    ideas, build = eng["stages"]["Ideas"], eng["stages"]["Build"]
    _whole(c, "sr_quiet", "eng")
    _whole(c, "sr_block", "eng", event="enters", then="block")
    _whole(c, "sr_company")
    _whole(c, "sr_pending", "eng", status="suggested")
    _whole(c, "sr_gone", "old")

    migration.up(c)
    quiet = SR.get(c, f"sr_quiet_on_{build}")
    assert (quiet["pipeline_id"], quiet["stages"], quiet["scope"], quiet["status"]) == (
        "eng",
        [build],
        "stage",
        "active",
    )
    assert (quiet["timer"], quiet["cond"], quiet["do"], quiet["name"]) == (
        {"kind": "quiet", "hours": 24},
        {"label": "urgent"},
        "tell_manager",
        "Quiet a day",
    )
    assert SR.get(c, f"sr_quiet_on_{ideas}") is None  # its timer never read a by-hand stage
    assert SR.get(c, f"sr_company_on_{build}") and SR.get(c, f"sr_company_on_{ideas}") is None
    # A rule on an event acted on every stage, by-hand ones too.
    assert [SR.get(c, f"sr_block_on_{s}")["stages"] for s in (ideas, build)] == [[ideas], [build]]
    for gone in ("sr_quiet", "sr_block", "sr_company"):
        assert SR.get(c, gone)["retired_at"]
    for left in ("sr_pending", "sr_gone"):
        assert SR.get(c, left)["retired_at"] is None
    assert not [r for r in SR.listed(c, "eng") if r["scope"] == "pipeline" and r["status"] == "active"]
    # Again, nothing changes.
    migration.up(c)
    assert SR.get(c, f"sr_quiet_on_{build}")["revision"] == 1


def test_supports_reply_time_rules_are_made_on_each_of_its_stages_once(c):
    """A new company's Support gets its reply-time rules one per stage they watch, as an upgraded company has them, and
    a later start makes none again, even once a person retired one."""
    support = X.pipeline(
        c,
        "support",
        "Support",
        stages=({"name": "Open", "owner": "assignee"}, {"name": "Parked", "owner": ANA, "by_hand": True}),
    )
    c.execute("UPDATE pipelines SET preset='support' WHERE id='support'")
    made = SR.ensure_defaults(c)
    open_ = support["stages"]["Open"]
    assert set(made) == {f"{SR.SUPPORT_WAITS}_on_{open_}", f"{SR.URGENT_SUPPORT}_on_{open_}"}
    urgent = SR.get(c, f"{SR.URGENT_SUPPORT}_on_{open_}")
    assert (urgent["stages"], urgent["builtin"]) == ([open_], SR.URGENT_SUPPORT)
    SR.retire(c, ANA, urgent["id"])
    assert SR.ensure_defaults(c) == []


def test_retire_stall_rules_migration_retires_stall_and_stuck_checks_only(c):
    from pathlib import Path

    sql = (Path(__file__).resolve().parents[1] / "migrations" / "20261210225501_retire_stall_rules.sql").read_text(
        encoding="utf-8"
    )
    X.pipeline(c, "eng", "Engineering", stages=({"name": "Build", "owner": "bot:builder"},))
    c.execute(
        "INSERT INTO stage_rules (id, name, pipeline_id, stages, event, timer, cond, jev, then_do, then_params, "
        "status, suggests, created_by, created_at, updated_at, revision) VALUES "
        "('sr_stall_eng-build', 'Stall', 'eng', '[\"eng-build\"]', 'timer', '{\"kind\":\"quiet\",\"hours\":4}', '{}', '', 'wake', '{}', 'active', '', 'keeper', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', 1),"
        "('sr_stuck_check', 'Stuck', '', '[]', 'timer', '{\"kind\":\"quiet\",\"hours\":4}', '{}', '', 'wake', '{}', 'active', '', 'keeper', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', 1),"
        "('sr_sug_stall', 'Suggested', 'eng', '[\"eng-build\"]', 'timer', '{\"kind\":\"quiet\",\"hours\":6}', '{}', '', 'wake', '{}', 'suggested', 'sr_stall_eng-build', 'bot:builder', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', 1),"
        "('sr_support_waits_on_open', 'Support waits', 'eng', '[\"eng-build\"]', 'timer', '{\"kind\":\"quiet\",\"hours\":24}', '{}', '', 'wake', '{}', 'active', '', 'keeper', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', 1)"
    )
    c.executescript(sql)
    rows = {r[0]: r[1] for r in c.execute("SELECT id, retired_at FROM stage_rules").fetchall()}
    assert rows["sr_stall_eng-build"] is not None
    assert rows["sr_stuck_check"] is not None
    assert rows["sr_sug_stall"] is not None
    assert rows["sr_support_waits_on_open"] is None


def test_reading_a_task_again_does_not_look_the_rules_table_up_in_the_schema(api):
    """A large company's schema has over 2,000 entries, and a lookup by name reads through them all."""
    stage = {"owner": "assignee", "requirements": [{"kind": "owner_done"}]}
    stages = [{"id": "spec", "name": "Spec", **stage}, {"id": "build", "name": "Build", **stage}]
    post(api, "pipelines/product", {"name": "Product", "goal": "Specs that ship", "stages": stages})
    filed = {"title": "Quarterly report", "body": "ok", "owner": "ops", "pipeline": "product"}
    task = post(api, "tasks", filed)["id"]
    get(api, f"tasks/{task}")
    store, seen = api.app.state.store, []
    connect = store.connect
    for idle in store.pool:
        idle.close()
    store.pool.clear()

    def traced(*args, **kwargs):
        c = connect(*args, **kwargs)
        c.set_trace_callback(seen.append)
        return c

    store.connect = traced
    try:
        get(api, f"tasks/{task}")  # new connections learn which tables are there
        seen.clear()
        get(api, f"tasks/{task}")
    finally:
        store.connect = connect
    assert any("FROM tasks" in sql for sql in seen)
    assert [sql for sql in seen if "sqlite_master" in sql and "stage_rules" in sql] == []
