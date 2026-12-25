"""Usage (backend/usage.py, docs/usage.md): a run's tokens are stored with its model and priced from the
catalog's price table, the API groups them by bot, day or routine over a date range, and it shows a person
only the bots they run or own. Subscription runs are counted apart from API spend."""

import json
import sqlite3
from contextlib import closing
from datetime import date

import pytest

from backend import hubdb, providers
from backend.tests.helpers.api import as_member, headers, post, runner, setup_attempt  # noqa: F401
from backend.tests.helpers.usage import complete

DAY = "2026-09-20"


def price(model, uncached, cached, output):
    inp, hit, out = providers.PRICES[model]
    return round((uncached * inp + cached * hit + output * out) / 1e6, 6)


def turn(api, aid):
    with api.app.state.store.read() as c:
        return hubdb.turn(c, aid)


def test_a_finished_run_keeps_its_tokens_model_and_list_price_cost(api):
    r, _, attempt = setup_attempt(api)
    complete(
        api,
        r,
        attempt,
        {
            "input_tokens": 1000,
            "cached_tokens": 2000,
            "output_tokens": 500,
            "model": "gpt-6-sol",
            "runtime": "codex",
            "billing": "api",
        },
    )
    row = turn(api, attempt["id"])
    assert (row["input_tokens"], row["cached_tokens"], row["output_tokens"]) == (1000, 2000, 500)
    assert (row["model"], row["provider"], row["billing"]) == ("gpt-6-sol", "openai", "api")
    assert row["est_cost_usd"] == pytest.approx(price("gpt-6-sol", 1000, 2000, 500))  # 0.0074


def test_anthropic_cache_hits_follow_the_pricing_pages_multipliers():
    """Anthropic's page prices a cache hit at 0.025x input on Fable 5.2 and 5.1, 0.05x on Opus 5.5 and Sonnet 5.5."""
    for model, ratio in (
        ("claude-fable-5-2", 0.025),
        ("claude-fable-5-1", 0.025),
        ("claude-opus-5-6", 0.05),
        ("claude-opus-5-5", 0.05),
        ("claude-sonnet-5-6", 0.05),
        ("claude-sonnet-5-5", 0.05),
        ("claude-sonnet-5", 0.1),
        ("claude-haiku-4-5", 0.1),
    ):
        inp, hit, _ = providers.PRICES[model]
        assert hit == pytest.approx(inp * ratio), model


# --------------------------------------------------------------------------- the API
def seed(api):
    """Runs on 20 and 21 September: ops (Ana's, no department) and cpo (Ben's, product), one routine."""
    with api.app.state.store.transaction() as c:
        people = json.loads(c.execute("SELECT value FROM registry_metadata WHERE key='people'").fetchone()[0])
        c.execute(
            "UPDATE registry_metadata SET value=? WHERE key='people'",
            (json.dumps({**people, "teams": {"product": {"root": "cpo"}}}),),
        )
    t = post_task(api, "ops")
    with api.app.state.store.transaction() as c:
        c.execute("INSERT INTO schedules(id, bot, cron, title) VALUES('s1','ops','0 9 * * *','Morning digest')")
        c.execute(
            "INSERT INTO schedule_occurrences(schedule_id, occurrence, task_id, outcome) VALUES('s1','o1',?,'created')",
            (t,),
        )
        rows = [
            # id, bot, day, tokens (in, cached, out), model, est, billing, task
            ("t1", "ops", DAY, (1000, 4000, 500), "gpt-6-sol", 0.0078, "api", t),
            ("t2", "ops", DAY, (2000, 0, 100), "gpt-6-sol", 0.005, "api", None),
            ("t3", "ops", "2026-09-21", (500, 0, 50), "claude-opus-5", 0.0038, "subscription", None),
            ("t4", "cpo", "2026-09-21", (100, 0, 10), "mystery-model", None, "api", None),
            ("t5", "cpo", "2026-09-21", (1_000_000, 0, 100_000), "claude-opus-5", 7.5, "api", None),
            ("t6", "ops", "2026-08-01", (10, 0, 1), "gpt-6-sol", 0.01, "api", None),  # outside the range
        ]
        for tid, bot, day, (i, cache, o), model, est, billing, task in rows:
            c.execute(
                "INSERT INTO attempts(id, bot_id, created_at, settled_at, exit, task_id, input_tokens, cached_tokens, output_tokens, "
                "usage_model, est_cost_usd, billing) VALUES(?,?,?,?, 'completed', ?,?,?,?,?,?,?)",
                (
                    tid,
                    bot,
                    day + "T10:00:00.000000Z",
                    day + "T10:05:00.000000Z",
                    task,
                    i,
                    cache,
                    o,
                    model,
                    est,
                    billing,
                ),
            )
        c.execute(
            "INSERT INTO attempts(id, bot_id, created_at) VALUES('running','ops',?)", (DAY + "T11:00:00.000000Z",)
        )  # not finished


def post_task(api, owner):
    return post(api, "tasks", {"owner": owner, "title": "Digest", "body": "Do it."})["id"]


def usage(api, token="ana-test", expected=200, **params):
    r = api.get("/api/v2/usage", params={"from": DAY, "to": "2026-09-21", **params}, headers=headers(token))
    assert r.status_code == expected, r.text
    return r.json()


def test_usage_by_bot_is_sorted_by_spend_with_totals_and_subscription_kept_apart(api):
    seed(api)
    got = usage(api)
    assert got["prices_as_of"] == providers.PRICES_AS_OF and got["group"] == "bot"
    assert [r["bot"] for r in got["rows"]] == ["cpo", "ops"]
    cpo, ops = got["rows"]
    assert cpo["runs"] == 2 and cpo["est_cost_usd"] == 7.5 and cpo["subscription_equiv_usd"] == 0
    assert cpo["department"] == "product" and ops["department"] is None
    assert (ops["runs"], ops["input_tokens"], ops["cached_tokens"], ops["output_tokens"]) == (3, 3500, 4000, 650)
    assert ops["est_cost_usd"] == pytest.approx(0.0128) and ops["subscription_equiv_usd"] == pytest.approx(0.0038)
    assert got["totals"]["runs"] == 5 and got["totals"]["est_cost_usd"] == pytest.approx(7.5128)
    assert got["totals"]["subscription_equiv_usd"] == pytest.approx(0.0038)
    assert got["totals"]["unpriced_runs"] == 1  # the model with no price
    assert sum(r["share"] for r in got["rows"]) == pytest.approx(1, abs=1e-3) and cpo["share"] > 0.99


def test_a_bots_row_says_the_model_it_is_set_to_run_on_as_the_roster_does(api, monkeypatch):
    """The Usage page read the whole roster for this one word. It says no more than the roster does: nothing for a
    bot whose configuration the caller may not read, nor for an archived one."""
    seed(api)
    roster = {b["id"]: b for b in api.get("/api/employees", headers=headers("ana-test")).json()}

    def models():
        return {r["bot"]: r["model"] for r in usage(api)["rows"]}

    assert roster["ops"]["resolved_model_label"]
    assert models() == {b: roster[b]["resolved_model_label"] or None for b in ("cpo", "ops")}
    auth = type(api.app.state.auth)
    real = auth.bot_accesses

    def no_read(self, c, who, slugs=None):
        return {b: {**level, "read": level["read"] and b != "ops"} for b, level in real(self, c, who, slugs).items()}

    with monkeypatch.context() as m:
        m.setattr(auth, "bot_accesses", no_read)
        assert models() == {"cpo": roster["cpo"]["resolved_model_label"] or None, "ops": None}

    def nothing_resolves(company, config):
        raise providers.ProviderError("no_provider", "no provider is set up")

    with monkeypatch.context() as m:
        m.setattr(providers, "resolve", nothing_resolves)
        assert models() == {"cpo": None, "ops": None}
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bots SET state='archived' WHERE id='ops'")
    assert models()["ops"] is None


def test_usage_by_task_names_each_task_and_bots_narrows_to_those_bots(api):
    """Strategy › Budget's breakdown: a run's task by its title (a private one only as one), a run with no task apart;
    `bots` keeps the bots asked for, among those this person may see."""
    seed(api)
    hidden = post(api, "tasks", {"owner": "cpo", "title": "Board deck", "body": "Do it.", "private": True})["id"]
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE attempts SET task_id=? WHERE id='t5'", (hidden,))
    got = usage(api, group="task")
    assert [(r["name"], r["value"], r["runs"]) for r in got["rows"]] == [
        ("A private task", "A private task", 1),
        ("Chats and other runs", None, 3),
        ("Digest", "Digest", 1),
    ]
    assert "Board deck" not in json.dumps(got)
    only = usage(api, group="task", bots="ops")
    assert [r["name"] for r in only["rows"]] == ["Chats and other runs", "Digest"] and only["totals"]["runs"] == 3
    assert [r["bot"] for r in usage(api, bots="ops, cpo")["rows"]] == ["cpo", "ops"]
    assert [r["value"] for r in usage(api, group="model", bots="cpo")["rows"]] == ["claude-opus-5", "mystery-model"]
    assert usage(api, bots="nobody")["rows"] == []
    as_member(api, "ben@acme.example")
    assert [r["bot"] for r in usage(api, "ben-test", bots="ops,cpo")["rows"]] == ["cpo"]  # not a way past who may see


def test_a_task_the_reader_cannot_open_is_not_named_and_bots_takes_a_renamed_slug(api, monkeypatch):
    """A run of a bot this person may see can be on a task since moved to a bot whose activity they may not read: the
    breakdown counts it without its title. `bots` takes a bot's slug as it reads now, not only its first one."""
    seed(api)
    moved = post(api, "tasks", {"owner": "ops", "title": "Payroll fix", "body": "Do it."})["id"]
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE attempts SET task_id=? WHERE bot_id='cpo'", (moved,))
    as_member(api, "ben@acme.example")
    auth = api.app.state.auth
    monkeypatch.setattr(type(auth), "unreadable_bots", lambda self, c, who: {"ops"} if who.role == "human" else set())
    got = usage(api, "ben-test", group="task")
    assert "Payroll fix" not in json.dumps(got) and [r["name"] for r in got["rows"]] == ["A task you can't open"]
    assert [r["name"] for r in usage(api, group="task", bots="cpo")["rows"]] == ["Payroll fix"]  # the owner reads it
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bots SET slug='ops-renamed' WHERE id='ops'")
    assert [r["bot"] for r in usage(api, bots="ops-renamed")["rows"]] == ["ops"]


def test_usage_does_not_treat_unreported_zero_as_a_priced_run(api):
    with api.app.state.store.transaction() as c:
        c.executemany(
            "INSERT INTO attempts(id,bot_id,created_at,settled_at,input_tokens,cached_tokens,output_tokens,"
            "est_cost_usd,billing,usage_reason) VALUES(?,'ops',?,?,0,0,0,0,?,?)",
            [
                (reason, DAY + "T10:00:00Z", DAY + "T10:05:00Z", billing, reason)
                for reason, billing in (("usage_unreported", "api"), ("usage_limited", None), ("no_result", "api"))
            ],
        )

    def amounts():
        grouped = usage(api)
        detail = usage(api, bot="ops")
        return [
            grouped["totals"],
            *grouped["rows"],
            detail["totals"],
            *detail["routines"],
            *[r for r in detail["daily"] if r["runs"]],
        ]

    assert all(r["est_cost_usd"] is None and r["unpriced_runs"] == 3 for r in amounts())
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO attempts(id,bot_id,created_at,settled_at,input_tokens,est_cost_usd,billing,usage_reason) "
            "VALUES('unknown','ops',?,?,100,NULL,'api','cost_unpriced')",
            (DAY + "T10:00:00Z", DAY + "T10:05:00Z"),
        )
    assert all(r["est_cost_usd"] is None and r["input_tokens"] == 100 for r in amounts())
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO attempts(id,bot_id,created_at,settled_at,est_cost_usd,billing) "
            "VALUES('measured','ops',?,?,2.5,'api')",
            (DAY + "T10:00:00Z", DAY + "T10:05:00Z"),
        )
    assert all(r["est_cost_usd"] == 2.5 for r in amounts())
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE attempts SET est_cost_usd=0 WHERE id='measured'")
    assert all(r["est_cost_usd"] == 0 for r in amounts())


def test_the_owner_and_admins_see_every_bot_and_a_member_only_the_ones_they_run(api):
    seed(api)
    assert {r["bot"] for r in usage(api, "ben-test")["rows"]} == {"ops", "cpo"}  # Ben is an administrator
    assert usage(api, "cara-test")["rows"] == [] and usage(api, "cara-test")["totals"]["runs"] == 0
    as_member(api, "ben@acme.example")
    assert [r["bot"] for r in usage(api, "ben-test")["rows"]] == ["cpo"]  # his own, not Ana's
    assert usage(api, "ben-test", bot="cpo")["totals"]["runs"] == 2
    usage(api, "ben-test", bot="ops", expected=403)
    usage(api, "cara-test", bot="cpo", expected=403)
    # The one that runs a bot may also hold Read on it; not running it is what keeps a member out.
    assert usage(api, "ana-test")["totals"]["runs"] == 5


def test_a_bots_detail_lists_its_top_tasks_with_the_rest_summed_and_every_model_under_the_filters(api):
    """The opened bot explains its spend in the one response: its top 10 tasks by spend (the rest as one count and sum)
    and every model it used, each with the usual figures and its share of the bot's spend, under the page's filters."""
    seed(api)
    hidden = post(api, "tasks", {"owner": "ops", "title": "Board deck", "body": "Do it.", "private": True})["id"]
    ids = [post(api, "tasks", {"owner": "ops", "title": f"Job {n:02}", "body": "Do it."})["id"] for n in range(12)]
    ids[1] = hidden
    with api.app.state.store.transaction() as c:
        for n, tid in enumerate(ids):
            c.execute(
                "INSERT INTO attempts(id, bot_id, created_at, settled_at, exit, task_id, input_tokens, cached_tokens, "
                "cache_write_tokens, output_tokens, usage_model, est_cost_usd, billing) "
                "VALUES(?, 'ops', ?, ?, 'completed', ?, 100, 900, 0, 10, ?, ?, 'api')",
                (
                    f"j{n}",
                    DAY + "T12:00:00Z",
                    DAY + "T12:05:00Z",
                    tid,
                    "gpt-6-sol" if n % 2 else "mystery-model",
                    None if n % 2 == 0 else 1.0 + n,
                ),
            )
    got = usage(api, bot="ops")
    tasks, more, total = got["tasks"], got["tasks_more"], got["totals"]
    assert len(tasks) == 11  # ten tasks and the runs with none
    assert [t["name"] for t in tasks[:3]] == ["Job 11", "Job 09", "Job 07"]
    spends = [(t["est_cost_usd"] or 0) + t["subscription_equiv_usd"] for t in tasks]
    assert spends == sorted(spends, reverse=True)
    assert "Board deck" not in json.dumps(got) and "A private task" in [t["name"] for t in tasks]
    assert "Chats and other runs" in [t["name"] for t in tasks] and all("share" in t for t in tasks)
    # The 10 rows and the rest add up to the bot's figures.
    assert more["count"] == 3
    assert sum(t["runs"] for t in tasks) + more["runs"] == total["runs"]
    assert sum(t["cached_tokens"] for t in tasks) + more["cached_tokens"] == total["cached_tokens"]
    whole = (total["est_cost_usd"] or 0) + total["subscription_equiv_usd"]
    rest = (more["est_cost_usd"] or 0) + more["subscription_equiv_usd"]
    assert sum(spends) + rest == pytest.approx(whole)
    # Every model, an unpriced one with no cost.
    models = {m["value"]: m for m in got["models"]}
    assert set(models) == {"gpt-6-sol", "mystery-model", "claude-opus-5"}
    assert models["mystery-model"]["est_cost_usd"] is None and models["mystery-model"]["runs"] == 6
    assert models["gpt-6-sol"]["name"] == "gpt-6-sol" and got["models"][0]["value"] == "gpt-6-sol"
    assert sum(m["share"] for m in got["models"]) == pytest.approx(1, abs=1e-3)
    # A filter on the page narrows every list.
    only = usage(api, bot="ops", model="mystery-model")
    assert {m["value"] for m in only["models"]} == {"mystery-model"}
    assert sum(t["runs"] for t in only["tasks"]) + only["tasks_more"]["runs"] == only["totals"]["runs"] == 6
    # Runs with no task are never counted as "more tasks": they keep their own row even when they cost least.
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE attempts SET est_cost_usd=0, billing='api' WHERE bot_id='ops' AND task_id IS NULL")
    cheap = usage(api, bot="ops")
    assert "Chats and other runs" in [t["name"] for t in cheap["tasks"]]
    assert cheap["tasks_more"]["count"] == 3 and len(cheap["tasks"]) == 11
    assert sum(t["runs"] for t in cheap["tasks"]) + cheap["tasks_more"]["runs"] == cheap["totals"]["runs"]
    # Ten tasks or fewer: nothing more.
    assert usage(api, bot="cpo")["tasks_more"] == {**usage(api, bot="cpo")["tasks_more"], "count": 0, "runs": 0}


WAKE_FIELDS = ("empty_runs", "empty_usd", "cold_runs", "cold_usd", "cold_cache_write_tokens")


def test_each_row_and_the_totals_say_what_runs_that_changed_nothing_and_cold_starts_cost(api):
    """A run with no write changed nothing; a resumed run whose session sat idle more than an hour is a cold start.
    Each grouping counts both with their API-equivalent spend (plan runs included), and its rows add up to the totals."""
    seed(api)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE attempts SET did_nothing=1 WHERE id IN ('t1','t5')")
        c.execute("UPDATE attempts SET did_nothing=0 WHERE id IN ('t2','t3','t4')")
        # 61 minutes idle: cold, with what it wrote to the cache again; 59 minutes: warm; a new session: never cold.
        c.execute("UPDATE attempts SET session_kind='resumed', idle_s=3660, cache_write_tokens=700 WHERE id='t3'")
        c.execute("UPDATE attempts SET session_kind='resumed', idle_s=3540, cache_write_tokens=50 WHERE id='t2'")
        c.execute("UPDATE attempts SET session_kind='new', idle_s=NULL, cache_write_tokens=90 WHERE id='t4'")
        c.execute("UPDATE attempts SET session_kind='new', did_nothing=1, idle_s=10800 WHERE id='t6'")  # outside
    got = usage(api)
    rows = {r["bot"]: r for r in got["rows"]}
    assert {k: rows["ops"][k] for k in WAKE_FIELDS} == pytest.approx(
        {"empty_runs": 1, "empty_usd": 0.0078, "cold_runs": 1, "cold_usd": 0.0038, "cold_cache_write_tokens": 700}
    )
    assert {k: rows["cpo"][k] for k in WAKE_FIELDS} == pytest.approx(
        {"empty_runs": 1, "empty_usd": 7.5, "cold_runs": 0, "cold_usd": 0, "cold_cache_write_tokens": 0}
    )
    for group in ("bot", "day", "model", "task"):
        each = usage(api, group=group)
        for key in WAKE_FIELDS:
            assert sum(r[key] for r in each["rows"]) == pytest.approx(each["totals"][key]), (group, key)
            assert each["totals"][key] == pytest.approx(got["totals"][key]), (group, key)
    # The opened bot: its totals and each day.
    ops = usage(api, bot="ops")
    assert (ops["totals"]["empty_runs"], ops["totals"]["cold_runs"]) == (1, 1)
    assert [(d["day"], d["empty_runs"], d["cold_runs"]) for d in ops["daily"]] == [
        (DAY, 1, 0),
        ("2026-09-21", 0, 1),
    ]
    assert ops["tasks_more"]["empty_runs"] == 0 and ops["tasks_more"]["cold_usd"] == 0


def test_tiny_wake_costs_add_up_to_the_totals_and_are_never_rounded_away(api):
    """Two bots' runs that changed nothing and were cold starts at $0.00000149 each: every row keeps its exact cost
    and the rows add up to the totals (rounding each row to six decimals gave $0.000002 against $0.000003)."""
    seed(api)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE attempts SET did_nothing=0, session_kind='new', idle_s=NULL")
        c.execute(
            "UPDATE attempts SET did_nothing=1, session_kind='resumed', idle_s=7200, est_cost_usd=0.00000149, "
            "billing='api' WHERE id IN ('t1','t5')"
        )
    got = usage(api)
    for name in ("empty_usd", "cold_usd"):
        assert sorted(r[name] for r in got["rows"]) == pytest.approx([0.00000149, 0.00000149], abs=1e-15)
        assert got["totals"][name] == pytest.approx(0.00000298, abs=1e-15)
        assert sum(r[name] for r in got["rows"]) == pytest.approx(got["totals"][name], abs=1e-15)


def test_a_bot_or_a_computer_cannot_ask(api):
    r = runner(api)
    assert api.get("/api/v2/usage", headers=headers(r["token"])).status_code in (401, 403)


# --------------------------------------------------------------------------- long prompts (providers.LONG_PROMPT)
def haiku(requests=None, **tokens):
    part = {"model": "claude-haiku-5-5", "runtime": "claude", "billing": "api", **tokens}
    if requests is not None:
        part["requests"] = requests
    return {**part, "segments": [part]}


def today(api):
    day = hubdb.now()[:10]
    return usage(api, **{"from": day, "to": day})["totals"]


def test_each_haiku_request_pays_the_rate_for_its_own_prompt_length(api):
    r, _, attempt = setup_attempt(api)
    short, long = [1_000, 50_000, 800], [5_000, 115_000, 2_000]  # prompts of 51,000 and 120,000 tokens
    complete(api, r, attempt, haiku([short, long], input_tokens=6_000, cached_tokens=165_000, output_tokens=2_800))
    under = (1_000 * 0.10 + 50_000 * 0.01 + 800 * 0.50) / 1e6  # Anthropic's page, read 2026-10-17
    over = (5_000 * 0.50 + 115_000 * 0.05 + 2_000 * 2.50) / 1e6
    assert turn(api, attempt["id"])["est_cost_usd"] == pytest.approx(under + over)
    assert today(api)["low_estimate_runs"] == 0
    # A prompt of exactly 100,000 tokens is not over it.
    assert providers.estimate("claude-haiku-5-5", 1_000, 99_000, 10, [[1_000, 99_000, 10]]) == (
        pytest.approx(price("claude-haiku-5-5", 1_000, 99_000, 10)),
        False,
    )


def test_a_claude_runs_cache_writes_are_kept_apart_from_input_in_every_group(api):
    """A Claude run reports `cache_creation_input_tokens` as `cache_write_tokens`: stored on the run and its fact,
    left out of `input_tokens`, and returned by every grouping of /api/v2/usage. An API-key run with no TTL split
    pays the 5-minute write rate, 1.25x input."""
    r, _, attempt = setup_attempt(api)
    complete(api, r, attempt, haiku(input_tokens=200, cached_tokens=40_000, cache_write_tokens=3_000, output_tokens=90))
    row = turn(api, attempt["id"])
    assert (row["input_tokens"], row["cached_tokens"], row["cache_write_tokens"]) == (200, 40_000, 3_000)
    assert row["est_cost_usd"] == pytest.approx(price("claude-haiku-5-5", 3_200, 40_000, 90) + 750 * 0.10 / 1e6)
    with api.app.state.store.read() as c:
        fact = c.execute("SELECT input_tokens, cache_write_tokens FROM usage_facts WHERE run_id=?", (attempt["id"],))
        assert tuple(fact.fetchone()) == (200, 3_000)
    day = hubdb.now()[:10]
    for group in ("bot", "day", "routine", "task", "harness", "model", "effort", "subscription"):
        got = usage(api, group=group, **{"from": day, "to": day})
        assert got["totals"]["cache_write_tokens"] == 3_000, group
        assert got["totals"]["input_tokens"] == 200, group
        assert sum(row["cache_write_tokens"] for row in got["rows"]) == 3_000, group


def test_a_runner_that_does_not_count_cache_writes_apart_records_none(api):
    """An older runner sends no `cache_write_tokens` (its input still counts them): the run records NULL, read as 0."""
    r, _, attempt = setup_attempt(api)
    complete(api, r, attempt, haiku(input_tokens=3_200, cached_tokens=40_000, output_tokens=90))
    assert turn(api, attempt["id"])["cache_write_tokens"] is None
    assert today(api)["cache_write_tokens"] == 0


# --------------------------------------------------------------------------- cache writes (providers.CACHE_WRITE)
def opus(**tokens):
    part = {"model": "claude-opus-5-5", "runtime": "claude", "billing": "subscription", **tokens}
    return {**part, "segments": [part]}


# One turn on Claude Opus 5.5 ($4 in, $0.20 cache read, $20 out per 1M): 2,000 new input, 100,000 cache reads,
# 30,000 cache writes, 1,000 output. Priced as input, the writes cost $0.12; at 2x (1-hour) they cost $0.24.
TURN = {"input_tokens": 2_000, "cached_tokens": 100_000, "cache_write_tokens": 30_000, "output_tokens": 1_000}
AS_INPUT = (32_000 * 4.0 + 100_000 * 0.20 + 1_000 * 20.0) / 1e6  # 0.168, what main estimated


def test_cache_writes_pay_anthropics_rate_for_their_ttl():
    """1.25x input for a 5-minute write, 2x for a 1-hour write (Anthropic's pricing page, read 2026-11-18)."""
    five = providers.estimate("claude-opus-5-5", 32_000, 100_000, 1_000, cache_writes=(30_000, 0))
    hour = providers.estimate("claude-opus-5-5", 32_000, 100_000, 1_000, cache_writes=(0, 30_000))
    mixed = providers.estimate("claude-opus-5-5", 32_000, 100_000, 1_000, cache_writes=(10_000, 20_000))
    assert five == (pytest.approx(AS_INPUT + 30_000 * 4.0 * 0.25 / 1e6), False)  # 0.198
    assert hour == (pytest.approx(AS_INPUT + 30_000 * 4.0 / 1e6), False)  # 0.288
    assert mixed[0] == pytest.approx(AS_INPUT + (10_000 * 0.25 + 20_000) * 4.0 / 1e6)


def test_other_providers_and_the_gateways_cache_writes_stay_at_the_input_rate():
    for model in ("gpt-6.2-sol", "deepseek-v4.1-flash", "tico-low-1.0"):
        assert providers.estimate(model, 32_000, 1_000, 100, cache_writes=(10_000, 20_000)) == providers.estimate(
            model, 32_000, 1_000, 100
        ), model
    assert not providers.prices_cache_writes("tico-low-1.0")
    assert providers.prices_cache_writes("claude-opus-5-5")


def test_a_claude_run_reporting_one_hour_writes_pays_2x_for_them(api):
    r, _, attempt = setup_attempt(api)
    complete(api, r, attempt, opus(**TURN, cache_write_1h_tokens=30_000, billing="api"))
    assert turn(api, attempt["id"])["est_cost_usd"] == pytest.approx(AS_INPUT + 30_000 * 4.0 / 1e6)


def test_a_claude_run_reporting_five_minute_writes_pays_1_25x_for_them(api):
    r, _, attempt = setup_attempt(api)
    complete(api, r, attempt, opus(**TURN, cache_write_1h_tokens=0))
    assert turn(api, attempt["id"])["est_cost_usd"] == pytest.approx(AS_INPUT + 30_000 * 4.0 * 0.25 / 1e6)


@pytest.mark.parametrize(
    ("billing", "runtime", "rate"),
    [("subscription", "claude", 2.0), ("api", "claude", 1.25), ("subscription", "pi", 1.25)],
)
def test_without_a_split_a_claude_plan_sign_in_is_read_as_one_hour_writes(api, billing, runtime, rate):
    """An older runner sends no `cache_write_1h_tokens`: Claude Code on a Claude plan writes 1-hour entries, anything
    else is read as 5-minute ones."""
    r, _, attempt = setup_attempt(api)
    complete(api, r, attempt, opus(**TURN, billing=billing, runtime=runtime))
    assert turn(api, attempt["id"])["est_cost_usd"] == pytest.approx(AS_INPUT + 30_000 * 4.0 * (rate - 1) / 1e6)


def test_a_claude_plan_run_that_names_no_runtime_is_read_as_five_minute_writes(api):
    """The fallback trusts only the runtime the runner named, not the model's catalog runtime: Cursor on a Claude model
    is not Claude Code."""
    r, _, attempt = setup_attempt(api)
    part = {"model": "claude-opus-5-5", "harness": "cursor-agent", "billing": "subscription", **TURN}
    complete(api, r, attempt, {**part, "segments": [part]})
    assert turn(api, attempt["id"])["est_cost_usd"] == pytest.approx(AS_INPUT + 30_000 * 4.0 * 0.25 / 1e6)


def test_haiku_writes_in_a_run_with_a_long_prompt_say_the_estimate_may_be_low():
    """The write premium is at the standard rate; which request wrote is not known, so a long one makes it may-be-low."""
    short, long = [1_000, 50_000, 800], [5_000, 115_000, 2_000]
    assert providers.estimate("claude-haiku-5-5", 1_000, 50_000, 800, [short], cache_writes=(0, 900))[1] is False
    assert providers.estimate("claude-haiku-5-5", 6_000, 165_000, 2_800, [short, long], cache_writes=(0, 900))[1]
    assert providers.estimate("claude-haiku-5-5", 6_000, 165_000, 2_800, [short, long])[1] is False


def test_a_claude_judge_calls_cache_writes_are_priced_by_their_ttl():
    from backend import judge

    usage = {"input_tokens": 100, "cache_creation_input_tokens": 30_000, "output_tokens": 0}
    hourly = {**usage, "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 30_000}}
    assert judge._list_cost("claude-opus-5-5", 100, 0, 0, usage) == pytest.approx((100 + 30_000 * 1.25) * 4.0 / 1e6)
    assert judge._list_cost("claude-opus-5-5", 100, 0, 0, hourly) == pytest.approx((100 + 30_000 * 2) * 4.0 / 1e6)
    # gpt-6.1-terra (one request, long tier) keeps pricing writes as input.
    assert judge._list_cost("gpt-6.1-terra", 100, 0, 0, hourly) == pytest.approx(30_100 * 1.25 / 1e6)


def test_a_split_larger_than_the_writes_is_capped_at_them(api):
    r, _, attempt = setup_attempt(api)
    complete(api, r, attempt, opus(**TURN, cache_write_1h_tokens=90_000, billing="api"))
    assert turn(api, attempt["id"])["est_cost_usd"] == pytest.approx(AS_INPUT + 30_000 * 4.0 / 1e6)


def test_a_non_anthropic_runs_cache_writes_stay_at_the_input_rate(api):
    r, _, attempt = setup_attempt(api)
    part = {"model": "gpt-6.2-sol", "runtime": "codex", "billing": "subscription", **TURN, "cache_write_1h_tokens": 0}
    complete(api, r, attempt, {**part, "segments": [part]})
    assert turn(api, attempt["id"])["est_cost_usd"] == pytest.approx(
        (32_000 * 2.0 + 100_000 * 0.10 + 1_000 * 10.0) / 1e6
    )


def test_tico_low_bills_a_prompt_over_100k_whole_at_its_long_rate():
    # 100,000 prompt tokens is the standard Low price (Haiku 5.5); one more and the whole request is at $0.75 / $3.75, cached 10%.
    assert providers.estimate("tico-low-1.0", 100_000, 0, 1_000, [[100_000, 0, 1_000]]) == (
        pytest.approx(0.01575),
        False,
    )
    assert providers.estimate("tico-low-1.0", 100_001, 0, 1_000, [[100_001, 0, 1_000]]) == (
        pytest.approx(0.07875075),
        False,
    )
    assert providers.estimate("tico-low-1.0", 1, 100_000, 0, [[1, 100_000, 0]])[0] == pytest.approx(
        (1 * 0.75 + 100_000 * 0.075) / 1e6
    )
    # An id from before lineup 3 is priced as the id it is now.
    assert providers.estimate("tico-cheap-1.1", 100_001, 0, 1_000, [[100_001, 0, 1_000]]) == (
        pytest.approx(0.07875075),
        False,
    )


def test_gpt_6_1_terra_bills_a_prompt_at_or_over_272k_whole_at_its_long_rate():
    """Tier at or over 272,000 prompt tokens (Gateway owner ruling 2026-11-03; OpenRouter's min_prompt_tokens)."""
    standard = lambda n, c=0: (n * 1.25 + c * 0.062 + 1_000 * 6.25) / 1e6
    over = lambda n, c=0: (n * 2.50 + c * 0.125 + 1_000 * 9.375) / 1e6
    assert providers.estimate("gpt-6.1-terra", 271_999, 0, 1_000, [[271_999, 0, 1_000]]) == (
        pytest.approx(standard(271_999)),
        False,
    )
    assert providers.estimate("gpt-6.1-terra", 272_000, 0, 1_000, [[272_000, 0, 1_000]]) == (
        pytest.approx(over(272_000)),
        False,
    )
    assert providers.estimate("gpt-6.1-terra", 272_001, 0, 1_000, [[272_001, 0, 1_000]]) == (
        pytest.approx(over(272_001)),
        False,
    )
    # Cached input counts toward the prompt: 1,000 uncached plus 270,999 cached is 271,999 (standard); 271,000 cached is 272,000 (long).
    assert providers.estimate("gpt-6.1-terra", 1_000, 270_999, 500, [[1_000, 270_999, 500]])[0] == pytest.approx(
        (1_000 * 1.25 + 270_999 * 0.062 + 500 * 6.25) / 1e6
    )
    assert providers.estimate("gpt-6.1-terra", 1_000, 271_000, 500, [[1_000, 271_000, 500]])[0] == pytest.approx(
        (1_000 * 2.50 + 271_000 * 0.125 + 500 * 9.375) / 1e6
    )


def test_gpt_6_1_terra_is_priced_at_tico_s_approved_rate_for_a_run_and_its_estimate(api):
    """Synthetic run only: no provider or billing call. The rate is Tico's (Chris, 2026-10-28), not OpenAI's list price."""
    expected = (1_000 * 1.25 + 2_000 * 0.062 + 500 * 6.25) / 1e6  # 0.004499
    assert providers.estimate_cost("gpt-6.1-terra", 1_000, 2_000, 500) == pytest.approx(expected)
    assert providers.estimate("gpt-6.1-terra", 1_000, 2_000, 500) == (
        pytest.approx(expected),
        True,
    )  # no per-request counts: may be low
    r, _, attempt = setup_attempt(api)
    complete(
        api,
        r,
        attempt,
        {
            "input_tokens": 1_000,
            "cached_tokens": 2_000,
            "output_tokens": 500,
            "model": "gpt-6.1-terra",
            "runtime": "codex",
            "billing": "api",
        },
    )
    row = turn(api, attempt["id"])
    assert (row["model"], row["billing"]) == ("gpt-6.1-terra", "api")
    assert row["est_cost_usd"] == pytest.approx(expected)


@pytest.mark.parametrize("model", ["tico-low-1.0", "tico-medium-1.0"])
def test_a_tico_run_prices_each_request_on_its_own_tier_and_other_tico_models_keep_their_totals(api, model):
    r, _, attempt = setup_attempt(api)
    short, long = [1_000, 50_000, 800], [5_000, 115_000, 2_000]  # prompts of 51,000 and 120,000 tokens
    part = {
        "model": model,
        "runtime": "pi",
        "billing": "api",
        "input_tokens": 6_000,
        "cached_tokens": 165_000,
        "output_tokens": 2_800,
        "requests": [short, long],
    }
    complete(api, r, attempt, {**part, "segments": [part]})
    if model == "tico-low-1.0":
        expected = (1_000 * 0.15 + 50_000 * 0.015 + 800 * 0.75 + 5_000 * 0.75 + 115_000 * 0.075 + 2_000 * 3.75) / 1e6
    else:
        expected = price(model, 6_000, 165_000, 2_800)
    assert turn(api, attempt["id"])["est_cost_usd"] == pytest.approx(expected)
    assert today(api)["low_estimate_runs"] == 0


def zero_usage(row, reason):
    assert (
        row["input_tokens"],
        row["cached_tokens"],
        row["output_tokens"],
        row["est_cost_usd"],
        row["usage_reason"],
    ) == (0, 0, 0, 0, reason)


@pytest.mark.parametrize(
    "outcome,limited,reason",
    [
        ("failed", False, "usage_unreported"),
        ("interrupted", False, "usage_unreported"),
        ("failed", True, "usage_limited"),
    ],
)
def test_results_with_no_counts_end_with_zero_usage_and_their_reason(api, outcome, limited, reason):
    r, _, attempt = setup_attempt(api)
    complete(api, r, attempt, outcome=outcome, limited=limited, tokens_in=None, tokens_out=None)
    row = turn(api, attempt["id"])
    assert row["finished_at"] and row["exit"] == outcome
    zero_usage(row, reason)


def test_a_run_whose_lease_runs_out_ends_with_zero_usage_and_no_result(api):
    from backend.tests.helpers.api import expire

    r, _, attempt = setup_attempt(api)
    post(api, f"attempts/{attempt['id']}/started", {"thread_id": "thread-1"}, token=r["token"])
    expire(api, attempt["id"])
    with api.app.state.store.transaction() as c:
        api.app.state.execution.expire(c)
    row = turn(api, attempt["id"])
    assert row["finished_at"] and row["exit"] in ("interrupted", "failed")
    zero_usage(row, "no_result")


def test_a_late_limited_result_keeps_usage_without_reopening_the_dismissed_job(api):
    from backend.tests.helpers.execution_review import aged, finished_then_lapsed, settled

    r, _, attempt = finished_then_lapsed(api)
    aged(api, attempt["id"])
    post(
        api,
        f"jobs/{attempt['job_id']}/reconcile",
        {
            "run_id": attempt["id"],
            "decision": "dismiss",
            "note": "Nothing left to send.",
            "acknowledge_uncertain_effects": True,
        },
    )
    result = post(
        api,
        f"attempts/{attempt['id']}/complete",
        {"outcome": "failed", "text": "Usage limit reached.", "last_seq": 3, "limited": True},
        token=r["token"],
    )
    assert result["filed"] is True and settled(api, attempt) == ("expired", "canceled")
    zero_usage(turn(api, attempt["id"]), "usage_limited")


def test_a_late_completed_result_keeps_measured_usage_without_reopening_the_dismissed_job(api):
    from backend.tests.helpers.execution_review import aged, finished_then_lapsed, settled

    r, _, attempt = finished_then_lapsed(api)
    aged(api, attempt["id"])
    post(api, "bots/ops/stop", {"run_id": attempt["id"]})
    post(
        api,
        f"jobs/{attempt['job_id']}/reconcile",
        {
            "run_id": attempt["id"],
            "decision": "dismiss",
            "note": "Nothing left to send.",
            "acknowledge_uncertain_effects": True,
        },
    )
    result = post(
        api,
        f"attempts/{attempt['id']}/complete",
        {
            "outcome": "completed",
            "text": "Done.",
            "last_seq": 3,
            "usage": {
                "input_tokens": 10,
                "cached_tokens": 20,
                "output_tokens": 5,
                "model": "gpt-6-sol",
                "runtime": "codex",
                "billing": "api",
            },
        },
        token=r["token"],
    )
    assert result["filed"] is True and settled(api, attempt) == ("expired", "canceled")
    row = turn(api, attempt["id"])
    assert (row["input_tokens"], row["cached_tokens"], row["output_tokens"]) == (10, 20, 5)
    assert row["est_cost_usd"] == pytest.approx(price("gpt-6-sol", 10, 20, 5))
    assert row["usage_reason"] is None


def test_a_restore_zeroes_open_runs_and_keeps_a_finished_run_as_measured(api, tmp_path):
    from backend.backup import restore_snapshot, snapshot

    r, _, done = setup_attempt(api)
    complete(
        api,
        r,
        done,
        {
            "input_tokens": 10,
            "cached_tokens": 20,
            "output_tokens": 5,
            "model": "gpt-6-sol",
            "runtime": "codex",
            "billing": "api",
        },
    )
    before = turn(api, done["id"])
    post(api, "chat/ops", {"text": "One more."})
    from backend.tests.helpers.api import claim

    open_run = claim(api, r)
    post(api, f"attempts/{open_run['id']}/started", {"thread_id": "pre-disaster"}, token=r["token"])
    backup, restored = tmp_path / "backup.sqlite", tmp_path / "restored.sqlite"
    snapshot(api.app.state.store.settings.db_path, backup)
    restore_snapshot(backup, restored)
    with closing(sqlite3.connect(restored)) as db:
        db.row_factory = sqlite3.Row
        rows = {x["id"]: dict(x) for x in db.execute(f"SELECT {hubdb.TURN_SELECT} FROM attempts")}
    zero_usage(rows[open_run["id"]], "no_result")
    assert rows[open_run["id"]]["exit"] == "interrupted"
    kept = rows[done["id"]]
    assert {k: kept[k] for k in ("input_tokens", "cached_tokens", "output_tokens", "est_cost_usd", "usage_reason")} == {
        k: before[k] for k in ("input_tokens", "cached_tokens", "output_tokens", "est_cost_usd", "usage_reason")
    }
    assert kept["usage_reason"] is None


# --------------------------------------------------------------------------- hours and exact windows
def seed_hours(api):
    """Runs on DAY at 09:30, 10:00, 10:45 and 11:00 (UTC), each a whole cent so the sums read plainly."""
    with api.app.state.store.transaction() as c:
        c.executemany(
            "INSERT INTO attempts(id, bot_id, created_at, settled_at, exit, input_tokens, cached_tokens, output_tokens, "
            "usage_model, est_cost_usd, billing) VALUES(?,?,?,?, 'completed', 100, 0, 10, ?, ?, ?)",
            [
                (tid, bot, DAY + "T" + at + "Z", DAY + "T" + at + "Z", model, cost, billing)
                for tid, bot, at, model, cost, billing in (
                    ("h1", "ops", "09:30:00.000000", "gpt-6-sol", 0.01, "api"),
                    ("h2", "ops", "10:00:00.000000", "gpt-6-sol", 0.02, "api"),
                    ("h3", "cpo", "10:45:00.000000", "claude-opus-5", 0.04, "subscription"),
                    ("h4", "cpo", "11:00:00.000000", "claude-opus-5", 0.08, "api"),
                )
            ],
        )


def test_group_hour_lists_each_utc_hour_of_the_window_with_empty_ones_as_zeros(api):
    seed_hours(api)
    got = usage(api, group="hour", **{"from": DAY + "T09:00:00Z", "to": DAY + "T13:00:00Z"})
    assert (got["group"], got["from"], got["to"]) == ("hour", DAY + "T09:00:00Z", DAY + "T13:00:00Z")
    assert [(r["hour"], r["runs"], r["est_cost_usd"], r["subscription_equiv_usd"]) for r in got["rows"]] == [
        (DAY + "T09:00:00Z", 1, 0.01, 0),
        (DAY + "T10:00:00Z", 2, 0.02, 0.04),
        (DAY + "T11:00:00Z", 1, 0.08, 0),
        (DAY + "T12:00:00Z", 0, 0, 0),
    ]
    assert got["totals"]["runs"] == 4 and got["rows"][3]["share"] == 0
    # Whole days still mean whole days: 24 hours of DAY, the same four runs.
    whole = usage(api, group="hour", **{"from": DAY, "to": DAY})
    assert len(whole["rows"]) == 24 and whole["rows"][0]["hour"] == DAY + "T00:00:00Z"
    assert sum(r["runs"] for r in whole["rows"]) == 4 and (whole["from"], whole["to"]) == (DAY, DAY)
    # An offset is turned to UTC, and a `+` sent unescaped (a space) reads as one.
    shifted = usage(api, group="hour", **{"from": DAY + "T11:30:00+02:00", "to": DAY + "T12:00:00 02:00"})
    assert shifted["from"] == DAY + "T09:30:00Z" and [r["runs"] for r in shifted["rows"]] == [1]


def test_an_exact_window_sums_only_its_runs_in_every_group_and_a_bots_detail(api):
    seed_hours(api)
    hour = {"from": DAY + "T10:00:00Z", "to": DAY + "T11:00:00Z"}  # from included, to excluded
    models = usage(api, group="model", **hour)
    assert [(r["value"], r["runs"]) for r in models["rows"]] == [("claude-opus-5", 1), ("gpt-6-sol", 1)]
    assert models["totals"]["est_cost_usd"] == pytest.approx(0.02)
    assert models["totals"]["subscription_equiv_usd"] == pytest.approx(0.04)
    assert [(r["bot"], r["runs"]) for r in usage(api, **hour)["rows"]] == [("cpo", 1), ("ops", 1)]
    detail = usage(api, bot="cpo", **{"from": DAY + "T10:30:00Z", "to": DAY + "T11:00:00.000001Z"})
    assert detail["totals"]["runs"] == 2 and [d["day"] for d in detail["daily"]] == [DAY]
    # A time and a date together: from 10:00 to the end of DAY.
    rest = usage(api, group="day", **{"from": DAY + "T10:00:00Z", "to": DAY})
    assert [(r["day"], r["runs"]) for r in rest["rows"]] == [(DAY, 3)]


def test_every_grouping_reads_the_windows_runs_once(api, monkeypatch):
    """The rows, the totals and the filter menus come from one read of the runs, and a filter narrows the first two only."""
    from backend.tests.helpers.health_reads import counted
    from backend.usage import GROUPS

    seed(api)
    path = f"/api/v2/usage?from={DAY}&to=2026-09-21&group="
    for group in GROUPS:
        statements: list[str] = []
        counted(api, monkeypatch, path + group, trace=statements)
        reads = len([sql for sql in statements if "f.metered_at AS finished_at" in sql])
        cost_reads = len(
            [sql for sql in statements if "f.cost_nano/1e9 AS est_cost_usd" in sql and "f.metered_at" not in sql]
        )
        assert reads == 1, group
        assert cost_reads == (1 if group == "bot" else 0), group  # a bot's row also says its limits' spend this month
    whole, one = usage(api, group="day"), usage(api, group="day", model="claude-opus-5")
    assert 0 < one["totals"]["runs"] == sum(r["runs"] for r in one["rows"]) < whole["totals"]["runs"]
    assert one["dimensions"] == whole["dimensions"]


def test_a_windows_runs_are_read_without_their_wide_rows(api):
    """An attempts row holds the run's answer: the page's few columns of it come from attempts_bot_created alone."""
    from backend.usage import runs_in

    seed(api)
    with api.app.state.store.read() as c:
        runs, args = runs_in({"ops", "cpo"}, date.fromisoformat(DAY), date.fromisoformat(DAY))
        plan = [step[3] for step in c.execute("EXPLAIN QUERY PLAN " + runs, args)]
        found = c.execute(runs, args).fetchall()
        kept = c.execute(
            f"SELECT a.* FROM attempts a WHERE id IN ({','.join('?' * len(found))})", [r["id"] for r in found]
        )
        rows = {row["id"]: row for row in kept}
    assert any(step.startswith("SEARCH a USING COVERING INDEX attempts_bot_created") for step in plan), plan
    assert found and all(r["did_nothing"] == rows[r["id"]]["did_nothing"] for r in found)


def test_dates_still_mean_whole_days(api):
    seed(api)
    got = usage(api, group="day")
    assert (got["from"], got["to"]) == (DAY, "2026-09-21")
    assert [(r["day"], r["runs"]) for r in got["rows"]] == [(DAY, 2), ("2026-09-21", 3)]
    assert [d["day"] for d in usage(api, bot="ops")["daily"]] == [DAY, "2026-09-21"]


@pytest.mark.parametrize(
    "params, detail",
    [
        ({"group": "hour", "from": "2026-09-01", "to": "2026-09-08"}, "group=hour covers at most 7 days"),
        ({"group": "hour", "from": DAY + "T00:00:00Z", "to": "2026-09-27T00:00:01Z"}, "group=hour covers at most 7"),
        ({"from": DAY + "T25:00:00Z"}, "UTC times"),
        ({"from": "yesterday"}, "UTC times"),
        ({"from": DAY + "T10:00:00Z", "to": DAY + "T10:00:00Z"}, "from must be before to"),
        ({"from": "2026-09-21", "to": DAY}, "from is after to"),
        ({"from": "2025-01-01", "to": "2026-09-21"}, "at most 366 days"),
    ],
)
def test_a_bad_window_is_a_422_that_says_why(api, params, detail):
    r = api.get("/api/v2/usage", params=params, headers=headers("ana-test"))
    assert r.status_code == 422 and detail in r.text, r.text
