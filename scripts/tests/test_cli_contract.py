"""The release CLI advisory (scripts/cli_contract.sh --latest) says why its install of the newest CLIs failed."""

import os
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def failing_npm(tmp_path):
    """A stand-in npm whose install fails the way the real one does: its error goes to stderr, unless told --silent."""
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    npm = bin_dir / 'npm'
    npm.write_text(
        f'#!{sys.executable}\n'
        + """
import sys
if '--silent' not in sys.argv[1:]:
    print('npm error code ETARGET', file=sys.stderr)
    print('npm error notarget No matching version found for @openai/codex-linux-x64@0.200.0.', file=sys.stderr)
sys.exit(7)
"""
    )
    npm.chmod(0o755)
    return {**os.environ, 'PATH': f'{bin_dir}:{os.environ["PATH"]}'}


def run_latest(env):
    return subprocess.run(
        ['bash', str(ROOT / 'scripts/cli_contract.sh'), '--latest'], env=env, capture_output=True, text=True, timeout=30
    )


def test_a_failed_install_prints_npms_own_error_and_keeps_its_exit_code(failing_npm):
    result = run_latest({k: v for k, v in failing_npm.items() if k != 'GITHUB_ACTIONS'})

    assert result.returncode == 7
    assert 'npm install exited 7' in result.stderr
    assert 'No matching version found for @openai/codex-linux-x64@0.200.0.' in result.stderr


def test_a_failed_install_is_one_annotation_on_github_actions(failing_npm):
    result = run_latest({**failing_npm, 'GITHUB_ACTIONS': 'true'})

    assert result.returncode == 7
    annotations = [line for line in result.stdout.splitlines() if line.startswith('::error ')]
    assert annotations == [
        '::error title=npm install in the release CLI advisory::npm install exited 7'
        '%0Anpm error code ETARGET'
        '%0Anpm error notarget No matching version found for @openai/codex-linux-x64@0.200.0.'
    ]
