import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { NeedsYouItem } from '@/api/schema';
import { needsWaits } from '@/data/needs';
import { forYouCount, forYouItems, forYouRows, rowKeyOf } from './needs';
import { queryClient } from '@/data';
import { flowCountQuery, flowQuery, flowSnoozedAsksQuery, snoozeForYou, type Flow, type FlowItem } from './queries';

const task = (id: string, entries: { id: string; wait: string; line: string }[]): FlowItem =>
  ({ id, number: 1, title: `Task ${id}`, pipeline_id: 'dev', stage_id: 's1', owner_id: null, late: false, stuck: false, since: '2026-12-01T09:00:00Z', entries }) as unknown as FlowItem;

describe('For you: one row per task', () => {
  const flow = {
    items: [
      task('t1', [
        { id: 'v1:r1', wait: 'r1', line: 'OK the page?' },
        { id: 'v1:r3', wait: 'r3', line: 'OK the host?' },
      ]),
      task('t2', [{ id: 'v2:r2', wait: 'r2', line: 'Ship it?' }]),
    ],
    requests: [],
    itemOrder: ['v1:r1', 'v2:r2', 'v1:r3'],
  };

  it('draws a task with two approvals as one row holding both, each by its own id', () => {
    const rows = forYouRows(flow);
    expect(rows.map((r) => r.id)).toEqual(['t1', 't2']);
    expect(rows[0]!.entries?.map((e) => e.id)).toEqual(['v1:r1', 'v1:r3']);
    expect(rows[0]!.entries?.map((e) => e.wait)).toEqual(['r1', 'r3']);
    expect(forYouCount(flow)).toBe(2);
  });

  it("keys a task's row by its task, so answering the item that leads it draws the same row", () => {
    const before = forYouRows(flow)[0]!;
    const after = forYouRows({ ...flow, items: [task('t1', [{ id: 'v1:r3', wait: 'r3', line: 'OK the host?' }])], itemOrder: ['v1:r3'] })[0]!;
    expect(after.key).not.toBe(before.key);
    expect(rowKeyOf(after)).toBe(rowKeyOf(before));
    expect(rowKeyOf(before)).toBe('task:t1');
  });

  it('lists each item on its own for the Agent bar', () => {
    expect(forYouItems(forYouRows(flow)).map((r) => r.key)).toEqual(['v1:r1', 'v1:r3', 'v2:r2']);
  });
});

describe('needsWaits', () => {
  it("gives each wait of a task's row with the row's task, and any other row as it is", () => {
    const brief = { id: 't1', title: 'Task t1' };
    const row = {
      id: 'v1:r1', kind: 'ask', line: 'OK the page?', since: '1', snoozable: true, task: brief,
      children: [
        { id: 'v1:r1', kind: 'ask', line: 'OK the page?', since: '1', snoozable: true, requirement_id: 'r1' },
        { id: 'v1:r3', kind: 'ask', line: 'OK the host?', since: '2', snoozable: true, requirement_id: 'r3' },
      ],
    } as unknown as NeedsYouItem;
    const waits = needsWaits(row);
    expect(waits.map((w) => [w.id, w.task?.id])).toEqual([['v1:r1', 't1'], ['v1:r3', 't1']]);
    const alone = { id: 'access:a1', kind: 'access', line: 'Ana asks', since: '1', snoozable: true } as unknown as NeedsYouItem;
    expect(needsWaits(alone)).toEqual([alone]);
  });
});

describe('For you reads and snoozes on the wire', () => {
  let sent: { method: string; url: string; body: unknown }[];
  let answer: (url: string) => unknown;
  beforeEach(() => {
    sent = [];
    answer = () => ({});
    vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
      sent.push({ method: init?.method ?? 'GET', url, body: typeof init?.body === 'string' ? JSON.parse(init.body) : null });
      return new Response(JSON.stringify(answer(url)), { status: 200, headers: { 'Content-Type': 'application/json' } });
    });
  });
  afterEach(() => {
    queryClient.clear();
    vi.unstubAllGlobals();
  });
  const snoozedPage = (refs: string[], next: string | null, extra: object = {}) => ({
    items: refs.map((item_ref) => ({ item_ref })),
    next_cursor: next,
    counts: { main: 0, hidden: 0, snoozed: 120, capped: false, lanes: { tasks: 0, threads: 0, mail: 0 } },
    ...extra,
  });
  const cursorOf = (url: string) => new URL(url, 'http://x').searchParams.get('cursor');

  it('reads the count of every item (not flow_count, one per task), and refuses an answer that is not the counts', async () => {
    answer = () => ({ actor: 'human:ana', count: 3, flow_count: 2, snooze_refresh_in_ms: null });
    await expect(queryClient.fetchQuery(flowCountQuery)).resolves.toEqual({ count: 3, wakeAt: null });
    queryClient.clear();
    answer = () => ({ actor: 'human:ana', items: [] });
    await expect(queryClient.fetchQuery({ ...flowCountQuery, retry: false })).rejects.toThrow('without its counts');
  });

  it('snoozes a row at the version it was drawn at, with no read of the Inbox: a row that changed since is refused', async () => {
    const flow: Flow = {
      count: 1,
      items: [{ entries: [{ id: 'v1:r1', wait: 'r1', line: 'Ship it?', version: 'iv-drawn' }] }] as unknown as Flow['items'],
      requests: [{ id: 'access:a1', item_version: 'iv-access' }] as unknown as Flow['requests'],
    };
    queryClient.setQueryData(flowQuery.queryKey, flow);
    await snoozeForYou('v1:r1', '2026-12-07T08:00:00.000Z');
    await snoozeForYou('access:a1', '2026-12-07T08:00:00.000Z');
    await snoozeForYou('v9:r9', '2026-12-07T08:00:00.000Z', 'iv-undo');
    expect(sent.filter((s) => s.method === 'GET')).toEqual([]);
    expect(sent.map((s) => (s.body as { expected_version?: string }).expected_version)).toEqual(['iv-drawn', 'iv-access', 'iv-undo']);
  });

  it('reads every page of snoozed asks, each once, and stops at a cursor it has seen', async () => {
    answer = (url) =>
      ({ '': snoozedPage(['ask:a', 'ask:b'], 'c1'), c1: snoozedPage(['ask:b', 'ask:c'], 'c2'), c2: snoozedPage(['ask:d'], 'c1') })[
        cursorOf(url) ?? ''
      ];
    const read = await queryClient.fetchQuery(flowSnoozedAsksQuery);
    expect(read.items.map((it) => it.item_ref)).toEqual(['ask:a', 'ask:b', 'ask:c', 'ask:d']);
    expect(sent.map((s) => cursorOf(s.url))).toEqual([null, 'c1', 'c2']);
  });

  it('stops with what it has when the order moved under it (reset)', async () => {
    answer = (url) => (cursorOf(url) ? snoozedPage(['ask:z'], null, { reset: true }) : snoozedPage(['ask:a'], 'c1'));
    const read = await queryClient.fetchQuery(flowSnoozedAsksQuery);
    expect(read.items.map((it) => it.item_ref)).toEqual(['ask:a']);
    expect(sent).toHaveLength(2);
  });
});
