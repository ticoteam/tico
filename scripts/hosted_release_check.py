#!/usr/bin/env python3
"""Manual validation controls, separate from the immutable candidate.

Only ephemeral GitHub-hosted or RunsOn Ubuntu VMs may reclaim the fixed unused SDKs.
Never tags, publishes, deploys, or uses a production installation.
"""

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import re
import shutil
import stat
import subprocess
import sys
import sysconfig
import threading
import time

GIB = 1024**3
UNUSED_SDKS = ("/usr/local/lib/android", "/usr/share/dotnet", "/opt/ghc", "/usr/local/.ghcup")
LOG_LIMIT = 5 * 1024**2
# A python part's pytest writes where each worker is (scripts/pytest_probe) into the report; the gate's own log holds
# pytest's output until the check ends, so a watcher says a stall or a lost worker in the job log while the VM lives.
PROBE_PLUGIN = Path(__file__).resolve().with_name("pytest_probe")
PROBE_DIR = "pytest-probe"
STALL_SECONDS = 300  # past faulthandler_timeout (120 s), so its thread dump is already in the shard log
WATCH_SECONDS = 15
SUMMARY_RECORDS = 40
RECORD_BYTES = 64 * 1024  # a probe state file is well under 2 KiB
EVENT_BYTES = 1024**2  # read per poll from one events file
PROBE_FILES = 400  # record files and events files read per poll: the probe writes at most 200 (FILE_LIMIT)


def require(ok, reason):
    if not ok:
        raise RuntimeError(reason)


def inputs(env):
    sha, previous = env.get("CANDIDATE_SHA", ""), env.get("PREVIOUS_RELEASE", "")
    require(re.fullmatch(r"[0-9a-f]{40}", sha), "candidate must be a full lowercase commit SHA")
    require(re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", previous), "previous must be an explicit stable release tag")
    return sha, previous


def runs_on(env):
    """A RunsOn VM: one EC2 instance launched for this one job and terminated after it."""
    instance = env.get("RUNS_ON_INSTANCE_ID", "")
    return re.fullmatch(r"i-[0-9a-f]{8,17}", instance) is not None and env.get("RUNNER_NAME", "").startswith(
        f"runs-on--{instance}--"
    )


def ci_pool(env):
    """A VM of Tico's CI pool (ci-runner/): also launched for one job. Its boot script names the runner and sets the hook."""
    return (
        re.fullmatch(r"tico-public-[248]cpu-x64-[a-z2-7]{12}", env.get("RUNNER_NAME", "")) is not None
        and env.get("ACTIONS_RUNNER_HOOK_JOB_STARTED") == "/opt/no-forks.sh"
    )


def hosted(env):
    kind = env.get("TICO_HOSTED_ENVIRONMENT")
    require(
        env.get("GITHUB_ACTIONS") == "true"
        and (kind == "github-hosted" or (kind == "runs-on" and runs_on(env)) or (kind == "ci-pool" and ci_pool(env)))
        and env.get("RUNNER_OS") == "Linux"
        and env.get("RUNNER_ARCH") == "X64"
        and platform.system() == "Linux"
        and platform.machine() == "x86_64",
        "requires an ephemeral GitHub-hosted, RunsOn or CI pool Linux x64 VM; never run on a user or bot host",
    )


def output(command, cwd=None):
    return subprocess.check_output(command, cwd=cwd, text=True).strip()


def source(root, sha):
    require(output(["git", "rev-parse", "HEAD"], root) == sha, "candidate HEAD differs from requested SHA")
    require(
        not output(["git", "status", "--porcelain", "--untracked-files=normal"], root), "candidate source is not clean"
    )
    return output(["git", "rev-parse", "HEAD^{tree}"], root)


def capacity(root, minimum, env):
    hosted(env)  # Must precede every possible SDK removal.
    before, removed = shutil.disk_usage(root).free, []
    for name in UNUSED_SDKS:
        if shutil.disk_usage(root).free >= minimum:
            break
        path = Path(name)
        if not path.is_dir() or path.is_symlink() or path.resolve() != path or path.stat().st_uid != 0:
            continue
        subprocess.run(["sudo", "rm", "-rf", "--", name], check=True)
        removed.append(name)
    after = shutil.disk_usage(root).free
    result = {"free_before": before, "free_after": after, "required": minimum, "removed_unused_sdks": removed}
    print(json.dumps({"disk_preflight": result}), flush=True)
    require(after >= minimum, "insufficient ephemeral disk capacity; gate was not started")
    return result


def fingerprint(root, kind):
    if kind == "runner":
        paths = [root / "runner-rs" / name for name in ("build.rs", "Cargo.toml", "Cargo.lock")]
        paths += list((root / "runner-rs/src").rglob("*"))
        paths += list((root / "runner-rs/harnesses").glob("*.toml"))
        named = [(p.relative_to(root).as_posix(), p) for p in paths if p.is_file()]
    else:
        crate = root / "relay-rs"
        paths = [crate / name for name in ("build.rs", "Cargo.toml", "Cargo.lock")]
        paths += list((crate / "src").iterdir())
        named = [(p.relative_to(crate).as_posix(), p) for p in paths if p.is_file()]
    digest = hashlib.sha256()
    for name, path in sorted(named):
        data = path.read_bytes()
        digest.update(f"{name}\0{len(data)}\0".encode())
        digest.update(data)
    return digest.hexdigest()[:16]


def native_binaries(root):
    result = {}
    for kind, crate, name in (("runner", "runner-rs", "tico-runner"), ("relay", "relay-rs", "tico-screen-relay")):
        binary = root / crate / "target/release" / name
        actual = output([str(binary), "--build-id"]).split()[-1]
        expected = fingerprint(root, kind)
        require(actual == expected, kind + " native binary does not match the candidate source")
        result[kind] = {
            "path": str(binary),
            "build_id": actual,
            "expected_build_id": expected,
            "sha256": hashlib.sha256(binary.read_bytes()).hexdigest(),
        }
        if kind == "runner":
            result[kind]["version"] = output([str(binary), "--version"])
    return result


def install_probe(site):
    """Every pytest this venv runs loads the probe, through a pytest11 entry point in its site-packages: no plugin
    name in the environment that a test's own pytest, under another PYTHONPATH or interpreter, would fail to import.
    The release venv lives and dies with this VM."""
    shutil.copyfile(PROBE_PLUGIN / "tico_pytest_probe.py", site / "tico_pytest_probe.py")
    info = site / "tico_pytest_probe-1.dist-info"
    info.mkdir(exist_ok=True)
    (info / "METADATA").write_text("Metadata-Version: 2.1\nName: tico-pytest-probe\nVersion: 1\n")
    (info / "entry_points.txt").write_text("[pytest11]\ntico_pytest_probe = tico_pytest_probe\n")


def probe_env(env, directory):
    """The gate's environment with the probe recording into `directory`. Selection, scheduling and exit codes stay the
    candidate's; a pytest without the probe installed ignores the variable."""
    clean = {name: value for name, value in env.items() if name != "TICO_PYTEST_PROBE_OWNER"}
    return {**clean, "TICO_PYTEST_PROBE_DIR": str(directory)}


def read_regular(path, offset=0, limit=RECORD_BYTES):
    """At most `limit` bytes of a regular file, never through a link: the probe's directory is the candidate's to write,
    and a FIFO or device there must not hold the watcher or collect (opened without blocking, then refused)."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except OSError:
        return None
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            return None
        stream.seek(offset)
        return stream.read(limit)


def probe_files(directory, pattern):
    return sorted(directory.glob(pattern))[:PROBE_FILES] if directory.is_dir() else []


def number(value):
    """A time to reckon with: JSON's NaN and Infinity, and an integer too big for a float, are not."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def usable(record):
    """A state record whose times can be reckoned with; any other is skipped alone, never the whole poll."""
    return isinstance(record, dict) and all(number(record.get(name, 0)) for name in ("since", "updated_at"))


def probe_records(directory):
    records = []
    for path in probe_files(directory, "*.json"):
        data = read_regular(path)
        try:
            record = json.loads(data) if data else None
        except ValueError:
            continue
        if isinstance(record, dict) and usable(record) and "worker" in record:
            records.append(record)
    return records


def one_line(text):
    """A record's text, printed: names and reasons come from the candidate's tests, so a line break or other control
    character in them is escaped and can never start a line of its own (a GitHub workflow command)."""
    return "".join(c if c.isprintable() else repr(c)[1:-1] for c in text)[:2000]


def where(record, now):
    """One worker's state in a few words: the test and phase it is in, or the last test it finished."""
    name = f"{record.get('worker')} (pid {record.get('pid')})"
    age = round(now - record.get("since", now))
    if record.get("state") == "running":
        return f"{name} in {record.get('test')} ({record.get('phase')}) for {age}s"
    last = record.get("last") if isinstance(record.get("last"), dict) else None
    after = f"after {last.get('test')} ({last.get('outcome')})" if last else "before any test"
    return f"{name} {record.get('state')} {age}s, {after}"


class ProbeWatch:
    """Reads the probe's record while the gate runs: a worker xdist reports down, a test past STALL_SECONDS, and a
    whole run with no progress for that long each become one line, said once."""

    def __init__(self, directory, stall=STALL_SECONDS):
        self.directory, self.stall = directory, stall
        self.read = {}  # events file: bytes already read
        self.said = set()
        self.quiet = None
        self.down = {}  # pid of a worker xdist reported down: its reason

    def events(self):
        for path in probe_files(self.directory, "events-*.jsonl"):
            data = read_regular(path, self.read.get(path, 0), EVENT_BYTES)
            if not data:
                continue
            complete = data[: data.rfind(b"\n") + 1]
            self.read[path] = self.read.get(path, 0) + len(complete)
            for line in complete.splitlines():
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict):
                    yield event

    def poll(self, now):
        lines = []
        for event in self.events():
            if event.get("event") == "down" and event.get("error"):
                state = event.get("state") if usable(event.get("state")) else None
                at = event.get("at") if number(event.get("at")) else now
                found = where(state, at) if state else "it left no record"
                if event.get("state") is not None and state is None:
                    found = "its record is unreadable"
                lines.append(f"pytest-probe: worker {event.get('worker')} down ({event['error']}); {found}")
                if state:
                    self.down[state.get("pid")] = event["error"]
        # A worker reported down keeps its last record (for the collect summary), but it is neither stalled nor live.
        records = [record for record in probe_records(self.directory) if record.get("pid") not in self.down]
        for record in records:
            key = tuple(record.get(name) for name in ("worker", "pid", "test", "phase", "since"))
            if (
                record.get("state") == "running"
                and now - record.get("since", now) >= self.stall
                and key not in self.said
            ):
                self.said.add(key)
                lines.append(f"pytest-probe: stalled: {where(record, now)}")
        progress = max((record.get("updated_at", 0) for record in records), default=None)
        if progress is not None and now - progress >= self.stall and self.quiet != progress:
            self.quiet = progress
            live = [where(record, now) for record in records if record.get("state") != "exited"]
            lines.append(
                f"pytest-probe: no test progress for {round(now - progress)}s; "
                + ("; ".join(live) if live else "no test process left running")
            )
        return [one_line(line) for line in lines]


def probe_summary(directory, now):
    """At collect, after a finish or a cancellation: the last state of every test process, newest first, with the
    reason of each worker xdist reported down."""
    watcher = ProbeWatch(directory)
    # Every worker xdist reported down, also one that died before writing any state of its own.
    lines = [line for line in watcher.poll(now) if line.startswith("pytest-probe: worker ")]
    lines = [line.replace("pytest-probe: ", "pytest-probe at collect: ", 1) for line in lines]
    records = sorted(probe_records(directory), key=lambda record: record.get("updated_at", 0), reverse=True)
    for record in records[:SUMMARY_RECORDS]:
        down = watcher.down.get(record.get("pid"))
        lines.append(f"pytest-probe at collect: {where(record, now)}" + (f"; worker down ({down})" if down else ""))
    return [one_line(line) for line in lines]


def diagnose(read):
    """The probe's lines, or one line saying why they could not be read: a diagnostic never fails the gate."""
    try:
        return read()
    except Exception as error:  # noqa: BLE001 - any fault in reading the record is reported, never raised
        return [one_line(f"pytest-probe: record unreadable ({type(error).__name__}: {error})")]


def watch(directory, stop):
    watcher = ProbeWatch(directory)
    stopped = False
    while not stopped:
        stopped = stop.wait(WATCH_SECONDS)  # once stopped, one last poll: a worker lost just before the gate ended
        for line in diagnose(lambda: watcher.poll(time.time())):
            sys.stdout.write(line + "\n")
            sys.stdout.flush()


PARTS = ("product", "python", "browser")


def gate_command(root, previous, part, shard):
    """The candidate's own gate command for this VM's slice, or None when another VM covers it.

    A candidate frozen before `--part` existed runs its whole unchanged gate on the product VM; the other VMs then
    have nothing of their own to check, and one frozen before browser shards runs every browser script on the first
    browser VM."""
    require(part in PARTS or part is None, "unknown gate part")
    require(
        shard is None or (part in ("python", "browser") and re.fullmatch(r"[1-9][0-9]*/[1-9][0-9]*", shard)),
        "a shard must be K/N and only for the python or browser part",
    )
    command = [sys.executable, "scripts/release_checks.py", "--release", "--previous", previous]
    if part is None:
        return command
    gate = (root / "scripts/release_checks.py").read_text()
    if "add_argument('--part'" not in gate:
        return command if part == "product" else None
    if part == "browser" and shard and "def browser_shard" not in gate:
        return command + ["--part", "browser"] if shard.startswith("1/") else None
    return command + ["--part", part] + (["--shard", shard] if shard else [])


def collect(temp, report):
    """Only bounded text logs from this gate's own temp directory, never home/config/DB."""
    budget = 50 * 1024**2
    log_root = temp / "tico-release-gate"
    require(not log_root.is_symlink(), "gate log root must not be a link")
    for path in sorted(log_root.glob("tico-release-check-*/*.log")):
        if not path.is_file() or path.is_symlink() or path.parent.is_symlink() or budget <= 0:
            continue
        length = min(path.stat().st_size, LOG_LIMIT, budget)
        with path.open("rb") as stream:
            stream.seek(-length, os.SEEK_END)
            data = stream.read(length)
        (report / (path.parent.name + "-" + path.name)).write_bytes(data)
        budget -= len(data)


def log_line(log, line):
    log.write(line.encode())
    if log.tell() > LOG_LIMIT:
        log.seek(-LOG_LIMIT // 2, os.SEEK_END)
        tail = log.read()
        log.seek(0)
        log.truncate()
        log.write(tail)
    log.flush()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("prepare", "run", "collect"))
    parser.add_argument("--part", choices=PARTS, help="run: this VM's slice of the candidate's gate")
    parser.add_argument("--shard", help="run --part python or browser: group K/N")
    parser.add_argument("--plan", help="run --suite: the incremental plan (scripts/release_increment.py)")
    parser.add_argument("--suite", help="run: one VM of an incremental plan, by its name (python-1, browser-2, ...)")
    args = parser.parse_args()
    hosted(os.environ)
    sha, previous = inputs(os.environ)
    temp = Path(os.environ["RUNNER_TEMP"])
    root = Path(os.environ["GITHUB_WORKSPACE"]) / "candidate"
    report = temp / "release-validation-report"
    report.mkdir(mode=0o700, exist_ok=True)
    if args.mode == "collect":
        collect(temp, report)
        for line in diagnose(lambda: probe_summary(report / PROBE_DIR, time.time())):
            print(line, flush=True)
        return 0
    receipt = {
        "candidate_sha": sha,
        "previous_release": previous,
        "workflow_sha": os.environ["TICO_VALIDATION_WORKFLOW_SHA"],
        "run_id": os.environ["GITHUB_RUN_ID"],
        "run_attempt": os.environ["GITHUB_RUN_ATTEMPT"],
        "architecture": platform.machine(),
        "python": platform.python_version(),
        "cpu_count": os.cpu_count(),
        "started_unix": time.time(),
        "mode": args.mode,
        "test_settings": {
            name: os.environ.get(name)
            for name in ("TICO_PYTHON_WORKERS", "TICO_UI_JOBS", "TICO_UI_SLOWDOWN", "TICO_BROWSER_CHANNEL")
        },
        "part": args.part,
        "shard": args.shard,
        "suite": args.suite,
        "plan": args.plan,
        "gate_started": False,
        "success": False,
    }
    gate_clock = None

    def checkpoint():
        (report / (args.mode + ".json")).write_text(json.dumps(receipt, indent=2) + "\n")

    try:
        receipt["control_tree"] = source(Path(__file__).resolve().parents[1], receipt["workflow_sha"])
        receipt["source_tree"] = source(root, sha)
        receipt["disk"] = capacity(root, (35 if args.mode == "prepare" else 30) * GIB, os.environ)
        receipt["docker"] = output(
            ["docker", "info", "--format", "{{.ServerVersion}} {{.Architecture}} cpus={{.NCPU}} memory={{.MemTotal}}"]
        )
        receipt["compose"] = output(["docker", "compose", "version", "--short"])
        require(not output(["docker", "ps", "-aq"]), "ephemeral Docker VM has existing containers")
        if args.mode == "prepare":
            receipt["success"] = True
            return 0
        if args.suite:
            # An incremental VM: the merge queue's suite runner, from the candidate's checkout (scripts/pr_checks.py run).
            require(
                args.plan and args.part in ("python", "browser"),
                "a suite runs with --plan, in a python or browser part",
            )
            command = [
                sys.executable,
                str(Path(__file__).with_name("pr_checks.py")),
                "run",
                args.suite,
                "--plan",
                args.plan,
                "--root",
                str(root),
            ]
        else:
            command = gate_command(root, previous, args.part, args.shard)
        if command is None:
            note = (
                "candidate predates browser shards; the first browser VM runs them all"
                if args.part == "browser"
                else "candidate predates split gates; the product VM runs its whole gate"
            )
            receipt.update({"gate_state": "covered elsewhere", "success": True, "note": note})
            print(f"Nothing to run on this VM: {note}.", flush=True)
            return 0
        gate_temp = temp / "tico-release-gate"
        gate_temp.mkdir(mode=0o700, exist_ok=True)
        env = {**os.environ, "TMPDIR": str(gate_temp)}
        # Only the VMs that test native binaries wait for the native-linux build: product and python shards 1-3
        # (release_checks.py NATIVE_SHARDS gives them the native test files; a shard without binaries refuses native tests).
        # Browser tests use none. Where the binaries were placed, they must be the candidate's.
        placed = (root / "runner-rs/target/release/tico-runner").exists()
        if (
            args.part == "python"
            and not placed
            and "native_first" not in (root / "scripts/release_checks.py").read_text()
        ):
            raise RuntimeError("candidate predates native-first python shards; every python VM needs the binaries")
        if args.part == "product" or placed:
            receipt["native_binaries"] = native_binaries(root)
            env["TICO_SCREEN_RELAY_BIN"] = receipt["native_binaries"]["relay"]["path"]
        stop, watcher = threading.Event(), None
        if args.part == "python":
            try:
                install_probe(Path(sysconfig.get_paths()["purelib"]))
            except OSError as error:  # a diagnostic never stops the gate: it runs as before, unprobed
                receipt["pytest_probe"] = f"not installed: {error}"
                print(one_line(f"pytest-probe: not installed ({error}); the gate runs without it"), flush=True)
            else:
                env = probe_env(env, report / PROBE_DIR)
                receipt["pytest_probe"] = PROBE_DIR
                watcher = threading.Thread(target=watch, args=(report / PROBE_DIR, stop), daemon=True)
                watcher.start()
        receipt.update({"command": command, "gate_start_requested": True, "gate_state": "starting"})
        checkpoint()  # Survives timeout/cancellation even when the finalizer cannot run.
        gate_clock = time.monotonic()
        with (report / "gate.log").open("w+b") as log:
            process = subprocess.Popen(
                command, cwd=root, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
            )
            receipt.update(
                {
                    "gate_started": True,
                    "gate_state": "running",
                    "gate_pid": process.pid,
                    "gate_started_unix": time.time(),
                }
            )
            checkpoint()
            for line in process.stdout:
                log_line(log, line)
                print(line, end="", flush=True)
            code = process.wait()
        stop.set()
        if watcher is not None:
            watcher.join(60)  # its last lines come before the gate's verdict; a stuck read never holds the verdict
        receipt["gate_exit"] = code
        receipt["gate_state"] = "finished"
        receipt["source_tree_after"] = source(root, sha)
        require(receipt["source_tree_after"] == receipt["source_tree"], "source tree changed during validation")
        receipt["success"] = code == 0
        return code
    except Exception as error:
        receipt["error"] = str(error)
        raise
    finally:
        receipt["finished_unix"] = time.time()
        if gate_clock is not None:
            receipt["gate_elapsed_seconds"] = round(time.monotonic() - gate_clock, 3)
        checkpoint()
        collect(temp, report)


if __name__ == "__main__":
    raise SystemExit(main())
