"""Immutable per-run accounting, including both sides of a fallback."""

import json

# Each measured segment is an estimate fact (backend/usage_facts.py); a run with none reads from its own row, which
# carries 0 tokens and why (usage_reason) or, from before usage was measured, nothing. Costs read back as USD.
# A run is its attempts row when it has a run record (job_id NULL, or a trigger); the first branch names its columns for callers.
RUNS = """(SELECT f.run_id AS id,f.bot_id AS bot,f.started_at,f.metered_at AS finished_at,f.task_id,f.input_tokens,
 f.cached_tokens,f.cache_write_tokens,f.output_tokens,f.model,f.provider,f.cost_nano/1e9 AS est_cost_usd,f.billing,f.runtime,f.harness,f.effort,
 f.profile,f.low_estimate AS est_cost_low,NULL AS usage_reason
 FROM usage_facts f WHERE f.source='estimate'
 UNION ALL SELECT t.id,t.bot_id,t.created_at,t.settled_at,t.task_id,t.input_tokens,t.cached_tokens,t.cache_write_tokens,
 t.output_tokens,
 t.usage_model,t.provider,t.est_cost_usd,t.billing,NULL,NULL,NULL,NULL,NULL,t.usage_reason FROM attempts t
 WHERE (t.job_id IS NULL OR t.trigger IS NOT NULL)
 AND NOT EXISTS (SELECT 1 FROM usage_facts f WHERE f.run_id=t.id AND f.source='estimate'))"""

# RUNS for a sum of costs by bot: the same rows, only the columns such a sum reads. SQLite reads every column a UNION ALL
# names, used or not; these four are all in an index of each table (migration *_perf_w11_cost_and_check_indexes).
RUN_COSTS = """(SELECT f.bot_id AS bot,f.started_at,f.cost_nano/1e9 AS est_cost_usd,f.billing
 FROM usage_facts f WHERE f.source='estimate'
 UNION ALL SELECT t.bot_id,t.created_at,t.est_cost_usd,t.billing FROM attempts t
 WHERE (t.job_id IS NULL OR t.trigger IS NOT NULL)
 AND NOT EXISTS (SELECT 1 FROM usage_facts f WHERE f.run_id=t.id AND f.source='estimate'))"""

# Providers that name a seller, not the model's maker: OpenRouter picks the model itself.
RESELLERS = {"openrouter"}


def family(part):
    """The model maker behind one segment (`anthropic`, `openai`, ...), from Tico's model catalog only. A model the
    catalog does not list is unknown (None) whatever ran it: Claude Code or Codex can run another maker's model. A Tico
    AI Gateway tier is its underlying model's maker (providers.maker): Tico Medium on Claude Sonnet is `anthropic`."""
    from . import providers

    maker = providers.maker(part.get("model") or "")
    return maker if maker and maker not in RESELLERS else None


def _record(text):
    try:
        return json.loads(text) if text else None
    except (TypeError, ValueError):
        return None


def ran_on(c, turn_ids):
    """Per run, the model that actually did the work: each counted segment, the fallback named, and the
    one maker when every segment agrees. A run's bot config names what was asked for, not what ran."""
    from .models_preset import GATEWAY_RUNTIME

    ids = list(turn_ids)
    parts, fallbacks, chosen = {}, {}, {}
    for start in range(0, len(ids), 500):  # SQLite caps the parameters of one statement
        chunk = ids[start : start + 500]
        marks = ",".join("?" * len(chunk))
        for row in c.execute(
            f"SELECT run_id,model,provider,runtime,harness,effort FROM usage_facts "
            f"WHERE source='estimate' AND run_id IN ({marks}) ORDER BY run_id,position",
            chunk,
        ):
            parts.setdefault(row["run_id"], []).append(
                {k: row[k] for k in ("model", "provider", "runtime", "harness", "effort")}
            )
        for row in c.execute(f"SELECT id,usage_model AS model,provider FROM attempts WHERE id IN ({marks})", chunk):
            if row["id"] not in parts and (row["model"] or row["provider"]):
                parts[row["id"]] = [
                    {
                        "model": row["model"],
                        "provider": row["provider"],
                        "runtime": None,
                        "harness": None,
                        "effort": None,
                    }
                ]
        # A run the claim moved to the Gateway because the bot's own runtime is not signed in on its computer ran on
        # the Gateway's harness, not the one the bot is set to (backend/models_preset.py on_gateway).
        for row in c.execute(
            f"SELECT id,coalesce(json_extract(result,'$.fallback'),"
            f"CASE WHEN json_extract(result,'$.waiting_for_sign_in')<>'' THEN '{GATEWAY_RUNTIME}' END),model "
            f"FROM attempts WHERE id IN ({marks})",
            chunk,
        ):
            fallbacks[row[0]] = row[1]
            chosen[row[0]] = _record(row[2])
    out = {}
    for tid in ids:
        segments = [{**p, "family": family(p)} for p in parts.get(tid, [])]
        makers = {s["family"] for s in segments}
        # The bot's task model, the fallback from it, or a check kept over it, in plain words (backend/task_models.py).
        picked = chosen.get(tid) if isinstance(chosen.get(tid), dict) else None
        out[tid] = {
            "segments": segments,
            "fallback": fallbacks.get(tid),
            "family": makers.pop() if len(makers) == 1 else None,
            "task_model": {"source": picked.get("source"), "note": picked.get("note")} if picked else None,
        }
    return out
