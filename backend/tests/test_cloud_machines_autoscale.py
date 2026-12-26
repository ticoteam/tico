"""Auto-Base scaling (backend/cloud_machines_autoscale.py) and the gentle moves between Bases
(cloud_machines_bases.gentle_rebalance), on the fictional company with a fake HQ and a fake clock (`cloud.at[0]`).
Disks are 100 GB: 5 GB free is nearly full, 20 not roomy, 30 and up roomy."""

import json

import pytest

from backend import cloud_machines as CM, cloud_machines_autoscale as A, cloud_machines_bases as B
from backend import cloud_machines_pressure as P
from backend.store import H
from backend.tests.helpers.api import get, post, runner
from backend.tests.helpers.cloud_machines import reported
from backend.tests.helpers.cloud_machines import cloud, events  # noqa: F401
from backend.tests.helpers.cloud_machines_shared import balance, base_computer, bases_of, disk, on_base

HOUR, DAY = 3600, 86400


def put(cloud, key, value):
    with cloud.store.transaction() as c:
        c.execute(
            "INSERT INTO registry_metadata VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, json.dumps(value)),
        )


def capped(cloud, max_cpu=64):
    """HQ's listed CPU cap: 64 leaves room for 7 Large Bases and one overflow machine."""
    with cloud.store.read() as c:
        listed = json.loads(c.execute("SELECT value FROM registry_metadata WHERE key=?", (CM.SIZES_KEY,)).fetchone()[0])
    put(cloud, CM.SIZES_KEY, {**listed, "caps": {**listed.get("caps", {}), "max_cpu": max_cpu}})


def ledger(cloud, *buckets, kept=None):
    """The pressure ledger, `buckets` as (hours ago, {field: n}), begun `kept` hours ago (its oldest bucket's by
    default)."""
    hour = int(cloud.at[0] // HOUR)
    put(cloud, P.SINCE_KEY, hour - (kept if kept is not None else max([0, *(ago for ago, _ in buckets)])))
    put(
        cloud,
        P.KEY,
        sorted(
            ({"h": hour - ago, "sat": 0, "ovf": 0, "ovb": 0, "peak": 0, **fields} for ago, fields in buckets),
            key=lambda b: b["h"],
        ),
    )


def changed(cloud, ago, was, to):
    put(cloud, CM.BASES_CHANGE_KEY, {"at": cloud.at[0] - ago, "from": was, "to": to, "reason": "load", "by": "tico"})


def count(cloud):
    with cloud.store.read() as c:
        return CM.bases(c)


def last_change(cloud):
    with cloud.store.read() as c:
        return CM.bases_change(c)


def turns(cloud, bot, minutes, ago=HOUR):
    """A finished turn of `bot` of `minutes`, ended `ago` seconds before now."""
    end = cloud.at[0] - ago
    with cloud.store.transaction() as c:
        c.execute(
            "INSERT INTO attempts(id,bot_id,state,created_at,started_at,finished_at) VALUES(?,?,'completed',?,?,?)",
            (H.new_id(), bot, CM.stamp(end - 60 * minutes), CM.stamp(end - 60 * minutes), CM.stamp(end)),
        )


def test_the_default_is_auto_from_one_base_and_a_person_fixes_or_floors_the_count(cloud):
    put(cloud, CM.BASES_KEY, 2)  # a count chosen before auto shipped
    shared = get(cloud.api, "cloud-machines")["shared"]
    assert (shared["bases"], shared["bases_mode"], shared["bases_min"], shared["bases_change"]) == (2, "auto", 1, None)
    assert shared["bases_max"] == 1  # HQ has listed no CPU cap: auto adds nothing
    capped(cloud, 64)
    assert get(cloud.api, "cloud-machines")["shared"]["bases_max"] == 7
    capped(cloud, 40)
    assert get(cloud.api, "cloud-machines")["shared"]["bases_max"] == 4

    body = post(cloud.api, "cloud-machines/shared", {"bases": 3})["shared"]  # a number alone fixes it
    assert (body["bases"], body["bases_mode"], body["bases_min"]) == (3, "fixed", 1)
    assert body["bases_change"]["from"] == 2 and body["bases_change"]["to"] == 3
    assert body["bases_change"]["reason"] == "person" and body["bases_change"]["by"].startswith("human:")
    body = post(cloud.api, "cloud-machines/shared", {"bases_mode": "auto", "bases_min": 4})["shared"]
    assert (body["bases"], body["bases_mode"], body["bases_min"]) == (4, "auto", 4)  # raised to the floor now
    body = post(cloud.api, "cloud-machines/shared", {"bases_mode": "fixed"})["shared"]
    assert (body["bases"], body["bases_mode"], body["bases_min"]) == (4, "fixed", 4)
    post(cloud.api, "cloud-machines/shared", {"bases_min": 9}, expected=422)
    post(cloud.api, "cloud-machines/shared", {"bases_mode": "sometimes"}, expected=422)
    assert [json.loads(e["detail"])["to"] for e in events(cloud, "cloud_machine.bases_changed")] == [3, 4]


def test_a_base_is_added_after_six_hours_nearly_full_with_no_room_elsewhere(cloud):
    capped(cloud)
    one = base_computer(cloud, CM.SHARED, 12)
    on_base(cloud, one, "ops", "finance")
    disk(cloud, one, 12, ("ops", "finance"))
    balance(cloud)
    cloud.at[0] += 5 * HOUR
    disk(cloud, one, 30, ("ops", "finance"))  # a clean-up freed room for a while: the six hours start again
    balance(cloud)
    disk(cloud, one, 12, ("ops", "finance"))
    cloud.at[0] += 10
    balance(cloud)
    cloud.at[0] += 6 * HOUR - 10
    balance(cloud)
    assert count(cloud) == 1
    cloud.at[0] += 10
    balance(cloud)
    assert count(cloud) == 2 and last_change(cloud)["reason"] == "disk" and last_change(cloud)["by"] == H.TICO_ACTOR
    # The new Base gets a bot at once, so its machine is made now; the bot stays put for gentle moves.
    assert bases_of(cloud, "ops", "finance") == {"finance": "_shared:2", "ops": CM.SHARED}
    assert [json.loads(e["detail"])["reason"] for e in events(cloud, "cloud_machine.base_moved")] == ["base_added"]
    with cloud.store.read() as c:
        assert B.settled(c, "finance", cloud.at[0])


def test_no_base_is_added_for_disk_while_another_base_has_room(cloud):
    capped(cloud)
    put(cloud, CM.BASES_KEY, 2)
    one = base_computer(cloud, CM.SHARED, 12)
    two = base_computer(cloud, "_shared:2", 30)
    on_base(cloud, one, "ops")  # not published: nothing can move, so Base 1 stays full
    balance(cloud)
    cloud.at[0] += 7 * HOUR
    balance(cloud)
    assert count(cloud) == 2
    disk(cloud, two, 20)  # now no Base has room: Base 1 has been nearly full for seven hours
    disk(cloud, one, 12, ("ops",))  # and ops can move to a new one
    balance(cloud)
    assert count(cloud) == 3 and last_change(cloud)["reason"] == "disk"


def test_a_base_is_added_after_two_hours_critically_low_when_no_sibling_is_roomy(cloud):
    capped(cloud)
    put(cloud, CM.BASES_KEY, 2)
    one = base_computer(cloud, CM.SHARED, 20)  # under 25% roomy bar, above 15% low_disk bar
    two = base_computer(cloud, "_shared:2", 6)  # critically low (6% < 8% and 6 GB < 8 GB)
    on_base(cloud, one, "ops")
    on_base(cloud, two, "finance")
    with cloud.store.transaction() as c:
        CM.save(c, "finance", base="_shared:2")
    disk(cloud, one, 20, ("ops",))  # under 25% roomy bar, above 15% low_disk bar
    disk(cloud, two, 6)  # finance unpublished so hourly rebalance does not move it onto Base 1 yet
    balance(cloud)
    # Before 2 hours: nothing added.
    cloud.at[0] += 2 * HOUR - 10
    balance(cloud)
    assert count(cloud) == 2
    # Recovers above 8% before 2 hours: the 2-hour timer resets.
    disk(cloud, two, 10)
    balance(cloud)
    assert count(cloud) == 2
    # Drops back to 6%: starts fresh 2-hour clock.
    cloud.at[0] += 10
    disk(cloud, two, 6)
    balance(cloud)
    cloud.at[0] += 2 * HOUR - 10
    balance(cloud)
    assert count(cloud) == 2
    # At 2 hours continuous: if Base 1 IS roomy (>=25% free), disk_critical must NOT add a 3rd Base (rebalance already
    # has room on Base 1, preventing runaway scaling when one Base has a stuck disk).
    cloud.at[0] += 10
    disk(cloud, one, 60, ("ops",))
    disk(cloud, two, 6, ("finance",))
    put(cloud, B.MOVED_KEY + "_shared:2", cloud.at[0])
    balance(cloud)
    assert count(cloud) == 2
    # Once no sibling Base is roomy (Base 1 at 20% free), disk_critical fires at 2 hours and moves a bot off Base 2.
    disk(cloud, one, 20, ("ops",))
    disk(cloud, two, 6, ("finance",))
    put(cloud, B.MOVED_KEY + "_shared:2", cloud.at[0])
    balance(cloud)
    assert count(cloud) == 3
    assert last_change(cloud)["reason"] == "disk_critical" and last_change(cloud)["by"] == H.TICO_ACTOR
    assert bases_of(cloud, "ops", "finance") == {"ops": CM.SHARED, "finance": "_shared:3"}
    pool = get(cloud.api, "cloud-machines")["shared"]["pool"]
    assert pool["last_change"]["summary"] == "Added a Base: a Base stayed critically low on disk"


def test_critical_disk_respects_cooldown_max_bases_and_fixed_mode(cloud):
    capped(cloud, 24)  # room for 2 Bases (16 CPU + 8 CPU overflow)
    put(cloud, CM.BASES_KEY, 2)
    one = base_computer(cloud, CM.SHARED, 20)
    two = base_computer(cloud, "_shared:2", 6)
    on_base(cloud, one, "ops")
    on_base(cloud, two, "finance")
    with cloud.store.transaction() as c:
        CM.save(c, "finance", base="_shared:2")
    disk(cloud, one, 20, ("ops",))
    disk(cloud, two, 6, ("finance",))
    put(cloud, B.MOVED_KEY + "_shared:2", cloud.at[0])
    changed(cloud, HOUR, 1, 2)  # within UP_COOLDOWN (6h)
    balance(cloud)
    cloud.at[0] += 2 * HOUR
    put(cloud, B.MOVED_KEY + "_shared:2", cloud.at[0])
    # Blocked by both UP_COOLDOWN and max_bases (2).
    balance(cloud)
    assert count(cloud) == 2
    # Lift max_bases, still blocked by UP_COOLDOWN (only 3h elapsed).
    capped(cloud, 64)
    balance(cloud)
    assert count(cloud) == 2
    # Fixed mode blocks even after cooldown passes.
    post(cloud.api, "cloud-machines/shared", {"bases": 2})
    cloud.at[0] += 6 * HOUR
    put(cloud, B.MOVED_KEY + "_shared:2", cloud.at[0])
    balance(cloud)
    assert count(cloud) == 2
    # Back to auto after cooldown: recover Base 2 above low_disk, then drop back to 6% for 2h to test disk_critical.
    post(cloud.api, "cloud-machines/shared", {"bases_mode": "auto"})
    disk(cloud, two, 20, ("finance",))
    balance(cloud)
    cloud.at[0] += 6 * HOUR
    disk(cloud, two, 6, ("finance",))
    balance(cloud)
    cloud.at[0] += 2 * HOUR
    put(cloud, B.MOVED_KEY + "_shared:2", cloud.at[0])
    balance(cloud)
    assert count(cloud) == 3 and last_change(cloud)["reason"] == "disk_critical"


def test_a_base_is_added_for_load_only_when_turns_wait_for_hours(cloud):
    # The cooldown expires just after the pressure ledger rolls into a new hour.
    cloud.at[0] += 5 - cloud.at[0] % HOUR
    capped(cloud, 32)  # room for 3 Bases
    one = base_computer(cloud, CM.SHARED, 50)
    on_base(cloud, one, "ops", "finance")
    disk(cloud, one, 50, ("ops", "finance"))
    turns(cloud, "ops", 90)
    turns(cloud, "finance", 10)
    hot = [(0, {"sat": 36}), (1, {"sat": 36}), (2, {"sat": 36})]
    ovf = [(5, {"ovf": 200}), (20, {"ovf": 160})]
    for buckets in (ovf, [(0, {"sat": 60}), *ovf]):  # overflow alone, one hot hour
        ledger(cloud, *buckets)
        balance(cloud)
        assert count(cloud) == 1
    ledger(cloud, *hot)  # with overflow off, nothing else runs the turns that wait
    balance(cloud)
    assert count(cloud) == 2 and last_change(cloud)["reason"] == "load"
    assert bases_of(cloud, "finance", "ops") == {"finance": CM.SHARED, "ops": "_shared:2"}  # the busiest bot
    balance(cloud)  # Base 2 is being made
    assert count(cloud) == 2
    base_computer(cloud, "_shared:2", 50)
    cloud.at[0] += 6 * HOUR - 10
    ledger(cloud, *hot, *ovf)
    balance(cloud)
    assert count(cloud) == 2  # still within the six-hour cooldown
    cloud.at[0] += 10
    ledger(cloud, *hot, *ovf)  # hold pressure steady across the hour boundary
    balance(cloud)
    assert count(cloud) == 3
    base_computer(cloud, "_shared:3", 50)
    cloud.at[0] += 6 * HOUR
    ledger(cloud, *hot, *ovf)
    balance(cloud)
    assert count(cloud) == 3  # HQ's CPU cap


def test_the_most_bases_counts_each_base_at_base_1s_size(cloud):
    """Every Base is made at Base 1's size: at HQ's sizes (Large 8 CPUs, XLarge 16) a 64-CPU cap holds three XLarge
    Bases and the overflow machine's 8, not seven."""
    hq_sizes = [{"name": "large", "cpu": 8}, {"name": "xlarge", "cpu": 16}]
    put(cloud, CM.SIZES_KEY, {"sizes": hq_sizes, "caps": {"max_cpu": 64}})
    with cloud.store.transaction() as c:
        CM.ensure_shared(c)
        assert CM.max_bases(c) == 7
        CM.save(c, CM.SHARED, size="xlarge")
        assert CM.max_bases(c) == 3


def test_an_added_base_hq_will_not_make_is_taken_back_and_its_bot_goes_home(cloud):
    """HQ refusing the new Base's create leaves it with no computer and a problem: no bot is placed on it, and the add
    is taken back at once (no week's wait after an add), so its bot returns to Base 1 and scaling is not stuck behind a
    Base forever being made."""
    capped(cloud)
    one = base_computer(cloud, CM.SHARED, 50, hq=True)
    on_base(cloud, one, "ops", "finance")
    disk(cloud, one, 50, ("ops",))
    ledger(cloud, (0, {"sat": 60}), (1, {"sat": 60}), (2, {"sat": 60}), (3, {"ovf": 600}))
    balance(cloud)
    assert count(cloud) == 2 and bases_of(cloud, "ops") == {"ops": "_shared:2"}
    with cloud.store.transaction() as c:  # what the manager records when HQ refuses the create
        CM.save(c, "_shared:2", problem="hq:cpu_cap", problem_at=H.now())
        assert CM.roomiest_base(c, at=cloud.at[0]) == CM.SHARED
        assert A.plan(c, cloud.at[0]) == (1, "create_failed")
        assert B.wanted(c, cloud.at[0], looks=("up",))
    balance(cloud)
    assert count(cloud) == 1 and last_change(cloud)["reason"] == "create_failed"
    assert bases_of(cloud, "ops") == {"ops": CM.SHARED} and cloud.row("_shared:2") is None
    with cloud.store.read() as c:
        assert c.execute("SELECT runner_id FROM assignments WHERE bot='ops'").fetchone()[0] == one["runner_id"]
        assert A.plan(c, cloud.at[0]) is None


def test_an_unreadable_move_mark_reads_as_none(cloud):
    """A move mark that is not a number never stops the look: the Base reads as not having given a bot."""
    put(cloud, CM.BASES_KEY, 2)
    one = base_computer(cloud, CM.SHARED, 5)
    base_computer(cloud, "_shared:2", 50)
    on_base(cloud, one, "ops")
    with cloud.store.transaction() as c:
        CM.put_meta(c, B.MOVED_KEY + CM.SHARED, "not a time")
        assert B.due(c, cloud.at[0]) == [CM.SHARED]
        assert B.wanted(c, cloud.at[0])


def test_a_load_add_waits_for_a_bot_that_can_move_to_the_new_base(cloud):
    capped(cloud)
    one = base_computer(cloud, CM.SHARED, 50)
    on_base(cloud, one, "ops", "finance")  # neither checkout published yet: neither can move
    ledger(cloud, (0, {"sat": 60}), (1, {"sat": 60}), (2, {"sat": 60}), (3, {"ovf": 600}))
    balance(cloud)
    assert count(cloud) == 1 and cloud.row("_shared:2") is None
    disk(cloud, one, 50, ("ops",))
    balance(cloud)
    assert count(cloud) == 2 and bases_of(cloud, "ops", "finance") == {"ops": "_shared:2", "finance": CM.SHARED}


def test_a_fixed_count_or_a_closed_company_never_scales(cloud, monkeypatch):
    capped(cloud)
    one = base_computer(cloud, CM.SHARED, 50)
    on_base(cloud, one, "ops")
    disk(cloud, one, 50, ("ops",))
    ledger(cloud, (0, {"sat": 60}), (1, {"sat": 60}), (2, {"sat": 60}), (3, {"ovf": 600}))
    post(cloud.api, "cloud-machines/shared", {"bases": 1})
    cloud.at[0] += 6 * HOUR
    ledger(cloud, (0, {"sat": 60}), (1, {"sat": 60}), (2, {"sat": 60}), (3, {"ovf": 600}))
    balance(cloud)
    assert count(cloud) == 1
    post(cloud.api, "cloud-machines/shared", {"bases_mode": "auto"})
    cloud.at[0] += 6 * HOUR
    ledger(cloud, (0, {"sat": 60}), (1, {"sat": 60}), (2, {"sat": 60}), (3, {"ovf": 600}))
    with cloud.store.read() as c:
        assert A.plan(c, cloud.at[0]) == (2, "load")
    with monkeypatch.context() as m:
        m.setattr(CM.cloud_access, "frozen", lambda c: True)
        balance(cloud)
        assert count(cloud) == 1
    balance(cloud)
    assert count(cloud) == 2


def quiet_pair(cloud, free_gb=80):
    """Two Bases on auto, each with `free_gb` free, an add 8 days ago, and three quiet days in a ledger kept four."""
    capped(cloud)
    put(cloud, CM.BASES_KEY, 2)
    one = base_computer(cloud, CM.SHARED, free_gb)
    two = base_computer(cloud, "_shared:2", free_gb)
    changed(cloud, 8 * DAY, 1, 2)
    ledger(cloud, (96, {"sat": 30, "ovf": 300, "peak": 3}), (50, {"ovf": 60, "peak": 2}), (10, {"peak": 1}))
    return one, two


def test_a_base_is_removed_after_three_quiet_days_when_the_rest_hold_the_work(cloud):
    one, two = quiet_pair(cloud)
    on_base(cloud, two, "ops")
    disk(cloud, two, 80, ("ops",))
    balance(cloud)
    assert count(cloud) == 1 and last_change(cloud)["reason"] == "quiet"
    balance(cloud)  # drain empties Base 2 and deletes it
    assert bases_of(cloud, "ops") == {"ops": CM.SHARED} and cloud.row("_shared:2")["deleting"]


@pytest.mark.parametrize(
    "case", ["recent_add", "recent_change", "full_disk", "floor", "fresh_ledger", "waited", "overflow", "peak"]
)
def test_no_base_is_removed_unless_every_condition_holds(cloud, case):
    one, two = quiet_pair(cloud, free_gb=60 if case == "full_disk" else 80)
    if case == "full_disk":  # 40 GB of sessions brought to Base 1 would leave it 20% free
        on_base(cloud, two, "ops")
        disk(cloud, two, 60, ("ops",))
    if case == "recent_add":
        changed(cloud, DAY - 60, 1, 2)
    if case == "recent_change":
        changed(cloud, DAY - 60, 3, 2)
    if case == "floor":
        post(cloud.api, "cloud-machines/shared", {"bases_mode": "auto", "bases_min": 2})
        changed(cloud, 8 * DAY, 1, 2)
    if case == "fresh_ledger":
        ledger(cloud, (60, {"peak": 1}))
    if case == "waited":
        ledger(cloud, (96, {"peak": 1}), (40, {"sat": 1}))
    if case == "overflow":
        ledger(cloud, (96, {"peak": 1}), (5, {"ovf": 61}))
    if case == "peak":
        ledger(cloud, (96, {"peak": 1}), (30, {"peak": 2}))  # Base 1 alone takes 3 routine turns: 60% is 1.8
    balance(cloud)
    assert count(cloud) == 2


def test_an_idle_ledger_kept_three_days_is_quiet_and_a_new_one_is_not(cloud):
    one, two = quiet_pair(cloud)
    on_base(cloud, two, "ops")
    disk(cloud, two, 80, ("ops",))
    ledger(cloud, kept=3 * 24 - 1)  # nothing ever pressed, but the ledger began under three days ago
    balance(cloud)
    assert count(cloud) == 2
    cloud.at[0] += HOUR
    balance(cloud)
    assert count(cloud) == 1 and last_change(cloud)["reason"] == "quiet"


def test_a_base_being_emptied_is_kept_when_an_add_is_due_again(cloud):
    one, two = quiet_pair(cloud)
    on_base(cloud, two, "ops")  # not published: it stays on Base 2 while Base 2 is emptied
    balance(cloud)
    assert count(cloud) == 1
    with cloud.store.read() as c:
        assert B.extra(c) == ["_shared:2"]
    hot = [(0, {"sat": 60}), (1, {"sat": 60}), (2, {"sat": 60}), (3, {"ovf": 600})]
    ledger(cloud, *hot)
    balance(cloud)
    assert count(cloud) == 1  # six hours after the last change
    cloud.at[0] += 6 * HOUR
    ledger(cloud, *hot)
    balance(cloud)
    assert count(cloud) == 2 and last_change(cloud)["reason"] == "load"
    assert bases_of(cloud, "ops") == {"ops": "_shared:2"} and not cloud.row("_shared:2")["deleting"]
    assert not [e for e in events(cloud, "cloud_machine.base_moved")]


def test_a_base_filling_up_gives_one_bot_every_six_hours_to_one_with_far_more_room(cloud):
    post(cloud.api, "cloud-machines/shared", {"bases": 2})
    one = base_computer(cloud, CM.SHARED, 20)
    two = base_computer(cloud, "_shared:2", 60)
    on_base(cloud, one, "cpo", "finance", "ops")
    disk(cloud, one, 20, ("cpo", "finance", "ops"))
    balance(cloud)
    assert bases_of(cloud, "cpo") == {"cpo": CM.SHARED}  # the count changed under six hours ago
    cloud.at[0] += 6 * HOUR
    balance(cloud)
    balance(cloud)
    assert bases_of(cloud, "cpo", "finance") == {"cpo": "_shared:2", "finance": CM.SHARED}
    assert json.loads(events(cloud, "cloud_machine.base_moved")[-1]["detail"])["reason"] == "disk_spread"
    disk(cloud, two, 49)  # 29 points apart: not far enough
    cloud.at[0] += 6 * HOUR
    balance(cloud)
    assert bases_of(cloud, "finance") == {"finance": CM.SHARED}
    disk(cloud, two, 50)
    balance(cloud)
    assert bases_of(cloud, "finance") == {"finance": "_shared:2"}
    # Base 2 fills up now: the bots it took are settled for a week, and only then go back.
    disk(cloud, one, 60, ("ops",))
    disk(cloud, two, 20, ("cpo", "finance"))
    cloud.at[0] += 6 * HOUR
    balance(cloud)
    assert bases_of(cloud, "cpo", "finance") == {"cpo": "_shared:2", "finance": "_shared:2"}
    cloud.at[0] += B.SETTLED_FOR
    balance(cloud)
    assert bases_of(cloud, "cpo") == {"cpo": CM.SHARED}


def test_a_busy_base_gives_the_bot_that_best_evens_the_load_without_flipping_it(cloud):
    post(cloud.api, "cloud-machines/shared", {"bases": 2})
    one = base_computer(cloud, CM.SHARED, 60)
    two = base_computer(cloud, "_shared:2", 60)
    on_base(cloud, one, "cpo", "finance", "ops")
    disk(cloud, one, 60, ("cpo", "finance", "ops"))
    on_base(cloud, two, "inbox")
    turns(cloud, "ops", 300)
    turns(cloud, "finance", 100)
    turns(cloud, "cpo", 40)
    turns(cloud, "inbox", 20)
    cloud.at[0] += 6 * HOUR
    balance(cloud)
    assert bases_of(cloud, "ops", "finance", "cpo") == {"ops": CM.SHARED, "finance": CM.SHARED, "cpo": CM.SHARED}
    ledger(cloud, (3, {"sat": 5}))  # turns waited today: now the load moves
    balance(cloud)
    # 440 against 20: ops (300) would leave Base 2 the busier, finance (100) leaves 340 against 120.
    assert bases_of(cloud, "ops", "finance", "cpo") == {"ops": CM.SHARED, "finance": "_shared:2", "cpo": CM.SHARED}
    assert json.loads(events(cloud, "cloud_machine.base_moved")[-1]["detail"])["reason"] == "load_spread"
    balance(cloud)
    assert bases_of(cloud, "cpo") == {"cpo": CM.SHARED}  # one move per Base every six hours
    cloud.at[0] += 6 * HOUR
    ledger(cloud, (3, {"sat": 5}))
    balance(cloud)
    assert bases_of(cloud, "cpo") == {"cpo": "_shared:2"}  # 340 against 120 is still twice: cpo leaves 300 to 160
    cloud.at[0] += 6 * HOUR
    ledger(cloud, (3, {"sat": 5}))
    balance(cloud)
    assert bases_of(cloud, "ops") == {"ops": CM.SHARED}  # under twice now
    disk(cloud, two, 61)  # a new bot goes on the less busy Base when the disks are in the same 10 GB
    with cloud.store.read() as c:
        assert CM.roomiest_base(c, at=cloud.at[0]) == "_shared:2"


def test_an_idle_look_writes_nothing(cloud, monkeypatch):
    capped(cloud)
    put(cloud, CM.BASES_KEY, 2)
    one = base_computer(cloud, CM.SHARED, 50)
    two = base_computer(cloud, "_shared:2", 50)
    on_base(cloud, one, "ops")
    on_base(cloud, two, "finance")
    cloud.tick()  # the first look takes every slow look
    balanced = []
    monkeypatch.setattr(B, "balance", lambda *args: balanced.append(args))
    for _ in range(3):
        cloud.tick(A.DOWN_LOOK)
    assert balanced == []
    with cloud.store.read() as c:
        assert c.execute("SELECT value FROM registry_metadata WHERE key=?", (A.LOW_DISK_KEY,)).fetchone() is None
        assert c.execute("SELECT value FROM registry_metadata WHERE key=?", (A.CRITICAL_SINCE_KEY,)).fetchone() is None
    disk(cloud, one, 5)  # nearly full: due a move, and a record of since when
    cloud.tick(A.UP_LOOK)
    assert [args[3] for args in balanced] == [("up", "gentle")]


def test_the_pool_view_sums_up_bases_overflow_working_bots_and_the_last_change(cloud):
    """Settings' "Cloud compute · Automatic" row reads `shared.pool`: each Base's disk and bots, the overflow computers
    running, the bots with a turn running anywhere in the pool, and the count's last change in words."""
    assert get(cloud.api, "cloud-machines")["shared"]["pool"] is None  # no shared Base yet: nothing to show
    capped(cloud)
    put(cloud, CM.BASES_KEY, 2)
    one = base_computer(cloud, CM.SHARED, 50)
    two = base_computer(cloud, "_shared:2", 5)
    on_base(cloud, one, "ops", "finance")
    on_base(cloud, two, "cpo")
    with cloud.store.transaction() as c:
        CM.save(c, "cpo", base="_shared:2")
    burst, quiet = runner(cloud.api, label="Overflow 1"), runner(cloud.api, label="Overflow 2")
    reported(cloud, burst)
    with cloud.store.transaction() as c:
        for key, computer in (("_burst:1", burst), ("_burst:2", quiet)):
            c.execute(
                "INSERT INTO cloud_machines(bot,mode,placement,size,always_on,changed_by,updated_at,runner_id,"
                "machine_id,state) VALUES(?,'cloud','own','large',0,?,?,?,?,'running')",
                (key, H.TICO_ACTOR, H.now(), computer["runner_id"], "m-" + key),
            )
        c.execute("UPDATE runner_states SET last_seen_at=NULL WHERE runner_id=?", (quiet["runner_id"],))
        for bot, computer in (("ops", one), ("finance", burst), ("cpo", None)):
            c.execute(
                "INSERT INTO attempts(id,bot_id,state,created_at,runner_id) VALUES(?,?,'running',?,?)",
                (H.new_id(), bot, CM.stamp(cloud.at[0]), computer and computer["runner_id"]),
            )
    put(
        cloud,
        CM.BASES_CHANGE_KEY,
        {"at": cloud.at[0] - HOUR, "from": 1, "to": 2, "reason": "load", "by": H.TICO_ACTOR},
    )
    pool = get(cloud.api, "cloud-machines")["shared"]["pool"]
    assert (pool["mode"], pool["min"], pool["max"], pool["count"]) == ("auto", 1, 7, 2)
    first, second = pool["bases"]
    assert (first["key"], first["bots"], first["disk_free_pct"], first["low_disk"]) == (CM.SHARED, 2, 50, False)
    assert (second["key"], second["bots"], second["disk_free_gb"], second["low_disk"]) == ("_shared:2", 1, 5.0, True)
    assert first["state"] == "running" and first["runner_id"] == one["runner_id"]
    # ops on Base 1 and finance visiting the overflow machine are working; cpo's turn has no computer yet
    assert pool["working_bots"] == 2
    # the online overflow machine counts; the silent one with no guest is not running anything
    assert pool["overflow_running"] == 1 and [o["key"] for o in pool["overflow"]] == ["_burst:1"]
    assert pool["health"] == "attention" and "nearly out of disk" in pool["problem"]
    assert pool["last_change"]["summary"] == "Added a Base: turns kept waiting for a free place"
    # a guest keeps a silent overflow machine counted
    with cloud.store.transaction() as c:
        c.execute(
            "INSERT INTO burst_guests(bot,runner_id,generation,base_runner,return_pending) VALUES(?,?,?,?,?)",
            ("cpo", quiet["runner_id"], 1, two["runner_id"], ""),
        )
    disk(cloud, two, 40)
    pool = get(cloud.api, "cloud-machines")["shared"]["pool"]
    assert pool["overflow_running"] == 2 and pool["overflow"][1]["guests"] == 1
    assert (pool["health"], pool["problem"]) == ("healthy", "")
    # A lower count leaves the Base being emptied listed as removing; a person's change says so
    body = post(cloud.api, "cloud-machines/shared", {"bases": 1})["shared"]["pool"]
    assert [(b["key"], b["state"]) for b in body["bases"]] == [(CM.SHARED, "running"), ("_shared:2", "removing")]
    assert (body["mode"], body["last_change"]["summary"]) == ("fixed", "Set to 1 Base by a person")


def test_critical_disk_waits_for_a_movable_bot_on_the_critical_base_and_does_not_starve_disk(cloud):
    capped(cloud, 64)
    one = base_computer(cloud, CM.SHARED, 20, published=("ops",))
    two = base_computer(cloud, "_shared:2", 6, published=())
    on_base(cloud, one, "ops")
    on_base(cloud, two, "finance")
    put(cloud, CM.BASES_KEY, 2)
    put(cloud, CM.BASES_POLICY_KEY, {"mode": "auto", "min": 1})
    with cloud.store.transaction() as c:
        assert not A.scale(c, cloud.execution, cloud.at[0], up=True, down=False)
    cloud.at[0] += A.CRITICAL_DISK_FOR
    # finance on the critically low Base is unpublished (unmovable); ops on Base 1 (20% free) must NOT be moved by
    # disk_critical.
    with cloud.store.transaction() as c:
        assert not A.scale(c, cloud.execution, cloud.at[0], up=True, down=False)
        assert CM.bases(c) == 2 and bases_of(cloud, "ops", "finance") == {"ops": CM.SHARED, "finance": "_shared:2"}
    # Once finance becomes movable, disk_critical fires and moves finance (not ops) onto Base 3.
    disk(cloud, two, 6, published=("finance",))
    with cloud.store.transaction() as c:
        assert A.scale(c, cloud.execution, cloud.at[0], up=True, down=False)
        assert CM.bases(c) == 3
    assert bases_of(cloud, "ops", "finance") == {"ops": CM.SHARED, "finance": "_shared:3"}


def test_critical_disk_moves_only_one_idle_bot_per_five_minutes_and_stops_on_recovery(cloud):
    post(cloud.api, "cloud-machines/shared", {"bases": 2})
    one = base_computer(cloud, CM.SHARED, 60)
    two = base_computer(cloud, "_shared:2", 80)
    on_base(cloud, one, "cpo", "finance", "ops")
    disk(cloud, one, 5, ("cpo", "finance", "ops"))
    balance(cloud)
    cloud.at[0] += 299
    balance(cloud)
    assert bases_of(cloud, "cpo", "finance") == {"cpo": "_shared:2", "finance": CM.SHARED}
    # At 30% free this tiny volume looks roomy by percentage, but it only has 6 GB.
    with cloud.store.transaction() as c:
        c.execute(
            "UPDATE runner_states SET readiness=json_set(readiness,'$.disk.free_bytes',?,'$.disk.total_bytes',?) "
            "WHERE runner_id=?",
            (6 * 1024**3, 20 * 1024**3, two["runner_id"]),
        )
    cloud.at[0] += 1
    with cloud.store.read() as c:
        assert not B.wanted(c, cloud.at[0], looks=())
    balance(cloud)
    assert bases_of(cloud, "finance") == {"finance": CM.SHARED}
    disk(cloud, two, 75)
    with cloud.store.read() as c:
        assert B.wanted(c, cloud.at[0], looks=())
    balance(cloud)
    assert bases_of(cloud, "finance") == {"finance": "_shared:2"}
    disk(cloud, one, 45, ("ops",))
    cloud.at[0] += HOUR
    balance(cloud)
    assert bases_of(cloud, "ops") == {"ops": CM.SHARED}
