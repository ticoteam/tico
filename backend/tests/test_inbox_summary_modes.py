"""Inbox Rules summary settings (`rewrite.enabled`): On (summarizes every eligible main-list item) or Off.

Guards:
- `rewrite_unset` says a person never chose a setting: a rules save keeps it so, a first explicit Off ends it, and a
  setup still open in another tab cannot save over that Off;
- summaries need no Decide provider, only a model and pool the person may use;
- clear and informational items are summarized, with and without rules; hidden items never are;
- a quick read attaches kept summaries and starts none;
- a page of more than MAX_ITEMS_PER_READ items is summarized whole over the next reads, each item once.
Fictional people only: ana, ben. Synthetic keys only.
"""

import json

import pytest

from clients import judge as J

from backend import hubdb as H
from backend import inbox_cache as C
from backend import inbox_rewrite as RW
from backend import judge
from backend.tests.helpers.api import get, post, put
from backend.tests.helpers.inbox_cache import FakeDecide
from backend.tests.helpers.thread_seed import members_thread, say
from backend.tests.slug_ids import bot_ids_are_their_slugs  # noqa: F401 - autouse pytest fixture

ANA, BEN = "human:ana", "human:ben"
OFF = {"enabled": False, "model": "tico-low-1.0", "pool": "default"}
ON = {**OFF, "enabled": True}


class LabelledDecide(FakeDecide):
    """FakeDecide that keeps each call's label."""

    def __init__(self):
        super().__init__()
        self.labels: list[str | None] = []

    def __call__(self, state, questions, label=None):
        self.labels.append(label)
        return super().__call__(state, questions, label)


@pytest.fixture
def written(monkeypatch):
    """The title of each item sent to the model, which answers with a plain statement."""
    C.CACHE.clear()
    RW.CACHE.clear()
    titles: list[str] = []

    def writer(store, c, auth, who, pool, model, **kw):
        def write(system, user):
            title = json.loads(user)["title"]
            titles.append(title)
            return J.Written({"ask": f"Summary of {title}."}, {"input_tokens": 50, "output_tokens": 10})

        setattr(write, "model", model)
        return write

    monkeypatch.setattr(RW, "writer_for_choice", writer)
    yield titles
    assert C.idle(10) and RW.idle(10)
    C.CACHE.clear()
    RW.CACHE.clear()


@pytest.fixture
def decide(written, monkeypatch):
    fake = LabelledDecide()
    monkeypatch.setattr(judge, "primary_engine", lambda settings, store=None, vault=None: fake)
    return fake


def _gateway(api, monkeypatch):
    settings = api.app.state.store.settings
    monkeypatch.setattr(settings, "gateway_key", "tgw_synthetic_test_key_000000000000")
    monkeypatch.setattr(settings, "gateway_url", "https://gateway.acme.example/v1/gateway/decisions")


def _save(api, body, expected=200):
    return put(api, "inbox/rules", body, token="ben-test", expected=expected)


def _thread(api, title, text):
    say(api, members_thread(api, members=(ANA, BEN), title=title), text, actor=ANA)


def _task_ask(api, title, question):
    with api.app.state.store.transaction() as c:
        task = H.task_create(c, ANA, title, "Rollout notes.", ANA, lint=False)
        H.task_ask(c, ANA, task["id"], BEN, question, kind="ok", seen_version=H.task(c, task["id"])["version"])


def _read(api, query=""):
    """One read of Ben's Inbox, after which every summary it started has landed: {title: summary or None}."""
    found = get(api, "inbox" + query, token="ben-test")
    assert C.idle(10) and RW.idle(10)
    return {it["title"]: (it.get("rewrite") or {}).get("ask") for it in found["items"]}


def _stored(api):
    with api.app.state.store.read() as c:
        row = c.execute("SELECT value FROM preferences WHERE actor=? AND key='inbox.rules'", (BEN,)).fetchone()
    return json.loads(row[0])


def test_rewrite_unset_until_a_first_explicit_choice_even_off(api):
    fresh = get(api, "inbox/rules", token="ben-test")
    assert (fresh["rewrite"], fresh["rewrite_unset"]) == (OFF, True)

    # Neither a rules save nor a patch that names nothing is a choice, and neither stores the default as one.
    for body in ({"rules": "Hide ads."}, {"rules": "Hide newsletters.", "rewrite": {}}):
        saved = _save(api, body)
        assert (saved["changed"], saved["rewrite"], saved["rewrite_unset"]) == (True, OFF, True)
        assert "rewrite" not in _stored(api)
    assert get(api, "inbox/rules", token="ben-test")["rewrite_unset"] is True

    # Off equals the default, yet the first explicit save of it is kept and ends the setup, for this person alone.
    chosen = _save(api, {"rewrite": OFF, "expected_rewrite": OFF})
    assert (chosen["changed"], chosen["rewrite"]) == (True, OFF)
    assert "rewrite_unset" not in chosen
    assert _stored(api) == {"text": "Hide newsletters.", "previous": "Hide ads.", "rewrite": OFF}
    assert _save(api, {"rewrite": OFF})["changed"] is False
    assert "rewrite_unset" not in _save(api, {"rules": "Hide ads."})
    again = get(api, "inbox/rules", token="ben-test")
    assert again["rewrite"] == OFF and "rewrite_unset" not in again
    assert get(api, "inbox/rules", token="ana-test")["rewrite_unset"] is True


def test_first_setup_cannot_overwrite_an_off_chosen_in_another_tab(api, monkeypatch):
    _gateway(api, monkeypatch)
    setup = {"rewrite": ON, "expected_rewrite": OFF, "expected_rewrite_unset": True}
    # A rules save elsewhere is not a choice, so a setup opened before it still saves.
    _save(api, {"rules": "Hide ads.", "expected_rewrite_unset": True})
    _save(api, {"rewrite": OFF, "expected_rewrite": OFF, "expected_rewrite_unset": True})

    # The config still equals the one the other tab read; only the unset marker tells that Off was chosen since.
    for stale in (setup, {"rewrite": ON, "expected_rewrite_unset": True}):
        assert _save(api, {**stale, "rules": "Hide receipts."}, expected=409)["error"]["code"] == "revision"
    kept = get(api, "inbox/rules", token="ben-test")
    assert (kept["rules"], kept["rewrite"]) == ("Hide ads.", OFF) and "rewrite_unset" not in kept

    # Reopened, the tab saves; legacy `summarize_all` field is accepted as a no-op in both rewrite and expected_rewrite.
    assert _save(api, {**setup, "expected_rewrite_unset": False})["rewrite"] == ON
    assert (
        _save(api, {"rewrite": {**OFF, "summarize_all": False}, "expected_rewrite": {**ON, "summarize_all": True}})[
            "rewrite"
        ]
        == OFF
    )


def test_off_saved_before_or_with_legacy_summarize_all_is_not_unset(api):
    for rewrite in (OFF, {**OFF, "summarize_all": True}):
        with api.app.state.store.transaction() as c:
            c.execute(
                "INSERT OR REPLACE INTO preferences VALUES(?,?,?,?)",
                (BEN, "inbox.rules", json.dumps({"text": "", "previous": None, "rewrite": rewrite}), H.now()),
            )
        shown = get(api, "inbox/rules", token="ben-test")
        assert shown["rewrite"] == OFF and "rewrite_unset" not in shown


def test_summaries_work_without_decide_on_an_allowed_pool_only(api, written):
    post(
        api,
        "model-subscriptions",
        {"name": "Personal API", "kind": "anthropic_key", "secret": "sk-ant-api03-synthetic-test-key-000000000000"},
        token="ben-test",
    )
    own = {"enabled": True, "model": "claude-haiku-5-5", "pool": BEN}
    _save(api, {"rewrite": ON}, expected=422)
    put(api, "inbox/rules", {"rewrite": own}, token="cara-test", expected=403)
    assert _save(api, {"rewrite": own})["rewrite"] == own

    _thread(api, "Lease renewal", "@ben can you approve the $200 lease renewal?")
    _read(api)
    assert _read(api) == {"Lease renewal": "Summary of Lease renewal."}

    # Rules that no Decide can apply hide nothing and stop no summary.
    _save(api, {"rules": "Hide newsletters."})
    _thread(api, "Office move", "@ben FYI the office move is done.")
    _read(api)
    assert _read(api)["Office move"] == "Summary of Office move."


def test_summaries_cover_clear_and_fyi_items_without_asking_decide(api, decide, written, monkeypatch):
    _gateway(api, monkeypatch)
    _save(api, {"rewrite": {"enabled": True}})
    _thread(api, "Domain renewal", "@ben approve the $200 domain renewal?")
    _thread(api, "Deploy done", "@ben FYI the staging deploy finished without errors.")
    _task_ask(api, "Release plan", "Should we hold phase two until Monday?")

    # A quick read starts nothing.
    assert _read(api, "?quick=true") == {"Release plan": None}
    assert written == []

    titles = {"Domain renewal", "Deploy done", "Release plan"}
    assert _read(api) == dict.fromkeys(titles)
    assert _read(api) == {title: f"Summary of {title}." for title in titles}
    # The quick read then attaches the kept one; nothing is written twice and Decide is never asked.
    assert _read(api, "?quick=true") == {"Release plan": "Summary of Release plan."}
    assert sorted(written) == sorted(titles)
    assert decide.labels == []


def test_summaries_with_rules_keep_ranking_and_skip_hidden_items(api, decide, written, monkeypatch):
    _gateway(api, monkeypatch)
    decide.hidden = {"Weekly newsletter"}
    _save(api, {"rules": "Hide newsletters."})
    _task_ask(api, "Weekly newsletter", "Review weekly digest?")
    _thread(api, "Domain renewal", "@ben approve the $200 domain renewal?")
    _thread(api, "Deploy done", "@ben FYI the staging deploy finished without errors.")
    # The rules' answers are kept before summaries are on, so the first read already knows what is hidden.
    _read(api)
    shown = _read(api)
    assert set(shown) == {"Domain renewal", "Deploy done"}

    _save(api, {"rewrite": {"enabled": True}})
    _read(api)
    after = _read(api)
    assert list(after) == list(shown)
    assert after == {title: f"Summary of {title}." for title in shown}
    assert _read(api, "?section=hidden") == {"Weekly newsletter": None}
    assert sorted(written) == sorted(shown)
    assert decide.labels == [C.LABEL]


def test_summaries_reach_items_past_the_per_read_cap(api, decide, written, monkeypatch):
    _gateway(api, monkeypatch)
    _save(api, {"rewrite": {"enabled": True}})
    titles = [f"Update {i:02d}" for i in range(RW.MAX_ITEMS_PER_READ + 3)]
    for title in titles:
        _thread(api, title, f"@ben FYI {title.lower()} is done.")

    _read(api, "?limit=50")
    assert len(written) == RW.MAX_ITEMS_PER_READ
    _read(api, "?limit=50")
    assert _read(api, "?limit=50") == {title: f"Summary of {title}." for title in titles}
    assert sorted(written) == titles
