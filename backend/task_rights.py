"""Task-local inheritance from the current mixed org chart. Never impersonate a report.

Only task parties lend their rights; bot access, asks and credentials keep their
own checks. Inputs and results last no longer than the connection's read snapshot.
"""

from . import org_chain, read_cache


def subjects(c, actor):
    """The caller and everyone below them, using the same parents as people.manages."""
    from . import hubdb as H

    def build():
        # The table check is inside the cached build: a SQL request asks once per private task, and each
        # ask was a sqlite_master read (184 per member request on a 6k-task test hub).
        if not (H.is_bot(actor) or H.is_human(actor)) or not H._has_table(c, "bot_config"):
            return {actor}
        chart, step = org_chain.members(c), org_chain.chart(c)
        me = ('b:' if H.is_bot(actor) else 'p:') + H.actor_id(actor)
        out = {actor}
        if me not in chart:
            return out
        for key, one in chart.items():
            above = org_chain.walk(key, step)
            # Malformed cycles cannot confer authority on their members.
            if me in above and not step(above[-1]):
                out.add(one)
        return out

    # Read only: represents, private_subjects and task_sql take membership and sort copies. A copy per call cost more
    # than the answer (one call per task a visibility check reads).
    return read_cache.value(c, ('task_rights_subjects', actor), build, shared=True)


def represents(c, actor, party):
    return bool(party) and (actor == party or party in subjects(c, actor))


def participant(c, actor, row):
    return any(represents(c, actor, row[k]) for k in ('owner_id', 'requester_id'))


def pipeline_head(c, actor, row):
    """The Manager of the task's pipeline: it works the pipeline's tasks (task_calls.can_work) and changes their labels
    (hubdb._label_writer)."""
    from . import task_engine as E

    pipe = row.get('pipeline_id') and E.pipeline(c, row['pipeline_id']) or {}
    return bool(actor) and actor == pipe.get('manager_id')


def mover(c, actor, row, current=None):
    """A report's mover rights apply only to a task on which that report is a party."""
    from . import hubdb as H

    if current or actor == H.TICO_ACTOR or current is None and H.can_move(c, actor):
        return True
    return any(
        H.is_human(row[k]) and represents(c, actor, row[k]) and H.can_move(c, row[k])
        for k in ('owner_id', 'requester_id')
    )


def private_subjects(c, actor):
    """Private inheritance currently follows bot reports; person-only tasks keep their parties. The shared Assistant
    inherits none and lends none: one Assistant serves everyone, so neither a bot that reports to it nor its own manager
    reads a private task through it."""
    from . import hubdb as H

    shared = H.assistant_actor(c)
    if actor == shared:
        return {actor}
    return {actor, *(subject for subject in subjects(c, actor) if subject.startswith('bot:') and subject != shared)}
