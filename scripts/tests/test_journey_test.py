"""scripts/journey-test.sh: the release gate's upgrade journey from the previous release to the candidate. The previous
release is v0.6.450 or later; no release before it is supported.
"""

import os
import subprocess
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def run_journey(tmp_path, previous):
    """The journey against a stand-in `docker` that fails every step: its plan and its step table, nothing run."""
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    for name, body in (('docker', '[ "$1" = info ]'), ('sleep', 'true')):
        (bin_dir / name).write_text(f'#!/bin/sh\n{body}\n')
        (bin_dir / name).chmod(0o755)
    env = {
        **os.environ,
        'PATH': f'{bin_dir}:{os.environ["PATH"]}',
        'TICO_JOURNEY_RELEASES_URL': (tmp_path / 'no-releases').as_uri(),
    }
    env.pop('TICO_JOURNEY_CANDIDATE', None)
    result = subprocess.run(
        ['bash', 'scripts/journey-test.sh', '--release', '--previous', previous],
        cwd=ROOT,
        env={**env, 'TICO_JOURNEY_ROLLBACK': 'always'},
        capture_output=True,
        text=True,
        timeout=60,
    )
    table = result.stdout.split('\nSTEP')[-1].splitlines()[1:]
    return result, [line.rsplit(None, 2)[0].strip() for line in table if line.strip()]


def test_a_failed_step_says_why_above_the_step_table(tmp_path):
    """The release gate shows only the journey's last 40 lines, and the container logs printed after a failure push
    the step's own reason out of them (run 45032835765: "seed ... FAIL" with no reason). The summary repeats it."""
    result, steps = run_journey(tmp_path, 'v0.6.458')
    assert result.returncode == 1
    assert steps[0] == 'install v0.6.458 (bundle, auth none)'
    why = result.stdout.split('\nWhy it failed')[1].split('\nSTEP')[0]
    assert 'install v0.6.458 (bundle, auth none): could not download the v0.6.458 bundle' in why
    assert why in '\n'.join(result.stdout.splitlines()[-40:])


def test_a_reason_only_on_stderr_reaches_the_summary(tmp_path):
    """A step can fail on what Docker, curl or Python printed to stderr without a line of its own (a runner container
    that did not start, a response that was not JSON): the summary carries the last of the step's stderr too."""
    result, _ = run_journey(tmp_path, 'v0.6.458')
    why = result.stdout.split('\nWhy it failed')[1].split('\nSTEP')[0]
    assert "stderr: curl: (37) Couldn't open file" in why
    assert why.count('curl: (37)') == 1  # repeated lines once
    assert why in '\n'.join(result.stdout.splitlines()[-40:])


@pytest.mark.parametrize('previous', ['v0.6.449', 'v0.2.5', 'v0.6.450-rc.1', 'main', 'v0.6'])
def test_a_previous_release_below_the_floor_or_not_a_release_is_refused_before_any_step(tmp_path, previous):
    result, steps = run_journey(tmp_path, previous)
    assert result.returncode == 2 and steps == []
    assert f'the previous release must be a release v0.6.450 or later (like v0.6.451), not {previous}' in result.stderr


class Site(SimpleHTTPRequestHandler):
    def list_directory(self, path):
        self.send_error(404)  # as Tico answers / with no web build


ENTRY = '/next/assets/index-1a2b3c.js'
PAGE = (
    f'<!doctype html>\n<script src="/next/boot.js"></script>\n<script type="module" crossorigin src="{ENTRY}"></script>'
)


@pytest.mark.parametrize(
    'page, script, why',
    [
        (PAGE, 'export {};', None),
        (None, 'export {};', 'GET / failed'),
        ('<!doctype html><script src="/next/boot.js"></script>', 'export {};', 'names no entry script'),
        (PAGE, None, f'GET {ENTRY} failed'),
        (PAGE, '', f'GET {ENTRY} is not a script with content'),
    ],
)
def test_a_server_without_its_web_app_is_not_healthy(tmp_path, page, script, why):
    """/healthz answers on an image whose web build is missing: the journey must not call that server healthy."""
    site = tmp_path / 'site'
    (site / 'next/assets').mkdir(parents=True)
    (site / 'healthz').write_text('{"environment_id": "env-1"}')
    if page is not None:
        (site / 'index.html').write_text(page)
    if script is not None:
        (site / ENTRY.lstrip('/')).write_text(script)
    source = (ROOT / 'scripts/journey-test.sh').read_text()
    checks = source[source.index('\nhealthz() {') : source.index('\nservice_tag() {')]
    helpers = [line for line in source.splitlines() if line.startswith(('say() {', 'retry() {', 'json() {'))]
    server = ThreadingHTTPServer(('127.0.0.1', 0), partial(Site, directory=site))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    here = f'127.0.0.1:{server.server_port}'
    script_text = '\n'.join(
        [
            'set -uo pipefail',
            f'WORK="{tmp_path}"',
            *helpers,
            'dc() { shift 3; "$@"; }',
            'api() { curl -sS --fail-with-body "$@"; }',
            checks.replace('127.0.0.1:8765', here),
            'environment_id; await_healthy 0',
        ]
    )
    try:
        result = subprocess.run(['bash', '-c', script_text], capture_output=True, text=True, timeout=30)
    finally:
        server.shutdown()
        server.server_close()
    assert result.stdout.startswith('env-1\n'), result.stderr
    assert result.returncode == (1 if why else 0), result.stdout + result.stderr
    if why is not None:
        assert why in result.stdout
