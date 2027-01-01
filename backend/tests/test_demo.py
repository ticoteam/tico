"""Demo mode: a fixed fictional company that passes the app's own rules, cannot be mistaken for an
install, listens only where it may, and never touches the network. The checks that read the one built demo are in
test_demo_coverage.py; these build their own (a public demo, a folder that holds something else) or none."""

import contextlib
import os
import signal
import socket
import sqlite3
import tempfile
import threading
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import pytest
import time_machine
from fastapi.testclient import TestClient

from backend import file_metadata, screen_binary, usage_limits
from backend.modules.demo import demo, demo_seed
from backend import server as serving
from backend.app import create_app

NOW = datetime(2026, 9, 25, 18, 30, tzinfo=timezone.utc)  # a Friday, so a week in review exists


@pytest.fixture(scope="module", autouse=True)
def demo_clock():
    """Builds and API reads see the same day, including clocks outside hubdb.now."""
    with time_machine.travel(NOW, tick=False):
        yield


def signed_in(settings):
    client = TestClient(create_app(settings), base_url="http://127.0.0.1:8765")
    client.headers["Authorization"] = "Bearer " + settings.local_owner_token_file.read_text().strip()
    return client


def test_demo_refuses_existing_unrecognized_data_without_writing(tmp_path):
    database = tmp_path / "hub.sqlite"
    database.write_bytes(b"existing install or incomplete seed")
    with pytest.raises(demo.Problem, match="completed Tico demo"):
        demo.build(tmp_path, now=NOW)
    assert database.read_bytes() == b"existing install or incomplete seed"
    assert list(tmp_path.iterdir()) == [database]


def test_demo_bookmark_opens_the_selected_page_and_keeps_its_query(tmp_path):
    settings = demo.build(tmp_path, now=NOW)
    settings.web_dir = tmp_path / "web"
    settings.web_dir.mkdir()
    (settings.web_dir / "index.html").write_text("<title>Acme Lights</title>")
    browser = {"Accept": "text/html"}
    with TestClient(create_app(settings), base_url="http://localhost:8765") as client:
        assert client.get("/api/v2/me", headers=browser).status_code == 401
        assert client.get("/inbox").status_code == 401
        page = client.get("/inbox?tab=asks&filter=a%26b", headers=browser)
        assert page.status_code == 200 and page.text == "<title>Acme Lights</title>"
        assert page.url.path == "/inbox" and dict(page.url.params) == {"tab": "asks", "filter": "a&b"}
        assert client.get("/api/v2/me").status_code == 200
        assert not client.get("/task/1", headers=browser).history


def test_a_public_demo_is_read_only(tmp_path):
    settings = demo.build(tmp_path, now=NOW, url="https://demo.example.com", public=True)
    with signed_in(settings) as api:
        api.headers["Host"] = "demo.example.com"
        assert api.get("/api/v2/config").json()["demo_public"] is True
        # A link preview or monitor asks with HEAD and is sent to the same sign-in as a browser.
        first = TestClient(create_app(settings), base_url="https://demo.example.com", follow_redirects=False)
        assert first.head("/").status_code == 302 and first.head("/").headers["location"].startswith(
            "/api/v2/local-signin"
        )
        blocked = api.post(
            "/api/v2/tasks", json={"title": "x", "owner": "bot:support-owner"}, headers={"Idempotency-Key": "p1"}
        )
        assert blocked.status_code == 403 and blocked.json()["error"]["code"] == "demo"
        kept = api.post(
            "/api/v2/preferences/compose.send_way", json={"value": "defer:never"}, headers={"Idempotency-Key": "p2"}
        )
        assert kept.status_code == 200, kept.text
        # A read that would write (a DM page makes the DM it shows) draws its page and keeps nothing.
        count = lambda: sqlite3.connect(settings.db_path).execute("SELECT count(*) FROM conversations").fetchone()[0]
        before = count()
        assert api.get("/api/v2/threads/dm", params={"with": "human:eli"}).status_code == 200
        assert count() == before
    # The server copies the settings to add its screen relay; the copy is checked again and must still pass.
    assert (
        replace(settings, screen_relay_url="http://127.0.0.1:1", screen_relay_key="k" * 32).public_url
        == "https://demo.example.com"
    )


# ----------------------------------------------------------------------------- the folder a demo runs in
# Ctrl-C leaves demo.main through the same `finally` as SIGTERM (there is no KeyboardInterrupt branch); SIGTERM is the
# ending with its own handler, so it stands for both.
ENDINGS = [("returns", None), ("sigterm", SystemExit)]


def stub_build(directory, now=None, url="", public=False):
    """The seed is not what these tests check: the folder gets the database file that the run looks for, and no more."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "hub.sqlite").touch()
    return demo.prepare(directory, url, public)


def stub_server(monkeypatch, tmp_path, ending):
    """Built, then 'run' in place of the relay and the server, which end the way `ending` says. Returns the folders
    the demo ran in; temporary folders are made under tmp_path."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(screen_binary, "prepare", lambda: None)
    monkeypatch.setattr(demo, "build", stub_build)
    running = []

    def run(*, settings, **kw):
        running.append(settings.db_path.parent)
        assert settings.db_path.exists()
        if ending == "sigterm":
            os.kill(os.getpid(), signal.SIGTERM)

    monkeypatch.setattr(serving, "run", run)
    return running


@pytest.mark.parametrize("ending,raised", ENDINGS)
def test_the_temporary_folder_goes_when_the_demo_stops(tmp_path, monkeypatch, ending, raised):
    running = stub_server(monkeypatch, tmp_path, ending)
    with pytest.raises(raised) if raised else contextlib.nullcontext():
        demo.main([])
    [folder] = running
    assert folder.parent == tmp_path and folder.name.startswith("tico-demo-") and not folder.exists()


@pytest.mark.parametrize("ending,raised", ENDINGS)
def test_a_data_dir_is_never_removed(tmp_path, monkeypatch, ending, raised):
    running = stub_server(monkeypatch, tmp_path, ending)
    data = tmp_path / "kept"
    with pytest.raises(raised) if raised else contextlib.nullcontext():
        demo.main(["--data-dir", str(data)])
    assert running == [data] and (data / "hub.sqlite").exists()
    assert not any(tmp_path.glob("tico-demo-*"))  # and no temporary folder was made for it


def real_clock_at(monkeypatch, moment):
    """The machine's clock as the usage-limit overlay reads it (`datetime.now`), set to `moment`."""
    clock = type("RealClock", (datetime,), {"now": classmethod(lambda cls, tz=None: moment)})
    monkeypatch.setattr(usage_limits, "datetime", clock)


def test_the_usage_windows_follow_the_demo_clock_not_the_machines(monkeypatch):
    real_clock_at(monkeypatch, datetime(2026, 9, 25, 7, 0, 1, tzinfo=timezone.utc))
    with demo_seed.fixed(demo_seed.Clock(NOW)):
        assert usage_limits.bounds() == usage_limits.bounds(NOW)
