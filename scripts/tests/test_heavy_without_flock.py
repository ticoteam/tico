"""scripts/heavy.sh on a computer with no flock command (a Mac): perl takes the same slot locks."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

HEAVY = str(Path(__file__).resolve().parents[2] / 'scripts/heavy.sh')
TOOLS = ('bash', 'cat', 'mkdir', 'nice', 'perl', 'sh', 'sleep')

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
