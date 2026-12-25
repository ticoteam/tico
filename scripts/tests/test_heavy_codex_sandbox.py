"""A run that may only read the slot folder, as in Codex's default sandbox, takes the same heavy-job slots.

Codex lets a command write its project and the temporary folders, and read the rest of the disk. A lock needs only a
file open for reading. The heavy-slots-mac workflow runs this file on a Mac, with the codex command installed."""

import os
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
HEAVY = str(ROOT / 'scripts/heavy.sh')
WAITING = 'waiting for heavy-job slot (2 holders)\n'

pytestmark = pytest.mark.skipif(not (shutil.which('flock') or shutil.which('perl')), reason='no flock and no perl')


def env(locks):
    drop = ('CI', 'HUB_BOT', 'CLAUDECODE', 'PYTEST_XDIST_WORKER', 'PYTEST_ADDOPTS')
    kept = {k: v for k, v in os.environ.items() if k not in drop and not k.startswith('TICO_HEAVY')}
    return {**kept, 'TICO_HEAVY_LOCK_DIR': str(locks), 'TICO_HEAVY_SLOTS': '2'}


@pytest.fixture
def hold(tmp_path):
    """Starts a job that keeps a slot until its pipe is written to; the test's end stops any still running."""
    jobs = []

    def start(name, locks):
        ready, go = tmp_path / f'{name}-ready', tmp_path / name
        os.mkfifo(ready)
        os.mkfifo(go)
        jobs.append(
            subprocess.Popen(['/bin/bash', HEAVY, 'sh', '-c', f'echo held > {ready}; cat {go}'], env=env(locks))
        )
        assert ready.read_text() == 'held\n'
        return jobs[-1], go

    yield start
    for job in jobs:
        job.terminate()
        job.wait(timeout=15)


def piped(command, **options):
    return subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, **options)


@pytest.fixture
def read_only(tmp_path):
    """Locks a slot folder against writes, and unlocks it again so that it can be removed."""
    locks = tmp_path / 'locks'

    def close():
        for path in locks.iterdir():
            path.chmod(0o444)
        locks.chmod(0o555)

    yield locks, close
    if locks.exists():
        locks.chmod(0o755)


@pytest.mark.skipif(os.geteuid() == 0, reason='root writes a read-only folder')
def test_a_run_that_can_only_read_the_folder_waits_for_a_slot_and_then_holds_it(read_only, hold):
    locks, close = read_only
    # One ordinary run makes every slot file, so a later run that cannot make one finds them all.
    subprocess.run(['/bin/bash', HEAVY, 'true'], env=env(locks), check=True, timeout=15)
    close()
    first, go = hold('first', locks)
    second, go_second = hold('second', locks)
    third = piped(['/bin/bash', HEAVY, 'sh', '-c', 'echo ran; exit 5'], env=env(locks))
    assert third.stderr.readline() == WAITING
    assert third.poll() is None
    go.write_text('')
    assert first.wait(timeout=15) == 0
    out, err = third.communicate(timeout=15)
    assert (third.returncode, out) == (5, 'ran\n')
    assert 'without a slot' not in err
    go_second.write_text('')
    assert second.wait(timeout=15) == 0


@pytest.mark.skipif(os.geteuid() == 0, reason='root writes a read-only folder')
def test_a_killed_run_that_can_only_read_the_folder_still_ends_its_job(read_only):
    locks, close = read_only
    subprocess.run(['/bin/bash', HEAVY, 'true'], env=env(locks), check=True, timeout=15)
    close()
    held = piped(
        ['/bin/bash', HEAVY, 'sh', '-c', 'sleep 60 & echo started; wait'], env=env(locks), start_new_session=True
    )
    assert held.stdout.readline() == 'started\n'
    os.killpg(held.pid, signal.SIGKILL)
    held.communicate(timeout=15)  # ends once the job and its worker, which hold the output open, are gone


@pytest.mark.skipif(not shutil.which('codex'), reason='codex not installed')
def test_a_large_pytest_run_in_codexs_default_sandbox_waits_while_both_slots_are_taken(tmp_path, hold):
    project = tmp_path / 'project'
    (project / 'scripts').mkdir(parents=True)
    (project / 'tests').mkdir()
    for name in ('heavy.sh', 'heavy_slot.py'):
        shutil.copy(ROOT / 'scripts' / name, project / 'scripts')
    (project / 'conftest.py').write_text(
        'from scripts import heavy_slot\n\n\ndef pytest_configure(config):\n    heavy_slot.reexec(config.args)\n'
    )
    for i in range(4):
        (project / f'tests/test_{i}.py').write_text('def test_it():\n    pass\n')
    # Codex may write the temporary folders, so the slots are in the home folder, as the real ones are.
    with tempfile.TemporaryDirectory(prefix='.tico-heavy-test-', dir=Path.home()) as locks:
        probe = subprocess.run(
            ['codex', 'sandbox', '-P', ':workspace', '--', 'touch', f'{locks}/written'],
            cwd=project,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        assert probe.returncode and not Path(locks, 'written').exists(), 'the sandbox let the run write the folder'
        first, go = hold('first', locks)
        second, go_second = hold('second', locks)
        run = piped(
            ['codex', 'sandbox', '-P', ':workspace', '--', sys.executable, '-m', 'pytest', '-q', 'tests'],
            cwd=project,
            env={**env(locks), 'CODEX_THREAD_ID': '1'},
        )
        seen = [run.stderr.readline()]
        while seen[-1] and seen[-1] != WAITING:
            seen.append(run.stderr.readline())
        assert seen[-1] == WAITING, seen
        assert run.poll() is None
        go.write_text('')
        assert first.wait(timeout=15) == 0
        out, err = run.communicate(timeout=60)
        assert run.returncode == 0 and '4 passed' in out, (out, err)
        assert 'without a slot' not in err
        go_second.write_text('')
        assert second.wait(timeout=15) == 0
