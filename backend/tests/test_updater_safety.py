"""docker/updater.py: the database snapshot around an update, and the updater replacing itself."""

import json

import pytest

from backend.tests.helpers.updater_runner import Moby, load


class Fake:
    """`docker`: records argv, and answers inspect/ps/config from tables. `fail` names a compose verb that exits 1."""

    def __init__(self, module, monkeypatch, healthy=(True,), fail=(), container=None, config=None):
        self.calls, self.answers, self.fail, self.container, self.config = (
            [],
            list(healthy),
            set(fail),
            container,
            config,
        )
        monkeypatch.setattr(module, "docker_run", self.run)
        monkeypatch.setattr(module, "healthy", lambda seconds: self.answers.pop(0))
        monkeypatch.setattr(module, "running_image", lambda: ("sha256:old", "v0.1.0"))
        monkeypatch.setattr(module, "pinned_services", lambda version: [])
        monkeypatch.setattr(module, "check_switched", lambda version, release, seconds=None: None)

    def verbs(self):
        return [
            next(x for x in a[a.index("--project-directory") + 2 :] if not x.startswith("-"))
            for a, _ in self.calls
            if a[:2] == ["docker", "compose"]
        ]

    def run(self, argv, env=None, **kw):
        self.calls.append((argv, env))
        out, code = "", 0
        if argv[:2] == ["docker", "compose"]:
            verb = next(x for x in argv[argv.index("--project-directory") + 2 :] if not x.startswith("-"))
            code = 1 if verb in self.fail else 0
            out = "updater-1\n" if "ps" in argv else json.dumps(self.config) if verb == "config" else ""
        elif argv[:2] == ["docker", "inspect"] and argv[2] != "--format":
            out = json.dumps([self.container(argv[2])])
        return type("R", (), {"returncode": code, "stdout": out, "stderr": "boom" if code else ""})()


def test_a_snapshot_is_taken_before_the_switch_and_left_alone_when_the_update_works(monkeypatch, tmp_path):
    updater = load(monkeypatch, "", tmp_path)
    docker = Fake(updater, monkeypatch, [True])
    updater.update("v0.2.0")
    assert updater.status["state"] == "healthy" and updater.status["snapshot"].startswith("pre-update-v0.1.0-")
    verbs = docker.verbs()
    assert verbs.index("exec") < verbs.index("up") and "run" not in verbs and updater.status["restored"] is False
    exec_call = next(a for a, _ in docker.calls if "exec" in a and "/data/snapshots" in a)
    assert (
        "/data/snapshots" in exec_call
        and "hub.sqlite" in updater.SNAPSHOT_SCRIPT
        and "backup(" in updater.SNAPSHOT_SCRIPT
    )
    assert 'target.execute("PRAGMA quick_check")' in updater.SNAPSHOT_SCRIPT

    assert any("/data/snapshots" in a for a, _ in docker.calls)
    assert "hub.sqlite" in updater.SNAPSHOT_SCRIPT and "backup(" in updater.SNAPSHOT_SCRIPT


def test_the_snapshot_allowance_scales_with_the_database_and_the_env_override_wins(monkeypatch, tmp_path):
    gigabyte = 1024**3
    updater = load(monkeypatch, "", tmp_path)
    assert updater.snapshot_seconds(None) == updater.SNAPSHOT_FLOOR_SECONDS
    assert updater.snapshot_seconds(int(3.6 * gigabyte)) == updater.SNAPSHOT_FLOOR_SECONDS
    assert updater.snapshot_seconds(10 * gigabyte) == 3000
    monkeypatch.setenv("TICO_UPDATER_SNAPSHOT_SECONDS", "1800")
    fixed = load(monkeypatch, "", tmp_path)
    assert fixed.snapshot_seconds(10 * gigabyte) == fixed.snapshot_seconds(None) == 1800
    monkeypatch.setenv("TICO_UPDATER_SNAPSHOT_SECONDS", "")
    assert load(monkeypatch, "", tmp_path).snapshot_seconds(10 * gigabyte) == 10 * updater.SNAPSHOT_SECONDS_PER_GB


def test_the_status_names_the_database_size_while_the_snapshot_runs(monkeypatch, tmp_path):
    updater = load(monkeypatch, "", tmp_path)
    Fake(updater, monkeypatch, [True])
    monkeypatch.setattr(updater, "database_bytes", lambda: int(3.6 * 1024**3))
    seen, taken = [], updater.take_snapshot

    def watched(previous, seconds, *rest):
        seen.append((updater.status["state"], updater.status["message"], seconds))
        return taken(previous, seconds, *rest)

    monkeypatch.setattr(updater, "take_snapshot", watched)
    updater.update("v0.2.0")
    assert seen == [("snapshotting", "snapshotting, 3.6 GB", updater.SNAPSHOT_FLOOR_SECONDS)]
    assert updater.status["state"] == "healthy"


def test_the_snapshot_script_removes_parts_left_by_an_attempt_that_ran_out_of_time(monkeypatch, tmp_path):
    import sqlite3, subprocess, sys

    updater = load(monkeypatch, "", tmp_path)
    db, folder = tmp_path / "hub.sqlite", tmp_path / "snapshots"
    with sqlite3.connect(db) as conn:
        conn.execute("create table t(x)")
        conn.executemany("insert into t values (?)", [(i,) for i in range(5000)])
    folder.mkdir()
    (folder / "pre-update-v0.0.9-1.sqlite.part").write_bytes(b"x")
    script = updater.SNAPSHOT_SCRIPT.replace("/data/hub.sqlite", str(db))
    done = subprocess.run(
        [sys.executable, "-c", script, str(folder), "pre-update-v0.1.0-1.sqlite", "3", "60"],
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr
    assert sorted(p.name for p in folder.iterdir()) == ["pre-update-v0.1.0-1.sqlite"]
    # Out of time: the server holds the database, so the copy cannot finish. The worker's SQLite deletes the copy's
    # -journal at the end of each write transaction, so a listed part can vanish before it is removed; the listing
    # names one that is already gone, and the process must still end with its message.
    vanishing = (
        "import glob\nlisted = glob.glob\nglob.glob = lambda pattern, **kw: listed(pattern, **kw) + "
        "([pattern[:-1] + '-journal'] if pattern.endswith('.part*') else [])\n"
    )
    blocker = sqlite3.connect(db, isolation_level=None)
    blocker.execute("begin exclusive")
    try:
        late = subprocess.run(
            [sys.executable, "-c", vanishing + script, str(folder), "pre-update-v0.1.0-2.sqlite", "3", "0.2"],
            capture_output=True,
            text=True,
            timeout=30,
        )
    finally:
        blocker.execute("rollback")
        blocker.close()
    assert late.returncode == 1 and "Traceback" not in late.stderr, late.stderr
    assert "database snapshot check exceeded 0.2 seconds on a " in late.stderr and "GB database" in late.stderr, (
        late.stderr
    )
    # The next attempt sweeps whatever partial copy an attempt like that reached.
    for leftover in (".part", ".part-journal"):
        (folder / ("pre-update-v0.1.0-2.sqlite" + leftover)).write_bytes(b"x")
    subprocess.run([sys.executable, "-c", script, str(folder), "pre-update-v0.1.0-3.sqlite", "3", "60"], check=True)
    assert sorted(p.name for p in folder.iterdir()) == ["pre-update-v0.1.0-1.sqlite", "pre-update-v0.1.0-3.sqlite"]


def test_a_failed_health_check_restores_the_snapshot_because_migrations_may_have_run(monkeypatch, tmp_path):
    updater = load(monkeypatch, "", tmp_path)
    docker = Fake(updater, monkeypatch, [False, True])
    updater.update("v0.2.0")
    status = updater.status
    assert status["state"] == "rolled_back" and status["restored"] is True and status["snapshot"] in status["message"]
    assert "Went back to v0.1.0" in status["message"] and "Restored the database" in status["message"]
    verbs = docker.verbs()
    # Server stopped (and what is stopped noted), snapshot back, old image up.
    assert [verb for verb in verbs if verb != "ps"][-3:] == ["stop", "run", "up"]
    run_call, env = next((a, e) for a, e in docker.calls if "run" in a and a[:2] == ["docker", "compose"])
    assert env["TICO_TAG"] == "v0.1.0" and "--entrypoint" in run_call  # the OLD image puts it back
    assert json.loads((tmp_path / ".updater-status.json").read_text())["restored"] is True


def test_the_restore_script_swaps_the_database_and_clears_litestreams_tracking(monkeypatch, tmp_path):
    import sqlite3, subprocess, sys

    updater = load(monkeypatch, "", tmp_path)
    for name, value in (("snap.sqlite", "before"), ("hub.sqlite", "migrated")):
        db = sqlite3.connect(tmp_path / name)
        db.execute("CREATE TABLE t(v)")
        db.execute("INSERT INTO t VALUES(?)", (value,))
        db.commit()
        db.close()
    (tmp_path / ".hub.sqlite-litestream").mkdir()
    (tmp_path / ".hub.sqlite-litestream" / "ltx").write_text("x")
    (tmp_path / "hub.sqlite-wal").write_text("stale")
    subprocess.run(
        [sys.executable, "-c", updater.RESTORE_SCRIPT, str(tmp_path / "snap.sqlite"), str(tmp_path / "hub.sqlite")],
        check=True,
    )
    value = lambda name: sqlite3.connect(tmp_path / name).execute("SELECT v FROM t").fetchone()[0]
    (recovered,) = tmp_path.glob("hub.sqlite.failed-update-*/recovery.sqlite")
    assert value("hub.sqlite") == "before" and value(recovered) == "migrated"
    assert not (tmp_path / ".hub.sqlite-litestream").exists() and not (tmp_path / "hub.sqlite-wal").exists()
    assert not (tmp_path / "hub.sqlite.restoring").exists()


def test_a_snapshot_restore_that_runs_over_is_not_called_a_rollback(monkeypatch, tmp_path):
    """A killed `compose run` restore may still put the snapshot in place later: the outcome is unknown."""
    import subprocess

    updater = load(monkeypatch, "", tmp_path)
    docker = Fake(updater, monkeypatch, [False, True])
    run = docker.run

    def hang(argv, env=None, **kw):
        if argv[:2] == ["docker", "compose"] and "run" in argv:
            raise updater.Stalled(argv, kw.get("timeout"))
        return run(argv, env=env, **kw)

    monkeypatch.setattr(updater, "docker_run", hang)
    settled = []
    monkeypatch.setattr(updater, "settle", lambda tag, outcome: settled.append((tag, outcome)))
    updater.update("v0.2.0")
    assert settled and settled[0][0] == "v0.1.0" and "restore did not report back" in settled[0][1]
    assert updater.status["state"] not in ("rolled_back", "failed", "healthy")


def test_a_killed_snapshot_restore_ends_before_the_server_is_started_again(monkeypatch, tmp_path):
    """The restore is a `compose run` one-off: killing its client leaves the container to the daemon, still putting
    the snapshot in place. The old server starts only after it has ended, and the hold lasts until then."""
    updater = load(monkeypatch, "", tmp_path)
    docker = Moby(updater, monkeypatch, lambda argv, tag, n: "run" in argv and not docker.restored, lag=8)
    monkeypatch.setattr(
        updater, "healthy", lambda seconds: any(docker.containers[c]["tag"] == "v0.1.0" for c in docker.live())
    )
    updater.update("v0.2.0")
    # Replaced under no live server, then asked once more: the script changes nothing when it is already done.
    assert docker.restored == [([], "uncertain")] * 2
    assert updater.status["state"] == "rolled_back" and docker.ended == [("rolled_back", [])]
    assert (
        "may or may not have put" in updater.status["message"]
        and "confirmed the server on v0.1.0" in updater.status["message"]
    )
    assert [v["tag"] for v in docker.containers.values()] == ["v0.1.0"]
    waits = [i for i, (argv, _, _) in enumerate(docker.calls) if "{{.State.Status}}" in " ".join(argv)]
    recreate = next(i for i, (argv, _, _) in enumerate(docker.calls) if "--force-recreate" in argv)
    assert len([i for i in waits if i < recreate]) > 2  # it waited, asking more than once


def failing_restore(updater, docker, monkeypatch, verbs=("run",), times=99, stderr="No space left on device"):
    """The next `times` compose calls of `verbs` exit 1 with `stderr`; every other call goes to the daemon."""
    run, left = docker.run, [times]

    def fake(argv, env=None, **kw):
        if argv[:2] == ["docker", "compose"] and left[0] and any(verb in argv for verb in verbs):
            left[0] -= 1
            docker.calls.append((argv, (env or {}).get("TICO_TAG"), updater.status["state"]))
            return type("R", (), {"returncode": 1, "stdout": "", "stderr": stderr})()
        return run(argv, env=env, **kw)

    monkeypatch.setattr(updater, "docker_run", fake)


def failed_restore(monkeypatch, tmp_path, verbs=("run",)):
    """An update whose new release never comes up and whose snapshot cannot be put back."""
    updater = load(monkeypatch, "", tmp_path)
    docker = Moby(updater, monkeypatch, lambda argv, tag, n: False)
    failing_restore(updater, docker, monkeypatch, verbs)
    monkeypatch.setattr(
        updater, "healthy", lambda seconds: any(docker.containers[c]["tag"] == "v0.1.0" for c in docker.live())
    )
    updater.update("v0.2.0")
    return updater, docker


def started(docker):
    return [tag for argv, tag, _ in docker.calls if "up" in argv]


def test_a_failed_snapshot_restore_never_starts_the_old_release_on_the_changed_database(monkeypatch, tmp_path):
    updater, docker = failed_restore(monkeypatch, tmp_path)
    assert started(docker) == ["v0.2.0"] and docker.live() == []  # the server stays stopped
    status = json.loads((tmp_path / ".updater-status.json").read_text())
    assert status["state"] == "failed" and status["restored"] is False
    message = status["message"]
    assert "did not come up healthy" in message and "No space left on device" in message
    assert "The server is stopped" in message and status["snapshot"] in message
    assert message.count("`docker compose restart updater`") == 1 and "did not start either" not in message


def test_restarting_the_updater_after_a_failed_restore_restores_and_starts_the_old_release(monkeypatch, tmp_path):
    _, left = failed_restore(monkeypatch, tmp_path)
    updater, docker = restarted_updater(monkeypatch, tmp_path, left)
    assert [docker.containers[c]["tag"] for c in docker.live()] == ["v0.1.0"]
    assert docker.restored == [([], "uncertain")]  # the snapshot went back under no live server, before the start
    assert updater.status["state"] == "rolled_back" and updater.status["restored"] is True
    assert "Restored the database" in updater.status["message"]
    again, docker = restarted_updater(monkeypatch, tmp_path, docker)  # and the record is gone
    assert docker.calls == [] and again.status["settle_restore"] == ""


def test_restarting_the_updater_while_the_restore_still_fails_keeps_the_server_stopped(monkeypatch, tmp_path):
    _, left = failed_restore(monkeypatch, tmp_path)
    updater, docker = restarted_updater(
        monkeypatch, tmp_path, left, lambda updater, docker: failing_restore(updater, docker, monkeypatch)
    )
    assert started(docker) == [] and docker.live() == []
    assert updater.status["state"] == "failed" and "`docker compose restart updater`" in updater.status["message"]
    assert updater.status["message"].count("No space left on device") == 1  # said once, however often it is retried
    _, docker = restarted_updater(monkeypatch, tmp_path, docker)  # the record is kept, so the command works again
    assert [docker.containers[c]["tag"] for c in docker.live()] == ["v0.1.0"]


@pytest.mark.parametrize("by_hand", ["the stopped container", "another release", "the old release", "removed"])
def test_a_server_started_by_hand_after_a_failed_restore_keeps_its_database(monkeypatch, tmp_path, by_hand):
    _, left = failed_restore(monkeypatch, tmp_path)
    if by_hand == "the stopped container":
        (cid,) = left.containers
        left.containers[cid].update(running=True, started="later")
    elif by_hand == "removed":  # started, used, and taken down again
        left.containers = {}
    else:
        tag = "v0.3.0" if by_hand == "another release" else "v0.1.0"
        left.containers = {"c9": {"tag": tag, "running": True}}
    before = json.loads(json.dumps(left.containers))
    updater, docker = restarted_updater(monkeypatch, tmp_path, left)
    assert docker.containers == before and docker.restored == []
    assert updater.status["state"] == "failed"
    assert "was started, replaced or removed since" in updater.status["message"]
    assert updater.status["snapshot"] + " was not put back" in updater.status["message"]


def test_a_server_that_cannot_be_stopped_for_the_restore_is_not_called_stopped(monkeypatch, tmp_path):
    updater, docker = failed_restore(monkeypatch, tmp_path, verbs=("stop",))
    assert started(docker) == ["v0.2.0"] and docker.restored == []
    assert [docker.containers[c]["tag"] for c in docker.live()] == ["v0.2.0"]
    message = updater.status["message"]
    assert updater.status["state"] == "failed" and "The server is stopped" not in message
    assert "may still run the new release" in message and "`docker compose restart updater`" in message
    # The command works once the server can be stopped, but a new release that came up since is in use, and kept.
    monkeypatch.undo()
    kept = json.loads(json.dumps(docker.containers))
    updater, docker = restarted_updater(monkeypatch, tmp_path, docker)
    assert docker.containers == kept and docker.restored == []
    assert "came up healthy since" in updater.status["message"]
    assert updater.status["snapshot"] + " was not put back" in updater.status["message"]


def test_a_server_in_use_that_the_rollback_never_got_to_is_kept(monkeypatch, tmp_path):
    """The updater went away before it noted which server it was to stop."""
    _, left = failed_restore(monkeypatch, tmp_path, verbs=("stop",))
    disk = tmp_path / ".updater-status.json"
    disk.write_text(json.dumps({**json.loads(disk.read_text()), "settle_seen": ""}))
    left.containers = {"c9": {"tag": "v0.3.0", "running": True}}
    updater, docker = restarted_updater(monkeypatch, tmp_path, left)
    assert docker.containers == {"c9": {"tag": "v0.3.0", "running": True}} and docker.restored == []
    assert "came up healthy since" in updater.status["message"]


def test_a_server_that_could_not_be_stopped_and_still_fails_is_restored_on_the_next_try(monkeypatch, tmp_path):
    _, left = failed_restore(monkeypatch, tmp_path, verbs=("stop",))
    old_only = lambda updater, docker: monkeypatch.setattr(  # noqa: E731
        updater, "healthy", lambda seconds: any(docker.containers[c]["tag"] == "v0.1.0" for c in docker.live())
    )
    updater, docker = restarted_updater(monkeypatch, tmp_path, left, old_only)
    assert docker.restored == [([], "uncertain")] and updater.status["state"] == "rolled_back"
    assert [docker.containers[c]["tag"] for c in docker.live()] == ["v0.1.0"]


def test_the_server_is_stopped_before_the_old_files_that_a_full_disk_refuses(monkeypatch, tmp_path):
    updater = load(monkeypatch, "", tmp_path)
    docker = Moby(updater, monkeypatch, lambda argv, tag, n: False)
    monkeypatch.setattr(updater, "healthy", lambda seconds: False)
    failing_restore(updater, docker, monkeypatch, verbs=())
    run = updater.docker_run

    def full(argv, env=None, **kw):
        if argv[:2] == ["docker", "tag"]:
            raise OSError(28, "No space left on device")
        return run(argv, env=env, **kw)

    monkeypatch.setattr(updater, "docker_run", full)
    updater.update("v0.2.0")
    assert docker.live() == [] and started(docker) == ["v0.2.0"]
    assert updater.status["state"] == "failed" and "The server is stopped" in updater.status["message"]


def test_the_recovery_command_is_offered_only_once_what_is_left_is_saved(monkeypatch, tmp_path, capsys):
    updater = load(monkeypatch, "", tmp_path)
    docker = Moby(updater, monkeypatch, lambda argv, tag, n: False)
    monkeypatch.setattr(updater, "healthy", lambda seconds: False)
    failing_restore(updater, docker, monkeypatch)
    write, full = updater.write_status, [True]

    def limited():
        if full[0]:
            raise OSError(28, "No space left on device")
        write()

    def freed(seconds):
        assert "do not restart the updater yet" in updater.status["message"]
        full[0] = False

    monkeypatch.setattr(updater, "write_status", limited)
    monkeypatch.setattr(updater, "_sleep", freed)
    updater.update("v0.2.0")
    status = json.loads((tmp_path / ".updater-status.json").read_text())
    assert status["settle_restore"] == status["snapshot"] and "then run `docker compose restart" in status["message"]
    assert status["message"] in capsys.readouterr().out  # the server is down: the log is where it is read


@pytest.mark.parametrize("pull_works", [True, False])
def test_an_old_image_pruned_since_is_pulled_again_or_the_reason_is_said(monkeypatch, tmp_path, pull_works):
    _, left = failed_restore(monkeypatch, tmp_path)

    def pruned(updater, docker):
        failing_restore(updater, docker, monkeypatch, () if pull_works else ("pull",), stderr="no route to host")
        run = updater.docker_run

        def fake(argv, env=None, **kw):
            if argv[:2] == ["docker", "tag"]:
                return type("R", (), {"returncode": 1, "stdout": "", "stderr": "No such image"})()
            return run(argv, env=env, **kw)

        monkeypatch.setattr(updater, "docker_run", fake)

    updater, docker = restarted_updater(monkeypatch, tmp_path, left, pruned)
    assert ["v0.1.0"] == [
        tag for argv, tag, _ in docker.calls if "pull" in argv and "up" not in argv and "run" not in argv
    ]
    if pull_works:
        assert [docker.containers[c]["tag"] for c in docker.live()] == ["v0.1.0"]
        assert updater.status["state"] == "rolled_back"
    else:
        assert docker.live() == [] and updater.status["state"] == "failed"
        assert "no route to host" in updater.status["message"]


def test_an_updater_stopped_during_the_restore_finishes_it_before_the_old_release_starts(monkeypatch, tmp_path):
    updater = load(monkeypatch, "", tmp_path)
    docker = Moby(updater, monkeypatch, lambda argv, tag, n: False)
    monkeypatch.setattr(updater, "healthy", lambda seconds: False)
    run, disk, saved = docker.run, tmp_path / updater.STATUS_FILE, []

    def fake(argv, env=None, **kw):
        if argv[:2] == ["docker", "compose"] and "run" in argv:
            saved.append(disk.read_text())
            raise Gone()
        return run(argv, env=env, **kw)

    monkeypatch.setattr(updater, "docker_run", fake)
    with pytest.raises(Gone):
        updater.update("v0.2.0")
    disk.write_text(saved[0])
    updater, docker = restarted_updater(monkeypatch, tmp_path, docker)
    assert docker.restored == [([], "uncertain")] and updater.status["state"] == "rolled_back"
    assert [docker.containers[c]["tag"] for c in docker.live()] == ["v0.1.0"]


def test_a_server_stop_that_runs_over_restores_the_snapshot_before_the_old_release_starts(monkeypatch, tmp_path):
    updater = load(monkeypatch, "", tmp_path)
    docker = Moby(updater, monkeypatch, lambda argv, tag, n: False)
    monkeypatch.setattr(
        updater, "healthy", lambda seconds: any(docker.containers[c]["tag"] == "v0.1.0" for c in docker.live())
    )
    original, stops = docker.run, []

    def run(argv, env=None, timeout=None, **kw):
        if "stop" in argv and len(stops) < 2:  # the settle's own first stop runs over too
            stops.append(argv)
            raise docker.expired(argv, timeout)
        return original(argv, env=env, timeout=timeout, **kw)

    monkeypatch.setattr(updater, "docker_run", run)
    updater.update("v0.2.0")
    assert docker.restored == [([], "uncertain")] and started(docker) == ["v0.2.0", "v0.1.0"]
    assert updater.status["state"] == "rolled_back" and updater.status["restored"] is True
    assert "stopping the server" in updater.status["message"].lower()


def test_a_restore_that_fails_leaves_the_database_alone_and_no_partial_copies(monkeypatch, tmp_path):
    """Out of disk is the likely cause: what the failed try copied must not keep the disk full for the next one."""
    import sqlite3, subprocess, sys

    updater = load(monkeypatch, "", tmp_path)
    for name in ("snap.sqlite", "hub.sqlite"):
        db = sqlite3.connect(tmp_path / name)
        db.execute("CREATE TABLE t(v)")
        db.commit()
        db.close()
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()}
    full = """
import os, tempfile
make = tempfile.mkdtemp
def full(*args, **kw):
    made = make(*args, **kw)
    def fsync(fd):
        raise OSError(28, "No space left on device")
    os.fsync = fsync
    return made
tempfile.mkdtemp = full
"""
    argv = [sys.executable, "-c", full + updater.RESTORE_SCRIPT, str(tmp_path / "snap.sqlite")]
    ended = subprocess.run([*argv, str(tmp_path / "hub.sqlite")], capture_output=True, text=True)
    assert ended.returncode and ended.stderr.strip().endswith("No space left on device")
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()} == before
    assert not list(tmp_path.glob("hub.sqlite.failed-update-*"))


def test_a_restore_already_done_is_not_done_again(monkeypatch, tmp_path):
    """A restore whose client was killed can still finish: asked again, the script sees that and changes nothing."""
    import sqlite3, subprocess, sys

    updater = load(monkeypatch, "", tmp_path)
    for name, value in (("snap.sqlite", "before"), ("hub.sqlite", "migrated")):
        with sqlite3.connect(tmp_path / name) as db:
            db.execute("CREATE TABLE t(v)")
            db.execute("INSERT INTO t VALUES(?)", (value,))
        db.close()
    argv = [sys.executable, "-c", updater.RESTORE_SCRIPT, str(tmp_path / "snap.sqlite"), str(tmp_path / "hub.sqlite")]
    subprocess.run(argv, check=True)
    inode = (tmp_path / "hub.sqlite").stat().st_ino
    subprocess.run(argv, check=True)
    assert (tmp_path / "hub.sqlite").stat().st_ino == inode
    assert len(list(tmp_path.glob("hub.sqlite.failed-update-*"))) == 1


def test_settling_removes_a_restore_that_never_started_and_leaves_an_ended_one(monkeypatch, tmp_path):
    """A one-off created but never started cannot act unless started, and Docker will not remove it without force
    once it is: removing it lets the settle finish instead of holding forever. One that exited can do nothing more."""
    updater = load(monkeypatch, "", tmp_path)
    docker = Moby(updater, monkeypatch, lambda argv, tag, n: False)
    docker.containers = {
        "c1": {"tag": "v0.2.0", "running": True},
        "r1": {"tag": "v0.1.0", "running": False, "oneoff": True, "state": "created"},
        "r2": {"tag": "v0.1.0", "running": False, "oneoff": True, "state": "exited"},
    }
    monkeypatch.setattr(updater, "healthy", lambda seconds: True)
    updater.settle("v0.1.0", "the restore did not report back")
    assert updater.status["state"] == "rolled_back" and docker.ended == [("rolled_back", [])]
    assert (["docker", "rm", "r1"], None, "uncertain") in docker.calls and not any(
        a[-1:] == ["r2"] and "rm" in a for a, _, _ in docker.calls
    )
    assert set(docker.containers) == {"r2", next(c for c in docker.containers if c.startswith("c"))}


def answering(updater, docker, monkeypatch, failures):
    """docker_run whose compose `verb` exits 1 with `failures[verb]` as stderr; every other call goes to `docker`."""
    run = docker.run

    def fake(argv, env=None, **kw):
        if argv[:2] == ["docker", "compose"]:
            verb = next(x for x in argv[argv.index("--project-directory") + 2 :] if not x.startswith("-"))
            if verb in failures:
                docker.calls.append((argv, env))
                return type("R", (), {"returncode": 1, "stdout": "", "stderr": failures[verb]})()
        return run(argv, env=env, **kw)

    monkeypatch.setattr(updater, "docker_run", fake)


@pytest.mark.parametrize(
    "stderr",
    [
        "the snapshot copy failed: database or disk is full",
        "the database snapshot check exceeded 960 seconds on a 1.0 GB database",  # the script's own deadline
        "the snapshot fails its integrity check",
    ],
)
def test_a_snapshot_that_would_fail_again_stopped_is_refused_without_stopping_the_server(monkeypatch, tmp_path, stderr):
    """Out of disk or time, or a damaged database: the stopped copy would fail the same way, so no downtime for it."""
    updater = load(monkeypatch, "", tmp_path)
    docker = Fake(updater, monkeypatch, [True])
    answering(updater, docker, monkeypatch, {"exec": stderr})
    updater.update("v0.2.0")
    assert updater.status["state"] == "rolled_back" and stderr in updater.status["message"]
    assert "stop" not in docker.verbs() and "run" not in docker.verbs() and updater.status["restored"] is False


def test_an_oom_killed_online_snapshot_is_taken_again_with_the_server_stopped(monkeypatch, tmp_path):
    """In a server with a memory limit the online copy can be OOM-killed (exit 137, no message): the update stops the
    server, has a one-off of the image it just pulled (never pulling another) copy the stopped database, and goes on."""
    updater = load(monkeypatch, "", tmp_path)
    docker = Fake(updater, monkeypatch, [True])
    answering(updater, docker, monkeypatch, {"exec": ""})
    updater.update("v0.2.0")
    assert updater.status["state"] == "healthy" and updater.status["snapshot"].startswith("pre-update-v0.1.0-")
    verbs = docker.verbs()
    assert verbs.index("exec") < verbs.index("stop") < verbs.index("run") < verbs.index("up")
    run_call, env = next((a, e) for a, e in docker.calls if a[:2] == ["docker", "compose"] and "run" in a)
    assert env["TICO_TAG"] == "v0.2.0" and "never" == run_call[run_call.index("--pull") + 1]
    assert run_call[run_call.index("--entrypoint") :][:4] == [
        "--entrypoint",
        "python",
        "server",
        "-c",
    ]
    assert updater.SNAPSHOT_SCRIPT in run_call and updater.status["snapshot"] in run_call


def test_a_stopped_snapshot_that_also_fails_starts_the_previous_server_again(monkeypatch, tmp_path):
    updater = load(monkeypatch, "", tmp_path)
    docker = Fake(updater, monkeypatch, [True])
    answering(updater, docker, monkeypatch, {"exec": "", "run": "the snapshot fails its integrity check"})
    updater.update("v0.2.0")
    status = updater.status
    assert status["state"] == "rolled_back" and "could not snapshot" in status["message"]
    assert "Went back to v0.1.0" in status["message"] and status["restored"] is False
    verbs = docker.verbs()
    assert verbs.count("run") == 1 and verbs[-1] == "up"  # no restore: the new version never started
    assert next(e for a, e in reversed(docker.calls) if a[:2] == ["docker", "compose"])["TICO_TAG"] == "v0.1.0"


def test_a_stopped_snapshot_that_does_not_report_back_is_settled(monkeypatch, tmp_path):
    """A killed `compose run` leaves its container to the daemon: the update settles (waits for it) instead of failing."""
    updater = load(monkeypatch, "", tmp_path)
    docker = Fake(updater, monkeypatch, [True])
    answering(updater, docker, monkeypatch, {"exec": ""})
    answered = updater.docker_run

    def hang(argv, env=None, **kw):
        if argv[:2] == ["docker", "compose"] and "run" in argv:
            raise updater.Stalled(argv, kw.get("timeout"))
        return answered(argv, env=env, **kw)

    monkeypatch.setattr(updater, "docker_run", hang)
    settled = []
    monkeypatch.setattr(updater, "settle", lambda tag, outcome: settled.append((tag, outcome)))
    updater.update("v0.2.0")
    assert settled and settled[0][0] == "v0.1.0" and "could not snapshot the database first" in settled[0][1]
    assert updater.status["state"] not in ("rolled_back", "failed", "healthy")


class Gone(BaseException):
    """The updater's own container is gone: nothing after this runs."""


def stopped_copy(monkeypatch, tmp_path, dies_at):
    """An update whose online snapshot fails, with the updater gone at the first compose `dies_at`; what it left."""
    updater = load(monkeypatch, "", tmp_path)
    docker = Moby(updater, monkeypatch, lambda argv, tag, n: False)
    run, disk, saved = docker.run, tmp_path / updater.STATUS_FILE, []

    def fake(argv, env=None, **kw):
        if "exec" in argv and updater.SNAPSHOT_SCRIPT in argv:
            return type("R", (), {"returncode": 137, "stdout": "", "stderr": ""})()
        if argv[:2] == ["docker", "compose"] and dies_at in argv:
            if dies_at == "run":  # the daemon keeps the one-off it was given
                docker.containers["r1"] = {"tag": "v0.2.0", "running": True, "oneoff": True}
                docker.restores["r1"] = 8
            saved.append(disk.read_text() if disk.exists() else "")
            raise Gone()
        return run(argv, env=env, **kw)

    monkeypatch.setattr(updater, "docker_run", fake)
    with pytest.raises(Gone):
        updater.update("v0.2.0")
    disk.write_text(saved[0])  # a killed process runs no `finally`: only what it had saved by then is left
    return docker


def restarted_updater(monkeypatch, tmp_path, left, before=None):
    """The next updater over the same install directory and daemon, its settling run to the end in this thread."""
    from types import SimpleNamespace

    updater = load(monkeypatch, "", tmp_path)
    docker = Moby(updater, monkeypatch, lambda argv, tag, n: False)
    docker.containers, docker.restores = left.containers, left.restores
    monkeypatch.setattr(updater, "healthy", lambda seconds: bool(docker.live()))
    now = lambda target, args, daemon: SimpleNamespace(start=lambda: target(*args))  # noqa: E731
    monkeypatch.setattr(updater, "threading", SimpleNamespace(Thread=now))
    if before:
        before(updater, docker)
    updater.load_status()
    return updater, docker


def test_an_updater_stopped_during_the_stopped_copy_starts_the_server_again(monkeypatch, tmp_path):
    """The server was stopped for the copy, so Docker does not start it with the host. The next updater waits for the
    copy still running, then starts the release the database belongs to."""
    left = stopped_copy(monkeypatch, tmp_path, "run")
    assert left.live() == []
    updater, docker = restarted_updater(monkeypatch, tmp_path, left)
    assert [docker.containers[c]["tag"] for c in docker.live()] == ["v0.1.0"]
    assert docker.restored == [([], "uncertain")]  # the one-off ended before any server started
    assert updater.status["state"] == "rolled_back"
    assert "the updater stopped while the server was stopped for the database snapshot" in updater.status["message"]


def test_an_updater_stopped_after_the_stopped_copy_never_starts_the_old_release(monkeypatch, tmp_path):
    """From the switch on the new release may have migrated the database, which the old one cannot read."""
    left = stopped_copy(monkeypatch, tmp_path, "up")
    _, docker = restarted_updater(monkeypatch, tmp_path, left)
    assert docker.calls == []


def test_a_server_started_by_hand_since_the_stopped_copy_is_left_alone(monkeypatch, tmp_path):
    """The owner brought another release up before the updater was back: it may have migrated the database."""
    left = stopped_copy(monkeypatch, tmp_path, "run")
    left.containers = {"c9": {"tag": "v0.3.0", "running": True}}
    left.restores = {}
    updater, docker = restarted_updater(monkeypatch, tmp_path, left)
    assert docker.containers == {"c9": {"tag": "v0.3.0", "running": True}}
    assert updater.status["state"] == "failed" and "replaced since" in updater.status["message"]
    again, docker = restarted_updater(monkeypatch, tmp_path, docker)  # and the record is gone
    assert docker.calls == [] and again.status["settle_image"] == ""


def test_no_record_from_an_earlier_update_survives_into_a_switch(monkeypatch, tmp_path):
    """An earlier outcome that could not be saved (full disk) leaves its record; this update's online copy works."""
    updater = load(monkeypatch, "", tmp_path)
    disk = tmp_path / updater.STATUS_FILE
    disk.write_text(json.dumps({"state": "snapshotting", "settle_tag": "v0.0.9", "settle_image": "sha256:v0.0.9"}))
    seen = []
    docker = Moby(updater, monkeypatch, lambda argv, tag, n: "up" in argv and seen.append(disk.exists()))
    monkeypatch.setattr(updater, "healthy", lambda seconds: bool(docker.live()))
    updater.update("v0.2.0")
    assert seen == [False] and updater.status["state"] == "healthy"


def test_the_server_is_not_stopped_for_a_copy_that_could_not_be_recorded(monkeypatch, tmp_path):
    updater = load(monkeypatch, "", tmp_path)
    docker = Fake(updater, monkeypatch, [True])
    answering(updater, docker, monkeypatch, {"exec": ""})

    def full():
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(updater, "write_status", full)
    updater.update("v0.2.0")
    assert updater.status["state"] == "rolled_back" and "stop" not in docker.verbs()


def test_settling_after_a_restart_puts_the_old_image_and_bundle_back_first(monkeypatch, tmp_path):
    """The stopped updater had pulled over the old image's tag and installed the new release's compose files."""
    keep = tmp_path / ".bundle-previous"
    (keep / "files").mkdir(parents=True)
    (keep / "files/compose.yaml").write_text("old")
    (keep / "manifest.json").write_text(json.dumps({"existed": ["compose.yaml"], "added": [], "version_file": None}))
    (tmp_path / "compose.yaml").write_text("new")
    updater = load(monkeypatch, "", tmp_path)
    left = {"state": "snapshotting", "settle_tag": "latest", "settle_outcome": "the updater stopped"}
    left |= {"settle_image": "sha256:v0.1.0", "settle_bundle": True, "settle_caddy": False, "settle_tunnel": False}
    (tmp_path / updater.STATUS_FILE).write_text(json.dumps(left))
    stopped = Moby(updater, monkeypatch, lambda argv, tag, n: False)
    stopped.containers["c1"]["running"] = False
    updater, docker = restarted_updater(monkeypatch, tmp_path, stopped)
    calls = [argv for argv, _, _ in docker.calls]
    tagged = calls.index(["docker", "tag", "sha256:v0.1.0", updater.IMAGE + ":latest"])
    assert tagged < next(i for i, argv in enumerate(calls) if "up" in argv)
    assert (tmp_path / "compose.yaml").read_text() == "old" and updater.status["state"] == "rolled_back"


def test_the_snapshot_script_reads_a_wal_database_without_writing_it(monkeypatch, tmp_path):
    """The copy holds the commits still in the WAL, and the live files are left exactly as they were: read-only, it
    never checkpoints them (with the server stopped, it would be the last connection to close)."""
    import sqlite3, subprocess, sys

    updater = load(monkeypatch, "", tmp_path)
    db, folder = tmp_path / "hub.sqlite", tmp_path / "snapshots"
    live = sqlite3.connect(db)
    live.execute("pragma journal_mode=wal")
    live.execute("create table t(x)")
    live.commit()
    live.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)  # the server leaves its WAL on close
    live.execute("pragma wal_autocheckpoint=0")
    live.executemany("insert into t values (?)", [(i,) for i in range(500)])
    live.commit()
    live.close()
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()}
    assert "hub.sqlite-wal" in before
    script = updater.SNAPSHOT_SCRIPT.replace("/data/hub.sqlite", str(db))
    done = subprocess.run(
        [sys.executable, "-c", script, str(folder), "pre-update-v0.1.0-1.sqlite", "3", "60"],
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr
    copy = sqlite3.connect(folder / "pre-update-v0.1.0-1.sqlite")
    assert copy.execute("select count(*) from t").fetchone()[0] == 500
    copy.close()
    after = {p.name: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()}
    assert after["hub.sqlite"] == before["hub.sqlite"] and after["hub.sqlite-wal"] == before["hub.sqlite-wal"]
    # A server that folded its WAL in on close leaves a WAL-mode database with no -wal or -shm: still read.
    folded = sqlite3.connect(db)
    folded.execute("select count(*) from t").fetchone()
    folded.close()
    assert not (tmp_path / "hub.sqlite-wal").exists() and not (tmp_path / "hub.sqlite-shm").exists()
    done = subprocess.run(
        [sys.executable, "-c", script, str(folder), "pre-update-v0.1.0-2.sqlite", "3", "60"],
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr
    copy = sqlite3.connect(folder / "pre-update-v0.1.0-2.sqlite")
    assert copy.execute("select count(*) from t").fetchone()[0] == 500
    copy.close()


def rendered(updater, server, slack=None):
    """What `docker compose config --format json` prints for the server (and Slack) images."""
    services = {"server": {"image": server}, "updater": {"image": "ghcr.io/ticoteam/tico-updater:v0.1.0"}}
    return {"services": {**services, **({"slack": {"image": slack}} if slack else {})}}


@pytest.mark.parametrize(
    "server, slack, pinned", [("ghcr.io/ticoteam/tico:v0.2.0", "ghcr.io/acme/tico:v0.1.0", "slack")]
)
def test_an_override_that_pins_the_image_is_refused_before_anything_changes(
    monkeypatch, tmp_path, server, slack, pinned
):
    updater = load(monkeypatch, "", tmp_path)
    check = updater.pinned_services
    docker = Fake(updater, monkeypatch, config=rendered(updater, server, slack))
    monkeypatch.setattr(updater, "pinned_services", check)
    updater.update("v0.2.0")
    assert updater.status["state"] == "failed"
    assert "compose.override.yaml pins the image for %s; remove `image:`" % pinned in updater.status["message"]
    assert docker.verbs() == ["config"] and docker.calls[0][1]["TICO_TAG"] == "v0.2.0"  # rendered with the target tag


def switch(monkeypatch, tmp_path, release, after="sha256:new", tag="v0.1.0"):
    """An update to v0.2.0 with the real preflight and post-switch checks; the new server reports `release`."""
    import io

    updater = load(monkeypatch, "", tmp_path)
    (tmp_path / ".env").write_text("TICO_TEAM_NAME=Acme\n")
    checks = updater.pinned_services, updater.check_switched
    docker = Fake(
        updater,
        monkeypatch,
        [True, True],
        container=lambda ref: {"Id": "sha256:new"},
        config=rendered(updater, "ghcr.io/ticoteam/tico:v0.2.0", "ghcr.io/ticoteam/tico:v0.2.0"),
    )
    monkeypatch.setattr(updater, "pinned_services", checks[0])
    monkeypatch.setattr(updater, "check_switched", checks[1])
    images = iter([("sha256:old", tag), (after, "v0.2.0")])
    monkeypatch.setattr(updater, "running_image", lambda: next(images))
    monkeypatch.setattr(
        updater.urllib.request,
        "urlopen",
        lambda url, timeout=0: io.BytesIO(json.dumps({"ok": True, "release": release}).encode()),
    )
    return updater, docker


def test_a_correct_render_and_the_new_release_pass(monkeypatch, tmp_path):
    updater, docker = switch(monkeypatch, tmp_path, "v0.2.0")
    updater.update("v0.2.0")
    assert updater.status["state"] == "healthy", updater.status["message"]
    assert docker.verbs()[0] == "config" and "TICO_TAG=v0.2.0" in (tmp_path / ".env").read_text()


@pytest.mark.parametrize(
    "release, after, reason",
    [
        ("v0.1.0", "sha256:new", "the server reports v0.1.0, not v0.2.0"),
        ("v0.2.0", "sha256:old", "not running the v0.2.0 image"),
    ],
)
def test_the_wrong_version_after_the_switch_is_rolled_back(monkeypatch, tmp_path, release, after, reason):
    # An untagged image: the release to go back to is the one the server reported.
    updater, docker = switch(monkeypatch, tmp_path, release, after=after, tag="latest")
    updater.update("v0.2.0", running="0.1.0")
    status = updater.status
    assert (
        status["state"] == "rolled_back" and reason in status["message"] and "Went back to v0.1.0" in status["message"]
    )
    assert ["docker", "tag", "sha256:old", updater.IMAGE + ":v0.1.0"] in [a for a, _ in docker.calls]
    assert [verb for verb in docker.verbs() if verb != "ps"][-3:] == ["stop", "run", "up"]
    assert docker.calls[-1][1]["TICO_TAG"] == "v0.1.0"
    assert "TICO_TAG" not in (tmp_path / ".env").read_text()


def container(updater, mode_dir, tag="v0.1.0"):
    def inspect(ref):
        return {
            "Image": "sha256:oldupdater",
            "Name": "/tico-updater-1",
            "Config": {"Image": "ghcr.io/ticoteam/tico-updater:" + tag},
            "Mounts": [{"Destination": updater.PROJECT, "Source": str(mode_dir)}],
            "State": {"Running": True},
        }

    return inspect


@pytest.mark.parametrize("mode", ["server", "runner"])
def test_after_an_update_a_helper_from_the_new_image_replaces_the_updater(monkeypatch, tmp_path, mode):
    updater = load(monkeypatch, mode, tmp_path)
    monkeypatch.setenv("TICO_UPDATER_SELF", "always")
    monkeypatch.setenv("TICO_UPDATER_PULL", "always")
    monkeypatch.setenv("HOSTNAME", "abc")
    monkeypatch.setattr(updater, "SELF_UPDATE", "always")
    docker = Fake(updater, monkeypatch, container=container(updater, "/srv/tico"))
    note = updater.replace_updater("v0.2.0")
    assert "replacing itself with v0.2.0" in note
    pulled = [a for a, _ in docker.calls if a[:2] == ["docker", "pull"]]
    assert pulled == [["docker", "pull", "ghcr.io/ticoteam/tico-updater:v0.2.0"]]
    run = next(a for a, _ in docker.calls if a[:3] == ["docker", "run", "-d"])
    joined = " ".join(run)
    assert "ghcr.io/ticoteam/tico-updater:v0.2.0 python /usr/local/bin/tico-updater replace-self" in joined
    assert (
        "/srv/tico:/srv/tico" in joined
        and "TICO_PROJECT_DIR=/srv/tico" in joined
        and "TICO_SWAP_OLD_ID=sha256:oldupdater" in joined
    )
    assert "TICO_UPDATER_MODE=" + mode in joined
    assert ("TICO_COMPOSE_FILE=runner.compose.yaml" in joined) == (mode == "runner")


def helper(monkeypatch, tmp_path, image_after):
    updater = load(monkeypatch, "server", tmp_path)
    monkeypatch.setenv("TICO_SWAP_TAG", "v0.2.0")
    monkeypatch.setenv("TICO_SWAP_OLD_ID", "sha256:oldupdater")
    monkeypatch.setenv("TICO_SWAP_OLD_REF", "ghcr.io/ticoteam/tico-updater:v0.1.0")
    (tmp_path / ".env").write_text("TICO_TAG=v0.2.0\nTICO_UPDATER_TAG=v0.1.0\n")
    monkeypatch.setattr(updater, "_sleep", lambda s: None)
    clock = iter(range(0, 10000, 5))
    monkeypatch.setattr(updater, "_now", lambda: next(clock))
    docker = Fake(updater, monkeypatch, container=lambda ref: {"Image": image_after, "State": {"Running": True}})
    return updater, docker


def test_the_helper_puts_the_old_updater_back_when_the_new_one_does_not_stay_up(monkeypatch, tmp_path):
    updater, docker = helper(monkeypatch, tmp_path, "sha256:oldupdater")  # still the old image: it never got replaced
    assert updater.replace_self() == 1
    assert ["docker", "tag", "sha256:oldupdater", "ghcr.io/ticoteam/tico-updater:v0.1.0"] in [
        a for a, _ in docker.calls
    ]
    assert [e["TICO_UPDATER_TAG"] for a, e in docker.calls if "up" in a] == ["v0.2.0", "v0.1.0"]
    assert "TICO_UPDATER_TAG=v0.1.0" in (tmp_path / ".env").read_text()  # the pin never moved


def test_the_new_updater_does_not_inherit_the_helpers_pull_and_bundle_settings(monkeypatch, tmp_path):
    updater, docker = helper(monkeypatch, tmp_path, "sha256:newupdater")
    monkeypatch.setenv("TICO_UPDATER_PULL", "never")  # how replace_updater starts the helper
    monkeypatch.setenv("TICO_UPDATER_BUNDLE", "never")
    assert updater.replace_self() == 0
    up = next(e for a, e in docker.calls if "up" in a)
    assert "TICO_UPDATER_PULL" not in up and "TICO_UPDATER_BUNDLE" not in up


def crashed_database(tmp_path):
    import sqlite3, subprocess, sys

    for name in ("snapshot.sqlite", "hub.sqlite"):
        with sqlite3.connect(tmp_path / name) as db:
            db.execute("CREATE TABLE t(v)")
            db.execute("INSERT INTO t VALUES('before')")
    # An abrupt exit leaves a committed row solely in the WAL, as a crashed server can.
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import os, sqlite3, sys
c = sqlite3.connect(sys.argv[1])
c.execute('PRAGMA journal_mode=WAL')
c.execute('PRAGMA wal_autocheckpoint=0')
c.execute("INSERT INTO t VALUES('after snapshot')")
c.commit()
os._exit(0)
""",
            str(tmp_path / "hub.sqlite"),
        ],
        check=True,
    )
    assert (tmp_path / "hub.sqlite-wal").stat().st_size > 0
    return tmp_path / "snapshot.sqlite", tmp_path / "hub.sqlite"


def read_values(path):
    import sqlite3
    from contextlib import closing

    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        return [r[0] for r in db.execute("SELECT v FROM t")]


def test_rollback_keeps_wal_commits_and_all_prior_recovery_evidence(monkeypatch, tmp_path):
    import subprocess, sys

    updater = load(monkeypatch, "", tmp_path)
    snapshot, db = crashed_database(tmp_path)
    old = tmp_path / "hub.sqlite.failed-update"
    old.write_bytes(b"prior evidence")
    assert read_values(db) == ["before", "after snapshot"]
    subprocess.run([sys.executable, "-c", updater.RESTORE_SCRIPT, str(snapshot), str(db)], check=True)
    (recovered,) = tmp_path.glob("hub.sqlite.failed-update-*/recovery.sqlite")
    assert read_values(recovered) == ["before", "after snapshot"]
    assert read_values(db) == ["before"]
    assert not (tmp_path / "hub.sqlite-wal").exists()
    later = snapshot.rename(tmp_path / "later.sqlite")  # another update's snapshot, rolled back too
    subprocess.run([sys.executable, "-c", updater.RESTORE_SCRIPT, str(later), str(db)], check=True)
    assert len(list(tmp_path.glob("hub.sqlite.failed-update-*/recovery.sqlite"))) == 2
    assert read_values(recovered) == ["before", "after snapshot"]
    assert old.read_bytes() == b"prior evidence"


def test_unreadable_failed_database_keeps_a_raw_main_and_sidecar_set(monkeypatch, tmp_path):
    import subprocess, sys

    updater = load(monkeypatch, "", tmp_path)
    snapshot, db = crashed_database(tmp_path)
    db.write_bytes(b"unreadable fictional database")
    evidence = {
        suffix: (tmp_path / ("hub.sqlite" + suffix)).read_bytes()
        for suffix in ("", "-wal")
        if (tmp_path / ("hub.sqlite" + suffix)).exists()
    }
    subprocess.run([sys.executable, "-c", updater.RESTORE_SCRIPT, str(snapshot), str(db)], check=True)
    (raw,) = tmp_path.glob("hub.sqlite.failed-update-*/raw")
    assert (raw / "hub.sqlite-shm").exists()  # SQLite may rebuild this index while opening read-only.
    for suffix, data in evidence.items():
        assert (raw / ("hub.sqlite" + suffix)).read_bytes() == data
    assert not list(tmp_path.glob("hub.sqlite.failed-update-*/recovery.sqlite"))
    assert read_values(db) == ["before"]


@pytest.mark.parametrize("failure", ["sync"])
def test_preservation_failure_leaves_the_live_database_and_wal_untouched(monkeypatch, tmp_path, failure):
    import subprocess, sys

    updater = load(monkeypatch, "", tmp_path)
    snapshot, db = crashed_database(tmp_path)
    tracking = tmp_path / ".hub.sqlite-litestream"
    tracking.mkdir()
    if failure == "raw-copy":
        db.write_bytes(b"unreadable fictional database")
    evidence = {suffix: (tmp_path / ("hub.sqlite" + suffix)).read_bytes() for suffix in ("", "-wal")}
    # Fault injection runs the exact script; only recovery I/O fails, after staging succeeds.
    prefix = """
import builtins, os, tempfile
real_open, real_mkdtemp, real_fsync = builtins.open, tempfile.mkdtemp, os.fsync
def fail(*args, **kwargs):
    raise OSError('fictional preservation failure')
"""
    if failure == "directory":
        prefix += "tempfile.mkdtemp = fail\n"
    elif failure == "sync":
        prefix += "count = 0\ndef fsync(fd):\n    global count\n    count += 1\n    return fail() if count > 1 else real_fsync(fd)\nos.fsync = fsync\n"
    else:
        prefix += "def checked_open(path, mode='r', *a, **kw):\n    if '/raw/' in str(path) and 'w' in mode: fail()\n    return real_open(path, mode, *a, **kw)\nbuiltins.open = checked_open\n"
    result = subprocess.run(
        [sys.executable, "-c", prefix + updater.RESTORE_SCRIPT, str(snapshot), str(db)], capture_output=True
    )
    assert result.returncode != 0 and b"fictional preservation failure" in result.stderr
    assert tracking.exists()
    assert (tmp_path / "hub.sqlite-shm").exists()
    for suffix, data in evidence.items():
        assert (tmp_path / ("hub.sqlite" + suffix)).read_bytes() == data
    if failure != "raw-copy":
        assert read_values(db) == ["before", "after snapshot"]


def test_a_slow_first_answer_after_the_switch_is_tried_again_not_rolled_back(monkeypatch, tmp_path):
    import io

    updater, docker = switch(monkeypatch, tmp_path, "v0.2.0")
    answers = iter([OSError("connection refused"), json.dumps({"ok": True, "release": "v0.2.0"})])

    def urlopen(url, timeout=0):
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return io.BytesIO(answer.encode())

    monkeypatch.setattr(updater.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(updater, "_sleep", lambda s: None)
    images = iter([("sha256:old", "v0.1.0"), ("sha256:new", "v0.2.0"), ("sha256:new", "v0.2.0")])
    monkeypatch.setattr(updater, "running_image", lambda: next(images))
    updater.update("v0.2.0")
    assert updater.status["state"] == "healthy", updater.status["message"]


def test_prune_keeps_future_releases_and_removes_only_older_and_own_dangling_images(monkeypatch, tmp_path):
    updater = load(monkeypatch, "", tmp_path)
    calls = []

    def run(argv, **kw):
        calls.append(argv)
        out = ""
        if argv[:3] == ["docker", "image", "ls"] and "dangling=true" in argv:
            out = {
                "ghcr.io/ticoteam/tico": "sha256:aaa\nsha256:old\n",
                "ghcr.io/ticoteam/tico-updater": "sha256:bbb\n",
            }[argv[3]]
        elif argv[:3] == ["docker", "image", "ls"]:
            out = "v0.3.46\n0.3.46\nv0.3.45\nv9.9.9\n9.9.9\nv0.3.100\n0.4.0\nv0.3.9\nlatest\n<none>\n"
        return type("R", (), {"returncode": 0, "stdout": out, "stderr": ""})()

    monkeypatch.setattr(updater, "docker_run", run)
    updater.prune_images(keep={"0.3.46", "v0.3.45"}, keep_ids={"sha256:old"})
    # Future staged releases and both spellings of the current release stay; only the older release and dangling IDs go.
    assert [a[2] for a in calls if a[:2] == ["docker", "rmi"]] == [
        "ghcr.io/ticoteam/tico:v0.3.9",
        "sha256:aaa",
        "ghcr.io/ticoteam/tico-updater:v0.3.9",
        "sha256:bbb",
    ]
    assert all(a[3].startswith("ghcr.io/ticoteam/tico") for a in calls if a[:3] == ["docker", "image", "ls"])


@pytest.mark.parametrize(
    "stderr, hinted",
    [
        ("Error response from daemon: invalid pool request: Pool overlaps with other one on this address space", True),
        ("Error response from daemon: no space left on device", False),
    ],
)
def test_a_subnet_clash_names_the_settings_that_move_the_edge_network(monkeypatch, tmp_path, stderr, hinted):
    import subprocess

    updater = load(monkeypatch, "", tmp_path)
    monkeypatch.setattr(updater, "docker_run", lambda argv, **kw: subprocess.CompletedProcess(argv, 1, "", stderr))
    with pytest.raises(RuntimeError) as failed:
        updater.compose("up", "-d")
    message = str(failed.value)
    assert message.startswith(stderr)
    assert ("TICO_EDGE_SUBNET" in message and "update again" in message) is hinted
    assert ("docker compose down, then docker compose up -d, then update again" in message) is hinted


def test_compose_passes_the_snapshot_settings_from_env_to_the_updater():
    import yaml
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    environment = yaml.safe_load((root / "compose.yaml").read_text())["services"]["updater"]["environment"]
    # Empty when .env does not set it, so the updater scales its allowance; the full check has no setting.
    assert environment["TICO_UPDATER_SNAPSHOT_SECONDS"] == "${TICO_UPDATER_SNAPSHOT_SECONDS:-}"
    assert "TICO_UPDATER_FULL_CHECK" not in environment


@pytest.mark.parametrize("override", ["soon", "0"])
def test_a_bad_snapshot_override_falls_back_to_the_scaled_allowance(monkeypatch, tmp_path, capsys, override):
    monkeypatch.setenv("TICO_UPDATER_SNAPSHOT_SECONDS", override)
    updater = load(monkeypatch, "", tmp_path)
    assert updater.SNAPSHOT_SECONDS is None and updater.snapshot_seconds(10 * 1024**3) == 3000
    assert "TICO_UPDATER_SNAPSHOT_SECONDS" in capsys.readouterr().err


def test_a_snapshot_check_that_runs_over_names_its_limit_and_the_database_size(monkeypatch, tmp_path):
    """The snapshot script ends itself at its own limit and says so with the size; the update says it went back."""
    updater = load(monkeypatch, "", tmp_path)
    docker = Fake(updater, monkeypatch, [True])
    run = docker.run

    def stall(argv, env=None, timeout=None, **kw):
        if "exec" in argv:
            raise updater.Stalled(argv, timeout)  # what docker_run raises when the exec runs past its whole limit
        return run(argv, env=env, timeout=timeout, **kw)

    monkeypatch.setattr(updater, "docker_run", stall)
    monkeypatch.setattr(updater, "database_note", lambda: " on a 12.3 GB database")
    updater.update("v0.2.0")
    assert updater.status["state"] == "rolled_back"
    assert updater.status["message"] == (
        "could not snapshot the database first (the database snapshot check exceeded "
        "%d seconds on a 12.3 GB database). Went back to v0.1.0." % updater.SNAPSHOT_FLOOR_SECONDS
    )
    assert "exec" not in docker.verbs() and updater.status["restored"] is False and "stop" not in docker.verbs()


def test_a_stalled_pull_names_its_step_and_limit_and_the_previous_version_keeps_running(monkeypatch, tmp_path):
    updater = load(monkeypatch, "", tmp_path)
    docker = Moby(updater, monkeypatch, lambda argv, tag, n: False)
    monkeypatch.setattr(
        updater, "healthy", lambda seconds: any(docker.containers[c]["tag"] == "v0.1.0" for c in docker.live())
    )
    run = docker.run

    def stall(argv, env=None, timeout=None, **kw):
        if "pull" in argv:
            raise updater.Stalled(argv, timeout)  # what docker_run raises when the pull runs past its limit
        return run(argv, env=env, timeout=timeout, **kw)

    monkeypatch.setattr(updater, "docker_run", stall)
    updater.update("v0.2.0")
    assert updater.status["state"] == "rolled_back"
    assert updater.status["message"] == "Pulling the new server image exceeded 600 seconds. Went back to v0.1.0."
    assert [docker.containers[c]["tag"] for c in docker.live()] == ["v0.1.0"]  # the old server never stopped


def test_a_docker_call_that_runs_over_is_killed_and_named_by_the_step_it_was_in(monkeypatch, tmp_path):
    import subprocess

    updater = load(monkeypatch, "", tmp_path)
    with updater.step("Pulling the new server image"):
        with pytest.raises(updater.Stalled) as caught:
            updater.docker_run(["sleep", "30"], timeout=0.2)
    assert str(caught.value) == "Pulling the new server image exceeded 0.2 seconds"
    assert isinstance(caught.value, subprocess.TimeoutExpired) and isinstance(caught.value, RuntimeError)


def test_a_prune_that_runs_over_after_a_healthy_update_keeps_the_update(monkeypatch, tmp_path):
    """Once the new version answers, rolling it back would undo a good update: the overrun is said, not rolled back."""
    updater = load(monkeypatch, "", tmp_path)
    docker = Fake(updater, monkeypatch, [True])

    def prune(keep, keep_ids=()):
        raise updater.Stalled(["docker", "rmi"], 120)

    monkeypatch.setattr(updater, "prune_images", prune)
    updater.update("v0.2.0")
    assert updater.status["state"] == "healthy"
    assert (
        updater.status["message"]
        == "Updated, but old images were not removed: Removing old images exceeded 120 seconds."
    )
    assert "stop" not in docker.verbs() and "run" not in docker.verbs()


def test_a_stall_reading_the_front_door_before_any_change_rolls_back_cleanly(monkeypatch, tmp_path):
    """Reading the front door sits inside the rollback path: a stall there is said by its step and the old server stays up."""
    updater = load(monkeypatch, "", tmp_path)
    docker = Moby(updater, monkeypatch, lambda argv, tag, n: False)
    monkeypatch.setattr(
        updater, "healthy", lambda seconds: any(docker.containers[c]["tag"] == "v0.1.0" for c in docker.live())
    )

    def stalled():
        raise updater.Stalled(["docker", "compose", "config"], 600)

    monkeypatch.setattr(updater, "selected_caddy", stalled)
    updater.update("v0.2.0")
    assert updater.status["state"] == "rolled_back"
    assert updater.status["message"] == "Reading the server's services exceeded 600 seconds. Went back to v0.1.0."
    assert [docker.containers[c]["tag"] for c in docker.live()] == ["v0.1.0"]


def test_a_service_that_does_not_restart_after_a_healthy_update_is_named_and_the_update_is_kept(monkeypatch, tmp_path):
    """After the new version is healthy, a service that does not restart is named with its limit; the update is kept."""
    updater = load(monkeypatch, "", tmp_path)
    docker = Moby(updater, monkeypatch, lambda argv, tag, n: False)
    monkeypatch.setattr(updater, "healthy", lambda seconds: True)
    monkeypatch.setattr(updater, "BUNDLE", "always")
    monkeypatch.setattr(updater, "fetch_bundle", lambda release, into: {})
    monkeypatch.setattr(updater, "tunnel_services", lambda: [])
    monkeypatch.setattr(updater, "other_services", lambda: ["slack"])
    run = docker.run

    def stall(argv, env=None, timeout=None, **kw):
        if "slack" in argv and "up" in argv:
            raise updater.Stalled(argv, timeout)  # what docker_run raises when the start runs past its limit
        return run(argv, env=env, timeout=timeout, **kw)

    monkeypatch.setattr(updater, "docker_run", stall)
    updater.update("v0.2.0")
    assert updater.status["state"] == "healthy"
    assert (
        updater.status["message"]
        == "Updated, but slack did not restart: Starting slack exceeded 600 seconds. It may still start."
    )
    assert [docker.containers[c]["tag"] for c in docker.live()] == ["v0.2.0"]  # the new version is still running


def test_a_service_list_that_runs_over_after_a_healthy_update_says_the_other_services_are_unknown_and_keeps_the_update(
    monkeypatch, tmp_path
):
    updater = load(monkeypatch, "", tmp_path)
    docker = Moby(updater, monkeypatch, lambda argv, tag, n: False)
    monkeypatch.setattr(updater, "healthy", lambda seconds: True)
    monkeypatch.setattr(updater, "BUNDLE", "always")
    monkeypatch.setattr(updater, "fetch_bundle", lambda release, into: {})
    monkeypatch.setattr(updater, "tunnel_services", lambda: [])
    monkeypatch.setattr(updater, "selected_caddy", lambda: False)
    run = docker.run

    def stall(argv, env=None, timeout=None, **kw):
        if "--services" in argv:
            raise updater.Stalled(argv, timeout)  # the service list read after the switch, not the one before it
        return run(argv, env=env, timeout=timeout, **kw)

    monkeypatch.setattr(updater, "docker_run", stall)
    updater.update("v0.2.0")
    assert updater.status["state"] == "healthy"
    assert updater.status["message"] == (
        "Updated, but the status of the other services is unknown: Reading the server's services exceeded 600 seconds."
    )
    assert "did not start" not in updater.status["message"]
    assert [docker.containers[c]["tag"] for c in docker.live()] == ["v0.2.0"]


def test_a_front_door_start_that_runs_over_after_a_healthy_update_is_named_and_the_snapshot_is_not_restored(
    monkeypatch, tmp_path
):
    updater = load(monkeypatch, "", tmp_path)
    docker = Moby(updater, monkeypatch, lambda argv, tag, n: False)
    monkeypatch.setattr(updater, "healthy", lambda seconds: True)
    monkeypatch.setattr(updater, "BUNDLE", "always")
    monkeypatch.setattr(updater, "fetch_bundle", lambda release, into: {})
    monkeypatch.setattr(updater, "tunnel_services", lambda: [])
    monkeypatch.setattr(updater, "selected_caddy", lambda: True)
    monkeypatch.setattr(updater, "other_services", lambda: [])
    monkeypatch.setattr(updater, "containers_of_service", lambda service: {})
    run = docker.run

    def stall(argv, env=None, timeout=None, **kw):
        if "--force-recreate" in argv:
            raise updater.Stalled(argv, timeout)  # the front door's recreate runs past its limit
        return run(argv, env=env, timeout=timeout, **kw)

    monkeypatch.setattr(updater, "docker_run", stall)
    updater.update("v0.2.0")
    assert updater.status["state"] == "healthy"
    limit = updater.HEALTH_SECONDS + updater.INSPECT_SECONDS  # the front door's recreate limit
    assert updater.status["message"] == (
        "Updated, but the front door did not start: Starting the front door exceeded %d seconds."
        " It may still start." % limit
    )
    assert updater.status["restored"] is False and docker.restored == []  # no rollback, so no snapshot restore
    assert [docker.containers[c]["tag"] for c in docker.live()] == ["v0.2.0"]


class Script:
    """Answers one call after another from a list; the last item repeats. An exception item is raised instead."""

    def __init__(self, *items):
        self.items, self.n = list(items), 0

    def next(self):
        item = self.items[min(self.n, len(self.items) - 1)]
        self.n += 1
        if isinstance(item, Exception):
            raise item
        return item


class Reply:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def server_wait(monkeypatch, tmp_path, rows, answers, progress=None):
    """healthy() in server mode: `rows` answers each container inspect, `answers` each health request."""
    import subprocess

    updater = load(monkeypatch, "", tmp_path)
    monkeypatch.setattr(updater, "POLL_SECONDS", 0.001)
    monkeypatch.setattr(updater, "compose", lambda *args, **kw: "abc123\n")
    inspected, asked = Script(*rows), Script(*answers)

    def run(argv, **kw):
        if argv[1] == "exec":
            return subprocess.CompletedProcess(argv, 0, progress() if progress else "", "")
        out = inspected.next()
        return subprocess.CompletedProcess(argv, 0, out, "")

    def urlopen(url, timeout=0):
        if asked.next() == "up":
            return Reply()
        raise OSError("connection refused")

    monkeypatch.setattr(updater, "docker_run", run)
    monkeypatch.setattr(updater.urllib.request, "urlopen", urlopen)
    return updater, inspected, asked


def wait_clock(monkeypatch, updater):
    """The updater's clock, turned by its own sleeps and by nothing else: how long a health wait lasted is then how
    long it chose to wait, whatever else the computer was doing."""
    import time
    from types import SimpleNamespace

    clock = SimpleNamespace(now=1_000_000.0)

    class Time:
        def __getattr__(self, name):
            return getattr(time, name)

        def time(self):
            return clock.now

        monotonic = time

        def sleep(self, seconds):
            clock.now += seconds

    monkeypatch.setattr(updater, "time", Time())
    return clock


def test_a_server_container_that_exited_during_start_ends_the_health_wait_early(monkeypatch, tmp_path):
    updater, inspected, asked = server_wait(monkeypatch, tmp_path, ["exited|0|False"], ["down"])
    clock = wait_clock(monkeypatch, updater)
    started = clock.now
    assert updater.healthy(60) is False
    assert clock.now - started < 5  # the window is 60 s; the wait ends at the first poll
    assert inspected.n == 1 and asked.n == 1
    assert "the server container exited during start" in updater.HEALTH_GAVE_UP


def test_a_server_container_restarting_in_a_loop_ends_the_health_wait_early(monkeypatch, tmp_path):
    # The restart count is read when the wait begins (5); two restarts since then is a crash loop, not a slow start.
    updater, inspected, asked = server_wait(
        monkeypatch, tmp_path, ["running|5|False", "running|6|False", "restarting|7|False"], ["down"]
    )
    clock = wait_clock(monkeypatch, updater)
    started = clock.now
    assert updater.healthy(60) is False
    assert clock.now - started < 5
    assert inspected.n == 3
    assert "restarted 2 times during start" in updater.HEALTH_GAVE_UP


def test_a_running_server_with_no_restarts_waits_the_whole_window(monkeypatch, tmp_path):
    updater, inspected, asked = server_wait(monkeypatch, tmp_path, ["running|0|False"], ["down"])
    clock = wait_clock(monkeypatch, updater)
    started = clock.now
    assert updater.healthy(0.3) is False
    assert clock.now - started >= 0.3  # it kept polling until the deadline
    assert inspected.n > 1 and asked.n > 1
    assert updater.HEALTH_GAVE_UP == ""


def test_a_failed_container_inspect_keeps_polling_and_does_not_give_up(monkeypatch, tmp_path):
    updater, inspected, asked = server_wait(
        monkeypatch, tmp_path, [OSError("docker is busy"), "running|0|False"], ["down", "down", "up"]
    )
    assert updater.healthy(60) is True  # the failed inspect ends nothing: the poll goes on and the server answers
    assert inspected.n == 2 and asked.n == 3 and updater.HEALTH_GAVE_UP == ""


def test_advancing_migration_extends_docker_startup_then_goes_healthy(monkeypatch, tmp_path):
    upkeep = iter(("1", "2", "3", "4", "5", ""))
    updater, _, _ = server_wait(monkeypatch, tmp_path, ["running|0|False"], ["down"] * 6 + ["up"], lambda: next(upkeep))
    monkeypatch.setattr(updater, "POLL_SECONDS", 1)
    clock = wait_clock(monkeypatch, updater)
    started = clock.now
    assert updater.healthy(3) is True
    assert clock.now - started == 6


def test_stale_migration_progress_does_not_extend_docker_startup(monkeypatch, tmp_path):
    updater, _, _ = server_wait(monkeypatch, tmp_path, ["running|0|False"], ["down"], lambda: "1")
    monkeypatch.setattr(updater, "POLL_SECONDS", 1)
    clock = wait_clock(monkeypatch, updater)
    started = clock.now
    assert updater.healthy(3) is False
    assert clock.now - started == 3
    assert "no further migration progress" in updater.HEALTH_GAVE_UP
