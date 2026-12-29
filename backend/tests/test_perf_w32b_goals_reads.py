"""Wave 32B: the Goals reads take as many statements for five bots and their proposals as for two and one, and answer
what reading each owner, goal and proposal on its own answers."""

import json
from collections import Counter
from types import SimpleNamespace

import pytest

from backend import goal_routes as R
from backend import goals as G
from backend.store import H, Problem
from backend.tests.helpers import engine as X
from backend.tests.helpers.api import restrict
from backend.tests.helpers.goal_cards import filed_earlier
from backend.tests.helpers.task_privacy_reads import traced

ANA, BEN, CARA = "human:ana", "human:ben", "human:cara"
AT = "2026-01-10T10:00:00.000Z"
BOTS = ("ops", "cpo", "finance", "doc-updater", "product-design")


def identity(api, person):
    return api.app.state.store.settings.test_identities[person + "-test"]


def call(api, person, route, **args):
    """The route's own answer to `person`, before display names are added to it."""
    request = SimpleNamespace(state=SimpleNamespace(identity=identity(api, person)))
    return getattr(R, route)(request, deps=api.app.state.deps, **args)


def goal(c, owner, title, parent=None):
    return G.create(c, ANA, title, owner, parent)["id"]


def org(c):
    """Cara and every bot of BOTS report to Ben, whose own goal the bots' goals serve. Returns that goal."""
    roster = json.loads(c.execute("SELECT value FROM registry_metadata WHERE key='people'").fetchone()[0])
    for person in roster["people"]:
        if person["id"] == "cara":
            person["reports_to"] = "ben"
    c.execute("UPDATE registry_metadata SET value=? WHERE key='people'", (json.dumps(roster),))
    c.executemany("UPDATE bot_config SET reports_to=? WHERE bot=?", [(BEN, bot) for bot in BOTS])
    return goal(c, BEN, "Ship the stats page")


def work(c, bot):
    """Five open tasks of the bot's and a finished one, a task it filed for Ben, and four OKs it asked Ana for: one
    waiting, one she handed back with 'again', one answered and one withdrawn. Three wait on a person."""
    actor = "bot:" + bot
    H.status_set(c, actor, bot, state="idle", focus="Working")
    for ask in ("waiting", "again", "ok", "withdrawn", "none"):
        task = H.task_create(c, ANA, f"{ask} {bot}", "Details.", actor, lint=False, private=False)["id"]
        if ask == "none":
            continue
        asked = X.ok_ask(c, task, actor, ANA, "OK it?")["requirement_id"]
        if ask == "withdrawn":
            c.execute("UPDATE requirements SET withdrawn_at=? WHERE id=?", (AT, asked))
        elif ask != "waiting":
            c.execute(
                "INSERT INTO answers(id,visit_id,requirement_id,by_id,answer,created_at) "
                "SELECT 'answer-' || id, visit_id, id, ?, ?, ? FROM requirements WHERE id=?",
                (ANA, ask, AT, asked),
            )
    H.task_create(c, actor, f"For Ben {bot}", "Details.", BEN, lint=False, private=False)
    done = H.task_create(c, ANA, f"Finished {bot}", "Details.", actor, lint=False, private=False)["id"]
    H.task_done(c, H.TICO_ACTOR, done, "Finished.")
    # The stored counts are out of date: only counting now gives the live ones.
    c.execute("UPDATE bot_status SET open_tasks=99, needs_human=99 WHERE bot=?", (bot,))


def staffed(c, root, bots):
    """Each bot at work, with a goal under `root` and one waiting suggestion on it."""
    for bot in bots:
        work(c, bot)
        gid = goal(c, "bot:" + bot, f"Goal of {bot}", root)
        G.propose(c, "bot:ops", "goal_wording", gid, {"title": f"Clearer {bot}", "body": ""}, "Vague.")


def company(c):
    """Goals of the company, people, bots, a bot Cara may not read and owners who are gone; suggestions on them."""
    top = goal(c, G.COMPANY, "Grow")
    root = org(c)
    staffed(c, root, BOTS[:3])
    restrict(c, "inbox", people=["ana", "ben"])
    c.execute("DELETE FROM bot_status WHERE bot='finance'")
    c.execute("UPDATE bots SET display_name='Ops Bot' WHERE id='ops'")
    c.execute("UPDATE humans SET name='Ben Q' WHERE id='ben'")
    ids = {
        "top": top,
        "root": root,
        "ana": goal(c, ANA, "Raise activation", top),
        "cara": goal(c, CARA, "Answer support", root),
    }
    ids["inbox"] = goal(c, "bot:inbox", "Close the NDAs", ids["cara"])
    ids["under_inbox"] = goal(c, CARA, "Read the NDAs", ids["inbox"])
    ids["finished"] = goal(c, CARA, "Old support goal", root)
    ids["second"] = goal(c, "bot:ops", "Second goal of ops", root)
    goal(c, "bot:gone", "A bot that is gone's")
    goal(c, "human:gone", "A person who is gone's")
    c.execute("UPDATE goals SET status='done' WHERE id=?", (ids["finished"],))
    c.execute("UPDATE goals SET rank=-5 WHERE id=?", (ids["second"],))  # above the goal ops had first
    task = H.task_create(c, ANA, "On the goal", "Details.", "bot:ops", lint=False, private=False)["id"]
    c.execute("UPDATE tasks SET goal_id=? WHERE id=?", (ids["root"], task))
    G.checkin_add(c, BEN, root, "On it.", "on_track")
    for key in ("ana", "cara", "inbox", "under_inbox"):
        ids["p_" + key] = G.propose(c, "bot:cpo", "flag", ids[key], {"issue": "vague"}, "Vague.")["id"]
    with filed_earlier():
        ids["p_why"] = G.propose(c, "bot:cpo", "goal_why", root, {"why": "It is what owners ask for."}, "Vision.")["id"]
    for key, by, note in (("ana", ANA, "Not now"), ("root", BEN, ""), ("inbox", ANA, "Inbox only")):
        no = G.propose(c, "bot:cpo", "goal_wording", ids[key], {"title": "Turned down " + key}, "Vague.")["id"]
        c.execute(
            "UPDATE goal_proposals SET status='rejected', decided_by=?, decided_at=?, decision_note=? WHERE id=?",
            (by, AT, note, no),
        )
        ids["no_" + key] = no
    # A suggestion whose goal is not there, and one about no goal.
    c.executemany(
        "INSERT INTO goal_proposals(id,kind,goal_id,proposed_by,proposed_at) VALUES(?,'flag',?,'bot:cpo',?)",
        [("p-lost", "no-such-goal", AT), ("p-none", None, AT)],
    )
    return ids


@pytest.fixture
def seeded(api):
    with api.app.state.store.transaction() as c:
        ids = company(c)
    return SimpleNamespace(api=api, ids=ids, store=api.app.state.store, auth=api.app.state.auth)


@pytest.mark.parametrize("person", ["ana", "ben", "cara"])
def test_the_tree_shows_each_owner_goal_and_suggestion_as_read_on_its_own(seeded, person):
    out, who, auth = call(seeded.api, person, "goals_tree"), identity(seeded.api, person), seeded.auth
    with seeded.store.read_transaction() as c:
        hidden = R._hidden_owners(c, auth, who)
        rows = [g for g in G.goals(c) if g["owner_id"] not in hidden]
        assert [g["id"] for g in out["goals"]] == [g["id"] for g in rows]
        for shown, row in zip(out["goals"], rows, strict=True):
            assert {k: shown[k] for k in row} == row
            assert shown["may_edit"] is R._may_colour(c, who, row), row["title"]
        assert list(out["owners"]) == list(dict.fromkeys(g["owner_id"] for g in rows))
        for owner, shown in out["owners"].items():
            if H.is_bot(owner):
                assert shown["status"] == H.status_live(c, H.actor_id(owner)), owner
        visible = {g["id"] for g in rows}
        assert out["proposals"] == [
            {**p, "card": G.card(c, p, hidden), "may_decide": R._decider(c, auth, who, p)}
            for p in G.proposals(c, "pending")
            if not p["goal_id"] or p["goal_id"] in visible
        ]
    assert {p["may_decide"] for p in out["proposals"]} == {True, False}
    owners = out["owners"]
    ops = owners["bot:ops"]
    # The five asked of it and the one on Ben's goal; the task for Ben, the OK waiting and the one sent 'again'.
    assert (ops["name"], ops["status"]["open_tasks"], ops["status"]["needs_human"]) == ("Ops Bot", 6, 3)
    assert (owners["bot:finance"]["name"], owners["bot:finance"]["status"]) == ("finance", None)
    assert owners["bot:gone"] == {"kind": "bot", "id": "gone", "name": "gone", "status": None}
    assert owners[BEN] == {"kind": "person", "id": "ben", "name": "Ben Q"}
    assert owners["human:gone"]["name"] == "gone" and owners[G.COMPANY]["kind"] == "company"
    root = next(g for g in out["goals"] if g["id"] == seeded.ids["root"])
    assert (root["open_tasks"], root["checkin"]["body"]) == (1, "On it.")
    assert ("bot:inbox" in owners) is (person != "cara")


@pytest.mark.parametrize("person", ["ana", "ben", "cara"])
def test_suggestions_are_listed_as_read_one_at_a_time_and_a_hidden_bots_are_left_out(seeded, person):
    api, ids, auth, who = seeded.api, seeded.ids, seeded.auth, identity(seeded.api, person)
    listed = {status: call(api, person, "proposal_list", status=status)["proposals"] for status in ("pending", "all")}
    items = call(api, person, "goals_needs_you")["items"]
    with seeded.store.read_transaction() as c:
        hidden = R._hidden_owners(c, auth, who)

        def one_at_a_time(status):
            for p in G.proposals(c, status):
                row = G.goal(c, p["goal_id"]) if p["goal_id"] else None
                if not (row and row["owner_id"] in hidden):
                    yield p, row

        for status, got in listed.items():
            assert got == [
                {
                    **R._reason_view(c, who, p, hidden),
                    "goal_title": row and row["title"],
                    "card": G.card(c, p, hidden),
                    "may_decide": R._decider(c, auth, who, p),
                }
                for p, row in one_at_a_time(None if status == "all" else status)
            ]
        assert items == [
            R._need(c, p, row, G.card(c, p, hidden))
            for p, row in one_at_a_time("pending")
            if p["kind"] != "goal_why" and R._decider(c, auth, who, p)
        ]
    every = {p["id"]: p for p in listed["all"]}
    asked = {i["subject"]["id"] for i in items}
    assert every["p-lost"]["may_decide"] is every["p-none"]["may_decide"] is False
    assert ids["p_why"] not in asked and ids["p_cara"] in asked
    assert (ids["p_ana"] in asked) is (person == "ana")
    # Ben owns the goal these serve, though no suggestion is about that one in this list.
    assert every[ids["no_root"]]["may_reason"] is (person == "ben")
    if person == "cara":  # she owns the goal the inbox bot's serves, and still reads nothing of the inbox bot's
        assert not {ids["p_inbox"], ids["no_inbox"]} & (every.keys() | asked)
    else:
        assert every[ids["no_inbox"]]["decision_note"] == "Inbox only"


def test_a_goal_list_keeps_the_reports_in_chart_order_and_leaves_out_a_hidden_bots(seeded):
    api, ids = seeded.api, seeded.ids
    out = call(api, "ben", "goals_list")
    with seeded.store.read_transaction() as c:
        reports = G.reports_of(BEN, *R.org_shape(c), True)
        assert out["reports"] == [g for r in reports for g in G.goals(c, owner=r, live_only=True)]
    assert [g["id"] for g in out["goals"]] == [ids["root"]]
    # People come before bots on the chart, a bot's goals keep their own order, and a finished goal is left out.
    assert [g["id"] for g in out["reports"][:2]] == [ids["cara"], ids["under_inbox"]]
    assert [g["title"] for g in out["reports"] if g["owner_id"] == "bot:ops"] == ["Second goal of ops", "Goal of ops"]

    for owner, whole, seen in (("ana", "reports", "goals"), ("cara", "chain", "goals")):
        mine, hers = (call(api, person, "goals_list", owner=owner) for person in ("ana", "cara"))
        assert ids["inbox"] in {g["id"] for g in mine[whole]}
        assert mine[whole] != hers[whole] == [g for g in mine[whole] if g["owner_id"] != "bot:inbox"]
        assert mine[seen] == hers[seen]
    assert "bot:inbox" not in {g["owner_id"] for g in call(api, "cara", "goals_list", all=True)["goals"]}


def test_a_goals_page_reads_as_before_and_a_hidden_bots_is_not_found(seeded):
    out = call(seeded.api, "cara", "goal_show", gid=seeded.ids["under_inbox"])["goal"]
    assert (out["title"], [g["id"] for g in out["chain"]][0]) == ("Read the NDAs", seeded.ids["inbox"])
    assert [p["id"] for p in out["proposals"]] == [seeded.ids["p_under_inbox"]]
    with pytest.raises(Problem, match="Unknown goal"):
        call(seeded.api, "cara", "goal_show", gid=seeded.ids["inbox"])


READS = ("goals_tree", "goals_list", "goals_needs_you", "proposal_list")


def test_more_bots_and_suggestions_take_no_more_statements(api):
    store = api.app.state.store

    def measured():
        out = {}
        for person in ("ana", "ben"):
            for route in READS:
                call(api, person, route)  # what the server keeps between requests is read now
                out[person, route] = traced(api, lambda: call(api, person, route))
        return out

    with store.transaction() as c:
        root = org(c)
        staffed(c, root, BOTS[:2])
        c.execute(
            "UPDATE goal_proposals SET status='rejected' WHERE goal_id=(SELECT id FROM goals WHERE owner_id=?)",
            ("bot:cpo",),
        )
    few = measured()
    with store.transaction() as c:
        staffed(c, root, BOTS[2:])
    many = measured()

    assert [len(m["ben", "proposal_list"][0]["proposals"]) for m in (few, many)] == [1, 4]
    assert len(many["ben", "goals_list"][0]["reports"]) == len(BOTS)
    assert all(p["may_decide"] for p in many["ben", "proposal_list"][0]["proposals"])
    for key, (_, statements) in many.items():
        kinds = [Counter(sql.partition(" IN (")[0][:120] for sql in seen) for seen in (few[key][1], statements)]
        assert len(statements) == len(few[key][1]), (key, kinds[1] - kinds[0])
    reads = lambda key, table: sum(table in sql for sql in many[key][1])
    for person in ("ana", "ben"):
        tree = person, "goals_tree"
        assert [reads(tree, t) for t in ("FROM bot_status", "FROM requirements r", "FROM goals ")] == [1, 1, 1]
    # The suggestions' goals together, then for Ben the goals those serve.
    for route in ("goals_needs_you", "proposal_list"):
        assert (reads(("ana", route), "FROM goals "), reads(("ben", route), "FROM goals ")) == (1, 2)
    # Ben's own goals, the chain above his one goal, and all his reports' goals together.
    assert reads(("ben", "goals_list"), "FROM goals ") == 3
