"""`--kind` was the daily/weekly switch on `tico update`: installed playbooks still pass it, so it parses and is never
sent, and the shipped playbooks read the one feed without it."""

import re
from pathlib import Path

import pytest

from clients import hubcli, remotecli

CATALOG = Path(__file__).resolve().parents[2] / "templates" / "catalog"


@pytest.fixture
def calls(monkeypatch):
    seen = []

    class Api:
        def __init__(self, *args, **kw):
            self.__dict__["_tico_is_agent_ops"] = False

        def get(self, path, /, **query):
            if path == "me":
                return {"actor": "bot:ops", "kind": "bot"}
            seen.append(("GET", path, {k: v for k, v in query.items() if v is not None}))
            return {}

        def post(self, path, body=None, key=None):
            return self.call("POST", path, body, key)

        def call(self, method, path, body=None, key=None, query=None, delegate=False):
            seen.append((method, path, body if body is not None else {k: v for k, v in (query or {}).items()}))
            return {"update": {"id": "u1"}}

    monkeypatch.setattr(remotecli, "Client", Api)
    monkeypatch.setenv("HUB_API_URL", "https://tico.acme.example/api/v2")
    return seen


def run(words):
    return remotecli.run(hubcli.parser().parse_args(words))


def test_an_old_playbooks_kind_flag_parses_and_is_never_sent(calls):
    run(["update", "list", "--kind", "weekly", "--limit", "4"])
    run(["update", "redo", "--day", "2026-11-14", "--kind", "weekly"])
    run(["update", "create", "- Synthetic words", "--kind", "daily"])
    assert [(m, p, {k: v for k, v in b.items() if k != "operation_id"}) for m, p, b in calls] == [
        ("GET", "updates", {"limit": 4}),
        ("POST", "updates/redo", {"day": "2026-11-14"}),
        ("POST", "updates", {"body": "- Synthetic words"}),
    ]


def test_no_shipped_playbook_passes_the_retired_kind():
    used = [
        str(path.relative_to(CATALOG))
        for path in CATALOG.rglob("*.md")
        if re.search(r"tico update (list|redo|create)[^`\n]*--kind", path.read_text())
    ]
    assert used == []
