import { describe, expect, it } from 'vitest';
import type { NeedsYouItem } from '@/api/schema';
import { needsRowKey, needsWaits } from '@/data/needs';
import { forYouCount, forYouItems, forYouRows, rowKeyOf } from './needs';
import type { FlowItem } from './queries';

const task = (id: string, entries: { id: string; wait: string; line: string }[]): FlowItem =>
  ({ id, number: 1, title: `Task ${id}`, pipeline_id: 'dev', stage_id: 's1', owner_id: null, late: false, stuck: false, since: '2026-12-01T09:00:00Z', entries }) as unknown as FlowItem;

describe('For you: one row per task', () => {
  const flow = {
    items: [
      task('t1', [
        { id: 'v1:r1', wait: 'r1', line: 'OK the page?' },
        { id: 'qmark:m1', wait: 'qmark:m1', line: 'Which host?' },
      ]),
      task('t2', [{ id: 'v2:r2', wait: 'r2', line: 'Ship it?' }]),
    ],
    requests: [],
    itemOrder: ['v1:r1', 'v2:r2', 'qmark:m1'],
  };

  it('draws a task with an approval and a question as one row holding both, each by its own id', () => {
    const rows = forYouRows(flow);
    expect(rows.map((r) => r.id)).toEqual(['t1', 't2']);
    expect(rows[0]!.entries?.map((e) => e.id)).toEqual(['v1:r1', 'qmark:m1']);
    expect(rows[0]!.entries?.map((e) => e.wait)).toEqual(['r1', 'qmark:m1']);
    expect(forYouCount(flow)).toBe(2);
  });

  it("keys a task's row by its task, so answering the item that leads it draws the same row", () => {
    const before = forYouRows(flow)[0]!;
    const after = forYouRows({ ...flow, items: [task('t1', [{ id: 'qmark:m1', wait: 'qmark:m1', line: 'Which host?' }])], itemOrder: ['qmark:m1'] })[0]!;
    expect(after.key).not.toBe(before.key);
    expect(rowKeyOf(after)).toBe(rowKeyOf(before));
    expect(rowKeyOf(before)).toBe('task:t1');
  });

  it("names every wait on one task by its task's row in Tico's order, and anything else by its own id", () => {
    expect(needsRowKey({ id: 'v1:r1', kind: 'ask', task_id: 't1' })).toBe('task:t1');
    expect(needsRowKey({ id: 'qmark:m1', kind: 'question', task_id: 't1' })).toBe('task:t1');
    expect(needsRowKey({ id: 'qmark:m2', kind: 'question', task_id: null })).toBe('qmark:m2');
    expect(needsRowKey({ id: 'access:a1', kind: 'access' })).toBe('access:a1');
  });

  it('lists each item on its own for the Agent bar', () => {
    expect(forYouItems(forYouRows(flow)).map((r) => r.key)).toEqual(['v1:r1', 'qmark:m1', 'v2:r2']);
  });
});

describe('needsWaits', () => {
  it("gives each wait of a task's row with the row's task, and any other row as it is", () => {
    const brief = { id: 't1', title: 'Task t1' };
    const row = {
      id: 'v1:r1', kind: 'ask', line: 'OK the page?', since: '1', snoozable: true, task: brief,
      children: [
        { id: 'v1:r1', kind: 'ask', line: 'OK the page?', since: '1', snoozable: true, requirement_id: 'r1' },
        { id: 'qmark:m1', kind: 'question', line: 'Which host?', since: '2', snoozable: true, mark_id: 'm1' },
      ],
    } as unknown as NeedsYouItem;
    const waits = needsWaits(row);
    expect(waits.map((w) => [w.id, w.task?.id])).toEqual([['v1:r1', 't1'], ['qmark:m1', 't1']]);
    const alone = { id: 'access:a1', kind: 'access', line: 'Ana asks', since: '1', snoozable: true } as unknown as NeedsYouItem;
    expect(needsWaits(alone)).toEqual([alone]);
  });
});
