"""Wave 32A: the automations list reads what a page's automations need together, in as many statements for six as for
two, and gives each exactly as `view` does alone; a page of listenings gives each its own summary."""

import json
from datetime import datetime, timezone

import pytest
import time_machine

from backend import automations as AU
from backend import listening as L
from backend.store import H, encode
from backend.tests.helpers.api import get, headers, restrict
from backend.tests.helpers.automation_api import as_bot, make, patch
from backend.tests.helpers.listening import SEARCH, listening
from backend.tests.helpers.task_privacy_reads import traced

NOW = datetime(2026, 11, 2, 7, 30, tzinfo=timezone.utc)
PUSH = {"id": "s2", "kind": "push", "site": "syften"}
SWEEP = {
    "times": ["08:00", "16:00"],
    "tz": "UTC",
    "weekend_times": ["10:00"],
    "steps": [
        {"id": "find", "type": "find", "source": "mail", "query": "in:inbox", "limit": 20},
        {"id": "gather", "type": "gather", "out": "digest"},
        {"id": "say", "type": "action", "do": "notify_person", "args": {"text": "{{digest.count}} items"}},
    ],
}
TABLES = ("automation_runs", "events", "holds", "listening_sources", "listening_items")


def ago(**back):
    return H.shift(H.now(), **{unit: -n for unit, n in back.items()})


@pytest.fixture(autouse=True)
def still():
    with time_machine.travel(NOW, tick=False):
        yield


def items(c, aid, *found):
    """Saved posts of a listening: (status, how many minutes ago it was saved, when it was sent)."""
    source = c.execute("SELECT id FROM listening_sources WHERE automation_id=?", (aid,)).fetchone()[0]
    c.executemany(
        "INSERT INTO listening_items(id,automation_id,source_id,native_id,status,created_at,updated_at,sent_at) "
        "VALUES(?,?,?,?,?,?,?,?)",
        [
            (f"{aid}-{n}", aid, source, str(n), status, ago(minutes=minutes), H.now(), sent)
            for n, (status, minutes, sent) in enumerate(found)
        ],
    )


def runs(c, aid, *found):
    c.executemany(
        "INSERT INTO automation_runs(id,automation_id,version,started_at,finished_at,status) VALUES(?,?,1,?,?,?)",
        [(f"{aid}-run{n}", aid, at, at if status == "ok" else None, status) for n, (at, status) in enumerate(found)],
    )


@pytest.fixture
def made(api):
    """{name: id} of nine automations, listed in this order: every kind of row the list reads more for."""
    aid = {
        "read": listening(api, name="read", sources=[SEARCH, PUSH])["id"],
        "held": make(api, name="held")["id"],
        "guarded": make(api, name="guarded")["id"],
        "stalled": listening(api, name="stalled")["id"],
        "off": make(api, name="off")["id"],
        "bare": listening(api, name="bare")["id"],
        "sweep": make(
            api, name="sweep", trigger={"type": "message", "inbox": "ana@acme.example"}, steps=[], sweep=SWEEP
        )["id"],
        "broken": listening(api, name="broken")["id"],
        "never": make(api, name="never")["id"],
    }
    for name in ("guarded", "off", "bare"):
        patch(api, aid[name], {"enabled": False})
    with api.app.state.store.transaction() as c:
        for n, one in enumerate(aid.values()):
            c.execute("UPDATE automations SET created_at=? WHERE id=?", (ago(hours=n), one))
        for name in ("read", "stalled"):
            c.execute(
                "UPDATE listening_sources SET status='ok',last_read_at=?,last_ok_at=? WHERE automation_id=?",
                (ago(hours=1), ago(hours=1), aid[name]),
            )
        c.execute("UPDATE listening_sources SET status='error',last_error='No' WHERE automation_id=?", (aid["broken"],))
        c.execute("UPDATE listening_sources SET deleted_at=? WHERE automation_id=?", (H.now(), aid["bare"]))
        items(
            c,
            aid["read"],
            *[("kept", 90, None)] * 2,
            ("new", L.STALLED_MINUTES, None),  # as old as may wait, and no older
            ("sent", 200, "2026-11-01T08:00:00.000Z"),
            ("sent", 100, "2026-11-01T09:00:00.000Z"),
            ("dropped", 100, None),
        )
        items(c, aid["stalled"], ("new", L.STALLED_MINUTES + 1, None), ("new", 1, None), ("failed", 90, None))
        for name in ("read", "held", "guarded", "off", "sweep"):
            runs(c, aid[name], (ago(hours=3), "ok"), (ago(hours=1), "running"), (ago(hours=2), "failed"))
        runs(c, aid["broken"], (ago(hours=1), "ok"), (ago(hours=1), "failed"))  # two at one time
        c.execute(
            "INSERT INTO automation_runs(id,automation_id,version,started_at,status) VALUES('wait',?,1,?,'held')",
            (aid["held"], ago(hours=5)),
        )
        AU._hold(c, dict(c.execute("SELECT * FROM automations WHERE id=?", (aid["held"],)).fetchone()), "flood")
        c.executemany(
            "INSERT INTO events(id,created_at,actor,action,target,detail) VALUES(?,?,?,'automation.run_guard',?,'{}')",
            [
                (f"guard{n}", at, H.TICO_ACTOR, aid[name])
                for n, (name, at) in enumerate((("guarded", ago(hours=4)), ("guarded", H.now()), ("off", ago(hours=4))))
            ],
        )
    return aid


def names(answer):
    return [row["name"] for row in answer["automations"]]


def test_a_page_gives_each_automation_as_view_does_in_a_fixed_number_of_statements(api, made):
    store = api.app.state.store
    whole = get(api, "automations")
    assert names(whole) == list(made) and whole["next"] is None
    with store.read_transaction() as c:
        who = store.settings.test_identities["ana-test"]
        alone = [{**AU.view(c, AU._row(c, aid), who), "pending": 0} for aid in made.values()]
    assert whole["automations"] == json.loads(encode(alone))

    row = {one["name"]: one for one in whole["automations"]}
    assert row["read"]["last_run"] == {
        "id": made["read"] + "-run1",
        "status": "running",
        "started_at": ago(hours=1),
        "finished_at": None,
    }
    assert row["never"]["last_run"] is None
    assert [row[name].get("paused") for name in ("guarded", "off", "bare", "held")] == [True, False, False, None]
    assert (row["held"]["hold"]["rule"], row["held"]["hold"]["held"]) == ("flood", 1)
    assert not [name for name in made if name != "held" and "hold" in row[name]]
    assert row["sweep"]["next_sweep"]

    two, few = traced(api, lambda: get(api, "automations?limit=2"))
    six, many = traced(api, lambda: get(api, "automations?limit=6"))
    assert (names(two), names(six)) == (list(made)[:2], list(made)[:6])
    counts = [
        {t: sum(f"FROM {t}" in sql or f"JOIN {t}" in sql for sql in seen) for t in TABLES} for seen in (few, many)
    ]
    assert counts[0] == counts[1]
    assert len(few) == len(many)
    # One read of the last runs, and the count of what the one automation on hold keeps.
    assert counts[1]["automation_runs"] == 2
    assert counts[1]["listening_sources"] == counts[1]["listening_items"] == 1


def test_each_listening_gets_its_own_summary(api, made):
    listed = {row["name"]: row for row in get(api, "automations?trigger=listening")["automations"]}
    assert list(listed) == ["read", "stalled", "bare", "broken"]
    seen = {
        name: tuple(row["listening"][key] for key in ("dot", "waiting", "unscored", "last_sent_at"))
        + ([s["key"] for s in row["listening"]["sources"]],)
        for name, row in listed.items()
    }
    assert seen == {
        "read": ("filled", 2, 1, "2026-11-01T09:00:00.000Z", ["s1", "s2"]),
        "stalled": ("hollow", 0, 2, None, ["s1"]),
        "bare": ("hollow", 0, 0, None, []),
        "broken": ("hollow", 0, 0, None, ["s1"]),
    }
    assert listed["read"]["next_run"] == listed["read"]["listening"]["next_send_at"] == "2026-11-02T08:00:00.000000Z"
    assert listed["bare"]["listening"]["next_send_at"] is None  # it is off

    with api.app.state.store.read() as c:
        rows = [AU._row(c, made[name]) for name in listed]
        pairs = [(row, AU.flow_of(row)) for row in rows]
        together = L.summaries(c, pairs)
        assert together == {row["id"]: L.summary(c, row, flow) for row, flow in pairs}
        assert list(together.values()) == [row["listening"] for row in listed.values()]
        assert L.summaries(c, []) == {}
        row, flow = pairs[0]
        past = {**flow, "ends_at": ago(days=2)}
        assert L.summary(c, row, past)["next_send_at"] is None


def test_paging_keeps_the_order_and_the_cursor(api, made, monkeypatch):
    whole = get(api, "automations")["automations"]

    def walk(limit):
        pages, cursor = [], 0
        while cursor is not None:
            answer = get(api, f"automations?limit={limit}&cursor={cursor}")
            pages.append(answer["automations"])
            cursor = answer["next"]
        return pages

    assert get(api, "automations?limit=4")["next"] == 4
    assert [len(page) for page in walk(4)] == [4, 4, 1]
    assert [len(page) for page in walk(3)] == [3, 3, 3]  # a full last page has no next
    assert sum(walk(4), []) == whole
    assert get(api, "automations?cursor=50") == {"automations": [], "next": None}

    # A page also ends at its size in bytes, with the cursor on the first row it left out.
    monkeypatch.setattr(AU, "LIST_BYTES", 256 + sum(len(json.dumps(row).encode()) + 1 for row in whole[:2]))
    assert get(api, "automations")["next"] == 2


def test_an_owners_list_pages_and_says_when_it_is_hidden(api):
    ids = [make(api, name=f"ops {n}", owner="bot:ops")["id"] for n in range(3)]
    make(api, name="another owner's")
    peer = as_bot(api, "finance")
    with api.app.state.store.transaction() as c:
        for n, aid in enumerate(ids):
            c.execute("UPDATE automations SET created_at=? WHERE id=?", (ago(hours=n), aid))
        restrict(c, "ops", see={"everyone": True}, read={"bots": ["finance"]}, write={})
    first = get(api, "automations?owner=bot:ops&limit=2", peer)
    assert ([a["id"] for a in first["automations"]], first["next"]) == (ids[:2], 2)
    assert not any(a["can_edit"] for a in first["automations"])
    rest = get(api, "automations?owner=bot:ops&limit=2&cursor=2", peer)
    assert ([a["id"] for a in rest["automations"]], rest["next"]) == (ids[2:], None)

    with api.app.state.store.transaction() as c:
        restrict(c, "ops", see={"everyone": True}, read={}, write={})
    assert api.get("/api/v2/automations?owner=bot:ops", headers=headers(peer)).status_code == 403
    assert get(api, "automations?owner=bot:ops&cursor=2", peer) == {"automations": [], "next": None}
