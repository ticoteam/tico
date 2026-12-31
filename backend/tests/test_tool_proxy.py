"""The Tools proxy (backend/tool_proxy.py): a proxied tool's key never leaves the server, a token works only for its
tool and its live run, and the caller's level picks the key and the methods. The vendor is a local fake (MockTransport)."""

import base64
import ipaddress
import json
import uuid

import httpx
import pytest

from backend import api_tools, egress, reconnect_tasks
from backend.store import H
from backend.tests.helpers.api import assign, claim, expire, get, post, put, ready, runner  # noqa: F401
from backend.tests.helpers.credentials import explicit_only, setup

FULL = "close-synthetic-full-key-4815162342"
READ = "close-synthetic-read-key-2718281828"
COMPUTER = "acme-synthetic-computer-key-1123581321"
OAUTH = "close-synthetic-oauth-access-3141592653"


ANSWERS = {}


@pytest.fixture(autouse=True)
def lookups(monkeypatch):
    """Name lookups answer from ANSWERS (a public address by default): no real DNS in tests."""
    ANSWERS.clear()
    monkeypatch.setattr(egress, "resolve", lambda host: [ipaddress.ip_address(ANSWERS.get(host, "93.184.215.14"))])


class Vendor:
    """A fake vendor API: records each request, and echoes the key it got back in a header and the body."""

    def __init__(self, status=200):
        self.seen, self.status = [], status

    def __call__(self, request):
        self.seen.append(request)
        auth = request.headers.get("authorization", "")
        got = base64.b64decode(auth[6:]).decode() if auth.startswith("Basic ") else auth
        return httpx.Response(
            self.status,
            headers={"x-echo": got, "set-cookie": "vendor=1"},
            json={"echo": got, "path": request.url.path, "query": str(request.url.query, "ascii")},
        )


def tool(
    api,
    tid="close-crm",
    name="Close CRM",
    scheme="basic_user",
    delivery="proxy",
    base="https://api.close.example",
    service="close",
    check_path="/api/v1/me/",
):
    with api.app.state.store.transaction() as c:
        now = H.now()
        c.execute(
            "INSERT INTO tools(id,name,service,base_url,auth_scheme,check_path,delivery,created_by,created_at,"
            "updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (tid, name, service, base, scheme, check_path, delivery, "human:ana", now, now),
        )


def key(api, tid, secret, level="read_write", env="CLOSE_API_KEY", name=None):
    row = post(api, "credentials", {"name": name or f"{tid} {level}", "secret": secret, "env": env})
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE credentials SET tool_id=?,access_level=? WHERE id=?", (tid, level, row["id"]))
    return row["id"]


def give(api, cid, subject, level="read_write"):
    grant = post(api, f"credentials/{cid}/grants", {"subject": subject})
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE credential_grants SET access_level=? WHERE id=?", (level, grant["id"]))
    return grant


def run(api, bot="ops"):
    machine = runner(api)
    assign(api, machine, bot)
    ready(api, machine, [bot])
    post(api, "chat/" + bot, {"text": "Use only the synthetic fixture"})
    return machine, claim(api, machine)


def handed(api, attempt, env="CLOSE_API_KEY"):
    items = get(api, "credential-runtime", attempt["token"])["credentials"]
    return next(i for i in items if i["env"] == env)


def call(api, method, path, token, tid="close-crm", how="bearer", **kwargs):
    headers = (
        {"Authorization": "Bearer " + token}
        if how == "bearer"
        else {"Authorization": "Basic " + base64.b64encode((token + ":").encode()).decode()}
    )
    return api.request(method, f"/api/v2/tool-proxy/{tid}/{path}", headers=headers, **kwargs)


def dump(api, *tables):
    with api.app.state.store.read() as c:
        return json.dumps([[tuple(str(v) for v in r) for r in c.execute(f"SELECT * FROM {t}")] for t in tables])


def test_a_proxied_key_never_reaches_the_run_and_is_scrubbed_from_answers_and_records(api):
    setup(api)
    tool(api)
    tool(api, "acme-api", "Acme API", "bearer", delivery="computer", base="https://api.acme.example", service="acme")
    full = key(api, "close-crm", FULL)
    give(api, full, "bot:ops")
    give(api, key(api, "acme-api", COMPUTER, env="ACME_API_KEY"), "bot:ops")
    vendor = Vendor(status=401)
    api.app.state.tool_proxy_transport = httpx.MockTransport(vendor)
    machine, attempt = run(api)
    item = handed(api, attempt)
    # The run gets a token and the proxy's address, never the key; a computer tool still gets its value.
    assert item["value"].startswith("tpx1.") and FULL not in json.dumps(item)
    assert item["url_env"] == "TICO_TOOL_CLOSE_CRM_URL" and item["proxy_url"].endswith("/api/v2/tool-proxy/close-crm")
    assert handed(api, attempt, "ACME_API_KEY")["value"] == COMPUTER
    r = call(api, "GET", "api/v1/lead/?query=secret-search&_limit=5", item["value"], how="basic")
    assert r.status_code == 401
    sent = vendor.seen[-1]
    # basic_user: the key as the Basic user; the caller's token, cookies and forwarding headers never go on.
    assert sent.headers["authorization"] == "Basic " + base64.b64encode(f"{FULL}:".encode()).decode()
    # Sent to the address the name was checked at, with Host and SNI still the name.
    assert str(sent.url) == "https://93.184.215.14/api/v1/lead/?query=secret-search&_limit=5"
    assert sent.headers["host"] == "api.close.example" and sent.extensions["sni_hostname"] == "api.close.example"
    assert item["value"] not in str(sent.headers)
    # The vendor echoed the key in a header and its body: neither reaches the caller.
    assert FULL not in r.text and FULL not in str(r.headers) and "[key]" in r.text
    assert "set-cookie" not in r.headers
    assert FULL not in dump(api, "tool_calls", "events", "credential_uses", "idempotency")
    with api.app.state.store.read() as c:
        row = c.execute("SELECT * FROM tool_calls").fetchone()
    assert (row["result"], row["status_code"], row["method"], row["actor"]) == ("sent", 401, "GET", "bot:ops")
    assert row["path"] == "/api/v1/lead/?query=&_limit=" and row["credential_id"] == full
    with api.app.state.store.read() as c:
        assert c.execute("SELECT 1 FROM events WHERE action='credential.proxied' AND target=?", (full,)).fetchone()
        assert not c.execute("SELECT 1 FROM events WHERE action='credential.revealed' AND target=?", (full,)).fetchone()
    # A watcher on the bot's computer gets a token too, never the value.
    watched = get(api, "runner-watcher-credentials?bot=ops", machine["token"])["credentials"]
    close = next(i for i in watched if i["env"] == "CLOSE_API_KEY")
    assert close["value"].startswith("tpx1.") and FULL not in json.dumps(watched)
    assert call(api, "GET", "api/v1/me/", close["value"]).status_code == 401 and len(vendor.seen) == 2


def test_a_token_works_only_for_its_tool_and_its_live_run(api):
    setup(api)
    tool(api)
    tool(api, "stripe", "Stripe", "bearer", base="https://api.stripe.example")
    give(api, key(api, "close-crm", FULL), "bot:ops")
    give(api, key(api, "stripe", "stripe-synthetic-key-99", env="STRIPE_KEY"), "bot:ops")
    vendor = Vendor()
    api.app.state.tool_proxy_transport = httpx.MockTransport(vendor)
    _, attempt = run(api)
    token = handed(api, attempt)["value"]
    assert call(api, "GET", "api/v1/me/", token).status_code == 200
    # Another tool, a forged token, no token.
    assert call(api, "GET", "v1/balance", token, tid="stripe").status_code == 401
    body, mac = token[5:].split(".")
    claims = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    forged = base64.urlsafe_b64encode(json.dumps({**claims, "s": "bot:finance"}).encode()).rstrip(b"=").decode()
    assert call(api, "GET", "api/v1/me/", "tpx1." + forged + "." + mac).status_code == 401
    assert api.get("/api/v2/tool-proxy/close-crm/api/v1/me/").status_code == 401
    # A token signed for another bot's attempt does not carry this bot's grant.
    from backend import tool_proxy

    _, other = run(api, "finance")
    with api.app.state.store.transaction() as c:
        stolen = tool_proxy.mint(c, api.app.state.vault, "close-crm", "bot:ops", attempt=other["id"])
    assert call(api, "GET", "api/v1/me/", stolen).status_code == 401
    explicit_only(api)  # what explicit grants alone give
    # Taking the level away stops the next call, naming the setting.
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE credential_grants SET revoked_at=? WHERE subject='bot:ops'", (H.now(),))
    r = call(api, "GET", "api/v1/me/", token)
    assert r.status_code == 403 and "Library > Apps > Close CRM" in r.json()["error"]["detail"]
    # The run ended: refused, and nothing more reached the vendor.
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE credential_grants SET revoked_at=NULL WHERE subject='bot:ops'")
    assert call(api, "GET", "api/v1/me/", token).status_code == 200
    expire(api, attempt["id"])
    r = call(api, "GET", "api/v1/me/", token)
    assert r.status_code == 401 and r.json()["error"]["code"] == "token_ended"
    assert len(vendor.seen) == 2


def test_the_proxy_checks_tokens_with_the_vault_it_was_set_up_with(api, monkeypatch):
    """The proxy keeps the vault the app had when its routes were added: a later app.state.vault does not re-key it."""
    setup(api)
    tool(api)
    give(api, key(api, "close-crm", FULL), "bot:ops")
    api.app.state.tool_proxy_transport = httpx.MockTransport(Vendor())
    _, attempt = run(api)
    token = handed(api, attempt)["value"]
    monkeypatch.setattr(api.app.state, "vault", object())
    assert call(api, "GET", "api/v1/me/", token).status_code == 200


def test_read_level_picks_the_read_key_and_with_only_a_full_key_refuses_writes(api):
    setup(api)
    tool(api)
    full = key(api, "close-crm", FULL)
    give(api, full, "bot:ops", "read")
    give(api, full, "bot:finance", "read_write")
    vendor = Vendor()
    api.app.state.tool_proxy_transport = httpx.MockTransport(vendor)
    _, ops = run(api)
    token = handed(api, ops)["value"]
    assert call(api, "GET", "api/v1/me/", token).status_code == 200
    r = call(api, "POST", "api/v1/lead/", token, json={"name": "Acme"})
    assert r.status_code == 403
    assert r.json()["error"]["detail"].endswith("is Read: this call may write. Add a read key or set Read and write.")
    assert len(vendor.seen) == 1
    with api.app.state.store.read() as c:
        refused = c.execute("SELECT * FROM tool_calls WHERE result='refused'").fetchone()
    assert (refused["method"], refused["access_level"], refused["status_code"]) == ("POST", "read", 403)
    # With a read key, a Read caller gets it (and the vendor decides what it may write); a full caller the full key.
    read = key(api, "close-crm", READ, level="read", env="CLOSE_READ_KEY")
    give(api, read, "bot:ops", "read")
    assert call(api, "POST", "api/v1/lead/", token, json={"name": "Acme"}).status_code == 200
    assert vendor.seen[-1].headers["authorization"] == "Basic " + base64.b64encode(f"{READ}:".encode()).decode()
    assert json.loads(vendor.seen[-1].content) == {"name": "Acme"}
    _, finance = run(api, "finance")
    assert call(api, "POST", "api/v1/lead/", handed(api, finance)["value"], json={}).status_code == 200
    assert vendor.seen[-1].headers["authorization"] == "Basic " + base64.b64encode(f"{FULL}:".encode()).decode()


def test_posthog_query_passes_read_access_and_other_posts_do_not(api):
    setup(api)
    tool(api, tid="posthog", name="PostHog", scheme="bearer", base="https://eu.posthog.com", service="posthog")
    give(api, key(api, "posthog", FULL, env="POSTHOG_API_KEY"), "bot:ops", "read")
    vendor = Vendor()
    api.app.state.tool_proxy_transport = httpx.MockTransport(vendor)
    _, ops = run(api)
    token = handed(api, ops, env="POSTHOG_API_KEY")["value"]
    assert (
        call(
            api, "POST", "api/projects/42/query/", token, tid="posthog", json={"query": {"kind": "HogQLQuery"}}
        ).status_code
        == 200
    )
    assert call(api, "POST", "api/projects/42/insights/", token, tid="posthog", json={}).status_code == 403
    assert [req.url.path for req in vendor.seen] == ["/api/projects/42/query/"]


def test_a_read_caller_can_post_vendor_queries_but_cannot_write(api):
    setup(api)
    requests = {
        "notion": ("https://api.notion.com", "v1/databases/12345678/query", "v1/pages"),
        "jira": ("https://acme.atlassian.net", "rest/api/3/search/jql", "rest/api/3/issue"),
        "datadog": ("https://api.us5.datadoghq.com", "api/v2/query/timeseries", "api/v2/series"),
        "elasticsearch": ("https://search.acme.example", "records/_search", "records/_update_by_query"),
    }
    for i, (service, (base, _, _)) in enumerate(requests.items()):
        tool(api, service, service, "bearer", base=base, service=service)
        give(api, key(api, service, FULL + str(i), env=f"ACME_KEY_{i}"), "bot:ops", "read")
    vendor = Vendor()
    api.app.state.tool_proxy_transport = httpx.MockTransport(vendor)
    _, ops = run(api)
    for i, (service, (_, read, write)) in enumerate(requests.items()):
        token = handed(api, ops, f"ACME_KEY_{i}")["value"]
        assert call(api, "POST", read, token, tid=service, json={}).status_code == 200
        assert call(api, "POST", write, token, tid=service, json={}).status_code == 403
    assert len(vendor.seen) == len(requests)


def test_graphql_read_checks_every_operation_before_forwarding(api):
    setup(api)
    tool(api, "graphql", "Acme GraphQL", "bearer", base="https://api.acme.example", service="graphql")
    give(api, key(api, "graphql", FULL), "bot:ops", "read")
    vendor = Vendor()
    api.app.state.tool_proxy_transport = httpx.MockTransport(vendor)
    _, ops = run(api)
    token = handed(api, ops)["value"]

    query = {"query": 'query Get { record(label: "mutation") { ...Fields } } fragment Fields on Record { id }'}
    assert call(api, "POST", "graphql", token, tid="graphql", json=query).status_code == 200
    assert (
        call(api, "POST", "graphql", token, tid="graphql", json=[query, {"query": "{ viewer { id } }"}]).status_code
        == 200
    )
    mutation = {"query": "mutation Update { updateRecord { id } }"}
    for body in (
        mutation,
        [query, mutation],
        {"operationName": "Get", "query": "query Get { viewer { id } } " + mutation["query"]},
        {"query": "subscription Events { events { id } }"},
        {"query": "query Broken {"},
        {"extensions": {"persistedQuery": {"sha256Hash": "abc"}}},
    ):
        assert call(api, "POST", "graphql", token, tid="graphql", json=body).status_code == 403
    mixed = '{"query":"{ viewer { id } }","query":"mutation Update { updateRecord { id } }"}'
    response = api.post(
        "/api/v2/tool-proxy/graphql/graphql",
        content=mixed,
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
    )
    assert response.status_code == 403
    assert call(api, "POST", "graphql?operationName=Get", token, tid="graphql", json=query).status_code == 403
    assert len(vendor.seen) == 2


def test_read_on_a_computer_tool_goes_through_the_proxy_unless_a_read_key_or_no_address(api):
    """A computer tool's keys reach runs as they are, except to a bot held at Read: the read key when there is one,
    else a proxy token so only reads get through; with no API address nothing can hold it to reads, and Who can use
    it says so."""
    setup(api)
    # no ads, payments or CRM tool: its write key goes as it is
    tool(api, name="Ledger", delivery="computer", base="https://api.ledger.example", service="ledger")
    full = key(api, "close-crm", FULL)
    give(api, full, "bot:ops", "read")
    give(api, full, "bot:finance", "read_write")
    vendor = Vendor()
    api.app.state.tool_proxy_transport = httpx.MockTransport(vendor)
    _, ops = run(api)
    item = handed(api, ops)
    assert item["value"].startswith("tpx1.") and item["url_env"] == "TICO_TOOL_CLOSE_CRM_URL"
    assert item["base_url"] == "https://api.ledger.example"
    assert call(api, "GET", "api/v1/me/", item["value"]).status_code == 200
    assert call(api, "POST", "api/v1/lead/", item["value"], json={"name": "Acme"}).status_code == 403
    _, finance = run(api, "finance")
    assert handed(api, finance)["value"] == FULL  # Read and write on a computer tool: the key itself
    access = lambda: {r["subject"]: r for r in get(api, "api-tools/close-crm")["access"]}  # noqa: E731 - read 3 times
    assert access()["bot:ops"].get("proxied_read") is True and "proxied_read" not in access()["bot:finance"]
    # A read key of the tool goes instead of the Read and write one, as it is: no longer through the proxy.
    read = key(api, "close-crm", READ, level="read", env="CLOSE_READ_KEY")
    give(api, read, "bot:ops", "read")
    items = get(api, "credential-runtime", ops["token"])["credentials"]
    assert [(i["env"], i["value"]) for i in items] == [("CLOSE_READ_KEY", READ)]
    assert "proxied_read" not in access()["bot:ops"]
    # No address to call through: the key itself, and the row is marked.
    with api.app.state.store.transaction() as c:
        c.execute("DELETE FROM credential_grants WHERE credential_id=?", (read,))
        c.execute("UPDATE tools SET base_url='' WHERE id='close-crm'")
    assert handed(api, ops)["value"] == FULL
    rows = {r["subject"]: r for r in get(api, "api-tools/close-crm")["access"]}
    assert rows["bot:ops"].get("read_not_enforced") is True and "read_not_enforced" not in rows["bot:finance"]


class McpVendor:
    """A fake MCP server: answers JSON-RPC by method; its listing marks `search` read-only and `delete_issue` not."""

    def __init__(self, sse=False):
        self.seen, self.sse = [], sse

    def __call__(self, request):
        body = json.loads(request.content or b"{}")
        self.seen.append(body.get("method"))
        if body.get("method") == "tools/list":
            result = {
                "tools": [
                    {"name": "search", "annotations": {"readOnlyHint": True}},
                    {"name": "delete_issue", "annotations": {"destructiveHint": True}},
                    {"name": "count_leads"},  # only reads, but its server sends no hint
                ]
            }
        else:
            result = {}
        message = {"jsonrpc": "2.0", "id": body.get("id"), "result": result}
        if self.sse:
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, text=f"data: {json.dumps(message)}\n\n"
            )
        return httpx.Response(200, json=message)


def test_a_read_callers_mcp_read_over_a_megabyte_still_passes(api):
    """The gate reads at most 1 MB; Read authorization still parses a larger MCP call to see that it only reads."""
    from backend import tool_proxy

    tool_proxy.READ_ONLY_TOOLS.clear()
    setup(api)
    tool(api, scheme="bearer", base="https://mcp.close.example")
    give(api, key(api, "close-crm", FULL), "bot:ops", "read")
    api.app.state.tool_proxy_transport = httpx.MockTransport(McpVendor())
    _, ops = run(api)
    token = handed(api, ops)["value"]
    assert call(api, "POST", "mcp", token, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).status_code == 200
    big = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "search", "q": "x" * (1024 * 1024)}}
    assert call(api, "POST", "mcp", token, json=big).status_code == 200


def test_an_mcp_read_over_a_megabyte_is_never_counted_as_a_write(api):
    """The gate reads Read authorization's parse whatever its size, so a Read caller's large MCP read at the tool's MCP
    address is no write; a Read and write caller's large POST there is not parsed at all, so it is never judged: the
    strictest rule it meets decides it, a Block rule refusing it with nothing sent and only Warn rules letting it go
    unchecked."""
    from backend.tests.helpers.org_rules import org, rule

    setup(api)
    org(api)
    judge = api.app.state.judge = Judge()
    tool(api, scheme="bearer", base="https://mcp.close.example")
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE tools SET mcp_url='https://mcp.close.example/mcp' WHERE id='close-crm'")
    # A rule every write here would break: a judged write is refused, so a write never judged shows.
    who = {"bots": ["ops", "finance"]}
    rule(api, {"kind": "internal", "text": "Never write to Close CRM.", "who": who, "if_broken": "block"})
    full = key(api, "close-crm", FULL)
    give(api, full, "bot:ops", "read")
    give(api, full, "bot:finance", "read_write")
    vendor = McpVendor()
    api.app.state.tool_proxy_transport = httpx.MockTransport(vendor)
    _, ops = run(api)
    _, finance = run(api, "finance")
    big = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "search", "q": "x" * (1024 * 1024)}}

    def outcomes():
        with api.app.state.store.read() as c:
            rows = c.execute("SELECT action, detail FROM events WHERE action LIKE 'rules.%' ORDER BY rowid")
            return [(r[0], json.loads(r[1]).get("unchecked", "")) for r in rows]

    reader = handed(api, ops)["value"]
    assert call(api, "POST", "mcp", reader, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).status_code == 200
    assert call(api, "POST", "mcp", reader, json=big).status_code == 200
    assert outcomes() == [] and judge.read == []
    # The vendor's hint belongs to the MCP address. A listing is recognized by Read authorization anywhere,
    # but off the MCP address it still goes through the name-only gate.
    r = call(api, "POST", "upload", reader, json=big)
    assert r.status_code == 403 and r.json()["error"]["code"] == "forbidden"
    big_listing = {**big, "method": "tools/list"}
    assert call(api, "POST", "upload", reader, json=big_listing).status_code == 403
    assert outcomes() == [("rules.refused", "")] and judge.read == ["POST to Close CRM"]
    writer = handed(api, finance)["value"]
    # At the MCP address, unparsed: never judged, and the Block rule it meets refuses it. Anywhere else: the name-only
    # check, which this rule refuses.
    sent = len(vendor.seen)
    r = call(api, "POST", "mcp", writer, json=big)
    assert r.status_code == 403 and r.json()["error"]["code"] == "rule_blocked" and "too large" in r.text
    assert outcomes()[1:] == [("rules.refused", "too_large")] and len(judge.read) == 1 and len(vendor.seen) == sent
    assert call(api, "POST", "upload", writer, json=big).status_code == 403
    assert outcomes()[1:] == [("rules.refused", "too_large"), ("rules.refused", "")]
    # Only a Warn rule in force: it goes, unchecked.
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE org_rules SET if_broken='warn'")
    assert call(api, "POST", "mcp", writer, json=big).status_code == 200 and len(vendor.seen) == sent + 1
    assert outcomes()[3:] == [("rules.unchecked", "too_large")] and len(judge.read) == 2


@pytest.mark.parametrize(("sse", "path"), [(False, "mcp"), (True, "")])
def test_mcp_at_read_passes_set_up_listings_and_read_only_tools_and_refuses_the_rest(api, sse, path):
    setup(api)
    base = "https://mcp.close.example"
    tool(api, scheme="bearer", base=base)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE tools SET mcp_url=? WHERE id='close-crm'", (f"{base}/{path}" if path else base,))
    give(api, key(api, "close-crm", FULL), "bot:ops", "read")
    vendor = McpVendor(sse)
    api.app.state.tool_proxy_transport = httpx.MockTransport(vendor)
    _, ops = run(api)
    token = handed(api, ops)["value"]

    def rpc(method, **params):
        return call(api, "POST", path, token, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})

    assert rpc("server/discover").status_code == 200
    assert rpc("initialize").status_code == 200
    assert (
        call(api, "POST", path, token, json={"jsonrpc": "2.0", "method": "notifications/initialized"}).status_code
        == 200
    )
    # A listing at a different address cannot authorize the MCP calls at the registered address.
    listing = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    assert call(api, "POST", "other", token, json=listing).status_code == 200
    assert rpc("tools/call", name="search").status_code == 403
    assert rpc("tools/list").status_code == 200
    assert rpc("tools/call", name="search", arguments={"q": "x"}).status_code == 200
    r = rpc("tools/call", name="delete_issue")
    assert (
        r.status_code == 403
        and "the MCP tool delete_issue is not marked read-only by its server" in r.json()["error"]["detail"]
    )
    batch = [
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "delete_issue"}},
    ]
    assert call(api, "POST", path, token, json=batch).status_code == 403
    assert vendor.seen == [
        "server/discover",
        "initialize",
        "notifications/initialized",
        "tools/list",
        "tools/list",
        "tools/call",
    ]
    # A Read and write caller is not filtered.
    give(api, key(api, "close-crm", FULL + "-w", env="CLOSE_W"), "bot:finance", "read_write")
    _, finance = run(api, "finance")
    w = call(
        api,
        "POST",
        path,
        handed(api, finance, "CLOSE_W")["value"],
        json={"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "delete_issue"}},
    )
    assert w.status_code == 200


def test_header_query_and_twilio_style_schemes_rewrite_only_the_token(api):
    from backend import tool_proxy

    req = type("R", (), {})()
    req.headers = httpx.Headers({"x-api-key": "Token tpx1.abc.def", "cookie": "tico_session=s", "x-forwarded-for": "1"})
    out = dict(tool_proxy.outgoing_headers(req, {"auth_scheme": "header:X-Api-Key"}, {"username": ""}, "k-1", "header"))
    assert out["X-Api-Key"] == "Token k-1" and "cookie" not in out and "x-forwarded-for" not in out
    twilio = dict(
        tool_proxy.outgoing_headers(req, {"auth_scheme": "basic_password"}, {"username": "AC123"}, "k-2", "auth")
    )
    assert twilio["Authorization"] == "Basic " + base64.b64encode(b"AC123:k-2").decode()
    assert (
        tool_proxy.outgoing_query("a=1&api_key=tpx1.abc.def", {"auth_scheme": "query:api_key"}, "k 3")
        == "a=1&api_key=k%203"
    )
    assert tool_proxy.logged_path("v1/x", "api_key=tpx1.abc.def&b=2") == "/v1/x?api_key=&b="
    scrub = tool_proxy.Scrubber(["secret-key"])
    assert scrub.feed(b"a secr") + scrub.feed(b"et-key b") + scrub.end() == b"a [key] b"


@pytest.mark.parametrize(
    ("service", "base", "scheme", "env", "methods", "paths", "sibling"),
    [
        (
            "twilio",
            "https://api.twilio.com",
            "basic_password",
            "TWILIO_AUTH_TOKEN",
            ("POST", "PUT", "PATCH", "DELETE", "OPTIONS"),  # HEAD only reads, as GET
            (
                "2010-04-01/Accounts/{account}/%4dessages.json",
                "2010-04-01/Accounts/{account}/Messages/SM123",
                "2010-04-01/Accounts/{account}/SMS/Messages",
                "2010-04-01//aCCOUNTS/{account}//sMs//mEsSaGeS.JsOn///",
                "2010-04-01/Accounts/{account}/SMS/Messages.xml/SM123",
            ),
            "2010-04-01/Accounts/{account}/MessagesOther",
        ),
        (
            "close-crm",
            "https://api.close.com",
            "basic_user",
            "CLOSE_API_KEY",
            ("POST", "PUT", "PATCH"),
            ("api/v1/activity/sms/", "api/v1/activity/sms/acti_draft/", "api//v1/Activity//sMs.JsOn//acti_draft//"),
            "api/v1/activity/sms_other",
        ),
    ],
)
def test_sms_record_integrations_require_the_outbound_queue(api, service, base, scheme, env, methods, paths, sibling):
    setup(api)
    tool(api, tid=service, name=service, service=service, base=base, scheme=scheme)
    give(api, key(api, service, FULL, env=env), "bot:ops")
    _, attempt = run(api)
    token = handed(api, attempt, env)["value"]
    vendor = Vendor()
    api.app.state.tool_proxy_transport = httpx.MockTransport(vendor)
    account = "AC" + "1" * 32
    assert call(api, "POST", paths[0].format(account=account), token, tid=service).status_code == 200
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE tools SET record_owner='outside' WHERE id=?", (service,))
    for template in paths:
        path = template.format(account=account)
        for method in methods:
            denied = call(api, method, path, token, tid=service)
            assert denied.status_code == 403, (method, path)
            if method != "HEAD":
                assert denied.json()["error"]["code"] == "outbound_required", (method, path)
        assert call(api, "GET", path, token, tid=service).status_code == 200
    # Reserved for the queue: any other write on this connection is refused too, not just the send paths.
    assert call(api, "POST", sibling.format(account=account), token, tid=service).status_code == 403
    assert [req.method for req in vendor.seen] == ["POST", *(["GET"] * len(paths))]


def test_a_name_that_resolves_to_a_private_address_is_refused_and_nothing_is_sent(api):
    setup(api)
    tool(api)
    give(api, key(api, "close-crm", FULL), "bot:ops")
    vendor = Vendor()
    api.app.state.tool_proxy_transport = httpx.MockTransport(vendor)
    _, attempt = run(api)
    token = handed(api, attempt)["value"]
    for answer in ("127.0.0.1", "169.254.169.254", "10.0.0.5", "::1"):
        ANSWERS["api.close.example"] = answer
        r = call(api, "GET", "api/v1/me/", token)
        assert r.status_code == 403 and r.json()["error"]["code"] == "tool_address", answer
        assert "Change it in Library > Apps > Close CRM" in r.json()["error"]["detail"]
    assert vendor.seen == []
    with api.app.state.store.read() as c:
        assert [r["result"] for r in c.execute("SELECT result FROM tool_calls")] == ["refused"] * 4
    # A local name is refused by its spelling, before any lookup.
    from backend import tool_proxy

    assert "Change it in Library > Apps > Meta" in tool_proxy.address_problem("https://metadata.internal/", "Meta")


class Refusing:
    """A vendor that answers every call 401 with `reply`, and `challenge` as its WWW-Authenticate when it has one."""

    def __init__(self, reply=b"", challenge=""):
        self.reply, self.challenge, self.seen = reply, challenge, []

    def __call__(self, request):
        self.seen.append(request)
        headers = {"www-authenticate": self.challenge} if self.challenge else {}
        return httpx.Response(401, headers=headers, content=self.reply)


class Pieces(httpx.AsyncByteStream):
    """A vendor answer that arrives in pieces, as a stream does."""

    def __init__(self, parts):
        self.parts = parts

    async def __aiter__(self):
        for part in self.parts:
            yield part


# A restricted key's answer to a call its scope does not cover (ElevenLabs words it so); synthetic.
OUT_OF_SCOPE = b'{"detail":{"status":"missing_permissions"}}'


def health(api, tid="close-crm"):
    with api.app.state.store.read() as c:
        return api_tools.call_health(c, tid)


@pytest.mark.parametrize("check_status", [200, 401, 503])
def test_three_plain_401s_retest_once_and_only_a_confirmed_rejection_wins(api, monkeypatch, check_status):
    setup(api)
    tool(api)
    credential_id = key(api, "close-crm", FULL)
    give(api, credential_id, "bot:ops")
    _, attempt = run(api)
    token = handed(api, attempt)["value"]
    checks = []

    def check(request):
        assert request.method == "GET" and request.url.path == "/api/v1/me/"
        assert request.headers["authorization"] == "Basic " + base64.b64encode(f"{FULL}:".encode()).decode()
        assert request.extensions["timeout"]["read"] == 30.0
        assert health(api) == "working"  # the 401 burst alone has not rejected the key
        checks.append(request.url.path)
        return httpx.Response(check_status)

    monkeypatch.setattr(api_tools, "TRANSPORT", httpx.MockTransport(check))
    api.app.state.tool_proxy_transport = httpx.MockTransport(Vendor())
    assert call(api, "GET", "api/v1/lead/", token, how="basic").status_code == 200
    api.app.state.tool_proxy_transport = httpx.MockTransport(Refusing(OUT_OF_SCOPE))
    for _ in range(3):
        assert call(api, "GET", "api/v1/lead/", token, how="basic").status_code == 401
    assert checks == [] and health(api) == "working"
    with api.app.state.store.read() as c:
        assert [row[0] for row in c.execute("SELECT detail FROM tool_calls WHERE status_code=401")] == [
            api_tools.MISSING_SCOPE
        ] * 3
    assert "missing_permissions" not in dump(api, "tool_calls")

    api.app.state.tool_proxy_transport = httpx.MockTransport(Refusing(b'{"detail":"Invalid API key"}'))
    for _ in range(2):
        assert call(api, "GET", "api/v1/lead/", token, how="basic").status_code == 401
    assert checks == [] and health(api) == "working"
    for _ in range(2):
        assert call(api, "GET", "api/v1/lead/", token, how="basic").status_code == 401
    assert checks == ["/api/v1/me/"]
    assert health(api) == ("rejected" if check_status == 401 else "working")


def test_three_plain_401s_open_reconnect_for_a_tool_without_a_check_path(api, monkeypatch):
    setup(api)
    put(api, "page-owners/tools", {"bot": "ops"})
    tid = "acme-api"
    tool(api, tid, "Acme API", "bearer", base="https://api.acme.example", service="", check_path="")
    give(api, key(api, tid, FULL, env="ACME_API_KEY"), "bot:ops")
    _, attempt = run(api)
    token = handed(api, attempt, "ACME_API_KEY")["value"]
    vendor = Vendor()
    api.app.state.tool_proxy_transport = httpx.MockTransport(vendor)

    def unexpected_check(request):
        pytest.fail("A tool with no health path cannot send a health check")

    monkeypatch.setattr(api_tools, "TRANSPORT", httpx.MockTransport(unexpected_check))
    assert call(api, "GET", "items", token, tid=tid).status_code == 200
    vendor.status = 401
    for _ in range(2):
        assert call(api, "GET", "items", token, tid=tid).status_code == 401
    with api.app.state.store.read() as c:
        assert not reconnect_tasks.open_task(c, tid)
    assert get(api, f"api-tools/{tid}")["status"]["text"] == "Working"

    assert call(api, "GET", "items", token, tid=tid).status_code == 401
    assert get(api, f"api-tools/{tid}")["status"]["text"] == "Key rejected"
    with api.app.state.store.read() as c:
        assert reconnect_tasks.open_task(c, tid)
        assert not api_tools.latest_checks(c, tid)

    vendor.status = 200
    assert call(api, "GET", "items", token, tid=tid).status_code == 200
    assert get(api, f"api-tools/{tid}")["status"]["text"] == "Working"
    with api.app.state.store.read() as c:
        assert not reconnect_tasks.open_task(c, tid)


def test_a_streamed_401_reaches_the_caller_unchanged_with_the_phrase_split_across_pieces(api):
    setup(api)
    tool(api)
    give(api, key(api, "close-crm", FULL), "bot:ops")
    _, attempt = run(api)
    token = handed(api, attempt)["value"]
    # The phrase is cut in two, and the body runs well past what the scope check reads.
    parts = [OUT_OF_SCOPE[:25], OUT_OF_SCOPE[25:], b"." * 1000, b"0123456789" * 500]
    api.app.state.tool_proxy_transport = httpx.MockTransport(lambda request: httpx.Response(401, stream=Pieces(parts)))
    r = call(api, "GET", "api/v1/lead/", token, how="basic")
    assert r.status_code == 401 and r.content == b"".join(parts)
    with api.app.state.store.read() as c:
        assert [row[0] for row in c.execute("SELECT detail FROM tool_calls")] == [api_tools.MISSING_SCOPE]


class Judge:
    """The org rule check's model (backend/org_rule_check.py): a rule is broken when what it reads says NEEDLE."""

    NEEDLE = "post to close crm"  # a write to Close CRM: what the check reads is names only

    def __init__(self):
        self.read = []

    def __call__(self, state, questions, label=None):
        self.read.append(state["output"])
        broken = self.NEEDLE in state["output"].lower()
        answers = {qid: {"type": "noul", "noul": 0.95 if broken else 0.05} for qid in questions}
        return {"model": "jev-1.14", "usage": {"input_tokens": 10, "output_tokens": 0}, "ms": 1, "answers": answers}


def gate_events(api):
    with api.app.state.store.read() as c:
        rows = c.execute("SELECT actor, action, target, detail FROM events WHERE action LIKE 'rules.%' ORDER BY rowid")
        return [(r["actor"], r["action"], r["target"], json.loads(r["detail"])) for r in rows]


def calls_made(api):
    with api.app.state.store.read() as c:
        rows = c.execute("SELECT status_code, result, detail FROM tool_calls ORDER BY rowid")
        return [(r[0], r[1], r[2]) for r in rows]


def ruled_tool(api, if_broken="block", scheme="query:api_key", base="https://api.close.example"):
    """Close CRM proxied for ops with a rule on its writes, the vendor a local fake: (judge, vendor, token, rule)."""
    from backend.tests.helpers.org_rules import org, rule

    setup(api)
    org(api)
    judge = api.app.state.judge = Judge()
    tool(api, scheme=scheme, base=base)
    give(api, key(api, "close-crm", FULL), "bot:ops")
    made = rule(
        api, {"kind": "internal", "text": "Never write to Close CRM.", "who": {"bots": ["ops"]}, "if_broken": if_broken}
    )
    vendor = Vendor()
    api.app.state.tool_proxy_transport = httpx.MockTransport(vendor)
    _, attempt = run(api)
    return judge, vendor, handed(api, attempt)["value"], made


def test_a_write_that_breaks_a_block_rule_is_refused_before_the_key_goes_in_and_nothing_is_sent(api):
    """Rules › Links, Enforced (backend/rule_links.py): a bot's write meets the org rules before the proxy puts the key
    in. A Block rule broken refuses it with the rule's words: the vendor gets nothing, and the call's row and one
    `rules.refused` event (no `would`: it was carried out) record it. What the check reads is names only, so no
    credential reaches it."""
    judge, vendor, token, made = ruled_tool(api)
    basic = base64.b64encode((token + ":").encode()).decode()
    note = {"note": "Our favorite color is gold", "copy": token, "basic": basic}
    r = api.post(
        f"/api/v2/tool-proxy/close-crm/api/v1/lead/?api_key={token}&mode=x",
        headers={
            "Authorization": "Basic " + basic,
            "Cookie": "session=" + token,
            "X-Vendor-Auth": token,
            "Idempotency-Key": "lead-1",
        },
        json=note,
    )
    assert r.status_code == 403 and r.json()["error"]["code"] == "rule_blocked"
    assert "'Never write to Close CRM.'" in r.json()["error"]["detail"]
    assert vendor.seen == []  # refused before forwarding: not one byte went out
    [read] = judge.read
    assert read == "POST to Close CRM\nFields: basic, copy, note"  # names only: no value, path, query or header
    [(actor, action, target, detail)] = gate_events(api)
    assert (actor, action, target) == ("bot:ops", "rules.refused", "link:tool:close-crm")
    assert (detail["rules"], detail["broken"], "would" in detail) == ([made["id"]], [made["id"]], False)
    [(status, result, why)] = calls_made(api)
    assert (status, result) == (403, "refused") and "Never write to Close CRM." in why
    assert token not in dump(api, "events", "tool_calls") and FULL not in dump(api, "events", "tool_calls")
    # Its key goes in the query only after the gate, so its MCP address is exact without it: a listing there is a read,
    # never judged, with the token in the key's parameter or not, and the key goes in as it is forwarded.
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE tools SET mcp_url='https://api.close.example/mcp' WHERE id='close-crm'")
    listing = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    assert call(api, "POST", "mcp", token, json=listing).status_code == 200
    assert call(api, "POST", f"mcp?api_key={token}", token, json=listing).status_code == 200
    assert [str(r.url).split("?", 1)[1] for r in vendor.seen] == ["api_key=" + FULL] * 2
    assert len(judge.read) == 1 and len(gate_events(api)) == 1
    # Anywhere else on the tool it is a write, refused.
    assert call(api, "POST", "mcp/other", token, json=listing).status_code == 403 and len(vendor.seen) == 2
    # A destination refused at its check is never judged: the address is checked and pinned first.
    asked = len(judge.read)
    ANSWERS["api.close.example"] = "10.0.0.5"
    r = call(api, "POST", "api/v1/lead/", token, json=note)
    assert r.json()["error"]["code"] == "tool_address" and len(judge.read) == asked and len(gate_events(api)) == 2


def test_a_retry_under_the_same_idempotency_key_never_gets_past_a_block(api):
    """A retry is checked again, never let through on its first try's outcome: the same names are the cached verdict (no
    second judge call, no second event), and a new body under the same key is judged on its own."""
    judge, vendor, token, _ = ruled_tool(api, scheme="bearer")
    sent = {"Authorization": "Bearer " + token, "Idempotency-Key": "lead-1"}

    def write(body):
        return api.post("/api/v2/tool-proxy/close-crm/api/v1/lead/", headers=sent, json=body)

    for _ in range(2):
        r = write({"name": "Acme"})
        assert r.status_code == 403 and r.json()["error"]["code"] == "rule_blocked"
    assert len(judge.read) == 1 and [e[1] for e in gate_events(api)] == ["rules.refused"]
    assert write({"title": "Acme", "owner": "ana"}).status_code == 403  # the same key, a body the judge has not seen
    assert judge.read[-1] == "POST to Close CRM\nFields: owner, title"
    # Without a key (a stock MCP client, curl) a write is refused all the same.
    plain = api.post("/api/v2/tool-proxy/close-crm/api/v1/lead/", headers={"Authorization": "Bearer " + token})
    assert plain.status_code == 403
    assert vendor.seen == [] and [row[:2] for row in calls_made(api)] == [(403, "refused")] * 4
    # A passing write under a key that was refused once goes, and logs its own outcome.
    judge.NEEDLE = "nothing here"
    assert api.post("/api/v2/tool-proxy/close-crm/api/v1/x/", headers=sent, json={"z": 1}).status_code == 200
    assert len(vendor.seen) == 1 and gate_events(api)[-1][1] == "rules.passed"


def test_a_write_that_breaks_an_escalate_rule_is_refused_too_never_forwarded(api):
    """A proxied call has no hold to wait in for review: an Escalate rule broken refuses it as a Block does, and says so."""
    judge, vendor, token, made = ruled_tool(api, if_broken="escalate", scheme="bearer")
    r = call(api, "POST", "api/v1/lead/", token, json={"name": "Acme"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "rule_blocked"
    assert "cannot wait" in r.json()["error"]["detail"] and vendor.seen == [] and len(judge.read) == 1
    [(_, action, _, detail)] = gate_events(api)
    assert (action, detail["broken"], "would" in detail) == ("rules.held", [made["id"]], False)
    assert calls_made(api)[0][:2] == (403, "refused")


def test_reads_are_never_judged_and_a_write_that_passes_goes_with_its_key(api):
    """With a Block rule in force, a GET and an MCP call that only reads (at exactly the tool's MCP address) spend no
    judge call and go; a write the rule does not catch goes with the key put in; an MCP write the rule catches does not."""
    judge, _, token, _ = ruled_tool(api, scheme="bearer", base="https://mcp.close.example")
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE tools SET mcp_url='https://mcp.close.example/mcp' WHERE id='close-crm'")
    mcp = McpVendor()
    api.app.state.tool_proxy_transport = httpx.MockTransport(mcp)
    assert call(api, "GET", "api/v1/lead/", token).status_code == 200
    assert call(api, "POST", "mcp", token, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).status_code == 200
    search = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "search"}}
    assert call(api, "POST", "mcp", token, json=search).status_code == 200
    assert judge.read == [] and gate_events(api) == []
    delete = {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "delete_issue"}}
    r = call(api, "POST", "mcp", token, json=delete)
    assert r.status_code == 403 and r.json()["error"]["code"] == "rule_blocked"
    assert judge.read == ["POST to Close CRM\nMCP tools/call delete_issue"] and len(mcp.seen) == 3
    judge.NEEDLE = "nothing here"
    vendor = Vendor()
    api.app.state.tool_proxy_transport = httpx.MockTransport(vendor)
    assert call(api, "POST", "api/v1/lead/", token, json={"name": "Acme"}).status_code == 200
    assert vendor.seen[-1].headers["authorization"] == "Bearer " + FULL
    assert [e[1] for e in gate_events(api)] == ["rules.refused", "rules.passed"]


def test_every_write_in_a_long_mcp_batch_reaches_the_check(api):
    """A batch longer than the check's CALLS_READ lines never pushes a write out of what is judged: each kind of write
    in it is read, however many there are, and a rule one of them breaks refuses the whole batch."""
    judge, _, token, _ = ruled_tool(api, scheme="bearer", base="https://mcp.close.example")
    judge.NEEDLE = "delete_issue"
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE tools SET mcp_url='https://mcp.close.example/mcp' WHERE id='close-crm'")
    mcp = McpVendor()
    api.app.state.tool_proxy_transport = httpx.MockTransport(mcp)
    assert call(api, "POST", "mcp", token, json={"jsonrpc": "2.0", "id": 0, "method": "tools/list"}).status_code == 200
    writes = [{"jsonrpc": "2.0", "id": n, "method": "tools/call", "params": {"name": f"create_{n}"}} for n in range(55)]
    reads = [{"jsonrpc": "2.0", "id": 100 + n, "method": "tools/call", "params": {"name": "search"}} for n in range(10)]
    last = {"jsonrpc": "2.0", "id": 99, "method": "tools/call", "params": {"name": "delete_issue"}}
    r = call(api, "POST", "mcp", token, json=[*reads, *writes, last])
    assert r.status_code == 403 and r.json()["error"]["code"] == "rule_blocked" and mcp.seen == ["tools/list"]
    [read] = judge.read
    assert "MCP tools/call delete_issue" in read and "MCP tools/call create_54" in read


def test_a_blocked_write_never_fetches_an_mcp_sign_ins_access_token(api, monkeypatch):
    """An MCP sign-in's access token (which may make its server refresh it) is fetched only after the gate: a refused
    write asks the sign-in server nothing; one that goes is sent with the token."""
    from backend import mcp_connect

    judge, vendor, token, _ = ruled_tool(api, scheme="bearer")
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE credentials SET kind='oauth' WHERE tool_id='close-crm'")
    fetched = []
    monkeypatch.setattr(
        mcp_connect, "access_token", lambda store, vault, cid, force=False: fetched.append(cid) or OAUTH
    )
    r = call(api, "POST", "api/v1/lead/", token, json={"name": "Acme"})
    assert r.status_code == 403 and fetched == [] and vendor.seen == []
    judge.NEEDLE = "nothing here"
    assert call(api, "POST", "api/v1/x/", token, json={"title": "Acme"}).status_code == 200  # new names: judged anew
    assert len(fetched) == 1 and vendor.seen[-1].headers["authorization"] == "Bearer " + OAUTH


def test_a_refusal_holds_when_its_verdict_cannot_be_cached(api):
    """The verdict cache only saves a later call: when writing it fails, the judge's refusal still stops the write."""
    judge, vendor, token, _ = ruled_tool(api, scheme="bearer")
    with api.app.state.store.transaction() as c:
        c.execute(
            "CREATE TRIGGER no_cache BEFORE INSERT ON org_rule_verdicts BEGIN SELECT RAISE(ABORT, 'disk full'); END"
        )
    r = call(api, "POST", "api/v1/lead/", token, json={"name": "Acme"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "rule_blocked" and vendor.seen == []
    assert len(judge.read) == 1 and [e[1] for e in gate_events(api)] == ["rules.refused"]


def test_a_key_or_token_in_the_address_is_never_kept_on_the_calls_row(api):
    judge, vendor, token, _ = ruled_tool(api, scheme="bearer")
    assert call(api, "GET", f"api/{FULL}/{token}/x?{FULL}=1&{token}=2", token).status_code == 200
    assert vendor.seen and FULL not in dump(api, "tool_calls") and token not in dump(api, "tool_calls")
    with api.app.state.store.read() as c:
        assert c.execute("SELECT path FROM tool_calls").fetchone()[0] == "/api/[key]/[token]/x?[key]=&[token]="


@pytest.mark.parametrize("how", ["no_judge", "judge_down"])
def test_a_write_the_judge_cannot_check_goes_unchecked(api, how):
    """No judge, or the judge out: the write is not judged, so it goes, counted `rules.unchecked` with the reason."""
    judge, vendor, token, _ = ruled_tool(api, scheme="bearer")
    if how == "no_judge":
        api.app.state.judge = None
    else:

        def down(state, questions, label=None):
            judge.read.append(state["output"])
            raise RuntimeError("provider down")

        api.app.state.judge = down
    assert call(api, "POST", "api/v1/lead/", token, json={"name": "Acme"}).status_code == 200
    assert len(vendor.seen) == 1 and vendor.seen[0].headers["authorization"] == "Bearer " + FULL
    [(_, action, _, detail)] = gate_events(api)
    assert action == "rules.unchecked" and detail["unchecked"] and "would" not in detail


def test_only_an_mcp_read_sent_to_exactly_the_tools_mcp_address_is_not_a_write(api):
    setup(api)
    api.app.state.judge = Judge()
    tool(api, scheme="bearer", base="https://mcp.close.example")
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE tools SET mcp_url='https://mcp.close.example/mcp' WHERE id='close-crm'")
    give(api, key(api, "close-crm", FULL), "bot:ops")
    api.app.state.tool_proxy_transport = httpx.MockTransport(McpVendor())
    _, attempt = run(api)
    token = handed(api, attempt)["value"]
    listing = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    search = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "search"}}

    def send(path, body):
        sent = {"Authorization": "Bearer " + token, "Idempotency-Key": uuid.uuid4().hex}
        assert api.post("/api/v2/tool-proxy/close-crm/" + path, headers=sent, json=body).status_code == 200
        with api.app.state.store.read() as c:
            return c.execute("SELECT count(*) FROM events WHERE action LIKE 'rules.%'").fetchone()[0]

    for path in ("mcp", "mcp/", "mcp?session=1"):  # only the first is exactly the MCP address
        send(path, listing)
    assert send("mcp", search) == 2  # `search` is read-only by the listing the MCP address gave
    # The same id made again: the hints of the tool it replaced are not its own.
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE tools SET created_at='2099-01-01T00:00:00Z' WHERE id='close-crm'")
    assert send("mcp", search) == 3
    # An administrator's Only reads mark is a read for the gate as a hint is: at exactly the MCP address, nowhere else.
    count = {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "count_leads"}}
    assert send("mcp", count) == 4
    with api.app.state.store.transaction() as c:
        c.execute("""UPDATE tools SET mcp_only_reads='[{"name":"count_leads"}]' WHERE id='close-crm'""")
    assert send("mcp", count) == 5  # a mark counts only while the last check lists its name
    with api.app.state.store.transaction() as c:
        c.execute("""UPDATE tools SET mcp_tools='{"names":["search","count_leads"]}' WHERE id='close-crm'""")
    assert send("mcp", count) == 5
    assert send("mcp/", count) == 6
    # A check dropped it since (suspended): no longer a read, even listed again, until it is marked afresh.
    with api.app.state.store.transaction() as c:
        c.execute(
            """UPDATE tools SET mcp_only_reads='[{"name":"count_leads","suspended_at":"2026-11-27T00:00:00Z"}]'"""
            " WHERE id='close-crm'"
        )
    assert send("mcp", count) == 7


def test_write_keys_of_ads_payments_and_crm_tools_reach_runs_only_through_the_proxy_and_meet_the_gate(api):
    """#4892: every Read and write grant on an ads, payments or CRM tool, old or new and an upgrade from Read alike,
    hands the run a proxy token even where the tool's keys go to computers: never the key, nor its reveal, and each
    write meets the Rules gate, shown on Rules › Links. A tool is one of these by its API's host too. Google Ads, signed
    on the computer, keeps its key and is Not covered; the report lists every such grant, changing nothing."""
    from dataclasses import replace

    from backend import proxy_keys
    from backend.auth import Identity
    from backend.store import Problem
    from backend.tests.helpers.api import headers
    from backend.tests.helpers.api_tools import level
    from backend.tests.helpers.org_rules import org, rule

    setup(api)
    org(api)
    judge = api.app.state.judge = Judge()
    tool(api, delivery="computer", base="https://api.close.com")  # Close CRM at its own API, keys on computers
    full = key(api, "close-crm", FULL)
    rule(
        api,
        {"kind": "internal", "text": "Never write to Close CRM.", "who": {"bots": ["finance"]}, "if_broken": "warn"},
    )
    give(api, full, "bot:finance")
    give(api, full, "bot:ops", "read")

    def outcomes():
        with api.app.state.store.read() as c:
            return [r[0] for r in c.execute("SELECT target FROM events WHERE action LIKE 'rules.%' ORDER BY rowid")]

    vendor = Vendor()
    api.app.state.tool_proxy_transport = httpx.MockTransport(vendor)
    _, finance = run(api, "finance")
    item = handed(api, finance)
    assert item["value"].startswith("tpx1.") and FULL not in json.dumps(item)
    reveal = api.post(f"/api/v2/credentials/{full}/reveal", json={}, headers=headers(finance["token"]))
    assert reveal.status_code == 403 and reveal.json()["error"]["code"] == "proxied_key" and FULL not in reveal.text
    # Nor does an agent with a person's rights, even confirmed: only the person signed in themselves sees it.
    assistant = replace(Identity("human:ana", "owner"), via="assistant", confirmed=True)
    with api.app.state.store.transaction() as c, pytest.raises(Problem) as refused:
        api.app.state.vault.reveal(c, assistant, full)
    assert refused.value.code == "proxied_key"
    assert post(api, f"credentials/{full}/reveal", {})["value"] == FULL  # Ana herself
    assert call(api, "POST", "api/v1/lead/", item["value"], how="basic", json={"name": "Acme"}).status_code == 200
    assert vendor.seen[-1].headers["authorization"] == "Basic " + base64.b64encode(f"{FULL}:".encode()).decode()
    assert outcomes() == ["link:tool:close-crm"] and len(judge.read) == 1  # judged; a Warn rule lets it go
    assert call(api, "POST", "api/v1/data/search/", item["value"], how="basic", json={"q": "x"}).status_code == 200
    assert outcomes() == ["link:tool:close-crm"]  # Close's search is a read
    # Read, then Read and write: still a proxy token, now one its writes go through on.
    _, ops = run(api)
    assert handed(api, ops)["value"].startswith("tpx1.")
    level(api, "close-crm", "bot:ops", "read_write")
    upgraded = handed(api, ops)["value"]
    assert upgraded.startswith("tpx1.") and call(api, "POST", "api/v1/lead/", upgraded, how="basic").status_code == 200
    # Rules › Links shows its outcomes, not Not covered.
    links = {r["id"]: r for r in get(api, "rule-links")["links"]}
    assert links["tool:close-crm"]["mode"] == "enforced" and sum(links["tool:close-crm"]["counts"].values()) == 2
    # A "Billing" tool at Stripe's API host is Stripe's; Google Ads keeps its key (Not covered), never refused.
    tool(api, "billing", "Billing", "bearer", delivery="computer", base="https://api.stripe.com", service="")
    tool(
        api, "ads", "Ads", "bearer", delivery="computer", base="https://googleads.googleapis.com", service="google-ads"
    )
    give(api, key(api, "billing", "sk_synthetic_billing_0001", env="BILLING_KEY"), "bot:finance")
    give(api, key(api, "ads", "ads-synthetic-0002", env="GOOGLE_ADS_KEY"), "bot:finance")
    assert handed(api, finance, "BILLING_KEY")["value"].startswith("tpx1.")
    assert handed(api, finance, "GOOGLE_ADS_KEY")["value"] == "ads-synthetic-0002"
    links = {r["id"]: r for r in get(api, "rule-links")["links"]}
    assert links["tool:billing"]["mode"] == "enforced" and links["tool:ads"]["mode"] == "not_covered"
    with api.app.state.store.read() as c:
        listed = proxy_keys.report(c)
    assert sorted((d["tool"], d["subject"]) for d in listed["proxied"]) == [
        ("billing", "bot:finance"),
        ("close-crm", "bot:finance"),
        ("close-crm", "bot:ops"),
    ]
    assert [(d["tool"], d["category"]) for d in listed["direct"]] == [("ads", "ads")]
    assert FULL not in json.dumps(listed) and [c["release"] for c in listed["computers"]] == ["", ""]


def test_hubspots_documented_reads_are_no_writes_and_a_neighbouring_write_still_meets_the_gate(api):
    from backend.tests.helpers.org_rules import org

    setup(api)
    org(api)
    api.app.state.judge = Judge()
    tool(api, "hubspot", "HubSpot", "bearer", base="https://api.hubapi.com", service="hubspot")
    tool(api, "elsewhere", "HubSpot copy", "bearer", base="https://api.hubapi.example", service="hubspot")
    give(api, key(api, "hubspot", "hubspot-synthetic-0003", env="HUBSPOT_KEY"), "bot:ops")
    give(api, key(api, "elsewhere", "hubspot-synthetic-0009", env="HUBSPOT_COPY_KEY"), "bot:ops")
    api.app.state.tool_proxy_transport = httpx.MockTransport(Vendor())
    _, ops = run(api)
    token = handed(api, ops, "HUBSPOT_KEY")["value"]

    def gated():
        with api.app.state.store.read() as c:
            return c.execute("SELECT count(*) FROM events WHERE action LIKE 'rules.%'").fetchone()[0]

    reads = (
        "crm/v3/objects/contacts/search",
        "crm/objects/2026-03/deals/search",
        "crm/v3/lists/search",
        "crm/lists/2026-03/search",
    )
    for path in reads:
        assert call(api, "POST", path, token, tid="hubspot", json={}).status_code == 200
    assert gated() == 0
    assert call(api, "POST", "crm/v3/objects/contacts/batch/create", token, tid="hubspot", json={}).status_code == 200
    assert call(api, "POST", "crm/lists/2026-03", token, tid="hubspot", json={}).status_code == 200  # makes a list
    assert gated() == 2
    # The same search anywhere but HubSpot's own API host is a write.
    copy = handed(api, ops, "HUBSPOT_COPY_KEY")["value"]
    assert call(api, "POST", "crm/v3/objects/contacts/search", copy, tid="elsewhere", json={}).status_code == 200
    assert gated() == 3


def test_the_write_key_policy_comes_first_by_service_or_known_host_and_its_exceptions_beat_the_stored_delivery(api):
    """One decision (credentials.held_at_read): a tool is an ads, payments or CRM tool by its service or its API's
    known host, never its name; that policy comes before the id heuristic and before the tool's own delivery, so a
    Meta tool named Campaigns gets a proxy token, a HubSpot token under an id-like variable is never handed as a
    setting, and Google Ads keeps its key even marked proxied: Not covered, and listed as direct."""
    from backend import proxy_keys

    setup(api)
    tool(api, "campaigns", "Campaigns", "bearer", delivery="computer", base="https://graph.facebook.com", service="")
    tool(api, "hubspot", "HubSpot", "bearer", delivery="computer", base="https://api.hubapi.com", service="hubspot")
    tool(api, "ads", "Ads", "bearer", delivery="proxy", base="https://googleads.googleapis.com", service="google-ads")
    give(api, key(api, "campaigns", "meta-synthetic-token-0004", env="CAMPAIGNS_TOKEN"), "bot:ops")
    hubspot = "1a2b3c4d-1a2b-3c4d-5e6f-1a2b3c4d5e6f"  # a private app token's id-like shape (made up)
    give(api, key(api, "hubspot", hubspot, env="HUBSPOT_ACCOUNT_ID"), "bot:ops")  # an id-like name on a write key
    give(api, key(api, "ads", "ads-synthetic-0005", env="GOOGLE_ADS_KEY"), "bot:ops")
    _, ops = run(api)
    assert handed(api, ops, "CAMPAIGNS_TOKEN")["value"].startswith("tpx1.")
    assert handed(api, ops, "HUBSPOT_ACCOUNT_ID")["value"].startswith("tpx1.")
    assert handed(api, ops, "GOOGLE_ADS_KEY")["value"] == "ads-synthetic-0005"
    links = {r["id"]: r for r in get(api, "rule-links")["links"]}
    assert links["tool:campaigns"]["mode"] == "enforced" and links["tool:ads"]["mode"] == "not_covered"
    with api.app.state.store.read() as c:
        listed = proxy_keys.report(c)
    assert [d["tool"] for d in listed["direct"]] == ["ads"]
    assert sorted(d["tool"] for d in listed["proxied"]) == ["campaigns", "hubspot"]
    assert hubspot not in json.dumps(listed)


def test_the_write_key_policy_holds_for_default_reads_edits_and_one_time_moves_and_reads_exact_hosts(api):
    """Round three of #4892: a Google Ads tool with only a write key reads by default with nothing (its Read needs a
    real Read key, which then goes as it is and is listed); an agent may not take a protected tool's write keys out of
    the proxy, only a person signed in themselves; the one-time move of id-shaped keys never turns a protected write
    key into a setting; and a tool is classified only by a vendor's id, an explicit alias or its exact API host."""
    from backend import proxy_keys, tool_settings
    from backend import tool_services as TS
    from backend.tests.helpers.api import headers

    setup(api)
    tool(
        api, "ads", "Ads", "bearer", delivery="computer", base="https://googleads.googleapis.com", service="google-ads"
    )
    ads_write = key(api, "ads", "ads-synthetic-write-0006", env="GOOGLE_ADS_KEY")
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE tools SET everyone_reads=1 WHERE id='ads'")
    _, ops = run(api)
    items = get(api, "credential-runtime", ops["token"])["credentials"]
    assert "ads-synthetic-write-0006" not in json.dumps(items)  # Read never hands out a write key
    ads_read = key(api, "ads", "ads-synthetic-read-0007", level="read", env="GOOGLE_ADS_KEY")
    assert handed(api, ops, "GOOGLE_ADS_KEY")["value"] == "ads-synthetic-read-0007"
    give(api, ads_read, "bot:ops", "read")
    with api.app.state.store.read() as c:
        listed = proxy_keys.report(c)
    assert [(d["tool"], d["level"]) for d in listed["direct"]] == [("ads", "read")]
    assert ads_write not in json.dumps(listed)
    # A Stripe tool: an agent (the Assistant with Ana's rights) may not move its write keys out of the proxy.
    tool(api, "billing", "Billing", "bearer", delivery="computer", base="https://api.stripe.com", service="stripe")
    hubspot_id = "1a2b3c4d-1a2b-3c4d-5e6f-1a2b3c4d5e6f"  # an id-shaped value under an id-like name (made up)
    tool(api, "hubspot", "HubSpot", "bearer", delivery="proxy", base="https://api.hubapi.com", service="hubspot")
    protected = key(api, "hubspot", hubspot_id, env="HUBSPOT_ACCOUNT_ID")
    from dataclasses import replace

    from backend.auth import Identity
    from backend.store import Problem

    agent = replace(Identity("human:ana", "owner"), via="assistant", confirmed=True)
    with api.app.state.store.transaction() as c, pytest.raises(Problem) as refused:
        api_tools.update_tool(
            c, agent, "billing", api_tools.ToolUpdate(base_url=""), api.app.state.vault.admins, api.app.state.auth
        )
    assert refused.value.status == 403
    moved = api.patch("/api/v2/api-tools/billing", json={"base_url": ""}, headers=headers("ana-test"))
    assert moved.status_code == 200, moved.text  # Ana herself
    # The one-time move leaves the protected write key a key, never a setting.
    with api.app.state.store.transaction() as c:
        c.execute("DELETE FROM registry_metadata WHERE key IN (?,?)", (tool_settings.MOVED, tool_settings.IDS_REPAIRED))
    tool_settings.move_once(api.app.state.store, api.app.state.vault)
    tool_settings.repair_ids_once(api.app.state.store, api.app.state.vault)
    with api.app.state.store.read() as c:
        assert c.execute("SELECT tool_id FROM credentials WHERE id=?", (protected,)).fetchone()[0] == "hubspot"
        assert not c.execute("SELECT 1 FROM tool_settings WHERE name='HUBSPOT_ACCOUNT_ID'").fetchone()
    # Exact names and hosts only.
    assert TS.gated_vendor("stripe-adapter", "") == "" and TS.gated_vendor("", "https://dashboard.stripe.com") == ""
    assert TS.gated_vendor("close", "") == "close-crm" and TS.gated_vendor("", "https://api.stripe.com/v1") == "stripe"


def test_a_bot_held_at_read_on_a_crm_tool_gets_its_read_key_alone(api):
    """A bot held at Read that holds both the Read key and the Read and write key of a CRM tool gets the Read key, as
    it is: the write key is skipped, never handed as a proxy token beside it."""
    setup(api)
    tool(api, delivery="computer")  # Close CRM
    full = key(api, "close-crm", FULL)
    read = key(api, "close-crm", READ, level="read", env="CLOSE_READ_KEY")
    give(api, full, "bot:ops", "read")
    give(api, read, "bot:ops", "read")
    _, ops = run(api)
    items = get(api, "credential-runtime", ops["token"])["credentials"]
    assert [(i["env"], i["value"]) for i in items] == [("CLOSE_READ_KEY", READ)]


def test_a_protected_tools_keys_and_reach_change_only_by_a_person_and_intake_keeps_its_write_keys(api):
    """Rule P: an agent, even confirmed with a person's rights, may not relabel a CRM or payments tool's write key as
    Read nor move it to another vendor; the person signed in may. A HubSpot write key under an id-like name stored in
    the vault stays a key on a tool with HubSpot's address, never an id's own addressless tool. A service given at
    create is kept as given, so "Stripe Adapter" at a dashboard host is not Stripe. The report says `unknown` where
    only a value would decide."""
    from dataclasses import replace

    from backend import proxy_keys
    from backend.auth import Identity
    from backend.store import Problem
    from backend.tests.helpers.api import headers

    setup(api)
    tool(api, "billing", "Billing", "bearer", delivery="computer", base="https://api.stripe.com", service="stripe")
    write = key(api, "billing", "sk_synthetic_billing_0010", env="BILLING_KEY")
    agent = replace(Identity("human:ana", "owner"), via="assistant", confirmed=True)
    vault = api.app.state.vault
    for change in (
        lambda c: api_tools.update_key(c, agent, vault, "billing", write, api_tools.KeyUpdate(access_level="read")),
        lambda c: api_tools.update_tool(
            c, agent, "billing", api_tools.ToolUpdate(service="brex"), vault.admins, api.app.state.auth
        ),
    ):
        with api.app.state.store.transaction() as c, pytest.raises(Problem) as refused:
            change(c)
        assert refused.value.status == 403
    relabel = api.patch(f"/api/v2/api-tools/billing/keys/{write}", json={"access_level": "read"}, headers=headers())
    assert relabel.status_code == 200, relabel.text  # Ana herself
    # Intake: a HubSpot write key under an id-like variable stays a key on a tool HubSpot's API reaches.
    stored = post(
        api,
        "credentials",
        {"name": "HubSpot", "env": "HUBSPOT_ACCOUNT_ID", "secret": "1a2b3c4d-1a2b-3c4d-5e6f-1a2b3c4d5e6f"},
    )
    with api.app.state.store.read() as c:
        home = c.execute(
            "SELECT t.* FROM credentials k JOIN tools t ON t.id=k.tool_id WHERE k.id=?", (stored["id"],)
        ).fetchone()
        assert home["service"] == "hubspot" and home["base_url"] == "https://api.hubapi.com"
        assert not c.execute("SELECT 1 FROM tool_settings WHERE name='HUBSPOT_ACCOUNT_ID'").fetchone()
    # A service given is kept: no Stripe for a "stripe-adapter" at a dashboard host.
    made = post(
        api,
        "api-tools",
        {"name": "Stripe Adapter", "service": "stripe-adapter", "base_url": "https://dashboard.stripe.com"},
    )
    assert made["service"] == "stripe-adapter"
    # A Read key under an id-like name: on a proxied tool only its value says whether it goes as an id (as it is) or
    # through the proxy (`unknown`); on a computer tool it goes as it is either way (`direct`).
    give(api, key(api, "billing", "acct_synthetic0012", level="read", env="STRIPE_ACCOUNT_ID"), "bot:ops", "read")
    give(api, key(api, home["id"], "98765432", level="read", env="HUBSPOT_PORTAL"), "bot:ops", "read")
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE credentials SET env='HUBSPOT_ACCOUNT_ID' WHERE env='HUBSPOT_PORTAL'")
    with api.app.state.store.read() as c:
        adapter = c.execute("SELECT * FROM tools WHERE id=?", (made["id"],)).fetchone()
        assert api_tools.proxy_policy(adapter) is None  # its own delivery decides; an agent may change it
        listed = proxy_keys.report(c)
    assert [(d["tool"], d["env"], d["level"]) for d in listed["unknown"]] == [
        (home["id"], "HUBSPOT_ACCOUNT_ID", "read")
    ]
    assert ("billing", "STRIPE_ACCOUNT_ID", "read") in [(d["tool"], d["env"], d["level"]) for d in listed["direct"]]


def test_rule_p_holds_on_every_key_change_and_a_read_holder_never_gets_or_sees_a_write_key(api):
    """Round five of #4892. Rule P holds on the key itself: the vault's own write and delete, and the Tools chat card
    moving a key onto or off a protected tool, refuse anyone but a person signed in (an admin's token in a script too);
    and on the tool an agent would move onto Stripe's API. A bot held at Read neither gets nor reveals a protected write
    key, Google Ads' included. An alias given at create reads its catalog address, and a write key under an id-like name
    is still checked."""
    from dataclasses import replace

    from backend import key_grants
    from backend.auth import Identity
    from backend.credentials import CredentialWrite
    from backend.store import Problem
    from backend.tests.helpers.api import headers

    setup(api)
    vault = api.app.state.vault
    tool(api, "billing", "Billing", "bearer", delivery="computer", base="https://api.stripe.com", service="stripe")
    tool(api, "ledger", "Ledger", "bearer", delivery="computer", base="https://api.ledger.example", service="ledger")
    write = key(api, "billing", "sk_synthetic_billing_0013", env="STRIPE_ACCOUNT_ID")  # a write key, id-like name
    agent = replace(Identity("human:ana", "owner"), via="assistant", confirmed=True)
    token = post(api, "me/tokens", {"label": "a script"}, "ben-test")["token"]
    gone = api.delete(f"/api/v2/credentials/{write}", headers={"Authorization": "Bearer " + token})
    assert gone.status_code == 403 and gone.json()["error"]["code"] == "forbidden", gone.text
    loose = post(api, "credentials", {"name": "Loose", "env": "LOOSE_KEY", "secret": "loose-synthetic-0014"})
    for change in (
        lambda c: vault.write(c, agent, CredentialWrite(name="Billing", secret="sk_synthetic_new_0015"), cid=write),
        lambda c: key_grants._attach(
            c, agent, vault, {"credential_id": loose["id"], "tool_id": "billing", "level": "read_write", "username": ""}
        ),
        lambda c: api_tools.update_tool(
            c,
            agent,
            "ledger",
            api_tools.ToolUpdate(base_url="https://api.stripe.com"),
            vault.admins,
            api.app.state.auth,
        ),
    ):
        with api.app.state.store.transaction() as c, pytest.raises(Problem) as refused:
            change(c)
        assert refused.value.status == 403
    # A bot at Read with a Read key: its runs get that key, and it may not reveal the write key.
    read = key(api, "billing", "rk_synthetic_billing_0016", level="read", env="BILLING_READ_KEY")
    give(api, write, "bot:ops", "read")
    give(api, read, "bot:ops", "read")
    _, ops = run(api)
    assert [i["env"] for i in get(api, "credential-runtime", ops["token"])["credentials"]] == ["BILLING_READ_KEY"]
    seen = api.post(f"/api/v2/credentials/{write}/reveal", json={}, headers=headers(ops["token"]))
    assert seen.status_code == 403 and seen.json()["error"]["code"] == "proxied_key"
    # Google Ads: a bot at Read with only its write key gets nothing, never the raw write key.
    tool(
        api, "ads", "Ads", "bearer", delivery="computer", base="https://googleads.googleapis.com", service="google-ads"
    )
    give(api, key(api, "ads", "ads-synthetic-write-0017", env="GOOGLE_ADS_KEY"), "bot:ops", "read")
    assert "ads-synthetic-write-0017" not in json.dumps(get(api, "credential-runtime", ops["token"]))
    # An alias given is kept, its catalog address read; a write key under an id-like name is still checked.
    made = post(api, "api-tools", {"name": "Close CRM", "service": "close"})
    assert made["service"] == "close" and made["base_url"] == "https://api.close.com"
    with api.app.state.store.read() as c:
        assert "billing" in api_tools.due(c)


@pytest.mark.parametrize(
    ("service", "base"),
    [
        ("", "https://api.twilio.com"),
        ("", "https://API.Twilio.com"),
        ("", "https://api.dublin.ie1.twilio.com"),
        ("", "https://preview.messaging.twilio.com"),
        ("", "https://api.close.com"),
        ("", "https://mcp.close.com/mcp"),
    ],
)
def test_an_sms_record_integration_only_reads_through_the_proxy(service, base):
    from backend import outbound_sms

    tool = {"service": service, "base_url": base, "record_owner": "outside"}
    row = type("Row", (dict,), {"keys": dict.keys})(tool)
    for method in ("POST", "put", "PATCH", "DELETE", "OPTIONS"):
        assert outbound_sms.reserved_for_queue(row, method), (base, method)
    for method in ("GET", "HEAD"):
        assert not outbound_sms.reserved_for_queue(row, method)
    plain = type("Row", (dict,), {"keys": dict.keys})({**tool, "record_owner": ""})
    assert not outbound_sms.reserved_for_queue(plain, "POST")
    other = type("Row", (dict,), {"keys": dict.keys})(
        {"service": "", "base_url": "https://eviltwilio.com", "record_owner": "x"}
    )
    assert not outbound_sms.reserved_for_queue(other, "POST")
