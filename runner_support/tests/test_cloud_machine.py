"""The base image step and the enroll-at-boot step of a cloud machine, a bot's own or the shared one
(runner_support/cloud_machine.py)."""

import grp
import json
import os
import pwd
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from runner_support import cloud_machine as cm

CODE = "Zq3-abcdefghijklmnopqrstuvwxyz0123456789_AB"
HUB = "https://acme.example"


class Fake:
    """Stands in for every command: `enroll` writes runner.json the way the Rust runner does, after `fail` failures."""

    def __init__(self, m_home, fail=0, install_ok=True, updates=()):
        self.calls, self.home, self.fail, self.install_ok = [], m_home, fail, install_ok
        self.code_files, self.updates = [], list(updates)

    def __call__(self, command, **kw):
        self.calls.append(command)
        out, code = "", 0
        if "path" in command and "runner_support.engine" in command:
            out = "/home/user/tico/runtime/bin/tico-runner\n"
        elif "enroll" in command:
            code_file = Path(command[command.index("--code-file") + 1])
            self.code_files.append(code_file)
            assert json.loads(code_file.read_text()) == {"code": CODE}
            assert oct(code_file.stat().st_mode & 0o777) == "0o600"
            if self.fail:
                self.fail -= 1
                out, code = f"enroll failed for {CODE}: Tico is not answering", 1
            else:
                config = Path(command[command.index("--config") + 1])
                config.parent.mkdir(parents=True, exist_ok=True)
                config.write_text(json.dumps({"runner_id": "r1", "token": "t"}))
        elif "runner_support.release_update" in command:
            result = self.updates.pop(0) if self.updates else {"state": "healthy"}
            out, code = json.dumps(result) + "\n", 0 if result["state"] == "healthy" else 1
        elif command[-1] == "install" and "scripts/tico-computer" in command[-2]:
            if self.install_ok:
                units = self.home / ".config" / "systemd" / "user"
                units.mkdir(parents=True, exist_ok=True)
                for job in cm.JOBS:
                    (units / f"tico-{job}.service").write_text("[Unit]\n")
            else:
                code = 1
        return subprocess.CompletedProcess(command, code, out, "")

    def named(self, word):
        return [c for c in self.calls if word in c]


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """The first boot reads the hub's release; a test that does not give one sees an unreachable hub."""

    def unreachable(url, timeout):
        raise OSError("no network in tests")

    monkeypatch.setattr("urllib.request.urlopen", unreachable)


@pytest.fixture
def machine(tmp_path):
    home, etc, root = tmp_path / "home", tmp_path / "etc", tmp_path / "tico"
    for d in (home, etc, root):
        d.mkdir()
    said = []

    def make(**kw):
        fake = Fake(home, **kw)
        m = cm.Machine(
            user="user",
            home=home,
            uid=os.getuid(),
            gid=os.getgid(),
            root=root,
            run=fake,
            say=said.append,
            sleep=lambda s: None,
            etc=etc,
            which=lambda name: None,  # no Docker, whatever the computer running the tests has
            cgroups=home.parent / "cgroup",
            job_root=home.parent / "lib" / "tico-jobs",
            setpriv=home.parent / "setpriv",  # missing, so no test makes a job user unless it asks to
        )
        return m, fake

    make.home, make.etc, make.said = home, etc, said
    return make


def boat_bashrc(home):
    (home / ".bashrc").write_text(
        "alias ll='ls -l'\n# >>> boat managed env >>>\n"
        f"export TICO_ENROLL_TOKEN='{CODE}'\nexport TICO_HUB_URL={HUB}\nexport BOAT_ID=sb_1\n# <<< boat managed env <<<\n"
    )
    (home / ".bashrc").chmod(0o640)


def test_a_new_machine_enrolls_once_starts_the_runner_and_leaves_the_code_nowhere(machine):
    m, fake = machine()
    boat_bashrc(machine.home)
    assert cm.boot(m, {}) == 0
    enrolls = fake.named("enroll")
    assert len(enrolls) == 1
    command = enrolls[0]
    assert command[:3] == ["runuser", "-u", "user"] and "env" in command and "-i" in command
    assert HUB in command and CODE not in " ".join(command)
    assert not any(CODE in " ".join(c) for c in fake.calls)
    assert fake.code_files and not fake.code_files[0].exists()
    assert m.config.exists() and fake.named("install")
    bashrc = (machine.home / ".bashrc").read_text()
    assert CODE not in bashrc and "TICO_HUB_URL" in bashrc and "alias ll" in bashrc and "BOAT_ID" in bashrc
    assert oct((machine.home / ".bashrc").stat().st_mode & 0o777) == "0o640"
    assert not any(CODE in line for line in machine.said)


def test_a_later_boot_only_starts_the_runner_and_takes_out_a_code_boat_wrote_again(machine):
    m, fake = machine()
    boat_bashrc(machine.home)
    assert cm.boot(m, {}) == 0
    (machine.etc / "environment").write_text(f'PATH="/usr/bin"\nTICO_ENROLL_TOKEN="{CODE}"\n')
    m2, fake2 = machine()
    assert cm.boot(m2, {}) == 0
    assert not fake2.named("enroll") and not fake2.named("install")
    starts = fake2.named("start")
    assert starts and starts[0][-len(cm.JOBS) :] == [f"tico-{job}.service" for job in cm.JOBS]
    assert (machine.etc / "environment").read_text() == 'PATH="/usr/bin"\n'


def test_a_lost_answer_is_retried_with_the_same_code_and_a_dead_server_leaves_it_for_the_next_try(machine):
    m, fake = machine(fail=1)
    boat_bashrc(machine.home)
    assert cm.boot(m, {}) == 0
    assert len(fake.named("enroll")) == 2 and m.config.exists()

    m.config.unlink()
    boat_bashrc(machine.home)
    m2, fake2 = machine(fail=99)
    assert cm.boot(m2, {}) == 1
    assert len(fake2.named("enroll")) == cm.ATTEMPTS
    assert all(not f.exists() for f in fake2.code_files)
    assert CODE in (machine.home / ".bashrc").read_text()  # kept: systemd runs the next try with it
    assert not any(CODE in line for line in machine.said)


def test_the_service_environment_is_read_and_unset_and_never_passed_on(machine):
    m, fake = machine()
    assert cm.boot(m, {cm.TOKEN: CODE, cm.HUB: HUB}) == 0
    assert fake.named("unset-environment") == [["systemctl", "unset-environment", cm.TOKEN]]
    assert len(fake.named("enroll")) == 1


def test_nothing_happens_without_a_code_or_on_another_computer(machine, tmp_path):
    m, fake = machine()
    assert cm.boot(m, {}) == 0
    assert fake.calls == []
    assert cm.boot(m, {cm.TOKEN: "not a code; rm -rf /", cm.HUB: HUB}) == 0
    assert fake.calls == []
    assert cm.load(etc=tmp_path / "nowhere") is None
    assert cm.boot(None, {cm.TOKEN: CODE, cm.HUB: HUB}) == 0


def test_a_named_file_comes_before_the_system_files_and_install_failures_retry(machine, tmp_path):
    named = tmp_path / "boat.env"
    named.write_text(f"TICO_ENROLL_TOKEN={CODE}\nTICO_HUB_URL={HUB}\n")
    (machine.etc / "environment").write_text("TICO_HUB_URL=https://other.example\n")
    m, fake = machine(install_ok=False)
    assert cm.boot(m, {cm.FILE: str(named)}) == 1
    assert HUB in fake.named("enroll")[0]
    assert CODE not in named.read_text()
    m2, fake2 = machine()
    assert cm.boot(m2, {}) == 0 and not fake2.named("enroll") and fake2.named("install")


def test_parse_reads_shell_assignments_without_running_them():
    text = "export A='x y'\nB=\"q\"  # note\n# C=no\nD=$(touch /tmp/pwn)\nE=\nnot a line\n"
    assert cm.parse(text) == {"A": "x y", "B": "q", "D": "", "E": ""}


def test_tools_get_google_chrome_on_x86_64_and_chromium_elsewhere(tmp_path):
    x86 = [(what, argv) for what, argv in cm.tool_commands("x86_64", tmp_path) if isinstance(argv, list)]
    arm = [(what, argv) for what, argv in cm.tool_commands("aarch64", tmp_path) if isinstance(argv, list)]
    install_x86 = next(argv for _, argv in x86 if "xvfb" in argv)
    install_arm = next(argv for _, argv in arm if "xvfb" in argv)
    assert "google-chrome-stable" in install_x86 and "chromium" not in install_x86
    assert "chromium" in install_arm and "google-chrome-stable" not in install_arm
    shared = {*cm.DISPLAY_PACKAGES, *cm.FONT_PACKAGES, *cm.CLI_PACKAGES, "nodejs"}
    assert shared <= set(install_x86) and shared <= set(install_arm)
    assert any("google-chrome.asc" in " ".join(argv) for _, argv in x86)
    assert not any("google-chrome.asc" in " ".join(argv) for _, argv in arm)
    assert any("githubcli-archive-keyring.gpg" in " ".join(argv) for _, argv in x86)
    assert any("githubcli-archive-keyring.gpg" in " ".join(argv) for _, argv in arm)
    assert any(what == "the fd symlink" for what, _ in x86)


def test_tool_sources_add_google_only_on_x86_64(tmp_path):
    chrome = tmp_path / "sources.list.d" / "google-chrome.sources"
    node = tmp_path / "sources.list.d" / "nodesource.sources"
    gh = tmp_path / "sources.list.d" / "github-cli.sources"
    x86, arm = cm.tool_files("x86_64", tmp_path), cm.tool_files("aarch64", tmp_path)
    assert "Architectures: amd64" in x86[chrome] and "https://dl.google.com/linux/chrome/deb/" in x86[chrome]
    assert chrome not in arm
    assert "node_22.x" in x86[node] and "node_22.x" in arm[node]
    assert "https://cli.github.com/packages" in x86[gh] and "https://cli.github.com/packages" in arm[gh]


@pytest.mark.parametrize("version, ok", [("24.21.0", True), ("22.0.0", True), ("21.7.3", False)])
def test_the_node_check_accepts_22_or_newer(tmp_path, version, ok):
    """boat's image ships Node 24 ahead of apt's 22 on PATH: a newer Node passes the check, an older one fails it."""
    if not shutil.which("node"):
        pytest.skip("node is not installed")
    argv = next(argv for what, argv in cm.tool_commands("x86_64", tmp_path) if what.startswith("Node.js"))
    script = argv[-1].replace("process.versions.node", repr(version))
    assert subprocess.run([shutil.which("node"), "-e", script]).returncode == (0 if ok else 1)


def test_the_box_token_line_leaves_the_user_bashrc_and_the_rest_stays(tmp_path):
    bashrc = tmp_path / ".bashrc"
    bashrc.write_text('export PATH="$HOME/bin:$PATH"\nexport ASCII_TOKEN="secret-box-token"\nalias ll="ls -l"\n')
    bashrc.chmod(0o640)
    assert cm.drop_ascii_token(bashrc) == 1
    assert bashrc.read_text() == 'export PATH="$HOME/bin:$PATH"\nalias ll="ls -l"\n'
    assert bashrc.stat().st_mode & 0o777 == 0o640
    assert cm.drop_ascii_token(bashrc) == 0 and cm.drop_ascii_token(tmp_path / "missing") == 0
    assert not (tmp_path / "missing").exists()


def test_the_sources_are_written_only_once_their_keys_are_on_disk(machine, tmp_path):
    """A fresh image: apt refuses a repository whose Signed-By key is missing, so the first update runs with the
    distro's lists only, the keys come next, then the sources that name them, then the update that reads them."""
    m, fake = machine()
    apt = tmp_path / "apt"
    sources = apt / "sources.list.d"
    seen = []

    def run(command, **kw):
        if command[:2] == ["install", "-d"]:
            Path(command[-1]).mkdir(parents=True, exist_ok=True)
        elif "update" in command:
            seen.append(("update", sorted(p.name for p in sources.glob("*.sources")) if sources.exists() else []))
        elif command[0] == "curl":
            seen.append(("key", sorted(p.name for p in sources.glob("*.sources")) if sources.exists() else []))
            Path(command[command.index("-o") + 1]).write_text("key")
        elif "install" in command and "nodejs" in command:
            listed = [
                line.split("Signed-By: ")[1]
                for f in sources.glob("*.sources")
                for line in f.read_text().splitlines()
                if line.startswith("Signed-By: ")
            ]
            assert listed and all(Path(key).exists() for key in listed)
        return fake(command, **kw)

    m.run = run
    cm.tools(m, arch="x86_64", apt=apt)
    all_sources = ["github-cli.sources", "google-chrome.sources", "nodesource.sources"]
    assert seen == [("update", []), ("key", []), ("key", []), ("key", []), ("update", all_sources)]
    steps = [what for what, _ in cm.tool_commands("x86_64", apt)]
    assert (
        steps.index("curl and ca-certificates")
        < steps.index("the apt keyring directory")
        < steps.index("NodeSource's signing key")
        < steps.index("GitHub CLI's signing key")
        < steps.index("the apt sources of NodeSource, GitHub CLI and Google")
        < steps.index("the package lists with the new repositories")
    )


def test_base_installs_the_tools_as_root_before_the_marker(machine, tmp_path):
    m, fake = machine()
    apt = tmp_path / "apt"
    cm.base(m, release="0.5.7", sudoers=tmp_path / "sudoers", unit_dir=tmp_path / "units", apt=apt, arch="aarch64")
    installs = [i for i, c in enumerate(fake.calls) if "chromium" in c and "install" in c]
    assert installs and max(installs) < fake.calls.index(["loginctl", "enable-linger", "user"])
    assert not fake.named("playwright") and not fake.named("google-chrome-stable")
    assert (apt / "sources.list.d" / "nodesource.sources").exists()
    assert (apt / "sources.list.d" / "github-cli.sources").exists()
    assert not (apt / "sources.list.d" / "google-chrome.sources").exists()
    sysctl_file = cm.sysctl_path(machine.etc)
    sysctl = sysctl_file.read_text()
    assert oct(sysctl_file.stat().st_mode & 0o777) == "0o644"
    assert "fs.inotify.max_user_watches = 524288" in sysctl
    assert "vm.max_map_count = 1048576" in sysctl
    assert "kernel.apparmor_restrict_unprivileged_userns = 0" in sysctl
    assert ["sysctl", "-e", "-p", str(sysctl_file)] in fake.calls


def test_a_failed_sysctl_refuses_the_base_and_writes_no_marker(machine, tmp_path):
    m, fake = machine()

    def run(command, **kw):
        if command[:1] == ["sysctl"]:
            return subprocess.CompletedProcess(command, 1, "", "sysctl: permission denied")
        return fake(command, **kw)

    m.run = run
    with pytest.raises(cm.Refused, match="sysctl -e -p"):
        cm.base(
            m,
            release="0.5.7",
            sudoers=tmp_path / "sudoers",
            unit_dir=tmp_path / "units",
            apt=tmp_path / "apt",
            arch="x86_64",
        )
    assert not cm.marker_path(machine.etc).exists() and not fake.named("loginctl")


def test_a_failed_tool_step_refuses_the_base_and_writes_no_marker(machine, tmp_path):
    m, fake = machine()

    def run(command, **kw):
        if "xvfb" in command:
            return subprocess.CompletedProcess(command, 100, "", "E: Unable to locate package xvfb")
        return fake(command, **kw)

    m.run = run
    with pytest.raises(cm.Refused, match="installing the package lists|xvfb|installing"):
        cm.base(
            m,
            release="0.5.7",
            sudoers=tmp_path / "sudoers",
            unit_dir=tmp_path / "units",
            apt=tmp_path / "apt",
            arch="x86_64",
        )
    assert not cm.marker_path(machine.etc).exists() and not fake.named("loginctl")


def test_base_gives_sudo_and_the_boot_service_only_on_the_machine_it_prepares(machine, tmp_path):
    m, fake = machine()
    with pytest.raises(cm.Refused):
        cm.base(m, release="", sudoers=tmp_path / "sudoers", unit_dir=tmp_path / "units")
    cm.base(
        m,
        release="0.5.7",
        sudoers=tmp_path / "sudoers",
        unit_dir=tmp_path / "units",
        apt=tmp_path / "apt",
        arch="x86_64",
    )
    sudoers = tmp_path / "sudoers"
    assert "user ALL=(ALL) NOPASSWD:ALL" in sudoers.read_text() and oct(sudoers.stat().st_mode & 0o777) == "0o440"
    assert ["loginctl", "enable-linger", "user"] in fake.calls
    assert fake.named("visudo") and ["systemctl", "enable", cm.UNIT] in fake.calls
    assert [c for c in fake.calls if "runner_support.engine" in c and "prepare" in c]
    unit = (tmp_path / "units" / cm.UNIT).read_text()
    # runner_support's own name: every release a machine may boot (MIN_RUNNER_RELEASE 0.6.0) has it (since 0.5.94).
    assert f"ExecStart={m.python} -m runner_support.cloud_machine boot" in unit.splitlines()
    assert "Restart=on-failure" in unit and "WantedBy=multi-user.target" in unit
    marker = json.loads(cm.marker_path(machine.etc).read_text())
    assert marker == {"user": "user", "root": str(m.root), "release": "0.5.7"}

    m.config.parent.mkdir(parents=True, exist_ok=True)
    m.config.write_text("{}")
    with pytest.raises(cm.Refused):
        cm.base(m, release="0.5.7", sudoers=tmp_path / "sudoers", unit_dir=tmp_path / "units", apt=tmp_path / "apt")


def old_boot_unit(m, units):
    """The boot unit as an image saved before runner_support/ was named has it."""
    units.mkdir(exist_ok=True)
    text = cm.unit_text(m).replace("-m runner_support.cloud_machine", "-m runner.cloud_machine")
    (units / cm.UNIT).write_text(text)
    (units / cm.UNIT).chmod(0o644)
    return text


def test_a_boot_points_a_saved_images_boot_unit_at_runner_support_once(machine, tmp_path):
    m, fake = machine()
    units = tmp_path / "units"
    old_boot_unit(m, units)
    assert cm.boot(m, {}, unit_dir=units) == 0
    assert (units / cm.UNIT).read_text() == cm.unit_text(m)
    assert oct((units / cm.UNIT).stat().st_mode & 0o777) == "0o644"
    assert fake.calls.count(["systemctl", "daemon-reload"]) == 1
    assert cm.boot(m, {}, unit_dir=units) == 0
    assert fake.calls.count(["systemctl", "daemon-reload"]) == 1  # already moved: nothing to reload


@pytest.mark.parametrize("how", ["exits non-zero", "times out"])
def test_a_failed_reload_puts_the_boot_unit_back_and_the_next_boot_tries_again(machine, tmp_path, how):
    m, fake = machine()
    units = tmp_path / "units"
    text = old_boot_unit(m, units)
    reloads = []

    def run(command, **kw):
        if command == ["systemctl", "daemon-reload"]:
            reloads.append(command)
            if len(reloads) == 1:
                if how == "times out":
                    raise subprocess.TimeoutExpired(command, 120)
                return subprocess.CompletedProcess(command, 1, "", "")
        return fake(command, **kw)

    m.run = run
    assert cm.boot(m, {}, unit_dir=units) == 0  # the boot goes on
    assert (units / cm.UNIT).read_text() == text and len(reloads) == 2
    assert cm.move_boot_unit(m, units) and (units / cm.UNIT).read_text() == cm.unit_text(m)


class Healthz:
    """urlopen's stand-in for the hub's /healthz."""

    def __init__(self, body):
        self.body, self.urls = body, []

    def __call__(self, url, timeout):
        self.urls.append(url)
        if isinstance(self.body, Exception):
            raise self.body
        body = self.body

        class Reply:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self, n):
                return json.dumps(body).encode()

        return Reply()


def test_a_new_machine_moves_to_the_hubs_release_before_it_enrolls(machine, monkeypatch):
    """#648: an image built on 0.5.19 enrolled with a server that refuses runners below 0.6; the first boot moves it
    before the runner enrolls, so nothing below the hub's release ever enrolls."""
    hub = Healthz({"ok": True, "release": "0.6.64"})
    monkeypatch.setattr("urllib.request.urlopen", hub)
    m, fake = machine()
    boat_bashrc(machine.home)
    assert cm.boot(m, {}) == 0
    assert hub.urls == [HUB + "/healthz"]
    names = [" ".join(c) for c in fake.calls]
    update = next(i for i, c in enumerate(names) if "runner_support.release_update" in c)
    enroll = next(i for i, c in enumerate(names) if " enroll " in f" {c} ")
    assert update < enroll, "the checkout moves before the runner enrolls"
    command = fake.calls[update]
    assert command[:3] == ["runuser", "-u", "user"]
    assert command[command.index("--version") + 1] == "0.6.64"
    assert command[command.index("--state-dir") + 1] == str(machine.home / ".config" / "tico" / "first-boot-update")
    assert "--pid" not in command  # no runner yet: forward only, nothing restarted
    assert not any(CODE in c for c in names)
    assert any("on release 0.6.64" in line for line in machine.said)
    # A later boot never moves the checkout: the running runner follows the hub itself.
    m2, fake2 = machine()
    assert cm.boot(m2, {}) == 0 and not fake2.named("--state-dir") and len(hub.urls) == 1


@pytest.mark.parametrize(
    "refusal",
    [
        {"state": "blocked", "error": "the checkout has 3 changed files; commit or stash them: a"},
        {"state": "blocked", "error": "the checkout changed during the update; retry"},
    ],
)
def test_a_momentary_refusal_is_tried_again_and_other_failures_leave_it_to_the_runner(machine, monkeypatch, refusal):
    monkeypatch.setattr("urllib.request.urlopen", Healthz({"release": "0.6.64"}))
    waits = []
    m, fake = machine(updates=[refusal, refusal, {"state": "healthy"}])
    m.sleep = waits.append
    boat_bashrc(machine.home)
    assert cm.boot(m, {}) == 0
    assert len(fake.named("--state-dir")) == 3 and waits == [cm.CATCH_UP_WAIT_S] * 2
    assert fake.named("enroll") and fake.named("install")

    m.config.unlink()
    shutil.rmtree(machine.home / ".config" / "systemd")
    boat_bashrc(machine.home)
    m2, fake2 = machine(updates=[{"state": "failed", "error": "release v0.6.64 was not found"}])
    assert cm.boot(m2, {}) == 0
    assert len(fake2.named("--state-dir")) == 1 and fake2.named("enroll") and fake2.named("install")
    assert any("the runner will keep trying" in line for line in machine.said)


def test_a_refusal_that_lasts_is_tried_a_bounded_number_of_times_inside_the_codes_life(machine, monkeypatch):
    monkeypatch.setattr("urllib.request.urlopen", Healthz({"release": "0.6.64"}))
    m, fake = machine(updates=[{"state": "blocked", "error": "the checkout has 1 changed file: a"}] * 99)
    boat_bashrc(machine.home)
    assert cm.boot(m, {}) == 0
    assert len(fake.named("--state-dir")) == cm.CATCH_UP_TRIES and fake.named("enroll")
    assert cm.CATCH_UP_TRIES * cm.CATCH_UP_WAIT_S <= 8 * 60  # the enroll code lasts 15 minutes


@pytest.mark.parametrize(
    "body",
    [OSError("unreachable"), {"release": ""}, {"release": "main; rm -rf /"}, ["0.6.64"], {"ok": True}],
)
def test_an_unreadable_hub_release_skips_the_catch_up(machine, monkeypatch, body):
    monkeypatch.setattr("urllib.request.urlopen", Healthz(body))
    m, fake = machine()
    boat_bashrc(machine.home)
    assert cm.boot(m, {}) == 0
    assert not fake.named("--state-dir") and fake.named("enroll") and fake.named("install")


def test_hub_release_reads_healthz_and_strips_a_leading_v():
    assert cm.hub_release(HUB + "/", Healthz({"release": "v0.6.64"})) == "0.6.64"
    assert cm.hub_release(HUB, Healthz({"release": "0.7.0-rc.1"})) == "0.7.0-rc.1"


def test_each_boot_records_that_it_started_through_runner_support(machine, monkeypatch):
    # The runner reads the file and reports it beside its release (runner-rs/src/follow.rs entry). The old package's
    # forwarder, which set TICO_RUNNER_SHIM, is deleted: a stray one says nothing about how this boot started.
    m, _ = machine()
    assert cm.boot(m, {"TICO_RUNNER_SHIM": "1"}) == 0
    assert (machine.etc / "tico" / "boot-entry").read_text() == "runner_support\n"

    # A boot that cannot write its record leaves none, never the last boot's: the runner then reports not reported.
    def full(path, text, mode):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(cm, "write_root_file", full)
    m, _ = machine()
    assert cm.boot(m, {}) == 0
    assert not (machine.etc / "tico" / "boot-entry").exists()
    assert any("could not record how this boot started" in line for line in machine.said)


# -- the move at the runner's start (machines that have not booted since the boot unit could move) -------------------


def entry_file(etc):
    return etc / "tico" / "boot-entry"


def read_only(folder):
    """A folder no new file can be written in: a real failed write, for the move's and the record's temp files."""
    folder.chmod(0o555)
    if os.access(folder, os.W_OK):
        folder.chmod(0o755)
        pytest.skip("root writes a read-only folder anyway")


@pytest.mark.parametrize("last_boot", ["runner\n", None])
def test_a_runner_start_moves_the_boot_unit_and_records_that_the_next_boot_uses_runner_support(
    machine, tmp_path, last_boot
):
    # A machine booted through `python -m runner.cloud_machine` (or before boots wrote a record) and never since: its
    # runner's start moves the unit, reloads systemd and records runner_support, so it reports clear with no reboot.
    m, fake = machine()
    units = tmp_path / "units"
    old_boot_unit(m, units)
    if last_boot:
        entry_file(machine.etc).parent.mkdir(parents=True)
        entry_file(machine.etc).write_text(last_boot)
    assert cm.move_unit_now(m, units) == 0
    assert (units / cm.UNIT).read_text() == cm.unit_text(m)
    assert fake.calls.count(["systemctl", "daemon-reload"]) == 1
    assert entry_file(machine.etc).read_text() == "runner_support\n"
    assert oct(entry_file(machine.etc).stat().st_mode & 0o777) == "0o644"


@pytest.mark.parametrize("how", ["reload fails", "write fails"])
def test_a_failed_move_at_the_runner_start_keeps_the_old_unit_and_the_old_record(machine, tmp_path, how):
    m, fake = machine()
    units = tmp_path / "units"
    text = old_boot_unit(m, units)
    entry_file(machine.etc).parent.mkdir(parents=True)
    entry_file(machine.etc).write_text("runner\n")
    if how == "reload fails":
        m.run = lambda command, **kw: subprocess.CompletedProcess(command, 1, "", "")
    else:
        read_only(units)
    assert cm.move_unit_now(m, units) == 1
    units.chmod(0o755)
    assert (units / cm.UNIT).read_text() == text
    assert entry_file(machine.etc).read_text() == "runner\n"


def test_a_runner_start_records_runner_support_when_the_unit_already_moved(machine, tmp_path):
    # The boot that came through the old package moved the unit: the next boot uses runner_support, so say so now.
    m, fake = machine()
    units = tmp_path / "units"
    units.mkdir()
    (units / cm.UNIT).write_text(cm.unit_text(m))
    entry_file(machine.etc).parent.mkdir(parents=True)
    entry_file(machine.etc).write_text("runner\n")
    assert cm.move_unit_now(m, units) == 0
    assert entry_file(machine.etc).read_text() == "runner_support\n"
    assert fake.calls.count(["systemctl", "daemon-reload"]) == 1  # systemd confirms the unit before the record


def test_an_already_moved_unit_gets_no_record_when_systemd_does_not_reload(machine, tmp_path):
    # A rollback whose own write failed left the new text on disk unreloaded: the next start must not call it clear.
    m, _ = machine()
    units = tmp_path / "units"
    units.mkdir()
    (units / cm.UNIT).write_text(cm.unit_text(m))
    entry_file(machine.etc).parent.mkdir(parents=True)
    entry_file(machine.etc).write_text("runner\n")
    m.run = lambda command, **kw: subprocess.CompletedProcess(command, 1, "", "")
    assert cm.move_unit_now(m, units) == 1
    assert entry_file(machine.etc).read_text() == "runner\n"


def test_a_failed_reload_whose_rollback_also_fails_records_nothing(machine, tmp_path):
    m, _ = machine()
    units = tmp_path / "units"
    old_boot_unit(m, units)
    entry_file(machine.etc).parent.mkdir(parents=True)
    entry_file(machine.etc).write_text("runner\n")
    read_only(units)  # skips under root before the move starts
    units.chmod(0o755)

    def reload_fails_and_the_folder_fills(command, **kw):
        units.chmod(0o555)  # the unit was written; the rollback's write now fails
        return subprocess.CompletedProcess(command, 1, "", "")

    m.run = reload_fails_and_the_folder_fills
    assert cm.move_unit_now(m, units) == 1
    units.chmod(0o755)
    assert (units / cm.UNIT).read_text() == cm.unit_text(m)  # the rollback could not write
    assert entry_file(machine.etc).read_text() == "runner\n"


def test_a_failed_record_write_puts_the_old_unit_back(machine, tmp_path):
    m, fake = machine()
    units = tmp_path / "units"
    text = old_boot_unit(m, units)
    entry_file(machine.etc).parent.mkdir(parents=True)
    entry_file(machine.etc).write_text("runner\n")

    read_only(entry_file(machine.etc).parent)
    assert cm.move_unit_now(m, units) == 1
    entry_file(machine.etc).parent.chmod(0o755)
    assert (units / cm.UNIT).read_text() == text
    assert entry_file(machine.etc).read_text() == "runner\n"
    assert fake.calls.count(["systemctl", "daemon-reload"]) == 2  # the move, then the rollback


@pytest.mark.parametrize(
    "unit",
    [
        "[Service]\nExecStart=/bin/true\n",
        # systemd ignores a comment: naming the module there runs nothing through it.
        "[Service]\n# was: /py -m runner_support.cloud_machine boot\nExecStart=/bin/true\n",
    ],
)
def test_an_unrecognized_boot_unit_is_left_alone_and_records_nothing(machine, tmp_path, unit):
    m, fake = machine()
    units = tmp_path / "units"
    units.mkdir()
    (units / cm.UNIT).write_text(unit)
    assert cm.move_unit_now(m, units) == 1
    assert not entry_file(machine.etc).exists() and fake.calls == []


def test_a_machine_with_no_boot_unit_records_nothing(machine, tmp_path):
    m, _ = machine()
    assert cm.move_unit_now(m, tmp_path / "units") == 1
    assert not entry_file(machine.etc).exists()


def test_the_move_unit_command_runs_as_root_on_the_marked_machine(machine, monkeypatch):
    m, _ = machine()
    moved = []
    monkeypatch.setattr(cm, "load", lambda: m)
    monkeypatch.setattr(cm, "move_unit_now", lambda mm: moved.append(mm) or 0)
    monkeypatch.setattr(cm.os, "geteuid", lambda: 1000)
    assert cm.main(["move-unit"]) == 2 and moved == []
    monkeypatch.setattr(cm.os, "geteuid", lambda: 0)
    assert cm.main(["move-unit"]) == 0 and moved == [m]
    monkeypatch.setattr(cm, "load", lambda: None)
    assert cm.main(["move-unit"]) == 0  # not a cloud machine: nothing to do


class Sudo:
    def __init__(self, code=0, raises=None):
        self.calls, self.code, self.raises = [], code, raises

    def __call__(self, command, **kw):
        self.calls.append((command, kw))
        if self.raises:
            raise self.raises
        return subprocess.CompletedProcess(command, self.code, "", "systemctl daemon-reload failed\n")


UNIT_ENV = {"TICO_SYSTEMD_UNIT": "tico-bot.service"}  # scripts/tico-computer install's unit runs the runner


def cloud_etc(tmp_path, unit, entry):
    etc = tmp_path / "etc"
    (etc / "tico").mkdir(parents=True)
    (etc / "systemd" / "system").mkdir(parents=True)
    (etc / "tico" / "cloud-machine.json").write_text("{}")
    (etc / "systemd" / "system" / cm.UNIT).write_text(f"[Service]\nExecStart=/py -m {unit} boot\n")
    if entry:
        (etc / "tico" / "boot-entry").write_text(entry)
    return etc


@pytest.mark.parametrize(
    "unit, entry",
    [
        ("runner.cloud_machine", "runner\n"),
        ("runner.cloud_machine", None),
        ("runner_support.cloud_machine", "runner\n"),
        ("runner_support.cloud_machine", None),
    ],
)
def test_the_runners_start_asks_root_to_move_whatever_is_still_old(tmp_path, unit, entry):
    etc, run, said = cloud_etc(tmp_path, unit, entry), Sudo(), []
    cm.move_at_start(UNIT_ENV, etc=etc, run=run, python="/py", root=tmp_path, say=said.append)
    [(command, kw)] = run.calls
    assert command == ["sudo", "-n", "/py", "-m", "runner_support.cloud_machine", "move-unit"]
    assert kw["cwd"] == str(tmp_path) and kw["timeout"] > 0


def test_the_runners_start_asks_nothing_when_all_is_moved_unsupervised_or_off_a_cloud_machine(tmp_path):
    etc, run = cloud_etc(tmp_path, "runner_support.cloud_machine", "runner_support\n"), Sudo()
    cm.move_at_start(UNIT_ENV, etc=etc, run=run, python="/py", root=tmp_path, say=print)
    etc = cloud_etc(tmp_path / "by-hand", "runner.cloud_machine", None)
    cm.move_at_start({}, etc=etc, run=run, python="/py", root=tmp_path, say=print)  # started by hand or by a test
    (etc / "tico" / "cloud-machine.json").unlink()
    (etc / "systemd" / "system" / cm.UNIT).write_text("ExecStart=/py -m runner.cloud_machine boot\n")
    cm.move_at_start(UNIT_ENV, etc=etc, run=run, python="/py", root=tmp_path, say=print)
    assert run.calls == []


@pytest.mark.parametrize(
    "run", [Sudo(code=1), Sudo(raises=subprocess.TimeoutExpired("sudo", 60)), Sudo(raises=FileNotFoundError("sudo"))]
)
def test_a_failed_move_at_the_runners_start_is_said_and_the_runner_still_starts(tmp_path, run):
    etc, said = cloud_etc(tmp_path, "runner.cloud_machine", "runner\n"), []
    cm.move_at_start(UNIT_ENV, etc=etc, run=run, python="/py", root=tmp_path, say=said.append)  # never raises
    assert any("boot unit" in line for line in said)
    assert (etc / "tico" / "boot-entry").read_text() == "runner\n"


def test_a_failed_move_is_in_the_runner_log_even_when_the_runner_execs_at_once(tmp_path):
    # The runner unit sends both streams to its log file and __main__ then execs the Rust runner: an unflushed line is
    # lost with the Python process.
    etc = cloud_etc(tmp_path, "runner.cloud_machine", "runner\n")
    log = tmp_path / "runner.log"
    script = (
        "import os, subprocess, sys\n"
        "from pathlib import Path\n"
        "from runner_support import cloud_machine as cm\n"
        "fail = lambda c, **kw: subprocess.CompletedProcess(c, 1, '', 'sudo: a password is required')\n"
        f"cm.move_at_start({UNIT_ENV!r}, etc=Path({str(etc)!r}), run=fail, python='/py', root=Path('.'))\n"
        "os.execv('/bin/true', ['true'])\n"
    )
    with log.open("w") as out:
        subprocess.run(
            [sys.executable, "-c", script],
            cwd=Path(cm.__file__).resolve().parents[1],
            stdout=out,
            stderr=out,
            timeout=60,
        )
    assert "could not move the boot unit" in log.read_text()


class Docker:
    """systemd and Docker, as `ensure_docker_slice` asks them: `ps` is what `docker ps -q` answers (None: no answer)."""

    def __init__(self, driver="systemd", ps="", restarts=(0,)):
        self.calls, self.driver, self.ps, self.restarts, self.active = [], driver, ps, list(restarts), False
        self.started = 0

    def __call__(self, command, **kw):
        self.calls.append(command)
        out, code = "", 0
        if command[:2] == ["docker", "info"]:
            out, code = (f"{self.driver}\n", 0) if self.driver else ("", 1)
        elif command[:2] == ["docker", "ps"]:
            out, code = (self.ps, 0) if self.ps is not None else ("", 1)
        elif command == ["systemctl", "is-active", cm.DOCKER_SLICE]:
            code = 0 if self.active else 3
        elif command == ["systemctl", "start", cm.DOCKER_SLICE]:
            self.active = True
        elif command == STOP:
            self.active = False
        elif command[0] == "busctl":
            out = f"t {self.started}\n"
        elif command == RESTART:
            code = self.restarts.pop(0)
            self.started = time.time_ns() // 1000
        return subprocess.CompletedProcess(command, code, out, "")


RESTART = ["systemctl", "restart", "docker.service"]
STOP = ["systemctl", "stop", "tico-docker.slice"]


def docker_machine(machine, settings=None, **kw):
    """(machine, its commands, its daemon.json) with Docker installed."""
    m, _ = machine()
    m.run, m.which = Docker(**kw), lambda name: f"/usr/bin/{name}"
    daemon = machine.etc / "docker" / "daemon.json"
    daemon.parent.mkdir()
    if settings is not None:
        daemon.write_text(settings)
    return m, m.run, daemon


def test_docker_gets_its_slice_and_keeps_its_other_settings(machine):
    kept = {"log-driver": "local", "registry-mirrors": ["https://mirror.acme.example"]}
    m, run, daemon = docker_machine(machine, json.dumps(kept))
    assert cm.ensure_docker_slice(m)
    unit = machine.etc / "systemd" / "system" / "tico-docker.slice"
    assert {"MemoryMax=28%", "MemorySwapMax=0", "TasksMax=8192"} <= set(unit.read_text().splitlines())
    assert json.loads(daemon.read_text()) == {**kept, "cgroup-parent": "tico-docker.slice"}
    assert oct(daemon.stat().st_mode & 0o777) == "0o644"
    # The slice is up before Docker comes back and puts containers in it.
    start = ["systemctl", "start", "tico-docker.slice"]
    assert run.calls.index(["systemctl", "daemon-reload"]) < run.calls.index(start) < run.calls.index(RESTART)
    run.calls.clear()
    assert cm.ensure_docker_slice(m)  # again: nothing to write, start or restart
    assert [command[:2] for command in run.calls] == [
        ["systemctl", "is-active"],
        ["docker", "info"],
        ["busctl", "get-property"],
    ]
    assert run.active


@pytest.mark.parametrize("ps", ["4f1c2d3e\n", None])
def test_docker_is_never_restarted_unless_it_says_it_runs_no_container(machine, ps):
    m, run, daemon = docker_machine(machine, ps=ps)
    for _ in range(2):  # the second time the settings are there, and Docker still has not read them
        assert not cm.ensure_docker_slice(m)
        assert json.loads(daemon.read_text()) == {"cgroup-parent": "tico-docker.slice"}  # for its next start
        assert RESTART not in run.calls
        assert not run.active, "turns and jobs keep the memory Docker does not use the slice for"
    assert any("not restarted" in line for line in machine.said)
    run.ps = ""
    assert cm.ensure_docker_slice(m)  # idle at a later start: now it reads them
    assert run.calls.count(RESTART) == 1 and run.active


def test_a_slice_that_holds_a_container_is_never_stopped(machine):
    # systemd stops everything in a slice along with it.
    m, run, _ = docker_machine(machine, ps="4f1c2d3e\n")
    cgroup = m.cgroups / "tico.slice" / "tico-docker.slice"
    cgroup.mkdir(parents=True)
    (cgroup / "cgroup.events").write_text("populated 1\nfrozen 0\n")
    cm.ensure_docker_slice(m)
    assert STOP not in run.calls
    (cgroup / "cgroup.events").write_text("populated 0\nfrozen 0\n")
    cm.ensure_docker_slice(m)
    assert STOP in run.calls


@pytest.mark.parametrize("settings", ['{"log-driver": "local",', '["local"]'])
def test_docker_settings_that_are_not_an_object_are_left_alone(machine, settings):
    m, run, daemon = docker_machine(machine, settings)
    assert not cm.ensure_docker_slice(m)
    assert daemon.read_text() == settings
    assert run.calls == []  # and no slice takes memory from turns for a Docker that is not in it


@pytest.mark.parametrize(
    "driver, settings, parent",
    [
        ("systemd", None, "tico-docker.slice"),
        ("cgroupfs", None, "/tico.slice/tico-docker.slice"),
        (None, None, "tico-docker.slice"),
        (None, '{"exec-opts": ["native.cgroupdriver=cgroupfs"]}', "/tico.slice/tico-docker.slice"),
    ],
)
def test_the_slice_is_named_the_way_dockers_cgroup_driver_takes_it(machine, driver, settings, parent):
    m, _, daemon = docker_machine(machine, settings, driver=driver)
    assert cm.ensure_docker_slice(m)
    assert json.loads(daemon.read_text())["cgroup-parent"] == parent


@pytest.mark.parametrize("settings", [None, '{"log-driver":"local"}'])
def test_a_docker_that_does_not_come_back_gets_its_old_settings_again(machine, settings):
    m, run, daemon = docker_machine(machine, settings, restarts=(1, 0))
    assert not cm.ensure_docker_slice(m)
    assert (daemon.read_text() if daemon.exists() else None) == settings
    assert run.calls.count(RESTART) == 2 and not run.active


def test_a_slice_that_does_not_start_leaves_docker_as_it_is(machine):
    m, run, daemon = docker_machine(machine)
    m.run = lambda command, **kw: subprocess.CompletedProcess(command, int(command[0] == "systemctl"), "", "")
    assert not cm.ensure_docker_slice(m)
    assert not daemon.exists()


def test_a_boot_and_a_base_set_up_dockers_slice_and_a_failure_stops_neither(machine, tmp_path):
    m, fake = machine()
    m.which = lambda name: f"/usr/bin/{name}"
    (machine.etc / "docker").mkdir()
    daemon = machine.etc / "docker" / "daemon.json"
    cm.base(
        m,
        release="0.5.7",
        sudoers=tmp_path / "sudoers",
        unit_dir=tmp_path / "units",
        apt=tmp_path / "apt",
        arch="x86_64",
    )
    assert json.loads(daemon.read_text())["cgroup-parent"] == "tico-docker.slice"
    daemon.write_text("not json")
    boat_bashrc(machine.home)
    assert cm.boot(m, {}, unit_dir=tmp_path / "units") == 0
    assert daemon.read_text() == "not json" and fake.named("enroll")


def docker_etc(tmp_path):
    """A cloud machine's etc and cgroups with Docker's limit fully in place."""
    etc, cgroups = cloud_etc(tmp_path, "runner_support.cloud_machine", "runner_support\n"), tmp_path / "cgroup"
    (etc / "docker").mkdir()
    (etc / "docker" / "daemon.json").write_text('{"cgroup-parent": "tico-docker.slice"}')
    (etc / "systemd" / "system" / "tico-docker.slice").write_text(cm.DOCKER_SLICE_TEXT)
    limit = cgroups / "tico.slice" / "tico-docker.slice" / "memory.max"
    limit.parent.mkdir(parents=True)
    limit.write_text("5872025600\n")
    return etc, cgroups, limit


def slice_at_start(tmp_path, etc, cgroups, run, env=UNIT_ENV, which=lambda name: f"/usr/bin/{name}", say=print):
    cm.ensure_docker_slice_if_needed(
        env, etc=etc, cgroups=cgroups, run=run, which=which, python="/py", root=tmp_path, say=say
    )


def test_a_runner_start_asks_root_for_dockers_slice_only_where_it_is_missing(tmp_path):
    etc, cgroups, limit = docker_etc(tmp_path)
    run = Sudo()
    slice_at_start(tmp_path, etc, cgroups, run)  # all in place
    limit.unlink()
    slice_at_start(tmp_path, etc, cgroups, run, env={})  # started by hand or by a test
    slice_at_start(tmp_path, etc, cgroups, run, which=lambda name: None)  # no Docker
    assert run.calls == []
    slice_at_start(tmp_path, etc, cgroups, run)  # not started since the reboot
    limit.write_text("max\n")
    slice_at_start(tmp_path, etc, cgroups, run)  # a cgroup Docker made itself, with no limit
    limit.write_text("5872025600\n")
    (etc / "docker" / "daemon.json").write_text("{}")
    slice_at_start(tmp_path, etc, cgroups, run)  # Docker does not use it
    command = ["sudo", "-n", "/py", "-m", "runner_support.cloud_machine", "docker-slice"]
    assert [call for call, _ in run.calls] == [command] * 3
    cm.marker_path(etc).unlink()
    slice_at_start(tmp_path, etc, cgroups, run)  # not a cloud machine
    assert len(run.calls) == 3


@pytest.mark.parametrize(
    "run", [Sudo(code=1), Sudo(raises=subprocess.TimeoutExpired("sudo", 60)), Sudo(raises=FileNotFoundError("sudo"))]
)
def test_a_runner_starts_when_dockers_slice_cannot_be_set_up(tmp_path, run):
    etc, cgroups, limit = docker_etc(tmp_path)
    limit.unlink()
    said = []
    slice_at_start(tmp_path, etc, cgroups, run, say=said.append)  # never raises
    assert any("memory limit is not set up" in line for line in said)


class Accounts:
    """The computer's users and groups (Python's `pwd` and `grp`), and the commands that change or use them."""

    def __init__(self, home):
        self.calls, self.visudo, self.sudo_works, self.useradd_works = [], 0, True, True
        self.users = {"user": (os.getuid(), os.getgid(), str(home))}
        self.groups = {"docker": (117, []), "sudo": (27, [])}
        self.etc = home.parent / "etc"

    def getpwnam(self, name):
        uid, gid, home = self.users[name]
        return pwd.struct_passwd((name, "x", uid, gid, "", home, "/bin/sh"))

    def getgrall(self):
        return [grp.struct_group((name, "x", gid, list(who))) for name, (gid, who) in self.groups.items()]

    def getgrgid(self, gid):
        return {group.gr_gid: group for group in self.getgrall()}[gid]

    def add(self, uid=990, gid=980, group="tico-job"):
        self.users["tico-job"] = (uid, gid, "/nonexistent")
        self.groups.setdefault(group, (gid, []))

    def __call__(self, command, **kw):
        self.calls.append(command)
        out, code = "", 0
        if command[0] == "useradd":
            code = 0 if self.useradd_works else 9
            if self.useradd_works:
                self.add()
        elif command[:3] == ["usermod", "-G", ""]:
            self.groups = {n: (g, [u for u in who if u != command[3]]) for n, (g, who) in self.groups.items()}
        elif command[0] == "visudo" and "tico-runner-job" in command[-1]:
            code = self.visudo
            checked = Path(command[-1])
            assert checked.parent == self.etc / "sudoers.d" and "." in checked.name  # sudo skips a name with a dot
            assert oct(checked.stat().st_mode & 0o777) == "0o440"
        elif command == ["sudo", "-n", "-l"]:
            out = self.listed()
        elif command[:3] == ["sudo", "-n", "-u"]:
            code = 0 if self.sudo_works else 1
        return subprocess.CompletedProcess(command, code, out, "")

    def listed(self):
        """`sudo -l` as Ubuntu 24.04 prints it, with the job rule only when its file is there."""
        head = "    env_reset, use_pty\n\n"
        rule = "/usr/bin/setpriv --no-new-privs --inh-caps\\=-all --ambient-caps\\=-all -- *"
        if not (self.etc / "sudoers.d" / "tico-runner-job").exists():
            return head + "    (ALL) NOPASSWD: ALL\n"
        rule = rule.replace("/usr/bin/setpriv", str(self.etc.parent / "setpriv"))
        options = "!use_pty, !pam_session, !pam_setcred, !requiretty, !syslog"
        return f"{head}    Defaults!{rule} {options}\n\n    (ALL) NOPASSWD: ALL\n    (tico-job : tico-job) NOPASSWD: {rule}\n"

    def named(self, word):
        return [c for c in self.calls if c[0] == word]


@pytest.fixture
def job_machine(machine, monkeypatch):
    """(machine, its accounts) on a prepared cloud machine. Only root can give a folder away, so its owner is recorded
    here instead; the run on a real computer is in the pull request."""
    m, _ = machine()
    accounts = Accounts(machine.home)
    m.run, m.which = accounts, lambda name: None if name == "docker" else f"/usr/bin/{name}"
    m.setpriv.write_text("")
    monkeypatch.setattr(cm, "pwd", accounts)
    monkeypatch.setattr(cm, "grp", accounts)
    owners, lstat = {}, Path.lstat

    def owned(path):
        info = lstat(path)
        uid, gid = owners.get(str(path), (info.st_uid, info.st_gid))
        return os.stat_result((*info[:4], uid, gid, *info[6:]))

    monkeypatch.setattr(cm.os, "chown", lambda path, uid, gid, **kw: owners.update({str(path): (uid, gid)}))
    monkeypatch.setattr(Path, "lstat", owned)
    marked(machine.etc, "0.6.500")
    m.home.chmod(0o755)
    return m, accounts


def mode(path):
    return oct(path.stat().st_mode & 0o7777)


def test_the_job_user_its_folder_and_its_sudo_rule_are_made_once(job_machine):
    m, accounts = job_machine
    assert cm.ensure_job_user(m)
    assert accounts.named("useradd") == [
        ["useradd", "--system", "--user-group", "--no-create-home", "--home-dir", "/nonexistent"]
        + ["--shell", "/usr/sbin/nologin", "tico-job"]
    ]
    folder = m.job_root.lstat()
    assert (folder.st_uid, folder.st_gid, mode(m.job_root)) == (990, m.gid, "0o750")
    assert mode(m.home) == "0o700"
    rule = m.etc / "sudoers.d" / "tico-runner-job"
    assert rule.read_text() == (
        f"Cmnd_Alias TICO_JOB_EXEC = {m.setpriv} --no-new-privs --inh-caps=-all --ambient-caps=-all -- *\n"
        "Defaults!TICO_JOB_EXEC !use_pty, !pam_session, !pam_setcred, !requiretty, !syslog\n"
        "user ALL=(tico-job:tico-job) NOPASSWD: TICO_JOB_EXEC\n"
    )
    assert mode(rule) == "0o440" and rule.name > cm.SUDOERS.name
    accounts.calls.clear()
    before = rule.stat().st_ino
    assert cm.ensure_job_user(m)
    assert accounts.calls == [] and rule.stat().st_ino == before


def test_a_job_user_in_dockers_group_is_taken_out_of_it(job_machine):
    m, accounts = job_machine
    accounts.add()
    accounts.groups["docker"] = (117, ["user", "tico-job"])
    assert cm.ensure_job_user(m)
    assert accounts.groups["docker"] == (117, ["user"]) and not accounts.named("useradd")


@pytest.mark.parametrize(
    "uid, gid, group",
    [(0, 980, "tico-job"), (os.getuid(), 980, "tico-job"), (990, 117, "docker"), (990, os.getgid(), "tico-job")],
)
def test_an_account_that_could_reach_more_than_a_job_may_gets_no_rule(job_machine, uid, gid, group):
    # Root, the runner itself, Docker's group and the runner's group, each as what the name tico-job already means.
    m, accounts = job_machine
    accounts.add(uid, gid, group)
    assert not cm.ensure_job_user(m)
    assert not (m.etc / "sudoers.d").exists() and not m.job_root.exists()


def test_a_job_folder_that_is_a_link_is_left_alone(job_machine, tmp_path):
    m, _ = job_machine
    target = tmp_path / "target"
    target.mkdir(mode=0o755)
    m.job_root.parent.mkdir()
    m.job_root.symlink_to(target)
    assert not cm.ensure_job_user(m)
    assert mode(target) == "0o755" and not (m.etc / "sudoers.d").exists()


def test_a_home_is_closed_only_on_a_cloud_machine_and_only_when_it_is_the_users(job_machine):
    m, _ = job_machine
    cm.marker_path(m.etc).unlink()
    assert cm.ensure_job_user(m) and mode(m.home) == "0o755"
    marked(m.etc, "0.6.500")
    cm.os.chown(m.home, 0, 0)  # closing root's folder would shut the runner out
    assert not cm.ensure_job_user(m) and mode(m.home) == "0o755"


@pytest.mark.parametrize("old", [None, "# the rule before\n"])
def test_a_rule_visudo_refuses_changes_nothing(job_machine, old):
    m, accounts = job_machine
    rules = m.etc / "sudoers.d"
    rules.mkdir()
    if old:
        (rules / "tico-runner-job").write_text(old)
    accounts.visudo = 1
    assert not cm.ensure_job_user(m)
    assert {p.name: p.read_text() for p in rules.iterdir()} == ({"tico-runner-job": old} if old else {})


@pytest.mark.parametrize("name", ["ALL", "%docker", "user ALL=(ALL) NOPASSWD:ALL #", "user\nroot", "a,b"])
def test_a_user_name_that_sudoers_reads_as_something_else_gets_no_rule(job_machine, name):
    m, accounts = job_machine
    m.user = name
    assert not cm.ensure_job_user(m)
    assert not (m.etc / "sudoers.d").exists()


def test_a_computer_without_setpriv_or_sudo_gets_no_job_user(job_machine):
    m, accounts = job_machine
    m.which = lambda name: None
    assert cm.ensure_job_user(m)
    m.which = lambda name: f"/usr/bin/{name}"
    m.setpriv.unlink()
    assert cm.ensure_job_user(m)
    assert accounts.calls == [] and mode(m.home) == "0o755"


def test_a_boot_makes_the_job_user_and_goes_on_without_it(job_machine, tmp_path):
    m, accounts = job_machine
    assert cm.boot(m, {}, unit_dir=tmp_path / "units") == 0
    assert accounts.named("useradd") and (m.etc / "sudoers.d" / "tico-runner-job").exists()
    del accounts.users["tico-job"]
    accounts.useradd_works = False
    assert cm.boot(m, {}, unit_dir=tmp_path / "units") == 0


def test_a_base_makes_the_job_user_and_leaves_the_home_for_the_first_boot(machine, job_machine, tmp_path):
    m, accounts = job_machine
    cm.marker_path(m.etc).unlink()
    where = {"sudoers": tmp_path / "sudoers", "unit_dir": tmp_path / "units", "apt": tmp_path / "apt"}
    cm.base(m, release="0.6.500", arch="x86_64", **where)
    assert accounts.named("useradd") and mode(m.home) == "0o755"


def job_user_at_start(m, env=UNIT_ENV, which=lambda name: f"/usr/bin/{name}", run=None, say=print):
    cm.ensure_job_user_if_needed(
        env,
        etc=m.etc,
        run=run or m.run,
        which=which,
        python="/py",
        root=m.root,
        say=say,
        job_root=m.job_root,
        setpriv=m.setpriv,
    )


def test_a_runner_start_asks_root_for_the_job_user_only_where_something_is_missing(job_machine):
    m, accounts = job_machine
    helper = ["sudo", "-n", "/py", "-m", "runner_support.cloud_machine", "job-user"]

    def asked(**kw):
        accounts.calls.clear()
        job_user_at_start(m, **kw)
        return helper in accounts.calls

    assert asked()  # nothing there yet
    assert not asked(env={}) and not asked(which=lambda name: None)  # started by hand; no sudo
    assert cm.ensure_job_user(m)
    assert not asked()
    probe = [str(m.setpriv), "--no-new-privs", "--inh-caps=-all", "--ambient-caps=-all", "--", "/usr/bin/true"]
    assert accounts.calls == [
        ["sudo", "-n", "-l"],
        ["sudo", "-n", "-u", "tico-job", "-g", "tico-job", "--", *probe],
    ]
    m.home.chmod(0o755)
    assert asked() and cm.ensure_job_user(m) and not asked()
    m.job_root.chmod(0o755)
    assert asked() and cm.ensure_job_user(m) and not asked()
    accounts.groups["docker"] = (117, ["tico-job"])
    assert asked() and cm.ensure_job_user(m) and not asked()
    # The runner's own rule still lets it run commands as the job user, but with a terminal and a PAM session.
    (m.etc / "sudoers.d" / "tico-runner-job").unlink()
    assert asked() and cm.ensure_job_user(m) and not asked()
    accounts.sudo_works = False
    assert asked()
    cm.marker_path(m.etc).unlink()
    assert not asked() and accounts.calls == []  # not a cloud machine


@pytest.mark.parametrize(
    "run", [Sudo(code=1), Sudo(raises=subprocess.TimeoutExpired("sudo", 60)), Sudo(raises=FileNotFoundError("sudo"))]
)
def test_a_runner_starts_when_the_job_user_cannot_be_set_up(job_machine, run):
    m, accounts = job_machine
    said = []
    job_user_at_start(m, run=run, say=said.append)  # never raises
    accounts.users.clear()
    job_user_at_start(m, run=run, say=said.append)  # nor when the marker names a user this computer does not have
    assert sum("user for jobs is not set up" in line for line in said) == 2


def marked(etc, release):
    (etc / "tico").mkdir(exist_ok=True)
    cm.marker_path(etc).write_text(json.dumps({"user": "user", "root": "/home/user/tico", "release": release}))


def boat_release(home, release):
    with (home / ".bashrc").open("a") as handle:
        handle.write(f"export TICO_RUNNER_RELEASE={release}\n")


def test_the_release_hq_was_asked_for_moves_an_older_image_before_it_enrolls_without_asking_the_hub(
    machine, monkeypatch
):
    hub = Healthz({"release": "0.6.64"})
    monkeypatch.setattr("urllib.request.urlopen", hub)
    marked(machine.etc, "0.6.470")
    m, fake = machine()
    boat_bashrc(machine.home)
    boat_release(machine.home, "0.6.490")
    assert cm.boot(m, {}) == 0
    (update,) = fake.named("--state-dir")
    assert update[update.index("--version") + 1] == "0.6.490" and hub.urls == []
    names = [" ".join(c) for c in fake.calls]
    assert names.index(" ".join(update)) < next(i for i, c in enumerate(names) if " enroll " in f" {c} ")
    assert any("on release 0.6.490" in line for line in machine.said)


@pytest.mark.parametrize("asked", ["0.6.470", "0.6.469", "0.5.999"])
def test_an_image_already_on_or_past_the_asked_release_is_not_moved(machine, monkeypatch, asked):
    hub = Healthz({"release": "0.6.490"})
    monkeypatch.setattr("urllib.request.urlopen", hub)
    marked(machine.etc, "0.6.470")
    m, fake = machine()
    boat_bashrc(machine.home)
    boat_release(machine.home, asked)
    assert cm.boot(m, {}) == 0
    assert not fake.named("--state-dir") and hub.urls == [] and fake.named("enroll") and fake.named("install")


@pytest.mark.parametrize("asked", ["0.6.490-rc.1", "v0.6.490", "main", "0.6.490;reboot", ""])
def test_an_asked_release_that_is_not_plain_falls_back_to_the_hubs(machine, monkeypatch, asked):
    monkeypatch.setattr("urllib.request.urlopen", Healthz({"release": "0.6.64"}))
    marked(machine.etc, "0.6.10")
    m, fake = machine()
    boat_bashrc(machine.home)
    boat_release(machine.home, asked)
    assert cm.boot(m, {}) == 0
    (update,) = fake.named("--state-dir")
    assert update[update.index("--version") + 1] == "0.6.64"


@pytest.mark.parametrize("failure", [subprocess.TimeoutExpired(["git"], 600), OSError("no network")])
def test_an_update_that_cannot_run_still_enrolls_on_the_images_release(machine, failure):
    marked(machine.etc, "0.6.470")
    m, fake = machine()

    def run(command, **kw):
        if "runner_support.release_update" in command:
            raise failure
        return fake(command, **kw)

    m.run = run
    boat_bashrc(machine.home)
    boat_release(machine.home, "0.6.490")
    assert cm.boot(m, {}) == 0
    assert fake.named("enroll") and fake.named("install")
    assert any("could not move to release 0.6.490" in line for line in machine.said)


def test_the_asked_release_is_read_from_the_service_environment_first():
    assert cm.boot_release({cm.RELEASE: " 0.7.1 "}, []) == "0.7.1"
    assert cm.boot_release({}, []) == ""


# -- a sandbox without systemd ----------------------------------------------------------------------------------------


@pytest.fixture
def sandbox(machine):
    m, fake = machine()
    return cm.Sandbox(**vars(m)), fake


class Runners:
    """Stands in for the runner's starts: each runs for `seconds` and ends with its code, or is told to stop."""

    def __init__(self, *ends, stop_in=None):
        self.ends, self.stop_in, self.now, self.envs, self.signals = list(ends), stop_in, 0.0, [], []

    def __call__(self, command, cwd, env):
        assert command[1:] == ["-m", "runner_support", "run"]
        self.envs.append(env)
        return self

    def poll(self):
        return None

    def send_signal(self, number):
        self.signals.append(number)

    def wait(self):
        if self.stop_in == len(self.envs):
            os.kill(os.getpid(), signal.SIGTERM)
        code, seconds = self.ends.pop(0)
        self.now += seconds
        return code

    def clock(self):
        return self.now


def test_a_sandbox_enrolls_as_its_own_user_and_never_hands_the_code_to_the_runner(sandbox, machine):
    m, fake = sandbox
    boat_bashrc(machine.home)
    given = []
    environ = {"TICO_ENROLL_TOKEN": CODE, "TICO_HUB_URL": HUB, "TICO_IDLE_EXIT_SECS": "300", "PATH": "/usr/bin"}
    assert cm.sandbox(m, environ, run=lambda m, env: given.append(env) or 0) == 0
    assert m.config.exists() and len(fake.named("enroll")) == 1
    assert not fake.named("runuser") and not fake.named("systemctl") and not fake.named("install")
    assert not any(CODE in " ".join(c) for c in fake.calls)
    assert CODE not in (machine.home / ".bashrc").read_text()
    (env,) = given
    assert CODE not in env.values() and env["TICO_IDLE_EXIT_SECS"] == "300"
    assert env["TICO_SUPERVISED"] == "1" and env["TICO_RESTART_EXIT_CODE"] == str(cm.RESTART_CODE)
    # Awake again with the same disk: no second enroll.
    assert cm.sandbox(m, environ, run=lambda m, env: 0) == 0
    assert len(fake.named("enroll")) == 1


def test_a_sandbox_that_cannot_enroll_never_starts_a_runner(sandbox):
    m, _ = sandbox

    def never(m, env):
        raise AssertionError("the runner started")

    assert cm.sandbox(m, {}, run=never) == 1


def test_the_supervisor_restarts_an_updated_runner_and_ends_with_an_idle_one(sandbox):
    m, _ = sandbox
    runners = Runners((cm.RESTART_CODE, 600), (-9, 600), (0, 600))
    waited = []
    m.say = waited.append
    assert cm.supervise(m, {"TICO_IDLE_EXIT_SECS": "300"}, start=runners, clock=runners.clock) == 0
    assert len(runners.envs) == 3
    assert [line for line in waited if "again" in line] == ["the runner ended (-9); starting it again in 1 s"]


def test_stopping_the_supervisor_stops_the_runner_and_starts_no_other(sandbox):
    m, _ = sandbox
    before = signal.getsignal(signal.SIGTERM)
    # Without an idle time a clean exit is not a sleep: the runner starts again, and the second one is stopped.
    runners = Runners((0, 600), (cm.RESTART_CODE, 600), stop_in=2)
    assert cm.supervise(m, {}, start=runners, clock=runners.clock) == 0
    assert len(runners.envs) == 2 and runners.signals == [signal.SIGTERM]
    assert signal.getsignal(signal.SIGTERM) is before
