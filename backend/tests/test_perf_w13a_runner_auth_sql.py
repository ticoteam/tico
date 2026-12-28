"""A runner's or its bot's request is authorized from the `runners` table alone: `runners_with_state` also reads the
computer's readiness document, which only a caller that uses the row (claim, heartbeat) pays for."""

import re

import pytest

from backend.auth import Identity, validate_identity
from backend.compute_pool import REVOKING
from backend.store import H, Problem
from backend.tests.helpers.api import post, runner, setup_attempt
from backend.tests.helpers.claim_statements import traced


def reads(statements, table):
    return [s for s in statements if re.search(rf"\bFROM {table}\b", s)]


def who_is(machine):
    return Identity("runner:" + machine["runner_id"], "runner", runner_id=machine["runner_id"])


def headers_of(token):
    return {"authorization": "Bearer " + token}


def end(api, machine, how):
    """The computer's credential stops working: `revoked`, or `returning` (its guests are still being handed back)."""
    rid = machine["runner_id"]
    with api.app.state.store.transaction() as c:
        if how == "revoked":
            c.execute("UPDATE runners SET revoked_at=? WHERE id=?", (H.now(), rid))
        else:
            c.execute("UPDATE runners SET token_hash=? WHERE id=?", (REVOKING + rid, rid))


def test_an_event_batch_and_a_renewal_never_read_the_runner_state(api):
    machine, _, attempt = setup_attempt(api)
    path, token = f"attempts/{attempt['id']}/", machine["token"]
    batch = {"events": [{"seq": 1, "kind": "message", "payload": {"text": "Synthetic output."}}]}
    with traced(api) as seen:
        post(api, path + "events", batch, token)
    assert reads(seen, "runners") and not reads(seen, "runners_with_state"), seen

    with traced(api) as seen:
        post(api, path + "renew", {}, token)  # a fresh lease is answered from the read snapshot
    assert reads(seen, "runners") and not reads(seen, "runners_with_state"), seen

    near = H.shift(H.now(), seconds=10)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE attempts SET lease_until=? WHERE id=?", (near, attempt["id"]))
    with traced(api) as seen:
        renewed = post(api, path + "renew", {}, token)  # a lease close to its end is renewed under the write lock
    assert renewed["lease_until"] > near
    assert reads(seen, "runners") and not reads(seen, "runners_with_state"), seen


def test_a_runner_token_is_authenticated_with_one_read_of_its_computer(api):
    machine = runner(api)
    with traced(api) as seen:
        who = api.app.state.auth.authenticate(headers_of(machine["token"]))
    assert who == who_is(machine)
    assert len(reads(seen, "runners")) == 1 and not reads(seen, "runners_with_state"), seen


@pytest.mark.parametrize("how", ["revoked", "returning"])
def test_an_ended_computer_and_its_running_bot_are_refused(api, how):
    machine, _, attempt = setup_attempt(api)
    auth, store = api.app.state.auth, api.app.state.store
    assert auth.authenticate(headers_of(attempt["token"])).role == "bot"
    end(api, machine, how)
    with pytest.raises(Problem) as refused:
        auth.authenticate(headers_of(machine["token"]))
    assert (refused.value.code, refused.value.status) == ("identity", 401)
    with pytest.raises(Problem) as refused:
        auth.authenticate(headers_of(attempt["token"]))
    assert (refused.value.code, refused.value.status) == ("revoked", 401)
    # A request that was authenticated before the computer ended is refused again under the write lock.
    with store.read() as c, pytest.raises(Problem) as refused:
        validate_identity(c, who_is(machine))
    assert (refused.value.code, refused.value.status) == ("revoked", 401)


def test_only_a_runner_found_by_its_token_skips_the_second_check(api):
    api.app.state.auth.settings.test_identities["ghost-test"] = Identity("runner:ghost", "runner", runner_id="ghost")
    with pytest.raises(Problem) as refused:
        api.app.state.auth.authenticate(headers_of("ghost-test"))
    assert refused.value.code == "revoked"


def test_an_attempt_refuses_other_callers_and_a_rehearsal_and_runner_still_gives_the_whole_row(api, monkeypatch):
    machine, _, attempt = setup_attempt(api)
    execution, store, who = api.app.state.execution, api.app.state.store, who_is(machine)
    with store.read() as c:
        assert execution.attempt(c, who, attempt["id"], reading=True)["id"] == attempt["id"]
        row = execution.runner(c, who)
        view = c.execute("SELECT * FROM runners_with_state WHERE id=?", (who.runner_id,)).fetchone()
        assert dict(row) == dict(view) and "ops" in row["readiness"]
        for call in (lambda w: execution.attempt(c, w, attempt["id"], reading=True), lambda w: execution.runner(c, w)):
            with pytest.raises(Problem) as refused:
                call(Identity("human:ana", "owner", "ana@acme.example"))
            assert (refused.value.code, refused.value.status) == ("identity", 403)
            with monkeypatch.context() as patched:
                patched.setattr(store.settings, "rehearsal", True)
                with pytest.raises(Problem) as refused:
                    call(who)
            assert (refused.value.code, refused.value.status) == ("rehearsal", 409)
