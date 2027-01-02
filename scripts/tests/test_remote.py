"""scripts/remote.py sends a command to a RunsOn VM, which runs it from its own checkout of the repository."""

import io
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

from scripts import remote

ROOT = remote.ROOT


@pytest.mark.parametrize(
    'local, sent',
    [
        # release_checks.py re-runs itself through heavy.sh by its absolute path (__file__); the VM's checkout is
        # somewhere else, so a path inside this checkout goes as a relative one.
        (['/usr/local/bin/node', f'{ROOT}/web/scripts/parity.ts', 'chat'], ['node', 'web/scripts/parity.ts', 'chat']),
        (
            ['/opt/venv/bin/python3', f'{ROOT}/scripts/release_checks.py', '--release', '--part', 'python'],
            ['python', 'scripts/release_checks.py', '--release', '--part', 'python'],
        ),
        (
            ['python', '-m', 'pytest', f'{ROOT}/backend/tests/test_a.py::test_b', f'--junitxml={ROOT}/out/j.xml', '-q'],
            ['python', '-m', 'pytest', 'backend/tests/test_a.py::test_b', '--junitxml=out/j.xml', '-q'],
        ),
        ([f'{ROOT}/scripts/heavy.sh', 'cargo', 'test'], ['scripts/heavy.sh', 'cargo', 'test']),
        ([f'{ROOT}/.venv/bin/python', '-c', 'print(1)'], ['python', '-c', 'print(1)']),
        (['bash', '-c', f'cd {ROOT}/backend && pytest'], ['bash', '-c', f'cd {ROOT}/backend && pytest']),  # not a path
        # Paths outside the checkout, relative paths, other flags and values stay as they are.
        (
            ['node', '/tmp/x.cjs', 'scripts/a.cjs', '--grep=/chat/', f'{ROOT}-other/a.py'],
            ['node', '/tmp/x.cjs', 'scripts/a.cjs', '--grep=/chat/', f'{ROOT}-other/a.py'],
        ),
        (
            ['cargo', 'test', '--manifest-path', f'{ROOT}/runner-rs/Cargo.toml'],
            ['cargo', 'test', '--manifest-path', 'runner-rs/Cargo.toml'],
        ),
    ],
)
def test_paths_inside_the_checkout_go_relative_to_it(local, sent):
    assert remote.portable(local) == sent


def test_a_path_through_a_symlinked_checkout_goes_relative_too(tmp_path):
    link = tmp_path / 'checkout'
    link.symlink_to(ROOT)
    assert remote.portable(['node', f'{link}/web/scripts/parity.ts']) == ['node', 'web/scripts/parity.ts']


@pytest.mark.parametrize(
    'command, setup',
    [
        (['python', 'scripts/release_checks.py'], 'python'),
        (['python', 'scripts/release_checks.py', '--release'], 'rust'),
        (['python', 'scripts/release_checks.py', '--shard', '2', '7'], 'python'),
        (['python', 'scripts/release_checks.py', '--record-timings', 'a', 'b'], 'python'),
        (['npx', 'playwright', 'test'], 'browser'),
        (['cargo', 'test'], 'rust'),
        (['python', '-m', 'pytest', '-q'], 'python'),
    ],
)
def test_setup_covers_what_the_command_runs(command, setup):
    assert remote.setup_for(command) == setup


@pytest.mark.parametrize(
    'line, installs',
    [
        # Nov 24: three builders' `cd web && npx tsr generate` failed with `tsr: not found`: the VM installs only the
        # root packages, so a command that names web/ gets web/'s first.
        ("bash -c 'cd web && npx tsr generate'", True),
        ('npm --prefix web run typecheck', True),
        ('node web/scripts/parity.ts chat', True),
        ('npx vitest run --root=web', True),
        # An `npm ci` in the command may be the root's: web/'s install still goes first.
        ("bash -c 'npm ci && cd web && npm run typecheck'", True),
        # One that does not name web/ runs as it is.
        ('python -m pytest -q backend/tests/test_webhooks.py backend/tests/test_web.py', False),
        ('python -m pytest -q backend/web_push.py', False),
        ('cargo test', False),
    ],
)
def test_a_command_that_names_web_installs_webs_packages_first(line, installs):
    assert remote.web_ready(line) == (remote.WEB_INSTALL + line if installs else line)
    assert remote.WEB_INSTALL.startswith('if [ -f web/package-lock.json ]; then (cd web && npm ci ')


@pytest.mark.parametrize(
    'lock, npm_exit, code, installed, ran',
    [
        (True, 0, 7, True, True),  # web/'s install, then the command, whose exit code is the run's
        (True, 3, 3, True, False),  # a failed install ends the run with npm's code; the command never runs
        (False, 0, 7, False, True),  # no web/package-lock.json (an older commit): no install
    ],
)
def test_the_web_install_runs_in_a_shell_before_the_command(tmp_path, lock, npm_exit, code, installed, ran):
    (tmp_path / 'web').mkdir()
    if lock:
        (tmp_path / 'web' / 'package-lock.json').write_text('{}')
    bin_dir, log = tmp_path / 'bin', tmp_path / 'npm.log'
    bin_dir.mkdir()
    (bin_dir / 'npm').write_text(f'#!/bin/sh\necho "$(pwd -P) $*" >> {log}\nexit {npm_exit}\n')
    (bin_dir / 'npm').chmod(0o755)
    # As run() sends it: shlex.join of the words, with a quoted argument whose spaces and quotes must survive.
    line = remote.shlex.join(['bash', '-c', 'cd web && printf "%s\\n" \'two  spaces "q"\' > ../out; exit 7'])
    env = {**remote.os.environ, 'PATH': f'{bin_dir}:{remote.os.environ["PATH"]}'}
    done = subprocess.run(['bash', '-c', remote.web_ready(line)], cwd=tmp_path, env=env, check=False)
    assert done.returncode == code
    install = f'{(tmp_path / "web").resolve()} ci --no-audit --no-fund --prefer-offline\n'
    assert (log.read_text() if log.exists() else '') == (install if installed else '')
    assert (tmp_path / 'out').exists() == ran
    if ran:
        assert (tmp_path / 'out').read_text() == 'two  spaces "q"\n'


def fake_gh(monkeypatch, replies):
    """subprocess.run for `gh`: each call takes the next (returncode, stdout, stderr) from `replies`."""
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        code, out, err = replies.pop(0)
        return SimpleNamespace(returncode=code, stdout=out, stderr=err)

    monkeypatch.setattr(remote.subprocess, 'run', run)
    return calls


def fake_clock(monkeypatch):
    """Time stands still at 1,000,000 s, and sleep() only records how long it was asked to wait."""
    sleeps = []
    monkeypatch.setattr(remote, '_now', lambda: 1_000_000)
    monkeypatch.setattr(remote, '_sleep', sleeps.append)
    return sleeps


RATE_LIMIT_ERRORS = [
    'HTTP 403: API rate limit exceeded for user ID 1.',
    'You have exceeded a secondary rate limit. Please wait a few minutes before you try again.',
    'HTTP 429: Too Many Requests',
]


@pytest.mark.parametrize('error', RATE_LIMIT_ERRORS)
def test_a_rate_limited_poll_waits_for_the_reset_then_makes_the_same_call(monkeypatch, capsys, error):
    sleeps = fake_clock(monkeypatch)
    calls = fake_gh(monkeypatch, [(1, '', error), (0, '1000120\n', ''), (0, '{"status": "queued"}', '')])
    assert remote.gh('run', 'view', '7', poll=True) == '{"status": "queued"}'
    assert sleeps == [120]
    assert calls == [
        ['gh', 'run', 'view', '7'],
        ['gh', 'api', 'rate_limit', '--jq', '.resources.core.reset'],
        ['gh', 'run', 'view', '7'],
    ]
    assert capsys.readouterr().err.count('rate limit hit') == 1


@pytest.mark.parametrize(
    'reset, seconds',
    [
        ('1007200\n', 900),  # two hours away: wait 15 minutes at most
        ('999000\n', 60),  # already past (a secondary limit has no reset of its own): a minute
        ('', 60),  # unknown: a minute
    ],
)
def test_the_rate_limit_wait_is_capped_and_falls_back_to_a_minute(monkeypatch, reset, seconds):
    fake_clock(monkeypatch)
    fake_gh(monkeypatch, [(0, reset, '')])
    assert remote.rate_limit_wait() == seconds


def test_wait_keeps_polling_through_a_rate_limit(monkeypatch):
    sleeps = fake_clock(monkeypatch)
    fake_gh(
        monkeypatch,
        [
            (0, '{"status": "in_progress", "conclusion": ""}', ''),
            (1, '', 'HTTP 403: API rate limit exceeded'),
            (0, '1000120\n', ''),
            (0, '{"status": "completed", "conclusion": "success"}', ''),
        ],
    )
    assert remote.wait({'databaseId': 7}) == 'success'
    assert sleeps == [30, 120]


@pytest.mark.parametrize(
    'poll, error',
    [
        (True, 'HTTP 404: Not Found'),  # a poll that fails for another reason still stops
        (False, 'API rate limit exceeded'),  # a one-off call does not wait for the limit
    ],
)
def test_other_failures_still_exit(monkeypatch, capsys, poll, error):
    sleeps = fake_clock(monkeypatch)
    fake_gh(monkeypatch, [(1, '', error)])
    with pytest.raises(SystemExit) as exit:
        remote.gh('run', 'view', '7', poll=poll)
    assert exit.value.code == remote.EX_NO_RESULT
    assert 'remote: gh run view failed' in capsys.readouterr().err
    assert sleeps == []


def runs(*statuses):
    """The reply to the workflow's run list: one run per status."""
    return json.dumps({'workflow_runs': [{'status': status} for status in statuses]})


def fake_timeline(monkeypatch):
    """A clock that moves only when sleep() is called: sleep records how long it was asked to wait and advances time."""
    now = [0.0]
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds

    monkeypatch.setattr(remote, '_monotonic', lambda: now[0])
    monkeypatch.setattr(remote, '_sleep', sleep)
    return sleeps


def test_a_dispatch_under_the_cap_goes_at_once(monkeypatch, capsys):
    sleeps = fake_timeline(monkeypatch)
    calls = fake_gh(monkeypatch, [(0, runs('in_progress', 'queued', 'completed', 'success'), '')])
    assert remote.wait_for_capacity(4)
    assert sleeps == []
    assert capsys.readouterr().err == ''
    assert len(calls) == 1 and '/actions/workflows/remote-run.yml/runs' in calls[0][2]


def test_a_dispatch_at_the_cap_waits_for_a_slot_then_goes(monkeypatch, capsys):
    sleeps = fake_timeline(monkeypatch)
    fake_gh(
        monkeypatch,
        [
            (0, runs('in_progress', 'queued', 'waiting', 'pending', 'completed'), ''),  # four busy: the cap
            (0, runs('in_progress', 'queued', 'waiting', 'completed'), ''),  # one has finished
        ],
    )
    assert remote.wait_for_capacity(4)
    assert len(sleeps) == 1 and 30 <= sleeps[0] <= 60
    assert capsys.readouterr().err == 'waiting: 4 remote runs busy (cap 4)\n'


def test_a_wait_past_twenty_minutes_exits_without_dispatching(monkeypatch, capsys):
    sleeps = fake_timeline(monkeypatch)
    fake_gh(
        monkeypatch, [(0, runs('in_progress', 'in_progress', 'queued', 'queued'), '')] * 50
    )  # 20 min at 30 s a poll
    with pytest.raises(SystemExit) as exit:
        remote.wait_for_capacity(4)
    assert exit.value.code == remote.EX_NOT_DISPATCHED
    assert 'after 20 min; not dispatching' in capsys.readouterr().err
    assert sum(sleeps) == pytest.approx(20 * 60)  # the last wait is clamped to the limit, in floats


def test_a_count_that_keeps_failing_for_two_minutes_warns_and_lets_the_dispatch_go(monkeypatch, capsys):
    sleeps = fake_timeline(monkeypatch)
    fake_gh(monkeypatch, [(1, '', 'HTTP 502: Bad Gateway')] * 20)
    assert remote.wait_for_capacity(4) is False
    assert sum(sleeps) == pytest.approx(2 * 60)
    assert 'dispatching without the cap' in capsys.readouterr().err


def test_a_cap_of_zero_means_no_cap_and_no_count(monkeypatch):
    fake_gh(monkeypatch, [])  # any count would pop an empty list and fail
    assert remote.wait_for_capacity(0)


def test_remote_max_must_be_a_whole_number(monkeypatch, capsys):
    monkeypatch.setenv('TICO_REMOTE_MAX', 'many')
    with pytest.raises(SystemExit) as exit:
        remote.remote_cap()
    assert exit.value.code == remote.EX_NOT_DISPATCHED
    assert 'TICO_REMOTE_MAX must be a whole number' in capsys.readouterr().err


SHA = 'a' * 40
COMMAND = ['--', 'python', '-m', 'pytest', '-q']


def reply(out, code=0):
    return SimpleNamespace(returncode=code, stdout=out, stderr='')


def stub_remote(
    monkeypatch,
    tmp_path,
    *,
    pushed=True,
    commit=True,
    dispatch=0,
    appears=True,
    busy=0,
    status='completed',
    conclusion='failure',
    artifact=None,
):
    """Stands in for git, gh and the log download for one remote.main(). The run list and the run view answer for the
    run that was dispatched. `artifact` is the exit-code file the VM left in the log, or None when the log never came
    back. `busy` is how many remote runs the count reports as busy. Returns the dispatch's inputs once it is sent."""
    monkeypatch.delenv('TICO_REMOTE_MAX', raising=False)
    # A run with no hub credential is a person's, which needs no permit. Inside a bot's task turn these three are set,
    # and permit() would ask the live Tico with the bot's token (403, exit 3) instead of the stubbed path.
    for name in ('HUB_API_URL', 'HUB_TOKEN', 'HUB_TASK_ID'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(remote, 'ROOT', tmp_path)
    fake_timeline(monkeypatch)
    dispatched = {}

    def git(*args):
        if args[0] == 'rev-parse':
            if not commit:
                raise subprocess.CalledProcessError(128, ['git', *args])
            return SHA
        if args[0] == 'branch':
            return 'origin/chris/topic' if pushed else ''
        return ''  # git status: nothing uncommitted

    def run(argv, **kwargs):
        if argv[:3] == ['gh', 'workflow', 'run']:
            dispatched.update(arg.split('=', 1) for arg in argv if '=' in arg)
            return SimpleNamespace(returncode=dispatch, stdout='', stderr='refused' if dispatch else '')
        if argv[:3] == ['gh', 'run', 'list']:
            found = [{'databaseId': 99, 'displayTitle': f'Remote run {dispatched["id"]}', 'url': 'https://x/99'}]
            return reply(json.dumps(found if appears else []))
        if argv[:3] == ['gh', 'run', 'view']:
            return reply(json.dumps({'status': status, 'conclusion': conclusion}))
        if argv[:2] == ['gh', 'api']:
            return reply(json.dumps({'workflow_runs': [{'status': 'in_progress'}] * busy}))
        if argv[:2] == ['bash', 'scripts/ci/retry.sh']:
            if artifact is None:
                return SimpleNamespace(returncode=1, stdout='', stderr='HTTP 404: Not Found')
            folder = Path(argv[argv.index('-D') + 1])
            (folder / 'exit-code').write_text(artifact)
            (folder / 'output.log').write_text('last line\n')
            return reply('')
        raise AssertionError(f'unexpected call: {argv}')

    monkeypatch.setattr(remote, 'git', git)
    monkeypatch.setattr(remote.subprocess, 'run', run)
    return dispatched


@pytest.mark.parametrize(
    'options, message',
    [
        ({'busy': remote.CAP}, 'not dispatching'),  # the cap held it for 20 minutes
        ({'dispatch': 1}, 'gh workflow run failed: refused'),  # GitHub refused the dispatch
        ({'pushed': False}, 'is not pushed'),
        ({'commit': False}, 'cannot resolve'),
    ],
)
def test_a_run_that_is_never_dispatched_exits_75(monkeypatch, tmp_path, capsys, options, message):
    stub_remote(monkeypatch, tmp_path, **options)
    with pytest.raises(SystemExit) as exit:
        remote.main(COMMAND)
    assert exit.value.code == remote.EX_NOT_DISPATCHED
    assert message in capsys.readouterr().err


def test_eight_remote_runs_go_at_once_by_default(monkeypatch, tmp_path):
    # Nov 24: a cap of 4 held runs for 20 minutes, then gave up. RunsOn bills by the machine-minute, so side by side
    # costs what one after another does, and Tico's CI permit limits the spend.
    assert remote.CAP == 8
    stub_remote(monkeypatch, tmp_path, busy=7, artifact='0')
    assert remote.main(COMMAND) == 0


def test_a_web_command_is_dispatched_with_webs_install_first(monkeypatch, tmp_path):
    dispatched = stub_remote(monkeypatch, tmp_path, artifact='0')
    assert remote.main(['--', 'bash', '-c', 'cd web && npx tsr generate']) == 0
    assert dispatched['command'] == remote.WEB_INSTALL + "bash -c 'cd web && npx tsr generate'"
    assert dispatched['setup'] == 'browser'  # npx: Node and Playwright, as before


@pytest.mark.parametrize('artifact, code', [('0', 0), ('124', 124)])
def test_the_commands_own_exit_code_is_the_exit_code(monkeypatch, tmp_path, artifact, code):
    stub_remote(monkeypatch, tmp_path, artifact=artifact)
    assert remote.main(COMMAND) == code


@pytest.mark.parametrize(
    'options, message',
    [
        ({'conclusion': 'cancelled'}, 'no result (cancelled)'),  # cancelled before the command ended, so no log
        ({'conclusion': 'failure'}, 'no result (failure)'),  # the VM was lost before it wrote a log
        ({'artifact': 'oops'}, 'no exit code in the log'),  # a log without a number is no result
    ],
)
def test_a_run_without_a_result_exits_76(monkeypatch, tmp_path, capsys, options, message):
    stub_remote(monkeypatch, tmp_path, **options)
    assert remote.main(COMMAND) == remote.EX_NO_RESULT
    assert message in capsys.readouterr().err


def test_a_run_that_never_shows_up_exits_76(monkeypatch, tmp_path, capsys):
    stub_remote(monkeypatch, tmp_path, appears=False)
    with pytest.raises(SystemExit) as exit:
        remote.main(COMMAND)
    assert exit.value.code == remote.EX_NO_RESULT
    assert 'did not appear' in capsys.readouterr().err


@pytest.mark.parametrize('pool, moves', [('true', True), ('false', False)])
def test_a_4_cpu_run_github_does_not_start_in_two_minutes_moves_to_the_pool(monkeypatch, tmp_path, pool, moves):
    dispatched = stub_remote(monkeypatch, tmp_path, artifact='0')
    stubbed, sent, cancelled = remote.subprocess.run, [], []

    def run(argv, **kwargs):
        if argv[:3] == ['gh', 'variable', 'get']:
            return reply(pool + '\n')
        if argv[:3] == ['gh', 'run', 'cancel']:
            cancelled.append(argv[3])
            return reply('')
        if argv[:3] == ['gh', 'run', 'view'] and dispatched['cpus'] == '4' and remote._monotonic() < 600:
            return reply(json.dumps({'status': 'queued', 'conclusion': ''}))
        answer = stubbed(argv, **kwargs)
        if argv[:3] == ['gh', 'workflow', 'run']:
            sent.append(dispatched['cpus'])
        return answer

    monkeypatch.setattr(remote.subprocess, 'run', run)
    assert remote.main(COMMAND) == 0
    assert (sent, cancelled) == ((['4', '8'], ['99']) if moves else (['4'], []))


@pytest.mark.parametrize('cancels', [True, False])
def test_a_run_no_machine_takes_is_cancelled_and_says_so(monkeypatch, tmp_path, capsys, cancels):
    """Dec 31: 8-vCPU runs waited up to 17 hours, since no machine was allowed to take them."""
    stub_remote(monkeypatch, tmp_path, status='queued')
    stubbed, cancelled = remote.subprocess.run, []

    def run(argv, **kwargs):
        if argv[:3] == ['gh', 'run', 'cancel']:
            cancelled.append(argv[3])
            return subprocess.CompletedProcess(argv, 0 if cancels else 1, '', '')
        return stubbed(argv, **kwargs)

    monkeypatch.setattr(remote.subprocess, 'run', run)
    with pytest.raises(SystemExit) as exit:
        remote.main(["--cpus", "8", *COMMAND])
    assert exit.value.code == remote.EX_NO_RESULT
    assert cancelled == ['99']
    said = capsys.readouterr().err
    assert 'no machine took run 99 in 15 minutes' in said
    assert ('could not cancel' in said) != cancels


def test_a_run_that_started_once_is_not_cancelled_when_it_waits_again(monkeypatch):
    fake_timeline(monkeypatch)
    said = iter(['in_progress'] + ['queued'] * 40 + ['completed'])
    asked = []

    def gh(*args, **kwargs):
        asked.append(args[:2])
        return json.dumps({'status': next(said), 'conclusion': 'success'})

    monkeypatch.setattr(remote, 'gh', gh)
    monkeypatch.setattr(remote.subprocess, 'run', lambda *a, **k: pytest.fail('cancelled'))
    assert remote.wait({'databaseId': 7}) == 'success'
    assert len(asked) == 42


def test_a_run_still_going_after_two_hours_exits_76(monkeypatch, tmp_path, capsys):
    stub_remote(monkeypatch, tmp_path, status='in_progress')
    with pytest.raises(SystemExit) as exit:
        remote.main(COMMAND)
    assert exit.value.code == remote.EX_NO_RESULT
    assert 'still in_progress after 2 hours' in capsys.readouterr().err


def test_a_bad_command_line_exits_2():
    with pytest.raises(SystemExit) as exit:
        remote.main(['--'])
    assert exit.value.code == 2


def test_a_run_above_8_vcpus_is_refused_before_anything_is_sent(monkeypatch):
    monkeypatch.setattr(remote, 'run', lambda *a, **k: pytest.fail('a 16-vCPU run was dispatched'))
    with pytest.raises(SystemExit) as exit:
        remote.main(['--cpus', '16', '--', 'true'])
    assert exit.value.code == 2


class _Answer:
    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self.body


def test_a_permit_is_one_keyed_write_with_the_turn_token_from_its_file(monkeypatch, tmp_path):
    """The permit route is an idempotent write (an Idempotency-Key is required), and a persistent harness's HUB_TOKEN is
    a `tico-file:` reference to the live turn's token."""
    (tmp_path / 'token').write_text('live-token\n')
    sent = []

    def urlopen(request, timeout):
        sent.append(request)
        return _Answer(b'{"allowed": true}')

    monkeypatch.setattr(remote.urllib.request, 'urlopen', urlopen)
    environ = {'HUB_API_URL': 'http://hub/', 'HUB_TOKEN': f'tico-file:{tmp_path / "token"}', 'HUB_TASK_ID': 't1'}
    assert remote.permit('0123456789ab', '4', 50, environ) is None
    (request,) = sent
    assert request.full_url == 'http://hub/api/v2/ci/permits'
    assert request.get_header('Authorization') == 'Bearer live-token'
    assert request.get_header('Idempotency-key') == '0123456789ab'
    # Not urllib's default agent, which Tico's edge answers with 403 before Tico sees the ask.
    assert request.get_header('User-agent') == 'tico-remote-run'
    assert json.loads(request.data) == {'task_id': 't1', 'remote_id': '0123456789ab', 'cpus': 4, 'minutes': 50}


def test_a_permit_with_no_live_turn_token_refuses_without_asking(monkeypatch, tmp_path):
    monkeypatch.setattr(remote.urllib.request, 'urlopen', lambda *a, **k: pytest.fail('asked Tico'))
    environ = {'HUB_API_URL': 'http://hub', 'HUB_TOKEN': f'tico-file:{tmp_path / "gone"}', 'HUB_TASK_ID': 't1'}
    assert 'no active Tico turn' in remote.permit('0123456789ab', '4', 50, environ)


def test_a_builder_run_tico_refuses_exits_3_before_anything_is_dispatched(monkeypatch, tmp_path, capsys):
    stub_remote(monkeypatch, tmp_path)
    monkeypatch.setenv('HUB_API_URL', 'http://hub')
    monkeypatch.setenv('HUB_TOKEN', 'turn-token')
    monkeypatch.setenv('HUB_TASK_ID', 't1')
    stubbed = remote.subprocess.run
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        return stubbed(argv, **kwargs)

    def urlopen(request, timeout):
        raise remote.urllib.error.HTTPError(request.full_url, 403, 'Forbidden', {}, None)

    monkeypatch.setattr(remote.subprocess, 'run', run)
    monkeypatch.setattr(remote.urllib.request, 'urlopen', urlopen)
    with pytest.raises(SystemExit) as exit:
        remote.main(COMMAND)
    assert exit.value.code == remote.REFUSED
    assert 'Tico refused the run (HTTP 403)' in capsys.readouterr().err
    assert not [argv for argv in calls if argv[:3] == ['gh', 'workflow', 'run'] or argv[:2] == ['gh', 'api']]


def builder_turn(monkeypatch, starts):
    """A Tico bot's turn whose permit is granted; `starts` answers the ask to start the run (a body, or an error)."""
    monkeypatch.setenv('HUB_API_URL', 'http://hub')
    monkeypatch.setenv('HUB_TOKEN', 'turn-token')
    monkeypatch.setenv('HUB_TASK_ID', 't1')
    asked = []

    def urlopen(request, timeout):
        if request.full_url.endswith('/ci/permits'):
            return _Answer(b'{"allowed": true}')
        asked.append((request.full_url, json.loads(request.data)))
        if isinstance(starts, bytes):
            return _Answer(starts)
        raise starts

    monkeypatch.setattr(remote.urllib.request, 'urlopen', urlopen)
    return asked


def refusal(status, code):
    body = json.dumps({'error': {'code': code, 'detail': 'why'}}).encode()
    return remote.urllib.error.HTTPError('http://hub', status, 'x', {}, io.BytesIO(body))


def test_tico_starts_a_builders_run_so_its_gh_never_does(monkeypatch, tmp_path):
    sent = stub_remote(monkeypatch, tmp_path, dispatch=1, artifact='0', conclusion='success')
    asked = builder_turn(monkeypatch, b'{"started": true}')
    monkeypatch.setattr(remote, 'find_run', lambda run_id, deadline: {'databaseId': 99, 'url': 'https://x/99'})
    assert remote.main(COMMAND) == 0
    ((url, body),) = asked
    assert url == 'http://hub/api/v2/ci/runs'
    assert body['ref'] == SHA and set(body) == {'remote_id', 'ref', 'command', 'setup'}
    assert not sent


@pytest.mark.parametrize('answer', [refusal(404, 'x'), refusal(405, 'x'), refusal(409, 'ci_start_unavailable')])
def test_a_tico_that_cannot_start_runs_leaves_it_to_gh(monkeypatch, tmp_path, answer):
    sent = stub_remote(monkeypatch, tmp_path, artifact='0', conclusion='success')
    builder_turn(monkeypatch, answer)
    assert remote.main(COMMAND) == 0
    assert sent['ref'] == SHA


@pytest.mark.parametrize(
    'answer, code',
    [
        (refusal(409, 'ci_permit'), remote.EX_NOT_DISPATCHED),
        (refusal(502, 'ci_start_failed'), remote.EX_NOT_DISPATCHED),
        (refusal(504, 'edge_timeout'), remote.EX_NO_RESULT),  # the run may have started
        (TimeoutError(), remote.EX_NO_RESULT),
    ],
)
def test_a_start_that_fails_is_never_retried_with_gh(monkeypatch, tmp_path, answer, code):
    sent = stub_remote(monkeypatch, tmp_path)
    builder_turn(monkeypatch, answer)
    with pytest.raises(SystemExit) as exit:
        remote.main(COMMAND)
    assert exit.value.code == code
    assert not sent


def queued_builder_run(monkeypatch, tmp_path, answers, view=None):
    """A bot's 4-CPU run GitHub leaves queued for ten minutes, on a token GitHub lets neither read the pool's variable nor
    cancel. `answers` are Tico's to each ask to move it (a body, or an error), the last one repeated; `view` is how GitHub
    shows the run after the first ask. Returns the permits and moves Tico was asked for, and the tries with `gh`."""
    stub_remote(monkeypatch, tmp_path, artifact='0', conclusion='success')
    builder_turn(monkeypatch, b'{"started": true}')
    monkeypatch.setattr(remote, 'find_run', lambda run_id, deadline: {'databaseId': 99, 'url': 'https://x/99'})
    answered, stubbed = remote.urllib.request.urlopen, remote.subprocess.run
    permits, moves, by_gh = [], [], []

    def urlopen(request, timeout):
        body = json.loads(request.data)
        if request.full_url.endswith('/ci/permits'):
            permits.append(body)
        if request.full_url.endswith('/ci/runs/move'):
            moves.append((request.get_header('Idempotency-key'), body))
            answer = answers[min(len(moves), len(answers)) - 1]
            if isinstance(answer, bytes):
                return _Answer(answer)
            raise answer
        return answered(request, timeout)

    def run(argv, **kwargs):
        if argv[:3] in (['gh', 'variable', 'get'], ['gh', 'run', 'cancel']):
            by_gh.append(argv)
            return SimpleNamespace(returncode=1, stdout='', stderr='HTTP 403')
        if argv[:3] == ['gh', 'run', 'view'] and permits[-1]['cpus'] == 4 and remote._monotonic() < 600:
            return reply(json.dumps(view if moves and view else {'status': 'queued', 'conclusion': ''}))
        return stubbed(argv, **kwargs)

    monkeypatch.setattr(remote.urllib.request, 'urlopen', urlopen)
    monkeypatch.setattr(remote.subprocess, 'run', run)
    return permits, moves, by_gh


def test_a_builders_stuck_run_moves_to_the_pool_through_tico(monkeypatch, tmp_path):
    permits, moves, _ = queued_builder_run(monkeypatch, tmp_path, [b'{"moved": true}'])
    assert remote.main(COMMAND) == 0
    assert [ask['cpus'] for ask in permits] == [4, 8]
    ((_, body),) = moves
    # The bigger run goes by the id Tico reserved it under.
    assert body == {'remote_id': permits[0]['remote_id'], 'github_run_id': 99, 'next_id': permits[1]['remote_id']}


@pytest.mark.parametrize('lost', [TimeoutError(), refusal(503, 'ci_move_unsure'), refusal(504, 'edge_timeout')])
def test_a_move_with_no_clear_answer_is_asked_again_until_there_is_one(monkeypatch, tmp_path, lost):
    """The run may be cancelled already, so its end is not the command's: the same ask is repeated, never a new one."""
    ended = {'status': 'completed', 'conclusion': 'cancelled'}
    permits, moves, _ = queued_builder_run(monkeypatch, tmp_path, [lost, lost, b'{"moved": true}'], ended)
    assert remote.main(COMMAND) == 0
    assert [ask['cpus'] for ask in permits] == [4, 8]
    assert len(moves) == 3 and all(ask == moves[0] for ask in moves)


@pytest.mark.parametrize('answer, tries_gh', [(refusal(409, 'ci_no_room'), False), (refusal(404, 'x'), True)])
def test_a_builders_run_tico_does_not_move_keeps_waiting(monkeypatch, tmp_path, answer, tries_gh):
    permits, moves, by_gh = queued_builder_run(monkeypatch, tmp_path, [answer])
    assert remote.main(COMMAND) == 0
    assert [ask['cpus'] for ask in permits] == [4] and len(moves) == 1 and bool(by_gh) is tries_gh


def test_a_move_that_never_gets_an_answer_ends(monkeypatch, tmp_path):
    ended = {'status': 'completed', 'conclusion': 'cancelled'}
    permits, moves, _ = queued_builder_run(monkeypatch, tmp_path, [TimeoutError()], ended)
    remote.main(COMMAND)
    assert [ask['cpus'] for ask in permits] == [4] and len(moves) == remote.MOVE_TRIES


def test_a_default_above_8_vcpus_from_the_environment_is_refused_too(monkeypatch):
    monkeypatch.setenv('TICO_REMOTE_CPUS', '16')
    monkeypatch.setattr(remote, 'run', lambda *a, **k: pytest.fail('a 16-vCPU run was dispatched'))
    with pytest.raises(SystemExit) as exit:
        remote.main(['--', 'true'])
    assert exit.value.code == 2


def test_the_workflow_runs_only_spot_vms_of_8_vcpus_at_most_and_no_c_family():
    """Remote runs stay Large (8 vCPUs at most), on Spot, off the c-family pools that fell back to on-demand."""
    import yaml

    doc = yaml.safe_load((ROOT / '.github' / 'workflows' / 'remote-run.yml').read_text())
    assert doc[True]['workflow_dispatch']['inputs']['cpus']['options'] == ['4', '8']
    label = doc['jobs']['run']['runs-on']
    families = label.split('/family=')[1].split('/')[0].split('+')
    assert families and not [f for f in families if f.startswith('c')], families
    assert 'spot=false' not in label and 'retry=false' not in label
