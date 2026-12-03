"""Named seeds for the real-hub browser server (ui/tests/support/real_hub_server.py, --seed). A seed takes the world the
server runs (harness.Org) and makes one piece of state a browser test starts from, through the API a teammate calls.
Seeds run in the order given. A seed returns False when it skipped itself because the route it needs is not built yet;
otherwise it returns None."""

import datetime
import json

SEEDS = {}


def seed(name):
    def register(fn):
        SEEDS[name] = fn
        return fn

    return register


@seed("org")
def org(world):
    """The scenario org: its people, bots and reports_to are built when the world starts, so nothing is added here."""


# ---------------------------------------------------------------------------------------------- the e2e journeys' world
# The seeds below build what the redesign's browser journeys (ui/tests/redesign-e2e-*.cjs) start from, through the
# routes a teammate calls, in the scenario harness's helpers.
def _ok(reply, what):
    if not 200 <= reply.status < 300:
        raise RuntimeError(f"{what}: {reply.status} {reply.excerpt()}")
    return reply.body


class SteadyJudge:
    """app.state.judge for a browser test: every question answered at once and the same way (a choice's first option at
    82%, a yes/no 70%, a score in the middle), so a run's Decide outputs are real answers whatever questions a journey
    wrote. Same call shape as the scenarios' ReplayJudge."""

    def __init__(self):
        self.calls = []

    def __call__(self, state, questions, label=None, level=None):
        self.calls.append({"state": state, "questions": questions, "label": label, "level": level})
        answers = {}
        for qid, q in questions.items():
            if q["type"] == "choice":
                first = "reply" if "reply" in q["criteria"] else next(iter(q["criteria"]))
                rest = [k for k in q["criteria"] if k != first]
                answers[qid] = {
                    "type": "choice",
                    "choice": first,
                    "confidence": 0.82,
                    "probabilities": {first: 0.82, **{k: round(0.18 / len(rest), 2) for k in rest}},
                }
            elif q["type"] == "score":
                answers[qid] = {"type": "score", "score": (len(q["criteria"]) - 1) // 2, "confidence": 0.8}
            else:
                answers[qid] = {"type": "noul", "noul": 0.7}
        return {"model": "steady", "usage": {"input_tokens": 0, "output_tokens": 0}, "ms": 0, "answers": answers}


BUCKET = {
    "bucket": {
        "type": "choice",
        "instructions": "Reply, or archive as noise?",
        "criteria": {"reply": "needs an answer", "archive": "noise"},
    }
}


def _node(sid, kind, **fields):
    return {"id": sid, "type": kind, "enabled": True, **fields}


def _cond(field, op, value, **extra):
    return {"field": field, "op": op, "value": value, **extra}


@seed("automations")
def automations(world):
    """Dana's and Priya's automations, and a judge that answers every Decide (SteadyJudge):
    - Inbox triage (Dana's inbox): Filter (promo mail archived), Decide on the bucket, a note in the run log.
    - Route mail (Dana's inbox): Decide, then Paths "Reply" and "Archive" on the bucket, and Otherwise.
    - Weekly digest (Dana, a schedule): no steps yet, the journeys build it.
    - Standup notes (Priya's own, a schedule), made by Priya."""
    from .harness import DANA, DANA_REF, PRIYA, PRIYA_REF, automation

    world.app.state.judge = SteadyJudge()
    inbox = {"type": "message", "inbox": "dana@acme.example"}
    _ok(
        automation(
            world,
            "Inbox triage",
            DANA_REF,
            trigger=inbox,
            steps=[
                _node(
                    "sort",
                    "filter",
                    rules=[
                        {
                            "when": [_cond("message.from", "contains", "promo")],
                            "match": "all",
                            "then": [{"do": "archive", "args": {}}],
                            "stop": True,
                        }
                    ],
                ),
                _node("rank", "decide", questions=BUCKET, level="low", out="d1"),
                _node("tell", "action", do="note", args={"text": "Triaged"}),
            ],
        ),
        "Inbox triage",
    )
    _ok(
        automation(
            world,
            "Route mail",
            DANA_REF,
            trigger=inbox,
            steps=[
                _node("rank", "decide", questions=BUCKET, level="low", out="d1"),
                _node(
                    "fork",
                    "paths",
                    paths=[
                        {
                            "name": "Reply",
                            "when": [_cond("d1.bucket", "is", "reply", min=0.7)],
                            "steps": [_node("r", "action", do="note", args={"text": "Reply"})],
                        },
                        {
                            "name": "Archive",
                            "when": [_cond("d1.bucket", "is", "archive", min=0.7)],
                            "steps": [_node("a", "action", do="note", args={"text": "Archive"})],
                        },
                    ],
                    otherwise={"steps": [_node("o", "action", do="note", args={"text": "Unsure"})]},
                ),
            ],
        ),
        "Route mail",
    )
    # Not through automation(): it puts an empty Filter in a flow given no steps, and this one starts empty.
    _ok(
        world.api(
            "post",
            "/api/v2/automations",
            {
                "name": "Weekly digest",
                "owner": DANA_REF,
                "enabled": True,
                "builtin": False,
                "trigger": {"type": "schedule", "cron": "0 8 * * 1", "tz": "UTC"},
                "steps": [],
            },
            who=DANA,
        ),
        "Weekly digest",
    )
    _ok(
        automation(
            world,
            "Standup notes",
            PRIYA_REF,
            who=PRIYA,
            trigger={"type": "schedule", "cron": "0 9 * * 1-5", "tz": "UTC"},
            steps=[_node("tell", "action", do="note", args={"text": "Standup"})],
        ),
        "Standup notes",
    )


@seed("bot_proposal")
def bot_proposal(world):
    """A bot's proposal on Inbox triage (after `automations`): a pending version that archives receipts first, written
    as Agent Ops writes it when Builder Claude asks (Builder Claude's rights, which do not reach Dana's automation, so the
    PATCH is a proposal). No model runs."""
    from .harness import CLAUDE, DANA, rows

    listed = _ok(world.api("get", "/api/v2/automations?limit=500", who=DANA), "list")
    auto = next(a for a in rows(listed) if a.get("name") == "Inbox triage")
    full = _ok(world.api("get", f"/api/v2/automations/{auto['id']}", who=DANA), "read")
    steps = [dict(s) for s in full["steps"]]
    for step in steps:
        if step["type"] == "decide" and step.get("set"):
            step.pop("questions", None)
    receipts = {
        "when": [_cond("message.subject", "contains", "receipt")],
        "match": "all",
        "then": [{"do": "archive", "args": {}}],
        "stop": True,
    }
    steps[0] = {**steps[0], "rules": [receipts, *steps[0]["rules"]]}
    _ok(
        world.api(
            "patch",
            f"/api/v2/automations/{auto['id']}",
            {"steps": steps, "summary": "Archive receipts first"},
            who=CLAUDE,
        ),
        "proposal",
    )


GOOGLE_CLIENT = ("e2e-google-client", "e2e-google-secret")  # made-up; Google never sees them


@seed("connected_inbox")
def connected_inbox(world):
    """Dana's own Connect Google grant for dana@acme.example, the inbox the `automations` seed's mail automations
    watch, kept as backend/google_connect.py keeps one: its refresh token sealed on the server, Gmail read and change.
    A mail action needs a credential that covers its mailbox (backend/google_tokens.py); without one it fails with why.
    Google is never reached: the grant's refresh (google_connect.post_token, the test seam) answers as an unreachable
    Google, so a mail action on the inbox waits for the server's next try (backend/automations.py
    drain_workspace_mail), as in a Google outage, and nothing leaves the machine. The patches go when the world does."""
    from backend import google_connect, google_tokens
    from backend.store import H
    from .harness import DANA_ID

    settings = world.app.state.auth.settings
    world.patch(settings, "google_oauth_client_id", lambda _real: GOOGLE_CLIENT[0])
    world.patch(settings, "google_oauth_client_secret", lambda _real: GOOGLE_CLIENT[1])

    def unreachable(fields, uri=google_connect.TOKEN_URI):
        raise OSError("Google is not reachable from the test hub")

    world.patch(google_connect, "post_token", lambda _real: unreachable)
    box, operation, g = "dana@acme.example", "gc_" + DANA_ID, google_connect.G
    scopes = json.dumps(sorted(["openid", "email", g + "gmail.readonly", g + "gmail.modify"]))
    with world.store.transaction() as c:
        sealed = google_tokens.seal(c, DANA_ID, operation, box, "e2e-refresh-token")
        c.execute(
            "INSERT INTO google_connects(person_id,mailbox,status,operation_id,grant_operation_id,grant_sealed,"
            "grant_scopes,client_id,created_at,updated_at) VALUES(?,?,'connected',?,?,?,?,?,?,?)",
            (DANA_ID, box, operation, operation, sealed, scopes, GOOGLE_CLIENT[0], H.now(), H.now()),
        )


@seed("groups")
def groups(world):
    """Two groups on the org chart, as Dana makes them: Engineering (Omar leads it: the Engineering Lead bot, the two
    builders and Omar) and Release. Omar moves teammates inside Engineering; a move to Release is Dana's to approve."""
    from .harness import DANA, OMAR_ID, OMAR_REF, make_group

    _ok(
        world.api(
            "post",
            "/api/v2/groups",
            {
                "name": "Engineering",
                "lead": OMAR_REF,
                "add": {"bots": ["engineering-manager", "builder-claude", "builder-openai"], "people": [OMAR_ID]},
            },
            who=DANA,
        ),
        "Engineering",
    )
    make_group(world, "Release", bots=["release-manager"])


@seed("connection")
def connection(world):
    """A tool the Engineering Lead's computer reports (the runner's heartbeat): Acme Billing, read and refund, so
    Tools lists it in use, with writes."""
    row = {
        "ready": True,
        "runtime": "claude",
        "model": "claude-opus-5-5",
        "repository_present": True,
        "configuration_valid": True,
        "problems": [],
    }
    bots = {
        slug: {
            **row,
            **(
                {"tools": [{"service": "acme-billing", "identity": "Acme billing account", "can": ["read", "refund"]}]}
                if slug == "engineering-manager"
                else {}
            ),
        }
        for slug in world.bot_slugs
    }
    _ok(
        world.api(
            "post",
            "/api/v2/runners/heartbeat",
            {"version": "test", "platform": "test", "readiness": {"schema_version": 1, "bots": bots}},
            who=world.runner["token"],
        ),
        "heartbeat",
    )


@seed("toured")
def toured(world):
    """Dana, Omar and Priya have seen the first-visit tour and Dana dismissed the usage-count notice, so a journey's
    page opens on the app, with nothing over it."""
    from .harness import DANA, OMAR, PRIYA

    for who in (DANA, OMAR, PRIYA):
        _ok(world.api("post", "/api/v2/setup/getting-started/state", {"tour": True}, who=who), "tour seen")
    _ok(world.api("post", "/api/v2/system/usage-count/notice", {"state": "dismissed"}, who=DANA), "usage notice")


@seed("judge")
def judge(world):
    """A decision model for the org rule checks (SteadyJudge): the hub has no Gateway key, so without this no rule check
    asks anything and every write passes unchecked (backend/org_rule_check.py check_as, outcome "unchecked")."""
    world.app.state.judge = SteadyJudge()


PAGE_HTML = (
    '<!doctype html><html><head><title>{title}</title></head><body style="margin:0;font:15px system-ui">'
    '<h1 style="margin:16px">{title}</h1><p style="margin:16px">{text}</p>'
    '<svg viewBox="0 0 300 80" width="300" height="80"><rect x="16" y="10" width="{bar}" height="40" fill="#4a7"/>'
    '</svg><script>steal()</script></body></html>'
)


@seed("pages")
def pages(world):
    """The Engineering Lead's pages and files, published during one turn on Dana's task "Q3 launch": an older weekly
    page filed on the task and a bot-wide weekly page that replaced it (data from Oct 27), a launch plan filed on the
    task, and a signup funnel CSV bot-wide, so Library › Files has pages, data and a search hit inside a CSV. A page
    filed on the task is pinned to its top; the replaced one is left out there. The bot is named "Engineering Lead",
    so the status lines name it, not its slug."""
    from backend import bot_settings
    from .harness import DANA

    # Written as the harness writes the bots' other fields: the definition route refuses the reports_to it set by hand.
    with world.store.transaction() as c:
        c.execute("UPDATE bots SET display_name='Engineering Lead' WHERE slug='engineering-manager'")
        bot_settings.update(c, "engineering-manager", {"display_name": "Engineering Lead"})
    made = _ok(
        world.api(
            "post",
            "/api/v2/tasks",
            {"title": "Q3 launch", "body": "Plan the Q3 launch.", "owner": "engineering-manager"},
            who=DANA,
        ),
        "task",
    )
    task = (made.get("task") or made)["id"]

    def act(token, attempt):
        def page(name, title, text, bar, **fields):
            body = {"name": name, "title": title, "text": PAGE_HTML.format(title=title, text=text, bar=bar), **fields}
            return _ok(world.api("post", "/api/v2/pages", body, who=token), name)["page"]["file_id"]

        old = page(
            "weekly-old.html", "Engineering weekly (old)", "Last month's numbers.", 90, task=task, cadence="weekly"
        )
        page(
            "weekly.html",
            "Engineering weekly",
            "Shipped 14 changes; review time fell to 6 hours.",
            240,
            scope="bot",
            cadence="weekly",
            as_of="2026-10-27",
            replaces=old,
        )
        page("launch.html", "Launch plan", "Beta on Nov 3, general release on Nov 17.", 160, task=task)
        _ok(
            world.api(
                "post",
                "/api/v2/files/uploads",
                {
                    "name": "funnel.csv",
                    "title": "Signup funnel",
                    "scope": "bot",
                    "text": "stage,visitors\nlanding,1200\nsignup,310\nactivated,140\n",
                },
                who=token,
            ),
            "funnel.csv",
        )

    if world.turn("engineering-manager", act=act) is None:
        raise RuntimeError("the Engineering Lead's turn did not run")


COUNSEL = "counsel-test"
VENDOR_TERMS = (
    "Northwind Messaging Terms\n\n4. Messaging\n\nCustomer messages must include an opt-out line in every "
    "send. Keep a record of each consent for five years.\n\n5. Data\n\nDelete raw logs after 30 days.\n"
)


@seed("counsel")
def counsel(world):
    """Counsel on, as onboarding turns it on (its bot row and config, and a test token, "rules-owner"), and a vendor's
    terms in Files, uploaded by Dana under the Engineering Lead, for Rules › External › Add document. No model runs: a
    test claims Counsel's run on its read task with the hub's runner token (real_hub_server.py prints it) and writes
    its suggestions itself, through the API as that run."""
    from backend.auth import Identity
    from backend.blobs import register
    from backend.store import H
    from .harness import DANA, DANA_ID

    with world.store.transaction() as c:
        c.execute(
            "INSERT OR REPLACE INTO bots(id, slug, display_name, state) VALUES(?, ?, 'Counsel', 'active')",
            (H.RULES_OWNER, H.RULES_OWNER),
        )
        c.execute("INSERT OR REPLACE INTO bot_config(bot, team, owner_id) VALUES(?, '', ?)", (H.RULES_OWNER, DANA_ID))
        c.execute(
            "INSERT OR REPLACE INTO agents(bot, harness, token_hash, created_at, created_by) VALUES(?,?,?,?,?)",
            (H.RULES_OWNER, "test", "x-counsel", H.now(), "human:" + DANA_ID),
        )
        data = VENDOR_TERMS.encode("utf-8")
        digest = world.app.state.blobs.put(data, "text/plain")
        item = register(
            c, Identity("human:" + DANA_ID, "owner"), digest, len(data), "northwind-terms.txt", "text/plain"
        )
        world.app.state.files.add_version(
            c,
            bot="engineering-manager",
            actor="human:" + DANA_ID,
            scope="bot",
            task=None,
            conversation=None,
            attempt="",
            identity="upload:northwind-terms",
            title="Northwind Messaging Terms",
            name="northwind-terms.txt",
            mime="text/plain",
            blob_id=item["id"],
            digest=digest,
            size=len(data),
        )
    world.app.state.auth.settings.test_identities[COUNSEL] = Identity("bot:" + H.RULES_OWNER, "bot", agent="test")
    # Counsel on the world's computer, ready, so a read task's run can be claimed and started.
    _ok(
        world.api(
            "post",
            f"/api/v2/bots/{H.RULES_OWNER}/assignment",
            {"runner_id": world.runner["runner_id"], "expected_generation": 0},
            who=DANA,
        ),
        "Counsel assignment",
    )
    _ok(
        world.api(
            "post",
            "/api/v2/runners/heartbeat",
            {
                "version": "test",
                "platform": "test",
                "readiness": {slug: True for slug in [*world.bot_slugs, H.RULES_OWNER]},
            },
            who=world.runner["token"],
        ),
        "heartbeat",
    )


@seed("roster")
def roster(world):
    """A fourth person, Gina, on the roster and the sign-in list (as an invite leaves her), with the test token "gina".
    She reports to Dana, a plain member with no task of her own: the e2e role journeys make her the one guest of a
    private bot-only task (ui/tests/e2e-roles.cts), so she sees that task and nothing else of the private ones."""
    from backend.access import ACCESS, _load_json, _store
    from backend.auth import Identity
    from backend.store import H, encode
    from .harness import DANA_ID

    gina = {"id": "gina", "name": "Gina", "email": "gina@acme.example", "reports_to": DANA_ID, "primary_for": []}
    world.app.state.auth.settings.test_identities["gina-test"] = Identity(
        "human:gina", "human", email="gina@acme.example"
    )
    with world.store.transaction() as c:
        people = json.loads(c.execute("SELECT value FROM registry_metadata WHERE key='people'").fetchone()[0])["people"]
        people = [*people, gina]
        H.sync_registry(c, {}, {"people": people})
        c.execute("DELETE FROM registry_metadata WHERE key='people'")
        c.execute("INSERT INTO registry_metadata VALUES('people',?)", (encode({"people": people}),))
        access = _load_json(c, ACCESS) or {}
        _store(c, ACCESS, {**access, "allowed": sorted(set(access.get("allowed") or []) | {"gina@acme.example"})})


@seed("finance")
def finance(world):
    """Finance set up on the install, as every install has it. The app sets it up at start (backend/app.py), but only
    once an owner exists, and the scenario's people are written after start, so it is set up here once they are."""
    from backend.modules.finance.finance import jobs as finance_jobs

    with world.store.transaction() as c:
        if not finance_jobs.ensure_setup(c, "dana@acme.example"):
            raise RuntimeError("finance setup found no owner on the scenario org")


@seed("directory")
def directory(world):
    """The Directory's people, organizations and places, as the demo has them (backend/modules/demo/demo_sections/directory.py): Dana
    makes them through the Directory's API, and the shared places tree writes the places they refer to."""
    from backend.modules.demo.demo_sections.directory import fill

    from .harness import DANA, DANA_ID

    def call(method, path, body=None):
        return _ok(world.api(method.lower(), "/api/v2/" + path, body, who=DANA), f"{method} {path}")

    def write(work):
        with world.store.transaction() as c:
            return work(c)

    fill(call, write, reviewer=f"human:{DANA_ID}")


@seed("risk")
def risk(world):
    """Company › Risk (ui/tests/risk.cts): three risks Dana keeps and the matters under them. Customer theft claims is
    live (Randazzo arrived today); Pro disputes is open (Flores is three weeks old), with one private dispute only Dana
    and its owner read; Trademarks has none, so it is quiet. A rule guards the theft claims."""
    from .harness import DANA, LEAD_ID

    def call(method, path, body=None):
        return _ok(world.api(method.lower(), "/api/v2/" + path, body, who=DANA), f"{method} {path}")

    for label in ("Customer theft claims", "Pro disputes", "Trademarks"):
        call("POST", "risks", {"label": label})
    old = (datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=21)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    for title, risk_key, facts, private, aged in (
        (
            "Randazzo",
            "risk:customer-theft-claims",
            {"amount": 5_000_000, "claim": "jewelry", "forum": "Demand"},
            False,
            False,
        ),
        ("Murphy", "risk:customer-theft-claims", {"amount": 9_040_000, "forum": "AAA"}, False, True),
        ("Flores", "risk:pro-disputes", {"forum": "Notice"}, False, True),
        ("Sealed claim", "risk:pro-disputes", {"amount": 500_000, "forum": "Court"}, True, True),
    ):
        made = call(
            "POST",
            "tasks",
            {
                "owner": LEAD_ID,
                "title": title,
                "body": f"{title}: the facts are on the task.",
                "labels": [risk_key],
                **({"private": True} if private else {}),
            },
        )
        tid = made["task"]["id"]
        call("POST", f"tasks/{tid}/matter", {"kind": "dispute", "currency": "USD", **facts})
        if aged:
            with world.store.transaction() as c:
                c.execute("UPDATE matters SET created_at=? WHERE task_id=?", (old, tid))
                c.execute("UPDATE tasks SET created_at=? WHERE id=?", (old, tid))
    rule = call(
        "POST",
        "rules",
        {"kind": "internal", "text": "Every pro is checked before a first job.", "who": {"everyone": True}},
    )
    call("POST", "risks/risk:customer-theft-claims/links", {"linkable_type": "org_rule", "linkable_id": rule["id"]})


@seed("risk-dates")
def risk_dates(world):
    """Risk's dates (ui/tests/risk-obligations.cts), on top of the "risk" seed, counted from the scenario's day (the
    hub's clock): a court's dates on Murphy (one theirs to meet, two orders), Murphy's production met with a link, and
    Randazzo's asked-for reply passed; a court order with no matter on Pro disputes, and one on the private Sealed claim
    that only Dana and its owner read; and People & benefits, whose Principal premium (a contract) passed with no proof,
    so it is unconfirmed and the risk is live."""
    from .harness import DANA, LEAD_ID

    def call(method, path, body=None):
        return _ok(world.api(method.lower(), "/api/v2/" + path, body, who=DANA), f"{method} {path}")

    today = datetime.datetime.now(datetime.UTC).date()

    def day(offset):
        return (today + datetime.timedelta(days=offset)).isoformat()

    tasks = {m["task"]["title"]: m["task"]["id"] for m in call("GET", "matters?limit=200")["matters"]}
    call("POST", "risks", {"label": "People & benefits", "key": "people-benefits"})

    def standing(text, risk):
        made = call("POST", "rules", {"kind": "internal", "text": text, "who": {"everyone": True}})
        call("POST", f"risks/{risk}/links", {"linkable_type": "org_rule", "linkable_id": made["id"]})
        return made["id"]

    def due(rule_id, offset, title, basis, task=None):
        body = {"first_due": day(offset), "repeats": "once", "owner": LEAD_ID, "timezone": "UTC"}
        body.update({"title": title, "basis": basis, **({"task_id": tasks[task]} if task else {})})
        return call("POST", f"rules/{rule_id}/due", body)["id"]

    courts = standing("Meet every date a court or arbitrator sets.", "risk:customer-theft-claims")
    due(courts, 12, "Murphy claimant discovery", "theirs", "Murphy")
    due(courts, 19, "Murphy discovery, Zoom notice", "order", "Murphy")
    due(courts, 26, "Murphy final hearing", "order", "Murphy")
    produced = due(courts, -6, "Murphy production", "order", "Murphy")
    call(
        "POST",
        f"rule-due/{produced}/satisfied",
        {"due_on": day(-6), "proof": {"kind": "link", "ref": "https://files.acme.example/murphy-production"}},
    )
    due(courts, -4, "Randazzo reply", "asked", "Randazzo")
    pros = standing("Meet every date a court sets on a pro dispute.", "risk:pro-disputes")
    due(pros, 1, "Paiva records", "order")
    due(pros, 3, "Sealed claim answer", "order", "Sealed claim")
    premiums = standing("Pay each insurance premium on time.", "risk:people-benefits")
    due(premiums, -19, "Principal premium", "contract")


@seed("priya-leads")
def priya_leads(world):
    """Priya is the engineering manager on the chart: engineering-manager reports to her, so she is above the bots under it
    (builder-claude, builder-openai) and reads their private tasks, as a manager does (docs/tasks.md). Written the way the
    harness places bots on the chart (harness.py), since the bot definition route does not take a hand-set reports_to."""
    with world.store.transaction() as c:
        c.execute("UPDATE bot_config SET reports_to='priya' WHERE bot='engineering-manager'")


# ---------------------------------------------------------------------------------------------- Tools
VENDOR_HOST = "api.close.example"  # Close CRM at a made-up address: the vendor below answers it, nothing else can
VENDOR_IP = "93.184.215.14"  # a public address for the name, so the proxy's egress check passes; never dialed
TOOL_KEYS = {"close-read-test-0001": "read", "close-full-test-0002": "read_write"}  # made-up; ui/tests/e2e-tools.cts


def _vendor(request):
    """Close's API as far as the journey calls it: Basic with the key as the user; /api/v1/me/ for the check,
    /api/v1/lead/ to list (GET) or make (POST, refused for a read key). Anything else is a 401 or a 404."""
    import base64
    import httpx

    kind, _, value = request.headers.get("authorization", "").partition(" ")
    try:
        key = base64.b64decode(value).decode().rstrip(":") if kind.lower() == "basic" else ""
    except ValueError:
        key = ""
    level = TOOL_KEYS.get(key)
    if level is None:
        return httpx.Response(401, json={"error": "Unauthorized"})
    if request.url.path == "/api/v1/me/" and request.method == "GET":
        return httpx.Response(200, json={"id": "user_test", "email": "dana@acme.example"})
    if request.url.path == "/api/v1/lead/":
        if request.method == "GET":
            return httpx.Response(
                200, json={"data": [{"id": "lead_1", "display_name": "Northwind Traders"}], "has_more": False}
            )
        return httpx.Response(403 if level == "read" else 201, json={"id": "lead_2"} if level != "read" else {})
    return httpx.Response(404, json={"error": "Not found"})


@seed("tools")
def tools(world):
    """Tools with real data (ui/tests/e2e-tools.cts). Close CRM, its known service at VENDOR_HOST, on the proxy with a
    Read and write key; the Engineering Lead at Read and Omar at Read and write. One run of the Lead's, as a runner runs
    it, takes its proxy token from credential-runtime and makes two calls through the proxy: a GET (sent) and a POST
    (refused: at Read with only the full key, only GET goes through). Then a read key is added, the Lead's Read moves to
    it, and Dana runs Check now. And Ledger export: a key with no address, on computers, that ends in five days, so
    under Needs you (how a key reaches runs never is).
    The vendor runs in this process: the proxy's transport (app.state.tool_proxy_transport) and the check's send
    (api_tools.send_check), the two test seams, answer as _vendor, and egress.resolve gives VENDOR_HOST a public address,
    so the product's own checks run unchanged, nothing leaves the machine, and nothing in the product is switched for
    the test. The patches go when the world does."""
    import base64
    import ipaddress
    from urllib.parse import urlsplit
    import httpx
    from backend import api_tools, egress
    from .harness import DANA, LEAD_ID, OMAR_ID, CLAUDE_ID

    world.patch(
        egress,
        "resolve",
        lambda real: lambda host: [ipaddress.ip_address(VENDOR_IP)] if host == VENDOR_HOST else real(host),
    )

    def check(url, headers, params):
        egress.check(url)  # what the real send refuses, this one refuses too
        return api_tools.Reply(_vendor(httpx.Request("GET", url, headers=headers, params=params)).status_code)

    world.patch(api_tools, "send_check", lambda _real: check)
    world.app.state.tool_proxy_transport = httpx.MockTransport(_vendor)

    read, full = TOOL_KEYS
    tid = _ok(
        world.api(
            "post",
            "/api/v2/api-tools",
            {
                "name": "Close CRM",
                "service": "close-crm",
                "base_url": "https://" + VENDOR_HOST,
                "check_path": "/api/v1/me/",
            },
            who=DANA,
        ),
        "Close CRM",
    )["id"]
    base = f"/api/v2/api-tools/{tid}"
    _ok(
        world.api("post", base + "/keys", {"name": "Full key", "value": full, "access_level": "read_write"}, who=DANA),
        "full key",
    )
    for subject, level in ((f"bot:{LEAD_ID}", "read"), (f"human:{OMAR_ID}", "read_write")):
        _ok(world.api("put", f"{base}/access/{subject}", {"level": level}, who=DANA), subject)

    _ok(
        world.api(
            "post",
            "/api/v2/tasks",
            {"title": "Pull this week's leads", "body": "From Close CRM.", "owner": LEAD_ID},
            who=DANA,
        ),
        "task",
    )
    answers = {}

    def act(token, attempt):
        held = _ok(world.api("get", "/api/v2/credential-runtime", who=token), "credential-runtime")["credentials"]
        item = next(i for i in held if i.get("url_env"))
        proxy = urlsplit(item["proxy_url"]).path
        auth = {"Authorization": "Basic " + base64.b64encode((item["value"] + ":").encode()).decode()}
        answers["get"] = world.client.get(proxy + "/api/v1/lead/?query=open&_limit=25", headers=auth).status_code
        answers["post"] = world.client.post(proxy + "/api/v1/lead/", headers=auth, json={"name": "Contoso"}).status_code

    if world.turn(LEAD_ID, act=act) is None:
        raise RuntimeError("the Engineering Lead's turn did not run")
    if answers != {"get": 200, "post": 403}:
        raise RuntimeError(f"the proxied calls answered {answers}")

    _ok(
        world.api(
            "post",
            base + "/keys",
            {"name": "Read key", "value": read, "access_level": "read", "expires_on": "2027-06-30"},
            who=DANA,
        ),
        "read key",
    )
    _ok(world.api("put", f"{base}/access/bot:{LEAD_ID}", {"level": "read"}, who=DANA), "the Lead's Read")
    _ok(world.api("post", base + "/check", who=DANA), "Check now")

    ledger = _ok(world.api("post", "/api/v2/api-tools", {"name": "Ledger export"}, who=DANA), "Ledger export")["id"]
    _ok(
        world.api(
            "post",
            f"/api/v2/api-tools/{ledger}/keys",
            {
                "name": "Key",
                "value": "ledger-test-0003",
                "access_level": "read_write",
                "expires_on": (
                    datetime.datetime.now(datetime.timezone.utc).date() + datetime.timedelta(days=5)
                ).isoformat(),
            },
            who=DANA,
        ),
        "ledger key",
    )
    _ok(
        world.api("put", f"/api/v2/api-tools/{ledger}/access/bot:{CLAUDE_ID}", {"level": "read_write"}, who=DANA),
        "builder-claude on Ledger export",
    )


@seed("assistant")
def assistant(world):
    """The Assistant (bot assistant) on the install, as onboarding makes it, and the template routines it has never had: its
    daily sweep (backend/onboarding.py ensure_builtin_routines, the same call as the startup path). Dana owns it, so her
    Automations list shows the sweep; the routine is an automation at once (redesign_migration.adopt)."""
    from backend import bot_settings as BS
    from .harness import DANA_ID

    with world.store.transaction() as c:
        c.execute(
            "INSERT OR REPLACE INTO bots(id, slug, display_name, state) VALUES('assistant', 'assistant', 'Coo', 'active')"
        )
        c.execute("INSERT OR REPLACE INTO bot_config(bot, team, owner_id) VALUES('assistant', '', ?)", (DANA_ID,))
        BS.write(c, "assistant", {"name": "Coo", "status": "active", "template": "assistant"})
        made = world.app.state.onboarding.ensure_builtin_routines(c)
    if made != [("assistant", "daily-sweep")]:
        raise RuntimeError(f"the Assistant's daily sweep was not made: {made}")
