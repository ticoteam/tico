"""The screening eval's replay (evals/screening): the corpus through every door, mode and switch, holds released by
handing over, fail-open, the cache and the settings, on the redesign org through the real API. Deterministic and offline
(recordings, else each input's label). It runs in its own process: the eval sets the inbound env and idles the mail
sync at import, which must not leak into the tests sharing this worker. That process builds its apps as a test worker
does (backend/tests/app_build.py), reusing the route analysis an earlier app already did. Its orgs' databases migrate
in place: the eval's world freezes the clock and makes its ids from a counter, so a migrated copy
(backend/tests/app_snapshots.py) would never be taken there."""

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

# The eval's own `python -m evals.screening.run`, after the test worker's route build speedup.
RUN = (
    "import runpy\n"
    "from backend.tests import app_build\n"
    "app_build.install()\n"
    "runpy.run_module('evals.screening.run', run_name='__main__', alter_sys=True)\n"
)


def test_the_screening_eval_replay_passes():
    done = subprocess.run(
        [sys.executable, "-W", "ignore", "-c", RUN],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=300,
    )
    report = "\n".join(line for line in done.stdout.splitlines() if not line.startswith("tico: "))
    assert done.returncode == 0, report + "\n" + done.stderr[-2000:]
    assert " 0 failed" in report and "FAIL" not in report, report
