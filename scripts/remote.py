#!/usr/bin/env python3
"""Run one heavy command on a fresh VM (.github/workflows/remote-run.yml) instead of on this computer.

    python3 scripts/remote.py [--setup python|browser|rust|all] [--cpus 4|8] [--minutes N] [--ref SHA] -- CMD...

It runs the pushed commit (HEAD by default), never this checkout's uncommitted files, waits for the result, prints the
command's last lines and keeps the whole log under .remote-runs/. Every setup installs the root npm packages, and a
command that names web/ (`cd web`, `web/...`, `--prefix web`) gets web/'s packages first (web_ready). The exit code is
the command's own. `gh` must be signed in. A person's needs permission to dispatch workflows on the repository; a
builder's does not, since Tico starts its run. scripts/heavy.sh calls it when TICO_HEAVY_REMOTE=1. At most TICO_REMOTE_MAX (8 by default; 0 means no cap) of the repository's remote
runs go at once: a run past that waits up to 20 minutes for a slot, then exits without dispatching. A run
on 4 CPUs is free on GitHub's runner; one on 8 is billed by the minute, and Tico's CI permit (below) is what limits that
spend. A 4-CPU run that GitHub has not started after two minutes moves to an 8-CPU machine of Tico's CI pool, while the
repository variable TICO_CI_POOL is `true`. A failed exit is never 0: see EXIT_CODES (75 when the run was never dispatched, 76 when it was
dispatched but ended without the command's result).

A builder's run (one started by a Tico bot, which has HUB_TOKEN and HUB_TASK_ID) first asks Tico for a permit
(backend/ci_runs.py): when its ticket has used its build-time minutes, or today's CI share is used up, the run is not
dispatched, one line says why, and the exit code is 3. A run that Tico cannot be asked about is refused too. Tico then
starts the permitted run itself; where it cannot (an older server, or no GitHub App on this repository), `gh` does. Tico
also moves a builder's stuck run to the CI pool: it reserves the machine there, then cancels the run.
"""

import argparse
import json
import os
from pathlib import Path
import random
import re
import shlex
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from typing import NoReturn
import uuid


def _sleep(seconds):
    """Every pause goes through here, so a test replaces this and not time.sleep for the whole process."""
    time.sleep(seconds)


def _monotonic():
    """The deadline clock: a test replaces this and not time.monotonic for the whole process."""
    return time.monotonic()


def _now():
    """The wall clock (epoch seconds): a test replaces this and not time.time for the whole process."""
    return time.time()


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = 'remote-run.yml'
TAIL = 200
CAP = 8  # remote runs of this repository at once; TICO_REMOTE_MAX overrides it
WAIT_LIMIT = 20 * 60  # seconds a dispatch waits for a free slot
CHECK_LIMIT = 2 * 60  # seconds the count may keep failing before a dispatch goes ahead without it
BUSY = ('queued', 'in_progress', 'waiting', 'pending')
EX_NOT_DISPATCHED = 75  # EX_TEMPFAIL: no run started, so the command never ran; trying again later can work
EX_NO_RESULT = 76  # EX_PROTOCOL: a run started, but it ended without the command's exit code
START_LIMIT = 2 * 60  # seconds a 4-CPU run waits for GitHub's runner before it moves to the CI pool
MACHINE_LIMIT = 15 * 60  # seconds a run waits for any machine before it is cancelled
MOVE_TRIES = 10  # asks, one a poll, for a clear answer from Tico about a run that is moving
RUN_LIMIT = 2 * 60 * 60  # seconds a dispatched run may take to finish, queue time included
EXIT_CODES = """exit codes:
  the command's own code   it ran to the end (0 on success; 124 when --minutes ran out)
  75                       never dispatched: the run cap held it past 20 minutes, GitHub refused the dispatch,
                           the commit is not pushed, or TICO_REMOTE_MAX is not a whole number
  76                       dispatched, but no result: no machine in 15 minutes, cancelled, the VM was lost or never ran the command, the log
                           is missing or unreadable, or the run did not finish within 2 hours
  3                        refused by Tico's CI cap: a builder's ticket or the company's daily CI share is used up
                           (not dispatched; one line says why)
  2                        a bad command line
"""


def fail(code, message) -> NoReturn:
    """Say why remote.py stopped on stderr, and exit with `code` (see EXIT_CODES)."""
    print(f'remote: {message}', file=sys.stderr, flush=True)
    raise SystemExit(code)


REFUSED = 3  # the exit code when Tico's CI cap refuses a builder's run
PERMIT_TIMEOUT = 30  # seconds a permit request may take
# Cloudflare in front of Tico refuses Python's default User-Agent (error 1010) with a 403 before Tico sees the ask, as
# clients/tool_call.py notes, so the permit names its own agent.
USER_AGENT = 'tico-remote-run'


def rate_limit_wait():
    """Seconds until GitHub's core API limit resets: at most 15 minutes, and 60 when the reset is unknown or past (a
    secondary limit has no reset time of its own)."""
    reset = subprocess.run(
        ['gh', 'api', 'rate_limit', '--jq', '.resources.core.reset'],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()
    seconds = int(reset) - int(_now()) if reset.isdigit() else 0
    return min(seconds, 900) if seconds > 0 else 60


def gh(*args, capture=True, poll=False, failure=EX_NO_RESULT):
    """`gh`. With `poll` (a poll loop's call), a rate-limit failure waits for the reset, then retries. Any other failure
    exits with `failure`."""
    while True:
        result = subprocess.run(['gh', *args], cwd=ROOT, capture_output=capture, text=True, check=False)
        if result.returncode == 0:
            return result.stdout
        error = (result.stderr or '').strip()
        if not poll or not ('rate limit' in error.lower() or 'http 429' in error.lower()):
            fail(failure, f'gh {" ".join(args[:2])} failed: {error}')
        seconds = rate_limit_wait()
        print(f'remote: GitHub API rate limit hit; retrying in {seconds} s', file=sys.stderr, flush=True)
        _sleep(seconds)


def git(*args):
    return subprocess.run(['git', *args], cwd=ROOT, capture_output=True, text=True, check=True).stdout.strip()


def in_checkout(arg):
    """A path inside this checkout, alone or as a flag's value (--out=PATH), relative to it; any other word as it is."""
    flag, value = arg.split('=', 1) if arg.startswith('-') and '=' in arg else ('', arg)
    if not os.path.isabs(value):
        return arg
    for path in (os.path.normpath(value), os.path.realpath(value)):
        if Path(path).is_relative_to(ROOT):
            relative = str(Path(path).relative_to(ROOT))
            return f'{flag}={relative}' if flag else relative
    return arg


def portable(command):
    """A local interpreter path (a venv's python, a node install) becomes the VM's own interpreter of that name, and a
    path inside this checkout becomes relative to it: the VM runs the command from its own checkout, somewhere else.
    release_checks.py re-runs itself through heavy.sh by its absolute path."""
    if not command:
        return []
    first = command[0]
    if '/' in first and Path(first).name.startswith('python'):
        first = 'python'
    elif '/' in first and Path(first).name == 'node':
        first = 'node'
    return [in_checkout(first), *map(in_checkout, command[1:])]


def setup_for(command):
    """The least setup that runs this command: npm and Playwright for a Node command, Rust for cargo and for a release
    check with --release (it builds the release binaries)."""
    text = ' '.join(command)
    browser = any(word in text for word in ('playwright', 'npm ', 'npx '))
    rust = 'cargo' in text or ('release_checks.py' in text and '--release' in text)
    return 'all' if browser and rust else 'browser' if browser else 'rust' if rust else 'python'


# `web` as a word or a path's first folder: `cd web`, `web/src`, `--prefix web`, `-C web`; not test_web.py or webhooks.
WEB = re.compile(r'(?<![\w.-])web(?![\w.-])')
WEB_INSTALL = (
    'if [ -f web/package-lock.json ]; then (cd web && npm ci --no-audit --no-fund --prefer-offline) || exit $?; fi; '
)


def web_ready(line):
    """The shell line the VM runs for `line`: web/'s packages first when it names web/. The VM's install
    (scripts/ci_install.sh) covers the root packages only, so `npx tsr` or `npm run typecheck` in web/ failed with
    `tsr: not found`. A command that installs them itself installs them twice (about 6 s): an `npm ci` in the command
    may be the root's. An install that fails ends the run with npm's exit code, before the command."""
    if not WEB.search(line):
        return line
    return WEB_INSTALL + line


def find_run(run_id, deadline):
    title = f'Remote run {run_id}'
    _sleep(5)  # the dispatched run takes a few seconds to reach the list
    while _monotonic() < deadline:
        runs = json.loads(
            gh(
                'run',
                'list',
                '--workflow',
                WORKFLOW,
                '--event',
                'workflow_dispatch',
                '--limit',
                '30',
                '--json',
                'databaseId,displayTitle,url',
                poll=True,
            )
        )
        for run in runs:
            if run['displayTitle'] == title:
                return run
        _sleep(10)
    fail(EX_NO_RESULT, f'dispatched, but "{title}" did not appear; see the Remote run workflow in Actions')


def move_to_pool(run, run_id, next_id, environ=os.environ):
    """Cancels a run GitHub has not started, when Tico's CI pool can take it. False leaves the run waiting; None means it
    may be cancelled, so the same ask has to be repeated. Tico moves a builder's, reserving `next_id` on the pool first:
    the bot's own token may neither cancel a run nor read the pool's variable. While the pool is off, 8 vCPUs is a RunsOn
    VM, so the run it starts next runs either way."""
    if builder(environ):
        body = {'remote_id': run_id, 'github_run_id': run['databaseId'], 'next_id': next_id}
        try:
            ask_tico('/api/v2/ci/runs/move', body, f'{run_id}-move', environ)
            return True
        except urllib.error.HTTPError as error:
            code, detail = problem_of(error)
            if not tico_cannot(error, code):
                print(f'remote: still waiting for GitHub: {detail or error.code}', file=sys.stderr, flush=True)
                return None if error.code >= 500 or error.code in (408, 429) else False
        except LookupError as error:
            print(f'remote: still waiting for GitHub: {error}', file=sys.stderr, flush=True)
            return False
        except (urllib.error.URLError, OSError, ValueError) as error:
            print(f'remote: no answer from Tico yet ({type(error).__name__})', file=sys.stderr, flush=True)
            return None

    def ask(*args):
        return subprocess.run(['gh', *args], cwd=ROOT, capture_output=True, text=True, check=False)

    pool = ask('variable', 'get', 'TICO_CI_POOL')
    if pool.returncode or pool.stdout.strip() != 'true':
        return False
    return ask('run', 'cancel', str(run['databaseId'])).returncode == 0


def no_machine(run) -> NoReturn:
    """Cancels a run that got no machine, so it does not start hours later, and says so."""
    number = str(run['databaseId'])
    cancelled = subprocess.run(['gh', 'run', 'cancel', number], cwd=ROOT, capture_output=True, text=True, check=False)
    end = 'cancelled it' if cancelled.returncode == 0 else f'could not cancel it: gh run cancel {number}'
    fail(
        EX_NO_RESULT,
        f'no machine took run {number} in {MACHINE_LIMIT // 60} minutes; {end}. The command did not run, and waiting '
        "longer rarely helps. Try --cpus 4 (GitHub's own runners) if this was 8, and report that the machines are stuck",
    )


def wait(run, run_id=None, next_id=None):
    """The run's conclusion. With `next_id`, None when GitHub did not start it in START_LIMIT and it was cancelled, so
    that `next_id` takes over. While that is not clear, a run that has ended may have ended because of the move."""
    last, ran = None, False
    asks = 0
    started = _monotonic()
    deadline = started + RUN_LIMIT
    while True:
        view = json.loads(gh('run', 'view', str(run['databaseId']), '--json', 'status,conclusion', poll=True))
        if view['status'] != last:
            print(f'remote: {view["status"]}', file=sys.stderr, flush=True)
            last = view['status']
        stuck = view['status'] not in ('in_progress', 'completed') and _monotonic() - started >= START_LIMIT
        if next_id and (asks or stuck):
            asks += 1
            moved = move_to_pool(run, run_id, next_id)
            if moved:
                return None
            if moved is False or asks >= MOVE_TRIES:
                next_id = None
        if view['status'] == 'completed' and not (next_id and asks):
            return view['conclusion']
        # RunsOn starts a run again when it loses the machine, so one that ran once is left to wait.
        ran = ran or view['status'] in ('in_progress', 'completed')
        if not ran and _monotonic() - started >= MACHINE_LIMIT:
            no_machine(run)
        if _monotonic() >= deadline:
            fail(
                EX_NO_RESULT,
                f'run {run["databaseId"]} was still {view["status"]} after {RUN_LIMIT // 3600} hours; giving up on it',
            )
        _sleep(30)


def remote_cap():
    """TICO_REMOTE_MAX, or CAP when it is unset; 0 means no cap."""
    value = os.environ.get('TICO_REMOTE_MAX', '').strip()
    if not value:
        return CAP
    if not value.isdigit():
        fail(EX_NOT_DISPATCHED, f'TICO_REMOTE_MAX must be a whole number (0 means no cap), not {value!r}')
    return int(value)


def busy_remote_runs():
    """How many of the newest 100 runs of the workflow are queued, running, waiting or pending. One API call: GitHub
    filters a run list by a single status, so the four states are counted from one list."""
    result = subprocess.run(
        ['gh', 'api', f'repos/{{owner}}/{{repo}}/actions/workflows/{WORKFLOW}/runs?per_page=100'],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode:
        raise RuntimeError(' '.join((result.stderr or 'gh api failed').split()))
    try:
        return sum(run['status'] in BUSY for run in json.loads(result.stdout)['workflow_runs'])
    except (ValueError, KeyError, TypeError) as error:
        raise RuntimeError(f'unreadable run list ({error})') from None


def wait_for_capacity(cap):
    """Return True once fewer than `cap` remote runs are busy. While the count fails, retry with backoff; after two
    minutes of failures, warn and return False, so the caller dispatches anyway and CI still works. A wait past 20
    minutes exits without dispatching."""
    if not cap:
        return True
    started = _monotonic()
    failing_since, retry = None, 5
    while True:
        try:
            busy = busy_remote_runs()
        except RuntimeError as error:
            now = _monotonic()
            failing_since = now if failing_since is None else failing_since
            left = CHECK_LIMIT - (now - failing_since)
            if left <= 0:
                print(
                    f'remote: warning: could not count busy remote runs for 2 min ({error}); dispatching without the cap',
                    file=sys.stderr,
                    flush=True,
                )
                return False
            print(
                f'remote: could not count busy remote runs ({error}); retrying in {min(retry, left):g} s',
                file=sys.stderr,
                flush=True,
            )
            _sleep(min(retry, left))
            retry = min(retry * 2, 60)
            continue
        failing_since, retry = None, 5
        if busy < cap:
            return True
        waited = _monotonic() - started
        if waited >= WAIT_LIMIT:
            fail(
                EX_NOT_DISPATCHED,
                f'{busy} remote runs still busy (cap {cap}) after 20 min; not dispatching. '
                'Wait for them to finish, or raise TICO_REMOTE_MAX.',
            )
        print(f'waiting: {busy} remote run{"" if busy == 1 else "s"} busy (cap {cap})', file=sys.stderr, flush=True)
        # Jittered, so agents that started together don't all poll and dispatch together.
        _sleep(min(random.uniform(30, 60), WAIT_LIMIT - waited))


def ask_tico(path, body, key, environ):
    """One keyed write to Tico as the running turn: its JSON answer. A persistent harness's `tico-file:<path>` token is
    read from that file, as clients/tico.py does; LookupError when that turn is over."""
    token = environ['HUB_TOKEN'].strip()
    if token.startswith('tico-file:'):
        try:
            token = Path(token[len('tico-file:') :]).read_text().strip()
        except OSError:
            token = ''
        if not token:
            raise LookupError('no active Tico turn')
    request = urllib.request.Request(
        environ['HUB_API_URL'].strip().rstrip('/') + path,
        data=json.dumps(body).encode(),
        method='POST',
        headers={
            'Authorization': 'Bearer ' + token,
            'Content-Type': 'application/json',
            'Idempotency-Key': key,
            'User-Agent': USER_AGENT,
        },
    )
    with urllib.request.urlopen(request, timeout=PERMIT_TIMEOUT) as response:
        return json.loads(response.read() or b'{}')


def problem_of(error):
    """(code, detail) of Tico's refusal, or two empty strings when the answer is not Tico's."""
    try:
        problem = json.loads(error.read())['error']
        return problem['code'], problem['detail']
    except (OSError, ValueError, KeyError, TypeError):
        return '', ''


def tico_cannot(error, code):
    """Whether this Tico starts and moves no runs here, which leaves them to `gh`: an older one has no such route."""
    return error.code in (404, 405) or code == 'ci_start_unavailable'


def builder(environ):
    """Whether a Tico bot's turn started this run. One a person starts from a terminal has no hub credential."""
    return all(environ.get(name, '').strip() for name in ('HUB_API_URL', 'HUB_TOKEN', 'HUB_TASK_ID'))


def permit(run_id, cpus, minutes, environ=os.environ):
    """Tico's answer for a builder's run: None to go ahead, or the one line that refuses it. A person's run needs no
    permit. A builder whose Tico cannot be asked is refused, so its minutes are never spent unrecorded. The run id is the
    write's Idempotency-Key, so a retried ask is the same permit."""
    if not builder(environ):
        return None
    body = {
        'task_id': environ['HUB_TASK_ID'].strip(),
        'remote_id': run_id,
        'cpus': int(cpus),
        'minutes': int(minutes),
    }
    try:
        answer = ask_tico('/api/v2/ci/permits', body, run_id, environ)
    except LookupError as error:
        return f'{error} to ask for the CI cap; not starting the run'
    except urllib.error.HTTPError as error:
        return f'Tico refused the run (HTTP {error.code}); not starting it'
    except (urllib.error.URLError, OSError, ValueError) as error:
        return f'could not reach Tico for the CI cap ({type(error).__name__}); not starting the run'
    if answer.get('allowed') is True:
        return None
    return ' '.join(str(answer.get('message') or 'Remote run refused').split())


def start(run_id, ref, line, setup, environ=os.environ):
    """Whether Tico started a builder's permitted run. False leaves it to `gh`: a person's run, or a Tico that cannot
    start it. Any other refusal exits. When no answer came back the run may have started, so that is EX_NO_RESULT."""
    if not builder(environ):
        return False
    body = {'remote_id': run_id, 'ref': ref, 'command': line, 'setup': setup}
    try:
        ask_tico('/api/v2/ci/runs', body, f'{run_id}-start', environ)
    except urllib.error.HTTPError as error:
        code, detail = problem_of(error)
        if tico_cannot(error, code):
            return False
        known = error.code < 500 or code == 'ci_start_failed'
        fail(
            EX_NOT_DISPATCHED if known else EX_NO_RESULT,
            f'Tico did not start the run (HTTP {error.code}){": " + detail if detail else ""}',
        )
    except LookupError as error:
        fail(EX_NOT_DISPATCHED, f'{error} to start the run')
    except (urllib.error.URLError, OSError, ValueError) as error:
        fail(EX_NO_RESULT, f'no answer from Tico about starting run {run_id} ({type(error).__name__})')
    return True


def dispatch(run_id, ref, line, setup, cpus, minutes):
    """Start the run with `gh`. The workflow comes from main, so a branch can't change what a remote run may do."""
    inputs = {'id': run_id, 'ref': ref, 'command': line, 'setup': setup, 'cpus': cpus, 'minutes': minutes}
    fields = [word for name, value in inputs.items() for word in ('-f', f'{name}={value}')]
    gh('workflow', 'run', WORKFLOW, '--ref', 'main', *fields, failure=EX_NOT_DISPATCHED)


def run(command, *, setup=None, cpus='4', minutes=50, ref=None, echo=True, pre_push_head=None, run_id=None):
    """Run `command` on a fresh VM against the pushed `ref` (HEAD) and wait for it: (exit code, the run's log folder).
    The code is None when the VM never ran the command to the end (setup failed, canceled, timed out, or the Spot
    VM was reclaimed). `echo` prints the command's last lines here, as `remote.py` itself does. A stop before the
    dispatch exits with EX_NOT_DISPATCHED instead of returning. `run_id` is one Tico already reserved for this run."""
    cap = remote_cap()
    try:
        ref = git('rev-parse', ref or 'HEAD')
    except subprocess.CalledProcessError:
        fail(EX_NOT_DISPATCHED, f'cannot resolve {ref or "HEAD"!r} to a commit')
    if not git('branch', '-r', '--contains', ref):
        fail(EX_NOT_DISPATCHED, f'{ref[:7]} is not pushed; push it first (the VM runs the pushed commit)')
    command = portable(command)
    run_id = run_id or uuid.uuid4().hex[:12]
    setup = setup or setup_for(command)
    label = f'pre-push checks for {pre_push_head}' if pre_push_head else shlex.join(command)
    print(
        f'remote: {label} at {ref[:7]} on {cpus} vCPUs ({setup} setup), id {run_id}',
        file=sys.stderr,
        flush=True,
    )
    refusal = permit(run_id, cpus, minutes)
    if refusal:
        print(f'remote: {refusal}', file=sys.stderr, flush=True)
        raise SystemExit(REFUSED)
    wait_for_capacity(cap)
    line = web_ready(shlex.join(command))
    if not start(run_id, ref, line, setup):
        dispatch(run_id, ref, line, setup, cpus, minutes)
    found = find_run(run_id, _monotonic() + 120)
    print(f'remote: {found["url"]}', file=sys.stderr, flush=True)
    next_id = uuid.uuid4().hex[:12] if cpus == '4' else None
    conclusion = wait(found, run_id, next_id)
    if conclusion is None:
        print("remote: GitHub's runners are full; starting again on Tico's CI pool", file=sys.stderr, flush=True)
        again = {'setup': setup, 'minutes': minutes, 'ref': ref, 'echo': echo, 'pre_push_head': pre_push_head}
        return run(command, cpus='8', run_id=next_id, **again)
    logs = ROOT / '.remote-runs' / run_id
    logs.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as scratch:
        fetched = (
            subprocess.run(
                [
                    'bash',
                    'scripts/ci/retry.sh',
                    '--clear',
                    scratch,
                    '--permanent',
                    'HTTP (404|410)|no (valid )?artifacts? (match|found)',
                    '--',
                    'gh',
                    'run',
                    'download',
                    str(found['databaseId']),
                    '-n',
                    f'remote-run-{run_id}',
                    '-D',
                    scratch,
                ],
                cwd=ROOT,
                check=False,
            ).returncode
            == 0
        )
        for name in ('command', 'output.log', 'exit-code'):
            if (Path(scratch) / name).is_file():
                (logs / name).write_bytes((Path(scratch) / name).read_bytes())
    output = logs / 'output.log'
    if echo and output.is_file():
        print('\n'.join(output.read_text(errors='replace').splitlines()[-TAIL:]))
    code_file = logs / 'exit-code'
    if not fetched or not code_file.is_file():
        print(f'remote: no result ({conclusion}); see {found["url"]}', file=sys.stderr, flush=True)
        return None, logs
    text = code_file.read_text().strip()
    if not text.isdigit():
        print(f'remote: no exit code in the log ({text[:40]!r}); see {found["url"]}', file=sys.stderr, flush=True)
        return None, logs
    code = int(text)
    if pre_push_head and conclusion != 'success' and code == 0:
        print(f'remote: workflow ended with {conclusion} despite command success', file=sys.stderr)
        return None, logs
    print(f'remote: exit code {code}; full log {output.relative_to(ROOT)}; {found["url"]}', file=sys.stderr)
    return code, logs


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__.split('\n')[0], epilog=EXIT_CODES, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        '--setup',
        choices=('python', 'browser', 'rust', 'all'),
        help='what the VM installs first (default: guessed from the command)',
    )
    parser.add_argument('--cpus', choices=('4', '8'), default=os.environ.get('TICO_REMOTE_CPUS', '4'))
    # Remote runs stay on Spot VMs of 8 vCPUs at most. The whole default Python suite took about 19 minutes on 16 vCPUs
    # (a test worker per vCPU), so it runs as two time-balanced halves on 8, each its own remote run, at once:
    #   remote.py --cpus 8 -- python scripts/release_checks.py --shard 1/2   (and --shard 2/2)
    parser.add_argument('--minutes', type=int, default=50, help='time limit for the command (1 to 60)')
    parser.add_argument('--ref', help='commit to run (default: HEAD, which must be pushed)')
    parser.add_argument('command', nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    command = args.command[1:] if args.command[:1] == ['--'] else args.command
    if not command:
        parser.error('a command is required, after --')
    # argparse checks --cpus against its choices but not a default taken from TICO_REMOTE_CPUS; a 16 there would reach
    # the workflow, fail its input check and exit 75 ("try again later") for a run that can never start.
    if args.cpus not in ('4', '8'):
        parser.error(f'TICO_REMOTE_CPUS must be 4 or 8, not {args.cpus!r}')
    if git('status', '--porcelain', '--untracked-files=no'):
        print('remote: uncommitted changes are not included; running the pushed commit', file=sys.stderr)
    code, _ = run(command, setup=args.setup, cpus=args.cpus, minutes=args.minutes, ref=args.ref)
    return EX_NO_RESULT if code is None else code


if __name__ == '__main__':
    raise SystemExit(main())
