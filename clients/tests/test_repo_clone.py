"""clients/repo_clone.py: `tico bot copy`'s read-only clone of a bot's GitHub repository."""

import base64
import os
import subprocess

import pytest
from pathlib import Path

from clients import repo_clone

TOKEN = "ghs_ReadTokenForTheCopy0123456789"


def git(*argv, cwd):
    # Nothing inherited may point git at another repository, index or object store than `cwd`'s.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    subprocess.run(["git", *argv], cwd=cwd, env=env, check=True, capture_output=True)


def published(tmp_path, with_history=True):
    origin = tmp_path / "origin"
    origin.mkdir()
    git("init", "-q", "-b", "main", cwd=origin)
    if with_history:
        (origin / "bot.yaml").write_text("name: scribe\n")
        git("add", ".", cwd=origin)
        git("-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "-qm", "one", cwd=origin)
    return "file://" + str(origin)


@pytest.mark.slow  # real git
def test_a_repository_with_history_is_cloned(tmp_path):
    into = tmp_path / "copy" / "bot-scribe"
    env = {**os.environ, **repo_clone.environment(TOKEN)}
    assert repo_clone.clone_repository(into, "Acme/bot-scribe", env, url=published(tmp_path)) == ("cloned", "")
    assert (into / "bot.yaml").read_text() == "name: scribe\n"


@pytest.mark.slow  # real git
def test_an_empty_repository_is_no_checkout_and_leaves_nothing(tmp_path):
    into = tmp_path / "bot-scribe"
    state, detail = repo_clone.clone_repository(into, "Acme/bot-scribe", url=published(tmp_path, with_history=False))
    assert state == "failed" and "Acme/bot-scribe is empty" in detail and not into.exists()


def test_a_folder_with_files_is_left_as_it_is(tmp_path):
    into = tmp_path / "bot-scribe"
    into.mkdir()
    (into / "notes.md").write_text("mine\n")
    state, detail = repo_clone.clone_repository(into, "Acme/bot-scribe", url="file://" + str(tmp_path / "none"))
    assert state == "failed" and "not an empty folder" in detail and (into / "notes.md").read_text() == "mine\n"


@pytest.mark.slow  # real git
def test_the_computers_git_config_and_hooks_do_not_run(tmp_path):
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    ran = tmp_path / "hook-ran"
    (hooks / "post-checkout").write_text(f"#!/bin/sh\ntouch '{ran}'\n")
    (hooks / "post-checkout").chmod(0o755)
    config = tmp_path / "gitconfig"
    config.write_text(f"[core]\n\thooksPath = {hooks}\n")
    env = {**os.environ, "GIT_CONFIG_GLOBAL": str(config), **repo_clone.environment(TOKEN)}
    url = published(tmp_path)
    assert repo_clone.clone_repository(tmp_path / "bot-scribe", "Acme/bot-scribe", env, url=url)[0] == "cloned"
    assert not ran.exists()


@pytest.mark.slow  # real git
def test_a_failed_clone_says_why_without_the_token_and_leaves_nothing(tmp_path):
    env = {**os.environ, **repo_clone.environment(TOKEN)}
    state, detail = repo_clone.clone_repository(
        tmp_path / "bot-scribe", "Acme/bot-scribe", env, url="file://" + str(tmp_path / "missing")
    )
    assert state == "failed" and detail and TOKEN not in detail and not (tmp_path / "bot-scribe").exists()


def test_a_failure_says_why_without_the_token():
    said = repo_clone.failure(
        f"Cloning into 'x'...\nremote: Invalid username or token {TOKEN}\n"
        "fatal: Authentication failed for 'https://x-access-token:ghs_other@github.com/Acme/bot-scribe.git/'\n",
        [TOKEN],
    )
    assert TOKEN not in said and "ghs_other" not in said
    assert said.startswith("remote: Invalid username or token ***") and "Authentication failed" in said


def test_an_authorization_header_in_a_failure_is_masked():
    basic = base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()
    said = repo_clone.failure(
        f"fatal: unable to access: Authorization: Basic {basic}\n"
        f"error: RPC failed; curl 22 The requested URL returned error: 401 (basic {basic})\n"
        f"error: header was Proxy-Authorization: Bearer {TOKEN[::-1]}\n",
        [TOKEN],
    )
    assert basic not in said and TOKEN[::-1] not in said and "x-access-token" not in said
    assert "Authorization: ***" in said and "error: 401" in said


class FakeGit:
    """Stands in for git: `clone` makes the folder (with a file unless `empty`) or fails as told; the empty-repository
    probes answer as git does for an empty clone. Records each command's arguments and environment."""

    def __init__(self, empty=False, code=0, stderr="", raises=None, partial=False):
        self.empty, self.code, self.stderr, self.raises, self.calls = empty, code, stderr, raises, []
        self.partial = partial  # `raises` comes after the clone has written part of its .git

    def __call__(self, argv, **kw):
        self.calls.append((argv, kw["env"]))
        if self.raises:
            if self.partial:
                (Path(argv[-1]) / ".git" / "objects").mkdir(parents=True)
            raise self.raises
        if "clone" in argv:
            if self.code == 0:
                target = Path(argv[-1])
                (target / ".git").mkdir(parents=True)
                if not self.empty:
                    (target / "bot.yaml").write_text("name: scribe\n")
            return subprocess.CompletedProcess(argv, self.code, "", self.stderr)
        if "rev-parse" in argv:
            return subprocess.CompletedProcess(argv, 1 if self.empty else 0, "", "")
        return subprocess.CompletedProcess(argv, 0, "", "")


def clone(tmp_path, fake, env=None):
    env = {"PATH": "/usr/bin", "GIT_DIR": "/elsewhere", "AWS_SECRET_ACCESS_KEY": "aws", **repo_clone.environment(TOKEN)}
    return repo_clone.clone_repository(tmp_path / "bot-scribe", "Acme/bot-scribe", env, run=fake)


def test_git_gets_the_token_and_nothing_that_points_it_elsewhere(tmp_path):
    fake = FakeGit()
    assert clone(tmp_path, fake) == ("cloned", "")
    argv, env = fake.calls[0]
    assert argv[-2:] == ["https://github.com/Acme/bot-scribe.git", str(tmp_path / "bot-scribe")]
    assert "core.fsmonitor=false" in argv and any(a.startswith("core.hooksPath=") for a in argv)
    assert env["GH_TOKEN"] == TOKEN and env["GIT_CONFIG_GLOBAL"] == os.devnull and env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert "GIT_DIR" not in env and "AWS_SECRET_ACCESS_KEY" not in env and env["PATH"] == "/usr/bin"


def test_a_clone_of_an_empty_repository_is_removed(tmp_path):
    state, detail = clone(tmp_path, FakeGit(empty=True))
    assert state == "failed" and "Acme/bot-scribe is empty" in detail and not (tmp_path / "bot-scribe").exists()


def test_the_local_empty_repository_checks_never_see_the_token(tmp_path):
    fake = FakeGit(empty=True)
    clone(tmp_path, fake)
    probes = [env for argv, env in fake.calls if "clone" not in argv]
    assert probes and all(TOKEN not in env.values() and "GIT_CONFIG_COUNT" not in env for env in probes)
    assert all(not key.startswith("GIT_CONFIG_KEY_") for env in probes for key in env)


def test_a_refused_token_or_a_missing_repository_says_so_without_the_token(tmp_path):
    refused = FakeGit(
        code=128, stderr=f"remote: Invalid token {TOKEN}\nfatal: Authentication failed for 'https://github.com/'\n"
    )
    state, detail = clone(tmp_path, refused)
    assert state == "failed" and detail.startswith("GitHub refused the bot's token") and TOKEN not in detail
    state, detail = clone(tmp_path, FakeGit(code=128, stderr="remote: Repository not found.\n"))
    assert detail.startswith("GitHub has no repository Acme/bot-scribe that this token can see")
    assert clone(tmp_path, FakeGit(code=1, stderr="fatal: early EOF\n")) == ("failed", "fatal: early EOF")
    assert clone(tmp_path, FakeGit(code=1)) == ("failed", "exit 1")


def test_a_clone_that_times_out_or_cannot_start_leaves_nothing(tmp_path):
    state, detail = clone(tmp_path, FakeGit(raises=subprocess.TimeoutExpired("git", 180), partial=True))
    assert state == "failed" and "timed out after 180 seconds" in detail and not (tmp_path / "bot-scribe").exists()
    assert clone(tmp_path, FakeGit(raises=FileNotFoundError())) == ("failed", "FileNotFoundError")
    assert clone(tmp_path, FakeGit()) == ("cloned", "")  # the next try finds an empty place again


def test_a_folder_inside_the_tico_installation_is_never_cloned_into(tmp_path):
    from clients import runner_binary

    fake = FakeGit()
    state, _ = repo_clone.clone_repository(runner_binary.ROOT / "bot-scribe-x", "Acme/bot-scribe", run=fake)
    assert state == "failed" and fake.calls == []
