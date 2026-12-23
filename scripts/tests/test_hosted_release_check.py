"""Hosted validation must not reclaim local data or accept a stale native binary."""

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
from xml.etree import ElementTree

import pytest

from scripts import hosted_release_check as check
from scripts.pytest_probe import tico_pytest_probe as plugin


def test_inputs_and_host_are_checked_before_any_reclamation(tmp_path, monkeypatch):
    assert check.inputs({'CANDIDATE_SHA': 'a' * 40, 'PREVIOUS_RELEASE': 'v0.3.48'}) == ('a' * 40, 'v0.3.48')
    for sha, previous in [('main', 'v0.3.48'), ('a' * 40, 'v0.3.48;touch unwanted')]:
        with pytest.raises(RuntimeError):
            check.inputs({'CANDIDATE_SHA': sha, 'PREVIOUS_RELEASE': previous})
    monkeypatch.setattr(
        check.subprocess, 'run', lambda *a, **kw: pytest.fail('must not remove anything on a local host')
    )
    with pytest.raises(RuntimeError, match='never run on a user or bot host'):
        check.capacity(tmp_path, 30 * check.GIB, {'GITHUB_ACTIONS': 'true', 'TICO_HOSTED_ENVIRONMENT': 'self-hosted'})
    # A RunsOn VM counts only when its runner is the one launched on that instance for this job.
    vm = {'RUNS_ON_INSTANCE_ID': 'i-035ddcac4f42c1fed', 'RUNNER_NAME': 'runs-on--i-035ddcac4f42c1fed--40ef49e1-4'}
    assert check.runs_on(vm)
    for bad in (
        {**vm, 'RUNNER_NAME': 'bot-box'},
        {**vm, 'RUNS_ON_INSTANCE_ID': 'i-0'},
        {**vm, 'RUNNER_NAME': 'runs-on--i-0aaaaaaaaaaaaaaaa--1'},
        {},
    ):
        assert not check.runs_on(bad)
    with pytest.raises(RuntimeError, match='never run on a user or bot host'):
        check.capacity(tmp_path, 30 * check.GIB, {'GITHUB_ACTIONS': 'true', 'TICO_HOSTED_ENVIRONMENT': 'runs-on'})
    # So does a VM of the CI pool: its boot script names the runner and sets the hook.
    vm = {'RUNNER_NAME': 'tico-public-4cpu-x64-qawjrproojh6', 'ACTIONS_RUNNER_HOOK_JOB_STARTED': '/opt/no-forks.sh'}
    assert check.ci_pool(vm)
    for bad in ({**vm, 'RUNNER_NAME': 'bot-box'}, {'RUNNER_NAME': vm['RUNNER_NAME']}, {}):
        assert not check.ci_pool(bad)
    with pytest.raises(RuntimeError, match='never run on a user or bot host'):
        check.capacity(tmp_path, 30 * check.GIB, {'GITHUB_ACTIONS': 'true', 'TICO_HOSTED_ENVIRONMENT': 'ci-pool'})


def test_source_bytes_must_match_the_native_build_id(tmp_path, monkeypatch):
    for kind in ('runner-rs', 'relay-rs'):
        (tmp_path / kind / 'src').mkdir(parents=True)
        for name in ('Cargo.toml', 'Cargo.lock', 'build.rs', 'src/main.rs'):
            (tmp_path / kind / name).write_text(name)
        binary = tmp_path / kind / 'target/release' / ('tico-runner' if kind == 'runner-rs' else 'tico-screen-relay')
        binary.parent.mkdir(parents=True)
        binary.write_bytes(b'fictional binary')
    (tmp_path / 'runner-rs/harnesses').mkdir(parents=True)
    ids = {kind: check.fingerprint(tmp_path, kind) for kind in ('runner', 'relay')}

    def ask(args, cwd=None):
        kind = 'runner' if Path(args[0]).name == 'tico-runner' else 'relay'
        return ids[kind] if args[-1] == '--build-id' else 'tico-runner 0.3.49'

    monkeypatch.setattr(check, 'output', ask)
    assert check.native_binaries(tmp_path)['relay']['build_id'] == ids['relay']
    (tmp_path / 'relay-rs/src/main.rs').write_text('changed source')
    with pytest.raises(RuntimeError, match='relay native binary does not match'):
        check.native_binaries(tmp_path)


def test_artifacts_keep_only_bounded_owned_log_tails(tmp_path):
    report = tmp_path / 'report'
    report.mkdir()
    logs = tmp_path / 'tico-release-gate/tico-release-check-owned'
    logs.mkdir(parents=True)
    (logs / 'phase.log').write_bytes(b'a' * (check.LOG_LIMIT + 123))
    private = tmp_path / 'private.log'
    private.write_text('must not collect')
    (logs / 'linked.log').symlink_to(private)
    (logs.parent / 'tico-release-check-linked').symlink_to(tmp_path, target_is_directory=True)
    check.collect(tmp_path, report)
    assert [p.name for p in report.iterdir()] == ['tico-release-check-owned-phase.log']
    assert next(report.iterdir()).stat().st_size == check.LOG_LIMIT
    gate = report / 'gate.log'
    with gate.open('w+b') as stream:
        check.log_line(stream, 'b' * (check.LOG_LIMIT + 123))
    assert gate.stat().st_size <= check.LOG_LIMIT


def test_each_vm_runs_its_slice_and_an_older_candidate_runs_whole_on_the_product_vm(tmp_path):
    (tmp_path / 'scripts').mkdir()
    gate = tmp_path / 'scripts/release_checks.py'
    base = [check.sys.executable, 'scripts/release_checks.py', '--release', '--previous', 'v0.3.50']
    gate.write_text("PARTS = ('product', 'python', 'browser')\nparser.add_argument('--part', choices=PARTS)")
    assert check.gate_command(tmp_path, 'v0.3.50', 'product', None) == base + ['--part', 'product']
    assert check.gate_command(tmp_path, 'v0.3.50', None, None) == base
    assert check.gate_command(tmp_path, 'v0.3.50', 'browser', None) == base + ['--part', 'browser']
    assert check.gate_command(tmp_path, 'v0.3.50', 'python', '2/4') == base + ['--part', 'python', '--shard', '2/4']
    assert check.gate_command(tmp_path, 'v0.3.50', 'browser', '1/2') == base + ['--part', 'browser']  # before shards
    assert check.gate_command(tmp_path, 'v0.3.50', 'browser', '2/2') is None
    gate.write_text(gate.read_text() + '\ndef browser_shard(index, total): ...')
    assert check.gate_command(tmp_path, 'v0.3.50', 'browser', '2/2') == base + ['--part', 'browser', '--shard', '2/2']
    for part, shard in (('product', '1/4'), ('python', '1/4;rm'), ('desktop', None), ('other', None)):
        with pytest.raises(RuntimeError):
            check.gate_command(tmp_path, 'v0.3.50', part, shard)
    gate.write_text('# frozen before split gates; mentions --part only in prose')
    assert check.gate_command(tmp_path, 'v0.3.50', 'product', None) == base
    assert check.gate_command(tmp_path, 'v0.3.50', 'python', '1/4') is None
    assert check.gate_command(tmp_path, 'v0.3.50', 'browser', None) is None


# The python part's pytest probe (scripts/pytest_probe). A release Python run that stalls or loses a worker names the
# test it was in, even when no JUnit is written. Each entry point the hosted gate runs pytest through (release_checks.py's
# shard tests, pr_checks.py's incremental suites) runs a tiny synthetic suite here, under the environment the hosted
# check gives a python part: a healthy slice, a worker that exits mid-test, and a stalled test whose whole process
# group is killed before JUnit.

REPO = Path(__file__).resolve().parents[2]
SUITE = {
    "pytest.ini": "[pytest]\nmarkers =\n    slow: slow\n    alone: alone\naddopts = -p no:cacheprovider\n",
    "conftest.py": "def pytest_addoption(parser):\n    parser.addoption('--api-database-snapshots', action='store_true')\n",
    "test_healthy.py": (
        "import pytest\n\n\ndef test_one():\n    pass\n\n\ndef test_two():\n    pass\n\n\n"
        "@pytest.mark.alone\ndef test_by_itself():\n    pass\n"
    ),
    "test_exit.py": "import os\n\n\ndef test_before():\n    pass\n\n\ndef test_dies():\n    os._exit(3)\n",
    "test_stall.py": (
        "import os\nimport threading\n\n\ndef test_hangs():\n"
        "    with open(os.environ['STALL_FIFO'], 'w'):\n        pass\n    threading.Event().wait()\n"
    ),
}
# One entry point, in its own process: the gate's code with its root at the synthetic suite.
ENTRY = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from scripts import pr_checks, release_checks
entry, root, files = sys.argv[2], Path(sys.argv[3]), sys.argv[4:]
if entry == 'release':
    release_checks.ROOT = root
    sys.exit(release_checks.python_tests('2', files))
sys.exit(pr_checks.run(files[0], 'python-1', root=root))
"""


@pytest.fixture
def gate(tmp_path):
    root = tmp_path / "candidate"
    root.mkdir()
    for name, text in SUITE.items():
        (root / name).write_text(text)
    probe = tmp_path / "report" / check.PROBE_DIR
    os.mkfifo(tmp_path / "stall.fifo")
    # The run this test is in may itself be probed or write JUnit: none of that reaches the synthetic gate.
    base = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "TICO_PYTEST_", "COV"))}
    # The release venv's site-packages, where the hosted check installs the probe.
    site = tmp_path / "site"
    site.mkdir()
    check.install_probe(site)
    env = {
        **check.probe_env(base, probe),
        "PYTHONPATH": str(site),
        "STALL_FIFO": str(tmp_path / "stall.fifo"),
        "TICO_PYTEST_WORKERS": "2",
    }

    def start(entry, test_file):
        if entry == "release":
            env["PYTEST_ADDOPTS"] = f"--junitxml={tmp_path / 'release.xml'}"  # as the hosted workflow sets it
            args = [test_file]
        else:
            plan = tmp_path / "plan.json"
            plan.write_text(json.dumps({"jobs": [{"name": "python-1", "files": [test_file]}]}))
            args = [str(plan)]
        return subprocess.Popen(
            [sys.executable, "-c", ENTRY, str(REPO), entry, str(root), *args],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,
        )

    def junit(entry):
        return tmp_path / "release.xml" if entry == "release" else root / "ci-results/python-1.xml"

    def records():
        return check.probe_records(probe)

    def events():
        return [json.loads(line) for path in probe.glob("events-*.jsonl") for line in path.read_text().splitlines()]

    return start, junit, records, events, probe, tmp_path / "stall.fifo"


ENTRIES = ["release", "incremental"]


@pytest.mark.parametrize("entry", ENTRIES)
def test_a_healthy_slice_keeps_its_selection_exit_and_junit(gate, entry):
    start, junit, records, events, probe, _ = gate
    process = start(entry, "test_healthy.py")
    output = process.communicate()[0]
    assert process.returncode == 0, output
    cases = {case.get("name") for case in ElementTree.parse(junit(entry)).iter("testcase")}
    # The release shard runs the alone test in its own pass; an incremental suite selects as pytest.ini does.
    assert cases == {"test_one", "test_two", "test_by_itself"}
    assert {record["state"] for record in records()} == {"exited"}
    assert sum(record["finished"] for record in records()) == 3
    downs = [event for event in events() if event["event"] == "down"]
    assert downs and all(event["error"] is None for event in downs)
    assert check.ProbeWatch(probe).poll(max(r["updated_at"] for r in records())) == []


@pytest.mark.parametrize("entry", ENTRIES)
def test_a_worker_that_exits_mid_test_is_named_with_its_test_and_reason(gate, entry):
    start, junit, records, events, probe, _ = gate
    process = start(entry, "test_exit.py")
    output = process.communicate()[0]
    assert process.returncode == 1, output  # still fails as it did before the probe
    [down] = [event for event in events() if event["event"] == "down" and event["error"]]
    assert down["error"] == "Not properly terminated"
    state = down["state"]
    assert (state["worker"], state["test"], state["phase"]) == (down["worker"], "test_exit.py::test_dies", "call")
    assert state["pid"] != process.pid and state["controller_pid"] == down["controller_pid"]
    watcher = check.ProbeWatch(probe)
    [line] = watcher.poll(down["at"])
    assert line.startswith(f"pytest-probe: worker {down['worker']} down (Not properly terminated); ")
    dead = f"(pid {state['pid']}) in test_exit.py::test_dies (call)"
    assert dead in line
    # Its record still says running, but a dead worker is neither a stall nor a live process later on.
    later = watcher.poll(down["at"] + 2 * check.STALL_SECONDS)
    assert later and not any("stalled" in text or dead in text for text in later)
    # At collect: the down event itself, then the dead worker's record marked down.
    event, record = [text for text in check.probe_summary(probe, down["at"]) if dead in text]
    assert event.startswith(f"pytest-probe at collect: worker {down['worker']} down (Not properly terminated); ")
    assert record.endswith("; worker down (Not properly terminated)")


@pytest.mark.parametrize("entry", ENTRIES)
def test_a_stalled_test_is_named_after_the_job_is_killed_before_junit(gate, entry):
    start, junit, records, events, probe, fifo = gate
    process = start(entry, "test_stall.py")
    reached = threading.Thread(target=lambda: open(fifo).close(), daemon=True)
    reached.start()
    reached.join(120)  # returns once the stalled test has opened its end of the pipe
    try:
        assert not reached.is_alive(), "the stalled test never started"
    finally:
        os.killpg(process.pid, signal.SIGKILL)  # a cancelled job: no finalizer, no JUnit
        process.communicate()
        if reached.is_alive():
            open(fifo, "w").close()
    assert not junit(entry).exists()
    [stalled] = [record for record in records() if record["state"] == "running"]
    assert (stalled["test"], stalled["phase"]) == ("test_stall.py::test_hangs", "call")
    later = max(record["updated_at"] for record in records()) + check.STALL_SECONDS
    watcher = check.ProbeWatch(probe)
    lines = watcher.poll(later)
    where = f"{stalled['worker']} (pid {stalled['pid']}) in test_stall.py::test_hangs (call) for "
    where += f"{round(later - stalled['since'])}s"
    assert lines[0] == f"pytest-probe: stalled: {where}"
    assert lines[1].startswith(f"pytest-probe: no test progress for {check.STALL_SECONDS}s; ") and where in lines[1]
    assert watcher.poll(later + 60) == []  # said once
    assert f"pytest-probe at collect: {where}" in check.probe_summary(probe, later)


def test_the_probe_is_bounded_and_a_pytest_a_test_starts_records_nothing(tmp_path):
    probe, site = tmp_path / "probe", tmp_path / "site"
    site.mkdir()
    check.install_probe(site)
    assert check.probe_env({"A": "1", "TICO_PYTEST_PROBE_OWNER": "1"}, probe) == {
        "A": "1",
        "TICO_PYTEST_PROBE_DIR": str(probe),
    }
    (tmp_path / "test_inner.py").write_text("def test_inner():\n    pass\n")
    (tmp_path / "pytest.ini").write_text("[pytest]\naddopts = -p no:cacheprovider\n")
    base = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "TICO_PYTEST_", "COV"))}
    command = [sys.executable, "-m", "pytest", "-q", "-n", "0", "test_inner.py"]
    # A pytest a probed test starts inherits the owner: it must not overwrite the run's record.
    nested = {**check.probe_env(base, probe), "PYTHONPATH": str(site), "TICO_PYTEST_PROBE_OWNER": str(os.getpid())}
    assert subprocess.run(command, cwd=tmp_path, env=nested, capture_output=True).returncode == 0
    # One under its own PYTHONPATH (backend/tests/test_connection_guard.py's) still runs and records nothing, whether
    # its interpreter has the probe installed (a hosted release venv) or not (here).
    elsewhere = {**nested, "PYTHONPATH": str(tmp_path)}
    assert subprocess.run(command, cwd=tmp_path, env=elsewhere, capture_output=True).returncode == 0
    assert not probe.exists()
    # The probe does record when it is the run's own: the two runs above were refused by the guards, not missed.
    own = {**check.probe_env(base, probe), "PYTHONPATH": str(site)}
    assert subprocess.run(command, cwd=tmp_path, env=own, capture_output=True).returncode == 0
    [record] = check.probe_records(probe)
    assert (record["worker"], record["state"], record["last"]["test"]) == (
        "main",
        "exited",
        "test_inner.py::test_inner",
    )
    # A test's name is the candidate's text: a line break in it cannot start a line (a GitHub workflow command).
    odd = {"worker": "gw0", "pid": 1, "state": "running", "test": "t\n::error::x\r", "phase": "call", "since": 0}
    assert check.one_line(check.where(odd, 0)) == "gw0 (pid 1) in t\\n::error::x\\r (call) for 0s"
    long_name = "x" * 1000
    assert len(plugin.short(long_name)) == plugin.TEXT_LIMIT


def test_only_the_python_part_runs_with_the_probe_and_its_watcher(tmp_path, monkeypatch):
    monkeypatch.delenv("TICO_PYTEST_PROBE_DIR", raising=False)  # set when this test itself runs in a probed release
    for name, value in {
        "GITHUB_ACTIONS": "true",
        "TICO_HOSTED_ENVIRONMENT": "github-hosted",
        "RUNNER_OS": "Linux",
        "RUNNER_ARCH": "X64",
        "CANDIDATE_SHA": "a" * 40,
        "PREVIOUS_RELEASE": "v0.6.1",
        "RUNNER_TEMP": str(tmp_path),
        "GITHUB_WORKSPACE": str(tmp_path),
        "TICO_VALIDATION_WORKFLOW_SHA": "b" * 40,
        "GITHUB_RUN_ID": "1",
        "GITHUB_RUN_ATTEMPT": "1",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(check.platform, "system", lambda: "Linux")
    monkeypatch.setattr(check.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(check, "source", lambda root, sha: "tree")
    monkeypatch.setattr(check, "capacity", lambda root, minimum, env: {})
    monkeypatch.setattr(check, "output", lambda command, cwd=None: "")
    monkeypatch.setattr(check, "gate_command", lambda root, previous, part, shard: ["gate", part])
    monkeypatch.setattr(check, "native_binaries", lambda root: {"relay": {"path": "relay"}})
    (tmp_path / "candidate/scripts").mkdir(parents=True)
    (tmp_path / "candidate/scripts/release_checks.py").write_text("native_first = True\n")
    started, watched = [], []

    class Gate:
        def __init__(self, command, cwd, env, **kwargs):
            started.append(env)
            self.pid, self.stdout = 7, iter(["ok\n"])

        def wait(self):
            return 0

    monkeypatch.setattr(check.subprocess, "Popen", Gate)
    monkeypatch.setattr(check, "watch", lambda directory, stop: watched.append((directory, stop)))
    installed = []
    monkeypatch.setattr(check, "install_probe", installed.append)
    for part in ("python", "product"):
        monkeypatch.setattr(sys, "argv", ["hosted_release_check.py", "run", "--part", part])
        assert check.main() == 0
    python, product = started
    report = tmp_path / "release-validation-report"
    assert python["TICO_PYTEST_PROBE_DIR"] == str(report / check.PROBE_DIR)
    assert "TICO_PYTEST_PROBE_DIR" not in product
    assert installed == [Path(check.sysconfig.get_paths()["purelib"])]  # this venv's, and only for the python part
    [(directory, stop)] = watched  # the python part's watcher only, stopped when its gate ended
    assert directory == report / check.PROBE_DIR and stop.is_set()

    def unwritable(site):
        raise PermissionError("read-only site-packages")

    # A probe that cannot be installed leaves the python gate to run as it did before, unprobed and unwatched.
    monkeypatch.setattr(check, "install_probe", unwritable)
    monkeypatch.setattr(sys, "argv", ["hosted_release_check.py", "run", "--part", "python"])
    assert check.main() == 0
    assert "TICO_PYTEST_PROBE_DIR" not in started[-1] and len(watched) == 1


def test_a_stall_while_collecting_is_named_as_collection(tmp_path):
    """A worker stuck importing a test module (or in a conftest) has no test yet: its record says collecting."""
    site, probe, fifo = tmp_path / "site", tmp_path / "probe", tmp_path / "import.fifo"
    site.mkdir()
    check.install_probe(site)
    os.mkfifo(fifo)
    (tmp_path / "pytest.ini").write_text("[pytest]\naddopts = -p no:cacheprovider\n")
    (tmp_path / "test_import.py").write_text(
        f"import threading\nwith open({str(fifo)!r}, 'w'):\n    pass\nthreading.Event().wait()\n\n\ndef test_x():\n    pass\n"
    )
    base = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "TICO_PYTEST_", "COV"))}
    env = {**check.probe_env(base, probe), "PYTHONPATH": str(site)}
    process = subprocess.Popen(
        [sys.executable, "-m", "pytest", "-q", "-n", "0", "test_import.py"],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    reached = threading.Thread(target=lambda: open(fifo).close(), daemon=True)
    reached.start()
    reached.join(120)  # returns once collection is inside the module's import
    try:
        assert not reached.is_alive(), "collection never reached the import"
    finally:
        os.killpg(process.pid, signal.SIGKILL)
        process.wait()
        if reached.is_alive():
            open(fifo, "w").close()
    [record] = check.probe_records(probe)
    assert (record["worker"], record["state"], record["test"]) == ("main", "collecting", None)
    assert check.where(record, record["since"] + 400) == f"main (pid {record['pid']}) collecting 400s, before any test"


def test_a_malformed_record_never_fails_the_gate_and_the_live_loop_says_what_it_found(tmp_path, monkeypatch, capsys):
    probe = tmp_path / "probe"
    probe.mkdir()
    # Not what the probe writes, but what a cut or foreign file could hold: never raise from a diagnostic.
    (probe / "events-1.jsonl").write_text(
        '[1]\n"x"\n{"event": "down", "worker": "gw0", "error": "gone", "state": [1]}\n'
    )
    (probe / "gw1-2.json").write_text(json.dumps({"worker": "gw1", "pid": 2, "state": "idle", "since": 0, "last": 5}))
    (probe / "gw2-3.json").write_text("[1]")
    stops = iter([False, False, True])

    class Stop:
        def wait(self, seconds):
            return next(stops)

    monkeypatch.setattr(check, "WATCH_SECONDS", 0)
    polls = []
    real_poll = check.ProbeWatch.poll

    def poll(self, now):
        polls.append(now)
        if len(polls) == 2:
            raise OSError("disk gone")
        return real_poll(self, now)

    monkeypatch.setattr(check.ProbeWatch, "poll", poll)
    check.watch(probe, Stop())
    printed = capsys.readouterr().out.splitlines()
    assert printed[0] == "pytest-probe: worker gw0 down (gone); its record is unreadable"
    assert printed[-1] == "pytest-probe: record unreadable (OSError: disk gone)"
    assert check.probe_summary(probe, 10) == [
        "pytest-probe at collect: worker gw0 down (gone); its record is unreadable",
        "pytest-probe at collect: gw1 (pid 2) idle 10s, before any test",
    ]
    # A record whose times are not numbers is skipped on its own: the loss and the good record are still said.
    (probe / "gw9-9.json").write_text(json.dumps({"worker": "gw9", "pid": 9, "state": "running", "since": "bad"}))
    (probe / "gw8-8.json").write_text(json.dumps({"worker": "gw8", "pid": 8, "state": "idle", "updated_at": "x"}))
    (probe / "events-2.jsonl").write_text(
        json.dumps({"event": "down", "worker": "gw7", "error": "lost", "at": "x", "state": {"pid": 7, "since": "y"}})
        + "\n"
    )
    assert check.probe_summary(probe, 10) == [
        "pytest-probe at collect: worker gw0 down (gone); its record is unreadable",
        "pytest-probe at collect: worker gw7 down (lost); its record is unreadable",
        "pytest-probe at collect: gw1 (pid 2) idle 10s, before any test",
    ]
    # JSON's Infinity and NaN, and an integer no float holds, are not times either.
    (probe / "gw6-6.json").write_text('{"worker": "gw6", "pid": 6, "state": "idle", "since": NaN}')
    (probe / "gw5-5.json").write_text(json.dumps({"worker": "gw5", "pid": 5, "since": 10**400}))
    (probe / "events-3.jsonl").write_text(
        '{"event": "down", "worker": "gw4", "error": "far", "at": Infinity, "state": {"worker": "gw4", "pid": 4, "state": "idle"}}\n'
    )
    assert check.probe_summary(probe, 10)[2] == (
        "pytest-probe at collect: worker gw4 down (far); gw4 (pid 4) idle 0s, before any test"
    )


def test_the_probe_never_holds_or_stops_the_gate(tmp_path, monkeypatch, capsys):
    probe = tmp_path / "probe"
    probe.mkdir()
    (probe / "events-1.jsonl").write_text('{"event": "down", "worker": "gw3", "error": "late"}\n')
    # A FIFO where a record or events file belongs (the directory is the candidate's to write) is never opened.
    os.mkfifo(probe / "gw9-9.json")
    os.mkfifo(probe / "events-9.jsonl")
    done = threading.Event()

    class Stopped:
        def wait(self, seconds):
            return True  # the gate ended before the first interval

    def read():
        check.watch(probe, Stopped())  # its last poll still says the loss that came just before the end
        done.set()

    threading.Thread(target=read, daemon=True).start()
    assert done.wait(60), "a FIFO held the watcher"
    assert capsys.readouterr().out == "pytest-probe: worker gw3 down (late); it left no record\n"
    # Inside pytest, the controller's read-back of a worker's files never raises from xdist's node-down hook.
    (probe / "gw4-1.json").write_text("[1]")
    (probe / "gw4-2.json").write_text(json.dumps({"controller_pid": os.getpid(), "updated_at": "x", "pid": 2}))
    newest = {"controller_pid": os.getpid(), "updated_at": 1.0, "pid": 5}
    (probe / "gw4-5.json").write_text(json.dumps(newest))
    # A record too big to be the probe's is skipped unread, though it is newer.
    huge = {"controller_pid": os.getpid(), "updated_at": 2.0, "pid": 6, "pad": "x" * plugin.RECORD_LIMIT}
    (probe / "gw4-6.json").write_text(json.dumps(huge))
    os.mkfifo(probe / "gw4-3.json")
    found = []
    reader = threading.Thread(target=lambda: found.append(plugin.Controller(probe).last_state("gw4")), daemon=True)
    reader.start()
    reader.join(60)
    assert found == [newest], "a FIFO or a bad record held or broke it"
