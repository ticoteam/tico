"""A cloud machine (docs/cloud-machines.md): the base image step and the enroll-at-boot step.

Tico HQ starts each machine, a bot's own or the company's shared one, from one saved boat snapshot (`boat new --from
<HQ_BOAT_BASE_SNAPSHOT>`) and gives it two variables: TICO_ENROLL_TOKEN, the one-time code the server minted for this
machine (backend/cloud_machines.py), and TICO_HUB_URL, the server to enroll with. Nothing here knows which bots it
will run: the server assigns them to the computer the enroll makes. The runner is the native Linux checkout runner
(docs/install.md, "A Linux checkout"), run as the sandbox's own user: the bots on one machine (one, or the shared
machine's members) are one trust group, and that user may use sudo. The Docker runner (`install.sh --runner`) drops
bot code to a user with no capabilities, so a bot there could never use sudo.

`base` runs once, as root, on the sandbox the snapshot is saved from, in a checkout of the release. It builds the
runner's venv and Rust binary as the user, gives that user passwordless sudo (/etc/sudoers.d/tico-runner: only here,
so no other computer gets it), turns on lingering so the user's systemd starts at boot, writes the marker
/etc/tico/cloud-machine.json and enables tico-cloud-machine.service. It refuses a computer that is already enrolled:
every machine made from the snapshot would be the same runner.

`base` also installs the tools every bot's computer needs, so they are in the snapshot and no boot waits for them
(`tools()`): Google Chrome stable (Chromium on any other architecture), the computer screen's Xvfb, x11vnc and matchbox
(the runner starts them on :99 and up when the screen is on), fonts, Node.js 22 or newer with npm, and common CLI and
build tools (`rg`, `fd`, `jq`, `gh`, `git-lfs`, `tmux`, `build-essential`, `sqlite3`, `ffmpeg`, `imagemagick`). It also
writes `/etc/sysctl.d/90-tico-cloud.conf` to raise inotify/memory-map ceilings and unblock browser user-namespace
sandboxes, and gives Docker's containers a memory limit of their own (`ensure_docker_slice`, which each boot and each
runner start repeat, so machines from older images get it too), and makes the user plain compute jobs can run as, who
reaches neither Docker nor sudo nor the runner's files (`ensure_job_user`, repeated the same way). Anything else a bot needs it installs itself with sudo,
and that stays on the machine's disk across stops (on the shared machine, for every member bot).

`boot` is that service, at every boot. Without the marker it does nothing, so it can never act on another computer.
Not enrolled and both variables found: it moves the checkout to the server's release (`catch_up`: a saved image ships
the release it was built on, which the hub may refuse; HQ passes the release as TICO_RUNNER_RELEASE, read from the same
places, and without it the hub's /healthz says), enrolls once to that hub and runs `scripts/tico-computer install` (the
systemd user units, which then start at every boot by themselves). Enrolled: it starts those units. Not enrolled and no code (the
base sandbox itself): nothing. A failed enroll exits 1, and systemd tries again in 30 seconds; a retry with the same
code gets the same runner back (the server derives the runner token from the code), so an answer lost on the way
does no harm.

Where boat puts the variables for a service is not documented (they are documented for `boat exec`, `boat ssh` and
every shell, through managed ~/.bashrc blocks), so `boot` looks, in order, in its own environment (which also holds
`systemctl set-environment` variables), the file TICO_BOOT_ENV_FILE names, /etc/environment, and the user's ~/.bashrc
and ~/.profile. Files are parsed, never sourced. The code never reaches a log or a command line: the enroll reads it
from a 0600 file that is removed right after, every printed line has it masked, and once the runner is enrolled every
line that sets TICO_ENROLL_TOKEN is taken out of those files (on every boot, in case boat writes its block again).
The code is single-use and lasts 15 minutes, so one that survives somewhere still enrolls nothing.

`sandbox` is the entry command of a provider's sandbox, which has no systemd: the same catch-up and enroll, then it runs
the runner itself, as the user it was started as, and starts it again after an update or a crash. With
TICO_IDLE_EXIT_SECS set, a runner that found no work for that long exits 0 and so does this command, so the provider
can stop the sandbox.
"""

from __future__ import annotations

import argparse
import grp
import json
import os
import platform
import pwd
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOKEN, HUB, FILE = "TICO_ENROLL_TOKEN", "TICO_HUB_URL", "TICO_BOOT_ENV_FILE"
RELEASE = "TICO_RUNNER_RELEASE"  # the release the server asked HQ to start this machine on (backend/cloud_machines.py)
RELEASE_RE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
MARKER = Path("/etc/tico/cloud-machine.json")
SUDOERS = Path("/etc/sudoers.d/tico-runner")
UNIT = "tico-cloud-machine.service"
UNIT_DIR = Path("/etc/systemd/system")
# Which package this machine's boot uses, under the machine's etc: each boot writes "runner_support", and so does a
# runner's start once the boot unit names it (move_unit_now). The runner reads it (runner-rs/src/follow.rs entry) and
# reports it beside its release. A file that still says "runner" is from a boot through the deleted runner/ package;
# with a boot unit that still names `runner.cloud_machine` the machine cannot boot again, and Computers shows it as
# starting through the old package until a runner's start moves the unit (move_at_start).
ENTRY_FILE = Path("tico") / "boot-entry"
SYSCTL_FILE = Path("sysctl.d") / "90-tico-cloud.conf"
SYSCTL = Path("/etc") / SYSCTL_FILE
APT = Path("/etc/apt")
# Docker's containers share one memory limit, which the runner takes off what turns and jobs may use
# (runner-rs/src/turn_limits.rs DOCKER_SLICE). systemd puts `tico-docker.slice` inside `tico.slice`.
DOCKER_SLICE = "tico-docker.slice"
DOCKER_SLICE_FILE = Path("systemd") / "system" / DOCKER_SLICE
DOCKER_SLICE_CGROUP = Path("tico.slice") / DOCKER_SLICE
# Turns and jobs get the rest of 90%, so 62%: over the 60% one turn may use, so a runaway turn ends at its own limit and
# not at the one it shares. backend/compute_jobs.py DOCKER_SHARE is the same number.
DOCKER_SHARE = "28%"
DOCKER_SLICE_TEXT = f"""[Unit]
Description=Tico Docker containers
[Slice]
MemoryAccounting=yes
MemoryMax={DOCKER_SHARE}
MemorySwapMax=0
TasksMax=8192
"""
DAEMON_FILE = Path("docker") / "daemon.json"
# Docker's `cgroup-parent` for each cgroup driver: a slice's name for systemd, a path for cgroupfs. With the other
# driver's form no container starts in the slice.
CGROUP_PARENTS = {"systemd": DOCKER_SLICE, "cgroupfs": f"/{DOCKER_SLICE_CGROUP}"}
# The user a plain compute job can run as: no Docker, no sudo, none of the runner's files.
JOB_USER = "tico-job"
JOB_ROOT = Path("/var/lib/tico-jobs")
# sudo reads this folder in name order and the last matching rule wins, so this name sorts after SUDOERS.
JOB_SUDOERS = Path("sudoers.d") / "tico-runner-job"
SETPRIV_BIN = Path("/usr/bin/setpriv")
SETPRIV_ARGS = ("--no-new-privs", "--inh-caps=-all", "--ambient-caps=-all", "--")
JOB_SUDO_OPTIONS = "!use_pty, !pam_session, !pam_setcred, !requiretty, !syslog"
# What useradd takes on Debian and Ubuntu. sudoers reads other spellings as an alias, a group or a list.
USER_RE = re.compile(r"[a-z_][a-z0-9_-]{0,31}")
# The computer screen's programs (runner-rs/src/screen.rs, docs/install.md): the same packages, so one set of tools.
DISPLAY_PACKAGES = ("xvfb", "x11vnc", "matchbox-window-manager")
FONT_PACKAGES = ("fonts-liberation", "fonts-noto-core", "fonts-noto-color-emoji", "fonts-dejavu-core")
# Everyday CLI, archive, media and build tools baked into the base snapshot so fresh machines (especially overflow)
# do not spend turns discovering missing tools or repeating apt-get installs.
CLI_PACKAGES = (
    "ripgrep",
    "fd-find",
    "jq",
    "gh",
    "git-lfs",
    "tmux",
    "build-essential",
    "pkg-config",
    "unzip",
    "zip",
    "sqlite3",
    "ffmpeg",
    "imagemagick",
    "dnsutils",
    "file",
)
NODE_MAJOR = 22
CHROME_KEY_URL = "https://dl.google.com/linux/linux_signing_key.pub"
NODE_KEY_URL = "https://deb.nodesource.com/gpgkey/nodesource-repo.gpg.key"
GH_KEY_URL = "https://cli.github.com/packages/githubcli-archive-keyring.gpg"
JOBS = (
    "bot",
    "close-calls",
    "importers",
)  # scripts/tico-computer install's units (runner_support/systemd_units.py)
DEFAULT_USER = "user"  # boat's sandbox user (docs.boat.dev/machines/tools)
URL_RE = re.compile(r"^https?://[A-Za-z0-9.-]+(:[0-9]+)?(/[A-Za-z0-9._~/-]*)?$")
CODE_RE = re.compile(r"^[A-Za-z0-9_-]{8,256}$")
LINE_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)$")
ATTEMPTS, BACKOFF_S = 5, 5
# A restored disk can show checkout files as changed for a few minutes after boot (#648): the first-boot catch-up
# tries a refused update this many times, this far apart (six minutes, inside the enroll code's 15), before it enrolls
# and leaves the update to the runner.
CATCH_UP_TRIES, CATCH_UP_WAIT_S = 12, 30
IDLE_EXIT = "TICO_IDLE_EXIT_SECS"
# What the runner exits with when it wants a new one (runner-rs/src/sandbox.rs), so 0 can mean "let the sandbox sleep".
RESTART_CODE = 75
# A runner that ends sooner than this did not work: the next start waits, twice as long each time, up to the maximum.
STEADY_S, RESTART_MAX_S = 60, 60


class Refused(Exception):
    """A step that must not go on; the text says why, never with a secret in it."""


# -- reading the variables --------------------------------------------------------------------------------------------


def parse(text: str) -> dict[str, str]:
    """`KEY=value` and `export KEY=value` lines, unquoted the way sh would; anything else is skipped."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        match = LINE_RE.match(line)
        if not match:
            continue
        try:
            words = shlex.split(match.group(2), comments=True)
        except ValueError:
            continue
        out[match.group(1)] = words[0] if len(words) == 1 else ""
    return out


def env_files(home: Path, environ: dict[str, str], etc_environment: Path = Path("/etc/environment")) -> list[Path]:
    named = environ.get(FILE, "").strip()
    return ([Path(named)] if named else []) + [etc_environment, home / ".bashrc", home / ".profile"]


def read(path: Path) -> str:
    try:
        return path.read_text(errors="replace")
    except OSError:
        return ""


def inputs(environ: dict[str, str], files: list[Path]) -> tuple[str, str, str]:
    """(code, hub URL, where they were found). Each is taken from the first place that has it."""
    found = {TOKEN: "", HUB: ""}
    where: list[str] = []
    places = [("the service environment", environ)] + [(str(p), parse(read(p))) for p in files]
    for name, values in places:
        for key in found:
            value = (values.get(key) or "").strip()
            if value and not found[key]:
                found[key] = value
                if name not in where:
                    where.append(name)
    return found[TOKEN], found[HUB], ", ".join(where)


def boot_release(environ: dict[str, str], files: list[Path]) -> str:
    """TICO_RUNNER_RELEASE from the first place that has it, the same places as the enroll code, when it is a plain
    X.Y.Z release; "" otherwise (none given, or anything else, which is never passed on to a command)."""
    places = [environ] + [parse(read(p)) for p in files]
    value = next((v for v in ((place.get(RELEASE) or "").strip() for place in places) if v), "")
    return value if RELEASE_RE.fullmatch(value) else ""


def mask(text: str, secret: str) -> str:
    return text.replace(secret, "[enroll code]") if secret else text


def scrub(path: Path) -> bool:
    """Takes every line that sets TICO_ENROLL_TOKEN out of the file, keeping its other lines, mode and owner.
    True when it changed something."""
    text = read(path)
    if TOKEN not in text:
        return False
    kept = [line for line in text.splitlines(keepends=True) if not ((m := LINE_RE.match(line)) and m.group(1) == TOKEN)]
    if len(kept) == len(text.splitlines(keepends=True)):
        return False
    info = path.stat()
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write("".join(kept))
        os.chmod(tmp, info.st_mode & 0o7777)
        if os.geteuid() == 0:
            os.chown(tmp, info.st_uid, info.st_gid)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return True


# -- the machine ------------------------------------------------------------------------------------------------------


class Machine:
    """One machine's paths and the commands it runs. Everything that touches the system goes through `run`, so the
    tests drive it with a fake."""

    def __init__(
        self,
        *,
        user: str,
        home: Path,
        uid: int,
        gid: int,
        root: Path,
        run=subprocess.run,
        say=print,
        sleep=time.sleep,
        etc: Path = Path("/etc"),
        which=shutil.which,
        cgroups: Path = Path("/sys/fs/cgroup"),
        job_root: Path = JOB_ROOT,
        setpriv: Path = SETPRIV_BIN,
    ):
        self.user, self.home, self.uid, self.gid, self.root = user, home, uid, gid, root
        self.run, self.say, self.sleep, self.etc, self.which = run, say, sleep, etc, which
        self.cgroups, self.job_root, self.setpriv = cgroups, job_root, setpriv

    @classmethod
    def for_user(cls, user: str, root: Path, **kw) -> "Machine":
        try:
            entry = pwd.getpwnam(user)
        except KeyError:
            raise Refused(f"there is no user {user} on this machine") from None
        return cls(user=user, home=Path(entry.pw_dir), uid=entry.pw_uid, gid=entry.pw_gid, root=root, **kw)

    @property
    def config(self) -> Path:
        return self.home / ".config" / "tico" / "runner.json"

    @property
    def projects(self) -> Path:
        return self.home / "workspace"

    @property
    def python(self) -> Path:
        return self.root / "runtime" / "runner-venv" / "bin" / "python"

    @property
    def unit_dir(self) -> Path:
        return self.home / ".config" / "systemd" / "user"

    def user_env(self) -> list[str]:
        """A clean environment for the user's commands: nothing of this service's, so the code never rides along."""
        runtime = f"/run/user/{self.uid}"
        return [
            "env",
            "-i",
            f"HOME={self.home}",
            f"USER={self.user}",
            f"LOGNAME={self.user}",
            f"PATH={self.home}/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
            f"XDG_RUNTIME_DIR={runtime}",
            f"DBUS_SESSION_BUS_ADDRESS=unix:path={runtime}/bus",
            "LANG=C.UTF-8",
            f"TICO_ROOT={self.root}",
            f"TICO_RUNNER_PYTHON={self.python}",
        ]

    def as_user(self, *args: str, timeout: int = 900, secret: str = "") -> subprocess.CompletedProcess:
        command = ["runuser", "-u", self.user, "--", *self.user_env(), *args]
        done = self.run(command, cwd=str(self.root), capture_output=True, text=True, timeout=timeout)
        for line in ((done.stdout or "") + (done.stderr or "")).splitlines():
            if line.strip():
                self.say("  " + mask(line, secret))
        return done

    def system(self, *args: str, timeout: int = 120) -> subprocess.CompletedProcess:
        return self.run(list(args), capture_output=True, text=True, timeout=timeout)


def marker_path(etc: Path) -> Path:
    return etc / "tico" / "cloud-machine.json"


def load(etc: Path = Path("/etc"), **kw) -> Machine | None:
    """The machine `base` prepared, or None on any other computer."""
    try:
        data = json.loads(marker_path(etc).read_text())
    except (OSError, ValueError):
        return None
    return Machine.for_user(str(data.get("user") or DEFAULT_USER), Path(data.get("root") or ROOT), etc=etc, **kw)


# -- boot -------------------------------------------------------------------------------------------------------------


def enroll(m: Machine, code: str, hub: str) -> bool:
    m.projects.mkdir(mode=0o700, parents=True, exist_ok=True)
    (m.projects / "secrets").mkdir(mode=0o700, exist_ok=True)
    fd, code_file = tempfile.mkstemp(dir=m.home, prefix=".tico-enroll.")
    try:
        with os.fdopen(fd, "w") as handle:
            json.dump({"code": code}, handle)
        if os.geteuid() == 0:
            os.chown(code_file, m.uid, m.gid)
            for path in (m.projects, m.projects / "secrets"):
                os.chown(path, m.uid, m.gid)
        for attempt in range(1, ATTEMPTS + 1):
            if m.config.exists():
                return True
            binary = m.as_user(str(m.python), "-m", "runner_support.engine", "path", timeout=60)
            if binary.returncode or not (binary.stdout or "").strip():
                m.say(
                    "no Rust runner in this checkout: rebuild the base image (python3 -m runner_support.cloud_machine base)"
                )
                return False
            done = m.as_user(
                (binary.stdout or "").strip().splitlines()[-1],
                "--config",
                str(m.config),
                "enroll",
                "--url",
                hub,
                "--code-file",
                code_file,
                "--label",
                "cloud machine",
                "--projects",
                str(m.projects),
                timeout=120,
                secret=code,
            )
            if not done.returncode and m.config.exists():
                return True
            m.say(f"enroll attempt {attempt} of {ATTEMPTS} failed")
            if attempt < ATTEMPTS:
                m.sleep(attempt * BACKOFF_S)
        return m.config.exists()
    finally:
        Path(code_file).unlink(missing_ok=True)


def hub_release(hub: str, opener=None) -> str:
    """The release the hub runs (its public /healthz), or "" when it cannot be read or names none."""
    import urllib.request

    try:
        with (opener or urllib.request.urlopen)(hub.rstrip("/") + "/healthz", timeout=20) as reply:
            data = json.loads(reply.read(65536))
    except (OSError, ValueError):
        return ""
    release = str(data.get("release") or "").lstrip("v") if isinstance(data, dict) else ""
    return release if re.fullmatch(r"\d+\.\d+\.\d+(-[0-9A-Za-z.-]+)?", release) else ""


def release_key(release: str) -> tuple[int, ...]:
    return tuple(int(part) for part in release.split(".")) if RELEASE_RE.fullmatch(release) else ()


def baked_release(m: Machine) -> str:
    """The release this image was saved on: the marker's (`base` writes it), else the tag its checkout is on, else ""."""
    try:
        data = json.loads(marker_path(m.etc).read_text())
    except (OSError, ValueError):
        data = {}
    release = str(data.get("release") or "").lstrip("v") if isinstance(data, dict) else ""
    return release if RELEASE_RE.fullmatch(release) else checkout_release(m.root, run=m.run)


def catch_up(m: Machine, hub: str, opener=None, release: str = "") -> None:
    """Before the runner enrolls, move the image's checkout to the server's release (#648): a saved image ships the
    release it was built on, and a hub refuses runners older than its minimum, so nothing below it ever enrolls. That
    release is `release` (TICO_RUNNER_RELEASE, which the server sends HQ with the machine), or the hub's own (its
    /healthz) when none came; an image already on `release` or past it stays as it is. The same updater the runner uses
    does the move (`release_update --pid 0`: fetch, check out the tag and build its Rust runner, forward only, nothing
    restarted). A refusal (changed files while a restored disk settles, a checkout that moved under it) is tried again
    every CATCH_UP_WAIT_S for CATCH_UP_TRIES tries, well inside the enroll code's 15 minutes; after that, or when the
    update cannot run at all, it enrolls on the image's release and the runner, which follows the hub by itself, keeps
    trying (a release the server no longer works with is paused, and says so, until it updates)."""
    if release:
        baked = baked_release(m)
        if release_key(baked) >= release_key(release):
            m.say(f"already on release {baked}, at or past {release}, the one asked for: nothing to move")
            return
        want, whose = release, "the one asked for"
    else:
        want, whose = hub_release(hub, opener), "the hub's"
    if not want:
        m.say("could not read the hub's release: the runner will update itself once it starts")
        return
    try:
        moved = _move_to(m, want, whose)
    except (OSError, subprocess.SubprocessError) as exc:
        moved = False
        m.say(f"the update to release {want} could not run ({type(exc).__name__})")
    if not moved:
        m.say(f"could not move to release {want} now: the runner will keep trying once it starts")


def _move_to(m: Machine, want: str, whose: str) -> bool:
    state = m.config.parent / "first-boot-update"
    m.as_user("mkdir", "-p", str(state), timeout=30)  # as the user, so ~/.config stays theirs
    m.say(f"moving this computer to release {want}, {whose}, before it enrolls")
    command = (str(m.python), "-m", "runner_support.release_update", "--version", want, "--state-dir", str(state))
    for attempt in range(1, CATCH_UP_TRIES + 1):
        done = m.as_user(*command, timeout=600)
        lines = (done.stdout or "").strip().splitlines()
        try:
            result = json.loads(lines[-1]) if lines else {}
        except ValueError:
            result = {}
        result = result if isinstance(result, dict) else {}
        if not done.returncode and result.get("state") == "healthy":
            m.say(f"on release {want}")
            return True
        if result.get("state") != "blocked" or attempt == CATCH_UP_TRIES:
            break
        m.say(f"the update was refused (try {attempt} of {CATCH_UP_TRIES}); trying again shortly")
        m.sleep(CATCH_UP_WAIT_S)
    return False


def installed(m: Machine) -> bool:
    return all((m.unit_dir / f"tico-{job}.service").is_file() for job in JOBS)


def reloaded(m: Machine) -> bool:
    """`systemctl daemon-reload`, and whether systemd took it."""
    try:
        return not m.system("systemctl", "daemon-reload").returncode
    except (OSError, subprocess.SubprocessError):
        return False


def move_boot_unit(m: Machine, unit_dir: Path = UNIT_DIR) -> bool:
    """Point the boot unit at `runner_support.cloud_machine` (images saved before v0.6.315 said `runner.cloud_machine`,
    whose package is deleted, so such a unit cannot boot) and daemon-reload. Runs at each boot (a boot run by hand moves
    it) and at a runner's start (move_unit_now), as root; when the reload fails the old file goes back, so the next
    try moves it again. Returns whether it moved."""
    from runner_support import release_update

    path = unit_dir / UNIT
    try:
        if not path.is_file():
            return False
        before = path.read_bytes()
        after = release_update.moved_unit(before, "runner.cloud_machine", "runner_support.cloud_machine")
        if after is None:
            return False
        mode = path.stat().st_mode & 0o7777
        release_update.replace_file(path, after, mode)
    except (OSError, ValueError) as exc:
        m.say(f"could not point {UNIT} at runner_support: {type(exc).__name__}")
        return False

    def reload() -> bool:
        return reloaded(m)

    if reload():
        m.say(f"{UNIT} now starts python -m runner_support.cloud_machine")
        return True
    try:
        release_update.replace_file(path, before, mode)
    except OSError:
        pass
    reload()
    m.say(f"systemctl daemon-reload failed; put {UNIT} back, the next boot tries again")
    return False


OLD_EXEC, NEW_EXEC = "-m runner.cloud_machine", "-m runner_support.cloud_machine"


def unit_moved(text: str) -> bool:
    """Whether a boot unit's next start goes through runner_support, never the old package: an ExecStart= line names
    it (systemd ignores a comment), and the old module appears nowhere."""
    runs = (line.strip() for line in text.splitlines())
    return OLD_EXEC not in text and any(line.startswith("ExecStart=") and NEW_EXEC in line for line in runs)


def move_unit_now(m: Machine, unit_dir: Path | None = None) -> int:
    """`move-unit`, as root, from a runner's start (move_at_start): move the boot unit with this release's code, reload
    systemd, and record that the next boot uses runner_support only after systemd took a unit that names it. 0 when it
    did; 1 otherwise, and then the record stays as it was (the runner keeps reporting the old package). A record that
    cannot be written puts the old unit back, so unit and record never disagree towards clear."""
    unit_dir = UNIT_DIR if unit_dir is None else unit_dir
    path = unit_dir / UNIT
    try:
        before = path.read_bytes()
        mode = path.stat().st_mode & 0o7777
    except OSError as exc:
        m.say(f"could not read {UNIT}: {type(exc).__name__}")
        return 1
    text = before.decode(errors="replace")
    if unit_moved(text):
        # Moved earlier (by a boot, or a move whose rollback could not write): systemd confirms it before the record.
        moved_now = False
        if not reloaded(m):
            m.say(f"systemctl daemon-reload failed; {UNIT} stays unrecorded, the next start tries again")
            return 1
    elif OLD_EXEC in text:
        moved_now = True
        if not move_boot_unit(m, unit_dir):
            return 1
        try:
            if not unit_moved(path.read_text()):
                return 1
        except OSError:
            return 1
    else:
        m.say(f"{UNIT} names neither cloud machine module: left as it is")
        return 1
    try:
        write_root_file(m.etc / ENTRY_FILE, "runner_support\n", 0o644)
    except OSError as exc:
        m.say(f"could not record that the next boot uses runner_support: {exc.strerror or type(exc).__name__}")
        if moved_now:
            from runner_support import release_update

            try:
                release_update.replace_file(path, before, mode)
            except OSError:
                m.say(f"could not put the old {UNIT} back")
            reloaded(m)
        return 1
    m.say("the next boot starts through runner_support")
    return 0


def warn(line: str) -> None:
    """A line for the runner's log, out before __main__ execs the Rust runner (an unflushed print is lost with it)."""
    print(line, file=sys.stderr, flush=True)


def move_at_start(
    env=None,
    *,
    etc: Path = Path("/etc"),
    run=subprocess.run,
    python: str | None = None,
    root: Path = ROOT,
    say=warn,
) -> None:
    """At a runner's start (runner_support/__main__.py `run`), on a cloud machine whose boot unit or boot record still
    says the old package: run this release's `move-unit` as root (the runner's user has sudo there, sudoers_text). A
    machine that has not rebooted since the move became available gets it now, not at a boot it might not survive
    once the old package is gone. Only for the runner its systemd unit started (TICO_SYSTEMD_UNIT), never a runner
    started by hand or by a test. Never raises: the runner starts either way."""
    from runner_support import release_update

    try:
        if not release_update.systemd_unit(os.environ if env is None else env) or not marker_path(etc).exists():
            return
        try:
            unit = (etc / "systemd" / "system" / UNIT).read_text()
        except FileNotFoundError:
            return
        try:
            recorded = (etc / ENTRY_FILE).read_text().strip()
        except FileNotFoundError:
            recorded = ""
        if unit_moved(unit) and recorded == "runner_support":
            return
        command = ["sudo", "-n", python or sys.executable, "-m", "runner_support.cloud_machine", "move-unit"]
        done = run(command, cwd=str(root), capture_output=True, text=True, timeout=120)
        if done.returncode:
            last = ((done.stderr or "") + (done.stdout or "")).strip().splitlines()
            say(f"Tico runner: could not move the boot unit to runner_support: {last[-1] if last else done.returncode}")
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        say(f"Tico runner: could not move the boot unit to runner_support: {type(exc).__name__}")


# -- Docker's memory limit ---------------------------------------------------------------------------------------------


def docker_installed(etc: Path, which=shutil.which) -> bool:
    """Whether this machine runs Docker itself. Without it the slice would only take memory from turns and jobs."""
    units = (etc / "systemd" / "system", Path("/usr/lib/systemd/system"), Path("/lib/systemd/system"))
    return bool(which("docker")) and (
        (etc / "docker").is_dir() or any((folder / "docker.service").exists() for folder in units)
    )


def docker_settings(etc: Path) -> dict | None:
    """What daemon.json says: {} when there is none, None when it cannot be read as Docker's settings."""
    try:
        text = (etc / DAEMON_FILE).read_text()
        doc = json.loads(text) if text.strip() else {}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def answer(m: Machine, *args: str, timeout: int = 30) -> str | None:
    """What a system command prints, or None when it failed or did not end in time."""
    try:
        done = m.system(*args, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    return None if done.returncode else (done.stdout or "").strip()


def cgroup_parent(m: Machine, settings: dict) -> str:
    """The `cgroup-parent` for the cgroup driver Docker uses; when Docker does not answer, for the one it is set to."""
    driver = answer(m, "docker", "info", "--format", "{{.CgroupDriver}}")
    if driver not in CGROUP_PARENTS:
        options = settings.get("exec-opts")
        told = isinstance(options, list) and "native.cgroupdriver=cgroupfs" in options
        driver = "cgroupfs" if told else "systemd"
    return CGROUP_PARENTS[driver]


def start_docker_slice(m: Machine) -> bool:
    path = m.etc / DOCKER_SLICE_FILE
    changed = read(path) != DOCKER_SLICE_TEXT
    if changed:
        write_root_file(path, DOCKER_SLICE_TEXT, 0o644)
    if not changed and answer(m, "systemctl", "is-active", DOCKER_SLICE) is not None:
        return True
    if not reloaded(m) or answer(m, "systemctl", "start", DOCKER_SLICE) is None:
        m.say(f"{DOCKER_SLICE} did not start: Docker's settings stay as they are")
        return False
    m.say(f"started {DOCKER_SLICE}: Docker's containers may use {DOCKER_SHARE} of the memory together")
    return True


def docker_has_read(m: Machine, path: Path) -> bool:
    """Whether the Docker that runs now started after its settings were last written: it reads them only then."""
    unit = "/org/freedesktop/systemd1/unit/docker_2eservice"
    service = "org.freedesktop.systemd1.Service"
    said = answer(m, "busctl", "get-property", "org.freedesktop.systemd1", unit, service, "ExecMainStartTimestamp")
    started = (said or "").removeprefix("t ")  # `t <microseconds since 1970>`, 0 when it never started
    return started.isdecimal() and int(started) >= path.stat().st_mtime_ns // 1000


def restart_idle_docker(m: Machine) -> bool | None:
    """Restart Docker so it reads its settings: whether it came back, or None when it was left alone. A restart stops
    every container, so it happens only when Docker says it runs none; no answer is not that."""
    running = answer(m, "docker", "ps", "-q")
    if running is None or running:
        why = "Docker does not answer" if running is None else "containers are running"
        m.say(f"warning: {why}, so Docker is not restarted and its containers have no limit yet")
        return None
    return answer(m, "systemctl", "restart", "docker.service", timeout=60) is not None


def stop_empty_docker_slice(m: Machine) -> None:
    """Give the slice's memory back to turns and jobs while Docker does not use it. systemd stops whatever is in a slice
    along with it, so one that holds a container stays: that container has its limit."""
    cgroup = m.cgroups / DOCKER_SLICE_CGROUP
    if cgroup.exists() and "populated 0" not in read(cgroup / "cgroup.events"):
        return
    answer(m, "systemctl", "stop", DOCKER_SLICE)


def ensure_docker_slice(m: Machine) -> bool:
    """Give Docker's containers a memory limit of their own, as root: the slice first, then Docker's `cgroup-parent`,
    then a restart of Docker if it has not read that and runs no container. Safe to run again: with all of it in place
    it changes nothing. The slice takes its memory from turns and jobs, so it does not stay up empty beside a Docker
    that does not use it. A Docker that does not come back gets its old settings again. False when something is still
    missing; every caller goes on without it, since a machine without the limit still works, and the next runner start
    tries again."""
    if not docker_installed(m.etc, m.which):
        return True
    path = m.etc / DAEMON_FILE
    try:
        settings = docker_settings(m.etc)
        if settings is None:
            m.say(f"warning: {path} is not readable as a JSON object: left as it is, so containers have no limit")
            return False
        if not start_docker_slice(m):
            return False
        parent = cgroup_parent(m, settings)
        if settings.get("cgroup-parent") != parent:
            before = path.read_text() if path.exists() else None
            write_root_file(path, json.dumps({**settings, "cgroup-parent": parent}, indent=2) + "\n", 0o644)
            m.say(f"Docker's containers start in {parent} from its next start ({path})")
        elif docker_has_read(m, path):
            return True
        else:
            before = json.dumps({k: v for k, v in settings.items() if k != "cgroup-parent"}, indent=2) + "\n"
        restarted = restart_idle_docker(m)
        if restarted:
            return True
        if restarted is False:
            if before is None:
                path.unlink(missing_ok=True)
            else:
                write_root_file(path, before, 0o644)
            answer(m, "systemctl", "restart", "docker.service", timeout=60)
            m.say(f"warning: Docker did not restart with {DOCKER_SLICE}: its old settings are back")
        stop_empty_docker_slice(m)
    except OSError as exc:
        m.say(f"warning: could not set up {DOCKER_SLICE}: {exc.strerror or type(exc).__name__}")
    return False


def docker_slice_ready(etc: Path, cgroups: Path) -> bool:
    """Whether the limit is in place, from files the runner's user can read. A cgroup Docker made by itself, before
    systemd started the slice, says `max`: no limit."""
    settings = docker_settings(etc) or {}
    return (
        read(etc / DOCKER_SLICE_FILE) == DOCKER_SLICE_TEXT
        and settings.get("cgroup-parent") in CGROUP_PARENTS.values()
        and read(cgroups / DOCKER_SLICE_CGROUP / "memory.max").strip() not in ("", "max")
    )


def ensure_docker_slice_if_needed(
    env=None,
    *,
    etc: Path = Path("/etc"),
    cgroups: Path = Path("/sys/fs/cgroup"),
    run=subprocess.run,
    which=shutil.which,
    python: str | None = None,
    root: Path = ROOT,
    say=warn,
) -> None:
    """At a runner's start, before the Rust runner sizes `tico-work.slice` by what Docker has: run `docker-slice` as
    root on a cloud machine that lacks any of it. For the same runners as move_at_start. Never raises: the runner
    starts either way."""
    from runner_support import release_update

    try:
        if not release_update.systemd_unit(os.environ if env is None else env) or not marker_path(etc).exists():
            return
        if not docker_installed(etc, which) or docker_slice_ready(etc, cgroups):
            return
        command = ["sudo", "-n", python or sys.executable, "-m", "runner_support.cloud_machine", "docker-slice"]
        done = run(command, cwd=str(root), capture_output=True, text=True, timeout=240)
        for line in ((done.stdout or "") + (done.stderr or "")).splitlines():
            if line.strip():
                say(f"Tico runner: {line}")
        if done.returncode:
            say(f"Tico runner: Docker's memory limit is not set up (exit {done.returncode})")
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        say(f"Tico runner: Docker's memory limit is not set up: {type(exc).__name__}")


# -- the user plain jobs run as ----------------------------------------------------------------------------------------


def job_command(m: Machine) -> str:
    return " ".join((str(m.setpriv), *SETPRIV_ARGS, "*"))


def job_sudoers_text(m: Machine) -> str:
    """The runner may run `setpriv ... -- <anything>` as the job user, and that rule can never become root. Each option
    is for those commands only:
    - `!use_pty`: Ubuntu 24.04 gives a command a terminal, which changes the bytes of a tar stream.
    - `!pam_session`, `!pam_setcred`: PAM would move the command out of `tico-work.slice`, and so out of its limits.
    - `!requiretty`: the runner has no terminal.
    - `!syslog`: every probe and job step would be a line in auth.log."""
    return (
        f"Cmnd_Alias TICO_JOB_EXEC = {job_command(m)}\n"
        f"Defaults!TICO_JOB_EXEC {JOB_SUDO_OPTIONS}\n"
        f"{m.user} ALL=({JOB_USER}:{JOB_USER}) NOPASSWD: TICO_JOB_EXEC\n"
    )


def job_account() -> pwd.struct_passwd | None:
    try:
        return pwd.getpwnam(JOB_USER)
    except KeyError:
        return None


def job_account_problem(m: Machine, account: pwd.struct_passwd) -> str:
    """Why this account must not run jobs, or "". Its groups are `job_groups`' to say."""
    if account.pw_uid == 0:
        return "it is root"
    if account.pw_uid == m.uid or m.user == JOB_USER:
        return "it is the runner's own user"
    try:
        group = grp.getgrgid(account.pw_gid).gr_name
    except KeyError:
        group = ""
    # `usermod -G ""` leaves the primary group, which could be docker's or the runner's.
    return "" if group == JOB_USER and account.pw_gid not in (0, m.gid) else "its main group is not its own"


def job_groups() -> list[str]:
    """The job user's groups besides its own: any of them could open Docker, sudo or the runner's files."""
    return [group.gr_name for group in grp.getgrall() if JOB_USER in group.gr_mem]


def ensure_job_account(m: Machine) -> pwd.struct_passwd | None:
    account = job_account()
    if account is None:
        home = ("--no-create-home", "--home-dir", "/nonexistent", "--shell", "/usr/sbin/nologin")
        answer(m, "useradd", "--system", "--user-group", *home, JOB_USER)
        account = job_account()  # whatever useradd said: a boot and a runner's start can both be making it
        if account is None:
            m.say(f"warning: could not make the user {JOB_USER}")
            return None
        m.say(f"made the user {JOB_USER}")
    problem = job_account_problem(m, account)
    if problem:
        m.say(f"warning: {JOB_USER} cannot run jobs: {problem}")
        return None
    extra = job_groups()
    if extra:
        answer(m, "usermod", "-G", "", JOB_USER)
        if job_groups():
            m.say(f"warning: could not take {JOB_USER} out of {', '.join(extra)}")
            return None
        m.say(f"took {JOB_USER} out of {', '.join(extra)}")
    return account


def job_root_ready(m: Machine, account: pwd.struct_passwd) -> bool:
    try:
        info = m.job_root.lstat()
    except OSError:
        return False
    owned = (info.st_uid, info.st_gid) == (account.pw_uid, m.gid)
    return stat.S_ISDIR(info.st_mode) and owned and stat.S_IMODE(info.st_mode) == 0o750


def ensure_job_root(m: Machine, account: pwd.struct_passwd) -> bool:
    """The folder jobs' folders go in. The runner's group can list it, to find what a job left and to read the disk's
    free space; each job's own folder is closed to everyone but the job user."""
    if job_root_ready(m, account):
        return True
    m.job_root.parent.mkdir(parents=True, exist_ok=True)
    try:
        m.job_root.mkdir(mode=0o700)
    except FileExistsError:
        if not stat.S_ISDIR(m.job_root.lstat().st_mode):
            m.say(f"warning: {m.job_root} is a link or a file: left as it is")
            return False
    os.chown(m.job_root, account.pw_uid, m.gid, follow_symlinks=False)
    os.chmod(m.job_root, 0o750)
    return True


def home_closed(m: Machine) -> bool:
    try:
        info = m.home.lstat()
    except OSError:
        return False
    return stat.S_ISDIR(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o700


def close_home(m: Machine) -> bool:
    """Close the runner's home, which holds its token and every bot's files, to other users. Only on a prepared cloud
    machine: `base` has no marker yet, and the first boot closes it before the runner starts. Everything that reads it
    there is root or the user."""
    if not marker_path(m.etc).exists() or home_closed(m):
        return True
    info = m.home.lstat()
    # A home someone else owns would be closed to the runner itself.
    if m.home == Path("/") or not stat.S_ISDIR(info.st_mode) or info.st_uid != m.uid:
        m.say(f"warning: {m.home} is not a folder of {m.user}'s: left open to other users")
        return False
    os.chmod(m.home, 0o700)
    m.say(f"closed {m.home} to other users")
    return True


def write_job_sudoers(m: Machine) -> bool:
    """visudo reads the new rule before it replaces the old one: one sudo cannot read could stop all of sudo. sudo
    skips a name with a dot in it, so the file being checked is never a rule."""
    if not USER_RE.fullmatch(m.user):
        m.say(f"warning: {m.user!r} is not a plain user name: no sudo rule for {JOB_USER}")
        return False
    path, text = m.etc / JOB_SUDOERS, job_sudoers_text(m)
    if read(path) == text and not path.is_symlink() and stat.S_IMODE(path.stat().st_mode) == 0o440:
        return True
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    tmp = Path(name)
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(text)
        os.chmod(tmp, 0o440)
        if answer(m, "visudo", "-cf", str(tmp)) is None:
            m.say(f"warning: visudo refused the rule for {JOB_USER}: {path} stays as it was")
            return False
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    m.say(f"{m.user} may run jobs as {JOB_USER} ({path})")
    return True


def ensure_job_user(m: Machine) -> bool:
    """Make the user a plain compute job can run as, as root: the account, the folder its jobs go in, the runner's home
    closed to it, and last the rule that lets the runner start commands as it. Safe to run again: with all of it in
    place it changes nothing. False when something is still missing; every caller goes on without it, and the next
    runner start tries again."""
    if not m.setpriv.exists() or not m.which("sudo"):
        return True
    try:
        account = ensure_job_account(m)
        return bool(account and ensure_job_root(m, account) and close_home(m) and write_job_sudoers(m))
    except OSError as exc:
        m.say(f"warning: could not set up {JOB_USER}: {exc.strerror or type(exc).__name__}")
    return False


def job_rule_listed(m: Machine) -> bool:
    """Whether sudo has the rule and its options. Running a command as the job user does not tell: the runner's own
    rule (sudoers_text) allows that too, with a terminal and PAM's session. The runner's user cannot read sudoers.d."""
    listed = " ".join((answer(m, "sudo", "-n", "-l") or "").replace("\\", "").split())
    command = job_command(m)
    return (
        f"Defaults!{command} {JOB_SUDO_OPTIONS}" in listed
        and f"({JOB_USER} : {JOB_USER}) NOPASSWD: {command}" in listed
    )


def job_user_ready(m: Machine) -> bool:
    """Whether all of it is in place, asked as the runner's user."""
    account = job_account()
    if account is None or job_account_problem(m, account) or job_groups():
        return False
    if not job_root_ready(m, account) or not home_closed(m):
        return False
    as_job = ("sudo", "-n", "-u", JOB_USER, "-g", JOB_USER, "--", str(m.setpriv), *SETPRIV_ARGS)
    return job_rule_listed(m) and answer(m, *as_job, "/usr/bin/true") is not None


def ensure_job_user_if_needed(
    env=None,
    *,
    etc: Path = Path("/etc"),
    run=subprocess.run,
    which=shutil.which,
    python: str | None = None,
    root: Path = ROOT,
    say=warn,
    **paths,
) -> None:
    """At a runner's start: run `job-user` as root on a cloud machine that lacks any of it, so one made from an older
    image gets it with its runner's update. For the same runners as move_at_start. Never raises: the runner starts
    either way."""
    from runner_support import release_update

    try:
        if not release_update.systemd_unit(os.environ if env is None else env) or not marker_path(etc).exists():
            return
        m = load(etc, run=run, which=which, say=say, **paths)
        if m is None or not m.setpriv.exists() or not which("sudo") or job_user_ready(m):
            return
        command = ["sudo", "-n", python or sys.executable, "-m", "runner_support.cloud_machine", "job-user"]
        done = run(command, cwd=str(root), capture_output=True, text=True, timeout=240)
        for line in ((done.stdout or "") + (done.stderr or "")).splitlines():
            if line.strip():
                say(f"Tico runner: {line}")
        if done.returncode:
            say(f"Tico runner: the user for jobs is not set up (exit {done.returncode})")
    except (OSError, ValueError, Refused, subprocess.SubprocessError) as exc:
        say(f"Tico runner: the user for jobs is not set up: {type(exc).__name__}")


def enroll_here(m: Machine, environ: dict[str, str], files: list[Path]) -> bool | None:
    """Enrolls with the code and hub found here: None when there is nothing usable to enroll with, False on a failure."""
    code, hub, where = inputs(environ, files)
    if not code or not hub:
        m.say("not enrolled, and no enroll code here yet: nothing to do")
        return None
    if not CODE_RE.match(code) or not URL_RE.match(hub):
        m.say(f"the enroll code or hub URL from {where} is not well formed: nothing to do")
        return None
    catch_up(m, hub, release=boot_release(environ, files))
    m.say(f"enrolling with {hub} (the code from {where})")
    if not enroll(m, code, hub):
        return False
    m.say("enrolled")
    return True


def scrub_all(m: Machine, files: list[Path]) -> None:
    for path in files:
        try:
            if scrub(path):
                m.say(f"took the enroll code out of {path}")
        except OSError as exc:
            m.say(f"could not take the enroll code out of {path}: {exc.strerror or type(exc).__name__}")


def boot(m: Machine | None, environ: dict[str, str], unit_dir: Path = UNIT_DIR) -> int:
    """One boot's work; 0 when there is nothing left to do, 1 to have systemd try again."""
    if m is None:
        print(f"no {MARKER}: not a Tico cloud machine, nothing to do")
        return 0
    # The last boot's record goes first: a write that then fails leaves none, which the runner reports as not reported
    # (never a stale "runner_support" after an old-module boot).
    try:
        (m.etc / ENTRY_FILE).unlink(missing_ok=True)
        write_root_file(m.etc / ENTRY_FILE, "runner_support\n", 0o644)
    except OSError as exc:
        m.say(f"could not record how this boot started: {exc.strerror or type(exc).__name__}")
    move_boot_unit(m, unit_dir)
    ensure_docker_slice(m)
    ensure_job_user(m)
    files = env_files(m.home, environ, m.etc / "environment")
    if not m.config.exists():
        enrolled = enroll_here(m, environ, files)
        if enrolled is not True:
            return 0 if enrolled is None else 1
    scrub_all(m, files)
    if environ.get(TOKEN):
        m.system("systemctl", "unset-environment", TOKEN)
    if not installed(m):
        done = m.as_user(str(m.root / "scripts" / "tico-computer"), "install")
        if done.returncode:
            m.say("scripts/tico-computer install failed; trying again")
            return 1
        return 0
    done = m.as_user("systemctl", "--user", "start", *(f"tico-{job}.service" for job in JOBS), timeout=120)
    return 1 if done.returncode else 0


# -- a sandbox without systemd ----------------------------------------------------------------------------------------


class Sandbox(Machine):
    """A provider's sandbox, where this command already runs as the user the bots run as."""

    def as_user(self, *args: str, timeout: int = 900, secret: str = "") -> subprocess.CompletedProcess:
        done = self.run([*self.user_env(), *args], cwd=str(self.root), capture_output=True, text=True, timeout=timeout)
        for line in ((done.stdout or "") + (done.stderr or "")).splitlines():
            if line.strip():
                self.say("  " + mask(line, secret))
        return done


def sandbox_env(m: Machine, environ: dict[str, str]) -> dict[str, str]:
    """The runner's environment: this command's, without the enroll code, and told who supervises it."""
    env = {k: v for k, v in environ.items() if k != TOKEN}
    path = env.get("PATH") or "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    return env | {
        "HOME": str(m.home),
        "PATH": f"{m.home}/.local/bin:{path}",
        "TICO_ROOT": str(m.root),
        "TICO_RUNNER_PYTHON": str(m.python),
        "TICO_RUNNER_KIND": "linux",  # a checkout that updates itself, also where the provider's sandbox is a container
        "TICO_SUPERVISED": "1",
        "TICO_RESTART_EXIT_CODE": str(RESTART_CODE),
        "TICO_SIDE_JOBS": "1",  # no units here for the importers and close-calls: the runner runs them
    }


def sleeps_when_idle(environ: dict[str, str]) -> bool:
    value = (environ.get(IDLE_EXIT) or "").strip()
    return value.isdecimal() and int(value) > 0


def supervise(m: Machine, env: dict[str, str], start=subprocess.Popen, clock=time.monotonic) -> int:
    """Runs the runner until it has been idle long enough to sleep, or this command is told to stop: 0 for both.
    Anything else it ends with (an update's restart, a crash) starts it again."""
    stop = threading.Event()
    child = None

    def asked_to_stop(number, _frame):
        stop.set()
        if child is not None and child.poll() is None:
            child.send_signal(number)

    before = {number: signal.signal(number, asked_to_stop) for number in (signal.SIGTERM, signal.SIGINT)}
    wait = 1
    try:
        while not stop.is_set():
            began = clock()
            child = start([str(m.python), "-m", "runner_support", "run"], cwd=str(m.root), env=env)
            if stop.is_set():  # the signal came before there was a child to pass it to
                child.send_signal(signal.SIGTERM)
            code = child.wait()
            if stop.is_set():
                break
            if code == 0 and sleeps_when_idle(env):
                m.say("the runner is idle: letting this sandbox sleep")
                break
            if clock() - began >= STEADY_S:
                wait = 1
                if code == RESTART_CODE:
                    continue
            m.say(f"the runner ended ({code}); starting it again in {wait} s")
            stop.wait(wait)
            wait = min(wait * 2, RESTART_MAX_S)
        return 0
    finally:
        for number, handler in before.items():
            signal.signal(number, handler)


def sandbox(m: Machine, environ: dict[str, str], run=supervise) -> int:
    files = env_files(m.home, environ, m.etc / "environment")
    if not m.config.exists() and not enroll_here(m, environ, files):
        return 1
    scrub_all(m, files)
    return run(m, sandbox_env(m, environ))


# -- base -------------------------------------------------------------------------------------------------------------


def sudoers_text(user: str) -> str:
    return (
        f"# Tico cloud machine (runner_support/cloud_machine.py base): its bots are one trust group, so its runner may "
        f"use sudo.\n"
        f"{user} ALL=(ALL) NOPASSWD:ALL\n"
    )


def sysctl_path(etc: Path = Path("/etc")) -> Path:
    return etc / SYSCTL_FILE


def sysctl_text() -> str:
    """Kernel limits for parallel coding agents and dev servers, plus unprivileged user namespaces for browser and
    Electron sandboxes on Ubuntu AppArmor kernels. Applied with `sysctl -e -p` so kernels without the Ubuntu AppArmor
    keys skip them cleanly."""
    return (
        "# Tico cloud machine (runner_support/cloud_machine.py base): raise watcher and memory-map limits for\n"
        "# parallel coding agents and dev servers, and allow browser/Electron/Playwright user-namespace sandboxes.\n"
        "fs.inotify.max_user_watches = 524288\n"
        "fs.inotify.max_user_instances = 1024\n"
        "vm.max_map_count = 1048576\n"
        "kernel.apparmor_restrict_unprivileged_userns = 0\n"
        "kernel.apparmor_restrict_unprivileged_unconfined = 0\n"
    )


def unit_text(m: Machine) -> str:
    return "\n".join(
        [
            "[Unit]",
            "Description=Tico cloud machine: enroll the runner once, then start it",
            # The user's systemd (lingering) runs the runner's units; this one only needs it up before it talks to it.
            f"Wants=network-online.target user@{m.uid}.service",
            f"After=network-online.target user@{m.uid}.service",
            "StartLimitIntervalSec=0",
            "",
            "[Service]",
            "Type=oneshot",
            f"WorkingDirectory={m.root}",
            # `runner_support.cloud_machine`, not the legacy `runner.cloud_machine`: every release a machine may boot has
            # runner_support/ (since 0.5.94; MIN_RUNNER_RELEASE is 0.6.0), and boot only moves a checkout forward.
            # The legacy runner/ package is deleted, so a unit naming it cannot boot. Do not go back.
            f"ExecStart={m.python} -m runner_support.cloud_machine boot",
            "Restart=on-failure",
            "RestartSec=30",
            "Environment=PYTHONUNBUFFERED=1",
            "",
            "[Install]",
            "WantedBy=multi-user.target",
            "",
        ]
    )


def write_root_file(path: Path, text: str, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    with os.fdopen(fd, "w") as handle:
        handle.write(text)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def browser_package(arch: str) -> str:
    """Google has no Linux arm64 Chrome, so every other architecture gets the distro's Chromium."""
    return "google-chrome-stable" if arch == "x86_64" else "chromium"


def tool_files(arch: str, apt: Path = APT) -> dict[Path, str]:
    """The apt sources for Node.js, GitHub CLI and (only where Google builds it) Chrome. Written only once their
    signing keys are on disk: apt refuses a repository whose Signed-By key is missing, and the whole `apt-get update`
    with it."""
    sources, keyrings = apt / "sources.list.d", apt / "keyrings"
    files = {
        sources / "nodesource.sources": (
            "Types: deb\n"
            f"URIs: https://deb.nodesource.com/node_{NODE_MAJOR}.x\n"
            "Suites: nodistro\n"
            "Components: main\n"
            f"Signed-By: {keyrings / 'nodesource.asc'}\n"
        ),
        sources / "github-cli.sources": (
            "Types: deb\n"
            "URIs: https://cli.github.com/packages\n"
            "Suites: stable\n"
            "Components: main\n"
            f"Signed-By: {keyrings / 'githubcli-archive-keyring.gpg'}\n"
        ),
    }
    if arch == "x86_64":
        files[sources / "google-chrome.sources"] = (
            "Types: deb\n"
            "URIs: https://dl.google.com/linux/chrome/deb/\n"
            "Suites: stable\n"
            "Components: main\n"
            "Architectures: amd64\n"
            f"Signed-By: {keyrings / 'google-chrome.asc'}\n"
        )
    return files


def tool_commands(arch: str, apt: Path = APT) -> list[tuple[str, list[str] | dict[Path, str]]]:
    """Root's steps, in order, as (what, argv), or (what, {path: text}) for the apt sources to write. The order
    matters on a fresh image: the distro's lists and curl first, then the signing keys, and only then the sources that
    name them, then the lists again with those repositories. Each step is safe to run again: installs of present
    packages do nothing, and the keys and sources are rewritten whole."""
    keyrings = apt / "keyrings"
    get = ["env", "DEBIAN_FRONTEND=noninteractive", "apt-get"]
    install = [*get, "install", "-y", "-q", "--no-install-recommends"]
    keys = [
        ("NodeSource's signing key", ["curl", "-fsSL", NODE_KEY_URL, "-o", str(keyrings / "nodesource.asc")]),
        (
            "GitHub CLI's signing key",
            ["curl", "-fsSL", GH_KEY_URL, "-o", str(keyrings / "githubcli-archive-keyring.gpg")],
        ),
    ]
    if arch == "x86_64":
        keys.insert(
            0, ("Google's signing key", ["curl", "-fsSL", CHROME_KEY_URL, "-o", str(keyrings / "google-chrome.asc")])
        )
    packages = [browser_package(arch), *DISPLAY_PACKAGES, *FONT_PACKAGES, *CLI_PACKAGES, "nodejs"]
    sources_label = "the apt sources of NodeSource, GitHub CLI" + (" and Google" if arch == "x86_64" else "")
    return [
        ("the package lists", [*get, "update", "-qq"]),
        ("curl and ca-certificates", [*install, "ca-certificates", "curl"]),
        ("the apt keyring directory", ["install", "-d", "-m", "0755", str(keyrings)]),
        *keys,
        (sources_label, tool_files(arch, apt)),
        ("the package lists with the new repositories", [*get, "update", "-qq"]),
        (" ".join(packages), [*install, *packages]),
        # Debian/Ubuntu package fd-find installs `/usr/bin/fdfind`; expose `fd` when nothing already holds it.
        (
            "the fd symlink",
            [
                "sh",
                "-c",
                "test ! -x /usr/bin/fdfind || test -e /usr/local/bin/fd || ln -s /usr/bin/fdfind /usr/local/bin/fd",
            ],
        ),
        # boat's image ships Node 24 ahead of apt's 22 on PATH, so the check is a floor, not an exact match
        (
            f"Node.js {NODE_MAJOR} or newer",
            ["node", "-e", f"process.exit(Number(process.versions.node.split('.')[0]) >= {NODE_MAJOR} ? 0 : 1)"],
        ),
        ("npm", ["npm", "--version"]),
    ]


def tools(m: Machine, *, arch: str, apt: Path = APT) -> None:
    """The tools every bot's computer needs, installed as root by `base` (see the module docstring). Node stays because
    the runner installs each harness its bots use (Claude Code, Codex, Pi, Gemini, Grok) with npm, even over a copy the
    image left on PATH (runner-rs/src/harness_tools.rs, runner-rs/harnesses/*.toml). A failed step refuses the base."""
    m.say(f"installing the tools bots need: {browser_package(arch)}, Xvfb, Node.js {NODE_MAJOR} or newer, CLI tools")
    for what, argv in tool_commands(arch, apt):
        m.say(f"installing {what}")
        if isinstance(argv, dict):
            for path, text in argv.items():
                write_root_file(path, text, 0o644)
            continue
        done = m.system(*argv, timeout=1800)
        if done.returncode:
            for line in ((done.stdout or "") + (done.stderr or "")).splitlines()[-20:]:
                if line.strip():
                    m.say("  " + line)
            raise Refused(f"installing {what} failed (above)")


def checkout_release(root: Path, run=subprocess.run) -> str:
    from runner_support import release_update

    return release_update.checkout_release(root, run=run)


ASCII_TOKEN_LINE = re.compile(r"^export ASCII_TOKEN=")


def drop_ascii_token(bashrc: Path) -> int:
    """Take boat's box token out of the user's ~/.bashrc (box-scoped and 90 days, so a snapshot must not carry it).
    The file keeps its owner and mode. Returns the number of lines removed; the value is never printed."""
    try:
        before = bashrc.read_text().splitlines(keepends=True)
    except FileNotFoundError:
        return 0
    kept = [line for line in before if not ASCII_TOKEN_LINE.match(line)]
    removed = len(before) - len(kept)
    if removed:
        st = bashrc.stat()
        tmp = bashrc.with_name(bashrc.name + ".tmp")
        tmp.write_text("".join(kept))
        os.chown(tmp, st.st_uid, st.st_gid)
        os.chmod(tmp, st.st_mode & 0o7777)
        os.replace(tmp, bashrc)
    return removed


def base(
    m: Machine,
    *,
    release: str,
    sudoers: Path = SUDOERS,
    unit_dir: Path = UNIT_DIR,
    apt: Path = APT,
    arch: str | None = None,
) -> None:
    if m.config.exists():
        raise Refused(
            f"{m.config} exists: this computer is enrolled, and every machine made from its snapshot would "
            "be that same runner. Build the base on a new sandbox."
        )
    if not release:
        raise Refused(f"{m.root} is not on a release tag: check out the release first (git checkout vX.Y.Z)")
    m.say(f"preparing the runner of release {release} for {m.user}")
    # The same three steps as scripts/setup-runner.sh, as the user, so the checkout and venv stay theirs.
    steps = (
        [] if m.python.exists() else [("the runner's Python", ["python3", "-m", "venv", str(m.python.parent.parent)])]
    )
    steps += [
        (
            "its packages",
            [
                str(m.python),
                "-m",
                "pip",
                "install",
                "--disable-pip-version-check",
                "-q",
                "-r",
                str(m.root / "backend" / "requirements.txt"),
            ],
        ),
        ("the Rust runner of this release", [str(m.python), "-m", "runner_support.engine", "prepare"]),
    ]
    for what, command in steps:
        m.say(f"installing {what}")
        if m.as_user(*command).returncode:
            raise Refused(f"installing {what} failed (above)")
    tools(m, arch=arch or platform.machine(), apt=apt)
    sysctl_file = sysctl_path(m.etc)
    write_root_file(sysctl_file, sysctl_text(), 0o644)
    done = m.system("sysctl", "-e", "-p", str(sysctl_file))
    if done.returncode:
        detail = (done.stderr or done.stdout or "").strip()
        raise Refused(f"sysctl -e -p {sysctl_file} failed{f': {detail}' if detail else ''}")
    m.say(f"applied cloud machine sysctl limits ({sysctl_file})")
    ensure_docker_slice(m)
    ensure_job_user(m)
    fd, tmp = tempfile.mkstemp(prefix="tico-sudoers.")
    with os.fdopen(fd, "w") as handle:
        handle.write(sudoers_text(m.user))
    try:
        if m.system("visudo", "-cf", tmp).returncode:
            raise Refused("visudo refused the sudoers line")
    finally:
        Path(tmp).unlink(missing_ok=True)
    write_root_file(sudoers, sudoers_text(m.user), 0o440)
    m.say(f"{m.user} may use sudo without a password ({sudoers})")
    if m.system("loginctl", "enable-linger", m.user).returncode:
        raise Refused(f"loginctl enable-linger {m.user} failed: the runner would not start at boot")
    write_root_file(
        marker_path(m.etc),
        json.dumps({"user": m.user, "root": str(m.root), "release": release}, indent=2) + "\n",
        0o644,
    )
    write_root_file(unit_dir / UNIT, unit_text(m), 0o644)
    for command in (["systemctl", "daemon-reload"], ["systemctl", "enable", UNIT]):
        if m.system(*command).returncode:
            raise Refused(" ".join(command) + " failed")
    if drop_ascii_token(m.home / ".bashrc"):
        m.say(f"removed boat's ASCII_TOKEN line from {m.home / '.bashrc'}")
    m.say(f"ready: {UNIT} enrolls the runner at the first boot that has {TOKEN} and {HUB}. Save the snapshot now.")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 -m runner_support.cloud_machine", description=__doc__.split("\n\n")[0]
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("base", help="prepare the sandbox a base snapshot is saved from (as root, once)")
    b.add_argument("--user", default=DEFAULT_USER, help=f"the user the runner runs as (default {DEFAULT_USER})")
    sub.add_parser("boot", help="the boot service: enroll once, then start the runner")
    sub.add_parser("sandbox", help="a sandbox without systemd: enroll once, then keep the runner running (not as root)")
    sub.add_parser("move-unit", help="point the boot unit at runner_support now (a runner's start runs it)")
    sub.add_parser("docker-slice", help="give Docker's containers a memory limit now (a runner's start runs it)")
    sub.add_parser("job-user", help="make the user plain compute jobs can run as now (a runner's start runs it)")
    args = parser.parse_args(argv)
    if args.cmd == "sandbox":
        if os.geteuid() == 0:
            print("sandbox runs as the user the bots run as, never as root", file=sys.stderr)
            return 2
        return sandbox(Sandbox.for_user(pwd.getpwuid(os.geteuid()).pw_name, ROOT), dict(os.environ))
    if os.geteuid() != 0:
        print(f"{args.cmd} runs as root (sudo python3 -m runner_support.cloud_machine {args.cmd})", file=sys.stderr)
        return 2
    try:
        if args.cmd == "base":
            m = Machine.for_user(args.user, ROOT)
            base(m, release=checkout_release(ROOT))
            return 0
        if args.cmd == "move-unit":
            m = load()
            return 0 if m is None else move_unit_now(m)
        if args.cmd == "docker-slice":
            m = load()
            return 0 if m is None or ensure_docker_slice(m) else 1
        if args.cmd == "job-user":
            m = load()
            return 0 if m is None or ensure_job_user(m) else 1
        return boot(load(), dict(os.environ))
    except Refused as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
