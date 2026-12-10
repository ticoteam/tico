"""Node Plan links on page_links: one HTML Page per company/bot/person, node-level auth, purge cleanup, ambient
prompt pointers, and scheduled bot update prompts."""

from backend import file_library, learned, page_links, updates
from backend.store import H
from backend.tests.helpers.api import headers
from backend.tests.helpers.files import turn
from backend.tests.helpers.pages import page


def _link(api, fid, target, role="plan", token="ana-test", method="post"):
    if method == "delete":
        return api.delete(
            f"/api/v2/pages/{fid}/links",
            params={"target": target, "role": role},
            headers=headers(token),
        )
    return api.post(f"/api/v2/pages/{fid}/links", json={"target": target, "role": role}, headers=headers(token))


def test_plan_link_auth_atomic_swap_list_and_purge(api):
    # ana-test is owner, ben-test is bot admin, cara-test is regular member
    _, attempt = turn(api)
    p1 = page(api, attempt, name="plan-v1.html", title="Company plan v1").json()["page"]["file_id"]
    p2 = page(api, attempt, name="plan-v2.html", title="Company plan v2").json()["page"]["file_id"]
    # Share both pages with everyone and make cara a page writer so node authorization is what's tested
    for fid in (p1, p2):
        with api.app.state.store.transaction() as c:
            c.execute("UPDATE pages SET audience=?, own_permissions=1 WHERE file_id=?", ('{"everyone":true}', fid))
            page_links.link(c, fid, "human:cara", "writer", "human:ana")

    # Regular member (cara-test) cannot set Company plan even when she is a writer on the page
    denied = _link(api, p1, "company:company", token="cara-test")
    assert denied.status_code == 403, denied.text
    assert "company plan" in denied.text.lower()

    # Invalid company target is rejected
    bad = _link(api, p1, "company:other", token="ana-test")
    assert bad.status_code == 422, bad.text

    # Owner links Company plan, then swaps atomically to p2
    r1 = _link(api, p1, "company:company", token="ana-test")
    assert r1.status_code == 200, r1.text
    assert any(
        l["target"] == "company:company" and l["role"] == "plan" and l["name"] == "Company"
        for l in r1.json()["page"]["links"]
    )

    r2 = _link(api, p2, "company:company", token="ana-test")
    assert r2.status_code == 200, r2.text
    listed = api.get("/api/v2/pages", params={"role": "plan"}, headers=headers("ana-test")).json()["pages"]
    assert [p["file_id"] for p in listed] == [p2]

    # Linked filter on company:company resolves cleanly
    by_company = api.get(
        "/api/v2/pages", params={"linked": "company:company", "role": "plan"}, headers=headers("ana-test")
    ).json()["pages"]
    assert [p["file_id"] for p in by_company] == [p2]

    # Task document named "plan" does not collide with node plan unique index or role=plan listing
    task_id = api.post(
        "/api/v2/tasks", json={"title": "Build feature", "owner": "bot:ops"}, headers=headers("ana-test")
    ).json()["task"]["id"]
    t_link = _link(api, p1, f"task:{task_id}", role="plan", token="ana-test")
    assert t_link.status_code == 200, t_link.text
    listed_after_task = api.get("/api/v2/pages", params={"role": "plan"}, headers=headers("ana-test")).json()["pages"]
    assert [p["file_id"] for p in listed_after_task] == [p2]

    # Restrict ops write access to ben so cara can see ops but cannot write it
    cur = api.get("/api/v2/bots/ops/access", headers=headers("ana-test")).json()
    put = api.put(
        "/api/v2/bots/ops/access",
        json={
            "see": {"everyone": True},
            "read": {"everyone": True},
            "write": {"people": ["ben"]},
            "revision": cur["revision"],
        },
        headers=headers("ana-test"),
    )
    assert put.status_code == 200, put.text

    # Bot plan: ben (writer on ops) may link; cara (no write on ops) gets 403
    assert _link(api, p1, "bot:ops", token="ben-test").status_code == 200
    bot_denied = _link(api, p2, "bot:ops", token="cara-test")
    assert bot_denied.status_code == 403, bot_denied.text

    # Person plan: ben may link his own; cara may not link ben's
    assert _link(api, p1, "human:ben", token="ben-test").status_code == 200
    assert _link(api, p2, "human:ben", token="cara-test").status_code == 403

    # Unlink works and enforces the same node authorization
    assert _link(api, p1, "human:ben", token="cara-test", method="delete").status_code == 403
    assert _link(api, p1, "human:ben", token="ben-test", method="delete").status_code == 200

    # Purging a plan page frees its plan link slot in page_links
    with api.app.state.store.transaction() as c:
        row = c.execute("SELECT * FROM bot_files WHERE id=?", (p2,)).fetchone()
        file_library.purge_rows(c, "human:ana", row)
        left = c.execute("SELECT 1 FROM page_links WHERE page_id=? AND role='plan'", (p2,)).fetchone()
    assert left is None


def test_ambient_plans_respects_visibility_and_updates_prompt_handles_normal_vs_retry_redo(api):
    _, attempt = turn(api)
    pub = page(api, attempt, name="company-plan.html", title="Shared company plan").json()["page"]["file_id"]
    priv = page(api, attempt, name="ops-plan.html", title="Private ops plan").json()["page"]["file_id"]
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE pages SET audience=?, own_permissions=1 WHERE file_id=?", ('{"everyone":true}', pub))
        page_links.link(c, pub, "company:company", "plan", "human:ana")
        ops = H.resolve_bot(c, "ops")
        assert ops is not None
        page_links.link(c, priv, "bot:" + ops["id"], "plan", "bot:" + ops["id"])

    with api.app.state.store.read() as c:
        auth = api.app.state.auth
        # Bot ops sees both company plan and its own plan in ambient prompt
        text_ops = learned.ambient(c, "ops", auth)
        assert f"Company plan: Shared company plan ({pub})" in text_ops
        assert f"Your plan: Private ops plan ({priv})" in text_ops

        # When acting for cara (who cannot read priv), Private ops plan is omitted
        cara = auth.identity_for_actor(c, "human:cara")
        text_delegated = learned.ambient(c, "ops", auth, reader=cara)
        assert f"Company plan: Shared company plan ({pub})" in text_delegated
        assert priv not in text_delegated

        # Normal update prompt includes Plan review step with `--audience everyone` and `--bot` flag without leaking
        normal = updates.request_text(c, "ops", "2026-12-09")
        assert "3. Plan:" in normal
        assert "--audience everyone" in normal
        assert f"--bot {ops['id']} --as plan" in normal
        assert "--to " not in normal
        assert "Private ops plan" not in normal

        # Retry and redo omit the Plan step
        retried = updates.request_text(c, "ops", "2026-12-09", retry=True)
        redone = updates.request_text(c, "ops", "2026-12-09", redo=True)
        assert "3. Plan:" not in retried
        assert "3. Plan:" not in redone


def test_bot_reads_company_and_manager_plans_shared_with_everyone_but_not_private_or_peer_plans(api):
    # Another bot (ops) authors a Company plan (Everyone), a private plan (ana only), and a peer plan (Everyone).
    # Create a second bot ("scout") reporting to human:ben, and verify scout sees the Company plan and ben's Manager
    # plan (shared with Everyone), but NOT ana's private plan or ops's peer plan.
    from backend.tests.helpers.bot_access import bot as make_bot

    make_bot(api, "scout", reports_to="human:ben")
    scout_tok = api.post("/api/v2/bots/scout/agent-credential", json={}, headers=headers("ana-test")).json()["token"]
    _, attempt = turn(api)
    co = page(api, attempt, name="co-plan.html", title="Acme 2026 Plan").json()["page"]["file_id"]
    mgr = page(api, attempt, name="ben-plan.html", title="Ben Delivery Plan").json()["page"]["file_id"]
    peer = page(api, attempt, name="ops-peer.html", title="Ops Internal Plan").json()["page"]["file_id"]
    secret = page(api, attempt, name="secret-plan.html", title="Board Secret Plan").json()["page"]["file_id"]
    with api.app.state.store.transaction() as c:
        for fid in (co, mgr, peer):
            c.execute("UPDATE pages SET audience=?, own_permissions=1 WHERE file_id=?", ('{"everyone":true}', fid))
        c.execute("UPDATE pages SET audience=?, own_permissions=1 WHERE file_id=?", ('{"people":["ana"]}', secret))
        page_links.link(c, co, "company:company", "plan", "human:ana")
        page_links.link(c, mgr, "human:ben", "plan", "human:ben")
        ops = H.resolve_bot(c, "ops")
        assert ops is not None
        page_links.link(c, peer, "bot:" + ops["id"], "plan", "bot:" + ops["id"])
        page_links.link(c, secret, "human:ana", "plan", "human:ana")

    # Scout sees Company plan via API list (`tico page list --linked company:company --role plan`)
    listed = api.get(
        "/api/v2/pages", params={"linked": "company:company", "role": "plan"}, headers=headers(scout_tok)
    ).json()["pages"]
    assert [p["file_id"] for p in listed] == [co]

    # SQL sandbox also reads page_links cleanly through trusted visibility callbacks for Company & Manager plans
    sql_res = api.post(
        "/api/v2/sql",
        json={"sql": f"SELECT id FROM bot_files WHERE id IN ('{co}', '{mgr}', '{peer}', '{secret}') ORDER BY id"},
        headers=headers(scout_tok),
    )
    assert sql_res.status_code == 200, sql_res.text
    assert {r[0] for r in sql_res.json()["rows"]} == {co, mgr}

    # Scout's ambient prompt includes Company plan and Manager plan, never private or peer plans
    with api.app.state.store.read() as c:
        text_scout = learned.ambient(c, "scout", api.app.state.auth)
        assert f"Company plan: Acme 2026 Plan ({co})" in text_scout
        assert f"Manager plan: Ben Delivery Plan ({mgr})" in text_scout
        assert peer not in text_scout
        assert secret not in text_scout


def test_cli_page_link_and_unlink_company_flag(monkeypatch):
    from clients import hubcli, remotecli

    calls = []

    class Api:
        def __init__(self, *a, **kw):
            pass

        def get(self, path, *a, **kw):
            return {}

        def post(self, path, body=None, **kw):
            calls.append(("POST", path, body))
            return {"ok": True}

        def call(self, method, path, body=None, key=None, *, query=None):
            calls.append((method, path, query))
            return {"ok": True}

    monkeypatch.setattr(remotecli, "Client", Api)
    monkeypatch.setenv("HUB_API_URL", "https://tico.acme.example/api/v2")
    remotecli.run(hubcli.parser().parse_args(["page", "link", "file-abc", "--company", "--as", "plan"]))
    remotecli.run(hubcli.parser().parse_args(["page", "link", "file-abc", "--bot", "bot-1", "--as", "plan"]))
    remotecli.run(hubcli.parser().parse_args(["page", "unlink", "file-abc", "--company", "--as", "plan"]))
    assert calls == [
        ("POST", "pages/file-abc/links", {"target": "company:company", "role": "plan"}),
        ("POST", "pages/file-abc/links", {"target": "bot:bot-1", "role": "plan"}),
        ("DELETE", "pages/file-abc/links", {"target": "company:company", "role": "plan"}),
    ]
