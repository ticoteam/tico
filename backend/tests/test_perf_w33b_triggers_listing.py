"""Wave 33B: the triggers list reads every trigger's calls and automations together, in as many statements for six as
for two, and gives each trigger exactly as its own page does."""

import json
from collections import Counter

from backend import hook_relay, names, triggers
from backend.modules.finance.finance import actions as finance_actions
from backend.store import H
from backend.tests.helpers.api import get
from backend.tests.helpers.task_privacy_reads import traced

ANA, BEN = "human:ana", "human:ben"
AT = "2026-01-10T10:00:00.000Z"
NOW = H.now()
RECENT, NEWER, OLD = (H.shift(NOW, hours=-n) for n in (3, 1, 72))
CAP = triggers.LISTED_AUTOMATIONS


def trigger(c, tid, name, consumer="automations", deleted_at=None):
    c.execute(
        "INSERT INTO triggers(id,name,secret_hash,created_by,created_at,updated_at,consumer,deleted_at) "
        "VALUES(?,?,'x',?,?,?,?,?)",
        (tid, name, ANA, AT, AT, consumer, deleted_at),
    )


def calls(c, tid, *rows):
    c.executemany(
        "INSERT INTO trigger_deliveries(trigger_id,delivery,received_at,outcome) VALUES(?,?,?,?)",
        [(tid, f"d{n}", at, outcome) for n, (at, outcome) in enumerate(rows)],
    )


def listener(c, aid, name, tid, kind="webhook", deleted_at=None):
    c.execute(
        "INSERT INTO automations(id,name,owner_id,trigger_type,enabled,flow,version,created_at,created_by_id,"
        "updated_at,deleted_at) VALUES(?,?,?,?,0,?,1,?,?,?,?)",
        (aid, name, BEN, kind, json.dumps({"trigger": {"type": kind, "id": tid}}), AT, ANA, AT, deleted_at),
    )


def two(c):
    """A busy trigger, with calls and refusals on both sides of a day, and one that never had a call."""
    trigger(c, "busy", "beta")
    calls(
        c,
        "busy",
        (OLD, "accepted"),
        (OLD, "refused"),
        (RECENT, "accepted"),
        (RECENT, "refused"),
        (NEWER, "refused"),
        (NEWER, "module_off"),
    )
    trigger(c, "quiet", "Alpha")
    for aid, name in (("a3", "Same"), ("a1", "Same"), ("a2", "Early")):
        listener(c, aid, name, "busy")
    listener(c, "gone", "Aa", "busy", deleted_at=AT)
    listener(c, "timer", "Aa", "busy", kind="schedule")


def four_more(c):
    trigger(c, "stale", "Stale")
    calls(c, "stale", (OLD, "accepted"), (RECENT, "refused"))
    trigger(c, "bank", "Bank", consumer="finance")
    calls(c, "bank", (RECENT, "accepted"))
    trigger(c, "crowded", "beta")  # the busy one's name: a tie is read by id
    for n in reversed(range(CAP + 3)):
        listener(c, f"c{n:02}", f"Listener {n:02}", "crowded")
    trigger(c, "relayed", "Relayed")
    c.execute(
        "INSERT INTO trigger_relays(relay_id,trigger_id,address_prefix,created_by,created_at) "
        "VALUES('relay-1','relayed','https://hooks.acme.example/r',?,?)",
        (ANA, AT),
    )
    trigger(c, "removed", "Removed", deleted_at=AT)
    calls(c, "removed", (RECENT, "accepted"))
    listener(c, "orphan", "Aa", "removed")


def one_by_one(api, *ids):
    """The named triggers, each read by `summary` alone, with the display names every answer gains."""
    store = api.app.state.store
    with store.read() as c:
        since = H.shift(H.now(), hours=-24)
        out = [triggers.summary(c, store.settings, triggers._row(c, tid), since) for tid in ids]
        hook_relay.attach(c, out)
        return names.annotate(c, {"triggers": out})["triggers"]


def test_the_list_gives_each_trigger_as_summary_does_in_a_fixed_number_of_statements(api):
    store = api.app.state.store
    with store.transaction() as c:
        finance_actions.setup(c, ANA, AT)
        two(c)
    get(api, "triggers")  # what the server keeps between requests is read now
    few_rows, few = traced(api, lambda: get(api, "triggers")["triggers"])
    assert few_rows == one_by_one(api, "quiet", "busy")

    with store.transaction() as c:
        four_more(c)
    get(api, "triggers")
    rows, many = traced(api, lambda: get(api, "triggers")["triggers"])
    assert rows == one_by_one(api, "quiet", "bank", "busy", "crowded", "relayed", "stale")
    # Ben is an admin but not Finance's: the bank's trigger is not his to see.
    assert get(api, "triggers", "ben-test")["triggers"] == [t for t in rows if t["id"] != "bank"]

    assert len(many) == len(few), Counter(many) - Counter(few)
    for table in ("FROM automations", "JOIN trigger_deliveries"):
        assert sum(table in sql for sql in many) == 1, table

    shown = {t["id"]: t for t in rows}
    counts = {tid: (t["last_received"], t["received_24h"], t["refused_24h"]) for tid, t in shown.items()}
    assert counts["busy"] == (RECENT, 1, 2)
    assert counts["quiet"] == (None, 0, 0)
    assert counts["stale"] == (OLD, 0, 1)
    assert [a["id"] for a in shown["busy"]["automations"]] == ["a2", "a1", "a3"]
    assert shown["busy"]["automations"][0] == {"id": "a2", "name": "Early", "owner_id": BEN, "owner_name": "Ben"}
    assert [a["id"] for a in shown["crowded"]["automations"]] == [f"c{n:02}" for n in range(CAP)]
    assert shown["relayed"]["relay"]["address_prefix"] == "https://hooks.acme.example/r"


def test_one_trigger_is_shown_as_listed_from_one_snapshot_and_no_triggers_list_empty(api):
    store = api.app.state.store
    empty, seen = traced(api, lambda: get(api, "triggers"))
    assert empty == {"triggers": []}
    assert not [sql for sql in seen if "FROM automations" in sql or "trigger_deliveries" in sql]

    with store.transaction() as c:
        finance_actions.setup(c, ANA, AT)
        two(c)
        four_more(c)
    for row in get(api, "triggers")["triggers"]:
        shown, seen = traced(api, lambda tid=row["id"]: get(api, f"triggers/{tid}")["trigger"])
        assert shown == row
        start = seen.index("BEGIN")
        assert start < next(n for n, sql in enumerate(seen) if "FROM triggers WHERE id=" in sql)
    get(api, "triggers/bank", "ben-test", expected=403)
    get(api, "triggers/removed", expected=404)
