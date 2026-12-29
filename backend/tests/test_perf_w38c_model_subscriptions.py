"""Wave 38C: the plan list reads who loses a provider, its holds and its people together, in one snapshot, and answers
what reading each plan on its own does."""

import pytest

from backend import agent_subscriptions as paid_by
from backend import login_holds
from backend import model_subscriptions as MS
from backend.store import H
from backend.tests.helpers.api import get, post, restrict, unrelated_task_managers
from backend.tests.helpers.task_privacy_reads import traced

AT = "2026-01-10T10:00:00.000Z"
ANA, BEN, CARA = "human:ana", "human:ben", "human:cara"
PATH = "model-subscriptions"
MASKED = "The provider refused it"


def plan(c, sid, kind, owner="", **fields):
    row = {
        "id": sid,
        "name": sid,
        "kind": kind,
        "sealed": "",
        "preview": f"{sid}@acme.example",
        "added_by": owner or ANA,
        "owner_id": owner,
        "created_at": AT,
        "updated_at": AT,
        **fields,
    }
    c.execute(f"INSERT INTO model_subscriptions({','.join(row)}) VALUES({','.join('?' * len(row))})", [*row.values()])
    return row


def pick(c, bot, runtime, sid="", person=""):
    bot = H.resolve_bot(c, bot)["id"]
    c.execute(
        "INSERT INTO agent_subscriptions(bot,runtime,kind,person,subscription_id,set_by,updated_at) "
        "VALUES(?,?,?,?,?,?,?)",
        (bot, runtime, "pool" if person else "plan", person, sid, ANA, AT),
    )
    return bot


def bots(api, *slugs):
    for slug in slugs:
        post(api, "bots", {"slug": slug, "display_name": slug.title(), "status": "active"})
    with api.app.state.store.transaction() as c:
        c.execute("DELETE FROM agent_subscriptions")  # only the picks a test makes


def past_due(c, sid):
    login_holds.record(c, "", login_holds.subscription_login(sid), "claude", H.now(), error="Your payment is past due")


def test_the_picks_a_removal_takes_are_the_same_read_together(api):
    bots(api, "pooled", "shared", "keyed", "old", "other")
    with api.app.state.store.transaction() as c:
        old = H.resolve_bot(c, "old")["id"]
        c.execute("UPDATE bots SET state='archived' WHERE id=?", (old,))
        subs = [
            plan(c, "solo", "claude_token", ANA),
            plan(c, "own-key", "anthropic_key", ANA),  # an API key keeps no pool going
            plan(c, "ben-1", "claude_token", BEN),
            plan(c, "ben-2", "claude_login", BEN),  # another kind of the same tool does
            plan(c, "ben-codex", "codex_login", BEN),
            plan(c, "cara-1", "codex_login", CARA),
            plan(c, "company-key", "anthropic_key"),
            plan(c, "retired", "meta_key", ANA),
            plan(c, "unpicked", "openai_key"),
        ]
        plan(c, "cara-2", "codex_login", CARA)  # not asked about, and still the pool's
        gone = {"id": "gone", "kind": "claude_token", "owner_id": CARA}
        pooled = pick(c, "pooled", "claude", person=ANA)
        pick(c, "old", "claude", person=ANA)
        shared = pick(c, "shared", "claude", person=BEN)
        pick(c, "shared", "codex", person=BEN)
        pick(c, "pooled", "codex", person=CARA)
        keyed = pick(c, "keyed", "claude", "company-key")
        pick(c, "keyed", "musecode", "retired")
        pick(c, "old", "codex", "ben-codex")
        other = pick(c, "other", "claude", "ben-1")
        pick(c, "other", "codex", person=ANA)  # Ana's pool for a tool she has no plan of
    with api.app.state.store.read_transaction() as c:
        found = paid_by.for_removal_map(c, [*subs, gone])
        assert found == {sub["id"]: paid_by.for_removal(c, sub) for sub in [*subs, gone]}
        assert paid_by.for_removal_map(c, []) == {}
    assert found == {
        "solo": sorted([(pooled, "claude"), (old, "claude")]),
        "own-key": [],
        "ben-1": [(other, "claude")],
        "ben-2": [],
        "ben-codex": sorted([(old, "codex"), (shared, "codex")]),
        "cara-1": [],
        "company-key": [(keyed, "claude")],
        "retired": [(keyed, "musecode")],
        "unpicked": [],
        "gone": [],
    }


@pytest.fixture
def pools(api):
    """Ana's key and Cara's plan, held for its payment, which one agent Cara reads and one she does not both pick."""
    bots(api, "open", "hidden", "keyed")
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE humans SET name='Casey' WHERE id='cara'")
        plan(c, "plan", "claude_token", CARA, added_by="human:gone", status="needs_reconnect", status_detail="No: cara")
        plan(c, "key", "anthropic_key", ANA, status_detail="No: ana")
        plan(c, "left", "openai_key", "human:gone")
        found = {
            "open": pick(c, "open", "claude", person=CARA),
            "hidden": pick(c, "hidden", "claude", person=CARA),
            "keyed": pick(c, "keyed", "claude", "key"),
        }
        unrelated_task_managers(c, found["hidden"])
        restrict(c, found["hidden"], see={"everyone": True}, read={"people": ["ana"]})
        past_due(c, "plan")
    return found


def test_the_list_answers_as_reading_each_plan_does(api, pools):
    seen = {token: {s["id"]: s for s in get(api, PATH, token)["subscriptions"]} for token in ("ana-test", "cara-test")}
    with api.app.state.store.read() as c:  # outside a snapshot each plan's holds and people are read on their own
        alone = {sid: MS.view(c, MS.row(c, sid)) for sid in ("plan", "key", "left")}
        assert {sid: MS.problem(c, MS.row(c, sid)) for sid in alone} == {
            "plan": "Payment past due",
            "key": "",
            "left": "",
        }
    ana, cara = seen["ana-test"], seen["cara-test"]
    for sid, view in alone.items():
        assert {k: ana[sid][k] for k in view} == view
        hidden = {} if sid == "plan" else {"preview": "", "status_detail": view["status_detail"] and MASKED}
        assert {k: cara[sid][k] for k in view} == view | hidden
    assert cara["plan"]["owner_name"] == "Casey" and cara["plan"]["added_by_name"] == "A teammate"

    def rows(listed, *fields):
        return {sid: tuple(s[f] for f in fields) for sid, s in listed.items()}

    rights = ("can_remove", "can_assign", "removal_agents")
    assert rows(ana, *rights) == {"plan": (True, True, 2), "key": (True, True, 1), "left": (True, False, 0)}
    assert rows({"plan": cara["plan"]}, *rights) == {"plan": (True, True, 1)}
    for sid in ("key", "left"):
        assert not cara[sid]["can_remove"] and not cara[sid]["can_assign"] and "removal_agents" not in cara[sid]
    assert {a["id"] for a in ana["plan"]["agents"]} == {pools["open"], pools["hidden"]}
    assert {a["id"] for a in cara["plan"]["agents"]} == {pools["open"]}


def test_more_plans_take_no_more_statements(api):
    bots(api, *(f"agent-{n}" for n in range(6)))
    store, made, counts = api.app.state.store, 0, []
    for each in (2, 6):
        with store.transaction() as c:
            for n in range(made, each):
                owner = f"human:owner-{n}"
                c.execute(
                    "INSERT INTO humans(id,name,email) VALUES(?,?,?)",
                    (f"owner-{n}", f"Owner {n}", f"owner-{n}@acme.example"),
                )
                if n % 2:
                    plan(c, f"sub-{n}", "anthropic_key", owner)
                    pick(c, f"agent-{n}", "claude", f"sub-{n}")
                else:
                    plan(c, f"sub-{n}", "claude_token", owner)
                    pick(c, f"agent-{n}", "claude", person=owner)
            if not made:
                past_due(c, "sub-0")
        made = each
        get(api, PATH)  # fills what later snapshots share
        listed, seen = traced(api, lambda: get(api, PATH)["subscriptions"])
        assert [(s["id"], s["owner_name"], s["can_assign"], s["removal_agents"], s["problem"]) for s in listed] == [
            (f"sub-{n}", f"Owner {n}", True, 1, "" if n else "Payment past due") for n in range(each)
        ]
        tables = ("agent_subscriptions", "model_subscriptions", "holds", "humans")
        counts.append({"all": len(seen)} | {t: len([s for s in seen if f"FROM {t}" in s]) for t in tables})
        assert not [s for s in seen if "FROM humans WHERE id='owner-" in s]
        assert len([s for s in seen if "FROM holds" in s]) == 1
    assert counts[0] == counts[1]


def test_a_list_is_one_snapshot(api, pools, monkeypatch):
    listed = MS.listed

    def then_unpicked(c, settings):
        found = listed(c, settings)
        with api.app.state.store.transaction() as other:
            other.execute("DELETE FROM agent_subscriptions")
        return found

    with monkeypatch.context() as patched:
        patched.setattr(MS, "listed", then_unpicked)
        [plan_row] = [s for s in get(api, PATH)["subscriptions"] if s["id"] == "plan"]
    assert len(plan_row["agents"]) == plan_row["removal_agents"] == 2
