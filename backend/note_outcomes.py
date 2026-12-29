"""Live, evidence-based outcomes for notes handed to tasks."""

import re

from . import hubdb as H


def outcome(conn, record, actor='', owner=False):
    return outcomes(conn, [record], actor, owner)[0]


def outcomes(conn, records, actor='', owner=False):
    """Each record's outcome, in order: the tasks they went to, those tasks' follow-ups and waits are read together."""

    def readable(row):
        return owner or actor and actor in (row['owner_id'], row['requester_id'])

    tasks, children = {}, {}
    for part in H.chunks({task_id for record in records if (task_id := _task_id(record))}):
        marks = ','.join('?' * len(part))
        for row in conn.execute(f'SELECT * FROM tasks WHERE id IN ({marks})', part):
            if readable(row):
                tasks[row['id']], children[row['id']] = dict(row), []
    for part in H.chunks(tasks):
        marks = ','.join('?' * len(part))
        for row in conn.execute(
            f"SELECT l.from_task_id,t.id,t.title,t.status,t.owner_id,t.requester_id FROM (SELECT DISTINCT "
            f"from_task_id,to_task_id FROM links WHERE from_task_id IN ({marks})) l "
            "JOIN tasks t ON t.id=l.to_task_id ORDER BY t.created_at,t.id",
            part,
        ):
            if readable(row):
                children[row['from_task_id']].append(row)
    # An open task waiting on someone else says on whom (waiting_on), in place of its note.
    opened = [task_id for task_id, task in tasks.items() if task['status'] == 'open']
    waits = H.task_waits(conn, opened) if opened else {}
    return [_outcome(record, tasks, children, waits) for record in records]


def _task_id(record):
    return (record.get('delivery') or {}).get('task_id') or (record.get('sent') or {}).get('task')


def _outcome(record, tasks, children, waits):
    sent = record.get('sent') or {}
    delivery = record.get('delivery') or {}
    task_id = _task_id(record)
    base = {'bot': sent.get('slug') or delivery.get('destination'), 'task_id': task_id}
    if not task_id:
        status = delivery.get('status')
        return dict(
            base,
            status=status or ('sent' if sent else 'not_sent'),
            summary=(
                'Delivery failed. Retry sending this note.'
                if status == 'error'
                else 'Processing and delivery are pending.'
                if status == 'pending'
                else 'Sent; no linked task outcome is available.'
                if sent
                else 'Not sent to a bot yet.'
            ),
        )
    task = tasks.get(task_id)
    if not task:
        return dict(base, status='sent', summary='Sent; the task outcome is unavailable to this account.')
    followups = children[task_id]
    # Quote the actual latest task note, never synthesize completion from a delivery receipt.
    note = task.get('note') or ''
    waiting = waits.get(task_id)
    if waiting and waiting[0].ask:
        note = waiting[0].line
    else:
        note = note.split('\n\n', 1)[0]
    note = re.sub(r'\[([^\]]+)\]\([^)]+\)', r'\1', note)
    note = re.sub(r'\s+', ' ', note).strip()
    if len(note) > 300:
        note = note[:297].rsplit(' ', 1)[0] + '…'
    fallback = {
        'open': 'Delivered; awaiting review.',
        'done': 'Review completed; no outcome summary was recorded.',
        'closed': 'Review closed; no outcome summary was recorded.',
    }
    complete = sum(t['status'] in ('done', 'closed') for t in followups)
    return dict(
        base,
        bot=task['owner_id'].removeprefix('bot:'),
        status=task['status'],
        summary=note or fallback.get(task['status'], 'No outcome reported yet.'),
        updated_at=task['updated_at'],
        followups=len(followups),
        completed_followups=complete,
        open_followups=len(followups) - complete,
        tasks=[{'id': t['id'], 'title': t['title'], 'status': t['status']} for t in followups],
    )
