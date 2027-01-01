"""A company built from its onboarding brief (backend/setup_brief.py, backend/setup_brief_apply.py, docs/onboarding.md):
the brief is checked whole, kept for setup by the owner or from the file `cell add --brief` staged, and applied once
when setup completes and the General Manager exists: goals, plans, owners and their agents with their lines, people and
invites, drafts waiting for approval, rules, limits and tools. One refused item is skipped, never the setup."""

import copy
import json
import shutil
import threading
from pathlib import Path

import pytest

from backend import setup_brief, setup_brief_apply, start_jobs, usage, usage_limits
from backend.observability import Observability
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
    # A different one is refused, before the finish and after; the same one still answers.
    give(api, {**BRIEF, "goal": "Open a second shop"}, expected=409)
    finish(api)
    give(api, {**BRIEF, "goal": "Open a second shop"}, expected=409)
    assert give(api)["brief"]["given"]


def test_the_brief_cell_add_staged_is_kept_at_the_first_start_and_its_file_removed(environment, tmp_path):
    staged = tmp_path / setup_brief_apply.STAGED  # beside hub-0.db: the company's data folder
    staged.write_text(json.dumps(BRIEF))
    api = environment(cards=BASE)
    assert not staged.exists()
    assert api.get("/api/v2/setup", headers=signed_in()).json()["brief"] == {"given": True, "applied": False}
    with api.app.state.store.transaction() as c:
        held = setup_brief_apply.held(c)
        assert held["brief"] == setup_brief.validate(BRIEF) and held["given_by"] == H.TICO_ACTOR
        # A second file cannot replace the first plan.
        staged.write_text(json.dumps({**BRIEF, "goal": "Something else"}))
        assert setup_brief_apply.ingest(c, staged) is False
        assert setup_brief_apply.held(c)["brief"]["goal"] == BRIEF["goal"]
    assert not staged.exists()


def test_a_read_error_keeps_the_staged_plan_until_the_owner_retries_finish(environment, tmp_path, monkeypatch):
    staged = tmp_path / setup_brief_apply.STAGED
    staged.write_text(json.dumps(BRIEF))
    captured = []
    read = Path.read_bytes

    def unavailable(path):
        if path == staged:
            raise OSError("temporarily unavailable")
        return read(path)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_bytes", unavailable)
        patch.setattr(Observability, "capture", lambda self, source, *args, **kwargs: captured.append(source))
        api = with_manager(environment(seed={}, cards=BASE))
        assert staged.exists()
        assert "setup_brief" in captured
        assert api.get("/healthz").status_code == 200
        refused = api.post("/api/v2/setup/complete", json={"hand_off": True}, headers=signed_in())
        assert refused.status_code == 503, refused.text
        assert "could not read your saved team plan" in refused.text
        assert not api.get("/api/v2/setup", headers=signed_in()).json()["completed"]
        assert staged.exists()

    assert finish(api)["brief"] == {"given": True, "applied": True}
    assert "Wholesale" in bots(api)
    assert not staged.exists()


def test_a_rolled_back_import_keeps_the_staged_plan_for_the_next_start(environment, tmp_path):
    api = environment(cards=BASE)
    staged = tmp_path / setup_brief_apply.STAGED
    staged.write_text(json.dumps(BRIEF))
    store = api.app.state.store
    with pytest.raises(RuntimeError, match="rollback"):
        with store.transaction() as c:
            assert setup_brief_apply.ingest(c, staged)
            raise RuntimeError("rollback")
    assert staged.exists()
    with store.read() as c:
        assert not setup_brief_apply.held(c)
    with store.transaction() as c:
        assert setup_brief_apply.ingest(c, staged)
    assert not staged.exists()
    with store.read() as c:
        assert setup_brief_apply.held(c)["brief"] == setup_brief.validate(BRIEF)


def test_setup_uses_the_staged_brief_before_background_jobs_run(environment, tmp_path, monkeypatch):
    waiting, release = threading.Event(), threading.Event()

    def wait(_seconds):
        waiting.set()
        release.wait(timeout=30)

    monkeypatch.delenv("TICO_START_JOBS", raising=False)
    monkeypatch.setattr(start_jobs, "_wait_delay", wait)
    (tmp_path / setup_brief_apply.STAGED).write_text(json.dumps(BRIEF))
    try:
        api = with_manager(environment(seed={}, cards=BASE))
        assert waiting.wait(timeout=10)
        assert api.get("/api/v2/setup", headers=signed_in()).json()["brief"] == {"given": True, "applied": False}
        assert finish(api)["brief"] == {"given": True, "applied": True}
        assert "Wholesale" in bots(api)
    finally:
        release.set()


# --- applying it ----------------------------------------------------------------------------------------------------


def test_imported_roles_get_working_files_and_can_connect_ai_after_skip(environment):
    from backend import bot_settings, execution, providers

    api = with_manager(environment(seed={}, cards=BASE, enabled_providers=()))
    give(api)
    assert finish(api)["brief"]["applied"]
    made = bots(api)
    configs = []
    with api.app.state.store.read() as c:
        for name in ("Wholesale", "Café finder", "Quote drafter"):
            bot = made[name]["id"]
            saved = bot_settings.read(c, bot)
            assert not saved.get("template") and not saved.get("model")
            assigned = execution.assignment_name(saved, bot, saved["name"])
            assert assigned["template"] == "_base" and assigned["materialize"] is True
            assert assigned["description"] == made[name]["description"]
            assert not saved.get("template")
            configs.append(saved)
    added = api.put("/api/v2/providers", headers=signed_in(), json={"enabled": ["openai"], "expected_revision": 0})
    assert added.is_success
    with api.app.state.store.read() as c:
        for config in configs:
            assert providers.bot_choice(c, api.app.state.store.settings, config)[0] == "codex"
    # A custom bot created outside setup still waits for its own repository.
    assert execution.assignment_name({"name": "custom"}, "custom", "custom") == {"name": "custom"}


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


# --- Tico Cloud and the hand-off ------------------------------------------------------------------------------------


def on_cloud(api, sizes=True):
    """A Tico Cloud company, open; `sizes`: HQ has listed its machine sizes, so bots go on cloud machines."""
    from backend import cloud_access
    from backend.tests.helpers.cloud_access import signals

    store = api.app.state.store
    cloud_access.apply(store, cloud_access.parse(signals("open")))
    if sizes:
        list_sizes(api)
    return api


def list_sizes(api):
    from backend import cloud_machines as CM
    from backend.tests.helpers.cloud_machines import SIZES

    store = api.app.state.store
    with store.transaction() as c:
        c.execute(
            "INSERT INTO registry_metadata VALUES(?,?)",
            (CM.SIZES_KEY, json.dumps({"sizes": SIZES, "caps": {"machines": 10}, "at": H.now()})),
        )
        assert CM.offered(c, store.settings)


def save_a_key(api):
    key = {"kind": "anthropic_key", "secret": "sk-ant-api03-" + "a" * 24, "name": "Company key"}
    done = api.post("/api/v2/model-subscriptions", json=key, headers=signed_in())
    assert done.status_code == 200, done.text


def hand_offs(api):
    return rows(api, "SELECT 1 FROM messages WHERE body='Set up my company.'")


def applied(api):
    return api.get("/api/v2/setup", headers=signed_in()).json()["brief"]["applied"]


def test_a_tico_cloud_company_with_no_brief_finishes_as_before_and_gets_no_general_manager_without_a_computer(
    environment,
):
    """No brief: the finish is main's. The General Manager is turned on only once a computer enrolls
    (`ensure_general_manager`), never for a Tico Cloud company on its own."""
    api = on_cloud(environment(seed={}, cards=BASE))
    save_a_key(api)
    finish(api)
    assert len(hand_offs(api)) == 1  # said as before: no brief to build
    assert api.get("/api/v2/setup", headers=signed_in()).json()["brief"] == {"given": False, "applied": False}
    shutil.copytree(GM_TEMPLATE, Path(api.app.state.store.settings.catalog_dir) / "general-manager")
    with api.app.state.store.transaction() as c:
        assert api.app.state.onboarding.ensure_general_manager(c) is None
    assert not rows(api, "SELECT 1 FROM bots WHERE id='general-manager'")


def test_a_key_saved_after_the_finish_builds_the_brief_then_says_the_hand_off_once(environment):
    """Tico Cloud before any computer: no General Manager, so the owner takes its place. The hand-off is never held:
    the key that lets it run builds the brief first, then says it, once."""
    api = on_cloud(environment(seed={}, cards=BASE))
    give(api)
    record = finish(api)
    assert record["brief"] == {"given": True, "applied": False} and record["hand_off_owed"] is True
    assert not hand_offs(api)  # no plan or key yet: nothing could run it
    save_a_key(api)
    assert applied(api) is True and len(hand_offs(api)) == 1
    made = bots(api)
    assert "General Manager" not in made and not rows(api, "SELECT 1 FROM runners")
    assert made["Wholesale"]["reports_to"] == "human:morgan" and made["Inbox watcher"]["reports_to"] == "human:morgan"
    assert made["Café finder"]["reports_to"] == made["Wholesale"]["id"]
    plans = {
        r["target"]: r["title"]
        for r in rows(
            api, "SELECT l.target, f.title FROM page_links l JOIN bot_files f ON f.id=l.page_id WHERE l.role='plan'"
        )
    }
    assert plans["company:company"] == "Company plan"  # written by the first agent built
    assert rows(api, "SELECT 1 FROM setup_drafts")
    save_a_key(api)
    assert len(hand_offs(api)) == 1


def test_the_names_the_build_saves_are_kept_by_the_hand_off(environment):
    """The hand-off builds the brief, which names a company left blank, then stops owing itself: on the record as it is
    after the build, never one read before it."""
    from backend import onboarding as O

    api = on_cloud(environment(seed={}, cards=BASE))
    give(api)
    with api.app.state.store.transaction() as c:  # the names cleared again before the finish
        record = O.load(c)
        O.Onboarding._store(
            c, {**record, "names": {**record["names"], "company_name": "", "website": ""}}, "human:morgan"
        )
    assert not finish(api)["names"]["company_name"]
    save_a_key(api)
    record = api.get("/api/v2/setup", headers=signed_in()).json()
    assert record["names"]["company_name"] == "Harbor Bakery"
    assert record["names"]["website"] == "https://harbor-bakery.example"
    assert record["brief"]["applied"] is True and record["hand_off_owed"] is False
    assert len(hand_offs(api)) == 1


def test_a_build_that_fails_is_never_tried_again_and_the_hand_off_is_said(environment, monkeypatch):
    def broken(*_args, **_kwargs):
        raise RuntimeError("boom")

    api = on_cloud(environment(seed={}, cards=BASE))
    give(api)
    finish(api)
    monkeypatch.setattr(setup_brief_apply, "apply", broken)
    save_a_key(api)
    assert len(hand_offs(api)) == 1
    assert api.get("/api/v2/setup", headers=signed_in()).json()["brief"] == {"given": True, "applied": False}
    with api.app.state.store.transaction() as c:
        assert not setup_brief_apply.pending(c)
        assert setup_brief_apply.held(c)["failed_at"]
    monkeypatch.undo()
    shutil.copytree(GM_TEMPLATE, Path(api.app.state.store.settings.catalog_dir) / "general-manager")
    machine(api)  # a computer and the General Manager now: a start still doesn't build the old brief
    with api.app.state.store.transaction() as c:
        api.app.state.onboarding.complete_company(c)
        assert setup_brief_apply.apply(api.app.state.onboarding, c) is None
    assert applied(api) is False and "Wholesale" not in bots(api)


def test_a_finish_before_hq_lists_sizes_builds_the_brief_and_hands_off_when_it_does(environment):
    api = on_cloud(environment(seed={}, cards=BASE), sizes=False)
    save_a_key(api)
    give(api)
    finish(api)
    assert applied(api) is False and not hand_offs(api)  # the Assistant has nowhere to run yet
    list_sizes(api)
    with api.app.state.store.transaction() as c:
        api.app.state.onboarding.on_cloud_offered(c)
    assert applied(api) is True and len(hand_offs(api)) == 1
    assert "Wholesale" in bots(api)


def test_a_daily_ai_limit_on_an_owner_is_skipped_and_the_company_pool_is_unchanged(environment):
    brief = copy.deepcopy(BRIEF)
    brief["limits"][1]["owner"] = 0
    api = with_manager(environment(seed={}, cards=BASE))
    with api.app.state.store.read() as c:
        before = usage_limits.pool(c, usage_limits.COMPANY)
    give(api, brief)
    finish(api)
    with api.app.state.store.read() as c:
        assert usage_limits.pool(c, usage_limits.COMPANY) == before
        skipped = setup_brief_apply.held(c)["skipped"]
    assert skipped == [{"part": "limit ai_daily", "reason": "No per-owner AI pool in v1"}]
