"""When a race test may release a request it holds: once each contender is parked on the lock the change adds.

A contender's signal sent just before it asks for a lock still races the release (the holder can finish first, so a
build without the lock passes). `parked(name, path)` counts the threads whose innermost Python frame is the function
`name` in a file ending with `path`: a thread blocked in `with lock:` there stops on that frame, while one that holds
the lock has moved past it into its body. A test waits for its contenders to be parked, or for the work the lock
should have kept out (which only a build without the lock reaches), and only then releases the holder."""

import linecache
import sys

from backend.tests.helpers.call_media import wait_until


def parked(name, path, at="with entry[0]"):
    """How many threads are blocked inside `name` (defined in a file ending with `path`) on its line starting `at`
    (the keyed lock, not the registry mutex taken a line before) right now."""
    count = 0
    for frame in sys._current_frames().values():  # the only way to see where another thread waits
        code = frame.f_code
        if code.co_name == name and code.co_filename.endswith(path):
            line = linecache.getline(code.co_filename, frame.f_lineno).strip()
            count += line.startswith(at)
    return count


def until_parked(name, path, contenders, *, or_else=lambda: False, seconds=10):
    """Wait until `contenders` threads are parked in `name`, or `or_else()` (the contenders got past where they should
    have waited). Fails rather than hangs when neither happens."""
    wait_until(lambda: parked(name, path) >= contenders or or_else(), seconds=seconds)
