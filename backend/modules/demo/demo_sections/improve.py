"""Improve (backend/improve.py): what the Loop Agent proposed this week into the pool, and the brief a person
approved.

The items are written by the same function the Loop Agent's proposals go through (`improve._insert`, after each
target is read as `_native_propose` reads it), sourced to the demo's shared tasks only, and the accepted one is
accepted as Ana by Improve's own Accept, as approving its brief does, which writes the doc through its own path. The brief that carried it is
kept as Improve keeps an approved one.
"""

from backend import docs, improve
from backend.store import H

BY = H.bot_actor(H.LOOP_AGENT)
OWNER = "human:ana"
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
        "task",
        "add",
        "Clear the stale refund requests",
        "Six refund requests from last month are still open with no owner.",
        {"title": "Clear the stale refund requests", "body": "Close or answer each refund request older than 30 days."},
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
                if d["id"] != docs.constitution_id(c)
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
    app = b.api.app

    def accept(c):
        # As approving its brief accepts it: Improve's own Accept, as Ana, through the doc's own path.
        who = app.state.auth.identity_for_actor(c, OWNER)
        sa, docs_ = app.state.improve_services.settings_admin, app.state.docs
        improve.decide(c, app.state.auth, who, sa, docs_, accepted, improve.Decide(do="accept"))

    if accepted:
        b.at(hours=4)
        b.write(accept)

    def approved(c):
        # The brief Ana approved, as Improve keeps it once its OK was used: its asked task and OK ended with it.
        now = H.now()
        c.execute(
            "INSERT INTO improve_briefs(id, title, problem, proposal, seen, item_ids, asked_to, status, created_at, "
            "decided_at, decided_by, expires_at) VALUES (?,?,?,?,1,?,?,'approved',?,?,?,?)",
            (
                "ibr_" + H.new_id(),
                "Shipments miss the carrier",
                "Three late shipments missed the 3 PM carrier cutoff, which the packing doc does not mention.",
                "Add the cutoff to the doc the team packs from.",
                improve._json([accepted]),
                OWNER,
                H.shift(now, hours=-1),
                now,
                OWNER,
                H.shift(now, days=improve.BRIEF_DAYS),
            ),
        )

    if accepted:
        b.write(approved)
