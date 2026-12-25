"""Thin-pack shrinking in scripts/pre_push_remote.py when git pack-objects misses a preferred base."""

import base64
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import pre_push_remote  # noqa: E402 - script lives under scripts/

GIT_ENV = {
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_TERMINAL_PROMPT": "0",
}


def _git(cwd, *args, inp=None):
    inherited = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        input=inp,
        env={**inherited, **GIT_ENV},
        capture_output=True,
        check=True,
    )


def _init_repo_with_large_edit(tmp_path):
    """Create origin + dev repos with a large (>180 KB, >64 KB base64) file modified across two commits."""
    origin = tmp_path / "origin.git"
    dev = tmp_path / "dev"
    _git(tmp_path, "init", "-q", "--bare", str(origin))
    _git(tmp_path, "clone", "-q", str(origin), str(dev))
    # Build >220 KB of distinct lines so an undelta'd blob exceeds the 64 KB base64 dispatch limit.
    lines = [
        f"def handler_{i:05d}(ctx, payload_{i * 2654435761 & 0xFFFFFFFF:08x}): return {i * 1000003}\n"
        for i in range(4000)
    ]
    big = dev / "big_module.py"
    big.write_text("".join(lines))
    _git(dev, "add", "big_module.py")
    _git(dev, "commit", "-q", "-m", "base")
    _git(dev, "push", "-q", "origin", "HEAD:main")
    base = _git(dev, "rev-parse", "HEAD").stdout.decode().strip()

    # Two commits editing lines across >64 KB offsets (exercises copy chunking at 0x10000 and >127-byte inserts).
    lines[5] = "# " + ("x" * 200) + "\n"
    big.write_text("".join(lines))
    _git(dev, "commit", "-q", "-am", "first edit")
    lines[2900] = "# second edit near tail\n"
    big.write_text("".join(lines))
    _git(dev, "commit", "-q", "-am", "second edit")
    head = _git(dev, "rev-parse", "HEAD").stdout.decode().strip()
    return origin, dev, base, head


def test_shrink_thin_pack_rewrites_undeltad_large_blobs_and_passes_git_fsck(tmp_path, monkeypatch):
    origin, dev, base, head = _init_repo_with_large_edit(tmp_path)
    # Build a pack WITHOUT --thin to simulate git pack-objects failing to delta-compress the large blobs.
    bloated = _git(dev, "pack-objects", "--threads=1", "--revs", "--stdout", inp=f"{head}\n^{base}\n".encode()).stdout
    assert len(base64.b64encode(bloated)) > pre_push_remote.DISPATCH_LIMIT

    monkeypatch.chdir(dev)
    shrunk = pre_push_remote._shrink_thin_pack(base, head, bloated)
    assert len(base64.b64encode(shrunk)) < 4000

    # Verify the shrunk pack unpacks cleanly on a clone holding only base and passes full git fsck.
    worker = tmp_path / "worker"
    _git(tmp_path, "clone", "-q", str(origin), str(worker))
    _git(worker, "index-pack", "--stdin", "--fix-thin", inp=shrunk)
    _git(worker, "checkout", "-q", "--detach", head)
    assert _git(worker, "rev-parse", "HEAD").stdout.decode().strip() == head
    _git(worker, "fsck", "--full")


def test_command_falls_back_to_shrink_when_pack_exceeds_dispatch_limit(tmp_path, monkeypatch):
    origin, dev, base, head = _init_repo_with_large_edit(tmp_path)
    bloated = _git(dev, "pack-objects", "--threads=1", "--revs", "--stdout", inp=f"{head}\n^{base}\n".encode()).stdout
    assert len(base64.b64encode(bloated)) > pre_push_remote.DISPATCH_LIMIT

    real_run = subprocess.run

    def fake_run(args, **kwargs):
        if args[:2] == ["git", "pack-objects"]:
            return subprocess.CompletedProcess(args, 0, stdout=bloated, stderr=b"")
        return real_run(args, **kwargs)

    monkeypatch.chdir(dev)
    monkeypatch.setattr(pre_push_remote.subprocess, "run", fake_run)
    monkeypatch.setattr(pre_push_remote.remote, "git", lambda *a: _git(dev, *a).stdout.decode().strip())

    cmd = pre_push_remote.command(base, head)
    worker = tmp_path / "worker"
    _git(tmp_path, "clone", "-q", str(origin), str(worker))
    subprocess.run(cmd[:-1] + [cmd[-1].replace("bash scripts/check.sh", "true")], cwd=worker, check=True)
    assert _git(worker, "rev-parse", "HEAD").stdout.decode().strip() == head


def test_shrink_thin_pack_leaves_ofs_delta_packs_untouched(tmp_path, monkeypatch):
    _, dev, base, head = _init_repo_with_large_edit(tmp_path)
    ofs_pack = _git(
        dev,
        "pack-objects",
        "--threads=1",
        "--revs",
        "--delta-base-offset",
        "--stdout",
        inp=f"{head}\n^{base}\n".encode(),
    ).stdout
    monkeypatch.chdir(dev)
    assert pre_push_remote._shrink_thin_pack(base, head, ofs_pack) == ofs_pack


def test_command_still_rejects_genuinely_oversized_new_file(tmp_path, monkeypatch):
    origin, dev, base, _ = _init_repo_with_large_edit(tmp_path)
    _git(dev, "checkout", "-q", base)
    # A brand-new >64 KB base64 file has no base blob to delta against and must still fail cleanly.
    (dev / "new_huge.bin").write_bytes(os.urandom(52000))
    _git(dev, "add", "new_huge.bin")
    _git(dev, "commit", "-q", "-m", "huge new file")
    head = _git(dev, "rev-parse", "HEAD").stdout.decode().strip()

    monkeypatch.chdir(dev)
    with pytest.raises(SystemExit, match="exceeds the Actions dispatch limit"):
        pre_push_remote.command(base, head)
