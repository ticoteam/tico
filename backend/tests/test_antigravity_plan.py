"""An Antigravity plan in Settings > Providers: Connect only (never pasted), a person's pool, and, when no online
computer has agy, one computer turned on to install it while the page asks again."""

import json

import pytest

from backend import agent_subscriptions as AS
from backend import cloud_machines as CM
from backend import model_login as ML
from backend.store import H
from backend.tests.helpers.api import assign, claim, get, headers, post, runner
from backend.tests.helpers.cloud_machines import cloud  # noqa: F401 - fixture
from backend.tests.helpers.credentials import setup
from backend.tests.helpers.model_subscriptions import company, on, pick

# A runner that ran agy headless (0.6.250 to 0.6.253) reports antigravity_plan_v1 too, and gets no plan.
OLD = [
    "model_subscriptions_v1",
    "model_sign_out_v1",
    "model_connect_v1",
    "attempt_credentials_v1",
    "antigravity_plan_v1",
]
CAPS = [*OLD, "antigravity_acp_v1"]
VALUE = json.dumps(
    {"token": {"access_token": "ya29.synthetic-access-token-0123456789", "expiry": "2099-01-01T00:00:00Z"}}
)
LINK = (
    "https://accounts.google.com/o/oauth2/auth?redirect_uri=https%3A%2F%2Fantigravity.google%2Foauth-callback"
    "&state=s1&response_type=code&scope=email%20profile%20https://www.googleapis.com/auth/cloud-platform"
)
# Where Google sends the person back, as the address bar shows it.
ENDED = (
    "https://antigravity.google/oauth-callback?state=s1&code=4/0Ab-x_y"
    "&scope=email%20profile%20https://www.googleapis.com/auth/cloud-platform%20openid&authuser=0&prompt=consent"
)
START = {"kind": "antigravity_login"}


def beat(api, m, installed=False, state="idle", harness=True, caps=CAPS, version="1.5.15", managed=True, bots=None):
    """The computer checks in: agy installed or not, and its install's state (`harness` False: a runner too old to
    know Antigravity; `caps` OLD: one that knows it but not its plans)."""
    readiness = {
        "schema_version": 1,
        "runtimes": {"antigravity": {"installed": installed, "authenticated": "missing"}},
        "bots": bots or {},
    }
    if harness:
        readiness["harnesses"] = {
            "antigravity": {
                "name": "Antigravity",
                "runtime": "antigravity",
                "installed": installed,
                "version": version if installed else "",
                "managed": installed and managed,
                "source": ("tools" if managed else "path") if installed else "",
                "pinned": False,
                "pin": "",
                "authenticated": "missing",
                "update_available": False,
                "latest": "",
                "wanted": False,
                "state": state,
                "detail": "",
            }
        }
    body = {"version": "test", "platform": "test", "capabilities": caps, "readiness": readiness}
    post(api, "runners/heartbeat", body, token=m["token"])


def computer(api, label, operator="ana", enrolled="2026-11-01T00:00:00Z", **kw):
    m = runner(api, operator=operator, label=label)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE runners SET created_at=? WHERE id=?", (enrolled, m["runner_id"]))
    beat(api, m, **kw)
    return m


def chosen(api):
    with api.app.state.store.read() as c:
        return [tuple(r) for r in c.execute("SELECT runner_id,harness,enabled FROM runner_harness_choices")]


def connect(api, who="ana-test", expected=200):
    return post(api, "model-subscriptions/connect", START, who, expected=expected)


def test_an_antigravity_plan_connects_on_a_computer_with_agy_never_by_paste_and_joins_its_owners_pool(api):
    setup(api)
    company(api)
    assert "antigravity" in ML.CONNECT_RUNTIMES
    m = computer(api, "Ana Mac", installed=True)
    listed = get(api, "model-subscriptions")
    [kind] = [k for k in listed["kinds"] if k["kind"] == "antigravity_login"]
    assert (kind["label"], kind["runtime"], kind["connect"], kind["paste"]) == (
        "Antigravity plan",
        "antigravity",
        True,
        False,
    )
    assert all(k["paste"] for k in listed["kinds"] if k["kind"] != "antigravity_login")
    assert listed["connect"] == ["antigravity_login"]
    login = connect(api)
    assert (login["runtime"], login["runner_id"], login["waking"]) == ("antigravity", m["runner_id"], False)
    # Only Google's sign-in page, sending the code back to Antigravity, is shown; anything else the computer says the
    # link is, is not.
    report = f"runner-logins/{login['id']}/report"
    for wrong in (
        "https://accounts.google.example/o/oauth2/auth?x=1",
        LINK.replace("antigravity.google", "evil.example"),
        LINK.replace("response_type=code", "response_type=token"),
        LINK + "&state=s2",
        "https://[accounts.google.com/o/oauth2/auth?state=s1",
    ):
        post(api, report, {"state": "waiting", "url": wrong}, m["token"])
        assert get(api, f"computers/{m['runner_id']}/logins/{login['id']}")["url"] == ""
    post(api, report, {"state": "waiting", "url": LINK}, m["token"])
    seen = get(api, f"computers/{m['runner_id']}/logins/{login['id']}")
    assert seen["url"] == LINK and seen["accepts_code"]
    # The page Google ends on may be pasted whole, as agy takes it, when it answers this sign-in: one code, its state.
    code = f"computers/{m['runner_id']}/logins/{login['id']}/code"
    for wrong in (
        ENDED.replace("antigravity.google", "evil.example"),
        ENDED.replace("state=s1", "state=s2"),
        ENDED.replace("state=s1&", ""),
        ENDED + "&code=4/other",
        ENDED.replace("code=4/0Ab-x_y", "code="),
        "https://[antigravity.google/oauth-callback?state=s1&code=4/x",
    ):
        post(api, code, {"code": wrong}, expected=422)
    # Google saying the person said no is refused, and the sign-in still takes the next try.
    denied = post(
        api, code, {"code": "https://antigravity.google/oauth-callback?error=access_denied&state=s1"}, expected=422
    )
    assert denied["error"]["code"] == "denied"
    post(api, code, {"code": ENDED})
    assert post(api, f"runner-logins/{login['id']}/subscription", {"value": VALUE}, m["token"])["state"] == "done"
    [saved] = get(api, "model-subscriptions")["subscriptions"]
    assert (saved["kind"], saved["label"], saved["name"], saved["preview"]) == (
        "antigravity_login",
        "Antigravity plan",
        "Ana's Antigravity plan",
        "Google sign-in",
    )
    with api.app.state.store.read() as c:
        providers = json.loads(c.execute("SELECT value FROM registry_metadata WHERE key='providers'").fetchone()[0])
    assert "google" in providers["enabled"]  # an admin's plan turns its provider on
    # A plan's person pool takes Antigravity turns, as for Claude and ChatGPT.
    pick(api, "ops", "antigravity", person="human:ana")
    # A value sent any other way than Connect, even a well-formed one, never makes or replaces one: agy did not check it.
    refused = post(api, "model-subscriptions", {"kind": "antigravity_login", "secret": VALUE}, expected=422)
    assert refused["error"]["detail"] == "Use Connect for this plan"
    post(api, f"model-subscriptions/{saved['id']}", {"secret": VALUE}, expected=422)
    assert len(get(api, "model-subscriptions")["subscriptions"]) == 1


def test_with_no_computer_that_has_agy_the_owner_turns_one_on_once_and_everyone_waits_for_it(api):
    setup(api)
    company(api)
    mac = computer(api, "Ana Mac")
    computer(api, "Ben Mac", operator="ben")  # not the company owner's: never asked to install
    old = computer(api, "Old Mac", harness=False)  # too old to know Antigravity
    # A teammate before any install is told who can start it, and nothing is written.
    asked = connect(api, "ben-test")
    assert (asked["id"], asked["waking"], asked["message"]) == (
        "",
        False,
        "Ask the owner to press Connect for Antigravity once, to install it.",
    )
    assert chosen(api) == []
    # The owner's first press turns agy on for their computer; asking again writes nothing more.
    for _ in range(3):
        asked = connect(api)
        assert (asked["id"], asked["waking"], asked["message"]) == ("", True, "Installing Antigravity on Ana Mac.")
    assert chosen(api) == [(mac["runner_id"], "antigravity", 1)]
    assert old["runner_id"] not in [r for r, _, _ in chosen(api)]
    # A teammate during that install waits too.
    assert connect(api, "ben-test")["waking"] is True
    # Once agy is there, the next ask queues the sign-in as usual.
    beat(api, mac, installed=True)
    login = connect(api)
    assert login["id"] and login["runner_id"] == mac["runner_id"]
    # A Claude plan with no computer for its CLI installs nothing: today's answer, Paste offered.
    reply = post(api, "model-subscriptions/connect", {"kind": "claude_token"}, expected=409)
    assert reply["error"]["code"] == "offline" and "Paste instead" in reply["error"]["detail"]
    assert chosen(api) == [(mac["runner_id"], "antigravity", 1)]


def test_the_install_target_stays_put_whatever_the_heartbeats_and_a_failed_one_gives_way(api):
    setup(api)
    company(api)
    a = computer(api, "A", enrolled="2026-11-01T00:00:00Z")
    b = computer(api, "B", enrolled="2026-11-02T00:00:00Z")
    assert connect(api)["message"] == "Installing Antigravity on A."
    for m in (b, a, b):  # heartbeat order flips between asks
        beat(api, m)
        assert connect(api)["message"] == "Installing Antigravity on A."
    assert chosen(api) == [(a["runner_id"], "antigravity", 1)]
    # A's install failed: B, healthy, is turned on and becomes the target.
    beat(api, a, state="failed")
    assert connect(api)["message"] == "Installing Antigravity on B."
    assert sorted(chosen(api)) == sorted([(a["runner_id"], "antigravity", 1), (b["runner_id"], "antigravity", 1)])
    # B installing, A's backoff over (On and idle): B, installing, stays the target.
    beat(api, b, state="installing")
    beat(api, a)
    assert connect(api)["message"] == "Installing Antigravity on B."
    # Both On and idle: the one enrolled first.
    beat(api, b)
    assert connect(api)["message"] == "Installing Antigravity on A."


def test_a_failed_install_says_so_and_writes_nothing(api):
    setup(api)
    company(api)
    computer(api, "Ana Mac", state="failed")
    before = chosen(api)
    asked = connect(api)
    assert (asked["waking"], asked["message"]) == (False, "Antigravity couldn't install on Ana Mac; Tico will retry.")
    assert chosen(api) == before == []


def test_an_install_a_bot_started_is_waited_for_by_anyone_with_no_choice_written(api):
    setup(api)
    company(api)
    computer(api, "Ana Mac", state="installing")
    for who in ("ben-test", "ana-test"):
        asked = connect(api, who)
        assert (asked["waking"], asked["message"]) == (True, "Installing Antigravity on Ana Mac.")
    assert chosen(api) == []


def test_an_online_owner_mac_installs_and_the_sleeping_cloud_computer_stays_asleep(cloud):  # noqa: F811
    setup(cloud.api)
    company(cloud.api)
    computer(cloud.api, "Ana Mac")
    assert connect(cloud.api)["message"] == "Installing Antigravity on Ana Mac."
    assert cloud.tick() == []  # no machine made or started for it
    with cloud.store.read() as c:
        assert CM._signin_asked(c, CM.now()) is None


def test_the_shared_cloud_computer_installing_stays_wanted_while_the_page_asks(cloud):  # noqa: F811
    setup(cloud.api)
    company(cloud.api)
    with cloud.store.transaction() as c:
        CM.ensure_shared(c)
    vm = computer(cloud.api, "boat-vm", operator="ben")
    with cloud.store.transaction() as c:
        CM.save(c, CM.SHARED, runner_id=vm["runner_id"])
    first = cloud.at[0]
    for _ in range(4):  # longer than SIGNIN_ASK in all, asked every 30 s
        assert connect(cloud.api)["message"] == "Installing Antigravity on boat-vm."
        with cloud.store.read() as c:
            want = CM._signin_asked(c, CM.now())
        assert want == {"since": first, "seen": cloud.at[0]}
        cloud.at[0] += 30
    # The page closed: SIGNIN_ASK later the want is over.
    cloud.at[0] += CM.SIGNIN_ASK
    with cloud.store.read() as c:
        assert CM._signin_asked(c, CM.now()) is None


def test_no_install_target_offers_no_paste_for_antigravity(api):
    setup(api)
    company(api)
    computer(api, "Old Mac", harness=False)
    reply = post(api, "model-subscriptions/connect", START, expected=409)
    assert reply["error"]["code"] == "offline" and "Paste" not in reply["error"]["detail"]
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM model_logins").fetchone()[0] == 0


def test_a_runner_that_knows_antigravity_but_not_its_plans_never_signs_in_installs_or_runs_one(api):
    setup(api)
    company(api)
    old = computer(api, "Old Mac", installed=True, caps=OLD)  # agy there, but too old for a plan
    gone = computer(api, "Old Linux", operator="ana", caps=OLD)  # the owner's, with no agy: never asked to install
    reply = connect(api, expected=409)
    assert reply["error"]["code"] == "offline"
    assert chosen(api) == []
    new = computer(api, "New Mac", installed=True)
    login = connect(api)
    assert login["runner_id"] == new["runner_id"]
    post(api, f"runner-logins/{login['id']}/report", {"state": "waiting", "url": LINK}, new["token"])
    post(api, f"computers/{new['runner_id']}/logins/{login['id']}/code", {"code": ENDED})
    post(api, f"runner-logins/{login['id']}/subscription", {"value": VALUE}, new["token"])
    [plan] = get(api, "model-subscriptions")["subscriptions"]
    pick(api, "ops", "antigravity", person="human:ana")
    config = {"runtime": "antigravity", "model": ""}
    with api.app.state.store.transaction() as c:
        rows = {
            m["runner_id"]: c.execute("SELECT * FROM runners_with_state WHERE id=?", (m["runner_id"],)).fetchone()
            for m in (old, gone, new)
        }
        assert AS.for_runner(c, rows[new["runner_id"]], "ops", config).subscription["id"] == plan["id"]
        for m in (old, gone):
            payment = AS.for_runner(c, rows[m["runner_id"]], "ops", config)
            assert payment.subscription is None and payment.update


def test_an_agy_older_than_tico_runs_neither_signs_a_plan_in_nor_runs_its_turns(api):
    setup(api)
    company(api)
    # The owner's own agy, older than the manifest's minimum: Tico does not replace it, and says so.
    old = computer(api, "Ana Mac", installed=True, version="1.5.0", managed=False)
    asked = connect(api)
    assert (asked["id"], asked["waking"], asked["message"]) == (
        "",
        False,
        "Update Antigravity on Ana Mac to 1.5.15 or later.",
    )
    assert chosen(api) == []
    # Another of the owner's computers, with no agy, is where it installs instead.
    spare = computer(api, "Spare Mac", enrolled="2026-11-03T00:00:00Z")
    asked = connect(api)
    assert (asked["waking"], asked["message"]) == (True, "Installing Antigravity on Spare Mac.")
    assert chosen(api) == [(spare["runner_id"], "antigravity", 1)]
    new = computer(api, "New Mac", installed=True, enrolled="2026-11-02T00:00:00Z")
    login = connect(api)
    assert login["runner_id"] == new["runner_id"]
    post(api, f"runner-logins/{login['id']}/report", {"state": "waiting", "url": LINK}, new["token"])
    post(api, f"computers/{new['runner_id']}/logins/{login['id']}/code", {"code": ENDED})
    post(api, f"runner-logins/{login['id']}/subscription", {"value": VALUE}, new["token"])
    pick(api, "ops", "antigravity", person="human:ana")
    with api.app.state.store.transaction() as c:
        row = c.execute("SELECT * FROM runners_with_state WHERE id=?", (old["runner_id"],)).fetchone()
        payment = AS.for_runner(c, row, "ops", {"runtime": "antigravity", "model": ""})
    assert payment.subscription is None and payment.update
    assert payment.reason == "Update Antigravity on Ana Mac"


def test_status_reads_a_bot_ready_through_its_plan_sign_in_on_a_computer_that_runs_agy(api):
    # Production 500 on /api/v2/assistant (v0.6.271): a bot the computer reads as ready only because a plan signs its
    # runtime in has its plans read again (views._lapsed_plan), and the Antigravity plan's CLI check reads the
    # computer's readiness report (model_subscriptions.cli_current), which the computer's row given there lacked.
    setup(api)
    company(api, enabled=("anthropic", "openai", "google"))
    new = computer(api, "New Mac", installed=True)
    login = connect(api)
    post(api, f"runner-logins/{login['id']}/report", {"state": "waiting", "url": LINK}, new["token"])
    post(api, f"computers/{new['runner_id']}/logins/{login['id']}/code", {"code": ENDED})
    post(api, f"runner-logins/{login['id']}/subscription", {"value": VALUE}, new["token"])
    on(api, "ops", "antigravity", "gemini-4-neon")
    pick(api, "ops", "antigravity", person="human:ana")
    assign(api, new, "ops")
    with api.app.state.store.read() as c:
        bot_id = H.resolve_bot(c, "ops")["id"]
    readiness = {
        "schema_version": 1,
        "runtimes": {"antigravity": {"installed": True, "authenticated": "missing"}},
        "harnesses": {"antigravity": {"runtime": "antigravity", "installed": True, "version": "1.5.15"}},
        "bots": {
            bot_id: {
                "ready": True,
                "runtime": "antigravity",
                "sign_in": "ready",
                "problems": [],
                "repository_present": True,
                "configuration_valid": True,
            }
        },
    }
    body = {"version": "test", "platform": "test", "capabilities": CAPS, "readiness": readiness}
    post(api, "runners/heartbeat", body, token=new["token"])
    reply = api.get("/api/status", headers=headers("ana-test"))
    assert reply.status_code == 200, reply.text
    assert not any("sign-in needed" in str(issue) for issue in reply.json()["health_issues"])


@pytest.mark.parametrize("spare_outcome", ["absent", "works", "revoked", "verify"])
def test_account_verification_holds_the_same_task_only_without_a_spare(api, spare_outcome):
    setup(api)
    company(api, enabled=("anthropic", "openai", "google"))
    m = computer(api, "Ana Mac", installed=True)
    on(api, "ops", "antigravity", "gemini-4-neon")
    assign(api, m, "ops")
    beat(api, m, installed=True, bots={"ops": {"runtime": "antigravity", "ready": True}})

    def save_plan(value):
        login = connect(api)
        report = f"runner-logins/{login['id']}"
        post(api, f"{report}/report", {"state": "waiting", "url": LINK}, m["token"])
        post(api, f"computers/{m['runner_id']}/logins/{login['id']}/code", {"code": ENDED})
        post(api, f"{report}/subscription", {"value": value}, m["token"])

    save_plan(VALUE)
    [original] = get(api, "model-subscriptions")["subscriptions"]
    sid = original["id"]
    if spare_outcome != "absent":
        save_plan(VALUE.replace("synthetic-access-token", "synthetic-spare-token"))
        [spare] = [s["id"] for s in get(api, "model-subscriptions")["subscriptions"] if s["id"] != sid]
    pick(api, "ops", "antigravity", sid)
    task = post(api, "tasks", {"owner": "ops", "title": "Check the Acme quote"})
    sent = post(api, f"tasks/{task['id']}/comments", {"text": "Summarize the quote.", "to": "bot:ops"})["comment"]
    turn = claim(api, m)
    assert turn["task"]["id"] == task["id"]
    assert turn["attempt_credential"]["id"] == sid
    verify_url = "https://accounts.google.com/signin/continue"

    def refuse(attempt, *, verify):
        aid = attempt["id"]
        reason = "OAuth token was revoked"
        post(api, f"attempts/{aid}/started", {"thread_id": "verify"}, m["token"])
        if verify:
            reason = (
                "Authentication required: verify the Google account Antigravity signs in with (VALIDATION_REQUIRED)"
            )
            post(
                api,
                f"attempts/{aid}/events",
                {"events": [{"seq": 1, "kind": "error", "payload": {"error": reason, "verify_url": verify_url}}]},
                m["token"],
            )
        post(
            api,
            f"attempts/{aid}/complete",
            {
                "outcome": "failed",
                "last_seq": int(verify),
                "auth_rejected": {"runtime": "antigravity", "reason": reason},
            },
            m["token"],
        )

    def notice_states():
        with api.app.state.store.read() as c:
            return [
                row[0]
                for row in c.execute(
                    "SELECT json_extract(refs,'$.start_failure.state') FROM messages WHERE recipient_id='human:ana' "
                    "AND in_reply_to=? AND json_extract(refs,'$.start_failure') IS NOT NULL ORDER BY rowid",
                    (sent["id"],),
                )
            ]

    def assert_verification_card(plan):
        with api.app.state.store.read() as c:
            card = c.execute("SELECT * FROM task_reconnects WHERE task_id=?", (task["id"],)).fetchone()
            assert (card["key"], card["person"], card["fixed_at"]) == (f"verify:subscription:{plan}", "human:ana", None)
            assert json.loads(card["fix"])["url"] == verify_url

    refuse(turn, verify=spare_outcome != "verify")
    assert {s["id"]: s["status"] for s in get(api, "model-subscriptions")["subscriptions"]}[sid] == "needs_reconnect"
    if spare_outcome != "verify":
        assert_verification_card(sid)
    assert notice_states() == ["auth_verify_wait" if spare_outcome == "absent" else "auth_spare_queued"]
    retry = claim(api, m)
    if spare_outcome != "absent":
        assert retry["job_id"] == turn["job_id"] and retry["task"]["id"] == task["id"]
        assert retry["attempt_credential"]["id"] == spare
        if spare_outcome != "works":
            refuse(retry, verify=spare_outcome == "verify")
            assert_verification_card(spare if spare_outcome == "verify" else sid)
            assert notice_states() == ["auth_spare_queued", "auth_verify_wait"]
            assert claim(api, m) is None
            return
        post(api, f"attempts/{retry['id']}/started", {"thread_id": "spare"}, m["token"])
        post(api, f"attempts/{retry['id']}/complete", {"outcome": "completed", "last_seq": 0}, m["token"])
        with api.app.state.store.read() as c:
            assert (
                c.execute("SELECT fixed_at FROM task_reconnects WHERE task_id=?", (task["id"],)).fetchone()[0] is None
            )
    else:
        assert retry is None
        # A fresh sign-in makes the original plan payable, and the task still waits for the owner's reply.
        with api.app.state.store.transaction() as c:
            c.execute("UPDATE model_subscriptions SET status='working' WHERE id=?", (sid,))
        assert claim(api, m) is None
        post(api, f"tasks/{task['id']}/comments", {"text": "Verified it", "to": "bot:ops"})
        retry = claim(api, m)
        assert retry["job_id"] == turn["job_id"] and retry["attempt_credential"]["id"] == sid


def test_connect_signs_in_on_the_agy_tico_installed_before_a_hand_installed_one(api):
    setup(api)
    company(api)
    own = computer(api, "Ana Mac", installed=True, managed=False)
    tico = computer(api, "Ana Linux", installed=True)
    beat(api, own, installed=True, managed=False)  # seen last, enrolled first
    assert connect(api, "ben-test")["runner_id"] == tico["runner_id"]
    # Connect tries only the first: one signing in already gives way to an idle one, hand-installed or not.
    assert connect(api)["runner_id"] == own["runner_id"]


def test_connect_prefers_an_idle_computer_over_one_whose_antigravity_harness_is_updating(api):
    setup(api)
    company(api)
    idle = computer(api, "Shared 2", installed=True, state="idle")
    updating = computer(api, "Shared 1", installed=True, state="updating")
    beat(api, updating, installed=True, state="updating")  # seen more recently, but updating
    assert connect(api)["runner_id"] == idle["runner_id"]


def test_antigravity_plan_preview_reads_google_email_from_token_json(api):
    from backend import model_subscriptions as MS

    unified = json.dumps(
        {
            "token": {"access_token": "ya29.synthetic-unified-token", "expiry": "2099-01-01T00:00:00Z"},
            "unified": True,
            "auth_method": "consumer",
            "id_token_email": "ana@acme.example",
        }
    )
    _, preview = MS.checked("antigravity_login", unified)
    assert preview == "ana@acme.example"
    assert MS._plan_identity({"kind": "antigravity_login", "preview": preview}) == "ana@acme.example"

    legacy_no_email = json.dumps({"token": {"access_token": "ya29.synthetic-legacy-token"}})
    _, fallback = MS.checked("antigravity_login", legacy_no_email)
    assert fallback == "Google sign-in"
    assert MS._plan_identity({"kind": "antigravity_login", "preview": fallback}) == ""


def test_the_api_schema_names_every_plan_kind_and_runtime():
    from backend.api_schemas import model_subscriptions as schema
    from backend.model_subscriptions import KINDS, RUNTIMES

    assert schema._SUB_KIND["enum"] == list(KINDS)
    assert schema._RUNTIME["enum"] == list(RUNTIMES)


def test_plan_exit_owners_name_every_plan_kind():
    import re

    from backend import plan_exits
    from backend.model_subscriptions import POOL_KINDS

    assert re.findall(r"'([a-z_]+)'", plan_exits.PLAN_OWNERS) == list(POOL_KINDS)


def agy_plan(api, m, email, token_suffix):
    """An Antigravity plan connected on computer `m`, signed in as `email`: its id."""
    login = connect(api)
    post(api, f"runner-logins/{login['id']}/report", {"state": "waiting", "url": LINK}, m["token"])
    post(api, f"computers/{m['runner_id']}/logins/{login['id']}/code", {"code": ENDED})
    val = json.dumps(
        {
            "token": {"access_token": f"ya29.synthetic-{token_suffix}", "expiry": "2099-01-01T00:00:00Z"},
            "unified": True,
            "id_token_email": email,
        }
    )
    done = post(api, f"runner-logins/{login['id']}/subscription", {"value": val}, m["token"])
    assert done["state"] == "done"
    subs = get(api, "model-subscriptions")["subscriptions"]
    return next(s["id"] for s in subs if s["preview"] == email)


def test_a_held_plan_shows_the_weekly_reset_its_refusal_named_and_is_still_probed_after_30_minutes(api):
    # TIDY, Dec 18: agy refused a turn with "Individual quota reached ... Resets in 30h18m49s", which the runner hands
    # on as its reset stamp (hosts/antigravity.rs quota_failure). The row showed Tico's 30-minute retry as the reset.
    from datetime import timedelta

    from backend import login_holds

    setup(api)
    company(api, enabled=("anthropic", "openai", "google"))
    m = computer(api, "Shared cloud", installed=True, version="1.6.0")
    sid = agy_plan(api, m, "first@acme.example", "plan-one-0123456789")
    login = login_holds.subscription_login(sid)

    def usage():
        return next(s for s in get(api, "model-subscriptions")["subscriptions"] if s["id"] == sid)["usage"]

    def refused(ago):
        hit = H.parse_ts(H.now()) - ago
        stamp = (hit + timedelta(hours=30, minutes=18, seconds=49)).strftime("%Y-%m-%dT%H:%M:%SZ")
        notice = (
            "Antigravity usage limit: you have reached your Antigravity quota for this period (QUOTA_EXHAUSTED); "
            f"it resets at {stamp}"
        )
        with api.app.state.store.transaction() as c:
            login_holds.clear(c, "", login, "antigravity")
            reset = login_holds.reset_from_text(notice, hit)
            hold = login_holds.record(c, "", login, "antigravity", hit, reset, error=notice)
        assert hold["until"] == login_holds._iso(hit + timedelta(seconds=login_holds.MAX_HOLD_SECONDS))
        return H.parse_ts(stamp)

    # Just refused: held for Tico's 30 minutes, shown at its limit until the week resets.
    reset = refused(timedelta(0))
    shown = usage()
    assert shown["window"] == "week" and shown["used_pct"] == 100
    assert H.parse_ts(shown["resets_at"]) == reset == H.parse_ts(shown["quota_hold_until"])
    with api.app.state.store.read() as c:
        assert login_holds.holding(c, "", login, "antigravity") == "held"

    # 31 minutes on: the hold lets one probe turn try, and the row still says when the week resets.
    reset = refused(timedelta(minutes=31))
    with api.app.state.store.read() as c:
        assert login_holds.holding(c, "", login, "antigravity") is None
    shown = usage()
    assert shown["window"] == "week" and shown["used_pct"] == 100
    assert H.parse_ts(shown["resets_at"]) == reset and "quota_hold_until" not in shown


def test_antigravity_pool_rotates_on_runner_structured_429_and_401_but_not_on_503(api):
    from pathlib import Path

    from backend import login_holds

    fixtures = Path(__file__).resolve().parents[2] / "runner-rs" / "tests" / "fixtures" / "antigravity"
    quota_ev = next(e for e in json.loads((fixtures / "quota.expected.json").read_text()) if e["kind"] == "turn_failed")
    unauth_ev = next(e for e in json.loads((fixtures / "junk.expected.json").read_text()) if e["kind"] == "turn_failed")

    def complete_from_runner(m, attempt, ev):
        post(api, f"attempts/{attempt['id']}/started", {"thread_id": "t-" + attempt["id"]}, m["token"])
        payload = {k: v for k, v in ev.items() if k != "kind"}
        post(
            api,
            f"attempts/{attempt['id']}/events",
            {"events": [{"seq": 1, "kind": "error", "payload": payload}]},
            m["token"],
        )
        body = {"outcome": "failed", "last_seq": 1, "limited": bool(ev.get("limit")), "text": ""}
        if "class" in ev:
            body["failure"] = {
                "kind": ev["class"],
                "code": ev.get("code"),
                "retryable": ev.get("retryable"),
                "capacity": bool(ev.get("capacity")),
            }
        post(api, f"attempts/{attempt['id']}/complete", body, m["token"])

    setup(api)
    company(api, enabled=("anthropic", "openai", "google"))
    m = computer(api, "Shared cloud", installed=True, version="1.5.31")
    on(api, "ops", "antigravity", "gemini-4-neon")
    assign(api, m, "ops")
    beat(api, m, installed=True, version="1.5.31", bots={"ops": {"runtime": "antigravity", "ready": True}})

    plan1 = agy_plan(api, m, "first@acme.example", "plan-one-0123456789")
    plan2 = agy_plan(api, m, "second@acme.example", "plan-two-0123456789")
    plan3 = agy_plan(api, m, "third@acme.example", "plan-three-0123456789")
    pick(api, "ops", "antigravity", person="ana")

    # 1. A non-shared 503 error (no structured code) does NOT park plan1.
    post(api, "chat/ops", {"text": "First review."})
    first = claim(api, m)
    assert first and first["attempt_credential"]["id"] == plan1
    complete_from_runner(
        m,
        first,
        {
            "kind": "turn_failed",
            "error": "Antigravity stopped this turn: HTTP 503 UNAVAILABLE: The model is overloaded.",
            "limit": True,
        },
    )
    with api.app.state.store.read() as c:
        assert not login_holds.get(c, "", login_holds.subscription_login(plan1), "antigravity")

    # 2. Structured api_error_429 (from runner's quota fixture) holds plan1 and rotates immediately to plan2.
    post(api, "chat/ops", {"text": "Second review."})
    second = claim(api, m)
    assert second and second["attempt_credential"]["id"] == plan1
    complete_from_runner(m, second, quota_ev)
    with api.app.state.store.read() as c:
        hold1 = login_holds.get(c, "", login_holds.subscription_login(plan1), "antigravity")
        assert hold1 and hold1.get("until") > H.now()

    third = claim(api, m)
    assert third and third["job_id"] == second["job_id"]
    assert third["attempt_credential"]["id"] == plan2

    # 3. Structured api_error_401 (from runner's junk/fail_closed fixture) holds plan2 and rotates immediately to plan3.
    complete_from_runner(m, third, unauth_ev)
    with api.app.state.store.read() as c:
        hold2 = login_holds.get(c, "", login_holds.subscription_login(plan2), "antigravity")
        assert hold2 and hold2.get("until") > H.now()

    fourth = claim(api, m)
    assert fourth and fourth["job_id"] == second["job_id"]
    assert fourth["attempt_credential"]["id"] == plan3


def test_connect_skips_memory_held_and_failed_readiness_computers(api):
    setup(api)
    company(api)
    # Healthy unmanaged Mac (normally sorts after managed Linux Docker runners).
    mac = computer(api, "Ana Mac", installed=True, managed=False)
    # Managed pool box pegged at 99.9% RAM (and another whose agy readiness check timed out).
    oom_pool = computer(api, "aws-pool-oom", installed=True, managed=True)
    timed_out = computer(api, "aws-pool-timeout", installed=True, managed=True)
    with api.app.state.store.transaction() as c:
        now = int(H.parse_ts(H.now()).timestamp())
        c.execute("UPDATE runners SET performance='on' WHERE id=?", (oom_pool["runner_id"],))
        c.execute(
            "INSERT INTO runner_load_samples(runner_id, created_at, sampled_at, cpu_pct, mem_used, mem_total, running_turns) "
            "VALUES(?, ?, ?, 5.0, 28985000000, 28991000000, 0)",
            (oom_pool["runner_id"], now, now),
        )
    # Mark timed_out's antigravity readiness authenticated as "failed".
    post(
        api,
        "runners/heartbeat",
        {
            "version": "test",
            "platform": "test",
            "capabilities": CAPS,
            "readiness": {
                "schema_version": 1,
                "runtimes": {"antigravity": {"installed": True, "authenticated": "failed"}},
                "harnesses": {
                    "antigravity": {
                        "name": "Antigravity",
                        "runtime": "antigravity",
                        "installed": True,
                        "version": "1.5.22",
                        "managed": True,
                        "source": "tools",
                        "pinned": False,
                        "pin": "",
                        "authenticated": "failed",
                        "update_available": False,
                        "latest": "",
                        "wanted": True,
                        "state": "idle",
                        "detail": "",
                    }
                },
                "bots": {},
            },
        },
        token=timed_out["token"],
    )
    login = connect(api)
    assert login["runner_id"] == mac["runner_id"]
