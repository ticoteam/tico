"""First-run onboarding: pick templates, name things, and hand Agent Ops the setup backlog.

The catalog is written per test, so these assertions never depend on the cards a release
happens to ship. The company is Acme, its app is Atlas, its assistant Morgan.
"""

import json
from pathlib import Path

import pytest
import yaml

from backend import providers, routines
from backend.config import Settings
from backend.store import H
from backend import bot_settings as BS
from backend.tests.helpers.onboarding import (
    ASSISTANT_AGENT,
    ASSISTANT_CARD,
    AGENT_OPS_CARD,
    LIBRARIAN_CARD,
    SEED,
    SUPPORT_AGENT,
    SUPPORT_CARD,
    as_person,
    build_team,
    draft,
    environment,
    machine,
    signed_in,
)


def seats(api):
    with api.app.state.store.read() as c:
        return [
            dict(row) for row in c.execute("SELECT id,title,description,reports_to FROM seats WHERE closed_at IS NULL")
        ]


def test_a_helper_turned_on_in_setup_is_a_bot_under_the_owner_not_a_seat_nor_their_message_bot(environment):
    """A helper (`kind: helper`) is never on the chart: setup makes the bot, reporting to the owner, and lays out no
    seat. Setup names no message bot: a person's own inbox is their Assistant's work."""
    from backend import views

    inbox = {
        "template": "travel-helper",
        "slug": "inbox",
        "name": "Travel Helper",
        "required": False,
        "bootstrap": False,
        "kind": "helper",
        "summary": "Books one human's travel.",
        "owns": ["the morning brief"],
        "never": ["sends"],
        "reasoning_effort": "high",
        "recommend_when": [],
    }
    api = environment(
        cards=[
            (ASSISTANT_CARD, ASSISTANT_AGENT),
            (AGENT_OPS_CARD, ""),
            (SUPPORT_CARD, SUPPORT_AGENT),
            (inbox, "# {{bot_name}}\n\nYou book one human's travel.\n"),
        ]
    )
    machine(api)
    # The wizard sends a helper under the owner (docs/onboarding.md, Finish).
    draft(
        api,
        selected={
            "inbox": {"template": "travel-helper", "display_name": "Travel Helper", "reports_to": "human:morgan"},
            "support": {"template": "support-owner", "display_name": "Help"},
        },
    )
    done = api.post("/api/v2/setup/complete", json={}, headers=signed_in())
    assert done.status_code == 200, done.text
    assert {"agent-ops", "assistant", "inbox"} <= {row["slug"] for row in done.json()["bots"]}
    assert seats(api) == []
    with api.app.state.store.read() as c:
        assert (
            c.execute(
                "SELECT c.reports_to FROM bot_config c JOIN bots b ON b.id=c.bot WHERE b.slug='inbox'"
            ).fetchone()[0]
            == "human:morgan"
        )
        owner = next(p for p in views.roster(c)["people"] if p["id"] == "morgan")
    assert not owner.get("inbox_bot")


def test_direct_signup_with_nothing_picked_is_the_built_ins_and_an_empty_chart(environment):
    """bot-lifecycle-spec.md acceptance test 4: nothing picked still finishes setup, with only the built-in bots as bots
    and no seat; a seat added later starts Recruiting."""
    api = environment()
    machine(api)
    draft(api)
    done = api.post("/api/v2/setup/complete", json={}, headers=signed_in())
    assert done.status_code == 200, done.text
    assert done.json()["completed"]
    assert sorted(row["slug"] for row in done.json()["bots"]) == ["agent-ops", "assistant"]
    assert seats(api) == []
    assert _states(api)["agent-ops"] == _states(api)["assistant"] == "active"
    added = api.post("/api/v2/seats", json={"title": "Head of Support"}, headers=signed_in())
    assert added.status_code == 200 and added.json()["stage"] == "recruiting"


def test_completing_twice_duplicates_neither_a_bot_nor_a_task(environment):
    api = environment()
    # The owner's edits to the instructions are the duties and limits recruiting must see; the template's text is not.
    edited = "# Help\n\nYou answer Acme's support inbox.\n\nRefund up to $40 without asking.\nNever phone a customer.\n"
    draft(api, selected={"support": {"template": "support-owner", "display_name": "Help", "instructions": edited}})
    first = build_team(api)
    again = build_team(api)
    assert again["completed"] == first["completed"]
    assert [row["slug"] for row in again["bots"]] == [row["slug"] for row in first["bots"]]
    assert {row["slug"]: row["setup_task_id"] for row in again["bots"]} == {
        row["slug"]: row["setup_task_id"] for row in first["bots"]
    }
    tasks = api.get("/api/v2/tasks", params={"owner": "botops"}, headers=signed_in()).json()["tasks"]
    assert len(tasks) == 1


def _retire(api, template):
    """An upgrade whose catalog no longer has `template`."""
    import shutil

    shutil.rmtree(Path(api.app.state.onboarding.settings.catalog_dir) / template)


def _bot_row(api, slug):
    with api.app.state.store.read() as c:
        row = c.execute(
            "SELECT b.id, c.description, c.reports_to FROM bots b JOIN bot_config c ON c.bot=b.id WHERE b.slug=?",
            (slug,),
        ).fetchone()
        return dict(row) if row else None


def test_a_retry_after_a_role_is_retired_keeps_its_bot_and_queues_no_setup_for_it(environment):
    api = environment()
    draft(api, selected={"support": {"template": "support-owner", "display_name": "Help", "instructions": "# Help\n"}})
    build_team(api)
    support = _bot_row(api, "support")
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_config SET description='Answers the Acme inbox.' WHERE bot=?", (support["id"],))
        declared = BS.read(c, support["id"])
        declared.pop("setup_task_id", None)  # its setup task was settled; a retry must not file another
        BS.write(c, support["id"], declared)
    tasks = len(api.get("/api/v2/tasks", params={"owner": "botops"}, headers=signed_in()).json()["tasks"])
    _retire(api, "support-owner")
    build_team(api)
    assert _bot_row(api, "support")["description"] == "Answers the Acme inbox."
    with api.app.state.store.read() as c:
        kept = BS.read(c, support["id"])
    assert kept["template"] == "support-owner" and "setup_task_id" not in kept
    assert len(api.get("/api/v2/tasks", params={"owner": "botops"}, headers=signed_in()).json()["tasks"]) == tasks


def test_a_pick_reporting_to_a_retired_pick_is_made_without_that_line(environment):
    api = environment()
    picks = {
        "support": {"template": "support-owner", "display_name": "Help"},
        "sales": {"template": "inbound-sales-owner", "display_name": "Sales", "reports_to": "support"},
    }
    assert draft(api, selected=picks).status_code == 200
    _retire(api, "support-owner")
    build_team(api)
    assert _bot_row(api, "support") is None
    sales = _bot_row(api, "sales")
    assert sales is not None and sales["reports_to"] in (None, "", "human:morgan")
    from backend import onboarding

    with api.app.state.store.read() as c:
        assert onboarding.load(c)["selected"]["sales"].get("reports_to", "") != "support"


def test_a_new_company_starts_with_nothing_new_in_whats_new(environment):
    api = environment()

    def unread(headers):
        return api.get("/api/v2/changelog", headers=headers).json()["unread_count"]

    riley = as_person(api, "riley")
    for title, bullet in (("Search tasks", "Search your tasks."), ("Browse the team", "Browse the team.")):
        assert (
            api.post("/api/changelog", json={"title": title, "bullets": [bullet]}, headers=signed_in()).status_code
            == 200
        )
    assert unread(signed_in()) == 2 and unread(riley) == 2
    draft(api)
    assert api.post("/api/v2/setup/complete", json={}, headers=signed_in()).status_code == 200
    assert unread(signed_in()) == 0
    assert api.get("/api/v2/config", headers=signed_in()).json()["changelog"] == {"unread_count": 0}
    # Only the owner who set it up was caught up, and a later update is still news to them.
    assert unread(riley) == 2
    assert (
        api.post(
            "/api/changelog", json={"title": "Pipelines", "bullets": ["Pin a pipeline."]}, headers=signed_in()
        ).status_code
        == 200
    )
    assert unread(signed_in()) == 1
    # Completing again catches up nothing more.
    assert api.post("/api/v2/setup/complete", json={}, headers=signed_in()).status_code == 200
    assert unread(signed_in()) == 1


def test_only_the_owner_sets_the_company_up(environment):
    api = environment()
    riley = as_person(api, "riley")  # a bot administrator, not the owner
    assert api.get("/api/v2/setup", headers=riley).status_code == 200
    assert api.put("/api/v2/setup", json={"names": {}, "answers": {}, "selected": {}}, headers=riley).status_code == 403
    assert api.post("/api/v2/setup/complete", json={}, headers=riley).status_code == 403

    quinn = as_person(api, "quinn")  # neither the owner nor a bot administrator
    assert api.get("/api/v2/setup", headers=quinn).status_code == 403
    # The catalog itself is readable by anyone who is signed in; it names no company records.
    assert api.get("/api/v2/templates", headers=quinn).status_code == 200


def test_the_owner_saves_a_revisioned_choice_and_a_stale_editor_is_refused(environment):
    api = environment(seed={}, enabled_providers=())
    read = api.get("/api/v2/providers", headers=signed_in()).json()
    assert not read["configured"] and read["revision"] == 0
    # No model to sign in to before a provider is chosen: the config carries no runtime until then.
    assert api.get("/api/v2/config", headers=signed_in()).json()["default_runtime"] == ""
    saved = api.put(
        "/api/v2/providers", headers=signed_in(), json={"enabled": ["anthropic", "google"], "expected_revision": 0}
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["default"] == {"runtime": "claude", "model": "claude-opus-5-5"}
    assert saved.json()["revision"] == 1
    stale = api.put("/api/v2/providers", headers=signed_in(), json={"enabled": ["openai"], "expected_revision": 0})
    assert stale.status_code == 409
    config = api.get("/api/v2/config", headers=signed_in()).json()
    assert config["providers_configured"] is True and config["default_runtime"] == "claude"
    models = api.get("/api/v2/models", headers=signed_in()).json()
    assert models["enabled_providers"] == ["anthropic", "google"]
    assert models["default"]["model"] == "claude-opus-5-5"
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM events WHERE action='providers.updated'").fetchone()[0] == 1


def test_every_shipped_template_saves_as_the_wizard_sends_it(environment):
    """The wizard sends each picked bot's instructions back as the catalog rendered them (ui/app/welcome.ts). A shipped
    AGENTS.md longer than the setup save accepts stopped every owner on the team chart (Agent Ops, 24,048 characters,
    against 20,000). The limit is the API's own: the save itself, and the model "Add from catalog" posts."""
    from backend.models import BotDefinitionCreate

    api = environment(catalog_dir=Settings.catalog_dir)
    cards = api.get("/api/v2/templates", headers=signed_in()).json()["cards"]
    assert any(card["template"] == "agent-ops" for card in cards)
    saved = api.put(
        "/api/v2/setup",
        headers=signed_in(),
        json={
            "names": {"company_name": "Acme", "app_name": "Atlas", "assistant_name": "Morgan"},
            "answers": {},
            "selected": {
                card["slug"]: {
                    "template": card["template"],
                    "display_name": card["name"],
                    "instructions": card["instructions"],
                }
                for card in cards
            },
        },
    )
    assert saved.status_code == 200, saved.text[:500]
    assert len(saved.json()["selected"]) == len(cards)
    for card in cards:
        BotDefinitionCreate(display_name=card["name"], template=card["template"], instructions=card["instructions"])


def test_the_team_is_created_with_no_provider_and_no_computer_and_starts_once_they_exist(environment):
    api = environment(seed={}, enabled_providers=())
    draft(
        api,
        selected={"support-owner": {"template": "support-owner", "display_name": "Support Owner", "instructions": ""}},
    )
    done = build_team(api)
    assert {"agent-ops", "support-owner"} <= {row["slug"] for row in done["bots"]}
    with api.app.state.store.read() as c:
        config = BS.read(c, 'support-owner')
        assert not c.execute("SELECT 1 FROM assignments").fetchone()
    assert not {"model", "runtime"} & set(config)  # it follows the company default, once there is one
    assert _states(api)["agent-ops"] == "planned"  # nothing is placed or running yet
    machine(api)  # a computer appears: the bots are placed
    assert _states(api)["agent-ops"] == "active"
    with api.app.state.store.read() as c:
        assert c.execute("SELECT 1 FROM assignments WHERE bot='support-owner'").fetchone()
    api.put("/api/v2/providers", headers=signed_in(), json={"enabled": ["openai"], "expected_revision": 0})
    with api.app.state.store.read() as c:  # a provider is added: the bot resolves to it
        assert providers.bot_choice(c, api.app.state.store.settings, config)[0] == "codex"


def _states(api):
    with api.app.state.store.read() as c:
        return {row["slug"]: row["state"] for row in c.execute("SELECT slug,state FROM bots")}


def test_completing_onboarding_activates_the_bootstrap_bots_once_a_machine_hosts_them(environment):
    api = environment(seed={})
    machine(api)
    draft(
        api,
        selected={
            "support": {"template": "support-owner", "display_name": "Support", "instructions": ""},
            "assistant": {"template": "assistant", "display_name": "Morgan", "instructions": ""},
        },
    )
    build_team(api)
    states = _states(api)
    assert states["agent-ops"] == "active" and states["assistant"] == "active"
    assert states["support"] == "planned"  # activating what Agent Ops builds stays a person's call
    task = api.post(
        "/api/v2/tasks", json={"owner": "botops", "title": "Look at this", "body": "x"}, headers=signed_in()
    )
    assert task.status_code == 200, task.text


LIBRARIAN_MANIFEST = {
    "name": "librarian",
    "schedules": [
        {
            "id": "refresh-the-map",
            "title": "Refresh the map",
            "cron": "30 3 * * *",
            "timezone": "America/Los_Angeles",
            "template": "playbooks/refresh-the-map.md",
        }
    ],
}


def _routines(api):
    with api.app.state.store.read() as c:
        return [
            routines.row(c, r[0])
            for r in c.execute(
                "SELECT json_extract(flow, '$.source.id') FROM automations WHERE owner_id='bot:librarian' "
                "AND json_extract(flow, '$.source.kind')='routine'"
            )
        ]


def test_the_librarian_is_always_built_with_its_daily_routine_seeded_once(environment):
    api = environment(
        seed={}, cards=[(ASSISTANT_CARD, ASSISTANT_AGENT), (AGENT_OPS_CARD, ""), (LIBRARIAN_CARD, "# L\n")]
    )
    machine(api)
    folder = Path(api.app.state.store.settings.catalog_dir) / "librarian"
    (folder / "playbooks").mkdir()
    (folder / "employee.yaml").write_text(yaml.safe_dump(LIBRARIAN_MANIFEST))
    (folder / "playbooks/refresh-the-map.md").write_text("Refresh {{company_name}}'s map of the docs.\n")
    draft(api)
    record = api.post("/api/v2/setup/complete", json={}, headers=signed_in()).json()
    assert sorted(row["slug"] for row in record["bots"]) == ["agent-ops", "assistant", "librarian"]
    assert all(row["setup_task_id"] is None for row in record["bots"])  # the runner sets it up, not Agent Ops
    assert _states(api)["librarian"] == "active"
    (routine,) = _routines(api)
    assert routine["id"] == "librarian:refresh-the-map" and routine["cron"] == "30 3 * * *"
    assert routine["playbook"].strip() == "Refresh Acme's map of the docs."  # the company's words, filled in
    api.post("/api/v2/setup/complete", json={}, headers=signed_in())
    assert len(_routines(api)) == 1  # twice is still one
    with api.app.state.store.transaction() as c:  # a person deleted it
        routines.remove(c, "human:ana", "librarian:refresh-the-map")
    api.post("/api/v2/setup/complete", json={}, headers=signed_in())
    assert [r["deleted_at"] is not None for r in _routines(api)] == [True]  # and it stays deleted


def _agent_ops_goals(api):
    with api.app.state.store.read() as c:
        return [dict(row) for row in c.execute("SELECT * FROM goals WHERE owner_id='bot:botops'")]


def test_existing_builtin_goals_survive_upgrade(environment):
    api = environment()
    assert _agent_ops_goals(api) == []
    made = api.post("/api/v2/goals", json={"title": "Own goal", "owner": "botops"}, headers=signed_in())
    assert made.status_code == 200, made.text
    api.app.state.store.initialize(seed_market=False)
    assert [g["title"] for g in _agent_ops_goals(api)] == ["Own goal"]


@pytest.mark.parametrize("state,draining", [("paused", 1)])
def test_enrollment_places_paused_and_draining_bots_but_skips_archived(environment, state, draining):
    from backend import onboarding

    api = environment(
        seed={
            "ana": {"name": "Ana", "status": "active", "template": "assistant"},
            "sam": {"name": "Sam", "status": "archived", "template": "assistant"},
            "waiting": {"name": "Waiting", "status": state, "template": "assistant"},
        }
    )
    placement = api.app.state.execution.runner_enrolled.__self__
    with api.app.state.store.transaction() as c:
        c.execute("INSERT INTO bot_control(bot,draining) VALUES('waiting',?)", (draining,))
        if draining:
            H.event(c, "system:deploy", "bot.drain", "waiting", {"release": "test-release"})
        record = onboarding.load(c)
        record["completed"] = H.now()
        placement._store(c, record, placement.auth.owner_identity(c).actor)
    computer = machine(api)
    with api.app.state.store.transaction() as c:
        assert placement.assign_pending(c, computer["runner_id"]) == []
        rows = c.execute("SELECT bot,runner_id FROM assignments ORDER BY bot").fetchall()
        assert [(row["bot"], row["runner_id"]) for row in rows] == [
            ("ana", computer["runner_id"]),
            ("waiting", computer["runner_id"]),
        ]
        assert c.execute("SELECT state FROM bots WHERE slug='sam'").fetchone()[0] == "archived"
        assert c.execute("SELECT state FROM bots WHERE slug='waiting'").fetchone()[0] == state
        assert c.execute("SELECT draining FROM bot_control WHERE bot='waiting'").fetchone()[0] == draining


COUNSEL_CARD = {
    "template": "rules-owner",
    "slug": "rules-owner",
    "name": "Counsel",
    "required": True,
    "bootstrap": True,
    "kind": "helper",
    "summary": "Reads documents for Rules.",
    "owns": ["suggested rules"],
    "never": ["advises"],
    "reasoning_effort": "high",
    "recommend_when": ["never"],
    "private_tasks_default": True,
}


def test_a_companys_own_bot_named_counsel_is_never_taken_for_the_built_in_counsel(environment):
    # A legal team's own bot, still being set up: planned and on no computer, which is the state a built-in is adopted in.
    own = {"name": "counsel", "status": "planned", "display_name": "Legal Desk"}
    api = environment(
        seed={**SEED, "counsel": own},
        cards=[(ASSISTANT_CARD, ASSISTANT_AGENT), (AGENT_OPS_CARD, ""), (COUNSEL_CARD, "# Counsel\n")],
    )

    def theirs():
        with api.app.state.store.read() as c:
            return (
                dict(c.execute("SELECT * FROM bots WHERE slug='counsel'").fetchone()),
                dict(c.execute(BS.ROW_SQL + " WHERE bc.bot='counsel'").fetchone()),
                c.execute("SELECT COUNT(*) FROM assignments WHERE bot='counsel'").fetchone()[0],
            )

    before = theirs()
    machine(api)
    draft(api)
    assert api.post("/api/v2/setup/complete", json={}, headers=signed_in()).status_code == 200
    with api.app.state.store.transaction() as c:
        api.app.state.onboarding.ensure_counsel(c)
    assert theirs() == before
    assert _states(api)[H.RULES_OWNER] == "active"
    assert not api.app.state.auth.system_bot("counsel") and api.app.state.auth.system_bot(H.RULES_OWNER)
    # The built-in still works: a can-I question is its task, not theirs.
    asked = api.post("/api/v2/rules/ask", json={"question": "Can I text customers on Sunday?"}, headers=signed_in())
    assert asked.status_code == 200, asked.text
    task = api.get("/api/v2/tasks/" + asked.json()["task_id"], headers=signed_in()).json()
    assert (task.get("task") or task)["owner_id"] == "bot:" + H.RULES_OWNER


def test_a_restored_bot_keeps_the_model_its_config_names(environment):
    """A restore reads the bot's model from its config: bots has no model column (migration 0043), and a read of the
    dropped column gave the restore no model at all."""
    # Only the assistant is brought back this way (create_bot restores it; any other archived slug is a duplicate).
    api = environment(
        seed={
            "assistant": {
                "name": "Coo",
                "status": "archived",
                "template": "assistant",
                "model": "claude-opus-5-5",
                "runtime": "claude",
            }
        }
    )
    store = api.app.state.store
    with store.transaction() as c:
        who = api.app.state.auth.owner_identity(c)
        done = api.app.state.onboarding._turn_on(c, who, "assistant", "assistant", "Coo", "bot.turned_on")
    assert done["restored"] is True
    with store.read() as c:
        config = BS.read(c, "assistant")
    assert config["model"] == "claude-opus-5-5"


def test_the_assistant_turned_on_or_off_reaches_each_persons_live_stream(environment):
    """A page learns the Assistant went on or off from the stream, not by reading `GET /api/v2/assistant` again: the
    Assistant's state change is a `bots` event that names it, sent to the owner and to a teammate."""
    from backend import events as E
    from backend.auth import Identity

    api = environment(seed={**SEED, "assistant": {**SEED["assistant"], "template": "assistant"}})
    machine(api)
    store, auth = api.app.state.store, api.app.state.auth
    with store.read() as c:
        owner = auth.owner_identity(c)
        after = E.latest(c)
    riley = Identity("human:riley", "human", "riley@acme.example")

    def sent(who, since):
        with store.read() as c:
            events, cursor, _, _ = E.read(
                c, auth, who, since, topics=("bots",), task_views=lambda *a, **k: [], task_view=None
            )
        return [data for _, _, data in events if data["bot"] == "assistant"], cursor

    turned = api.post("/api/v2/assistant/turn-on", json={}, headers=signed_in())
    assert turned.status_code == 200 and turned.json()["state"] == "active", turned.text
    assert api.get("/api/v2/assistant", headers=signed_in()).json()["available"] is True
    assert sent(owner, after)[0] and sent(riley, after)[0]
    after = sent(owner, after)[1]
    revision = api.get("/api/v2/bots/assistant", headers=signed_in()).json()["revision"]
    off = api.post(  # built in, so paused rather than archived
        "/api/v2/bots/assistant/definition",
        json={"status": "paused", "expected_revision": revision},
        headers=signed_in(),
    )
    assert off.status_code == 200, off.text
    assert api.get("/api/v2/assistant", headers=signed_in()).json()["available"] is False
    assert sent(owner, after)[0] and sent(riley, after)[0]


def test_a_save_that_names_no_places_keeps_the_saved_ones_and_an_empty_list_clears_them(environment):
    api = environment()
    machine(api)
    assert draft(api, answers={"what_we_do": "Kits.", "regions": ["Worldwide", "Texas"]}).status_code == 200
    assert draft(api, answers={"what_we_do": "Kits and parts."}).status_code == 200
    assert api.get("/api/v2/setup", headers=signed_in()).json()["answers"]["regions"] == ["Worldwide", "Texas"]
    assert draft(api, answers={"what_we_do": "Kits.", "regions": []}).status_code == 200
    assert api.get("/api/v2/setup", headers=signed_in()).json()["answers"]["regions"] == []


def test_the_places_a_company_serves_are_trimmed_deduplicated_and_capped():
    from pydantic import ValidationError

    from backend import models as M

    assert M.OnboardingAnswers(regions=["  Texas ", "texas", "Worldwide\n"]).regions == ["Texas", "Worldwide"]
    assert M.OnboardingAnswers(regions=["Texas\nOhio"]).regions == ["Texas Ohio"]
    assert M.OnboardingAnswers().regions == []
    for bad in (["   "], ["x" * 61], [f"Place {i}" for i in range(13)]):
        with pytest.raises(ValidationError):
            M.OnboardingAnswers(regions=bad)
