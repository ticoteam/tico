"""Bookkeeper rehearsal, checks 1 and 2 (scripts/finance_bookkeeper_rehearsal.py): in-process against the built-in
Bookkeeper (backend/modules/finance/bookkeeper.py) and the instructions it ships (templates/catalog/finance-owner), its
system-bot guards and its rule refusal once a right is revoked. Synthetic fixtures."""

import uuid

from backend.modules.finance import bookkeeper as BK
from backend.modules.finance.finance import actions as FA
from backend.tests.helpers.bookkeeper import built, ensure
from backend.tests.helpers.mcp import call
from backend.tests.helpers.onboarding import draft, environment, machine, signed_in  # noqa: F401


def _token(api):
    """A run's token for bot:finance-owner, as a claimed job carries it: a computer enrolls, the bot is assigned to it,
    a person asks it something, and the computer claims the job (the same steps as test_api.setup_attempt, signed in
    as the owner of this environment)."""

    def post(path, body, token=None):
        headers = {"Idempotency-Key": str(uuid.uuid4())}
        headers["Authorization"] = "Bearer " + token if token else signed_in()["Authorization"]
        r = api.post("/api/v2/" + path, json=body, headers=headers)
        assert r.status_code == 200, r.text
        return r.json()

    code = post("enrollments", {"operator": "morgan"})["code"]
    run = post("runners/enroll", {"code": code, "label": "Rehearsal Mac", "platform": "test"})
    with api.app.state.store.read() as c:  # the built one is already on the first computer: move it to this one
        row = c.execute("SELECT generation FROM assignments WHERE bot=?", (BK.SLUG,)).fetchone()
    post(
        "bots/" + BK.SLUG + "/assignment",
        {"runner_id": run["runner_id"], "expected_generation": row["generation"] if row else 0},
    )
    post("runners/heartbeat", {"version": "test", "platform": "test", "readiness": {BK.SLUG: True}}, run["token"])
    post("chat/" + BK.SLUG, {"text": "Please summarize the current work."})
    return post("jobs/claim", {"bot": BK.SLUG, "start_places": True}, run["token"])["attempt"]["token"]


def _c1_archive_refused_as_a_system_bot(api, token):
    bot = api.get("/api/v2/bots/" + BK.SLUG, headers=signed_in()).json()
    body = {"expected_revision": bot.get("revision", 0), "successor": None, "revoke_agent": True}
    r = api.post("/api/v2/bots/" + BK.SLUG + "/archive", json=body, headers=signed_in())
    assert r.status_code == 409 and "system_bot" in r.text, r.text


def _c2_rule_create_is_refused_once_finance_rules_is_revoked(api, token):
    """The default Bookkeeper holds finance.rules and may propose a rule (turns test: needs_approval); without it a
    rule_create is refused before anything is written."""
    store = api.app.state.store
    with store.transaction() as c:
        owner = "human:" + api.app.state.auth.owner_id(c)
        assert (
            FA.act(c, owner, "right_revoke", {"teammate": BK.ACTOR, "right": "finance.rules"}, "revoke-rules").status
            == "committed"
        )
    err, out = call(
        api, "tico_finance_act", {"kind": "rule_create", "operation_id": "rule-1", "payload": {}}, token=token
    )
    assert out.get("status") == "denied" and "finance.rules" in out.get("reason", ""), out


def test_bookkeeper_rehearsal_setup_and_guards(environment):
    """One Bookkeeper, built and claimed once: archive is refused for a system bot, and rule_create is refused once
    finance.rules is revoked (the revoke runs last)."""
    api = built(environment)
    ensure(api)
    token = _token(api)
    _c1_archive_refused_as_a_system_bot(api, token)
    _c2_rule_create_is_refused_once_finance_rules_is_revoked(api, token)
