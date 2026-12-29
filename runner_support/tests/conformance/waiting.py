"""The repository's one deadline poll (backend/tests/helpers/wait.py), for the fake harnesses in this folder: each runs as
a script of its own, with only this folder on its path."""

import os
import sys

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..")))

from backend.tests.helpers.wait import wait_for


def until_the_runner_goes(parent):
    """Holds a hung turn until the process that started this one (the runner) is gone, as a hung CLI does."""
    wait_for(lambda: os.getppid() != parent, "the runner went away", seconds=24 * 3600, every=0.1)
