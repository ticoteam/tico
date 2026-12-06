"""Improve (backend/improve.py): what the Loop Agent proposed this week on the company's chart, a few waiting and one a
person already accepted.

The items are written by the same function the Loop Agent's proposals go through (`improve._insert`, after each
target is read as `_native_propose` reads it), sourced to the demo's shared tasks only, and the accepted one is
accepted through the API as Ana, which writes the doc through its own path.
"""

from backend import docs, improve
from backend.store import H

BY = H.bot_actor(H.LOOP_AGENT)
# (scope kind, object, op, title, why, what to change). A doc item's target is the newest doc; a setting's, the bot.
ITEMS = (
    (
        "company",
        "consider",
        "add",
        "Add a returns triage bot",
        "Refund requests waited a day or more on four tasks this week before anyone picked them up.",
        {"kind": "add_bot", "detail": "One bot that sorts each return and hands it to Refunds or Quality."},
    ),
    (
        "company",
        "setting",
        "update",
        "Let the Operations Manager run two turns at once",
        "Its weekly register queued behind single vendor checks three times.",
        {"field": "turns_at_once", "value": 2},
    ),
)
ACCEPTED = (
    "company",
    "doc",
    "update",
    "Add the carrier cutoff to {title}",
    "Three late shipments missed the 3 PM carrier cutoff the doc does not mention.",
)


def _shared(c, ids):
    rule, _ = improve._shared_task_sql(c, "")
    return [f"task:{t}" for t in ids if c.execute(f"SELECT 1 FROM tasks WHERE id=? AND {rule}", (t,)).fetchone()][:3]


def seed(b):
    b.at(days=1)

    def work(c):
        refs = _shared(c, list(b.tasks.values()))
        made = []
        for scope, obj, op, title, why, change in ITEMS:
            target = "operations-manager" if obj == "setting" else None
            native, before = None, None
            if target:
                change = {**change, "target": target}
                native = target
                before = c.execute("SELECT revision FROM bot_config WHERE bot=?", (target,)).fetchone()[0]
            fp = improve.fingerprint(scope, "", obj, op, target, title)
            node = improve._node_for(c, scope, "", obj, op, target, change)
            made.append(
                improve._insert(
                    c,
                    scope=(scope, ""),
                    node=node,
                    obj=obj,
                    op=op,
                    native_id=native,
                    title=title,
                    why=why,
                    refs=refs,
                    change=change,
                    before_version=before,
                    fp=fp,
                    task_id=None,
                    by=BY,
                )
            )
        doc = next(
            (
                d
                for d in c.execute(
                    "SELECT id, version, title, body FROM docs WHERE archived=0 AND locked=0 ORDER BY updated_at DESC"
                )
                if d["id"] != docs.constitution_id(c) and not any(m(c, d["id"]) for m in docs.MANAGERS)
            ),
            None,
        )
        if doc is None:
            return None
        scope, obj, op, title, why = ACCEPTED
        title = title.format(title=doc["title"])[:200]
        change = {"target": doc["id"], "body": doc["body"] + "\n\nThe carrier collects at 3 PM: pack before then."}
        return improve._insert(
            c,
            scope=(scope, ""),
            node=("company", ""),
            obj=obj,
            op=op,
            native_id=doc["id"],
            title=title,
            why=why,
            refs=refs,
            change=change,
            before_version=doc["version"],
            fp=improve.fingerprint(scope, "", obj, op, doc["id"], title),
            task_id=None,
            by=BY,
        )

    accepted = b.write(work)
    if accepted:
        b.at(hours=4)
        b.call("POST", f"improve/items/{accepted}", {"do": "accept"})
