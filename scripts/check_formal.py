"""Model-check the TLA+ specs under formal/ with everystate, and check that recorded runs of real code are behaviours
of their models: on the web, the held-changes queue (web/src/data/held.ts, formal/HeldWrites.tla), the live stream
(web/src/live/stream.ts, formal/LiveStream.tla) and the call session (web/src/features/calls/session.ts,
formal/TicoWebCallLifecycle.tla); in the backend, the claim, steer and completion code (formal/ExecutionSteerAndClaim.tla)
and the Tico Meet call code (formal/TicoMeetCallAccess.tla); in the runner, the Codex hand-off and update
follower (runner-rs, `cargo test fv_trace`) of formal/CodexReleaseHost.tla and RunnerUpdateDrain.tla. docs/dev/formal-verification.md says what each spec is for and how to read a failure.

    python3 scripts/check_formal.py                 every spec, the trace fixtures, and fresh runs of every harness
    python3 scripts/check_formal.py --offline       the same, with an everystate already installed (never npx's download)
    python3 scripts/check_formal.py --no-trace      leave out the fresh web and backend runs (the web ones need
                                                    web/node_modules, the backend ones a pytest with the backend's packages)
    python3 scripts/check_formal.py --no-rust       leave out the runner-rs runs
    python3 scripts/check_formal.py --require-rust  a computer without cargo counts the runner-rs runs as not checked
    python3 scripts/check_formal.py --lint          only the layout rules below; needs no everystate
    python3 scripts/check_formal.py --skip-missing  exit 0 when only a missing tool left a run unchecked (pre-push)

Each spec is checked three ways:

- <Spec>.cfg, the model with the fixes (ApplyFixes = TRUE), must pass: everystate's status `ok`;
- <Spec>.broken.cfg, the same model with ApplyFixes = FALSE (main before the fix), must fail each of its promises
  (every invariant but TypeOK) checked alone: a promise that cannot fail proves nothing, and one bug's
  counterexample must not stand in for another's. A promise main keeps too is named on a `\\* main keeps: <Name>`
  line of the broken config, and must then pass there;
- the layout: both configs exist, they set CHECK_DEADLOCK FALSE, and they differ only in ApplyFixes and comments.

Each harness (HARNESSES below) is a Vitest file that drives the real module and prints its runs. Every run of the
stream and call harnesses must conform to the fixed model (exit 0). The held.ts trace test records two runs of the real
queue. `queue` (hold, flush, a network failure, a success, a
refusal, a sign-out) must conform to HeldWrites.cfg. `clear-during-flush` is the race the model found; what it must
give is pinned by HELD_DROP_FIXED below, so a change to held.ts in either direction is seen.

The backend runs are pytest harnesses (PY_TRACES) that drive the real code through normal and racing schedules and
write each run as JSON Lines into the folder TICO_FORMAL_TRACE_DIR names (backend/tests/helpers/formal_trace.py). Each
run must conform to the fixed model (0); a run in REFUSED_BY_MAIN shows a fix, so the model of main before it must
refuse it (20). pytest is the repository's .venv Python's, else this Python's.

The runner-rs runs need cargo. Without it they are skipped and say so, and the exit status does not count them, so a
computer or CI job with no Rust toolchain still passes on the rest; --require-rust makes that skip "not checked".

everystate is found on PATH, then in node_modules/.bin (the repository's or web/'s), then run as `npx --yes
everystate@VERSION` unless --offline. Exit status: 0 all passed, 1 something failed, 2 everystate (or, for a trace,
web/node_modules or pytest, or with --require-rust, cargo) is not here, so not everything was checked.
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FORMAL = ROOT / "formal"
VERSION = "0.4.3"
# Whether web/src/data/held.ts keeps a write held while an older send is in flight across a sign-out (FV-7's queue
# fix, on main since #5640). True: the clear-during-flush run must conform to the fixed model (0). False was main
# before the fix, which dropped it: the run was refused by the fixed model (20) and broke NoSilentDrop under the model
# of main (12); the recorded fixture below keeps that run.
HELD_DROP_FIXED = True
# Recorded runs kept as files, with the exit `everystate conform` must give for each config and, for exit 12, the
# invariant the run must break: one bug's trace must not stand in for another's, so a run that breaks some other promise
# fails. The clear-during-flush run is what main's held.ts did before the fix (a write held while a send was in flight
# was dropped unsent): the fixed model refuses it (20), and the model of main allows it and so breaks NoSilentDrop (12).
# The LiveStream and TicoWebCallLifecycle runs are the harnesses' race runs recorded on main before FV-7's fixes
# (stream.ts and session.ts at df2be63930^): each is refused by the fixed model and breaks its own promise under the
# model of main, named in CALL_BREAKS and on the LiveStream line.
CALL_BREAKS = {
    "call": "NoGhostOnServer",
    "races": "NoLeakedMicTrack",
    "sign-out": "NoCallAfterSignOut",
    "sign-out-live": "NoCallAfterSignOut",
    "load-fail": "NoPoisonedLoader",
}
FIXTURES = [
    ("traces/HeldWrites-clear-during-flush.jsonl", "HeldWrites", "HeldWrites.cfg", 20, None),
    ("traces/HeldWrites-clear-during-flush.jsonl", "HeldWrites", "HeldWrites.broken.cfg", 12, "NoSilentDrop"),
    ("traces/LiveStream-races.jsonl", "LiveStream", "LiveStream.cfg", 20, None),
    ("traces/LiveStream-races.jsonl", "LiveStream", "LiveStream.broken.cfg", 12, "AtMostOneRetryTimer"),
    *(
        (f"traces/TicoWebCallLifecycle-{run}.jsonl", "TicoWebCallLifecycle", cfg, want, breaks)
        for run, invariant in CALL_BREAKS.items()
        for cfg, want, breaks in (
            ("TicoWebCallLifecycle.cfg", 20, None),
            ("TicoWebCallLifecycle.broken.cfg", 12, invariant),
        )
    ),
]
# The invariant held.ts's clear-during-flush run breaks under the model of main while HELD_DROP_FIXED is False.
HELD_DROP_BREAKS = "NoSilentDrop"
# The pytest harnesses that record live backend runs: (model, test file, the runs it must write).
PY_TRACES = [
    (
        "ExecutionSteerAndClaim",
        "backend/tests/test_formal_execution_trace.py",
        (
            "steer-then-complete",
            "final-poll-after-completion",
            "input-poll-races-completion",
            "expire-restore",
            "stale-completion-vs-newer-claim",
            "late-completion-after-expiry",
        ),
    ),
    (
        "TicoMeetCallAccess",
        "backend/tests/test_formal_calls_trace.py",
        (
            "revoked-rejoin",
            "leave",
            "rejoin-before-removal-check",
            "rejoin-while-removal-out",
            "replay-start",
            "end-while-recorder-starts",
        ),
    ),
]
# Runs whose steps only the fixed model allows (FV-5's restore of steered input, FV-6's removal re-check and the
# recorder stopped when the call ended while it started): the model of main before the fix refuses each (exit 20).
REFUSED_BY_MAIN = {
    ("ExecutionSteerAndClaim", "expire-restore"),
    ("TicoMeetCallAccess", "rejoin-before-removal-check"),
    ("TicoMeetCallAccess", "end-while-recorder-starts"),
}
# The runner's recorded runs: runner-rs `cargo test fv_trace` with FV_TRACE_DIR set writes each as
# <Model>-<run>.jsonl (runner-rs/src/fv_trace.rs). Each is (model, run, hidden, {config: the exit it must give}).
# `hidden` is everystate conform's -hidden: the model steps before the observed one that the run does not show (the
# turn's end inside release's wait).
# A race run whose schedule must reach the race is also checked against the model of main before the fix, which must
# refuse it (20) at that step: a run that main's model allows never got to the race. (20, N) pins the refusal to the
# run's line N, the race step itself, so a run refused earlier for another reason does not pass for it.
RUST_TRACES = [
    ("CodexReleaseHost", "handoff", 0, {"CodexReleaseHost.cfg": 0}),
    ("CodexReleaseHost", "lost-before-release", 0, {"CodexReleaseHost.cfg": 0}),
    ("CodexReleaseHost", "lost-kept", 0, {"CodexReleaseHost.cfg": 0}),
    ("CodexReleaseHost", "lost-after-park", 0, {"CodexReleaseHost.cfg": 0}),
    ("CodexReleaseHost", "turn-running", 0, {"CodexReleaseHost.cfg": 0}),
    # TurnEnds1 comes inside release's wait for the interrupted turn, before Park1.
    ("CodexReleaseHost", "interrupt-ends", 1, {"CodexReleaseHost.cfg": 0}),
    ("CodexReleaseHost", "interrupt-timeout", 0, {"CodexReleaseHost.cfg": 0}),
    ("RunnerUpdateDrain", "normal", 0, {"RunnerUpdateDrain.cfg": 0}),
    ("RunnerUpdateDrain", "decide-race", 0, {"RunnerUpdateDrain.cfg": 0, "RunnerUpdateDrain.broken.cfg": (20, 6)}),
    ("RunnerUpdateDrain", "drain", 0, {"RunnerUpdateDrain.cfg": 0}),
]
RUST_TEST = ["cargo", "test", "--locked", "fv_trace", "--", "--test-threads=1"]
TIMEOUT_S = 300
# A first `cargo test` builds the whole runner-rs test binary.
RUST_TIMEOUT_S = 1800
# Checks run at once: each is its own process and shares nothing. One at a time on a computer people and bots share.
WORKERS = 4 if os.environ.get("GITHUB_ACTIONS") == "true" else 1


class Missing(Exception):
    """A tool the check needs is not on this computer."""


class TimedOut(Missing):
    """A run went past TIMEOUT_S: it says nothing either way, so it is not checked."""


@dataclass
class Result:
    name: str
    ok: bool | None  # None: not checked
    detail: str
    missing: bool = False  # not checked because a tool is not here (never a run that timed out): --skip-missing
    optional: bool = False  # not checked here counts for nothing (the runner-rs runs on a computer without cargo)


def not_checked(name, exc):
    return Result(name, None, f"not checked: {exc}", missing=not isinstance(exc, TimedOut))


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


# The words that open a section of a .cfg; any other line continues the section above it.
CFG_SECTION = re.compile(
    r"^(SPECIFICATION|INIT|NEXT|CONSTANTS?|INVARIANTS?|PROPERT(Y|IES)|CHECK_DEADLOCK|SYMMETRY|VIEW|ALIAS"
    r"|(ACTION_)?CONSTRAINTS?|POSTCONDITION)\b"
)


def invariants_continue(lines):
    """Whether a line below an INVARIANT(S) line names more of them: promises() reads only the line itself."""
    section = ""
    for line in lines:
        opened = CFG_SECTION.match(line)
        if opened:
            section = opened.group(1)
        elif section.startswith("INVARIANT"):
            return True
    return False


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
            if invariants_continue(lines):
                problems.append(
                    f"{cfg.name}: names its invariants on the INVARIANTS line itself, not on lines below it"
                )
        if [x for x in g if x != "ApplyFixes = TRUE"] != [x for x in b if x != "ApplyFixes = FALSE"]:
            problems.append(f"{broken.name}: differs from {good.name} in more than ApplyFixes")
    for path, spec, cfg, want, breaks in FIXTURES:
        missing = [needed for needed in (path, f"{spec}.tla", cfg) if not (formal / needed).is_file()]
        problems += [f"trace fixture: {needed} is missing" for needed in missing]
        if missing:
            continue
        where = f"trace fixture {path} under {cfg}"
        if want != 12:
            if breaks is not None:
                problems.append(f"{where}: only an exit 12 names the invariant it breaks ({breaks}, exit {want})")
        elif breaks is None:
            problems.append(f"{where}: exit 12 must name the invariant the run breaks")
        elif breaks not in promises((formal / cfg).read_text(encoding="utf-8")):
            problems.append(f"{where}: {breaks} is not one of the promises {cfg} checks")
    for spec, test, _ in PY_TRACES:
        if not (formal / f"{spec}.tla").is_file():
            problems.append(f"backend trace: {spec}.tla is missing")
        if not (formal.parent / test).is_file():
            problems.append(f"backend trace: {test} is missing")
    for spec, run_name, _, wants in RUST_TRACES:
        for needed in (f"{spec}.tla", *wants):
            if not (formal / needed).is_file():
                problems.append(f"runner-rs run {spec}-{run_name}: {needed} is missing")
    return problems


def run(cmd, cwd, env=None, timeout=TIMEOUT_S):
    try:
        done = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout, env=env, check=False)
    except subprocess.TimeoutExpired:
        raise TimedOut(f"{' '.join(Path(str(part)).name for part in cmd[-3:])} ran past {timeout} s") from None
    return done.returncode, done.stdout, done.stderr


def last_json(stdout):
    for line in reversed(stdout.strip().splitlines()):
        try:
            return json.loads(line)
        except ValueError:
            continue
    return {}


MAIN_KEEPS = re.compile(r"^\\\*\s*main keeps:\s*(\w+)", re.M)


def promises(cfg_text):
    """The invariants a config checks, TypeOK left out."""
    names = []
    for line in config_lines(cfg_text):
        if line.startswith("INVARIANT"):
            names += line.split()[1:]
    return [name for name in names if name != "TypeOK"]


def check_spec(everystate, name, cfg, want_ok, formal=FORMAL, only=None):
    """Model-check `name` under `cfg`: with the fixes it must pass, without them it must break an invariant. With
    `only`, the config checks TypeOK and that one invariant (a copy, written beside nothing in formal/)."""
    label = f"{name} ({cfg})" if only is None else f"{name} ({cfg}, {only} alone)"
    with tempfile.TemporaryDirectory(prefix="formal-") as tmp:
        path = cfg
        if only is not None:
            lines = [
                line
                for line in (formal / cfg).read_text(encoding="utf-8").splitlines()
                if not line.lstrip().startswith("INVARIANT")
            ]
            path = str(Path(tmp) / cfg)
            Path(path).write_text("\n".join([*lines, f"INVARIANTS TypeOK {only}", ""]), encoding="utf-8")
        try:
            code, out, err = run([*everystate, "-json", "-config", path, f"{name}.tla"], formal)
        except TimedOut as exc:
            return Result(label, None, f"not checked: {exc}")
    found = last_json(out)
    status = found.get("status", "")
    if want_ok:
        ok = code == 0 and status == "ok"
        detail = f"ok, {found.get('distinct', '?')} distinct states, depth {found.get('depth', '?')}"
    else:
        # Alone, the promise itself must be what breaks: a TypeOK failure says nothing about it.
        ok = code == 12 and status == "invariant" and (only is None or found.get("name") == only)
        steps = [step.get("action") or "Init" for step in found.get("trace", [])]
        detail = f"breaks {found.get('name', '?')} as expected: {' -> '.join(steps)}"
    if not ok:
        want = "status ok" if want_ok else f"{only or 'an invariant'} broken (exit 12)"
        why = found.get("message") or found.get("name") or (err or out).strip()[-400:]
        detail = f"wanted {want}, got exit {code} status {status or '?'}: {why}"
    return Result(label, ok, detail)


def conform(everystate, trace, name, cfg, want, formal=FORMAL, breaks=None, hidden=0):
    """Conform `trace` to `name` under `cfg` (with everystate's -hidden `hidden`): everystate must exit `want`, or with
    `want` (20, N) refuse the trace at its line N, and at exit 12 the invariant the run breaks must be `breaks`."""
    want, at = want if isinstance(want, tuple) else (want, None)
    label = f"conform {Path(trace).name} to {name} ({cfg})"
    extra = ["-hidden", str(hidden)] if hidden else []
    cmd = [*everystate, "conform", "-json", *extra, "-trace", str(trace), "-config", cfg, f"{name}.tla"]
    try:
        code, out, err = run(cmd, formal)
    except TimedOut as exc:
        return Result(label, None, f"not checked: {exc}")
    if want == 12 and code == 12:
        broke = last_json(out).get("name")
        if broke == breaks:
            return Result(label, True, f"exit 12, breaks {broke}, as expected")
        return Result(label, False, f"wanted {breaks} broken (exit 12), got exit 12 breaking {broke or '?'}")
    found = last_json(out)
    if code == want and at is not None and found.get("line") != at:
        return Result(
            label, False, f"refused at line {found.get('line', '?')}, not at line {at}: {found.get('message')}"
        )
    if code == want:
        return Result(label, True, f"exit {code} as expected" + (f" at line {at}" if at else ""))
    why = found.get("message") or " ".join((out + err).strip().splitlines()[:6])
    return Result(label, False, f"wanted exit {want}, got {code}: {why}")


@dataclass(frozen=True)
class Harness:
    """A Vitest file under web/ that drives the real code and, with `env`=1, prints each observation as one
    `<prefix> <run> {json}` line, for the runs named in `runs`."""

    label: str
    test: str
    env: str
    prefix: str
    spec: str
    runs: tuple[str, ...]


HELD = Harness(
    "held.ts trace",
    "src/data/held.trace.test.ts",
    "VITE_HELD_TRACE",
    "HELD_TRACE",
    "HeldWrites",
    ("queue", "clear-during-flush"),
)
HARNESSES = (
    HELD,
    Harness(
        "stream.ts trace",
        "src/live/stream.trace.test.ts",
        "VITE_LIVE_STREAM_TRACE",
        "LIVE_STREAM_TRACE",
        "LiveStream",
        ("lifecycle", "races"),
    ),
    Harness(
        "session.ts trace",
        "src/features/calls/session.trace.test.ts",
        "VITE_CALL_TRACE",
        "CALL_TRACE",
        "TicoWebCallLifecycle",
        ("call", "races", "sign-out", "sign-out-live", "load-fail"),
    ),
)
LIVE_RUNS = HELD.runs


def trace_lines(output, prefix="HELD_TRACE"):
    """{run: the observations the trace test printed for it (`<prefix> <run> {json}`), in order, as JSON Lines}."""
    runs = {}
    for name, line in re.findall(rf"^{re.escape(prefix)} ([\w-]+) (\{{.*\}})\s*$", output, re.M):
        runs[name] = runs.get(name, "") + f"{line}\n"
    return runs


def record_trace(harness, dest, root=ROOT):
    """Run the harness's test with its env set and write each run it observed to `dest`/<run>.jsonl: the real code,
    one observation per step."""
    web = root / "web"
    vitest = web / "node_modules" / ".bin" / "vitest"
    if not vitest.is_file():
        raise Missing(f"web/node_modules is missing (run scripts/dev_setup.sh): the {harness.label} was not recorded")
    env = {**os.environ, harness.env: "1"}
    code, out, err = run([str(vitest), "run", "--maxWorkers=1", "--silent=false", harness.test], web, env)
    runs = trace_lines(out + err, harness.prefix)
    if code != 0 or sorted(runs) != sorted(harness.runs):
        tail = (out + err).strip().splitlines()[-15:]
        raise RuntimeError(
            f"the {harness.label} test failed or printed runs {sorted(runs)}, not {list(harness.runs)}:\n"
            + "\n".join(tail)
        )
    for name, lines in runs.items():
        (Path(dest) / f"{name}.jsonl").write_text(lines, encoding="utf-8")


def harness_results(everystate, harness, dest, formal=FORMAL):
    """The recorded runs against the model: held.ts as live_results says, every other run conforms to <Spec>.cfg."""
    if harness == HELD:
        return live_results(everystate, dest, formal)
    return [
        conform(everystate, dest / f"{name}.jsonl", harness.spec, f"{harness.spec}.cfg", 0, formal)
        for name in harness.runs
    ]


def live_results(everystate, dest, formal=FORMAL):
    """The recorded runs against the model: `queue` conforms; `clear-during-flush` as HELD_DROP_FIXED says."""
    results = [conform(everystate, dest / "queue.jsonl", "HeldWrites", "HeldWrites.cfg", 0, formal)]
    race = dest / "clear-during-flush.jsonl"
    if HELD_DROP_FIXED:
        results.append(conform(everystate, race, "HeldWrites", "HeldWrites.cfg", 0, formal))
        return results
    for cfg, want in (("HeldWrites.cfg", 20), ("HeldWrites.broken.cfg", 12)):
        result = conform(everystate, race, "HeldWrites", cfg, want, formal, HELD_DROP_BREAKS if want == 12 else None)
        if result.ok:
            result.detail += (
                ": held.ts still drops a write held while a send is out (known; the queue fix sets HELD_DROP_FIXED)"
            )
        elif cfg == "HeldWrites.cfg" and result.detail.startswith("wanted exit 20, got 0"):
            result.detail = "held.ts now keeps the write: set HELD_DROP_FIXED = True in scripts/check_formal.py"
        results.append(result)
    return results


def find_pytest(root=ROOT):
    """A Python that has pytest, as a command list: the repository's .venv (it has the backend's packages), else this
    one. A probe that hangs is a timeout, never a missing pytest, unless a later Python has it."""
    hung = None
    for python in (root / ".venv" / "bin" / "python", Path(sys.executable)):
        if python.is_file():
            try:
                found = subprocess.run(
                    [str(python), "-c", "import pytest"], capture_output=True, timeout=60, check=False
                )
            except OSError:
                continue
            except subprocess.TimeoutExpired:
                hung = python
                continue
            if found.returncode == 0:
                return [str(python), "-m", "pytest"]
    if hung is not None:
        raise TimedOut(f"{hung} -c 'import pytest' ran past 60 s: the backend traces were not recorded")
    raise Missing("pytest is not installed (run scripts/dev_setup.sh): the backend traces were not recorded")


def python_trace(dest, pytest, root=ROOT):
    """Run the backend trace harnesses with TICO_FORMAL_TRACE_DIR=`dest`: each run is written there as
    <model>-<run>.jsonl. A failing harness or a run it did not write is an error."""
    env = {**os.environ, "TICO_FORMAL_TRACE_DIR": str(dest)}
    tests = [test for _, test, _ in PY_TRACES]
    code, out, err = run([*pytest, "-q", "-n", "2", "-p", "no:cacheprovider", *tests], root, env)
    missing = [
        f"{spec}-{name}"
        for spec, _, names in PY_TRACES
        for name in names
        if not (dest / f"{spec}-{name}.jsonl").is_file()
    ]
    if code != 0 or missing:
        tail = (out + err).strip().splitlines()[-15:]
        raise RuntimeError(
            f"the backend trace tests failed (exit {code}) or did not write {missing}:\n" + "\n".join(tail)
        )


def python_results(everystate, dest, formal=FORMAL):
    """Each backend run conforms to its fixed model; a run in REFUSED_BY_MAIN is refused by the model of main."""
    results = []
    for spec, _, names in PY_TRACES:
        for name in names:
            trace = dest / f"{spec}-{name}.jsonl"
            results.append(conform(everystate, trace, spec, f"{spec}.cfg", 0, formal))
            if (spec, name) in REFUSED_BY_MAIN:
                results.append(conform(everystate, trace, spec, f"{spec}.broken.cfg", 20, formal))
    return results


def rust_trace(dest, root=ROOT):
    """Run runner-rs's `fv_trace` tests with FV_TRACE_DIR=`dest`: each writes the run of the real code it drove."""
    cargo = shutil.which("cargo")
    if not cargo:
        raise Missing("cargo is not installed: the runner-rs runs were not recorded")
    env = {**os.environ, "FV_TRACE_DIR": str(dest)}
    code, out, err = run([cargo, *RUST_TEST[1:]], root / "runner-rs", env, timeout=RUST_TIMEOUT_S)
    want = sorted(f"{spec}-{name}.jsonl" for spec, name, _, _ in RUST_TRACES)
    got = sorted(p.name for p in Path(dest).glob("*.jsonl"))
    if code != 0 or got != want:
        tail = (out + err).strip().splitlines()[-15:]
        raise RuntimeError(
            f"the runner-rs fv_trace tests exited {code} and wrote {got}, not {want}:\n" + "\n".join(tail)
        )


def rust_results(everystate, dest, formal=FORMAL):
    """Each recorded runner-rs run against each config RUST_TRACES names, with the exit it must give."""
    results = []
    for spec, name, hidden, wants in RUST_TRACES:
        for cfg, want in wants.items():
            results.append(
                conform(everystate, Path(dest) / f"{spec}-{name}.jsonl", spec, cfg, want, formal, hidden=hidden)
            )
    return results


def spec_results(everystate, spec, formal=FORMAL):
    """One spec: its config must pass, and its broken config must break each promise alone."""
    results = [check_spec(everystate, spec.stem, f"{spec.stem}.cfg", True, formal)]
    broken = formal / f"{spec.stem}.broken.cfg"
    if broken.is_file():
        text = broken.read_text(encoding="utf-8")
        kept = set(MAIN_KEEPS.findall(text))
        for promise in promises(text) or [None]:
            results.append(check_spec(everystate, spec.stem, broken.name, promise in kept, formal, only=promise))
    return results


def fixture_results(everystate, fixture, formal=FORMAL):
    path, name, cfg, want, breaks = fixture
    if not (formal / path).is_file():
        return []
    return [conform(everystate, formal / path, name, cfg, want, formal, breaks)]


def web_trace_results(everystate, harness, formal=FORMAL, root=ROOT):
    with tempfile.TemporaryDirectory(prefix="web-trace-") as tmp:
        try:
            record_trace(harness, Path(tmp), root)
        except Missing as exc:
            return [not_checked(harness.label, exc)]
        except RuntimeError as exc:
            return [Result(harness.label, False, str(exc))]
        return harness_results(everystate, harness, Path(tmp), formal)


def backend_trace_results(everystate, formal=FORMAL, root=ROOT):
    with tempfile.TemporaryDirectory(prefix="backend-trace-") as tmp:
        try:
            python_trace(Path(tmp), find_pytest(root), root)
        except Missing as exc:
            return [not_checked("backend traces", exc)]
        except RuntimeError as exc:
            return [Result("backend traces", False, str(exc))]
        return python_results(everystate, Path(tmp), formal)


def rust_trace_results(everystate, formal=FORMAL, root=ROOT, require_rust=False):
    with tempfile.TemporaryDirectory(prefix="rust-trace-") as tmp:
        try:
            rust_trace(Path(tmp), root)
        except TimedOut as exc:
            return [not_checked("runner-rs runs", exc)]
        except Missing as exc:
            why = "" if require_rust else " (skipped: without --require-rust a computer with no cargo passes)"
            return [Result("runner-rs runs", None, f"not checked: {exc}{why}", missing=True, optional=not require_rust)]
        except RuntimeError as exc:
            return [Result("runner-rs runs", False, str(exc))]
        return rust_results(everystate, Path(tmp), formal)


def check(everystate, trace=True, formal=FORMAL, root=ROOT, rust=False, require_rust=False, workers=WORKERS):
    """Every check, `workers` at a time. The results come back in one fixed order whatever finishes first."""
    jobs: list[
        Callable[[], list[Result]]
    ] = []  # the runner's compile is the longest: it starts first, and its results still come last
    if rust:
        jobs.append(partial(rust_trace_results, everystate, formal, root, require_rust))
    jobs += [partial(spec_results, everystate, spec, formal) for spec in sorted(formal.glob("*.tla"))]
    jobs += [partial(fixture_results, everystate, fixture, formal) for fixture in FIXTURES]
    if trace:
        jobs += [partial(web_trace_results, everystate, harness, formal, root) for harness in HARNESSES]
        jobs.append(partial(backend_trace_results, everystate, formal, root))
    with ThreadPoolExecutor(workers) as pool:
        done = [future.result() for future in [pool.submit(job) for job in jobs]]
    if rust:
        done.append(done.pop(0))
    return [Result("layout", False, p) for p in lint(formal)] + [result for results in done for result in results]


def exit_status(results, skip_missing=False):
    """0 all passed, 1 something failed, 2 something that counts was not checked. With `skip_missing`, a run left
    unchecked only because a tool is not here does not count (never a timeout)."""
    if any(r.ok is False for r in results):
        return 1
    left_out = [r for r in results if r.ok is None and not r.optional and not (skip_missing and r.missing)]
    return 2 if left_out else 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--offline", action="store_true", help="use an installed everystate only")
    parser.add_argument("--no-trace", action="store_true", help="leave out the fresh web and backend trace runs")
    parser.add_argument("--no-rust", action="store_true", help="leave out the runner-rs runs")
    parser.add_argument(
        "--require-rust", action="store_true", help="count the runner-rs runs as not checked when cargo is missing"
    )
    parser.add_argument("--lint", action="store_true", help="only the layout rules")
    parser.add_argument(
        "--skip-missing",
        action="store_true",
        help="exit 0 when nothing failed and only a missing tool (never a timeout) left a run unchecked (pre-push)",
    )
    args = parser.parse_args(argv)
    if args.lint:
        problems = lint()
        for problem in problems:
            print(f"check_formal: {problem}", file=sys.stderr)
        print("check_formal: layout ok" if not problems else f"check_formal: {len(problems)} layout problems")
        return 1 if problems else 0
    try:
        everystate = find_everystate(args.offline)
        results = check(everystate, trace=not args.no_trace, rust=not args.no_rust, require_rust=args.require_rust)
    except Missing as exc:
        print(f"check_formal: not checked: {exc}", file=sys.stderr)
        return 2
    for result in results:
        mark = {True: "ok  ", False: "FAIL", None: "SKIP"}[result.ok]
        print(f"{mark} {result.name}: {result.detail}")
    failed = [r for r in results if r.ok is False]
    unchecked = [r for r in results if r.ok is None and not r.optional]
    skipped = [r for r in results if r.ok is None and r.optional]
    passed = len(results) - len(failed) - len(unchecked) - len(skipped)
    print(
        f"check_formal: {passed} passed, {len(failed)} failed, {len(unchecked)} not checked"
        + (f", {len(skipped)} skipped" if skipped else "")
    )
    return exit_status(results, args.skip_missing)


if __name__ == "__main__":
    sys.exit(main())
