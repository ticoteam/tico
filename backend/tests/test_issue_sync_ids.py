"""Two-way issue sync keys each pair on the issue's immutable id (Jira's numeric id, Linear's UUID), promoted lazily
from the key it was consented by at its first read (backend/issue_sync.py `settle_pair`), with its display key kept
beside it. Run against Jira's and Linear's own providers, `SYNC`s and outbound senders, only their APIs fake: a pair
consented by key is read and promoted, writes go to the id and never look stale, an issue moved to another project or
team keeps syncing under its new key, and two pairs on one issue end in one."""

import json

import pytest

from backend import issue_sync as S
from backend.store import H
from backend.tests.helpers import issue_sync_fake as F
from backend.tests.helpers.api import headers
from backend.tests.helpers.issue_sync_conformance import MAP, World, events, field, paired, retitle, task, turn, writes


@pytest.fixture(params=[F.JIRA, F.LINEAR], ids=lambda f: f.name)
def world(request, api, monkeypatch):
    """A pipeline Eng (Build, Review), a record integration Ben writes through on the flavor's tracker, and a status
    map for Eng on it."""
    from backend.tests.helpers.engine import pipeline

    flavor: F.Flavor = request.param
    monkeypatch.setattr(S, "_state", {"store": None, "swept": None, "sweeping": False})
    with F.store(api).transaction() as c:
        pipeline(
            c,
            "eng",
            "Eng",
            stages=({"name": "Build", "owner": "assignee"}, {"name": "Review", "owner": "assignee"}),
        )
    tool, fake = F.provide(api, monkeypatch, flavor)
    body = {"pipeline_id": "eng", "provider": flavor.name, "connection_id": tool, "rows": MAP[:3] + MAP[4:]}
    made = api.post("/api/v2/issue-sync/maps", json=body, headers=headers("ana-test"))
    assert made.status_code == 200, made.text
    return World(api, fake, flavor, tool, made.json()["map"]["id"])


def stored(w: World, pair: str = "") -> tuple[str, str]:
    """(external_id, external_key) as the pair keeps them."""
    with w.store.read() as c:
        row = c.execute(
            "SELECT external_id, external_key FROM issue_sync_pairs WHERE id=?", (pair or w.pair,)
        ).fetchone()
    return str(row[0]), str(row[1])


def generation(w: World, pair: str = "") -> int:
    with w.store.read() as c:
        return int(c.execute("SELECT generation FROM issue_sync_pairs WHERE id=?", (pair or w.pair,)).fetchone()[0])


def state(w: World, pair: str) -> tuple[str, str | None]:
    with w.store.read() as c:
        row = c.execute("SELECT state, detached_reason FROM issue_sync_pairs WHERE id=?", (pair,)).fetchone()
    return str(row[0]), row[1]


def sent_to(w: World) -> list[str]:
    """Where each sync write was queued to go (the outbound gate's destination), oldest first."""
    with w.store.read() as c:
        return [
            str(r[0])
            for r in c.execute("SELECT destination FROM outbound_actions WHERE task_id=? ORDER BY rowid", (w.tid,))
        ]


def moved(w: World, old: str, new: str, scope: str) -> None:
    """The tracker moves the issue to another project or team: a new key, the same immutable id."""
    w.fake.ids[new] = w.fake.id_of(old)
    w.fake.issues[new] = w.fake.issues.pop(old)
    w.fake.issues[new].scope = scope
    if w.flavor.name == F.JIRA.name:
        w.fake.moved[old] = new  # Jira still answers the old key


def jira_only(w: World) -> None:
    """Only Jira's link reads keep the issue's id in item_metadata (`fields.issue_id`): a Linear pair is always
    consented by its key, and a second pair on the same issue is found at its first read (the two-pairs tests)."""
    if w.flavor.name != F.JIRA.name:
        pytest.skip("Linear writes no item_metadata: its pairs consent by key")


def second_task(w: World, key: str) -> tuple[str, str]:
    return F.linked_task(w.api, w.flavor, w.tool, key=key, title="The login page again", pipeline="eng")


def test_a_pair_consented_by_its_key_is_promoted_to_the_issue_s_immutable_id_at_its_first_read(world):
    w = paired(world)
    assert stored(w) == ("ENG-7", "ENG-7")  # Tico had read no id for the link: the key, until the first read
    before = generation(w)
    turn(w)
    assert stored(w) == (w.fake.id_of("ENG-7"), "ENG-7")
    assert generation(w) == before  # nothing queued under it is made stale by the promotion


def test_linear_reads_a_pair_saved_under_its_identifier_one_by_one_then_batches_its_uuid(world):
    if world.flavor.name != F.LINEAR.name:
        pytest.skip("Linear's batch filter matches UUIDs only")
    w = paired(world)
    S.reconcile(w.store, [w.pair])
    assert ("look", "ENG-7") in w.fake.calls and stored(w)[0] == w.fake.id_of("ENG-7")
    w.fake.calls.clear()
    S.reconcile(w.store, [w.pair])
    assert w.fake.calls == [("read", (w.fake.id_of("ENG-7"),))]


def test_consent_keeps_the_immutable_id_tico_last_read_for_the_link(world):
    jira_only(world)
    w = paired(world, read={"issue_id": world.fake.id_of("ENG-7")})
    assert stored(w) == (w.fake.id_of("ENG-7"), "ENG-7")


def test_after_promotion_a_write_goes_to_the_issue_s_id_and_is_not_taken_for_stale(world):
    w = paired(world)
    turn(w)
    retitle(w, "Ours")
    turn(w)
    assert sent_to(w) == [w.fake.id_of("ENG-7")]
    assert writes(w) == [("set_title", "ENG-7", "Ours")] and field(w, "title")["shown"] == "matching"


def test_a_write_to_a_promoted_pair_names_the_issue_s_key_where_a_person_asked_to_ok_it_reads(world):
    w = paired(world)
    turn(w)
    retitle(w, "Ours")
    turn(w, deliver=False)  # an OK of the write shows the frozen action: its destination is the raw id
    with w.store.read() as c:
        payload = json.loads(c.execute("SELECT payload FROM outbound_actions WHERE task_id=?", (w.tid,)).fetchone()[0])
    assert payload["issue"] == "ENG-7" and payload["title"] == "Ours"


def test_a_write_queued_before_promotion_still_lands_after_it(world):
    w = paired(world)
    retitle(w, "Ours")
    before = generation(w)
    with w.store.transaction() as c:  # a read that named no immutable id: the write is queued to the key
        S.settle_pair(c, w.store.settings, w.pair, before, S.Remote("Fix the login page", "s-doing", scope="ENG"))
    assert sent_to(w) == ["ENG-7"]
    S.reconcile(w.store, [w.pair])  # the next read promotes the pair while the write waits in the gate
    assert stored(w) == (w.fake.id_of("ENG-7"), "ENG-7") and generation(w) == before
    assert F.deliver(w.api) == ["done"] and writes(w) == [("set_title", "ENG-7", "Ours")]


def test_an_issue_moved_to_another_project_or_team_keeps_syncing_under_its_new_key(world):
    w = paired(world)
    turn(w)
    moved(w, "ENG-7", "OPS-3", "OPS")
    turn(w)
    assert stored(w) == (w.fake.id_of("OPS-3"), "OPS-3")
    w.fake.issues["OPS-3"].title = "Renamed outside"
    turn(w)
    assert task(w)["title"] == "Renamed outside"
    # the audit line names the issue as people see it now, never its raw id
    assert events(w, "issue_sync.applied")[-1]["line"] == f"{w.flavor.label} OPS-3 (via sync)"
    retitle(w, "Ours")
    turn(w)
    assert writes(w)[-1] == ("set_title", "OPS-3", "Ours") and field(w, "title")["shown"] == "matching"


def test_a_write_through_a_link_whose_key_tico_read_as_another_issue_is_stale(world):
    jira_only(world)
    w = paired(world)
    turn(w)
    moved(w, "ENG-7", "OPS-3", "OPS")
    turn(w)
    retitle(w, "Ours")
    S.reconcile(w.store, [w.pair])
    with w.store.transaction() as c:  # the link's old key now names another issue, as Tico last read it
        c.execute(
            "UPDATE item_metadata SET fields=json_set(fields, '$.issue_id', '99999') WHERE item_key='ENG-7' "
            "AND connection_id=?",
            (w.tool,),
        )
    assert F.deliver(w.api) == ["canceled"] and writes(w) == []


def test_consent_under_a_moved_issue_s_new_key_is_refused_once_a_read_saw_it(world):
    w = paired(world)
    turn(w)
    moved(w, "ENG-7", "OPS-3", "OPS")
    turn(w)
    tid, lid = second_task(w, "OPS-3")
    r = w.api.post(f"/api/v2/tasks/{tid}/links/{lid}/sync", json={"dry_run": True}, headers=headers("ben-test"))
    assert r.status_code == 409 and r.json()["error"]["code"] == "issue_already_paired", r.text


def test_two_pairs_on_one_issue_under_its_old_and_new_keys_end_in_the_first(world):
    w = paired(world)
    turn(w)
    moved(w, "ENG-7", "OPS-3", "OPS")
    tid, lid = second_task(w, "OPS-3")  # before Tico read the new key: consent could not see the first pair
    second = F.consent(w.api, tid, lid)["id"]
    S.reconcile(w.store, [second])
    S.reconcile(w.store, [w.pair])
    assert state(w, second) == ("detached", "issue_already_paired") and state(w, w.pair) == ("active", None)
    assert stored(w) == (w.fake.id_of("OPS-3"), "OPS-3")


def _collide(w: World) -> str:
    """A second pair consented under the issue's new key, which a provider read names by the id the first pair holds
    but by no alias, so the engine's own check for a pair consented later does not see the first."""
    moved(w, "ENG-7", "OPS-3", "OPS")
    tid, lid = second_task(w, "OPS-3")
    return F.consent(w.api, tid, lid)["id"]


def _read_without_aliases(w: World, key: str, scope: str) -> S.Remote:
    issue = w.fake.issues[key]
    return S.Remote(issue.title, issue.status_id, scope=scope, external_id=w.fake.id_of(key), key=key)


def test_a_promotion_that_meets_an_earlier_pair_on_the_same_id_ends_the_later_one(world):
    w = paired(world)
    turn(w)  # the first pair holds the issue's id
    second = _collide(w)
    with w.store.transaction() as c:
        went = S.settle_pair(
            c, w.store.settings, second, generation(w, second), _read_without_aliases(w, "OPS-3", "OPS")
        )
    assert went == "gone" and state(w, second) == ("detached", "issue_already_paired")
    assert state(w, w.pair) == ("active", None) and stored(w)[0] == w.fake.id_of("OPS-3")


def test_a_promotion_that_meets_a_later_pair_on_the_same_id_ends_that_one_and_promotes(world):
    w = paired(world)  # the first pair still holds the key it was consented by
    second = _collide(w)
    with w.store.transaction() as c:  # the later pair is read first and takes the id
        S.settle_pair(c, w.store.settings, second, generation(w, second), _read_without_aliases(w, "OPS-3", "OPS"))
    assert stored(w, second)[0] == w.fake.id_of("OPS-3")
    with w.store.transaction() as c:
        went = S.settle_pair(c, w.store.settings, w.pair, generation(w), _read_without_aliases(w, "OPS-3", "OPS"))
    assert went == "settled" and state(w, second) == ("detached", "issue_already_paired")
    assert stored(w) == (w.fake.id_of("OPS-3"), "OPS-3")


def test_consenting_again_by_key_after_a_stop_starts_past_the_promoted_pair_s_generation(world):
    w = paired(world)
    turn(w)
    with w.store.transaction() as c:
        S.detach_task(c, w.tid, "stopped")
    ended = generation(w)
    tid, lid = second_task(w, "ENG-7")
    r = w.api.post(f"/api/v2/tasks/{tid}/links/{lid}/sync", json={"dry_run": True}, headers=headers("ben-test"))
    assert r.status_code == 200, r.text
    assert r.json()["preview"]["generation"] == ended + 1


def test_the_preview_names_the_issue_by_its_key_beside_the_id_the_pair_will_keep(world):
    jira_only(world)
    w = world
    w.fake.issues["ENG-7"] = F.Issue("Fix the login page", "s-doing")
    w.tid, w.lid = F.linked_task(w.api, w.flavor, w.tool, key="ENG-7", pipeline="eng")
    with w.store.transaction() as c:
        now = H.now()
        c.execute(
            "INSERT INTO item_metadata(id, source, item_type, item_key, connection_id, title, fields, "
            "metadata_version, read_at, created_at, updated_at) VALUES (?,?,'issue','ENG-7',?,'',?,1,?,?,?)",
            (H.new_id(), w.flavor.name, w.tool, json.dumps({"issue_id": w.fake.id_of("ENG-7")}), now, now, now),
        )
    r = w.api.post(f"/api/v2/tasks/{w.tid}/links/{w.lid}/sync", json={"dry_run": True}, headers=headers("ben-test"))
    assert r.status_code == 200, r.text
    preview = r.json()["preview"]
    assert (preview["external_id"], preview["external_key"]) == (w.fake.id_of("ENG-7"), "ENG-7")
