"""Personal subscription pool Inbox rewrite dispatch, pool-first choices, and runner broker tests.

Guards:
- Pool-first choices: `"<viewer name>'s pool"` (`claude-plan` historical id) offered iff `has_plan` across connected
  Claude/Codex/Antigravity plans, `'Tico AI Gateway'` (`default`), `'Your API keys'` (`human:<id>`), `'Company API
  keys'` (`company`), and separated `'Server API keys'` (`server-env`) with Claude Haiku first when connected; legacy
  saved `default` settings (Gateway and direct env) preserved without silent routing changes.
- End-to-end subscription dispatch via real `backend/inbox_plans.py`, `claude_login._tell`, `runner-claude-logins`
  optional `inbox_rewrites` flag (omitted on idle polls / ineligible runners), `/runner-inbox-rewrites/claim`, and
  `/runner-inbox-rewrites/complete` (runner-only auth, zero request receipts, zero DB secrets/prompts).
- Strict pre-claim and on-completion rechecks (viewer permissions, config/opt-out, source version/digest, runner
  eligibility), atomic no-duplicate claim, claiming-runner completion binding, no writes on stale.
- Failure, abstain, secret-bearing, malformed, fenced JSON, and >4096-byte completions.
- Per-viewer rate limit counting and release on cancel/expiry, zero Gateway spend or HTTP fallback from `claude-plan`,
  no worker starvation for regular Gateway/API-key jobs, bounded queues, and deterministic timeout cleanup.
Fictional people only: ana, ben, cara. Synthetic keys and tokens only.
"""

import json
import sqlite3
import threading

import pytest

from clients import judge as J

from backend import claude_login
from backend import decide_groups as DG
from backend import hubdb as H
from backend import inbox, judge, limits, plan_exits, runner_online
from backend import inbox_cache as C
from backend import inbox_rewrite as RW
from backend import pool_prompt as IP
from backend import pool_prompt as JOBS
from backend.tests.helpers.api import get, post, put, runner
from backend.tests.helpers.claude_login import access, full, refresh
from backend.tests.helpers.credentials import setup as setup_vault
from backend.tests.helpers.inbox_cache import FakeDecide
from backend.tests.helpers.model_subscriptions import codex_file
from backend.tests.helpers.thread_seed import members_thread, say
from backend.tests.slug_ids import bot_ids_are_their_slugs  # noqa: F401 - autouse pytest fixture

ANA, BEN, CARA = "human:ana", "human:ben", "human:cara"
SYNTHETIC_GATEWAY_KEY = "tgw_synthetic_test_key_000000000000"
SYNTHETIC_TYPESAFE_KEY = "ts_synthetic_test_key_000000000000"
SYNTHETIC_ANTHROPIC_KEY = "sk-ant-api03-synthetic-test-key-000000000000"
AGY_VALUE = json.dumps(
    {"token": {"access_token": "ya29.synthetic-access-token-0123456789", "expiry": "2099-01-01T00:00:00Z"}}
)
FULL_CAPS = [
    "model_subscriptions_v1",
    "model_sign_out_v1",
    "model_connect_v1",
    "claude_login_v1",
    "attempt_credentials_v1",
    "inbox_rewrites_v1",
]
V2_CAPS = [*FULL_CAPS, "inbox_rewrites_v2", "antigravity_acp_v1", "model_exit_codex_v1"]


class ClarityDecide(FakeDecide):
    def __init__(self):
        super().__init__()
        self.clarity_map: dict[str, tuple[str, float]] = {}

    def __call__(self, state, questions, label=None):
        result = super().__call__(state, questions, label)
        parts = DG.split(state, questions)
        items = [(one, mine) for _, one, mine in parts] if parts else [(state, {q: q for q in questions})]
        for one, mine in items:
            title = one["item"].get("title") or one["item"].get("subject")
            if title in self.clarity_map and "clarity" in mine:
                choice, conf = self.clarity_map[title]
                result["answers"][mine["clarity"]] = {"choice": choice, "confidence": conf}
        return result


@pytest.fixture
def env(api, monkeypatch):
    C.CACHE.clear()
    RW.CACHE.clear()
    JOBS.clear()
    decide = ClarityDecide()
    monkeypatch.setattr(judge, "primary_engine", lambda settings, store=None, vault=None: decide)
    yield decide
    if decide.gate is not None:
        decide.gate.set()
    assert C.idle(10)
    assert RW.idle(10)
    JOBS.clear()
    C.CACHE.clear()
    RW.CACHE.clear()


def _connect_gateway(api, monkeypatch):
    """Agent Tools connected, at a company already on Tico models: no other is offered them."""
    monkeypatch.setattr("backend.gateway_page.in_use", lambda *a, **k: True)
    monkeypatch.setattr(api.app.state.store.settings, "gateway_key", SYNTHETIC_GATEWAY_KEY)
    monkeypatch.setattr(
        api.app.state.store.settings, "gateway_url", "https://gateway.acme.example/v1/gateway/decisions"
    )


def _connect_typesafe(api, monkeypatch):
    monkeypatch.setattr(api.app.state.store.settings, "typesafe_api_key", SYNTHETIC_TYPESAFE_KEY)


def _online_personal_runner(
    api,
    *,
    operator: str,
    label: str = "Laptop",
    caps=FULL_CAPS,
    runtimes=None,
    harnesses=None,
):
    m = runner(api, operator=operator, label=label)
    readiness = {
        "schema_version": 1,
        "runtimes": runtimes if runtimes is not None else {"claude": {"installed": True, "authenticated": "missing"}},
        "bots": {},
    }
    if harnesses is not None:
        readiness["harnesses"] = harnesses
    post(
        api,
        "runners/heartbeat",
        {"version": "test", "platform": "linux", "capabilities": list(caps), "readiness": readiness},
        token=m["token"],
    )
    return m


def _connect_antigravity_plan(api, runner_info, *, token: str):
    login = post(api, "model-subscriptions/connect", {"kind": "antigravity_login"}, token=token)
    done = post(api, f"runner-logins/{login['id']}/subscription", {"value": AGY_VALUE}, runner_info["token"])
    assert done["state"] == "done"
    with api.app.state.store.read() as c:
        row = c.execute(
            "SELECT id FROM model_subscriptions WHERE kind='antigravity_login' ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
    return str(row["id"])


def _add_personal_claude_plan(api, *, token: str, email: str, n: int = 1, name: str = "Claude plan"):
    return post(
        api,
        "model-subscriptions",
        {"name": name, "kind": "claude_login", "secret": full(email, n=n)},
        token=token,
    )


def _add_api_key(
    api, *, token: str, kind: str = "anthropic_key", secret: str = SYNTHETIC_ANTHROPIC_KEY, name: str = "API"
):
    return post(api, "model-subscriptions", {"name": name, "kind": kind, "secret": secret}, token=token)


def _poll(api, m):
    return post(api, "runner-claude-logins", {"live": []}, m["token"])


def _persisted_rewrites(api, person: str | None = None) -> list[tuple]:
    with api.app.state.store.read() as c:
        if person is None:
            return [
                tuple(r) for r in c.execute("SELECT person_id, item_ref, ask, context FROM inbox_rewrites").fetchall()
            ]
        return [
            tuple(r)
            for r in c.execute(
                "SELECT person_id, item_ref, ask, context FROM inbox_rewrites WHERE person_id=?", (person,)
            ).fetchall()
        ]


def _claim(api, m, expected: int = 200, *, legacy: bool = False):
    path = "runner-inbox-rewrites/claim" if legacy else "runner-pool-prompts/claim"
    return post(api, path, {}, m["token"], expected=expected)


def _complete(api, m, job_id: str, result: str | None, expected: int = 200, *, legacy: bool = False):
    path = "runner-inbox-rewrites/complete" if legacy else "runner-pool-prompts/complete"
    return post(api, path, {"id": job_id, "result": result}, m["token"], expected=expected)


def _enqueue_rewrite(store, auth, who, person, cfg, cand, key, runner_ids, taken):
    return JOBS.enqueue(
        store,
        person=person,
        model=cfg["model"],
        key=key,
        runner_ids=runner_ids,
        taken=taken,
        hooks=RW._plan_hooks(auth, who, person, cfg, cand, key),
        status_scope=RW._status_scope_of(key),
        max_per_person=RW.MAX_ITEMS_PER_READ,
    )


def _wake_count(api, runner_id: str) -> int:
    with api.app.state.store.read() as c:
        return int(
            c.execute(
                "SELECT count(*) FROM changes WHERE topic='runner' AND kind='subscription_refresh' AND subject_id=?",
                (runner_id,),
            ).fetchone()[0]
        )


def _anywhere(api, needle: str) -> list[str]:
    found: list[str] = []
    with api.app.state.store.read() as c:
        for (table,) in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE '%_fts%'"):
            for row in c.execute(f'SELECT * FROM "{table}"').fetchall():
                if needle in " ".join(str(v) for v in tuple(row)):
                    found.append(table)
    return found


def test_pool_first_choices_server_env_separation_and_legacy_default_preserved(api, monkeypatch):
    setup_vault(api)
    _connect_typesafe(api, monkeypatch)

    # Fresh state: no plan, no gateway, no API keys, no server env -> empty pools & models.
    initial = get(api, "inbox/rules", token="ben-test")
    assert initial["rewrite_pools"] == []
    assert initial["rewrite_models"] == []

    # Add Ben's personal Claude subscription (even with no runner online yet, has_plan is True).
    _add_personal_claude_plan(api, token="ben-test", email="ben@acme.example", n=1)
    ben_plan_only = get(api, "inbox/rules", token="ben-test")
    assert ben_plan_only["rewrite_pools"] == [{"id": IP.PLAN_POOL, "name": "Ben's pool"}]
    assert ben_plan_only["rewrite_models"][0]["id"] == "claude-haiku-5-5"
    assert all(m["pools"] == [IP.PLAN_POOL] and m.get("runtime") == "claude" for m in ben_plan_only["rewrite_models"])

    # Ana does not see Ben's personal subscription pool and cannot select it.
    ana_empty = get(api, "inbox/rules", token="ana-test")
    assert ana_empty["rewrite_pools"] == []
    put(
        api,
        "inbox/rules",
        {"rewrite": {"enabled": True, "pool": IP.PLAN_POOL, "model": "claude-haiku-5-5"}},
        token="ana-test",
        expected=422,
    )

    # Connect Gateway, add personal Anthropic key for Ben, unowned company OpenAI key, and server env Anthropic key.
    _connect_gateway(api, monkeypatch)
    _add_api_key(api, token="ben-test", kind="anthropic_key", name="Ben Anthropic")
    company_sub = _add_api_key(
        api,
        token="ana-test",
        kind="openai_key",
        secret="sk-proj-synthetic-company-key-000000000000",
        name="Company OpenAI",
    )
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE model_subscriptions SET owner_id='' WHERE id=?", (company_sub["id"],))
    monkeypatch.setenv("ANTHROPIC_API_KEY", SYNTHETIC_ANTHROPIC_KEY)

    ben_all = get(api, "inbox/rules", token="ben-test")
    assert ben_all["rewrite_pools"] == [
        {"id": IP.PLAN_POOL, "name": "Ben's pool"},
        {"id": RW.DEFAULT_POOL, "name": "Tico models"},
        {"id": BEN, "name": "Your API keys"},
        {"id": RW.COMPANY_POOL, "name": "Company API keys"},
        {"id": RW.ENV_POOL, "name": "Server API keys"},
    ]
    by_id = {m["id"]: m for m in ben_all["rewrite_models"]}
    assert by_id["tico-low-1.0"]["pools"] == [RW.DEFAULT_POOL]
    assert "runtime" not in by_id["tico-low-1.0"]
    assert by_id["claude-haiku-5-5"]["pools"] == [IP.PLAN_POOL, BEN, RW.ENV_POOL]
    assert by_id["claude-haiku-5-5"]["runtime"] == "claude"
    assert RW.DEFAULT_POOL not in by_id["claude-haiku-5-5"]["pools"]
    assert "runtime" not in by_id["gpt-6-luna"]

    ana_all = get(api, "inbox/rules", token="ana-test")
    assert ana_all["rewrite_pools"] == [
        {"id": RW.DEFAULT_POOL, "name": "Tico models"},
        {"id": RW.COMPANY_POOL, "name": "Company API keys"},
        {"id": RW.ENV_POOL, "name": "Server API keys"},
    ]
    assert all("runtime" not in m for m in ana_all["rewrite_models"])
    # Non-admin Cara sees Gateway and Server API keys only (no Ben plan, no Ben personal keys, no company keys).
    cara_all = get(api, "inbox/rules", token="cara-test")
    assert cara_all["rewrite_pools"] == [
        {"id": RW.DEFAULT_POOL, "name": "Tico models"},
        {"id": RW.ENV_POOL, "name": "Server API keys"},
    ]
    assert all("runtime" not in m for m in cara_all["rewrite_models"])

    # Validation enforces pool-specific model compatibility.
    put(
        api,
        "inbox/rules",
        {"rewrite": {"enabled": True, "pool": IP.PLAN_POOL, "model": "tico-low-1.0"}},
        token="ben-test",
        expected=422,
    )
    put(
        api,
        "inbox/rules",
        {"rewrite": {"enabled": True, "pool": IP.PLAN_POOL, "model": "gpt-6-luna"}},
        token="ben-test",
        expected=422,
    )
    put(
        api,
        "inbox/rules",
        {"rewrite": {"enabled": True, "pool": RW.ENV_POOL, "model": "tico-low-1.0"}},
        token="ben-test",
        expected=422,
    )
    put(
        api,
        "inbox/rules",
        {"rewrite": {"enabled": True, "pool": RW.DEFAULT_POOL, "model": "claude-haiku-5-5"}},
        token="ben-test",
        expected=422,
    )
    saved_env = put(
        api,
        "inbox/rules",
        {"rewrite": {"enabled": True, "pool": RW.ENV_POOL, "model": "claude-haiku-5-5"}},
        token="ben-test",
    )
    assert saved_env["rewrite"] == {"enabled": True, "model": "claude-haiku-5-5", "pool": RW.ENV_POOL}

    # Legacy saved `default` + direct server-env model is preserved on read/rules edit and still routes via server env
    # (never silently switched to Gateway, vault key, or Claude plan).
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO preferences(actor,key,value,updated_at) VALUES(?,?,?,?) "
            "ON CONFLICT(actor,key) DO UPDATE SET value=excluded.value",
            (
                CARA,
                "inbox.rules",
                json.dumps(
                    {
                        "text": "Hide promos.",
                        "previous": None,
                        "rewrite": {"enabled": True, "model": "claude-haiku-5-5", "pool": "default"},
                    }
                ),
                H.now(),
            ),
        )
    assert get(api, "inbox/rules", token="cara-test")["rewrite"] == {
        "enabled": True,
        "model": "claude-haiku-5-5",
        "pool": RW.ENV_POOL,
    }
    rules_only = put(api, "inbox/rules", {"rules": "Hide promos and ads."}, token="cara-test")
    assert rules_only["rewrite"] == {"enabled": True, "model": "claude-haiku-5-5", "pool": RW.ENV_POOL}

    routed: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        J,
        "llm_writer",
        lambda provider, api_key, model, timeout=None, opener=None: (
            routed.append((provider, api_key, model)) or (lambda s, u: J.Written({"ask": "Ok?"}, {}))
        ),
    )
    with api.app.state.store.read() as c:
        cara_who = api.app.state.auth.identity_for_actor(c, CARA)
        # Strict pool/model routing: `default` pool never silently routes a non-Gateway model;
        # normalized `server-env` routes directly via the server env key.
        assert (
            RW.writer_for_choice(
                api.app.state.store,
                c,
                api.app.state.auth,
                cara_who,
                "default",
                "claude-haiku-5-5",
                vault=api.app.state.vault,
            )
            is None
        )
        assert routed == []
        env_writer = RW.writer_for_choice(
            api.app.state.store,
            c,
            api.app.state.auth,
            cara_who,
            RW.ENV_POOL,
            "claude-haiku-5-5",
            vault=api.app.state.vault,
        )
        assert env_writer is not None
        assert routed == [("anthropic", SYNTHETIC_ANTHROPIC_KEY, "claude-haiku-5-5")]
        # Plan pool NEVER resolves an HTTP writer.
        ben_who = api.app.state.auth.identity_for_actor(c, BEN)
        assert (
            RW.writer_for_choice(
                api.app.state.store,
                c,
                api.app.state.auth,
                ben_who,
                IP.PLAN_POOL,
                "claude-haiku-5-5",
                vault=api.app.state.vault,
            )
            is None
        )


def test_subscription_dispatch_end_to_end_runner_protocol_and_security(api, env, monkeypatch):
    setup_vault(api)
    _connect_typesafe(api, monkeypatch)
    _add_personal_claude_plan(api, token="ben-test", email="ben@acme.example", n=11)
    ben_box = _online_personal_runner(api, operator="ben", label="Ben Mac")
    ana_box = _online_personal_runner(api, operator="ana", label="Ana Mac")

    enabled = put(
        api,
        "inbox/rules",
        {"rewrite": {"enabled": True, "pool": IP.PLAN_POOL, "model": "claude-haiku-5-5"}},
        token="ben-test",
    )
    assert enabled["rewrite"] == {"enabled": True, "model": "claude-haiku-5-5", "pool": IP.PLAN_POOL}

    # Idle poll omits `inbox_rewrites` completely.
    idle_poll = _poll(api, ben_box)
    assert "inbox_rewrites" not in idle_poll
    assert _claim(api, ben_box) == {}

    # Seed one unclear thread and one clear thread.
    buried_tid = members_thread(api, members=(ANA, BEN, CARA), title="Vendor SLA renewal")
    say(
        api,
        buried_tid,
        "Long procurement background notes — @ben @ana can you sign off on the 12-month exit clause by Friday?",
        actor=CARA,
    )

    # Guard: HTTP writers and Gateway metering must NEVER be called for `claude-plan`.
    monkeypatch.setattr(RW, "writer_for_choice", lambda *a, **k: pytest.fail("HTTP writer called for claude-plan"))

    with api.app.state.store.read() as c:
        wakes_before = c.execute(
            "SELECT count(*) FROM changes WHERE topic='runner' AND kind='subscription_refresh' AND subject_id=?",
            (ben_box["runner_id"],),
        ).fetchone()[0]

    first = get(api, "inbox", token="ben-test")
    assert C.idle(10) and RW.idle(10)
    assert "rewrite" not in next(it for it in first["items"] if it["title"] == "Vendor SLA renewal")

    # Worker woke Ben's eligible runner via `claude_login._tell` and left zero Gateway charges or DB secrets/prompts.
    with api.app.state.store.read() as c:
        wakes_after = c.execute(
            "SELECT count(*) FROM changes WHERE topic='runner' AND kind='subscription_refresh' AND subject_id=?",
            (ben_box["runner_id"],),
        ).fetchone()[0]
        spend_rows = c.execute(
            "SELECT count(*) FROM events WHERE action=? AND target=?",
            (judge.SPEND_ACTION, RW.REWRITE_LABEL),
        ).fetchone()[0]
    assert wakes_after == wakes_before + 1
    assert spend_rows == 0
    assert judge._RESERVED[0] == 0.0
    assert _anywhere(api, access(11)) == []
    assert _anywhere(api, refresh(11)) == []
    assert _anywhere(api, RW.SUMMARY_PROMPT) == []

    # Only Ben's eligible runner sees `pool_prompts=True` (and legacy `inbox_rewrites=True`) on poll; Ana's runner does not.
    ben_poll = _poll(api, ben_box)
    assert ben_poll.get("pool_prompts") is True and ben_poll.get("inbox_rewrites") is True
    ana_poll = _poll(api, ana_box)
    assert "pool_prompts" not in ana_poll and "inbox_rewrites" not in ana_poll
    assert _claim(api, ana_box) == {}
    assert _claim(api, ana_box, legacy=True) == {}

    # Non-runner human tokens are refused on both canonical and legacy pool-prompt endpoints.
    post(api, "runner-pool-prompts/claim", {}, token="ben-test", expected=403)
    post(api, "runner-pool-prompts/complete", {"id": "fake", "result": None}, token="ben-test", expected=403)
    post(api, "runner-inbox-rewrites/claim", {}, token="ben-test", expected=403)
    post(api, "runner-inbox-rewrites/complete", {"id": "fake", "result": None}, token="ben-test", expected=403)

    # Claim returns exact protocol job payload with single-turn Claude subscription (no refresh token!).
    claimed = _claim(api, ben_box)
    job = claimed["job"]
    assert isinstance(job["id"], str) and job["id"]
    assert job["model"] == "claude-haiku-5-5"
    assert job["system"] == RW.SUMMARY_PROMPT
    source_obj = json.loads(job["source"])
    assert source_obj["title"] == "Vendor SLA renewal"
    sub = job["subscription"]
    assert sub["runtime"] == "claude"
    assert sub["kind"] == "claude_login"
    assert access(11) in sub["value"]
    assert refresh(11) not in sub["value"]

    # Never duplicate claim, and poll stops advertising once claimed.
    assert _claim(api, ben_box) == {}
    assert "inbox_rewrites" not in _poll(api, ben_box)

    # Wrong runner attempting to complete Ben's job is ignored and leaves Ben's job intact.
    assert _complete(api, ana_box, job["id"], '{"ask": "Spoofed?"}') == {}
    assert "rewrite" not in next(
        it for it in get(api, "inbox", token="ben-test")["items"] if it["title"] == "Vendor SLA renewal"
    )

    # Claiming runner completes with fenced JSON result -> cache lands and next Inbox read attaches rewrite.
    fenced = '```json\n{"ask": "Sign off on the 12-month exit clause by Friday?", "context": "Procurement finished review."}\n```'
    assert _complete(api, ben_box, job["id"], fenced) == {}
    # Duplicate completion is an idempotent no-op.
    assert _complete(api, ben_box, job["id"], '{"ask": "Duplicate?"}') == {}

    second = get(api, "inbox", token="ben-test")
    card = next(it for it in second["items"] if it["title"] == "Vendor SLA renewal")
    assert card["rewrite"] == {
        "ask": "Sign off on the 12-month exit clause by Friday?",
        "context": "Procurement finished review.",
    }

    # Cache isolation: Ana never sees Ben's rewrite.
    ana_card = next(it for it in get(api, "inbox", token="ana-test")["items"] if it["title"] == "Vendor SLA renewal")
    assert "rewrite" not in ana_card

    # No request receipts (`idempotency`) stored for canonical or legacy runner claim/complete.
    with api.app.state.store.read() as c:
        receipts = c.execute(
            "SELECT count(*) FROM idempotency "
            "WHERE operation LIKE '%runner-pool-prompts%' OR operation LIKE '%runner-inbox-rewrites%'"
        ).fetchone()[0]
    assert receipts == 0


def test_no_fallback_ever_from_plan_and_no_starvation_of_regular_jobs(api, env, monkeypatch):
    setup_vault(api)
    _connect_gateway(api, monkeypatch)
    _add_personal_claude_plan(api, token="ben-test", email="ben@acme.example", n=21)
    _add_api_key(api, token="ben-test", kind="anthropic_key", name="Ben API")

    put(
        api,
        "inbox/rules",
        {"rewrite": {"enabled": True, "pool": IP.PLAN_POOL, "model": "claude-haiku-5-5"}},
        token="ben-test",
    )
    put(
        api,
        "inbox/rules",
        {"rewrite": {"enabled": True, "pool": RW.DEFAULT_POOL, "model": "tico-low-1.0"}},
        token="ana-test",
    )

    # 1. Ben has NO online runner -> zero fallback to Gateway or Ben's API key, zero rate-limit spent.
    tid_no_runner = members_thread(api, members=(ANA, BEN), title="No runner item")
    say(api, tid_no_runner, "@ben can we defer the migration?", actor=ANA)
    env.clarity_map["No runner item"] = ("buried", 0.9)

    writer_calls: list[tuple[str, str, str]] = []

    def fake_writer(store, c, auth, who, pool, model, **kw):
        def write(system, user):
            writer_calls.append((str(who.actor), pool, model))
            return J.Written({"ask": "Defer the migration?"}, {"input_tokens": 50, "output_tokens": 10})

        setattr(write, "model", model)
        return write

    monkeypatch.setattr(RW, "writer_for_choice", fake_writer)

    get(api, "inbox", token="ben-test")
    assert C.idle(10) and RW.idle(10)
    assert writer_calls == []
    with api.app.state.store.read() as c:
        assert limits.over(c, f"inbox:{BEN}", RW.REWRITE_LIMIT_ACTION, at=limits.clock_ms()) == []
        ben_calls = c.execute(
            "SELECT count(*) FROM limit_hits WHERE scope=? AND action=?",
            (f"inbox:{BEN}", RW.REWRITE_LIMIT_ACTION),
        ).fetchone()[0]
    assert ben_calls == 0

    # 2. Bring Ben's runner online and enqueue multiple unclaimed `claude-plan` jobs (more than WORKERS=2):
    # regular Gateway rewrites for Ana must still complete immediately with zero starvation!
    ben_box = _online_personal_runner(api, operator="ben", label="Ben Laptop")
    for i in range(4):
        title = f"Pending plan item {i}"
        tid = members_thread(api, members=(ANA, BEN), title=title)
        say(api, tid, f"@ben @ana please confirm item {i}?", actor=CARA)
        env.clarity_map[title] = ("buried", 0.9)

    get(api, "inbox", token="ben-test")
    assert C.idle(10) and RW.idle(10)
    assert JOBS.pending_for(api.app.state.store, BEN) == 5
    assert _poll(api, ben_box).get("inbox_rewrites") is True

    # Ana's regular Gateway rewrites execute immediately even while Ben's 5 plan jobs sit unclaimed.
    get(api, "inbox", token="ana-test")
    assert C.idle(10) and RW.idle(10)
    assert len(writer_calls) == 4
    assert all(actor == ANA and pool == RW.DEFAULT_POOL for actor, pool, _ in writer_calls)
    ana_after = get(api, "inbox", token="ana-test")
    assert sum(1 for it in ana_after["items"] if "rewrite" in it) == 4


def test_stale_version_opt_out_permission_and_eligibility_rechecks(api, env, monkeypatch):
    setup_vault(api)
    _connect_typesafe(api, monkeypatch)
    _add_personal_claude_plan(api, token="ben-test", email="ben@acme.example", n=31)
    ben_box_1 = _online_personal_runner(api, operator="ben", label="Ben 1")
    ben_box_2 = _online_personal_runner(api, operator="ben", label="Ben 2")

    put(
        api,
        "inbox/rules",
        {"rewrite": {"enabled": True, "pool": IP.PLAN_POOL, "model": "claude-haiku-5-5"}},
        token="ben-test",
    )

    # 1. Version changes BEFORE claim -> claim rejects stale job, cancels flight, and releases rate-limit slot.
    tid1 = members_thread(api, members=(ANA, BEN), title="Pre-claim stale")
    say(api, tid1, "@ben approve draft 1?", actor=ANA)
    env.clarity_map["Pre-claim stale"] = ("buried", 0.9)
    get(api, "inbox", token="ben-test")
    assert C.idle(10) and RW.idle(10)
    assert JOBS.pending_for(api.app.state.store, BEN) == 1

    say(api, tid1, "Actually hold off, revised terms coming.", actor=ANA)
    assert _claim(api, ben_box_1) == {}
    assert JOBS.pending_for(api.app.state.store, BEN) == 0
    with api.app.state.store.read() as c:
        remaining_rl = c.execute(
            "SELECT count(*) FROM limit_hits WHERE scope=? AND action=?",
            (f"inbox:{BEN}", RW.REWRITE_LIMIT_ACTION),
        ).fetchone()[0]
    assert remaining_rl == 0

    # 2. Opt-out BEFORE claim -> immediately drops pending job, stops advertising, releases rate-limit slot.
    tid2 = members_thread(api, members=(ANA, BEN), title="Opt-out pre-claim")
    say(api, tid2, "@ben confirm budget?", actor=ANA)
    env.clarity_map["Opt-out pre-claim"] = ("buried", 0.9)
    get(api, "inbox", token="ben-test")
    assert C.idle(10) and RW.idle(10)
    assert _poll(api, ben_box_1).get("inbox_rewrites") is True

    put(api, "inbox/rules", {"rewrite": {"enabled": False}}, token="ben-test")
    assert JOBS.pending_for(api.app.state.store, BEN) == 0
    assert "inbox_rewrites" not in _poll(api, ben_box_1)
    assert _claim(api, ben_box_1) == {}
    with api.app.state.store.read() as c:
        assert (
            c.execute(
                "SELECT count(*) FROM limit_hits WHERE scope=? AND action=?",
                (f"inbox:{BEN}", RW.REWRITE_LIMIT_ACTION),
            ).fetchone()[0]
            == 0
        )

    def _reset_subtest() -> None:
        JOBS.clear()
        RW.CACHE.clear()
        C.CACHE.clear()
        env.clarity_map.clear()
        with api.app.state.store.transaction() as c:
            c.execute("UPDATE conversations SET archived_at=? WHERE archived_at IS NULL", (H.now(),))
            c.execute("DELETE FROM inbox_answers WHERE person_id=?", (BEN,))
            c.execute("DELETE FROM inbox_rewrites WHERE person_id=?", (BEN,))

    # 3. Source version changes AFTER claim -> complete discards with NO cache write.
    _reset_subtest()
    put(
        api,
        "inbox/rules",
        {"rewrite": {"enabled": True, "pool": IP.PLAN_POOL, "model": "claude-haiku-5-5"}},
        token="ben-test",
    )
    tid3 = members_thread(api, members=(ANA, BEN), title="Post-claim stale")
    say(api, tid3, "@ben approve v1?", actor=ANA)
    env.clarity_map["Post-claim stale"] = ("buried", 0.9)
    get(api, "inbox", token="ben-test")
    assert C.idle(10) and RW.idle(10)
    claimed3 = _claim(api, ben_box_1)["job"]
    assert json.loads(claimed3["source"])["title"] == "Post-claim stale"
    say(api, tid3, "Updated to v2.", actor=ANA)
    assert _complete(api, ben_box_1, claimed3["id"], '{"ask": "Approve v1?"}') == {}
    assert _persisted_rewrites(api) == []

    # 4. Opt-out AFTER claim -> complete discards with NO cache write.
    _reset_subtest()
    tid4 = members_thread(api, members=(ANA, BEN), title="Post-claim opt-out")
    say(api, tid4, "@ben sign off on pricing?", actor=ANA)
    env.clarity_map["Post-claim opt-out"] = ("buried", 0.9)
    get(api, "inbox", token="ben-test")
    assert C.idle(10) and RW.idle(10)
    claimed4 = _claim(api, ben_box_1)["job"]
    assert json.loads(claimed4["source"])["title"] == "Post-claim opt-out"
    put(api, "inbox/rules", {"rewrite": {"enabled": False}}, token="ben-test")
    assert _complete(api, ben_box_1, claimed4["id"], '{"ask": "Sign off on pricing?"}') == {}
    assert _persisted_rewrites(api) == []

    # 5. Runner loses eligibility before claim -> retargets to ben_box_2 and explicitly wakes ben_box_2;
    #    after claim, transferring runner ownership away from Ben still discards on complete with NO cache write.
    _reset_subtest()
    put(
        api,
        "inbox/rules",
        {"rewrite": {"enabled": True, "pool": IP.PLAN_POOL, "model": "claude-haiku-5-5"}},
        token="ben-test",
    )
    tid5 = members_thread(api, members=(ANA, BEN), title="Runner eligibility check")
    say(api, tid5, "@ben approve release window?", actor=ANA)
    env.clarity_map["Runner eligibility check"] = ("buried", 0.9)
    get(api, "inbox", token="ben-test")
    assert C.idle(10) and RW.idle(10)

    box2_wakes_before = _wake_count(api, ben_box_2["runner_id"])

    # Temporarily remove ben_box_1 from eligible runners: ben_box_1 gets {}, job retargets and explicitly wakes ben_box_2!
    real_eligible = IP.eligible_runner_ids
    monkeypatch.setattr(
        IP,
        "eligible_runner_ids",
        lambda c, person, model: [r for r in real_eligible(c, person, model) if r != ben_box_1["runner_id"]],
    )
    assert _claim(api, ben_box_1) == {}
    assert _wake_count(api, ben_box_2["runner_id"]) == box2_wakes_before + 1
    claimed5 = _claim(api, ben_box_2)["job"]
    assert json.loads(claimed5["source"])["title"] == "Runner eligibility check"
    monkeypatch.setattr(IP, "eligible_runner_ids", real_eligible)

    # Transfer ben_box_2 ownership away from Ben after claim -> complete discards with NO cache write!
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE runners SET owner_id='ana' WHERE id=?", (ben_box_2["runner_id"],))
    assert _complete(api, ben_box_2, claimed5["id"], '{"ask": "Approve release window?"}') == {}
    assert _persisted_rewrites(api) == []
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE runners SET owner_id='ben' WHERE id=?", (ben_box_2["runner_id"],))

    # 6. Permission revoked after claim (thread moved to Ana's private task) -> complete discards with NO cache write.
    _reset_subtest()
    tid6 = members_thread(api, members=(ANA, BEN), title="Permission revoked check")
    say(api, tid6, "@ben review Q2 plan?", actor=ANA)
    env.clarity_map["Permission revoked check"] = ("buried", 0.9)
    get(api, "inbox", token="ben-test")
    assert C.idle(10) and RW.idle(10)
    claimed6 = _claim(api, ben_box_1)["job"]
    assert json.loads(claimed6["source"])["title"] == "Permission revoked check"
    with api.app.state.store.transaction() as c:
        priv = H.task_create(c, ANA, "Ana Private", "Secret", ANA, private=True, lint=False)
        c.execute("UPDATE conversations SET task_id=? WHERE id=?", (priv["id"], tid6))
    assert _complete(api, ben_box_1, claimed6["id"], '{"ask": "Review Q2 plan?"}') == {}
    assert _persisted_rewrites(api) == []


def test_failures_abstain_secrets_oversized_rate_limits_bounds_and_timeouts(api, env, monkeypatch):
    setup_vault(api)
    _connect_typesafe(api, monkeypatch)
    _add_personal_claude_plan(api, token="ben-test", email="ben@acme.example", n=41)
    ben_box = _online_personal_runner(api, operator="ben", label="Ben Box")

    put(
        api,
        "inbox/rules",
        {"rewrite": {"enabled": True, "pool": IP.PLAN_POOL, "model": "claude-haiku-5-5"}},
        token="ben-test",
    )

    # 1. Null result, abstain, secret-bearing output, malformed JSON, and >4096-byte UTF-8 result are all rejected
    #    and negative-cached (never stored, never re-enqueued immediately).
    bad_cases = [
        ("Null error", None),
        ("Abstain reply", '{"abstain": true}'),
        ("Secret reply", json.dumps({"ask": f"Check {SYNTHETIC_ANTHROPIC_KEY}?"})),
        ("Bad JSON", "not valid json at all"),
        ("Oversized UTF8", json.dumps({"ask": "é" * 2500}, ensure_ascii=False)),
    ]
    for title, reply in bad_cases:
        tid = members_thread(api, members=(ANA, BEN), title=title)
        say(api, tid, f"@ben please review {title}?", actor=ANA)
        env.clarity_map[title] = ("buried", 0.9)

    get(api, "inbox", token="ben-test")
    assert C.idle(10) and RW.idle(10)
    for _ in bad_cases:
        claimed = _claim(api, ben_box)["job"]
        src_title = json.loads(claimed["source"])["title"]
        reply = dict(bad_cases)[src_title]
        assert _complete(api, ben_box, claimed["id"], reply) == {}

    # >4096 ASCII characters is rejected by Pydantic contract (422).
    _complete(api, ben_box, "some-id", "x" * 4097, expected=422)

    after_bad = get(api, "inbox", token="ben-test")
    assert C.idle(10) and RW.idle(10)
    assert all("rewrite" not in it for it in after_bad["items"])
    # Negative cache prevented any of the 5 failed items from re-enqueueing.
    assert JOBS.pending_for(api.app.state.store, BEN) == 0
    assert _anywhere(api, SYNTHETIC_ANTHROPIC_KEY) == []

    # 2. Per-viewer rate limiting: ceiling of 1 allows 1 job, blocks the 2nd; pending timeout releases the slot!
    RW.CACHE.clear()
    JOBS.clear()
    with api.app.state.store.transaction() as c:
        c.execute("DELETE FROM limit_hits WHERE scope=?", (f"inbox:{BEN}",))
    monkeypatch.setitem(limits.CEILINGS, RW.REWRITE_LIMIT_ACTION, {"hr": 1, "day": 1})

    now = [1000.0]
    monkeypatch.setattr(JOBS, "_CLOCK", lambda: now[0])

    tid_rl_1 = members_thread(api, members=(ANA, BEN), title="Rate limit 1")
    say(api, tid_rl_1, "@ben confirm alpha?", actor=ANA)
    tid_rl_2 = members_thread(api, members=(ANA, BEN), title="Rate limit 2")
    say(api, tid_rl_2, "@ben confirm beta?", actor=ANA)
    env.clarity_map.clear()
    env.clarity_map["Rate limit 1"] = ("buried", 0.9)
    env.clarity_map["Rate limit 2"] = ("buried", 0.9)

    get(api, "inbox", token="ben-test")
    assert C.idle(10) and RW.idle(10)
    # Exactly 1 job was enqueued (the second was stopped by the hr=1 ceiling).
    assert JOBS.pending_for(api.app.state.store, BEN) == 1

    # Advance fake clock past PENDING_TTL_SECONDS -> pending job expires and releases its rate-limit slot!
    now[0] += JOBS.PENDING_TTL_SECONDS + 1.0
    assert "inbox_rewrites" not in _poll(api, ben_box)
    assert JOBS.pending_for(api.app.state.store, BEN) == 0
    with api.app.state.store.read() as c:
        assert (
            c.execute(
                "SELECT count(*) FROM limit_hits WHERE scope=? AND action=?",
                (f"inbox:{BEN}", RW.REWRITE_LIMIT_ACTION),
            ).fetchone()[0]
            == 0
        )

    # Fresh read can now enqueue and claim again because the expired unclaimed job freed the slot and cache flight!
    get(api, "inbox", token="ben-test")
    assert C.idle(10) and RW.idle(10)
    assert JOBS.pending_for(api.app.state.store, BEN) == 1
    claimed_timeout = _claim(api, ben_box)["job"]

    # Advance fake clock past CLAIMED_TTL_SECONDS -> claimed job expires, late complete is ignored, flight cancelled.
    now[0] += JOBS.CLAIMED_TTL_SECONDS + 1.0
    assert JOBS.prune(api.app.state.store) == 1
    assert _complete(api, ben_box, claimed_timeout["id"], '{"ask": "Too late?"}') == {}
    assert _persisted_rewrites(api) == []

    # 3. Bounded queue cap (`MAX_JOBS_PER_STORE`) refuses overflow cleanly without unbounded growth.
    monkeypatch.setattr(JOBS, "MAX_JOBS_PER_STORE", 2)
    monkeypatch.setitem(limits.CEILINGS, RW.REWRITE_LIMIT_ACTION, {"hr": 100, "day": 100})
    with api.app.state.store.read() as c:
        ben_who = api.app.state.auth.identity_for_actor(c, BEN)
    cfg = {"enabled": True, "pool": IP.PLAN_POOL, "model": "claude-haiku-5-5"}
    cand = RW.Candidate(item_ref="thread:dummy", lane="threads", item_version="1", title="Dummy")
    for i in range(2):
        key = RW.key_of("ws", BEN, f"thread:cap-{i}", "1", f"dig-{i}", "claude-haiku-5-5", "cfg")
        assert _enqueue_rewrite(
            api.app.state.store, api.app.state.auth, ben_who, BEN, cfg, cand, key, [ben_box["runner_id"]], None
        )
    overflow_key = RW.key_of("ws", BEN, "thread:cap-overflow", "1", "dig-over", "claude-haiku-5-5", "cfg")
    assert not _enqueue_rewrite(
        api.app.state.store, api.app.state.auth, ben_who, BEN, cfg, cand, overflow_key, [ben_box["runner_id"]], None
    )
    assert JOBS.pending_for(api.app.state.store, BEN) == 2


def test_concurrent_claim_never_duplicates_holds_no_lock_and_rejects_revoked_or_missing_lease(api, env, monkeypatch):
    setup_vault(api)
    _connect_typesafe(api, monkeypatch)
    _add_personal_claude_plan(api, token="ben-test", email="ben@acme.example", n=51)
    ben_box_1 = _online_personal_runner(api, operator="ben", label="Ben Concurrent 1")
    ben_box_2 = _online_personal_runner(api, operator="ben", label="Ben Concurrent 2")

    put(
        api,
        "inbox/rules",
        {"rewrite": {"enabled": True, "pool": IP.PLAN_POOL, "model": "claude-haiku-5-5"}},
        token="ben-test",
    )

    # 1. Concurrent claim by two eligible runners: while runner 1 is paused inside `turn_subscription`, runner 2
    #    returns `{}` immediately (proving no lock across calls and atomic no-duplicate claim).
    tid1 = members_thread(api, members=(ANA, BEN), title="Concurrent claim item")
    say(api, tid1, "@ben approve Q3 forecast?", actor=ANA)
    env.clarity_map["Concurrent claim item"] = ("buried", 0.9)
    get(api, "inbox", token="ben-test")
    assert C.idle(10) and RW.idle(10)

    entered = threading.Event()
    release = threading.Event()
    real_turn_sub = IP.turn_subscription

    def gated_turn_sub(c, vault, person, model, runner_id):
        entered.set()
        assert release.wait(5)
        return real_turn_sub(c, vault, person, model, runner_id)

    monkeypatch.setattr(IP, "turn_subscription", gated_turn_sub)
    box: dict[str, object] = {}

    def claim_first():
        box["first"] = _claim(api, ben_box_1)

    th = threading.Thread(target=claim_first, daemon=True)
    th.start()
    assert entered.wait(5)

    # Runner 2 claims while runner 1 is inside `turn_subscription` -> returns `{}` immediately without blocking!
    second = _claim(api, ben_box_2)
    assert second == {}
    release.set()
    th.join(timeout=5)
    assert not th.is_alive()
    first = box["first"]
    assert isinstance(first, dict) and "job" in first
    assert _complete(api, ben_box_1, first["job"]["id"], '```json {"ask": "Approve Q3 forecast?"} ```') == {}
    card = next(it for it in get(api, "inbox", token="ben-test")["items"] if it["title"] == "Concurrent claim item")
    assert card["rewrite"] == {"ask": "Approve Q3 forecast?"}

    # 2. If `turn_subscription` returns None on all runners, claim returns `{}`, drops job without ping-ponging,
    #    and releases rate-limit.
    JOBS.clear()
    RW.CACHE.clear()
    C.CACHE.clear()
    env.clarity_map.clear()
    with api.app.state.store.transaction() as c:
        c.execute("DELETE FROM limit_hits WHERE scope=?", (f"inbox:{BEN}",))
        c.execute("DELETE FROM inbox_answers WHERE person_id=?", (BEN,))
    monkeypatch.setattr(IP, "turn_subscription", lambda c, vault, person, model, runner_id: None)
    tid2 = members_thread(api, members=(ANA, BEN), title="Lease unavailable item")
    say(api, tid2, "@ben confirm contract?", actor=ANA)
    env.clarity_map["Lease unavailable item"] = ("buried", 0.9)
    get(api, "inbox", token="ben-test")
    assert C.idle(10) and RW.idle(10)
    assert JOBS.pending_for(api.app.state.store, BEN) == 1
    assert _claim(api, ben_box_1) == {}
    assert _claim(api, ben_box_2) == {}
    assert JOBS.pending_for(api.app.state.store, BEN) == 0
    with api.app.state.store.read() as c:
        assert (
            c.execute(
                "SELECT count(*) FROM limit_hits WHERE scope=? AND action=?",
                (f"inbox:{BEN}", RW.REWRITE_LIMIT_ACTION),
            ).fetchone()[0]
            == 0
        )

    # 3. Revoked runner is rejected (401) on both `/claim` and `/complete`.
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE runners SET revoked_at=? WHERE id=?", (H.now(), ben_box_2["runner_id"]))
    _claim(api, ben_box_2, expected=401)
    _complete(api, ben_box_2, "any-job", None, expected=401)


def test_complete_authorization_boundaries(api, env, monkeypatch):
    """Completion allows preference/capacity/offline drift after claim, but enforces pin, plan, model, and revoke."""
    setup_vault(api)
    _connect_typesafe(api, monkeypatch)
    sub = _add_personal_claude_plan(api, token="ben-test", email="ben@acme.example", n=61)
    shared = _online_personal_runner(api, operator="ben", label="Ben Shared")
    cfg = {"enabled": True, "pool": IP.PLAN_POOL, "model": "claude-haiku-5-5"}
    put(api, "inbox/rules", {"rewrite": cfg}, token="ben-test")
    stale = H.shift(runner_online.cutoff(), seconds=-30)

    def _sql(stmt: str, params: tuple = ()) -> None:
        with api.app.state.store.transaction() as c:
            c.execute(stmt, params)

    def _claim_new(title: str, box: dict) -> dict:
        JOBS.clear(api.app.state.store)
        RW.CACHE.clear()
        C.CACHE.clear()
        env.clarity_map.clear()
        _sql("UPDATE conversations SET archived_at=? WHERE archived_at IS NULL", (H.now(),))
        _sql("DELETE FROM inbox_answers WHERE person_id=?", (BEN,))
        _sql("DELETE FROM inbox_rewrites WHERE person_id=?", (BEN,))
        say(api, members_thread(api, members=(ANA, BEN), title=title), f"@ben approve {title}?", actor=ANA)
        env.clarity_map[title] = ("buried", 0.9)
        get(api, "inbox", token="ben-test")
        assert C.idle(10) and RW.idle(10)
        return _claim(api, box)["job"]

    def _lands(box: dict, job: dict, title: str, ask: str) -> None:
        assert _complete(api, box, job["id"], json.dumps({"ask": ask})) == {}
        card = next(it for it in get(api, "inbox", token="ben-test")["items"] if it["title"] == title)
        assert card.get("rewrite") == {"ask": ask}

    _sql("UPDATE runners SET accepts_member_bots=1 WHERE id=?", (shared["runner_id"],))

    # 1. Preference shift + offline heartbeat after claim: completion still lands.
    job = _claim_new("Pref offline", shared)
    priv = _online_personal_runner(api, operator="ben", label="Ben Private")
    _sql("UPDATE runners SET accepts_member_bots=0 WHERE id=?", (priv["runner_id"],))
    _sql("UPDATE runner_states SET last_seen_at=? WHERE runner_id=?", (stale, shared["runner_id"]))
    with api.app.state.store.read() as c:
        assert IP.eligible_runner_ids(c, BEN, "claude-haiku-5-5") == [priv["runner_id"]]
    _lands(shared, job, "Pref offline", "Pref ok?")
    _sql("UPDATE runner_states SET last_seen_at=? WHERE runner_id=?", (H.now(), shared["runner_id"]))

    # 2. Capacity saturation (`max_live_turns=1` with active attempt) after claim: completion still lands.
    job = _claim_new("Busy cap", priv)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE model_subscriptions SET max_live_turns=1 WHERE id=?", (sub["id"],))
        bid = c.execute("SELECT id FROM bots LIMIT 1").fetchone()["id"]
        mid = c.execute("SELECT id FROM messages ORDER BY rowid DESC LIMIT 1").fetchone()["id"]
        now = H.now()
        c.execute(
            "INSERT INTO jobs(id,message_id,bot_id,state,created_at) VALUES('jb',?,?,'running',?)", (mid, bid, now)
        )
        c.execute(
            "INSERT INTO attempts(id,job_id,bot_id,runner_id,state,lease_until,generation,token_hash,created_at,"
            "handed_runtime) VALUES('ab','jb',?,?,'running',?,1,'tb',?,'claude')",
            (bid, priv["runner_id"], H.shift(now, seconds=300), now),
        )
        c.execute(
            "INSERT INTO attempt_subscriptions(attempt_id,runtime,subscription_id,revision,delivery) "
            "VALUES('ab','claude',?,1,'claim')",
            (sub["id"],),
        )
        assert IP.eligible_runner_ids(c, BEN, "claude-haiku-5-5") == []
    _lands(priv, job, "Busy cap", "Busy ok?")
    with api.app.state.store.transaction() as c:
        c.execute("DELETE FROM attempt_subscriptions WHERE attempt_id='ab'")
        c.execute("DELETE FROM attempts WHERE id='ab'")
        c.execute("DELETE FROM jobs WHERE id='jb'")
        c.execute("UPDATE model_subscriptions SET max_live_turns=4 WHERE id=?", (sub["id"],))

    # 3. Plan-exit routing: repin or cleared exit rejects; pinned offline runner succeeds.
    monkeypatch.setattr(api.app.state.store.screen_sessions, "healthy", True)
    monkeypatch.setattr(api.app.state.store.screen_sessions, "model_online", lambda _: True)
    put(api, "settings/plan-exit-routing", {"enabled": True})
    put(api, "model-subscriptions/plan-exits/ben", {"runner_id": priv["runner_id"]}, token="ben-test")
    job = _claim_new("Repin", priv)
    put(api, "model-subscriptions/plan-exits/ben", {"runner_id": shared["runner_id"]}, token="ben-test")
    assert _complete(api, priv, job["id"], '{"ask": "No?"}') == {} and _persisted_rewrites(api) == []

    job = _claim_new("Pinned offline", shared)
    _sql("UPDATE runner_states SET last_seen_at=? WHERE runner_id=?", (stale, shared["runner_id"]))
    _lands(shared, job, "Pinned offline", "Pinned ok?")
    _sql("UPDATE runner_states SET last_seen_at=? WHERE runner_id=?", (H.now(), shared["runner_id"]))

    job = _claim_new("Cleared exit", shared)
    with api.app.state.store.transaction() as c:
        plan_exits.clear(c, "ben")
    assert _complete(api, shared, job["id"], '{"ask": "No?"}') == {} and _persisted_rewrites(api) == []
    put(api, "settings/plan-exit-routing", {"enabled": False})

    # 4. Plan needs_reconnect, model drift, and direct runner revoke all reject with no cache write.
    job = _claim_new("Plan reconnect", priv)
    _sql("UPDATE model_subscriptions SET status='needs_reconnect' WHERE id=?", (sub["id"],))
    assert _complete(api, priv, job["id"], '{"ask": "No?"}') == {} and _persisted_rewrites(api) == []
    _sql("UPDATE model_subscriptions SET status=? WHERE id=?", (sub["status"], sub["id"]))

    other = next(m["id"] for m in IP.model_choices() if m["id"] != "claude-haiku-5-5")
    job = _claim_new("Model drift", priv)
    pref = json.dumps({"text": "", "previous": None, "rewrite": {**cfg, "model": other}})
    _sql("UPDATE preferences SET value=? WHERE actor=? AND key='inbox.rules'", (pref, BEN))
    assert _complete(api, priv, job["id"], '{"ask": "No?"}') == {} and _persisted_rewrites(api) == []

    job = _claim_new("Direct revoke", priv)
    _sql("UPDATE runners SET revoked_at=? WHERE id=?", (H.now(), priv["runner_id"]))
    assert JOBS.complete(api.app.state.store, priv["runner_id"], job["id"], '{"ask": "No?"}') == {}
    assert _persisted_rewrites(api) == []


def test_retarget_and_wake_dedup_rearm_failure_safety(api, env, monkeypatch):
    setup_vault(api)
    _connect_typesafe(api, monkeypatch)
    _add_personal_claude_plan(api, token="ben-test", email="ben@acme.example", n=71)
    shared = _online_personal_runner(api, operator="ben", label="Ben Shared")
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE runners SET accepts_member_bots=1 WHERE id=?", (shared["runner_id"],))
    cfg = {"enabled": True, "pool": IP.PLAN_POOL, "model": "claude-haiku-5-5"}
    put(api, "inbox/rules", {"rewrite": cfg}, token="ben-test")

    # 1. Retarget explicitly wakes newly-online preferred runner outside inbox read and completes end-to-end.
    say(api, members_thread(api, members=(ANA, BEN), title="Retarget wake"), "@ben confirm launch?", actor=ANA)
    env.clarity_map["Retarget wake"] = ("buried", 0.9)
    get(api, "inbox", token="ben-test")
    assert C.idle(10) and RW.idle(10)
    priv = _online_personal_runner(api, operator="ben", label="Ben Private")
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE runners SET accepts_member_bots=0 WHERE id=?", (priv["runner_id"],))
    priv_before = _wake_count(api, priv["runner_id"])
    assert "inbox_rewrites" not in _poll(api, priv) and _claim(api, shared) == {}
    assert _wake_count(api, priv["runner_id"]) == priv_before + 1 and _poll(api, priv).get("inbox_rewrites") is True
    claimed = _claim(api, priv)["job"]
    assert _complete(api, priv, claimed["id"], '{"ask": "Confirm launch?"}') == {}
    got = next(it for it in get(api, "inbox", token="ben-test")["items"] if it["title"] == "Retarget wake")
    assert got["rewrite"] == {"ask": "Confirm launch?"}

    # 2. Parallel burst dedups to at most RW.WORKERS wakes (never 20 write transactions).
    RW.CACHE.clear()
    # Clear persisted rewrites too so the burst starts with a genuinely cold cache.
    with api.app.state.store.transaction() as c:
        c.execute("DELETE FROM inbox_rewrites WHERE person_id=?", (BEN,))
    for i in range(RW.MAX_ITEMS_PER_READ):
        title = f"Burst {i:02d}"
        say(api, members_thread(api, members=(ANA, BEN), title=title), f"@ben confirm {i}?", actor=ANA)
        env.clarity_map[title] = ("buried", 0.9)
    before = _wake_count(api, priv["runner_id"])
    get(api, "inbox", token="ben-test")
    assert C.idle(10) and RW.idle(10) and JOBS.pending_for(api.app.state.store, BEN) == RW.MAX_ITEMS_PER_READ
    assert 1 <= _wake_count(api, priv["runner_id"]) - before <= RW.WORKERS

    # 3. Dedup never suppresses new runners; poll and claim each re-arm wakes.
    with api.app.state.store.read() as c:
        ben_who = api.app.state.auth.identity_for_actor(c, BEN)
    cand = RW.Candidate(item_ref="thread:w", lane="threads", item_version="1", title="W")

    def _enq(tag: str, runners: list[str]) -> bool:
        key = RW.key_of("ws", BEN, f"thread:{tag}", "1", f"dig-{tag}", "claude-haiku-5-5", "cfg")
        return _enqueue_rewrite(api.app.state.store, api.app.state.auth, ben_who, BEN, cfg, cand, key, runners, None)

    JOBS.clear(api.app.state.store)
    assert _enq("seed", [priv["runner_id"]])
    p_seed, s_before = _wake_count(api, priv["runner_id"]), _wake_count(api, shared["runner_id"])
    assert _enq("both", [priv["runner_id"], shared["runner_id"]])
    assert _wake_count(api, priv["runner_id"]) == p_seed and _wake_count(api, shared["runner_id"]) == s_before + 1
    assert _poll(api, priv).get("inbox_rewrites") is True and _enq("after-poll", [priv["runner_id"]])
    assert _wake_count(api, priv["runner_id"]) == p_seed + 1

    JOBS.clear(api.app.state.store)
    assert _enq("c1", [priv["runner_id"]]) and _enq("c2", [priv["runner_id"]])
    p_pre_claim = _wake_count(api, priv["runner_id"])
    q = JOBS._queue_for(api.app.state.store, create=False)
    assert q is not None and q.reserve_for_claim(priv["runner_id"])[0] is not None
    assert _enq("after-claim", [priv["runner_id"]]) and _wake_count(api, priv["runner_id"]) == p_pre_claim + 1

    # 4. Failed wake holds no lock across `_tell`, drops pending without suppressing next job, keeps claimed jobs.
    JOBS.clear(api.app.state.store)
    real_tell, mode = claude_login._tell, ["fail"]

    def scripted_tell(c, runner_ids):
        cur_q = JOBS._queue_for(api.app.state.store, create=False)
        assert cur_q is not None and cur_q._lock.acquire(blocking=False), "queue lock held across _tell I/O"
        cur_q._lock.release()
        if mode[0] == "fail":
            raise RuntimeError("transient wake failure")
        if mode[0] == "claim-then-fail":
            job_r, _ = cur_q.reserve_for_claim(priv["runner_id"])
            assert job_r is not None and cur_q.promote_claimed(job_r.id, priv["runner_id"])
            raise RuntimeError("late wake failure")
        return real_tell(c, runner_ids)

    monkeypatch.setattr(claude_login, "_tell", scripted_tell)
    wakes_before_fail = _wake_count(api, priv["runner_id"])
    assert not _enq("fail-1", [priv["runner_id"]]) and JOBS.pending_for(api.app.state.store, BEN) == 0
    mode[0] = "ok"
    assert _enq("ok-2", [priv["runner_id"]]) and _wake_count(api, priv["runner_id"]) == wakes_before_fail + 1
    assert _poll(api, priv).get("inbox_rewrites") is True

    JOBS.clear(api.app.state.store)
    mode[0] = "claim-then-fail"
    assert _enq("claimed-mid-wake", [priv["runner_id"]]) and JOBS.pending_for(api.app.state.store, BEN) == 1


def test_rewrite_mid_handoff_counts_once_so_the_last_item_under_the_cap_is_kept(api, env, monkeypatch):
    setup_vault(api)
    _connect_typesafe(api, monkeypatch)
    _add_personal_claude_plan(api, token="ben-test", email="ben@acme.example", n=72)
    box = _online_personal_runner(api, operator="ben", label="Ben Box")
    cfg = {"enabled": True, "pool": IP.PLAN_POOL, "model": "claude-haiku-5-5"}
    put(api, "inbox/rules", {"rewrite": cfg}, token="ben-test")
    store, auth = api.app.state.store, api.app.state.auth
    with store.read() as c:
        ben_who = auth.identity_for_actor(c, BEN)
    cand = RW.Candidate(item_ref="thread:seed", lane="threads", item_version="1", title="Seed")
    for i in range(RW.MAX_ITEMS_PER_READ - 2):
        key = RW.key_of("ws", BEN, f"thread:seed-{i}", "1", f"dig-{i}", "claude-haiku-5-5", "cfg")
        assert _enqueue_rewrite(store, auth, ben_who, BEN, cfg, cand, key, [box["runner_id"]], None)

    # Hold the next rewrite between its handoff to the runner queue and its worker's return: it is in both.
    handed, release = threading.Event(), threading.Event()
    real_enqueue = JOBS.enqueue

    def held_enqueue(*args, **kwargs):
        queued = real_enqueue(*args, **kwargs)
        if not handed.is_set():
            handed.set()
            assert release.wait(10)
        return queued

    monkeypatch.setattr(JOBS, "enqueue", held_enqueue)
    try:
        say(api, members_thread(api, members=(ANA, BEN), title="Mid handoff"), "@ben confirm alpha?", actor=ANA)
        env.clarity_map["Mid handoff"] = ("buried", 0.9)
        get(api, "inbox", token="ben-test")
        assert handed.wait(5)
        assert JOBS.pending_for(store, BEN) == RW.MAX_ITEMS_PER_READ - 1

        say(api, members_thread(api, members=(ANA, BEN), title="Last under cap"), "@ben confirm beta?", actor=ANA)
        env.clarity_map["Last under cap"] = ("buried", 0.9)
        get(api, "inbox", token="ben-test")
        assert C.idle(10)
        assert RW._pending_for(BEN, store) == RW.MAX_ITEMS_PER_READ
    finally:
        release.set()
    assert RW.idle(10) and JOBS.pending_for(store, BEN) == RW.MAX_ITEMS_PER_READ


def test_live_turns_shared_admission_two_runners_bot_turn_and_settings_toggle(api, env, monkeypatch):
    from backend import agent_subscriptions as AS

    setup_vault(api)
    _connect_typesafe(api, monkeypatch)
    sub = _add_personal_claude_plan(api, token="ben-test", email="ben@acme.example", n=81)
    ben_box_1 = _online_personal_runner(api, operator="ben", label="Ben Race 1")
    ben_box_2 = _online_personal_runner(api, operator="ben", label="Ben Race 2")
    ana_box = _online_personal_runner(api, operator="ana", label="Ana Other")
    store = api.app.state.store

    with store.transaction() as c:
        c.execute("UPDATE model_subscriptions SET max_live_turns=1 WHERE id=?", (sub["id"],))
        bot = c.execute("SELECT id FROM bots WHERE state='active' LIMIT 1").fetchone()["id"]
        c.execute(
            "INSERT INTO agent_subscriptions(bot,runtime,kind,person,subscription_id,set_by,updated_at) "
            "VALUES(?,'claude','pool',?,'','human:ben',?) "
            "ON CONFLICT(bot,runtime) DO UPDATE SET kind='pool',person=excluded.person,subscription_id=''",
            (bot, BEN, H.now()),
        )

    put(
        api,
        "inbox/rules",
        {"rewrite": {"enabled": True, "pool": IP.PLAN_POOL, "model": "claude-haiku-5-5"}},
        token="ben-test",
    )

    # Idle live_turns runs only the attempts SQL query (no extra DB reads).
    with store.read() as c:
        traced: list[str] = []
        c.set_trace_callback(traced.append)
        try:
            assert AS.live_turns(c, [sub["id"]]) == {}
        finally:
            c.set_trace_callback(None)
        assert len(traced) == 1

    # Two runners racing on 2 pending jobs with max_live_turns=1: only one can spend the last place.
    for title in ("Race A", "Race B"):
        say(api, members_thread(api, members=(ANA, BEN), title=title), f"@ben approve {title}?", actor=ANA)
        env.clarity_map[title] = ("buried", 0.9)
    get(api, "inbox", token="ben-test")
    assert C.idle(10) and RW.idle(10)
    assert JOBS.pending_for(store, BEN) == 2

    barrier = threading.Barrier(2, timeout=5)
    results: list[tuple[dict, dict]] = []
    lock = threading.Lock()

    def race_claim(box: dict) -> None:
        barrier.wait()
        ans = _claim(api, box)
        with lock:
            results.append((box, ans))

    t1 = threading.Thread(target=race_claim, args=(ben_box_1,), daemon=True)
    t2 = threading.Thread(target=race_claim, args=(ben_box_2,), daemon=True)
    t1.start()
    t2.start()
    t1.join(timeout=5)
    t2.join(timeout=5)
    assert not t1.is_alive() and not t2.is_alive()

    winners = [(box, ans["job"]) for box, ans in results if "job" in ans]
    losers = [ans for _, ans in results if "job" not in ans]
    assert len(winners) == 1 and losers == [{}]
    winner_box, winner_job = winners[0]

    # Active claimed rewrite counts in agent_subscriptions.live_turns and blocks normal bot admission.
    # Another store/raw connection without this store's token sees 0 (store-token isolation).
    with store.read() as c:
        assert AS.live_turns(c, [sub["id"]]) == {sub["id"]: 1}
        runner_row = c.execute("SELECT * FROM runners_with_state WHERE id=?", (winner_box["runner_id"],)).fetchone()
        payment = AS.for_runner(c, runner_row, bot, {"runtime": "claude", "model": "claude-haiku-5-5"})
        assert payment is not None and payment.subscription is None and payment.full is True
    raw = sqlite3.connect(store.settings.db_path)
    try:
        assert AS.live_turns(raw, [sub["id"]]) == {}
    finally:
        raw.close()

    # Toggling settings off/on does NOT free already-running capacity early; wrong runner cannot release it.
    put(api, "inbox/rules", {"rewrite": {"enabled": False}}, token="ben-test")
    put(
        api,
        "inbox/rules",
        {"rewrite": {"enabled": True, "pool": IP.PLAN_POOL, "model": "claude-haiku-5-5"}},
        token="ben-test",
    )
    assert _complete(api, ana_box, winner_job["id"], '{"ask": "Spoof?"}') == {}
    with store.read() as c:
        assert AS.live_turns(c, [sub["id"]]) == {sub["id"]: 1}
        assert IP.eligible_runner_ids(c, BEN, "claude-haiku-5-5") == []

    # Claiming runner completing releases the hold and unblocks normal bot admission.
    assert _complete(api, winner_box, winner_job["id"], '{"ask": "Done?"}') == {}
    with store.read() as c:
        assert AS.live_turns(c, [sub["id"]]) == {}
        runner_row = c.execute("SELECT * FROM runners_with_state WHERE id=?", (winner_box["runner_id"],)).fetchone()
        payment = AS.for_runner(c, runner_row, bot, {"runtime": "claude", "model": "claude-haiku-5-5"})
        assert payment is not None and payment.subscription is not None and payment.subscription["id"] == sub["id"]

    # Expiry naturally releases the hold without calling complete or prune.
    now = [2000.0]
    monkeypatch.setattr(JOBS, "_CLOCK", lambda: now[0])
    JOBS.clear(store)
    RW.CACHE.clear()
    C.CACHE.clear()
    env.clarity_map.clear()
    with store.transaction() as c:
        c.execute("DELETE FROM inbox_answers WHERE person_id=?", (BEN,))
    say(api, members_thread(api, members=(ANA, BEN), title="Hold expiry"), "@ben confirm expiry?", actor=ANA)
    env.clarity_map["Hold expiry"] = ("buried", 0.9)
    get(api, "inbox", token="ben-test")
    assert C.idle(10) and RW.idle(10)
    assert "job" in _claim(api, ben_box_1)
    with store.read() as c:
        assert AS.live_turns(c, [sub["id"]]) == {sub["id"]: 1}
    now[0] += JOBS.CLAIMED_TTL_SECONDS + 1.0
    with store.read() as c:
        assert AS.live_turns(c, [sub["id"]]) == {}


def test_plan_exit_cutover_binding_away_back_subscription_ownership_and_temp_hold(api, env, monkeypatch):
    from backend import login_holds

    setup_vault(api)
    _connect_typesafe(api, monkeypatch)
    sub1 = _add_personal_claude_plan(api, token="ben-test", email="ben1@acme.example", n=91, name="Ben Plan 1")
    sub2 = _add_personal_claude_plan(api, token="ben-test", email="ben2@acme.example", n=92, name="Ben Plan 2")
    priv = _online_personal_runner(api, operator="ben", label="Ben Priv")
    shared = _online_personal_runner(api, operator="ben", label="Ben Shared")
    store = api.app.state.store
    with store.transaction() as c:
        c.execute("UPDATE runners SET accepts_member_bots=0 WHERE id=?", (priv["runner_id"],))
        c.execute("UPDATE runners SET accepts_member_bots=1 WHERE id=?", (shared["runner_id"],))

    cfg = {"enabled": True, "pool": IP.PLAN_POOL, "model": "claude-haiku-5-5"}
    put(api, "inbox/rules", {"rewrite": cfg}, token="ben-test")
    monkeypatch.setattr(store.screen_sessions, "healthy", True)
    monkeypatch.setattr(store.screen_sessions, "model_online", lambda _: True)

    def _enqueue_and_claim(title: str, box: dict) -> dict:
        JOBS.clear(store)
        RW.CACHE.clear()
        C.CACHE.clear()
        env.clarity_map.clear()
        with store.transaction() as c:
            c.execute("UPDATE conversations SET archived_at=? WHERE archived_at IS NULL", (H.now(),))
            c.execute("DELETE FROM inbox_answers WHERE person_id=?", (BEN,))
            c.execute("DELETE FROM inbox_rewrites WHERE person_id=?", (BEN,))
        say(api, members_thread(api, members=(ANA, BEN), title=title), f"@ben approve {title}?", actor=ANA)
        env.clarity_map[title] = ("buried", 0.9)
        get(api, "inbox", token="ben-test")
        assert C.idle(10) and RW.idle(10)
        return _claim(api, box)["job"]

    # 1. Away-back plan-exit pin (`priv -> shared -> priv`) bumps generation and rejects completion.
    put(api, "settings/plan-exit-routing", {"enabled": True})
    put(api, "model-subscriptions/plan-exits/ben", {"runner_id": priv["runner_id"]}, token="ben-test")
    job_ab = _enqueue_and_claim("Away back pin", priv)
    put(api, "model-subscriptions/plan-exits/ben", {"runner_id": shared["runner_id"]}, token="ben-test")
    put(api, "model-subscriptions/plan-exits/ben", {"runner_id": priv["runner_id"]}, token="ben-test")
    assert _complete(api, priv, job_ab["id"], '{"ask": "Away back?"}') == {}
    assert _persisted_rewrites(api) == []

    # 2. Policy toggle ON -> OFF rejects, ON -> OFF -> ON rejects, and OFF -> ON -> OFF rejects.
    job_on_off = _enqueue_and_claim("Toggle on off", priv)
    put(api, "settings/plan-exit-routing", {"enabled": False})
    assert _complete(api, priv, job_on_off["id"], '{"ask": "On off?"}') == {}
    assert _persisted_rewrites(api) == []

    job_off_on_off = _enqueue_and_claim("Toggle off on off", priv)
    put(api, "settings/plan-exit-routing", {"enabled": True})
    put(api, "settings/plan-exit-routing", {"enabled": False})
    assert _complete(api, priv, job_off_on_off["id"], '{"ask": "Off on off?"}') == {}
    assert _persisted_rewrites(api) == []

    put(api, "settings/plan-exit-routing", {"enabled": True})
    put(api, "model-subscriptions/plan-exits/ben", {"runner_id": priv["runner_id"]}, token="ben-test")
    job_on_off_on = _enqueue_and_claim("Toggle on off on", priv)
    put(api, "settings/plan-exit-routing", {"enabled": False})
    put(api, "settings/plan-exit-routing", {"enabled": True})
    assert _complete(api, priv, job_on_off_on["id"], '{"ask": "On off on?"}') == {}
    assert _persisted_rewrites(api) == []
    put(api, "settings/plan-exit-routing", {"enabled": False})

    # 3. Stale cutover (`store.plan_exit_current(c) == False`) refuses both claim handoff and completion.
    JOBS.clear(store)
    RW.CACHE.clear()
    C.CACHE.clear()
    env.clarity_map.clear()
    with store.transaction() as c:
        c.execute("DELETE FROM inbox_answers WHERE person_id=?", (BEN,))
        c.execute("DELETE FROM inbox_rewrites WHERE person_id=?", (BEN,))
    say(api, members_thread(api, members=(ANA, BEN), title="Stale policy claim"), "@ben check policy?", actor=ANA)
    env.clarity_map["Stale policy claim"] = ("buried", 0.9)
    get(api, "inbox", token="ben-test")
    assert C.idle(10) and RW.idle(10)
    real_current = store.plan_exit_current
    monkeypatch.setattr(store, "plan_exit_current", lambda c: False)
    assert _claim(api, priv) == {}
    monkeypatch.setattr(store, "plan_exit_current", real_current)

    job_stale_complete = _enqueue_and_claim("Stale policy complete", priv)
    monkeypatch.setattr(store, "plan_exit_current", lambda c: False)
    assert _complete(api, priv, job_stale_complete["id"], '{"ask": "Stale?"}') == {}
    assert _persisted_rewrites(api) == []
    monkeypatch.setattr(store, "plan_exit_current", real_current)

    # 4. Temporarily held subscription on return STILL lands paid result; transferred/deleted subscription rejects
    #    even when Ben still owns a second personal plan.
    job_held = _enqueue_and_claim("Temp held sub", priv)
    leased_id = job_held["subscription"]["id"]
    with store.transaction() as c:
        login_holds._save(
            c,
            {
                "runner_id": "",
                "profile": login_holds.subscription_login(leased_id),
                "runtime": "claude",
                "until": H.shift(H.now(), seconds=300),
                "error": "rate limit",
                "streak": 1,
            },
        )
    assert _complete(api, priv, job_held["id"], '{"ask": "Temp hold ok?"}') == {}
    card = next(it for it in get(api, "inbox", token="ben-test")["items"] if it["title"] == "Temp held sub")
    assert card.get("rewrite") == {"ask": "Temp hold ok?"}
    with store.transaction() as c:
        login_holds.clear(c, "", login_holds.subscription_login(leased_id), "claude")

    job_transfer = _enqueue_and_claim("Transferred sub", priv)
    leased_t = job_transfer["subscription"]["id"]
    assert leased_t in (sub1["id"], sub2["id"])
    with store.transaction() as c:
        c.execute("UPDATE model_subscriptions SET owner_id=? WHERE id=?", (ANA, leased_t))
    assert _complete(api, priv, job_transfer["id"], '{"ask": "Transferred?"}') == {}
    assert _persisted_rewrites(api) == []

    # Restore transferred plan, claim again, then delete that exact plan while the other plan still stands.
    with store.transaction() as c:
        c.execute("UPDATE model_subscriptions SET owner_id=? WHERE id=?", (BEN, leased_t))
    job_deleted = _enqueue_and_claim("Deleted sub", priv)
    leased_d = job_deleted["subscription"]["id"]
    with store.transaction() as c:
        c.execute("DELETE FROM claude_logins WHERE subscription_id=?", (leased_d,))
        c.execute("DELETE FROM model_subscriptions WHERE id=?", (leased_d,))
    assert _complete(api, priv, job_deleted["id"], '{"ask": "Deleted?"}') == {}
    assert _persisted_rewrites(api) == []


def test_cleanup_release_failure_does_not_strand_flights_and_parse_recursion_error(api, monkeypatch, caplog):
    store = api.app.state.store
    k1 = RW.key_of("ws", BEN, "thread:c1", "1", "d1", "claude-haiku-5-5", "cfg")
    k2 = RW.key_of("ws", BEN, "thread:c2", "1", "d2", "claude-haiku-5-5", "cfg")
    assert RW.CACHE.start_flight(k1, ask=True) is True
    assert RW.CACHE.start_flight(k2, ask=True) is True

    attempted: list[str] = []

    def flaky_release(st, taken):
        attempted.append(taken)
        if taken == "tok-1":
            raise RuntimeError("transient db error")

    monkeypatch.setattr(judge, "release_call", flaky_release)
    with caplog.at_level("WARNING", logger="tico.pool_prompt"):
        cancel_fn = lambda k, neg: RW.CACHE.cancel(k)  # noqa: E731
        JOBS._cleanup(
            store,
            [JOBS._ExpiredCleanup(k1, "tok-1", cancel_fn), JOBS._ExpiredCleanup(k2, "tok-2", cancel_fn)],
        )

    assert attempted == ["tok-1", "tok-2"]
    assert RW.CACHE.start_flight(k1, ask=True) is True
    assert RW.CACHE.start_flight(k2, ask=True) is True
    assert any("RuntimeError" in rec.message for rec in caplog.records)
    RW.CACHE.cancel(k1)
    RW.CACHE.cancel(k2)

    # Deeply nested JSON within MAX_RESULT_BYTES must return None rather than raising RecursionError.
    nested = "[" * 2000 + "]" * 2000
    assert len(nested.encode("utf-8")) <= JOBS.MAX_RESULT_BYTES
    assert RW.parse_result_text(nested) is None


def test_multiruntime_codex_antigravity_and_v1_runner_dispatch_no_substitution(api, env, monkeypatch):
    """End-to-end queued dispatch across Claude (v1), Codex (v2), and Antigravity (v2-only notification route),
    verifying single named personal pool, runtime tags, exact native leases, and zero cross-runtime substitution."""
    setup_vault(api)
    _connect_typesafe(api, monkeypatch)
    for env_var in J.LLM_KEYS.values():
        monkeypatch.delenv(env_var, raising=False)
    monkeypatch.setattr(RW, "writer_for_choice", lambda *a, **k: pytest.fail("HTTP writer called for personal pool"))
    store = api.app.state.store

    # 1. Mixed runners for Ben:
    # - v1_box: personal, has inbox_rewrites_v1 (no v2), Claude + Codex installed -> Claude only.
    # - v2_codex: cloud, has inbox_rewrites_v2 + Codex installed -> Codex only.
    # - v2_agy: Antigravity-only box (no claude_login_v1, no model_exit_codex_v1) -> proves notification route works.
    v1_box = _online_personal_runner(
        api,
        operator="ben",
        label="Ben V1",
        caps=FULL_CAPS,
        runtimes={
            "claude": {"installed": True, "authenticated": "missing"},
            "codex": {"installed": True, "authenticated": "missing"},
        },
    )
    v2_codex = _online_personal_runner(
        api,
        operator="ben",
        label="Ben V2 Codex",
        caps=V2_CAPS,
        runtimes={"codex": {"installed": True, "authenticated": "missing"}},
        harnesses={"codex": {"installed": True, "version": "0.170.0"}},
    )
    v2_agy = _online_personal_runner(
        api,
        operator="ben",
        label="Ben V2 Agy",
        caps=[
            "model_subscriptions_v1",
            "attempt_credentials_v1",
            "antigravity_acp_v1",
            "inbox_rewrites_v1",
            "inbox_rewrites_v2",
        ],
        runtimes={"antigravity": {"installed": True, "authenticated": "missing"}},
        harnesses={"antigravity": {"installed": True, "version": "1.6.1"}},
    )

    # 2. Connect all three personal plan runtimes under Ben's single named pool (`claude-plan`).
    _add_personal_claude_plan(api, token="ben-test", email="ben@acme.example", n=101, name="Ben Claude")
    codex_sub = post(
        api,
        "model-subscriptions",
        {
            "name": "Ben Codex",
            "kind": "codex_login",
            "secret": codex_file(account="acct-ben", refresh="r-ben", email="ben@acme.example"),
        },
        token="ben-test",
    )
    agy_id = _connect_antigravity_plan(api, v2_agy, token="ben-test")

    rules = get(api, "inbox/rules", token="ben-test")
    assert rules["rewrite_pools"] == [{"id": IP.PLAN_POOL, "name": "Ben's pool"}]
    assert rules["rewrite_models"][0]["id"] == "claude-haiku-5-5"
    by_id = {m["id"]: m for m in rules["rewrite_models"]}
    assert by_id["claude-haiku-5-5"]["runtime"] == "claude"
    assert by_id["gpt-6-luna"]["runtime"] == "codex"
    assert by_id["gemini-4-neon"]["runtime"] == "antigravity"
    assert all(m["pools"] == [IP.PLAN_POOL] for m in rules["rewrite_models"])

    def _run_roundtrip(model: str, title: str, expected_box, denied_boxes, ask: str):
        put(api, "inbox/rules", {"rewrite": {"enabled": True, "pool": IP.PLAN_POOL, "model": model}}, token="ben-test")
        C.CACHE.clear()
        env.clarity_map.clear()
        with store.transaction() as c:
            c.execute("UPDATE conversations SET archived_at=? WHERE archived_at IS NULL", (H.now(),))
            c.execute("DELETE FROM inbox_answers WHERE person_id=?", (BEN,))
        say(api, members_thread(api, members=(ANA, BEN), title=title), "@ben can we ship this?", actor=ANA)
        env.clarity_map[title] = ("buried", 0.9)
        before_wake = _wake_count(api, expected_box["runner_id"])
        denied_before = {b["runner_id"]: _wake_count(api, b["runner_id"]) for b in denied_boxes}

        get(api, "inbox", token="ben-test")
        assert C.idle(10) and RW.idle(10)

        assert _wake_count(api, expected_box["runner_id"]) == before_wake + 1
        assert _poll(api, expected_box).get("inbox_rewrites") is True
        for box in denied_boxes:
            assert _wake_count(api, box["runner_id"]) == denied_before[box["runner_id"]]
            assert "inbox_rewrites" not in _poll(api, box)
            assert _claim(api, box) == {}

        claimed = _claim(api, expected_box)
        assert "job" in claimed
        job = claimed["job"]
        assert job["model"] == model
        assert json.loads(job["source"])["title"] == title
        assert _complete(api, expected_box, job["id"], json.dumps({"ask": ask})) == {}
        after = get(api, "inbox", token="ben-test")
        card = next(it for it in after["items"] if it["title"] == title)
        assert card.get("rewrite") == {"ask": ask}
        return job

    # 3. Claude dispatches to v1 runner (backwards compatible); v2 Codex/Agy boxes without Claude never receive it.
    claude_job = _run_roundtrip("claude-haiku-5-5", "V1 Claude Ask", v1_box, [v2_codex, v2_agy], "Ship Claude?")
    assert claude_job["subscription"]["runtime"] == "claude"
    assert claude_job["subscription"]["kind"] == "claude_login"

    # 4. Codex dispatches ONLY to v2_codex (v1_box with codex installed is strictly excluded!).
    codex_job = _run_roundtrip("gpt-6-luna", "V2 Codex Ask", v2_codex, [v1_box, v2_agy], "Ship Codex?")
    assert codex_job["subscription"]["id"] == codex_sub["id"]
    assert codex_job["subscription"]["runtime"] == "codex"
    assert codex_job["subscription"]["kind"] == "codex_login"
    assert codex_job["subscription"]["file"] == "auth.json"
    codex_val = json.loads(codex_job["subscription"]["value"])
    assert codex_val == {
        "tokens": {"access_token": "a-r-ben", "account_id": "acct-ben"},
        "auth_mode": "chatgptAuthTokens",
    }

    # 5. Antigravity dispatches to Antigravity-only v2_agy (even with zero Claude/Codex poll capabilities).
    agy_job = _run_roundtrip("gemini-4-neon", "V2 Agy Ask", v2_agy, [v1_box, v2_codex], "Ship Agy?")
    assert agy_job["subscription"]["id"] == agy_id
    assert agy_job["subscription"]["runtime"] == "antigravity"
    assert agy_job["subscription"]["kind"] == "antigravity_login"
    assert agy_job["subscription"]["file"] == "antigravity-cli/antigravity-oauth-token"
    assert json.loads(agy_job["subscription"]["value"]) == json.loads(AGY_VALUE)

    # 6. Disconnecting Codex while Claude + Antigravity stay connected: no substitution, Codex refused, others stand.
    put(
        api,
        "inbox/rules",
        {"rewrite": {"enabled": True, "pool": IP.PLAN_POOL, "model": "gpt-6-luna"}},
        token="ben-test",
    )
    with store.transaction() as c:
        c.execute("UPDATE model_subscriptions SET status='needs_reconnect' WHERE id=?", (codex_sub["id"],))
    rules_after = get(api, "inbox/rules", token="ben-test")
    assert rules_after["rewrite_pools"] == [{"id": IP.PLAN_POOL, "name": "Ben's pool"}]
    assert "gpt-6-luna" not in {m["id"] for m in rules_after["rewrite_models"]}
    assert {"claude-haiku-5-5", "gemini-4-neon"} <= {m["id"] for m in rules_after["rewrite_models"]}
    put(
        api,
        "inbox/rules",
        {"rewrite": {"enabled": True, "pool": IP.PLAN_POOL, "model": "gpt-6-luna"}},
        token="ben-test",
        expected=422,
    )
    say(api, members_thread(api, members=(ANA, BEN), title="Disconnected Codex Ask"), "@ben review?", actor=ANA)
    env.clarity_map["Disconnected Codex Ask"] = ("buried", 0.9)
    get(api, "inbox", token="ben-test")
    assert C.idle(10) and RW.idle(10)
    assert JOBS.pending_for(store, BEN) == 0
    for box in (v1_box, v2_codex, v2_agy):
        assert "inbox_rewrites" not in _poll(api, box)
        assert _claim(api, box) == {}


def test_personal_plan_rewrite_status_outcomes_scope_invalidation_and_window(api, env, monkeypatch):
    two_option_ask = (
        "Should we launch Option A (monthly billing at $29/seat with a 14-day pilot) "
        "or Option B (annual billing at $24/seat with a 60-day onboarding window) before Friday?"
    )
    assert 140 < len(two_option_ask) <= RW.ASK_MAX_CHARS

    # Unit checks for runner completion result classification.
    assert RW.classify_result_text(None) == ("no_result", None)
    assert RW.classify_result_text('{"abstain": true}') == ("abstain", None)
    assert RW.classify_result_text('```json\n{"abstain": true}\n```') == ("abstain", None)
    for bad in (
        "",
        "not json",
        '{"ask": "Pick Option A or Option B..."}',
        json.dumps({"ask": ("word " * 56) + "too long?"}),
        json.dumps({"ask": f"Check {SYNTHETIC_ANTHROPIC_KEY}?"}),
    ):
        assert RW.classify_result_text(bad) == ("rejected", None), bad
    assert RW.classify_result_text(json.dumps({"ask": two_option_ask})) == ("kept", RW.Rewrite(ask=two_option_ask))
    assert RW.classify_result_text(json.dumps({"ask": two_option_ask, "context": "Background notes..."})) == (
        "kept",
        RW.Rewrite(ask=two_option_ask),
    )

    store = api.app.state.store
    setup_vault(api)
    _connect_typesafe(api, monkeypatch)
    _connect_gateway(api, monkeypatch)
    _add_personal_claude_plan(api, token="ben-test", email="ben@acme.example", n=61)
    _add_personal_claude_plan(api, token="ana-test", email="ana@acme.example", n=62)
    ben_box = _online_personal_runner(api, operator="ben", label="Ben Status Box")
    ana_box = _online_personal_runner(api, operator="ana", label="Ana Status Box")

    now = [1000.0]
    monkeypatch.setattr(JOBS, "_CLOCK", lambda: now[0])

    put(
        api,
        "inbox/rules",
        {"rewrite": {"enabled": True, "pool": IP.PLAN_POOL, "model": "claude-haiku-5-5"}},
        token="ben-test",
    )
    put(
        api,
        "inbox/rules",
        {"rewrite": {"enabled": True, "pool": IP.PLAN_POOL, "model": "claude-haiku-5-5"}},
        token="ana-test",
    )

    # Empty before any fresh personal-plan completions.
    assert "rewrite_status" not in get(api, "inbox/rules", token="ben-test")

    # 1. All four fresh completion outcomes are distinguished and the >140-char two-option rewrite survives intact.
    outcomes = {
        "Plan null": (None, "no_result"),
        "Plan abstain": ('{"abstain": true}', "abstain"),
        "Plan rejected": ('{"ask": "Pick Option A or Option B\u2026"}', "rejected"),
        "Plan kept": (
            json.dumps({"ask": two_option_ask, "context": "Finance approved both tiers."}),
            "kept",
        ),
    }
    for title in outcomes:
        say(api, members_thread(api, members=(ANA, BEN), title=title), f"@ben review {title}?", actor=ANA)
        env.clarity_map[title] = ("buried", 0.9)

    get(api, "inbox", token="ben-test")
    assert C.idle(10) and RW.idle(10)

    last_outcome = None
    for _ in outcomes:
        job = _claim(api, ben_box)["job"]
        title = json.loads(job["source"])["title"]
        reply, kind = outcomes[title]
        assert _complete(api, ben_box, job["id"], reply) == {}
        last_outcome = kind

    ben_rules = get(api, "inbox/rules", token="ben-test")
    status = ben_rules["rewrite_status"]
    assert status == {
        "window_seconds": 600,
        "last": last_outcome,
        "kept": 1,
        "abstain": 1,
        "rejected": 1,
        "no_result": 1,
    }
    kept_card = next(it for it in get(api, "inbox", token="ben-test")["items"] if it["title"] == "Plan kept")
    assert kept_card["rewrite"] == {"ask": two_option_ask, "context": "Finance approved both tiers."}

    # 2. Strict scope isolation: other viewer, other workspace, other model, and non-plan pool never see Ben's counts.
    assert "rewrite_status" not in get(api, "inbox/rules", token="ana-test")
    ws = RW._workspace_id(store)
    assert (
        JOBS.recent_status(
            store,
            BEN,
            (
                "other-workspace",
                BEN,
                "claude-haiku-5-5",
                RW.config_digest({"enabled": True, "pool": IP.PLAN_POOL, "model": "claude-haiku-5-5"}),
            ),
        )
        is None
    )
    assert (
        JOBS.recent_status(
            store,
            BEN,
            (
                ws,
                BEN,
                "claude-sonnet-5-5",
                RW.config_digest({"enabled": True, "pool": IP.PLAN_POOL, "model": "claude-sonnet-5-5"}),
            ),
        )
        is None
    )
    with store.read() as c:
        assert (
            RW.recent_plan_status(store, c, BEN, {"enabled": True, "pool": RW.DEFAULT_POOL, "model": "tico-low-1.0"})
            is None
        )

    def _enqueue_only(title: str) -> str:
        C.CACHE.clear()
        env.clarity_map.clear()
        with store.transaction() as c:
            c.execute("DELETE FROM inbox_answers WHERE person_id=?", (BEN,))
        tid = members_thread(api, members=(ANA, BEN), title=title)
        say(api, tid, f"@ben confirm {title}?", actor=ANA)
        env.clarity_map[title] = ("buried", 0.9)
        get(api, "inbox", token="ben-test")
        assert C.idle(10) and RW.idle(10)
        return tid

    # 3. Unauthorized, stale, expired, and cache-dropped results are never counted.
    assert _complete(api, ana_box, "unknown-job", '{"ask": "Spoofed?"}') == {}

    stale_tid = _enqueue_only("Plan stale")
    stale_job = _claim(api, ben_box)["job"]
    say(api, stale_tid, "Updated terms after claim.", actor=ANA)
    assert _complete(api, ben_box, stale_job["id"], '{"ask": "Confirm old terms?"}') == {}

    _enqueue_only("Plan expired")
    expired_job = _claim(api, ben_box)["job"]
    now[0] += JOBS.CLAIMED_TTL_SECONDS + 1.0
    assert _complete(api, ben_box, expired_job["id"], '{"ask": "Too late?"}') == {}

    _enqueue_only("Plan unwanted kept")
    unwanted_kept = _claim(api, ben_box)["job"]
    RW.CACHE.forget_viewer(ws, BEN)
    assert _complete(api, ben_box, unwanted_kept["id"], '{"ask": "Dropped kept?"}') == {}

    _enqueue_only("Plan unwanted null")
    unwanted_null = _claim(api, ben_box)["job"]
    RW.CACHE.forget_viewer(ws, BEN)
    assert _complete(api, ben_box, unwanted_null["id"], None) == {}

    assert get(api, "inbox/rules", token="ben-test")["rewrite_status"] == status

    # 4. Rules-text-only save preserves status; changing rewrite settings clears it (even when switching back).
    put(api, "inbox/rules", {"rules": "Hide promos."}, token="ben-test")
    assert get(api, "inbox/rules", token="ben-test")["rewrite_status"] == status

    put(
        api,
        "inbox/rules",
        {"rewrite": {"enabled": True, "pool": RW.DEFAULT_POOL, "model": "tico-low-1.0"}},
        token="ben-test",
    )
    assert "rewrite_status" not in get(api, "inbox/rules", token="ben-test")

    put(
        api,
        "inbox/rules",
        {"rewrite": {"enabled": True, "pool": IP.PLAN_POOL, "model": "claude-haiku-5-5"}},
        token="ben-test",
    )
    assert "rewrite_status" not in get(api, "inbox/rules", token="ben-test")

    # 5. Window expiry drops status after 10 minutes without new fresh completions.
    _enqueue_only("Plan window")
    window_job = _claim(api, ben_box)["job"]
    assert _complete(api, ben_box, window_job["id"], None) == {}
    assert get(api, "inbox/rules", token="ben-test")["rewrite_status"] == {
        "window_seconds": 600,
        "last": "no_result",
        "kept": 0,
        "abstain": 0,
        "rejected": 0,
        "no_result": 1,
    }
    now[0] += JOBS.STATUS_WINDOW_SECONDS + 1.0
    assert "rewrite_status" not in get(api, "inbox/rules", token="ben-test")


def test_runner_plan_rewrites_survive_restart_and_handle_db_errors(api, env, monkeypatch):
    from backend import agent_subscriptions as AS

    setup_vault(api)
    _connect_typesafe(api, monkeypatch)
    sub = _add_personal_claude_plan(api, token="ben-test", email="ben@acme.example", n=101)
    ben_box = _online_personal_runner(api, operator="ben", label="Ben Box")
    store = api.app.state.store

    cfg = {"enabled": True, "pool": IP.PLAN_POOL, "model": "claude-haiku-5-5"}
    put(api, "inbox/rules", {"rules": "Hide promos.", "rewrite": cfg}, token="ben-test")

    tid = members_thread(api, members=(ANA, BEN), title="Runner durable")
    say(api, tid, "@ben approve Q4 budget by Friday?", actor=ANA)
    env.clarity_map["Runner durable"] = ("buried", 0.9)

    # 1. Complete via actual runner claim + complete endpoints -> persisted in DB + ephemeral status recorded.
    get(api, "inbox", token="ben-test")
    assert C.idle(10) and RW.idle(10)
    assert _poll(api, ben_box).get("inbox_rewrites") is True
    job = _claim(api, ben_box)["job"]
    assert _complete(api, ben_box, job["id"], '{"ask": "Approve Q4 budget?", "context": "Due Friday."}') == {}
    assert _persisted_rewrites(api, BEN) == [(BEN, f"thread:{tid}", "Approve Q4 budget?", "Due Friday.")]
    assert get(api, "inbox/rules", token="ben-test")["rewrite_status"]["kept"] == 1

    # 2. Restart (clear process state + rotate ephemeral store.token): ephemeral status clears, durable rewrite
    #    attaches on read and trigger_one reuses DB without enqueueing any new runner job.
    JOBS.clear(store)
    RW.CACHE.clear()
    C.CACHE.clear()
    store.token = object()
    assert "rewrite_status" not in get(api, "inbox/rules", token="ben-test")

    after = next(it for it in get(api, "inbox", token="ben-test")["items"] if it["title"] == "Runner durable")
    assert after["rewrite"] == {"ask": "Approve Q4 budget?", "context": "Due Friday."}
    assert C.idle(10) and RW.idle(10)
    assert JOBS.pending_for(store, BEN) == 0
    assert "inbox_rewrites" not in _poll(api, ben_box)

    JOBS.clear(store)
    RW.CACHE.clear()
    C.CACHE.clear()
    store.token = object()
    with store.transaction() as c:
        c.execute("DELETE FROM inbox_answers WHERE person_id=?", (BEN,))
    env.gate = threading.Event()
    get(api, "inbox", token="ben-test")
    env.gate.set()
    assert C.idle(10) and RW.idle(10)
    env.gate = None
    assert JOBS.pending_for(store, BEN) == 0

    # 3. Settings change clears Ben's persisted rows.
    put(api, "inbox/rules", {"rewrite": {"enabled": False}}, token="ben-test")
    assert _persisted_rewrites(api, BEN) == []

    # 4. DB write failure in runner complete cleans flight, releases live turn, persists nothing, and does not count.
    put(api, "inbox/rules", {"rewrite": cfg}, token="ben-test")
    with store.transaction() as c:
        c.execute("UPDATE conversations SET archived_at=? WHERE archived_at IS NULL", (H.now(),))
        c.execute("DELETE FROM inbox_answers WHERE person_id=?", (BEN,))
    tid2 = members_thread(api, members=(ANA, BEN), title="Runner db err")
    say(api, tid2, "@ben confirm rollout?", actor=ANA)
    C.CACHE.clear()
    get(api, "inbox", token="ben-test")
    assert C.idle(10) and RW.idle(10)
    job2 = _claim(api, ben_box)["job"]

    def boom_keep(c, st, key, val):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(RW, "_keep_rewrite", boom_keep)
    assert _complete(api, ben_box, job2["id"], '{"ask": "Confirm rollout?"}') == {}
    assert _persisted_rewrites(api, BEN) == []
    assert RW.CACHE._flights == {}
    with store.read() as c:
        assert AS.live_turns(c, [sub["id"]]) == {}
    assert "rewrite_status" not in get(api, "inbox/rules", token="ben-test")


def test_personal_plan_claim_uses_summary_prompt_and_drops_jobs_when_disabled(api, env, monkeypatch):
    setup_vault(api)
    _connect_typesafe(api, monkeypatch)
    _add_personal_claude_plan(api, token="ben-test", email="ben@acme.example", n=11)
    box = _online_personal_runner(api, operator="ben", label="Ben Mac")
    monkeypatch.setattr(RW, "writer_for_choice", lambda *a, **k: pytest.fail("HTTP writer called for a plan"))
    on = {"enabled": True, "model": "claude-haiku-5-5", "pool": IP.PLAN_POOL}
    off = {**on, "enabled": False}

    def read_inbox() -> dict[str, dict]:
        items = get(api, "inbox", token="ben-test")["items"]
        assert C.idle(10) and RW.idle(10)
        return {it["title"]: it for it in items}

    assert put(api, "inbox/rules", {"rewrite": on}, token="ben-test")["rewrite"] == on
    deploy = members_thread(api, members=(ANA, BEN), title="Deploy")
    say(api, deploy, "@ben FYI the deploy finished and all checks passed.", actor=ANA)
    assert "rewrite" not in read_inbox()["Deploy"]
    job = _claim(api, box)["job"]
    assert job["system"] == RW.SUMMARY_PROMPT
    assert json.loads(job["source"])["title"] == "Deploy"
    assert _complete(api, box, job["id"], '{"ask": "The deploy finished and all checks passed."}') == {}

    backup = members_thread(api, members=(ANA, BEN), title="Backup")
    say(api, backup, "@ben FYI the backup finished.", actor=ANA)
    assert read_inbox()["Deploy"]["rewrite"] == {"ask": "The deploy finished and all checks passed."}
    assert JOBS.pending_for(api.app.state.store, BEN) == 1

    # Saved past the rules route, which would clear the queue itself: the claim's own recheck must drop the job.
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE preferences SET value=? WHERE actor=? AND key=?",
            (json.dumps({"text": "", "rewrite": off}), BEN, inbox.RULES_PREF),
        )
    assert _claim(api, box) == {}
