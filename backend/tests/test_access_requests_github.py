"""Access requests for GitHub repositories (backend/access_requests.py), end to end through the repository grants and
the GitHub App's turn token: Read on a ticked repository is granted at once, a write or an unticked one reaches the
Owner and the admins, the Grant ticks and chooses it, a change in Settings closes a waiting request, and the bot's next
token reaches what was granted."""

import json
import time
import uuid
from dataclasses import replace

from backend import access_requests
from backend.repositories import save_metadata
from backend.tests.helpers.github_app import api, auth, gh, runner_token, turn_token  # noqa: F401
from backend.tests.helpers.repositories import catalog, put


def ask(api, resource, level="read", token="owner-test", expected=200, bot="cpo", **more):
    r = api.post(
        "/api/v2/access-requests",
        json={"resource": resource, "level": level, "for_bot": bot, "why": "review the release", **more},
        headers={**auth(token), "Idempotency-Key": uuid.uuid4().hex},
    )
    assert r.status_code == expected, r.text
    return r.json()


def tap(api, rid, what, token="owner-test", expected=200):
    r = api.post(f"/api/v2/access-requests/{rid}/{what}", json={}, headers=auth(token))
    assert r.status_code == expected, r.text
    return r.json()


def reach(api, bot="cpo"):
    r = api.get(f"/api/v2/bots/{bot}/repositories", headers=auth())
    assert r.status_code == 200, r.text
    return {g["full_name"]: g["access"] for g in r.json()["effective"]}


def row(api, rid):
    with api.app_state.store.read() as c:
        return dict(c.execute("SELECT * FROM access_requests WHERE id=?", (rid,)).fetchone())


def test_a_repository_request_end_to_end(api, gh):
    catalog(api, gh)
    runner_token(api, "cpo")
    api.app_state.auth.owner_email = "ana@acme.example"  # sync_access sets it; the fixture never runs it
    put(api, "repositories/Acme/product", {"enabled": True})
    put(api, "bots/cpo/repositories", {"mode": "chosen", "chosen": [{"full_name": "Acme/docs", "access": "read"}]})
    assert reach(api) == {"Acme/emp-cpo": "write"}  # docs is chosen but not ticked: not in effect

    # Read on a ticked repository: granted at once, the bot's other choices kept, and its next token reaches it.
    done = ask(api, "product")
    assert (done["state"], done["auto"], done["kind"], done["resource_id"]) == (
        "granted",
        True,
        "repository_read",
        "Acme/product",
    )
    assert reach(api) == {"Acme/emp-cpo": "write", "Acme/product": "read"}
    with api.app_state.store.read() as c:
        chosen = {r["full_name"]: r["access"] for r in c.execute("SELECT * FROM bot_repo_access WHERE bot='cpo'")}
    assert chosen == {"Acme/docs": "read", "Acme/product": "read"}
    assert "Acme/product" in turn_token(api).json()["repositories"]
    assert ask(api, "Acme/product")["already"] is True

    # Write asks the people who choose repository access; the Owner's Grant ticks and chooses it at write.
    asked = ask(api, "Acme/docs", "read_write")
    assert asked["state"] == "open" and asked["asked"]
    tap(api, asked["id"], "grant", "person-test", expected=403)  # a member does not choose repository access
    granted = tap(api, asked["id"], "grant")
    assert granted["state"] == "granted" and reach(api)["Acme/docs"] == "write"
    with api.app_state.store.read() as c:
        assert c.execute("SELECT enabled FROM repositories WHERE full_name='Acme/docs'").fetchone()[0] == 1
    assert row(api, asked["id"])["resolved_via"] == "card"

    # A bot's own repository always asks; a choice made in Settings closes the request.
    waiting = ask(api, "Acme/bot-sales")
    assert waiting["state"] == "open" and json.loads(row(api, waiting["id"])["approvers"])
    put(api, "repositories/Acme/bot-sales", {"enabled": True})  # ticked: cpo still has not chosen it
    assert row(api, waiting["id"])["state"] == "open"
    current = api.get("/api/v2/bots/cpo/repositories", headers=auth()).json()["chosen"]
    put(
        api,
        "bots/cpo/repositories",
        {"mode": "chosen", "chosen": [*current, {"full_name": "Acme/bot-sales", "access": "read"}]},
    )
    assert (row(api, waiting["id"])["state"], row(api, waiting["id"])["resolved_via"]) == ("granted", "tools")
    assert reach(api)["Acme/bot-sales"] == "read"


def test_write_for_a_bot_reading_every_repository_in_use_keeps_its_reads_and_writes_the_one_asked(api, gh):
    catalog(api, gh)
    api.app_state.auth.owner_email = "ana@acme.example"
    for name in ("product", "docs"):
        put(api, "repositories/Acme/" + name, {"enabled": True})
    put(api, "bots/cpo/repositories", {"mode": "all", "all_access": "read"})  # where a new agent starts
    asked = ask(api, "Acme/product", "read_write")
    assert asked["state"] == "open"
    assert tap(api, asked["id"], "grant")["state"] == "granted"
    assert reach(api) == {"Acme/emp-cpo": "write", "Acme/product": "write", "Acme/docs": "read"}
    assert api.get("/api/v2/bots/cpo/repositories", headers=auth()).json()["mode"] == "chosen"


def test_a_grant_past_all_ticked_repos_keeps_a_ticked_repository_github_cannot_reach_now(api, gh):
    catalog(api, gh)
    api.app_state.auth.owner_email = "ana@acme.example"
    for name in ("product", "docs"):
        put(api, "repositories/Acme/" + name, {"enabled": True})
    put(api, "bots/cpo/repositories", {"mode": "all", "all_access": "read"})
    with api.app_state.store.transaction() as c:  # as a refresh leaves it when GitHub misses Acme/docs for a moment
        c.execute("UPDATE repositories SET reachable=0 WHERE full_name='Acme/docs'")
        save_metadata(c, "repositories-confirmed-missing", {"acme/docs": time.time()})
    asked = ask(api, "Acme/product", "read_write")
    assert tap(api, asked["id"], "grant")["state"] == "granted"
    chosen = api.get("/api/v2/bots/cpo/repositories", headers=auth()).json()["chosen"]
    assert {r["full_name"]: r["access"] for r in chosen} == {"Acme/product": "write", "Acme/docs": "read"}


def test_read_granted_on_a_repository_all_ticked_repos_covers_at_write_leaves_the_bot_there(api, gh):
    catalog(api, gh)
    api.app_state.auth.owner_email = "ana@acme.example"
    for name in ("product", "docs"):
        put(api, "repositories/Acme/" + name, {"enabled": True})
    put(api, "bots/cpo/repositories", {"mode": "all", "all_access": "write"})
    with api.app_state.store.transaction() as c:  # GitHub misses Acme/docs for a moment: the ask waits on a person
        c.execute("UPDATE repositories SET reachable=0 WHERE full_name='Acme/docs'")
        save_metadata(c, "repositories-confirmed-missing", {"acme/docs": time.time()})
    asked = ask(api, "Acme/docs")
    assert asked["state"] == "open"
    tap(api, asked["id"], "grant")
    got = api.get("/api/v2/bots/cpo/repositories", headers=auth()).json()
    assert (got["mode"], got["all_access"]) == ("all", "write")


def test_a_grant_past_all_ticked_repos_at_write_keeps_every_write_and_its_workflow_flags(api, gh):
    catalog(api, gh)
    api.app_state.auth.owner_email = "ana@acme.example"
    for name in ("product", "docs"):
        put(api, "repositories/Acme/" + name, {"enabled": True})
    put(
        api,
        "bots/cpo/repositories",
        {"mode": "all", "all_access": "write", "all_repos": [{"full_name": "Acme/product", "run_workflows": True}]},
    )
    asked = ask(api, "Acme/bot-sales")  # a bot's repository: All ticked repos never reaches it
    assert asked["state"] == "open"
    assert tap(api, asked["id"], "grant")["state"] == "granted"
    assert reach(api) == {
        "Acme/emp-cpo": "write",
        "Acme/product": "write",
        "Acme/docs": "write",
        "Acme/bot-sales": "read",
    }
    chosen = {r["full_name"]: r for r in api.get("/api/v2/bots/cpo/repositories", headers=auth()).json()["chosen"]}
    assert chosen["Acme/product"].get("run_workflows") is True and not chosen["Acme/docs"].get("run_workflows")


def test_read_only_for_a_bot_on_all_ticked_repos_at_write_gives_that_repository_read_alone(api, gh):
    catalog(api, gh)
    api.app_state.auth.owner_email = "ana@acme.example"
    put(api, "repositories/Acme/product", {"enabled": True})
    put(api, "bots/cpo/repositories", {"mode": "all", "all_access": "write"})
    asked = ask(api, "Acme/docs", "read_write")  # not ticked: it asks
    assert asked["state"] == "open"
    r = api.post(f"/api/v2/access-requests/{asked['id']}/grant", json={"level": "read"}, headers=auth())
    assert r.status_code == 200 and r.json()["state"] == "granted", r.text
    assert reach(api) == {"Acme/emp-cpo": "write", "Acme/product": "write", "Acme/docs": "read"}


def missing(api, name, gone=True):
    """GitHub misses `name` for a moment (a refresh marks it), or reaches it again."""
    with api.app_state.store.transaction() as c:
        c.execute("UPDATE repositories SET reachable=? WHERE full_name=?", (0 if gone else 1, name))
        save_metadata(c, "repositories-confirmed-missing", {name.lower(): time.time()} if gone else {})


def read_only(api, rid):
    r = api.post(f"/api/v2/access-requests/{rid}/grant", json={"level": "read"}, headers=auth())
    assert r.status_code == 200, r.text
    return r.json()


def test_read_only_lowers_a_repository_github_reaches_again_at_write_to_read(api, gh):
    catalog(api, gh)
    api.app_state.auth.owner_email = "ana@acme.example"
    for name in ("product", "docs"):
        put(api, "repositories/Acme/" + name, {"enabled": True})
    put(api, "bots/cpo/repositories", {"mode": "all", "all_access": "write"})
    missing(api, "Acme/docs")
    asked = ask(api, "Acme/docs", "read_write")
    assert asked["state"] == "open"
    missing(api, "Acme/docs", gone=False)  # GitHub reaches it again, at All ticked repos' Write
    assert read_only(api, asked["id"])["state"] == "granted"
    assert reach(api) == {"Acme/emp-cpo": "write", "Acme/product": "write", "Acme/docs": "read"}


def test_read_only_where_all_ticked_repos_already_gives_read_keeps_the_bot_there(api, gh):
    catalog(api, gh)
    api.app_state.auth.owner_email = "ana@acme.example"
    for name in ("product", "docs"):
        put(api, "repositories/Acme/" + name, {"enabled": True})
    put(api, "bots/cpo/repositories", {"mode": "all", "all_access": "read"})
    asked = ask(api, "Acme/docs", "read_write")
    assert asked["state"] == "open"
    assert read_only(api, asked["id"])["state"] == "granted"
    got = api.get("/api/v2/bots/cpo/repositories", headers=auth()).json()
    assert (got["mode"], got["all_access"]) == ("all", "read")


def test_read_only_on_a_repository_github_misses_closes_the_request_and_frees_its_task(api, gh):
    # Read only is configured at once, as any grant is, whether GitHub reaches the repository this minute or not.
    from backend import reconnects
    from backend.store import H

    catalog(api, gh)
    api.app_state.auth.owner_email = "ana@acme.example"
    for name in ("product", "docs"):
        put(api, "repositories/Acme/" + name, {"enabled": True})
    put(api, "bots/cpo/repositories", {"mode": "all", "all_access": "write"})
    missing(api, "Acme/docs")
    with api.app_state.store.transaction() as c:
        tid = H.task_create(c, "human:ana", "Review the docs", "Details.", "bot:cpo", lint=False)["id"]
    asked = ask(api, "Acme/docs", "read_write", task=tid)
    with api.app_state.store.read() as c:
        assert reconnects.hold(c, tid) is not None
    done = read_only(api, asked["id"])
    assert (done["state"], done["level"]) == ("granted", "read")
    with api.app_state.store.read() as c:
        assert reconnects.hold(c, tid) is None
    chosen = {
        r["full_name"]: r["access"] for r in api.get("/api/v2/bots/cpo/repositories", headers=auth()).json()["chosen"]
    }
    assert chosen["Acme/docs"] == "read"


def test_read_only_wakes_only_its_own_tasks_and_a_separate_read_request_settles_as_usual(api, gh):
    from backend import reconnects
    from backend.store import H

    catalog(api, gh)
    api.app_state.auth.owner_email = "ana@acme.example"
    for name in ("product", "docs"):
        put(api, "repositories/Acme/" + name, {"enabled": True})
    put(api, "bots/cpo/repositories", {"mode": "all", "all_access": "write"})
    missing(api, "Acme/docs")
    with api.app_state.store.transaction() as c:
        reads = H.task_create(c, "human:ana", "Read the docs", "Details.", "bot:cpo", lint=False)["id"]
        writes = H.task_create(c, "human:ana", "Fix the docs", "Details.", "bot:cpo", lint=False)["id"]
    reading = ask(api, "Acme/docs", task=reads)
    writing = ask(api, "Acme/docs", "read_write", task=writes)
    assert read_only(api, writing["id"])["state"] == "granted"
    with api.app_state.store.read() as c:
        assert reconnects.hold(c, writes) is None
        assert reconnects.hold(c, reads) is not None  # its own request is still open: GitHub misses Acme/docs
    assert row(api, reading["id"])["state"] == "open"
    missing(api, "Acme/docs", gone=False)
    from backend import access_requests as AR

    with api.app_state.store.transaction() as c:
        AR.settled(c)
    with api.app_state.store.read() as c:
        assert reconnects.hold(c, reads) is None
    assert row(api, reading["id"])["state"] == "granted"


# ------------------------------------------------ the team rules: agent owners give access, repository write when asked
def rules(api, **on):
    put(api, "access/rules", on)
    api.app_state.auth.owner_email = (
        "ana@acme.example"  # the save syncs it from settings, which the fixture leaves empty
    )


def managed_by_riley(api, gh):
    """Riley, a plain member, is above cpo on the org chart and owns nothing; product and bot-sales are in use."""
    catalog(api, gh)
    put(api, "page-owners/tools", {"bot": "cfo"})  # the bot whose chat carries the cards
    api.app_state.auth.owner_email = "ana@acme.example"
    with api.app_state.store.transaction() as c:
        c.execute("UPDATE bot_config SET reports_to='human:riley' WHERE bot='cpo'")
    for name in ("product", "bot-sales"):
        put(api, "repositories/Acme/" + name, {"enabled": True})


def change(api, bot, body, expected=200, token="person-test"):
    r = api.put(
        f"/api/v2/bots/{bot}/repositories", json=body, headers={**auth(token), "Idempotency-Key": uuid.uuid4().hex}
    )
    assert r.status_code == expected, r.text
    return r.json()


def chosen(*grants, **more):
    return {"mode": "chosen", "chosen": [{"full_name": n, "access": a, **more} for n, a in grants]}


def asked_of(api, rid):
    return set(json.loads(row(api, rid)["approvers"]))


def needs(api, person="human:riley"):
    guard = api.app_state.auth
    with api.app_state.store.read() as c:
        who = guard.identity_for_actor(c, person)
        return {x["id"] for x in access_requests.open_for(c, who, api.app_state.vault, guard)}


def test_with_the_rules_off_a_bots_manager_is_not_asked_and_gives_nothing(api, gh):
    managed_by_riley(api, gh)
    asked = ask(api, "Acme/product", "read_write")
    assert asked["state"] == "open" and "human:riley" not in asked_of(api, asked["id"])
    tap(api, asked["id"], "grant", "person-test", expected=403)
    change(api, "cpo", chosen(("Acme/product", "read")), expected=403)
    assert api.get("/api/v2/bots/cpo/repositories", headers=auth("person-test")).json()["can_change"] is False
    assert reach(api) == {"Acme/emp-cpo": "write"}


def test_a_bots_manager_gives_and_takes_back_a_repository_in_use(api, gh):
    managed_by_riley(api, gh)
    rules(api, bot_owners_give_access=True)
    asked = ask(api, "Acme/product", "read_write")
    # The bot's listed owner and the person above it are both asked, and either one finishes it.
    assert {"human:ana", "human:riley"} <= asked_of(api, asked["id"])
    assert asked["id"] in needs(api) and asked["id"] in needs(api, "human:ana")
    assert tap(api, asked["id"], "grant", "person-test")["state"] == "granted"
    assert reach(api) == {"Acme/emp-cpo": "write", "Acme/product": "write"}
    assert api.get("/api/v2/bots/cpo/repositories", headers=auth("person-test")).json()["can_change"] is True
    change(api, "cpo", chosen())
    assert reach(api) == {"Acme/emp-cpo": "write"}
    change(api, "cmo", chosen(("Acme/product", "read")), expected=403)  # a bot Riley does not manage

    # A bot's turn acting with Riley's rights never uses them on itself.
    guard = api.app_state.auth
    with api.app_state.store.read() as c:
        riley = guard.identity_for_actor(c, "human:riley")
        assert guard.gives_access(c, riley, "cpo")
        assert guard.gives_access(c, replace(riley, via="assistant", task_actor="bot:cfo"), "cpo")
        assert not guard.gives_access(c, replace(riley, via="assistant", task_actor="bot:cpo"), "cpo")


def test_what_stays_the_owners_or_an_admins_is_refused_to_a_bots_manager(api, gh):
    managed_by_riley(api, gh)
    rules(api, bot_owners_give_access=True)
    with api.app_state.store.transaction() as c:
        c.execute("UPDATE bot_config SET repo='Acme/bot-sales' WHERE bot='cmo'")

    # A repository not in use, and another bot's own: neither asked of Riley nor theirs to give.
    for name in ("Acme/docs", "Acme/bot-sales"):
        asked = ask(api, name, "read_write")
        assert asked["state"] == "open" and "human:riley" not in asked_of(api, asked["id"]), name
        tap(api, asked["id"], "grant", "person-test", expected=403)
        assert asked["id"] not in needs(api)
    change(api, "cpo", chosen(("Acme/docs", "read")), expected=422)
    change(api, "cpo", chosen(("Acme/bot-sales", "read")), expected=403)

    # Workflows, creating repositories, and a built-in bot.
    for flag in ("run_workflows", "edit_workflows"):
        change(api, "cpo", chosen(("Acme/product", "write"), **{flag: True}), expected=403)
    change(api, "cpo", {"mode": "own", "create_repositories": True}, expected=403)
    change(api, "cpo", {"mode": "own", "create_product_repositories": False}, expected=403)
    change(api, "botops", chosen(("Acme/product", "read")), expected=403)
    assert reach(api) == {"Acme/emp-cpo": "write"}

    # Choices the Owner made before, kept while the bot is on its own repository, do not come back by a manager's hand:
    # neither a bot repository nor a workflow tick.
    change(api, "cpo", chosen(("Acme/bot-sales", "write")), token="owner-test")
    change(api, "cpo", {"mode": "own"}, token="owner-test")
    change(api, "cpo", {"mode": "chosen"}, expected=403)
    change(api, "cpo", chosen(("Acme/product", "write"), run_workflows=True), token="owner-test")
    change(api, "cpo", {"mode": "own"}, token="owner-test")
    change(api, "cpo", {"mode": "chosen"}, expected=403)
    again = ask(api, "Acme/product", "read_write")
    assert "human:riley" not in asked_of(api, again["id"])
    tap(api, again["id"], "grant", "person-test", expected=403)
    assert reach(api) == {"Acme/emp-cpo": "write"}

    # A manager of that other bot too may give its repository.
    with api.app_state.store.transaction() as c:
        c.execute("UPDATE bot_config SET reports_to='human:riley' WHERE bot='cmo'")
    change(api, "cpo", chosen(("Acme/bot-sales", "write")))
    assert reach(api)["Acme/bot-sales"] == "write"


def test_write_is_granted_when_asked_within_the_limits_of_read(api, gh):
    managed_by_riley(api, gh)
    rules(api, repository_write_when_asked=True)
    done = ask(api, "Acme/product", "read_write")
    assert (done["state"], done["auto"], done["kind"]) == ("granted", True, "repository_write")
    assert reach(api) == {"Acme/emp-cpo": "write", "Acme/product": "write"}
    grants = api.get("/api/v2/bots/cpo/repositories", headers=auth()).json()["effective"]
    assert not any(g.get("run_workflows") or g.get("edit_workflows") for g in grants)
    assert json.loads(row(api, done["id"])["cards"])  # the notice card, with Take back
    assert tap(api, done["id"], "take-back")["state"] == "revoked"
    assert reach(api) == {"Acme/emp-cpo": "write"}

    # A bot that read it already reads it still after Take back, and keeps its other reads.
    put(api, "repositories/Acme/docs", {"enabled": True})
    put(api, "bots/cpo/repositories", {"mode": "all", "all_access": "read"})
    raised = ask(api, "Acme/product", "read_write")
    assert raised["auto"] is True
    assert reach(api) == {"Acme/emp-cpo": "write", "Acme/product": "write", "Acme/docs": "read"}
    tap(api, raised["id"], "take-back")
    assert reach(api) == {"Acme/emp-cpo": "write", "Acme/product": "read", "Acme/docs": "read"}


def test_write_when_asked_still_asks_for_a_bot_repository_an_unticked_one_and_a_built_in_bot(api, gh):
    managed_by_riley(api, gh)
    rules(api, repository_write_when_asked=True)
    assert ask(api, "Acme/bot-sales", "read_write")["state"] == "open"
    assert ask(api, "Acme/docs", "read_write")["state"] == "open"
    assert ask(api, "Acme/product", "read_write", bot="botops")["state"] == "open"
    # A workflow tick kept from before would come back with write: a person decides.
    change(api, "cpo", chosen(("Acme/product", "write"), run_workflows=True), token="owner-test")
    change(api, "cpo", {"mode": "own"}, token="owner-test")
    assert ask(api, "Acme/product", "read_write")["state"] == "open"
    assert reach(api) == {"Acme/emp-cpo": "write"}
