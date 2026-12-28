"""Which Rust runner binary fits this checkout, and the release assets one is downloaded from.

Shared by the runner's start shim (runner_support/engine.py, which also downloads and builds one), `tico task
worktree` (clients/commands/task_work.py) and the screen relay download (backend/screen_binary.py).

A binary fits a checkout when its `--version` is the checkout's RUNNER_VERSION and its `--build-id` is the checkout's
source fingerprint (`source_id`, stamped in by runner-rs/build.rs).
"""

import hashlib
import os
import platform
import re
import subprocess
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FETCH_TIMEOUT_S = 30
# The protocol version's one home; scripts/tico-computer reads it from the same line.
VERSION_FILE = Path("runner_support") / "version.py"
RELEASE_TAG = re.compile(r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?$")


def ask(binary, flag):
    """The last word `binary flag` prints, or "" when it fails (a binary from before --build-id fails)."""
    try:
        out = subprocess.run(
            [str(binary), flag], capture_output=True, text=True, timeout=10, stdin=subprocess.DEVNULL, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    words = out.stdout.split() if out.returncode == 0 else []
    return words[-1] if words else ""


def version_of(binary):
    return ask(binary, "--version")


def runner_version(root=ROOT):
    """The checkout's RUNNER_VERSION, read from its runner_support/version.py line, or "" when it has none."""
    try:
        found = re.search(r'^RUNNER_VERSION = "([^"]+)"$', (Path(root) / VERSION_FILE).read_text(), re.M)
    except OSError:
        return ""
    return found.group(1) if found else ""


def source_id(root):
    """The source fingerprint runner-rs/build.rs stamps into the binary, or "" when this tree has no runner-rs:
    the first 16 hex digits of the SHA-256 of `path \\0 length \\0 bytes` for every file of runner-rs/build.rs,
    Cargo.toml, Cargo.lock, runner-rs/src/** and runner-rs/harnesses/*.toml, sorted by path from `root`."""
    root = Path(root)
    if not (root / "runner-rs" / "src").is_dir():
        return ""
    paths = [root / "runner-rs" / name for name in ("build.rs", "Cargo.toml", "Cargo.lock")]
    paths += [p for p in (root / "runner-rs" / "src").rglob("*")]
    paths += list((root / "runner-rs" / "harnesses").glob("*.toml"))
    digest = hashlib.sha256()
    for name, path in sorted((p.relative_to(root).as_posix(), p) for p in paths if p.is_file()):
        data = path.read_bytes()
        digest.update(f"{name}\0{len(data)}\0".encode())
        digest.update(data)
    return digest.hexdigest()[:16]


def current(binary, root, version=None):
    """Why `binary` cannot run checkout `root`, or "" when it can. `version` is the checkout's RUNNER_VERSION (read
    from `root` when not given). The fingerprint applies to $TICO_RUNNER_BIN too: the image builds it from the tree
    it ships, so there it always matches."""
    if not binary.is_file() or not os.access(binary, os.X_OK):
        return f"{binary} is missing"
    version = runner_version(root) if version is None else version
    found = version_of(binary)
    if not found or found != version:  # a probe that failed matches no version, not even an unreadable one
        return f"{binary} is version {found or 'unknown'}, this checkout is {version or 'unknown'}"
    wanted = source_id(root)
    if wanted and ask(binary, "--build-id") != wanted:
        return f"{binary} was built from other runner-rs sources"
    return ""


def asset(system=sys.platform, machine=None):
    """This computer's release asset name ("tico-runner-macos-arm64.gz"), or "" when no release builds one."""
    name = {"darwin": "macos", "linux": "linux"}.get(system)
    arch = {"arm64": "arm64", "aarch64": "arm64", "x86_64": "x86_64", "amd64": "x86_64"}.get(
        (machine or platform.machine()).lower()
    )
    return f"tico-runner-{name}-{arch}.gz" if name and arch else ""


def dist(root):
    """Where a downloaded binary for this tree lives: one folder per source fingerprint, so a rollback finds its own."""
    return Path(root) / "runner-rs" / "target" / "dist" / (source_id(root) or "none") / "tico-runner"


def candidates(env, root):
    given = str(env.get("TICO_RUNNER_BIN") or "").strip()
    return [
        *([Path(given)] if given else []),
        Path(root) / "runner-rs" / "target" / "release" / "tico-runner",
        dist(root),
    ]


def ready(env, root, version=None):
    """The first candidate that fits checkout `root`, or None."""
    return next((binary for binary in candidates(env, root) if not current(binary, root, version)), None)


def download(url, limit):
    """The bytes at `url`; ValueError when there are more than `limit`."""
    with urllib.request.urlopen(url, timeout=FETCH_TIMEOUT_S) as reply:
        data = reply.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"{url} is larger than {limit} bytes")
    return data


def checkout_release(root=ROOT, run=subprocess.run):
    """The release tag HEAD is exactly on ("0.3.0"), or "" for anything else (main, a branch)."""
    try:
        done = run(
            ["git", "-C", str(root), "describe", "--tags", "--exact-match", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
            stdin=subprocess.DEVNULL,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"},
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    tag = done.stdout.strip().lstrip("v")
    return tag if not done.returncode and RELEASE_TAG.match(tag) else ""
