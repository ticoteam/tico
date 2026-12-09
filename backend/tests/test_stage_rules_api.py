"""Stage rules over HTTP (Stage rules spec, step 1, part 3; acceptance 8 and 9): the rules that apply to a stage,
grouped; who adds, edits and retires them; a bot only suggests and a person accepts or skips; the Rules page's groups
with a count each, Built in read-only.

The org (backend/tests/helpers/org_rules.py): Ana owns the company, Ben and Cara are plain members, Ops is a bot.
Engineering is managed by Ben."""

from backend.tests.helpers import engine as X
from backend.tests.helpers.api import as_member, get, post
from backend import stage_rules as SR
from backend.stage_rules import NEEDS_TIMER, STUCK_CHECK
from backend.stage_rules_api import ON_A_STAGE
from backend.tests.helpers.org_rules import org
from backend.tests.helpers.org_rules import builtin_off

BUILD, FIX = "eng-build", "eng-fixes-1"


def engineering(api):
    org(api)
    as_member(api, "ben@acme.example")
    with api.app.state.store.transaction() as c:
        X.pipeline(c, "eng", "Engineering", stages=({"name": "Build"}, {"name": "Fixes 1"}), manager="human:ben")
        X.pipeline(c, "prod", "Product", stages=({"name": "Spec"},))


def add(api, body, token="ana-test", expected=200):
    return post(api, "stage-rules", body, token=token, expected=expected)


def from_before(api, body, by="human:ana"):
    """A rule on a whole pipeline or the company, as one made before a new rule had to name its stages."""
    fields = {k: v for k, v in body.items() if k != "pipeline"}
    with api.app.state.store.transaction() as c:
        made = SR.add(c, by, {**fields, "pipeline_id": body.get("pipeline", "")})
    return get(api, f"stage-rules/{made['id']}")


OWNER_ON_TEAM = {
    "name": "Owner on the team",
    "pipeline": "eng",
    "stages": [BUILD],
    "event": "owner_changes",
    "cond": {"owner_not_on_team": "engineering"},
    "then": "block",
    "reason": "The owner is not on the Engineering team.",
}


# A company-wide Block on a bot's snooze, on a fixed condition.
LONG_SNOOZES = {
    "name": "No long snoozes",
    "event": "bot_snoozes",
    "cond": {"snooze_hours_over": 48},
    "then": "block",
    "reason": "Two days at most.",
}
# A timer When: Tell and Move back need one in step 1 (stage_rules.NEEDS_TIMER).
QUIET = {"event": "timer", "timer": {"kind": "quiet", "hours": 6}}


def test_the_stage_panel_lists_every_rule_that_applies_grouped_most_specific_first(api):
    engineering(api)
    build = add(api, OWNER_ON_TEAM)
    whole = from_before(
        api,
        {
            "name": "Quiet bot tasks",
            "pipeline": "eng",
            "event": "timer",
            "timer": {"kind": "quiet", "hours": 6},
            "then": "tell_manager",
        },
    )
    company = from_before(api, LONG_SNOOZES)
    other_stage = add(api, {**OWNER_ON_TEAM, "name": "Fixes only", "stages": [FIX]})
    other_pipeline = add(
        api, {"name": "Spec rule", "pipeline": "prod", "stages": ["prod-spec"], **QUIET, "then": "tell_manager"}
    )

    got = get(api, "stage-rules?pipeline=eng&stage=" + BUILD, token="cara-test")
    ids = [r["id"] for r in got["items"]]
    # No default rule is the company's (the Stuck check lives on each stage now); the built-in Health Monitor watches
    # the install, not a stage, and is not listed.
    assert ids == [build["id"], whole["id"], company["id"]] and STUCK_CHECK not in ids
    assert other_stage["id"] not in ids and other_pipeline["id"] not in ids
    assert [r["scope"] for r in got["items"]] == ["stage", "pipeline", "company"]
    assert [r["cost"] for r in got["items"]] == ["free", "free", "free"]
    assert got["items"][0]["stage_names"] == ["Build"] and got["items"][0]["pipeline_name"] == "Engineering"
    # Built in is listed, and read-only: it has no id to edit.
    assert got["built_in"] and all("id" not in b for b in got["built_in"])
    # Cara reads them all and changes none.
    assert not any(r["can_edit"] for r in got["items"]) and got["may_add"] is False


def test_the_pipelines_manager_adds_edits_and_retires_a_stage_rule_a_member_cannot(api):
    engineering(api)
    add(api, OWNER_ON_TEAM, token="cara-test", expected=403)
    made = add(api, OWNER_ON_TEAM, token="ben-test")
    assert made["status"] == "active" and made["can_edit"] is True and made["stages"] == [BUILD]
    assert get(api, "stage-rules?pipeline=eng&stage=" + BUILD, token="ben-test")["may_add"] is True

    path = f"stage-rules/{made['id']}"
    post(api, path, {"revision": made["revision"], "reason": "Not on Engineering."}, token="cara-test", expected=403)
    edited = post(api, path, {"revision": made["revision"], "reason": "Not on Engineering."}, token="ben-test")
    assert edited["reason"] == "Not on Engineering." and edited["revision"] == made["revision"] + 1
    # An edit against the revision read before is refused.
    post(api, path, {"revision": made["revision"], "name": "Late"}, token="ben-test", expected=409)
    # A stage of another pipeline is refused.
    post(api, path, {"revision": edited["revision"], "stages": ["prod-spec"]}, token="ben-test", expected=422)

    post(api, path + "/retire", {"revision": edited["revision"]}, token="cara-test", expected=403)
    post(api, path + "/retire", {"revision": edited["revision"]}, token="ben-test")
    assert made["id"] not in [r["id"] for r in get(api, "stage-rules?pipeline=eng")["items"]]
    retired = get(api, "stage-rules?pipeline=eng&status=retired")["items"]
    assert [r["id"] for r in retired] == [made["id"]]


def test_a_new_rule_names_its_stages_and_one_from_before_on_the_company_is_the_owners_alone(api):
    engineering(api)
    # A new rule on the whole company or a whole pipeline is refused, as in the monitors API.
    for on in ({}, {"pipeline": "eng"}):
        got = add(api, {"name": "Everywhere", **on, **QUIET, "then": "tell_manager"}, expected=422)
        assert got["error"]["detail"] == ON_A_STAGE
    # A company rule picks no stages.
    add(api, {"name": "Bad", **QUIET, "then": "tell_manager", "stages": [BUILD]}, expected=422)
    # One made before is still changed, by the company's owner and Admins alone.
    everywhere = from_before(api, {"name": "Everywhere", **QUIET, "then": "tell_manager"})
    path = f"stage-rules/{everywhere['id']}"
    post(api, path, {"revision": everywhere["revision"], "reason": "Quiet."}, token="ben-test", expected=403)
    assert post(api, path, {"revision": everywhere["revision"], "reason": "Quiet."})["scope"] == "company"
    # A rule on a stage is not taken off it.
    built = add(api, OWNER_ON_TEAM)
    got = post(api, f"stage-rules/{built['id']}", {"revision": built["revision"], "stages": []}, expected=422)
    assert got["error"]["detail"] == ON_A_STAGE


def test_a_bot_only_suggests_and_a_person_accepts_or_skips(api):
    engineering(api)
    made = add(api, OWNER_ON_TEAM, token="ops-test")
    assert made["status"] == "suggested" and made["created_by"] == "bot:ops"
    # A suggestion does not apply yet.
    assert made["id"] not in [r["id"] for r in get(api, "stage-rules?pipeline=eng&stage=" + BUILD)["items"]]
    assert [r["id"] for r in get(api, "stage-rules?status=suggested")["items"]] == [made["id"]]
    # A bot never accepts or skips.
    for action in ("accept", "skip"):
        post(api, f"stage-rules/{made['id']}/{action}", {}, token="ops-test", expected=403)
    # A person who may change the pipeline accepts it: it applies.
    post(api, f"stage-rules/{made['id']}/accept", {}, token="cara-test", expected=403)
    accepted = post(api, f"stage-rules/{made['id']}/accept", {}, token="ben-test")
    assert accepted["status"] == "active"
    assert made["id"] in [r["id"] for r in get(api, "stage-rules?pipeline=eng&stage=" + BUILD)["items"]]

    # A bot's change to a rule in force is a suggestion too; the rule stays as it was until a person accepts it.
    change = post(
        api,
        f"stage-rules/{made['id']}",
        {"revision": accepted["revision"], "reason": "Ask the manager."},
        token="ops-test",
    )
    assert change["status"] == "suggested" and change["suggests"] == made["id"]
    assert get(api, f"stage-rules/{made['id']}")["reason"] == OWNER_ON_TEAM["reason"]
    post(api, f"stage-rules/{change['id']}/skip", {}, token="ben-test")
    assert get(api, "stage-rules?status=suggested")["items"] == []
    # Accept and skip are for suggestions; retire for a rule in force.
    post(api, f"stage-rules/{made['id']}/accept", {}, token="ben-test", expected=409)
    # A bot's retire is a suggestion to retire it: the rule stays in force until a person accepts.
    gone = post(api, f"stage-rules/{made['id']}/retire", {"why": "Covered elsewhere."}, token="ops-test")
    assert gone["status"] == "suggested" and gone["suggests"] == made["id"]
    assert made["id"] in [r["id"] for r in get(api, "stage-rules?pipeline=eng&stage=" + BUILD)["items"]]
    post(api, f"stage-rules/{gone['id']}/accept", {}, token="ben-test")
    assert made["id"] not in [r["id"] for r in get(api, "stage-rules?pipeline=eng&stage=" + BUILD)["items"]]
    # --mine: only the rules the caller wrote or suggested.
    add(api, {"name": "Ana's", "pipeline": "eng", "stages": [FIX], **QUIET, "then": "tell_manager"})
    assert [r["id"] for r in get(api, "stage-rules?status=any&mine=true", token="ops-test")["items"]] == [
        made["id"],
        change["id"],
        gone["id"],
    ]


def test_the_rules_page_lists_every_kind_of_rule_in_its_group_with_a_count(api):
    builtin_off(api)
    engineering(api)
    before = {g["key"]: g["count"] for g in get(api, "rule-groups")["groups"]}
    add(api, OWNER_ON_TEAM)
    add(api, {**OWNER_ON_TEAM, "name": "Fixes only", "stages": [FIX]})
    add(
        api,
        {"name": "From a bot", "pipeline": "eng", "stages": [BUILD], **QUIET, "then": "tell_manager"},
        token="ops-test",
    )
    post(
        api,
        "rules",
        {"kind": "internal", "text": "Log every refund.", "where": ["anywhere"], "who": {"groups": ["support"]}},
    )
    post(api, "rules", {"kind": "internal", "text": "Cite sources.", "if_broken": "warn"}, token="ops-test")

    got = get(api, "rule-groups", token="cara-test")
    keys = [g["key"] for g in got["groups"]]
    assert keys == ["internal", "external", "stages", "due", "wakes", "automations", "builtin", "suggested"]
    labels = [g["label"] for g in got["groups"]]
    assert labels == [
        "Company",
        "Outside",
        "Pipelines and stages",
        "Due",
        "Wakes",
        "Automations on tasks",
        "Built in",
        "Suggested",
    ]
    count = {g["key"]: g["count"] for g in got["groups"]}
    assert count["internal"] == 1 and count["stages"] == before["stages"] + 2
    # Suggested holds a bot's org rule and its stage rule.
    assert count["suggested"] == 2
    assert count["builtin"] == len(got["built_in"]) > 0
    assert count["wakes"] == len(got["wakes"]) and count["automations"] == len(got["automations"])


def test_reads_name_a_real_pipeline_and_stage(api):
    engineering(api)
    get(api, "stage-rules?pipeline=nope", expected=404)
    get(api, "stage-rules?pipeline=eng&stage=prod-spec", expected=404)
    get(api, "stage-rules?stage=" + BUILD, expected=422)
    get(api, "stage-rules/sr_missing", expected=404)


def test_accepting_a_suggestion_needs_the_right_to_change_the_rule_it_names(api):
    engineering(api)
    rid = from_before(api, LONG_SNOOZES)["id"]
    company = get(api, f"stage-rules/{rid}", token="ben-test")
    # Ben manages Engineering but may not change the company's rule himself...
    post(
        api,
        f"stage-rules/{rid}",
        {"revision": company["revision"], "pipeline": "eng"},
        token="ben-test",
        expected=403,
    )
    # ...so a bot's suggestion to move it onto Engineering is not his to accept either.
    moved = post(api, f"stage-rules/{rid}", {"revision": company["revision"], "pipeline": "eng"}, token="ops-test")
    seen = get(api, f"stage-rules/{moved['id']}", token="ben-test")
    assert seen["can_edit"] is False and seen["replaces"]["id"] == rid and seen["retires"] is False
    post(api, f"stage-rules/{moved['id']}/accept", {}, token="ben-test", expected=403)
    assert get(api, f"stage-rules/{rid}")["pipeline_id"] == ""
    # The company's owner may.
    assert get(api, f"stage-rules/{moved['id']}")["can_edit"] is True
    post(api, f"stage-rules/{moved['id']}/accept", {})
    assert get(api, f"stage-rules/{rid}")["pipeline_id"] == "eng"


def test_a_suggestion_says_what_accepting_it_does_and_goes_stale_when_the_rule_changes(api):
    engineering(api)
    made = add(api, OWNER_ON_TEAM, token="ben-test")
    gone = post(api, f"stage-rules/{made['id']}/retire", {"why": "Covered elsewhere."}, token="ops-test")
    seen = get(api, f"stage-rules/{gone['id']}", token="ben-test")
    assert seen["retires"] is True and seen["retire_why"] == "Covered elsewhere."
    assert seen["replaces"]["name"] == made["name"] and seen["can_edit"] is True
    # A person changes the rule after the bot read it: accepting the bot's suggestion would undo that, so it is refused.
    post(
        api, f"stage-rules/{made['id']}", {"revision": made["revision"], "reason": "Ask the manager."}, token="ben-test"
    )
    post(api, f"stage-rules/{gone['id']}/accept", {}, token="ben-test", expected=409)
    post(api, f"stage-rules/{gone['id']}/skip", {}, token="ben-test")
    assert get(api, f"stage-rules/{made['id']}")["retired_at"] is None


def test_tell_on_an_action_when_is_refused_with_its_reason(api):
    engineering(api)
    got = add(
        api,
        {"name": "Never acts", "pipeline": "eng", "stages": [BUILD], "event": "enters", "then": "tell_manager"},
        expected=422,
    )
    assert got["error"]["detail"] == NEEDS_TIMER
    for removed in ("tell_owner", "move_back"):
        add(api, {"name": "Removed", "pipeline": "eng", "stages": [BUILD], **QUIET, "then": removed}, expected=422)
    made = add(api, {**OWNER_ON_TEAM, "name": "Timer", **QUIET, "cond": {}, "then": "tell_manager"})
    assert made["not_acting"] == ""
    got = post(api, f"stage-rules/{made['id']}", {"revision": made["revision"], "event": "enters"}, expected=422)
    assert got["error"]["detail"]


def test_a_retire_flag_in_the_request_does_not_skip_the_refusal(api):
    engineering(api)
    body = {"name": "Never acts", "pipeline": "eng", "stages": [BUILD], "event": "enters", "then": "tell_manager"}
    for token in ("ana-test", "ops-test"):
        got = add(api, {**body, "then_params": {"retire": True}}, token=token, expected=422)
        assert got["error"]["detail"] == NEEDS_TIMER


def test_a_stored_plain_sweep_rule_can_be_edited_and_retired(api):
    engineering(api)
    with api.app.state.store.transaction() as c:
        made = SR.add(
            c,
            "human:ana",
            {
                "name": "Vendor watch",
                "pipeline_id": "eng",
                "stages": [BUILD],
                "event": "timer",
                "timer": {"kind": "quiet", "hours": 4},
                "then": SR.MONITOR,
                "ask": "Is the vendor reply overdue?",
                "then_params": {"do": "wake_owner"},
            },
        )
    path = f"stage-rules/{made['id']}"
    edited = post(api, path, {"revision": made["revision"], "name": "Renamed"})
    assert edited["name"] == "Renamed"
    post(api, path + "/retire", {"revision": edited["revision"]})
    with api.app.state.store.read() as c:
        assert SR.get(c, made["id"])["retired_at"]
