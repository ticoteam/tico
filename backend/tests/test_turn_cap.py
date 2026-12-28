"""Routine work is claimed while a routine place is free (start_places.routine_limit) and stops one short of twice the
turn limit (routine_live_limit): the last place and the last lease wait for a person's message. Each ended lease frees
one for the next claim. A parked turn (a login or other pre-start wait) counts toward the claims but takes no start
place, so it does not stop other work from starting."""

from backend import start_places
from backend.store import H
from backend.tests.helpers.api import claim, post  # noqa: F401  (api is a fixture)
from backend.tests.helpers.task_lanes import new_task, task_bot
from backend.tests.helpers.turns_at_once import set_computer
from backend.views import free_turn


def live_turns(api, machine):
    with api.app.state.store.read() as c:
        return sum(start_places.live(c, machine['runner_id']).values())


def end_lease(api, attempt):
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE attempts SET lease_until=? WHERE id=?", (H.shift(H.now(), seconds=-1), attempt['id']))


def park(api, machine, attempt, reason='shared login'):
    post(api, f"attempts/{attempt['id']}/start-place", {'waiting': reason}, machine['token'])


def free_here(api, machine):
    with api.app.state.store.read() as c:
        return free_turn(c, 'ops', {'machine': {'runner_id': machine['runner_id'], 'label': 'Test Mac'}})


def claim_parked(api, machine):
    attempt = claim(api, machine)
    assert attempt is not None
    park(api, machine, attempt)
    return attempt


def claims_stop_one_short_of_twice_the_capacity_and_each_ended_lease_frees_one_more(api, machine):
    held = [claim_parked(api, machine) for _ in range(5)]
    assert claim(api, machine) is None
    assert live_turns(api, machine) == 5
    for _ in range(4):
        end_lease(api, held.pop(0))
        held.append(claim_parked(api, machine))
        assert claim(api, machine) is None
        assert live_turns(api, machine) == 5


def a_parked_turn_does_not_block_a_claim_but_a_routine_turn_in_a_place_does(api, machine):
    first = claim(api, machine)
    assert first is not None
    assert claim(api, machine) is None  # the second place is a person's
    park(api, machine, first)
    # The parked turn counts toward the claims but takes no start place, so the next claim goes through.
    assert claim(api, machine) is not None
    assert claim(api, machine) is None
    assert live_turns(api, machine) == 2


def a_claim_one_short_of_twice_the_capacity_is_refused_while_its_turns_are_parked(api, machine):
    held = [claim_parked(api, machine) for _ in range(3)]
    assert claim(api, machine) is None
    assert live_turns(api, machine) == 3
    end_lease(api, held[0])  # a parked turn ends: its claim frees one
    assert claim(api, machine) is not None
    assert claim(api, machine) is None


def turns_at_once_below_capacity_caps_the_leases_by_that_limit(api, machine):
    assert set_computer(api, machine, 2)["turn_limit"] == 2
    a_claim_one_short_of_twice_the_capacity_is_refused_while_its_turns_are_parked(api, machine)


def free_turn_says_no_place_when_its_starts_or_its_claims_are_full(api, machine):
    first = claim(api, machine)
    assert free_here(api, machine) == 'Test Mac'  # the one routine place is taken
    park(api, machine, first)
    assert free_here(api, machine) == ''  # a parked turn takes no start place: a turn can start now
    claim_parked(api, machine)
    claim_parked(api, machine)
    assert free_here(api, machine) == 'Test Mac'  # three claims are held: no more routine work can be claimed
    assert claim(api, machine) is None


def running_turns(api, machine):
    with api.app.state.store.read() as c:
        return c.execute(
            "SELECT count(*) FROM attempts WHERE runner_id=? AND state='running'", (machine['runner_id'],)
        ).fetchone()[0]


def a_claim_leased_before_the_limit_drops_starts_nothing_until_a_place_frees(api, machine):
    """ "Turns at once" lowered from 3 to 1 before the runner hears of it. A turn parked before that reserves no place
    while the first turn runs: its start is refused and one turn runs. Once the first turn ends, the same claim takes the
    place and starts."""
    assert set_computer(api, machine, 3)["turn_limit"] == 3
    second = claim_parked(api, machine)
    first = claim(api, machine)
    assert post(api, f"attempts/{first['id']}/start-place", {}, machine["token"])["reserved"] is True
    post(api, f"attempts/{first['id']}/started", {"thread_id": "first-run"}, machine["token"])
    assert set_computer(api, machine, 1)["turn_limit"] == 1
    assert claim(api, machine) is None
    post(api, f"attempts/{second['id']}/started", {"thread_id": "second-run"}, machine["token"], expected=409)
    assert running_turns(api, machine) == 1
    post(
        api, f"attempts/{first['id']}/complete", {"outcome": "interrupted", "text": "", "last_seq": 0}, machine["token"]
    )
    assert post(api, f"attempts/{second['id']}/start-place", {}, machine["token"])["reserved"] is True
    post(api, f"attempts/{second['id']}/started", {"thread_id": "second-run"}, machine["token"])
    assert running_turns(api, machine) == 1


def free_every_place(api, machine):
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE attempts SET lease_until=? WHERE runner_id=?", (H.shift(H.now(), seconds=-1), machine['runner_id'])
        )


def test_routine_claims_stop_one_short_of_twice_the_capacity_and_a_parked_turn_takes_no_start_place(api):
    machine = task_bot(api, lanes=True, capacity=2)
    for i in range(40):
        new_task(api, f"job {i}")
    for story in (
        a_parked_turn_does_not_block_a_claim_but_a_routine_turn_in_a_place_does,
        a_claim_one_short_of_twice_the_capacity_is_refused_while_its_turns_are_parked,
        free_turn_says_no_place_when_its_starts_or_its_claims_are_full,
    ):
        story(api, machine)
        free_every_place(api, machine)
        assert live_turns(api, machine) == 0


def test_the_claim_bound_follows_the_turn_limit_and_a_lowered_limit_starts_nothing_until_a_place_frees(api):
    machine = task_bot(api, lanes=True, capacity=3)
    for i in range(40):
        new_task(api, f"job {i}")
    claims_stop_one_short_of_twice_the_capacity_and_each_ended_lease_frees_one_more(api, machine)
    free_every_place(api, machine)
    turns_at_once_below_capacity_caps_the_leases_by_that_limit(api, machine)
    free_every_place(api, machine)
    a_claim_leased_before_the_limit_drops_starts_nothing_until_a_place_frees(api, machine)
