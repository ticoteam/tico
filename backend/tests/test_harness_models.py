"""The model pickers offer what each harness reports it runs (backend/harness_models.py): a ChatGPT plan's Codex list and
a computer's `agy models`, merged onto the model table, and every check of a model choice reads the same rows."""

import pytest

from backend import harness_models as HM
from backend import providers as P
from backend import task_models as TM
from backend.store import Problem
from backend.tests.helpers.api import assign, get, post, put, runner


def listed(*rows):
    return {
        slug: {"efforts": list(efforts), "default_effort": default, "display_name": name}
        for slug, efforts, default, name in rows
    }


def by_id(rows):
    return {row["id"]: row for row in rows}


def test_a_runtime_nothing_reported_for_keeps_the_table():
    """No plan connected and only older computers: the table as it is."""
    assert HM.merge(P.MODEL_CATALOG, {}) == list(P.MODEL_CATALOG)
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
    catalog = HM.Catalog(list(merged.values()))
    with pytest.raises(Problem):
        TM.choice_of("gpt-6.3-astra", "persistent", models=catalog)
    assert TM.choice_of("gpt-6.3-astra", "high", models=catalog)["reasoning_effort"] == "high"


def test_a_model_the_harness_stops_listing_reads_as_retired():
    merged = by_id(HM.merge(P.MODEL_CATALOG, {"antigravity": listed(("gemini-4-neon", ["low", "high"], "high", None))}))
    assert merged["gemini-4-hydrogen"]["deprecated"] is True and merged["gemini-helium"]["deprecated"] is True
    assert merged["gemini-4-neon"]["efforts"] == ["low", "high"] and not merged["gemini-4-neon"].get("deprecated")
    catalog = HM.Catalog(list(merged.values()))
    with pytest.raises(Problem, match="retired"):
        TM.choice_of("gemini-4-hydrogen", models=catalog)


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


def antigravity_computer(api, listed_models=None):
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
        "runtimes": {"antigravity": row},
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
    return {m["id"]: m for m in get(api, "models")["models"]}


def revision(api):
    with api.app.state.store.read() as c:
        return c.execute("SELECT revision FROM bot_config WHERE bot='ops'").fetchone()[0]


def test_a_computer_that_lists_no_models_leaves_the_pickers_as_they_were(api):
    before = models(api)
    antigravity_computer(api)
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
            {
                "slug": "gemini-5-ember",
                "efforts": ["low", "ultra"],
                "default_effort": None,
                "display_name": "Gemini 5 Ember",
            },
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
    refused = post(
        api, "bots/ops/model", {"model": "gemini-4-hydrogen", "expected_revision": revision(api)}, expected=422
    )
    assert "retired" in refused["error"]["detail"]
    body = {"model": "gemini-4-neon", "effort": "xhigh", "expected_revision": revision(api)}
    assert post(api, "bots/ops/model", body, expected=422)["error"]["code"] == "effort", "an effort agy no longer lists"
