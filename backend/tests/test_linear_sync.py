"""Linear as a two-way sync provider (backend/item_sources/linear.py, backend/outbound_linear.py): its links, the
workspace binding that refuses a person's or a bot's key, the tenant check on every call, strict GraphQL answers, paged
reads through closed and reopened issues, and the outbound writes. The engine's own behaviour on Linear is the
conformance suite's (test_issue_sync_conformance.py, its `linear` flavor); only Linear's HTTP is fake here too."""

import json

import httpx
import pytest

from backend import issue_sync as S
from backend import issue_sync_providers as P
from backend import item_sources
from backend import outbound_actions as OA
from backend import outbound_linear as OL
from backend.item_sources import linear as LS
from backend.store import H, Problem
from backend.tests.helpers import linear_fake as LF
from backend.tests.helpers.api import headers, post


@pytest.fixture
def fake(api, monkeypatch):
    return LF.install(monkeypatch)


@pytest.fixture
def bound(api, fake):
    """A Linear record integration bound to the workspace its app key acts in."""
    tool = LF.tool(api)
    LF.bind(api, tool)
    return tool


def store(api):
    return api.app.state.store


def on(api, tool):
    return S.Connection(store(api), tool)


# ----------------------------------------------------------------------------- links


@pytest.mark.parametrize(
    "url, found",
    [
        ("https://linear.app/acme-hq/issue/ENG-12", ("issue", "ENG-12")),
        ("https://linear.app/acme-hq/issue/eng-12/fix-the-login-page", ("issue", "ENG-12")),
        ("https://LINEAR.app/Acme-HQ/issue/ENG-12?focus=comments#c1", ("issue", "ENG-12")),
        ("https://linear.app/acme-hq/project/eng-12", None),
        ("https://linear.app/acme-hq/issue/ENG-0", None),
        ("https://linear.app.evil.example/acme-hq/issue/ENG-12", None),
        ("http://linear.app/acme-hq/issue/ENG-12", None),
        ("https://linear.app/issue/ENG-12", None),
    ],
)
def test_match_link_reads_a_linear_issue_link_and_nothing_else(url, found):
    assert LS.match_link(url) == found
    assert LS.site(url) == ("acme-hq" if found else None)


def test_a_linear_link_is_typed_only_through_the_connection_bound_to_its_workspace(api, fake):
    tool = LF.tool(api)
    url = "https://linear.app/acme-hq/issue/ENG-12/fix-it"
    assert item_sources.match_link(url) == ("linear", "issue", "ENG-12")
    with store(api).read() as c:
        assert item_sources.outside_item(c, url) is None  # not bound yet: a plain link
    LF.bind(api, tool)
    with store(api).read() as c:
        assert item_sources.outside_item(c, url) == ("linear", "issue", "ENG-12", tool)
        assert item_sources.outside_item(c, "https://linear.app/globex/issue/ENG-12") is None
        assert item_sources.parse_ref(c, f"linear:issue:eng-12@{tool}") == ("linear", "issue", "ENG-12", tool)
    task = post(api, "tasks", {"owner": "ops", "title": "Fix it"}, token="ben-test")
    links = post(api, f"tasks/{task['id']}/links", {"url": url}, token="ben-test")["links"]
    typed = next(link for link in links if link["url"] == url)
    assert (typed["source"], typed["item_key"], typed["connection_id"]) == ("linear", "ENG-12", tool)


# ----------------------------------------------------------------------------- the credential check


def test_a_workspace_app_key_binds_and_its_connection_may_sync(api, fake):
    tool = LF.tool(api)
    with store(api).read() as c:
        assert not P.get("linear").writable(c, tool)  # a record integration, but bound to no workspace yet
    made = LF.bind(api, tool)["binding"]
    assert made["actor"] == "application" and made["url_key"] == LF.WORKSPACE and made["organization_id"] == LF.ORG
    with store(api).read() as c:
        provider = P.get("linear")
        assert provider.writable(c, tool) and provider.tenant(c, tool) == LF.WORKSPACE
        assert provider.write_key(c, tool) is not None
    assert LS.SYNC.tenant(on(api, tool)) == LF.ORG


def test_a_personal_key_is_refused_unless_an_administrator_designates_it_a_service_account(api, fake):
    fake.app, fake.viewer_id, fake.bearer = False, "person-uuid", False
    tool = LF.tool(api, auth_scheme="header:Authorization")
    refused = LF.bind(api, tool, expected=422)
    assert refused["code"] == "personal_key"
    with store(api).read() as c:
        assert not LS.integration(c, tool)
    assert LF.bind(api, tool, token="cara-test", expected=403, service_account=True)["code"] == "forbidden"
    made = LF.bind(api, tool, service_account=True)["binding"]
    assert made["actor"] == "service_account" and made["bound_by"] == "human:ana"
    with store(api).read() as c:
        assert LS.integration(c, tool)
    fake.viewer_id = "someone-else"  # the key now acts as another person: every call refuses
    fake.issues["ENG-1"] = LF.Issue("One", "s-doing")
    for asked in ("ENG-1", LF.uuid_of("ENG-1")):  # read on its own, and in a batch
        with pytest.raises(LS.Refusal, match="someone else"):
            LS.SYNC.read_many(on(api, tool), [asked])


def test_a_key_a_person_or_bot_holds_or_a_tool_that_is_no_record_integration_never_binds(api, fake):
    plain = LF.tool(api, name="Linear plain", record_owner="")
    assert LF.bind(api, plain, expected=422)["code"] == "record_integration"
    held = LF.tool(api, name="Linear held")
    with store(api).transaction() as c:
        c.execute("UPDATE credentials SET holder='bot:ops' WHERE tool_id=?", (held,))
    said = LF.bind(api, held, expected=422)
    assert said["code"] == "record_integration" and "holds" in said["detail"]
    by_bot = LF.tool(api, name="Linear a bot made")
    with store(api).transaction() as c:
        c.execute("UPDATE tools SET created_by='bot:ops' WHERE id=?", (by_bot,))
    assert LF.bind(api, by_bot, expected=422)["code"] == "record_integration"
    jira = post(api, "api-tools", {"name": "Not Linear", "base_url": "https://acme.atlassian.net"})
    post(api, f"api-tools/{jira['id']}/keys", {"name": "k", "value": LF.TOKEN, "access_level": "read_write"})
    api.patch(f"/api/v2/api-tools/{jira['id']}", json={"record_owner": "outside"}, headers=headers("ana-test"))
    assert "does not call Linear's API" in LF.bind(api, jira["id"], expected=422)["detail"]
    assert fake.seen == []  # Linear was never asked about a key Tico would not use


def test_a_bound_key_that_is_held_replaced_or_edited_later_unbinds_the_connection(api, bound):
    with store(api).read() as c:
        assert LS.integration(c, bound)
    with store(api).transaction() as c:
        c.execute("UPDATE credentials SET revision=revision+1 WHERE tool_id=?", (bound,))
    with store(api).read() as c:
        assert not LS.integration(c, bound) and not P.get("linear").writable(c, bound)
    with pytest.raises(LS.Refusal, match="not a Linear record integration bound"):
        LS.SYNC.read_many(on(api, bound), ["ENG-1"])


def test_a_key_that_moved_to_another_workspace_or_stopped_being_an_app_is_refused_on_every_call(api, fake, bound):
    fake.issues["ENG-1"] = LF.Issue("One", "s-doing")
    assert set(LS.SYNC.read_many(on(api, bound), ["ENG-1"])) == {"ENG-1"}
    fake.org = "another-org"
    with pytest.raises(LS.Refusal, match="another Linear workspace"):
        LS.SYNC.read_many(on(api, bound), ["ENG-1"])
    with pytest.raises(LS.Refusal, match="another Linear workspace"):
        LS.SYNC.tenant(on(api, bound))
    fake.org, fake.app = LF.ORG, False
    with pytest.raises(LS.Refusal, match="no longer acts as a Linear workspace app"):
        OL.reconcile_field(on(api, bound), "ENG-1", "title")


def test_binding_a_connection_to_another_workspace_ends_its_pairs(api, fake, bound):
    with store(api).transaction() as c:
        now = H.now()
        c.execute(
            "INSERT INTO issue_sync_pairs(id, task_id, provider, connection_id, tenant_id, external_id, state, "
            "generation, owner, consented_at, consent_hash, created_at) VALUES "
            "('p1','t1','linear',?,?,'ENG-1','active',1,'human:ben',?,'h',?)",
            (bound, LF.WORKSPACE, now, now),
        )
    LF.bind(api, bound)  # the same workspace again: the pair stays
    with store(api).read() as c:
        assert c.execute("SELECT state FROM issue_sync_pairs WHERE id='p1'").fetchone()[0] == "active"
    fake.org, fake.url_key = "another-org", "globex"
    assert LF.bind(api, bound)["binding"]["url_key"] == "globex"
    with store(api).read() as c:
        row = c.execute("SELECT state, detached_reason FROM issue_sync_pairs WHERE id='p1'").fetchone()
    assert tuple(row) == ("detached", "workspace_changed")


def test_a_link_in_another_workspace_than_its_connection_s_is_refused_at_consent(api, bound):
    from backend.tests.helpers.issue_sync_fake import grant

    grant(api, bound, "human:ana")
    task = post(api, "tasks", {"owner": "ops", "title": "Fix it"}, token="ana-test")
    url = "https://linear.app/acme-hq/issue/ENG-3"
    links = post(api, f"tasks/{task['id']}/links", {"url": url})["links"]
    lid = next(link["id"] for link in links if link["url"] == url)
    with store(api).transaction() as c:  # the link names another workspace than the one its connection is bound to
        c.execute("UPDATE task_links SET url='https://linear.app/globex/issue/ENG-3' WHERE id=?", (lid,))
    r = api.post(f"/api/v2/tasks/{task['id']}/links/{lid}/sync", json={"dry_run": True}, headers=headers("ana-test"))
    assert r.status_code == 409 and r.json()["error"]["code"] == "tenant_mismatch", r.text


@pytest.mark.parametrize("typed", ["eng", " Eng "])
def test_a_status_map_saved_for_a_team_key_in_any_case_is_the_one_its_issues_sync_through(api, bound, typed):
    from backend.tests.helpers.engine import pipeline
    from backend.tests.helpers.issue_sync_fake import grant

    grant(api, bound, "human:ana")
    with store(api).transaction() as c:
        pipeline(c, "eng", "Eng", stages=({"name": "Build", "owner": "assignee"},))
    rows = [
        {"stage_id": "eng-build", "status_id": "s-doing", "status_name": "Doing", "inbound": True, "outbound": True}
    ]
    body = {"pipeline_id": "eng", "provider": "linear", "connection_id": bound, "scope": typed, "rows": rows}
    made = api.post("/api/v2/issue-sync/maps", json=body, headers=headers("ana-test"))
    assert made.status_code == 200, made.text
    assert made.json()["map"]["scope"] == "ENG"
    task = post(api, "tasks", {"owner": "ops", "title": "Fix it", "pipeline": "eng"}, token="ana-test")
    url = "https://linear.app/acme-hq/issue/ENG-3"
    links = post(api, f"tasks/{task['id']}/links", {"url": url, "connection_id": bound}, token="ana-test")["links"]
    lid = next(link["id"] for link in links if link["url"] == url)
    r = api.post(f"/api/v2/tasks/{task['id']}/links/{lid}/sync", json={"dry_run": True}, headers=headers("ana-test"))
    assert r.status_code == 200, r.text
    assert r.json()["preview"]["map_id"] == made.json()["map"]["id"]


def test_a_status_map_saved_for_a_team_s_uuid_saves_it_as_linear_spells_it(api, bound):
    from backend.tests.helpers.engine import pipeline

    with store(api).transaction() as c:
        pipeline(c, "eng", "Eng", stages=({"name": "Build", "owner": "assignee"},))
    rows = [
        {"stage_id": "eng-build", "status_id": "s-doing", "status_name": "Doing", "inbound": True, "outbound": True}
    ]
    team = LF.TEAM_ID.lower()  # Linear answers its UUIDs in lower case, so one typed in capitals is saved that way
    body = {
        "pipeline_id": "eng",
        "provider": "linear",
        "connection_id": bound,
        "scope": f" {team.upper()} ",
        "rows": rows,
    }
    made = api.post("/api/v2/issue-sync/maps", json=body, headers=headers("ana-test"))
    assert made.status_code == 200, made.text
    assert made.json()["map"]["scope"] == team
    again = api.post("/api/v2/issue-sync/maps", json={**body, "scope": team}, headers=headers("ana-test"))
    assert again.status_code == 409 and again.json()["error"]["code"] == "map_exists", again.text


# ----------------------------------------------------------------------------- strict GraphQL answers


def _errors(*codes):
    return {
        "data": None,
        "errors": [{"message": "m", "extensions": {"code": c}} if c else {"message": "m"} for c in codes],
    }


@pytest.mark.parametrize(
    "status, body, kind",
    [
        (200, {"data": {"viewer": {}}}, None),
        (200, _errors("FORBIDDEN"), LS.REFUSAL),
        (200, _errors("AUTHENTICATION_ERROR"), LS.REFUSAL),
        (200, _errors("INVALID_INPUT", "ENTITY_NOT_FOUND"), LS.REFUSAL),
        (200, {"data": None, "errors": [{"message": "m", "extensions": {"type": "invalid input"}}]}, LS.REFUSAL),
        (200, _errors("RATELIMITED"), LS.RETRYABLE),
        (200, _errors("INTERNAL_ERROR"), LS.UNKNOWN),
        (200, _errors(None), LS.UNKNOWN),
        (200, _errors("FORBIDDEN", "INTERNAL_ERROR"), LS.UNKNOWN),
        (
            200,
            {"data": {"issueUpdate": {"success": True}}, "errors": [{"extensions": {"code": "LOCK_TIMEOUT"}}]},
            LS.UNKNOWN,
        ),
        (200, {"data": None}, LS.UNKNOWN),
        (200, None, LS.UNKNOWN),
        (400, _errors("GRAPHQL_VALIDATION_FAILED"), LS.REFUSAL),
        (400, None, LS.REFUSAL),
        (401, None, LS.REFUSAL),
        (429, None, LS.RETRYABLE),
        (502, None, LS.UNKNOWN),
    ],
)
def test_classify_says_what_an_answer_with_errors_means_even_at_http_200(status, body, kind):
    said = LS.classify(status, body)
    assert (said[0] if said else None) == kind


def test_an_answer_cut_off_is_unknown():
    assert LS.classify(200, None, cut=True)[0] == LS.UNKNOWN


def test_a_read_that_linear_refuses_at_http_200_is_a_refusal_and_any_other_error_is_tried_again(api, fake, bound):
    fake.answers.append((200, _errors("FORBIDDEN")))
    with pytest.raises(LS.Refusal):
        LS.SYNC.read_many(on(api, bound), ["ENG-1"])
    fake.answers.append((200, _errors("INTERNAL_ERROR")))
    with pytest.raises(LS.Retry):
        LS.SYNC.read_many(on(api, bound), ["ENG-1"])
    fake.answers.append((200, _errors("RATELIMITED")))
    with pytest.raises(LS.Retry):
        LS.SYNC.statuses(on(api, bound), "ENG")
    fake.answers.append(
        (
            200,
            {
                "data": {
                    "viewer": LF.FakeLinear().viewer(),
                    "issues": {"nodes": [{"id": "x"}], "pageInfo": {"hasNextPage": False}},
                }
            },
        )
    )
    with pytest.raises(LS.Retry, match="could not be read"):
        LS.SYNC.read_many(on(api, bound), [LF.uuid_of("ENG-1")])


# ----------------------------------------------------------------------------- reads


def test_resolve_answers_the_issue_s_uuid_and_issue_the_rest(api, fake, bound):
    fake.issues["ENG-12"] = LF.Issue("Fix the login page", "s-doing", "Doing")
    conn = on(api, bound)
    found = LS.SYNC.issue(conn, "https://linear.app/acme-hq/issue/ENG-12/fix")
    assert found == LS.Issue(
        LF.uuid_of("ENG-12"),
        "ENG-12",
        "https://linear.app/acme-hq/issue/ENG-12",
        "Fix the login page",
        "s-doing",
        "Doing",
        "started",
        "ENG",
        LF.TEAM_ID,
        "2026-12-01T00:00:00.000Z",
    )
    assert LS.SYNC.resolve(conn, "ENG-99") is None and LS.SYNC.resolve(conn, "not an issue") is None


def test_resolve_answers_the_uuid_and_everything_a_pair_shows_by_identifier_uuid_or_link(api, fake, bound):
    fake.issues["ENG-12"] = LF.Issue("Fix the login page", "s-doing", "Doing")
    conn = on(api, bound)
    got = LS.SYNC.resolve(conn, "eng-12")
    assert got == {
        "external_id": LF.uuid_of("ENG-12"),
        "key": "ENG-12",
        "url": "https://linear.app/acme-hq/issue/ENG-12",
        "title": "Fix the login page",
        "status_id": "s-doing",
        "status_name": "Doing",
        "category": "started",
        "scope": "ENG",
        "team_id": LF.TEAM_ID,
        "scope_key": LF.TEAM_ID,
        "revision": "2026-12-01T00:00:00.000Z",
    }
    assert LS.SYNC.resolve(conn, LF.uuid_of("ENG-12")) == got
    assert LS.SYNC.resolve(conn, "https://linear.app/acme-hq/issue/ENG-12/fix-the-login-page") == got


def test_read_many_pages_fifty_ids_a_query_and_follows_linear_s_own_pages(api, fake, bound, monkeypatch):
    for n in range(1, 121):
        fake.issues[f"ENG-{n}"] = LF.Issue(f"Issue {n}", "s-doing")
    fake.page_most = 20  # Linear answers fewer than asked: the cursor brings the rest
    ids = [LF.uuid_of(f"ENG-{n}") for n in range(1, 121)]
    found = LS.SYNC.read_many(on(api, bound), ids)
    seven = found[LF.uuid_of("ENG-7")]
    assert set(found) == set(ids) and seven.title == "Issue 7" and seven.scope == "ENG"
    # every id the issue answers to now, and the team's other name: what the engine finds one issue by
    assert seven.aliases == (LF.uuid_of("ENG-7"), "ENG-7") and seven.scope_key == LF.TEAM_ID
    assert (seven.external_id, seven.key) == (LF.uuid_of("ENG-7"), "ENG-7")  # its immutable id and its key now
    reads = [body for body in fake.seen if body["operationName"] == "LinearIssues"]
    asked = [tuple(b["variables"]["ids"]) for b in reads]
    assert sorted({len(a) for a in asked}) == [20, 50] and all(len(a) <= LS.PAGE for a in asked)
    assert len(set(asked)) == 3 and len(reads) == 3 + 3 + 1  # 50 (3 pages), 50 (3 pages), 20 (1 page)
    assert all("includeArchived: true" in b["query"] for b in reads)


def test_read_many_reads_a_completed_or_canceled_issue_so_a_reopen_is_seen(api, fake, bound):
    fake.issues["ENG-1"] = LF.Issue("One", "s-done", "Done")
    fake.issues["ENG-2"] = LF.Issue("Two", "s-canceled", "Canceled")
    found = LS.SYNC.read_many(on(api, bound), ["ENG-1", "ENG-2"])
    assert (found["ENG-1"].status_id, found["ENG-2"].status_id) == ("s-done", "s-canceled")
    fake.issues["ENG-1"].status_id = "s-doing"  # reopened in Linear
    assert LS.SYNC.read_many(on(api, bound), ["ENG-1", "ENG-2"])["ENG-1"].status_id == "s-doing"


def test_read_many_stops_starting_pages_once_its_time_is_spent_and_keeps_what_it_read(api, fake, bound, monkeypatch):
    for n in range(1, 101):
        fake.issues[f"ENG-{n}"] = LF.Issue(f"Issue {n}", "s-doing")
    ids = [LF.uuid_of(f"ENG-{n}") for n in range(1, 101)]
    ticks = iter([0.0, 0.0, LS.PASS_BUDGET_S + 1])
    monkeypatch.setattr(LS, "CLOCK", lambda: next(ticks))
    assert len(LS.SYNC.read_many(on(api, bound), ids)) == 50  # the second page waits for the next pass
    monkeypatch.setattr(LS, "CLOCK", lambda: 0.0)
    fake.fail_page = len([c for c in fake.calls if c[0] == "read"]) + 2  # the next call's second page
    assert len(LS.SYNC.read_many(on(api, bound), ids)) == 50  # a later page that fails keeps the first
    fake.fail_page = len([c for c in fake.calls if c[0] == "read"]) + 1  # the next call's first page
    with pytest.raises(LS.Retry):  # nothing read: the engine reads again on its next wake
        LS.SYNC.read_many(on(api, bound), ids)


def test_read_many_starts_no_cursor_page_after_the_pass_budget_and_caps_each_call_by_the_time_left(
    api, fake, bound, monkeypatch
):
    for n in range(1, 51):
        fake.issues[f"ENG-{n}"] = LF.Issue(f"Issue {n}", "s-doing")
    fake.page_most, fake.per_call = 10, 9.0  # one query of 50 ids, five slow cursor pages of 10
    monkeypatch.setattr(LS, "CLOCK", lambda: fake.now)
    given: list[tuple[float, float]] = []
    real = LS.call
    monkeypatch.setattr(
        LS, "call", lambda h, doc, seconds=LS.TIMEOUT_S: given.append((fake.now, seconds)) or real(h, doc, seconds)
    )
    found = LS.SYNC.read_many(on(api, bound), [LF.uuid_of(f"ENG-{n}") for n in range(1, 51)])
    assert len(found) == 40  # pages started at 0, 9, 18 and 27 s; the fifth would start at 36 s
    assert [at for at, _ in given] == [0.0, 9.0, 18.0, 27.0]
    assert all(seconds <= LS.PASS_BUDGET_S - at for at, seconds in given) and given[-1][1] == 3.0


def test_read_many_keeps_what_it_read_when_a_later_call_finds_every_slot_busy(api, fake, bound, monkeypatch):
    for n in range(1, 61):
        fake.issues[f"ENG-{n}"] = LF.Issue(f"Issue {n}", "s-doing")
    monkeypatch.setattr(LS, "MAX_IN_FLIGHT", LS.MAX_IN_FLIGHT)  # restored after the test

    def answer_then_fill_the_pool(request):  # the real pool refuses every later call: Busy
        LS.MAX_IN_FLIGHT = 0
        return fake(request)

    monkeypatch.setattr(LS, "TRANSPORT", httpx.MockTransport(answer_then_fill_the_pool))
    assert len(LS.SYNC.read_many(on(api, bound), [LF.uuid_of(f"ENG-{n}") for n in range(1, 61)])) == 50
    with pytest.raises(LS.Busy):  # nothing read: Busy reaches the engine
        LS.SYNC.read_many(on(api, bound), ["ENG-1"])


def _issues_answer(fake, keys, more, cursor):
    nodes = [fake.node(k, fake.issues[k]) for k in keys]
    info = {"hasNextPage": more, "endCursor": cursor}
    return (200, {"data": {"viewer": fake.viewer(), "issues": {"nodes": nodes, "pageInfo": info}}})


@pytest.mark.parametrize("second_cursor", [None, "c1"])  # no cursor, or the same cursor again
def test_read_many_never_takes_a_cursor_that_does_not_advance_as_the_end(api, fake, bound, second_cursor):
    for n in range(1, 61):
        fake.issues[f"ENG-{n}"] = LF.Issue(f"Issue {n}", "s-doing")
    fake.answers += [_issues_answer(fake, ["ENG-1"], True, "c1"), _issues_answer(fake, ["ENG-2"], True, second_cursor)]
    found = LS.SYNC.read_many(on(api, bound), [LF.uuid_of(f"ENG-{n}") for n in range(1, 61)])
    assert set(found) == {LF.uuid_of("ENG-1"), LF.uuid_of("ENG-2")}  # what was read is kept
    reads = [b for b in fake.seen if b["operationName"] == "LinearIssues"]
    assert len(reads) == 2  # the batch is unfinished: the next 10 ids wait for the next pass


def test_the_fake_s_batch_filter_matches_uuids_only_as_linear_s_does_while_issue_takes_either(api, fake, bound):
    fake.issues["ENG-1"] = LF.Issue("One", "s-doing")
    way_in = LS.open_on(store(api), bound)

    def batch(ids):
        data = LS.read(way_in, "LinearIssues", LS.ISSUES, {"ids": ids, "first": LS.PAGE, "after": None})
        return [n["identifier"] for n in data["issues"]["nodes"]]

    assert batch(["ENG-1"]) == [] and batch([LF.uuid_of("ENG-1")]) == ["ENG-1"]
    by_key, by_id = LS.SYNC.issue(on(api, bound), "ENG-1"), LS.SYNC.issue(on(api, bound), LF.uuid_of("ENG-1"))
    assert by_key is not None and by_key == by_id


def test_read_many_batches_uuids_then_reads_each_identifier_on_its_own(api, fake, bound):
    for n in (1, 2, 3):
        fake.issues[f"ENG-{n}"] = LF.Issue(f"Issue {n}", "s-doing")
    one = LF.uuid_of("ENG-1")
    found = LS.SYNC.read_many(on(api, bound), [one, "ENG-2", "eng-3", "ENG-404"])
    assert set(found) == {one, "ENG-2", "eng-3"}  # each under the id it was asked by; one Linear has not is left out
    assert (found["ENG-2"].external_id, found["ENG-2"].key) == (LF.uuid_of("ENG-2"), "ENG-2")
    assert found["eng-3"].key == "ENG-3" and found[one].key == "ENG-1"
    reads = [c for c in fake.calls if c[0] in ("look", "read")]
    assert reads == [("read", (one,)), ("look", "ENG-2"), ("look", "ENG-3"), ("look", "ENG-404")]


def test_read_many_reads_identifiers_one_by_one_only_while_the_pass_budget_lasts(api, fake, bound, monkeypatch):
    for n in range(1, 6):
        fake.issues[f"ENG-{n}"] = LF.Issue(f"Issue {n}", "s-doing")
    fake.per_call = 12.0
    monkeypatch.setattr(LS, "CLOCK", lambda: fake.now)
    given: list[tuple[float, float]] = []
    real = LS.call
    monkeypatch.setattr(
        LS, "call", lambda h, doc, seconds=LS.TIMEOUT_S: given.append((fake.now, seconds)) or real(h, doc, seconds)
    )
    found = LS.SYNC.read_many(on(api, bound), [f"ENG-{n}" for n in range(1, 6)])
    assert set(found) == {"ENG-1", "ENG-2", "ENG-3"}  # looks started at 0, 12 and 24 s; the fourth would at 36 s
    assert [at for at, _ in given] == [0.0, 12.0, 24.0] and given[-1][1] == LS.PASS_BUDGET_S - 24.0


def test_an_identifier_read_that_fails_keeps_what_was_read_and_with_none_read_tells_the_engine(api, fake, bound):
    for n in (1, 2):
        fake.issues[f"ENG-{n}"] = LF.Issue(f"Issue {n}", "s-doing")
    looks = iter([None, httpx.ReadTimeout("synthetic: no answer")])

    def second_look_fails():
        failing = next(looks, None)
        if failing is not None:
            raise failing

    fake.before_look = second_look_fails
    assert set(LS.SYNC.read_many(on(api, bound), ["ENG-1", "ENG-2"])) == {"ENG-1"}
    fake.answers.append((200, _errors("INTERNAL_ERROR")))
    with pytest.raises(LS.Retry):  # nothing read: the engine reads again on its next wake
        LS.SYNC.read_many(on(api, bound), ["ENG-1"])
    fake.answers.append((200, _errors("FORBIDDEN")))
    with pytest.raises(LS.Refusal):
        LS.SYNC.read_many(on(api, bound), ["ENG-1"])


def test_read_many_reads_uuids_first_and_keeps_time_for_an_identifier_look(api, fake, bound, monkeypatch):
    for n in range(1, 6):
        fake.issues[f"ENG-{n}"] = LF.Issue(f"Issue {n}", "s-doing")
    fake.per_call = 8.0
    monkeypatch.setattr(LS, "CLOCK", lambda: fake.now)
    monkeypatch.setattr(LS, "PAGE", 1)  # a query a UUID: four queries would spend the whole pass
    uuids = [LF.uuid_of(f"ENG-{n}") for n in range(1, 5)]
    found = LS.SYNC.read_many(on(api, bound), ["ENG-5", *uuids])
    reads = [c for c in fake.calls if c[0] in ("look", "read")]
    # UUID queries start only while the time kept for identifiers (one call's timeout) is still ahead
    assert reads == [("read", (uuids[0],)), ("read", (uuids[1],)), ("read", (uuids[2],)), ("look", "ENG-5")]
    assert set(found) == {*uuids[:3], "ENG-5"}


def test_identifiers_that_never_answer_block_neither_uuids_nor_the_other_identifiers_pass_after_pass(
    api, fake, bound, monkeypatch
):
    for n in range(1, 8):
        fake.issues[f"ENG-{n}"] = LF.Issue(f"Issue {n}", "s-doing")
    fake.per_call = 12.0
    monkeypatch.setattr(LS, "CLOCK", lambda: fake.now)
    stuck = {"ENG-1", "ENG-2", "ENG-3"}

    def stuck_ones_time_out():
        if fake.calls[-1][1] in stuck:
            raise httpx.ReadTimeout("synthetic: no answer")

    fake.before_look = stuck_ones_time_out
    healthy = LF.uuid_of("ENG-7")
    asked = [*sorted(stuck), "ENG-4", "ENG-5", "ENG-6", healthy]  # as the sweep's page asks, the same every pass
    read: set[str] = set()
    for _ in range(6):
        fake.calls.clear()
        found = LS.SYNC.read_many(on(api, bound), asked)
        assert healthy in found  # every pass reads the UUID pair
        read |= set(found)
    assert {"ENG-4", "ENG-5", "ENG-6"} <= read  # each identifier Linear answers is read within a few passes


@pytest.mark.parametrize("code", ["FORBIDDEN", "INVALID_INPUT"])
def test_an_identifier_linear_refuses_on_its_own_is_skipped_and_holds_back_no_other_read(api, fake, bound, code):
    for n in (1, 2, 3):
        fake.issues[f"ENG-{n}"] = LF.Issue(f"Issue {n}", "s-doing")
    fake.refuse["ENG-1"] = code  # an issue the key may not see, or one Linear no longer takes the identifier of
    healthy = LF.uuid_of("ENG-3")
    found = LS.SYNC.read_many(on(api, bound), ["ENG-1", "ENG-2", healthy])
    assert set(found) == {"ENG-2", healthy}
    assert set(LS.SYNC.read_many(on(api, bound), ["ENG-1", "ENG-2", healthy])) == {"ENG-2", healthy}  # pass after pass
    with pytest.raises(LS.Refusal):  # nothing read at all: the engine is told
        LS.SYNC.read_many(on(api, bound), ["ENG-1"])


@pytest.mark.parametrize("code", ["AUTHENTICATION_ERROR", "USAGE_LIMIT_EXCEEDED", "FEATURE_NOT_ACCESSIBLE"])
def test_a_refusal_of_the_key_itself_at_an_identifier_still_stops_the_read(api, fake, bound, code):
    fake.issues["ENG-2"] = LF.Issue("Issue 2", "s-doing")
    fake.refuse["ENG-2"] = code
    with pytest.raises(LS.Refusal):
        LS.SYNC.read_many(on(api, bound), ["ENG-2", LF.uuid_of("ENG-2")])


def test_a_team_is_never_read_out_of_a_uuid():
    assert LS.PROVIDER.scope("ENG-12") == "ENG" and LS.PROVIDER.scope(LF.uuid_of("ENG-12")) == ""


def test_resolve_never_answers_another_workspace_s_link_with_this_workspace_s_issue(api, fake, bound):
    fake.issues["ENG-12"] = LF.Issue("Acme's issue", "s-doing")
    conn = on(api, bound)
    assert LS.SYNC.resolve(conn, "https://linear.app/globex/issue/ENG-12") is None
    assert LS.SYNC.issue(conn, "https://linear.app/globex/issue/ENG-12/fix") is None
    assert [c for c in fake.calls if c[0] == "look"] == []  # nothing asked of Linear
    assert LS.SYNC.resolve(conn, "https://linear.app/acme-hq/issue/ENG-12")["key"] == "ENG-12"


def test_a_binding_never_commits_when_the_auth_scheme_changes_while_linear_is_asked(api, fake, monkeypatch):
    tool = LF.tool(api)
    real = LS.who

    def edited_meanwhile(headers):
        with store(api).transaction() as c:
            c.execute("UPDATE tools SET auth_scheme='query:access_token' WHERE id=?", (tool,))
        return real(headers)

    monkeypatch.setattr(LS, "who", edited_meanwhile)
    assert LF.bind(api, tool, expected=409)["code"] == "key_changed"
    with store(api).read() as c:
        assert not LS.integration(c, tool)
    monkeypatch.setattr(LS, "who", real)
    said = LF.bind(api, tool, expected=422)  # a key sent in the address is refused before Linear is asked
    assert said["code"] == "record_integration" and "header" in said["detail"]


def test_statuses_follows_linear_s_cursor_and_never_answers_an_incomplete_list(api, fake, bound, monkeypatch):
    fake.states_most = 3
    got = LS.SYNC.statuses(on(api, bound), "")
    assert [s["id"] for s in got] == list(LF.TYPES)
    assert sum(c[0] == "states" for c in fake.calls) == 3  # 3 + 3 + 1
    monkeypatch.setattr(LS, "STATE_PAGES", 2)
    with pytest.raises(LS.Retry, match="more workflow states"):
        LS.SYNC.statuses(on(api, bound), "")


def test_statuses_stops_at_a_workflow_state_cursor_that_does_not_advance(api, fake, bound, monkeypatch):
    fake.states_most = 3
    real = LS.read

    def stuck(on, name, query, variables):  # Linear hands back the first page's cursor again
        data = real(on, name, query, variables)
        if name == "LinearStates" and data["workflowStates"]["pageInfo"]["hasNextPage"]:
            data["workflowStates"]["pageInfo"]["endCursor"] = "3"
        return data

    monkeypatch.setattr(LS, "read", stuck)
    with pytest.raises(LS.Retry, match="same place"):
        LS.SYNC.statuses(on(api, bound), "")
    assert sum(c[0] == "states" for c in fake.calls) == 2  # never asks for the same page again


def test_statuses_lists_a_team_s_workflow_states_with_their_type(api, fake, bound):
    got = LS.SYNC.statuses(on(api, bound), "eng")
    assert {"id": "s-done", "name": "s-done", "category": "completed"} in got
    assert fake.calls[-1] == ("states", json.dumps({"team": {"key": {"eq": "ENG"}}}, sort_keys=True))
    LS.SYNC.statuses(on(api, bound), "")
    assert fake.calls[-1] == ("states", "null")
    assert [s["id"] for s in LS.SYNC.statuses(on(api, bound), LF.TEAM_ID)] == list(LF.TYPES)
    assert fake.calls[-1] == ("states", json.dumps({"team": {"id": {"eq": LF.TEAM_ID}}}, sort_keys=True))
    assert LS.SYNC.statuses(on(api, bound), LF.uuid_of("team:OPS")) == []  # no such team: no states


def test_normalize_title_keeps_a_title_on_one_line_and_never_cuts_it():
    assert LS.SYNC.normalize_title("  Fix the\r\n login\tpage  ") == "Fix the  login page"
    assert LS.SYNC.normalize_title("x" * 300) == "x" * 300 and LS.SYNC.max_title == 255


# ----------------------------------------------------------------------------- outbound_linear


def test_set_title_and_set_status_send_one_issue_update_each(api, fake, bound):
    fake.issues["ENG-1"] = LF.Issue("One", "s-todo")
    conn = on(api, bound)
    got = OL.set_title(conn, "ENG-1", "One, renamed")
    assert got == {"issue": LF.uuid_of("ENG-1"), "identifier": "ENG-1", "title": "One, renamed"}
    assert OL.set_status(conn, "ENG-1", "s-doing")["status"] == "s-doing"
    sent = [b for b in fake.seen if b["operationName"] == "LinearIssueUpdate"]
    assert [b["variables"] for b in sent] == [
        {"id": "ENG-1", "input": {"title": "One, renamed"}},
        {"id": "ENG-1", "input": {"stateId": "s-doing"}},
    ]
    assert "issueUpdate(id: $id, input: $input)" in sent[0]["query"]
    assert (OL.reconcile_field(conn, "ENG-1", "title"), OL.reconcile_field(conn, "ENG-1", "status")) == (
        "One, renamed",
        "s-doing",
    )
    assert OL.reconcile_field(conn, "ENG-404", "title") is None


@pytest.mark.parametrize("title", ["x" * 256, "Two\nlines", " padded", ""])
def test_a_title_linear_would_change_is_never_sent(api, fake, bound, title):
    fake.issues["ENG-1"] = LF.Issue("One", "s-todo")
    with pytest.raises(LS.Refusal):
        OL.set_title(on(api, bound), "ENG-1", title)
    assert fake.writes() == []


@pytest.fixture
def permitted(monkeypatch):
    """The engine's last permit lets a bare row's write go: these tests are about Linear's answers, and the
    conformance suite runs the real permit against real pairs."""
    monkeypatch.setattr(S, "_last_permit", lambda store, row, ids: "")


def _row(tool, operation="set_title", value="Two", destination="ENG-1"):
    payload = {"title": value} if operation == "set_title" else {"status_id": value, "status_name": value}
    return {
        "id": "a1",
        "channel": "linear",
        "connection_id": tool,
        "destination": destination,
        "operation": operation,
        "payload": json.dumps(payload),
        "metadata": json.dumps({"value": value}),
        "actor": H.TICO_ACTOR,
    }


@pytest.mark.parametrize(
    "answer, outcome",
    [
        ((200, _errors("FORBIDDEN")), "refused"),
        ((400, _errors("INVALID_INPUT")), "refused"),
        ((200, {"data": {"issueUpdate": {"success": False, "issue": None}}}), "refused"),
        ((200, _errors("RATELIMITED")), "safe"),
        ((429, None), "safe"),
        ((200, _errors("INTERNAL_ERROR")), "unknown"),
        ((200, {"data": {"issueUpdate": {"success": True}}, "errors": [{"message": "m"}]}), "unknown"),
        ((200, {"data": {"issueUpdate": {"success": True, "issue": {"id": "u", "title": "Other"}}}}), "unknown"),
        ((200, {"data": {}}), "unknown"),
        # data beside errors: the update may have landed, so the gate reads it back rather than calling it refused
        (
            (
                200,
                {
                    **_errors("FORBIDDEN"),
                    "data": {"issueUpdate": {"success": True, "issue": {"id": "u", "title": "Two"}}},
                },
            ),
            "unknown",
        ),
        ((200, {**_errors("RATELIMITED"), "data": {"issueUpdate": {"success": True}}}), "unknown"),
        ((502, None), "unknown"),
        (httpx.ReadTimeout("slow"), "unknown"),
    ],
)
def test_dispatch_answers_the_gate_from_what_linear_said_at_the_write(api, fake, bound, permitted, answer, outcome):
    fake.issues["ENG-1"] = LF.Issue("One", "s-todo")
    fake.write_answers.append(answer)
    if outcome == "refused":
        with pytest.raises(OA.Refused):
            OL.dispatch(store(api), _row(bound))
    elif outcome == "safe":
        assert isinstance(OL.dispatch(store(api), _row(bound)), OA.SafeRejection)
    else:
        with pytest.raises(Exception) as raised:  # unknown: the gate reconciles it
            OL.dispatch(store(api), _row(bound))
        assert not isinstance(raised.value, (OA.Refused, LS.Refusal, LS.Retry)) and LF.TOKEN not in str(raised.value)
    assert [c[0] for c in fake.calls] == ["look", "set_title"]  # read back first, then the one write


@pytest.fixture
def synced(api, monkeypatch):
    """The conformance suite's world on the real Linear adapter: pipeline Eng, its status map, Ben writing through."""
    from backend.tests.helpers import issue_sync_conformance as C
    from backend.tests.helpers import issue_sync_fake as F
    from backend.tests.helpers.engine import pipeline

    monkeypatch.setattr(S, "_state", {"store": None, "swept": None, "sweeping": False})
    with F.store(api).transaction() as c:
        pipeline(
            c, "eng", "Eng", stages=({"name": "Build", "owner": "assignee"}, {"name": "Review", "owner": "assignee"})
        )
    tool, fake = F.provide(api, monkeypatch, F.LINEAR)
    body = {"pipeline_id": "eng", "provider": "linear", "connection_id": tool, "rows": C.MAP[:3] + C.MAP[4:]}
    made = api.post("/api/v2/issue-sync/maps", json=body, headers=headers("ana-test"))
    assert made.status_code == 200, made.text
    return C.paired(C.World(api, fake, F.LINEAR, tool, made.json()["map"]["id"]))


@pytest.mark.parametrize("field_name", ["title", "status"])
def test_a_stored_write_whose_permit_goes_stale_while_linear_is_read_is_canceled_and_nothing_is_sent(
    synced, field_name, monkeypatch
):
    from backend.tests.helpers import issue_sync_conformance as C
    from backend.tests.helpers import issue_sync_fake as F

    w = synced
    C.turn(w)
    if field_name == "title":
        C.retitle(w, "Fix the login page on Safari")
    else:
        C.move(w, "eng-review")
    S.reconcile(w.store, [w.pair])
    queued = C.field(w, field_name)["action_id"]
    # The gate's permit has passed; Ben loses write access while the adapter reads the issue back.
    w.fake.before_look = lambda: F.grant(w.api, w.tool, "human:ben", level="read")
    asked: list[list[str]] = []
    real = S._last_permit
    monkeypatch.setattr(S, "_last_permit", lambda store, row, ids: asked.append(ids) or real(store, row, ids))
    assert F.deliver(w.api) == ["canceled"]
    with w.store.read() as c:
        row = OA.get(c, queued)
    assert row["state"] == "canceled" and str(row["last_error"]).startswith(S.STALE)
    assert w.fake.writes() == [] and [c[0] for c in w.fake.calls].count("look") >= 1
    # A status write names every id the issue answers to now (release close-out may claim it under any of them); a
    # title write the UUID it goes to, which the pair was promoted to at its first read.
    assert set(asked[-1]) == ({LF.uuid_of("ENG-7"), "ENG-7"} if field_name == "status" else {LF.uuid_of("ENG-7")})


def test_dispatch_writes_nothing_when_the_issue_already_shows_the_value_and_a_failed_read_is_safe(
    api, fake, bound, permitted
):
    fake.issues["ENG-1"] = LF.Issue("Two", "s-todo")
    assert OL.dispatch(store(api), _row(bound)) == {"already": True, "title": "Two"}
    assert fake.writes() == []
    fake.answers.append((200, _errors("INTERNAL_ERROR")))  # the read back fails: nothing was written, try again
    assert isinstance(OL.dispatch(store(api), _row(bound, value="Three")), OA.SafeRejection)
    fake.answers.append((200, _errors("AUTHENTICATION_ERROR")))
    with pytest.raises(OA.Refused):
        OL.dispatch(store(api), _row(bound, value="Three"))
    assert fake.writes() == []


def test_reconcile_settles_an_unknown_write_only_from_linear_s_own_record(api, fake, bound):
    fake.issues["ENG-1"] = LF.Issue("One", "s-todo")
    assert OL.reconcile(store(api), _row(bound, "set_status", "s-doing")) is None
    fake.issues["ENG-1"].status_id = "s-doing"
    settled = OL.reconcile(store(api), _row(bound, "set_status", "s-doing"))
    assert settled.state == "done" and settled.receipt == {"status": "s-doing", "reconciled": True}
    fake.answers.append((200, _errors("INTERNAL_ERROR")))
    assert OL.reconcile(store(api), _row(bound, "set_status", "s-doing")) is None  # a failed read proves nothing


def test_prepare_takes_only_tico_s_own_sync_writes_through_a_bound_connection(api, bound):
    with store(api).transaction() as c:
        args = dict(operation="set_title", connection_id=bound)
        assert OL.prepare(c, None, H.TICO_ACTOR, "ENG-1", {"title": "x"}, **args) == ("external", "ENG-1")
        with pytest.raises(Problem, match="Only Tico's two-way issue sync"):
            OL.prepare(c, None, "bot:ops", "ENG-1", {"title": "x"}, **args)
        with pytest.raises(Problem, match="destination is the issue"):
            OL.prepare(c, None, H.TICO_ACTOR, "not an issue", {"title": "x"}, **args)
        with pytest.raises(Problem, match="Linear does set_title and set_status"):
            OL.prepare(c, None, H.TICO_ACTOR, "ENG-1", {"body": "x"}, operation="comment", connection_id=bound)
        with pytest.raises(Problem, match="1 to 255"):
            OL.prepare(c, None, H.TICO_ACTOR, "ENG-1", {"title": "x" * 256}, **args)
        c.execute("DELETE FROM linear_workspaces")
        with pytest.raises(Problem, match="bound to one workspace"):
            OL.prepare(c, None, H.TICO_ACTOR, "ENG-1", {"title": "x"}, **args)


def test_linear_writes_default_to_on_their_own_as_jira_s_do():
    assert OA.ADAPTERS["linear"].defaults == OA.ADAPTERS["jira"].defaults
    assert OA.ADAPTERS["linear"].defaults == {"external": "on_their_own", "internal": "on_their_own"}
