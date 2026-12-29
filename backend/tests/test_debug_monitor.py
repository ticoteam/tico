"""Tests for Settings > Status > Monitor read-only endpoints (backend/debug_monitor.py)."""

import json

from backend import debug_monitor, queue_refusals
from backend import hubdb as H
from backend import threads as T
from backend.tests.helpers.api import get, headers, setup_attempt  # noqa: F401


def test_monitor_requires_owner_or_admin(api):
    _, _, attempt = setup_attempt(api)
    for token in ("cara-test", attempt["token"]):
        for path in ("/api/v2/debug/activity", "/api/v2/debug/people", "/api/v2/debug/refusals"):
            assert api.get(path, headers=headers(token)).status_code == 403


def test_monitor_joins_carrier_path_and_classifies_statuses(api):
    store = api.app.state.store
    runner, msg, _ = setup_attempt(api)
    cid = msg["conversation_id"]
    now = H.now()

    with store.transaction() as c:
        # 1. Carrier-linked run with a soft LLM refusal reply + thumbs-down feedback.
        m_soft = H.new_id()
        carrier_soft = H.new_id()
        job_soft = H.new_id()
        att_soft = H.new_id()
        c.execute(
            "INSERT INTO messages(id, conversation_id, sender_id, recipient_id, kind, body, created_at, channel) "
            "VALUES(?, ?, 'human:ana', 'bot:ops', 'say', 'Pull Close CRM deals', ?, 'slack')",
            (m_soft, cid, H.shift(now, seconds=-30)),
        )
        c.execute(
            "INSERT INTO messages(id, conversation_id, sender_id, recipient_id, kind, body, created_at) "
            "VALUES(?, ?, 'human:ana', 'bot:ops', 'notice', 'wake', ?)",
            (carrier_soft, cid, H.shift(now, seconds=-30)),
        )
        c.execute(
            "INSERT OR REPLACE INTO message_deliveries(id, message_id, recipient, thread_id, root_id, mode, reason, cause, state, carrier_id, created_at, updated_at) "
            "VALUES(?, ?, 'bot:ops', ?, ?, 'steer', 'mention', 'human', 'delivered', ?, ?, ?)",
            (H.new_id(), m_soft, cid, cid, carrier_soft, H.shift(now, seconds=-30), H.shift(now, seconds=-30)),
        )
        c.execute(
            "INSERT INTO jobs(id, message_id, bot_id, state, created_at, attempt_id) VALUES(?, ?, 'ops', 'completed', ?, ?)",
            (job_soft, carrier_soft, H.shift(now, seconds=-30), att_soft),
        )
        runner_id = c.execute("SELECT id FROM runners LIMIT 1").fetchone()[0]
        c.execute(
            "INSERT INTO attempts(id, job_id, bot_id, runner_id, generation, token_hash, state, lease_until, "
            "created_at, started_at, finished_at, model, exit, writes, outcome, did_nothing) "
            "VALUES(?, ?, 'ops', ?, 1, ?, 'completed', ?, ?, ?, ?, 'claude-sonnet-5.5', 'completed', 0, 'ok', 0)",
            (
                att_soft,
                job_soft,
                runner_id,
                H.new_id(),
                now,
                H.shift(now, seconds=-29),
                H.shift(now, seconds=-29),
                H.shift(now, seconds=-25),
            ),
        )
        c.execute(
            "INSERT INTO messages(id, conversation_id, sender_id, recipient_id, kind, body, refs, created_at) "
            "VALUES(?, ?, 'bot:ops', 'human:ana', 'say', ?, ?, ?)",
            (
                H.new_id(),
                cid,
                "I don't have access to Close CRM right now, so I cannot check those deals.",
                json.dumps({"by_run": att_soft}),
                H.shift(now, seconds=-25),
            ),
        )
        c.execute(
            "INSERT INTO feedbacks(id, person_id, subject_type, subject_id, bot_id, attempt_id, rating, reason, created_at, updated_at) "
            "VALUES(?, 'human:ana', 'message', ?, 'ops', ?, 'down', 'You pulled deals yesterday', ?, ?)",
            (H.new_id(), m_soft, att_soft, now, now),
        )

        # 2. Failed tool call from attempt_diagnostics.failed_tools with a secret that must be scrubbed.
        m_tool = H.new_id()
        att_tool = H.new_id()
        c.execute(
            "INSERT INTO messages(id, conversation_id, sender_id, recipient_id, kind, body, created_at, channel) "
            "VALUES(?, ?, 'human:ana', 'bot:ops', 'say', 'Check QuickBooks invoices', ?, 'web')",
            (m_tool, cid, H.shift(now, seconds=-20)),
        )
        c.execute(
            "INSERT INTO attempts(id, bot_id, state, created_at, started_at, finished_at, model, exit, writes, did_nothing, message_id) "
            "VALUES(?, 'ops', 'completed', ?, ?, ?, 'claude-sonnet-5.5', 'completed', 0, 0, ?)",
            (att_tool, H.shift(now, seconds=-20), H.shift(now, seconds=-20), H.shift(now, seconds=-15), m_tool),
        )
        c.execute(
            "INSERT INTO attempt_diagnostics(attempt_id, failed_tools, failed_tools_at) VALUES(?, ?, ?)",
            (
                att_tool,
                json.dumps(
                    [
                        {
                            "item_id": "tc1",
                            "tool": "quickbooks",
                            "command": "GET /v3/query",
                            "exit_code": 401,
                            "output_tail": "Bearer sk-ant-secret12345678901234567890 failed",
                        }
                    ]
                ),
                H.shift(now, seconds=-15),
            ),
        )

        # 3. Hard refusal during a run + healthy completed run (exit='completed' must NOT be flagged as failed).
        m_ref = H.new_id()
        att_ref = H.new_id()
        c.execute(
            "INSERT INTO messages(id, conversation_id, sender_id, recipient_id, kind, body, created_at, channel) "
            "VALUES(?, ?, 'human:ana', 'bot:ops', 'say', 'Ask for approval', ?, 'ios')",
            (m_ref, cid, H.shift(now, seconds=-10)),
        )
        c.execute(
            "INSERT INTO attempts(id, bot_id, state, created_at, started_at, finished_at, model, exit, writes, did_nothing, message_id) "
            "VALUES(?, 'ops', 'completed', ?, ?, ?, 'claude-sonnet-5.5', 'completed', 0, 1, ?)",
            (att_ref, H.shift(now, seconds=-10), H.shift(now, seconds=-10), H.shift(now, seconds=-8), m_ref),
        )
        c.execute(
            "INSERT INTO refusals(id, created_at, actor, rule, detail, severity) VALUES(?, ?, 'bot:ops', 'task_rule', ?, 'warn')",
            (
                H.new_id(),
                H.shift(now, seconds=-9),
                json.dumps({"detail": "Missing choice options", "scope": "task:ask"}),
            ),
        )

        m_ok = H.new_id()
        att_ok = H.new_id()
        c.execute(
            "INSERT INTO messages(id, conversation_id, sender_id, recipient_id, kind, body, created_at, channel) "
            "VALUES(?, ?, 'human:ana', 'bot:ops', 'say', 'Summarize weekly notes', ?, 'web')",
            (m_ok, cid, H.shift(now, seconds=-5)),
        )
        c.execute(
            "INSERT INTO attempts(id, bot_id, state, created_at, started_at, finished_at, model, exit, writes, did_nothing, message_id) "
            "VALUES(?, 'ops', 'completed', ?, ?, ?, 'claude-sonnet-5.5', 'completed', 1, 0, ?)",
            (att_ok, H.shift(now, seconds=-5), H.shift(now, seconds=-5), H.shift(now, seconds=-3), m_ok),
        )
        c.execute(
            "INSERT INTO messages(id, conversation_id, sender_id, recipient_id, kind, body, refs, created_at) "
            "VALUES(?, ?, 'bot:ops', 'human:ana', 'say', 'Here is your weekly summary.', ?, ?)",
            (H.new_id(), cid, json.dumps({"by_run": att_ok}), H.shift(now, seconds=-3)),
        )

        # 4. Queued job with live queue_refusal.
        m_q = H.new_id()
        j_q = H.new_id()
        c.execute(
            "INSERT INTO messages(id, conversation_id, sender_id, recipient_id, kind, body, created_at, channel) "
            "VALUES(?, ?, 'human:ana', 'bot:ops', 'say', 'Run regression sweep', ?, 'web')",
            (m_q, cid, H.shift(now, seconds=-2)),
        )
        c.execute(
            "INSERT INTO jobs(id, message_id, bot_id, state, created_at) VALUES(?, ?, 'ops', 'queued', ?)",
            (j_q, m_q, H.shift(now, seconds=-2)),
        )
        c.execute(
            "INSERT OR REPLACE INTO registry_metadata(key, value) VALUES(?, ?)",
            (
                queue_refusals.KEY + "ops",
                json.dumps(
                    {"bot": "ops", "job": j_q, "reason": "usage_limit", "refused_since": H.shift(now, seconds=-2)}
                ),
            ),
        )

    page = get(api, "debug/activity?range=24h")
    by_msg = {item["message_id"]: item for item in page["items"]}
    assert by_msg[m_soft]["status"] == "soft_refusal"
    assert by_msg[m_soft]["is_refusal"] is True
    assert by_msg[m_tool]["status"] == "tool_error"
    assert by_msg[m_ref]["status"] == "hard_refusal"
    assert by_msg[m_ok]["status"] == "ok" and by_msg[m_ok]["is_issue"] is False
    assert by_msg[m_q]["status"] == "queue_refused"

    # Detail trace checks: soft refusal highlight, real FailedTool fields, secret scrubbed.
    soft_detail = get(api, f"debug/activity/{m_soft}:ops")
    assert "don't have access to Close CRM" in soft_detail["reply_highlight"]
    assert any("thumbs down" in s["text"] for s in soft_detail["steps"])

    tool_detail = get(api, f"debug/activity/{m_tool}:ops")
    assert "sk-ant-secret12345678901234567890" not in json.dumps(tool_detail)
    assert any(
        "quickbooks" in s["text"] and s["meta"] == "exit 401" and "failed" in s.get("error", "")
        for s in tool_detail["steps"]
    )

    # Filters: issues & refusals.
    only_issues = get(api, "debug/activity?range=24h&filter=issues")
    assert all(it["is_issue"] for it in only_issues["items"])
    assert m_ok not in {it["message_id"] for it in only_issues["items"]}

    only_refusals = get(api, "debug/activity?range=24h&filter=refusals")
    assert {m_soft, m_ref, m_q}.issubset({it["message_id"] for it in only_refusals["items"]})

    # People and Refusals tabs.
    people = get(api, "debug/people?range=24h")["people"]
    ana = next(p for p in people if p["person_id"] == "human:ana")
    assert ana["queries"] >= 5 and ana["issues"] >= 4 and ana["refusals"] >= 3

    refs = get(api, "debug/refusals?range=24h")["refusals"]
    kinds_rules = {(r["kind"], r["rule"]) for r in refs}
    assert ("hard", "task_rule") in kinds_rules
    assert ("soft", "soft:false_no_access") in kinds_rules
    assert ("queue", "queue:usage_limit") in kinds_rules


def test_monitor_enforces_per_reader_privacy_views(api):
    """Non-owner Admin sees only messages/refusals permitted by sql.connect (never another person's private DM or bot refusals)."""
    store = api.app.state.store
    with store.transaction() as c:
        dm = T.dm(c, "human:ana", ["bot:ops"])["id"]
        secret_msg = T.post(c, "human:ana", dm, "Private owner salary note for ops")
        c.execute(
            "INSERT INTO refusals(id, created_at, actor, rule, detail, severity) VALUES(?, ?, 'bot:ops', 'owner_only_rule', ?, 'warn')",
            (H.new_id(), H.now(), json.dumps({"detail": "Owner-only refusal detail"})),
        )

    # Owner Ana sees her DM and the bot refusal.
    ana_act = get(api, "debug/activity?range=24h")
    assert secret_msg["id"] in {it["message_id"] for it in ana_act["items"]}
    ana_refs = get(api, "debug/refusals?range=24h")["refusals"]
    assert any(r["rule"] == "owner_only_rule" for r in ana_refs)

    # Non-owner Admin Ben must NOT see Ana's private DM or another actor's refusal, and sees refusals_partial=True.
    ben_act = api.get("/api/v2/debug/activity?range=24h", headers=headers("ben-test"))
    assert ben_act.status_code == 200
    assert ben_act.json()["counts"]["refusals_partial"] is True
    assert secret_msg["id"] not in {it["message_id"] for it in ben_act.json()["items"]}
    assert api.get(f"/api/v2/debug/activity/{secret_msg['id']}:ops", headers=headers("ben-test")).status_code == 404

    ben_refs = api.get("/api/v2/debug/refusals?range=24h", headers=headers("ben-test"))
    assert ben_refs.status_code == 200
    assert ben_refs.json()["counts"]["refusals_partial"] is True
    assert not any(r["rule"] == "owner_only_rule" for r in ben_refs.json()["refusals"])


def test_monitor_reads_a_busy_day_in_as_many_statements_as_a_quiet_one(api, monkeypatch):
    """Each statement on the reader's views works out their access again, so more messages must not mean more of them."""
    store = api.app.state.store
    _, msg, _ = setup_attempt(api)
    opened = debug_monitor._open_reader_sql
    asked: list[str] = []

    def traced(*args):
        conn, deadline, seconds = opened(*args)
        conn.set_trace_callback(asked.append)
        return conn, deadline, seconds

    monkeypatch.setattr(debug_monitor, "_open_reader_sql", traced)

    def ask(count: int) -> tuple[int, int]:
        with store.transaction() as c:
            for n in range(count):
                message, attempt, at = H.new_id(), H.new_id(), H.shift(H.now(), seconds=-n)
                c.execute(
                    "INSERT INTO messages(id, conversation_id, sender_id, recipient_id, kind, body, created_at, channel) "
                    "VALUES(?, ?, 'human:ana', 'bot:ops', 'say', 'Check the invoices', ?, 'web')",
                    (message, msg["conversation_id"], at),
                )
                c.execute(
                    "INSERT INTO attempts(id, bot_id, state, created_at, started_at, finished_at, exit, message_id) "
                    "VALUES(?, 'ops', 'completed', ?, ?, ?, 'completed', ?)",
                    (attempt, at, at, at, message),
                )
                c.execute(
                    "INSERT INTO messages(id, conversation_id, sender_id, recipient_id, kind, body, refs, created_at) "
                    "VALUES(?, ?, 'bot:ops', 'human:ana', 'say', 'Checked.', ?, ?)",
                    (H.new_id(), msg["conversation_id"], json.dumps({"by_run": attempt}), at),
                )
        asked.clear()
        counts = get(api, "debug/people?range=24h")["counts"]
        return len([q for q in asked if not q.startswith("--")]), counts["activity"]

    quiet, few = ask(3)
    busy, many = ask(450)
    assert many == few + 450
    assert quiet and busy == quiet


def test_monitor_gates_raw_tool_output_and_keeps_user_retry_in_detail(api):
    """Non-owner Admin gets tool_error metadata without raw command/output_tail; User Retry persists on detail."""
    store = api.app.state.store
    now = H.now()
    with store.transaction() as c:
        th = T.create(c, "human:ana", title="Shared ops check", audience="company")["id"]
        m_tool = T.post(c, "human:ana", th, "@ops check the failing integration")["id"]
        att_tool = H.new_id()
        c.execute(
            "INSERT INTO attempts(id, bot_id, state, created_at, started_at, finished_at, model, exit, writes, did_nothing, message_id) "
            "VALUES(?, 'ops', 'completed', ?, ?, ?, 'claude-sonnet-5.5', 'completed', 0, 0, ?)",
            (att_tool, H.shift(now, seconds=-40), H.shift(now, seconds=-40), H.shift(now, seconds=-35), m_tool),
        )
        c.execute(
            "INSERT INTO attempt_diagnostics(attempt_id, failed_tools, failed_tools_at) VALUES(?, ?, ?)",
            (
                att_tool,
                json.dumps(
                    [
                        {
                            "item_id": "t1",
                            "tool": "shell",
                            "command": "cat /private/export.csv",
                            "exit_code": 2,
                            "output_tail": "RAW-DIAGNOSTIC-ONLY-FOR-OWNER",
                        }
                    ]
                ),
                H.shift(now, seconds=-35),
            ),
        )
        m_first = H.new_id()
        m_retry = H.new_id()
        att_retry = H.new_id()
        c.execute(
            "INSERT INTO messages(id, conversation_id, sender_id, recipient_id, kind, body, created_at, channel) "
            "VALUES(?, ?, 'human:ana', 'bot:ops', 'say', 'Update the deck', ?, 'web')",
            (m_first, th, H.shift(now, seconds=-25)),
        )
        c.execute(
            "INSERT INTO messages(id, conversation_id, sender_id, recipient_id, kind, body, created_at, channel) "
            "VALUES(?, ?, 'human:ana', 'bot:ops', 'say', 'No, I meant update the existing deck', ?, 'web')",
            (m_retry, th, H.shift(now, seconds=-10)),
        )
        c.execute(
            "INSERT INTO attempts(id, bot_id, state, created_at, started_at, finished_at, model, exit, writes, did_nothing, message_id) "
            "VALUES(?, 'ops', 'completed', ?, ?, ?, 'claude-sonnet-5.5', 'completed', 1, 0, ?)",
            (att_retry, H.shift(now, seconds=-10), H.shift(now, seconds=-10), H.shift(now, seconds=-8), m_retry),
        )
        c.execute(
            "INSERT INTO messages(id, conversation_id, sender_id, recipient_id, kind, body, refs, created_at) "
            "VALUES(?, ?, 'bot:ops', 'human:ana', 'say', 'Updated the existing deck.', ?, ?)",
            (H.new_id(), th, json.dumps({"turn_id": att_retry}), H.shift(now, seconds=-8)),
        )

    owner_tool = get(api, f"debug/activity/{m_tool}:ops")
    assert owner_tool["status"] == "tool_error"
    assert "RAW-DIAGNOSTIC-ONLY-FOR-OWNER" in json.dumps(owner_tool)

    admin_tool = api.get(f"/api/v2/debug/activity/{m_tool}:ops", headers=headers("ben-test"))
    assert admin_tool.status_code == 200
    body = admin_tool.json()
    assert body["status"] == "tool_error"
    assert "RAW-DIAGNOSTIC-ONLY-FOR-OWNER" not in json.dumps(body)
    assert "/private/export.csv" not in json.dumps(body)
    assert any(s["meta"] == "exit 2" for s in body["steps"])

    retry_detail = get(api, f"debug/activity/{m_retry}:ops")
    assert retry_detail["status"] == "user_retry"
    assert any("Correction cue" in s["text"] for s in retry_detail["steps"])


def test_monitor_v1_1_digest_surfaces_models_names_and_recovered_bash(api):
    """Digest writes=0 stays ok, refs.via surfaces Slack, JSON models unpack, human refusals show names,
    and recovered plain Bash retries don't flag tool_error while blocked Bash and MCP errors do."""
    store = api.app.state.store
    now = H.now()
    with store.transaction() as c:
        th = T.create(c, "human:ana", title="Slack bridge", audience="company")["id"]

        # 1. Digest message via Slack with writes=0 / did_nothing=1 -> ok (not silent) + Slack surface + bot-own-model JSON prefers handed_model.
        m_digest = H.new_id()
        att_digest = H.new_id()
        c.execute(
            "INSERT INTO messages(id, conversation_id, sender_id, recipient_id, kind, body, created_at, channel, refs) "
            "VALUES(?, ?, 'human:ana', 'bot:ops', 'say', 'Leaving for the day!', ?, 'web', ?)",
            (m_digest, th, H.shift(now, seconds=-50), json.dumps({"via": "slack"})),
        )
        c.execute(
            "INSERT OR REPLACE INTO message_deliveries(id, message_id, recipient, root_id, mode, state, reason, created_at, updated_at) "
            "VALUES(?, ?, 'bot:ops', ?, 'digest', 'delivered', 'digest', ?, ?)",
            (H.new_id(), m_digest, th, H.shift(now, seconds=-50), H.shift(now, seconds=-50)),
        )
        c.execute(
            "INSERT INTO attempts(id, bot_id, state, created_at, started_at, finished_at, model, handed_model, exit, writes, did_nothing, message_id) "
            "VALUES(?, 'ops', 'completed', ?, ?, ?, ?, 'claude-opus-5-5', 'completed', 0, 1, ?)",
            (
                att_digest,
                H.shift(now, seconds=-49),
                H.shift(now, seconds=-49),
                H.shift(now, seconds=-45),
                json.dumps({"source": "task", "asked": {"model": "", "reasoning_effort": "medium"}}),
                m_digest,
            ),
        )

        # 2. Non-digest writes=0 / did_nothing=1 with internal via="botops" + fallback decision record -> stays Web, flags silent, shows ran model.
        m_silent = H.new_id()
        att_silent = H.new_id()
        c.execute(
            "INSERT INTO messages(id, conversation_id, sender_id, recipient_id, kind, body, created_at, channel, refs) "
            "VALUES(?, ?, 'human:ana', 'bot:ops', 'say', 'Check status please', ?, 'web', ?)",
            (m_silent, th, H.shift(now, seconds=-40), json.dumps({"via": "botops"})),
        )
        c.execute(
            "INSERT OR REPLACE INTO message_deliveries(id, message_id, recipient, root_id, mode, state, reason, created_at, updated_at) "
            "VALUES(?, ?, 'bot:ops', ?, 'queue', 'delivered', 'mention', ?, ?)",
            (H.new_id(), m_silent, th, H.shift(now, seconds=-40), H.shift(now, seconds=-40)),
        )
        c.execute(
            "INSERT INTO attempts(id, bot_id, state, created_at, started_at, finished_at, model, handed_model, exit, writes, did_nothing, message_id) "
            "VALUES(?, 'ops', 'completed', ?, ?, ?, ?, 'gemini-4-neon', 'completed', 0, 1, ?)",
            (
                att_silent,
                H.shift(now, seconds=-39),
                H.shift(now, seconds=-39),
                H.shift(now, seconds=-35),
                json.dumps(
                    {
                        "source": "fallback",
                        "asked": {"model": "claude-opus-5-5"},
                        "ran": "gemini-4-neon (medium)",
                        "ran_model": {"model": "gemini-4-neon"},
                    }
                ),
                m_silent,
            ),
        )

        # 3. Recovered plain shell retry (Codex exec_command) where bot posted a reply -> ok (step is warn, not bad).
        m_recovered = H.new_id()
        att_recovered = H.new_id()
        c.execute(
            "INSERT INTO messages(id, conversation_id, sender_id, recipient_id, kind, body, created_at, channel) "
            "VALUES(?, ?, 'human:ana', 'bot:ops', 'say', 'Check metrics', ?, 'web')",
            (m_recovered, th, H.shift(now, seconds=-30)),
        )
        c.execute(
            "INSERT INTO attempts(id, bot_id, state, created_at, started_at, finished_at, model, exit, writes, did_nothing, message_id) "
            "VALUES(?, 'ops', 'completed', ?, ?, ?, 'claude-opus-5-5', 'completed', 1, 0, ?)",
            (
                att_recovered,
                H.shift(now, seconds=-29),
                H.shift(now, seconds=-29),
                H.shift(now, seconds=-25),
                m_recovered,
            ),
        )
        c.execute(
            "INSERT INTO messages(id, conversation_id, sender_id, kind, body, refs, created_at) "
            "VALUES(?, ?, 'bot:ops', 'say', 'Metrics look healthy.', ?, ?)",
            (H.new_id(), th, json.dumps({"turn_id": att_recovered}), H.shift(now, seconds=-25)),
        )
        c.execute(
            "INSERT INTO attempt_diagnostics(attempt_id, failed_tools, failed_tools_at) VALUES(?, ?, ?)",
            (
                att_recovered,
                json.dumps(
                    [
                        {
                            "tool": "exec_command",
                            "command": "python3 check.py",
                            "exit_code": 1,
                            "output_tail": "AssertionError",
                        }
                    ]
                ),
                H.shift(now, seconds=-25),
            ),
        )

        # 3b. Un-replied run with final_text set + plain Bash exit 1 (no posted reply message) -> still flags tool_error.
        m_unreplied = H.new_id()
        att_unreplied = H.new_id()
        c.execute(
            "INSERT INTO messages(id, conversation_id, sender_id, recipient_id, kind, body, created_at, channel) "
            "VALUES(?, ?, 'human:ana', 'bot:ops', 'say', 'Run script', ?, 'web')",
            (m_unreplied, th, H.shift(now, seconds=-24)),
        )
        c.execute(
            "INSERT INTO attempts(id, bot_id, state, created_at, started_at, finished_at, model, exit, writes, did_nothing, final_text, message_id) "
            "VALUES(?, 'ops', 'completed', ?, ?, ?, 'claude-opus-5-5', 'completed', 1, 0, 'Could not run check.py', ?)",
            (
                att_unreplied,
                H.shift(now, seconds=-23),
                H.shift(now, seconds=-23),
                H.shift(now, seconds=-21),
                m_unreplied,
            ),
        )
        c.execute(
            "INSERT INTO attempt_diagnostics(attempt_id, failed_tools, failed_tools_at) VALUES(?, ?, ?)",
            (
                att_unreplied,
                json.dumps([{"tool": "Bash", "command": "python3 check.py", "exit_code": 1, "output_tail": "Error"}]),
                H.shift(now, seconds=-21),
            ),
        )

        # 4. Blocked Bash harness error even with a reply -> still flags tool_error.
        m_blocked = H.new_id()
        att_blocked = H.new_id()
        c.execute(
            "INSERT INTO messages(id, conversation_id, sender_id, recipient_id, kind, body, created_at, channel) "
            "VALUES(?, ?, 'human:ana', 'bot:ops', 'say', 'Watch deploy', ?, 'web')",
            (m_blocked, th, H.shift(now, seconds=-20)),
        )
        c.execute(
            "INSERT INTO attempts(id, bot_id, state, created_at, started_at, finished_at, model, exit, writes, did_nothing, message_id) "
            "VALUES(?, 'ops', 'completed', ?, ?, ?, 'claude-opus-5-5', 'completed', 1, 0, ?)",
            (att_blocked, H.shift(now, seconds=-19), H.shift(now, seconds=-19), H.shift(now, seconds=-15), m_blocked),
        )
        c.execute(
            "INSERT INTO messages(id, conversation_id, sender_id, kind, body, refs, created_at) "
            "VALUES(?, ?, 'bot:ops', 'say', 'Deploy checked.', ?, ?)",
            (H.new_id(), th, json.dumps({"turn_id": att_blocked}), H.shift(now, seconds=-15)),
        )
        c.execute(
            "INSERT INTO attempt_diagnostics(attempt_id, failed_tools, failed_tools_at) VALUES(?, ?, ?)",
            (
                att_blocked,
                json.dumps(
                    [
                        {
                            "tool": "Bash",
                            "command": "sleep 45; gh run view",
                            "exit_code": None,
                            "output_tail": "<tool_use_error>Blocked: sleep 45 followed by gh run view",
                        }
                    ]
                ),
                H.shift(now, seconds=-15),
            ),
        )

        # 5. Non-Bash MCP tool error even with a reply -> still flags tool_error.
        m_mcp = H.new_id()
        att_mcp = H.new_id()
        c.execute(
            "INSERT INTO messages(id, conversation_id, sender_id, recipient_id, kind, body, created_at, channel) "
            "VALUES(?, ?, 'human:ana', 'bot:ops', 'say', 'Open portal', ?, 'web')",
            (m_mcp, th, H.shift(now, seconds=-12)),
        )
        c.execute(
            "INSERT INTO attempts(id, bot_id, state, created_at, started_at, finished_at, model, exit, writes, did_nothing, message_id) "
            "VALUES(?, 'ops', 'completed', ?, ?, ?, 'claude-opus-5-5', 'completed', 1, 0, ?)",
            (att_mcp, H.shift(now, seconds=-11), H.shift(now, seconds=-11), H.shift(now, seconds=-8), m_mcp),
        )
        c.execute(
            "INSERT INTO messages(id, conversation_id, sender_id, kind, body, refs, created_at) "
            "VALUES(?, ?, 'bot:ops', 'say', 'Could not open that portal.', ?, ?)",
            (H.new_id(), th, json.dumps({"turn_id": att_mcp}), H.shift(now, seconds=-8)),
        )
        c.execute(
            "INSERT INTO attempt_diagnostics(attempt_id, failed_tools, failed_tools_at) VALUES(?, ?, ?)",
            (
                att_mcp,
                json.dumps(
                    [
                        {
                            "tool": "mcp__tico__tico_browser_open",
                            "command": "{}",
                            "output_tail": '{"error":"no_such_site"}',
                        }
                    ]
                ),
                H.shift(now, seconds=-8),
            ),
        )

        # 6. Human actor refusal -> resolved to display name ("Ana"), not raw "human:ana".
        c.execute(
            "INSERT INTO refusals(id, created_at, actor, rule, detail, severity) VALUES(?, ?, 'human:ana', 'task_settings', ?, 'normal')",
            (H.new_id(), H.shift(now, seconds=-5), json.dumps({"detail": "Unknown setting"})),
        )

    page = get(api, "debug/activity?range=24h")
    by_msg = {item["message_id"]: item for item in page["items"]}
    assert by_msg[m_digest]["status"] == "ok" and by_msg[m_digest]["channel"] == "Slack"
    assert by_msg[m_silent]["status"] == "silent" and by_msg[m_silent]["channel"] == "Web"
    assert by_msg[m_recovered]["status"] == "ok" and by_msg[m_recovered]["is_issue"] is False
    assert by_msg[m_unreplied]["status"] == "tool_error"
    assert by_msg[m_blocked]["status"] == "tool_error"
    assert by_msg[m_mcp]["status"] == "tool_error"

    digest_detail = get(api, f"debug/activity/{m_digest}:ops")
    assert digest_detail["model"] == "claude-opus-5-5"
    silent_detail = get(api, f"debug/activity/{m_silent}:ops")
    assert silent_detail["model"] == "gemini-4-neon"
    rec_detail = get(api, f"debug/activity/{m_recovered}:ops")
    assert any(s["state"] == "warn" and "Tool failed: exec_command" in s["text"] for s in rec_detail["steps"])

    people = get(api, "debug/people?range=24h")
    ana_row = next(p for p in people["people"] if p["person_id"] == "human:ana")
    assert set(ana_row["surfaces"]) >= {"Slack", "Web"}

    refusals = get(api, "debug/refusals?range=24h")
    human_ref = next(r for r in refusals["refusals"] if r["rule"] == "task_settings")
    assert "Ana" in human_ref["bots"] and "human:ana" not in human_ref["bots"]

    # Direct verification of all real task_models.py JSON shapes when handed_model is NULL/empty.
    from backend import debug_monitor

    assert (
        debug_monitor._model_label(
            json.dumps(
                {
                    "source": "fallback",
                    "asked": {"model": "claude-opus-5-5"},
                    "ran": "gemini-4-neon (medium)",
                    "ran_model": {"model": "gemini-4-neon"},
                }
            ),
            None,
        )
        == "gemini-4-neon"
    )
    assert (
        debug_monitor._model_label(
            json.dumps({"source": "fallback", "asked": {"model": "claude-opus-5-5"}, "ran": "bot's own model"}),
            None,
        )
        == ""
    )
    assert (
        debug_monitor._model_label(
            json.dumps({"source": "check", "asked": {"model": "claude-opus-5-5"}}),
            None,
        )
        == ""
    )
    assert (
        debug_monitor._model_label(
            json.dumps({"source": "task", "asked": {"model": "claude-opus-5-5"}}),
            None,
        )
        == "claude-opus-5-5"
    )
    assert (
        debug_monitor._model_label(
            json.dumps({"source": "task", "asked": {"model": ""}}),
            None,
        )
        == ""
    )
    # Null-exit Bash rejections stay actionable even when output_tail does not match a fixed marker string.
    assert (
        debug_monitor._is_actionable_tool_failure(
            {"tool": "Bash", "exit_code": None, "output_tail": "The tool use was rejected."},
            replied=True,
        )
        is True
    )
    assert (
        debug_monitor._is_actionable_tool_failure(
            {"tool": "Bash", "exit_code": 1, "output_tail": "AssertionError"},
            replied=True,
        )
        is False
    )
