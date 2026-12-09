"""A browser VM's cold setup gets each noble-security file from security.ubuntu.com, or from archive.ubuntu.com when the
first answers 404 (v0.6.487's web-journeys-1 failed both attempts on one deb), with Ubuntu's signatures still checked.

The real-APT tests need Ubuntu 24.04's apt-get and the network; set TICO_APT_NETWORK=1 to run them."""

import importlib.util
import os
import shutil
import subprocess
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
ACTION = ROOT / '.github/actions/ubuntu-security-fallback'
spec = importlib.util.spec_from_file_location('ubuntu_security_fallback', ACTION / 'fallback.py')
fallback = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fallback)

KEY = '/usr/share/keyrings/ubuntu-archive-keyring.gpg'
# RunsOn's x64 image (v0.6.487's logs: https archive and security, no Azure mirror).
RUNS_ON = f"""Types: deb
URIs: https://archive.ubuntu.com/ubuntu/
Suites: noble noble-updates noble-backports
Components: main universe restricted multiverse
Signed-By: {KEY}

# security
Types: deb
URIs: https://security.ubuntu.com/ubuntu/
Suites: noble-security
Components: main universe restricted multiverse
Signed-By: {KEY}
"""
# GitHub's hosted ubuntu-24.04 image: the archive through its Azure mirror list, security over http.
HOSTED = f"""Types: deb
URIs: mirror+file:/etc/apt/apt-mirrors.txt
Suites: noble noble-updates noble-backports
Components: main universe restricted multiverse
Signed-By: {KEY}

Types: deb
URIs: http://security.ubuntu.com/ubuntu
Suites: noble-security
Components: main universe restricted multiverse
Signed-By: {KEY}
"""


@pytest.mark.parametrize(
    'text, primary', [(RUNS_ON, 'https://security.ubuntu.com/ubuntu/'), (HOSTED, 'http://security.ubuntu.com/ubuntu')]
)
def test_noble_security_leaves_the_runners_source_and_the_rest_is_kept_as_it_was(text, primary):
    rest, values = fallback.split(text)
    assert 'noble-security' not in rest and values['uris'] == primary
    assert fallback.stanzas(rest) == fallback.stanzas(text)[:1]  # the archive's stanza, field for field
    source = fallback.stanzas(fallback.scoped(values, Path('/etc/apt/m'), 'amd64'))
    assert source == [
        [
            ('Types', 'deb'),
            ('URIs', 'mirror+file:/etc/apt/m'),
            ('Suites', 'noble-security'),
            ('Components', 'main universe restricted multiverse'),
            ('Architectures', 'amd64'),
            ('Signed-By', KEY),
        ]
    ]
    # The primary is tried first; the archive only for a file the primary does not serve.
    assert fallback.mirror_list(primary) == (
        f"{primary.rstrip('/')}/\tpriority:1\nhttps://archive.ubuntu.com/ubuntu/\tpriority:2\n"
    )


def test_a_stanza_that_also_carries_other_suites_keeps_them():
    text = RUNS_ON.replace('Suites: noble-security', 'Suites: noble-security noble-proposed')
    rest, _ = fallback.split(text)
    assert [dict(s)['Suites'] for s in fallback.stanzas(rest)] == [
        'noble noble-updates noble-backports',
        'noble-proposed',
    ]


@pytest.mark.parametrize(
    'change, reason',
    [
        (lambda t: t + '\n' + t.split('\n\n# security\n')[1], '2 enabled stanzas'),
        (lambda t: t.replace('Suites: noble-security', 'Suites: noble'), '0 enabled stanzas'),
        (
            lambda t: t.replace('Types: deb\nURIs: https://security', 'Types: deb deb-src\nURIs: https://security'),
            'Types',
        ),
        (lambda t: t.replace('https://security.ubuntu.com/ubuntu/', 'https://mirror.example/ubuntu/'), 'served from'),
        (lambda t: t.replace(f'Signed-By: {KEY}\n', '', 2), 'signed by'),
        (lambda t: t.replace('Components: main universe restricted multiverse\nSigned', 'Signed'), 'no components'),
    ],
)
def test_sources_it_was_not_written_for_are_refused_and_named(change, reason):
    with pytest.raises(fallback.Unrecognized, match=reason):
        fallback.split(change(RUNS_ON))


def test_a_disabled_stanza_is_not_moved():
    disabled = RUNS_ON.replace('Suites: noble-security', 'Suites: noble-security\nEnabled: no')
    with pytest.raises(fallback.Unrecognized, match='0 enabled'):
        fallback.split(disabled)


def _etc(tmp_path, text=RUNS_ON):
    parts = tmp_path / 'etc/apt/sources.list.d'
    parts.mkdir(parents=True)
    (parts / 'ubuntu.sources').write_text(text)
    return tmp_path / 'etc'


def test_configure_writes_the_scoped_source_and_its_mirror_list_readable_by_apt(tmp_path, capsys):
    etc = _etc(tmp_path)
    assert fallback.configure(etc, refresh=False) == [
        'https://security.ubuntu.com/ubuntu/',
        'https://archive.ubuntu.com/ubuntu/',
    ]
    apt = etc / 'apt'
    assert 'noble-security' not in (apt / 'sources.list.d/ubuntu.sources').read_text()
    source = (apt / 'sources.list.d/tico-noble-security.sources').read_text()
    assert f'URIs: mirror+file:{apt / "tico-noble-security.mirrors"}' in source
    for path in (apt / 'tico-noble-security.mirrors', apt / 'sources.list.d/tico-noble-security.sources'):
        assert path.stat().st_mode & 0o777 == 0o644
    assert 'then https://archive.ubuntu.com/ubuntu/' in capsys.readouterr().out


def test_a_one_line_noble_security_entry_is_refused_rather_than_left_beside_the_fallback(tmp_path):
    etc = _etc(tmp_path)
    (etc / 'apt/sources.list').write_text('deb http://security.ubuntu.com/ubuntu noble-security main\n')
    with pytest.raises(fallback.Unrecognized, match='one-line'):
        fallback.configure(etc, refresh=False)
    assert (etc / 'apt/sources.list.d/ubuntu.sources').read_text() == RUNS_ON


def test_a_failed_strict_refresh_fails_setup_and_names_both_endpoints(tmp_path, monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(
        fallback.subprocess, 'run', lambda cmd, **kw: calls.append(cmd) or subprocess.CompletedProcess(cmd, 100)
    )
    with pytest.raises(SystemExit) as stop:
        fallback.configure(_etc(tmp_path))
    assert stop.value.code == 1
    (cmd,) = calls
    assert 'APT::Update::Error-Mode=any' in cmd and cmd[-1] == 'update'
    assert f"Dir::Etc::sourcelist={tmp_path / 'etc/apt/sources.list.d/tico-noble-security.sources'}" in cmd
    out = capsys.readouterr().out
    assert '::error::' in out and 'security.ubuntu.com' in out and 'archive.ubuntu.com' in out


def test_the_canary_cannot_pass_without_the_fallback_and_its_primary_is_only_loopback(tmp_path, monkeypatch):
    monkeypatch.setattr(fallback.subprocess, 'run', lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout='amd64\n'))
    etc = _etc(tmp_path, RUNS_ON.replace('security.ubuntu.com', 'mirror.example'))
    (etc / 'os-release').write_text('NAME="Ubuntu"\nVERSION_CODENAME=noble\n')
    assert fallback.main(['configure', '--etc', str(etc), '--primary', 'http://127.0.0.1:18404/ubuntu/']) == 1
    assert fallback.main(['configure', '--etc', str(etc)]) == 0  # a changed image warns and keeps its sources
    with pytest.raises(SystemExit):
        fallback.main(['configure', '--etc', str(etc), '--primary', 'https://evil.example/ubuntu/'])


def test_the_web_journeys_set_it_up_from_the_reviewed_workflow_before_the_candidates_install():
    ci = yaml.safe_load((ROOT / '.github/workflows/ci.yml').read_text())
    canary = ci[True]['workflow_dispatch']['inputs']['canary_apt_primary_404']
    assert canary['default'] is False and canary['type'] == 'boolean' and canary.get('required') is False
    steps = ci['jobs']['web-journeys']['steps']
    control = next(i for i, s in enumerate(steps) if s.get('with', {}).get('path') == 'validation-control')
    assert steps[control]['with']['ref'] == '${{ github.workflow_sha }}'
    assert '.github/actions/ubuntu-security-fallback' in steps[control]['with']['sparse-checkout'].split()
    index = next(i for i, s in enumerate(steps) if s.get('uses', '').endswith('/ubuntu-security-fallback'))
    step = steps[index]
    assert step['uses'] == './validation-control/.github/actions/ubuntu-security-fallback'
    assert step['with'] == {'canary-primary-404': '${{ inputs.canary_apt_primary_404 }}'}
    # Bounded, never skipped, and its failure is the job's (the release verdict needs every shard).
    assert step['timeout-minutes'] <= 3 and 'if' not in step and 'continue-on-error' not in step
    install = next(i for i, s in enumerate(steps) if 'ci_install.sh browser' in s.get('run', ''))
    cleanup = next(i for i, s in enumerate(steps) if s.get('run') == 'rm -rf validation-control')
    assert control < index < cleanup < install
    action = yaml.safe_load((ACTION / 'action.yml').read_text())
    run = action['runs']['steps'][0]['run']
    assert 'sudo python3 -I "$FALLBACK" configure' in run and '--primary http://127.0.0.1:18404/ubuntu/' in run


# Real APT 2.8 against real Ubuntu-signed noble-security indexes, unprivileged (its own state, cache and sources).
network = pytest.mark.skipif(
    os.environ.get('TICO_APT_NETWORK') != '1' or not shutil.which('apt-get'),
    reason='needs apt-get and the network (TICO_APT_NETWORK=1)',
)
DEB = 'libcups2t64'


def _apt(tmp_path, primary, fallback_url):
    """apt-get with the scoped source on a mirror list of primary and fallback_url, as configure writes them."""
    apt = tmp_path / 'etc'
    for name in ('sources.list.d', 'apt.conf.d', 'preferences.d'):
        (apt / name).mkdir(parents=True)
    for name in ('state/lists/partial', 'cache/archives/partial'):
        (tmp_path / name).mkdir(parents=True)
    mirrors = apt / 'mirrors'
    mirrors.write_text(fallback.mirror_list(primary).replace(fallback.FALLBACK, fallback_url))
    _, values = fallback.split(RUNS_ON)
    (apt / 'sources.list.d/s.sources').write_text(fallback.scoped(values, mirrors, 'amd64'))
    user = subprocess.run(['id', '-un'], capture_output=True, text=True).stdout.strip()
    options = [
        *fallback.APT_OPTIONS,
        '-o',
        f'Dir::Etc={apt}',
        '-o',
        'Dir::Etc::sourcelist=/dev/null',
        '-o',
        f'Dir::State={tmp_path / "state"}',
        '-o',
        f'Dir::Cache={tmp_path / "cache"}',
        '-o',
        'Dir::State::status=/var/lib/dpkg/status',
        '-o',
        'Debug::NoLocking=1',
        '-o',
        f'APT::Sandbox::User={user}',
        '-o',
        'APT::Update::Error-Mode=any',
    ]

    def run(*args):
        return subprocess.run(['apt-get', *options, *args], cwd=tmp_path, capture_output=True, text=True, timeout=240)

    return run


class _Tampered(fallback._Primary):
    def do_GET(self):  # a signed InRelease with one changed byte
        import urllib.request

        if self.path.endswith('/InRelease'):
            with urllib.request.urlopen(self.upstream + self.path.split('/ubuntu', 1)[1], timeout=30) as answer:
                body = answer.read().replace(b'Origin: Ubuntu', b'Origin: Ubuntx', 1)
            self.send_response(200)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            super().do_GET()


@pytest.fixture
def primary():
    servers = []

    def start(handler=None):
        server = fallback.serve(0) if handler is None else ThreadingHTTPServer(('127.0.0.1', 0), handler)
        if handler is not None:
            import threading

            threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return f'http://127.0.0.1:{server.server_address[1]}/ubuntu/'

    yield start
    for server in servers:
        server.shutdown()


@network
def test_a_package_404_on_the_primary_is_fetched_from_the_archive_in_the_same_run(tmp_path, primary):
    apt = _apt(tmp_path, primary(), fallback.FALLBACK)
    assert apt('update').returncode == 0
    done = apt('download', DEB)
    assert done.returncode == 0, done.stdout + done.stderr
    assert '127.0.0.1' in done.stdout and 'https://archive.ubuntu.com/ubuntu noble-security' in done.stdout
    assert list(tmp_path.glob(f'{DEB}_*_amd64.deb'))  # apt checked its hash against the signed index


@network
def test_a_package_missing_from_both_endpoints_fails(tmp_path, primary):
    apt = _apt(tmp_path, primary(), primary())  # the "fallback" is a second primary: 404 for every package
    assert apt('update').returncode == 0
    done = apt('download', DEB)
    assert done.returncode != 0 and '404' in done.stdout + done.stderr


@network
def test_a_bad_signature_fails_the_strict_refresh(tmp_path, primary):
    apt = _apt(tmp_path, primary(_Tampered), fallback.FALLBACK)
    done = apt('update')
    assert done.returncode != 0 and 'BADSIG' in done.stdout + done.stderr
