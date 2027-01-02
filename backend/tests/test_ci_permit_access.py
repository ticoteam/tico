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
        self.run = {}  # the workflow run GitHub shows for any run id
        self.then = lambda: None  # what else happens while GitHub takes a write

    def row(self, c):
        return {"org": "ticoteam"}

    def mint(self, repos, permissions):
        if not self.accepted:
            raise Problem("github_app_permissions", "Not granted", 409)
        self.minted.append((repos, permissions))
        return "server-token", "2027-01-01T00:00:00Z"

    def _call(self, method, path, headers, json=None):
        if method == "GET":
            return SimpleNamespace(status_code=200, json=lambda: self.run)
        self.sent.append((method, path, json))
        self.then()
        if self.status is None:
            raise Problem("github_unreachable", "GitHub could not be reached", 502)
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
        c.execute("UPDATE bot_config SET repo='ticoteam/bot-' || bot")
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


def used(api, task_id):
    """The VM-minutes the ticket is charged."""
    from backend import ci_runs

    with api.app.state.store.read() as c:
        return ci_runs.ticket_used(c, task_id)


@pytest.mark.parametrize("status, charged", [(403, 0), (422, 0), (429, 0), (408, 10), (500, 10), (None, 10)])
def test_only_a_clear_refusal_gives_the_ticket_its_minutes_back(api, github, status, charged):
    """After a 5xx, a timeout or no answer the run may have started, so it stays charged until the sweep prices it."""
    row = ticket(api)
    token = run_on(api, row)["token"]
    github.status = status
    remote_id = permitted(api, token, row["id"])
    assert used(api, row["id"]) == 10
    assert start(api, token, remote_id).status_code == 502
    assert used(api, row["id"]) == charged
    github.status = 204
    assert start(api, token, remote_id).status_code == 409  # the permit is spent either way


def waiting(github, remote_id, **changed):
    """GitHub shows the run as queued; `changed` is what differs."""
    path = ".github/workflows/remote-run.yml"
    title = f"Remote run {remote_id}"
    github.run = {"id": 99, "path": path, "display_title": title, "status": "queued", **changed}


def queued(api, github, minutes=10):
    """A bot's started 4-CPU run that GitHub shows as queued: (ticket id, its token, the run's id, the next run's id)."""
    row = ticket(api)
    token = run_on(api, row)["token"]
    remote_id = permitted(api, token, row["id"], minutes=minutes)
    assert start(api, token, remote_id).status_code == 200
    waiting(github, remote_id)
    github.sent, github.status = [], 202
    return row["id"], token, remote_id, f"{next(_ids):012x}"


def move(api, token, remote_id, next_id, key=None):
    body = {"remote_id": remote_id, "github_run_id": 99, "next_id": next_id}
    return api.post("/api/v2/ci/runs/move", json=body, headers=key or headers(token))


CANCEL = ("POST", "/repos/ticoteam/tico/actions/runs/99/cancel", None)


def test_a_bots_waiting_run_moves_to_a_bigger_machine_for_the_same_minutes(api, github):
    task_id, token, remote_id, next_id = queued(api, github)
    r = move(api, token, remote_id, next_id)
    assert r.status_code == 200, r.text
    assert "server-token" not in r.text
    assert github.sent == [CANCEL]
    assert used(api, task_id) == 10  # the new run's; the cancelled one gave its own back
    github.status = 204
    assert start(api, token, next_id).status_code == 200
    sent = github.sent[-1][2]["inputs"]
    assert (sent["id"], sent["cpus"], sent["minutes"]) == (next_id, "8", "10")


def test_the_bigger_machine_is_reserved_before_anything_is_cancelled(api, github):
    task_id, token, remote_id, next_id = queued(api, github)
    seen = []

    def meanwhile():  # while GitHub cancels: the reservation holds, and it starts nothing yet
        with api.app.state.store.read() as c:
            seen.append(tuple(c.execute("SELECT status, cpus FROM ci_runs WHERE remote_id=?", (next_id,)).fetchone()))

    github.then = meanwhile
    assert move(api, token, remote_id, next_id).status_code == 200
    assert seen == [("permitted", 8)]


def test_a_move_with_no_room_cancels_nothing_and_leaves_no_trace(api, github, monkeypatch):
    from backend.area_hooks import finance

    task_id, token, remote_id, next_id = queued(api, github)
    monkeypatch.setattr(type(finance()), "ci_day_share", lambda self, c, at: (object(), 1))
    monkeypatch.setattr(type(finance()), "ci_book", lambda self, c: object())
    monkeypatch.setattr(type(finance()), "ci_day_spent", lambda self, c, book, found, at: 1)
    r = move(api, token, remote_id, next_id)
    assert (r.status_code, r.json()["error"]["code"]) == (409, "ci_no_room")
    assert github.sent == []
    assert builder_runs(api, task_id) == ["bot:ops"]  # no refused run is recorded: the first one still waits


def test_a_ticket_at_its_cap_may_still_move_the_run_that_took_it_there(api, github, monkeypatch):
    monkeypatch.setattr(api.app.state.store.settings, "ci_minutes_per_ticket", 10)
    task_id, token, remote_id, next_id = queued(api, github)
    assert move(api, token, remote_id, next_id).status_code == 200
    assert used(api, task_id) == 10


def test_a_bad_key_is_refused_before_anything_is_cancelled(api, github):
    task_id, token, remote_id, next_id = queued(api, github)
    no_key = {name: value for name, value in headers(token).items() if name.lower() != "idempotency-key"}
    assert move(api, token, remote_id, next_id, no_key).status_code in (400, 422)
    key = headers(token)
    assert move(api, token, "0" * 12, next_id, key).status_code == 409  # no such run
    assert github.sent == []


@pytest.mark.parametrize("lost", ["answer", "github"])
def test_a_retry_after_a_lost_answer_finishes_the_move_once(api, github, lost):
    """The answer to the bot is lost after the cancel, or GitHub's answer to the cancel is: the run is cancelled either
    way, and the same ask again hands over the reservation."""
    task_id, token, remote_id, next_id = queued(api, github)
    key = headers(token)
    if lost == "github":
        github.status = None
        r = move(api, token, remote_id, next_id, key)
        assert (r.status_code, r.json()["error"]["code"]) == (503, "ci_move_unsure")
        assert start(api, token, next_id).status_code == 409  # not before the first run is known to be gone
        assert used(api, task_id) == 10  # the pair counts once meanwhile
    else:
        assert move(api, token, remote_id, next_id, key).status_code == 200
    waiting(github, remote_id, status="completed", conclusion="cancelled")
    github.status = 202
    r = move(api, token, remote_id, next_id, key)
    assert r.status_code == 200, r.text
    assert github.sent == [CANCEL]
    assert used(api, task_id) == 10
    github.status = 204
    assert start(api, token, next_id).status_code == 200


def test_a_cancel_that_may_be_under_way_is_not_taken_for_a_started_run(api, github):
    task_id, token, remote_id, next_id = queued(api, github)
    key = headers(token)
    github.status = None
    assert move(api, token, remote_id, next_id, key).status_code == 503
    waiting(github, remote_id, status="in_progress")
    assert move(api, token, remote_id, next_id, key).status_code == 503  # GitHub may still be cancelling it
    waiting(github, remote_id, status="completed", conclusion="success")
    assert move(api, token, remote_id, next_id, key).status_code == 409  # it ran after all: no second run
    assert start(api, token, next_id).status_code == 409
    assert used(api, task_id) == 10


def test_a_bot_moves_nothing_but_its_own_waiting_test_run(api, github):
    task_id, token, remote_id, _ = queued(api, github)
    other = run_on(api, ticket(api, owner="bot:cpo", title="Its own work"), bot="cpo")["token"]
    assert move(api, other, remote_id, f"{next(_ids):012x}").status_code == 409  # another bot's run
    for changed in (
        {"path": ".github/workflows/release.yml"},  # a release, named like the run
        {"display_title": "Remote run " + "0" * 12},  # someone else's test run
        {"status": "in_progress"},
        {"status": "completed", "conclusion": "cancelled"},  # a person stopped it
    ):
        waiting(github, remote_id, **changed)
        next_id = f"{next(_ids):012x}"
        assert move(api, token, remote_id, next_id).status_code == 409, changed
        assert start(api, token, next_id).status_code == 409, changed
    waiting(github, remote_id)
    let(api, "read")
    assert move(api, token, remote_id, f"{next(_ids):012x}").status_code == 409  # it may no longer write there
    assert github.sent == []
    assert used(api, task_id) == 10


def test_a_cancel_github_refuses_leaves_the_run_waiting_and_charged(api, github):
    task_id, token, remote_id, next_id = queued(api, github)
    github.status = 403
    r = move(api, token, remote_id, next_id)
    assert (r.status_code, r.json()["error"]["code"]) == (409, "ci_run_stays")
    assert start(api, token, next_id).status_code == 409
    assert used(api, task_id) == 10


def test_one_run_moves_to_one_machine(api, github):
    task_id, token, remote_id, next_id = queued(api, github)
    github.status = None
    assert move(api, token, remote_id, next_id).status_code == 503
    assert move(api, token, remote_id, f"{next(_ids):012x}").status_code == 409  # a second one, while the first is open
    github.status = 202
    assert move(api, token, remote_id, next_id).status_code in (200, 409, 503)
    assert len(builder_runs(api, task_id)) == 2
