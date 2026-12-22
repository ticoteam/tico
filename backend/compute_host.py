"""Opt-in POSIX compute process for one company. No hub imports or startup hooks.

The trusted launcher supplies its own entries and configured adapters, e.g.
`serve(Path("/private/company"), entries, providers)`. The listener uses
HTTP POST on compute.sock in that directory. Run each company under a dedicated
service account. Never share that account with jobs, agent turns or other tenants.
"""

from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import closing, contextmanager
import fcntl
import logging
import os
from pathlib import Path
import socket
import stat
import time

from .compute_provider import Provider, Unknown
from .compute_service import Busy, Entry, Service, local_socket

SCAN_SECONDS = 15
STARTS = 16
STOPS = 4
log = logging.getLogger(__name__)


class _Provider:
    """Only cloud I/O leaves the owner thread. Never give the worker a ledger or socket."""

    service: Service

    def __init__(self, provider, call, starts, stops):
        self.provider = provider
        self.starts = starts
        self.stops = stops
        self.launches = {}
        self.removals = {}
        self.call = call
        self.settle_seconds = provider.settle_seconds

    def price(self, profile, resources):
        return self.call(self.provider.price, profile, resources)

    def machines(self):
        return self.call(self.provider.machines)

    def start(self, request_id, profile, resources, boot):
        # The ledger already holds the slot and the maximum debit. The listener
        # receives its request ID immediately and can report pickup before AWS replies.
        self.launches[request_id] = self.starts.submit(self.provider.start, request_id, profile, resources, boot)
        self.service.starting.add(request_id)
        return Unknown()

    def stop(self, machine_id, request_id):
        key = (request_id, machine_id)
        if key not in self.removals:
            self.removals[key] = self.stops.submit(self.provider.stop, machine_id, request_id)
        return None

    @staticmethod
    def _result(future):
        try:
            return future.result()
        except Exception as exc:  # noqa: BLE001 - uncertain outcome, never log boot data
            log.warning("Provider outcome unknown (%s)", type(exc).__name__)
            return None

    def collect(self):
        for key, future in list(self.launches.items()):
            if future.done():
                del self.launches[key]
                self.service.finish_start(key, self._result(future))
        for (key, machine), future in list(self.removals.items()):
            if future.done():
                del self.removals[key, machine]
                self.service.finish_stop(key, machine, self._result(future))


@contextmanager
def _owner(directory: Path):
    directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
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
    """Serialize ledger decisions. Run launches and teardown on independent bounded pools."""
    allowed = None

    def dispatch(method, *args):
        if allowed is not None and method not in allowed:
            raise Busy
        return method(*args)

    def call(method, *args):
        nonlocal allowed
        if service.ledger.db.in_transaction or allowed is not None:
            raise RuntimeError("Unexpected nested provider operation")
        allowed = (service.renew, service.ready, service.confirm)
        try:
            result = worker.submit(method, *args)
            wait([result], timeout=0.002)  # cached quotes should not cost one socket timeout
            while not result.done():
                server.timeout = 0.05
                server.handle_request()
            return result.result()
        finally:
            allowed = None

    with (
        _owner(directory) as path,
        ThreadPoolExecutor(max_workers=1) as worker,
        ThreadPoolExecutor(max_workers=STARTS) as starts,
        ThreadPoolExecutor(max_workers=STOPS) as stops,
    ):
        adapters = {name: _Provider(provider, call, starts, stops) for name, provider in providers.items()}
        with closing(Service(directory / "compute.sqlite", entries, adapters)) as service:
            service.max_starting = STARTS
            for adapter in adapters.values():
                adapter.service = service
            with local_socket(service, path, dispatch=dispatch) as server:
                try:
                    path.chmod(0o600)
                    next_scan = time.monotonic()
                    while not stopping():
                        for adapter in adapters.values():
                            adapter.collect()
                        if time.monotonic() >= next_scan:
                            try:
                                if refresh:
                                    refresh(service)
                                service.reconcile()
                            except Exception as exc:  # noqa: BLE001 - isolate a scan and redact provider input
                                log.warning("Compute inventory unavailable (%s)", type(exc).__name__)
                            next_scan = time.monotonic() + SCAN_SECONDS
                        pending = any(a.launches or a.removals for a in adapters.values())
                        server.timeout = max(0, min(0.05 if pending else 1, next_scan - time.monotonic()))
                        server.handle_request()
                finally:
                    path.unlink(missing_ok=True)
                    # Unsent stops are retried from the durable ledger on restart.
                    stops.shutdown(wait=False, cancel_futures=True)
