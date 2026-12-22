"""Opt-in POSIX compute process for one company. No hub imports or startup hooks.

The trusted launcher supplies its own entries and configured adapters, e.g.
`serve(Path("/private/company"), entries, providers)`. The listener uses
HTTP POST on compute.sock in that directory. Run each company under a dedicated
service account. Never share that account with jobs, agent turns or other tenants.
"""

from collections.abc import Callable, Mapping, Sequence
from contextlib import closing, contextmanager
import fcntl
import os
from pathlib import Path
import socket
import time

from .compute_provider import Provider
from .compute_service import Entry, Service, local_socket

SCAN_SECONDS = 15


@contextmanager
def _owner(directory: Path):
    directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.stat()
    if directory.is_symlink() or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("The compute host needs an owner-only directory")
    # Lock before opening SQLite. Even a second startup would reset all confirmed leases.
    with (directory / "compute.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        path = directory / "compute.sock"
        if path.is_socket() and not path.is_symlink():
            # Allow recovery from a killed process. Never unlink a live listener.
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                probe.settimeout(1)
                try:
                    probe.connect(str(path))
                except ConnectionRefusedError:
                    path.unlink()
                else:
                    raise FileExistsError(path)
        if path.exists() or path.is_symlink():
            raise FileExistsError(path)
        yield path


def serve(
    directory: Path,
    entries: Sequence[Entry],
    providers: Mapping[str, Provider],
    *,
    stopping: Callable[[], bool] = lambda: False,
    refresh: Callable[[Service], None] | None = None,
):
    """Run on the ledger's owning thread. The launcher can refresh trusted inventory every scan."""
    with _owner(directory) as path, closing(Service(directory / "compute.sqlite", entries, providers)) as service:
        with local_socket(service, path) as server:
            try:
                next_scan = time.monotonic()
                while not stopping():
                    if time.monotonic() >= next_scan:
                        if refresh:
                            refresh(service)
                        service.reconcile()
                        next_scan = time.monotonic() + SCAN_SECONDS
                    # A stream of requests must not starve reconciliation. Idle queues also need cleanup.
                    server.timeout = max(0, min(1, next_scan - time.monotonic()))
                    server.handle_request()
            finally:
                path.unlink(missing_ok=True)
