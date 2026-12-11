"""A company built from its onboarding brief (backend/setup_brief.py, backend/setup_brief_apply.py, docs/onboarding.md):
the brief is checked whole, kept for setup by the owner or from the file `cell add --brief` staged, and applied once
when setup completes and the General Manager exists: goals, plans, owners and their agents with their lines, people and
invites, drafts waiting for approval, rules, limits and tools. One refused item is skipped, never the setup."""

import copy
import json
import shutil
from pathlib import Path

import pytest

from backend import setup_brief, setup_brief_apply, usage, usage_limits
from backend.store import H, Problem
from backend.tests.helpers.goal_manager import BASE
from backend.tests.helpers.onboarding import as_person, environment, machine, signed_in  # noqa: F401

BRIEF = json.loads((Path(__file__).parent / "fixtures" / "setup_brief.json").read_text())
GM_TEMPLATE = Path(__file__).resolve().parents[2] / "templates" / "catalog" / "general-manager"


def give(api, brief=BRIEF, headers=None, expected=200):
    done = api.post("/api/v2/setup/brief", json={"brief": brief}, headers=headers or signed_in())
    assert done.status_code == expected, done.text
    return done.json()


def finish(api):
    done = api.post("/api/v2/setup/complete", json={"hand_off": True}, headers=signed_in())
    assert done.status_code == 200, done.text
    return done.json()


def with_manager(api):
    """The shipped General Manager in the catalog and a computer: setup's finish then makes it (complete_company)."""
    shutil.copytree(GM_TEMPLATE, Path(api.app.state.store.settings.catalog_dir) / "general-manager")
    machine(api)
    return api


def rows(api, sql, args=()):
    with api.app.state.store.read() as c:
        return [dict(r) for r in c.execute(sql, args)]


def bots(api):
    """Custom agents by name: (id, reports_to, description, state)."""
    found = rows(
        api,
        "SELECT b.id, b.display_name, b.state, bc.reports_to, bc.description FROM bots b JOIN bot_config bc "
        "ON bc.bot=b.id",
    )
    return {r["display_name"]: r for r in found}


# --- the check ------------------------------------------------------------------------------------------------------


def test_the_example_brief_is_valid_and_strings_are_trimmed_and_capped():
    brief = copy.deepcopy(BRIEF)
    brief["goal"] = "  " + "g" * 200
    brief["people"][0]["email"] = "  "
    checked = setup_brief.validate(brief)
    assert checked["goal"] == "g" * 140
    assert checked["people"][0]["email"] is None
    assert checked["owners"][1]["who"] == "Luis" and checked["limits"][2]["owner"] == 0
    # A key left out is its empty value; the same brief is the same bytes.
    del brief["ai"], brief["rules"]
    again = setup_brief.validate(brief)
    assert again["ai"] is None and again["rules"] == []
    assert setup_brief.encode(setup_brief.parse(setup_brief.encode(again).encode())) == setup_brief.encode(again)


@pytest.mark.parametrize(
    "change, where",
    [
        (lambda b: b.update(extra=1), "extra"),
        (lambda b: b["owners"][0].update(secret="x"), "owners[0].secret"),
        (lambda b: b.update(version=2), "version"),
        (lambda b: b["owners"][0].update(bet=3), "owners[0].bet"),
        (lambda b: b["owners"][0].update(bet=True), "owners[0].bet"),
        (lambda b: b["owners"][1].update(who="Sam"), "owners[1].who"),
        (lambda b: b["limits"][0].update(approver="Sam"), "limits[0].approver"),
        (lambda b: b["limits"][2].update(owner=5), "limits[2].owner"),
        (lambda b: b["limits"][0].update(amount_usd=-1), "limits[0].amount_usd"),
        (lambda b: b["limits"][0].update(kind="refund"), "limits[0].kind"),
        (lambda b: b.update(tools=["x"] * 13), "tools"),
        (lambda b: b["plan"].update(bets=[]), "plan.bets"),
        (lambda b: b["people"].append(dict(b["people"][0])), "people[2].name"),
        (lambda b: b.update(ai="grok"), "ai"),
        (lambda b: b.update(version=1.0), "version"),
        (lambda b: b.update(company=[]), "company"),
        (lambda b: b.update(plan=""), "plan"),
        (lambda b: b["people"][0].update(name="you"), "people[0].name"),
        (lambda b: b["people"][0].update(name="agent"), "people[0].name"),
    ],
)
def test_a_brief_out_of_shape_is_refused_where_it_is_wrong(change, where):
    brief = copy.deepcopy(BRIEF)
    change(brief)
    with pytest.raises(setup_brief.BriefError) as refused:
        setup_brief.validate(brief)
    assert refused.value.where == where


# --- keeping it -----------------------------------------------------------------------------------------------------


def test_the_owner_gives_it_once_and_it_names_the_company_and_saves_the_tools(environment):
    api = environment(cards=BASE)
    record = give(api)
    assert record["brief"] == {"given": True, "applied": False}
    assert record["names"]["company_name"] == "Harbor Bakery"
    assert record["names"]["website"] == "https://harbor-bakery.example"
    assert [t["name"] for t in record["tools"]["named"]] == ["Gmail", "Square", "Instagram"]
    assert record["tools"]["answered"] == "done"
    # The same brief again changes nothing; a bot administrator may not give one; a broken one is a 422.
    stamp = rows(api, "SELECT value FROM registry_metadata WHERE key=?", (setup_brief_apply.KEY,))
    give(api)
    assert rows(api, "SELECT value FROM registry_metadata WHERE key=?", (setup_brief_apply.KEY,)) == stamp
    give(api, headers=as_person(api, "riley"), expected=403)
    give(api, {**BRIEF, "extra": 1}, expected=422)
    # Another replaces it until setup is complete, and is refused after; the same one still answers.
    give(api, {**BRIEF, "goal": "Open a second shop"})
    finish(api)
    give(api, BRIEF, expected=409)
    assert give(api, {**BRIEF, "goal": "Open a second shop"})["brief"]["given"]


def test_the_brief_cell_add_staged_is_kept_at_the_first_start_and_its_file_removed(environment, tmp_path):
    staged = tmp_path / setup_brief_apply.STAGED  # beside hub-0.db: the company's data folder
    staged.write_text(json.dumps(BRIEF))
    api = environment(cards=BASE)
    assert not staged.exists()
    assert api.get("/api/v2/setup", headers=signed_in()).json()["brief"] == {"given": True, "applied": False}
    with api.app.state.store.transaction() as c:
        held = setup_brief_apply.held(c)
        assert held["brief"] == setup_brief.validate(BRIEF) and held["given_by"] == H.TICO_ACTOR
        # A second file once one is kept is dropped unread.
        staged.write_text(json.dumps({**BRIEF, "goal": "Something else"}))
        assert setup_brief_apply.ingest(c, staged) is False
        assert not staged.exists() and setup_brief_apply.held(c)["brief"]["goal"] == BRIEF["goal"]


# --- applying it ----------------------------------------------------------------------------------------------------


def test_finishing_setup_builds_the_whole_tree_once(environment):
    api = with_manager(environment(seed={}, cards=BASE))
    give(api)
    record = finish(api)
    assert record["brief"] == {"given": True, "applied": True}
    made = bots(api)
    manager = made["General Manager"]["id"]
    wholesale, social = made["Wholesale"], made["Social"]
    # Agent owners report to the General Manager, described by their goal; their agents report to them; a person
    # owner's agents report to the General Manager. All active.
    assert wholesale["reports_to"] == manager and wholesale["description"] == "25 café accounts by May"
    assert social["reports_to"] == manager
    for name in ("Café finder", "Pitch writer", "Follow-up keeper"):
        assert made[name]["reports_to"] == wholesale["id"]
    assert made["Caption writer"]["reports_to"] == social["id"]
    assert made["Inbox watcher"]["reports_to"] == manager
    assert made["Quote drafter"]["description"] == "Drafts quotes from the price sheet"
    assert {made[n]["state"] for n in ("Wholesale", "Café finder", "Inbox watcher")} == {"active"}
    assert "Custom orders" not in made  # a person owns it
    # Priya joins the roster under the owner; Luis has no email: the owner gets "Invite Luis", and his work is theirs.
    priya = rows(api, "SELECT id FROM humans WHERE email='priya@harbor-bakery.example'")[0]["id"]
    assert [t["owner_id"] for t in rows(api, "SELECT owner_id FROM tasks WHERE title='Invite Luis'")] == [
        "human:morgan"
    ]
    # The goals: the company's, and each owner's under it.
    goals = {g["title"]: g for g in rows(api, "SELECT title, owner_id, parent_id, id FROM goals")}
    top = goals[BRIEF["goal"]]
    assert top["owner_id"] == "company" and top["parent_id"] is None
    assert goals["25 café accounts by May"] == {
        **goals["25 café accounts by May"],
        "owner_id": "bot:" + wholesale["id"],
        "parent_id": top["id"],
    }
    assert goals["Every order quoted within 2 hours"]["owner_id"] == "human:morgan"
    # The plans: the company's from its bets, and each owner's, linked as that node's plan.
    plans = {
        r["target"]: r["title"]
        for r in rows(
            api,
            "SELECT l.target, f.title FROM page_links l JOIN bot_files f ON f.id=l.page_id WHERE l.role='plan'",
        )
    }
    assert plans == {
        "company:company": "Company plan",
        "bot:" + wholesale["id"]: "Wholesale plan",
        "human:morgan": "Custom orders plan",
        "bot:" + social["id"]: "Social plan",
    }
    # Published as static pages are, with their own permissions: the Pages list shows them.
    listed = api.get("/api/v2/pages?kind=static", headers=signed_in())
    assert listed.status_code == 200, listed.text
    assert set(plans.values()) <= {p["title"] for p in listed.json()["pages"]}
    # Each draft is its owner's agent's work, waiting for its approver; nothing was sent.
    drafts = {
        r["title"]: r
        for r in rows(
            api,
            "SELECT t.title, t.owner_id, d.person_id, d.status FROM setup_drafts d JOIN tasks t ON t.id=d.task_id",
        )
    }
    assert drafts["Pitch: Blue Door Café"] == {
        "title": "Pitch: Blue Door Café",
        "owner_id": "bot:" + wholesale["id"],
        "person_id": "human:" + priya,
        "status": "waiting",
    }
    assert drafts["Quote: 3-tier lemon cake"]["owner_id"] == "bot:" + made["Inbox watcher"]["id"]
    assert drafts["Quote: 3-tier lemon cake"]["person_id"] == "human:morgan"
    assert drafts["Tomorrow's post"]["person_id"] == "human:morgan"
    # Rules and limits: three rules for every agent, the spend cap and the approval rule, and the daily AI pool.
    active = {
        r["text"]: r
        for r in rows(api, "SELECT text, if_broken, reviewer, exact_check, who FROM org_rules WHERE status='active'")
    }
    for text in BRIEF["rules"]:
        assert active[text]["if_broken"] == "warn"
    spend = active["Agents spend nothing without asking"]
    assert spend["if_broken"] == "escalate" and json.loads(spend["exact_check"])["max_usd"] == 0
    assert json.loads(spend["who"])["all_bots"] is True  # it names no owner: the whole company
    approve = active["Priya approves Wholesale"]
    assert approve["reviewer"] == priya
    assert set(json.loads(approve["who"])["bots"]) == {
        made[n]["id"] for n in ("Wholesale", "Café finder", "Pitch writer", "Follow-up keeper")
    }
    with api.app.state.store.read() as c:
        assert usage_limits.pool(c, usage_limits.COMPANY)["daily_usd"] == 3
        assert setup_brief_apply.held(c)["skipped"] == []
        description = c.execute("SELECT description FROM company_profile").fetchone()[0]
    assert description == BRIEF["company"]["about"]
    # The tools named in the brief get their Connect tasks at the finish.
    assert {t["title"] for t in rows(api, "SELECT title FROM tasks WHERE title LIKE 'Connect %'")} == {
        "Connect Gmail",
        "Connect Square",
        "Connect Instagram",
    }
    # Once only: the next start, enrollment or finish builds nothing more.
    counts = [
        len(rows(api, f"SELECT 1 FROM {t}")) for t in ("bots", "goals", "page_links", "setup_drafts", "org_rules")
    ]
    with api.app.state.store.transaction() as c:
        api.app.state.onboarding.complete_company(c)
        assert setup_brief_apply.apply(api.app.state.onboarding, c) is None
    assert [
        len(rows(api, f"SELECT 1 FROM {t}")) for t in ("bots", "goals", "page_links", "setup_drafts", "org_rules")
    ] == counts


def test_it_waits_for_the_general_manager_and_one_refused_item_is_skipped(environment, monkeypatch):
    api = environment(seed={}, cards=BASE)
    give(api)
    assert finish(api)["brief"] == {"given": True, "applied": False}  # no General Manager yet: it stays owed
    assert "Wholesale" not in bots(api)

    def refuse(*args, **kwargs):
        raise Problem("limit", "no pools today", 422)

    monkeypatch.setattr(usage, "save_pool", refuse)
    with_manager(api)  # the enrollment completes the company, the brief included
    assert api.get("/api/v2/setup", headers=signed_in()).json()["brief"]["applied"]
    with api.app.state.store.read() as c:
        skipped = setup_brief_apply.held(c)["skipped"]
    assert [s["part"] for s in skipped] == ["limit ai_daily"]
    assert "Wholesale" in bots(api) and rows(api, "SELECT 1 FROM org_rules WHERE text='Priya approves Wholesale'")


def test_an_owners_limits_hold_only_its_agents_and_a_second_plan_on_one_node_is_related(environment):
    """A spend limit naming an owner holds that owner's agents; an approval on an owner with no agents is skipped, never
    widened to every agent. Two owners that fall to the same person keep both plans: the second is related."""
    brief = copy.deepcopy(BRIEF)
    brief["owners"][2].update(who="Luis", agents=[])
    brief["limits"][0]["owner"] = 0
    brief["limits"].append({"text": "You approve Social", "kind": "approve", "approver": "you", "owner": 2})
    api = with_manager(environment(seed={}, cards=BASE))
    give(api, brief)
    finish(api)
    made = bots(api)
    with api.app.state.store.read() as c:
        skipped = setup_brief_apply.held(c)["skipped"]
    assert [s["part"] for s in skipped] == ["limit approve"]
    texts = {r["text"]: r for r in rows(api, "SELECT text, who FROM org_rules WHERE status='active'")}
    assert "You approve Social" not in texts
    assert set(json.loads(texts["Agents spend nothing without asking"]["who"])["bots"]) == {
        made[n]["id"] for n in ("Wholesale", "Café finder", "Pitch writer", "Follow-up keeper")
    }
    linked = rows(
        api,
        "SELECT l.role, f.title FROM page_links l JOIN bot_files f ON f.id=l.page_id WHERE l.target='human:morgan' "
        "AND l.role IN ('plan','related') ORDER BY f.title",
    )
    assert linked == [{"role": "plan", "title": "Custom orders plan"}, {"role": "related", "title": "Social plan"}]


def test_the_brief_body_is_capped_at_its_own_size(environment):
    api = environment(cards=BASE)
    big = {**BRIEF, "goal": "g" * (setup_brief.MAX_BYTES + 100)}
    done = api.post("/api/v2/setup/brief", json={"brief": big}, headers=signed_in())
    assert done.status_code == 413, done.text


def test_on_tico_cloud_the_hand_off_waits_for_the_brief_which_is_built_before_any_computer(environment):
    """Tico Cloud before a computer enrolls (the shared machine is made only once there is work): the finish puts the
    General Manager on a cloud machine and builds the brief, and only then says "Set up my company."; while the brief
    cannot be built yet, the hand-off waits for it."""
    from backend import cloud_access, cloud_machines as CM
    from backend.tests.helpers.cloud_access import signals
    from backend.tests.helpers.cloud_machines import SIZES

    api = environment(seed={}, cards=BASE)
    store = api.app.state.store
    cloud_access.apply(store, cloud_access.parse(signals("open")))
    with store.transaction() as c:
        c.execute(
            "INSERT INTO registry_metadata VALUES(?,?)",
            (CM.SIZES_KEY, json.dumps({"sizes": SIZES, "caps": {"machines": 10}, "at": H.now()})),
        )
        assert CM.offered(c, store.settings)
    key = {"kind": "anthropic_key", "secret": "sk-ant-api03-" + "a" * 24, "name": "Company key"}
    assert api.post("/api/v2/model-subscriptions", json=key, headers=signed_in()).status_code == 200
    give(api)

    def hand_offs():
        return rows(api, "SELECT 1 FROM messages WHERE body='Set up my company.'")

    # No General Manager in this catalog yet: the brief cannot be built, so the hand-off waits, owed.
    record = finish(api)
    assert record["brief"] == {"given": True, "applied": False} and record["hand_off_owed"] is True
    assert rows(api, "SELECT state FROM bots WHERE id='assistant'") == [{"state": "active"}]
    assert not hand_offs()
    # With it (the next start), still no computer: it goes on a cloud machine, the brief is built, then the hand-off.
    shutil.copytree(GM_TEMPLATE, Path(store.settings.catalog_dir) / "general-manager")
    with store.transaction() as c:
        api.app.state.onboarding.complete_company(c)
    assert not rows(api, "SELECT 1 FROM runners")
    assert rows(api, "SELECT state FROM bots WHERE id='general-manager'") == [{"state": "active"}]
    assert rows(api, "SELECT mode FROM cloud_machines WHERE bot='general-manager'") == [{"mode": "cloud"}]
    assert api.get("/api/v2/setup", headers=signed_in()).json()["brief"]["applied"] is True
    assert bots(api)["Wholesale"]["reports_to"] == "general-manager"
    assert len(hand_offs()) == 1
