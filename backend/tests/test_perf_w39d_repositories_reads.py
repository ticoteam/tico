"""Wave 39D: each repositories read answers from one snapshot. Its registry rows are read together, the bots' own
repositories come from the roster it already holds, and a turn's repositories are read at once, not one by one."""

import re
import threading
from collections import Counter

import pytest

from backend import repositories as R
from backend import team_rules
from backend.store import H, encode
from backend.tests.helpers.api import restrict
from backend.tests.helpers.github_app import agent_ops_turn, api, auth, gh, runner_token  # noqa: F401  (fixtures)
from backend.tests.helpers.repositories import catalog, put
from backend.tests.helpers.task_privacy_reads import traced

MINE = "/api/v2/runners/me/repositories"
GRANT_KEYS = (
    "repositories-confirmed-missing",
    R.REPO_CREATION_GRANTS,
    *R.STORED.values(),
    *R.ALL_STORED.values(),
)


@pytest.fixture
def world(api, gh):  # noqa: F811
    """The GitHub catalog in use, and cmo in a leased turn (`bot-test`) on the computer r1."""
    catalog(api, gh)
    for bot in ("cpo", "cmo"):
        runner_token(api, bot)
    with api.app_state.store.transaction() as c:
        c.execute(
            "INSERT INTO messages(id,sender_id,recipient_id,kind,body,created_at) "
            "VALUES('m-cmo','human:ana','bot:cmo','request','hi',?)",
            (H.now(),),
        )
        c.execute(
            "INSERT INTO jobs(id,message_id,bot_id,state,created_at) VALUES('j-cmo','m-cmo','cmo','leased',?)",
            (H.now(),),
        )
        c.execute(
            "INSERT INTO attempts(id,job_id,bot_id,runner_id,generation,token_hash,state,lease_until,created_at) "
            "VALUES('a1','j-cmo','cmo','r1',1,'x-cmo','running',?,?)",
            (H.shift(H.now(), hours=1), H.now()),
        )
    for name in ("product", "docs"):
        put(api, "repositories/Acme/" + name, {"enabled": True})
    return api


def ask(api, path, token="owner-test", expected=200):  # noqa: F811
    response = api.get(path, headers=auth(token))
    assert response.status_code == expected, response.text
    return response.json()


def measured(api, path, token="owner-test"):  # noqa: F811
    """The answer and its SQL, once the shared roster is warm."""
    ask(api, path, token)
    return traced(api, lambda: ask(api, path, token))


def table(statements, name):
    return [s for s in statements if re.search(rf"\b(FROM|JOIN) {name}\b", s)]


def check_registry_and_roster(statements, keys):
    """`keys` were read by one statement together, and no statement read bot_config for its repositories alone."""
    reads = [s for s in table(statements, "registry_metadata") if any(f"'{key}'" in s for key in keys)]
    assert len(reads) == 1 and all(f"'{key}'" in reads[0] for key in keys), reads
    assert not [s for s in statements if re.search(r"SELECT repo FROM bot_config\s*$", s)]


@pytest.fixture
def snapshots(world, monkeypatch):
    """Each step a thread takes on its connection: (thread, step, connections it borrowed so far, in a snapshot)."""
    store, app, taken, steps = world.app_state.store, world.app_state.github_app, Counter(), []
    take = store._take

    def borrow():
        taken[threading.get_ident()] += 1
        return take()

    def note(owner, name):
        real = getattr(owner, name)

        def call(c=None, *args):
            thread = threading.get_ident()
            steps.append((thread, name, taken[thread], c is not None and c.in_transaction))
            return real(c, *args)

        monkeypatch.setattr(owner, name, call)

    monkeypatch.setattr(store, "_take", borrow)
    note(R, "validate_identity")
    note(R, "metadata")
    note(app, "row")
    return steps


@pytest.mark.parametrize(
    "path,token",
    [
        ("/api/v2/repositories", "owner-test"),
        ("/api/v2/bots/cpo/repositories", "owner-test"),
        ("/api/v2/bots/cmo/repositories", "bot-test"),
        (MINE, "bot-test"),
        (MINE, "runner-test"),
    ],
)
def test_a_read_checks_the_caller_once_in_the_snapshot_it_answers_from(world, snapshots, path, token):
    ask(world, path, token)
    names = [name for _, name, *_ in snapshots]
    assert names.count("validate_identity") == 1
    route = snapshots[names.index("validate_identity")][0]
    mine = [step for step in snapshots[names.index("validate_identity") :] if step[0] == route]
    assert {"row", "metadata"} <= {name for _, name, *_ in mine}
    assert len({borrowed for *_, borrowed, _ in mine}) == 1 and all(inside for *_, inside in mine), mine


def grant_repositories(api, count):  # noqa: F811
    """cmo chooses `count` repositories, each granted under another case than GitHub's name for it."""
    with api.app_state.store.transaction() as c:
        c.execute("DELETE FROM bot_repo_access WHERE bot='cmo'")
        for n in range(count):
            c.execute(
                "INSERT OR IGNORE INTO repositories(id,full_name,enabled,default_branch,setup_command,updated_at) "
                "VALUES(?,?,1,?,?,?)",
                (f"repo-{n}", f"Acme/Repo-{n}", f"trunk-{n}", f"make {n}" if n % 2 else None, H.now()),
            )
            c.execute("INSERT INTO bot_repo_access VALUES('cmo',?,?)", (f"ACME/repo-{n}", "write" if n % 2 else "read"))


def one_by_one(api):  # noqa: F811
    """What the route answers for cmo, each repository read by its own name."""
    with api.app_state.store.read() as c:
        out = []
        for grant in R.access(c, "cmo", "Acme")["effective"]:
            row = c.execute(
                "SELECT full_name,default_branch,setup_command FROM repositories WHERE full_name=?",
                (grant["full_name"],),
            ).fetchone()
            blank = {"full_name": grant["full_name"], "default_branch": None, "setup_command": None}
            out.append({**(dict(row) if row else blank), "access": grant["access"]})
        return out


def test_a_turns_repositories_cost_the_same_reads_however_many_it_has(world):
    put(world, "bots/cmo/repositories", {"mode": "chosen", "chosen": []})
    counts = {}
    for count in (2, 8):
        grant_repositories(world, count)
        found, statements = measured(world, MINE, "bot-test")
        assert found == {"repositories": one_by_one(world), "configured": True}
        rows = {r["full_name"]: r for r in found["repositories"]}
        # cmo's own has no row yet; the others answer under GitHub's name with their own branch and command.
        assert rows.pop("Acme/emp-cmo") == {
            "full_name": "Acme/emp-cmo",
            "default_branch": None,
            "setup_command": None,
            "access": "write",
        }
        assert rows == {
            f"Acme/Repo-{n}": {
                "full_name": f"Acme/Repo-{n}",
                "default_branch": f"trunk-{n}",
                "setup_command": f"make {n}" if n % 2 else None,
                "access": "write" if n % 2 else "read",
            }
            for n in range(count)
        }
        check_registry_and_roster(statements, GRANT_KEYS)
        counts[count] = [len(table(statements, name)) for name in ("repositories", "registry_metadata")]
    assert counts[2] == counts[8]

    # Its own repository's row counts too, though nobody ticked it and GitHub spells it another way.
    with world.app_state.store.transaction() as c:
        c.execute(
            "INSERT INTO repositories(id,full_name,enabled,default_branch,updated_at) VALUES('own','acme/EMP-cmo',0,'dev',?)",
            (H.now(),),
        )
    found = ask(world, MINE, "bot-test")["repositories"]
    assert found == one_by_one(world)
    assert [r["default_branch"] for r in found if r["full_name"] == "acme/EMP-cmo"] == ["dev"]


def test_a_bots_repositories_read_the_registry_once_and_keep_who_may_ask(world):
    store, admins = world.app_state.store, world.app_state.auth.bot_admins
    path = "/api/v2/bots/cpo/repositories"
    with store.transaction() as c:
        # cfo's own repository is ticked as a shared one: All ticked repos leaves it out. newbie has none.
        c.execute("UPDATE bot_config SET repo='emp-cfo' WHERE bot='cfo'")
        c.execute("UPDATE bot_config SET repo='' WHERE bot='newbie'")
        c.execute(
            "INSERT INTO repositories(id,full_name,enabled,updated_at) VALUES('cfo-own','Acme/emp-cfo',1,?)", (H.now(),)
        )
    put(world, "bots/cpo/repositories", {"mode": "all", "all_access": "read"})
    found, statements = measured(world, path)
    check_registry_and_roster(statements, GRANT_KEYS)
    assert found["can_change"] is True and found["all_ticked"] == ["Acme/docs", "Acme/product"]
    assert {r["full_name"]: r["access"] for r in found["effective"]} == {
        "Acme/docs": "read",
        "Acme/emp-cpo": "write",
        "Acme/product": "read",
    }
    with store.read() as c:
        assert sorted(R.Reads(c, ["cpo"]).all_mode()[0]) == sorted(
            r[0] for r in c.execute("SELECT repo FROM bot_config")
        )

    # A teammate reads it, an admin may change it, and a bot reads its own alone.
    assert ask(world, path, "person-test") == {**found, "can_change": False}
    admins.add("riley@acme.example")
    assert ask(world, path, "person-test") == found
    assert ask(world, "/api/v2/bots/botops/repositories", "person-test")["can_change"] is False
    admins.discard("riley@acme.example")
    assert ask(world, "/api/v2/bots/cmo/repositories", "bot-test")["can_change"] is False
    assert "teammate" in str(ask(world, path, "bot-test", 403))

    # Who asks is settled before whether the bot is there.
    unknown = "/api/v2/bots/nobody/repositories"
    assert "No such bot" in str(ask(world, unknown, expected=404))
    assert "teammate" in str(ask(world, unknown, "bot-test", 403))
    with store.transaction() as c:
        restrict(c, "cpo", people=[])
    assert "not visible" in str(ask(world, path, "person-test", 403))
    assert ask(world, path) == found


def test_agent_ops_reads_any_bots_repositories_in_its_own_run_alone(world):
    store, path = world.app_state.store, "/api/v2/bots/cpo/repositories"
    agent_ops_turn(world)
    # A run someone else asked for: its own access, no other bot's.
    assert "teammate" in str(ask(world, path, "agent-ops-test", 403))
    assert ask(world, "/api/v2/bots/botops/repositories", "agent-ops-test")["can_change"] is False
    with store.transaction() as c:
        c.execute(
            "UPDATE messages SET sender_id=?,kind='notice',refs=? WHERE id='m-agent-ops'",
            (H.TICO_ACTOR, encode({"wake": "update"})),
        )
        restrict(c, "cpo", people=[])  # a bot is not asked whether it sees the other
    assert ask(world, path, "agent-ops-test") == ask(world, path)
    put(world, "bots/cpo/repositories", {"mode": "own"}, "agent-ops-test")
    with store.transaction() as c:
        team_rules.save(c, "human:ana", {"agent_ops_manages_bots": False})
    assert "teammate" in str(ask(world, path, "agent-ops-test", 403))


def test_the_team_list_reads_the_registry_once(world):
    put(world, "repositories/settings", {"new_bot_default": "all"})
    with world.app_state.store.transaction() as c:
        R.save_metadata(c, "repositories-archived", {"acme/docs": True, "acme/product": False})
    found, statements = measured(world, "/api/v2/repositories")
    check_registry_and_roster(statements, ("repositories-archived", R.SETTINGS))
    assert found["new_bot_default"] == "all" and found["github_connected"] and found["github_installed"]
    rows = {r["full_name"]: r for r in found["repositories"]}
    assert list(rows) == ["Acme/bot-sales", "Acme/docs", "Acme/emp-cpo", "Acme/product"]
    assert rows["Acme/docs"]["archived"] is True and rows["Acme/product"]["archived"] is False
    assert (rows["Acme/product"]["enabled"], rows["Acme/bot-sales"]["enabled"]) == (True, False)
    assert "teammate" in str(ask(world, "/api/v2/repositories", "bot-test", 403))
