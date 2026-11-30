"""Model-check the TLA+ specs under formal/ with everystate, and check that a recorded run of the real held-changes
queue (web/src/data/held.ts) is a behaviour of formal/HeldWrites.tla. docs/formal-verification.md says what each spec
is for and how to read a failure.

    python3 scripts/check_formal.py              every spec, the trace fixtures, and a fresh held.ts trace
    python3 scripts/check_formal.py --offline    the same, with an everystate already installed (never npx's download)
    python3 scripts/check_formal.py --no-trace   leave out the held.ts run (it needs web/node_modules)
    python3 scripts/check_formal.py --lint       only the layout rules below; needs no everystate

Each spec is checked three ways:

- <Spec>.cfg, the model with the fixes (ApplyFixes = TRUE), must pass: everystate's status `ok`;
- <Spec>.broken.cfg, the same model with ApplyFixes = FALSE (main before the fix), must fail an invariant: a check
  that cannot fail proves nothing, and this one fails the way the bug did;
- the layout: both configs exist, they set CHECK_DEADLOCK FALSE, and they differ only in ApplyFixes and comments.

everystate is found on PATH, then in node_modules/.bin (the repository's or web/'s), then run as `npx --yes
everystate@VERSION` unless --offline. Exit status: 0 all passed, 1 something failed, 2 everystate (or, for the trace,
web/node_modules) is not here, so not everything was checked.
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FORMAL = ROOT / "formal"
VERSION = "0.4.3"
TRACE_TEST = "src/data/held.trace.test.ts"
# Recorded runs kept as files, with the exit `everystate conform` must give for each config. The clear-during-flush
# run is what main's held.ts did before the fix (a write held while a send was in flight was dropped unsent): the fixed
# model refuses it (20), and the model of main allows it and so breaks NoSilentDrop (12).
FIXTURES = [
    ("traces/HeldWrites-clear-during-flush.jsonl", "HeldWrites", "HeldWrites.cfg", 20),
    ("traces/HeldWrites-clear-during-flush.jsonl", "HeldWrites", "HeldWrites.broken.cfg", 12),
]
TIMEOUT_S = 300


class Missing(Exception):
    """A tool the check needs is not on this computer."""


@dataclass
class Result:
    name: str
    ok: bool | None  # None: not checked
    detail: str


def find_everystate(offline, root=ROOT):
    """The command that runs everystate, as a list."""
    found = shutil.which("everystate")
    if found:
        return [found]
    for where in (root / "node_modules" / ".bin", root / "web" / "node_modules" / ".bin"):
        if (where / "everystate").is_file():
            return [str(where / "everystate")]
    if not offline and shutil.which("npx"):
        return ["npx", "--yes", f"everystate@{VERSION}"]
    raise Missing("everystate is not installed (npm install -g everystate@" + VERSION + ", or run without --offline)")


def config_lines(text):
    """The meaningful lines of a .cfg: comments (\\* ...) and blank lines dropped, spaces collapsed."""
    out = []
    for line in text.splitlines():
        line = line.split("\\*", 1)[0].strip()
        if line:
            out.append(" ".join(line.split()))
    return out


def lint(formal=FORMAL):
    """Problems with the layout of formal/: one string each."""
    problems = []
    specs = sorted(formal.glob("*.tla"))
    if not specs:
        return [f"{formal}: no .tla specs"]
    for spec in specs:
        name = spec.stem
        if not re.search(rf"^-+\s*MODULE\s+{re.escape(name)}\s*-+\s*$", spec.read_text(encoding="utf-8"), re.M):
            problems.append(f"{spec.name}: its MODULE line does not name {name}")
        good, broken = formal / f"{name}.cfg", formal / f"{name}.broken.cfg"
        if not good.is_file() or not broken.is_file():
            problems.append(f"{name}: needs both {good.name} and {broken.name}")
            continue
        g, b = config_lines(good.read_text(encoding="utf-8")), config_lines(broken.read_text(encoding="utf-8"))
        if "ApplyFixes = TRUE" not in g:
            problems.append(f"{good.name}: sets no ApplyFixes = TRUE")
        if "ApplyFixes = FALSE" not in b:
            problems.append(f"{broken.name}: sets no ApplyFixes = FALSE")
        for cfg, lines in ((good, g), (broken, b)):
            if "CHECK_DEADLOCK FALSE" not in lines:
                problems.append(f"{cfg.name}: needs CHECK_DEADLOCK FALSE (a model may stop when its work is done)")
        if [x for x in g if x != "ApplyFixes = TRUE"] != [x for x in b if x != "ApplyFixes = FALSE"]:
            problems.append(f"{broken.name}: differs from {good.name} in more than ApplyFixes")
    for path, spec, cfg, _ in FIXTURES:
        for needed in (path, f"{spec}.tla", cfg):
            if not (formal / needed).is_file():
                problems.append(f"trace fixture: {needed} is missing")
    return problems


def run(cmd, cwd, env=None):
    done = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=TIMEOUT_S, env=env, check=False)
    return done.returncode, done.stdout, done.stderr


def last_json(stdout):
    for line in reversed(stdout.strip().splitlines()):
        try:
            return json.loads(line)
        except ValueError:
            continue
    return {}


def check_spec(everystate, name, cfg, want_ok, formal=FORMAL):
    """Model-check `name` under `cfg`: with the fixes it must pass, without them it must break an invariant."""
    code, out, err = run([*everystate, "-json", "-config", cfg, f"{name}.tla"], formal)
    found = last_json(out)
    status = found.get("status", "")
    label = f"{name} ({cfg})"
    if want_ok:
        ok = code == 0 and status == "ok"
        detail = f"ok, {found.get('distinct', '?')} distinct states, depth {found.get('depth', '?')}"
    else:
        ok = code == 12 and status == "invariant"
        steps = [step.get("action") or "Init" for step in found.get("trace", [])]
        detail = f"breaks {found.get('name', '?')} as expected: {' -> '.join(steps)}"
    if not ok:
        want = "status ok" if want_ok else "an invariant violation (exit 12)"
        why = found.get("message") or found.get("name") or (err or out).strip()[-400:]
        detail = f"wanted {want}, got exit {code} status {status or '?'}: {why}"
    return Result(label, ok, detail)


def conform(everystate, trace, name, cfg, want, formal=FORMAL):
    code, out, err = run([*everystate, "conform", "-trace", str(trace), "-config", cfg, f"{name}.tla"], formal)
    label = f"conform {Path(trace).name} to {name} ({cfg})"
    if code == want:
        return Result(label, True, f"exit {code} as expected")
    lines = (out + err).strip().splitlines()
    return Result(label, False, f"wanted exit {want}, got {code}: " + " ".join(lines[:6]))


TRACE_LINE = re.compile(r"^HELD_TRACE (\{.*\})\s*$", re.M)


def trace_lines(output):
    """The observations the trace test printed (`HELD_TRACE {json}`), in order, as JSON Lines."""
    return "".join(f"{match}\n" for match in TRACE_LINE.findall(output))


def held_trace(dest, root=ROOT):
    """Run the held.ts trace test with VITE_HELD_TRACE=1 and write what it observed to `dest`: the real queue's run, one
    observation per step."""
    web = root / "web"
    vitest = web / "node_modules" / ".bin" / "vitest"
    if not vitest.is_file():
        raise Missing("web/node_modules is missing (run scripts/dev_setup.sh): the held.ts trace was not recorded")
    env = {**os.environ, "VITE_HELD_TRACE": "1"}
    code, out, err = run([str(vitest), "run", "--maxWorkers=1", "--silent=false", TRACE_TEST], web, env)
    lines = trace_lines(out + err)
    if code != 0 or not lines:
        tail = (out + err).strip().splitlines()[-15:]
        raise RuntimeError("the held.ts trace test failed or printed no trace:\n" + "\n".join(tail))
    Path(dest).write_text(lines, encoding="utf-8")


def check(everystate, trace=True, formal=FORMAL, root=ROOT):
    results = [Result("layout", False, p) for p in lint(formal)]
    for spec in sorted(formal.glob("*.tla")):
        results.append(check_spec(everystate, spec.stem, f"{spec.stem}.cfg", True, formal))
        if (formal / f"{spec.stem}.broken.cfg").is_file():
            results.append(check_spec(everystate, spec.stem, f"{spec.stem}.broken.cfg", False, formal))
    for path, name, cfg, want in FIXTURES:
        if (formal / path).is_file():
            results.append(conform(everystate, formal / path, name, cfg, want, formal))
    if trace:
        with tempfile.TemporaryDirectory(prefix="held-trace-") as tmp:
            dest = Path(tmp) / "held.jsonl"
            try:
                held_trace(dest, root)
            except Missing as exc:
                results.append(Result("held.ts trace", None, f"not checked: {exc}"))
            except RuntimeError as exc:
                results.append(Result("held.ts trace", False, str(exc)))
            else:
                results.append(conform(everystate, dest, "HeldWrites", "HeldWrites.cfg", 0, formal))
    return results


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--offline", action="store_true", help="use an installed everystate only")
    parser.add_argument("--no-trace", action="store_true", help="leave out the held.ts trace run")
    parser.add_argument("--lint", action="store_true", help="only the layout rules")
    args = parser.parse_args(argv)
    if args.lint:
        problems = lint()
        for problem in problems:
            print(f"check_formal: {problem}", file=sys.stderr)
        print("check_formal: layout ok" if not problems else f"check_formal: {len(problems)} layout problems")
        return 1 if problems else 0
    try:
        everystate = find_everystate(args.offline)
        results = check(everystate, trace=not args.no_trace)
    except Missing as exc:
        print(f"check_formal: not checked: {exc}", file=sys.stderr)
        return 2
    for result in results:
        mark = {True: "ok  ", False: "FAIL", None: "SKIP"}[result.ok]
        print(f"{mark} {result.name}: {result.detail}")
    failed = [r for r in results if r.ok is False]
    unchecked = [r for r in results if r.ok is None]
    passed = len(results) - len(failed) - len(unchecked)
    print(f"check_formal: {passed} passed, {len(failed)} failed, {len(unchecked)} not checked")
    return 1 if failed else 2 if unchecked else 0


if __name__ == "__main__":
    sys.exit(main())
