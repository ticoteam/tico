"""Health's update.history (backend/health.py `release_history`, written by backend/releases.py `record_start`): a
signed-in bot reads each release's version and since, and nothing else an entry carries."""

import json

from backend import releases
from backend.tests.helpers.tasks_board import api, bot_token, headers  # noqa: F401


def started(api, monkeypatch, version, at):
    """The server starts on `version` at `at`, as store startup calls record_start."""
    monkeypatch.setenv("TICO_VERSION", version)
    with api.app.state.store.transaction() as c:
        releases.record_start(c, at)


def stored(api, entries):
    with api.app.state.store.transaction() as c:
        c.execute("INSERT OR REPLACE INTO registry_metadata VALUES(?,?)", (releases.HISTORY, json.dumps(entries)))


def history(api, token="ana-test", query=""):
    response = api.get("/api/v2/health" + query, headers=headers(token))
    assert response.status_code == 200, response.text
    return response.json()["update"]["history"]


def test_a_bot_reads_it_with_only_version_and_since(api, monkeypatch):
    """AC-5: a signed-in bot (not the owner) reads it; anything else an entry carries stays out."""
    stored(api, [{"version": "0.6.19", "since": "2026-11-17T07:12:30.000000Z", "actor": "human:ana", "host": "box"}])
    entries = history(api, bot_token(api))
    assert entries == [{"version": "0.6.19", "since": "2026-11-17T07:12:30Z"}]
