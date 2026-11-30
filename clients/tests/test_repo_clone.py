"""clients/repo_clone.py: `tico bot copy`'s read-only clone of a bot's GitHub repository."""

import base64
import os
import subprocess

from clients import repo_clone

TOKEN = "ghs_ReadTokenForTheCopy0123456789"


def git(*argv, cwd):
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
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


def test_a_repository_with_history_is_cloned(tmp_path):
    into = tmp_path / "copy" / "bot-scribe"
    env = {**os.environ, **repo_clone.environment(TOKEN)}
    assert repo_clone.clone_repository(into, "Acme/bot-scribe", env, url=published(tmp_path)) == ("cloned", "")
    assert (into / "bot.yaml").read_text() == "name: scribe\n"


def test_an_empty_repository_is_no_checkout_and_leaves_nothing(tmp_path):
    into = tmp_path / "bot-scribe"
    state, detail = repo_clone.clone_repository(into, "Acme/bot-scribe", url=published(tmp_path, with_history=False))
    assert state == "failed" and "Acme/bot-scribe is empty" in detail and not into.exists()


def test_a_folder_with_files_is_left_as_it_is(tmp_path):
    into = tmp_path / "bot-scribe"
    into.mkdir()
    (into / "notes.md").write_text("mine\n")
    state, detail = repo_clone.clone_repository(into, "Acme/bot-scribe", url=published(tmp_path))
    assert state == "failed" and "not an empty folder" in detail and (into / "notes.md").read_text() == "mine\n"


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


def test_a_failure_says_why_without_the_token(tmp_path):
    env = {**os.environ, **repo_clone.environment(TOKEN)}
    state, detail = repo_clone.clone_repository(
        tmp_path / "bot-scribe", "Acme/bot-scribe", env, url="file://" + str(tmp_path / "missing")
    )
    assert state == "failed" and detail and TOKEN not in detail and not (tmp_path / "bot-scribe").exists()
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


def test_the_credential_shapes_are_the_runners():
    from runner_support import redact

    def shapes(pairs):
        return [(p.pattern, p.flags, r.replace(m, "MASK")) for (p, r), m in pairs]

    ours = zip(repo_clone.CREDENTIAL_SHAPES, [repo_clone.MASK] * len(repo_clone.CREDENTIAL_SHAPES))
    google = [s for s in redact._CREDENTIAL_SHAPES if "ya29" in s[0].pattern]
    theirs = [s for s in redact._CREDENTIAL_SHAPES if s not in google]  # no Google token reaches a GitHub clone
    assert shapes(ours) == shapes(zip(theirs, [redact.MASK] * len(theirs)))
