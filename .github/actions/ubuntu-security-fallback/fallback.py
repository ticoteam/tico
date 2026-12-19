"""Ubuntu's noble-security packages from two endpoints: security.ubuntu.com first, archive.ubuntu.com when it fails.

v0.6.487's web-journeys-1 failed both setup attempts on a 404 for one deb (libcups2t64 2.4.7-1.2ubuntu7.16) from
security.ubuntu.com, while another runner fetched the same file from the same address a minute later. APT's mirror
method asks the next mirror of a mirror list, in priority order, for a file the first one does not serve, inside the
same `apt-get` run; archive.ubuntu.com carries every noble-security file. `configure` (as root, from the reviewed
workflow, never from the candidate) moves the noble-security suite of the runner's Ubuntu source onto such a list and
refreshes it strictly, so the candidate's own `apt-get update` and `install` that follow use it unchanged.

Kept as they were: Signed-By with Ubuntu's archive keyring (a bad InRelease signature fails), the indexes' expiry and
each deb's hash (whichever endpoint serves it), the suite, the components and the architecture. When both endpoints
answer 404, apt fails as before. `serve` is the canary's injected fault: a loopback primary that passes the signed
indexes through from security.ubuntu.com and answers 404 for every package.
"""

import argparse
import json
import shutil
import tempfile
import re
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SUITE = 'noble-security'
PRIMARY = re.compile(r'https?://security\.ubuntu\.com/ubuntu/?')
FALLBACK = 'https://archive.ubuntu.com/ubuntu/'
KEYRING = '/usr/share/keyrings/ubuntu-archive-keyring.gpg'
SOURCE = 'tico-noble-security.sources'
MIRRORS = 'tico-noble-security.mirrors'
# Options that would loosen what APT checks, with the only value kept: a stanza that sets one otherwise is refused.
WEAKENING = {
    'trusted': 'no',
    'allow-insecure': 'no',
    'allow-weak': 'no',
    'allow-downgrade-to-insecure': 'no',
    'check-valid-until': 'yes',
    'check-date': 'yes',
}
# Each attempt of each file; the step itself is bounded by the workflow's timeout-minutes.
APT_OPTIONS = ['-o', 'Acquire::Retries=1', '-o', 'Acquire::http::Timeout=30', '-o', 'Acquire::https::Timeout=30']


class Unrecognized(Exception):
    """The runner's sources are not the layout this was written for; they are left as they are."""


def stanzas(text):
    """deb822 paragraphs as lists of (field, value) pairs, comments dropped, continuation lines joined."""
    out, current = [], []
    for line in text.splitlines():
        if line.startswith('#'):
            continue
        if not line.strip():
            if current:
                out.append(current)
            current = []
        elif line[0] in ' \t':
            if not current:
                raise Unrecognized('a continuation line outside a field')
            field, value = current[-1]
            current[-1] = (field, f'{value}\n{line}')
        else:
            field, sep, value = line.partition(':')
            if not sep:
                raise Unrecognized(f'not a deb822 field: {line!r}')
            current.append((field.strip(), value.strip()))
    if current:
        out.append(current)
    return out


def render(paragraphs):
    return '\n'.join(''.join(f'{field}: {value}\n' for field, value in fields) for fields in paragraphs)


def split(text):
    """The sources with noble-security taken out, and the one stanza it came from (its fields)."""
    paragraphs = stanzas(text)
    kept, found = [], []
    for fields in paragraphs:
        values = {field.lower(): value for field, value in fields}
        suites = values.get('suites', '').split()
        if SUITE not in suites or values.get('enabled', 'yes').lower() == 'no':
            kept.append(fields)
            continue
        found.append((fields, values))
        rest = [suite for suite in suites if suite != SUITE]
        if rest:
            kept.append([(field, ' '.join(rest) if field.lower() == 'suites' else value) for field, value in fields])
    if len(found) != 1:
        raise Unrecognized(f'{len(found)} enabled stanzas carry {SUITE}; expected one')
    ((fields, values),) = found
    if values.get('types', '').split() != ['deb']:
        raise Unrecognized(f"{SUITE}'s stanza has Types {values.get('types')!r}, not deb")
    uris = values.get('uris', '').split()
    if len(uris) != 1 or not PRIMARY.fullmatch(uris[0]):
        raise Unrecognized(f"{SUITE}'s stanza is served from {uris}, not security.ubuntu.com")
    if values.get('signed-by') != KEYRING:
        raise Unrecognized(f"{SUITE}'s stanza is signed by {values.get('signed-by')!r}, not {KEYRING}")
    if not values.get('components', '').split():
        raise Unrecognized(f"{SUITE}'s stanza names no components")
    weakened = sorted(
        field for field in values if field in WEAKENING and values[field].strip().lower() != WEAKENING[field]
    )
    if weakened:
        raise Unrecognized(f"{SUITE}'s stanza relaxes APT's checks ({', '.join(weakened)})")
    return render(kept), fields


def values_of(fields):
    return {field.lower(): value for field, value in fields}


def scoped(fields, mirrors):
    """The noble-security stanza on the mirror list: every field of the runner's own stanza, in its order (components,
    architectures, keyring, expiry and any other policy), with only its URI and its suite list changed."""
    out = []
    for field, value in fields:
        if field.lower() == 'uris':
            value = f'mirror+file:{mirrors}'
        elif field.lower() == 'suites':
            value = SUITE
        out.append((field, value))
    return render([out])


def mirror_list(primary):
    primary = primary.rstrip('/') + '/'
    return f'{primary}\tpriority:1\n{FALLBACK}\tpriority:2\n'


def configure(etc, primary_override=None, refresh=True):
    """Rewrite etc/apt for the fallback and refresh noble-security strictly; returns the endpoints, primary first."""
    apt = Path(etc) / 'apt'
    legacy = apt / 'sources.list'
    if legacy.exists() and re.search(rf'^\s*deb\s.*\s{SUITE}\s', legacy.read_text(), re.M):
        raise Unrecognized(f'{legacy} carries {SUITE} in the one-line format')
    path = apt / 'sources.list.d' / 'ubuntu.sources'
    if not path.exists():
        raise Unrecognized(f'{path} is missing')
    text, fields = split(path.read_text())
    primary = primary_override or values_of(fields)['uris'].split()[0]
    mirrors = apt / MIRRORS
    source = apt / 'sources.list.d' / SOURCE
    # Root-owned and readable by apt's sandbox user; written before ubuntu.sources loses the suite, so a failure
    # in between leaves the suite in both (apt warns of a duplicate) rather than in neither.
    for target, content in ((mirrors, mirror_list(primary)), (source, scoped(fields, mirrors))):
        target.write_text(content)
        target.chmod(0o644)
    path.write_text(text)
    endpoints = [primary.rstrip('/') + '/', FALLBACK]
    print(f'{SUITE}: packages from {endpoints[0]}, then {endpoints[1]} for any file it does not serve ({source})')
    if refresh:
        # The same scoped source, strictly: any index error (a 404, a bad or missing signature, an expired Release)
        # fails setup here, by name, before the candidate's install starts.
        done = subprocess.run(
            [
                'apt-get',
                *APT_OPTIONS,
                '-o',
                'APT::Update::Error-Mode=any',
                '-o',
                f'Dir::Etc::sourcelist={source}',
                '-o',
                'Dir::Etc::sourceparts=-',
                '-o',
                'APT::Get::List-Cleanup=0',
                'update',
            ],
            check=False,
        )
        if done.returncode:
            print(
                f'::error::apt could not refresh {SUITE} from {" or ".join(endpoints)} (apt-get update exit '
                f'{done.returncode}); the lines above name the file and the endpoint that failed'
            )
            raise SystemExit(1)
    return endpoints


def security_candidates(policy):
    """(package, version) for each package in `apt-cache policy` output whose candidate comes from noble-security."""
    found = []
    for block in re.split(r'^(?=\S+:$)', policy, flags=re.M):
        name = re.match(r'(\S+):$', block, re.M)
        candidate = re.search(r'^  Candidate: (\S+)$', block, re.M)
        if not name or not candidate or candidate[1] == '(none)':
            continue
        table = block.split('Version table:', 1)[-1]
        # Each version line ("     V 500" or " *** V 500") is followed by the sources that carry it.
        for version, sources in re.findall(r'^ (?:\*\*\*|   ) (\S+) -?\d+\n((?:        .*\n?)*)', table, re.M):
            if version == candidate[1] and re.search(rf'\s{SUITE}/', sources):
                found.append((name[1], version))
    return found


def prove_canary(manifest, source, primary_log, options=()):
    """The canary's own proof, before the candidate's install: one browser package from noble-security answers 404 on
    the injected primary and is downloaded, hash-checked, from archive.ubuntu.com in the same apt-get run."""
    names = json.loads(Path(manifest).read_text())['packages']
    if not names or not all(re.fullmatch(r'[a-z0-9][a-z0-9.+-]*', name) for name in names):
        raise SystemExit(f'::error::Canary: {manifest} lists no usable package names')
    scope = ['-o', f'Dir::Etc::sourcelist={source}', '-o', 'Dir::Etc::sourceparts=-']
    policy = subprocess.run(
        ['apt-cache', *options, *scope, 'policy', *names], capture_output=True, text=True, check=False
    )
    candidates = security_candidates(policy.stdout)
    if not candidates:
        raise SystemExit(f'::error::Canary: no package of {manifest} has its candidate in {SUITE}; nothing to prove')
    package, version = candidates[0]
    folder = tempfile.mkdtemp(prefix='tico-canary-')
    try:
        done = subprocess.run(
            [
                'apt-get',
                *APT_OPTIONS,
                '-o',
                'APT::Sandbox::User=root',
                *options,
                *scope,
                'download',
                f'{package}={version}',
            ],
            cwd=folder,
            capture_output=True,
            text=True,
            check=False,
        )
        print(done.stdout + done.stderr)
        lines = done.stdout.splitlines()
        missed = [l for l in lines if l.startswith('Ign:') and '127.0.0.1' in l and f' {package} ' in l]
        fetched = [l for l in lines if l.startswith('Get:') and FALLBACK.rstrip('/') in l and f' {package} ' in l]
        debs = list(Path(folder).glob(f'{package}_*.deb'))
        log = Path(primary_log).read_text() if Path(primary_log).exists() else ''
        refused = [l for l in log.splitlines() if '/pool/' in l and f'/{package}_' in l and ' 404 ' in l]
        if done.returncode or not (missed and fetched and debs and refused):
            raise SystemExit(
                f'::error::Canary: {package} {version} was not refused by the primary and then fetched from '
                f'{FALLBACK} (apt-get exit {done.returncode}, primary 404 logged: {bool(refused)}, '
                f'archive fetch: {bool(fetched)}, deb: {bool(debs)})'
            )
        print(f'::notice::Canary: {package} {version}: primary 404 ({refused[0].strip()}), then {fetched[0].strip()}')
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    return package, version


class _Primary(BaseHTTPRequestHandler):
    upstream = 'https://security.ubuntu.com/ubuntu'

    def do_GET(self):
        path = self.path.split('/ubuntu', 1)[-1]
        if not path.startswith('/dists/'):
            self.send_error(404, 'injected: the canary primary serves no package')
            return
        try:
            with urllib.request.urlopen(self.upstream + path, timeout=30) as answer:
                body = answer.read()
        except (urllib.error.URLError, OSError) as error:  # passed on as the upstream's failure
            self.send_error(getattr(error, 'code', 502))
            return
        self.send_response(200)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        sys.stderr.write(f'canary primary: {format % args}\n')


def serve(port, upstream=None):
    """The injected fault on 127.0.0.1:port; returns the server (serving on a daemon thread)."""
    handler = type('Primary', (_Primary,), {'upstream': upstream or _Primary.upstream})
    server = ThreadingHTTPServer(('127.0.0.1', port), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest='command', required=True)
    conf = sub.add_parser('configure')
    conf.add_argument('--etc', default='/etc')
    conf.add_argument('--primary', help='the canary: a loopback primary in place of security.ubuntu.com')
    conf.add_argument('--manifest', help="the canary: the candidate's browser package manifest")
    conf.add_argument('--primary-log', help="the canary: the injected primary's request log")
    fault = sub.add_parser('serve')
    fault.add_argument('--port', type=int, required=True)
    args = parser.parse_args(argv)
    if args.command == 'serve':
        serve(args.port)
        threading.Event().wait()
    release = Path(args.etc, 'os-release').read_text() if Path(args.etc, 'os-release').exists() else ''
    architecture = subprocess.run(
        ['dpkg', '--print-architecture'], capture_output=True, text=True, check=False
    ).stdout.strip()
    if 'VERSION_CODENAME=noble' not in release.split() or architecture != 'amd64':
        level = 'error' if args.primary else 'warning'  # the canary never passes without the fallback
        print(f'::{level}::Ubuntu security fallback not set up: this runner is not Ubuntu 24.04 x64 ({architecture})')
        return 1 if args.primary else 0
    if args.primary and not re.fullmatch(r'http://127\.0\.0\.1:\d+/ubuntu/?', args.primary):
        parser.error('--primary is only the canary loopback')
    if args.primary and not (args.manifest and args.primary_log):
        parser.error('the canary needs --manifest and --primary-log for its proof')
    try:
        configure(args.etc, args.primary)
        if args.primary:
            prove_canary(args.manifest, Path(args.etc) / 'apt' / 'sources.list.d' / SOURCE, args.primary_log)
    except Unrecognized as error:
        if args.primary:  # the canary must test the fallback, never pass without it
            print(f'::error::The canary could not set up the Ubuntu security fallback: {error}')
            return 1
        # The runner image changed: its packages come from where they did before, and the log says so.
        print(f"::warning::Ubuntu security fallback not set up, the runner's sources are unchanged: {error}")
    return 0


if __name__ == '__main__':
    sys.exit(main())
