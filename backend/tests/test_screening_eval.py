"""The screening eval's replay (evals/screening): the corpus through every door, mode and switch, holds released by
handing over, fail-open, the cache and the settings, on the redesign org through the real API. Deterministic and offline
(recordings, else each input's label). It runs in its own process: the eval sets the inbound env and idles the mail
sync at import, which must not leak into the tests sharing this worker. That process builds its apps as a test worker
does (backend/tests/app_build.py) and starts each org's new database from one migrated copy
(backend/tests/app_snapshots.py): a migration per org was most of its time. With the worker's copies off
(--fresh-api-databases, no --api-database-snapshots), each org migrates its own, as in the worker."""

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

# The eval's own `python -m evals.screening.run`, after the test worker's build speedups (the migrated copy only when
# the worker's are on: its folder is the first argument, empty when they are off).
RUN = (
    "import runpy, sys\n"
    "from backend.tests import app_build, app_snapshots\n"
    "app_build.install()\n"
    "if sys.argv[1]:\n"
    "    app_snapshots.process_migrated_stores(sys.argv[1])\n"
    "sys.argv = [sys.argv[0]]\n"
    "runpy.run_module('evals.screening.run', run_name='__main__', alter_sys=True)\n"
)


def test_the_screening_eval_replay_passes(tmp_path, app_snapshots):
    copies = str(tmp_path / "migrated") if app_snapshots is not None else ""
    done = subprocess.run(
        [sys.executable, "-W", "ignore", "-c", RUN, copies],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=300,
    )
    report = "\n".join(line for line in done.stdout.splitlines() if not line.startswith("tico: "))
    assert done.returncode == 0, report + "\n" + done.stderr[-2000:]
    assert " 0 failed" in report and "FAIL" not in report, report
