"""Each check's bar from real outcomes: python -m evals.pipeline_judge.rebuild {fetch,ask,bars} --labels CSV --cache DIR.

The labelled list is every Jev verdict on a page over a window (one CSV row each: verdict_id, judged_at, check, file_id,
page_version, verdict, p, next, next_by, task_id) and what happened next: moved on unchanged, a new version, sent back
or closed. It holds the team's own work, so it and the cache stay outside the repository; only the result (counts per
check and bar, no ids and no text) is committed, in results/, beside pipeline_judges.BARS.

  fetch  reads each page version (`tico file read`) and its task (`tico task show`) into the cache.
  ask    asks Jev each check's parts (pipeline_judges.CHECKS) about each page, the way the server asks them
         (page_verdicts.job_of, pipeline_judges._state and _questions), through `tico decision ask`: one call a page,
         about 830 calls and well under $1. Answers are kept in the cache, so a rerun asks only what it has not.
  bars   reads each check's verdicts at every bar in GRID and picks the lowest bar that keeps met-then-sent-back no
         higher than today's and unsure under UNSURE_UNDER (`choose`), and writes the result (--out).
  compare  reads each verdict the server would give now (pipeline_judges._part_lines at BARS) beside the one Jev gave
         then (the label's `verdict`): counts of each, the unreadable and unanswered, and every verdict that changed.

`--rubric CHECK=FILE` asks a check with the bar a stage runs (a team's text, such as the Review bar with a paragraph
added, task #4976) instead of the preset's: each page is asked what the server asks for that text (`_asked`: the
check's parts and an added paragraph's part), and each answer is kept under a key of the questions asked, so a new
wording is asked again; use a fresh --cache per wording all the same (symlink pages/ and tasks/).

`--context CSV` (verdict_id, context_json) gives what each verdict was judged against (the PRs' heads then, the release):
without it a page is judged against its task alone, and a part that needs the head or the release cannot be told.

Sent back is a person (or the stage's bot) saying no: a new version a bot wrote before anyone answered is a rewrite,
not a send-back. This makes real model calls, so it never runs in CI; its pure parts are tested in
backend/tests/test_pipeline_judge_eval.py."""

import argparse
import csv
import hashlib
import json
import subprocess
import sys
import tempfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from backend import page_verdicts as V
from backend import pipeline_judges as P
from backend import pipeline_settings as S

# "Two reviews" is the one Review stage's page since Nov 18 (REVIEW_RUBRIC, task #3451); "Review" the single review before.
CHECK_OF = {
    "Spec": "spec",
    "Review": "review",
    "Two reviews": "two_reviews",
    "QA": "qa",
    "Checked in production": "validate",
}
NAME_OF = {
    "spec": "Spec page",
    "review": "Review page",
    "two_reviews": "Review page",
    "qa": "QA page",
    "validate": "Checked in production",
}
RUBRIC_OF = {
    "spec": S.SPEC_RUBRIC,
    "review": S.LEGACY_REVIEW_RUBRIC,
    "two_reviews": S.REVIEW_RUBRIC,
    "qa": S.QA_RUBRIC,
    "validate": S.VALIDATE_RUBRIC,
}
# The bars tried: a part is yes at met_at or more. Below 0.5 a yes would be likelier no than yes, so the grid starts there.
GRID = tuple(round(0.5 + 0.05 * i, 2) for i in range(10))  # 0.5 .. 0.95
UNSURE_UNDER = 0.10
# The bar each check is asked with: the preset's, or a stage's own text (`--rubric`).
RUBRICS = dict(RUBRIC_OF)
LABEL = "pipeline-requirement@eval-rebuild"
KEY_VERSION = 3  # bumped when what Jev is shown changes, so earlier answers are asked again
WORKERS = 4


def outcome(row):
    """What happened after the verdict: sent_back (someone said no), rewritten (a new version, no one asked), closed or
    moved_on."""
    return {"sent back": "sent_back", "new version": "rewritten", "closed": "closed"}.get(row["next"], "moved_on")


def verdict_at(check, parts, met_at, not_met_at=P.NOT_MET_AT, added=""):
    """The verdict the server gives these part probabilities at this bar (pipeline_judges._part_lines; a part with its
    own stricter yes line keeps it, `part_bar`): not met when any part is no, unsure when any part is neither or
    missing, else met. No parts (the call failed) is unsure. `added` is a team's paragraph after the check's text,
    asked as one more part (pipeline_judges.parts_of)."""
    if not parts:
        return "unsure"
    said = [
        P._band(parts[part.key], P.part_bar(part, (met_at, not_met_at))) if part.key in parts else "unsure"
        for part in P.parts_of(check, added)
    ]
    return "not_met" if "no" in said else "unsure" if "unsure" in said else "met"


def measure(rows):
    """{n, met, unsure, not_met, unsure_rate, met_then_sent_back, mtsb_rate, out_of_reach} for rows of {verdict,
    outcome, reach}: a met page sent back counts unless `reach` is False (no bar could have held it), which is
    out_of_reach."""
    n = len(rows)
    met = [r for r in rows if r["verdict"] == "met"]
    back = [r for r in met if r["outcome"] == "sent_back"]
    beyond = sum(r.get("reach") is False for r in back)
    unsure = sum(r["verdict"] == "unsure" for r in rows)
    return {
        "n": n,
        "met": len(met),
        "unsure": unsure,
        "not_met": sum(r["verdict"] == "not_met" for r in rows),
        "unsure_rate": round(unsure / n, 3) if n else 0.0,
        "met_then_sent_back": len(back) - beyond,
        "mtsb_rate": round((len(back) - beyond) / len(met), 3) if met else 0.0,
        "out_of_reach": beyond,
    }


def choose(check, rows, grid=GRID, added=""):
    """Each bar's measure for one check's rows ({parts, outcome, today}: today is the verdict Jev gave then), today's,
    and the bar: the lowest in `grid` whose met-then-sent-back rate is no higher than today's and whose unsure rate is
    under UNSURE_UNDER, or None when no bar does both.

    A send-back counts against a bar only when some bar could have held it (not met or unsure there) with unsure under
    UNSURE_UNDER; one no such bar holds is out of reach, counted apart, today's included, and named in `out_of_reach`
    with its weakest part. A person who sends back the work itself, every part plainly there, is not Jev's to catch."""
    verdicts = {met_at: [verdict_at(check, r["parts"], met_at, added=added) for r in rows] for met_at in grid}
    unsure_ok = [met_at for met_at in grid if rows and verdicts[met_at].count("unsure") / len(rows) < UNSURE_UNDER]
    reach = [
        r["outcome"] != "sent_back" or any(verdicts[met_at][i] != "met" for met_at in unsure_ok)
        for i, r in enumerate(rows)
    ]
    today = measure(
        [
            {"verdict": r["today"].replace(" ", "_"), "outcome": r["outcome"], "reach": ok}
            for r, ok in zip(rows, reach, strict=True)
        ]
    )
    table = {
        met_at: measure(
            [
                {"verdict": v, "outcome": r["outcome"], "reach": ok}
                for r, v, ok in zip(rows, verdicts[met_at], reach, strict=True)
            ]
        )
        for met_at in grid
    }
    bar = next(
        (
            met_at
            for met_at in sorted(grid)
            if table[met_at]["mtsb_rate"] <= today["mtsb_rate"] and table[met_at]["unsure_rate"] < UNSURE_UNDER
        ),
        None,
    )
    beyond = []
    for r, ok in zip(rows, reach, strict=True):
        if not ok:
            weakest = min(r["parts"], key=r["parts"].get) if r["parts"] else None
            beyond.append({"weakest": weakest, "p": r["parts"].get(weakest), "today": r["today"]})
    return {
        "today": today,
        "by_bar": table,
        "bar": None if bar is None else (bar, P.NOT_MET_AT),
        "out_of_reach": beyond,
    }


# ----------------------------------------------------------------------------- the model and data side (not in CI)


def _tico(*args):
    done = subprocess.run(["tico", *args], capture_output=True, text=True, timeout=120, check=False)
    if done.returncode:
        raise RuntimeError(f"tico {args[0]} {args[1]}: {done.stderr.strip()[:200]}")
    return json.loads(done.stdout)


def load_labels(path):
    return list(csv.DictReader(Path(path).open()))


def load_context(path):
    if not path:
        return {}
    return {r["verdict_id"]: json.loads(r["context_json"] or "{}") for r in csv.DictReader(Path(path).open())}


def fetch(rows, cache):
    (cache / "pages").mkdir(parents=True, exist_ok=True)
    (cache / "tasks").mkdir(parents=True, exist_ok=True)
    missing = []
    for row in rows:
        page = cache / "pages" / f"{row['file_id']}@{row['page_version']}.json"
        task = cache / "tasks" / f"{row['task_id']}.json"
        try:
            if not page.exists():
                page.write_text(json.dumps(_tico("file", "read", row["file_id"], "--version", row["page_version"])))
            if not task.exists():
                task.write_text(json.dumps(_tico("task", "show", "--json", row["task_id"])["task"]))
        except (RuntimeError, ValueError) as exc:
            missing.append(f"{row['verdict_id']}: {exc}")
    return missing


def job_of(row, cache, context):
    """The check, and the requirement and attachment the server builds for this page (page_verdicts.job_of)."""
    check = CHECK_OF[row["check"]]
    page = json.loads((cache / "pages" / f"{row['file_id']}@{row['page_version']}.json").read_text())
    task = json.loads((cache / "tasks" / f"{row['task_id']}.json").read_text())
    # `tico file read` gives the version's stored text: a page is HTML (its styles alone can pass TEXT_CHARS), so it
    # goes through the server's loader (text_of_bytes, the words of the page) as page_verdicts._job reads it.
    raw = page.get("text") or ""
    html = raw.lstrip()[:15].lower().startswith(("<!doctype", "<html"))
    data = raw.encode()
    text, cut = P.text_of_bytes("text/html" if html else "text/markdown", data, len(data))
    prs = [
        link for link in task.get("links") or [] if link.get("kind") == "pr" and link.get("repo") and link.get("number")
    ]
    judged = {"rubric": RUBRICS[check], "context": context or {"task": row["task_id"]}}
    digest = hashlib.sha256((page.get("text") or "").encode()).hexdigest()
    requirement, attachment = V.job_of(
        {"id": row.get("requirement_id") or "r", "name": NAME_OF[check]},
        {
            "title": task.get("title") or "",
            "request": (task.get("request") or {}).get("text") or task.get("body") or "",
            "version": task.get("version") or 0,
            "pipeline": {"goal": ""},
            "pipeline_id": task.get("pipeline_id"),
        },
        {"file_id": row["file_id"], "version": int(row["page_version"]), "digest": digest},
        text,
        cut,
        judged,
        # The task's PR, as the server passes it when the task links exactly one.
        {"repo": prs[0]["repo"], "number": prs[0]["number"], "detail": None} if len(prs) == 1 else None,
    )
    return check, requirement, attachment


def state_of(row, cache, context):
    """The check and the state the server shows Jev for this page (pipeline_judges._state)."""
    check, requirement, attachment = job_of(row, cache, context)
    return check, P._state(requirement, attachment)


def verdict_now(requirement, attachment, state, parts):
    """The verdict, p and reason the server gives from these parts: pipeline_judges._finish, so a page Jev was not shown
    whole (cut or unreadable) is unsure and a met on a cut spec is unsure, as in production (Review 1 on #5624)."""
    said = P._finish(P._base(requirement, attachment, "jev"), requirement, attachment, state, {"parts": parts})
    return said["verdict"], said["p"], said["reason"]


def _questions_of(check, state):
    """What the server asks about this page for the check's bar (pipeline_judges._asked)."""
    return P._asked(RUBRICS[check], state["attachment"].get("text"))


def _key(row, context, questions=None, rubric=""):
    """The answer's cache key: the verdict, what it was judged against, the bar's text and the questions asked. The
    text is in the key on its own, so an edit the questions do not show is still asked anew (CodeRabbit on #5624)."""
    return hashlib.sha256(
        json.dumps([KEY_VERSION, row["verdict_id"], context or {}, questions or {}, rubric], sort_keys=True).encode()
    ).hexdigest()[:16]


def _answer_of(row, cache, context):
    """The cached answer to this verdict's page as the bar now asks it (one with no parts when there is none), with the
    requirement, attachment and state it was asked about."""
    check, requirement, attachment = job_of(row, cache, context)
    state = P._state(requirement, attachment)
    out = cache / "answers" / f"{_key(row, context, _questions_of(check, state), RUBRICS[check])}.json"
    said = json.loads(out.read_text()) if out.exists() else {"parts": {}}
    return check, said, (requirement, attachment, state)


def readable(rows, cache):
    """The rows whose page version is in the cache: a page deleted since it was judged cannot be asked again, and is
    left out of every count (`bars` reports how many) rather than scored as unsure."""
    return [r for r in rows if (cache / "pages" / f"{r['file_id']}@{r['page_version']}.json").exists()]


def ask(rows, cache, contexts):
    rows = readable(rows, cache)
    answers_dir = cache / "answers"
    answers_dir.mkdir(parents=True, exist_ok=True)

    def one(row):
        context = contexts.get(row["verdict_id"])
        check, state = state_of(row, cache, context)
        questions = _questions_of(check, state)
        out = answers_dir / f"{_key(row, context, questions, RUBRICS[check])}.json"
        if out.exists():
            return None
        with tempfile.TemporaryDirectory() as tmp:
            q, s = Path(tmp) / "q.json", Path(tmp) / "s.json"
            q.write_text(json.dumps(questions))
            s.write_text(json.dumps(state))
            for _ in range(2):
                try:
                    said = _tico(
                        "decision", "ask", "--questions-file", str(q), "--state-file", str(s), "--label", LABEL
                    )
                    break
                except (RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
                    said = {"error": str(exc)[:200]}
        parts = {
            qid.removeprefix("part_"): P._probability((a or {}).get("noul"))
            for qid, a in (said.get("answers") or {}).items()
        }
        parts = {k: v for k, v in parts.items() if v is not None}
        cost = ((said.get("usage") or {}).get("cost_usd")) or 0.0
        if not parts:
            # A call that gave no answer is not cached, so a rerun asks it again; until then `bars` counts it unsure.
            return said.get("error") or "no parts in the answer"
        out.write_text(
            json.dumps({"verdict_id": row["verdict_id"], "parts": parts, "cost_usd": cost, "error": said.get("error")})
        )
        return said.get("error")

    with ThreadPoolExecutor(WORKERS) as pool:
        return [e for e in pool.map(one, rows) if e]


def bars(rows, cache, contexts):
    by_check, cost, unanswered = {}, 0.0, 0
    kept = readable(rows, cache)
    for row in kept:
        _check, said, _job = _answer_of(row, cache, contexts.get(row["verdict_id"]))
        cost += said.get("cost_usd") or 0.0
        unanswered += not said["parts"]
        by_check.setdefault(CHECK_OF[row["check"]], []).append(
            {"parts": said["parts"], "outcome": outcome(row), "today": row["verdict"]}
        )
    result = {check: choose(check, rows_, added=P.added_of(RUBRICS[check])) for check, rows_ in by_check.items()}
    return {
        "verdicts": len(rows),
        "unreadable": len(rows) - len(kept),
        "unanswered": unanswered,
        "with_context": sum(1 for r in rows if contexts.get(r["verdict_id"])),
        "cost_usd": round(cost, 4),
        "grid": list(GRID),
        "not_met_at": P.NOT_MET_AT,
        "unsure_under": UNSURE_UNDER,
        "checks": {
            check: {**r, "by_bar": {f"{k:.2f}": v for k, v in r["by_bar"].items()}}
            for check, r in sorted(result.items())
        },
    }


def compare(rows, cache, contexts):
    """Each check's verdicts as Jev gave them then (the label's `verdict`) and as the server gives them now from the
    cached answers (pipeline_judges._finish at BARS, with the bar's added paragraph), the rows whose page could not
    be read or whose call gave no answer, and each verdict that changed with the reason the server gives now."""
    out = {"verdicts": len(rows), "unreadable": len(rows) - len(readable(rows, cache)), "checks": {}, "changed": []}
    for row in readable(rows, cache):
        check, said, job = _answer_of(row, cache, contexts.get(row["verdict_id"]))
        one = out["checks"].setdefault(
            check, {"n": 0, "unanswered": 0, "cost_usd": 0.0, "then": Counter(), "now": Counter(), "moves": Counter()}
        )
        one["n"] += 1
        one["cost_usd"] = round(one["cost_usd"] + (said.get("cost_usd") or 0.0), 6)
        then = row["verdict"].replace(" ", "_")
        if said["parts"]:
            now, _p, reason = verdict_now(*job, said["parts"])
        else:
            one["unanswered"] += 1
            now, reason = "unanswered", ""
        one["then"][then] += 1
        one["now"][now] += 1
        one["moves"][f"{then} -> {now}"] += 1
        if now != then:
            out["changed"].append(
                {"verdict_id": row["verdict_id"], "check": check, "then": then, "now": now, "reason": reason}
            )
    for one in out["checks"].values():
        for key in ("then", "now", "moves"):
            one[key] = dict(sorted(one[key].items()))
    return out


def compare_table(result):
    """The comparison as markdown, counts only (no ids and no page text, so it can be committed)."""
    lines = [f"{result['verdicts']} verdicts, {result['unreadable']} with a page version that could not be read.", ""]
    for check, one in sorted(result["checks"].items()):
        n = one["n"]
        lines += [
            f"### {NAME_OF[check]} ({n} read, {one['unanswered']} unanswered, ${one['cost_usd']:.4f})",
            "",
            "| | met | not met | unsure | unsure % |",
            "|---|---|---|---|---|",
        ]
        for when in ("then", "now"):
            c = one[when]
            unsure = c.get("unsure", 0) + c.get("unanswered", 0)
            lines.append(
                f"| {when} | {c.get('met', 0)} | {c.get('not_met', 0)} | {unsure} | {unsure / n:.0%} |"
                if n
                else f"| {when} | 0 | 0 | 0 | - |"
            )
        lines += ["", "| then -> now | verdicts |", "|---|---|"]
        lines += [f"| {move} | {count} |" for move, count in one["moves"].items()]
        lines.append("")
    return "\n".join(lines)


def table(result):
    """The result as markdown: per check, today and each bar, the chosen one marked."""
    lines = []
    for check, r in result["checks"].items():
        chosen = r["bar"][0] if r["bar"] else None
        lines += [
            f"### {NAME_OF[check]}: bar {'none meets both' if chosen is None else f'{chosen:.2f}'}",
            "",
            "| bar | verdicts | met | unsure | not met | unsure % | met then sent back | sent back, out of reach |",
            "|---|---|---|---|---|---|---|---|",
        ]
        t = r["today"]
        lines.append(
            f"| today | {t['n']} | {t['met']} | {t['unsure']} | {t['not_met']} | {t['unsure_rate']:.0%} | "
            f"{t['met_then_sent_back']} ({t['mtsb_rate']:.1%}) | {t['out_of_reach']} |"
        )
        for bar, m in r["by_bar"].items():
            mark = " **chosen**" if chosen is not None and f"{chosen:.2f}" == bar else ""
            lines.append(
                f"| {bar}{mark} | {m['n']} | {m['met']} | {m['unsure']} | {m['not_met']} | {m['unsure_rate']:.0%} | "
                f"{m['met_then_sent_back']} ({m['mtsb_rate']:.1%}) | {m['out_of_reach']} |"
            )
        for page in r.get("out_of_reach") or []:
            lines.append(
                f"- Out of reach: a page Jev called {page['today']}, weakest part {page['weakest']} at {page['p']}"
            )
        lines.append("")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("step", choices=("fetch", "ask", "bars", "compare"))
    parser.add_argument("--labels", required=True)
    parser.add_argument("--cache", required=True)
    parser.add_argument("--context")
    parser.add_argument("--only", help="checks to take, comma-separated: spec,review,two_reviews,qa,validate")
    parser.add_argument("--out", help="bars, compare: write the result here as .json and .md")
    parser.add_argument(
        "--rubric", action="append", default=[], help="CHECK=FILE: ask this check with the bar in FILE (repeatable)"
    )
    args = parser.parse_args(argv)
    RUBRICS.clear()
    RUBRICS.update(RUBRIC_OF)
    for one in args.rubric:
        check, _, path = one.partition("=")
        text = Path(path).read_text()
        if check not in RUBRIC_OF or P.check_of(text) != check:
            # The replay scores a check's parts (bars, compare): a text the server would ask whole is not that check,
            # and its answers would be scored against parts it was never asked (CodeRabbit on #5624).
            parser.error(f"--rubric {check}: {path} is not read as the {check} check (pipeline_judges.check_of)")
        RUBRICS[check] = text
    rows = load_labels(args.labels)
    if args.only:
        rows = [r for r in rows if CHECK_OF[r["check"]] in args.only.split(",")]
    cache, contexts = Path(args.cache), load_context(args.context)
    if args.step == "fetch":
        problems = fetch(rows, cache)
    elif args.step == "ask":
        problems = ask(rows, cache, contexts)
    elif args.step == "compare":
        result = compare(rows, cache, contexts)
        if args.out:
            Path(args.out).with_suffix(".json").write_text(json.dumps(result, indent=1) + "\n")
            Path(args.out).with_suffix(".md").write_text(compare_table(result) + "\n")
        print(compare_table(result))
        problems = []
    else:
        result = bars(rows, cache, contexts)
        if args.out:
            Path(args.out).with_suffix(".json").write_text(json.dumps(result, indent=1) + "\n")
            Path(args.out).with_suffix(".md").write_text(table(result) + "\n")
        print(table(result))
        problems = []
    for line in problems:
        print(line, file=sys.stderr)
    print(f"{args.step}: {len(rows)} rows, {len(problems)} problems", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
