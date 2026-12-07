#!/usr/bin/env python3
"""Replay historical red-main diffs through the light PR and queue selectors, without running tests."""

import argparse
import ast
from collections import Counter, defaultdict
import json
from pathlib import Path
import re
from statistics import mean
import subprocess
import time

if __package__:
    from . import pr_checks as checks
else:
    import pr_checks as checks


# Paths a later rename moved, as (old, new) text in a recorded path (#4863: the agent's new name; a folded test suite
# replays as edits to the suite it joined).
RENAMES = (
    ("templates/catalog/botops/", "templates/catalog/agent-ops/"),
    ("botops", "agent_ops"),
    ("backend/tests/test_finance_tab_gaps.py", "backend/tests/test_finance_tab.py"),
    ("backend/tests/test_page_audience_review4.py", "backend/tests/test_page_audience.py"),
)


def function_named(description):
    """The test function a `path::name[param]` or `path::Class::name` description names, or None for a whole file."""
    if "::" not in description:
        return None
    return description.split()[0].rsplit("::", 1)[1].split("[")[0]


class Replay:
    def __init__(self, root=checks.ROOT, graph=None):
        self.root = root
        self.graph = graph or checks.DependencyMap(root)
        self.timings = checks.committed_timings(root)
        self.counts = Counter()
        self.definitions = defaultdict(set)
        self.slow = defaultdict(
            set
        )  # test file -> its slow test functions, which only the contracts job's -m slow runs
        # Static collection is sufficient for budget estimates; importing tests would start application fixtures.
        for path in self.graph.files:
            if not checks.is_test(path) or (tree := self.graph.parse(path)) is None:
                continue
            self.slow[path] = checks.slow_tests(tree)
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
                    self.definitions[node.name].add(path)
                    if node.name not in self.slow[path]:
                        self.counts[path] += 1

    def resolve(self, path):
        """Preserve live paths; follow script suffix conversions, renames and unambiguous file moves."""
        if (self.root / path).is_file():
            return path
        for old, new in RENAMES:
            moved = path.replace(old, new)
            if moved != path and (self.root / moved).is_file():
                return moved
        for old, new in ((".cjs", ".cts"), (".js", ".ts")):
            if path.endswith(old) and (self.root / (path[: -len(old)] + new)).is_file():
                return path[: -len(old)] + new
        matches = self.graph.by_base.get(Path(path).name, set())
        if len(matches) == 1:
            return next(iter(matches))
        # A backend/ file moved into a module package keeps its path below backend/ (backend/mail.py is now
        # backend/modules/channels/mail/mail.py), so a name another file shares (clients/commands/mail.py) still resolves.
        if path.startswith("backend/") and not path.startswith("backend/modules/"):
            below = path.removeprefix("backend/")
            moved = [m for m in matches if m.startswith("backend/modules/") and m.endswith("/" + below)]
            return moved[0] if len(moved) == 1 else None
        return None

    def plan(self, changed, event="pull_request", added=None):
        # Cases have no A/M status, so retain selection's conservative default; merge costs supply git's additions.
        picked = checks.selection(changed, event=event, root=self.root, graph=self.graph, added=added)
        picked = checks.narrow(picked, changed, event, root=self.root, graph=self.graph, added=added)
        record = picked.get("narrow")
        if record:
            counts = {p: self.counts[p] for p in picked["python"] if self.counts[p]}
            seconds = checks.weights(counts, self.timings)
            kept, left = checks.cap_tests(counts, record["tier"], seconds, record["budget_seconds"])
            if not left:
                kept = [p for p in kept if p not in record["smoke_unless_capped"]]
            picked["python"] = kept
            record["left_over_budget"] = left
            record["selected_seconds"] = sum(seconds[p] for p in kept)
        return picked

    def target(self, description):
        if description.startswith(("basedpyright:", "ruff:", "shellcheck:", "actionlint:")):
            command = {
                "basedpyright": "scripts/check_types.sh",
                "ruff": "scripts/lint.sh",
                "shellcheck": "scripts/shell_lint.sh",
                "actionlint": "actionlint",
            }[description.split(":", 1)[0]]
            workflow = (self.root / checks.PR_WORKFLOW).read_text()
            return ("static", command) if command in workflow else ("missing", description)
        match = re.search(r"[\w/-]+\.(?:py|cjs|cts)\b", description)
        if match:
            path = self.resolve(match[0])
            if path:
                # A browser script (the old web app's ui/tests/*.cts) no longer runs in the PR or queue checks.
                if not checks.is_test(path):
                    return "unsupported", path
                # A named test function that left its file (deleted or renamed) is not caught by selecting the file.
                name = function_named(description)
                if name and path.endswith(".py") and path not in self.definitions.get(name, ()):
                    return "retired", description
                return "file", path
            return "missing", match[0]
        name = description.split()[0].split("[")[0]
        paths = self.definitions.get(name, ())
        return ("file", next(iter(paths))) if len(paths) == 1 else ("missing", name)

    def changed_files(self, case):
        changed = set(case["changed_files"])
        if case["cause"] != "batched":
            return sorted(changed), None
        breakers = case.get("breaking_prs", [])
        refs = [re.match(r"(?:pr \d+ \(merge |commit )([0-9a-f]{7,40})\b", b) for b in breakers]
        if len(refs) < 2 or not all(refs):
            return sorted(changed), "single-PR diff: case data does not identify both breaking commits"
        combined = set()
        for match in refs:
            sha = match[1]
            try:
                combined.update(
                    subprocess.check_output(
                        ["git", "diff", "--name-only", sha + "^1", sha],
                        cwd=self.root,
                        text=True,
                        stderr=subprocess.PIPE,
                    ).splitlines()
                )
            except subprocess.CalledProcessError:
                return sorted(changed), f"single-PR diff: breaking commit {sha} unavailable locally"
        return sorted(combined), "combined diff of all named breaking commits"

    def case(self, case, number):
        changed, moved, gone = [], {}, []
        inputs, batch = self.changed_files(case)
        for path in inputs:
            current = self.resolve(path)
            if current and current != path:
                moved[path] = current
            if current is None:
                gone.append(path)
            # A missing input can be a deletion. Keep it for the selector's gone-file rules, and disclose it.
            changed.append(current or path)
        targets = [self.target(t) for t in case["failing_tests"]]
        stale = not changed or any(kind in ("missing", "retired") for kind, _ in targets)
        plans = {event: self.plan(sorted(set(changed)), event) for event in checks.NARROW} if changed else {}
        results = []
        for description, (kind, target) in zip(case["failing_tests"], targets, strict=True):
            slow = self.is_slow(description, kind, target)
            stages = {event: self.selected(kind, target, picked, slow) for event, picked in plans.items()}
            results.append(
                dict(test=description, target=target, caught=any(s["caught"] for s in stages.values()), stages=stages)
            )
        caught_pr = any(r["stages"].get("pull_request", {}).get("caught", False) for r in results)
        caught_queue = any(r["stages"].get("merge_group", {}).get("caught", False) for r in results)
        return dict(
            case=number,
            fix_pr=case["fix_pr"],
            cause=case["cause"],
            stale=stale,
            caught=caught_pr or caught_queue,
            caught_pr=caught_pr,
            caught_queue=caught_queue,
            results=results,
            batch=batch,
            moved=moved,
            gone=gone,
            selected={event: dict(python=len(p["python"])) for event, p in plans.items()},
        )

    def is_slow(self, description, kind, target):
        """Whether a failing test names a slow test function of its file (`path::name[param]` or `name ...`): only the
        contracts job runs it, so the file in the default Python jobs does not catch it."""
        if kind != "file":
            return False
        name = description.split("::", 1)[1] if "::" in description else description.split()[0]
        return name.split("[")[0] in self.slow.get(target, ())

    def selected(self, kind, target, picked, slow=False):
        caught = False
        reason = "target no longer resolves to a runnable check"
        if picked:
            if kind == "unsupported":
                reason = "outside the PR/queue test jobs"
            elif kind == "missing":
                pass
            elif kind == "retired":
                reason = "the failing test function no longer exists in its file"
            elif kind == "static":
                caught, reason = True, "static job: " + target
            else:
                caught = (not slow and target in picked["python"]) or (
                    picked["contracts"] and target in checks.contract_files(picked["sweeps"])
                )
                reason = (
                    "Python/contracts selected"
                    if caught
                    else "slow test: the contracts job does not run its file"
                    if slow and target in picked["python"]
                    else (
                        "time budget"
                        if target in picked.get("narrow", {}).get("left_over_budget", ())
                        else "depth cut"
                        if target in picked.get("narrow", {}).get("left_transitive", ())
                        else "not linked"
                    )
                )
        return dict(caught=caught, reason=reason)

    def run(self, cases, only=None):
        return [self.case(c, n) for n, c in enumerate(cases, 1) if only is None or n == only]


def report(rows):
    print(f"{'cause':<16} {'PR':>6} {'queue only':>10} {'missed both':>11}")
    for cause in sorted({r["cause"] for r in rows}) + ["TOTAL"]:
        group = [r for r in rows if cause == "TOTAL" or r["cause"] == cause]
        pr = sum(r["caught_pr"] for r in group)
        queue = sum(r["caught_queue"] and not r["caught_pr"] for r in group)
        print(f"{cause:<16} {pr:>6} {queue:>10} {len(group) - pr - queue:>11}")
    print("Caught case IDs:", sorted(r["case"] for r in rows if r["caught"]))
    print("Missed at both:", sorted(r["case"] for r in rows if not r["caught"]))
    for row in rows:
        if row["batch"]:
            print(f"case {row['case']}: {row['batch']}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", type=int, help="one-based case number in red_main_cases.json")
    parser.add_argument("--json", type=Path, help="also write detailed results as JSON")
    parser.add_argument("--cost", action="store_true", help="also measure the last 20 merges on main")
    args = parser.parse_args()
    start = time.monotonic()
    replay = Replay()
    cases = json.loads((replay.root / "scripts/red_main_cases.json").read_text())
    if args.case is not None and not 1 <= args.case <= len(cases):
        parser.error(f"--case must be between 1 and {len(cases)}")
    rows = replay.run(cases, args.case)
    report(rows)
    costs = []
    if args.cost:
        main_ref = subprocess.check_output(
            ["git", "for-each-ref", "--count=1", "--format=%(refname)", "refs/heads/main", "refs/remotes/origin/main"],
            cwd=replay.root,
            text=True,
        ).strip()
        merges = subprocess.check_output(
            ["git", "log", main_ref or "main", "--merges", "-20", "--format=%H"], cwd=replay.root, text=True
        ).split()
        for sha in merges:
            changed = subprocess.check_output(
                ["git", "diff", "--name-only", sha + "^1", sha], cwd=replay.root, text=True
            ).splitlines()
            changed = sorted({replay.resolve(p) or p for p in changed})
            added = subprocess.check_output(
                ["git", "diff", "--name-only", "--diff-filter=A", sha + "^1", sha], cwd=replay.root, text=True
            ).splitlines()
            plan = replay.plan(changed, added=[replay.resolve(p) or p for p in added])
            cost = dict(
                sha=sha,
                python=len(plan["python"]),
                python_seconds=plan.get("narrow", {}).get("selected_seconds", 0),
            )
            costs.append(cost)
            print(f"cost {sha[:10]} Python {cost['python']:4} ({cost['python_seconds']:7.1f}s)")
        python_mean = mean(c["python_seconds"] for c in costs)
        print(f"Mean over {len(costs)} merges: {python_mean:.1f}s (Python), one-worker estimates")
    if args.json:
        args.json.write_text(json.dumps(dict(cases=rows, costs=costs), indent=2) + "\n")
    print(f"Elapsed {time.monotonic() - start:.1f}s; graph built once; no tests collected or run.")
    print(
        "Budget uses committed timings and AST test counts. Cases lack add/delete status: selection's default treats edits as possible additions; costs use git status. CI timing overrides are unavailable."
    )


if __name__ == "__main__":
    main()
