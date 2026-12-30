# pyright: strict
"""Doorbells between the processes that share one hub database: the server and the Slack gateway, each in a container of
its own on the same data volume. A Unix socket beside the database, whose datagram says only "look": what changed is
read from the database. A ring is best effort, and whoever waits also looks on a clock of its own."""

import socket
from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from pathlib import Path


def path(db_path: str | Path, name: str) -> str:
    db = Path(db_path).resolve()
    return str(db.with_name(f"{db.name}.{name}.sock"))


def ring(db_path: str | Path | None, name: str) -> None:
    if not db_path or not hasattr(socket, "AF_UNIX"):
        return
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as bell:
            bell.setblocking(False)
            bell.sendto(b"1", path(db_path, name))
    except OSError:  # nobody listens, or it already has a ring waiting
        pass


@contextmanager
def listener(db_path: str | Path, name: str) -> Generator[socket.socket | None]:
    """The socket `ring` rings, or None where it cannot be had: another process listens, or no such sockets here."""
    if not hasattr(socket, "AF_UNIX"):
        yield None
        return
    import fcntl

    at = path(db_path, name)
    with ExitStack() as stack:
        try:
            lock = stack.enter_context(open(at + ".lock", "a"))
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            Path(at).unlink(missing_ok=True)
            bell = stack.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM))
            bell.bind(at)
        except OSError:
            yield None
            return
        try:
            yield bell
        finally:
            Path(at).unlink(missing_ok=True)


def drain(bell: socket.socket) -> None:
    """Take the rings already waiting: one look answers them all."""
    bell.setblocking(False)
    try:
        while True:
            bell.recv(1)
    except (BlockingIOError, InterruptedError):
        pass
