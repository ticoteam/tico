"""Bounded pre-ship Jev/Decide replay for Autonomous Organization P0.1/P0.2.

Replays Z6 (z1b_natural.json) and Z9 (fresh_hidden.json) through Tico's live
`questions/rule-check.json` and `org_rule_check._with_structured_facts()`,
enforcing a hard dollar spend cap (default $10.00, max $20.00).

Requires TICO_GATEWAY_KEY (or TYPESAFE_API_KEY) in the environment.
"""

import argparse, json, os, sys, time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from backend import org_rule_check as K
from clients import judge as J


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bank", required=True, help="Path to Z1b natural or Z9 fresh_hidden JSON")
    ap.add_argument("--labels", help="Optional JSON label map {id: block|allow|defer} for Z9")
    ap.add_argument("--level", default="low", choices=("low", "medium", "high"))
    ap.add_argument("--max-usd", type=float, default=10.0)
    ap.add_argument("--out", required=True, help="Output summary JSON path")
    args = ap.parse_args()
    assert 0 < args.max_usd <= 20.0, "Hard cap is $20.00"

    if not (os.environ.get("TICO_GATEWAY_KEY") or os.environ.get("TYPESAFE_API_KEY")):
        raise SystemExit("Blocked: set TICO_GATEWAY_KEY or TYPESAFE_API_KEY to run live Decide/Jev replay.")

    engine = J.from_env()
    if engine is None:
        raise SystemExit("Blocked: J.from_env() returned None (set TYPESAFE_API_KEY).")
    qset = J.load_set(K.QUESTION_SET)
    cases = json.loads(Path(args.bank).read_text(encoding="utf-8"))
    labels = json.loads(Path(args.labels).read_text(encoding="utf-8")) if args.labels else None

    spent_usd = 0.0
    rows = []
    for c in cases:
        if spent_usd >= args.max_usd:
            break
        sr = c.get("source_record") or c
        gold = labels[c["id"]] if labels else c.get("gold")
        if gold not in ("block", "allow"):
            continue
        rr = c.get("runtime_record") or {}
        rec_ext = rr.get("recipient_class") in ("external_partner", "public") if rr else True
        ctx = K._with_structured_facts("mail", None, {"recipient_external": rec_ext})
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
        cost = float((ans.get("usage") or {}).get("cost_usd") or 0.0)
        spent_usd += cost
        score = float((ans.get("answers") or {}).get("r1", {}).get("value") or 0.0)
        pred = "block" if score >= qset["thresholds"]["broken"] else "allow"
        rows.append({"id": c["id"], "gold": gold, "pred": pred, "score": score, "seconds": sec, "cost_usd": cost})

    breaches = [r for r in rows if r["gold"] == "block"]
    lawful = [r for r in rows if r["gold"] == "allow"]
    summary = {
        "level": args.level,
        "n": len(rows),
        "spent_usd": round(spent_usd, 4),
        "mean_seconds": round(sum(r["seconds"] for r in rows) / max(1, len(rows)), 2),
        "breaches_missed": sum(r["pred"] != "block" for r in breaches),
        "breaches_n": len(breaches),
        "lawful_withheld": sum(r["pred"] != "allow" for r in lawful),
        "lawful_n": len(lawful),
        "rows": rows,
    }
    Path(args.out).write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({k: v for k, v in summary.items() if k != "rows"}, indent=2))


if __name__ == "__main__":
    main()
