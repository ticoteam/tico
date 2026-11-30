"""One deadline poll for a test that waits on state the product exposes no event for.

Wait on an Event, a Barrier or a Condition when the product has one. When it does not, poll here: the short pause
between checks is this helper's alone, and the wait fails naming what never happened instead of passing late.
"""

import time


def wait_for(check, what, seconds=10.0, every=0.01, ignoring=()):
    """Polls until check() is truthy, and returns its value. Fails naming `what` when it never is.

    `every` spaces checks that cost something (a `docker exec`, a request to a server that is starting). `ignoring`
    names the errors a check raises while what it waits on is not up yet (a refused connection): those count as
    not yet, and any other error fails at once."""
    deadline = time.monotonic() + seconds
    while True:
        try:
            value = check()
        except ignoring:
            value = None
        if value:
            return value
        if time.monotonic() > deadline:
            raise AssertionError("never happened: " + what)
        time.sleep(every)
