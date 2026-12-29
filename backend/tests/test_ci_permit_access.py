"""Who may ask for a CI permit on a ticket (POST /api/v2/ci/permits, backend/ci_runs.py): a bot working the ticket (its
owner, or a run that carries it) or a person who can read it. Another bot is refused, so it can neither spend the ticket's
minutes nor become the builder whose manager grants the ticket's one extension. A run on a private ticket asks for its
own ticket like any other run. A permit then starts one run of remote-run.yml (POST /api/v2/ci/runs) with a token the bot
never sees. Fictional people only: ben (requester), ana (company)."""

import itertools
from types import SimpleNamespace

import pytest

from backend.tests.slug_ids import bot_ids_are_their_slugs  # noqa: F401  (each bot's id is its slug)
from backend import bot_settings as BS
from backend.store import H, Problem
from backend.tests.helpers.api import assign, claim, headers, ready, runner  # noqa: F401

_ids = itertools.count(0xC1000000)


def ticket(api, owner="bot:ops", private=False, title="Build the export"):
    with api.app.state.store.transaction() as c:
        return H.task_create(c, "human:ben", title, "Build it.", owner, private=private, lint=False)


def run_on(api, row, bot="ops"):
    """The bot's run on `row` (its work: the wake its filing queued): the attempt with the bot's token."""
    machine = runner(api)
    assign(api, machine, bot)
    ready(api, machine, [bot])
    attempt = claim(api, machine, bot)
    assert attempt["task"]["id"] == row["id"]
    return attempt


def carry(api, attempt, row):
    """The run takes `row` on as well: a message on it is one of the run's inputs (task_privacy.attempt_tasks). Returns
    the message id."""
    with api.app.state.store.transaction() as c:
        bot = c.execute("SELECT bot_id FROM attempts WHERE id=?", (attempt["id"],)).fetchone()[0]
        msg = H.say(c, "human:ben", H.bot_actor(bot), "Take this one on too.", refs={"task": row["id"]})
        c.execute("INSERT INTO attempt_inputs(attempt_id, message_id) VALUES(?,?)", (attempt["id"], msg["id"]))
    return msg["id"]


def ask(api, token, task_id):
    body = {"task_id": task_id, "remote_id": f"{next(_ids):012x}", "cpus": 4, "minutes": 10}
    return api.post("/api/v2/ci/permits", json=body, headers=headers(token))


def builder_runs(api, task_id):
    with api.app.state.store.read() as c:
        return [r[0] for r in c.execute("SELECT bot FROM ci_runs WHERE task_id=?", (task_id,))]


@pytest.fixture(autouse=True)
def private_tasks_have_an_unrelated_manager(api):
    from backend.tests.helpers.api import unrelated_task_managers

    with api.app.state.store.transaction() as c:
        unrelated_task_managers(c)


def test_a_run_on_its_own_private_ticket_gets_a_permit(api):
    row = ticket(api, private=True)
    attempt = run_on(api, row)
    r = ask(api, attempt["token"], row["id"])
    assert r.status_code == 200, r.text
    assert r.json()["allowed"] is True
    assert builder_runs(api, row["id"]) == ["bot:ops"]


def test_the_bot_that_owns_the_ticket_gets_a_permit(api):
    attempt = run_on(api, ticket(api, title="Other work"))  # its run carries other work; it still owns this ticket
    row = ticket(api)
    r = ask(api, attempt["token"], row["id"])
    assert r.status_code == 200, r.text
    assert r.json()["allowed"] is True


def test_a_run_carrying_the_ticket_gets_a_permit_though_another_bot_owns_it(api):
    row = ticket(api, owner="bot:ops")
    attempt = run_on(api, ticket(api, owner="bot:cpo", title="Its own work"), bot="cpo")
    carry(api, attempt, row)  # the run takes the ops ticket on as well
    r = ask(api, attempt["token"], row["id"])
    assert r.status_code == 200, r.text
    assert r.json()["allowed"] is True


def test_a_bot_not_working_the_ticket_is_refused_and_records_nothing(api):
    row = ticket(api, owner="bot:ops")
    other = run_on(api, ticket(api, owner="bot:cpo", title="Its own work"), bot="cpo")
    r = ask(api, other["token"], row["id"])
    assert r.status_code == 403, r.text
    assert builder_runs(api, row["id"]) == []


def test_a_person_who_reads_the_ticket_gets_a_permit(api):
    row = ticket(api)
    r = ask(api, "ana-test", row["id"])
    assert r.status_code == 200, r.text
    assert r.json()["allowed"] is True


def test_a_person_who_cannot_read_a_private_ticket_is_refused(api):
    row = ticket(api, private=True)
    r = ask(api, "ana-test", row["id"])
    assert r.status_code == 404, r.text
    assert builder_runs(api, row["id"]) == []


def test_a_retried_key_is_asked_again_and_refused_once_the_bot_no_longer_works_the_ticket(api):
    row = ticket(api, owner="bot:ops")
    attempt = run_on(api, ticket(api, owner="bot:cpo", title="Its own work"), bot="cpo")
    message = carry(api, attempt, row)
    body = {"task_id": row["id"], "remote_id": f"{next(_ids):012x}", "cpus": 4, "minutes": 10}
    key = headers(attempt["token"])
    assert api.post("/api/v2/ci/permits", json=body, headers=key).status_code == 200
    with api.app.state.store.transaction() as c:
        c.execute("DELETE FROM attempt_inputs WHERE message_id=?", (message,))
    r = api.post("/api/v2/ci/permits", json=body, headers=key)  # the same Idempotency-Key, replayed
    assert r.status_code == 403, r.text


def test_a_run_id_already_used_on_another_ticket_is_refused_not_replayed(api):
    mine, theirs = ticket(api, title="Mine"), ticket(api, title="Theirs")
    attempt = run_on(api, mine)
    remote_id = f"{next(_ids):012x}"
    first = {"task_id": theirs["id"], "remote_id": remote_id, "cpus": 4, "minutes": 10}
    assert api.post("/api/v2/ci/permits", json=first, headers=headers(attempt["token"])).status_code == 200
    again = {**first, "task_id": mine["id"]}
    r = api.post("/api/v2/ci/permits", json=again, headers=headers(attempt["token"]))
    assert r.status_code == 409, r.text
    assert builder_runs(api, mine["id"]) == []


def test_the_managers_nudge_on_a_private_ticket_names_no_title(api, monkeypatch):
    from backend import ci_runs

    row = ticket(api, private=True, title="Secret acquisition export")
    monkeypatch.setattr(ci_runs, "_above", lambda c, who: ["bot:cpo"])
    with api.app.state.store.transaction() as c:
        ci_runs._nudge(c, ci_runs._task(c, row["id"]), "bot:ops", 120, H.now())
        made = c.execute(
            "SELECT title, body FROM tasks WHERE owner_id IN ('bot:cpo','cpo') AND requester_id=? ORDER BY created_at DESC",
            (H.TICO_ACTOR,),
        ).fetchone()
    assert made is not None
    assert "Secret acquisition" not in made["title"] and "Secret acquisition" not in made["body"]


class GitHub:
    """The company's GitHub App: the dispatches it was sent, and what the installation lets it do."""

    def __init__(self):
        self.accepted, self.status, self.sent, self.minted = True, 204, [], []

    def mint(self, repos, permissions):
        if not self.accepted:
            raise Problem("github_app_permissions", "Not granted", 409)
        self.minted.append((repos, permissions))
        return "server-token", "2027-01-01T00:00:00Z"

    def _call(self, method, path, headers, json):
        self.sent.append((method, path, json))
        return SimpleNamespace(status_code=self.status)


@pytest.fixture
def github(api, monkeypatch):
    app = GitHub()
    monkeypatch.setattr(api.app.state, "github_app", app)
    monkeypatch.setattr(api.app.state.store.settings, "release_repo", "ticoteam/tico")
    let(api, "write")
    return app


def let(api, access):
    """Every bot's access to the repository: write, read, or off (the repository is off for bots)."""
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT OR REPLACE INTO github_app(id,app_id,slug,client_id,org,administration,ciphertext,nonce,created_at,"
            "created_by) VALUES('app',1,'tico','c','ticoteam',0,x'00',x'00',?,'human:ben')",
            (H.now(),),
        )
        c.execute(
            "INSERT INTO repositories(id,full_name,enabled,reachable,updated_at) VALUES('r-tico','ticoteam/tico',1,1,?) "
            "ON CONFLICT(full_name) DO UPDATE SET enabled=?",
            (H.now(), access != "off"),
        )
        for bot in ("ops", "cpo"):
            BS.write(c, bot, {**BS.read(c, bot), "repo_access_mode": "all", "repo_all_access": access})


def permitted(api, token, task_id, cpus=4, minutes=10):
    body = {"task_id": task_id, "remote_id": f"{next(_ids):012x}", "cpus": cpus, "minutes": minutes}
    r = api.post("/api/v2/ci/permits", json=body, headers=headers(token))
    assert r.json()["allowed"] is True, r.text
    return body["remote_id"]


def start(api, token, remote_id, key=None):
    body = {"remote_id": remote_id, "ref": "a" * 40, "command": "true", "setup": "python"}
    return api.post("/api/v2/ci/runs", json=body, headers=key or headers(token))


def test_a_permit_starts_one_test_run_from_main_at_the_size_it_was_given(api, github):
    row = ticket(api)
    token = run_on(api, row)["token"]
    remote_id, key = permitted(api, token, row["id"], cpus=8, minutes=20), headers(token)
    r = start(api, token, remote_id, key)
    assert r.status_code == 200, r.text
    assert "server-token" not in r.text
    assert github.minted == [(["ticoteam/tico"], {"actions": "write", "metadata": "read"})]
    inputs = {"id": remote_id, "ref": "a" * 40, "command": "true", "setup": "python", "cpus": "8", "minutes": "20"}
    path = "/repos/ticoteam/tico/actions/workflows/remote-run.yml/dispatches"
    assert github.sent == [("POST", path, {"ref": "main", "inputs": inputs})]
    assert start(api, token, remote_id, key).status_code == 409  # the same write, replayed
    assert start(api, token, remote_id).status_code == 409  # a second run on one permit
    assert len(github.sent) == 1


def test_a_run_without_a_live_permit_of_the_askers_own_starts_nothing(api, github):
    row = ticket(api)
    token = run_on(api, row)["token"]
    other = run_on(api, ticket(api, owner="bot:cpo", title="Its own work"), bot="cpo")["token"]
    remote_id = permitted(api, token, row["id"])
    assert start(api, token, "0" * 12).status_code == 409  # never asked for
    assert start(api, other, remote_id).status_code == 409  # another bot's
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE ci_runs SET created_at='2020-01-01T00:00:00Z' WHERE remote_id=?", (remote_id,))
    assert start(api, token, remote_id).status_code == 409  # its reserve is long gone
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE ci_runs SET status='refused', created_at=? WHERE remote_id=?", (H.now(), remote_id))
    assert start(api, token, remote_id).status_code == 409  # refused by the cap
    assert github.sent == []


def test_an_app_that_may_not_start_workflows_says_so_and_leaves_the_permit(api, github):
    row = ticket(api)
    token = run_on(api, row)["token"]
    remote_id = permitted(api, token, row["id"])
    github.accepted = False
    r = start(api, token, remote_id)
    assert (r.status_code, r.json()["error"]["code"]) == (409, "ci_start_unavailable")
    github.accepted = True
    assert start(api, token, remote_id).status_code == 200


@pytest.mark.parametrize("access", ["read", "off"])
def test_a_bot_that_may_not_write_to_the_repository_starts_nothing(api, github, access):
    row = ticket(api)
    token = run_on(api, row)["token"]
    remote_id = permitted(api, token, row["id"])
    let(api, access)
    r = start(api, token, remote_id)
    assert (r.status_code, r.json()["error"]["code"]) == (409, "ci_start_unavailable")
    assert github.minted == github.sent == []


def test_a_start_github_refuses_is_not_reported_as_started(api, github):
    row = ticket(api)
    token = run_on(api, row)["token"]
    github.status = 422
    r = start(api, token, permitted(api, token, row["id"]))
    assert (r.status_code, r.json()["error"]["code"]) == (502, "ci_start_failed")
