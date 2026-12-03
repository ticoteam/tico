"""How a runner starts: `python -m runner_support <command>`. The legacy `runner` package is deleted, its cloud boot
forwarder (`python -m runner.cloud_machine boot`, for cloud machine images saved before v0.6.315) included: such an
image no longer boots (docs/updates.md says how to move one by hand)."""

import importlib.util
import os
import runpy
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def run(*args):
    return subprocess.run([sys.executable, *args], cwd=ROOT, capture_output=True, text=True, timeout=60)


def test_the_legacy_runner_package_is_gone():
    assert not (ROOT / "runner").exists()
    assert importlib.util.find_spec("runner") is None
    said = run("-m", "runner.cloud_machine", "--help")
    assert said.returncode != 0 and "No module named 'runner'" in said.stderr


def test_the_retired_connectors_job_waits_idle_until_stopped(monkeypatch, tmp_path, capsys):
    # A launchd job or systemd unit set up before mail moved to the server may still start it: it must not exit and
    # be started again in a loop, and it needs no registration to wait.
    import signal

    from runner_support import __main__ as cli

    parked = []
    monkeypatch.setattr(cli, "park", lambda: parked.append(True))
    cli.main(["--config", str(tmp_path / "missing.json"), "connectors"])
    assert parked == [True]
    blocked, waited = [], []
    monkeypatch.undo()
    cli.park(block=lambda how, signals: blocked.append((how, signals)), wait=waited.append)
    stop = {signal.SIGTERM, signal.SIGINT}
    assert blocked == [(signal.SIG_BLOCK, stop)] and waited == [stop]
    assert "retired" in capsys.readouterr().out


def started_with(monkeypatch, env=None):
    """The environment `python -m runner_support run` hands the Rust runner (engine.exec_binary's execve, stood in
    for)."""
    from runner_support import cloud_machine, engine, release_update

    monkeypatch.delenv("TICO_RUNNER_ENTRY", raising=False)
    for key, value in (env or {}).items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(release_update, "move_at_start", lambda: None)
    moved = []
    monkeypatch.setattr(cloud_machine, "move_at_start", lambda: moved.append(True))
    monkeypatch.setattr(engine, "prepare", lambda root, env: (Path("/stand-in/tico-runner"), ""))
    seen = {}
    real = engine.exec_binary
    monkeypatch.setattr(engine, "exec_binary", lambda argv: real(argv, execv=lambda b, a, env: seen.update(env)))
    monkeypatch.setattr(sys, "argv", ["runner_support", "run"])
    monkeypatch.delitem(sys.modules, "runner_support.__main__", raising=False)  # as a fresh `python -m` finds it
    try:
        runpy.run_module("runner_support", run_name="__main__", alter_sys=True)
    except SystemExit:
        pass
    assert moved == [True]  # a cloud machine's boot unit moves at every runner start (cloud_machine.move_at_start)
    return seen


def test_python_dash_m_runner_support_tells_the_rust_runner_it_started_through_runner_support(monkeypatch):
    assert started_with(monkeypatch)["TICO_RUNNER_ENTRY"] == "runner_support"


def test_a_start_says_runner_support_whatever_it_inherited(monkeypatch):
    # A runner an older release started may pass an old word down to what it starts (an updater that restarts it), and
    # the deleted forwarder's TICO_RUNNER_SHIM no longer means anything: a start here says runner_support.
    seen = started_with(monkeypatch, {"TICO_RUNNER_ENTRY": "runner", "TICO_RUNNER_SHIM": "1"})
    assert seen["TICO_RUNNER_ENTRY"] == "runner_support"
    assert os.environ["TICO_RUNNER_ENTRY"] == "runner_support"
