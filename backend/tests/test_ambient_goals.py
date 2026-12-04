"""Every run stands on its goals (backend/learned.py `ambient`, backend/run_header.py `goal_line`): the goals a bot
serves and the org rules it follows reach each turn's standing context with no colour, time or count in it, a hidden
goal is never named, a sub-task serves its parent's goal, and a goal is coloured by its latest check-in while KPIs stay
Growth's."""

import json

from backend import goals as G
from backend import hubdb as H
from backend import learned as L
from backend import run_header
from backend import strategy as S
from backend import strategy_bot
from backend.auth import Identity
from backend.tests.helpers.api import assign, get, post, ready, runner
from backend.tests.helpers.engine import new_task
from backend.tests.helpers.kpis import goal_with_kpi, log


def ambient(api, bot="ops", auth=True):
    with api.app.state.store.read() as c:
        return L.ambient(c, bot, api.app.state.auth if auth else None)


def test_every_run_carries_its_own_its_managers_and_the_company_goals_without_colours(api):
    with api.app.state.store.transaction() as c:
        company = G.create(c, "human:ana", "Grow revenue 30%", G.COMPANY)
        hidden = G.create(c, "human:ana", "Close all NDAs by Q4", "bot:inbox")
        mine = G.create(c, "human:ana", "Answer every lead in a day", "bot:ops")
        G.set_status(c, "human:ana", mine["id"], "red", "Late on leads")
        # The inbox bot is Ana's alone: ops may not Read it, so its goals stay out, ids and all.
        c.execute("UPDATE bot_config SET reports_to='inbox' WHERE bot='ops'")
    text = ambient(api)
    assert text.startswith(L.NO_STRATEGY + "\n\nYour goals:\n")
    assert text.index(f"- Company: Grow revenue 30% (id {company['id']})") < text.index(
        f"- Yours: Answer every lead in a day (id {mine['id']})"
    )
    assert hidden["id"] not in text and "NDAs" not in text
    assert "red" not in text and "Late on leads" not in text  # nothing that changes between turns
    assert ambient(api, auth=False) == text  # with no auth to ask, a bot manager's goals stay out too
    # A manager it may read is named, with its goals.
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_config SET reports_to='human:ben' WHERE bot='ops'")
        bens = G.create(c, "human:ben", "Hire two engineers", "human:ben")
    assert f"- Ben's (your manager): Hire two engineers (id {bens['id']})" in ambient(api)
    # The run gets it as `strategy`, which the runner puts in the turn's standing part.
    with api.app.state.store.read() as c:
        given = L.for_turn(c, api.app.state.store.settings, {}, "ops", auth=api.app.state.auth)
    assert given["strategy"] == ambient(api)


def test_an_org_chart_that_does_not_parse_leaves_out_only_the_managers_goals(api, monkeypatch):
    with api.app.state.store.transaction() as c:
        mine = G.create(c, "human:ana", "Answer every lead in a day", "bot:ops")

    def broken(*a):
        raise ValueError("roster")

    monkeypatch.setattr(G, "above", broken)
    assert f"- Yours: Answer every lead in a day (id {mine['id']})" in ambient(api)


def test_rules_are_cut_before_the_goals_or_the_strategy_and_the_whole_stays_under_the_cap(api, monkeypatch):
    with api.app.state.store.transaction() as c:
        for n in range(7):
            G.create(c, "human:ana", f"Goal {n} for the launch", "bot:ops")
    rules = [f"Rule {n}: " + "r" * 190 for n in range(12)]
    monkeypatch.setattr(run_header, "org_rules_ranked", lambda c, slug: rules)

    def goals_in(text):
        return [line for line in text.splitlines() if line.startswith("- Yours:")]

    text = ambient(api)
    assert len(goals_in(text)) == L.AMBIENT_GOALS
    assert "Rules you always follow:\n- Rule 0: " in text
    assert text.count("\n- Rule ") == L.AMBIENT_RULES and text.endswith("(+4 more; tico rules list --mine)")
    # A long strategy squeezes the rules, never the goals or the strategy.
    monkeypatch.setattr(S, "summary_text", lambda c: "S" * 3000)
    text = ambient(api)
    assert len(text) <= L.AMBIENT_MAX and text.startswith("S" * 3000 + "\n\nYour goals:")
    assert len(goals_in(text)) == L.AMBIENT_GOALS
    shown = text.count("\n- Rule ")
    assert 0 < shown < L.AMBIENT_RULES and text.endswith(f"(+{len(rules) - shown} more; tico rules list --mine)")
    # One too long for anything else is cut to what the goals leave, never the goals.
    monkeypatch.setattr(S, "summary_text", lambda c: "S" * 5000)
    text = ambient(api)
    assert len(text) <= L.AMBIENT_MAX and text.startswith("S" * 3000) and "…\n\nYour goals:" in text
    assert len(goals_in(text)) == L.AMBIENT_GOALS and "Rules you always follow" not in text


def test_a_bot_with_no_strategy_goals_or_rules_is_handed_nothing(api, monkeypatch):
    monkeypatch.setattr(run_header, "org_rules_ranked", lambda c, slug: [])
    assert ambient(api) == ""


def test_the_run_header_lists_org_rules_only_for_a_turn_handed_no_standing_context(api, monkeypatch):
    monkeypatch.setattr(run_header, "BUDGET_SECONDS", 30.0)
    monkeypatch.setattr(run_header, "org_rules_ranked", lambda c, slug: ["Never email a customer on a weekend."])
    r = runner(api)
    assign(api, r, "ops")
    ready(api, r, ["ops"])
    with api.app.state.store.transaction() as c:
        tid = new_task(c, "human:ana", "Ship the launch note", assignee="bot:ops")["id"]
    attempt = post(api, "jobs/claim", {}, token=r["token"])["attempt"]
    assert attempt["task"]["id"] == tid
    # An ordinary turn carries the rule once, in its standing context.
    assert "Rules you always follow:\n- Never email a customer on a weekend." in attempt["learned"]["strategy"]
    assert "Never email a customer" not in attempt["run_header"]
    # A relationship or customer turn is handed none: the header lists it.
    with api.app.state.store.read_transaction() as c:
        lines, _ = run_header.for_turn(c, api.app.state.auth, {**attempt, "learned": {}})
    assert "- Never email a customer on a weekend." in lines


def test_a_card_names_the_goal_it_serves_and_never_a_hidden_one(api):
    auth = api.app.state.auth
    with api.app.state.store.transaction() as c:
        mine = G.create(c, "human:ana", "Answer every lead in a day", "bot:ops")
        G.set_status(c, "human:ana", mine["id"], "yellow")
        served = new_task(c, "human:ana", "Reply to the Acme lead", assignee="bot:ops")
        H.task_update(c, "human:ana", served["id"], goal_id=mine["id"])
        secret = G.create(c, "human:ana", "Close all NDAs by Q4", "bot:inbox")
        hidden = new_task(c, "human:ana", "Chase the NDA", assignee="bot:ops")
        H.task_update(c, "human:ana", hidden["id"], goal_id=secret["id"])
        bare = new_task(c, "human:ana", "Tidy the docs", assignee="bot:ops")
    ops = Identity("bot:ops", "bot")
    with api.app.state.store.read_transaction() as c:
        lines = run_header.card(c, auth, ops, "bot:ops", served["id"])
        assert lines[1] == "Serves goal: Answer every lead in a day [yellow]"
        # A goal the reader may not see is never named, not even by id: the card offers the bot's own instead.
        lines = run_header.card(c, auth, ops, "bot:ops", hidden["id"])
        assert secret["id"] not in "\n".join(lines) and "NDAs" not in "\n".join(lines)
        assert lines[1] == (
            f"No goal on this task; if it serves one of yours ({mine['id']} Answer every lead in a day) "
            f"run: tico task update {hidden['id']} --goal <g> --version {H.task(c, hidden['id'])['version']}"
        )
        assert lines[1].split(" run: ")[0] == run_header.card(c, auth, ops, "bot:ops", bare["id"])[1].split(" run: ")[0]
        # A bot with no goal of its own is told nothing about goals.
        assert not any("goal" in line.lower() for line in run_header.card(c, auth, ops, "bot:finance", bare["id"]))


def test_a_sub_task_serves_its_parents_goal_unless_it_names_one_is_a_handoff_or_its_parent_is_private(company):
    with company.transaction() as c:
        goal = G.create(c, "human:ana", "Ship v2", "human:ana")
        other = G.create(c, "human:ana", "Hire a designer", "human:ana")
        parent = H.task_create(
            c, "human:ana", "Plan v2", "Work it.", "human:ana", goal_id=goal["id"], private=False, lint=False
        )

        steps = iter(range(10))

        def child(**extra):
            title = f"Step {next(steps)}"
            made = H.task_create(c, "human:ana", title, "Work it.", "human:ana", parent_id=parent["id"], **extra)
            return H.task(c, made["id"])["goal_id"]

        assert child(lint=False) == goal["id"]
        assert child(lint=False, goal_id=other["id"]) == other["id"]
        assert child(lint=False, link="handoff") is None
        secret = H.task_create(c, "human:ana", "Plan v3", "Work it.", "human:ana", goal_id=goal["id"], private=True)
        made = H.task_create(c, "human:ana", "Step 9", "Work it.", "human:ana", parent_id=secret["id"], lint=False)
        assert H.task(c, made["id"])["goal_id"] is None


def test_upkeep_an_automation_files_is_a_routine_run(api):
    r = runner(api)
    assign(api, r, "ops")
    ready(api, r, ["ops"])
    with api.app.state.store.transaction() as c:
        made = H.task_create(c, "human:ana", "Tidy the shared inbox", "Work it.", "bot:ops", housekeeping=True)
        assert H.task(c, made["id"])["routine"] == 1
    attempt = post(api, "jobs/claim", {}, token=r["token"])["attempt"]
    assert attempt["task"]["id"] == made["id"]
    assert attempt["routine"] == {"id": made["id"], "title": "Tidy the shared inbox"}


def test_design_brand_and_support_bots_face_customers(company):
    with company.read() as c:
        assert [L.growth_facing(c, slug) for slug in ("design-owner", "brand-lead", "support-desk", "ops")] == [
            True,
            True,
            True,
            False,
        ]


def test_the_wont_line_every_run_carries_keeps_600_characters(company):
    words = " ".join(["Never sell to enterprises"] * 40)
    published = {"summary": "", "bets": [], "sections": {"not": words}, "n": 3, "guide": S.DEFAULT_GUIDE}
    with company.read() as c:
        line = next(x for x in S.summary_text(c, published).split("\n\n") if x.startswith("We won't: "))
    assert 300 < len(line) - len("We won't: ") <= S.NOT_SHOWN


def test_a_newer_check_in_recolours_a_goal_a_person_coloured(company):
    with company.transaction() as c:
        goal = G.create(c, "human:ana", "Ship v2", "human:ana")
        G.checkin_add(c, "human:ana", goal["id"], "The beta slipped.", "off_track")
        assert G.goal(c, goal["id"])["status"] == "red"
        G.set_status(c, "human:ana", goal["id"], "yellow", "Recovering")
        G.apply_auto(c, goal["id"])  # the older check-in does not undo the person's colour
        row = G.goal(c, goal["id"])
        assert (row["status"], row["status_source"]) == ("yellow", "person")
        G.checkin_add(c, "human:ana", goal["id"], "Back on plan.", "on_track")
        row = G.goal(c, goal["id"])
    assert (row["status"], row["status_source"], row["suggest_status"]) == ("green", "auto", None)
    assert row["status_note"].startswith("Check-in ") and row["status_note"].endswith(": on track")


def test_a_check_in_colours_its_goal_while_the_regular_checks_are_off(company):
    with company.transaction() as c:
        strategy_bot.set_checks(c, "human:ana", False)
        goal = G.create(c, "human:ana", "Ship v2", "human:ana")
        G.checkin_add(c, "human:ana", goal["id"], "Ahead of plan.", "on_track")
        assert G.goal(c, goal["id"])["status"] == "green"
        assert G.refresh(c) == {"changed": [], "suggested": [], "checked": 0}


def test_new_goal_kpi_target_and_why_proposals_are_refused(api):
    goal = post(api, "goals", {"title": "Ship v2", "owner": "ana"})["goal"]
    kpi = post(api, "kpis", {"name": "Signups", "owner": "me"})["kpi"]
    for kind, payload, extra in (
        ("goal_kpi", {"kpi_id": kpi["id"]}, {}),
        ("kpi_target", {"kind": "maintain", "min": 1}, {"kpi_id": kpi["id"]}),
        ("goal_why", {"why": "It is the vision."}, {}),
    ):
        body = {"kind": kind, "goal_id": goal["id"], "payload": payload, "reason": "r", **extra}
        refused = post(api, "proposals", body, expected=422)["error"]
        assert refused["detail"] == G.NO_LONGER_PROPOSED[kind]


def test_growth_keeps_a_kpis_target_guardrail_and_deadline_on_its_goal_link(api):
    from backend.modules.growth import growth_brief

    goal, kpi = goal_with_kpi(api)
    guard = post(
        api,
        "kpis",
        {"name": "Refunds", "cadence": "daily", "goal_id": goal["id"], "kind": "maintain", "max": 3},
    )["kpi"]
    log(api, kpi["id"], 10)
    log(api, guard["id"], 9)
    assert post(api, "goals/refresh", {})["checked"] >= 1
    assert get(api, f"goals/{goal['id']}")["goal"]["status"] in (None, "gray")  # never coloured by a KPI
    with api.app.state.store.read() as c:
        assert growth_brief._link(c, guard["id"])["max"] == 3
        target, deadline = c.execute(
            "SELECT target, deadline FROM goal_kpis WHERE kpi_id=? AND goal_id=?", (kpi["id"], goal["id"])
        ).fetchone()
    assert (target, deadline[:10]) == (70, "2099-12-31")


def test_a_code_bot_may_list_its_goals_and_check_in_and_the_assistant_links_no_kpis():
    from clients import hubtools
    from clients.commands import _access

    assert {"tico_goal_list", "tico_goal_checkin"} <= _access.DEVELOPER_TOOLS
    listed = hubtools.listing(kind="bot", profile=_access.DEVELOPER)
    assert {"tico_goal_list", "tico_goal_checkin"} <= {t["name"] for t in listed}
    assert len(json.dumps(listed)) < 100_000
    for name in ("tico_kpi_link", "tico_kpi_target", "tico_kpi_unlink"):
        assert "assistant" not in hubtools.offered_to(hubtools.BY_NAME[name])


def test_a_bot_filing_a_task_that_serves_no_goal_is_told_its_goal_ids_and_the_whole_command(monkeypatch, capsys):
    from clients import hubcli, remotecli, tico

    asked = []

    class Client:
        def __init__(self, url, token, timeout=15, retries=3):
            pass

        def get(self, path):
            asked.append(path)
            return {"goals": [{"id": "g1"}, {"id": "g2"}]}

    filed = {"task": {"id": "t1", "version": 3, "goal_id": None}}

    def main(args, who=None, after=None, **kw):
        if after:
            after(filed)
        return 0

    monkeypatch.setattr(tico, "Client", Client)
    monkeypatch.setattr(remotecli, "main", main)
    monkeypatch.setenv("HUB_API_URL", "https://tico.acme.example/api/v2")
    monkeypatch.setenv("HUB_BOT", "ops")
    assert hubcli.main(["task", "create", "--owner", "ops", "--title", "Ship it"]) == 0
    # The command runs as printed: `tico task update` takes the version it was shown.
    assert "if it serves one of yours (g1, g2): tico task update t1 --goal <g> --version 3" in capsys.readouterr().err
    # A sub-task that took its parent's goal serves one already: no hint and no extra call.
    filed["task"]["goal_id"] = "g9"
    assert hubcli.main(["task", "create", "--owner", "ops", "--title", "Ship it", "--parent", "p1"]) == 0
    filed["task"]["goal_id"] = None
    # Named, or a person's command line: no hint and no extra call.
    assert hubcli.main(["task", "create", "--owner", "ops", "--title", "Ship it", "--goal", "g1"]) == 0
    monkeypatch.delenv("HUB_BOT")
    assert hubcli.main(["task", "create", "--owner", "ops", "--title", "Ship it"]) == 0
    assert asked == ["goals"] and capsys.readouterr().err == ""

    # Goals that cannot be read now say nothing: the task was filed either way.
    def down(self, path):
        raise OSError("down")

    monkeypatch.setenv("HUB_BOT", "ops")
    monkeypatch.setattr(Client, "get", down)
    assert hubcli.main(["task", "create", "--owner", "ops", "--title", "Ship it"]) == 0
    assert capsys.readouterr().err == ""


def test_remotecli_hands_the_printed_answer_to_after(monkeypatch, capsys):
    import argparse

    from clients import remotecli

    seen = []
    monkeypatch.setattr(remotecli, "run", lambda args, who=None: {"task": {"id": "t1"}})
    args = argparse.Namespace(cmd="task", fn="task create", json=True)
    assert remotecli.main(args, after=seen.append) == 0
    assert seen == [{"task": {"id": "t1"}}]


def test_a_restricted_bots_goal_is_neither_inherited_nor_named_to_a_reader_who_may_not_read_it(api):
    # The inbox bot is Ana's alone (helpers/company.py): Cara may not Read it, so its goals are not hers to see.
    with api.app.state.store.transaction() as c:
        secret = G.create(c, "human:ana", "Close all NDAs by Q4", "bot:inbox")
        parent = H.task_create(
            c, "human:ana", "Plan the NDAs", "Work it.", "bot:ops", goal_id=secret["id"], private=False, lint=False
        )
        made = H.task_create(c, "human:ana", "Chase one NDA", "Work it.", "bot:ops", parent_id=parent["id"], lint=False)
        assert H.task(c, made["id"])["goal_id"] is None  # a company-visible sub-task does not copy it down
    for token, shown in (("ana-test", secret["id"]), ("cara-test", None)):
        read = get(api, f"tasks/{parent['id']}", token=token)
        assert read["task"]["goal_id"] == shown
        assert [e["new"] for e in read["events"] if e["field"] == "goal_id"] == ([shown] if shown else [])
        listed = get(api, f"tasks?ids={parent['id']}", token=token)["tasks"]
        assert [t["goal_id"] for t in listed] == [shown]


def test_a_member_chatting_with_the_assistant_never_reads_a_restricted_managers_goal_it_was_lent(api):
    from backend.tests.helpers.api import restrict
    from backend.tests.helpers.assistant import assistant_turn

    with api.app.state.store.transaction() as c:
        # The inbox bot is Ana's alone, and it lends Read to the Assistant, which reports to it.
        restrict(c, "inbox", people=["ana"], bots=["assistant"])
        c.execute("UPDATE bot_config SET reports_to='inbox' WHERE bot='assistant'")
        secret = G.create(c, "human:ana", "Close all NDAs by Q4", "bot:inbox")
        task = new_task(c, "human:cara", "Draft the intake form", assignee="human:cara")
    auth, cara = api.app.state.auth, Identity("human:cara", "human", "cara@acme.example")
    with api.app.state.store.read() as c:
        assert secret["id"] in L.ambient(c, "assistant", auth)  # the Assistant itself may read it
        assert secret["id"] not in L.ambient(c, "assistant", auth, reader=cara)
    # Cara's own Assistant turn reads as her: its standing context names none of it.
    _, attempt = assistant_turn(api, "cara-test")
    assert secret["id"] not in json.dumps(attempt["learned"]) and "NDAs" not in json.dumps(attempt["learned"])
    # Nor does a card's offer of goals to link: a bot's goals are offered only to a reader of them.
    with api.app.state.store.read_transaction() as c:
        lines = run_header.card(c, auth, cara, "bot:inbox", task["id"])
        assert lines and secret["id"] not in "\n".join(lines) and "NDAs" not in "\n".join(lines)
        assert secret["id"] in "\n".join(
            run_header.card(c, auth, Identity("bot:inbox", "bot"), "bot:inbox", task["id"])
        )


def test_standing_context_keeps_the_wont_line_a_goal_from_every_level_and_only_whole_rules(api, monkeypatch):
    wont = "We won't: " + "w" * 590
    strategy = "\n\n".join(
        ["Summary " + "s" * 3100, "Bets:\n" + "\n".join(f"{i}. bet " + "b" * 200 for i in range(5)), wont, "version 7"]
    )
    assert len(strategy) > 4700
    monkeypatch.setattr(S, "summary_text", lambda c: strategy)
    rules = [f"Rule {n}: " + "r" * 150 for n in range(10)]
    monkeypatch.setattr(run_header, "org_rules_ranked", lambda c, slug: rules)
    with api.app.state.store.transaction() as c:
        for n in range(5):
            G.create(c, "human:ana", f"Own goal {n} for the launch", "bot:ops")
        G.create(c, "human:ben", "Hire two engineers", "human:ben")
        G.create(c, "human:ana", "Grow revenue 30%", G.COMPANY)
        c.execute("UPDATE bot_config SET reports_to='human:ben' WHERE bot='ops'")
    text = ambient(api)
    assert len(text) <= L.AMBIENT_MAX
    assert (wont + "\n\nversion 7\n\nYour goals:\n") in text  # the won't-do line whole, the version after it
    lines = text.splitlines()
    for level in ("- Company: Grow revenue 30%", "- Ben's (your manager): Hire two engineers", "- Yours: Own goal 0"):
        assert any(line.startswith(level) for line in lines), level
    assert sum(line.startswith("- ") and "(id " in line for line in lines) <= L.AMBIENT_GOALS
    # The rules that fit are whole; the rest are counted, never cut mid-line.
    shown = [line for line in lines if line.startswith("- Rule ")]
    assert all(line == "- " + rules[i] for i, line in enumerate(shown))
    assert text.endswith(f"(+{len(rules) - len(shown)} more; tico rules list --mine)") or not shown


def test_a_managers_check_in_without_from_actor_does_not_override_the_owners_colour(company):
    with company.transaction() as c:
        goal = G.create(c, "human:ana", "Answer every lead in a day", "bot:ops")
        G.set_status(c, "bot:ops", goal["id"], "yellow", "Behind on two leads")
        # Ana is above ops, and says it is off track in her own name: said, colours nothing.
        G.checkin_add(c, "human:ana", goal["id"], "Looks bad from here.", "off_track")
        row = G.goal(c, goal["id"])
        assert (row["status"], row["status_source"]) == ("yellow", "person")
        # The owner's own word does.
        G.checkin_add(c, "bot:ops", goal["id"], "All caught up.", "on_track")
        row = G.goal(c, goal["id"])
    assert (row["status"], row["status_source"]) == ("green", "auto")


def test_a_company_goal_is_coloured_by_the_company_owners_check_in_only(company):
    with company.transaction() as c:
        goal = G.create(c, "human:ana", "Grow revenue 30%", G.COMPANY)
        G.checkin_add(c, "human:ben", goal["id"], "Slipping.", "off_track")
        assert G.goal(c, goal["id"])["status"] is None
        G.checkin_add(c, "human:ana", goal["id"], "On plan.", "on_track")
        assert G.goal(c, goal["id"])["status"] == "green"


def test_a_kpi_reading_never_rescores_a_linked_goal_and_the_fit_check_still_runs(api, monkeypatch):
    goal, kpi = goal_with_kpi(api)
    post(api, f"goals/{goal['id']}/checkins", {"body": "On plan.", "signal": "on_track"})
    assert get(api, f"goals/{goal['id']}")["goal"]["status"] == "green"
    with api.app.state.store.transaction() as c:  # the check-in is older than any it still colours by
        c.execute("UPDATE goal_checkins SET created_at=? WHERE goal_id=?", (H.shift(H.now(), days=-40), goal["id"]))
    watched = []
    monkeypatch.setattr(G, "_watch", lambda conn, **scope: watched.append(scope))
    log(api, kpi["id"], 52, period_end=H.now())
    post(api, f"kpis/{kpi['id']}", {"name": "Activation rate"})
    post(api, f"kpis/{kpi['id']}/archive", {})
    row = get(api, f"goals/{goal['id']}")["goal"]
    assert (row["status"], row["status_source"]) == ("green", "auto")
    assert watched == [{"kpi_id": kpi["id"]}]


def test_the_assistant_never_links_retargets_or_unlinks_a_kpi_and_growth_still_does(api):
    from backend.tests.helpers.assistant import asked, assistant_turn

    goal, kpi = goal_with_kpi(api)
    other = post(api, "kpis", {"name": "Signups", "owner": "me"})["kpi"]
    _, attempt = assistant_turn(api, "ana-test", "Link signups to my activation goal")
    token = attempt["token"]
    for path, body in (
        (f"goals/{goal['id']}/kpis", {"kpi_id": other["id"]}),
        (f"goals/{goal['id']}/kpis", {"name": "Churn"}),
        (f"goals/{goal['id']}/kpis/{kpi['id']}", {"kind": "maintain", "min": 1}),
        (f"goals/{goal['id']}/kpis/{kpi['id']}/unlink", {}),
        ("kpis", {"name": "Churn", "goal_id": goal["id"]}),
    ):
        refused = asked(api, path, body, token, "turn", expected=403)["error"]
        assert refused["code"] == "forbidden", path
    with api.app.state.store.read() as c:
        linked = [r[0] for r in c.execute("SELECT kpi_id FROM goal_kpis WHERE goal_id=?", (goal["id"],))]
        assert linked == [kpi["id"]] and not c.execute("SELECT 1 FROM kpis WHERE name='Churn'").fetchone()
    # Growth's own routes, the owner's: a KPI with no goal, a reading, a read; and a link made by the owner.
    made = post(api, "kpis", {"name": "Churn", "owner": "me"})["kpi"]
    log(api, made["id"], 3)
    assert get(api, f"kpis/{made['id']}")["kpi"]["id"] == made["id"]
    post(api, f"goals/{goal['id']}/kpis", {"kpi_id": other["id"]})


def test_the_goal_save_helper_replays_no_kpi_link_step():
    from clients.commands import goals as commands

    class Api:
        def post(self, *a, **k):
            raise AssertionError("sent")

    for path in ("/api/v2/goals/g1/kpis", "/api/v2/goals/g1/kpis/k1", "/api/v2/goals/g1/kpis/k1/unlink"):
        args = {"method": "POST", "path": path, "body": "{}", "on_behalf_of": "turn"}
        try:
            commands.goal_save(Api(), args)
        except ValueError as exc:
            assert "read-back save step" in str(exc)
        else:
            raise AssertionError(path)


def test_a_see_only_bots_goals_are_hidden_from_a_bot_listing_them_by_owner(api):
    from backend.tests.helpers.api import restrict, setup_attempt

    with api.app.state.store.transaction() as c:
        restrict(
            c, "inbox", see={"people": ["ana"], "bots": ["ops"]}, read={"people": ["ana"]}, write={"people": ["ana"]}
        )
        secret = G.create(c, "human:ana", "Close all NDAs by Q4", "bot:inbox")
    _, _, attempt = setup_attempt(api, "ops")
    listed = get(api, "goals?owner=inbox", token=attempt["token"])
    assert secret["id"] not in json.dumps(listed) and "NDAs" not in json.dumps(listed)
    assert [g["id"] for g in get(api, "goals?owner=inbox")["goals"]] == [secret["id"]]


def test_stageless_task_card_includes_fallback_org_rules_when_standing_omits_them(api):
    from backend import task_engine as E

    with api.app.state.store.transaction() as c:
        task = new_task(c, "human:ana", "Plain task without pipeline", assignee="bot:ops")
        E.move(c, task["id"], E.CLOSED, "human:ana", "No longer needed")
    with api.app.state.store.read() as c:
        who = Identity("bot:ops", "bot")
        with_rules = "\n".join(run_header.card(c, api.app.state.auth, who, "bot:ops", task["id"], rules=True))
        without_rules = "\n".join(run_header.card(c, api.app.state.auth, who, "bot:ops", task["id"], rules=False))
    assert "Rules you always follow:" in with_rules
    assert "Rules you always follow:" not in without_rules
