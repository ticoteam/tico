"""A release Python run that stalls or loses a worker names the test it was in, even when no JUnit is written.

Each entry point the hosted gate runs pytest through (release_checks.py's shard tests, pr_checks.py's incremental
suites) runs a tiny synthetic suite here, under the environment hosted_release_check.py gives a python part: a healthy
slice, a worker that exits mid-test, and a stalled test whose whole process group is killed before JUnit."""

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
    [line] = check.ProbeWatch(probe).poll(down["at"])
    assert line.startswith(f"pytest-probe: worker {down['worker']} down (Not properly terminated); ")
    assert f"(pid {state['pid']}) in test_exit.py::test_dies (call)" in line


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
    # One under its own PYTHONPATH (backend/tests/test_connection_guard.py's) has no probe to load, and still runs.
    elsewhere = {**check.probe_env(base, probe), "PYTHONPATH": str(tmp_path)}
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
    long_name = "x" * 1000
    assert len(plugin.short(long_name)) == plugin.TEXT_LIMIT


def test_only_the_python_part_runs_with_the_probe_and_its_watcher(tmp_path, monkeypatch):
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
