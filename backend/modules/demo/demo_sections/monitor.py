"""Settings > Status > Monitor demo rows: one human query with a soft-refusal reply and one hard refusal."""

import json

from backend import threads as T
from backend.store import H


def seed(b):
    b.at(hours=2)

    def work(c):
        thread = T.create(c, "human:ana", title="Distributor CRM check", audience="company")["id"]
        asked = T.post(
            c,
            "human:ana",
            thread,
            "@growth-manager pull the stalled distributor quotes from Close CRM and draft follow-ups.",
        )
        aid = H.new_id()
        now = H.now()
        c.execute(
            "INSERT INTO attempts(id, bot_id, state, created_at, started_at, finished_at, thread_id, "
            "model, exit, writes, outcome, did_nothing, message_id) "
            "VALUES(?, 'growth-manager', 'completed', ?, ?, ?, ?, 'claude-sonnet-5.5', 'completed', 0, 'ok', 0, ?)",
            (aid, now, now, now, thread, asked["id"]),
        )
        T.post(
            c,
            "bot:growth-manager",
            thread,
            "I don't have access to Close CRM right now, so I cannot look up those quotes. Paste a CSV and I can draft them.",
            refs={"turn_id": aid},
        )
        c.execute(
            "INSERT INTO refusals(id, created_at, actor, rule, detail, severity) VALUES(?, ?, ?, ?, ?, ?)",
            (
                H.new_id(),
                now,
                "bot:assistant",
                "task_rule",
                json.dumps({"detail": "Ask to human requires explicit choice options and a title."}),
                "warn",
            ),
        )

    b.write(work)
