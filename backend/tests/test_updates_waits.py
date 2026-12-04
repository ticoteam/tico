"""What an update request says waits on a person (backend/updates.py): the tasks' real waits (H.task_waits), on
shared tasks only."""

import pytest

from backend import question_marks, updates
from backend.store import H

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


def test_a_bots_task_with_an_open_ask_to_a_person_waits_on_that_person(c):
    asked = H.task_create(c, ANA, "Renew the Acme domain", "Please.", "bot:ops", lint=False)
    question_marks.ask(c, "bot:ops", asked["id"], BEN, "Which card pays for the Acme domain?")
    H.task_create(c, ANA, "Plain work", "Please.", "bot:ops", lint=False)
    private = H.task_create(c, ANA, "Private renewal", "Please.", "bot:ops", lint=False, private=True)
    question_marks.ask(c, "bot:ops", private["id"], ANA, "Secret question?")
    waiting = section(updates.request_text(c, "ops", DAY), "Waiting on a person:")
    assert len(waiting) == 1 and waiting[0].startswith("Renew the Acme domain (")
    assert H.actor_name(c, BEN) in waiting[0]
