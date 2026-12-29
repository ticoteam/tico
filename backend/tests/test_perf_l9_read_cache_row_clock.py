"""A savepoint is in the same snapshot. A rolled-back clock may be reused by a different write."""

import pytest

from backend import files, groups, org_rules, read_cache, roster_clock, row_clock, team_rules, usage_limits, views
from backend.store import H, encode
from backend.tests.helpers.api import claim, post
from backend.tests.helpers.claim_statements import traced
from backend.tests.helpers.statement_scope import measuring, recorder
from backend.tests.helpers.task_lanes import new_task, task_bot

RULE = "members_add_bots_and_keys"


def test_nested_savepoints_preserve_reads_but_dml_and_rollback_discard_them(company):
    with company.transaction() as c:

        def probe():
            return read_cache.value(c, ("probe",), object, shared=True)

        start = probe()
        c.execute("SAVEPOINT outer_write")
        assert probe() is start
        c.execute("SAVEPOINT inner_write")
        c.execute("RELEASE inner_write")
        assert probe() is start
        c.execute("INSERT INTO registry_metadata VALUES('probe','one')")
        inserted = probe()
        assert inserted is not start and read_cache.metadata(c, "probe")[0] == "one"
        c.execute("UPDATE registry_metadata SET value='two' WHERE key='probe'")
        updated = probe()
        assert updated is not inserted and read_cache.metadata(c, "probe")[0] == "two"
        c.execute("DELETE FROM registry_metadata WHERE key='probe'")
        deleted = probe()
        assert deleted is not updated and read_cache.metadata(c, "probe") is None
        changes = c.total_changes
        c.execute("ROLLBACK TO outer_write")
        assert c.total_changes == changes and probe() is not deleted
        c.execute("RELEASE outer_write")


def test_separate_outer_savepoints_are_separate_snapshots(company):
    with company.read() as c:
        c.execute("SAVEPOINT first")
        assert read_cache.metadata(c, "probe") is None
        c.execute("RELEASE first")
        with company.transaction() as writer:
            writer.execute("INSERT INTO registry_metadata VALUES('probe','new')")
        c.execute("SAVEPOINT second")
        assert read_cache.metadata(c, "probe")[0] == "new"
        c.execute("RELEASE second")


def seed(c):
    c.execute("UPDATE org_rules SET status='retired' WHERE status='active'")
    c.execute(
        "INSERT INTO org_rules(id,kind,text,who,status,suggested_by,created_at,updated_at) "
        "VALUES('check','internal','Check',?,'active','bot:ops',?,?)",
        (encode({"bots": ["ops"]}), H.now(), H.now()),
    )
    c.execute(
        "INSERT INTO budget_nodes(id,scope,bot_id,period,amount_nano,created_at,updated_at) "
        "VALUES('cap','bot','ops','daily',1000000000,?,?)",
        (H.now(), H.now()),
    )
    c.execute("INSERT OR REPLACE INTO registry_metadata VALUES('rules',?)", (encode({RULE: True}),))


def hot(c):
    return (
        H.bot(c, "bot:ops"),
        team_rules.load(c),
        views.roster(c),
        groups._roster(c),
        org_rules._active(c),
        org_rules.any_active(c),
        org_rules.any_where(c),
        org_rules.matching(c, "bot:ops"),
        usage_limits.nodes(c),
        usage_limits.groups(c),
    )


def test_single_bot_seeks_by_id_unless_the_full_index_is_current(company):
    company.row_cache = row_clock.Cache()
    lookup = "SELECT * FROM bots WHERE id='ops'"

    def bot_reads():
        return [s for s in seen if "FROM bots" in s]

    with company.read_transaction() as c, measuring([]) as seen:
        c.set_trace_callback(recorder(seen))
        original = H.bot(c, "bot:ops")
        assert original and H.bot(c, "ops") == original
        assert bot_reads() == [lookup]
        assert any("SEARCH bots" in r[3] and "id=?" in r[3] for r in c.execute("EXPLAIN QUERY PLAN " + lookup))
        assert original in H.bots(c)
    with company.transaction() as c, measuring([]) as seen:
        c.set_trace_callback(recorder(seen))
        c.execute("SAVEPOINT turn")
        assert H.bot(c, "ops") == original and H.bot(c, "missing") is None
        assert bot_reads() == []
        finished = H.now()
        c.execute("UPDATE bots SET last_turn_at=? WHERE id='ops'", (finished,))
        assert H.bot(c, "ops") == {**original, "last_turn_at": finished}
        assert H.bot(c, "bot:ops")["last_turn_at"] == finished
        assert bot_reads() == [lookup]
        c.execute("ROLLBACK TO turn")
        assert H.bot(c, "ops") == original
        c.execute("RELEASE turn")
        assert bot_reads() == [lookup]


def test_warm_writer_reads_only_counters_across_task_message_and_attempt_writes(company):
    with company.transaction() as c:
        seed(c)
    with company.read_transaction() as reader:
        H.bots(reader)
        expected = hot(reader)
    with company.transaction() as c, measuring([]) as seen:
        c.set_trace_callback(recorder(seen))
        for sql in (
            "INSERT INTO tasks(id,title,status,created_at,updated_at) VALUES('work','Work','open',?,?)",
            "INSERT INTO messages(id,body,created_at) VALUES('note','Update',?)",
            "INSERT INTO attempts(id,bot_id,created_at) VALUES('attempt','ops',?)",
        ):
            c.execute("SAVEPOINT writing")
            c.execute(sql, [H.now()] * sql.count("?"))
            seen.clear()
            assert hot(c) == expected
            assert seen == [row_clock.COUNTERS]
            # RELEASE may flush the message search index. Its writes move total_changes too.
            changes = c.total_changes
            c.execute("RELEASE writing")
            seen.clear()
            assert hot(c) == expected
            assert seen == ([row_clock.COUNTERS] if changes != c.total_changes else [])


def test_writer_misses_stay_local_and_rollback_restores_all_clocks(company):
    with company.transaction() as c:
        seed(c)
        c.execute("DELETE FROM registry_metadata WHERE key='people'")
    with company.read_transaction() as reader:
        H.bots(reader)
        expected = hot(reader)
    with company.transaction() as c, measuring([]) as seen:
        c.set_trace_callback(recorder(seen))
        before = dict(c.execute(row_clock.COUNTERS))
        c.execute("SAVEPOINT change")
        c.execute("UPDATE bots SET display_name='Draft' WHERE id='ops'")
        c.execute("UPDATE humans SET email='draft@acme.example' WHERE id='ana'")
        c.execute("UPDATE registry_metadata SET value=? WHERE key='rules'", (encode({RULE: False}),))
        c.execute("UPDATE org_rules SET status='retired' WHERE id='check'")
        c.execute("UPDATE budget_nodes SET amount_nano=2000000000 WHERE id='cap'")
        c.execute("UPDATE bot_config SET team='trial' WHERE bot='ops'")
        mine = hot(c)
        assert mine[0]["display_name"] == "Draft" and not mine[1][RULE]
        assert mine[2] == mine[3] and mine[2]["people"][0]["email"] == "draft@acme.example"
        assert mine[4:8] == ([], False, False, [])
        assert mine[8][("bot", "ops")]["daily_usd"] == 2
        assert mine[9][1]["ops"] == []
        roster = H.bot_roster(c)
        seen.clear()
        assert hot(c) == mine and H.bot_roster(c) == roster
        assert not seen
        with company.read_transaction() as reader:
            assert hot(reader) == expected
        c.execute("ROLLBACK TO change")
        assert hot(c) == expected
        assert dict(c.execute(row_clock.COUNTERS)) == before
        c.execute("RELEASE change")
        # Reuse the rolled-back counters with different data. A writer publication would answer with Draft.
        c.execute("UPDATE bots SET display_name='Final' WHERE id='ops'")
        c.execute("UPDATE humans SET email='final@acme.example' WHERE id='ana'")
        c.execute("UPDATE org_rules SET text='Final' WHERE id='check'")
        c.execute("UPDATE budget_nodes SET amount_nano=3000000000 WHERE id='cap'")
        c.execute("UPDATE registry_metadata SET value=? WHERE key='rules'", (encode({RULE: True}),))
        c.execute("UPDATE bot_config SET team='final' WHERE bot='ops'")
    with company.read_transaction() as reader:
        kept = hot(reader)
        assert kept[0]["display_name"] == "Final" and kept[1][RULE]
        assert kept[2] == kept[3] and kept[2]["people"][0]["email"] == "final@acme.example"
        assert kept[4][0]["text"] == "Final" and kept[5]
        assert kept[8][("bot", "ops")]["daily_usd"] == 3
        assert next(r for r in read_cache.configs(reader) if r["bot"] == "ops")["team"] == "final"


def test_metadata_key_moves_group_chains_and_rule_gates_follow_commits(company):
    with company.transaction() as c:
        seed(c)
        c.execute("UPDATE org_rules SET where_terms=? WHERE id='check'", (org_rules.TASK_FOR_PERSON_ONLY,))
    with company.read_transaction() as old:
        assert not org_rules.any_active(old, ask=True) and not org_rules.any_where(old)
        assert org_rules.task_creation_rules(old, "bot:ops", "human:ana")
        before = groups._roster(old)
        with company.transaction() as c:
            c.execute("UPDATE registry_metadata SET key='other' WHERE key='people'")
            assert not views.roster(c)["people"][0]["primary_for"]
            doc = {"org_groups": {"product": {"parent": "general"}, "general": {}}}
            c.execute("UPDATE registry_metadata SET key='people',value=? WHERE key='other'", (encode(doc),))
            c.execute("UPDATE bot_config SET team='product' WHERE bot='ops'")
            c.execute("UPDATE org_rules SET where_terms=? WHERE id='check'", (org_rules.ASKS_ONLY,))
            assert usage_limits.groups(c)[1]["ops"] == ["product", "general"]
            assert not org_rules.any_active(c) and org_rules.any_active(c, ask=True) and org_rules.any_where(c)
        with company.read_transaction() as current:
            org_groups, chains = usage_limits.groups(current)
            assert chains["ops"] == ["product", "general"]
            org_groups["product"]["parent"] = ""
            assert usage_limits.groups(current)[0]["product"]["parent"] == "general"
            assert org_rules.any_where(current) and not org_rules.any_active(current)
        assert groups._roster(old) == before and not org_rules.any_where(old)
    with company.transaction() as c:
        c.executemany("DELETE FROM org_rules WHERE id=?", [("missing",), ("check",)])
        c.execute("DELETE FROM budget_nodes WHERE id='cap'")
        assert not org_rules.any_active(c, ask=True) and ("bot", "ops") not in usage_limits.nodes(c)


def test_caller_edits_do_not_reach_shared_inputs(company):
    with company.transaction() as c:
        seed(c)
    with company.read_transaction() as c:
        expected = hot(c)
        bot, rules, people, roster, active, _, _, matches, nodes, membership = hot(c)
        bot["slug"] = "changed"
        rules[RULE] = False
        people["people"][0]["primary_for"].clear()
        roster["people"].clear()
        active[0]["who"]["bots"].clear()
        matches[0]["who"]["bots"].clear()
        nodes[("bot", "ops")]["daily_usd"] = 20
        membership[1]["ops"].append("changed")
        assert hot(c) == expected
        shared = views.roster(c, shared=True)
        with pytest.raises(TypeError):
            shared["people"][0]["name"] = "Changed"
        with pytest.raises(TypeError):
            shared["people"].clear()
    with company.read_transaction() as c:
        assert hot(c) == expected and views.roster(c, shared=True) is shared


def test_missing_clock_reads_rows_directly_and_writer_never_publishes(company):
    with company.transaction() as c:
        seed(c)
        c.execute("DELETE FROM row_clock WHERE name IN ('org_rules','budget_nodes','people')")
    with company.read_transaction() as c:
        assert org_rules.any_active(c) and usage_limits.nodes(c) and groups._roster(c)["people"]
    with company.transaction() as c:
        c.execute("DELETE FROM org_rules WHERE id='check'")
        c.execute("DELETE FROM budget_nodes WHERE id='cap'")
        c.execute("UPDATE registry_metadata SET value='{}' WHERE key='people'")
        assert not org_rules.any_active(c) and ("bot", "ops") not in usage_limits.nodes(c)
        assert not views.roster(c)["people"]
        key = ("test-roster",)
        first = roster_clock.shared(c, key, object)
        assert roster_clock.shared(c, key, object) is first and key not in c.roster_rows


@pytest.mark.parametrize("bumped", [False, True], ids=["cold", "bumped"])
def test_writer_page_probe_leaves_the_whole_map_available(company, bumped):
    now = H.now()
    with company.transaction() as c:
        c.execute(
            "INSERT INTO bot_files(id,bot_id,scope,identity,title,kind,mime,locator,first_activity_at,last_activity_at) "
            "VALUES('outline','ops','bot','outline.html','Outline','page','text/html','outline.html',?,?)",
            (now, now),
        )
        c.execute("INSERT INTO pages(file_id,created_at,updated_at) VALUES('outline',?,?)", (now, now))
    if bumped:
        with company.read_transaction() as reader:
            assert "outline" in files.all_page_identities(reader)
    with company.transaction() as c:
        if bumped:
            c.execute("INSERT INTO page_identities(identity,file_id) VALUES('alias','outline')")
        else:
            assert "page_identities" not in c.row_cache.values
        assert files.page_identities(c, ["outline"]) == {"outline": {"outline"}}
        whole = dict(files.all_page_identities(c))
        assert whole["outline"] == {"outline"}
        if bumped:
            assert whole["alias"] == {"outline"}
        files.page_graph(c)


def test_completed_task_turn_through_mutate(api):
    machine = task_bot(api, lanes=True)
    task = new_task(api, "Prepare the outline")
    attempt = claim(api, machine)
    path = f"attempts/{attempt['id']}/"
    post(api, path + "started", {"thread_id": "outline"}, machine["token"])
    with api.app.state.store.read_transaction() as c:
        H.bots(c)
        hot(c)
    with traced(api) as seen:
        post(
            api, path + "complete", {"outcome": "completed", "text": "Outline ready.", "last_seq": 0}, machine["token"]
        )
    start = seen.index("SAVEPOINT domain_write")
    domain = seen[start : seen.index("RELEASE domain_write", start)]
    assert "SAVEPOINT finance_settle" in domain
    reads = [" ".join(s.lower().split()) for s in domain if s.lstrip().upper().startswith("SELECT")]
    assert not [
        sql
        for sql in reads
        if "from org_rules" in sql
        or "from budget_nodes" in sql
        or ("from registry_metadata" in sql and ("'rules'" in sql or "'people'" in sql))
    ]
    with api.app.state.store.read() as c:
        assert H.task(c, task["id"])["checkpoint"] == "Outline ready."
