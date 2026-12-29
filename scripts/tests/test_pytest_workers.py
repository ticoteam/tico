"""How many workers `-n auto` (pytest.ini) starts: conftest.py pytest_xdist_auto_num_workers."""

import os
import sys
from types import SimpleNamespace

import pytest


@pytest.fixture
def workers(request, monkeypatch):
    """The answer for a run of `args` on an idle 12-core Mac, outside CI."""
    monkeypatch.delenv('CI', raising=False)
    monkeypatch.delenv('PYTEST_XDIST_AUTO_NUM_WORKERS', raising=False)
    monkeypatch.delattr(os, 'sched_getaffinity', raising=False)
    monkeypatch.setattr(os, 'cpu_count', lambda: 12)
    monkeypatch.setattr(sys, 'platform', 'darwin')
    hook = request.config.pluginmanager.hook.pytest_xdist_auto_num_workers
    return lambda *args: hook(config=SimpleNamespace(args=list(args)))


def test_a_few_named_files_get_two_workers(workers):
    assert workers('backend/tests/test_a.py') == 2
    assert workers('backend/tests/test_a.py::test_x', 'backend/tests/test_a.py::test_y') == 2
    assert workers(*(f'backend/tests/test_{i}.py' for i in range(3))) == 2


def test_a_directory_the_suite_or_many_files_keep_the_full_count(workers):
    assert workers('backend/tests') == 8
    assert workers('backend/tests/test_a.py', 'scripts/tests') == 8
    assert workers(*(f'backend/tests/test_{i}.py' for i in range(4))) == 8


def test_ci_and_an_explicit_number_are_left_alone(workers, monkeypatch):
    monkeypatch.setenv('CI', 'true')
    assert workers('backend/tests/test_a.py') == 12
    monkeypatch.setenv('PYTEST_XDIST_AUTO_NUM_WORKERS', '5')
    assert workers('backend/tests/test_a.py') == 5
