from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest

from backend import server as serving
from backend.app import create_app
from backend.tests.helpers.api import api_settings


def free_threaded(monkeypatch, *, gil_enabled, gil_flag):
    config = SimpleNamespace(get_config_var=lambda name: 1 if name == "Py_GIL_DISABLED" else None)
    monkeypatch.setattr(serving, "sysconfig", config)
    monkeypatch.setattr(
        serving, "sys", SimpleNamespace(_is_gil_enabled=lambda: gil_enabled, flags=SimpleNamespace(gil=gil_flag))
    )


def test_a_free_threaded_server_whose_gil_came_back_refuses_to_start(tmp_path, monkeypatch):
    """An extension without free-threading support turns the GIL on as it imports; the lifespan fails, so uvicorn exits
    instead of serving every request behind one lock."""
    free_threaded(monkeypatch, gil_enabled=True, gil_flag=None)
    with pytest.raises(RuntimeError, match="PYTHON_GIL=1"):
        with TestClient(create_app(api_settings(tmp_path))):
            pass


def test_a_free_threaded_server_starts_with_the_gil_off_or_turned_on_by_the_operator(monkeypatch):
    free_threaded(monkeypatch, gil_enabled=False, gil_flag=None)
    serving.require_free_threading()
    free_threaded(monkeypatch, gil_enabled=True, gil_flag=1)  # PYTHON_GIL=1
    serving.require_free_threading()


def test_a_standard_python_always_has_the_gil_and_starts(monkeypatch):
    monkeypatch.setattr(serving, "sysconfig", SimpleNamespace(get_config_var=lambda name: 0))
    monkeypatch.setattr(serving, "sys", SimpleNamespace(_is_gil_enabled=lambda: True, flags=SimpleNamespace(gil=None)))
    serving.require_free_threading()
