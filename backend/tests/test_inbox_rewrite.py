"""Per-viewer opt-in Inbox ask rewrites (backend/inbox_rewrite.py) and opt-in Jev clarity variant.

Guards:
- defaults off (`tico-low-1.0` on `default` pool), partial updates preserve omitted text/settings, per-viewer isolation;
- dynamic valid `rewrite_pools` and `rewrite_models` (with per-model `pools` compatibility), strict pool isolation
  (Default, own personal, and owner/admin unowned company keys only; never teammates' keys even for admins), stale
  settings and disable/reset handling;
- `questions/inbox-rank.json` stays `@3` (exact 3-question wire/cache behavior for opted-out, persisted `@3` rows
  preserved across opted-in pruning), opt-in dynamically adds optional `clarity` under `inbox-rank@3+clarity` without
  cold start or retries when omitted, including `quick` and `count`;
- opt-in with empty rules runs asynchronously without altering `ranked_by`, order, hiding, or counts;
- real pool + model routing (Gateway `tico-low-1.0` vs personal/company vault API key pool), zero silent substitutions;
- structured approvals (holds, Confirm cards, bound OKs with `shows`/`ok_grants`) and mail are never rewritten;
- secrets in source or reply abstain/discard; LLM `{"abstain": true}` discards and negative-caches;
- pre/post-inference version, permission, and config rechecks discard stale/revoked results;
- source reads and scheduling (including async `on_verdict` and `trigger_one`) are scoped to requested lane/page and
  strictly bounded to `MAX_ITEMS_PER_READ`, while enabled users still receive real rewrites without delay.
Fictional people only: ana, ben, cara. Synthetic keys only.
"""

import json
import threading

import pytest

from clients import judge as J

from backend import decide_groups as DG
from backend import hubdb as H
from backend import inbox_cache as C
from backend import inbox_rewrite as RW
from backend import judge, limits, task_asks
from backend.tests.helpers.api import get, post, put
from backend.tests.helpers.inbox_cache import FakeDecide
from backend.tests.helpers.thread_seed import members_thread, say
from backend.tests.slug_ids import bot_ids_are_their_slugs  # noqa: F401 - autouse pytest fixture

ANA, BEN, CARA = "human:ana", "human:ben", "human:cara"
SYNTHETIC_GATEWAY_KEY = "tgw_synthetic_test_key_000000000000"
SYNTHETIC_ANTHROPIC_KEY = "sk-ant-api03-synthetic-test-key-000000000000"


class ClarityDecide(FakeDecide):
    """FakeDecide that also returns `clarity` for titles in `clarity_map` (omitting `clarity` otherwise)."""

    def __init__(self):
        super().__init__()
        self.clarity_map: dict[str, tuple[str, float]] = {}
        self.wire_calls: list[tuple[str | None, list[str]]] = []

    def __call__(self, state, questions, label=None):
        self.wire_calls.append((label, sorted(questions)))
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
    decide = ClarityDecide()
    monkeypatch.setattr(judge, "primary_engine", lambda settings, store=None, vault=None: decide)
    yield decide
    if decide.gate is not None:
        decide.gate.set()
    assert C.idle(10)
    assert RW.idle(10)
    C.CACHE.clear()
    RW.CACHE.clear()


def _connect_gateway(api, monkeypatch):
    monkeypatch.setattr(api.app.state.store.settings, "gateway_key", SYNTHETIC_GATEWAY_KEY)
    monkeypatch.setattr(
        api.app.state.store.settings, "gateway_url", "https://gateway.acme.example/v1/gateway/decisions"
    )


def _add_api_key(api, *, token="ben-test", kind="anthropic_key", secret=SYNTHETIC_ANTHROPIC_KEY, name="Personal API"):
    return post(api, "model-subscriptions", {"name": name, "kind": kind, "secret": secret}, token=token)


def test_rules_rewrite_settings_defaults_partial_updates_and_dynamic_pool_permissions(api, monkeypatch):
    # Fresh state: off, Haiku via tico-low-1.0 on default pool; no backend connected so pools & models are empty.
    initial = get(api, "inbox/rules", token="ben-test")
    assert initial["rewrite"] == {"enabled": False, "model": "tico-low-1.0", "pool": "default"}
    assert initial["rewrite_pools"] == []
    assert initial["rewrite_models"] == []

    # Enabling without any connected backend is refused (no silent substitution).
    put(api, "inbox/rules", {"rewrite": {"enabled": True}}, token="ben-test", expected=422)
    put(api, "inbox/rules", {}, token="ben-test", expected=422)

    # Connect Gateway: tico-low-1.0 appears first in dynamic rewrite_models with compatible pool `default`.
    _connect_gateway(api, monkeypatch)
    connected = get(api, "inbox/rules", token="ben-test")
    assert connected["rewrite_pools"] == [{"id": "default", "name": "Tico AI Gateway"}]
    assert connected["rewrite_models"][0]["id"] == "tico-low-1.0"
    assert "Haiku" in connected["rewrite_models"][0]["name"]
    assert connected["rewrite_models"][0]["pools"] == ["default"]

    # Partial update: save rules text first, then toggle rewrite on without resending rules text.
    put(api, "inbox/rules", {"rules": "Hide newsletters."}, token="ben-test")
    enabled = put(api, "inbox/rules", {"rewrite": {"enabled": True}}, token="ben-test")
    assert enabled["changed"] is True
    assert enabled["rules"] == "Hide newsletters."
    assert enabled["previous_rules"] == ""
    assert enabled["rewrite"] == {"enabled": True, "model": "tico-low-1.0", "pool": "default"}

    # Partial update: updating rules text preserves rewrite settings untouched.
    updated_text = put(api, "inbox/rules", {"rules": "Hide receipts."}, token="ben-test")
    assert updated_text["rewrite"] == {"enabled": True, "model": "tico-low-1.0", "pool": "default"}
    assert updated_text["previous_rules"] == "Hide newsletters."

    # Per-viewer isolation: Ana's settings stay default off.
    assert get(api, "inbox/rules", token="ana-test")["rewrite"]["enabled"] is False

    # Add a portable Anthropic API key to Ben's own provider pool: dynamic pools & models include it for Ben only.
    _add_api_key(api, token="ben-test")
    ben_choices = get(api, "inbox/rules", token="ben-test")
    assert {"id": BEN, "name": "Your API keys"} in ben_choices["rewrite_pools"]
    haiku_direct = next(m for m in ben_choices["rewrite_models"] if m["id"] == "claude-haiku-5-5")
    assert haiku_direct["pools"] == [BEN]

    # Incompatible pair (Gateway model on personal API key pool) is refused.
    put(
        api,
        "inbox/rules",
        {"rewrite": {"enabled": True, "pool": BEN, "model": "tico-low-1.0"}},
        token="ben-test",
        expected=422,
    )
    # Valid pair on Ben's pool succeeds.
    on_own = put(
        api,
        "inbox/rules",
        {"rewrite": {"enabled": True, "pool": BEN, "model": "claude-haiku-5-5"}},
        token="ben-test",
    )
    assert on_own["rewrite"] == {"enabled": True, "model": "claude-haiku-5-5", "pool": BEN}

    # Non-admin Cara cannot see or select Ben's provider pool (403).
    cara_choices = get(api, "inbox/rules", token="cara-test")
    assert all(p["id"] != BEN for p in cara_choices["rewrite_pools"])
    put(
        api,
        "inbox/rules",
        {"rewrite": {"enabled": True, "pool": BEN, "model": "claude-haiku-5-5"}},
        token="cara-test",
        expected=403,
    )

    # Disabling rewrite succeeds even if Gateway is later disconnected while saved on default/tico-low-1.0.
    put(
        api, "inbox/rules", {"rewrite": {"enabled": True, "pool": "default", "model": "tico-low-1.0"}}, token="ben-test"
    )
    monkeypatch.setattr(api.app.state.store.settings, "gateway_key", "")
    disabled = put(api, "inbox/rules", {"rewrite": {"enabled": False}}, token="ben-test")
    assert disabled["rewrite"] == {"enabled": False, "model": "tico-low-1.0", "pool": "default"}


def test_optional_clarity_never_retries_in_grouped_or_single_calls():
    qset = J.load_set("inbox-rank")
    assert qset["version"] == 3
    assert qset["label"] == C.LABEL == "inbox-rank@3"
    assert set(qset["questions"]) == {"priority", "needs_me", "hide"}

    # Opt-in dynamically composes optional clarity onto `@3` without mutating the base set.
    opt_questions, opt_label = C.questions_for(qset, True)
    assert opt_label == C.CLARITY_LABEL == "inbox-rank@3+clarity"
    assert set(opt_questions) == {"priority", "needs_me", "hide", "clarity"}
    assert set(opt_questions["clarity"]["criteria"]) == {
        "clear",
        "buried",
        "needs context",
        "informational",
        "uncertain",
    }
    assert opt_questions["clarity"]["optional"] is True
    assert "optional" not in J.clean(opt_questions)["clarity"]
    assert "clarity" not in qset["questions"]

    # Grouped call where provider omits `clarity` completely: zero retries (1 call total, not 1 + 2).
    fake = FakeDecide()
    items = [
        ({"rules": "Hide news.", "item": {"lane": "threads", "title": f"Item {i}"}}, opt_questions) for i in range(2)
    ]
    replies, calls = DG.ask(fake, items, opt_label)
    assert len(calls) == 1 and len(fake.calls) == 1
    assert all(isinstance(r, dict) and "priority" in r["answers"] and "clarity" not in r["answers"] for r in replies)

    # Single-item check_answers also succeeds with missing or malformed optional clarity.
    checked = J.check_answers(
        {
            "priority": {"score": 2.0, "confidence": 0.9},
            "needs_me": {"noul": 0.8},
            "hide": {"noul": 0.1},
            "clarity": {"choice": "bogus", "confidence": 0.9},
        },
        opt_questions,
    )
    assert set(checked) == {"priority", "needs_me", "hide"}


def test_empty_rules_opt_in_runs_async_without_altering_ranking_or_counts(api, env, monkeypatch):
    _connect_gateway(api, monkeypatch)
    put(api, "inbox/rules", {"rewrite": {"enabled": True}}, token="ben-test")

    buried_tid = members_thread(api, members=(ANA, BEN), title="Vendor renewal")
    say(
        api,
        buried_tid,
        "We went back and forth with procurement on the three-year ramp and legal redlines; "
        "@ben can you sign off on the 12-month fallback clause by Thursday?",
        actor=ANA,
    )
    clear_tid = members_thread(api, members=(ANA, BEN), title="Quick yes/no")
    say(api, clear_tid, "@ben approve $200 domain renewal?", actor=ANA)

    env.clarity_map["Vendor renewal"] = ("buried", 0.92)
    env.clarity_map["Quick yes/no"] = ("clear", 0.95)

    gate = threading.Event()
    writer_calls: list[tuple[str, str, str]] = []

    def fake_writer(store, c, auth, who, pool, model, **kw):
        def write(system, user):
            writer_calls.append((pool, model, user))
            assert gate.wait(5)
            return J.Written(
                {
                    "ask": "Approve the 12-month fallback clause by Thursday?",
                    "context": "Procurement and legal finished redlining the vendor renewal.",
                },
                {"input_tokens": 120, "output_tokens": 25},
            )

        setattr(write, "model", model)
        return write

    monkeypatch.setattr(RW, "writer_for_choice", fake_writer)

    # First read returns immediately (does not block on `gate`!) with default ranking unchanged.
    first = get(api, "inbox", token="ben-test")
    assert first["ranked_by"] == "default"
    assert first["scoring"] is False
    counts_before = dict(first["counts"])
    by_title = {it["title"]: it for it in first["items"]}
    assert "rewrite" not in by_title["Vendor renewal"]
    assert "rewrite" not in by_title["Quick yes/no"]

    # Wait for Jev clarity to kick off rewrite, then open the rewrite gate.
    assert C.idle(10)
    gate.set()
    assert RW.idle(10)

    # Only the buried thread was rewritten, with exact selected pool and model.
    assert len(writer_calls) == 1
    assert writer_calls[0][:2] == ("default", "tico-low-1.0")

    # Next read attaches item.rewrite without altering title, line, section, score, ranked_by, or counts.
    second = get(api, "inbox", token="ben-test")
    assert second["ranked_by"] == "default"
    assert second["counts"] == counts_before
    by_title_2 = {it["title"]: it for it in second["items"]}
    assert by_title_2["Vendor renewal"]["rewrite"] == {
        "ask": "Approve the 12-month fallback clause by Thursday?",
        "context": "Procurement and legal finished redlining the vendor renewal.",
    }
    assert by_title_2["Vendor renewal"]["title"] == by_title["Vendor renewal"]["title"]
    assert by_title_2["Vendor renewal"]["line"] == by_title["Vendor renewal"]["line"]
    assert by_title_2["Vendor renewal"]["score"] == by_title["Vendor renewal"]["score"]
    assert "rewrite" not in by_title_2["Quick yes/no"]

    # Cache isolation: Ana (even if she opts in) never sees Ben's cached rewrite without her own run.
    assert "rewrite" not in {it["title"]: it for it in get(api, "inbox", token="ana-test")["items"]}.get(
        "Vendor renewal", {}
    )


def test_real_pool_routing_and_no_silent_substitution(api, monkeypatch):
    _add_api_key(api, token="ben-test", kind="anthropic_key", secret=SYNTHETIC_ANTHROPIC_KEY)
    seen: list[tuple[str, str, str]] = []

    def fake_llm_writer(provider, api_key, model, timeout=None, opener=None):
        seen.append((provider, api_key, model))
        return lambda s, u: J.Written({"ask": "Ok?"}, {})

    monkeypatch.setattr(J, "llm_writer", fake_llm_writer)
    with api.app.state.store.read() as c:
        who = api.app.state.auth.identity_for_actor(c, BEN)
        writer = RW.writer_for_choice(
            api.app.state.store, c, api.app.state.auth, who, BEN, "claude-haiku-5-5", vault=api.app.state.vault
        )
        assert writer is not None
        assert seen == [("anthropic", SYNTHETIC_ANTHROPIC_KEY, "claude-haiku-5-5")]

        # Gateway disconnected: requesting tico-low-1.0 on default returns None (NEVER substitutes Ben's Anthropic key!).
        none_writer = RW.writer_for_choice(
            api.app.state.store, c, api.app.state.auth, who, "default", "tico-low-1.0", vault=api.app.state.vault
        )
        assert none_writer is None

        # Non-admin Cara cannot route through Ben's pool even if called directly.
        cara_who = api.app.state.auth.identity_for_actor(c, CARA)
        refused = RW.writer_for_choice(
            api.app.state.store, c, api.app.state.auth, cara_who, BEN, "claude-haiku-5-5", vault=api.app.state.vault
        )
        assert refused is None


def test_structured_approvals_secrets_and_abstain_never_produce_rewrites(api, env, monkeypatch):
    _connect_gateway(api, monkeypatch)
    put(api, "inbox/rules", {"rewrite": {"enabled": True}}, token="ben-test")

    # 1. Bound structured approval (ok_grants + shows) -> never eligible, never rewritten.
    with api.app.state.store.transaction() as c:
        bound_task = H.task_create(c, ANA, "Send client email", "Email body", ANA, lint=False)
        task_asks.ask_ok(
            c,
            ANA,
            BEN,
            "Send this email?",
            shows=["email:send-1"],
            subject="email_send:send-1",
            content={"subject": "Renewal"},
            task_id=bound_task["id"],
        )
        # 2. Unbound free-text ask on a task -> eligible!
        free_task = H.task_create(
            c, ANA, "Q4 pricing memo", "Long background notes about tier discounts.", ANA, lint=False
        )
        ver = H.task(c, free_task["id"])["version"]
        H.task_ask(
            c,
            ANA,
            free_task["id"],
            BEN,
            "Thoughts on whether we should keep the legacy discount?",
            kind="ok",
            seen_version=ver,
        )

    # 3. Secret-bearing thread -> abstains before calling LLM!
    secret_tid = members_thread(api, members=(ANA, BEN), title="Rotate token")
    say(api, secret_tid, f"@ben please check if {SYNTHETIC_ANTHROPIC_KEY} still works in staging", actor=ANA)

    # 4. Thread where LLM abstains -> no rewrite attached and negative-cached.
    abstain_tid = members_thread(api, members=(ANA, BEN), title="Vague note")
    say(api, abstain_tid, "@ben thoughts?", actor=ANA)

    for title in ("Send client email", "Q4 pricing memo", "Rotate token", "Vague note"):
        env.clarity_map[title] = ("buried", 0.9)

    called_titles: list[str] = []

    def fake_writer(store, c, auth, who, pool, model, **kw):
        def write(system, user):
            payload = json.loads(user)
            called_titles.append(payload["title"])
            if payload["title"] == "Vague note":
                return J.Written({"abstain": True}, {"input_tokens": 50, "output_tokens": 5})
            return J.Written({"ask": "Keep the legacy Q4 discount?"}, {"input_tokens": 80, "output_tokens": 12})

        setattr(write, "model", model)
        return write

    monkeypatch.setattr(RW, "writer_for_choice", fake_writer)

    get(api, "inbox", token="ben-test")
    assert C.idle(10)
    assert RW.idle(10)

    # Neither the structured approval nor the secret-bearing thread reached the LLM.
    assert "Send client email" not in called_titles
    assert "Rotate token" not in called_titles
    assert set(called_titles) == {"Q4 pricing memo", "Vague note"}

    after = get(api, "inbox", token="ben-test")
    by_title = {it["title"]: it for it in after["items"]}
    assert by_title["Q4 pricing memo"]["rewrite"] == {"ask": "Keep the legacy Q4 discount?"}
    assert "context" not in by_title["Q4 pricing memo"]["rewrite"]
    assert "rewrite" not in by_title["Send client email"]
    assert "rewrite" not in by_title["Rotate token"]
    assert "rewrite" not in by_title["Vague note"]

    # Negative cache prevents re-asking the abstained item on a second read.
    assert C.idle(10) and RW.idle(10)
    assert called_titles.count("Vague note") == 1


def test_stale_version_and_rate_limit_discard_or_bound_rewrites(api, env, monkeypatch):
    _connect_gateway(api, monkeypatch)
    put(api, "inbox/rules", {"rewrite": {"enabled": True}}, token="ben-test")

    tid = members_thread(api, members=(ANA, BEN), title="Launch checklist")
    say(api, tid, "@ben can we cut the beta branch after QA finishes the smoke pass?", actor=ANA)
    env.clarity_map["Launch checklist"] = ("buried", 0.9)

    monkeypatch.setitem(limits.CEILINGS, RW.REWRITE_LIMIT_ACTION, {"hr": 2, "day": 2})
    update = "Update: QA found a blocker, holding the cut until Monday."
    started = threading.Event()
    release = threading.Event()
    calls: list[str] = []
    answered: list[str] = []
    allowed: list[bool] = []
    reserve_call = judge.reserve_call

    def recording_reserve(store, scope, action):
        taken = reserve_call(store, scope, action)
        if action == RW.REWRITE_LIMIT_ACTION:
            allowed.append(not isinstance(taken, limits.Limited))
        return taken

    monkeypatch.setattr(judge, "reserve_call", recording_reserve)

    def fake_writer(store, c, auth, who, pool, model, **kw):
        def write(system, user):
            source = json.loads(user)
            calls.append(source["title"])
            if any(message["text"] == update for message in source["messages"]):
                ask = "Hold the beta cut until Monday?"
            else:
                started.set()
                assert release.wait(5), "the thread update never released the original rewrite"
                ask = "Cut the beta branch after QA smoke pass?"
            answered.append(ask)
            return J.Written({"ask": ask}, {"input_tokens": 90, "output_tokens": 12})

        setattr(write, "model", model)
        return write

    monkeypatch.setattr(RW, "writer_for_choice", fake_writer)

    get(api, "inbox", token="ben-test")
    try:
        assert started.wait(5), "the original rewrite never reached the provider"
        say(api, tid, update, actor=ANA)
    finally:
        release.set()
    assert C.idle(10) and RW.idle(10)
    assert answered == ["Cut the beta branch after QA smoke pass?"], "the original rewrite never returned its answer"

    # Check what the original worker kept before another Inbox read can produce a fresh result.
    with api.app.state.store.read() as c:
        assert (
            c.execute(
                "SELECT ask FROM inbox_rewrites WHERE person_id=? AND item_ref=?", (BEN, f"thread:{tid}")
            ).fetchone()
            is None
        )

    get(api, "inbox", token="ben-test")
    assert C.idle(10) and RW.idle(10)
    after = get(api, "inbox", token="ben-test")
    card = next(it for it in after["items"] if it["item_ref"] == f"thread:{tid}")
    assert card["rewrite"] == {"ask": "Hold the beta cut until Monday?"}

    # The original and fresh provider calls spent the viewer's quota, so the next item is refused before the provider.
    assert allowed == [True, True]
    tid2 = members_thread(api, members=(ANA, BEN), title="Budget signoff")
    say(api, tid2, "@ben please review the revised marketing numbers and confirm Q1 cap", actor=ANA)
    env.clarity_map["Budget signoff"] = ("buried", 0.9)
    get(api, "inbox", token="ben-test")
    assert C.idle(10) and RW.idle(10)
    assert allowed == [True, True, False], "Budget signoff never reached the quota check"
    assert calls == ["Launch checklist", "Launch checklist"]


def test_revoked_config_discards_in_flight_rewrite_and_rules_share_one_jev_pass(api, env, monkeypatch):
    _connect_gateway(api, monkeypatch)
    put(api, "inbox/rules", {"rules": "Hide newsletters.", "rewrite": {"enabled": True}}, token="ben-test")

    news_tid = members_thread(api, members=(ANA, BEN), title="Weekly newsletter")
    say(api, news_tid, "Here is this week's digest of articles.", actor=ANA)
    work_tid = members_thread(api, members=(ANA, BEN), title="Partner contract")
    say(
        api,
        work_tid,
        "@ben legal sent three paragraphs of edits on section 4 — do we accept their indemnity cap?",
        actor=ANA,
    )
    env.hidden = {"Weekly newsletter"}
    env.clarity_map["Partner contract"] = ("buried", 0.91)
    env.clarity_map["Weekly newsletter"] = ("buried", 0.91)

    started = threading.Event()
    release = threading.Event()
    calls = 0

    def fake_writer(store, c, auth, who, pool, model, **kw):
        def write(system, user):
            nonlocal calls
            calls += 1
            started.set()
            assert release.wait(5)
            return J.Written(
                {"ask": "Accept legal's indemnity cap in section 4?"}, {"input_tokens": 90, "output_tokens": 12}
            )

        setattr(write, "model", model)
        return write

    monkeypatch.setattr(RW, "writer_for_choice", fake_writer)

    # First read scores both items in ONE Jev call, hides the newsletter, and starts 1 rewrite for Partner contract.
    first = get(api, "inbox", token="ben-test")
    assert started.wait(5)
    # A second concurrent read deduplicates against the in-flight rewrite (still 1 LLM call).
    get(api, "inbox", token="ben-test")
    assert len(env.calls) == 1, "ranking and clarity share one Jev inbox-rank call"
    assert first["ranked_by"] == "rules"
    assert [it["title"] for it in first["items"]] == ["Partner contract"]

    # Disable rewrite while inference is in flight -> post-inference recheck discards it.
    put(api, "inbox/rules", {"rewrite": {"enabled": False}}, token="ben-test")
    release.set()
    assert C.idle(10) and RW.idle(10)
    assert calls == 1

    # Re-enable: cache was NOT populated by the discarded in-flight call, and disabled read had no rewrite.
    after_off = get(api, "inbox", token="ben-test")
    assert "rewrite" not in after_off["items"][0]


def test_opted_out_keeps_v3_and_opt_in_upgrades_cached_entries_without_cold_start(api, env, monkeypatch):
    _connect_gateway(api, monkeypatch)
    # Both Ana (opted out) and Ben (opted out initially) have rules; a task ask stays in Hidden (never auto-cleared),
    # so `inbox/count` and `quick=True` both observe it alongside the buried thread.
    put(api, "inbox/rules", {"rules": "Hide newsletters."}, token="ana-test")
    put(api, "inbox/rules", {"rules": "Hide newsletters."}, token="ben-test")

    with api.app.state.store.transaction() as c:
        for person in (ANA, BEN):
            task = H.task_create(c, CARA, "Weekly newsletter", "Digest notes.", CARA, lint=False)
            ver = H.task(c, task["id"])["version"]
            H.task_ask(c, CARA, task["id"], person, "Review weekly digest?", kind="ok", seen_version=ver)
    work_tid = members_thread(api, members=(ANA, BEN), title="Vendor terms")
    say(api, work_tid, "@ana @ben can you sign off on clause 3?", actor=CARA)

    env.hidden = {"Weekly newsletter"}
    env.clarity_map["Vendor terms"] = ("buried", 0.92)

    # 1. Opted-out reads send exact `@3` label and exact 3 questions (no clarity).
    ana_first = get(api, "inbox", token="ana-test")
    ben_first = get(api, "inbox", token="ben-test")
    assert C.idle(10)
    assert [it["title"] for it in ana_first["items"]] == ["Vendor terms"]
    assert [it["title"] for it in ben_first["items"]] == ["Vendor terms"]
    assert all(lbl == "inbox-rank@3" for lbl, _ in env.wire_calls)
    assert all(not any("clarity" in q for q in qs) for _, qs in env.wire_calls)
    assert get(api, "inbox/count", token="ben-test")["hidden"] == 1

    # Simulate restart: only persisted `@3` rows in inbox_answers remain.
    C.CACHE.clear()
    env.wire_calls.clear()

    # 2. Ben opts in; gate Jev so we verify cold-start avoidance while `@3+clarity` is still in flight.
    put(api, "inbox/rules", {"rewrite": {"enabled": True}}, token="ben-test")
    # Quick read before full read reuses persisted `@3` (asks nothing, newsletter task stays hidden).
    quick_res = get(api, "inbox?quick=true", token="ben-test")
    assert quick_res["ranked_by"] == "rules"
    assert quick_res["counts"]["hidden"] == 1
    assert quick_res["items"] == []
    assert env.wire_calls == []

    env.gate = threading.Event()
    writer_calls: list[str] = []

    def fake_writer(store, c, auth, who, pool, model, **kw):
        def write(system, user):
            writer_calls.append(json.loads(user)["title"])
            return J.Written({"ask": "Sign off on clause 3?"}, {"input_tokens": 60, "output_tokens": 10})

        setattr(write, "model", model)
        return write

    monkeypatch.setattr(RW, "writer_for_choice", fake_writer)
    monkeypatch.setattr(C, "_PRUNED_AT", [0.0])  # force prune when Ben's `@3+clarity` lands

    upgrading = get(api, "inbox", token="ben-test")
    # Newsletter stays hidden immediately from persisted `@3` fallback (no cold-start flash or badge flicker!).
    assert [it["title"] for it in upgrading["items"]] == ["Vendor terms"]
    assert upgrading["counts"]["hidden"] == 1
    assert upgrading["scoring"] is False
    assert get(api, "inbox/count", token="ben-test")["hidden"] == 1

    # Release the `@3+clarity` call: Ben gets clarity + rewrite in ONE combined Jev call.
    env.gate.set()
    assert C.idle(10)
    assert RW.idle(10)
    assert len(env.wire_calls) == 1
    assert env.wire_calls[0][0] == "inbox-rank@3+clarity"
    assert any("clarity" in q for q in env.wire_calls[0][1])
    assert writer_calls == ["Vendor terms"]

    after_opt_in = get(api, "inbox", token="ben-test")
    assert after_opt_in["items"][0]["rewrite"] == {"ask": "Sign off on clause 3?"}
    assert get(api, "inbox/count", token="ben-test")["hidden"] == 1

    # 3. Opted-out Ana's persisted `@3` rows were NOT deleted by Ben's pruning, and Ana makes ZERO extra Jev calls!
    with api.app.state.store.read() as c:
        ana_labels = {r[0] for r in c.execute("SELECT label FROM inbox_answers WHERE person_id=?", (ANA,)).fetchall()}
    assert ana_labels == {"inbox-rank@3"}
    env.wire_calls.clear()
    ana_after = get(api, "inbox", token="ana-test")
    assert [it["title"] for it in ana_after["items"]] == ["Vendor terms"]
    assert env.wire_calls == []

    # 4. Missing optional clarity on `@3+clarity` does not re-ask on subsequent reads.
    env.clarity_map.clear()
    missing_tid = members_thread(api, members=(ANA, BEN), title="No clarity returned")
    say(api, missing_tid, "@ben quick ping", actor=CARA)
    get(api, "inbox", token="ben-test")
    assert C.idle(10)
    assert len(env.wire_calls) == 1
    get(api, "inbox", token="ben-test")
    assert C.idle(10)
    assert len(env.wire_calls) == 1

    # 5. Opting back out keeps cached verdicts (no cold start) and uses exact `@3` for new items.
    put(api, "inbox/rules", {"rewrite": {"enabled": False}}, token="ben-test")
    env.wire_calls.clear()
    off_again = get(api, "inbox", token="ben-test")
    assert off_again["counts"]["hidden"] == 1
    assert env.wire_calls == []
    fresh_tid = members_thread(api, members=(ANA, BEN), title="After opt out")
    say(api, fresh_tid, "@ben fresh note", actor=CARA)
    get(api, "inbox", token="ben-test")
    assert C.idle(10)
    assert len(env.wire_calls) == 1
    assert env.wire_calls[0][0] == "inbox-rank@3"
    assert not any("clarity" in q for q in env.wire_calls[0][1])


def test_pool_isolation_for_admins_company_keys_compatibility_and_stale_settings(api, monkeypatch):
    _connect_gateway(api, monkeypatch)
    # Ben (non-owner) adds his own personal Anthropic key; owner Ana adds an unowned company OpenAI key.
    _add_api_key(api, token="ben-test", kind="anthropic_key", secret=SYNTHETIC_ANTHROPIC_KEY, name="Ben personal")
    # Seed an unowned company OpenAI key directly (owner_id = "").
    company_sub = post(
        api,
        "model-subscriptions",
        {"name": "Company OpenAI", "kind": "openai_key", "secret": "sk-proj-synthetic-company-key-000000000000"},
        token="ana-test",
    )
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE model_subscriptions SET owner_id='' WHERE id=?", (company_sub["id"],))
    # Also add Ana's own personal Anthropic key so Ana has Default + Your pool + Company API keys.
    _add_api_key(api, token="ana-test", kind="anthropic_key", secret=SYNTHETIC_ANTHROPIC_KEY, name="Ana personal")

    # 1. Owner/admin Ana sees Default, Your pool (human:ana), and Company API keys — NEVER Ben's personal pool!
    ana_rules = get(api, "inbox/rules", token="ana-test")
    ana_pool_ids = [p["id"] for p in ana_rules["rewrite_pools"]]
    assert ana_pool_ids == ["default", ANA, "company"]
    assert BEN not in ana_pool_ids

    # Model compatibility lists exact valid pools per model.
    models_by_id = {m["id"]: m for m in ana_rules["rewrite_models"]}
    assert models_by_id["tico-low-1.0"]["pools"] == ["default"]
    assert models_by_id["claude-haiku-5-5"]["pools"] == [ANA]
    openai_model = next(m for m in ana_rules["rewrite_models"] if m["pools"] == ["company"])
    assert openai_model["id"]

    # Owner/admin Ana CANNOT select Ben's personal pool (403) and CANNOT route through it directly.
    put(
        api,
        "inbox/rules",
        {"rewrite": {"enabled": True, "pool": BEN, "model": "claude-haiku-5-5"}},
        token="ana-test",
        expected=403,
    )
    with api.app.state.store.read() as c:
        ana_who = api.app.state.auth.identity_for_actor(c, ANA)
        assert (
            RW.writer_for_choice(
                api.app.state.store, c, api.app.state.auth, ana_who, BEN, "claude-haiku-5-5", vault=api.app.state.vault
            )
            is None
        )
        # Owner/admin Ana CAN select and route through the unowned company key pool.
        assert (
            RW.writer_for_choice(
                api.app.state.store,
                c,
                api.app.state.auth,
                ana_who,
                "company",
                openai_model["id"],
                vault=api.app.state.vault,
            )
            is not None
        )
    on_company = put(
        api,
        "inbox/rules",
        {"rewrite": {"enabled": True, "pool": "company", "model": openai_model["id"]}},
        token="ana-test",
    )
    assert on_company["rewrite"] == {"enabled": True, "model": openai_model["id"], "pool": "company"}

    # 2. Non-admin Cara sees only Default (neither Ben's pool nor company keys) and is refused (403) on company pool.
    cara_rules = get(api, "inbox/rules", token="cara-test")
    assert [p["id"] for p in cara_rules["rewrite_pools"]] == ["default"]
    put(
        api,
        "inbox/rules",
        {"rewrite": {"enabled": True, "pool": "company", "model": openai_model["id"]}},
        token="cara-test",
        expected=403,
    )
    with api.app.state.store.read() as c:
        cara_who = api.app.state.auth.identity_for_actor(c, CARA)
        assert (
            RW.writer_for_choice(
                api.app.state.store,
                c,
                api.app.state.auth,
                cara_who,
                "company",
                openai_model["id"],
                vault=api.app.state.vault,
            )
            is None
        )

    # 3. Stale saved settings (e.g. legacy teammate pool persisted in preferences): read succeeds, rules-only edit
    # succeeds, enabling fails with 403, disabling succeeds, and resetting to default succeeds even without Gateway.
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
                        "rewrite": {"enabled": True, "model": "claude-haiku-5-5", "pool": BEN},
                    }
                ),
                H.now(),
            ),
        )
    stale = get(api, "inbox/rules", token="cara-test")
    assert stale["rewrite"] == {"enabled": True, "model": "claude-haiku-5-5", "pool": BEN}
    put(api, "inbox/rules", {"rules": "Hide promos and spam."}, token="cara-test")
    put(api, "inbox/rules", {"rewrite": {"enabled": True}}, token="cara-test", expected=403)
    disabled = put(api, "inbox/rules", {"rewrite": {"enabled": False}}, token="cara-test")
    assert disabled["rewrite"] == {"enabled": False, "model": "claude-haiku-5-5", "pool": BEN}
    monkeypatch.setattr(api.app.state.store.settings, "gateway_key", "")
    reset = put(
        api,
        "inbox/rules",
        {"rewrite": {"enabled": False, "pool": "default", "model": "tico-low-1.0"}},
        token="cara-test",
    )
    assert reset["rewrite"] == {"enabled": False, "model": "tico-low-1.0", "pool": "default"}


def test_bounded_source_reads_and_async_trigger_one_scoped_to_page(api, env, monkeypatch):
    _connect_gateway(api, monkeypatch)
    put(api, "inbox/rules", {"rules": "Hide spam.", "rewrite": {"enabled": True}}, token="ben-test")

    # Seed 25 unclear threads (more than MAX_ITEMS_PER_READ=20).
    tids: list[str] = []
    for i in range(25):
        title = f"Unclear thread {i:02d}"
        tid = members_thread(api, members=(ANA, BEN), title=title)
        say(api, tid, f"@ben long background notes for item {i} — can you confirm the budget?", actor=ANA)
        env.clarity_map[title] = ("buried", 0.9)
        tids.append(tid)

    source_reads: list[str] = []
    real_read_source = RW.read_source

    def counting_read_source(c, auth, who, cand):
        source_reads.append(cand.item_ref)
        return real_read_source(c, auth, who, cand)

    monkeypatch.setattr(RW, "read_source", counting_read_source)

    writer_calls: list[str] = []

    def fake_writer(store, c, auth, who, pool, model, **kw):
        def write(system, user):
            title = json.loads(user)["title"]
            writer_calls.append(title)
            return J.Written({"ask": f"Confirm budget for {title}?"}, {"input_tokens": 50, "output_tokens": 10})

        setattr(write, "model", model)
        return write

    monkeypatch.setattr(RW, "writer_for_choice", fake_writer)

    # 1. Reading hidden section or mail lane performs ZERO rewrite source reads and ZERO LLM calls.
    get(api, "inbox?section=hidden", token="ben-test")
    assert C.idle(10) and RW.idle(10)
    assert source_reads == []
    assert writer_calls == []

    # 2. Reading main page with limit=4 scopes source reads and rewrites strictly to the 4 returned items.
    small = get(api, "inbox?section=main&limit=4", token="ben-test")
    assert C.idle(10) and RW.idle(10)
    shown_refs = {it["item_ref"] for it in small["items"]}
    assert len(shown_refs) == 4
    assert set(source_reads) <= shown_refs
    assert len(writer_calls) == 4
    # Next read attaches those 4 real rewrites immediately without extra LLM calls.
    small_again = get(api, "inbox?section=main&limit=4", token="ben-test")
    assert sum(1 for it in small_again["items"] if "rewrite" in it) == 4
    assert len(writer_calls) == 4

    # 3. Fresh read with limit=30 (all 25 unclear items visible) and async on_verdict + trigger_one:
    # total scheduled jobs and initial source reads stay bounded at <= MAX_ITEMS_PER_READ (20).
    C.CACHE.clear()
    RW.CACHE.clear()
    with api.app.state.store.transaction() as c:
        c.execute("DELETE FROM inbox_rewrites WHERE person_id=?", (BEN,))
    source_reads.clear()
    writer_calls.clear()
    env.gate = threading.Event()
    get(api, "inbox?section=main&limit=30", token="ben-test")
    env.gate.set()
    assert C.idle(10) and RW.idle(10)
    assert len(writer_calls) <= RW.MAX_ITEMS_PER_READ
    assert len(writer_calls) == RW.MAX_ITEMS_PER_READ

    # 4. Direct trigger_one spam (> MAX_ITEMS_PER_READ without a ReadBudget) is still bounded by per-person cap.
    RW.CACHE.clear()
    with api.app.state.store.transaction() as c:
        c.execute("DELETE FROM inbox_rewrites WHERE person_id=?", (BEN,))
    source_reads.clear()
    block = threading.Event()

    def slow_writer(store, c, auth, who, pool, model, **kw):
        def write(system, user):
            assert block.wait(5)
            return J.Written({"ask": "Ok?"}, {"input_tokens": 40, "output_tokens": 5})

        setattr(write, "model", model)
        return write

    monkeypatch.setattr(RW, "writer_for_choice", slow_writer)
    with api.app.state.store.read() as c:
        ben_who = api.app.state.auth.identity_for_actor(c, BEN)
        cands = [
            RW.Candidate(
                item_ref=f"thread:{tid}",
                lane="threads",
                item_version=str(
                    c.execute("SELECT MAX(seq) FROM messages WHERE conversation_id=?", (tid,)).fetchone()[0]
                ),
                title=f"Unclear thread {i:02d}",
            )
            for i, tid in enumerate(tids)
        ]
    try:
        for cand in cands:
            RW.trigger_one(
                api.app.state.store,
                api.app.state.auth,
                ben_who,
                BEN,
                {"enabled": True, "model": "tico-low-1.0", "pool": "default"},
                cand,
                "buried",
                vault=api.app.state.vault,
            )
        assert len(set(source_reads)) == RW.MAX_ITEMS_PER_READ
        assert RW._pending_for(BEN) == RW.MAX_ITEMS_PER_READ
    finally:
        block.set()
        assert RW.idle(10)


def test_thread_source_fail_closed_focus_and_live_role_recheck(api, monkeypatch):
    from backend import access, inbox_threads, threads
    from backend.auth import Identity

    store = api.app.state.store
    auth = api.app.state.auth

    # 1. Thread source privacy & focus guarantees (for non-admin Cara).
    root = members_thread(api, members=(ANA, CARA), title="Vendor thread")
    start = say(api, root, "Root context message.", actor=ANA)
    with store.transaction() as c:
        sub = threads.sub_thread(c, ANA, start["id"])["id"]
    other_root = members_thread(api, members=(ANA, CARA), title="Unrelated thread")
    other_msg = say(api, other_root, "Secret from another conversation.", actor=ANA)
    sub_ask = say(api, sub, "@cara please confirm the SLA cap?", actor=ANA)

    # Make the sub-thread unreadable to Cara (attached to Ana's private task) while root remains readable.
    with store.transaction() as c:
        priv_task = H.task_create(c, ANA, "Private", "Ana only", ANA, private=True, lint=False)
        c.execute("UPDATE conversations SET task_id=? WHERE id=?", (priv_task["id"], sub))
    with store.read() as c:
        cara_who = auth.identity_for_actor(c, CARA)
        ver = inbox_threads.readable_version(c, auth, cara_who, root)
        assert ver is not None
        # Unreadable reply_thread_id fails closed (never falls back to root).
        cand_unreadable_sub = RW.Candidate(
            item_ref=f"thread:{root}",
            lane="threads",
            item_version=str(ver),
            title="Vendor thread",
            focus_message_id=sub_ask["id"],
            reply_thread_id=sub,
        )
        assert RW.read_source(c, auth, cara_who, cand_unreadable_sub) is None
        # focus_message_id from another conversation is rejected.
        cand_cross_conv = RW.Candidate(
            item_ref=f"thread:{root}",
            lane="threads",
            item_version=str(ver),
            title="Vendor thread",
            focus_message_id=other_msg["id"],
        )
        assert RW.read_source(c, auth, cara_who, cand_cross_conv) is None

    # Older focus @mention is preserved even past last 4 messages and MAX_SOURCE_CHARS budget.
    focus_root = members_thread(api, members=(ANA, CARA), title="Long thread")
    old_ask = say(api, focus_root, "@cara can we freeze the Q3 rate card?", actor=ANA)
    for i in range(5):
        say(api, focus_root, f"Chatter {i}: " + ("details " * 60), actor=ANA)
    with store.read() as c:
        cara_who = auth.identity_for_actor(c, CARA)
        ver = inbox_threads.readable_version(c, auth, cara_who, focus_root)
        assert ver is not None
        cand_old_focus = RW.Candidate(
            item_ref=f"thread:{focus_root}",
            lane="threads",
            item_version=str(ver),
            title="Long thread",
            focus_message_id=old_ask["id"],
        )
        extracted = RW.read_source(c, auth, cara_who, cand_old_focus)
        assert extracted is not None
        texts = [m["text"] for m in extracted[0]["messages"]]
        assert any("freeze the Q3 rate card?" in t for t in texts)
        assert len(texts) <= RW.MAX_MESSAGES
        assert sum(len(t) for t in texts) <= RW.MAX_SOURCE_CHARS

    # Focus at the end of 4 max-length messages is also preserved under MAX_SOURCE_CHARS.
    end_ask = say(api, focus_root, "@cara final sign-off on Q3?", actor=ANA)
    with store.read() as c:
        cara_who = auth.identity_for_actor(c, CARA)
        ver = inbox_threads.readable_version(c, auth, cara_who, focus_root)
        assert ver is not None
        cand_end_focus = RW.Candidate(
            item_ref=f"thread:{focus_root}",
            lane="threads",
            item_version=str(ver),
            title="Long thread",
            focus_message_id=end_ask["id"],
        )
        extracted_end = RW.read_source(c, auth, cara_who, cand_end_focus)
        assert extracted_end is not None
        assert any("final sign-off on Q3?" in m["text"] for m in extracted_end[0]["messages"])

    # If focus becomes unreadable (restricted to Ana's private task), read_source skips (returns None).
    with store.transaction() as c:
        c.execute(
            "UPDATE messages SET restricted=1, refs=? WHERE id=?",
            (json.dumps({"task": priv_task["id"]}), end_ask["id"]),
        )
    with store.read() as c:
        cara_who = auth.identity_for_actor(c, CARA)
        ver = inbox_threads.readable_version(c, auth, cara_who, focus_root)
        assert ver is not None
        cand_restricted = RW.Candidate(
            item_ref=f"thread:{focus_root}",
            lane="threads",
            item_version=str(ver),
            title="Long thread",
            focus_message_id=end_ask["id"],
        )
        assert RW.read_source(c, auth, cara_who, cand_restricted) is None

    # 2. Stale queued `who` actor (owner demoted after job queued) must not access company provider keys.
    monkeypatch.setattr(judge, "primary_engine", lambda settings, store=None, vault=None: FakeDecide())
    created_sub = _add_api_key(api, token="ana-test", name="Company Key")
    with store.transaction() as c:
        c.execute("UPDATE model_subscriptions SET owner_id='' WHERE id=?", (created_sub["id"],))
    put(
        api,
        "inbox/rules",
        {"rewrite": {"enabled": True, "pool": "company", "model": "claude-haiku-5-5"}},
        token="ana-test",
    )
    ana_tid = members_thread(api, members=(ANA, BEN), title="Company key check")
    say(api, ana_tid, "@ana please approve the Q4 budget?", actor=BEN)
    with store.read() as c:
        stale_ana_who = Identity(ANA, "owner", "ana@acme.example")
        ver = inbox_threads.readable_version(c, auth, stale_ana_who, ana_tid)
        assert ver is not None
        cand_ana = RW.Candidate(
            item_ref=f"thread:{ana_tid}",
            lane="threads",
            item_version=str(ver),
            title="Company key check",
        )
        extracted_ana = RW.read_source(c, auth, stale_ana_who, cand_ana)
        assert extracted_ana is not None
        cfg = {"enabled": True, "pool": "company", "model": "claude-haiku-5-5"}
        key = RW.key_of(
            RW._workspace_id(store, c),
            ANA,
            cand_ana.item_ref,
            cand_ana.item_version,
            extracted_ana[1],
            cfg["model"],
            RW.config_digest(cfg),
        )
    llm_calls = 0

    def spy_llm_writer(provider, api_key, model, timeout=None, opener=None):
        nonlocal llm_calls
        llm_calls += 1
        return lambda s, u: J.Written({"ask": "Approve Q4 budget?"}, {})

    monkeypatch.setattr(J, "llm_writer", spy_llm_writer)
    with store.read() as c:
        w = RW.writer_for_choice(
            store, c, auth, stale_ana_who, "company", "claude-haiku-5-5", vault=api.app.state.vault
        )
        assert w is not None
    assert llm_calls == 1
    llm_calls = 0
    # Transfer ownership away from Ana (and she is not in bot_admins) before the queued job executes.
    with store.transaction() as c:
        c.execute("DELETE FROM registry_metadata WHERE key=?", (access.OWNER,))
        c.execute(
            "INSERT INTO registry_metadata VALUES(?, ?)",
            (access.OWNER, json.dumps({"email": "ben@acme.example", "revision": 2, "source": "owner"})),
        )
    assert RW.CACHE.start_flight(key, ask=True) is True
    RW._job(store, auth, stale_ana_who, ANA, cfg, cand_ana, key, vault=api.app.state.vault)()
    assert llm_calls == 0
    with store.read() as c:
        assert c.execute("SELECT 1 FROM inbox_rewrites WHERE person_id=?", (ANA,)).fetchall() == []
    RW.CACHE.clear()


def test_ranked_page_two_skips_unranked_page_one_preselection(api, env, monkeypatch):
    _connect_gateway(api, monkeypatch)
    put(api, "inbox/rules", {"rules": "Hide spam.", "rewrite": {"enabled": True}}, token="ben-test")

    for i in range(1, 5):
        title = f"Ranked thread {i}"
        tid = members_thread(api, members=(ANA, BEN), title=title)
        say(api, tid, f"@ben notes for thread {i} — can you confirm?", actor=ANA)
        env.clarity_map[title] = ("buried", 0.9)

    source_reads: list[str] = []
    real_read_source = RW.read_source

    def counting_read_source(c, auth, who, cand):
        source_reads.append(cand.item_ref)
        return real_read_source(c, auth, who, cand)

    monkeypatch.setattr(RW, "read_source", counting_read_source)

    writer_calls: list[str] = []

    def fake_writer(store, c, auth, who, pool, model, **kw):
        def write(system, user):
            title = json.loads(user)["title"]
            writer_calls.append(title)
            return J.Written({"ask": f"Confirm {title}?"}, {"input_tokens": 50, "output_tokens": 10})

        setattr(write, "model", model)
        return write

    monkeypatch.setattr(RW, "writer_for_choice", fake_writer)

    p1 = get(api, "inbox?section=main&limit=2", token="ben-test")
    assert C.idle(10) and RW.idle(10)
    assert p1["next_cursor"]
    p1_titles = {it["title"] for it in p1["items"]}
    p1_refs = {it["item_ref"] for it in p1["items"]}
    assert len(p1_titles) == 2

    # Clear caches and persisted answers so Decide runs fresh on the page-2 request (firing on_verdict for all 4).
    C.CACHE.clear()
    RW.CACHE.clear()
    with api.app.state.store.transaction() as c:
        c.execute("DELETE FROM inbox_answers WHERE person_id=?", (BEN,))
    source_reads.clear()
    writer_calls.clear()

    p2 = get(api, f"inbox?section=main&limit=2&cursor={p1['next_cursor']}", token="ben-test")
    assert C.idle(10) and RW.idle(10)
    assert p2["reset"] is False
    p2_titles = {it["title"] for it in p2["items"]}
    p2_refs = {it["item_ref"] for it in p2["items"]}
    assert len(p2_titles) == 2
    assert p2_titles.isdisjoint(p1_titles)
    assert set(source_reads) == p2_refs
    assert set(writer_calls) == p2_titles
    assert p1_refs.isdisjoint(source_reads)

    # Next read of page 2 attaches the cached rewrites immediately without extra LLM calls.
    p2_again = get(api, f"inbox?section=main&limit=2&cursor={p1['next_cursor']}", token="ben-test")
    assert sum(1 for it in p2_again["items"] if "rewrite" in it) == 2
    assert len(writer_calls) == 2


def test_empty_rules_clarity_passes_task_version_on_full_and_quick_reads(api, env, monkeypatch):
    _connect_gateway(api, monkeypatch)
    put(api, "inbox/rules", {"rewrite": {"enabled": True}}, token="ben-test")

    with api.app.state.store.transaction() as c:
        task = H.task_create(c, ANA, "Release plan", "Notes about rollout phases.", ANA, lint=False)
        ver = H.task(c, task["id"])["version"]
        H.task_ask(c, ANA, task["id"], BEN, "Should we hold phase two until Monday?", kind="ok", seen_version=ver)

    env.clarity_map["Release plan"] = ("buried", 0.9)

    seen_wanted: list[tuple[bool, list[tuple[str, str]]]] = []
    real_rank = C.rank

    def spy_rank(store, person, rules, wanted, engine, *args, **kwargs):
        ask = bool(kwargs.get("ask", True))
        seen_wanted.append((ask, [(w.item_ref, w.item_version) for w in wanted]))
        return real_rank(store, person, rules, wanted, engine, *args, **kwargs)

    monkeypatch.setattr(C, "rank", spy_rank)

    def fake_writer(store, c, auth, who, pool, model, **kw):
        def write(system, user):
            return J.Written({"ask": "Hold phase two until Monday?"}, {"input_tokens": 50, "output_tokens": 10})

        setattr(write, "model", model)
        return write

    monkeypatch.setattr(RW, "writer_for_choice", fake_writer)

    full = get(api, "inbox", token="ben-test")
    assert C.idle(10) and RW.idle(10)
    task_card = next(it for it in full["items"] if it["title"] == "Release plan")
    expected_ver = task_card["item_version"]
    assert expected_ver
    assert seen_wanted[-1] == (True, [(task_card["item_ref"], expected_ver)])

    with api.app.state.store.read() as c:
        row = c.execute(
            "SELECT item_version FROM inbox_answers WHERE person_id=? AND item_ref=?",
            (BEN, task_card["item_ref"]),
        ).fetchone()
    assert row is not None and row["item_version"] == expected_ver

    quick = get(api, "inbox?quick=true", token="ben-test")
    assert seen_wanted[-1] == (False, [(task_card["item_ref"], expected_ver)])
    quick_card = next(it for it in quick["items"] if it["title"] == "Release plan")
    assert quick_card["rewrite"] == {"ask": "Hold phase two until Monday?"}


def test_post_inference_pool_recheck_discards_demoted_owner_rewrite(api, monkeypatch):
    from backend import access, inbox_threads
    from backend.auth import Identity

    store = api.app.state.store
    auth = api.app.state.auth
    monkeypatch.setattr(judge, "primary_engine", lambda settings, store=None, vault=None: FakeDecide())

    created_sub = _add_api_key(api, token="ana-test", name="Company Key")
    with store.transaction() as c:
        c.execute("UPDATE model_subscriptions SET owner_id='' WHERE id=?", (created_sub["id"],))
    put(
        api,
        "inbox/rules",
        {"rewrite": {"enabled": True, "pool": "company", "model": "claude-haiku-5-5"}},
        token="ana-test",
    )
    ana_tid = members_thread(api, members=(ANA, BEN), title="Mid-flight demotion")
    say(api, ana_tid, "@ana please confirm the vendor tier?", actor=BEN)

    with store.read() as c:
        ana_who = Identity(ANA, "owner", "ana@acme.example")
        ver = inbox_threads.readable_version(c, auth, ana_who, ana_tid)
        assert ver is not None
        cand = RW.Candidate(
            item_ref=f"thread:{ana_tid}", lane="threads", item_version=str(ver), title="Mid-flight demotion"
        )
        extracted = RW.read_source(c, auth, ana_who, cand)
        assert extracted is not None
        cfg = {"enabled": True, "pool": "company", "model": "claude-haiku-5-5"}
        key = RW.key_of(
            RW._workspace_id(store, c),
            ANA,
            cand.item_ref,
            cand.item_version,
            extracted[1],
            cfg["model"],
            RW.config_digest(cfg),
        )

    started = threading.Event()
    release = threading.Event()

    def blocking_llm_writer(provider, api_key, model, timeout=None, opener=None):
        def write(system, user):
            started.set()
            assert release.wait(5)
            return J.Written({"ask": "Confirm the vendor tier?"}, {"input_tokens": 60, "output_tokens": 10})

        setattr(write, "model", model)
        return write

    monkeypatch.setattr(J, "llm_writer", blocking_llm_writer)
    assert RW.CACHE.start_flight(key, ask=True) is True
    worker = threading.Thread(
        target=RW._job(store, auth, ana_who, ANA, cfg, cand, key, vault=api.app.state.vault), daemon=True
    )
    worker.start()
    assert started.wait(5)

    # Demote Ana while inference is already in flight.
    with store.transaction() as c:
        c.execute("DELETE FROM registry_metadata WHERE key=?", (access.OWNER,))
        c.execute(
            "INSERT INTO registry_metadata VALUES(?, ?)",
            (access.OWNER, json.dumps({"email": "ben@acme.example", "revision": 2, "source": "owner"})),
        )
    release.set()
    worker.join(timeout=5)
    assert not worker.is_alive()
    with store.read() as c:
        assert c.execute("SELECT 1 FROM inbox_rewrites WHERE person_id=?", (ANA,)).fetchall() == []
    RW.CACHE.clear()


def test_enable_rewrite_requires_decide_provider_not_transient_caps_and_allows_disable_or_text_save(api, monkeypatch):
    # Ben has an authorized personal Anthropic writer, but NO Decide provider is configured.
    _add_api_key(api, token="ben-test", kind="anthropic_key", secret=SYNTHETIC_ANTHROPIC_KEY)
    err = put(
        api,
        "inbox/rules",
        {"rewrite": {"enabled": True, "pool": BEN, "model": "claude-haiku-5-5"}},
        token="ben-test",
        expected=422,
    )
    assert err["error"]["code"] == "rewrite"
    assert "Decide" in err["error"]["detail"]

    # Configuring a Decide provider (TypeSafe key, still no Gateway) allows enabling on Ben's personal pool,
    # even when transient spend cap or rate limit is hit.
    monkeypatch.setattr(api.app.state.store.settings, "typesafe_api_key", "ts_synthetic_test_key_000000000000")
    monkeypatch.setattr(judge, "over_spend_cap", lambda c, settings, gate=False: (10.0, 5.0))
    monkeypatch.setattr(
        limits, "over", lambda *a, **kw: [type("Over", (), {"readmit_at": limits.clock_ms() + 60_000})()]
    )
    enabled = put(
        api,
        "inbox/rules",
        {"rewrite": {"enabled": True, "pool": BEN, "model": "claude-haiku-5-5"}},
        token="ben-test",
    )
    assert enabled["rewrite"] == {"enabled": True, "model": "claude-haiku-5-5", "pool": BEN}

    # Remove Decide provider while rewrite is enabled: text-only saves and disabling must still succeed.
    monkeypatch.setattr(api.app.state.store.settings, "typesafe_api_key", "")
    text_saved = put(api, "inbox/rules", {"rules": "Hide digests."}, token="ben-test")
    assert text_saved["rules"] == "Hide digests."
    assert text_saved["rewrite"]["enabled"] is True

    # Re-confirming enabled=True without Decide is refused again, while disabling always succeeds.
    put(api, "inbox/rules", {"rewrite": {"enabled": True}}, token="ben-test", expected=422)
    disabled = put(api, "inbox/rules", {"rewrite": {"enabled": False}}, token="ben-test")
    assert disabled["rewrite"] == {"enabled": False, "model": "claude-haiku-5-5", "pool": BEN}


def test_expected_rewrite_compare_and_set_prevents_stale_reenable_and_override(api, monkeypatch):
    _connect_gateway(api, monkeypatch)
    _add_api_key(api, token="ben-test", kind="anthropic_key", secret=SYNTHETIC_ANTHROPIC_KEY)
    put(api, "inbox/rules", {"rules": "Hide promos.", "rewrite": {"enabled": True}}, token="ben-test")

    # Another tab disables rewrites while an enabled session still holds the older config.
    put(api, "inbox/rules", {"rewrite": {"enabled": False}}, token="ben-test")

    # Stale enabled session attempting a model/pool edit (and rules change) fails with 409 revision; neither writes.
    stale_edit = put(
        api,
        "inbox/rules",
        {
            "rules": "Hide promos and ads.",
            "rewrite": {"enabled": True, "model": "claude-haiku-5-5", "pool": BEN},
            "expected_rewrite": {"enabled": True, "model": "tico-low-1.0", "pool": "default"},
        },
        token="ben-test",
        expected=409,
    )
    assert stale_edit["error"]["code"] == "revision"
    assert "reopen" in stale_edit["error"]["detail"].lower()
    after_conflict = get(api, "inbox/rules", token="ben-test")
    assert after_conflict["rules"] == "Hide promos."
    assert after_conflict["rewrite"] == {"enabled": False, "model": "tico-low-1.0", "pool": "default"}

    # Reopening and saving against the fresh snapshot succeeds.
    enabled_own = put(
        api,
        "inbox/rules",
        {
            "rewrite": {"enabled": True, "model": "claude-haiku-5-5", "pool": BEN},
            "expected_rewrite": after_conflict["rewrite"],
        },
        token="ben-test",
    )
    assert enabled_own["rewrite"] == {"enabled": True, "model": "claude-haiku-5-5", "pool": BEN}

    # Another stale disabled tab trying to opt in on Default cannot override the active personal provider.
    stale_opt_in = put(
        api,
        "inbox/rules",
        {
            "rewrite": {"enabled": True, "model": "tico-low-1.0", "pool": "default"},
            "expected_rewrite": {"enabled": False, "model": "tico-low-1.0", "pool": "default"},
        },
        token="ben-test",
        expected=409,
    )
    assert stale_opt_in["error"]["code"] == "revision"
    assert get(api, "inbox/rules", token="ben-test")["rewrite"] == {
        "enabled": True,
        "model": "claude-haiku-5-5",
        "pool": BEN,
    }

    # Deliberate partial API writes omitting expected_rewrite continue to work.
    partial_off = put(api, "inbox/rules", {"rewrite": {"enabled": False}}, token="ben-test")
    assert partial_off["rewrite"] == {"enabled": False, "model": "claude-haiku-5-5", "pool": BEN}


def test_get_inbox_does_not_attach_cached_rewrites_when_config_disabled_or_changed_during_slow_decide(
    api, env, monkeypatch
):
    _connect_gateway(api, monkeypatch)
    _add_api_key(api, token="ben-test", kind="anthropic_key", secret=SYNTHETIC_ANTHROPIC_KEY)
    put(api, "inbox/rules", {"rules": "Hide news.", "rewrite": {"enabled": True}}, token="ben-test")

    t1 = members_thread(api, members=(ANA, BEN), title="Vendor renewal")
    say(api, t1, "@ben please approve the 12-month fallback clause?", actor=ANA)
    env.clarity_map["Vendor renewal"] = ("buried", 0.92)

    writer_calls: list[tuple[str, str, str]] = []

    def fake_writer(store, c, auth, who, pool, model, **kw):
        def write(system, user):
            title = json.loads(user)["title"]
            writer_calls.append((pool, model, title))
            return J.Written({"ask": f"[{model}] {title}?"}, {"input_tokens": 60, "output_tokens": 10})

        setattr(write, "model", model)
        return write

    monkeypatch.setattr(RW, "writer_for_choice", fake_writer)

    # Warm cache for Vendor renewal under default/tico-low-1.0.
    get(api, "inbox", token="ben-test")
    assert C.idle(10) and RW.idle(10)
    warm = get(api, "inbox", token="ben-test")
    assert next(it for it in warm["items"] if it["title"] == "Vendor renewal")["rewrite"] == {
        "ask": "[tico-low-1.0] Vendor renewal?"
    }
    writer_calls.clear()

    def run_gated_inbox(mutate_mid_decide):
        entered = threading.Event()
        release = threading.Event()

        class Gated:
            def __getattr__(self, name):
                return getattr(env, name)

            def __call__(self, state, questions, label=None):
                entered.set()
                assert release.wait(5)
                return env(state, questions, label)

        gated = Gated()
        monkeypatch.setattr(judge, "primary_engine", lambda settings, store=None, vault=None: gated)
        box: dict[str, object] = {}

        def worker():
            box["res"] = get(api, "inbox", token="ben-test")

        th = threading.Thread(target=worker, daemon=True)
        th.start()
        assert entered.wait(5)
        mutate_mid_decide()
        release.set()
        th.join(timeout=5)
        assert not th.is_alive()
        monkeypatch.setattr(judge, "primary_engine", lambda settings, store=None, vault=None: env)
        assert C.idle(10) and RW.idle(10)
        return box["res"]

    # 1. Disable rewrites while slow Decide is in flight: cached rewrite must NOT attach and nothing schedules.
    t2 = members_thread(api, members=(ANA, BEN), title="Contract draft")
    say(api, t2, "@ben confirm indemnity wording?", actor=ANA)
    env.clarity_map["Contract draft"] = ("buried", 0.9)
    after_disable = run_gated_inbox(lambda: put(api, "inbox/rules", {"rewrite": {"enabled": False}}, token="ben-test"))
    assert all("rewrite" not in it for it in after_disable["items"])
    assert writer_calls == []
    # Subsequent disabled read also stays clean.
    assert all("rewrite" not in it for it in get(api, "inbox", token="ben-test")["items"])

    # 2. Re-enable on default, then switch to Ben's personal pool mid-Decide: stale default rewrite must NOT attach.
    put(api, "inbox/rules", {"rewrite": {"enabled": True}}, token="ben-test")
    t3 = members_thread(api, members=(ANA, BEN), title="Budget memo")
    say(api, t3, "@ben approve Q4 marketing cap?", actor=ANA)
    env.clarity_map["Budget memo"] = ("buried", 0.9)
    after_switch = run_gated_inbox(
        lambda: put(
            api,
            "inbox/rules",
            {"rewrite": {"enabled": True, "pool": BEN, "model": "claude-haiku-5-5"}},
            token="ben-test",
        )
    )
    assert all("rewrite" not in it for it in after_switch["items"])
    assert writer_calls == []

    # Next fresh read after the config change uses the new pool/model and attaches its rewrites.
    get(api, "inbox", token="ben-test")
    assert C.idle(10) and RW.idle(10)
    assert writer_calls and all(pool == BEN and model == "claude-haiku-5-5" for pool, model, _ in writer_calls)
    fresh = get(api, "inbox", token="ben-test")
    assert next(it for it in fresh["items"] if it["title"] == "Vendor renewal")["rewrite"] == {
        "ask": "[claude-haiku-5-5] Vendor renewal?"
    }


def test_metered_callback_rechecks_consent_after_reservations_and_cancels_cleanly(api, env, monkeypatch):
    _connect_gateway(api, monkeypatch)
    monkeypatch.setitem(limits.CEILINGS, RW.REWRITE_LIMIT_ACTION, {"hr": 1, "day": 1})
    put(api, "inbox/rules", {"rewrite": {"enabled": True}}, token="ben-test")

    tid = members_thread(api, members=(ANA, BEN), title="Board deck")
    say(api, tid, "@ben can we lock the Q4 slides by noon?", actor=ANA)
    env.clarity_map["Board deck"] = ("buried", 0.92)

    writer_calls = 0

    def fake_writer(store, c, auth, who, pool, model, **kw):
        def write(system, user):
            nonlocal writer_calls
            writer_calls += 1
            # Prove no DB transaction is held open across inference.
            with store.transaction() as tx:
                assert tx.execute("SELECT 1").fetchone()[0] == 1
            return J.Written({"ask": "Lock Q4 slides by noon?"}, {"input_tokens": 60, "output_tokens": 10})

        setattr(write, "model", model)
        return write

    monkeypatch.setattr(RW, "writer_for_choice", fake_writer)

    # Disable rewrites AFTER Step 1 and AFTER reserve_call, before judge.metered dispatches writer.
    real_reserve = judge.reserve_call
    revoked_once = False

    def reserve_then_revoke(store, scope, action=judge.DECIDE_CALL, *, now_ms=None):
        nonlocal revoked_once
        taken = real_reserve(store, scope, action, now_ms=now_ms)
        if action == RW.REWRITE_LIMIT_ACTION and not revoked_once:
            revoked_once = True
            put(api, "inbox/rules", {"rewrite": {"enabled": False}}, token="ben-test")
        return taken

    monkeypatch.setattr(judge, "reserve_call", reserve_then_revoke)

    get(api, "inbox", token="ben-test")
    assert C.idle(10) and RW.idle(10)
    assert revoked_once is True
    assert writer_calls == 0
    assert judge._RESERVED[0] == 0.0
    with api.app.state.store.read() as c:
        spend_rows = c.execute(
            "SELECT COUNT(*) FROM events WHERE action=? AND target=?",
            (judge.SPEND_ACTION, RW.REWRITE_LABEL),
        ).fetchone()[0]
    assert spend_rows == 0
    # Disabled read after save attaches nothing.
    assert "rewrite" not in get(api, "inbox", token="ben-test")["items"][0]

    # Re-enabling succeeds immediately: rate limit slot was released and key was NOT negative-cached.
    put(api, "inbox/rules", {"rewrite": {"enabled": True}}, token="ben-test")
    get(api, "inbox", token="ben-test")
    assert C.idle(10) and RW.idle(10)
    assert writer_calls == 1
    after = get(api, "inbox", token="ben-test")
    assert after["items"][0]["rewrite"] == {"ask": "Lock Q4 slides by noon?"}


def test_legacy_default_direct_model_normalizes_to_server_env_and_forbids_mismatches(api, env, monkeypatch):
    env_key = "sk-ant-api03-synthetic-env-key-000000000000"
    env_cfg = {"enabled": True, "model": "claude-haiku-5-5", "pool": RW.ENV_POOL}
    assert RW.normalize_config({"enabled": True, "model": "tico-cheap-1.0", "pool": "default"})["pool"] == "default"
    assert RW.normalize_config({"enabled": True, "model": "claude-haiku-5-5", "pool": "default"}) == env_cfg
    assert RW.normalize_config({"enabled": False, "model": "mercury-3", "pool": ""})["pool"] == RW.ENV_POOL
    assert RW.normalize_config({"enabled": True, "model": "claude-haiku-5-5", "pool": BEN})["pool"] == BEN

    store, auth, vault = api.app.state.store, api.app.state.auth, api.app.state.vault
    _connect_gateway(api, monkeypatch)
    _add_api_key(api, token="ben-test", kind="anthropic_key", secret=SYNTHETIC_ANTHROPIC_KEY)
    monkeypatch.setenv("ANTHROPIC_API_KEY", env_key)

    llm_calls, gw_calls = [], []
    monkeypatch.setattr(
        J,
        "llm_writer",
        lambda p, k, m, **_: lambda s, u: (llm_calls.append((p, k, m)), J.Written({"ask": "Ok?"}, {}))[1],
    )
    monkeypatch.setattr(
        J, "gateway_writer", lambda _k, _b, m, **_: lambda s, u: (gw_calls.append(m), J.Written({"ask": "Gw?"}, {}))[1]
    )

    def writer(pool, model):
        with store.read() as c:
            return RW.writer_for_choice(store, c, auth, auth.identity_for_actor(c, BEN), pool, model, vault=vault)

    assert writer("default", "claude-haiku-5-5") is None and writer(RW.ENV_POOL, "tico-low-1.0") is None
    writer(RW.ENV_POOL, "claude-haiku-5-5")("sys", "usr")
    assert llm_calls == [("anthropic", env_key, "claude-haiku-5-5")] and gw_calls == []

    # Legacy persisted `default` + direct model normalizes to `server-env` and routes via server env, not Gateway.
    llm_calls.clear()
    legacy = json.dumps({"text": "Hide.", "previous": None, "rewrite": {**env_cfg, "pool": "default"}})
    with store.transaction() as c:
        c.execute("INSERT OR REPLACE INTO preferences VALUES(?,?,?,?)", (CARA, "inbox.rules", legacy, H.now()))
    cara = get(api, "inbox/rules", token="cara-test")
    assert cara["rewrite"] == env_cfg and {"id": RW.ENV_POOL, "name": "Server API keys"} in cara["rewrite_pools"]
    tid = members_thread(api, members=(ANA, CARA), title="Legacy payer")
    say(api, tid, "@cara can you confirm renewal terms?", actor=ANA)
    env.clarity_map["Legacy payer"] = ("buried", 0.92)
    get(api, "inbox", token="cara-test")
    assert C.idle(10) and RW.idle(10)
    assert llm_calls == [("anthropic", env_key, "claude-haiku-5-5")] and gw_calls == []

    # Mismatched pool/model rejected; valid ENV_POOL accepted; removing env key never falls back to Gateway/vault.
    for bad in (
        {**env_cfg, "pool": "default"},
        {**env_cfg, "enabled": False, "pool": "default"},
        {**env_cfg, "model": "tico-low-1.0"},
    ):
        put(api, "inbox/rules", {"rewrite": bad}, token="ben-test", expected=422)
    assert put(api, "inbox/rules", {"rewrite": env_cfg}, token="ben-test")["rewrite"] == env_cfg
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert writer(RW.ENV_POOL, "claude-haiku-5-5") is None
    put(api, "inbox/rules", {"rewrite": {"enabled": True}}, token="cara-test", expected=422)
    assert put(api, "inbox/rules", {"rewrite": {"enabled": False}}, token="cara-test")["rewrite"]["enabled"] is False


def test_server_env_persists_as_default_for_rollback_and_preserves_invalid_tico_model(api, monkeypatch):
    store, auth, vault = api.app.state.store, api.app.state.auth, api.app.state.vault
    _connect_gateway(api, monkeypatch)
    monkeypatch.setattr(store.settings, "enabled_providers", ("anthropic",))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-synthetic-env-key-000000000000")

    def stored_rewrite(actor):
        with store.read() as c:
            row = c.execute("SELECT value FROM preferences WHERE actor=? AND key='inbox.rules'", (actor,)).fetchone()
        return json.loads(row[0])["rewrite"]

    # Disabled and enabled `server-env` + direct model return `server-env` via GET/PUT, but persist `default`
    # so a rollback to an older Tico build still sees and routes server API keys.
    env_off = {"enabled": False, "model": "claude-haiku-5-5", "pool": RW.ENV_POOL}
    env_on = {**env_off, "enabled": True}
    assert put(api, "inbox/rules", {"rewrite": env_off}, token="ben-test")["rewrite"] == env_off
    assert get(api, "inbox/rules", token="ben-test")["rewrite"] == env_off
    assert stored_rewrite(BEN) == {"enabled": False, "model": "claude-haiku-5-5", "pool": RW.DEFAULT_POOL}

    assert put(api, "inbox/rules", {"rewrite": {"enabled": True}}, token="ben-test")["rewrite"] == env_on
    assert get(api, "inbox/rules", token="ben-test")["rewrite"] == env_on
    saved_on = stored_rewrite(BEN)
    assert saved_on == {"enabled": True, "model": "claude-haiku-5-5", "pool": RW.DEFAULT_POOL}
    assert RW.normalize_config(saved_on) == env_on

    # Disabling (even without the server key) and text-only saves keep the rollback-safe `default` format.
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert put(api, "inbox/rules", {"rewrite": {"enabled": False}}, token="ben-test")["rewrite"] == env_off
    assert stored_rewrite(BEN) == {"enabled": False, "model": "claude-haiku-5-5", "pool": RW.DEFAULT_POOL}
    assert put(api, "inbox/rules", {"rules": "Hide promos."}, token="ben-test")["rewrite"] == env_off
    assert get(api, "inbox/rules", token="ben-test")["rewrite"] == env_off
    assert stored_rewrite(BEN) == {"enabled": False, "model": "claude-haiku-5-5", "pool": RW.DEFAULT_POOL}

    # Stored invalid `server-env` + Tico model is never rewritten to `default` (must not become Gateway enabled).
    invalid = {"enabled": True, "model": "tico-low-1.0", "pool": RW.ENV_POOL}
    with store.transaction() as c:
        c.execute(
            "INSERT OR REPLACE INTO preferences VALUES(?,?,?,?)",
            (CARA, "inbox.rules", json.dumps({"text": "Hide.", "previous": None, "rewrite": invalid}), H.now()),
        )
    assert put(api, "inbox/rules", {"rules": "Hide digests."}, token="cara-test")["rewrite"] == invalid
    assert stored_rewrite(CARA) == invalid
    assert get(api, "inbox/rules", token="cara-test")["rewrite"] == invalid
    with store.read() as c:
        who = auth.identity_for_actor(c, CARA)
        assert RW.writer_for_choice(store, c, auth, who, invalid["pool"], invalid["model"], vault=vault) is None
    invalid_off = {**invalid, "enabled": False}
    assert put(api, "inbox/rules", {"rewrite": {"enabled": False}}, token="cara-test")["rewrite"] == invalid_off
    assert stored_rewrite(CARA) == invalid_off
    assert get(api, "inbox/rules", token="cara-test")["rewrite"] == invalid_off


def test_long_message_head_tail_excerpt_focus_marking_and_multi_decision_preservation(api, env, monkeypatch):
    _connect_gateway(api, monkeypatch)
    put(api, "inbox/rules", {"rewrite": {"enabled": True}}, token="ben-test")

    tid_a = members_thread(api, members=(ANA, BEN), title="Support SLA report")
    say(api, tid_a, "Earlier context: volume steady.", actor=ANA)
    long_report = (
        "@ben Weekly metrics: 412 resolved, 98.4% SLA; "
        + ("median reply 14m; backlog cleared with zero escalations; " * 10)
        + "Decision needed: pick weekend coverage or change the promise."
    )
    assert len(long_report) > RW.MAX_MESSAGE_CHARS
    say(api, tid_a, long_report, actor=ANA)

    tid_b = members_thread(api, members=(ANA, BEN), title="Launch rollout")
    long_multi = (
        "@ben Rollout checklist: "
        + ("QA verified staging builds and docs updates are queued; " * 10)
        + "1) Which launch channel? 2) Ops vs support owners? 3) Customer wording approved?"
    )
    assert len(long_multi) > RW.MAX_MESSAGE_CHARS
    say(api, tid_b, long_multi, actor=ANA)

    env.clarity_map["Support SLA report"] = ("buried", 0.92)
    env.clarity_map["Launch rollout"] = ("buried", 0.92)

    seen_payloads: dict[str, dict[str, object]] = {}

    def fake_writer(store, c, auth, who, pool, model, **kw):
        def write(system, user):
            payload = json.loads(user)
            seen_payloads[payload["title"]] = payload
            return J.Written({"ask": "Confirmed?"}, {"input_tokens": 90, "output_tokens": 10})

        setattr(write, "model", model)
        return write

    monkeypatch.setattr(RW, "writer_for_choice", fake_writer)

    get(api, "inbox", token="ben-test")
    assert C.idle(10) and RW.idle(10)
    assert set(seen_payloads) == {"Support SLA report", "Launch rollout"}

    payload_a = seen_payloads["Support SLA report"]
    assert payload_a["reader"] == "@ben"
    assert "ben@acme.example" not in json.dumps(payload_a)
    msgs_a = payload_a["messages"]
    assert isinstance(msgs_a, list) and len(msgs_a) == 2
    assert "focus" not in msgs_a[0]
    focus_a = msgs_a[1]
    assert focus_a["focus"] is True and focus_a["truncated"] is True
    assert len(focus_a["text"]) <= RW.MAX_MESSAGE_CHARS
    head_a, tail_a = focus_a["text"].split(RW.EXCERPT_SEP, 1)
    assert len(head_a) < len(tail_a)
    assert head_a.startswith("@ben Weekly metrics")
    assert "Decision needed: pick weekend coverage or change the promise." in tail_a

    focus_b = seen_payloads["Launch rollout"]["messages"][0]
    assert focus_b["focus"] is True and focus_b["truncated"] is True
    assert len(focus_b["text"]) <= RW.MAX_MESSAGE_CHARS
    for q in ("Which launch channel?", "Ops vs support owners?", "Customer wording approved?"):
        assert q in focus_b["text"]


def test_excerpt_redaction_guard_blocks_straddling_and_pem_secrets_with_bounded_scan(api, monkeypatch):
    from backend import inbox_threads

    store, auth = api.app.state.store, api.app.state.auth

    # 1. Secret straddling the head cut boundary (~149 chars) must fail closed, never leaking a prefix.
    tid_head = members_thread(api, members=(ANA, BEN), title="Head boundary secret")
    prefix = "@ben " + ("notes " * 23)  # ~143 chars so token straddles head_budget (~149)
    msg_head = say(api, tid_head, f"{prefix}{SYNTHETIC_ANTHROPIC_KEY} " + ("filler " * 80), actor=ANA)

    # 2. Secret field (`api_key=value`) straddling the tail cut boundary so only value would fall into tail.
    tid_tail = members_thread(api, members=(ANA, BEN), title="Tail boundary secret")
    tail_pad = "please review this deployment rollout checklist and confirm the timeline before Friday " * 3
    msg_tail = say(
        api,
        tid_tail,
        "@ben " + ("background " * 80) + "api_key=synthetic_secret_val_998877 " + tail_pad,
        actor=ANA,
    )

    # 3. Truncated PEM private key header at head of a long message must fail closed.
    tid_pem = members_thread(api, members=(ANA, BEN), title="PEM header secret")
    msg_pem = say(
        api,
        tid_pem,
        "@ben -----BEGIN RSA PRIVATE KEY----- " + ("AAAA " * 300) + " please rotate?",
        actor=ANA,
    )

    with store.read() as c:
        ben_who = auth.identity_for_actor(c, BEN)
        for tid, title, msg in (
            (tid_head, "Head boundary secret", msg_head),
            (tid_tail, "Tail boundary secret", msg_tail),
            (tid_pem, "PEM header secret", msg_pem),
        ):
            ver = inbox_threads.readable_version(c, auth, ben_who, tid)
            assert ver is not None
            cand = RW.Candidate(
                item_ref=f"thread:{tid}",
                lane="threads",
                item_version=str(ver),
                title=title,
                focus_message_id=msg["id"],
            )
            assert RW.read_source(c, auth, ben_who, cand) is None

    # 4. Very large message (>20KB) with a secret far in the unselected middle stays strictly scan-bounded.
    tid_huge = members_thread(api, members=(ANA, BEN), title="Huge report")
    huge_body = (
        "@ben Quarterly summary header for review. "
        + ("alpha beta gamma delta " * 500)
        + f" {SYNTHETIC_ANTHROPIC_KEY} "
        + ("epsilon zeta eta theta " * 500)
        + "Decision needed: approve the Q4 rollout?"
    )
    assert len(huge_body) > 20_000
    msg_huge = say(api, tid_huge, huge_body, actor=ANA)

    scanned_lengths: list[int] = []
    real_contains_secret = RW.contains_secret

    def spy_contains_secret(text: str) -> bool:
        scanned_lengths.append(len(text))
        return real_contains_secret(text)

    monkeypatch.setattr(RW, "contains_secret", spy_contains_secret)

    with store.read() as c:
        ben_who = auth.identity_for_actor(c, BEN)
        ver = inbox_threads.readable_version(c, auth, ben_who, tid_huge)
        assert ver is not None
        cand_huge = RW.Candidate(
            item_ref=f"thread:{tid_huge}",
            lane="threads",
            item_version=str(ver),
            title="Huge report",
            focus_message_id=msg_huge["id"],
        )
        extracted = RW.read_source(c, auth, ben_who, cand_huge)
        assert extracted is not None
        text = extracted[0]["messages"][0]["text"]
        assert len(text) <= RW.MAX_MESSAGE_CHARS
        assert "Decision needed: approve the Q4 rollout?" in text
        assert SYNTHETIC_ANTHROPIC_KEY not in text and "sk-ant" not in text
        max_allowed_scan = RW.MAX_MESSAGE_CHARS + 2 * RW.SECRET_SCAN_MARGIN + 1
        assert scanned_lengths and max(scanned_lengths) <= max_allowed_scan


def test_addressed_to_other_handle_deterministic_skip_is_conservative(api, env, monkeypatch):
    from backend import inbox_threads

    _connect_gateway(api, monkeypatch)
    put(api, "inbox/rules", {"rewrite": {"enabled": True}}, token="ben-test")
    store, auth = api.app.state.store, api.app.state.auth

    replay_focus = "@shipping-owner run status and ship if approved. Next time ping @coordinator instead of @ben."
    later_status = ["First run started", "@shipping-owner check tomorrow", "Deployment update posted"]

    # Task thread addressed to @shipping-owner with passive @ben + later status chatter -> skipped, zero LLM calls.
    with store.transaction() as c:
        task = H.task_create(c, ANA, "Order #42 freight", "Freight handoff notes.", ANA, lint=False)
        task_tid = task["conversation_id"]
    say(api, task_tid, replay_focus, actor=ANA)
    for note in later_status:
        say(api, task_tid, note, actor=ANA)
    # Co-addressed and multi-ask threads mentioning @ben non-passively -> NOT skipped, reach LLM.
    for title, body in (
        ("Joint signoff", "@ana @ben can you confirm the vendor cap by Friday?"),
        ("Fee approval and", "@shipping-owner please ship, and @ben please approve the fee"),
        ("Fee approval ask", "@shipping-owner please ship. Can @ben approve the fee?"),
    ):
        tid = members_thread(api, members=(ANA, BEN), title=title)
        say(api, tid, body, actor=CARA)

    for title in ("Order #42 freight", "Joint signoff", "Fee approval and", "Fee approval ask"):
        env.clarity_map[title] = ("buried", 0.92)

    called_titles: list[str] = []

    def fake_writer(store, c, auth, who, pool, model, **kw):
        def write(system, user):
            called_titles.append(json.loads(user)["title"])
            return J.Written({"ask": "Confirm the request?"}, {"input_tokens": 70, "output_tokens": 10})

        setattr(write, "model", model)
        return write

    monkeypatch.setattr(RW, "writer_for_choice", fake_writer)

    get(api, "inbox", token="ben-test")
    assert C.idle(10) and RW.idle(10)
    assert set(called_titles) == {"Joint signoff", "Fee approval and", "Fee approval ask"}

    # Unit checks: skip only narrow explicitly passive references; uncertain/multiple asks default to no-skip.
    assert RW._focus_addressed_to_other(replay_focus, "@ben", later_status)
    assert RW._focus_addressed_to_other(replay_focus, "@ben", ["", "@shipping-owner waiting on @ben\u2019s PR"])
    assert RW._focus_addressed_to_other("@shipping-owner take over; prior contact was @ben.", "@ben")
    assert RW._focus_addressed_to_other("@release-owner cut v2.4 once @ben's PR merges?", "@ben")
    for keep_later in (
        ["First run started", "@ben can you confirm the customs code?"],
        ["Can @ben confirm the customs code?"],
        ["@shipping-owner synced with @ben earlier"],
        ["x" * (RW._DIRECT_ADDR_MAX_SCAN + 1)],
    ):
        assert not RW._focus_addressed_to_other(replay_focus, "@ben", keep_later), f"unexpected skip: {keep_later}"

    for keep in (
        "@ana @ben can you sign off on clause 3?",
        "@shipping-owner please ship, and @ben please approve the fee",
        "@shipping-owner please ship. Can @ben approve the fee?",
        "@shipping-owner synced with @ben earlier",
        "@shipping-owner's shipment needs @ben's approval.",
    ):
        assert not RW._focus_addressed_to_other(keep, "@ben"), f"unexpected skip: {keep}"

    def _read_for_focus(tid: str, focus_id: str, title: str):
        with store.read() as c:
            ben_who = auth.identity_for_actor(c, BEN)
            ver = inbox_threads.readable_version(c, auth, ben_who, tid)
            assert ver is not None
            cand = RW.Candidate(
                item_ref=f"thread:{tid}",
                lane="threads",
                item_version=str(ver),
                title=title,
                focus_message_id=focus_id,
            )
            return RW.read_source(c, auth, ben_who, cand)

    # Intervening direct @ben buried behind 3 later status lines in the same window is included, not skipped.
    buried_tid = members_thread(api, members=(ANA, BEN), title="Follow-up ask")
    first = say(api, buried_tid, replay_focus, actor=ANA)
    say(api, buried_tid, "@ben can you confirm the customs code?", actor=ANA)
    for note in later_status:
        say(api, buried_tid, note, actor=ANA)
    extracted = _read_for_focus(buried_tid, first["id"], "Follow-up ask")
    assert extracted is not None
    msgs = extracted[0]["messages"]
    assert len(msgs) <= RW.MAX_MESSAGES
    assert sum(len(m["text"]) for m in msgs) <= RW.MAX_SOURCE_CHARS
    assert any("customs code?" in m["text"] for m in msgs)

    # Intervening direct question not visible in bounded source abstains rather than rewriting someone else's ask.
    clipped_tid = members_thread(api, members=(ANA, BEN), title="Clipped ask")
    clipped_first = say(api, clipped_tid, replay_focus, actor=ANA)
    say(api, clipped_tid, ("background " * 40) + "@ben confirm customs code? " + ("trailing " * 45), actor=ANA)
    assert _read_for_focus(clipped_tid, clipped_first["id"], "Clipped ask") is None

    overflow_tid = members_thread(api, members=(ANA, BEN), title="Overflow asks")
    overflow_first = say(api, overflow_tid, replay_focus, actor=ANA)
    for i in range(RW.MAX_MESSAGES):
        say(api, overflow_tid, f"@ben confirm step {i}?", actor=ANA)
    assert _read_for_focus(overflow_tid, overflow_first["id"], "Overflow asks") is None

    oversized_tid = members_thread(api, members=(ANA, BEN), title="Oversized later")
    oversized_first = say(api, oversized_tid, replay_focus, actor=ANA)
    say(api, oversized_tid, "x" * (RW._DIRECT_ADDR_MAX_SCAN + 1), actor=ANA)
    assert _read_for_focus(oversized_tid, oversized_first["id"], "Oversized later") is None

    # Unreadable/restricted intervening message mentioning @ben never expands access or disables skip.
    restricted_tid = members_thread(api, members=(ANA, BEN), title="Restricted follow-up")
    restricted_first = say(api, restricted_tid, replay_focus, actor=ANA)
    hidden_ask = say(api, restricted_tid, "@ben confirm private customs code?", actor=ANA)
    with store.transaction() as c:
        priv_task = H.task_create(c, ANA, "Private", "Ana only", ANA, private=True, lint=False)
        c.execute(
            "UPDATE messages SET restricted=1, refs=? WHERE id=?",
            (json.dumps({"task": priv_task["id"]}), hidden_ask["id"]),
        )
    assert _read_for_focus(restricted_tid, restricted_first["id"], "Restricted follow-up") is None


def test_parse_rewrite_preserves_complete_two_option_asks_and_rejects_oversized_or_ellipsis():
    assert RW.PROMPT_VERSION == "v3"
    assert RW.ASK_TARGET_CHARS == 140
    assert RW.ASK_MAX_CHARS == 280
    assert RW.CONTEXT_MAX_CHARS == 200
    assert "<=140" in RW.SYSTEM_PROMPT and "<=200" in RW.SYSTEM_PROMPT

    raw_ask = (
        "  Should we launch Option A (monthly billing at $29/seat with a 14-day pilot)\n"
        "  or Option B (annual billing at $24/seat with a 60-day onboarding window) before Friday's freeze?  "
    )
    expected_ask = " ".join(raw_ask.split())
    assert 140 < len(expected_ask) <= RW.ASK_MAX_CHARS
    raw_ctx = "  Finance approved both tiers\n  in yesterday's review.  "
    expected_ctx = "Finance approved both tiers in yesterday's review."
    assert RW.classify_rewrite({"ask": raw_ask, "context": raw_ctx}) == (
        "kept",
        RW.Rewrite(ask=expected_ask, context=expected_ctx),
    )
    assert RW.parse_rewrite({"ask": raw_ask, "context": raw_ctx}) == RW.Rewrite(ask=expected_ask, context=expected_ctx)

    # Exact normalized boundaries are kept (even when unnormalized whitespace exceeds the limit); one char over rejects.
    ask_280 = ("word " * 55) + "done?"
    assert len(ask_280) == RW.ASK_MAX_CHARS
    assert RW.classify_rewrite({"ask": f"  {ask_280}  "}) == ("kept", RW.Rewrite(ask=ask_280))
    assert RW.classify_rewrite({"ask": f"{ask_280}!"}) == ("rejected", None)
    assert RW.parse_rewrite({"ask": f"{ask_280}!"}) is None

    ctx_200 = ("fact " * 39) + "done."
    assert len(ctx_200) == RW.CONTEXT_MAX_CHARS
    assert RW.classify_rewrite({"ask": "Pick Option A or Option B?", "context": f"  {ctx_200}\n"}) == (
        "kept",
        RW.Rewrite(ask="Pick Option A or Option B?", context=ctx_200),
    )

    # Non-string, overly long (>200), or trailing-ellipsis context is dropped while keeping a complete ask.
    for dropped_ctx in (123, f"{ctx_200}!", "Procurement finished review\u2026", "Procurement finished review..."):
        assert RW.classify_rewrite({"ask": "Approve Option A or Option B?", "context": dropped_ctx}) == (
            "kept",
            RW.Rewrite(ask="Approve Option A or Option B?"),
        ), dropped_ctx

    # Unfinished ellipsis asks are rejected, while internal version dots remain allowed.
    for unfinished in (
        {"ask": "Approve Option A or Option B\u2026"},
        {"ask": "Approve Option A or Option B..."},
        {"ask": "Approve Option A or Option B\u2026?"},
        {"ask": "Approve Option A or Option B...?"},
        {"ask": 'Approve Option A or Option B..."'},
    ):
        assert RW.classify_rewrite(unfinished) == ("rejected", None), unfinished
    assert RW.classify_rewrite({"ask": "Ship v1.2.3 or v2.0.0?"}) == (
        "kept",
        RW.Rewrite(ask="Ship v1.2.3 or v2.0.0?"),
    )

    # Explicit abstain vs malformed output and whole-output secret checks (even on dropped context).
    assert RW.classify_rewrite({"abstain": True}) == ("abstain", None)
    assert RW.parse_rewrite({"abstain": True}) is None
    for rejected in (
        "not a dict",
        {"abstain": "yes"},
        {"abstain": True, "ask": f"Check {SYNTHETIC_ANTHROPIC_KEY}"},
        {"ask": "Approve Option A or Option B?", "extra": SYNTHETIC_ANTHROPIC_KEY},
        {"ask": f"Check {SYNTHETIC_ANTHROPIC_KEY}?"},
        {"ask": "Approve?", "context": f"Key is {SYNTHETIC_ANTHROPIC_KEY}"},
        {"ask": "Approve?", "context": f"{ctx_200} {SYNTHETIC_ANTHROPIC_KEY}"},
        {"ask": "Approve?", "context": f"Key is {SYNTHETIC_ANTHROPIC_KEY}..."},
        {"ask": "Approve?", "context": [SYNTHETIC_ANTHROPIC_KEY]},
    ):
        assert RW.classify_rewrite(rejected) == ("rejected", None), rejected


def test_inbox_rewrite_choice_openapi_declares_optional_runtime():
    from backend import openapi_v2

    doc = openapi_v2.generate()
    schema = doc["components"]["schemas"]["InboxRewriteChoice"]
    assert schema["properties"]["runtime"]["type"] == "string"
    assert "runtime" not in schema.get("required", [])

    rules_schema = doc["components"]["schemas"]["InboxRules"]
    assert "rewrite_status" in rules_schema["properties"]
    assert "rewrite_status" not in rules_schema.get("required", [])
    status_schema = doc["components"]["schemas"]["InboxRewriteStatus"]
    assert set(status_schema["properties"]) == {"window_seconds", "last", "kept", "abstain", "rejected", "no_result"}


def test_durable_direct_rewrites_survive_restart_and_enforce_isolation_expiry_and_db_errors(api, env, monkeypatch):
    import sqlite3

    from backend import inbox_rewrite_jobs as JOBS

    _connect_gateway(api, monkeypatch)
    store = api.app.state.store
    put(api, "inbox/rules", {"rules": "Hide spam.", "rewrite": {"enabled": True}}, token="ben-test")

    t1 = members_thread(api, members=(ANA, BEN), title="Durable alpha")
    say(api, t1, "@ben should we pick plan A or plan B by Friday?", actor=ANA)
    t2 = members_thread(api, members=(ANA, BEN), title="Durable beta")
    say(api, t2, "@ben approve vendor invoice?", actor=ANA)
    t_shared = members_thread(api, members=(ANA, BEN, CARA), title="Shared ask")
    say(api, t_shared, "@ana @ben confirm launch checklist?", actor=CARA)

    env.clarity_map["Durable alpha"] = ("buried", 0.9)
    env.clarity_map["Durable beta"] = ("needs context", 0.85)
    env.clarity_map["Shared ask"] = ("buried", 0.9)

    writer_calls: list[str] = []

    def fake_writer(st, c, auth, who, pool, model, **kw):
        def write(system, user):
            title = json.loads(user)["title"]
            writer_calls.append(title)
            if title == "Durable alpha":
                return J.Written({"ask": "Pick plan A or plan B?", "context": "Due Friday."}, {})
            return J.Written({"ask": f"Confirm {title}?"}, {})

        setattr(write, "model", model)
        return write

    monkeypatch.setattr(RW, "writer_for_choice", fake_writer)

    def _restart(*, clear_answers: bool = False) -> None:
        assert C.idle(10) and RW.idle(10)
        C.CACHE.clear()
        RW.CACHE.clear()
        JOBS.clear(store)
        store.token = object()
        if clear_answers:
            with store.transaction() as c:
                c.execute("DELETE FROM inbox_answers")

    # 1. Populate persisted rows (no in-memory positive cache copy).
    get(api, "inbox", token="ben-test")
    assert C.idle(10) and RW.idle(10)
    assert len(writer_calls) == 3
    assert not hasattr(RW.CACHE, "_found")
    alpha_ref = f"thread:{t1}"

    # 2. Restart (clear process state + rotate ephemeral store.token): attach_and_schedule and trigger_one reuse DB.
    _restart()
    after = {it["title"]: it for it in get(api, "inbox", token="ben-test")["items"]}
    assert after["Durable alpha"]["rewrite"] == {"ask": "Pick plan A or plan B?", "context": "Due Friday."}
    assert after["Durable beta"]["rewrite"] == {"ask": "Confirm Durable beta?"}
    assert after["Shared ask"]["rewrite"] == {"ask": "Confirm Shared ask?"}
    assert C.idle(10) and RW.idle(10)
    assert len(writer_calls) == 3

    _restart(clear_answers=True)
    env.gate = threading.Event()
    get(api, "inbox", token="ben-test")
    env.gate.set()
    assert C.idle(10) and RW.idle(10)
    env.gate = None
    assert len(writer_calls) == 3

    # 3. Cross-workspace isolation: changing durable workspace scope prevents reuse in both directions.
    _restart()
    monkeypatch.setattr(store.settings, "environment_id", "other-workspace")
    other_ws = {it["title"]: it for it in get(api, "inbox", token="ben-test")["items"]}
    assert "rewrite" not in other_ws["Durable alpha"]
    assert C.idle(10) and RW.idle(10)
    assert len(writer_calls) == 6
    monkeypatch.setattr(store.settings, "environment_id", "")
    _restart()
    back = {it["title"]: it for it in get(api, "inbox", token="ben-test")["items"]}
    assert "rewrite" not in back["Durable alpha"]
    assert C.idle(10) and RW.idle(10)
    assert len(writer_calls) == 9

    # 4. Viewer isolation: Ana does not reuse Ben's persisted row for the same thread.
    put(api, "inbox/rules", {"rules": "Hide spam.", "rewrite": {"enabled": True}}, token="ana-test")
    ana_first = {it["title"]: it for it in get(api, "inbox", token="ana-test")["items"]}
    assert "rewrite" not in ana_first["Shared ask"]
    assert C.idle(10) and RW.idle(10)
    assert len(writer_calls) == 10
    ana_second = {it["title"]: it for it in get(api, "inbox", token="ana-test")["items"]}
    assert ana_second["Shared ask"]["rewrite"] == {"ask": "Confirm Shared ask?"}

    # 5. Version / source-digest isolation: editing thread invalidates old row and overwrites in place.
    say(api, t1, "Update: deadline moved to Monday.", actor=ANA)
    _restart()
    changed = {it["title"]: it for it in get(api, "inbox", token="ben-test")["items"]}
    assert "rewrite" not in changed["Durable alpha"]
    assert C.idle(10) and RW.idle(10)
    assert len(writer_calls) == 11
    with store.read() as c:
        alpha_rows = c.execute(
            "SELECT rewritten_at FROM inbox_rewrites WHERE person_id=? AND item_ref=?", (BEN, alpha_ref)
        ).fetchall()
    assert len(alpha_rows) == 1
    alpha_ts = float(alpha_rows[0][0])

    # 6. Non-sliding 7-day TTL and bounded indexed pruning.
    monkeypatch.setattr(RW, "_wall", lambda: alpha_ts + RW.TTL_SECONDS - 60)
    _restart()
    near_end = {it["title"]: it for it in get(api, "inbox", token="ben-test")["items"]}
    assert near_end["Durable alpha"]["rewrite"] == {"ask": "Pick plan A or plan B?", "context": "Due Friday."}
    assert C.idle(10) and RW.idle(10)
    assert len(writer_calls) == 11
    with store.read() as c:
        still_ts = float(
            c.execute(
                "SELECT rewritten_at FROM inbox_rewrites WHERE person_id=? AND item_ref=?", (BEN, alpha_ref)
            ).fetchone()[0]
        )
    assert still_ts == alpha_ts

    with store.transaction() as c:
        for idx in range(3):
            c.execute(
                "INSERT INTO inbox_rewrites(person_id, item_ref, key_digest, ask, context, rewritten_at) "
                "VALUES (?, ?, 'deadbeef', 'Old?', NULL, ?)",
                (BEN, f"thread:expired-{idx}", alpha_ts - 10),
            )
    assert not hasattr(RW, "_PRUNED_AT")
    expired_at = alpha_ts + RW.TTL_SECONDS + 60
    monkeypatch.setattr(RW, "_wall", lambda: expired_at)
    _restart()
    calls_before_expiry = len(writer_calls)
    expired = {it["title"]: it for it in get(api, "inbox", token="ben-test")["items"]}
    assert "rewrite" not in expired["Durable alpha"]
    assert C.idle(10) and RW.idle(10)
    assert len(writer_calls) > calls_before_expiry
    with store.read() as c:
        assert len(c.execute("SELECT 1 FROM inbox_rewrites WHERE item_ref LIKE 'thread:expired-%'").fetchall()) == 3

    from datetime import datetime, timezone

    from backend.maintenance_steps import clean_up

    calls_before_prune = len(writer_calls)
    monkeypatch.setattr(RW, "PRUNE_BATCH", 2)
    expired_iso = datetime.fromtimestamp(expired_at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    clean_up.run(None, {"store": store, "now": expired_iso})
    assert len(writer_calls) == calls_before_prune
    with store.read() as c:
        assert c.execute("SELECT 1 FROM inbox_rewrites WHERE item_ref LIKE 'thread:expired-%'").fetchall() == []
        assert c.execute("SELECT 1 FROM inbox_rewrites WHERE person_id=? AND item_ref=?", (BEN, alpha_ref)).fetchall()
    assert RW.prune_kept(store, expired_at) == 0

    # 7. Disabling/changing rewrite settings clears only that viewer's persisted rows.
    get(api, "inbox", token="ana-test")
    assert C.idle(10) and RW.idle(10)
    with store.read() as c:
        assert c.execute("SELECT 1 FROM inbox_rewrites WHERE person_id=?", (BEN,)).fetchall()
        assert len(c.execute("SELECT 1 FROM inbox_rewrites WHERE person_id=?", (ANA,)).fetchall()) == 1
    put(api, "inbox/rules", {"rewrite": {"enabled": False}}, token="ben-test")
    with store.read() as c:
        assert c.execute("SELECT 1 FROM inbox_rewrites WHERE person_id=?", (BEN,)).fetchall() == []
        assert len(c.execute("SELECT 1 FROM inbox_rewrites WHERE person_id=?", (ANA,)).fetchall()) == 1

    # 8. DB write error discards result cleanly, does not show stale data, and cleans flights.
    put(api, "inbox/rules", {"rewrite": {"enabled": True}}, token="ben-test")
    real_keep = RW._keep_rewrite

    def boom_keep(c, st, key, val):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(RW, "_keep_rewrite", boom_keep)
    _restart()
    get(api, "inbox", token="ben-test")
    assert C.idle(10) and RW.idle(10)
    assert RW.CACHE._flights == {}
    with store.read() as c:
        assert c.execute("SELECT 1 FROM inbox_rewrites WHERE person_id=?", (BEN,)).fetchall() == []
    monkeypatch.setattr(RW, "_keep_rewrite", real_keep)
    after_err = {it["title"]: it for it in get(api, "inbox", token="ben-test")["items"]}
    assert "rewrite" not in after_err["Durable alpha"]
    assert C.idle(10) and RW.idle(10)


def test_rewrite_job_skips_provider_when_persisted_row_lands_after_read_miss(api, env, monkeypatch):
    _connect_gateway(api, monkeypatch)
    put(api, "inbox/rules", {"rules": "Hide spam.", "rewrite": {"enabled": True}}, token="ben-test")

    t1 = members_thread(api, members=(ANA, BEN), title="Race ask")
    say(api, t1, "@ben should we pick plan A or plan B?", actor=ANA)
    env.clarity_map["Race ask"] = ("buried", 0.9)

    writer_calls: list[str] = []

    def fake_writer(st, c, auth, who, pool, model, **kw):
        def write(system, user):
            writer_calls.append(json.loads(user)["title"])
            return J.Written({"ask": "Pick plan A or plan B?"}, {})

        setattr(write, "model", model)
        return write

    captured: list = []
    monkeypatch.setattr(RW, "writer_for_choice", fake_writer)
    monkeypatch.setattr(RW, "_submit", lambda person, key, job: (captured.append(job), True)[1])

    # First flight is scheduled by the clarity verdict, then commits and clears its flight marker.
    get(api, "inbox", token="ben-test")
    assert C.idle(10)
    assert len(captured) == 1
    captured[0]()
    assert len(writer_calls) == 1
    assert RW.CACHE._flights == {}

    # Simulate a page read whose snapshot missed the just-committed row and starts a second flight.
    real_load = RW._load_rewrites
    monkeypatch.setattr(RW, "_load_rewrites", lambda *a, **kw: {})
    missed = {it["title"]: it for it in get(api, "inbox", token="ben-test")["items"]}
    monkeypatch.setattr(RW, "_load_rewrites", real_load)
    assert "rewrite" not in missed["Race ask"]
    assert len(captured) == 2
    assert len(RW.CACHE._flights) == 1

    reserve_calls = 0
    real_reserve = judge.reserve_call

    def spy_reserve(*a, **kw):
        nonlocal reserve_calls
        reserve_calls += 1
        return real_reserve(*a, **kw)

    monkeypatch.setattr(judge, "reserve_call", spy_reserve)
    captured[1]()
    assert len(writer_calls) == 1
    assert reserve_calls == 0
    assert RW.CACHE._flights == {}
    assert RW.CACHE._failed == {}

    after = {it["title"]: it for it in get(api, "inbox", token="ben-test")["items"]}
    assert after["Race ask"]["rewrite"] == {"ask": "Pick plan A or plan B?"}


def test_jev_clarity_full_text_replies_focus_and_opt_out_boundaries(api, env, monkeypatch):
    """Integration proof: opted-in Jev clarity calls receive full viewer-readable focus text + visible later replies
    with clear boundaries (with or without Inbox rules), while public previews, opted-out viewers, mail, structured
    approvals, fold/daily-tidy inputs, persistence, and audit logs stay unchanged and leak-free."""
    from backend import inbox as I
    from backend import threads

    _connect_gateway(api, monkeypatch)
    monkeypatch.setattr(RW, "writer_for_choice", lambda *a, **k: None)

    store = api.app.state.store

    # 1. Long multiline thread (>240 chars) with question buried at end + deleted, restricted, and visible replies.
    first_line = "Q3 rollout update for regional clusters."
    long_body = (
        f"{first_line}\n\n"
        + ("Cluster telemetry, cache hit ratios, and staging latency notes across regions. " * 4)
        + "\n@ana @ben can you approve enabling flag-beta at 50% on Thursday?"
    )
    tid = members_thread(api, members=(ANA, BEN, CARA), title="Regional rollout")
    say(api, tid, long_body, actor=CARA)
    deleted_reply = say(api, tid, "Deleted side note should never appear.", actor=CARA)
    restricted_reply = say(api, tid, "Restricted private note for Ana only.", actor=ANA)
    visible_reply = "Also I booked the Friday sync, unrelated to the flag question."
    say(api, tid, visible_reply, actor=CARA)
    with store.transaction() as c:
        priv_task = H.task_create(c, ANA, "Private", "Ana only", ANA, private=True, lint=False)
        c.execute("UPDATE messages SET deleted_at=? WHERE id=?", (H.now(), deleted_reply["id"]))
        c.execute(
            "UPDATE messages SET restricted=1, refs=? WHERE id=?",
            (json.dumps({"task": priv_task["id"]}), restricted_reply["id"]),
        )

    # 2. Subthread @mention focus message + visible subthread follow-up reply.
    sub_root = members_thread(api, members=(ANA, BEN, CARA), title="Subthread signoff")
    anchor = say(api, sub_root, "Root discussion thread for Q3 vendor checklist.", actor=ANA)
    with store.transaction() as c:
        sub_id = threads.sub_thread(c, ANA, anchor["id"])["id"]
    sub_body = (
        "Vendor legal sent back the revised redlines.\n\n"
        + ("Background on liability clauses and procurement timeline. " * 4)
        + "\n@ben should we accept the 12-month renewal cap?"
    )
    say(api, sub_id, sub_body, actor=ANA)
    sub_reply = "Update: Ben already confirmed in standup that we accept the 12-month cap."
    say(api, sub_id, sub_reply, actor=CARA)

    # 3. Unbound free-text task ask (>240 chars) vs bound structured approval (ok_grants + shows).
    long_task_ask = (
        "Context on the quarterly pricing migration and legacy accounts. " * 4
        + "Should we keep the legacy discount through Q4?"
    )
    bound_ask_line = "Approve sending renewal notice. " * 10 + "Confirm exact recipient list?"
    with store.transaction() as c:
        free_task = H.task_create(c, ANA, "Pricing migration", "Task notes.", ANA, lint=False)
        free_ver = H.task(c, free_task["id"])["version"]
        H.task_ask(c, ANA, free_task["id"], BEN, long_task_ask, kind="ok", seen_version=free_ver)

        bound_task = H.task_create(c, ANA, "Send renewal notice", "Email body.", ANA, lint=False)
        task_asks.ask_ok(
            c,
            ANA,
            BEN,
            bound_ask_line,
            shows=["email:send-9"],
            subject="email_send:send-9",
            content={"subject": "Renewal"},
            task_id=bound_task["id"],
        )

    # A. Opted-in Ben with EMPTY rules: receives full text + visible replies on Decide clarity call.
    put(api, "inbox/rules", {"rewrite": {"enabled": True}}, token="ben-test")
    empty_res = get(api, "inbox", token="ben-test")
    assert C.idle(10)
    assert empty_res["ranked_by"] == "default"
    by_title = {it["title"]: it for it in empty_res["items"]}
    # Public API previews remain unchanged and never leak private _clarity_* keys.
    assert by_title["Regional rollout"]["line"] == first_line
    assert len(by_title["Pricing migration"]["line"]) <= I.LINE_MAX
    assert all(not k.startswith("_") for it in empty_res["items"] for k in it)

    empty_items = {one["title"]: one for batch in env.calls for one in batch}
    rollout = empty_items["Regional rollout"]
    assert first_line in rollout["text"]
    assert "enabling flag-beta at 50% on Thursday?" in rollout["text"]
    assert rollout["replies"] == [{"from": "other", "text": visible_reply}]
    serialized_rollout = json.dumps(rollout)
    assert "Deleted side note" not in serialized_rollout
    assert "Restricted private note" not in serialized_rollout
    assert CARA not in serialized_rollout

    sub_item = empty_items["Subthread signoff"]
    assert "accept the 12-month renewal cap?" in sub_item["text"]
    assert sub_item["replies"] == [{"from": "other", "text": sub_reply}]

    task_item = empty_items["Pricing migration"]
    assert "Should we keep the legacy discount through Q4?" in task_item["text"]
    assert len(task_item["text"]) > I.LINE_MAX
    # Bound structured approval is never sent on empty-rules clarity pass.
    assert "Send renewal notice" not in empty_items

    # B. Opted-in Ben WITH Inbox rules: same full text + replies, while structured approval stays clipped preview-only.
    env.calls.clear()
    env.wire_calls.clear()
    put(api, "inbox/rules", {"rules": "Hide promos."}, token="ben-test")
    get(api, "inbox", token="ben-test")
    assert C.idle(10)
    assert all(lbl == C.CLARITY_LABEL for lbl, _ in env.wire_calls)
    ruled_items = {one["title"]: one for batch in env.calls for one in batch}
    assert "enabling flag-beta at 50% on Thursday?" in ruled_items["Regional rollout"]["text"]
    assert ruled_items["Regional rollout"]["replies"] == [{"from": "other", "text": visible_reply}]
    assert "Should we keep the legacy discount through Q4?" in ruled_items["Pricing migration"]["text"]
    assert len(ruled_items["Send renewal notice"]["text"]) <= I.LINE_MAX
    assert "Confirm exact recipient list?" not in ruled_items["Send renewal notice"]["text"]

    # No raw bodies persisted in inbox_answers or judge.call audit events.
    with store.read() as c:
        ans_rows = c.execute("SELECT * FROM inbox_answers WHERE person_id=?", (BEN,)).fetchall()
        assert ans_rows
        for row in ans_rows:
            blob = json.dumps(dict(row))
            assert "enabling flag-beta at 50%" not in blob
            assert visible_reply not in blob
        call_rows = c.execute("SELECT detail FROM events WHERE action='judge.call'").fetchall()
        assert call_rows
        for (detail,) in call_rows:
            assert "enabling flag-beta at 50%" not in str(detail)
            assert visible_reply not in str(detail)

    # C. Opted-out Ana on the exact same thread: preview-only @3 matching her public preview, no full body or replies.
    env.calls.clear()
    env.wire_calls.clear()
    put(api, "inbox/rules", {"rules": "Hide promos."}, token="ana-test")
    ana_res = get(api, "inbox", token="ana-test")
    assert C.idle(10)
    assert all(lbl == C.LABEL for lbl, _ in env.wire_calls)
    ana_card = next(it for it in ana_res["items"] if it["title"] == "Regional rollout")
    ana_items = {one["title"]: one for batch in env.calls for one in batch}
    assert ana_card["line"] and ana_items["Regional rollout"]["text"] == ana_card["line"]
    assert "enabling flag-beta at 50%" not in ana_items["Regional rollout"]["text"]
    assert "replies" not in ana_items["Regional rollout"]

    # D. Default score_input (used by fold / daily tidy) and mail lane stay preview-only / metadata-only.
    mail_cd = {
        "lane": "mail",
        "kind": "mail",
        "sender": "Ana Example <ana@acme.example>",
        "subject": "Invoice",
        "title": "Invoice",
        "_labels": ["INBOX"],
        "_clarity_text": "Should never leak mail body",
        "_clarity_replies": [("other", "Should never leak mail reply")],
    }
    mail_in = I.score_input(mail_cd, {"ana@acme.example"}, include_clarity=True)
    assert "text" not in mail_in and "replies" not in mail_in and "Should never leak" not in json.dumps(mail_in)
    thread_cd = {
        "lane": "threads",
        "kind": "thread",
        "audience": "members",
        "title": "Regional rollout",
        "line": first_line,
        "_clarity_text": long_body,
        "_clarity_replies": [("other", visible_reply)],
    }
    default_in = I.score_input(thread_cd, set())
    assert default_in["text"] == first_line and "replies" not in default_in


def test_jev_clarity_secret_guard_blocks_wider_context_before_decide(api, env, monkeypatch):
    """Secrets in the body past line 1, in a follow-up reply, on line 1 (including a partial token clipped at
    LINE_MAX), or straddling an oversize head/tail cut are never sent to Decide when opt-in clarity widening is on."""
    from backend import inbox as I

    assert RW.contains_secret(SYNTHETIC_ANTHROPIC_KEY)
    _connect_gateway(api, monkeypatch)
    monkeypatch.setattr(RW, "writer_for_choice", lambda *a, **k: None)
    put(api, "inbox/rules", {"rules": "Hide spam.", "rewrite": {"enabled": True}}, token="ben-test")

    t_body = members_thread(api, members=(ANA, BEN), title="Body secret")
    say(
        api,
        t_body,
        f"Staging config check.\n\nPlease verify token {SYNTHETIC_ANTHROPIC_KEY} before deploy.\n@ben ok?",
        actor=ANA,
    )
    t_reply = members_thread(api, members=(ANA, BEN, CARA), title="Reply secret")
    say(api, t_reply, "Staging rollout notes.\n\n@ben can we enable feature X?", actor=ANA)
    say(api, t_reply, f"Use {SYNTHETIC_ANTHROPIC_KEY} to test it.", actor=CARA)
    t_line1 = members_thread(api, members=(ANA, BEN), title="Line1 secret")
    say(api, t_line1, f"@ben check {SYNTHETIC_ANTHROPIC_KEY} in staging", actor=ANA)
    # Token starts at char 224 so the 240-char preview clips it mid-token; fallback must still blank text.
    t_partial = members_thread(api, members=(ANA, BEN), title="Partial preview secret")
    say(api, t_partial, ("context " * 28) + SYNTHETIC_ANTHROPIC_KEY + " @ben verify?", actor=ANA)

    get(api, "inbox", token="ben-test")
    assert C.idle(10)

    sent = {one["title"]: one for batch in env.calls for one in batch}
    for title in ("Body secret", "Reply secret", "Line1 secret", "Partial preview secret"):
        blob = json.dumps(sent[title])
        assert SYNTHETIC_ANTHROPIC_KEY not in blob and "sk-ant" not in blob
        assert "replies" not in sent[title]
    assert sent["Body secret"]["text"] == "Staging config check."
    assert sent["Reply secret"]["text"] == "Staging rollout notes."
    assert sent["Line1 secret"]["text"] == ""
    assert sent["Partial preview secret"]["text"] == ""

    # Realistically delimited token straddling the oversize head cut (including after a long word) is blocked.
    monkeypatch.setattr(J, "MAX_STATE_CHARS", 2_000)
    monkeypatch.setattr(J, "MAX_CALL_CHARS", 12_000)
    for prefix in (
        "Safe preview line.\n" + ("context " * 43),
        "Safe preview line.\n" + ("a" * 335) + " ",
    ):
        straddle_cd = {
            "lane": "threads",
            "kind": "thread",
            "audience": "members",
            "title": "Straddle secret",
            "line": "Safe preview line.",
            "_clarity_text": f"{prefix}{SYNTHETIC_ANTHROPIC_KEY} " + ("filler " * 400) + "\n@ben approve?",
        }
        straddle_in = I.score_input(straddle_cd, set(), include_clarity=True)
        assert straddle_in["text"] == "Safe preview line."
        assert SYNTHETIC_ANTHROPIC_KEY not in json.dumps(straddle_in) and "sk-ant" not in json.dumps(straddle_in)


def test_jev_clarity_fresh_grading_cache_consistency_oversize_fallback_and_batching(api, env, monkeypatch):
    """Guards: (1) opt-in upgrade on long items avoids cold-start flicker on quick, full, and count; (2) content edit
    past line 1 or new reply with unchanged preview triggers fresh Decide grading and keeps count consistent;
    (3) exceptional oversize text uses bounded head+tail fallback within clients/judge.py limits while preserving
    short replies and decide_groups batching."""
    from backend import inbox as I

    _connect_gateway(api, monkeypatch)
    monkeypatch.setattr(RW, "writer_for_choice", lambda *a, **k: None)

    store = api.app.state.store

    # 1. Opt-in upgrade without cold-start flash on a long (>240 chars) unbound task ask across quick, full, and count.
    long_promo_ask = "Weekly promotional digest summary for external partners. " * 6 + "Archive this?"
    with store.transaction() as c:
        promo_task = H.task_create(c, CARA, "Weekly promo digest", "Digest.", CARA, lint=False)
        promo_ver = H.task(c, promo_task["id"])["version"]
        H.task_ask(c, CARA, promo_task["id"], BEN, long_promo_ask, kind="ok", seen_version=promo_ver)

    first_line = "Release train notes for Thursday."
    tid = members_thread(api, members=(ANA, BEN, CARA), title="Release train")
    focus_msg = say(
        api,
        tid,
        f"{first_line}\n\n" + ("Background metrics and rollout checks. " * 6) + "\n@ben approve Thursday cut?",
        actor=ANA,
    )

    env.hidden = {"Weekly promo digest"}
    put(api, "inbox/rules", {"rules": "Hide promos."}, token="ben-test")
    get(api, "inbox", token="ben-test")
    assert C.idle(10)
    assert get(api, "inbox/count", token="ben-test")["hidden"] == 1

    # Simulate restart + opt-in with gated Decide: quick, full, and count keep promo hidden via @3 fallback.
    C.CACHE.clear()
    env.calls.clear()
    env.wire_calls.clear()
    put(api, "inbox/rules", {"rewrite": {"enabled": True}}, token="ben-test")

    quick_before = get(api, "inbox?quick=true", token="ben-test")
    assert quick_before["counts"]["hidden"] == 1
    assert env.wire_calls == []

    env.gate = threading.Event()
    upgrading = get(api, "inbox", token="ben-test")
    assert upgrading["counts"]["hidden"] == 1
    assert [it["title"] for it in upgrading["items"]] == ["Release train"]
    assert get(api, "inbox/count", token="ben-test")["hidden"] == 1

    env.gate.set()
    assert C.idle(10)
    env.gate = None
    assert any(
        one["title"] == "Weekly promo digest" and "Archive this?" in one["text"] for batch in env.calls for one in batch
    )
    assert get(api, "inbox/count", token="ben-test")["hidden"] == 1

    # 2. Content edit past line 1 (identical preview line) triggers fresh Decide grading.
    env.calls.clear()
    edited_body = f"{first_line}\n\n" + ("Background metrics and rollout checks. " * 6) + "\n@ben approve Friday cut?"
    with store.transaction() as c:
        c.execute("UPDATE messages SET body=? WHERE id=?", (edited_body, focus_msg["id"]))
    after_edit = get(api, "inbox", token="ben-test")
    assert C.idle(10)
    card_after_edit = next(it for it in after_edit["items"] if it["title"] == "Release train")
    assert card_after_edit["line"] == first_line
    edit_items = [one for batch in env.calls for one in batch if one["title"] == "Release train"]
    assert len(edit_items) == 1 and "approve Friday cut?" in edit_items[0]["text"]

    # 3. Follow-up reply (preview still stays on older @mention) invalidates count + triggers fresh Decide grading.
    env.calls.clear()
    say(api, tid, "Ben already approved the Friday cut in standup, we are set.", actor=CARA)
    cnt = get(api, "inbox/count", token="ben-test")
    assert cnt["main"] >= 1
    assert C.CACHE.get(C.CACHE._wanted[(BEN, f"thread:{tid}")]) is None
    after_reply = get(api, "inbox", token="ben-test")
    assert C.idle(10)
    card_after_reply = next(it for it in after_reply["items"] if it["title"] == "Release train")
    assert card_after_reply["line"] == first_line
    reply_items = [one for batch in env.calls for one in batch if one["title"] == "Release train"]
    assert len(reply_items) == 1
    assert reply_items[0]["replies"] == [
        {"from": "other", "text": "Ben already approved the Friday cut in standup, we are set."}
    ]

    # 4. Exceptional oversize message uses bounded head+tail fallback within clients/judge.py limits & keeps batching.
    qset = J.load_set(C.QUESTION_SET)
    opt_questions, opt_label = C.questions_for(qset, True)
    huge_body = (
        "START_MARKER: Q4 launch memo.\n"
        + ("Detailed background telemetry line.\n" * 4_500)
        + "\nTAIL_QUESTION: @ben can we cut the release branch today?"
    )
    assert len(huge_body) > J.MAX_STATE_CHARS
    huge_cd = {
        "lane": "threads",
        "kind": "thread",
        "audience": "members",
        "title": "Huge RFC",
        "line": "START_MARKER: Q4 launch memo.",
        "_clarity_text": huge_body,
        "_clarity_replies": [("other", "Following up: still waiting on your signoff.")],
    }
    huge_in = I.score_input(huge_cd, set(), include_clarity=True, rules_chars=len(json.dumps("Hide promos.")))
    assert J.chars(huge_in) <= I.CLARITY_ITEM_JSON_MAX
    assert "START_MARKER:" in huge_in["text"]
    assert "TAIL_QUESTION: @ben can we cut the release branch today?" in huge_in["text"]
    assert RW.EXCERPT_SEP in huge_in["text"]
    assert huge_in["replies"] == [{"from": "other", "text": "Following up: still waiting on your signoff."}]
    huge_state = {"rules": "Hide promos.", "item": huge_in}
    J.validate(huge_state, opt_questions, opt_label)
    assert J.fits(huge_state, opt_questions)

    # Up to DG.MOST (10) capped oversize items with short rules still pack into one grouped Decide call.
    ten_huge_pairs = [
        (
            {
                "rules": "Hide promos.",
                "item": I.score_input(
                    {**huge_cd, "title": f"Huge RFC {i}"},
                    set(),
                    include_clarity=True,
                    rules_chars=len(json.dumps("Hide promos.")),
                ),
            },
            opt_questions,
        )
        for i in range(DG.MOST)
    ]
    ten_packs = DG.packs(ten_huge_pairs, DG.MOST)
    assert len(ten_packs) == 1
    g_state, g_qs, _ = DG.grouped([ten_huge_pairs[p] for p in ten_packs[0]])
    J.validate(g_state, g_qs, opt_label)


def test_want_and_rank_cached_preserve_clarity_fallback_without_stale_preview():
    """Count rebuilds via `want(..., include_clarity=True)` preserve `@3` fallback across a version bump when preview
    is unchanged, and never reuse a stale `@3` verdict once the preview changes."""
    C.CACHE.clear()
    try:
        rules = "Hide promos."
        ref = "thread:t1"
        preview_v1 = {"lane": "threads", "title": "Promo", "text": "Promo line"}
        v_old = C.Verdict(priority=0.0, needs_me=0.1, hide=0.95)
        k_v3 = C.key_of(BEN, rules, ref, preview_v1, include_clarity=False)
        C.CACHE.lookup(k_v3, ask=True, item_version="1")
        assert C.CACHE.land(k_v3, v_old)

        # Version bumps to "2" under opt-in clarity with identical preview: count still applies cached @3 verdict.
        clarity_v2 = {**preview_v1, "text": "Promo line\n\nFull details"}
        w2 = C.Wanted(ref, False, clarity_v2, item_version="2", fallback_state=preview_v1)
        C.want(BEN, rules, [w2], include_clarity=True)
        assert C.rank_cached(BEN, rules, {ref: "2"}, object()).verdicts.get(ref) == v_old

        # Preview changes at version "3": stale @3 verdict is never reused.
        preview_v3 = {**preview_v1, "text": "Updated preview"}
        clarity_v3 = {**preview_v3, "text": "Updated preview\n\nFull details"}
        w3 = C.Wanted(ref, False, clarity_v3, item_version="3", fallback_state=preview_v3)
        C.want(BEN, rules, [w3], include_clarity=True)
        assert ref not in C.rank_cached(BEN, rules, {ref: "3"}, object()).verdicts
    finally:
        C.CACHE.clear()
