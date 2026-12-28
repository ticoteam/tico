"""scripts/install.sh in real distro containers (Ubuntu 24.04, Debian 12) with docker and friends stubbed.

The scenarios are in install_scenarios.sh. The images are Docker's official buildpack-deps ones for those releases,
which already carry the curl and python3 the installer needs, so the container runs with no network at all: an apt
mirror that stalls cannot hang the test, and a scenario that reaches for the network fails at once. The tests skip
when Docker is not available."""

import hashlib
import os
import pty
import shutil
import subprocess
import sys
import tarfile
import tempfile
import uuid
from pathlib import Path

import pytest
from setup.tests.helpers.install_runner import box, install  # noqa: F401  (box is a fixture)
from setup.tests.helpers.install_sh import SCRIPTS, build

sys_path = str(SCRIPTS)


FAKE_WIZARD = '''import os, pathlib, sys
if "--help" in sys.argv:
    sys.exit(0)
d = pathlib.Path(os.environ["TICO_INSTALL_DIR"])
with (d / "wizard-args.txt").open("a") as f:
    f.write(" ".join(sys.argv[1:]) + "\\n")
if os.environ.get("FAKE_WIZARD_FAIL"):
    sys.exit(1)
tag = sys.argv[sys.argv.index("--tico-version") + 1]
fd = os.open(d / ".env", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
os.write(fd, ("TICO_DOMAIN=tico.example.com\\nTICO_OIDC_CLIENT_SECRET=" + os.environ.get("TICO_OIDC_CLIENT_SECRET", "") + "\\nTICO_TAG=" + tag + "\\n").encode())
'''


def release(base: Path, source: Path, version: str, tamper: bool = False) -> None:
    (source / "compose.yaml").write_text(f"# marker {version}\nname: tico\n")
    out = base / "download" / version
    assert build.main(["--version", version, "--output", str(out), "--source", str(source)]) == 0
    if tamper:  # a bundle that no longer matches its SHA256SUMS
        bundle = out / f"tico-bundle-{version}.tar.gz"
        bundle.write_bytes(bundle.read_bytes() + b"x")


@pytest.fixture(scope="module")
def rel(tmp_path_factory):
    base = tmp_path_factory.mktemp("rel")
    src = tmp_path_factory.mktemp("src")
    (src / "scripts").mkdir()
    shutil.copy(SCRIPTS / "install.sh", src / "scripts" / "install.sh")
    shutil.copy(SCRIPTS / "tico-setup", src / "scripts" / "tico-setup")
    (src / "infra" / "windows").mkdir(parents=True)
    shutil.copy(SCRIPTS.parent / "infra" / "windows" / "install-wsl.ps1", src / "infra" / "windows" / "install-wsl.ps1")
    (src / "docker").mkdir()
    (src / "docker" / "runner.compose.yaml").write_text("name: tico-runner\n")
    (src / "setup").mkdir()
    (src / "setup" / "__init__.py").write_text("")
    (src / "setup" / "__main__.py").write_text(FAKE_WIZARD)
    (src / "setup" / "support.py").write_text("")
    (src / "backend").mkdir()
    (src / "backend" / "redaction.py").write_text("")
    for v in ("v0.6.452", "v0.6.453", "v0.6.459"):
        release(base, src, v, tamper=v == "v0.6.459")
    (base / "unpinned").mkdir()
    shutil.copy(SCRIPTS / "install.sh", base / "unpinned" / "install.sh")
    (base / "latest.json").write_text('{"url": "x", "tag_name": "v0.6.453", "name": "v0.6.453"}\n')
    return base


def docker_is_ready() -> bool:
    if not shutil.which("docker"):
        return False
    try:
        return subprocess.run(["docker", "info"], capture_output=True, timeout=8).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


@pytest.fixture
def docker_ready():
    if not docker_is_ready():
        pytest.skip("Docker is unavailable or `docker info` failed/timed out after 8 seconds")


@pytest.mark.slow
@pytest.mark.parametrize("image", ["buildpack-deps:noble-scm", "buildpack-deps:bookworm-scm"])
def test_installer_scenarios(image, rel, docker_ready):
    name = "tico-install-test-" + uuid.uuid4().hex[:8]
    # Docker Desktop may not share an external checkout or pytest's configured temp volume.
    with tempfile.TemporaryDirectory(
        prefix="tico-install-test-", dir="/private/tmp" if sys.platform == "darwin" else None
    ) as stage:
        staged = Path(stage)
        shutil.copytree(rel, staged / "rel")
        shutil.copy(Path(__file__).parent / "install_scenarios.sh", staged / "scen.sh")
        try:
            r = subprocess.run(
                [
                    "docker",
                    "run",
                    "--name",
                    name,
                    "--rm",
                    "--network",
                    "none",
                    "--mount",
                    f"type=bind,src={staged / 'rel'},dst=/rel,readonly",
                    "--mount",
                    f"type=bind,src={staged / 'scen.sh'},dst=/scen.sh,readonly",
                    image,
                    "sh",
                    "/scen.sh",
                ],
                capture_output=True,
                text=True,
                timeout=900,
            )
        finally:
            subprocess.run(["docker", "rm", "-f", name], capture_output=True)
    if r.returncode != 0 and any(
        message in r.stderr
        for message in ("Mounts denied", "is not shared from the host", "error while creating mount source path")
    ):
        pytest.skip(
            "Docker cannot bind-mount the staged installer fixtures; share the system temp directory in Docker Desktop"
        )
    lines = r.stdout.splitlines()
    failed = [l for l in lines if l.startswith("not ok")]
    assert not failed, "\n".join(failed) + "\n" + r.stderr[-2000:]
    assert lines and lines[-1] == "done", r.stdout[-2000:] + r.stderr[-2000:]
    passed = {l[3:] for l in lines if l.startswith("ok ")}
    for must in (
        "preflight-memory",
        "preflight-disk",
        "preflight-port-80",
        "fresh-secret-not-echoed",
        "rerun-env-untouched",
        "rerun-skips-wizard",
        "upgrade-keeps-settings",
        "checksum-mismatch-refused",
        "checksum-installs-nothing",
        "floor-installs-nothing",
        "floor-prerelease-above-passes",
        "unpinned-uses-latest-release",
        "version-flag-overrides-baked",
        "older-installer-holds",
        "mac-team-install-refused",
        "mac-local-exit",
        "mac-runner-exit",
        "mac-docker-not-running",
        "wizard-fail-exit",
        "wizard-fail-no-offer-without-tty",
    ):
        assert must in passed, f"scenario {must} did not run"


def test_wizard_keeps_private_inbox_settings_and_privacy_opt_outs_across_sudo_by_name_only(tmp_path):
    # Run the real privilege boundary with a sudo stand-in that drops settings not explicitly preserved.
    stubs = tmp_path / "bin"
    stubs.mkdir()
    scripts = {
        "id": '#!/bin/sh\necho 1000\n',
        "sudo": '''#!/bin/sh
printf '%s\\n' "$*" > "$CAPTURE/argv"
keep=$2
for name in TICO_INBOUND_KEY TICO_INBOUND_URL TICO_TELEMETRY DO_NOT_TRACK TICO_UPDATE_CHECK; do
  case ",$keep," in *",$name,"*) ;; *) unset "$name" ;; esac
done
shift 2
exec "$@"
''',
        "python3": '''#!/bin/sh
umask 077
printf '%s\\n' "${TICO_INBOUND_KEY:-}" > "$CAPTURE/key"
printf '%s\\n' "${TICO_INBOUND_URL:-}" > "$CAPTURE/url"
echo "${TICO_TELEMETRY-unset} ${DO_NOT_TRACK-unset} ${TICO_UPDATE_CHECK-unset}" > "$CAPTURE/privacy"
''',
    }
    for name, text in scripts.items():
        (stubs / name).write_text(text)
        (stubs / name).chmod(0o755)
    source = (SCRIPTS / "install.sh").read_text()
    function = "run_wizard() {" + source.split("run_wizard() {", 1)[1].split("\n}\n", 1)[0] + "\n}\n"
    script = (
        'set -eu\nstep() { :; }; ensure_python() { :; }; warn() { :; }; as_root() { "$@"; }\n'
        'TUNNEL= OFFLINE= YES=1 VERSION=v1.2.3 DIR="$CAPTURE"\n' + function + "run_wizard --non-interactive\n"
    )
    key, url = "tin_private-0123456789abcdefghijklmnopqrstuv", "https://inbox.private.example"
    result = subprocess.run(
        ["sh", "-c", script],
        env={
            "PATH": f"{stubs}:/usr/bin:/bin",
            "CAPTURE": str(tmp_path),
            "TICO_INBOUND_KEY": key,
            "TICO_INBOUND_URL": url,
            "TICO_TELEMETRY": "off",
            "DO_NOT_TRACK": "1",
            "TICO_UPDATE_CHECK": "off",
        },
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert (tmp_path / "key").read_text().strip() == key and (tmp_path / "url").read_text().strip() == url
    assert (tmp_path / "privacy").read_text().split() == ["off", "1", "off"]
    shown = result.stdout + result.stderr + (tmp_path / "argv").read_text()
    assert key not in shown and url not in shown


def test_bundle_from_the_real_repo_has_what_a_server_needs_and_is_reproducible(tmp_path):
    assert build.main(["--version", "v1.2.3", "--output", str(tmp_path / "a")]) == 0
    assert build.main(["--version", "v1.2.3", "--output", str(tmp_path / "b")]) == 0
    a, b = tmp_path / "a", tmp_path / "b"
    assert (a / "tico-bundle-v1.2.3.tar.gz").read_bytes() == (b / "tico-bundle-v1.2.3.tar.gz").read_bytes()
    with tarfile.open(a / "tico-bundle-v1.2.3.tar.gz") as t:
        names = set(t.getnames())
        assert t.extractfile("VERSION").read() == b"1.2.3\n"
        assert b"TICO_TAG=v1.2.3\n" in t.extractfile(".env.example").read()
    assert {
        "compose.yaml",
        ".env.example",
        "setup/__main__.py",
        "setup/cli.py",
        "scripts/tico-setup",
        "docker/runner.compose.yaml",
        "setup/support.py",
        "backend/redaction.py",
    } <= names
    assert not [n for n in names if "/tests/" in n or n.endswith((".pyc", ".env")) or n.startswith("/") or ".." in n]
    sums = dict(reversed(l.split("  ")) for l in (a / "SHA256SUMS").read_text().splitlines())
    for f, digest in sums.items():
        assert hashlib.sha256((a / f.strip()).read_bytes()).hexdigest() == digest
    script = (a / "install.sh").read_text()
    assert "TICO_VERSION_BAKED='v1.2.3'" in script and "@TICO_VERSION@" not in script
    assert "$Baked = 'v1.2.3'" in (a / "install-wsl.ps1").read_text() and "install-wsl.ps1" in sums


def test_a_company_file_is_refused_before_the_installer_does_anything(tmp_path):
    # An older guide's --company-file stops with a reason rather than installing without the team it named.
    for flag in (["--company-file", "x.yaml"], ["--company-file=x.yaml"]):
        r = subprocess.run(
            ["sh", str(SCRIPTS / "install.sh"), *flag],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)},
        )
        assert r.returncode == 2 and "no longer supported" in r.stderr, r.stderr
    assert not list(tmp_path.iterdir())


def test_build_refuses_a_non_release_version_and_a_script_without_the_placeholder(tmp_path):
    assert build.main(["--version", "latest", "--output", str(tmp_path)]) == 2
    with pytest.raises(SystemExit):
        build.bake("nothing to replace", "v1.2.3")


def shellcheck_skip_reason(environ=os.environ, which=shutil.which):
    """The Release workflow runs the same shellcheck after the tag is pushed; v0.2.30 failed there. On CI (GitHub sets
    CI=true; its Ubuntu VMs ship shellcheck) a missing shellcheck is a failure, not a skip, so the release gate cannot
    pass without this check. None means the test runs."""
    return None if which("shellcheck") or environ.get("CI") else "shellcheck not installed"


@pytest.mark.skipif(shellcheck_skip_reason() is not None, reason="shellcheck not installed")
def test_install_sh_is_shellcheck_clean_posix_sh():
    if not shutil.which("shellcheck"):
        pytest.fail("shellcheck is required on CI (CI is set) and is not installed")
    r = subprocess.run(["shellcheck", "-s", "sh", str(SCRIPTS / "install.sh")], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout


def on_a_terminal(script: str, env: dict) -> str:
    """`sh -c script` with a controlling terminal (so /dev/tty opens) and the terminal as stdin; what it printed."""
    pid, fd = pty.fork()
    if pid == 0:
        os.execve("/bin/sh", ["sh", "-c", script], env)
    out = b""
    try:
        while True:
            try:
                chunk = os.read(fd, 4096)
            except OSError:
                break
            if not chunk:
                break
            out += chunk
    finally:
        os.close(fd)
    os.waitpid(pid, 0)
    return out.decode(errors="replace")


@pytest.mark.filterwarnings("ignore:This process .* is multi-threaded, use of forkpty:DeprecationWarning")
def test_the_support_offer_waits_for_no_one_with_yes_or_a_script_on_stdin(tmp_path):
    # The offer reads its answer from /dev/tty, which opens on a terminal even when nobody is there to type: with --yes
    # or stdin not a terminal it must not start, or the failed install waits for good.
    for path in ("setup/support.py", "backend/redaction.py"):
        (tmp_path / path).parent.mkdir(exist_ok=True)
        (tmp_path / path).write_text("")
    stubs = tmp_path / "bin"
    stubs.mkdir()
    (stubs / "python3").write_text('#!/bin/sh\n[ "$1" = -c ] && exit 0\necho "$*" >> "$CAPTURE"\n')
    (stubs / "python3").chmod(0o755)
    source = (SCRIPTS / "install.sh").read_text()
    function = "offer_support() {" + source.split("offer_support() {", 1)[1].split("\n}\n", 1)[0] + "\n}\n"
    env = {"PATH": f"{stubs}:/usr/bin:/bin", "DIR": str(tmp_path), "CAPTURE": str(tmp_path / "asked")}
    cases = (("YES=", ""), ("YES=1", ""), ("YES=", "</dev/null"))
    for preset, stdin in cases:
        on_a_terminal(f"set -eu\n{preset} BUNDLED=1 SUPPORT_ASKED=\n{function}offer_support 6 boom {stdin}\n", env)
    # Only the run with a person at the terminal (no --yes, stdin the terminal) asked.
    assert (tmp_path / "asked").read_text().splitlines() == ["-m setup support --step 6 --error boom"]


PULL_DOCKER = """#!/bin/sh
echo "docker $*" >> "$STUB_LOG"
case "$*" in
  "compose version --short") echo 2.29.7 ;;
  "version --format"*) echo 27.0.0 ;;
  *" pull --quiet") [ -z "${STUB_PULL:-}" ] || { echo "$STUB_PULL" >&2; exit 1; } ;;
  *" up -d") [ -z "${STUB_UP_FAIL:-}" ] || exit 1 ;;
  "compose exec -T server cat /data/local-owner.token") exit 1 ;;
esac
exit 0
"""
HEALTHY_CURL = '#!/bin/sh\ncase "$*" in *healthz*) echo ok ;; *) exec /usr/bin/curl "$@" ;; esac\n'


@pytest.fixture
def stack(box):  # noqa: F811
    for name, text in (("docker", PULL_DOCKER), ("curl", HEALTHY_CURL)):
        (box["stubs"] / name).write_text(text)
        (box["stubs"] / name).chmod(0o755)
    return box


LOCAL = ("--local", "--owner-email", "ana@acme.example", "--yes")


def as_user(box, system: str, uid: str) -> None:
    """The install runs on `system` as user `uid`, with a sudo that runs the command as it is, past its own options."""
    stubs = box["stubs"]
    (stubs / "id").write_text(f'#!/bin/sh\nif [ "$1" = -u ]; then echo {uid}; else exec /usr/bin/id "$@"; fi\n')
    (stubs / "uname").write_text(
        f'#!/bin/sh\ncase "$1" in -s) echo {system};; -m) echo x86_64;; *) exec /usr/bin/uname "$@";; esac\n'
    )
    (stubs / "sudo").write_text('#!/bin/sh\nwhile case "$1" in -*) true;; *) false;; esac; do shift; done\nexec "$@"\n')
    (stubs / "sudo").chmod(0o755)


def test_a_refused_pull_says_to_log_out_of_ghcr_and_only_a_failed_start_points_at_the_logs(stack):
    r = install(stack, *LOCAL, STUB_PULL="Error response from daemon: Head ghcr.io/ticoteam/tico: denied: denied")
    assert r.returncode == 6, r.stdout + r.stderr
    assert "Could not download the Tico images." in r.stderr and "denied: denied" in r.stderr
    assert "docker logout ghcr.io" in r.stderr and "logs" not in r.stderr
    assert " up -d" not in stack["log"].read_text()
    for other in (
        "dial tcp: lookup ghcr.io: no such host",
        "permission denied while trying to connect to the Docker daemon socket at unix:///var/run/docker.sock",
    ):
        r = install(stack, *LOCAL, STUB_PULL=other)
        assert r.returncode == 6 and "Could not download the Tico images." in r.stderr
        assert "docker logout" not in r.stderr and "logs" not in r.stderr
    r = install(stack, *LOCAL, STUB_UP_FAIL="1")
    assert r.returncode == 6 and f'cd "{stack["dir"]}" && docker compose logs' in r.stderr, r.stderr
    assert "Could not download" not in r.stderr
    # Without root on Linux the pull ran with root's Docker credentials, so the logout is root's too.
    as_user(stack, "Linux", "1000")
    r = install(stack, *LOCAL, STUB_PULL="Error response from daemon: unauthorized: authentication required")
    assert r.returncode == 6 and "Run 'sudo docker logout ghcr.io'" in r.stderr, r.stderr


def test_a_local_install_offers_doctor_only_once_it_can_start(stack):
    """Docker alone is enough to install, so a computer can hold no Python the setup commands run on."""
    as_user(stack, "Linux", "0")
    stubs, ready = stack["stubs"], stack["tmp"] / "python-installed"
    for name in ("python3", *(f"python3.{n}" for n in range(10, 20))):
        (stubs / name).write_text(f'#!/bin/sh\n[ -e "{ready}" ] || exit 1\n')
        (stubs / name).chmod(0o755)
    for name in ("apt-get", "dnf", "yum"):
        (stubs / name).write_text("#!/bin/sh\nexit 1\n")
        (stubs / name).chmod(0o755)
    r = install(stack, *LOCAL)
    assert r.returncode == 0, r.stdout + r.stderr  # Tico runs without it
    assert "install Python 3.10 or newer, then: cd" in r.stdout and "Check it any time" not in r.stdout
    shutil.rmtree(stack["dir"])
    (stubs / "apt-get").write_text(f'#!/bin/sh\ncase "$*" in *install*python3*) touch "{ready}";; esac\n')
    r = install(stack, *LOCAL)
    assert r.returncode == 0 and "Check it any time: cd" in r.stdout, r.stdout + r.stderr


def test_a_dir_with_a_space_installs_locally_is_quoted_and_refused_for_the_wizard_and_shell_text(stack):
    folder = stack["tmp"] / "Application Support" / "tico"
    r = install(stack, *LOCAL, "--dir", str(folder))
    assert r.returncode == 0, r.stdout + r.stderr
    assert f'Recover the sign-in token: cd "{folder}" && docker compose exec server cat' in r.stdout
    assert f'cd "{folder}" && ./scripts/tico-setup doctor' in r.stdout
    # An older TICO_TAG is moved to this release by pin_tag, every other line kept.
    env = folder / ".env"
    env.write_text(env.read_text().replace("TICO_TAG=v0.6.452", "TICO_TAG=v0.6.451"))
    before = env.read_text()
    r = install(stack, "--local", "--dir", str(folder), "--yes")
    assert r.returncode == 0, r.stdout + r.stderr
    assert env.read_text() == before.replace("TICO_TAG=v0.6.451\n", "") + "TICO_TAG=v0.6.452\n"
    for bad in (
        "/tmp/it's",
        '/tmp/a"b',
        "/tmp/$HOME",
        "/tmp/`id`",
        "/tmp/a\\b",
        "/tmp/a\nb",
        "/tmp/a\tb",
        "/ ",
        "tmp/x",
    ):
        r = install(stack, *LOCAL, "--dir", bad)
        assert r.returncode == 2 and "--dir must be an absolute path" in r.stderr, (bad, r.stderr)
    # The wizard puts the directory in shell commands unquoted, so a team install takes no space at all.
    r = install(stack, "--dir", "/opt/My Tico", "--yes")
    assert r.returncode == 2 and "spaces only with --local" in r.stderr, r.stderr
    for edge in ("/tmp/tico ", "/tmp/ tico", "/tmp/My /tico"):
        r = install(stack, *LOCAL, "--dir", edge)
        assert r.returncode == 2 and "starts or ends with a space" in r.stderr, (edge, r.stderr)


@pytest.mark.parametrize(
    "system, uid, sudo", [("Linux", "1000", True), ("Linux", "0", False), ("Darwin", "1000", False)]
)
def test_the_printed_compose_commands_use_sudo_where_env_is_roots(stack, system, uid, sudo):
    as_user(stack, system, uid)
    r = install(stack, *LOCAL)
    assert r.returncode == 0, r.stdout + r.stderr
    hint = f'Recover the sign-in token: cd "{stack["dir"]}" && {"sudo " if sudo else ""}docker compose exec server cat'
    assert hint in r.stdout and ("sudo docker compose" in r.stdout) is sudo, r.stdout
