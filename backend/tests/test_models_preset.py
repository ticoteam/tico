"""Synthetic checks of the company's models choice (backend/models_preset.py): the Gateway before sign-in, only on a
computer that runs bots as their own user, and the Gateway as the last fallback only under the two Gateway choices."""

import json

import pytest

from backend import models_preset, providers
from backend.tests.helpers.api import assign, claim, get, post, runner  # noqa: F401
from backend.tests.helpers.gateway_connection import KEY, fake_gateway, handed_to, put_bot_on, save, setup  # noqa: F401
from backend import bot_settings as BS

CLAUDE = {"runtime": "claude", "harness": "claude-code", "model": "claude-opus-5-5"}


def choose(api, preset, enabled=("anthropic", "openai")):
    with api.app.state.store.transaction() as c:
        record = providers.load(c, api.app.state.store.settings)
        providers.save(
            c,
            "human:ana",
            {
                "enabled": list(enabled),
                "runtime": "claude",
                "model": CLAUDE["model"],
                "preset": preset,
                "expected_revision": record["revision"],
            },
            "2026-10-19T00:00:00Z",
        )


def on_claude(api, bot):
    with api.app.state.store.transaction() as c:
        config = BS.read(c, bot)
        config = {k: v for k, v in config.items() if k != "fallback"}
        BS.write(c, bot, {**config, **CLAUDE})


def heartbeat(api, machine, bot, signed_in, isolated):
    """A computer that has Claude Code installed, signed in or not, and says (or does not say) it isolates bots."""
    readiness = {
        "schema_version": 1,
        "runtimes": {
            "claude": {"installed": True, "authenticated": "ready" if signed_in else "missing"},
            "pi": {"installed": True, "authenticated": "missing"},
        },
        "bots": {
            bot: {
                "ready": signed_in,
                "runtime": "claude",
                "model": CLAUDE["model"],
                "repository_present": True,
                "configuration_valid": True,
                "problems": [] if signed_in else ["claude is not signed in"],
            }
        },
    }
    says(readiness, isolated)
    post(
        api,
        "runners/heartbeat",
        {"version": "test", "platform": "test", "readiness": readiness},
        token=machine["token"],
    )


def says(readiness, isolated):
    """`readiness` saying it isolates bots (True/False), nothing (None), or "cloud": a cloud machine, not isolated
    but one company's trust group (runner-rs/src/cloud_machine.rs), which runs Tico models too."""
    if isolated == "cloud":
        readiness.update(isolated=False, trust="cloud_machine")
    elif isolated is not None:
        readiness["isolated"] = isolated


def connected(api, monkeypatch):
    setup(api, monkeypatch)
    with fake_gateway() as fake:
        fake.active(KEY, 0.1)
        save(api, fake)


# A runner that says nothing (None) takes the same refusal as False here (runs_gateway; its own test covers {}).
@pytest.mark.parametrize("isolated", [True, False])
def test_before_sign_in_a_bot_runs_on_the_gateway_only_where_bots_run_as_their_own_user(api, monkeypatch, isolated):
    connected(api, monkeypatch)
    choose(api, models_preset.RECOMMENDED)
    on_claude(api, "ops")
    machine = runner(api)
    assign(api, machine, "ops")
    heartbeat(api, machine, "ops", signed_in=False, isolated=isolated)
    post(api, "chat/ops", {"text": "Use only the synthetic fixture"})
    got = post(api, "jobs/claim", {"bot": "ops"}, token=machine["token"])["attempt"]
    if isolated is not True:
        # A Mac (or a runner that does not say): no Gateway turn is handed out; the work waits, it never fails.
        assert got is None
        with api.app.state.store.read() as c:
            assert c.execute("SELECT state FROM jobs WHERE bot_id='ops'").fetchone()[0] == "queued"
        return
    assert (got["config"]["model"], got["config"]["runtime"]) == ("tico-medium-1.0", "pi")
    assert got["config"]["waiting_for_sign_in"] == "claude" and got["gateway"] is True
    assert "TICOAI_GATEWAY_KEY" in handed_to(api, machine, got)
    # Once signed in, the next turn runs on the subscription with no restart, and the bot's own choice was kept.
    heartbeat(api, machine, "ops", signed_in=True, isolated=True)
    post(api, "chat/ops", {"text": "Use only the synthetic fixture again"})
    with api.app.state.store.read() as c:
        assert BS.read(c, 'ops')["model"] == CLAUDE["model"]
        record = providers.load(c, api.app.state.store.settings)
    ready = {"isolated": True, "runtimes": {"claude": {"authenticated": "ready"}}}
    assert models_preset.main_config(record, ready, providers.fill(record, CLAUDE))["model"] == CLAUDE["model"]


def test_a_new_computer_prepares_the_gateway_before_its_first_subscription_turn(api, monkeypatch):
    from backend.tests.helpers.gateway_connection import delete  # noqa: F401

    connected(api, monkeypatch)
    choose(api, models_preset.RECOMMENDED)
    # Before-sign-in main work still needs its runtime when quota fallback is switched off.
    with api.app.state.store.transaction() as c:
        record = providers.load(c, api.app.state.store.settings)
        providers.save(
            c, "human:ana", {"auto_fallback": False, "expected_revision": record["revision"]}, "2026-10-19T00:00:00Z"
        )
    on_claude(api, "ops")
    machine = runner(api)
    assign(api, machine, "ops")
    config = get(api, "config", machine["token"])
    assert config["gateway_runtime"] == "pi" and config["fallback_models"] == []
    waiting_heartbeat(api, machine, "no pi")
    post(api, "chat/ops", {"text": "Use only the synthetic fixture"})
    assert post(api, "jobs/claim", {"bot": "ops"}, token=machine["token"])["attempt"] is None
    # The managed installer can now request Pi. Once installed, missing subscription sign-in no longer
    # holds the work, and a normal runner can claim and complete it without changing the bot's model.
    waiting_heartbeat(api, machine, "only the sign-in")
    attempt = claim(api, machine, "ops")
    assert attempt["config"]["runtime"] == config["gateway_runtime"]
    post(api, f"attempts/{attempt['id']}/started", {"thread_id": "synthetic"}, machine["token"])
    post(
        api,
        f"attempts/{attempt['id']}/complete",
        {"outcome": "completed", "last_seq": 0, "text": "Done."},
        machine["token"],
    )
    with api.app.state.store.read() as c:
        assert c.execute("SELECT state FROM attempts WHERE id=?", (attempt["id"],)).fetchone()[0] == "completed"
    choose(api, "subscriptions")
    assert get(api, "config", machine["token"])["gateway_runtime"] == ""
    choose(api, models_preset.RECOMMENDED)
    delete(api, "providers/gateway")
    assert get(api, "config", machine["token"])["gateway_runtime"] == ""


# One choice per branch: the recommended one spends the Gateway, subscriptions does not, and no choice at all.
# "gateway" and "own-keys" take the same GATEWAY_PRESETS branches; the drafts test below runs those two.
@pytest.mark.parametrize("preset", [models_preset.RECOMMENDED, "subscriptions", ""])
def test_only_the_two_gateway_choices_put_the_gateway_last_and_spend_its_key(api, monkeypatch, preset):
    connected(api, monkeypatch)
    choose(api, preset)
    on_claude(api, "ops")
    machine = runner(api)
    assign(api, machine, "ops")
    heartbeat(api, machine, "ops", signed_in=True, isolated=True)
    # The Gateway is the last hop only on a computer that falls back to it (its own switch, off until turned on).
    post(api, f"computers/{machine['runner_id']}/gateway-fallback", {"on": True})
    with api.app.state.store.read() as c:
        record = providers.load(c, api.app.state.store.settings)
    rows = providers.default_fallbacks(record)
    spends = preset in ("subscriptions-gateway", "gateway")
    assert (rows[-1]["model"] == "tico-medium-1.0") is spends
    assert sum(1 for row in rows if row["model"].startswith("tico-")) == (1 if spends else 0)
    post(api, "chat/ops", {"text": "Use only the synthetic fixture"})
    attempt = claim(api, machine, "ops")
    assert attempt["config"]["model"] == CLAUDE["model"]
    assert attempt["gateway"] is spends
    # The runner is told what the Gateway fallback reads, for pi's models.json; no Gateway model, nothing.
    assert attempt["config"].get("gateway_inputs") == (
        {"tico-medium-1.0": ["text", "image", "pdf"]} if spends else None
    )
    # A choice without the Gateway never hands the computer the key for a bot that names no Tico model.
    assert ("TICOAI_GATEWAY_KEY" in handed_to(api, machine, attempt)) is spends


def test_a_bot_that_names_its_own_fallback_keeps_it(api, monkeypatch):
    connected(api, monkeypatch)
    choose(api, models_preset.RECOMMENDED)
    with api.app.state.store.read() as c:
        record = providers.load(c, api.app.state.store.settings)
    own = {**CLAUDE, "fallback": {"harness": "codex", "model": "gpt-5.5"}}
    assert models_preset.with_gateway_fallback(record, {"isolated": True}, own, falls_back=True) == own
    assert "gateway_fallback" not in models_preset.with_gateway_fallback(
        record, {"isolated": False}, CLAUDE, falls_back=True
    )
    cloud = {"isolated": False, "trust": "cloud_machine"}
    assert "gateway_fallback" in models_preset.with_gateway_fallback(record, cloud, CLAUDE, falls_back=True)
    # A computer that does not fall back to the Gateway never gets it as the last hop (its own switch, off).
    assert "gateway_fallback" not in models_preset.with_gateway_fallback(record, cloud, CLAUDE)


def test_only_isolation_or_a_cloud_machines_trust_group_runs_gateway_work():
    assert models_preset.runs_gateway({"isolated": True})
    assert models_preset.runs_gateway({"isolated": False, "trust": "cloud_machine"})
    for ready in ({"isolated": False}, {}, None, {"isolated": "true"}, {"isolated": False, "trust": "other"}):
        assert not models_preset.runs_gateway(ready), ready


def test_the_turn_carries_what_each_gateway_model_reads():
    """`gateway_inputs` (runner-rs/src/hosts/pi.rs): the catalog's `inputs` for a pinned tier and an Auto tier;
    Low Fast reads text only; a model that is not the Gateway's, or a catalog that names none, adds nothing."""
    from backend import gateway_tiers

    full = ["text", "image", "pdf"]
    for model in (
        "tico-medium-1.0",
        "tico-high",
        "tico-low-1.0",
        "tico-high-1.0",
        "tico-high-fast-1.0",
    ):
        assert models_preset.with_gateway_inputs({"model": model})["gateway_inputs"] == {model: full}, model
    for model in ("tico-low-fast-1.0", "tico-low-fast"):
        assert models_preset.with_gateway_inputs({"model": model})["gateway_inputs"] == {model: ["text"]}, model
    # The model, the fallback it names and the company's Gateway fallback each get their entry.
    config = {
        "model": "tico-medium-1.0",
        "fallback": {"harness": "pi", "model": "tico-low-fast-1.0"},
        "gateway_fallback": "tico-high",
    }
    assert models_preset.with_gateway_inputs(config)["gateway_inputs"] == {
        "tico-medium-1.0": full,
        "tico-low-fast-1.0": ["text"],
        "tico-high": full,
    }
    limits = models_preset.with_gateway_inputs(config)["gateway_limits"]
    for model in ("tico-medium-1.0", "tico-low-fast-1.0", "tico-high"):
        found = gateway_tiers.resolve(model)
        assert limits[model] == {"contextWindow": found["context"], "maxTokens": found["max_output"]}
    for plain in (
        {"model": "claude-opus-5-5"},
        {"model": "tico-nowhere-low-1.0"},
        {"model": "tico-decide-low-1.0"},
        {},
    ):
        assert models_preset.with_gateway_inputs(plain) == plain
    # A refreshed catalog from a Gateway that names no inputs: text only, never a claim of images.
    old = {
        **gateway_tiers.SNAPSHOT,
        "models": [
            {**row, "versions": [{k: v for k, v in version.items() if k != "inputs"} for version in row["versions"]]}
            for row in gateway_tiers.SNAPSHOT["models"]
        ],
    }
    gateway_tiers._state.update(catalog=old, at=1e18)
    try:
        assert models_preset.with_gateway_inputs({"model": "tico-medium-1.0"})["gateway_inputs"] == {
            "tico-medium-1.0": ["text"]
        }
    finally:
        gateway_tiers.reset()


def needs(api):
    """The company's sign-in card (models_preset.card), as a list. Needs you no longer lists setup cards since the
    cut-over (it is the engine's list and a person's @s), so the card is read where it is made."""
    with api.app.state.store.read() as c:
        card = models_preset.card(c, api.app.state.store.settings)
    return [card] if card else []


@pytest.mark.parametrize("isolated", [True, False])
def test_one_sign_in_card_until_claude_and_chatgpt_are_signed_in_and_it_names_the_docker_runner(api, isolated):
    choose(api, models_preset.RECOMMENDED)
    for bot in ("ops", "finance"):
        on_claude(api, bot)
    first, second = runner(api), runner(api)
    for machine, bot in ((first, "ops"), (second, "finance")):
        assign(api, machine, bot)
        heartbeat(api, machine, bot, signed_in=False, isolated=isolated)
    cards = needs(api)
    # One card for the company, not one per bot or per computer.
    assert [c["title"] for c in cards] == [models_preset.SIGN_IN_TITLE]
    assert (models_preset.NOT_ISOLATED_LINE in cards[0]["first_line"]) is (not isolated)
    assert cards[0]["link"] == "#/settings/providers"
    # Nothing failed while the bots waited.
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM jobs WHERE state='failed'").fetchone()[0] == 0
    # Claude signed in on one computer is not enough; ChatGPT too and the card goes by itself.
    heartbeat(api, first, "ops", signed_in=True, isolated=isolated)
    assert len(needs(api)) == 1
    readiness = {
        "schema_version": 1,
        "runtimes": {
            "claude": {"installed": True, "authenticated": "ready"},
            "codex": {"installed": True, "authenticated": "ready"},
        },
        "bots": {},
    }
    post(
        api, "runners/heartbeat", {"version": "test", "platform": "test", "readiness": readiness}, token=second["token"]
    )
    assert needs(api) == []


def test_no_sign_in_card_under_the_other_choices(api):
    for preset in ("gateway", "own-keys", ""):
        choose(api, preset)
        assert needs(api) == []


def test_subscriptions_only_shows_the_sign_in_card_without_the_docker_runner_line(api):
    """Subscriptions only (recommended since Nov 18) still asks for the sign-ins, but no Gateway work waits on a
    Docker runner, so the card doesn't name one."""
    choose(api, "subscriptions")
    on_claude(api, "ops")
    machine = runner(api)
    assign(api, machine, "ops")
    heartbeat(api, machine, "ops", signed_in=False, isolated=False)
    cards = needs(api)
    assert [c["title"] for c in cards] == [models_preset.SIGN_IN_TITLE]
    assert models_preset.NOT_ISOLATED_LINE not in cards[0]["first_line"]


@pytest.mark.parametrize("isolated", [True, False, None, "cloud"])
def test_a_computer_that_cannot_run_gateway_work_says_so_and_the_picker_marks_tico_models(api, monkeypatch, isolated):
    from backend import readiness

    connected(api, monkeypatch)
    choose(api, models_preset.RECOMMENDED, enabled=("anthropic", "openai", "tico"))
    on_claude(api, "ops")
    machine = runner(api)
    assign(api, machine, "ops")
    heartbeat(api, machine, "ops", signed_in=True, isolated=isolated)
    with api.app.state.store.read() as c:
        verdict = readiness.can_run(c, "ops", "pi", model="tico-medium-1.0")
    marked = get(api, "operations", "ana-test")["runnable"].get("ops", {})
    if isolated:
        assert verdict["can_run"] is True and "tico-medium-1.0" not in marked
        return
    assert verdict["can_run"] is False
    if isolated is False:
        assert "can't run Tico models" in verdict["problem"] and "Docker runner" in verdict["fix"]
    else:
        # A runner from before it said: only an explicit yes runs Gateway work, and the fix is to update it.
        assert "hasn't said it can run Tico models" in verdict["problem"] and "Update" in verdict["fix"]
    assert marked["tico-medium-1.0"]["short"] == "not on this computer"
    # The harness itself stays offered: pi on the bot's own key still runs here.
    assert "pi" not in marked or marked["pi"]["short"] != "not on this computer"


def on_tico(api, machine, isolated):
    """ops on Tico Medium 1.0 itself, ready on `machine`, which says (or does not say) it runs bots as their own user."""
    from backend.tests.helpers.gateway_connection import put_bot_on  # noqa: F401

    put_bot_on(api, "ops", "tico-medium-1.0")
    readiness = {
        "schema_version": 1,
        "runtimes": {"pi": {"installed": True, "authenticated": "missing"}},
        "bots": {
            "ops": {
                "ready": True,
                "runtime": "pi",
                "model": "tico-medium-1.0",
                "repository_present": True,
                "configuration_valid": True,
            }
        },
    }
    says(readiness, isolated)
    post(
        api,
        "runners/heartbeat",
        {"version": "test", "platform": "test", "readiness": readiness},
        token=machine["token"],
    )


# Every computer under the recommended choice; with no choice (the preset is not read on this path), the refusal.
@pytest.mark.parametrize(
    "isolated, preset",
    [
        (True, models_preset.RECOMMENDED),
        (False, models_preset.RECOMMENDED),
        (None, models_preset.RECOMMENDED),
        ("cloud", models_preset.RECOMMENDED),
        (False, ""),
    ],
)
def test_a_bot_on_a_tico_model_waits_where_the_computer_does_not_say_it_runs_bots_as_their_own_user(
    api, monkeypatch, preset, isolated
):
    """A Tico model the bot names itself, under any choice: no attempt is handed out that its runner must refuse
    (runner-rs/src/gateway_relay.rs NOT_ISOLATED). The work stays queued and Health says why."""
    from backend import health
    from backend.tests.helpers.claim_refusals import health_admin, held  # noqa: F401

    connected(api, monkeypatch)
    choose(api, preset, enabled=("anthropic", "openai", "tico"))
    machine = runner(api)
    assign(api, machine, "ops")
    on_tico(api, machine, isolated)
    post(api, "chat/ops", {"text": "Use only the synthetic fixture"})
    if isolated:
        attempt = claim(api, machine, "ops")
        assert attempt["config"]["model"] == "tico-medium-1.0" and attempt["gateway"] is True
        if isolated == "cloud":
            # The runner says `trust` only to a server whose config answer takes it (runner-rs/src/readiness.rs).

            assert get(api, "config", machine["token"])["readiness_trust"] is True
        return
    rows, found = held(api, machine)
    reason = "not_isolated" if isolated is False else "isolation_unknown"
    assert [r["reason"] for r in rows] == [reason] and "queue_idle" not in found
    with api.app.state.store.read() as c:
        assert {r[0] for r in c.execute("SELECT state FROM jobs WHERE bot_id='ops'")} == {"queued"}
        assert c.execute("SELECT count(*) FROM attempts WHERE bot_id='ops'").fetchone()[0] == 0
        [row] = health._stuck(c, rows, set(), health_admin(api), True)
    assert "Tico models" in row["why"], row
    # Once the computer says it can, the same work starts.
    on_tico(api, machine, True)
    assert claim(api, machine, "ops")["config"]["model"] == "tico-medium-1.0"


def waiting_heartbeat(api, machine, change):
    """ops on Claude Code, not signed in on an isolated computer, with one other thing wrong (`change`)."""
    bot = {
        "ready": False,
        "runtime": "claude",
        "model": CLAUDE["model"],
        "repository_present": True,
        "configuration_valid": True,
        "problems": ["claude is not signed in"],
    }
    pi = {"installed": True, "authenticated": "missing"}
    if change == "no repository":
        bot = {
            **bot,
            "repository_present": False,
            "problems": bot["problems"] + ["Missing bot repository or AGENTS.md"],
        }
    elif change == "settings differ":
        bot = {**bot, "configuration_valid": False, "problems": bot["problems"] + ["Configuration differs from server"]}
    elif change == "no pi":
        pi = {"installed": False}
    readiness = {
        "schema_version": 1,
        "isolated": True,
        "runtimes": {"claude": {"installed": True, "authenticated": "missing"}, "pi": pi},
        "bots": {} if change == "no report" else {"ops": bot},
    }
    post(
        api,
        "runners/heartbeat",
        {"version": "test", "platform": "test", "readiness": readiness},
        token=machine["token"],
    )


@pytest.mark.parametrize("change", ["only the sign-in", "no repository", "settings differ", "no pi", "no report"])
def test_waiting_for_a_sign_in_lets_through_only_the_missing_sign_in(api, monkeypatch, change):
    """The Gateway turn before sign-in passes over the bot's missing subscription and nothing else: its checkout, its
    settings and the Gateway's own runtime must still be ready, and the computer must have reported the bot."""
    from backend.tests.helpers.claim_refusals import held  # noqa: F401

    connected(api, monkeypatch)
    choose(api, models_preset.RECOMMENDED)
    on_claude(api, "ops")
    machine = runner(api)
    assign(api, machine, "ops")
    waiting_heartbeat(api, machine, change)
    post(api, "chat/ops", {"text": "Use only the synthetic fixture"})
    if change == "only the sign-in":
        attempt = claim(api, machine, "ops")
        assert (attempt["config"]["model"], attempt["config"]["waiting_for_sign_in"]) == (
            "tico-medium-1.0",
            "claude",
        )
        return
    rows, found = held(api, machine)
    assert [r["reason"] for r in rows] == ["readiness_unknown" if change == "no report" else "not_ready"], rows
    assert "queue_idle" not in found
    with api.app.state.store.read() as c:
        assert {r[0] for r in c.execute("SELECT state FROM jobs WHERE bot_id='ops'")} == {"queued"}


# A Gateway choice and one without it; the test above runs the recommended choice and subscriptions.
@pytest.mark.parametrize("preset", ["gateway", "own-keys"])
def test_drafts_are_written_on_the_gateway_only_under_the_two_gateway_choices(api, monkeypatch, preset):
    import io
    from backend import updates
    from clients import judge as J

    connected(api, monkeypatch)
    choose(api, preset)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    store = api.app.state.store
    with store.read() as c:
        write = updates.writer_for(c, store.settings, store, api.app.state.vault)
    if preset not in models_preset.GATEWAY_PRESETS:
        assert write is None  # no server key for Claude or ChatGPT here, and the Gateway is not spent for it
        return
    sent = []

    def opener(request, timeout):
        sent.append(request)
        return io.BytesIO(json.dumps({"choices": [{"message": {"content": '{"text": "ok"}'}}]}).encode())

    monkeypatch.setattr(J, "gateway_open", opener)
    with store.read() as c:
        write = updates.writer_for(c, store.settings, store, api.app.state.vault)
    assert write.model == "tico-medium-1.0" and write("system", "facts") == {"text": "ok"}
    [request] = sent
    assert request.full_url.endswith("/chat/completions") and request.get_header("Authorization") == "Bearer " + KEY
    assert json.loads(request.data)["model"] == "tico-medium-1.0"


@pytest.mark.parametrize("change", ["none", "rotated", "cleared"])
def test_a_gateway_segment_records_the_key_its_runner_was_handed_and_the_install_never_the_key(
    api, monkeypatch, change
):
    """The key id is the one handed with the credentials: a key rotated or cleared before the run ends doesn't change
    which key paid. A turn that used up Claude and finished on the Gateway records it on the Gateway segment only."""
    from backend import gateway_connection
    from backend.tests.helpers.gateway_connection import OTHER, delete  # noqa: F401

    connected(api, monkeypatch)
    choose(api, models_preset.RECOMMENDED)
    on_claude(api, "ops")
    machine = runner(api)
    assign(api, machine, "ops")
    heartbeat(api, machine, "ops", signed_in=True, isolated=True)
    post(api, f"computers/{machine['runner_id']}/gateway-fallback", {"on": True})  # it finishes on the Gateway
    post(api, "chat/ops", {"text": "Use only the synthetic fixture"})
    attempt = claim(api, machine, "ops")
    with api.app.state.store.read() as c:
        paid = gateway_connection.key_id(c, api.app.state.store.settings)
    assert paid and "TICOAI_GATEWAY_KEY" in handed_to(api, machine, attempt)
    post(api, f"attempts/{attempt['id']}/started", {"thread_id": "t-" + attempt["id"][:8]}, machine["token"])
    # While it runs, the owner rotates the key or clears the connection.
    if change == "rotated":
        with fake_gateway() as fake:
            fake.active(OTHER, 0.1)
            save(api, fake, key=OTHER)
    elif change == "cleared":
        delete(api, "providers/gateway")
    with api.app.state.store.read() as c:
        assert (gateway_connection.key_id(c, api.app.state.store.settings) == paid) is (change == "none")
    claude = {"model": CLAUDE["model"], "runtime": "claude", "harness": "claude-code", "billing": "subscription"}
    tico = {"model": "tico-medium-1.0", "runtime": "pi", "harness": "pi", "billing": "api"}
    post(
        api,
        f"attempts/{attempt['id']}/complete",
        {
            "outcome": "completed",
            "last_seq": 0,
            "text": "Done.",
            "fallback": "pi",
            "usage": {
                **tico,
                "input_tokens": 60,
                "output_tokens": 60,
                "segments": [
                    {**claude, "input_tokens": 30, "output_tokens": 30},
                    {**tico, "input_tokens": 30, "output_tokens": 30},
                ],
            },
        },
        machine["token"],
    )
    with api.app.state.store.read() as c:
        rows = {r["model"]: dict(r) for r in c.execute("SELECT * FROM usage_facts")}
        install = json.loads(c.execute("SELECT value FROM registry_metadata WHERE key='usage-count'").fetchone()[0])
    assert rows["tico-medium-1.0"]["gateway_key_id"] == paid
    assert rows["tico-medium-1.0"]["install_id"] == install["install_id"]
    assert rows[CLAUDE["model"]]["gateway_key_id"] is None and rows[CLAUDE["model"]]["install_id"] is None
    assert KEY not in json.dumps(rows) and KEY[3:-3] not in json.dumps(rows)


def test_the_owner_saves_the_choice_through_the_api_and_reads_it_back(api):
    from backend.tests.helpers.api import put  # noqa: F401

    view = get(api, "providers")
    assert view["presets"] == list(models_preset.PRESETS) and view["preset"] == ""
    saved = put(
        api,
        "providers",
        {
            "enabled": ["anthropic", "openai"],
            "model": CLAUDE["model"],
            "preset": models_preset.RECOMMENDED,
            "expected_revision": view["revision"],
        },
    )
    assert saved["preset"] == models_preset.RECOMMENDED
    # A save about something else keeps it.
    again = put(
        api,
        "providers",
        {"enabled": ["anthropic", "openai"], "model": CLAUDE["model"], "expected_revision": saved["revision"]},
    )
    assert again["preset"] == models_preset.RECOMMENDED
    put(
        api,
        "providers",
        {"enabled": ["anthropic"], "preset": "something-else", "expected_revision": again["revision"]},
        expected=422,
    )


@pytest.mark.parametrize(
    "gateway", ["connected", "connected, no pi", "connected, no repository", "connected, invalid settings", "none"]
)
def test_a_bot_the_gateway_runs_before_sign_in_is_not_reported_as_needing_a_login(api, monkeypatch, gateway):
    """Dev 326: with no Claude login and the Gateway connected under the recommended choice, the bot's own state, its
    model check and its chat say what runs it, never "Claude login required"; with no Gateway either, they still do.
    A computer without the Gateway's runtime, or a bot without its checkout or with settings that differ, holds the
    turn (the claim's rule), so the bot's row stays as reported."""
    from backend import readiness, views

    if gateway != "none":
        connected(api, monkeypatch)
    choose(api, models_preset.RECOMMENDED)
    on_claude(api, "ops")
    machine = runner(api)
    assign(api, machine, "ops")
    report = {
        "ready": False,
        "runtime": "claude",
        "model": CLAUDE["model"],
        "repository_present": True,
        "configuration_valid": True,
        "problems": ["Claude login required"],
        "sign_in": "missing",
    }
    if gateway == "connected, no repository":
        report = {**report, "repository_present": False, "problems": [*report["problems"], "Missing bot repository"]}
    elif gateway == "connected, invalid settings":
        report = {
            **report,
            "configuration_valid": False,
            "problems": [*report["problems"], "Configuration differs from server"],
        }
    post(
        api,
        "runners/heartbeat",
        {
            "version": "test",
            "platform": "test",
            "readiness": {
                "schema_version": 1,
                "isolated": True,
                "bots": {"ops": report},
                "runtimes": {
                    "claude": {"installed": True, "authenticated": "missing", "detail": "Claude login required"},
                    "pi": {"installed": gateway != "connected, no pi", "authenticated": "missing"},
                },
            },
        },
        token=machine["token"],
    )
    with api.app.state.store.read() as c:
        location = views.machine(c, "ops")
        can = readiness.can_run(c, "ops", "claude", model=CLAUDE["model"])
        label = views.queued_label(c, "ops", location, api.app.state.store.settings, human=True)
    said = json.dumps([location, can, label])
    if gateway == "connected":
        assert location["ready"] is True and location["readiness"]["problems"] == [], location
        assert location["readiness"]["gateway"] == "Using Tico models; sign in to Claude to use your subscription"
        assert can["can_run"] is True and can["bot_ready"] is True and not can.get("sign_in"), can
        assert "login required" not in said, said
    elif gateway in ("connected, no repository", "connected, invalid settings"):
        assert location["ready"] is False and location["readiness"]["problems"] == report["problems"], location
        assert "gateway" not in location["readiness"]
        assert can["can_run"] is True and can["gateway"], can  # the model is fine; the bot's own setup is not
    else:
        assert location["ready"] is False and location["readiness"]["problems"] == ["Claude login required"]
        assert "gateway" not in location["readiness"]
        assert can["can_run"] is False and can["sign_in"] is True and can["problem"] == "Claude login required", can
        assert label == ("Saved — Claude login required", "model_sign_in"), label


def test_a_task_turn_on_the_gateway_before_sign_in_names_the_gateways_harness_on_its_session(api, monkeypatch):
    """Acme rc.3 bug 9: the task's session link said harness `claude` for a turn the Gateway ran (pi)."""
    from backend.store import H

    connected(api, monkeypatch)
    choose(api, models_preset.RECOMMENDED)
    on_claude(api, "ops")
    with api.app.state.store.transaction() as c:
        BS.write(c, "ops", {**BS.read(c, "ops"), "session": "task"})
    machine = runner(api)
    assign(api, machine, "ops")
    readiness = {
        "schema_version": 1,
        "runtimes": {
            "claude": {"installed": True, "authenticated": "missing"},
            "pi": {"installed": True, "authenticated": "missing"},
        },
        "bots": {
            "ops": {
                "ready": False,
                "runtime": "claude",
                "model": CLAUDE["model"],
                "repository_present": True,
                "configuration_valid": True,
                "problems": ["claude is not signed in"],
            }
        },
        "isolated": True,
    }
    body = {"version": "test", "platform": "test", "readiness": readiness, "capabilities": ["task_lanes_v2"]}
    post(api, "runners/heartbeat", body, token=machine["token"])
    task = post(api, "tasks", {"owner": "ops", "title": "Check the task folder", "body": "Use only the fixture"})
    got = post(api, "jobs/claim", {"bot": "ops"}, token=machine["token"])["attempt"]
    assert (got["config"]["runtime"], got["config"]["waiting_for_sign_in"]) == ("pi", "claude")
    post(api, f"attempts/{got['id']}/started", {"thread_id": "pi-thread"}, machine["token"])
    with api.app.state.store.read() as c:
        sessions = [json.loads(link["detail"]) for link in H.task_links(c, task["id"]) if link["kind"] == "session"]
    assert [(s["harness"], s["primary"]) for s in sessions] == [("pi", True)]


def test_a_turn_the_gateway_ran_before_sign_in_is_recorded_and_health_says_what_bots_run_on(api, monkeypatch):
    """Acme rc.4 B4: on a cloud machine with no Claude or Codex sign-in every bot ran on Tico Medium, its runs said no
    fallback and Health's `on_fallback` stayed empty, so two reviewers set to different models were the same model."""
    from backend import health, hubdb
    from backend.usage_records import ran_on

    connected(api, monkeypatch)
    choose(api, models_preset.RECOMMENDED)
    on_claude(api, "ops")
    machine = runner(api)
    assign(api, machine, "ops")
    heartbeat(api, machine, "ops", signed_in=False, isolated="cloud")
    post(api, "chat/ops", {"text": "Use only the synthetic fixture"})
    got = post(api, "jobs/claim", {"bot": "ops"}, token=machine["token"])["attempt"]
    assert got["config"]["waiting_for_sign_in"] == "claude"
    post(api, f"attempts/{got['id']}/started", {"thread_id": "pi-thread"}, machine["token"])
    done = {"outcome": "completed", "last_seq": 0, "text": "Done."}
    post(api, f"attempts/{got['id']}/complete", done, machine["token"])
    with api.app.state.store.read() as c:
        assert ran_on(c, [got["id"]])[got["id"]]["fallback"] == "pi"
    found = get(api, "health")
    [row] = found["on_fallback"]
    assert (row["bot"], row["harness"], row["waiting_for_sign_in"]) == ("ops", "pi", "claude")
    assert row["set_to"] == {"runtime": "claude", "model": CLAUDE["model"]}
    # A turn recorded before the field existed (no `waiting_for_sign_in` in its result) says nothing either way: its bot
    # does not carry the field, and it is not on the fallback.
    with api.app.state.store.transaction() as c:
        old = dict(c.execute("SELECT * FROM attempts WHERE id=?", (got["id"],)).fetchone())
        stamp = hubdb.now()
        old.update(
            id="pre-upgrade",
            token_hash="pre-upgrade",
            job_id=None,
            bot_id="cpo",
            state="completed",
            created_at=stamp,
            started_at=stamp,
            finished_at=stamp,
            result=json.dumps({"model": "gpt-6-luna"}),
        )
        c.execute(f"INSERT INTO attempts({','.join(old)}) VALUES({','.join('?' * len(old))})", list(old.values()))
    with api.app.state.store.read() as c:
        on_now, _, carrying = health._fallbacks(c, api.app.state.store.settings)
    assert [r["bot"] for r in on_now] == ["ops"] and carrying == {"ops"}
    check = next(x for x in found["checks"] if x["id"] == "on_fallback")
    assert check["status"] == "info" and check["summary"] == row["line"]
    assert "claude-opus-5-5" in row["line"] and "no Claude subscription" in row["line"]

    # Every bot whose turns carry the field ran on the Gateway for want of a sign-in: one line, not one a bot.
    with api.app.state.store.transaction() as c:
        BS.write(c, "cpo", {**BS.read(c, "cpo"), "runtime": "codex", "harness": "codex", "model": "gpt-6-luna"})
    gateway = {"harness": "pi", "model": "tico-medium-1.0", "changed_at": None}
    rows = [
        {**gateway, "bot": "ops", "waiting_for_sign_in": "claude"},
        {**gateway, "bot": "cpo", "waiting_for_sign_in": "codex"},
    ]
    settings = api.app.state.store.settings
    with api.app.state.store.read() as c:
        one = health._fallback_lines(c, settings, [dict(r) for r in rows], {"ops", "cpo"})
        # A third bot whose turns carry the field but whose latest run is not on the Gateway blocks the one line.
        each = health._fallback_lines(c, settings, listed := [dict(r) for r in rows], {"ops", "cpo", "pipe"})
    assert "Tico Medium" in one and "Claude or Codex" in one and "gpt-6-luna" not in one
    assert each == " ".join(row["line"] for row in listed) and "gpt-6-luna" in each
    # A bot whose turns predate the field and whose own hop ran it elsewhere is not in the group, and keeps its line.
    hop = [*rows, {"bot": "pipe", "harness": "codex", "model": None, "waiting_for_sign_in": None, "changed_at": None}]
    with api.app.state.store.read() as c:
        text = health._fallback_lines(c, settings, listed := [dict(r) for r in hop], {"ops", "cpo"})
        ops = health._bot_name(c, "ops")
    assert text.startswith(ops) and text.endswith(listed[-1]["line"])


def test_health_reads_every_recent_turn_whatever_its_result_and_the_newest_written_of_two_at_one_moment(api):
    """Health's fallback line reads recent turns from an index of their fields (attempts_recent_runs). A turn whose
    result is not JSON, as an older runner left some, is still written and read, with no fields rather than an error;
    of two turns that finished at the same moment the one written last is the bot's latest."""
    from backend import health, hubdb

    stamp, earlier = hubdb.now(), hubdb.shift(hubdb.now(), minutes=-5)
    turns = [
        ("ops", earlier, {"fallback": "codex"}),
        ("ops", stamp, {"fallback": "codex"}),
        ("ops", stamp, {"model": "claude-opus-5-5"}),  # written last: ops's latest turn ran on what it is set to
        ("cpo", earlier, {"fallback": "pi"}),
        ("cpo", stamp, ""),
        ("pipe", stamp, {"fallback": "pi"}),
    ]
    with api.app.state.store.transaction() as c:
        for n, (bot, at, result) in enumerate(turns):
            c.execute(
                "INSERT INTO attempts(id,bot_id,state,created_at,started_at,finished_at,result) "
                "VALUES(?,?,'completed',?,?,?,?)",
                (f"turn-{n}", bot, at, at, at, json.dumps(result) if result else result),
            )
    with api.app.state.store.read() as c:
        on, _, carrying = health._fallbacks(c, api.app.state.store.settings)
    assert [(r["bot"], r["harness"]) for r in on] == [("pipe", "pi")] and carrying == set()


def test_the_one_fallback_line_names_its_bots_when_a_healthy_bot_also_ran(api, monkeypatch):
    """Source audit H04: two bots ran on the Gateway for want of a sign-in and a third ran on what it is set to. A
    healthy turn carries no `waiting_for_sign_in`, so the third bot is not counted, and the one line must name the two
    bots it covers rather than say every bot runs on the Gateway."""
    from backend import health, hubdb

    connected(api, monkeypatch)
    choose(api, models_preset.RECOMMENDED)
    on_claude(api, "ops")
    machine = runner(api)
    assign(api, machine, "ops")
    heartbeat(api, machine, "ops", signed_in=False, isolated="cloud")
    post(api, "chat/ops", {"text": "Use only the synthetic fixture"})
    got = post(api, "jobs/claim", {"bot": "ops"}, token=machine["token"])["attempt"]
    with api.app.state.store.transaction() as c:
        template = dict(c.execute("SELECT * FROM attempts WHERE id=?", (got["id"],)).fetchone())
        stamp = hubdb.now()
        runs = {
            "ops": {"model": "tico-medium-1.0", "waiting_for_sign_in": "claude"},
            "cpo": {"model": "tico-medium-1.0", "waiting_for_sign_in": "codex"},
            "pipe": {"model": "claude-opus-5-5"},
        }
        for bot, result in runs.items():
            row = {
                **template,
                "id": f"run-{bot}",
                "token_hash": f"run-{bot}",
                "job_id": None,
                "bot_id": bot,
                "state": "completed",
                "created_at": stamp,
                "started_at": stamp,
                "finished_at": stamp,
                "result": json.dumps(result),
                "usage_model": result["model"],
            }
            c.execute(f"INSERT INTO attempts({','.join(row)}) VALUES({','.join('?' * len(row))})", list(row.values()))
    settings = api.app.state.store.settings
    with api.app.state.store.read() as c:
        on, _, carrying = health._fallbacks(c, api.app.state.store.settings)
        text = health._fallback_lines(c, settings, on, carrying)
        names = [health._bot_name(c, bot) for bot in ("ops", "cpo", "pipe")]
    assert sorted(r["bot"] for r in on) == ["cpo", "ops"] and carrying == {"cpo", "ops"}
    assert not text.startswith("Every bot")
    assert names[0] in text and names[1] in text and names[2] not in text
    assert "Tico Medium" in text and "Claude or Codex" in text
    # Past five bots the line names five and counts the rest.
    many = [{**on[0], "bot": f"bot-{n}"} for n in range(7)]
    with api.app.state.store.read() as c:
        text = health._fallback_lines(c, settings, many, {row["bot"] for row in many})
    assert "bot-4" in text and "bot-5" not in text and "2 more" in text


def test_a_setup_drafts_work_is_never_handed_out_on_the_gateway(api, monkeypatch):
    """A task made from a setup draft (backend/setup_drafts.py), approved, for a bot on the company default under the
    recommended choice: before its computer is signed in the claim hands nothing out (the Gateway turn it would hand any
    other job) and the job stays queued; signed in, the turn runs on the plan with no Gateway fallback."""
    from backend import setup_drafts
    from backend.gateway_connection import is_tico
    from backend.store import H

    connected(api, monkeypatch)
    choose(api, models_preset.RECOMMENDED)
    with api.app.state.store.transaction() as c:
        own = BS.read(c, "ops")
        BS.write(c, "ops", {k: v for k, v in own.items() if k not in ("runtime", "harness", "model", "fallback")})
    machine = runner(api)
    assign(api, machine, "ops")
    heartbeat(api, machine, "ops", signed_in=False, isolated=True)
    with api.app.state.store.transaction() as c:
        task = H.task_create(c, "human:ana", "Send the welcome email", "", "bot:ops", lint=False)
        setup_drafts.hold(c, task["id"], "ops", "human:ana", "email", setup_drafts.APPROVED)
    assert post(api, "jobs/claim", {"bot": "ops"}, token=machine["token"])["attempt"] is None
    with api.app.state.store.read() as c:
        assert {r[0] for r in c.execute("SELECT state FROM jobs WHERE bot_id='ops'")} == {"queued"}
    heartbeat(api, machine, "ops", signed_in=True, isolated=True)
    got = post(api, "jobs/claim", {"bot": "ops"}, token=machine["token"])["attempt"]
    assert got and got["config"]["model"] == CLAUDE["model"] and not got.get("gateway")
    assert "gateway_fallback" not in got["config"]
    assert not is_tico((got["config"].get("fallback") or {}).get("model"))


TICO_MODEL = "tico-medium-1.0"


def tico_rows(api):
    return [row for row in get(api, "models")["models"] if row.get("provider") == "tico"]


def everyone_on_claude(api):
    with api.app.state.store.read() as c:
        bots = [row[0] for row in c.execute("SELECT id FROM bots")]
    for bot in bots:
        on_claude(api, bot)


def test_a_company_on_its_own_models_is_not_offered_tico_models_even_with_agent_tools_connected(api, monkeypatch):
    connected(api, monkeypatch)
    choose(api, "subscriptions")
    everyone_on_claude(api)
    rows = tico_rows(api)
    assert rows and not any(row["served"] for row in rows)
    others = [row for row in get(api, "models")["models"] if row.get("provider") == "anthropic"]
    assert others and any(row["served"] for row in others)


@pytest.mark.parametrize("where", ["model", "fallback", "task_model", "check_models", "preset", "computer"])
def test_a_company_already_on_a_tico_model_keeps_seeing_them_until_it_switches_away(api, monkeypatch, where):
    connected(api, monkeypatch)
    choose(api, "subscriptions")
    everyone_on_claude(api)
    machine = runner(api)

    def put(on):
        if where == "preset":
            choose(api, models_preset.RECOMMENDED if on else "subscriptions")
        elif where == "check_models":
            with api.app.state.store.transaction() as c:
                record = providers.load(c, api.app.state.store.settings)
                change = {
                    **{key: record[key] for key in ("enabled", "runtime", "model")},
                    "check_models": [TICO_MODEL] if on else [],
                    "expected_revision": record["revision"],
                }
                providers.save(c, "human:ana", change, "2026-10-19T00:00:00Z")
        elif where == "computer":
            with api.app.state.store.transaction() as c:
                c.execute("UPDATE runners SET gateway_fallback=? WHERE id=?", (int(on), machine["runner_id"]))
        elif not on:
            on_claude(api, "ops")
            with api.app.state.store.transaction() as c:
                BS.write(c, "ops", {k: v for k, v in BS.read(c, "ops").items() if k != "task_model"})
        elif where == "model":
            put_bot_on(api, "ops", TICO_MODEL)
        else:
            with api.app.state.store.transaction() as c:
                own = BS.read(c, "ops")
                BS.write(c, "ops", {**own, where: {"runtime": "pi", "harness": "pi", "model": TICO_MODEL}})

    assert not any(row["served"] for row in tico_rows(api))
    put(True)
    assert any(row["served"] for row in tico_rows(api))
    put(False)
    assert not any(row["served"] for row in tico_rows(api))


def test_a_company_with_only_agent_tools_has_to_connect_its_own_ai(api, monkeypatch):
    connected(api, monkeypatch)
    with api.app.state.store.transaction() as c:
        settings = api.app.state.store.settings

        def put(preset):
            record = providers.load(c, settings)
            change = {"enabled": [], "preset": preset, "expected_revision": record["revision"]}
            providers.save(c, "human:ana", change, "2026-12-30T00:00:00Z")
            return providers.load(c, settings)

        for preset in ("subscriptions", "own-keys"):
            record = put(preset)
            assert record["enabled"] == ["tico"] and not record["model"]
            with pytest.raises(providers.NoProvider):
                providers.resolve(record)
            # A Tico model somebody named still runs.
            assert providers.resolve(record, {"model": TICO_MODEL}) == ("pi", TICO_MODEL)
        # A company from before the models choice keeps what it runs on.
        assert providers.gateway_model(providers.resolve({**record, "preset": ""})[1])


def test_inbox_summaries_offer_tico_models_only_to_a_company_already_on_them(api, monkeypatch):
    connected(api, monkeypatch)
    choose(api, "subscriptions")
    everyone_on_claude(api)
    assert all(pool["id"] != "default" for pool in get(api, "inbox/rules")["rewrite_pools"])
    choose(api, models_preset.RECOMMENDED)
    assert any(pool["id"] == "default" for pool in get(api, "inbox/rules")["rewrite_pools"])
