"""The image pins in Dockerfile and docker/versions.env, checked in seconds instead of in an image build.

A base image left on a moving tag, a Debian package name the base release no longer has, an SQLite option dropped
from the build, or a pinned package with no wheel for the image's Python fails only when Release validation builds
the images, half an hour in. These read the files directly. The slow tests build the pinned SQLite the way the
image does, and check the apt packages and the Python pins against Debian's and PyPI's indexes.
"""

import json
import re
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))  # run by file name (--record), its own folder is first on the path, not the repository

from backend.tests.helpers.wait import wait_for  # noqa: E402

DOCKERFILE = (ROOT / 'Dockerfile').read_text()
VERSIONS = dict(
    line.split('=', 1)
    for line in (ROOT / 'docker/versions.env').read_text().splitlines()
    if line and not line.startswith('#')
)
SQLITE_SH = (ROOT / 'docker/sqlite.sh').read_text()
# What Debian's SQLite does that Tico's data depends on, so the newer build behaves the same.
SQLITE_OPTIONS = (
    'ENABLE_FTS5',
    'ENABLE_FTS4',
    'ENABLE_DBSTAT_VTAB',
    'ENABLE_MATH_FUNCTIONS',
    'ENABLE_RTREE',
    'ENABLE_COLUMN_METADATA',
    'SECURE_DELETE',
    'DEFAULT_RECURSIVE_TRIGGERS',
    'MAX_VARIABLE_NUMBER=250000',
    'LIKE_DOESNT_MATCH_BLOBS',
)
# Debian 13 (trixie) renamed these for 64-bit time; the old names install nothing there.
TRIXIE_RENAMED = ('libasound2', 'libatk-bridge2.0-0', 'libatk1.0-0', 'libatspi2.0-0', 'libcups2', 'libglib2.0-0')
# Pins with no wheel for the image's Python that the venv stage builds (it has a compiler and their headers).
# Packages with no wheel, built by uv in the venv stage, and the headers each needs there (None: pure Python).
BUILT_IN_THE_VENV_STAGE = {'pyyaml': 'libyaml-dev', 'dkimpy': None}
# Pins the server's free-threaded venv (Dockerfile venv-ft) leaves out: psycopg's binary extra has no free-threaded wheel.
LEFT_OUT_OF_THE_SERVER_VENV = {'psycopg-binary'}
DIGEST = re.compile(r'@sha256:[0-9a-f]{64}$')
# The images ship for both (Release validation builds each, .github/workflows/ci.yml); a pin needs a wheel for each.
ARCHES = ('x86_64', 'aarch64')
# glibc in each Debian release (packages.debian.org/<release>/libc6); a manylinux wheel needing newer won't install.
DEBIAN_GLIBC = {'bookworm': (2, 36), 'trixie': (2, 41)}
# The legacy manylinux names and the glibc each one means (PEP 600).
LEGACY_MANYLINUX = {'1': (2, 5), '2010': (2, 12), '2014': (2, 17)}


def python_image():
    return re.search(r'^ARG PYTHON_IMAGE=(\S+)$', DOCKERFILE, re.M).group(1)


def stage(name):
    return next(s for s in re.split(r'^FROM ', DOCKERFILE, flags=re.M) if re.match(rf'\S+ AS {name}\n', s))


def apt_packages(text):
    packages = set()
    for command in re.findall(r'apt-get install([^&;]*)', text.replace('\\\n', ' ')):
        packages |= {word for word in command.split() if not word.startswith(('-', '$'))}
    return packages


def test_the_python_image_is_a_stable_release_pinned_by_digest():
    image = python_image()
    match = re.fullmatch(r'python:(\d+)\.(\d+)\.(\d+)-slim-(\w+)@sha256:[0-9a-f]{64}', image)
    assert match, f'{image}: pin python:X.Y.Z-slim-<debian>@sha256:<digest>, never a moving or pre-release tag'
    assert (int(match[1]), int(match[2])) >= (3, 12)


@pytest.mark.parametrize('dockerfile', ['Dockerfile', 'relay-rs/Dockerfile'])
def test_every_base_image_is_pinned_by_digest(dockerfile):
    text = (ROOT / dockerfile).read_text()
    stages = set(re.findall(r'^FROM \S+ AS (\S+)$', text, re.M))
    for image in re.findall(r'^FROM (\S+)', text, re.M):
        # A stage chosen by an argument (runner-bin-${NATIVE}) is one of the stages; scratch is empty, nothing to pin.
        stage = re.compile(re.sub(r'\\\$\\\{\w+\\\}', r'[\\w-]+', re.escape(image)))
        if not any(stage.fullmatch(name) for name in stages) and image not in ('${PYTHON_IMAGE}', 'scratch'):
            assert DIGEST.search(image), f'{dockerfile}: {image} is not pinned by digest'
    for image in re.findall(r'^ARG \w+_IMAGE=(\S+)$', text, re.M):
        assert DIGEST.search(image), f'{dockerfile}: {image} is not pinned by digest'


def test_runner_packages_exist_on_the_images_debian_release():
    if not python_image().split('@')[0].endswith('-trixie'):
        pytest.skip('only trixie renamed these packages')
    stale = sorted(apt_packages(DOCKERFILE) & set(TRIXIE_RENAMED))
    assert not stale, f'{stale}: trixie names these with a t64 suffix (e.g. libasound2t64)'


def test_the_sqlite_pin_is_complete_and_matches_the_download_name():
    assert re.fullmatch(r'3\.\d+\.\d+', VERSIONS['SQLITE_VERSION'])
    major, minor, patch = map(int, VERSIONS['SQLITE_VERSION'].split('.'))
    assert VERSIONS['SQLITE_ID'] == f'{major}{minor:02d}{patch:02d}00', 'sqlite.org names 3.54.1 as 3540100'
    assert re.fullmatch(r'20\d\d', VERSIONS['SQLITE_YEAR'])
    assert re.fullmatch(r'[0-9a-f]{64}', VERSIONS['SQLITE_SHA3_256'])


def test_the_sqlite_build_keeps_debians_behaviour():
    for option in SQLITE_OPTIONS:
        assert re.search(rf'-DSQLITE_{re.escape(option)}\b', SQLITE_SH), option
    assert '-DSQLITE_OMIT_LOOKASIDE' not in SQLITE_SH  # Debian's; it only makes SQLite slower


def test_every_python_image_checks_its_sqlite_after_its_own_apt_installs():
    # The runner keeps the standard Python; the server runs the free-threaded one, with the same SQLite.
    assert 'sqlite.sh install' in stage('python') and 'sqlite.sh install' in stage('python-ft')
    for image, python in (('runner', 'python'), ('server', 'python-ft')):
        # Each image is its everything-but-the-binary stage (where the apt installs are) plus the binary.
        name = f'{image}-without-binary'
        assert re.search(rf'^FROM {name} AS ', f'FROM {stage(image)}', re.M), f'{image} must build on {name}'
        text = stage(name)
        assert re.search(rf'^FROM {python} AS ', f'FROM {text}', re.M), f'{name} must build on the {python} stage'
        if 'apt-get install' in text:  # an apt upgrade could bring Debian's SQLite back; the check catches it
            assert text.rindex('sqlite.sh check') > text.rindex('apt-get install'), name


# Jobs that set Python up and never open a database, so they keep the runner's SQLite.
NO_SQLITE_JOBS = {
    ('pr-checks.yml', 'plan'),  # plans the test shards from git and timing files
    ('flaky-tests.yml', 'detect'),  # reads workflow runs from the GitHub API
    ('stale-pr-sweep.yml', 'keep'),  # reads and requeues pull requests
    ('pr-cache.yml', 'python'),  # fills the pip, venv and npm caches
}
SQLITE_CACHE = '~/.cache/tico-sqlite'


def test_every_ci_python_that_opens_a_database_runs_the_images_sqlite():
    """A runner's Python links Ubuntu's SQLite (3.45.1 on 24.04), whose planner chose a full index scan where the
    images' 3.54.1 seeks. Each job that sets Python up then runs .github/actions/sqlite, which links that Python's
    _sqlite3 alone to the images' build. A job testing another commit (a candidate, a ref) takes the action and
    script from the workflow's own commit, so a commit from before the action still gets it."""
    import yaml

    seen = set()
    for path in sorted((ROOT / '.github/workflows').glob('*.yml')):
        for name, job in (yaml.safe_load(path.read_text())['jobs'] or {}).items():
            steps = job.get('steps') or []
            setup = [i for i, step in enumerate(steps) if 'actions/setup-python@' in step.get('uses', '')]
            if not setup:
                continue
            seen.add((path.name, name))
            if (path.name, name) in NO_SQLITE_JOBS:
                continue
            uses = [step['uses'] for step in steps[setup[-1] + 1 :] if step.get('uses', '').endswith('/actions/sqlite')]
            assert len(uses) == 1, (
                f'{path.name} {name}: add `- uses: ./.github/actions/sqlite` after setup-python, or list the job '
                'in NO_SQLITE_JOBS if it never opens a database'
            )
            refs = {
                str((s.get('with') or {}).get('ref', '')) for s in steps if 'actions/checkout@' in s.get('uses', '')
            }
            if refs - {'', '${{ github.workflow_sha }}'}:
                assert uses[0] == './validation-control/.github/actions/sqlite', f'{path.name} {name}'
            sparse = [
                s for s in steps if (s.get('with') or {}).get('sparse-checkout') and 'validation-control' in str(s)
            ]
            if sparse:  # the workflow's actions and script only, removed before the job's own steps see the tree
                at = next(i for i, s in enumerate(steps) if s.get('uses', '').endswith('/actions/sqlite'))
                gone = next(i for i, s in enumerate(steps) if s.get('run') == 'rm -rf validation-control')
                # Only more of the workflow's own actions (the Ubuntu security fallback) may run in between.
                between = steps[at + 1 : gone]
                assert gone > at and all(
                    s.get('uses', '').startswith('./validation-control/.github/actions/') for s in between
                ), f'{path.name} {name}'
    assert NO_SQLITE_JOBS <= seen, sorted(NO_SQLITE_JOBS - seen)
    action = (ROOT / '.github/actions/sqlite/action.yml').read_text()
    assert 'SQLITE_SH: ${{ github.action_path }}/../../../docker/sqlite.sh' in action
    assert '"$SQLITE_SH" build' in action and '"$SQLITE_SH" use' in action and '" install' not in action
    assert '${TICO_VERSIONS_ENV:-/tmp/versions.env}' in SQLITE_SH
    assert '. "$versions"' not in SQLITE_SH and '. "${TICO_VERSIONS_ENV' not in SQLITE_SH  # read, never sourced (root)


@pytest.mark.parametrize(
    'pin',
    [
        '',
        'SQLITE_VERSION=3.54.1\nSQLITE_ID=3540100\nSQLITE_YEAR=2026\n',
        'SQLITE_VERSION=3.54\nSQLITE_ID=3540100\nSQLITE_YEAR=2026\nSQLITE_SHA3_256=' + '0' * 64 + '\n',
        'SQLITE_VERSION=$(id)\nSQLITE_ID=3540100\nSQLITE_YEAR=2026\nSQLITE_SHA3_256=' + '0' * 64 + '\n',
    ],
)
def test_sqlite_sh_refuses_a_pin_file_without_a_well_formed_pin(tmp_path, pin):
    """An old commit's or a broken versions.env fails at once, naming the file, instead of yielding a cache key."""
    import subprocess

    versions = tmp_path / 'versions.env'
    versions.write_text(pin)
    out = subprocess.run(
        ['sh', str(ROOT / 'docker/sqlite.sh'), 'key'],
        env={'PATH': '/usr/bin:/bin', 'TICO_VERSIONS_ENV': str(versions)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert out.returncode == 1 and not out.stdout, out
    assert f'{versions} needs SQLITE_VERSION' in out.stderr


@pytest.mark.skipif(not Path('/etc/os-release').exists(), reason='the cache key names a Linux release')
def test_sqlite_sh_keys_a_build_by_os_cpu_script_and_pin():
    import subprocess

    out = subprocess.run(
        ['sh', str(ROOT / 'docker/sqlite.sh'), 'key'],
        env={'PATH': '/usr/bin:/bin', 'TICO_VERSIONS_ENV': str(ROOT / 'docker/versions.env')},
        capture_output=True,
        text=True,
        check=False,
    )
    assert out.returncode == 0, out.stderr
    assert re.fullmatch(r'tico-sqlite-[a-z0-9.]+-[a-z0-9_]+-[0-9a-f]{16}', out.stdout.strip())


def test_only_mains_warmer_saves_the_sqlite_build_for_both_cpus():
    """A restored library is loaded by every test process, so only pr-cache.yml's job on main writes the cache; every
    other job restores only (a pull request or a dispatched run with its own commands could otherwise plant one)."""
    import yaml

    action = yaml.safe_load((ROOT / '.github/actions/sqlite/action.yml').read_text())
    cached = [step for step in action['runs']['steps'] if 'actions/cache' in step.get('uses', '')]
    assert [step['uses'].split('@')[0] for step in cached] == ['actions/cache/restore']
    assert cached[0]['with']['path'] == SQLITE_CACHE
    assert cached[0]['id'] == 'cache' and 'steps.cache.outputs.cache-hit' in str(action)  # a miss starts clean
    savers = []
    for path in sorted((ROOT / '.github/workflows').glob('*.yml')):
        for name, job in (yaml.safe_load(path.read_text())['jobs'] or {}).items():
            for step in job.get('steps') or []:
                uses, args = step.get('uses', ''), step.get('with') or {}
                if 'actions/cache' in uses and args.get('path') == SQLITE_CACHE:
                    if 'actions/cache/restore@' not in uses:
                        savers.append((path.name, name, uses.split('@')[0]))
                        warm = job
    assert savers == [('pr-cache.yml', 'sqlite', 'actions/cache/save')], savers
    assert set(warm['strategy']['matrix']['runner']) == {'ubuntu-24.04', 'ubuntu-24.04-arm'}


def test_packages_built_in_the_venv_stage_get_their_headers_and_runtime_library():
    for venv, python in (('venv', 'python'), ('venv-ft', 'python-ft')):
        for package, headers in BUILT_IN_THE_VENV_STAGE.items():
            assert headers is None or headers in apt_packages(stage(venv)), f'{package} needs {headers} in {venv}'
        assert 'libyaml-0-2' in apt_packages(stage(python)), f"PyYAML's C loader needs libyaml in {python}"
    for built in ('source', 'server-without-binary'):  # the runner's venv and the server's venv-ft
        assert 'yaml.CSafeLoader' in stage(built), f'the {built} build must fail if PyYAML lost its C loader'
    assert 'PYTHON_THREAD_INHERIT_CONTEXT=0' in stage('server'), (
        'free-threaded server must disable implicit thread context inheritance for pooled executors'
    )


def debian_release():
    return python_image().split('@')[0].rsplit('-', 1)[1]


def image_glibc():
    return DEBIAN_GLIBC[debian_release()]


def manylinux(platform):
    """(glibc, arch) a manylinux platform tag needs, or None for any other platform."""
    if match := re.fullmatch(r'manylinux_(\d+)_(\d+)_(\w+)', platform):
        return (int(match[1]), int(match[2])), match[3]
    if match := re.fullmatch(r'manylinux(1|2010|2014)_(\w+)', platform):
        return LEGACY_MANYLINUX[match[1]], match[2]
    return None


def installs_on_the_image(tags, minor, arch, glibc, free_threaded=False):
    """Whether pip in the image (CPython 3.<minor>, Debian with this glibc, <arch>) can install these wheel tags. A
    free-threaded build takes its own ABI (cp315t) or the free-threaded stable ABI (abi3t), never abi3."""
    python, abi, platform = tags
    pythons, abis, platforms = python.split('.'), abi.split('.'), platform.split('.')
    cp = f'cp3{minor}'
    stable = 'abi3t' if free_threaded else 'abi3'
    abi3 = stable in abis and any(p.startswith('cp3') and p[3:].isdigit() and int(p[3:]) <= minor for p in pythons)
    pure = 'none' in abis and any(p in ('py3', f'py3{minor}', cp) for p in pythons)
    native = cp + ('t' if free_threaded else '') in abis and cp in pythons
    linux = [m for m in map(manylinux, platforms) if m]
    return (pure or abi3 or native) and (
        'any' in platforms or any(needs <= glibc and on == arch for needs, on in linux)
    )


FIXTURE = ROOT / 'scripts/tests/fixtures/pypi_wheels.json'
REQUIRES_PYTHON_FIXTURE = ROOT / 'scripts/tests/fixtures/pypi_requires_python.json'
PYPI_ATTEMPTS = 4
PYPI_RETRY_BACKOFF = 0.25
RECORD_WORKERS = 8


def pins(requirements):
    return re.findall(r'^([A-Za-z0-9_.-]+)==(\S+)', (ROOT / requirements).read_text(), re.M)


def pypi_json(name, version):
    """One pinned version's PyPI metadata, retrying a brief network failure (a reset or a refused connection) up to
    PYPI_ATTEMPTS times, the gap doubling from PYPI_RETRY_BACKOFF seconds. The last failure is raised as it came."""
    url = f'https://pypi.org/pypi/{name}/{version}/json'
    failures, due = [], [0.0]

    def answered():
        if time.monotonic() < due[0]:
            return None  # still in the gap after a failure
        try:
            with urllib.request.urlopen(url, timeout=60) as response:
                return json.load(response)
        except (urllib.error.URLError, ConnectionError):
            failures.append(url)
            if len(failures) == PYPI_ATTEMPTS:
                raise
            due[0] = time.monotonic() + PYPI_RETRY_BACKOFF * 2 ** (len(failures) - 1)
            return None

    return wait_for(answered, 'PyPI answered for ' + url, seconds=PYPI_ATTEMPTS * 63, every=0.05)


def wheels_on_pypi(pin):
    """The wheel tags (python-abi-platform) PyPI lists for one pinned version."""
    files = pypi_json(*pin)['urls']
    return sorted({'-'.join(f['filename'][:-4].split('-')[-3:]) for f in files if f['filename'].endswith('.whl')})


# Only production pins are copied into the image's venv; CI can build its own test-only C extensions.
@pytest.mark.parametrize('requirements', ['backend/requirements.txt'])
def test_every_pin_has_a_wheel_for_the_images_python(requirements):
    """The images' Python has no compiler outside the venv stage, so a pin with no wheel fails the build there.

    The wheels come from scripts/tests/fixtures/pypi_wheels.json, recorded from PyPI, not a live call: a published
    version's files do not change, and a live call failed Release validation with a connection reset. A new or bumped
    pin needs its wheels recorded with `python3 scripts/tests/test_image_pins.py --record`.
    """
    major, minor = re.match(r'python:(\d+)\.(\d+)', python_image()).groups()
    tag = f'cp{major}{minor}'
    recorded = json.loads(FIXTURE.read_text())
    assert set(recorded) == {f'{name}=={version}' for name, version in pins(requirements)}, (
        'the recorded wheels do not match the pins: python3 scripts/tests/test_image_pins.py --record'
    )
    missing = sorted(
        f'{key} ({arch})'
        for key, wheels in recorded.items()
        for arch in ARCHES
        if not any(installs_on_the_image(tuple(w.split('-')), int(minor), arch, image_glibc()) for w in wheels)
        and key.partition('==')[0].lower() not in BUILT_IN_THE_VENV_STAGE
    )
    assert not missing, (
        f'no {tag} Linux wheel for glibc {image_glibc()}: {missing}; add it to BUILT_IN_THE_VENV_STAGE with its headers'
    )


def test_every_server_pin_has_a_wheel_for_the_free_threaded_python():
    """The server's venv is built on the free-threaded Python (Dockerfile venv-ft), which installs no abi3 wheel, and
    a bumped pin that lost its free-threaded wheel would otherwise fail only in Release validation's image build."""
    minor = int(python_image().split(':')[1].split('.')[1])  # python:3.15.2-slim-...
    missing = sorted(
        f'{key} ({arch})'
        for key, wheels in json.loads(FIXTURE.read_text()).items()
        for arch in ARCHES
        if key.partition('==')[0].lower() not in {*BUILT_IN_THE_VENV_STAGE, *LEFT_OUT_OF_THE_SERVER_VENV}
        and not any(installs_on_the_image(tuple(w.split('-')), minor, arch, image_glibc(), True) for w in wheels)
    )
    assert not missing, f'no free-threaded cp3{minor}t or abi3t Linux wheel: {missing}'


def requires_python_on_pypi(pin):
    """The Requires-Python PyPI lists for one pinned version ('' when it names none)."""
    return pypi_json(*pin)['info'].get('requires_python') or ''


@pytest.mark.parametrize('requirements', ['backend/requirements.txt', 'backend/requirements-dev.txt'])
def test_every_pin_still_installs_on_the_oldest_supported_python(requirements):
    """Locks resolve for the images' Python, but runner Macs may still have 3.12 (scripts/setup-runner.sh).

    The Requires-Python values come from scripts/tests/fixtures/pypi_requires_python.json, recorded from PyPI, not a
    live call: a live call failed Release validation with a connection reset, and a published version's metadata does
    not change. A new or bumped pin needs `python3 scripts/tests/test_image_pins.py --record`.
    """
    from packaging.specifiers import SpecifierSet

    oldest = re.search(r'Python (\d+\.\d+) or newer', (ROOT / 'scripts/setup-runner.sh').read_text()).group(1)
    recorded = json.loads(REQUIRES_PYTHON_FIXTURE.read_text())
    keys = [f'{name}=={version}' for name, version in pins(requirements)]
    missing = [key for key in keys if key not in recorded]
    assert not missing, f'no recorded Requires-Python for {missing}: python3 scripts/tests/test_image_pins.py --record'
    refused = sorted(f'{key} ({recorded[key]})' for key in keys if oldest not in SpecifierSet(recorded[key]))
    assert not refused, f'these pins refuse Python {oldest}: {refused}'


if __name__ == '__main__':
    if sys.argv[1:] != ['--record']:
        sys.exit(
            'usage: python3 scripts/tests/test_image_pins.py --record   '
            '(asks PyPI for the wheels and Requires-Python of every pin)'
        )
    found = pins('backend/requirements.txt')
    with ThreadPoolExecutor(RECORD_WORKERS) as pool:
        recorded = dict(zip((f'{name}=={version}' for name, version in found), pool.map(wheels_on_pypi, found)))
    FIXTURE.parent.mkdir(parents=True, exist_ok=True)
    FIXTURE.write_text(json.dumps(dict(sorted(recorded.items())), indent=1) + '\n')
    print(f'recorded {len(recorded)} pins to {FIXTURE.relative_to(ROOT)}')
    found = sorted({pin for name in ('backend/requirements.txt', 'backend/requirements-dev.txt') for pin in pins(name)})
    with ThreadPoolExecutor(RECORD_WORKERS) as pool:
        versions = dict(
            zip((f'{name}=={version}' for name, version in found), pool.map(requires_python_on_pypi, found))
        )
    REQUIRES_PYTHON_FIXTURE.write_text(json.dumps(dict(sorted(versions.items())), indent=1) + '\n')
    print(f'recorded {len(versions)} Requires-Python values to {REQUIRES_PYTHON_FIXTURE.relative_to(ROOT)}')
