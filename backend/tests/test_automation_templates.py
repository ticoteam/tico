"""The inbox templates (backend/automation_templates): each one is a flow the hub checks once its roles are filled; the fill
resolves roles on the org chart to the first bot that can take the work, takes out what the owner may not use, sets the
llm step's `as` by owner kind and gives a group Sort; a group with no lead to act as is refused (422) when nothing it
would do can run; a person cannot fill one for an inbox they cannot read; and a fill saves nothing."""

import json

from urllib.parse import urlencode

from backend import automation_actions as AA
from backend import automation_engine as E
from backend import automation_flow as F
from backend import automation_templates as T
from backend import bot_settings as BS
from backend.store import H
from backend.tests.automation_fakes import Services
from backend.tests.helpers.api import get, headers, post  # noqa: F401
from backend.tests.helpers.automation_cli import cli
from backend.tests.helpers.automation_templates import fill

# The catalog role each bot is made from (the fixture's bots; `ben` operates the product bots, `ana` the rest).
STAFF = {
    "assistant": "general-counsel",
    "cpo": "engineering-manager",
    "finance": "finance-owner",
    "product-design": "growth-manager",
    "ops": "success-manager",
    # Marketing and sales are one template now (the Growth Manager): product-design holds both roles, and
    # doc-updater takes a template only where a test gives it one.
    "doc-updater": None,
}


def set_templates(api, roles):
    """Give bots their catalog template (bot_settings), a None taking it away."""
    with api.app.state.store.transaction() as c:
        for bot, template in roles.items():
            BS.update(c, bot, {"template": template})


def listed(api, name):
    """A channel on the team's Slack list (Settings > Tools > Slack)."""
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO slack_channels(key,name,created_at,updated_at) VALUES(?,?,?,?)",
            ("#" + name, name, "2026-10-28T00:00:00Z", "2026-10-28T00:00:00Z"),
        )


def set_config(api, bot, key, value):
    """Set one key of a bot's declaration (bot_settings), e.g. its profile or harness."""
    with api.app.state.store.transaction() as c:
        BS.update(c, bot, {key: value})


def onboarding(api, bot):
    """A bot that is active on the chart but still onboarding (needs_setup): it learns and takes no task yet."""
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_config SET onboarding_state='needs_setup' WHERE bot=?", (bot,))


def by_id(items):
    return {item["id"]: item for item in items}


# The judge answers no to every question, so a message falls through the route to the draft turn.
NO = {qid: {"type": "noul", "noul": 0.0} for qid in ("only_founder", "meet", "bug", "money", "partner", "nothing")}
MAIL = {
    "message": {
        "source": "mail",
        "mailbox": "ana@acme.example",
        "id": "m9",
        "thread": "t9",
        "from": "sender@acme.example",
        "from_name": "Sender Example",
        "subject": "Board pack",
        "snippet": "Deck attached",
        "body": "Can you send the deck by Friday?",
    }
}
SLACK = {
    "message": {
        "source": "slack",
        "inbox": "slack:#general",
        "channel": "C1",
        "ts": "1.1",
        "thread_ts": "1.1",
        "from": "person:ben",
        "text": "Can you send the deck by Friday?",
    }
}


def run_to_turn(flow, payload):
    """Run a message flow with a per-message llm step until it waits for its turn."""
    services = Services(answers=NO)
    run = E.execute(flow, payload, services)
    assert run["status"] == "waiting", run
    return services.turns[-1]


def bot_flow(api, bot, inbox="ana@acme.example"):
    with api.app.state.store.read() as c:
        flow = T.fill(c, "founder", f"bot:{bot}", inbox, api.app.state.store.settings)
    F.check(flow)
    return flow


def llm_bot_flow(bot, inbox="ana@acme.example"):
    """A minimal per-message llm flow used to verify routine-turn privacy and title isolation."""
    flow = {
        "name": "Founder",
        "owner": f"bot:{bot}",
        "enabled": False,
        "trigger": {"type": "message", "inbox": inbox},
        "destinations": [
            {"id": "me", "name": "Me", "color": "amber", "then": [{"do": "leave_for_you", "args": {}}]},
            {"id": "archive", "name": "Archive", "color": "gray", "then": [{"do": "archive", "args": {}}]},
        ],
        "steps": [
            {
                "id": "draft",
                "type": "llm",
                "as": f"bot:{bot}",
                "out": "draft",
                "prompt": "Route this message." + T._message_part(inbox),
                "choose": {"to": ["me", "archive"], "default": "me", "mode": "draft"},
            }
        ],
    }
    F.check(flow)
    return flow


def assert_sweep_without_turn(flow):
    sweep_steps = flow["sweep"]["steps"]
    assert [s["type"] for s in sweep_steps] == ["find", "decide", "filter"]
    assert all(s["type"] not in ("gather", "bot_turn") for s in sweep_steps)
    assert all(s.get("do") != "notify_person" for s in sweep_steps)


def test_every_template_is_a_flow_the_hub_checks_and_creates_once_filled(api):
    set_templates(api, STAFF)
    for tid in T.ORDER:
        flow = fill(api, tid, "person:ana", "ana@acme.example")
        assert flow["enabled"] is False and flow["owner"] == "person:ana"
        assert flow["trigger"] == {"type": "message", "inbox": "ana@acme.example"}
        # Receipt steps are pure deterministic filters (zero LLM cost on arrival).
        assert all(step["type"] == "filter" for step in flow["steps"])
        F.check(flow)
        payload = {k: v for k, v in flow.items() if k != "actors"}
        created = post(api, "automations", {**payload, "name": f"Tpl {tid}"})
        assert created["id"]
        if tid == "blank":
            assert "sweep" not in flow
        else:
            assert flow["sweep"]["times"] == ["08:00", "11:30", "14:30", "17:00"]
            assert flow["sweep"]["weekend_times"] == ["10:00"]
            assert created["sweep"]["times"] == ["08:00", "11:30", "14:30", "17:00"]
            assert created["next_sweep"] is not None


def test_person_templates_fill_owner_timezone_and_disabled_vip_alert(api):
    set_templates(api, STAFF)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE humans SET time_zone='America/New_York' WHERE id='ana'")
    flow = fill(api, "founder", "person:ana", "ana@acme.example")
    assert flow["sweep"]["tz"] == "America/New_York"
    vip = by_id(flow["steps"])["vip_alerts"]
    assert vip["enabled"] is False
    notify_actions = [a for rule in vip["rules"] for a in rule.get("then") or [] if a["do"] == "notify_person"]
    assert len(notify_actions) == 1 and notify_actions[0]["args"]["push"] is True
    # Receipt run invokes zero judge calls and zero turns on ordinary mail.
    services = Services(answers={})
    run = E.execute(flow, MAIL, services)
    assert run["status"] == "ok"
    assert services.judged == [] and services.turns == []


def test_the_roles_resolve_on_the_org_chart(api):
    set_templates(api, STAFF)
    flow = fill(api, "founder", "person:ana", "ana@acme.example")
    dests = by_id(flow["destinations"])
    assert [a["args"]["owner"] for a in dests["legal"]["then"]] == ["bot:assistant"]
    assert [a["args"]["owner"] for a in dests["engineering"]["then"]] == ["bot:cpo"]
    assert [a["args"]["owner"] for a in dests["finance"]["then"]] == ["bot:finance"]
    sweep_steps = by_id(flow["sweep"]["steps"])
    assert [s["type"] for s in flow["sweep"]["steps"]] == ["find", "decide", "filter", "gather", "bot_turn", "action"]
    assert sweep_steps["sweep_brief"]["bot"] == "assistant:ana"
    assert "{{digest.items}}" in sweep_steps["sweep_brief"]["prompt"]
    assert sweep_steps["sweep_notify"]["do"] == "notify_person"
    assert sweep_steps["sweep_notify"]["args"]["text"] == "{{sweep_brief.text}}"


def test_a_wake_the_owner_may_not_make_becomes_a_task_for_that_bot(api):
    set_templates(api, STAFF)
    # Ana may not wake product-design (Ben's bot): the marketing destination opens a task for it instead.
    marketing = by_id(fill(api, "founder", "person:ana", "ana@acme.example")["destinations"])["marketing"]
    assert [a["do"] for a in marketing["then"]] == ["create_task"]
    assert marketing["then"][0]["args"]["owner"] == "bot:product-design"


def test_a_wake_the_owner_may_make_stays_a_wake_and_the_bot_turn_runs_as_that_bot(api):
    set_templates(api, STAFF)
    # product-design is its own owner here: it may tell itself, its sweep bot_turn runs as itself, and notify_person is stripped.
    with api.app.state.store.read() as c:
        flow = T.fill(c, "founder", "bot:product-design", "ben@acme.example", api.app.state.store.settings)
    F.check(flow)
    marketing = by_id(flow["destinations"])["marketing"]
    assert [a["do"] for a in marketing["then"]] == ["wake_bot"]
    assert marketing["then"][0]["args"]["bot"] == "bot:product-design"
    assert "vip_alerts" not in by_id(flow["steps"])
    sweep_steps = by_id(flow["sweep"]["steps"])
    assert sweep_steps["sweep_brief"]["bot"] == "bot:product-design"
    assert "sweep_notify" not in sweep_steps


def test_a_destination_with_no_bot_to_reach_is_dropped_with_what_points_at_it(api):
    set_templates(api, {**STAFF, "ops": None})  # no support lead on the chart
    flow = fill(api, "support", "person:ana", "ana@acme.example")
    assert [d["id"] for d in flow["destinations"]] == ["me", "engineering", "finance", "sales", "archive"]
    sweep_steps = by_id(flow["sweep"]["steps"])
    assert "customer" not in sweep_steps["sweep_decide"]["questions"]  # only the rule to Support asked it
    assert all(rule.get("to") != "support" for rule in sweep_steps["sweep_route"]["rules"])


def test_a_group_owner_in_slack_gets_deterministic_rules_without_mail_sweep_or_notify(api):
    set_templates(api, STAFF)
    gid = post(api, "groups", {"name": "Acme Desk", "add": {"people": ["ana"]}, "lead": "person:ana"})["id"]
    listed(api, "general")  # a group reads a Slack channel, not a mailbox
    flow = fill(api, "founder", f"group:{gid}", "slack:#general")
    F.check(flow)
    assert "sweep" not in flow
    assert [step["type"] for step in flow["steps"]] == ["filter"]
    assert all("as" not in step for step in flow["steps"])
    assert by_id(flow["destinations"])["engineering"]["then"][0]["args"]["owner"] == "bot:cpo"  # the task route
    with api.app.state.store.read() as c:
        assert AA.acts_as(c, {"flow": {"owner": f"group:{gid}"}}) == "human:ana"  # the lead is who they run as


def test_blank_is_a_pure_deterministic_filter_starter(api):
    flow = fill(api, "blank", "person:ana", "ana@acme.example")
    assert [d["id"] for d in flow["destinations"]] == ["me", "archive"]
    assert [step["type"] for step in flow["steps"]] == ["filter", "filter"]
    assert flow["steps"][0]["rules"] == []
    assert flow["steps"][1]["id"] == "vip_alerts" and flow["steps"][1]["enabled"] is False
    assert "sweep" not in flow


def test_a_person_cannot_fill_a_template_for_an_inbox_they_cannot_read(api):
    fill(api, "founder", "person:ana", "ben@acme.example", expected=403)  # Ana's automation on Ben's mail
    fill(api, "founder", "person:ben", "ana@acme.example", token="ben-test", expected=403)
    fill(api, "founder", "person:ana", "ana@acme.example", token="ben-test", expected=403)  # not Ana's to change


def test_the_answers_match_the_published_contract(api):
    from backend.tests.helpers.openapi_v2 import conforms

    set_templates(api, STAFF)
    document = api.get("/api/v2/openapi.json", headers=headers()).json()
    shape = {
        op["operationId"]: op["responses"]["200"]["content"]["application/json"]["schema"]
        for path in document["paths"].values()
        for op in path.values()
        if op.get("operationId") in ("listAutomationTemplates", "getAutomationTemplate")
    }
    assert conforms(get(api, "automations/templates"), shape["listAutomationTemplates"], document) is None
    before = get(api, "automations")["automations"]
    filled = fill(api, "founder", "person:ana", "ana@acme.example")
    assert conforms(filled, shape["getAutomationTemplate"], document) is None
    assert get(api, "automations")["automations"] == before, "a fill saves nothing"
    # The listing and an unknown template.
    listing = get(api, "automations/templates")["templates"]
    assert [t["id"] for t in listing] == ["founder", "support", "sales", "team-inbox", "blank"]
    assert all(t["destinations"] for t in listing)
    fill(api, "nope", "person:ana", "ana@acme.example", expected=404)
    # The CLI fills the same template as the API.
    assert [t["id"] for t in cli(api, "ana-test", "templates")["templates"]] == [
        "founder",
        "support",
        "sales",
        "team-inbox",
        "blank",
    ]
    via_cli = cli(api, "ana-test", "template", "founder", "--owner", "person:ana", "--inbox", "ana@acme.example")
    assert via_cli == filled


def test_an_active_bot_still_onboarding_is_passed_over_for_the_next_one(api):
    set_templates(api, {**STAFF, "doc-updater": "engineering-manager"})
    onboarding(api, "cpo")  # active on the chart, but it learns and takes no task yet
    flow = fill(api, "founder", "person:ana", "ana@acme.example")
    assert by_id(flow["destinations"])["engineering"]["then"][0]["args"]["owner"] == "bot:doc-updater"
    F.check(flow)


def test_a_bot_whose_profile_takes_no_tasks_is_passed_over_for_the_next_one(api):
    set_templates(api, {**STAFF, "doc-updater": "engineering-manager"})
    set_config(api, "cpo", "profile", "responder")  # answers in chat and takes no tasks
    flow = fill(api, "founder", "person:ana", "ana@acme.example")
    assert by_id(flow["destinations"])["engineering"]["then"][0]["args"]["owner"] == "bot:doc-updater"


def test_a_bot_on_a_synced_harness_is_passed_over_for_the_next_one(api):
    set_templates(api, {**STAFF, "doc-updater": "engineering-manager"})
    set_config(api, "cpo", "harness", "dots")  # works on another platform and only syncs its chat here
    flow = fill(api, "founder", "person:ana", "ana@acme.example")
    assert by_id(flow["destinations"])["engineering"]["then"][0]["args"]["owner"] == "bot:doc-updater"


def test_a_wake_that_becomes_a_task_goes_to_the_next_bot_that_takes_one(api):
    # Marketing's first candidate is onboarding, and Ana may tell neither of Ben's bots: the task goes to the second.
    set_templates(api, {**STAFF, "cpo": "growth-manager", "doc-updater": "engineering-manager"})
    onboarding(api, "cpo")
    marketing = by_id(fill(api, "founder", "person:ana", "ana@acme.example")["destinations"])["marketing"]
    assert [a["do"] for a in marketing["then"]] == ["create_task"]
    assert marketing["then"][0]["args"]["owner"] == "bot:product-design"


def test_a_wake_that_becomes_a_task_with_no_bot_left_drops_the_destination(api):
    set_config(api, "product-design", "profile", "responder")  # the only marketing bot takes no tasks
    flow = fill(api, "founder", "person:ana", "ana@acme.example")
    assert "marketing" not in by_id(flow["destinations"])
    sweep_steps = by_id(flow["sweep"]["steps"])
    assert "partner" not in sweep_steps["sweep_decide"]["questions"]  # only the rule to Marketing asked it
    assert all(rule.get("to") != "marketing" for rule in sweep_steps["sweep_route"]["rules"])
    F.check(flow)


def test_a_responder_owner_still_gets_a_wake_for_itself(api):
    set_templates(api, STAFF)
    set_config(api, "product-design", "profile", "responder")
    # A wake is a chat message, not a task: the bot may wake itself whatever its profile.
    with api.app.state.store.read() as c:
        flow = T.fill(c, "founder", "bot:product-design", "ben@acme.example", api.app.state.store.settings)
    marketing = by_id(flow["destinations"])["marketing"]
    assert [a["do"] for a in marketing["then"]] == ["wake_bot"]
    assert marketing["then"][0]["args"]["bot"] == "bot:product-design"


def test_an_onboarding_bot_owner_keeps_only_what_it_may_do(api):
    set_templates(api, STAFF)
    onboarding(api, "cpo")  # the owner files no task while it learns; its wakes stand
    with api.app.state.store.read() as c:
        flow = T.fill(c, "founder", "bot:cpo", "ben@acme.example", api.app.state.store.settings)
    F.check(flow)
    assert [d["id"] for d in flow["destinations"]] == ["me", "marketing", "archive"]


def test_a_group_with_no_lead_is_refused_with_a_422(api):
    set_templates(api, STAFF)
    gid = post(api, "groups", {"name": "Acme Support"})["id"]
    listed(api, "general")
    for tid in T.ORDER:  # nothing one of them does runs for a group with no lead
        fill(api, tid, f"group:{gid}", "slack:#general", expected=422)


def test_the_draft_turn_is_asked_about_the_mail_it_handles(api):
    turn = run_to_turn(llm_bot_flow("assistant"), MAIL)
    assert "Board pack" in turn["prompt"] and "Can you send the deck by Friday?" in turn["prompt"]


def test_the_draft_turn_is_asked_about_the_slack_text_it_handles(api):
    turn = run_to_turn(llm_bot_flow("assistant", "slack:#general"), SLACK)
    assert "Can you send the deck by Friday?" in turn["prompt"]


def test_the_turn_task_carries_the_mail_subject_and_body(api):
    flow = llm_bot_flow("assistant")
    prompt = run_to_turn(flow, MAIL)["prompt"]
    with api.app.state.store.transaction() as c:
        started = AA.start_turn(
            c, {"id": "auto_founder", "flow": flow}, "run_1", "draft", "bot:assistant", prompt, None
        )
        words = H.task_words(c, started["ref"])  # the turn's instructions: Tico's, to the bot in its run
    assert "Board pack" in words and "Can you send the deck by Friday?" in words


def test_a_mail_turn_is_titled_by_the_mail_only_on_a_private_task(api):
    """An inbox's turns all shared its name ("Ana's inbox"). A mail's turn is titled by its sender and subject where
    only the task's readers see the title (the assistant's tasks are private, as a general counsel's); a company-visible
    task keeps the automation's name, since its title is in every teammate's lists and the mail is not."""
    set_templates(api, STAFF)
    reply = {
        "message": {
            **MAIL["message"],
            "from_name": '"Winberg Law" <legal@winberg.example>',
            "subject": "RE: Fwd: Demand letter",
        }
    }
    for bot, private in (("assistant", True), ("cpo", False)):
        flow = llm_bot_flow(bot)
        turn = run_to_turn(flow, reply)
        assert turn["about"] == "Winberg Law: Demand letter"
        with api.app.state.store.transaction() as c:
            started = AA.start_turn(
                c,
                {"id": "auto_" + bot, "flow": flow},
                "run_" + bot,
                "draft",
                f"bot:{bot}",
                turn["prompt"],
                None,
                about=turn["about"],
            )
            task = H.task(c, started["ref"])
        assert bool(task["private"]) is private
        assert task["title"] == ("Winberg Law: Demand letter" if private else flow["name"])


def test_a_persons_message_routine_turn_stays_the_assistants_and_runs_as_a_personal_turn(api):
    """The one private task the shared Assistant may hold: a person's own message routine's turn (as before). Its run is
    claimed personal for that person, so it works in a throwaway copy with no git credentials."""
    from backend.tests.helpers.api import assign, claim, ready, runner

    set_templates(api, STAFF)
    flow = llm_bot_flow("assistant")
    prompt = run_to_turn(flow, MAIL)["prompt"]
    with api.app.state.store.transaction() as c:
        started = AA.start_turn(c, {"id": "auto_mine", "flow": flow}, "run_1", "draft", "bot:assistant", prompt, None)
        task = H.task(c, started["ref"])
    assert task["owner_id"] == "bot:assistant" and task["private"]
    machine = runner(api)
    with api.app.state.store.read() as c:
        held = c.execute(
            "SELECT generation FROM assignments WHERE bot=?", (H.resolve_bot(c, "assistant")["id"],)
        ).fetchone()
    assign(api, machine, "assistant", held["generation"] if held else 0)
    ready(api, machine, ["assistant"])
    attempt = claim(api, machine)
    assert attempt["task"]["id"] == task["id"] and attempt["personal"] is True


def test_an_assistant_run_reads_a_routine_turn_only_for_the_person_it_works_for(api):
    """One Assistant serves everyone: Ana's routine turn task is hers (its requester), and her routine's run reads it
    and no other private task, not even one shared with her; the Assistant's run for Ben, and its manager, read none of
    hers."""
    from backend.tests.helpers.api import assign, claim, ready, runner

    set_templates(api, STAFF)
    turns = {}
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_config SET reports_to='cpo' WHERE bot='assistant'")
    for person, inbox in (("ana", "ana@acme.example"), ("ben", "ben@acme.example")):
        flow = llm_bot_flow("assistant", inbox)
        prompt = run_to_turn(flow, MAIL)["prompt"]
        with api.app.state.store.transaction() as c:
            started = AA.start_turn(
                c, {"id": "auto_" + person, "flow": flow}, "run_" + person, "draft", "bot:assistant", prompt, None
            )
            turns[person] = H.task(c, started["ref"])
    assert turns["ana"]["requester_id"] == "human:ana" and turns["ben"]["requester_id"] == "human:ben"
    machine = runner(api)
    with api.app.state.store.read() as c:
        held = c.execute(
            "SELECT generation FROM assignments WHERE bot=?", (H.resolve_bot(c, "assistant")["id"],)
        ).fetchone()
        assert not H.task_private_readable(c, "bot:cpo", turns["ana"])  # the Assistant's manager
    with api.app.state.store.transaction() as c:  # shared with Ana, asked for by Cara
        shared = H.task_create(c, "human:cara", "Offer", "Ours.", "bot:ops", private=True, readers=["human:ana"])
    assign(api, machine, "assistant", held["generation"] if held else 0)
    ready(api, machine, ["assistant"])
    runs = {}
    for _ in turns:
        attempt = claim(api, machine)
        assert attempt and attempt["personal"] is True, attempt
        runs[next(p for p, t in turns.items() if t["id"] == attempt["task"]["id"])] = attempt["token"]
    for person, token in runs.items():
        other = "ben" if person == "ana" else "ana"
        assert api.get("/api/v2/tasks/" + turns[person]["id"], headers=headers(token)).status_code == 200
        assert api.get("/api/v2/tasks/" + turns[other]["id"], headers=headers(token)).status_code == 404
        listed = api.get("/api/v2/tasks", headers=headers(token)).text
        assert turns[other]["id"] not in listed
        # A routine turn reads its own task and no other private one: not even one shared with its person.
        assert api.get("/api/v2/tasks/" + shared["id"], headers=headers(token)).status_code == 404
        assert shared["id"] not in listed
    assert api.get("/api/v2/tasks/" + turns["ana"]["id"], headers=headers("ana-test")).status_code == 200


def test_a_routine_turn_reads_the_turn_it_was_woken_for_and_no_other_of_its_persons(api):
    """Two open turns of Ana's routine: an earlier one that named the Assistant as requester, and a new one hers. Each
    run reads the turn it was woken for and not the other, the new turn's claim does not name the earlier one, and once
    Ana may not sign in her turn's run reads nothing."""
    from backend.tests.helpers.api import assign, claim, ready, runner

    set_templates(api, STAFF)
    flow = llm_bot_flow("assistant")
    prompt = run_to_turn(flow, MAIL)["prompt"]
    with api.app.state.store.transaction() as c:
        earlier = H.task(
            c,
            AA.start_turn(c, {"id": "auto_old", "flow": flow}, "run_old", "draft", "bot:assistant", prompt, None)[
                "ref"
            ],
        )
        c.execute("UPDATE tasks SET requester_id='bot:assistant' WHERE id=?", (earlier["id"],))  # filed before #4851
        newer = H.task(
            c,
            AA.start_turn(c, {"id": "auto_new", "flow": flow}, "run_new", "draft", "bot:assistant", prompt, None)[
                "ref"
            ],
        )
        # The earlier turn's routine, as the run that filed it ran it (its wake names run_old): whose inbox that version
        # works on, Ana's (rooms._routine_person), though the routine works on Ben's now.
        moved = {**flow, "trigger": {**flow["trigger"], "inbox": "ben@acme.example"}}
        c.execute(
            "INSERT INTO automations(id,name,owner_id,trigger_type,enabled,flow,version,created_at,created_by_id,"
            "updated_at) VALUES('auto_old','Inbox','bot:assistant','message',1,?,2,?,'human:ana',?)",
            (json.dumps(moved), H.now(), H.now()),
        )
        c.execute(
            "INSERT INTO automation_versions(automation_id,n,actor,created_at,flow,status) "
            "VALUES('auto_old',1,'human:ana',?,?,'active'),('auto_old',2,'human:ana',?,?,'active')",
            (H.now(), json.dumps(flow), H.now(), json.dumps(moved)),
        )
        c.execute(
            "INSERT INTO automation_runs(id,automation_id,version,started_at,status) "
            "VALUES('run_old','auto_old',1,?,'running')",
            (H.now(),),
        )
        # A wake stored before this release listed the earlier turn to reconcile with, and a company task of a bot the
        # Assistant may not read the activity of.
        from backend.tests.helpers.api import restrict

        restrict(c, "finance", people=["ana"])
        hidden = H.task_create(c, "human:ana", "Close the books", "Company.", "bot:finance", private=False, lint=False)
        wake = c.execute(
            "SELECT m.id,m.refs FROM jobs j JOIN messages m ON m.id=j.message_id WHERE json_extract(m.refs,'$.task')=?",
            (newer["id"],),
        ).fetchone()
        refs = {
            **json.loads(wake["refs"]),
            "reconcile": {"with_actor": "bot:assistant", "active": [{"id": earlier["id"]}, {"id": hidden["id"]}]},
        }
        c.execute("UPDATE messages SET refs=? WHERE id=?", (json.dumps(refs), wake["id"]))
        stored = c.execute("SELECT refs FROM messages WHERE id=?", (wake["id"],)).fetchone()[0]
    machine = runner(api)
    with api.app.state.store.read() as c:
        held = c.execute(
            "SELECT generation FROM assignments WHERE bot=?", (H.resolve_bot(c, "assistant")["id"],)
        ).fetchone()
    assign(api, machine, "assistant", held["generation"] if held else 0)
    ready(api, machine, ["assistant"])
    runs, keys = {}, {}
    for n in range(2):
        attempt = claim(api, machine, key=f"claim-{n}")
        runs[attempt["task"]["id"]], keys[attempt["task"]["id"]] = attempt, f"claim-{n}"
    old, new = runs[earlier["id"]], runs[newer["id"]]
    # A receipt saved before the filter: every copy of the wake in it (message and history, refs and refs_json) names
    # both again; its replay names neither.
    with api.app.state.store.transaction() as c:
        saved = c.execute(
            "SELECT rowid,response FROM idempotency WHERE operation='/api/v2/jobs/claim' AND key=?",
            (keys[newer["id"]],),
        ).fetchone()
        receipt = json.loads(saved["response"])
        stale = {"with_actor": "bot:assistant", "active": [{"id": earlier["id"]}, {"id": hidden["id"]}]}
        for message in [receipt["attempt"]["message"], *receipt["attempt"].get("history", [])]:
            if message.get("id") == wake["id"]:
                message["refs"] = {**(message.get("refs") or {}), "reconcile": stale}
                message["refs_json"] = json.dumps(message["refs"])
        c.execute("UPDATE idempotency SET response=? WHERE rowid=?", (json.dumps(receipt), saved["rowid"]))
    replayed = claim(api, machine, key=keys[newer["id"]])
    with api.app.state.store.read() as c:  # the claim and its replay filter what they show, never the stored wake
        assert c.execute("SELECT refs FROM messages WHERE id=?", (wake["id"],)).fetchone()[0] == stored
    for shown in (new, replayed):
        for named in (earlier["id"], hidden["id"]):
            assert named not in json.dumps(shown), "the new turn's claim names a task it may not read"
    for run, own, other in ((old, earlier, newer), (new, newer, earlier)):
        assert api.get("/api/v2/tasks/" + own["id"], headers=headers(run["token"])).status_code == 200
        assert api.get("/api/v2/tasks/" + other["id"], headers=headers(run["token"])).status_code == 404
    # A duplicate it may not read is never named to it: not by a dry run, not by a create's refusal.
    with api.app.state.store.transaction() as c:
        twin = H.task_create(c, "human:ben", "Pay run", "Ben's.", "bot:ops", private=False, lint=False)["id"]
        c.execute(  # an earlier private one the Assistant asked for, filed before #4841
            "UPDATE tasks SET private=1, requester_id='bot:assistant' WHERE id=?", (twin,)
        )
    ask = {"owner": "ops", "title": "Pay run", "body": "Mine."}
    for path in ("tasks/dry-run", "tasks"):
        answer = api.post("/api/v2/" + path, json=ask, headers=headers(new["token"]))
        assert twin not in answer.text, (path, answer.text)
    with api.app.state.store.transaction() as c:
        doc = json.loads(c.execute("SELECT value FROM registry_metadata WHERE key='people'").fetchone()[0])
        for person in doc["people"]:
            if person.get("id") == "ana":
                person["sign_in"] = False
        c.execute("UPDATE registry_metadata SET value=? WHERE key='people'", (json.dumps(doc),))
    for run, own in ((new, newer), (old, earlier)):  # the earlier turn too: its routine works on Ana's inbox
        refusal = get(api, "tasks/" + own["id"], run["token"], expected=403)
        assert refusal["error"]["code"] == "identity"


def test_an_earlier_routine_turn_whose_routine_run_cannot_be_found_reads_nothing(api):
    """An earlier turn named the Assistant as requester; with no run of its routine to say whose inbox it worked on, its
    person is unknown, so its run reads nothing and is never handed out."""
    from backend import rooms
    from backend.tests.helpers.api import assign, claim, ready, runner

    set_templates(api, STAFF)
    flow = llm_bot_flow("assistant")
    prompt = run_to_turn(flow, MAIL)["prompt"]
    with api.app.state.store.transaction() as c:
        turn = AA.start_turn(c, {"id": "auto_lost", "flow": flow}, "run_lost", "draft", "bot:assistant", prompt, None)
        c.execute("UPDATE tasks SET requester_id='bot:assistant' WHERE id=?", (turn["ref"],))
        assert rooms._routine_person(c, H.task(c, turn["ref"])) == ""
    machine = runner(api)
    with api.app.state.store.read() as c:
        held = c.execute(
            "SELECT generation FROM assignments WHERE bot=?", (H.resolve_bot(c, "assistant")["id"],)
        ).fetchone()
    assign(api, machine, "assistant", held["generation"] if held else 0)
    ready(api, machine, ["assistant"])
    assert claim(api, machine) is None


def test_a_routine_turns_person_comes_from_the_version_its_run_ran_never_the_routine_now(api):
    from backend import rooms

    now = H.now()
    with api.app.state.store.transaction() as c:
        task = H.task_create(c, "human:ana", "Turn", "x", "bot:ops", private=False, lint=False)
        c.execute(
            "INSERT INTO automations(id,name,owner_id,trigger_type,enabled,flow,version,created_at,created_by_id,"
            "updated_at) VALUES('auto_pin','Inbox','person:cara','message',1,'{}',2,?,'human:cara',?)",
            (now, now),
        )
        c.execute(
            "INSERT INTO automation_versions(automation_id,n,actor,created_at,flow,status) "
            "VALUES('auto_pin',1,'human:ana',?,?,'active')",
            (now, json.dumps({"owner": "person:ana", "trigger": {"type": "message"}})),
        )
        c.execute(
            "INSERT INTO automation_runs(id,automation_id,version,started_at,status) VALUES('run_pin','auto_pin',1,?,'running')",
            (now,),
        )
        c.execute(
            "INSERT INTO messages(id,conversation_id,sender_id,kind,body,refs,created_at) VALUES(?,?,?,?,?,?,?)",
            (
                H.new_id(),
                task["conversation_id"],
                H.TICO_ACTOR,
                "notice",
                "Run",
                json.dumps({"automation_run": "run_pin"}),
                now,
            ),
        )
        assert rooms._routine_person(c, H.task(c, task["id"])) == "human:ana"


def test_a_mail_turn_title_names_the_sender_when_the_subject_is_empty():
    about = E._turn_about({"message": {"source": "mail", "from": "jo@acme.example", "from_name": "", "subject": "Re:"}})
    assert about == "jo@acme.example"
    assert E._turn_about({"message": {"source": "slack", "text": "hi"}}) is None
    long = E._turn_about({"message": {"source": "mail", "from_name": "Jo", "subject": "x" * 300}})
    assert len(long) == E.ABOUT_CHARS and long.endswith("…")


def test_a_bot_that_can_run_its_own_turn_keeps_the_sweep_bot_turn(api):
    set_templates(api, STAFF)
    flow = bot_flow(api, "assistant")
    brief = by_id(flow["sweep"]["steps"])["sweep_brief"]
    assert brief["type"] == "bot_turn" and brief["bot"] == "bot:assistant"
    assert "{{digest.items}}" in brief["prompt"]


def test_an_onboarding_bot_owner_drops_sweep_turn_and_gather(api):
    set_templates(api, STAFF)
    onboarding(api, "cpo")  # start_turn's task would be refused: onboarding
    assert_sweep_without_turn(bot_flow(api, "cpo"))


def test_a_responder_bot_owner_drops_sweep_turn_and_gather(api):
    set_templates(api, STAFF)
    set_config(api, "product-design", "profile", "responder")  # its profile takes no task, a routine's included
    assert_sweep_without_turn(bot_flow(api, "product-design", "ben@acme.example"))


def test_a_bot_owner_on_a_synced_harness_drops_sweep_turn_and_gather(api):
    set_templates(api, STAFF)
    set_config(api, "finance", "harness", "dots")  # works on another platform: no task reaches it
    assert_sweep_without_turn(bot_flow(api, "finance"))


def slack_bot_flow(api, bot):
    listed(api, "general")
    with api.app.state.store.read() as c:
        flow = T.fill(c, "founder", f"bot:{bot}", "slack:#general", api.app.state.store.settings)
    F.check(flow)
    return flow


def draft_actions(flow):
    """The draft and send actions the flow's filter rules (receipt and sweep) hold."""
    all_steps = [*flow["steps"], *((flow.get("sweep") or {}).get("steps") or [])]
    return [
        a["do"]
        for step in all_steps
        if step["type"] == "filter"
        for rule in step.get("rules") or []
        for a in rule.get("then") or []
        if a["do"] in T.DRAFTS
    ]


def test_a_task_hand_off_carries_the_mail_message_as_placeholders(api):
    set_templates(api, STAFF)
    flow = fill(api, "founder", "person:ana", "ana@acme.example")
    legal = by_id(flow["destinations"])["legal"]["then"][0]["args"]
    assert "{{message.body}}" in legal["body"]  # the task's body names the message it hands on
    assert "{{message.subject}}" in legal["body"] and "{{message.from}}" in legal["body"]
    for dest in ("engineering", "finance", "marketing"):  # marketing's wake, or its task when ana may not tell it
        assert "{{message.body}}" in json.dumps(by_id(flow["destinations"])[dest]["then"])


def test_a_task_hand_off_carries_the_slack_text_as_placeholders(api):
    set_templates(api, STAFF)
    listed(api, "general")
    flow = fill(api, "founder", "person:ana", "slack:#general")
    body = by_id(flow["destinations"])["legal"]["then"][0]["args"]["body"]
    assert "{{message.text}}" in body and "{{message.from}}" in body and "{{message.body}}" not in body


def test_a_slack_inbox_omits_mail_sweep_for_bots_groups_and_people(api):
    set_templates(api, STAFF)
    listed(api, "general")
    set_config(api, "assistant", "profile", "reviewer")
    for owner in ("bot:assistant", "person:ana"):
        with api.app.state.store.read() as c:
            flow = T.fill(c, "founder", owner, "slack:#general", api.app.state.store.settings)
        F.check(flow)
        assert "sweep" not in flow
        assert draft_actions(flow) == []


def test_a_reviewer_owner_keeps_its_mail_draft_since_no_task_is_filed(api):
    set_templates(api, STAFF)
    set_config(api, "assistant", "profile", "reviewer")
    flow = bot_flow(api, "assistant")
    assert "draft_reply" in draft_actions(flow)
    assert by_id(flow["sweep"]["steps"])["sweep_brief"]["bot"] == "bot:assistant"


def test_a_group_whose_bot_lead_cannot_file_a_draft_has_no_drafts_or_mail_sweep(api):
    set_templates(api, STAFF)
    # Built-in bots and helpers (the Assistant, the Finance Owner) stay outside groups: the Success Manager leads.
    set_config(api, "ops", "profile", "reviewer")
    gid = post(api, "groups", {"name": "Support Desk", "add": {"bots": ["ops"]}, "lead": "bot:ops"})["id"]
    listed(api, "general")
    flow = fill(api, "founder", f"group:{gid}", "slack:#general")
    F.check(flow)
    assert draft_actions(flow) == []
    assert "sweep" not in flow


def test_a_role_two_templates_hold_is_filled_from_the_first_template_first():
    """A role's bots come from its templates in ROLES' order: the second template's bots only after the first's."""
    for role, old, new in (
        ("legal_lead", "general-counsel", "legal-owner"),
        ("support_lead", "success-manager", "support-owner"),
        ("sales_lead", "growth-manager", "inbound-sales-owner"),
    ):
        assert T._candidates({new: ["new-bot"]}, role) == ["new-bot"], role
        assert T._candidates({new: ["new-bot"], old: ["old-bot"]}, role) == ["old-bot", "new-bot"], role


def test_sales_and_support_templates_fall_back_to_inbound_sales_owner_when_no_growth_manager_exists(api):
    """When no growth-manager is on the chart, sales_lead resolves to an active inbound-sales-owner in both sales and
    support templates."""
    set_templates(api, {**STAFF, "product-design": None, "doc-updater": "inbound-sales-owner"})
    sales_flow = fill(api, "sales", "person:ana", "ana@acme.example")
    F.check(sales_flow)
    assert by_id(sales_flow["destinations"])["sales"]["then"][0]["args"]["owner"] == "bot:doc-updater"
    support_flow = fill(api, "support", "person:ana", "ana@acme.example")
    F.check(support_flow)
    support_sales = by_id(support_flow["destinations"])["sales"]["then"][0]
    assert support_sales["args"].get("bot", support_sales["args"].get("owner")) == "bot:doc-updater"


def test_team_inbox_template_validates_and_routes_to_owning_team_bots(api):
    """The team-inbox template loads, fills roles across support/sales/legal/finance/engineering, validates cleanly,
    and runs deterministic filter rules for promotions/receipts/auto-replies before its decide step."""
    set_templates(api, STAFF)
    tpl = T.load("team-inbox")
    assert tpl is not None and tpl["id"] == "team-inbox"
    flow = fill(api, "team-inbox", "person:ana", "ana@acme.example")
    F.check(flow)
    dests = by_id(flow["destinations"])
    assert [d["id"] for d in flow["destinations"]] == [
        "me",
        "support",
        "sales",
        "legal",
        "finance",
        "engineering",
        "archive",
    ]
    assert dests["support"]["then"][0]["args"]["owner"] == "bot:ops"
    assert dests["sales"]["then"][0]["args"]["owner"] == "bot:product-design"
    assert dests["legal"]["then"][0]["args"]["owner"] == "bot:assistant"
    assert dests["finance"]["then"][0]["args"]["owner"] == "bot:finance"
    assert dests["engineering"]["then"][0]["args"]["owner"] == "bot:cpo"
    assert [step["type"] for step in flow["steps"]] == ["filter"]
    assert [step["type"] for step in flow["sweep"]["steps"]] == ["find", "decide", "filter", "gather", "bot_turn"]
    assert "work-a-team-inbox" in by_id(flow["sweep"]["steps"])["sweep_brief"]["prompt"]
    # Deterministic filter archives receipts without invoking decide.
    services = Services(answers={})
    receipt = {
        "message": {
            **MAIL["message"],
            "subject": "Payment received for invoice #42",
            "snippet": "Thanks for your order.",
        }
    }
    run = E.execute(flow, receipt, services)
    assert run["status"] == "ok"
    assert services.judged == []
    assert [do for do, _ in services.acted] == ["archive"]


def test_team_inbox_template_bot_owner_fill_sets_bot_as_self_dest_and_sweep_fallback(api):
    """When a team bot owns team-inbox, the sweep bot_turn runs as that bot, its own role destination still routes to
    itself, and a bot that cannot run its own turn (responder) drops gather/bot_turn while keeping sweep find->decide->filter."""
    set_templates(api, STAFF)
    with api.app.state.store.read() as c:
        flow = T.fill(c, "team-inbox", "bot:ops", "ana@acme.example", api.app.state.store.settings)
    F.check(flow)
    assert by_id(flow["sweep"]["steps"])["sweep_brief"]["bot"] == "bot:ops"
    assert by_id(flow["destinations"])["support"]["then"][0]["args"]["owner"] == "bot:ops"

    set_config(api, "ops", "profile", "responder")
    with api.app.state.store.read() as c:
        fallback = T.fill(c, "team-inbox", "bot:ops", "ana@acme.example", api.app.state.store.settings)
    F.check(fallback)
    assert_sweep_without_turn(fallback)


def test_non_archive_routing_rules_label_tico_routed_and_sweep_excludes_it(api):
    """Every non-archiving terminal rule (receipt or sweep) labels Tico/Routed, and sweep_find excludes both
    Tico/Briefed and Tico/Routed so already-routed mail is never re-picked up on a later sweep."""
    set_templates(api, STAFF)
    for tid in ("founder", "sales", "support", "team-inbox"):
        flow = fill(api, tid, "person:ana", "ana@acme.example")
        sweep_steps = by_id(flow["sweep"]["steps"])
        query = sweep_steps["sweep_find"]["query"]
        assert "-label:Tico/Briefed" in query and "-label:Tico/Routed" in query, (tid, query)
        assert "newer_than:45d" in query and "-from:me" in query, (tid, query)
        for step in [*flow["steps"], sweep_steps["sweep_route"]]:
            if step["type"] != "filter":
                continue
            for rule in step.get("rules") or []:
                if rule.get("next") != "end" or rule.get("to") == "archive":
                    continue
                labels = [a["args"]["name"] for a in rule.get("then") or [] if a["do"] == "label"]
                assert "Tico/Routed" in labels, (tid, step["id"], rule)
