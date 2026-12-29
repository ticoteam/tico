"""A computer's heartbeat answer carries no bot list: the computer reads its bots from `runners/assignments` when
the server tells it something changed, so the heartbeat stays small however many bots the computer hosts."""

import json
import uuid

from backend import bot_settings as BS
from backend import events as E
from backend.tests.helpers.api import assign, get, headers, runner  # noqa: F401  (the api fixture)
from backend.tests.helpers.bot_list_reads import add_bots

# Sized like production's shared cloud machine: 53 bots, 20 of them with about 11 KB of written instructions.
BOTS, LONG, INSTRUCTIONS = 53, 20, ("Write plainly and check the numbers before you send. " * 220)[:11_000]
BEAT = {"version": "test", "platform": "test", "readiness": {}}


def hosting(api):
    slugs = ["host-%02d" % i for i in range(BOTS)]
    add_bots(api, {slug: {"instructions": INSTRUCTIONS} if i < LONG else {} for i, slug in enumerate(slugs)})
    computer = runner(api)
    for slug in slugs:
        assign(api, computer, slug)
    return computer, slugs


def beat(api, computer):
    response = api.post(
        "/api/v2/runners/heartbeat", json=BEAT, headers=headers(computer["token"], "heartbeat:" + str(uuid.uuid4()))
    )
    assert response.status_code == 200, response.text[:400]
    return response


def newest(api):
    with api.app.state.store.read() as c:
        return E.latest(c)


def told(api, computer, after):
    """The kinds the computer's event stream (`runners/me/events`) tells it after change `after`."""
    with api.app.state.store.read() as c:
        events, _, _, _ = E.runner_read(c, computer["runner_id"], "runner:" + computer["runner_id"], after)
    return {entry["kind"] for _, entry in events}


def listed(api, computer):
    return {row["bot"]: row for row in get(api, "runners/assignments", computer["token"])}


def test_a_heartbeat_from_a_computer_with_53_bots_answers_under_10_kb(api):
    computer, slugs = hosting(api)
    # The fixture is production's size: the bot list the computer reads separately is still about a quarter megabyte.
    every = get(api, "runners/assignments", computer["token"])
    assert {row["bot"] for row in every} >= set(slugs) and len(json.dumps(every)) > 200_000

    response = beat(api, computer)

    assert len(response.content) < 10_000, len(response.content)
    answer = response.json()
    assert "assignments" not in answer  # the bot list is read apart, never sent with a beat
    assert answer["server_time"] and "worktree_actions" in answer


def test_a_changed_setting_still_reaches_the_computer_through_its_bot_list(api):
    computer, slugs = hosting(api)
    beat(api, computer)
    after = newest(api)

    with api.app.state.store.transaction() as c:
        BS.update(c, slugs[0], {"model": "changed-model", "instructions": "Shorter now."})

    assert "assignments" in told(api, computer, after)
    row = listed(api, computer)[slugs[0]]
    assert row["config"]["model"] == "changed-model" and row["config"]["instructions"] == "Shorter now."
    assert "assignments" not in beat(api, computer).json()


def test_a_bot_moved_between_computers_reaches_both_through_their_bot_lists(api):
    computer, slugs = hosting(api)
    other = runner(api, label="Other Mac")
    beat(api, computer)
    beat(api, other)
    after = newest(api)

    assign(api, other, slugs[1], generation=1)

    assert "assignments" in told(api, computer, after) and "assignments" in told(api, other, after)
    assert slugs[1] not in listed(api, computer)
    assert listed(api, other)[slugs[1]]["generation"] == 2
    assert "assignments" not in beat(api, other).json()


def test_heartbeat_releases_read_connection_before_mutate(api, monkeypatch):
    """POST /api/v2/runners/heartbeat closes its pre-read snapshot connection before queuing on WriterGate,
    so a heartbeat never holds two pooled SQLite connections simultaneously."""
    store = api.app.state.store
    computer = runner(api)
    checked_out = 0
    observed_during_mutate = []
    real_take, real_give, real_mutate = store._take, store._give, store.mutate

    def tracked_take():
        nonlocal checked_out
        c = real_take()
        checked_out += 1
        return c

    def tracked_give(c):
        nonlocal checked_out
        checked_out -= 1
        return real_give(c)

    def tracked_mutate(*args, **kwargs):
        observed_during_mutate.append(checked_out)
        return real_mutate(*args, **kwargs)

    monkeypatch.setattr(store, "_take", tracked_take)
    monkeypatch.setattr(store, "_give", tracked_give)
    monkeypatch.setattr(store, "mutate", tracked_mutate)

    response = beat(api, computer)
    assert response.status_code == 200
    assert observed_during_mutate == [0], (
        f"snapshot connection was still checked out during mutate: {observed_during_mutate}"
    )
    assert checked_out == 0
