"""A retired rule override as a company that set it before the key retired still has it (backend/team_rules.py
`RETIRED_KEYS`): a write never adds one any more, so a test stores it the way such a company has it."""

import json


def store_retired(api, *keys):
    """Store `False` for each retired key, as `PUT access/rules` did before the keys retired, and resync access."""
    store = api.app.state.store
    with store.transaction() as c:
        row = c.execute("SELECT value FROM registry_metadata WHERE key='rules'").fetchone()
        rules = json.loads(row[0]) if row else {}
        rules.update(dict.fromkeys(keys, False))
        c.execute(
            "INSERT INTO registry_metadata VALUES('rules',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (json.dumps(rules, sort_keys=True),),
        )
    with store.read() as c:
        api.app.state.auth.sync_access(c)
