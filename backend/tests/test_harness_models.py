"""The model pickers offer what each harness reports it runs (backend/harness_models.py): a ChatGPT plan's Codex list and
a computer's `agy models`, merged onto the model table. Every save and run checks a choice against a wider view: a report
adds models and efforts there and never takes one away."""

import json

import pytest

from backend import bot_settings as BS
from backend import harness_models as HM
from backend import providers as P
from backend import task_models as TM
from backend import task_run_models as TRM
from backend.store import H, Problem
from backend.tests.helpers.api import assign, get, post, put, runner


def listed(*rows):
    return {
        slug: {"efforts": list(efforts), "default_effort": default, "display_name": name}
        for slug, efforts, default, name in rows
    }


def by_id(rows):
    return {row["id"]: row for row in rows}


def test_a_runtime_nothing_reported_for_keeps_the_table():
    """No plan connected and only older computers: the table as it is, in both views."""
    assert HM.merge(P.MODEL_CATALOG, {}) == list(P.MODEL_CATALOG) == HM.widen(P.MODEL_CATALOG, {})
    agy = {e for row in P.MODEL_CATALOG if row.get("runtime") == "antigravity" for e in row.get("efforts") or ()}
    assert agy <= {"low", "medium", "high", "xhigh"}, "an Antigravity level an older runner refuses only comes reported"
    merged = by_id(HM.merge(P.MODEL_CATALOG, {"codex": listed(("gpt-6.2-sol", ["low"], "low", None))}))
    for row in P.MODEL_CATALOG:
        if row.get("runtime") != "codex":
            assert merged[row["id"]] == row, "another runtime's rows are untouched"


def test_persistent_is_never_offered():
    """Codex's `persistent` runs a day or more on a thread Tico keeps: it is left out wherever a harness lists it."""
    reported = {
        "codex": listed(
            ("gpt-6.3-astra", ["low", "high", "persistent"], "persistent", None),
            ("gpt-6.2-sol", ["persistent"], "persistent", None),
            ("gpt-7-long", ["persistent"], None, None),
        )
    }
    merged = by_id(HM.merge(P.MODEL_CATALOG, reported))
    astra = merged["gpt-6.3-astra"]
    assert (astra["efforts"], astra["default_effort"], astra.get("deprecated")) == (["low", "high"], "low", None)
    assert merged["gpt-6.2-sol"]["deprecated"] is True, "a model the plan runs only at persistent is not offered"
    assert "gpt-7-long" not in merged
    accepted = HM.Catalog(HM.widen(P.MODEL_CATALOG, reported))
    assert "gpt-7-long" not in accepted and "persistent" not in accepted["gpt-6.3-astra"]["efforts"]
    with pytest.raises(Problem):
        TM.choice_of("gpt-6.3-astra", "persistent", models=accepted)
    assert TM.choice_of("gpt-6.3-astra", "high", models=accepted)["reasoning_effort"] == "high"


def test_a_model_the_harness_stops_listing_is_retired_in_the_pickers_and_still_saves():
    reported = {"antigravity": listed(("gemini-4-neon", ["low", "high", "max"], "high", None))}
    merged = by_id(HM.merge(P.MODEL_CATALOG, reported))
    assert merged["gemini-4-hydrogen"]["deprecated"] is True and merged["gemini-helium"]["deprecated"] is True
    assert merged["gemini-4-neon"]["efforts"] == ["low", "high", "max"] and not merged["gemini-4-neon"].get(
        "deprecated"
    )
    accepted = HM.Catalog(HM.widen(P.MODEL_CATALOG, reported))
    assert not accepted["gemini-4-hydrogen"].get("deprecated")
    assert TM.choice_of("gemini-4-hydrogen", models=accepted)["model"] == "gemini-4-hydrogen"
    assert accepted["gemini-4-neon"]["efforts"] == ["low", "medium", "high", "xhigh", "max"], "the table's, then more"
    assert TM.choice_of("gemini-4-neon", "xhigh", models=accepted)["reasoning_effort"] == "xhigh"
    assert TM.choice_of("gemini-4-neon", "max", models=accepted)["reasoning_effort"] == "max"


def test_a_model_only_a_harness_reports_stamps_its_own_harness():
    accepted = HM.Catalog(HM.widen(P.MODEL_CATALOG, {"antigravity": listed(("gemini-5-ember", ["low"], "low", None))}))
    assert TRM.stamped("gemini-5-ember", models=accepted) == {
        "harness": "antigravity",
        "runtime": "antigravity",
        "model": "gemini-5-ember",
        "reasoning_effort": "low",
        "compact_at": None,
    }


def test_antigravity_offers_only_its_own_gemini_models():
    """`agy models` also lists Claude models, whose ids are Claude Code's rows, and orchestrators, which take no thinking
    level: neither becomes an Antigravity row."""
    reported = {
        "antigravity": listed(
            ("gemini-4-neon", ["low", "medium", "high", "xhigh"], "high", "Gemini 4 Neon"),
            ("gemini-5-ember", ["low", "high", "ultra"], "high", "Gemini 5 Ember"),
            ("gemini-pro-orchestrator", [], None, "Gemini Pro Orchestrator"),
            ("claude-opus-5-5", ["low", "medium", "high"], None, "Claude Opus 5.5"),
            ("claude-sonnet-9", ["low"], None, "Claude Sonnet 9"),
        )
    }
    merged = HM.merge(P.MODEL_CATALOG, reported)
    rows = by_id(merged)
    ember = rows["gemini-5-ember"]
    assert ember == {
        "id": "gemini-5-ember",
        "label": "gemini 5 ember",
        "runtime": "antigravity",
        "provider": "google",
        "efforts": ["low", "high", "ultra"],
        "default_effort": "high",
        "harnesses": ("antigravity",),
    }
    assert "gemini-pro-orchestrator" not in rows and "claude-sonnet-9" not in rows
    assert rows["claude-opus-5-5"]["runtime"] == "claude", "Claude Code's row stays Claude Code's"
    # Listed beside the runtime's own rows.
    runtimes = [row["runtime"] for row in merged]
    assert (
        runtimes.index("antigravity") < merged.index(ember) <= len(runtimes) - 1 - runtimes[::-1].index("antigravity")
    )


def antigravity_computer(api, listed_models=None, runtime="antigravity"):
    put(
        api,
        "providers",
        {"enabled": ["google"], "runtime": "antigravity", "model": "gemini-4-neon", "expected_revision": 0},
    )
    machine = runner(api)
    assign(api, machine, "ops")
    row = {"installed": True, "authenticated": "ready", "version": "1.5.30"}
    if listed_models is not None:
        row["listed_models"] = listed_models
    readiness = {
        "schema_version": 1,
        "runtimes": {runtime: row},
        "bots": {"ops": {"ready": True, "runtime": "antigravity"}},
    }
    post(
        api,
        "runners/heartbeat",
        {"version": "test", "platform": "test", "readiness": readiness},
        token=machine["token"],
    )
    return machine


def models(api):
    # `served` tracks company provider enablement, which the computer helpers change; these tests check the model table.
    return {m["id"]: {k: v for k, v in m.items() if k != "served"} for m in get(api, "models")["models"]}


def revision(api):
    with api.app.state.store.read() as c:
        return c.execute("SELECT revision FROM bot_config WHERE bot='ops'").fetchone()[0]


EMBER = {
    "slug": "gemini-5-ember",
    "efforts": ["low", "ultra"],
    "default_effort": None,
    "display_name": "Gemini 5 Ember",
}


def test_a_computer_that_lists_no_models_leaves_the_pickers_as_they_were(api):
    before = models(api)
    antigravity_computer(api)
    assert models(api) == before


def test_an_empty_list_is_not_read(api):
    """A list that parses as nothing is a changed `agy models` format, not a computer that runs no model."""
    before = models(api)
    antigravity_computer(api, [])
    assert models(api) == before


def test_a_list_for_a_runtime_that_does_not_list_itself_is_not_read(api):
    """Codex's list comes from its plan, never from a computer's readiness row."""
    before = models(api)
    antigravity_computer(api, [{**EMBER, "slug": "gpt-9"}], runtime="codex")
    assert models(api) == before


def test_a_computer_not_seen_for_a_week_no_longer_decides(api):
    before = models(api)
    machine = antigravity_computer(api, [EMBER])
    assert "gemini-5-ember" in models(api)
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE runner_states SET last_seen_at=? WHERE runner_id=?",
            (H.shift(H.now(), days=-(HM.STALE_DAYS + 1)), machine["runner_id"]),
        )
    assert models(api) == before


def test_the_pickers_and_the_model_check_offer_what_agy_lists(api):
    assert get(api, "config")["readiness_listed_models"] is True, "a runner sends the list once the config says so"
    antigravity_computer(
        api,
        [
            {
                "slug": "gemini-4-neon",
                "efforts": ["low", "high"],
                "default_effort": "high",
                "display_name": "Gemini 4 Neon",
            },
            EMBER,
        ],
    )
    offered = models(api)
    assert offered["gemini-5-ember"]["label"] == "gemini 5 ember"
    assert offered["gemini-5-ember"]["efforts"] == ["low", "ultra"]
    assert offered["gemini-4-hydrogen"]["deprecated"] is True
    saved = post(
        api, "bots/ops/model", {"model": "gemini-5-ember", "effort": "ultra", "expected_revision": revision(api)}
    )
    assert (saved["model"], saved["runtime"], saved["effort"]) == ("gemini-5-ember", "antigravity", "ultra")
    # What agy stopped listing is retired in the pickers, and still saves: a report never makes a save fail.
    saved = post(api, "bots/ops/model", {"model": "gemini-4-hydrogen", "expected_revision": revision(api)})
    assert saved["model"] == "gemini-4-hydrogen"
    body = {"model": "gemini-4-neon", "effort": "xhigh", "expected_revision": revision(api)}
    assert post(api, "bots/ops/model", body)["effort"] == "xhigh", "an effort the table has and agy no longer lists"
    body = {"model": "gemini-4-neon", "effort": "persistent", "expected_revision": revision(api)}
    assert post(api, "bots/ops/model", body, expected=422)["error"]["code"] == "effort"


def test_the_saved_model_and_effort_always_save_again(api):
    """A bot's own model, retired since, takes an effort-only change and its saved effort back, and the company's default,
    sent again on every providers save, saves with it: only a change is checked."""
    put(
        api,
        "providers",
        {"enabled": ["anthropic"], "runtime": "claude", "model": "claude-opus-5-5", "expected_revision": 0},
    )
    with api.app.state.store.transaction() as c:
        saved = {"model": "claude-opus-5", "runtime": "claude", "harness": "claude", "reasoning_effort": "gone"}
        BS.update(c, "ops", saved)
        stored = json.loads(c.execute("SELECT value FROM registry_metadata WHERE key=?", (P.KEY,)).fetchone()[0])
        c.execute(
            "UPDATE registry_metadata SET value=? WHERE key=?",
            (json.dumps({**stored, "model": "claude-opus-5"}), P.KEY),
        )
    body = {"model": "claude-opus-5", "effort": "gone", "expected_revision": revision(api)}
    assert post(api, "bots/ops/model", body)["effort"] == "gone", "the saved effort, sent again"
    body = {"model": "claude-opus-5", "effort": "max", "expected_revision": revision(api)}
    assert post(api, "bots/ops/model", body)["effort"] == "max"
    view = get(api, "providers")
    body = {
        "enabled": view["enabled"],
        "runtime": "claude",
        "model": "claude-opus-5",
        "auto_fallback": False,
        "expected_revision": view["revision"],
    }
    assert put(api, "providers", body)["default"]["model"] == "claude-opus-5"
    body = {**body, "model": "claude-sonnet-5", "expected_revision": view["revision"] + 1}
    assert "retired" in put(api, "providers", body, expected=422)["error"]["detail"], "a change is still checked"


def test_a_row_a_report_lists_defaults_to_the_effort_the_pickers_offer():
    """A choice that names no effort (a check model, a plain save) runs the reported default, or one the pickers offer,
    never a table default the harness left out."""
    for plan, expected in (((["low", "max"], "max"), "max"), ((["low", "max"], None), "low")):
        reported = {"antigravity": listed(("gemini-4-neon", *plan, None))}
        offered = by_id(HM.merge(P.MODEL_CATALOG, reported))["gemini-4-neon"]["default_effort"]
        accepted = HM.Catalog(HM.widen(P.MODEL_CATALOG, reported))
        assert accepted["gemini-4-neon"]["default_effort"] == offered == expected
        assert TM.choice_of("gemini-4-neon", models=accepted)["reasoning_effort"] == expected


def test_a_saved_task_model_or_fallback_effort_saves_again(api):
    """As on the bot's own model: an effort saved on the task model or the fallback, sent again with the same model,
    saves."""
    put(
        api,
        "providers",
        {"enabled": ["anthropic"], "runtime": "claude", "model": "claude-opus-5-5", "expected_revision": 0},
    )
    with api.app.state.store.transaction() as c:
        on_opus = {"harness": "claude", "model": "claude-opus-5-5", "reasoning_effort": "gone", "runtime": "claude"}
        BS.update(c, "ops", {TM.KEY: on_opus, "fallback": {**on_opus, "model": "claude-sonnet-5-5"}})
    again = {"harness": "claude", "model": "claude-opus-5-5", "effort": "gone", "compact_at": 700_000}
    saved = post(api, "bots/ops/task-model", {"task_model": again, "expected_revision": revision(api)})
    assert saved["task_model"]["reasoning_effort"] == "gone"
    again = {**again, "model": "claude-sonnet-5-5", "compact_at": 300_000}
    assert (
        post(api, "bots/ops/fallback", {"fallback": again, "expected_revision": revision(api)})["fallback"][
            "reasoning_effort"
        ]
        == "gone"
    )
    body = {"fallback": {**again, "effort": "other"}, "expected_revision": revision(api)}
    assert post(api, "bots/ops/fallback", body, expected=422)["error"]["code"] == "effort", "a change is still checked"


def claude_listed(*rows):
    return {
        slug: {"efforts": list(efforts), "default_effort": None, "display_name": name, "legacy": legacy}
        for slug, efforts, name, legacy in rows
    }


def test_claude_codes_legacy_models_run_and_are_offered_to_nothing_new():
    """Claude Code's `initialize` lists its older models apart (`overflow`, reported as `legacy`): the pickers retire them
    and add none of them, while saves and runs accept each one, its efforts and a model only the report knows."""
    reported = {
        "claude": claude_listed(
            ("claude-opus-5-5", ["low", "medium", "high", "xhigh", "max"], "Opus 5.5", False),
            ("claude-haiku-5-5", [], "Haiku 5.5", False),
            ("claude-sonnet-5", ["low", "high"], "Sonnet 5", True),
            ("claude-fable-5-2", ["low", "high"], "Fable 5.2", True),
            ("claude-haiku-4-5", [], "Haiku 4.5", True),
            ("claude-opus-4-6", ["low", "medium", "high", "max", "turbo"], "Opus 4.6", True),
            ("claude-opus-3", ["low", "high"], "Opus 3", True),
            ("claude-next-20260101", ["low", "medium", "high"], "Next", False),
        )
    }
    offered = by_id(HM.merge(P.MODEL_CATALOG, reported))
    assert not offered["claude-opus-5-5"].get("deprecated")
    assert offered["claude-haiku-5-5"]["efforts"] == list(P.MODEL_BY_ID["claude-haiku-5-5"]["efforts"]), "no efforts"
    assert not offered["claude-haiku-5-5"].get("deprecated")
    assert not P.MODEL_BY_ID["claude-fable-5-2"].get("deprecated")
    for legacy in ("claude-fable-5-2", "claude-sonnet-5", "claude-haiku-4-5", "claude-opus-4-6"):
        assert offered[legacy]["deprecated"] is True
    assert offered["claude-sonnet-5-5"]["deprecated"] is True, "a row nothing lists"
    assert "claude-opus-3" not in offered
    nxt = offered["claude-next-20260101"]
    assert (nxt["label"], nxt["default_effort"], nxt.get("deprecated")) == ("next", "high", None)

    accepted = HM.Catalog(HM.widen(P.MODEL_CATALOG, reported))
    assert accepted["claude-opus-4-6"]["efforts"][-1] == "turbo", "a legacy model's efforts still widen"
    assert accepted["claude-haiku-4-5"]["efforts"] == list(P.MODEL_BY_ID["claude-haiku-4-5"]["efforts"]), (
        "a model listing no efforts keeps the table's"
    )
    assert TM.choice_of("claude-sonnet-5-5", models=accepted)["model"] == "claude-sonnet-5-5"
    assert not accepted["claude-opus-3"].get("deprecated"), "a report never refuses a save or a run"
    assert TRM.stamped("claude-opus-3", models=accepted)["runtime"] == "claude", "a bot on it still runs"


def test_a_model_one_computer_offers_is_offered_though_another_lists_it_as_legacy():
    listed_ = {}
    HM._add(listed_, [{"slug": "claude-opus-5", "efforts": ["high"], "legacy": True}])
    HM._add(listed_, [{"slug": "claude-opus-5", "efforts": ["low"]}])
    HM._add(listed_, [{"slug": "claude-opus-5", "efforts": [], "legacy": True}])
    assert listed_["claude-opus-5"]["legacy"] is False
    assert listed_["claude-opus-5"]["efforts"] == ["high", "low"]


def claude_computer(api, listed_models=None):
    put(
        api,
        "providers",
        {"enabled": ["anthropic"], "runtime": "claude", "model": "claude-opus-5-5", "expected_revision": 0},
    )
    machine = runner(api)
    assign(api, machine, "ops")
    row = {"installed": True, "authenticated": "ready", "version": "2.1.353 (Claude Code)"}
    if listed_models is not None:
        row["listed_models"] = listed_models
    readiness = {
        "schema_version": 1,
        "runtimes": {"claude": row},
        "bots": {"ops": {"ready": True, "runtime": "claude"}},
    }
    post(
        api,
        "runners/heartbeat",
        {"version": "test", "platform": "test", "readiness": readiness},
        token=machine["token"],
    )
    return machine


def test_an_older_runner_leaves_the_claude_rows_as_the_table_has_them(api):
    before = models(api)
    claude_computer(api)
    assert models(api) == before


def test_the_pickers_offer_what_claude_code_lists_and_a_legacy_model_still_saves(api):
    assert get(api, "config")["readiness_listed_legacy"] is True, "a runner sends `legacy` once the config says so"
    machine = claude_computer(
        api,
        [
            {"slug": "claude-opus-5-5", "efforts": ["low", "high"], "display_name": "Opus 5.5"},
            {"slug": "claude-fable-5-2", "efforts": ["low", "medium", "high", "xhigh", "max"]},
            {"slug": "claude-haiku-5-5", "efforts": ["low", "high"], "display_name": "Haiku 5.5", "legacy": True},
            {"slug": "claude-opus-3", "efforts": ["high"], "display_name": "Opus 3", "legacy": True},
        ],
    )
    offered = models(api)
    assert offered["claude-opus-5-5"]["efforts"] == ["low", "high"] and not offered["claude-opus-5-5"].get("deprecated")
    assert offered["claude-haiku-5-5"]["deprecated"] is True and "claude-opus-3" not in offered
    assert offered["claude-sonnet-5-5"]["deprecated"] is True
    body = {"model": "claude-opus-5-5", "effort": "max", "expected_revision": revision(api)}
    assert post(api, "bots/ops/model", body)["effort"] == "max", "an effort the table has and the report leaves out"
    body = {"model": "claude-haiku-5-5", "effort": "high", "expected_revision": revision(api)}
    assert post(api, "bots/ops/model", body)["model"] == "claude-haiku-5-5", "a legacy table row still saves"
    store = api.app.state.store
    with store.read() as c:
        opus_3 = {"harness": "claude-code", "model": "claude-opus-3", "runtime": "claude"}
        assert TM.why_not(c, store.settings, "ops", opus_3, machine["runner_id"]) == "", "a saved task model still runs"
    body = {"model": "claude-opus-3", "expected_revision": revision(api)}
    assert post(api, "bots/ops/model", body)["model"] == "claude-opus-3", "a report never refuses a save"
