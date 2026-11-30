"""A bot's GitHub repository cloned onto this computer with a scoped token (`tico bot copy`, clients/botcopy.py).

Git here reads no global or system config, runs no hooks and gets only the settings a clone needs, so neither this
computer's git settings nor the cloned repository can reroute the token or run code; the token never appears in what
a failure says. The runner clones a placed bot's own repository itself (runner-rs/src/fetchrepo.rs), the same way.
"""

import base64
import os
import re
import shutil
import subprocess
from pathlib import Path
from urllib.parse import quote, quote_plus

# The leading empty value clears helpers inherited from the machine's git config for github.com,
# so a stale keychain entry cannot win over the scoped token.
KEY = "credential.https://github.com.helper"
# A fixed token, for when the runner's registration file is not known (tests, embedding).
STATIC_HELPER = "!f() { echo username=x-access-token; echo \"password=$GH_TOKEN\"; }; f"
# What git may keep from this process's environment: where it runs, the network and certificates, the locale.
KEPT = (
    "HOME", "PATH", "USER", "LOGNAME", "TMPDIR", "TMP", "TEMP", "LANG", "TZ", "SSL_CERT_FILE", "SSL_CERT_DIR",
    "GIT_SSL_CAINFO", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY",
    "https_proxy", "http_proxy", "no_proxy",
)  # fmt: skip
GIT = ["git", "--no-optional-locks", "-c", "core.hooksPath=" + os.devnull, "-c", "core.fsmonitor=false"]
NOISE = re.compile(
    r"^(?:hint:|cloning into|remote: (?:enumerating|counting|compressing|total)|receiving objects|"
    r"resolving deltas|updating files|checking out files|warning: clone succeeded)",
    re.I,
)
MASK = "***"
# Anything shaped like a credential, masked whoever's it is: the shapes runner_support/redact.py masks in git output.
CREDENTIAL_SHAPES = [
    (re.compile(r"([a-z][a-z0-9+.-]*://)[^/\s@'\"]+@", re.I), r"\1" + MASK + "@"),
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9._-]{16,}|github_pat_[A-Za-z0-9_]{16,})"), MASK),
    (re.compile(r"\b((?:proxy-)?authorization\s*:\s*)(?:(?:basic|bearer|token)\s+)?\S+", re.I), r"\1" + MASK),
    (re.compile(r"\b(basic|bearer)\s+[A-Za-z0-9+/._~-]{8,}=*", re.I), r"\1 " + MASK),
    (re.compile(r"\b(password|oauth_refresh_token|access_token|token)\s*=\s*\S+", re.I), r"\1=" + MASK),
]


def environment(token, helper=STATIC_HELPER):
    """The git settings that hand `token` to github.com and to nothing else."""
    return {
        "GH_TOKEN": token,
        "GITHUB_TOKEN": token,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_COUNT": "3",
        "GIT_CONFIG_KEY_0": KEY,
        "GIT_CONFIG_VALUE_0": "",
        "GIT_CONFIG_KEY_1": KEY,
        "GIT_CONFIG_VALUE_1": helper,
        "GIT_CONFIG_KEY_2": "credential.https://github.com.useHttpPath",
        "GIT_CONFIG_VALUE_2": "true",
    }


CREDENTIALS = ("GH_TOKEN", "GITHUB_TOKEN", "GIT_CONFIG_COUNT")


def git_environment(source):
    """`source` cut to what a clone needs: the kept settings, its token and helper settings, no git config files."""
    env = {k: v for k, v in source.items() if k in KEPT or k.startswith("LC_")}
    env.update({k: v for k, v in source.items() if k in CREDENTIALS})
    env.update({k: v for k, v in source.items() if k.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))})
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    env.update(GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
    return env


def forms(secret):
    """`secret` as git or curl may write it: itself, URL-quoted, and base64 (alone or in a Basic `user:secret`)."""
    found = {secret, quote(secret, safe=""), quote_plus(secret)}
    for raw in (secret, "x-access-token:" + secret):
        for encode in (base64.b64encode, base64.urlsafe_b64encode):
            text = encode(raw.encode()).decode()
            found |= {text, text.rstrip("=")}
    return found


def scrub(text, secrets=()):
    """`text` with every form of `secrets` and anything shaped like a credential masked. Fails closed."""
    try:
        known = {form for s in secrets if s and len(s) >= 8 for form in forms(s)}
        for form in sorted(known, key=len, reverse=True):
            text = text.replace(form, MASK)
        for pattern, replacement in CREDENTIAL_SHAPES:
            text = pattern.sub(replacement, text)
        return text
    except Exception:  # noqa: BLE001 - a scrub that fails shows nothing of the text rather than all of it
        return "[redacted: error]"


def failure(output, secrets=(), limit=240):
    """Why git failed, in its own last few meaningful lines, with `secrets` and credential shapes masked."""
    # Scrubbed whole, before anything is cut: a token cut in half no longer looks like one.
    text = scrub(str(output or "").replace("\r", "\n"), secrets)
    lines = list(dict.fromkeys(" ".join(raw.split()) for raw in text.splitlines()))
    reasons = [line for line in lines if line and not NOISE.match(line)]
    said = " / ".join(line[:200] for line in reasons[-3:])
    return said if len(said) <= limit else said[: limit - 1].rstrip() + "…"


def clone_repository(path, repository, env=None, url=None, timeout=180, run=subprocess.run):
    """Clone GitHub's `repository` (`owner/name`, or `url`) into `path`, a missing or empty folder outside the Tico
    installation; anything already there is left as it is. `env` carries the token (`environment`). Returns
    (state, detail): `cloned`, or `failed` with why. `run` runs git (tests pass a stand-in)."""
    path = Path(path)
    from clients.repo_safety import outside_installation

    try:
        outside_installation(path)
    except ValueError as exc:
        return "failed", str(exc)
    if path.exists() and (not path.is_dir() or any(path.iterdir())):
        return "failed", f"{path.name} already exists here and is not an empty folder; left as it is"
    fresh = not path.exists() or not any(path.iterdir())  # nothing in it is anyone's yet
    source = dict(os.environ if env is None else env)
    env = git_environment(source)
    try:
        done = run(
            [*GIT, "clone", "--quiet", url or f"https://github.com/{repository}.git", str(path)],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            env=env,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        discard_partial(path, fresh)
        return (
            "failed",
            f"git clone timed out after {timeout} seconds; a large repository or a slow network needs longer",
        )
    except (OSError, subprocess.SubprocessError) as exc:
        discard_partial(path, fresh)
        return "failed", type(exc).__name__
    if done.returncode == 0:
        if empty_clone(path, env, run):
            discard_partial(path, fresh)
            return "failed", (
                f"GitHub's {repository} is empty: the computer that built the bot has not published its "
                "history yet; it is cloned once it has"
            )
        return "cloned", ""
    discard_partial(path, fresh)
    secrets = [source.get("GH_TOKEN", ""), source.get("GITHUB_TOKEN", "")]
    text = failure(done.stderr or done.stdout, secrets) or f"exit {done.returncode}"
    if any(word in text for word in ("uthentication", "403", "Permission to", "denied to")):
        return "failed", f"GitHub refused the bot's token: {text}"
    if "not found" in text.lower():
        return "failed", f"GitHub has no repository {repository} that this token can see: {text}"
    return "failed", text


def empty_clone(path, env=None, run=subprocess.run):
    """Whether `path` holds only a clone of a repository with no commits: what `git clone` leaves (and calls a
    success) when GitHub's repository is still empty. Nothing in it is anyone's work, so it is not a checkout."""
    path = Path(path)
    env = git_environment(dict(os.environ if env is None else env))
    for key in [k for k in env if k in CREDENTIALS or k.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))]:
        del env[key]  # these checks read the local clone only: no token, no helper
    git = [*GIT, "-c", "safe.directory=" + str(path), "-C", str(path)]
    try:
        if not (path / ".git").is_dir() or any(entry.name != ".git" for entry in path.iterdir()):
            return False
        head = run(
            [*git, "rev-parse", "--verify", "--quiet", "HEAD"],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            env=env,
            timeout=10,
            check=False,
        )
        refs = run(
            [*git, "for-each-ref", "--count=1"],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            env=env,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return head.returncode != 0 and refs.returncode == 0 and not refs.stdout.strip()


def discard_partial(path, fresh):
    """Remove what a failed clone left in a folder that did not exist before it: otherwise every later try finds
    a folder that "already exists and is not empty" and the copy never arrives."""
    path = Path(path)
    if fresh and path.is_dir() and not path.is_symlink():
        shutil.rmtree(path, ignore_errors=True)
