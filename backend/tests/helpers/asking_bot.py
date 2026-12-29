"""A bot that asks people, for tests of what reaches a person: ops, reporting to cpo, with a leased token, and a fake
Decide that finds no rule broken (backend/tests/helpers/task_creation_rule.py)."""

import pytest

from backend.tests.helpers.task_creation_rule import PlainDecide
from backend.tests.helpers.tasks_board import bot_token


@pytest.fixture
def asking_bot(api):
    """(api, the fake Decide, ops's token)."""
    model = PlainDecide(noul=0.05)
    api.app.state.judge = model
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_config SET reports_to='cpo' WHERE bot='ops'")
    return api, model, bot_token(api, "ops")
