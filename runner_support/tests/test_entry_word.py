"""How a runner start says which package started it (`TICO_RUNNER_ENTRY`, reported beside its release), and the
retired `connectors` job. The legacy `runner/` package that forwarded `python -m runner` and `python -m
runner.cloud_machine` to runner_support is deleted: every in-service computer starts through runner_support."""

import importlib.util
import os
import runpy
import signal
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_the_legacy_runner_package_is_gone():
    # Nothing may start `python -m runner` or `python -m runner.cloud_machine` from this tree any more.
    assert not (ROOT / "runner").exists()
    said = subprocess.run(
        [sys.executable, "-c", "import importlib.util as u; print(u.find_spec('runner'))"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert said.returncode == 0 and said.stdout.strip() == "None", said.stderr
    assert importlib.util.find_spec("runner_support.cloud_machine") is not None


def test_the_retired_connectors_job_waits_idle_until_stopped(monkeypatch, tmp_path, capsys):
    # A launchd job or systemd unit set up before mail moved to the server may still start it: it must not exit and
    # be started again in a loop, and it needs no registration to wait.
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


def started_with(monkeypatch, module, *, shim_env=None):
    """The environment `python -m <module> run` hands the Rust runner (engine.exec_binary's execve, stood in for)."""
    from runner_support import cloud_machine, engine, release_update

    monkeypatch.delenv("TICO_RUNNER_ENTRY", raising=False)
    monkeypatch.delenv("TICO_RUNNER_SHIM", raising=False)
    for key, value in (shim_env or {}).items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(release_update, "move_at_start", lambda: None)
    moved = []
    monkeypatch.setattr(cloud_machine, "move_at_start", lambda: moved.append(True))
    monkeypatch.setattr(engine, "prepare", lambda root, env: (Path("/stand-in/tico-runner"), ""))
    seen = {}
    real = engine.exec_binary
    monkeypatch.setattr(engine, "exec_binary", lambda argv: real(argv, execv=lambda b, a, env: seen.update(env)))
    monkeypatch.setattr(sys, "argv", [module, "run"])
    monkeypatch.delitem(sys.modules, "runner_support.__main__", raising=False)  # as a fresh `python -m` finds it
    try:
        runpy.run_module(module, run_name="__main__", alter_sys=True)
    except SystemExit:
        pass
    assert "TICO_RUNNER_SHIM" not in os.environ  # never handed on to what the runner starts
    assert moved == [True]  # a cloud machine's boot unit moves at every runner start (cloud_machine.move_at_start)
    return seen


def test_python_dash_m_runner_support_tells_the_rust_runner_it_started_through_runner_support(monkeypatch):
    assert started_with(monkeypatch, "runner_support")["TICO_RUNNER_ENTRY"] == "runner_support"


def test_a_start_through_runner_support_from_a_runner_the_old_package_started_says_runner_support(monkeypatch):
    # A runner the old package started passes its word down to what it starts (an updater that restarts it): a start
    # through runner_support from there still says runner_support.
    inherited = started_with(monkeypatch, "runner_support", shim_env={"TICO_RUNNER_ENTRY": "runner"})
    assert inherited["TICO_RUNNER_ENTRY"] == "runner_support"
