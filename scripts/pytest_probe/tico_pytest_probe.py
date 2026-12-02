"""Where each pytest process is, written down before it can disappear: hosted release validation's stall record.

scripts/hosted_release_check.py installs this plugin into a python part's release venv (a pytest11 entry point, so
every pytest there loads it) and names a directory in TICO_PYTEST_PROBE_DIR; without that variable it does nothing.
It changes no selection, scheduling, outcome or exit code.

- Every test process (an xdist worker, or the one process of `-n 0`) keeps one small JSON file there,
  `<worker>-<pid>.json`, replaced whole at each phase: its worker id and pid, the test it is in (node id, setup, call
  or teardown, since when) or, between tests, the last one it finished and how. It is written as the phase starts, so a
  worker that hangs or is killed mid-test leaves the test's name behind, and a cancelled job keeps it without any
  finalizer having to run.
- The xdist controller appends its worker events (`events-<pid>.jsonl`): each worker that came up, and each that went
  down, with xdist's reason ("Not properly terminated") and that worker's last state, also when it was between tests.

Both are bounded: names and reasons are cut short, a process writes at most EVENT_LIMIT events, and the directory takes
at most FILE_LIMIT state files. A pytest started by a test (pytester, a CLI test) records nothing: only the first
controller in this environment and its own workers do.
"""

import json
import os
from pathlib import Path
import stat
import time

DIRECTORY = "TICO_PYTEST_PROBE_DIR"
OWNER = "TICO_PYTEST_PROBE_OWNER"  # the pid of the pytest controller this record belongs to
TEXT_LIMIT = 400
EVENT_LIMIT = 500
FILE_LIMIT = 200
RECORD_LIMIT = 64 * 1024  # bytes of a worker record read back; the probe's own are well under 2 KiB

_active = None  # the one Probe of this process


def short(text):
    text = str(text)
    return text if len(text) <= TEXT_LIMIT else text[: TEXT_LIMIT - 3] + "..."


def write_json(path, data):
    """Replace `path` whole, so a reader (or a process killed mid-write) never leaves half a record."""
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(data) + "\n")
    os.replace(temporary, path)


class Probe:
    def __init__(self, directory, worker):
        self.directory, self.worker, self.pid = directory, worker, os.getpid()
        self.path = directory / f"{worker}-{self.pid}.json"
        self.state = {
            "worker": worker,
            "pid": self.pid,
            "controller_pid": int(os.environ[OWNER]),
            "started_at": time.time(),
            "state": "collecting",  # until its tests are collected: a stall in an import or a conftest shows as such
            "test": None,
            "phase": None,
            "since": time.time(),
            "last": None,
            "finished": 0,
        }
        self.outcome, self.finished = None, 0
        self.save()

    def save(self):
        self.state["updated_at"] = time.time()
        try:
            write_json(self.path, self.state)
        except OSError:
            pass  # a full or vanished directory must not fail the test it describes

    def enter(self, nodeid, phase):
        self.state.update({"state": "running", "test": short(nodeid), "phase": phase, "since": time.time()})
        self.save()

    def pytest_collection_finish(self):
        self.state.update({"state": "idle", "since": time.time()})
        self.save()

    def pytest_runtest_logstart(self, nodeid):
        self.outcome = "passed"
        self.enter(nodeid, "start")

    def pytest_runtest_setup(self, item):
        self.enter(item.nodeid, "setup")

    def pytest_runtest_call(self, item):
        self.enter(item.nodeid, "call")

    def pytest_runtest_teardown(self, item):
        self.enter(item.nodeid, "teardown")

    def pytest_runtest_logreport(self, report):
        if report.failed:
            self.outcome = "failed"
        elif report.skipped and self.outcome == "passed":
            self.outcome = "skipped"

    def pytest_runtest_logfinish(self, nodeid):
        now = time.time()
        last = {"test": short(nodeid), "outcome": self.outcome, "finished_at": now}
        self.finished += 1
        self.state.update(
            {"state": "idle", "test": None, "phase": None, "since": now, "last": last, "finished": self.finished}
        )
        self.save()

    def pytest_unconfigure(self):
        self.state.update({"state": "exited", "test": None, "phase": None, "since": time.time()})
        self.save()


def read_record(path):
    """A worker record's bytes, or None: never through a link, never a FIFO or device a test left here (opened without
    blocking, then refused), never more than RECORD_LIMIT."""
    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            return None
        data = stream.read(RECORD_LIMIT + 1)
    return None if len(data) > RECORD_LIMIT else data


class Controller:
    """xdist's controller: which workers came up and which went down, and why."""

    def __init__(self, directory):
        self.directory, self.count = directory, 0
        self.path = directory / f"events-{os.getpid()}.jsonl"

    def event(self, **fields):
        if self.count >= EVENT_LIMIT:
            return
        self.count += 1
        try:
            with self.path.open("a") as stream:
                stream.write(json.dumps({"at": time.time(), "controller_pid": os.getpid(), **fields}) + "\n")
        except OSError:
            pass

    def last_state(self, worker):
        """The worker's own newest record: the test it was in when it went down, or the last one it finished."""
        records = []
        for path in self.directory.glob(f"{worker}-*.json"):
            try:
                data = read_record(path)
                record = json.loads(data) if data else None
            except (OSError, ValueError):
                continue
            if isinstance(record, dict) and record.get("controller_pid") == os.getpid():
                at = record.get("updated_at")
                records.append((at if isinstance(at, (int, float)) else 0, record))
        return max(records, key=lambda pair: pair[0], default=(0, None))[1]

    def pytest_testnodeready(self, node):
        self.event(event="ready", worker=node.gateway.id)

    def pytest_testnodedown(self, node, error):
        worker = node.gateway.id
        reason = None if error is None else short(error)
        try:
            state = self.last_state(worker)
        except Exception:  # noqa: BLE001 - the record is a diagnostic: xdist's own crash handling must still run
            state = None
        self.event(event="down", worker=worker, error=reason, state=state)

    def pytest_sessionfinish(self, exitstatus):
        self.event(event="finished", exitstatus=int(exitstatus))


def pytest_configure(config):
    global _active
    directory = os.environ.get(DIRECTORY)
    if not directory or _active is not None:
        return
    directory = Path(directory)
    worker = getattr(config, "workerinput", {}).get("workerid")
    owner = os.environ.get(OWNER)
    if worker is not None:
        if owner != str(os.getppid()):
            return  # a worker of a pytest some test started
    elif owner is None:
        os.environ[OWNER] = str(os.getpid())  # this controller's workers inherit it
    else:
        return  # a pytest some test started
    try:
        directory.mkdir(parents=True, exist_ok=True)
        if sum(1 for _ in directory.glob("*.json")) >= FILE_LIMIT:
            return
    except OSError:
        return
    if worker is None and getattr(config.option, "dist", "no") != "no":
        _active = Controller(directory)  # xdist runs no test here; its workers record their own
        config.pluginmanager.register(_active, "tico-pytest-probe-controller")
    else:
        _active = Probe(directory, worker or "main")
        config.pluginmanager.register(_active, "tico-pytest-probe-state")
