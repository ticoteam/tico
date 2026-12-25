"""A task's run, tree, links and readers are answered without reading its tags, and a page of contacts checks all its
owners together, with the answer each reader gets unchanged."""

import json
from types import SimpleNamespace
from typing import Any

import pytest

from backend import task_relations as TR
from backend.auth import NOBODY, Identity
from backend.entities import routes as ER
from backend.entities import store as ES
from backend.store import H
from backend.tests.helpers.agent_ops_parity import act
from backend.tests.helpers.api import get, post, put, restrict, unrelated_task_managers
from backend.tests.helpers.member_bots import agent_ops, turn  # noqa: F401  (fixture)
from backend.tests.helpers.task_privacy_reads import traced
from backend.tests.helpers.tasks_board import bot_token

ANA, BEN, CARA, OPS = "human:ana", "human:ben", "human:cara", "bot:ops"
VIEWERS = {
    "ana": Identity(ANA, "owner", "ana@acme.example"),
    "cara": Identity(CARA, "human", "cara@acme.example"),
    "ops": Identity(OPS, "bot"),
}


def tagged(api, tid):
    """The task `tid` with one tag, so a read of its tags has something to find."""
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO tags(id,key,label,created_at,updated_at) VALUES(?,?,?,?,?)",
            ("tag-" + tid, "tag-" + tid, "Tag", H.now(), H.now()),
        )
        c.execute("INSERT INTO task_tags(task_id,tag_id) VALUES(?,?)", (tid, "tag-" + tid))
    return tid


def untagged(api, request):
    """What `request` answers, once it is seen to read no task's tags."""
    answer, statements = traced(api, request)
    assert statements
    assert [s for s in statements if "task_tags" in s] == []
    return answer


def private_task(api):
    with api.app.state.store.transaction() as c:
        tid = H.task_create(c, BEN, "Payroll review", "Body", BEN, private=True, lint=False)["id"]
        unrelated_task_managers(c)  # an agent added as a reader brings no manager of its own
    return tagged(api, tid)


def test_a_tasks_run_is_the_one_its_page_shows_and_reads_no_tags(api):
    tid = tagged(api, post(api, "tasks", {"owner": "ops", "title": "Keep notes", "body": "Please."})["id"])
    shown = get(api, f"tasks/{tid}")["execution"]
    assert shown["state"] == "queued"
    path = f"tasks/{tid}/execution"
    assert get(api, path) == get(api, path + "?agent=ops") == {"execution": shown}
    assert get(api, path + "?agent=finance") == {"execution": None}
    assert get(api, f"tasks/{private_task(api)}/execution", token="cara-test", expected=404)
    assert untagged(api, lambda: get(api, path)) == {"execution": shown}


def test_a_tasks_tree_and_links_are_its_readers_and_read_no_tags(api):
    top, below, hidden = (
        post(api, "tasks", {"owner": "ops", "title": title, "body": "Please."})["id"]
        for title in ("Top", "Below", "Hidden")
    )
    with api.app.state.store.transaction() as c:
        for child in (below, hidden):
            TR._insert(c, H.TICO_ACTOR, child, top, "parent", H.now())
        c.execute("UPDATE tasks SET private=1,visibility='private' WHERE id=?", (hidden,))
    for tid in (top, below, hidden):
        tagged(api, tid)
    post(api, f"tasks/{top}/links", {"url": "https://docs.acme.example/launch", "title": "Doc"})

    def tree(token):
        return {node["title"] for node in get(api, f"tasks/{top}/tree", token=token)}

    assert (tree("ana-test"), tree("cara-test")) == ({"Below", "Hidden"}, {"Below"})
    links = get(api, f"tasks/{top}/links", token="cara-test")["links"]
    assert [link["url"] for link in links] == ["https://docs.acme.example/launch"]
    for part in ("tree", "links"):
        assert get(api, f"tasks/{hidden}/{part}", token="cara-test", expected=404)
    assert untagged(api, lambda: tree("cara-test")) == {"Below"}
    assert untagged(api, lambda: get(api, f"tasks/{top}/links", token="cara-test"))["links"] == links


def test_a_change_of_readers_answers_the_list_as_it_is_now_and_reads_no_tags(api):
    tid = private_task(api)
    path = f"tasks/{tid}/readers"

    def answer(*readers):
        return {
            "private": True,
            "requester_id": BEN,
            "owner_id": BEN,
            "assignee_id": assignee,
            "readers": list(readers),
            "shared_with": list(readers),
        }

    with api.app.state.store.read() as c:
        assignee = c.execute("SELECT assignee_id FROM tasks WHERE id=?", (tid,)).fetchone()[0]
    assert get(api, path, token="ben-test") == answer()
    assert get(api, path, token="cara-test", expected=404)
    assert post(api, path, {"add": ["cara"]}, "cara-test", expected=404)
    # Each answer is read after its own write: never the row the access check read before it.
    assert post(api, path, {"add": ["cara"]}, "ben-test") == answer(CARA)
    assert get(api, path, token="cara-test") == answer(CARA)
    assert put(api, path, {"readers": ["bot:cpo", "bot:ops"]}, "ben-test") == answer("bot:cpo", OPS)
    assert get(api, path, token="cara-test", expected=404)
    assert post(api, path, {"remove": ["bot:cpo"]}, "ben-test") == answer(OPS)
    assert untagged(api, lambda: get(api, path, token="ben-test")) == answer(OPS)
    assert untagged(api, lambda: post(api, path, {"add": ["cara"]}, "ben-test")) == answer(OPS, CARA)


def test_a_company_tasks_readers_stay_everyone_and_read_no_tags(api):
    tid = tagged(api, post(api, "tasks", {"owner": "ops", "title": "Keep notes", "body": "Please."})["id"])
    path = f"tasks/{tid}/readers"
    shown = {
        "private": False,
        "requester_id": ANA,
        "owner_id": OPS,
        "assignee_id": None,
        "readers": [],
        "shared_with": [],
    }
    assert get(api, path) == shown
    changed = shown | {"note": "company task: visible to all"}
    assert post(api, path, {"add": ["cara"]}) == changed
    assert untagged(api, lambda: get(api, path)) == shown
    assert untagged(api, lambda: post(api, path, {"add": ["cara"]})) == changed


def test_agent_ops_asks_the_person_by_the_tasks_title_and_changes_nothing(api, agent_ops, monkeypatch):  # noqa: F811
    with api.app.state.store.transaction() as c:
        tid = H.task_create(c, ANA, "Payroll review", "Body", "bot:botops", private=True, lint=False)["id"]
    ana = turn(api, agent_ops, person="ana-test", text="Let Cara see the payroll review")
    asked = []

    def propose(c, who, method, path, body, what):
        asked.append((method, path, body, what))
        return {"needs_confirm": True}

    monkeypatch.setattr(api.app.state, "agent_ops_propose", propose)
    answer = act(api, ana, "POST", f"tasks/{tid}/readers", {"add": ["cara"]})
    assert answer.json() == {"needs_confirm": True}, answer.text
    [(method, path, body, what)] = asked
    assert (method, path, body["add"]) == ("POST", f"/api/v2/tasks/{tid}/readers", ["cara"])
    assert what == "Change who sees “Payroll review”"
    assert CARA not in get(api, f"tasks/{tid}/readers")["readers"]


@pytest.fixture
def owners(api):
    """Eight bots and eight people as owners, one organization each, bots and people by turns. Cara and Ops see the
    even bots and not the odd ones. Only Ana may write to any of them, so a bot asks which of them wrote to it."""
    ana, some = {"people": ["ana"]}, {"people": ["ana", "cara"], "bots": ["ops"]}
    found = []
    with api.app.state.store.transaction() as c:
        for n in range(8):
            bot, person = f"crew-{n}", f"person-{n}"
            c.execute(
                "INSERT INTO bots(id,slug,display_name,state,created_at) VALUES(?,?,?,'active',?)",
                (bot, bot, bot, H.now()),
            )
            c.execute("INSERT INTO bot_config(bot,owner_id) VALUES(?,'ana')", (bot,))
            restrict(c, bot, see=ana if n % 2 else some, read=ana, write=ana)
            c.execute("INSERT INTO humans(id,name,email) VALUES(?,?,?)", (person, person, f"{person}@acme.example"))
            narrowed = {"everyone": False, "people": ["ana"], "teams": [], "bots": []}
            c.execute(
                "INSERT INTO teammate_accesses(id,target_type,target_id,access,revision,updated_by,created_at,"
                "updated_at) VALUES(?,'human',?,?,1,?,?,?)",
                (person, person, json.dumps(dict.fromkeys(("see", "read", "write"), narrowed)), ANA, H.now(), H.now()),
            )
            found += ["bot:" + bot, "human:" + person]
        for n, owner in enumerate(found):
            made = ES.upsert(
                c, ANA, "organization", match={"domain": f"org-{n:02}.example"}, name=f"Organization {n:02}"
            )
            kind, _, ident = owner.partition(":")
            c.execute("UPDATE entities SET owner_type=?,owner_id=? WHERE id=?", (kind, ident, made["id"]))
    return found


def shown_owners(api, who, named):
    """The owners `who` is shown on contacts owned by `named`, and the statements the check ran."""
    items = [{"id": n, "owner": owner} for n, owner in enumerate(named)]
    request: Any = SimpleNamespace(state=SimpleNamespace(identity=who))

    def check():
        with api.app.state.store.read_transaction() as c:
            ER._seen_owners(c, request, api.app.state.auth, items)

    _, statements = traced(api, check)
    assert [item["id"] for item in items] == list(range(len(named)))
    return [item["owner"] for item in items], [s for s in statements if s.split()[0] not in ("BEGIN", "COMMIT")]


def test_owners_show_only_to_who_may_see_them(api, owners):
    with api.app.state.store.transaction() as c:  # a hidden bot that wrote to Ops is one Ops may answer, so it sees it
        c.execute(
            "INSERT INTO messages(id,sender_id,recipient_id,kind,body,refs,created_at) "
            "VALUES('hello','bot:crew-1',?,'say','Hello','{}',?)",
            (OPS, H.now()),
        )
    named = [*owners, CARA, None, "", "connection:mail", "bot:gone", "bot:crew-1", "bot:crew-2"]
    odd = {f"bot:crew-{n}" for n in range(1, 8, 2)}
    hidden = {"ana": set(), "cara": odd, "ops": odd - {"bot:crew-1"}}
    auth = api.app.state.auth
    for name, who in VIEWERS.items():
        answer, _ = shown_owners(api, who, named)
        assert answer == [None if owner in hidden[name] else owner for owner in named], name
        # As each owner answers on its own.
        with api.app.state.store.read_transaction() as c:
            for owner in owners:
                alone = (
                    auth.bot_access(c, who, owner[4:])["see"]
                    if owner.startswith("bot:")
                    else ER._person_seen(c, auth, who, owner)
                )
                assert alone is (owner not in hidden[name]), (name, owner)


def test_nobody_is_shown_no_teammate_as_owner_and_it_reads_nothing(api, owners):
    answer, statements = shown_owners(api, NOBODY, [*owners, CARA, None, "", "connection:mail"])
    assert answer == [None] * (len(owners) + 2) + ["", "connection:mail"]
    assert statements == []


@pytest.mark.parametrize("name", list(VIEWERS))
def test_more_owners_take_no_more_statements(api, owners, name):
    who = VIEWERS[name]
    shown_owners(api, who, owners)  # the roster is read
    counts = [len(shown_owners(api, who, owners[:n])[1]) for n in (4, 16)]
    assert counts[0] == counts[1], counts


def test_a_page_of_contacts_reads_the_same_statements_however_many_owners(api, owners):
    path = "entities/find/organization?detail=true&limit="
    ops = bot_token(api)
    counts = {}
    for token in ("cara-test", ops):
        assert [r["owner"] for r in get(api, path + "8", token)["rows"]] == [
            None if owner in ("bot:crew-1", "bot:crew-3") else owner for owner in owners[:8]
        ]
        pages = [traced(api, lambda n=n: get(api, path + str(n), token)) for n in (2, 8)]
        assert [len(page["rows"]) for page, _ in pages] == [2, 8]
        counts["ops" if token == ops else "cara"] = [len(statements) for _, statements in pages]
    assert all(few == many for few, many in counts.values()), counts
