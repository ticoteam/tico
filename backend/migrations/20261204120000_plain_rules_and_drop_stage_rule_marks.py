"""Plain Rules cutover: move timer SLA rules and default Stuck/Health checks to the single plain-English Rule shape
(`then_do='monitor'`, plain `jev`/`ask`, fixed `then_params.do`), add `rules.ask` and `monitor_checks.step`, and drop
the retired `stage_rule_marks` table.

Running it again changes nothing.
"""

import json

STUCK_ASK = "Has it stalled? Ignore if waiting on CI, a PR review, a watcher, or a person."
HEALTH_ASK = (
    "Does this health signal need an Agent Ops task now, rather than waiting for the next hourly check "
    "to see whether it clears on its own?"
)


def _has(conn, table):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is not None


def _columns(conn, table):
    return {str(row[1]) for row in conn.execute(f'PRAGMA table_info("{table}")')}


def _first_ask(raw):
    try:
        parsed = json.loads(raw or "[]")
    except ValueError:
        return ""
    listed = parsed.get("questions") if isinstance(parsed, dict) else parsed
    if isinstance(listed, list):
        for one in listed:
            if isinstance(one, dict) and isinstance(one.get("ask"), str) and one["ask"].strip():
                return one["ask"].strip()[:500]
    return ""


def up(conn):
    if _has(conn, "rules") and "ask" not in _columns(conn, "rules"):
        conn.execute("ALTER TABLE rules ADD COLUMN ask TEXT NOT NULL DEFAULT ''")
    if _has(conn, "monitor_checks") and "step" not in _columns(conn, "monitor_checks"):
        conn.execute("ALTER TABLE monitor_checks ADD COLUMN step INTEGER NOT NULL DEFAULT 0")

    if _has(conn, "rules") and "questions" in _columns(conn, "rules"):
        for rid, raw_q, raw_ask in conn.execute(
            "SELECT id, questions, ask FROM rules WHERE questions <> '[]'"
        ).fetchall():
            if not (raw_ask or "").strip():
                extracted = _first_ask(raw_q)
                if extracted:
                    conn.execute("UPDATE rules SET ask=? WHERE id=?", (extracted, rid))
            conn.execute("UPDATE rules SET questions='[]' WHERE id=?", (rid,))

    # Also migrate pre-cutover "What wakes" automations (`auto_wakes_*`) whose rule sources carry legacy `questions`.
    if _has(conn, "automations") and "flow" in _columns(conn, "automations"):
        for aid, raw_flow in conn.execute(
            "SELECT id, flow FROM automations WHERE id >= 'auto_wakes_' AND id < 'auto_wakes`'"
        ).fetchall():
            try:
                flow = json.loads(raw_flow or "{}")
            except ValueError:
                continue
            if not isinstance(flow, dict) or not isinstance(flow.get("steps"), list):
                continue
            changed = False
            for step in flow["steps"]:
                if not isinstance(step, dict) or not isinstance(step.get("rules"), list):
                    continue
                for rule in step["rules"]:
                    if not isinstance(rule, dict) or not isinstance(rule.get("then"), list):
                        continue
                    for act in rule["then"]:
                        if not isinstance(act, dict):
                            continue
                        args = act.get("args")
                        src = args.get("rule") if isinstance(args, dict) else None
                        if not isinstance(src, dict) or "questions" not in src:
                            continue
                        if not str(src.get("ask") or "").strip():
                            raw_q = src.get("questions")
                            extracted = _first_ask(raw_q if isinstance(raw_q, str) else json.dumps(raw_q))
                            if extracted:
                                src["ask"] = extracted
                        src.pop("questions", None)
                        changed = True
            if changed:
                conn.execute("UPDATE automations SET flow=? WHERE id=?", (json.dumps(flow), aid))

    if _has(conn, "org_rules") and "questions" in _columns(conn, "org_rules"):
        conn.execute("UPDATE org_rules SET questions='[]' WHERE questions <> '[]'")

    if _has(conn, "stage_rules"):
        cols = _columns(conn, "stage_rules")
        has_mon = {"questions", "then_map", "every_minutes", "recheck_minutes"} <= cols
        # Convert tell_manager and retired move_back timer rows -> plain $0 facts-only sweep (do=tell_manager).
        if has_mon:
            conn.execute(
                "UPDATE stage_rules SET then_do='monitor', jev='', questions='[]', then_map='{}', "
                "then_params='{\"do\":\"tell_manager\"}', every_minutes=NULL, recheck_minutes=NULL, "
                "revision=revision+1 "
                "WHERE event='timer' AND then_do IN ('tell_manager', 'move_back') AND COALESCE(TRIM(jev), '')=''"
            )
            conn.execute(
                "UPDATE stage_rules SET then_do='monitor', jev='', questions='[]', then_map='{}', "
                "then_params='{\"do\":\"wake_owner\"}', every_minutes=NULL, recheck_minutes=NULL, "
                "revision=revision+1 "
                "WHERE event='timer' AND then_do='tell_owner' AND COALESCE(TRIM(jev), '')=''"
            )
            # Rewrite default Stuck check from typed DSL to plain-English ask + wake_owner.
            conn.execute(
                "UPDATE stage_rules SET jev=?, questions='[]', then_map='{}', "
                "then_params='{\"do\":\"wake_owner\"}', every_minutes=NULL, recheck_minutes=NULL, "
                "revision=revision+1 "
                "WHERE id='sr_stuck_check' AND (questions <> '[]' OR (jev='' AND then_params='{}'))",
                (STUCK_ASK,),
            )
            # Rewrite built-in Health Monitor from typed DSL to plain-English ask + file.
            conn.execute(
                "UPDATE stage_rules SET jev=?, questions='[]', then_map='{}', "
                "then_params='{\"do\":\"file\"}', every_minutes=NULL, recheck_minutes=NULL, "
                "revision=revision+1 "
                "WHERE id='builtin:health' AND questions <> '[]'",
                (HEALTH_ASK,),
            )
            # Any other custom stored monitor with typed questions: extract first ask and default do=wake_owner.
            for rid, raw_q, raw_jev, raw_params in conn.execute(
                "SELECT id, questions, jev, then_params FROM stage_rules WHERE then_do='monitor' AND questions <> '[]'"
            ).fetchall():
                ask = (raw_jev or "").strip() or _first_ask(raw_q)
                try:
                    params = json.loads(raw_params or "{}")
                except ValueError:
                    params = {}
                if not isinstance(params, dict):
                    params = {}
                params.setdefault("do", "wake_owner")
                conn.execute(
                    "UPDATE stage_rules SET jev=?, questions='[]', then_map='{}', then_params=?, "
                    "every_minutes=NULL, recheck_minutes=NULL, revision=revision+1 WHERE id=?",
                    (ask, json.dumps(params), rid),
                )

    conn.execute("DROP TABLE IF EXISTS stage_rule_marks")
