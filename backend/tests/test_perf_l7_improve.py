"""Compare the Improve GET with individual reads, including the task route's privacy check for every source."""

import json
from collections import Counter
from dataclasses import replace

from backend import bot_settings, improve
from backend.store import H
from backend.tests.helpers import engine
from backend.tests.helpers.api import as_member, get, restrict
from backend.tests.helpers.improve import setup
from backend.tests.helpers.task_privacy_reads import traced

VIEWERS = ("ana-test", "ben-test", "cara-test")


def _item(c, key, obj, target, refs=(), actor=None, **change):
    bot = obj == "setting"
    now = H.now()
    c.execute(
        "INSERT INTO improve_items(id,scope_kind,node_kind,node_id,object,op,title,source_refs,change,fingerprint,"
        "status,decided_by,decided_at,created_at,undo) VALUES(?,'company',?,?,?,'update',?,?,?,?,?,?,?,?,?)",
        (
            key,
            "bot" if bot else "company",
            target if bot else "",
            obj,
            key,
            json.dumps(refs),
            json.dumps(dict(change, target=target)),
            key,
            "applied" if actor else "pending",
            actor,
            now if actor else None,
            now,
            json.dumps({"before": "saved"}),
        ),
    )


def _seed(api):
    setup(api)
    as_member(api, "ben@acme.example")
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_config SET reports_to='human:ben' WHERE bot='finance'")
        restrict(c, "finance", people=["ana"])
        bot_settings.update(c, "ops", {"turns_at_once": None, "output_style": "brief", "verbosity": "low"})
        _item(c, "restricted", "setting", "finance", field="verbosity", value="high")
        _item(c, "limit", "setting", "ops", field="turns_at_once", value=2)
        _item(c, "style", "setting", "ops", field="output_style", value="long")
        for obj in ("org_rule", "stage_rule", "doc"):
            _item(c, "missing-" + obj, obj, "gone")
        for i, actor in enumerate(
            ("bot:ops", "human:ana", "system", "human:gone", "bot:gone", H.TICO_ACTOR, "bot:" + H.TICO_ACTOR)
        ):
            _item(c, f"history-{i}", "doc", "gone", actor=actor)
        now = H.now()
        c.execute(
            "INSERT INTO stage_rules(id,name,event,then_do,created_by,created_at,updated_at,target_id) "
            "VALUES('personal','Monitor','entered','block','human:ana',?,?,'source-0')",
            (now, now),
        )
        _item(c, "monitor", "stage_rule", "personal")
        c.execute(
            "INSERT INTO improve_briefs(id,title,item_ids,asked_to,created_at,expires_at) "
            """VALUES('mixed','Restricted brief','["restricted","style"]','human:ana',?,?)""",
            (now, now),
        )


def _grow(api, start, stop):
    with api.app.state.store.transaction() as c:
        now = H.now()
        for n in range(start, stop):
            engine.pipeline(c, f"p{n}", f"Work {n}", stages=({"name": "Start", "owner": "bot:ops"}, {"name": "Check"}))
            c.execute(
                "INSERT INTO org_rules(id,kind,text,who,with_scope,where_terms,if_broken,status,suggested_by,"
                "version,created_at,updated_at) VALUES(?,'internal',?,'{}','{}','[]','warn','active','human:ana',1,?,?)",
                (f"r{n}", f"Rule {n}", now, now),
            )
            c.execute(
                "INSERT INTO stage_rules(id,name,stages,event,then_do,cond,created_by,created_at,updated_at) "
                """VALUES(?,?,'["sales-qualify"]','bot_snoozes','block','{"snooze_hours_over":48}','human:ana',?,?)""",
                (f"s{n}", f"Timeout {n}", now, now),
            )
            doc = api.app.state.docs.insert(c, "human:ana", f"Guide {n}", "é" * (improve.DIFF_CHARS + n))["id"]
            targets = {"org_rule": f"r{n}", "stage_rule": f"s{n}", "doc": doc, "setting": "ops"}
            for j, (obj, target) in enumerate(targets.items()):
                refs = []
                for k in range(10):
                    tid = f"source-{40 * n + 10 * j + k}"
                    c.execute(
                        "INSERT INTO tasks(id,title,body,requester_id,owner_id,private,created_at,updated_at) "
                        "VALUES(?,?,?,'human:ana',?,?,?,?)",
                        (tid, tid, f"Details {tid}", "bot:finance" if k == 1 else "bot:ops", int(k == 0), now, now),
                    )
                    refs.append("task:" + tid)
                _item(c, f"{obj}-{n}", obj, target, refs, field="verbosity", value="high")
            c.execute(
                "INSERT INTO improve_briefs(id,title,item_ids,asked_to,status,decided_by,notes,decided_at,created_at,"
                "expires_at) VALUES(?,?,?,'human:ben','approved','bot:ops','private note',?,?,?)",
                (f"b{n}", f"Brief {n}", json.dumps([f"doc-{n}"]), now, now, now),
            )


def _nodes(c, seen, items):
    """Read each pipeline separately in the original chart order."""
    counts = Counter((i["node_kind"], i["node_id"], i["status"]) for i in items)
    nodes = []

    def add(kind, key, name, parents):
        nodes.append(
            dict(
                kind=kind,
                id=key,
                name=name,
                parents=parents,
                pending=counts[kind, key, "pending"],
                applied=counts[kind, key, "applied"],
            )
        )

    add("company", "", "Company", [])
    placed = {}
    for p in improve.shared_pipelines(c):
        add("pipeline", p["id"], p["name"], ["company:"])
        for s in c.execute(
            "SELECT * FROM stages WHERE pipeline_id=? AND kind='work' AND retired_at IS NULL ORDER BY position,id",
            (p["id"],),
        ):
            add("stage", s["id"], s["name"], ["pipeline:" + p["id"]])
            if (s["owner"] or "").startswith("bot:"):
                placed.setdefault(s["owner"][4:], []).append("stage:" + s["id"])
    if seen - placed.keys():
        add("group", "bots", "Agents", ["company:"])
    for b in c.execute("SELECT * FROM bots ORDER BY display_name,id"):
        if b["id"] in seen:
            add("bot", b["id"], b["display_name"] or b["id"], placed.get(b["id"], ["group:bots"]))
    return nodes


def _individual_reads(api, token):
    state = api.app.state
    auth, sa = state.auth, state.improve_services.settings_admin
    who = auth.settings.test_identities[token]
    with state.store.read() as c:
        active = [r[0] for r in c.execute("SELECT id FROM bots WHERE state NOT IN ('archived','planned')")]
        levels = auth.bot_accesses(c, who, active)
        rows = [
            improve._row(r)
            for r in c.execute(
                "SELECT * FROM improve_items ORDER BY status='pending', COALESCE(decided_at, created_at) DESC, id"
            )
        ]
        rows = [r for r in rows if improve._shown(r, levels)]
        visible = {r["id"] for r in rows}
        briefs = [improve._brief_row(r) for r in c.execute("SELECT * FROM improve_briefs ORDER BY created_at DESC,id")]
        briefs = [b for b in briefs if set(b["item_ids"]) <= visible]
        owners = {i: b["id"] for b in reversed(briefs) for i in b["item_ids"]}
        memo = {}
        items = [dict(improve.item_view(c, auth, who, sa, r, memo), brief_id=owners.get(r["id"])) for r in rows]
        return {
            "nodes": _nodes(c, {b for b in active if levels[b]["see"]}, items),
            "items": items,
            "pending": sum(i["status"] == "pending" for i in items),
            "applied": sum(i["status"] == "applied" for i in items),
            "can_decide": who.is_person_self(),
            "briefs": [
                improve.brief_view(c, b, notes=auth.bot_admin(who) or who.actor == b["asked_to"]) for b in briefs
            ],
            **improve.settings_view(c),
        }


def test_improve_graph_matches_individual_reads_with_bounded_sql(api):
    _seed(api)
    counts = {}
    for start, stop in ((0, 1), (1, 10)):
        _grow(api, start, stop)
        for token in VIEWERS:
            expected = _individual_reads(api, token)
            result, sql = traced(api, lambda: get(api, "improve", token))
            counts[token, stop] = len(sql)
            print(token, stop * 40, "refs:", len(sql), "statements")
            assert result == expected
            items = {i["id"]: i for i in result["items"]}
            assert items["doc-0"]["diff"]["before"] == "é" * improve.DIFF_CHARS
            if stop > 1:
                assert items["doc-1"]["diff"]["before"] == "é" * improve.DIFF_CHARS + "\n(cut: longer than this)"
            assert items["monitor"]["diff"]["before"] is None
            assert items["limit"]["diff"]["before"] is None
            assert items["style"]["diff"]["before"] == "brief"
            assert items["setting-0"]["diff"]["before"] == "low"
            if token == "cara-test":
                assert "restricted" not in items and "mixed" not in {b["id"] for b in result["briefs"]}
                assert all(b["notes"] is None for b in result["briefs"])
                for k, source in enumerate(items["org_rule-0"]["sources"][:2]):
                    assert source == {"ref": f"task:source-{k}", "title": None, "excerpt": None, "hidden": True}
                assert not items["org_rule-0"]["sources"][2]["hidden"]
            else:
                assert "restricted" in items and items["style"]["brief_id"] == "mixed"
    for token in VIEWERS:
        assert 0 < counts[token, 10] <= 25, counts
        assert counts[token, 10] <= counts[token, 1] + 1, counts


def test_private_source_follows_manager_credentials_and_missing_config_has_no_value(api):
    _seed(api)
    state = api.app.state
    manager = state.auth.settings.test_identities["ben-test"]
    assert not state.auth.bot_admin(manager)
    state.auth.settings.test_identities["ben-browser"] = replace(manager, via_proxy=True, direct_human=True)
    with state.store.transaction() as c:
        c.execute("DELETE FROM improve_briefs")
        c.execute("DELETE FROM bot_config WHERE bot='ops'")
        c.execute("UPDATE bots SET display_name=NULL WHERE id='ops'")
        bot_settings.update(c, "finance", {"turns_at_once": 3})
        c.execute(
            "INSERT INTO tasks(id,title,body,requester_id,owner_id,private,created_at,updated_at) "
            "VALUES('private','Private','Only for readers','human:ana','bot:finance',1,?,?)",
            (H.now(), H.now()),
        )
        _item(c, "turns", "setting", "finance", ["task:private", "task:gone"], field="turns_at_once", value=2)
    for token in ("ben-browser", "ben-test"):
        graph = get(api, "improve", token)
        assert graph == _individual_reads(api, token)
        items = {i["id"]: i for i in graph["items"]}
        assert items["style"]["diff"]["before"] is None
        assert items["turns"]["diff"]["before"] == 3
        private, missing = items["turns"]["sources"]
        assert private["hidden"] == (token == "ben-test")
        assert missing["hidden"]
