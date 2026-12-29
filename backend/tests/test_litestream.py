"""An actual Litestream process, WAL writes, and independent restores from its replica."""

import itertools
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

import pytest
import yaml

from backend.config import ROOT
from backend.tests.helpers.wait import wait_for


def ltx_txid(source):
    """The newest transaction Litestream has taken from `source` into its local LTX files, 0 before its first."""
    state = source.parent / f".{source.name}-litestream"
    return max((int(path.stem.split("-")[1], 16) for path in state.glob("ltx/*/*.ltx")), default=0)


def test_continuous_replication_restores_wal_commits(tmp_path):
    binary = Path(os.environ.get("LITESTREAM_BINARY", ROOT / "runtime/cloud-tools/litestream"))
    if not binary.is_file():
        pytest.skip(
            "the pinned Litestream binary is missing (runtime/cloud-tools/litestream); CI never installs it, "
            "so this restore test runs only where it was installed by hand"
        )
    source = tmp_path / "live.sqlite"
    replica = tmp_path / "replica"
    config = tmp_path / "litestream.yml"
    config.write_text(
        yaml.safe_dump({"dbs": [{"path": str(source), "replica": {"url": replica.as_uri(), "sync-interval": "100ms"}}]})
    )
    connection = sqlite3.connect(source)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA wal_autocheckpoint=0")
    connection.execute("CREATE TABLE messages(id INTEGER PRIMARY KEY, body TEXT)")
    connection.commit()
    with (tmp_path / "replicate.log").open("w") as log:
        process = subprocess.Popen([str(binary), "replicate", "-config", str(config)], stdout=log, stderr=log)
        try:
            # Three batches of ten commits, each taken by Litestream before the next: the replica is built from
            # several syncs of WAL frames, not from one.
            for batch in range(3):
                before = ltx_txid(source)
                for n in range(batch * 10, batch * 10 + 10):
                    connection.execute("INSERT INTO messages VALUES(?,?)", (n, "A durable conversation " + str(n)))
                    connection.commit()
                wait_for(
                    lambda before=before: ltx_txid(source) > before,
                    f"Litestream took batch {batch}",
                    seconds=20,
                    every=0.05,
                )
            attempts = itertools.count()

            def restored_all():
                assert process.poll() is None, "Replication process exited"
                dest = tmp_path / f"restored-{next(attempts)}.sqlite"
                result = subprocess.run(
                    [str(binary), "restore", "-o", str(dest), replica.as_uri()], capture_output=True, timeout=10
                )
                if result.returncode != 0:
                    return False
                with sqlite3.connect(dest) as c:
                    if c.execute("SELECT count(*) FROM messages").fetchone()[0] != 30:
                        return False
                    assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
                    assert (
                        c.execute("SELECT body FROM messages WHERE id=29").fetchone()[0] == "A durable conversation 29"
                    )
                    return True

            wait_for(restored_all, "the replica restored all committed messages", seconds=20, every=0.2)
        finally:
            process.terminate()
            process.wait(timeout=15)
            connection.close()


# Fast local retention and compaction: Litestream then drops the local copy of its first changes while the replica
# still has them, the state an earlier run leaves behind on a host (the bug backend/replication.py resets).
STALE_STATE_CONFIG = {
    "l0-retention": "1s",
    "l0-retention-check-interval": "1s",
    "levels": [{"level": 1, "interval": "1s"}],
}


def stale_state_setup(tmp_path, binary):
    """A database replicated to a file replica until its first local changes are gone; the replica is then moved away,
    so it is empty and the local state is not. Returns (config, db, replica, state dir)."""
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "litestream").symlink_to(binary.resolve())
    source, replica = tmp_path / "data" / "hub.sqlite", tmp_path / "replica"
    source.parent.mkdir()
    config = tmp_path / "litestream.yml"
    config.write_text(
        yaml.safe_dump(
            {
                **STALE_STATE_CONFIG,
                "dbs": [{"path": str(source), "replica": {"url": replica.as_uri(), "sync-interval": "100ms"}}],
            }
        )
    )
    connection = sqlite3.connect(source)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("CREATE TABLE rows(id INTEGER PRIMARY KEY)")
    connection.commit()
    connection.close()
    state = source.parent / ".hub.sqlite-litestream"
    with replicating(binary, config):
        write(source, range(5))
        wait_for(
            lambda: not any(p.name.startswith("0000000000000001-") for p in (state / "ltx" / "0").glob("*.ltx")),
            "Litestream dropped its local copy of the first changes",
            seconds=20,
            every=0.2,
        )
    return config, source, replica, state


class replicating:
    """A `litestream replicate` process, stopped on exit: politely, or at once when `graceful` is False (a stuck shutdown)."""

    def __init__(self, binary, config, graceful=True):
        self.binary, self.config, self.graceful = binary, config, graceful

    def __enter__(self):
        log = self.config.parent / "litestream.log"
        with log.open("w") as output:
            self.process = subprocess.Popen(
                [str(self.binary), "replicate", "-config", str(self.config)], stdout=output, stderr=output
            )
        try:
            wait_for(
                lambda: self.process.poll() is not None or 'msg="replicating to"' in log.read_text(),
                "Litestream started replicating",
                seconds=20,
                every=0.05,
            )
            assert self.process.poll() is None, "Litestream exited before it replicated"
        except BaseException as failed:  # the with-block never runs, so its exit would never stop the process
            self.__exit__()
            if isinstance(failed, AssertionError):
                raise AssertionError(f"{failed}\n{log.read_text(errors='replace')}") from None
            raise
        return self

    def __exit__(self, *exc):
        if self.process.poll() is None and not self.graceful:
            self.process.kill()
            self.process.wait()
        elif self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()


def write(source, ids):
    """Each row in a commit of its own, and each taken by Litestream into an LTX file before the next is written."""
    connection = sqlite3.connect(source)
    try:
        for n in ids:
            before = ltx_txid(source)
            connection.execute("INSERT INTO rows VALUES(?)", (n,))
            connection.commit()
            wait_for(
                lambda before=before: ltx_txid(source) > before,
                f"Litestream took row {n} into an LTX file",
                seconds=20,
                every=0.05,
            )
    finally:
        connection.close()


def restored_ids(binary, replica, tmp_path):
    """The ids the replica restores to, or None when it has nothing to restore."""
    dest = tmp_path / "restored.sqlite"
    dest.unlink(missing_ok=True)
    result = subprocess.run(
        [str(binary), "restore", "-o", str(dest), replica.as_uri()], capture_output=True, timeout=30
    )
    if result.returncode != 0:
        return None
    with sqlite3.connect(dest) as c:
        assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        return [row[0] for row in c.execute("SELECT id FROM rows ORDER BY id")]


def reset_stale_state(tmp_path, config, source, **extra_env):
    """The command as the entrypoint runs it: `python -m backend.replication`, with `litestream` on PATH."""
    env = {**os.environ, "PATH": str(tmp_path / "bin") + os.pathsep + os.environ["PATH"]}
    env.pop(
        "TICO_BACKUP_URL", None
    )  # the backup settings are the ones the test passes, as the config was written with them
    env.update(extra_env)
    return subprocess.run(
        [sys.executable, "-m", "backend.replication", "reset-stale-litestream", str(config), str(source)],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


def litestream_binary():
    binary = Path(os.environ.get("LITESTREAM_BINARY", ROOT / "runtime/cloud-tools/litestream"))
    if not binary.is_file():
        pytest.skip(
            "the pinned Litestream binary is missing (runtime/cloud-tools/litestream); CI never installs it, "
            "so the stale-state tests run only where it was installed by hand"
        )
    return binary


@pytest.mark.slow
def test_a_moved_replica_takes_new_writes_after_the_reset(tmp_path):
    binary = litestream_binary()
    config, source, replica, state = stale_state_setup(tmp_path, binary)
    replica.rename(tmp_path / "replica-moved")
    result = reset_stale_state(tmp_path, config, source, TICO_BACKUP_DIR=str(replica))
    assert result.returncode == 0, result.stderr
    assert "removed Litestream's stale local state" in result.stdout and not state.exists()
    with replicating(binary, config):
        write(source, range(100, 110))
    assert restored_ids(binary, replica, tmp_path) == list(range(5)) + list(range(100, 110))


@pytest.mark.slow
def test_a_populated_replica_is_left_alone_by_the_reset(tmp_path):
    binary = litestream_binary()
    config, source, replica, state = stale_state_setup(tmp_path, binary)
    result = reset_stale_state(tmp_path, config, source, TICO_BACKUP_DIR=str(replica))
    assert result.returncode == 0, result.stderr
    assert result.stdout == "" and state.is_dir()
    with replicating(binary, config):
        write(source, range(100, 110))
    assert restored_ids(binary, replica, tmp_path) == list(range(5)) + list(range(100, 110))


# -- backup generations, with the real binary --------------------------------------------------------------------------


def stuck_copy(tmp_path, binary):
    """A populated replica whose marker names an environment, and the local state a stuck Litestream leaves: far more L0
    copies than a healthy install keeps, the newest written two hours after the replica's copies."""
    config, source, replica, state = stale_state_setup(tmp_path, binary)
    (replica / "environment.json").write_text(json.dumps({"environment_id": "acme1"}))
    ahead = time.time() + 2 * 3600
    for n in range(5001):
        path = state / "ltx" / "0" / ("%016x-%016x.ltx" % (n + 1000, n + 1000))
        path.write_bytes(b"ltx")
        os.utime(path, (ahead, ahead))
    return config, source, replica, state


def generation_of(config):
    return yaml.safe_load(config.read_text())["dbs"][0]["replica"]["url"].rsplit("/", 1)[1]


def entrypoint_restore(tmp_path, backup):
    """`docker/entrypoint.sh restore` into an empty data volume, with the real litestream on PATH. Returns (result, db)."""
    data = tmp_path / "restored-volume"
    data.mkdir()
    env = {
        **os.environ,
        "PATH": str(tmp_path / "bin") + os.pathsep + str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"],
        "TICO_DATA_DIR": str(data),
        "TICO_BACKUP_DIR": str(backup),
        "TICO_LITESTREAM_CONFIG": str(tmp_path / "restore.yml"),
        "PYTHONPATH": str(ROOT),
    }
    env.pop("TICO_BACKUP_URL", None)
    env.pop("BASH_ENV", None)
    result = subprocess.run(
        ["bash", str(ROOT / "docker/entrypoint.sh"), "restore"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    return result, data / "hub.sqlite"


def rows_of(db):
    connection = sqlite3.connect(db)
    try:
        return [row[0] for row in connection.execute("SELECT id FROM rows ORDER BY id")]
    finally:
        connection.close()


@pytest.mark.slow
def test_a_stuck_copy_moves_to_a_new_generation_and_new_writes_land_there(tmp_path):
    binary = litestream_binary()
    config, source, replica, state = stuck_copy(tmp_path, binary)
    result = reset_stale_state(tmp_path, config, source, TICO_BACKUP_DIR=str(replica))
    assert result.returncode == 0, result.stderr
    generation = generation_of(config)
    assert generation.startswith("gen-") and "started backup generation " + generation in result.stdout
    assert not state.exists()
    assert json.loads((replica / "environment.json").read_text()) == {
        "environment_id": "acme1",
        "generation": generation,
    }
    with replicating(binary, config):
        write(source, range(100, 110))
    assert restored_ids(binary, replica / generation, tmp_path) == list(range(5)) + list(range(100, 110))
    assert restored_ids(binary, replica, tmp_path) == list(range(5))  # the copy it had is kept as it was


@pytest.mark.slow
def test_a_restore_after_a_rotation_returns_the_newest_data(tmp_path):
    binary = litestream_binary()
    config, source, replica, _ = stuck_copy(tmp_path, binary)
    assert reset_stale_state(tmp_path, config, source, TICO_BACKUP_DIR=str(replica)).returncode == 0
    with replicating(binary, config):
        write(source, range(100, 110))
    result, restored = entrypoint_restore(tmp_path, replica)
    assert result.returncode == 0, result.stderr
    assert rows_of(restored) == list(range(5)) + list(range(100, 110))


@pytest.mark.slow
def test_a_root_layout_replica_without_a_generation_restores_through_the_entrypoint_as_before(tmp_path):
    binary = litestream_binary()
    source, replica = tmp_path / "live" / "hub.sqlite", tmp_path / "replica"
    source.parent.mkdir()
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "litestream").symlink_to(binary.resolve())
    config = tmp_path / "litestream.yml"
    config.write_text(
        yaml.safe_dump({"dbs": [{"path": str(source), "replica": {"url": replica.as_uri(), "sync-interval": "100ms"}}]})
    )
    connection = sqlite3.connect(source)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("CREATE TABLE rows(id INTEGER PRIMARY KEY)")
    connection.commit()
    connection.close()
    with replicating(binary, config):
        write(source, range(5))
        wait_for(lambda: any(replica.rglob("*.ltx")), "the replica holds an LTX file", seconds=20, every=0.2)
    result, restored = entrypoint_restore(tmp_path, replica)
    assert result.returncode == 0, result.stderr
    assert rows_of(restored) == list(range(5))
