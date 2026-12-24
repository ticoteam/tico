"""scripts/heavy.sh on a computer with no flock command (a Mac): perl takes the same slot locks."""

import os
import shutil
import signal
import subprocess
from pathlib import Path

import pytest

HEAVY = str(Path(__file__).resolve().parents[2] / 'scripts/heavy.sh')
TOOLS = ('bash', 'cat', 'mkdir', 'mkfifo', 'nice', 'perl', 'rm', 'sh', 'sleep')

pytestmark = pytest.mark.skipif(not shutil.which('perl'), reason='perl not installed')


def env(tmp_path):
    """A PATH with the tools heavy.sh uses and no flock, and one slot."""
    tools = tmp_path / 'bin'
    tools.mkdir()
    for tool in TOOLS:
        (tools / tool).symlink_to(shutil.which(tool))
    kept = {k: v for k, v in os.environ.items() if k not in ('CI', 'TICO_HEAVY_HELD', 'TICO_HEAVY_REMOTE')}
    return {**kept, 'PATH': str(tools), 'TICO_HEAVY_LOCK_DIR': str(tmp_path / 'locks'), 'TICO_HEAVY_SLOTS': '1'}


def test_a_second_job_waits_for_the_slot_and_gets_it_when_the_first_ends(tmp_path):
    ran = env(tmp_path)
    ready, go = tmp_path / 'ready', tmp_path / 'go'
    os.mkfifo(ready)
    os.mkfifo(go)
    first = subprocess.Popen(['/bin/bash', HEAVY, 'sh', '-c', f'echo held > {ready}; cat {go}; exit 4'], env=ran)
    assert ready.read_text() == 'held\n'
    second = subprocess.Popen(
        ['/bin/bash', HEAVY, 'sh', '-c', 'echo ran; exit 5'],
        env=ran,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert second.stderr and second.stderr.readline() == 'waiting for heavy-job slot (1 holders)\n'
    assert second.poll() is None
    go.write_text('')
    assert first.wait(timeout=15) == 4
    out, err = second.communicate(timeout=15)
    assert (second.returncode, out) == (5, 'ran\n')
    assert 'without a slot' not in err


@pytest.mark.parametrize('how', [signal.SIGTERM, signal.SIGKILL])
def test_a_job_whose_wrapper_group_is_stopped_ends_and_frees_the_slot(tmp_path, how):
    """A coding agent kills a command that times out by its process group, which the job's own group is not in."""
    ran = env(tmp_path)
    held = subprocess.Popen(
        ['/bin/bash', HEAVY, 'sh', '-c', 'sleep 60 & echo started; wait'],
        env=ran,
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    assert held.stdout and held.stdout.readline() == 'started\n'
    os.killpg(held.pid, how)
    held.communicate(timeout=15)  # the output ends once the job and its worker, which hold it open, are gone
    after = subprocess.run(['/bin/bash', HEAVY, 'sh', '-c', 'exit 5'], env=ran, timeout=15, check=False)
    assert after.returncode == 5


def test_a_lock_folder_that_takes_no_pipe_still_runs_the_job_to_its_end(tmp_path):
    ran = env(tmp_path)
    (tmp_path / 'bin/mkfifo').unlink()
    out = subprocess.run(
        ['/bin/bash', HEAVY, 'sh', '-c', 'sleep 1; echo ran; exit 5'],
        env=ran,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert (out.returncode, out.stdout, out.stderr) == (5, 'ran\n', '')
