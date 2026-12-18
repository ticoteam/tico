"""Helpers that other tests share, moved out of test_health.py so they import no test file."""

from backend.tests.helpers.getting_started import add_bot
from backend.tests.helpers.onboarding import environment, signed_in


def health_of(api, headers=None):
    body = api.get("/api/v2/health", headers=headers or signed_in()).json()
    return body, {row["id"]: row for row in body["checks"]}


def seat(c, bot, runner):
    """Assign `bot` to the computer `runner` straight in the database (generation 1)."""
    from backend.store import H

    c.execute(
        "INSERT INTO assignments(bot,runner_id,generation,updated_at,updated_by) VALUES(?,?,1,?,'t')",
        (bot, runner, H.now()),
    )
