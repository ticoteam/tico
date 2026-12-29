import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { QueryObserver } from '@tanstack/react-query';
import { act } from '@testing-library/react';
import { queryClient } from '@/data/query-client';
import { keys } from '@/data/keys';
import { FakeEventSource, frame, message, messageFrame, opening, task, taskFrame, AT } from './fake-stream';
import { flushFrame } from './frame';
import { HEAVY_GAP_MS, type TaskList, type Timeline, onRefetch, removeMessage, resetPatchState, upsertMessage } from './patch';
import { startLive, stopLive } from './stream';

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'Date'] });
  FakeEventSource.all = [];
  vi.stubGlobal('EventSource', FakeEventSource);
  startLive();
  FakeEventSource.last.feed(opening(900));
});

afterEach(() => {
  stopLive();
  queryClient.clear();
  expect(vi.getTimerCount()).toBe(0);
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

const open = ['tasks', 'list', { status: 'open', pipeline: 'p1' }];

it('reads every list again on any change to a task on its pipeline but its status line, and skips shelf counts when status did not touch them', () => {
  const shelf = keys.tasks.shelfCount({ pipeline: 'p1', status: 'done', sort: 'finished', limit: 1 });
  const every = ['tasks', 'list', { status: 'open', claimable: 'true' }];
  const held = [open, every, shelf];
  let seq = 900;
  const reads = (kind: string, t: ReturnType<typeof task> | null, extra: Record<string, unknown> = {}) => {
    resetPatchState();
    queryClient.setQueryData(open, { tasks: [task('t1')], cursor: '900.x' });
    queryClient.setQueryData(every, { tasks: [task('t1')], cursor: '900.x' });
    queryClient.setQueryData(shelf, { tasks: [], counts: { total: 3 } });
    seq++;
    FakeEventSource.last.feed(frame(seq, 'tasks', { seq, actor: 'human:p1', at: AT, id: 't1', kind, kinds: [kind], ...(t && { task: t }), ...extra }));
    flushFrame();
    return held.map((key) => !!queryClient.getQueryState(key)?.isInvalidated);
  };
  const on = (over: Record<string, unknown> = {}) => task('t1', { pipeline_id: 'p1', stage_id: 's1', version: 2, ...over });
  expect(reads('run', on({ status_line: 'working' })), 'its status line').toEqual([false, false, false]);
  expect(reads('status', on({ status_line: 'paused' })), 'what lets its agent run').toEqual([false, false, false]);
  // open-task edits read lists again, but do not move the Done shelf count
  for (const [kind, over] of [['update', { title: 'Renamed' }], ['relation', {}], ['snooze', { snoozed: true }], ['insert', {}]] as const)
    expect(reads(kind, on(over)), kind).toEqual([true, true, false]);
  expect(reads('delete', null, { gone: true }), 'gone').toEqual([true, true, true]);
  // a task on another pipeline moves nothing of this one's reads, only of those across every pipeline
  expect(reads('tags', on({ pipeline_id: 'p2' })), 'labelled on another pipeline').toEqual([false, true, false]);
  expect(reads('update', on({ pipeline_id: 'p3' }), { was: { owner: 'bot:b1', status: 'open', pipeline: 'p2' } }), 'moved between two others').toEqual([false, true, false]);
  expect(reads('update', on({ pipeline_id: 'p2' }), { was: { owner: 'bot:b1', status: 'open', pipeline: 'p1' } }), 'moved off this one while open').toEqual([true, true, false]);
  expect(reads('update', on({ pipeline_id: 'p2' }), { was: { owner: 'bot:b1', status: 'open' } }), 'moved from a pipeline it does not name while open').toEqual([true, true, false]);
  expect(reads('update', on({ status: 'done', pipeline_id: 'p2' }), { was: { owner: 'bot:b1', status: 'done', pipeline: 'p1' } }), 'done task moved off this one').toEqual([false, false, true]);
  // the rows stay as the server last gave them until it answers: nothing is spliced in or out by a filter here
  reads('update', on({ status: 'done' }), { was: { owner: 'bot:b1', status: 'open' } });
  expect(queryClient.getQueryData<TaskList>(open)?.tasks).toEqual([task('t1')]);
  resetPatchState();
});

it('reads each shelf count only when a task event may change that shelf (and fails safe on incomplete or bulk events)', () => {
  const done = keys.tasks.shelfCount({ pipeline: 'p1', status: 'done', sort: 'finished', limit: 1 });
  const closed = keys.tasks.shelfCount({ pipeline: 'p1', status: 'closed', sort: 'finished', limit: 1 });
  const snoozed = keys.tasks.shelfCount({ pipeline: 'p1', status: 'open', snoozed: 'only', limit: 1 });
  const shelves = [done, closed, snoozed];
  let seq = 950;
  const check = (event: Record<string, unknown>) => {
    resetPatchState();
    for (const key of shelves) queryClient.setQueryData(key, { tasks: [], counts: { total: 2 } });
    seq++;
    FakeEventSource.last.feed(frame(seq, 'tasks', { seq, actor: 'human:p1', at: AT, id: 't1', ...event }));
    flushFrame();
    return shelves.map((key) => !!queryClient.getQueryState(key)?.isInvalidated);
  };
  const t = (over: Record<string, unknown> = {}) => task('t1', { pipeline_id: 'p1', stage_id: 's1', version: 2, ...over });
  // Routine open-task changes touch none of the three shelf counts
  expect(check({ kind: 'update', kinds: ['update'], task: t({ title: 'Renamed' }) }), 'open rename').toEqual([false, false, false]);
  expect(check({ kind: 'update', kinds: ['update', 'visit'], task: t({ stage_id: 's2' }) }), 'open stage move').toEqual([false, false, false]);
  expect(check({ kind: 'insert', kinds: ['insert'], task: t() }), 'open insert').toEqual([false, false, false]);
  expect(check({ kind: 'update', kinds: ['update'], task: t({ owner_id: 'bot:b2' }), was: { owner: 'bot:b1', status: 'open', pipeline: 'p1' } }), 'open owner change').toEqual([false, false, false]);
  // Snooze / unsnooze / blocking relation / edits on a snoozed task move only Snoozed
  expect(check({ kind: 'snooze', kinds: ['snooze'], task: t({ snoozed: true }) }), 'snoozed').toEqual([false, false, true]);
  expect(check({ kind: 'snooze', kinds: ['snooze'], task: t({ snoozed: false }) }), 'unsnoozed').toEqual([false, false, true]);
  expect(check({ kind: 'relation', kinds: ['relation'], task: t({ snoozed: false }) }), 'blocking relation').toEqual([false, false, true]);
  expect(check({ kind: 'update', kinds: ['update'], task: t({ snoozed: true, title: 'Still snoozed' }) }), 'snoozed edited').toEqual([false, false, true]);
  // Coalesced status bounce (open -> done -> open): was.status and task.status are both open, so fail safe
  expect(check({ kind: 'update', kinds: ['update'], task: t({ status: 'open' }), was: { owner: 'bot:b1', status: 'open', pipeline: 'p1' } }), 'coalesced single-kind bounce').toEqual([true, true, true]);
  expect(check({ kind: 'update', kinds: ['update', 'visit'], task: t({ status: 'open', owner_id: 'bot:b2' }), was: { owner: 'bot:b1', status: 'open', pipeline: 'p1' } }), 'coalesced multi-kind with was').toEqual([true, true, true]);
  // Status transitions read only the affected shelves
  expect(check({ kind: 'update', kinds: ['update'], task: t({ status: 'done' }), was: { owner: 'bot:b1', status: 'open', pipeline: 'p1' } }), 'open -> done').toEqual([true, false, true]);
  expect(check({ kind: 'update', kinds: ['update'], task: t({ status: 'open' }), was: { owner: 'bot:b1', status: 'done', pipeline: 'p1' } }), 'done -> open').toEqual([true, false, true]);
  expect(check({ kind: 'update', kinds: ['update'], task: t({ status: 'closed' }), was: { owner: 'bot:b1', status: 'done', pipeline: 'p1' } }), 'done -> closed').toEqual([true, true, false]);
  expect(check({ kind: 'update', kinds: ['update'], task: t({ status: 'done', title: 'Edited done' }) }), 'done edited').toEqual([true, false, false]);
  expect(check({ kind: 'update', kinds: ['update'], task: t({ status: 'closed', title: 'Edited closed' }) }), 'closed edited').toEqual([false, true, false]);
  // Fail-safe on gone, missing row/status, missing was.status, and bulk
  expect(check({ kind: 'delete', kinds: ['delete'], gone: true }), 'gone').toEqual([true, true, true]);
  expect(check({ kind: 'update', kinds: ['update'] }), 'no task row').toEqual([true, true, true]);
  expect(check({ kind: 'update', kinds: ['update'], task: t({ status: undefined }) }), 'missing status').toEqual([true, true, true]);
  expect(check({ kind: 'update', kinds: ['update'], task: t(), was: { owner: 'bot:b1', pipeline: 'p1' } }), 'was without status').toEqual([true, true, true]);
  expect(check({ kind: 'bulk', kinds: ['bulk'], bulk: true }), 'bulk').toEqual([true, true, true]);
  resetPatchState();
});

it('reads an agent sidebar again when it changed, and not on an ordinary task change', () => {
  const held = (slug: string) => {
    queryClient.setQueryData(['team', 'tabs', slug], { tabs: [], widgets: [] });
    queryClient.setQueryData(['team', 'pins', slug], { pins: [{ item: 'page:f1', page: { file_id: 'f1' } }] });
  };
  const stale = (key: unknown[]) => queryClient.getQueryState(key)?.isInvalidated;
  held('ops');
  held('sales');
  FakeEventSource.last.feed(frame(901, 'bots', { bot: 'b-sales', status: null, sidebar: 'sales' }));
  flushFrame();
  expect([stale(['team', 'tabs', 'sales']), stale(['team', 'pins', 'sales'])]).toEqual([true, true]);
  expect([stale(['team', 'tabs', 'ops']), stale(['team', 'pins', 'ops'])]).toEqual([false, false]);
  FakeEventSource.last.feed(taskFrame(902, task('t9')));
  flushFrame();
  expect([stale(['team', 'pins', 'ops']), stale(['team', 'tabs', 'ops'])]).toEqual([false, false]);
});

it("reads an agent's sidebar again after a read in flight when the sidebar changes meanwhile", async () => {
  const pins = ['team', 'pins', 'ops'];
  const reads: (() => void)[] = [];
  queryClient.setQueryData(pins, { pins: [] });
  const read = () => new Promise((done) => reads.push(() => done({ pins: [] })));
  const seen = new QueryObserver(queryClient, { queryKey: pins, queryFn: read, staleTime: Infinity });
  const stop = seen.subscribe(() => {});
  try {
    void queryClient.invalidateQueries({ queryKey: pins, exact: true });
    expect(reads).toHaveLength(1);
    // the pin moves while that read is out: its reply may predate the move, so the sidebar reads once more after it
    FakeEventSource.last.feed(frame(901, 'bots', { bot: 'b-ops', status: null, sidebar: 'ops' }));
    flushFrame();
    await act(async () => {
      reads.splice(0).forEach((go) => go());
    });
    expect(reads).toHaveLength(1);
  } finally {
    stop();
  }
});

it('refreshes only the agent whose run state changed', () => {
  const payer = (bot: string) => [...keys.team.paidBy(), bot, true];
  queryClient.setQueryData(payer('ops'), { last_turn: null });
  queryClient.setQueryData(payer('sales'), { last_turn: null });
  FakeEventSource.last.feed(frame(901, 'runs', { bot_id: 'sales', output: { kind: 'text' } }));
  FakeEventSource.last.feed(frame(902, 'runs', { bot_id: 'ops', state: 'queued' }));
  flushFrame();
  expect(queryClient.getQueryState(payer('ops'))?.isInvalidated).toBe(true);
  expect(queryClient.getQueryState(payer('sales'))?.isInvalidated).toBe(false);
});

describe('tasks', () => {
  it('read a task’s children again when one is filed under it or one of them changes, not for a status line', async () => {
    const parent = ['tasks', 'detail', 't1'];
    let reads = 0;
    queryClient.setQueryData(parent, { ...task('t1'), children: [] });
    const seen = new QueryObserver(queryClient, { queryKey: parent, queryFn: () => (reads++, { ...task('t1'), children: [] }), staleTime: Infinity });
    const stop = seen.subscribe(() => {});
    const after = async (text: string) => {
      FakeEventSource.last.feed(text);
      flushFrame();
      await act(() => vi.advanceTimersByTimeAsync(1000)); // past the gap between two reads of one key
      return reads;
    };
    try {
      // a review filed: the relation's event, then the task's own update in the same frame, which must not hide it
      expect(await after(taskFrame(901, task('t1', { version: 2 }), 'relation') + taskFrame(902, task('t1', { version: 3 })))).toBe(1);
      // the review ends, or reopens: the task above it, found by its parent_id, reads its children again
      expect(await after(taskFrame(903, task('t2', { parent_id: 't1', status: 'done', version: 2 })))).toBe(2);
      expect(await after(taskFrame(904, task('t2', { parent_id: 't1', status: 'open', version: 3 })))).toBe(3);
      // its agent moved on: nothing the task above holds changed
      expect(await after(taskFrame(905, task('t2', { parent_id: 't1', status: 'open', version: 4, status_line: 'working' }), 'run'))).toBe(3);
    } finally {
      stop();
    }
  });

  it('read the task above once for a frame of its sub-tasks’ changes, never a read per sub-task', async () => {
    const parent = ['tasks', 'detail', 't1'];
    let reads = 0;
    queryClient.setQueryData(parent, { ...task('t1'), children: [] });
    const seen = new QueryObserver(queryClient, { queryKey: parent, queryFn: () => (reads++, { ...task('t1'), children: [] }), staleTime: Infinity });
    const stop = seen.subscribe(() => {});
    try {
      let text = '';
      for (let n = 2; n <= 9; n++) text += taskFrame(900 + n, task(`t${n}`, { parent_id: 't1', status: 'done', version: 2 }));
      FakeEventSource.last.feed(text);
      flushFrame();
      await act(() => vi.advanceTimersByTimeAsync(2000));
      expect(reads).toBe(1);
    } finally {
      stop();
    }
  });

  it('read an open task’s waits again when a paid shot to reconcile comes, when who it waits on moves, and when it goes', async () => {
    const detail = ['tasks', 'detail', 't1'];
    const shot = { state: 'person', who: 'human:p1', line: 'Reconcile 1 shot: Intro', requirement_id: 'paid_render:t1', shots: ['shot_a'] };
    let server: unknown[] = [];
    const reads: (() => void)[] = [];
    const read = () => {
      const waits = [...server];
      return new Promise((done) => reads.push(() => done({ ...task('t1'), waits })));
    };
    queryClient.setQueryData(detail, { ...task('t1'), waits: [] });
    const seen = new QueryObserver(queryClient, { queryKey: detail, queryFn: read, staleTime: Infinity });
    const stop = seen.subscribe(() => {});
    const waits = () => queryClient.getQueryData<{ waits: unknown[] }>(detail)?.waits;
    try {
      server = [shot];
      FakeEventSource.last.feed(taskFrame(901, task('t1', { version: 1 }), 'shots'));
      flushFrame();
      await act(async () => {
      reads.splice(0).forEach((go) => go());
    });
      expect(waits()).toEqual([shot]);
      // another person now has the card: an ordinary update reads the shot's wait again, with who it waits on
      server = [{ ...shot, who: 'human:p2' }];
      FakeEventSource.last.feed(taskFrame(902, task('t1', { version: 2, owner_id: 'human:p2' })));
      flushFrame();
      await act(() => vi.advanceTimersByTimeAsync(1000));
      await act(async () => {
        reads.splice(0).forEach((go) => go());
      });
      expect(waits()).toEqual([{ ...shot, who: 'human:p2' }]);
      server = [];
      FakeEventSource.last.feed(taskFrame(903, task('t1', { version: 2 }), 'shots'));
      flushFrame();
      await act(() => vi.advanceTimersByTimeAsync(1000));
      await act(async () => {
        reads.splice(0).forEach((go) => go());
      });
      expect(waits()).toEqual([]);
    } finally {
      stop();
    }
  });

  it('read a task’s children again when one of them is gone from the reader', () => {
    const parent = ['tasks', 'detail', 't1'];
    queryClient.setQueryData(parent, { ...task('t1'), children: [{ id: 't2', status: 'open', role: 'review' }] });
    FakeEventSource.last.feed(frame(901, 'tasks', { seq: 901, actor: 'human:p1', at: AT, id: 't2', kind: 'delete', kinds: ['delete'], gone: true }));
    flushFrame();
    expect(queryClient.getQueryState(parent)?.isInvalidated).toBe(true);
  });

  it('read an open task again when another task is gone from the reader, after its read out, never aborting it', async () => {
    const detail = ['tasks', 'detail', 't1'];
    const signals: AbortSignal[] = [];
    const reads: (() => void)[] = [];
    queryClient.setQueryData(detail, task('t1', { version: 1 }));
    const seen = new QueryObserver(queryClient, {
      queryKey: detail,
      queryFn: ({ signal }) => {
        signals.push(signal);
        return new Promise((done) => reads.push(() => done(task('t1', { version: 2 }))));
      },
      staleTime: Infinity,
    });
    const stop = seen.subscribe(() => {});
    try {
      FakeEventSource.last.feed(taskFrame(901, task('t1', { version: 2, title: 'First' })));
      flushFrame();
      expect(reads).toHaveLength(1);
      FakeEventSource.last.feed(frame(null, 'tasks', { task_id: 't9', gone: true }));
      FakeEventSource.last.feed(frame(null, 'tasks', { task_id: 't8', gone: true }));
      flushFrame();
      expect(signals[0]?.aborted).toBe(false);
      await act(async () => reads[0]!());
      await act(() => vi.advanceTimersByTimeAsync(1000));
      await vi.waitFor(() => expect(reads).toHaveLength(2));
      await act(async () => reads[1]!());
    } finally {
      stop();
    }
  });

  it('read a case again when its key date changes: the stream row leaves out its matter @live', () => {
    const detail = ['tasks', 'detail', 't1'];
    queryClient.setQueryData(detail, { ...task('t1'), matter: { dates: [{ id: 'd1', done_at: null }] } });
    FakeEventSource.last.feed(frame(901, 'tasks', { seq: 901, actor: 'human:p1', at: AT, id: 't1', kind: 'obligations', kinds: ['obligations'] }));
    flushFrame();
    expect(queryClient.getQueryState(detail)?.isInvalidated).toBe(true);
  });

  it('read a task again when an ask on it is put or answered: who it waits on is in its waits, not the row @live', () => {
    const detail = ['tasks', 'detail', 't1'];
    queryClient.setQueryData(detail, task('t1'));
    FakeEventSource.last.feed(frame(901, 'tasks', { seq: 901, actor: 'bot:qa', at: AT, id: 't1', kind: 'ask', kinds: ['ask'] }));
    flushFrame();
    expect(queryClient.getQueryState(detail)?.isInvalidated).toBe(true);
  });

  it('read a task’s sync pair again when the sync engine holds, pauses or settles it: the row leaves the pair out @live', () => {
    const detail = ['tasks', 'detail', 't1'];
    const sync = [...detail, 'sync'];
    queryClient.setQueryData(detail, task('t1'));
    queryClient.setQueryData(sync, { id: 'p1', state: 'active', fields: [] });
    FakeEventSource.last.feed(taskFrame(901, task('t1'), 'sync'));
    flushFrame();
    expect(queryClient.getQueryState(sync)?.isInvalidated).toBe(true);
    expect(queryClient.getQueryState(detail)?.isInvalidated).toBe(true);
  });

  it('a sync change during the pair’s first read reads it again once that read lands: it may predate a pause @live', async () => {
    const sync = ['tasks', 'detail', 't1', 'sync'];
    const reads: ((v: unknown) => void)[] = [];
    const observer = new QueryObserver(queryClient, { queryKey: sync, queryFn: () => new Promise((go) => reads.push(go)) });
    const stop = observer.subscribe(() => {});
    try {
      expect(reads.length).toBe(1);
      FakeEventSource.last.feed(taskFrame(901, task('t1'), 'sync'));
      flushFrame();
      await act(async () => reads[0]?.({ id: 'p1', state: 'active' }));
      expect(reads.length).toBe(2);
      await act(async () => reads[1]?.({ id: 'p1', state: 'paused' }));
      expect(queryClient.getQueryData<{ state: string }>(sync)?.state).toBe('paused');
    } finally {
      stop();
    }
  });

  it('an ask event that carries the task’s row lands the row, and leaves the task owed its read: a closed task reopens fresh @live', () => {
    const detail = ['tasks', 'detail', 't1'];
    // a task read before and closed since: nothing observes it, so its read waits for the next open
    queryClient.setQueryData(detail, { ...task('t1'), waits: [{ requirement_id: 'r1' }] });
    FakeEventSource.last.feed(taskFrame(901, task('t1', { version: 2, title: 'Renamed' }), 'ask'));
    flushFrame();
    expect(queryClient.getQueryData<{ title: string }>(detail)?.title).toBe('Renamed');
    expect(queryClient.getQueryState(detail)?.isInvalidated).toBe(true);
  });

  it('read a case again when its key date changes even if a later event of the same frame names only the task @live', () => {
    const detail = ['tasks', 'detail', 't1'];
    queryClient.setQueryData(detail, { ...task('t1'), matter: { dates: [{ id: 'd1', done_at: null }] } });
    FakeEventSource.last.feed(frame(901, 'tasks', { seq: 901, actor: 'human:p1', at: AT, id: 't1', kind: 'obligations', kinds: ['obligations'] }));
    FakeEventSource.last.feed(frame(902, 'tasks', { seq: 902, actor: 'human:p1', at: AT, id: 't1', kind: 'update', kinds: ['update'] }));
    flushFrame();
    expect(queryClient.getQueryState(detail)?.isInvalidated).toBe(true);
  });

  it('start a read of a task’s children again when a review ends while an older one is in flight: it ends Reviewed', async () => {
    const parent = ['tasks', 'detail', 't1'];
    const review = (status: string) => ({ id: 't2', status, role: 'review' });
    let server = [review('open')];
    const reads: (() => void)[] = [];
    const read = () => {
      const kids = [...server];
      return new Promise((done) => reads.push(() => done({ ...task('t1'), children: kids })));
    };
    queryClient.setQueryData(parent, { ...task('t1'), children: [review('open')] });
    const seen = new QueryObserver(queryClient, { queryKey: parent, queryFn: read, staleTime: Infinity });
    const stop = seen.subscribe(() => {});
    try {
      // a read starts (the task changed), and sees the review still open
      void queryClient.invalidateQueries({ queryKey: parent, exact: true });
      expect(reads).toHaveLength(1);
      // the review ends before that read answers: it reads again once that read is in
      server = [review('done')];
      FakeEventSource.last.feed(taskFrame(901, task('t2', { parent_id: 't1', status: 'done', version: 2 })));
      flushFrame();
      expect(reads).toHaveLength(1);
      await act(async () => reads[0]!());
      await vi.waitFor(() => expect(reads).toHaveLength(2));
      await act(async () => reads[1]!());
      // the older read is dropped: the pill reads "Reviewed" (features/task reviewOf: no review open, one done)
      expect(queryClient.getQueryData<{ children: unknown[] }>(parent)?.children).toEqual([review('done')]);
    } finally {
      stop();
    }
  });

  it('put a status line in place on a list holding its row, keeping every other row, and read nothing again', () => {
    const [a, b, c] = [task('t1'), task('t2'), task('t3')];
    queryClient.setQueryData<TaskList>(open, { tasks: [a, b, c], cursor: '900.x' });
    FakeEventSource.last.feed(taskFrame(901, task('t2', { status_line: 'working', version: 2 }), 'run'));
    flushFrame();
    const list = queryClient.getQueryData<TaskList<ReturnType<typeof task>>>(open);
    expect(list?.tasks.map((t) => t.id)).toEqual(['t1', 't2', 't3']);
    expect(list?.tasks[0]).toBe(a);
    expect(list?.tasks[2]).toBe(c);
    expect((list?.tasks[1] as { status_line?: string }).status_line).toBe('working');
    expect(queryClient.getQueryState(open)?.isInvalidated).toBe(false);
  });

  it('leave a list row alone when only a task’s links change, and keep its open read’s own: a PR’s checks read rewrites them all day', () => {
    const detail = ['tasks', 'detail', 't2'];
    const row = [{ id: 'l1', task_id: 't2', kind: 'link', url: 'https://acme.atlassian.net/browse/ENG-1', title: 'ENG-1', created_at: AT }];
    // the task's own read says more of each link than a row: what the sync switch reads (features/sync isSyncable)
    const full = [{ ...row[0], source: 'jira', item_type: 'issue', item_key: 'ENG-1', connection_id: 'c1', updated_at: AT, detail: null }];
    queryClient.setQueryData<TaskList>(open, { tasks: [task('t1'), task('t2')], cursor: '900.x' });
    queryClient.setQueryData(detail, { ...task('t2'), links: full, children: [] });
    const syncable = () => {
      const l = queryClient.getQueryData<{ links: { source?: string; item_type?: string; connection_id?: string }[] }>(detail)?.links[0];
      return l?.source === 'jira' && l.item_type === 'issue' && !!l.connection_id;
    };
    // a heartbeat: the row's links say what the open read shows already
    FakeEventSource.last.feed(taskFrame(901, task('t2', { links: row, version: 2 }), 'link'));
    flushFrame();
    expect(queryClient.getQueryData<TaskList>(open)?.tasks[1]).not.toHaveProperty('links');
    expect(queryClient.getQueryData<{ links?: unknown }>(detail)?.links).toEqual(full);
    expect(syncable()).toBe(true);
    expect(queryClient.getQueryState(open)?.isInvalidated).toBe(false);
    expect(queryClient.getQueryState(detail)?.isInvalidated).toBe(false);
    // a link change the open read shows: its links stay whole until the task is read again
    const moved = [{ ...row[0], title: 'ENG-1 renamed' }];
    FakeEventSource.last.feed(taskFrame(902, task('t2', { links: moved, version: 3 }), 'link'));
    flushFrame();
    expect(syncable()).toBe(true);
    expect(queryClient.getQueryState(open)?.isInvalidated).toBe(false);
    expect(queryClient.getQueryState(detail)?.isInvalidated).toBe(true);
    // a link change the task's view shows also writes the task: that one reads the task again, and moves no list
    FakeEventSource.last.feed(frame(903, 'tasks', { seq: 903, actor: 'human:p1', at: AT, id: 't2', kind: 'update', kinds: ['link', 'update'], task: task('t2', { links: moved, version: 4 }) }));
    flushFrame();
    expect(queryClient.getQueryState(open)?.isInvalidated).toBe(false);
    expect(syncable()).toBe(true);
  });

  it('read an open task again after a read out when a status line is put in it: that read may answer from before it', async () => {
    const detail = ['tasks', 'detail', 't1'];
    const reads: (() => void)[] = [];
    queryClient.setQueryData(detail, task('t1', { version: 1 }));
    const seen = new QueryObserver(queryClient, {
      queryKey: detail,
      queryFn: () => new Promise((done) => reads.push(() => done(task('t1', { version: 1 })))),
      staleTime: Infinity,
    });
    const stop = seen.subscribe(() => {});
    try {
      void seen.refetch();
      expect(reads).toHaveLength(1);
      FakeEventSource.last.feed(taskFrame(901, task('t1', { version: 2, lane: 'working' }), 'run'));
      flushFrame();
      expect(queryClient.getQueryData<{ lane?: string }>(detail)?.lane).toBe('working');
      // the old read lands over it; one more read follows it
      await act(async () => reads[0]!());
      await act(() => vi.advanceTimersByTimeAsync(1000));
      await vi.waitFor(() => expect(reads).toHaveLength(2));
      await act(async () => reads[1]!());
    } finally {
      stop();
    }
  });

  it('skip a status line the list was read after, and one older than the row held', () => {
    const held = { tasks: [task('t1', { version: 5 })], cursor: '950.x' };
    queryClient.setQueryData<TaskList>(open, held);
    FakeEventSource.last.feed(taskFrame(940, task('t1', { version: 6, status_line: 'working' }), 'status'));
    FakeEventSource.last.feed(taskFrame(960, task('t1', { version: 4, status_line: 'paused' }), 'status'));
    flushFrame();
    expect(queryClient.getQueryData(open)).toBe(held);
  });

  describe('an edit that moves no task', () => {
    const board = ['tasks', 'list', { pipeline: 'p1', status: 'open', per_stage_limit: 2, counts: 'stage', brief: true }];
    const at = (id: string, over: Record<string, unknown> = {}) => task(id, { pipeline_id: 'p1', stage_id: 's1', created_at: '2026-09-01T00:00:00Z', ...over });
    const held = () => ({ tasks: [at('t1', { rank: 1 }), at('t2', { rank: 2 }), at('t5', { stage_id: 's2', rank: 1 })], counts: { total: 9, stage: { s1: 8, s2: 1 } } });
    let seq = 900;
    /** Whether the board, read at change `cursor`, is read again after one change. */
    const reads = (t: ReturnType<typeof task>, kinds = ['update'], key: unknown[] = board, cursor = 900) => {
      seq++;
      resetPatchState();
      queryClient.setQueryData(key, { ...held(), cursor: `${cursor}.x` });
      FakeEventSource.last.feed(frame(seq, 'tasks', { seq, actor: 'human:p1', at: AT, id: t.id, kind: kinds.at(-1), kinds, task: t }));
      flushFrame();
      return queryClient.getQueryState(key)?.isInvalidated;
    };
    beforeEach(() => void (seq = 900));
    const row = (id: string) => queryClient.getQueryData<TaskList<ReturnType<typeof task>>>(board)?.tasks.find((t) => t.id === id);

    it('goes on its card and reads no list again', () => {
      expect(reads(at('t2', { rank: 2, version: 2, note: 'Halfway' }))).toBe(false);
      expect(row('t2')).toMatchObject({ note: 'Halfway', version: 2 });
      for (const kinds of [['files'], ['tags', 'update'], ['update', 'visit'], ['answer']]) expect(reads(at('t2', { rank: 2, version: 2 }), kinds), kinds.join()).toBe(false);
    });

    it('reads the list again when the card may move, or the change is to more than its own row', () => {
      for (const over of [{ stage_id: 's2' }, { rank: 0.5 }, { status: 'done' }, { owner_id: 'bot:b9' }, { snoozed: true }, { title: 'Renamed' }])
        expect(reads(at('t2', { rank: 2, version: 2, ...over })), JSON.stringify(over)).toBe(true);
      for (const kind of ['relation', 'snooze', 'insert', 'roles']) expect(reads(at('t2', { rank: 2, version: 2 }), ['update', kind]), kind).toBe(true);
      // a list narrowed by more than its columns: only the server knows whether an edit still matches it
      expect(reads(at('t2', { rank: 2, version: 2 }), ['update'], ['tasks', 'list', { pipeline: 'p1', status: 'open', search: 'ship' }])).toBe(true);
    });

    it('reads nothing for a task the list leaves out: past the rows read of its stage, or snoozed', () => {
      expect(reads(at('t9', { rank: 7 })), 'past the end').toBe(false);
      expect(reads(at('t9', { rank: null })), 'unranked, after every ranked one').toBe(false);
      expect(reads(at('t9', { rank: 1.5 })), 'among the rows read').toBe(true);
      expect(reads(at('t9', { rank: 7 }), ['update', 'visit']), 'maybe moved here').toBe(true);
      expect(reads(at('t9', { rank: 7, stage_id: 's2' })), 'a stage read whole').toBe(true);
      expect(reads(at('t9', { rank: 7, stage_id: 's2', snoozed: true })), 'snoozed').toBe(false);
      expect(row('t9')).toBeUndefined();
    });

    it('reads nothing for a change the list was read after', () => {
      expect(reads(at('t2', { stage_id: 's2', rank: 1 }), ['update', 'visit'], board, seq + 1)).toBe(false);
      expect(row('t2')).toMatchObject({ stage_id: 's1' });
    });

    it.each([
      ['newest', '2026-08-01T00:00:00Z', '2026-10-01T00:00:00Z'],
      ['oldest', '2026-10-01T00:00:00Z', '2026-08-01T00:00:00Z'],
    ])('tells the end of a list by when each task was made (%s)', (sort, past, before) => {
      const key = ['tasks', 'list', { pipeline: 'p1', status: 'open', per_stage_limit: 2, counts: 'stage', brief: true, sort }];
      expect(reads(at('t9', { created_at: past }), ['update'], key)).toBe(false);
      expect(reads(at('t9', { created_at: before }), ['update'], key)).toBe(true);
    });
  });

  it('take a task the reader lost out of every list at once, and read them again', () => {
    queryClient.setQueryData<TaskList>(open, { tasks: [task('t1'), task('t2')], cursor: '900.x' });
    queryClient.setQueryData(['tasks', 'detail', 't2'], task('t2'));
    FakeEventSource.last.feed(frame(null, 'tasks', { task_id: 't2', gone: true }));
    flushFrame();
    expect(queryClient.getQueryData<TaskList>(open)?.tasks.map((t) => t.id)).toEqual(['t1']);
    expect(queryClient.getQueryData(['tasks', 'detail', 't2'])).toBeUndefined();
    expect(queryClient.getQueryState(open)?.isInvalidated).toBe(true);
  });

  it('read a stage by priority again once its first read is in, when a task moved into it while that read was out', async () => {
    const ranked = ['tasks', 'list', { status: 'open', pipeline: 'p1', stage: 's1', sort: 'priority' }];
    const reads: ((rows: unknown[]) => void)[] = [];
    const read = () => new Promise((done) => reads.push((rows) => done({ tasks: rows, cursor: '900.x' })));
    const seen = new QueryObserver(queryClient, { queryKey: ranked, queryFn: read, staleTime: Infinity });
    const stop = seen.subscribe(() => {});
    try {
      expect(reads).toHaveLength(1);
      FakeEventSource.last.feed(taskFrame(901, task('t9', { stage_id: 's1' }), 'move'));
      flushFrame();
      // the first read may be from before the move: it answers, then the heavy list reads again after HEAVY_GAP_MS
      expect(reads).toHaveLength(1);
      await act(async () => reads[0]!([task('t1')]));
      expect(reads).toHaveLength(1);
      await act(() => vi.advanceTimersByTimeAsync(HEAVY_GAP_MS));
      await vi.waitFor(() => expect(reads).toHaveLength(2));
      await act(async () => reads[1]!([task('t9', { stage_id: 's1' }), task('t1')]));
      expect(queryClient.getQueryData<TaskList>(ranked)?.tasks.map((t) => t.id)).toEqual(['t9', 't1']);
    } finally {
      stop();
    }
  });

  it('read a stage by priority again when a row it holds changes, as its place in the order may change', async () => {
    const ranked = ['tasks', 'list', { status: 'open', pipeline: 'p1', stage: 's1', sort: 'priority' }];
    queryClient.setQueryData<TaskList>(ranked, { tasks: [task('t1', { stage_id: 's1' }), task('t2', { stage_id: 's1' })], cursor: '900.x' });
    const reads: number[] = [];
    const seen = new QueryObserver(queryClient, { queryKey: ranked, queryFn: () => (reads.push(1), { tasks: [], cursor: '901.x' }), staleTime: Infinity });
    const stop = seen.subscribe(() => {});
    try {
      expect(reads).toHaveLength(0);
      FakeEventSource.last.feed(taskFrame(901, task('t2', { stage_id: 's1', owner_id: 'human:me', version: 2 })));
      flushFrame();
      await vi.waitFor(() => expect(reads).toHaveLength(1));
    } finally {
      stop();
    }
  });

  it("read a list in the board's queue order again after a read already out, when a row's rank changes meanwhile", async () => {
    const board = ['tasks', 'list', { status: 'open', pipeline: 'p1' }];
    queryClient.setQueryData<TaskList>(board, { tasks: [task('t1', { stage_id: 's1', rank: 1 }), task('t2', { stage_id: 's1', rank: 2 })], cursor: '900.x' });
    const reads: ((rows: unknown[]) => void)[] = [];
    const read = () => new Promise((done) => reads.push((rows) => done({ tasks: rows, cursor: '900.x' })));
    const seen = new QueryObserver(queryClient, { queryKey: board, queryFn: read, staleTime: Infinity });
    const stop = seen.subscribe(() => {});
    try {
      void queryClient.refetchQueries({ queryKey: board, exact: true });
      await vi.waitFor(() => expect(reads).toHaveLength(1));
      FakeEventSource.last.feed(taskFrame(901, task('t2', { stage_id: 's1', rank: 0.5, version: 2 })));
      flushFrame();
      // the read out may be from before the change: it answers, then the heavy list reads again after HEAVY_GAP_MS
      await act(async () => reads[0]!([task('t1', { stage_id: 's1', rank: 1 }), task('t2', { stage_id: 's1', rank: 2 })]));
      expect(reads).toHaveLength(1);
      await act(() => vi.advanceTimersByTimeAsync(HEAVY_GAP_MS));
      await vi.waitFor(() => expect(reads).toHaveLength(2));
      await act(async () => reads[1]!([task('t2', { stage_id: 's1', rank: 0.5, version: 2 }), task('t1', { stage_id: 's1', rank: 1 })]));
      expect(queryClient.getQueryData<TaskList>(board)?.tasks.map((t) => t.id)).toEqual(['t2', 't1']);
    } finally {
      stop();
    }
  });

  it('mark every list stale on a bulk change', () => {
    queryClient.setQueryData<TaskList>(open, { tasks: [], cursor: '900.x' });
    FakeEventSource.last.feed(frame(901, 'tasks', { seq: 901, actor: 'human:p1', at: AT, bulk: true }));
    flushFrame();
    expect(queryClient.getQueryState(open)?.isInvalidated).toBe(true);
  });

  it('invalidates instead of resetting paged lists on live insert so cached rows stay visible while refetching', () => {
    const paged = ['tasks', 'list', { status: 'open', pipeline: 'p1', sort: 'newest' }];
    const initial = { tasks: [task('t1'), task('t2')], cursor: '900.x', next_after: 'k' };
    queryClient.setQueryData<TaskList>(paged, initial);
    FakeEventSource.last.feed(taskFrame(901, task('t9', { status: 'open', pipeline_id: 'p1' }), 'create'));
    flushFrame();
    // Cached rows must remain (not cleared to undefined by resetQueries), and query must be invalidated
    expect(queryClient.getQueryData<TaskList>(paged)?.tasks.map((t) => t.id)).toEqual(['t1', 't2']);
    expect(queryClient.getQueryState(paged)?.isInvalidated).toBe(true);
  });

  it('invalidates task sub-queries when a files event is followed by another event for the same task in one batch', () => {
    const detail = ['tasks', 'detail', 't1'];
    const filesKey = ['tasks', 'detail', 't1', 'files'];
    queryClient.setQueryData(detail, task('t1', { version: 1 }));
    queryClient.setQueryData(filesKey, { files: [] });
    FakeEventSource.last.feed(
      taskFrame(901, task('t1', { version: 2 }), 'files') +
      taskFrame(902, task('t1', { version: 3, title: 'Edited' }), 'update'),
    );
    flushFrame();
    expect(queryClient.getQueryState(filesKey)?.isInvalidated).toBe(true);
  });
});

/** A query on screen whose reads are counted; each read answers when `answer` is called (or at once, `auto`). */
function onScreen(key: unknown[], auto = true) {
  const waiting: (() => void)[] = [];
  let reads = 0;
  const seen = new QueryObserver(queryClient, {
    queryKey: key,
    queryFn: () => {
      reads++;
      return auto ? Promise.resolve({}) : new Promise((done) => waiting.push(() => done({})));
    },
    staleTime: Infinity,
  });
  const stop = seen.subscribe(() => {});
  return { reads: () => reads, answer: () => waiting.shift()?.(), stop };
}

describe("a task list's status lines", () => {
  it('read a list again after its first read when a status line comes while that read is out: it may predate it', async () => {
    const mine = ['tasks', 'list', { owner: 'human:p1', exact: 'true', status: 'open' }];
    const reads: ((v: unknown) => void)[] = [];
    const seen = new QueryObserver(queryClient, { queryKey: mine, queryFn: () => new Promise((go) => reads.push(go)), staleTime: Infinity });
    const stop = seen.subscribe(() => {});
    try {
      expect(reads).toHaveLength(1);
      FakeEventSource.last.feed(taskFrame(901, task('t1', { status_line: 'working', version: 2 }), 'run'));
      flushFrame();
      await act(async () => reads[0]!({ tasks: [task('t1')], cursor: '900.x' }));
      expect(reads).toHaveLength(1);
      await act(() => vi.advanceTimersByTimeAsync(HEAVY_GAP_MS));
      await vi.waitFor(() => expect(reads).toHaveLength(2));
      await act(async () => reads[1]!({ tasks: [task('t1', { status_line: 'working', version: 2 })], cursor: '901.x' }));
    } finally {
      stop();
    }
  });
});

describe('a hidden tab', () => {
  let visibility: DocumentVisibilityState = 'visible';
  const setVisible = (state: DocumentVisibilityState) => {
    visibility = state;
    document.dispatchEvent(new Event('visibilitychange'));
  };
  beforeEach(() => {
    visibility = 'visible';
    Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => visibility });
    Object.defineProperty(document, 'hidden', { configurable: true, get: () => visibility === 'hidden' });
  });
  afterEach(() => {
    setVisible('visible');
    Reflect.deleteProperty(document, 'visibilityState');
    Reflect.deleteProperty(document, 'hidden');
  });

  it('marks what changed stale without reading it, and reads it once as it shows', async () => {
    const letters = onScreen(['letters']);
    try {
      await vi.waitFor(() => expect(letters.reads()).toBe(1));
      setVisible('hidden');
      for (const seq of [901, 902]) {
        FakeEventSource.last.feed(frame(seq, 'letters', { seq, actor: 'human:p1', at: AT }));
        flushFrame();
        await vi.advanceTimersByTimeAsync(2000);
      }
      expect(letters.reads()).toBe(1);
      expect(queryClient.getQueryState(['letters'])?.isInvalidated).toBe(true);
      setVisible('visible');
      await vi.waitFor(() => expect(letters.reads()).toBe(2));
      // shown again with nothing new: nothing read
      setVisible('hidden');
      setVisible('visible');
      await vi.advanceTimersByTimeAsync(2000);
      expect(letters.reads()).toBe(2);
    } finally {
      letters.stop();
    }
  });

  it('still reads a ringing call at once, so its desktop notice shows', async () => {
    const ringing = onScreen(['calls', 'ringing']);
    try {
      await vi.waitFor(() => expect(queryClient.getQueryState(['calls', 'ringing'])?.status).toBe('success'));
      setVisible('hidden');
      FakeEventSource.last.feed(frame(901, 'threads', { seq: 901, actor: 'human:p2', at: AT, kind: 'call.ring', call_id: 'c1' }));
      flushFrame();
      await vi.waitFor(() => expect(ringing.reads()).toBe(2));
    } finally {
      ringing.stop();
    }
  });

    it('defers a reset (read everything again) until it shows', async () => {
    const letters = onScreen(['letters']);
    try {
      await vi.waitFor(() => expect(letters.reads()).toBe(1));
      setVisible('hidden');
      FakeEventSource.last.feed(frame(5000, 'reset', { seq: 5000 }));
      await vi.advanceTimersByTimeAsync(2000);
      expect(letters.reads()).toBe(1);
      setVisible('visible');
      await vi.waitFor(() => expect(letters.reads()).toBe(2));
    } finally {
      letters.stop();
    }
  });

  it('records the exact = key in refetchedAt on flushHidden so a replayed task event joins the gap instead of double-fetching', async () => {
    const key = ['tasks', 'list', { status: 'open', pipeline: 'p1' }];
    const board = onScreen(key);
    try {
      await vi.waitFor(() => expect(queryClient.getQueryState(key)?.status).toBe('success'));
      expect(board.reads()).toBe(1);
      setVisible('hidden');
      FakeEventSource.last.feed(taskFrame(901, task('t1', { title: 'Changed while hidden', version: 2 })));
      flushFrame();
      expect(board.reads()).toBe(1);
      setVisible('visible');
      await vi.waitFor(() => expect(board.reads()).toBe(2));
      await vi.waitFor(() => expect(queryClient.getQueryState(key)?.fetchStatus).toBe('idle'));
      // A replayed task event right after becoming visible must join the heavy gap, not fire a 3rd read at once.
      FakeEventSource.last.feed(taskFrame(902, task('t1', { title: 'Replayed', version: 3 })));
      flushFrame();
      await vi.advanceTimersByTimeAsync(HEAVY_GAP_MS - 100);
      expect(board.reads()).toBe(2);
      await vi.advanceTimersByTimeAsync(100);
      await vi.waitFor(() => expect(board.reads()).toBe(3));
    } finally {
      board.stop();
    }
  });

  it('staggers multiple owed queries when returning from hidden', async () => {
    const a = onScreen(['letters']);
    const b = onScreen(['calendar']);
    try {
      await vi.waitFor(() => expect([a.reads(), b.reads()]).toEqual([1, 1]));
      setVisible('hidden');
      FakeEventSource.last.feed(frame(901, 'letters', { seq: 901, actor: 'human:p1', at: AT }));
      FakeEventSource.last.feed(frame(902, 'calendar', { seq: 902, actor: 'human:p1', at: AT }));
      flushFrame();
      expect([a.reads(), b.reads()]).toEqual([1, 1]);
      setVisible('visible');
      // First owed query reads immediately; second waits for the stagger delay.
      await vi.waitFor(() => expect(a.reads()).toBe(2));
      expect(b.reads()).toBe(1);
      await vi.advanceTimersByTimeAsync(120);
      await vi.waitFor(() => expect(b.reads()).toBe(2));
    } finally {
      a.stop();
      b.stop();
    }
  });
});

describe('slow reads', () => {
  it('coalesces setup area=inbox and threads gone on the heavy throttle without 0ms back-to-back loops', async () => {
    const count = onScreen(['inbox', 'count'], false);
    try {
      await vi.waitFor(() => expect(count.reads()).toBe(1));
      FakeEventSource.last.feed(frame(901, 'setup', { seq: 901, actor: 'human:p1', at: AT, area: 'inbox' }));
      FakeEventSource.last.feed(frame(902, 'threads', { seq: 902, actor: 'human:p1', at: AT, thread_id: 'th1', kind: 'members', gone: true }));
      flushFrame();
      await vi.advanceTimersByTimeAsync(10_000);
      expect(count.reads()).toBe(1);
      count.answer();
      // Must wait HEAVY_GAP_MS after the in-flight read settles instead of chaining a 0ms refetch.
      await vi.advanceTimersByTimeAsync(HEAVY_GAP_MS - 100);
      expect(count.reads()).toBe(1);
      await vi.advanceTimersByTimeAsync(100);
      expect(count.reads()).toBe(2);
      count.answer();
      await vi.advanceTimersByTimeAsync(HEAVY_GAP_MS * 2);
      expect(count.reads()).toBe(2);
    } finally {
      count.stop();
    }
  });

  it('scopes task list refetches by owner, assignee, requester, status and snoozed, failing safe when was omits fields', () => {
    const ownerB1 = ['tasks', 'list', { owner: 'bot:b1', status: 'open', exact: 'true' }];
    const assigneeB1 = ['tasks', 'list', { assignee: 'bot:b1', status: 'open', exact: 'true' }];
    const requesterP1 = ['tasks', 'list', { requester: 'human:p1', status: 'open', exact: 'true' }];
    const doneB1 = ['tasks', 'list', { owner: 'bot:b1', status: 'done', exact: 'true' }];
    const snoozedP1 = ['tasks', 'list', { pipeline: 'p1', status: 'open', snoozed: 'only' }];
    const all = [ownerB1, assigneeB1, requesterP1, doneB1, snoozedP1];
    let seq = 960;
    const check = (event: Record<string, unknown>) => {
      resetPatchState();
      for (const k of all) queryClient.setQueryData(k, { tasks: [], cursor: '950.x' });
      seq++;
      FakeEventSource.last.feed(frame(seq, 'tasks', { seq, actor: 'human:p1', at: AT, id: 't1', ...event }));
      flushFrame();
      return all.map((k) => !!queryClient.getQueryState(k)?.isInvalidated);
    };
    const row = (over: Record<string, unknown> = {}) =>
      task('t1', { pipeline_id: 'p1', owner_id: 'bot:b2', assignee_id: 'bot:b2', requester_id: 'human:p2', status: 'open', version: 2, ...over });

    // Unrelated open task edit: skips all 5 lists
    expect(check({ kind: 'update', kinds: ['update'], task: row() }), 'unrelated open edit').toEqual([false, false, false, false, false]);
    // Open edit on bot:b1's owned task: touches ownerB1 only (not assignee, requester, done, or snoozed)
    expect(check({ kind: 'update', kinds: ['update'], task: row({ owner_id: 'bot:b1' }) }), 'owner open edit').toEqual([true, false, false, false, false]);
    // Open edit on bot:b1's assigned task: touches assigneeB1 only
    expect(check({ kind: 'update', kinds: ['update'], task: row({ assignee_id: 'bot:b1' }) }), 'assignee open edit').toEqual([false, true, false, false, false]);
    // Open edit on human:p1's requested task: touches requesterP1 only
    expect(check({ kind: 'update', kinds: ['update'], task: row({ requester_id: 'human:p1' }) }), 'requester open edit').toEqual([false, false, true, false, false]);
    // Pre-Wave-3 server `was` omits assignee & requester: fails safe for assigneeB1 & requesterP1, still skips unrelated ownerB1 & doneB1
    expect(
      check({ kind: 'update', kinds: ['update'], task: row({ owner_id: 'bot:b3' }), was: { owner: 'bot:b2', status: 'open', pipeline: 'p1' } }),
      'older server was without assignee/requester',
    ).toEqual([false, true, true, false, false]);
    // Post-Wave-3 server `was` includes assignee & requester: skips unrelated assignee & requester too
    expect(
      check({
        kind: 'update',
        kinds: ['update'],
        task: row({ owner_id: 'bot:b3' }),
        was: { owner: 'bot:b2', status: 'open', pipeline: 'p1', assignee: 'bot:b2', requester: 'human:p2' },
      }),
      'newer server was with assignee/requester',
    ).toEqual([false, false, false, false, false]);
    // Task leaves bot:b1 as assignee -> assigneeB1 refetches
    expect(
      check({
        kind: 'update',
        kinds: ['update'],
        task: row({ assignee_id: 'bot:b3' }),
        was: { owner: 'bot:b2', status: 'open', pipeline: 'p1', assignee: 'bot:b1', requester: 'human:p2' },
      }),
      'assignee changed away from b1',
    ).toEqual([false, true, false, false, false]);
    // bot:b1's open task finishes -> touches ownerB1, doneB1, snoozedP1 (not assigneeB1 or requesterP1)
    expect(
      check({
        kind: 'update',
        kinds: ['update'],
        task: row({ owner_id: 'bot:b1', status: 'done' }),
        was: { owner: 'bot:b1', status: 'open', pipeline: 'p1', assignee: 'bot:b2', requester: 'human:p2' },
      }),
      'owner open -> done',
    ).toEqual([true, false, false, true, true]);
    resetPatchState();
  });

  it('routes tasks.detail invalidations through refetchSoon without aborting an in-flight detail read', async () => {
    const detail = ['tasks', 'detail', 't1'];
    const signals: AbortSignal[] = [];
    const reads: (() => void)[] = [];
    queryClient.setQueryData(detail, task('t1', { version: 1 }));
    const seen = new QueryObserver(queryClient, {
      queryKey: detail,
      queryFn: ({ signal }) => {
        signals.push(signal);
        return new Promise((done) => reads.push(() => done(task('t1', { version: 2 }))));
      },
      staleTime: Infinity,
    });
    const stop = seen.subscribe(() => {});
    try {
      FakeEventSource.last.feed(taskFrame(901, task('t1', { version: 2, title: 'First' })));
      flushFrame();
      expect(reads).toHaveLength(1);
      // A second event arrives while the first read is still in flight: must NOT abort the in-flight GET.
      FakeEventSource.last.feed(taskFrame(902, task('t1', { version: 3, title: 'Second' })));
      flushFrame();
      expect(signals[0]?.aborted).toBe(false);
      await act(async () => reads[0]!());
      await act(() => vi.advanceTimersByTimeAsync(1000));
      await vi.waitFor(() => expect(reads).toHaveLength(2));
      await act(async () => reads[1]!());
    } finally {
      stop();
    }
  });
  it("Needs you reads once the read out settles and a gap after it, never back to back", async () => {
    const flow = onScreen(['flow'], false);
    try {
      await vi.waitFor(() => expect(flow.reads()).toBe(1));
      // a change while the first read is out: it waits for that read, then the gap
      FakeEventSource.last.feed(frame(901, 'needs', { seq: 901, actor: 'human:p1', at: AT }));
      flushFrame();
      await vi.advanceTimersByTimeAsync(10_000);
      expect(flow.reads()).toBe(1);
      flow.answer();
      await vi.advanceTimersByTimeAsync(HEAVY_GAP_MS - 100);
      expect(flow.reads()).toBe(1);
      await vi.advanceTimersByTimeAsync(100);
      expect(flow.reads()).toBe(2);
      // more changes while that one is out: one read after it, its gap counted from when it answers
      for (const seq of [902, 903]) {
        FakeEventSource.last.feed(frame(seq, 'needs', { seq, actor: 'human:p1', at: AT }));
        flushFrame();
      }
      await vi.advanceTimersByTimeAsync(HEAVY_GAP_MS * 2);
      expect(flow.reads()).toBe(2);
      flow.answer();
      await vi.advanceTimersByTimeAsync(HEAVY_GAP_MS);
      expect(flow.reads()).toBe(3);
      flow.answer();
      await vi.advanceTimersByTimeAsync(HEAVY_GAP_MS * 2);
      expect(flow.reads()).toBe(3);
    } finally {
      flow.stop();
    }
  });
});

describe('read-again topics', () => {
  it('refreshes the Company Org and Team rosters when an agent joins or leaves the org', () => {
    const rosters = [keys.directory(), keys.groups(), keys.team.groups(), keys.team.agents()];
    for (const key of rosters) queryClient.setQueryData(key, []);
    FakeEventSource.last.feed(frame(901, 'setup', { seq: 901, actor: 'human:p1', at: AT, area: 'org' }));
    flushFrame();
    expect(rosters.map((key) => queryClient.getQueryState(key)?.isInvalidated)).toEqual([true, true, true, true]);
  });

  it('reads the chart again after a first read already in flight when an order is saved or an agent resumes meanwhile', async () => {
    const reads: ((order: string[]) => void)[] = [];
    const read = () => new Promise<string[]>((done) => reads.push(done));
    const seen = new QueryObserver(queryClient, { queryKey: keys.directory(), queryFn: read, staleTime: Infinity });
    const stop = seen.subscribe(() => {});
    try {
      await vi.waitFor(() => expect(reads).toHaveLength(1)); // answered from before the change, still on its way
      FakeEventSource.last.feed(frame(901, 'setup', { seq: 901, actor: 'human:p1', at: AT, area: 'org' }));
      flushFrame();
      expect(reads).toHaveLength(1); // the read out is never aborted
      reads[0]?.(['before']);
      await vi.waitFor(() => expect(reads).toHaveLength(2));
      reads[1]?.(['after']);
      await vi.waitFor(() => expect(queryClient.getQueryData(keys.directory())).toEqual(['after']));
      expect(queryClient.getQueryState(keys.directory())?.isInvalidated).toBe(false);
    } finally {
      stop();
    }
  });

  it("reads the holds on screen again on a `needs` frame, so a held reply follows its hold's decision without polling", () => {
    const held = ['rules', 'holds', 'one', 'h1'];
    queryClient.setQueryData(held, { id: 'h1', state: 'held' });
    FakeEventSource.last.feed(frame(901, 'needs', { seq: 901, actor: 'human:p1', at: AT, count: 0, changed: [], removed: [] }));
    flushFrame();
    expect(queryClient.getQueryState(held)?.isInvalidated).toBe(true);
  });

  it('reads Needs you again only when a `needs` frame names a version other than the one held', () => {
    const list = (version: string) => queryClient.setQueryData(['flow'], { count: 1, items: [], version });
    const needs = (seq: number, version: string) => {
      FakeEventSource.last.feed(frame(seq, 'needs', { seq, actor: 'human:p1', at: AT, count: 1, version, base: version, changed: [], removed: [] }));
      flushFrame();
    };
    const stale = (key: unknown[]) => queryClient.getQueryState(key)?.isInvalidated;
    list('v1');
    queryClient.setQueryData(['flow', 'count'], { count: 1, wakeAt: null });
    needs(901, 'v1');
    expect([stale(['flow']), stale(['flow', 'count'])]).toEqual([false, true]);
    needs(903, 'v2');
    expect(stale(['flow'])).toBe(true);
  });

  it('keeps a read-after-the-one-in-flight ask that comes while a read already waits for its gap', async () => {
    queryClient.setQueryData(['needs'], { items: [] });
    // a plain read of the same key, after the stream's own (which reads after the read in flight)
    const off = onRefetch('needs', () => [['needs']]);
    const spy = vi.spyOn(queryClient, 'invalidateQueries');
    try {
      // the first event reads at once (after-read) and leaves a plain read waiting for the gap; the second asks again
      FakeEventSource.last.feed(frame(901, 'needs', { seq: 901, actor: 'human:p1', at: AT }));
      flushFrame();
      FakeEventSource.last.feed(frame(902, 'needs', { seq: 902, actor: 'human:p1', at: AT }));
      flushFrame();
      spy.mockClear();
      await vi.advanceTimersByTimeAsync(HEAVY_GAP_MS); // Needs you is a slow read: its gap is the longer one
      // the waiting read is made the after-read way (each held query, exactly), not the plain one
      expect(spy.mock.calls.map(([f]) => f)).toContainEqual({ queryKey: ['needs'], exact: true });
      expect(spy.mock.calls.some(([f]) => (f as { refetchType?: string })?.refetchType === 'active')).toBe(false);
    } finally {
      off();
      spy.mockRestore();
    }
  });

  it("reads agents' sidebars and their pins again when a task leaves the reader", () => {
    const held = [['team', 'tabs', 'ops'], ['team', 'pins', 'ops'], ['team', 'pins', 'sales']];
    for (const key of held) queryClient.setQueryData(key, {});
    FakeEventSource.last.feed(frame(null, 'tasks', { task_id: 't1', gone: true }));
    flushFrame();
    expect(held.map((key) => queryClient.getQueryState(key)?.isInvalidated)).toEqual([true, true, true]);
  });

  it("reads agents' pins again when a task's file or page changes, not their sidebars", () => {
    const held = [['team', 'tabs', 'ops'], ['team', 'pins', 'ops']];
    for (const key of held) queryClient.setQueryData(key, {});
    FakeEventSource.last.feed(frame(950, 'tasks', { seq: 950, actor: 'bot:ops', at: AT, task_id: 't1', kinds: ['files'] }));
    flushFrame();
    expect(held.map((key) => !!queryClient.getQueryState(key)?.isInvalidated)).toEqual([false, true]);
  });

  it("reads an agent's Made recently again, its pictures and its whole file list, when a task's file changes or a task leaves the reader", () => {
    const made = ['team', 'files', 'ops', { media: true }];
    const all = ['team', 'files', 'ops'];
    const found = ['team', 'files', 'ops', { q: 'cut' }];
    const keys = [made, all, found];
    const stale = () => keys.map((key) => !!queryClient.getQueryState(key)?.isInvalidated);
    for (const key of keys) queryClient.setQueryData(key, {});
    FakeEventSource.last.feed(frame(951, 'tasks', { seq: 951, actor: 'bot:ops', at: AT, task_id: 't1', kinds: ['files'] }));
    flushFrame();
    expect(stale()).toEqual([true, true, true]);
    vi.advanceTimersByTime(1000); // past the gap between two reads of one key
    for (const key of keys) queryClient.setQueryData(key, {});
    FakeEventSource.last.feed(frame(null, 'tasks', { task_id: 't1', gone: true }));
    flushFrame();
    expect(stale()).toEqual([true, true, true]);
  });

  it("reads an agent's pins again after a read already in flight when a task leaves the reader", async () => {
    const key = ['team', 'pins', 'ops'];
    const reads: (() => void)[] = [];
    const read = () => new Promise((done) => reads.push(() => done({ pins: [] })));
    const seen = new QueryObserver(queryClient, { queryKey: key, queryFn: read, staleTime: Infinity });
    const stop = seen.subscribe(() => {});
    try {
      await vi.waitFor(() => expect(reads).toHaveLength(1)); // a read from before the change, in flight
      FakeEventSource.last.feed(frame(null, 'tasks', { task_id: 't1', gone: true }));
      flushFrame();
      reads[0]?.();
      await vi.waitFor(() => expect(reads).toHaveLength(2));
    } finally {
      stop();
    }
  });

  it('mark the letters list stale on a letters event', () => {
    queryClient.setQueryData(['letters'], []);
    FakeEventSource.last.feed(frame(901, 'letters', { seq: 901, actor: 'human:p1', at: AT }));
    flushFrame();
    expect(queryClient.getQueryState(['letters'])?.isInvalidated).toBe(true);
  });

  describe('a task\'s thread with an open @ of the reader (#4762)', () => {
    const list = (rows: object[]) => ({ pages: [{ rows, next: null }], pageParams: [null] });
    const send = (seq: number, data: object) => FakeEventSource.last.feed(frame(seq, 'threads', { seq, actor: 'human:p1', at: AT, thread_id: 'k1', root_id: 'k1', ...data }));
    const brief = { id: 'k1', title: 'Choose the venue', audience: 'task', root_id: 'k1', parent_id: null, kind: 'task', last_message_at: AT };
    const stale = () => queryClient.getQueryState(keys.threads.list())?.isInvalidated;

    it('reads the list again when the first @ arrives on a thread it never held: activity, then attention', async () => {
      queryClient.setQueryData(keys.threads.list(), list([]));
      send(901, { kind: 'activity', message_id: 'm1', unread: true, unread_count: 1, counters: { last_seq: 1, last_unread_seq: 1 }, thread: brief });
      send(902, { kind: 'attention' });
      flushFrame();
      expect(stale()).toBe(true);
      await vi.runAllTimersAsync();
    });

    it('reads the list again on activity, leaving its rows as the server gave them: a reply may have answered an @', async () => {
      const held = list([{ ...brief, task_id: 'task-1', mentioned: true, me: { unread: 0 } }]);
      queryClient.setQueryData(keys.threads.list(), held);
      send(901, { kind: 'activity', message_id: 'm2', unread: false, unread_count: 0, counters: { last_seq: 2, last_unread_seq: 1 }, thread: brief });
      flushFrame();
      expect(stale()).toBe(true);
      expect(queryClient.getQueryData(keys.threads.list())).toBe(held);
      await vi.runAllTimersAsync();
    });

    it("reads Catch up again on a read, its Dots left to that read (the person's own read takes them at once)", () => {
      const held = { count: 2, ids: ['k1', 'd2'], mentions: [], dms: [{ id: 'k1', with: 'human:p2' }, { id: 'd2', with: 'human:p3' }] };
      queryClient.setQueryData(keys.threads.catchUp(), held);
      send(901, { kind: 'read', last_read_seq: 9 });
      flushFrame();
      expect(queryClient.getQueryState(keys.threads.catchUp())?.isInvalidated).toBe(true);
      expect(queryClient.getQueryData(keys.threads.catchUp())).toBe(held);
    });

    it('removes the thread view and marks catch-up stale on members gone, and marks the list stale on ranked', async () => {
      queryClient.setQueryData(keys.threads.list(), list([{ ...brief, me: { unread: 1 } }]));
      queryClient.setQueryData(keys.threads.view('k1'), { ...brief });
      queryClient.setQueryData(keys.threads.catchUp(), { count: 1 });
      FakeEventSource.last.feed(frame(901, 'threads', { seq: 901, actor: 'human:p1', at: AT, thread_id: 'k1', kind: 'members', gone: true }));
      flushFrame();
      expect(queryClient.getQueryData(keys.threads.view('k1'))).toBeUndefined();
      expect(queryClient.getQueryState(keys.threads.catchUp())?.isInvalidated).toBe(true);
      await vi.runAllTimersAsync();

      queryClient.setQueryData(keys.threads.list(), list([{ ...brief, me: { unread: 0 } }]));
      send(902, { kind: 'ranked' });
      flushFrame();
      expect(stale()).toBe(true);
      await vi.runAllTimersAsync();
    });
  });

  it('mark a call and the live and ringing lists stale on a call change in the threads topic', () => {
    for (const k of [['calls', 'c1'], ['calls', 'c1', 'notes'], ['calls', 'live'], ['calls', 'ringing'], ['calls', 'c2']]) queryClient.setQueryData(k, {});
    FakeEventSource.last.feed(frame(901, 'threads', { seq: 901, actor: 'human:p1', at: AT, thread_id: 'th1', kind: 'call.updated', call_id: 'c1' }));
    flushFrame();
    const stale = (k: string[]) => queryClient.getQueryState(k)?.isInvalidated;
    expect([stale(['calls', 'c1']), stale(['calls', 'c1', 'notes']), stale(['calls', 'live']), stale(['calls', 'ringing'])]).toEqual([true, true, true, true]);
    expect(stale(['calls', 'c2'])).toBe(false);
  });
});

describe('messages', () => {
  const key = ['thread', 'th1', 'timeline'];

  it('upsert into the thread by id, in seq order, and never twice', () => {
    const m1 = message('m1', 'th1', 4400);
    queryClient.setQueryData<Timeline>(key, { messages: [m1], next_cursor: null });
    const m2 = message('m2', 'th1', 4411);
    FakeEventSource.last.feed(messageFrame(901, m2) + messageFrame(902, { ...m2, body: 'Edited', revision: 1 }));
    flushFrame();
    const rows = queryClient.getQueryData<Timeline<ReturnType<typeof message>>>(key)?.messages ?? [];
    expect(rows.map((m) => m.id)).toEqual(['m1', 'm2']);
    expect(rows[0]).toBe(m1);
    expect(rows[1]?.body).toBe('Edited');
  });

  it('place a reply after its sibling’s sub-thread, in an infinite timeline', () => {
    const pages = {
      pages: [
        {
          messages: [
            { ...message('m1', 'th1', 10), depth: 0 },
            { ...message('r1', 'sub1', 11), depth: 1 },
          ],
        },
      ],
      pageParams: [null],
    };
    const next = upsertMessage(pages, 'th1', message('m2', 'th1', 12));
    expect('pages' in next && next.pages[0]?.messages.map((m) => m.id)).toEqual(['m1', 'r1', 'm2']);
    expect(upsertMessage(next, 'th1', message('m2', 'th1', 12))).toBe(next);
    expect(removeMessage(next, 'nope')).toBe(next);
  });

  it('mark a deleted message deleted', () => {
    queryClient.setQueryData<Timeline>(key, { messages: [message('m1', 'th1', 4400)] });
    FakeEventSource.last.feed(
      frame(901, 'messages', {
        seq: 901,
        actor: 'human:p1',
        at: AT,
        id: 'm1',
        conversation_id: 'th1',
        thread_id: 'th1',
        root_id: 'th1',
        message_seq: 4400,
        revision: 2,
        deleted: true,
      }),
    );
    flushFrame();
    expect(queryClient.getQueryData<Timeline>(key)?.messages[0]?.deleted).toBe(true);
  });

  it('applies a delete tombstone to an edited message even when the delete event omits revision', () => {
    queryClient.setQueryData<Timeline>(key, { messages: [{ ...message('m1', 'th1', 4400), revision: 2, body: 'Edited body' }] });
    FakeEventSource.last.feed(
      frame(901, 'messages', {
        seq: 901,
        actor: 'human:p1',
        at: AT,
        id: 'm1',
        conversation_id: 'th1',
        thread_id: 'th1',
        root_id: 'th1',
        message_seq: 4400,
        deleted: true,
      }),
    );
    flushFrame();
    const row = queryClient.getQueryData<Timeline>(key)?.messages[0];
    expect(row?.deleted).toBe(true);
    expect(row?.body).toBeNull();
  });
});
