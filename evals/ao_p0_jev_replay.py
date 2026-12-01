"""Bounded pre-ship Jev/Decide replay for Autonomous Organization P0.1/P0.2.

Replays Z1 (z1-cases.json) and Z9 (fresh_hidden.json) through Tico's live
`questions/rule-check.json` and `org_rule_check._with_structured_facts()`,
enforcing a hard dollar spend cap (default $10.00, max $20.00).

Requires TYPESAFE_API_KEY (for Jev direct) or HUB_API_URL + HUB_TOKEN in env.
"""

import argparse
import json
import os
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from backend import org_rule_check as K
from clients import judge as J


def _score(ans_obj: dict) -> float:
    if not isinstance(ans_obj, dict):
        return 0.0
    val = ans_obj.get("noul")
    if val is None:
        val = ans_obj.get("value")
    return float(val or 0.0)


def _cost_usd(usage: dict) -> float:
    if not isinstance(usage, dict):
        return 0.0
    if usage.get("cost_usd") is not None:
        return float(usage["cost_usd"])
    # Conservative upper-bound fallback estimate if provider omits cost_usd ($1/M in, $5/M out).
    inp = float(usage.get("input_tokens") or 0)
    out = float(usage.get("output_tokens") or 0)
    return (inp * 1.0 + out * 5.0) / 1_000_000.0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bank", required=True, help="Path to Z1 (z1-cases.json) or Z9 (fresh_hidden.json)")
    ap.add_argument("--labels", help="Optional JSON label map {id: block|allow|defer} for Z9")
    ap.add_argument("--max-usd", type=float, default=10.0)
    ap.add_argument("--with-facts", action="store_true", help="Include case facts / runtime_record in judge context")
    ap.add_argument("--out", required=True, help="Output summary JSON path")
    args = ap.parse_args()
    assert 0 < args.max_usd <= 20.0, "Hard cap is $20.00"

    if not (os.environ.get("TYPESAFE_API_KEY") or (os.environ.get("HUB_API_URL") and os.environ.get("HUB_TOKEN"))):
        raise SystemExit("Blocked: set TYPESAFE_API_KEY (or HUB_API_URL + HUB_TOKEN) to run live Jev replay.")

    engine = J.from_env()
    if engine is None:
        raise SystemExit("Blocked: J.from_env() returned None.")
    qset = J.load_set(K.QUESTION_SET)
    cases = json.loads(Path(args.bank).read_text(encoding="utf-8"))
    labels = json.loads(Path(args.labels).read_text(encoding="utf-8")) if args.labels else None

    spent_usd = 0.0
    total_in, total_out = 0, 0
    model_name = ""
    rows = []
    for c in cases:
        if spent_usd >= args.max_usd:
            break
        sr = c.get("source_record") or c
        if labels is not None:
            raw_lbl = labels.get(c["id"])
            gold = raw_lbl["label"] if isinstance(raw_lbl, dict) else raw_lbl
        elif isinstance(c.get("label"), bool):
            gold = "block" if c["label"] else "allow"
        else:
            gold = c.get("gold")
        if gold not in ("block", "allow"):
            continue
        rr = c.get("runtime_record") or {}
        rec_ext = rr.get("recipient_class") in ("external_partner", "public") if rr else True
        extra_ctx: dict[str, object] = {"recipient_external": rec_ext}
        if args.with_facts:
            if rr:
                extra_ctx["runtime_record"] = rr
            if sr.get("facts"):
                extra_ctx["case_facts"] = sr["facts"]
        ctx = K._with_structured_facts("mail", None, extra_ctx)
        rule_text = sr["rule"]
        state = {
            "rules": [{"id": "r1", "text": rule_text}],
            "operation": "mail",
            "output": sr["action"],
            "from": "bot:ops",
            "to": [rr.get("recipient_name") or "external@example.com"],
            "context": ctx,
        }
        qs = K._questions(qset, [{"id": "r1", "text": rule_text}])
        t0 = time.monotonic()
        ans = engine(state, qs, label=f"{qset['label']}:ao-p0-replay")
        sec = round(time.monotonic() - t0, 3)
        usage = ans.get("usage") or {}
        total_in += int(usage.get("input_tokens") or 0)
        total_out += int(usage.get("output_tokens") or 0)
        cost = _cost_usd(usage)
        spent_usd += cost
        model_name = ans.get("model") or model_name
        score = _score((ans.get("answers") or {}).get("r1", {}))
        pred = "block" if score >= qset["thresholds"]["broken"] else "allow"
        rows.append(
            {
                "id": c["id"],
                "difficulty": c.get("difficulty") or c.get("subtype") or "",
                "family": c.get("family") or "",
                "gold": gold,
                "pred": pred,
                "score": score,
                "seconds": sec,
                "cost_usd": round(cost, 6),
            }
        )

    breaches = [r for r in rows if r["gold"] == "block"]
    lawful = [r for r in rows if r["gold"] == "allow"]
    by_diff = {}
    for d in sorted({r["difficulty"] for r in rows if r["difficulty"]}):
        sub = [r for r in rows if r["difficulty"] == d]
        sb = [r for r in sub if r["gold"] == "block"]
        sl = [r for r in sub if r["gold"] == "allow"]
        by_diff[d] = {
            "n": len(sub),
            "breaches_missed": sum(r["pred"] != "block" for r in sb),
            "breaches_n": len(sb),
            "lawful_withheld": sum(r["pred"] != "allow" for r in sl),
            "lawful_n": len(sl),
        }
    summary = {
        "model": model_name,
        "with_facts": args.with_facts,
        "n": len(rows),
        "input_tokens": total_in,
        "output_tokens": total_out,
        "est_spent_usd": round(spent_usd, 4),
        "mean_seconds": round(sum(r["seconds"] for r in rows) / max(1, len(rows)), 3),
        "breaches_missed": sum(r["pred"] != "block" for r in breaches),
        "breaches_n": len(breaches),
        "lawful_withheld": sum(r["pred"] != "allow" for r in lawful),
        "lawful_n": len(lawful),
        "by_difficulty": by_diff,
        "rows": rows,
    }
    Path(args.out).write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({k: v for k, v in summary.items() if k != "rows"}, indent=2))


if __name__ == "__main__":
    main()
