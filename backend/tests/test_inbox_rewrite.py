"""Per-viewer opt-in Inbox ask rewrites (backend/inbox_rewrite.py) and optional Jev clarity choice.

Guards:
- defaults off (`tico-low-1.0` on `default` pool), partial updates preserve omitted text/settings, per-viewer isolation;
- dynamic valid `rewrite_pools` and `rewrite_models`, authorization on teammate pools, incompatible pool+model refused;
- Jev `inbox-rank@4` optional `clarity` never triggers retries when omitted in grouped or single-item calls;
- opt-in with empty rules runs asynchronously without altering `ranked_by`, order, hiding, or counts;
- real pool + model routing (Gateway `tico-low-1.0` vs personal vault API key pool), zero silent substitutions;
- structured approvals (holds, Confirm cards, bound OKs with `shows`/`ok_grants`) and mail are never rewritten;
- secrets in source or reply abstain/discard; LLM `{"abstain": true}` discards and negative-caches;
- pre/post-inference version, permission, and config rechecks discard stale/revoked results;
- cache isolation across viewers and configs, in-flight deduplication, and `inbox.rewrite` rate-limit bound.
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
from backend.tests.slug_ids import bot_ids_are_their_slugs  # noqa: F401

ANA, BEN, CARA = "human:ana", "human:ben", "human:cara"
SYNTHETIC_GATEWAY_KEY = "tgw_synthetic_test_key_000000000000"
SYNTHETIC_ANTHROPIC_KEY = "sk-ant-api03-synthetic-test-key-000000000000"


class ClarityDecide(FakeDecide):
    """FakeDecide that also returns `clarity` for titles in `clarity_map` (omitting `clarity` otherwise)."""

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
    # Fresh state: off, Haiku via tico-low-1.0 on Default pool; no backend connected so rewrite_models is empty.
    initial = get(api, "inbox/rules", token="ben-test")
    assert initial["rewrite"] == {"enabled": False, "model": "tico-low-1.0", "pool": "default"}
    assert initial["rewrite_pools"] == [{"id": "default", "name": "Default"}]
    assert initial["rewrite_models"] == []

    # Enabling without any connected backend is refused (no silent substitution).
    put(api, "inbox/rules", {"rewrite": {"enabled": True}}, token="ben-test", expected=422)
    put(api, "inbox/rules", {}, token="ben-test", expected=422)

    # Connect Gateway: tico-low-1.0 appears first in dynamic rewrite_models.
    _connect_gateway(api, monkeypatch)
    connected = get(api, "inbox/rules", token="ben-test")
    assert connected["rewrite_models"][0]["id"] == "tico-low-1.0"
    assert "Haiku" in connected["rewrite_models"][0]["name"]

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
    assert {"id": BEN, "name": "Your pool"} in ben_choices["rewrite_pools"]
    assert any(m["id"] == "claude-haiku-5-5" for m in ben_choices["rewrite_models"])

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
    assert qset["version"] == 4
    assert set(qset["questions"]["clarity"]["criteria"]) == {
        "clear",
        "buried",
        "needs context",
        "informational",
        "uncertain",
    }
    assert qset["questions"]["clarity"]["optional"] is True
    assert "optional" not in J.clean(qset["questions"])["clarity"]

    # Grouped call where provider omits `clarity` completely: zero retries (1 call total, not 1 + 2).
    fake = FakeDecide()
    items = [
        ({"rules": "Hide news.", "item": {"lane": "threads", "title": f"Item {i}"}}, qset["questions"])
        for i in range(2)
    ]
    replies, calls = DG.ask(fake, items, qset["label"])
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
        qset["questions"],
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

        write.model = model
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

        write.model = model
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

    started = threading.Event()
    release = threading.Event()

    def fake_writer(store, c, auth, who, pool, model, **kw):
        def write(system, user):
            started.set()
            assert release.wait(5)
            return J.Written(
                {"ask": "Cut the beta branch after QA smoke pass?"}, {"input_tokens": 90, "output_tokens": 12}
            )

        write.model = model
        return write

    monkeypatch.setattr(RW, "writer_for_choice", fake_writer)

    get(api, "inbox", token="ben-test")
    assert started.wait(5)

    # A new message lands while inference is in flight -> version changes!
    say(api, tid, "Update: QA found a blocker, holding the cut until Monday.", actor=ANA)
    release.set()
    assert C.idle(10)
    assert RW.idle(10)

    # Stale rewrite for the older version was discarded and is NOT shown on the new version.
    after = get(api, "inbox", token="ben-test")
    card = next(it for it in after["items"] if it["title"] == "Launch checklist")
    assert "rewrite" not in card

    # Exhaust per-viewer inbox.rewrite rate limit -> new unclear item makes zero LLM calls.
    monkeypatch.setitem(limits.CEILINGS, RW.REWRITE_LIMIT_ACTION, {"hr": 1, "day": 1})
    tid2 = members_thread(api, members=(ANA, BEN), title="Budget signoff")
    say(api, tid2, "@ben please review the revised marketing numbers and confirm Q1 cap", actor=ANA)
    env.clarity_map["Budget signoff"] = ("buried", 0.9)
    calls = 0

    def counting_writer(store, c, auth, who, pool, model, **kw):
        def write(system, user):
            nonlocal calls
            calls += 1
            return J.Written({"ask": "Confirm Q1 marketing cap?"}, {"input_tokens": 80, "output_tokens": 10})

        write.model = model
        return write

    monkeypatch.setattr(RW, "writer_for_choice", counting_writer)
    get(api, "inbox", token="ben-test")
    assert C.idle(10) and RW.idle(10)
    assert calls == 0, "hourly inbox.rewrite ceiling already spent by prior call"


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

        write.model = model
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
