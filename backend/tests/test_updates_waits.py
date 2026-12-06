"""What an update request says waits on a person (backend/updates.py): the tasks' real waits (H.task_waits), on
shared tasks only."""

import pytest

from backend import updates
from backend.store import H
from backend.tests.helpers import engine as X

ANA, BEN = "human:ana", "human:ben"
DAY = "2026-11-10"


@pytest.fixture
def c(company):
    with company.transaction() as conn:
        yield conn


def section(text, heading):
    """The lines under `heading` in a request, up to the next heading."""
    lines = text.split("\n")
    start = lines.index(heading) + 1
    out = []
    for line in lines[start:]:
        if not line.startswith("- "):
            break
        out.append(line[2:])
    return out


def ok(c, task, person, line):
    """The bot's open OK of `person` on `task`, of a page it shows."""
    shows = X.shown(c, bot="ops", task_id=task["id"])
    H.task_ask(c, "bot:ops", task["id"], person, line, shows=shows, seen_version=H.task(c, task["id"])["version"])


def test_a_bots_task_with_an_open_ask_to_a_person_waits_on_that_person(c):
    asked = H.task_create(c, ANA, "Renew the Acme domain", "Please.", "bot:ops", lint=False)
    ok(c, asked, BEN, "OK the card that pays for the Acme domain?")
    H.task_create(c, ANA, "Plain work", "Please.", "bot:ops", lint=False)
    private = H.task_create(c, ANA, "Private renewal", "Please.", "bot:ops", lint=False, private=True)
    ok(c, private, ANA, "OK the secret renewal?")
    waiting = section(updates.request_text(c, "ops", DAY), "Waiting on a person:")
    assert len(waiting) == 1 and waiting[0].startswith("Renew the Acme domain (")
    assert H.actor_name(c, BEN) in waiting[0]
