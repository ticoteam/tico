import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { QueryObserver } from '@tanstack/react-query';
import { act } from '@testing-library/react';
import { queryClient } from '@/data/query-client';
import { keys } from '@/data/keys';
import { FakeEventSource, frame, message, messageFrame, opening, task, taskFrame, AT } from './fake-stream';
import { flushFrame } from './frame';
import { HEAVY_GAP_MS, type TaskList, type Timeline, onRefetch, patchTaskList, removeMessage, resetPatchState, taskMatches, upsertMessage } from './patch';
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
const done = ['tasks', 'list', { status: 'done', pipeline: 'p1' }];

it('refreshes agent work counts when a queued thread loses a reader', () => {
  const directory = keys.directory();
  queryClient.setQueryData(directory, { actors: [{ id: 'bot:b1', working: true, waiting: 1 }] });
  FakeEventSource.last.feed(frame(901, 'threads', { kind: 'members', thread_id: 't1', gone: true }));
  flushFrame();
  expect(queryClient.getQueryState(directory)?.isInvalidated).toBe(true);
});

it('a shelf’s count reads again for any change on its pipeline but a status line, and for a move off another', () => {
  const shelf = keys.tasks.shelfCount({ pipeline: 'p1', status: 'done', sort: 'finished', limit: 1 });
  let seq = 900;
  const reads = (kind: string, t: ReturnType<typeof task> | null, extra: Record<string, unknown> = {}) => {
    resetPatchState();
    queryClient.setQueryData(shelf, { tasks: [], counts: { total: 3 } });
    seq++;
    FakeEventSource.last.feed(frame(seq, 'tasks', { seq, actor: 'human:p1', at: AT, id: 't1', kind, kinds: [kind], ...(t && { task: t }), ...extra }));
    flushFrame();
    return !!queryClient.getQueryState(shelf)?.isInvalidated;
  };
  const on = (over: Record<string, unknown> = {}) => task('t1', { pipeline_id: 'p1', stage_id: 's1', ...over });
  expect(reads('run', on()), 'its status line').toBe(false);
  // a title may leave a search, a relation may make it wait on someone, a task shared with the reader has no `was`
  expect(reads('update', on({ title: 'Renamed' })), 'a title').toBe(true);
  expect(reads('relation', on()), 'a dependency').toBe(true);
  expect(reads('update', on({ status: 'done' })), 'shared with the reader').toBe(true);
  expect(reads('snooze', on()), 'snoozed or woken').toBe(true);
  expect(reads('delete', null, { gone: true }), 'gone').toBe(true);
  expect(reads('tags', on({ pipeline_id: 'p2' })), 'labelled on another pipeline').toBe(false);
  expect(reads('update', on({ pipeline_id: 'p2' }), { was: { owner: 'bot:b1', status: 'done' } }), 'moved to another pipeline: its old one may be this').toBe(true);
  // the server says where it was: a task that was and is on other pipelines leaves this one's counts alone
  expect(reads('update', on({ pipeline_id: 'p2' }), { was: { owner: 'bot:b1', status: 'done', pipeline: 'p1' } }), 'moved off this one').toBe(true);
  expect(reads('update', on({ pipeline_id: 'p3' }), { was: { owner: 'bot:b1', status: 'open', pipeline: 'p2' } }), 'moved between two others').toBe(false);
  expect(reads('update', on({ pipeline_id: 'p2', status: 'done' }), { was: { owner: 'bot:b1', status: 'open', pipeline: 'p2' } }), 'finished on another').toBe(false);
  resetPatchState();
});

it('reads an agent sidebar again when it changed, and the sidebars counting tasks when a task changed', () => {
  const held = (slug: string, template: string) => {
    queryClient.setQueryData(['team', 'tabs', slug], { tabs: [], widgets: [] });
    queryClient.setQueryData(['team', 'pins', slug], { pins: [{ item: 'card:c1', card: { template } }] });
  };
  const stale = (key: unknown[]) => queryClient.getQueryState(key)?.isInvalidated;
  held('ops', 'tasks_by_stage');
  held('sales', 'stat');
  FakeEventSource.last.feed(frame(901, 'bots', { bot: 'b-sales', status: null, sidebar: 'sales' }));
  flushFrame();
  expect([stale(['team', 'tabs', 'sales']), stale(['team', 'pins', 'sales'])]).toEqual([true, true]);
  expect([stale(['team', 'tabs', 'ops']), stale(['team', 'pins', 'ops'])]).toEqual([false, false]);
  FakeEventSource.last.feed(taskFrame(902, task('t9')));
  flushFrame();
  expect([stale(['team', 'pins', 'ops']), stale(['team', 'tabs', 'ops'])]).toEqual([true, false]);
});

it('reads a sidebar counting tasks again on any change to a task but a run: a snooze, a relation, access lost and won back', () => {
  const pins = ['team', 'pins', 'ops'];
  const send = (seq: number | null, event: Record<string, unknown>) => {
    vi.advanceTimersByTime(1000); // past the gap between two reads of one key
    queryClient.setQueryData(pins, { pins: [{ item: 'card:c1', card: { template: 'tasks_by_stage' } }] });
    FakeEventSource.last.feed(frame(seq, 'tasks', { ...(seq !== null && { seq, actor: 'human:p1', at: AT }), ...event }));
    flushFrame();
    return !!queryClient.getQueryState(pins)?.isInvalidated;
  };
  const t1 = (kind: string, over: Record<string, unknown> = {}) => ({ id: 't1', kind, kinds: [kind], task: task('t1', { pipeline_id: 'p1', stage_id: 's1', ...over }) });
  expect(send(901, t1('run'))).toBe(false);
  expect(send(902, t1('status'))).toBe(false);
  expect(send(903, t1('shots'))).toBe(false);
  expect(send(904, t1('snooze', { snoozed: true }))).toBe(true);
  expect(send(905, t1('snooze', { snoozed: false }))).toBe(true);
  expect(send(906, t1('relation', { snoozed: true }))).toBe(true);
  expect(send(null, { task_id: 't1', gone: true })).toBe(true);
  expect(send(907, t1('update'))).toBe(true); // shared with the reader again, as it was
  expect(send(908, t1('update', { stage_id: 's2' }))).toBe(true);
  expect(send(909, { kind: 'bulk', kinds: ['bulk'], bulk: true })).toBe(true);
  expect(send(910, t1('update', { stage_id: 's1' }))).toBe(true); // back where it was before the bulk change
  expect(send(911, { ...t1('insert'), id: 't2' })).toBe(true);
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

it('reads a sidebar again after its first read when a task changes while that read is out', async () => {
  const pins = ['team', 'pins', 'sales'];
  const reads: (() => void)[] = [];
  const read = () => new Promise((done) => reads.push(() => done({ pins: [{ item: 'card:c1', card: { template: 'tasks_by_stage' } }] })));
  const seen = new QueryObserver(queryClient, { queryKey: pins, queryFn: read, staleTime: Infinity });
  const stop = seen.subscribe(() => {});
  try {
    await act(async () => {});
    expect(reads).toHaveLength(1); // nothing known of it yet
    vi.advanceTimersByTime(1000);
    FakeEventSource.last.feed(taskFrame(901, task('t1', { pipeline_id: 'p1', stage_id: 's2' })));
    flushFrame();
    await act(async () => {
      reads.splice(0).forEach((go) => go());
    });
    expect(reads).toHaveLength(1); // its reply may predate the move: it reads once more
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
  it('keep a task’s children current: one filed is read again, one that ends or reopens lands in place', async () => {
    const parent = ['tasks', 'detail', 't1'];
    const review = (status: string) => ({ id: 't2', status, role: 'review' });
    // The server's children, read when a read starts; each read answers once released.
    let server: unknown[] = [];
    const reads: (() => void)[] = [];
    const read = () => {
      const kids = [...server];
      return new Promise((done) => reads.push(() => done({ ...task('t1'), children: kids })));
    };
    queryClient.setQueryData(parent, { ...task('t1'), children: [] });
    const seen = new QueryObserver(queryClient, { queryKey: parent, queryFn: read, staleTime: Infinity });
    const stop = seen.subscribe(() => {});
    const children = () => queryClient.getQueryData<{ children: unknown[] }>(parent)?.children;
    try {
      // A review filed: the relation's event, then the task's own update in the same frame, which must not hide it.
      server = [review('open')];
      FakeEventSource.last.feed(taskFrame(901, task('t1', { version: 2 }), 'relation'));
      FakeEventSource.last.feed(taskFrame(902, task('t1', { version: 3 })));
      flushFrame();
      expect(reads).toHaveLength(1);
      // It ends before that read answers: its event names a task no read knows yet, so the children are read again.
      server = [review('done')];
      FakeEventSource.last.feed(taskFrame(903, task('t2', { parent_id: 't1', status: 'done', version: 2 })));
      flushFrame();
      expect(reads).toHaveLength(2);
      await act(async () => {
        reads.forEach((go) => go());
      });
      expect(children()).toEqual([review('done')]);
      // Reopened, and done again: each lands in place.
      FakeEventSource.last.feed(taskFrame(904, task('t2', { parent_id: 't1', status: 'open', version: 3 })));
      flushFrame();
      expect(children()).toEqual([review('open')]);
      FakeEventSource.last.feed(taskFrame(905, task('t2', { parent_id: 't1', status: 'done', version: 4 })));
      flushFrame();
      expect(children()).toEqual([review('done')]);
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
      await act(async () => {
      reads.splice(0).forEach((go) => go());
    });
      expect(waits()).toEqual([{ ...shot, who: 'human:p2' }]);
      server = [];
      FakeEventSource.last.feed(taskFrame(903, task('t1', { version: 2 }), 'shots'));
      flushFrame();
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

  it('read a case again when its key date changes: the stream row leaves out its matter @live', () => {
    const detail = ['tasks', 'detail', 't1'];
    queryClient.setQueryData(detail, { ...task('t1'), matter: { dates: [{ id: 'd1', done_at: null }] } });
    FakeEventSource.last.feed(frame(901, 'tasks', { seq: 901, actor: 'human:p1', at: AT, id: 't1', kind: 'obligations', kinds: ['obligations'] }));
    flushFrame();
    expect(queryClient.getQueryState(detail)?.isInvalidated).toBe(true);
  });

  it('read a task again when a ❓ on it is put or cleared: who it waits on is in its waits, not the row @live', () => {
    const detail = ['tasks', 'detail', 't1'];
    queryClient.setQueryData(detail, task('t1'));
    FakeEventSource.last.feed(frame(901, 'tasks', { seq: 901, actor: 'bot:qa', at: AT, id: 't1', kind: 'question', kinds: ['question'] }));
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
    expect(queryClient.getQueryState(detail)?.isInvalidated).toBe(false);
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

  it('a ❓ event that carries the task’s row lands the row, and leaves the task owed its read: a closed task reopens fresh @live', () => {
    const detail = ['tasks', 'detail', 't1'];
    // a task read before and closed since: nothing observes it, so its read waits for the next open
    queryClient.setQueryData(detail, { ...task('t1'), waits: [{ requirement_id: 'qmark:m1' }] });
    FakeEventSource.last.feed(taskFrame(901, task('t1', { version: 2, title: 'Renamed' }), 'question'));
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
      // the review ends before that read answers: it lands at once, and the read starts again
      server = [review('done')];
      FakeEventSource.last.feed(taskFrame(901, task('t2', { parent_id: 't1', status: 'done', version: 2 })));
      flushFrame();
      expect(queryClient.getQueryData<{ children: unknown[] }>(parent)?.children).toEqual([review('done')]);
      expect(reads).toHaveLength(2);
      await act(async () => {
        reads.forEach((go) => go());
      });
      // the older read is dropped: the pill reads "Reviewed" (features/task reviewOf: no review open, one done)
      expect(queryClient.getQueryData<{ children: unknown[] }>(parent)?.children).toEqual([review('done')]);
    } finally {
      stop();
    }
  });

  it('start a list in made order again from its first page for a new task while it has rows past its page, rather than add it past them', () => {
    const event = { seq: 901, id: 't9', kind: 'create', kinds: ['create'], task: task('t9', { status: 'open', pipeline_id: 'p1' }) };
    const held = { tasks: [task('t1'), task('t2')], cursor: '900.x' };
    for (const sort of ['newest', 'oldest']) {
      const paged = patchTaskList({ ...held, next_after: 'k' }, [event], { status: 'open', pipeline: 'p1', sort });
      expect([paged.reset, paged.unsure]).toEqual([true, false]);
      expect(paged.list.tasks.map((t) => t.id)).toEqual(['t1', 't2']);
      // every row read: it lands (the list draws it in its place)
      const whole = patchTaskList({ ...held, next_after: null }, [event], { status: 'open', pipeline: 'p1', sort });
      expect([whole.reset, whole.unsure, whole.list.tasks.map((t) => t.id)]).toEqual([undefined, false, ['t1', 't2', 't9']]);
    }
    // the queue's order adds it as before
    expect(patchTaskList({ ...held, next_after: 'k' }, [event], { status: 'open', pipeline: 'p1' }).list.tasks.map((t) => t.id)).toEqual(['t1', 't2', 't9']);
  });

  it('read a stage by priority again for a task new to it, created or moved in, rather than add it at the end', () => {
    const held = { tasks: [task('t2', { stage_id: 's1' }), task('t1', { stage_id: 's1' })], cursor: '900.x' };
    const params = { status: 'open', pipeline: 'p1', stage: 's1', sort: 'priority' };
    for (const kind of ['create', 'move']) {
      const event = { seq: 901, id: 't9', kind, kinds: [kind], task: task('t9', { status: 'open', pipeline_id: 'p1', stage_id: 's1' }) };
      const out = patchTaskList(held, [event], params);
      expect([out.unsure, out.list]).toEqual([true, held]);
    }
    // a row it holds moved out leaves it, the order of the rest kept
    const out = patchTaskList(held, [{ seq: 901, id: 't2', kind: 'move', kinds: ['move'], task: task('t2', { status: 'open', pipeline_id: 'p1', stage_id: 's2' }) }], params);
    expect([out.unsure, out.list.tasks.map((t) => t.id)]).toEqual([false, ['t1']]);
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
      // the first read may be from before the move: it answers, then the list is read again
      expect(reads).toHaveLength(1);
      await act(async () => reads[0]!([task('t1')]));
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

  it("read a list in the board's queue order again when a row's rank or stage changes, as its place in the queue moves", () => {
    const params = { status: 'open', pipeline: 'p1' };
    const list: TaskList = { tasks: [task('t1', { stage_id: 's1', rank: 1 }), task('t2', { stage_id: 's1', rank: 2 })], cursor: '900.x' };
    const reranked = patchTaskList(list, [{ seq: 901, id: 't2', task: task('t2', { stage_id: 's1', rank: 0.5, version: 2 }) }], params);
    expect(reranked.unsure).toBe(true);
    const moved = patchTaskList(list, [{ seq: 901, id: 't2', task: task('t2', { stage_id: 's2', rank: 2, version: 2 }) }], params);
    expect(moved.unsure).toBe(true);
    // a change that leaves its place alone is patched where it is, without a read
    const renamed = patchTaskList(list, [{ seq: 901, id: 't2', task: task('t2', { stage_id: 's1', rank: 2, title: 'Renamed', version: 2 }) }], params);
    expect(renamed.unsure).toBe(false);
    // made order does not follow rank
    const newest = patchTaskList(list, [{ seq: 901, id: 't2', task: task('t2', { stage_id: 's1', rank: 0.5, version: 2 }) }], { ...params, sort: 'newest' });
    expect(newest.unsure).toBe(false);
  });

  it("show a task new to a list in the board's queue order at once, and read the list again for its place", () => {
    const list: TaskList = { tasks: [task('t1', { stage_id: 's1', rank: 1 })], cursor: '900.x' };
    const queued = patchTaskList(list, [{ seq: 901, id: 't9', task: task('t9', { stage_id: 's1', rank: 0.5 }) }], { status: 'open', pipeline: 'p1' });
    expect(queued.list.tasks.map((t) => t.id)).toEqual(['t1', 't9']);
    expect(queued.unsure).toBe(true);
    // a list in no queue order (a person's own) keeps it where it lands
    const own = patchTaskList(list, [{ seq: 901, id: 't9', task: task('t9', { stage_id: 's1', rank: 0.5 }) }], { status: 'open' });
    expect(own.unsure).toBe(false);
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
      // the read out may be from before the change: it answers, then the list is read again
      await act(async () => reads[0]!([task('t1', { stage_id: 's1', rank: 1 }), task('t2', { stage_id: 's1', rank: 2 })]));
      await vi.waitFor(() => expect(reads).toHaveLength(2));
      await act(async () => reads[1]!([task('t2', { stage_id: 's1', rank: 0.5, version: 2 }), task('t1', { stage_id: 's1', rank: 1 })]));
      expect(queryClient.getQueryData<TaskList>(board)?.tasks.map((t) => t.id)).toEqual(['t2', 't1']);
    } finally {
      stop();
    }
  });

  it('patch a row in place, keeping every row that did not change', () => {
    const [a, b, c] = [task('t1'), task('t2'), task('t3')];
    queryClient.setQueryData<TaskList>(open, { tasks: [a, b, c], cursor: '900.x' });
    FakeEventSource.last.feed(taskFrame(901, task('t2', { title: 'Renamed', version: 2 })));
    flushFrame();
    const list = queryClient.getQueryData<TaskList<ReturnType<typeof task>>>(open);
    expect(list?.tasks.map((t) => t.id)).toEqual(['t1', 't2', 't3']);
    expect(list?.tasks[0]).toBe(a);
    expect(list?.tasks[2]).toBe(c);
    expect(list?.tasks[1]?.title).toBe('Renamed');
  });

  it('move a task between the lists whose filters it leaves and joins', () => {
    queryClient.setQueryData<TaskList>(open, { tasks: [task('t1'), task('t2')], cursor: '900.x' });
    queryClient.setQueryData<TaskList>(done, { tasks: [], cursor: '900.x' });
    FakeEventSource.last.feed(
      frame(901, 'tasks', {
        seq: 901,
        actor: 'bot:b1',
        at: AT,
        id: 't2',
        kind: 'update',
        kinds: ['update'],
        task: task('t2', { parent_id: 't1', status: 'done', version: 2 }),
        was: { owner: 'bot:b1', status: 'open' },
      }) + frame(902, 'tasks', { seq: 902, actor: 'human:p1', at: AT, id: 't1', kind: 'delete', kinds: ['delete'], gone: true }),
    );
    flushFrame();
    expect(queryClient.getQueryData<TaskList>(open)?.tasks).toEqual([]);
    expect(queryClient.getQueryData<TaskList>(done)?.tasks.map((t) => t.id)).toEqual(['t2']);
  });

  it('skip a change the list was read after, and a version older than the one held', () => {
    const list: TaskList = { tasks: [task('t1', { version: 5 })], cursor: '950.x' };
    const before = patchTaskList(list, [{ seq: 940, id: 't1', task: task('t1', { version: 6, title: 'x' }) }], { status: 'open' });
    expect(before.list).toBe(list);
    const stale = patchTaskList(list, [{ seq: 960, id: 't1', task: task('t1', { version: 4, title: 'x' }) }], { status: 'open' });
    expect(stale.list).toBe(list);
  });

  it('leave filters only the server can answer to the server', () => {
    expect(taskMatches(task('t1'), { status: 'open,done', owner: 'bot:b1' })).toBe(true);
    expect(taskMatches(task('t1', { snoozed: true }), { status: 'open' })).toBe(false);
    expect(taskMatches(task('t1', { snoozed: true }), { status: 'all' })).toBe(true);
    expect(taskMatches(task('t1'), { search: 'plan' })).toBeNull();
    // a team's list: any of its members
    expect(taskMatches(task('t1'), { status: 'open', owners: 'human:p1,bot:b1' })).toBe(true);
    expect(taskMatches(task('t1'), { status: 'open', owners: 'human:p1,human:p2' })).toBe(false);
    expect(taskMatches(task('t1'), { status: 'open', owners: 'b1' })).toBeNull();
    // who a task is for: an agent's assignee list keeps it when its owner moves on, and drops it when it is for another
    expect(taskMatches(task('t1', { owner_id: 'human:p1', assignee_id: 'bot:b1' }), { status: 'open', assignee: 'bot:b1' })).toBe(true);
    expect(taskMatches(task('t1', { assignee_id: 'bot:b2' }), { status: 'open', assignee: 'bot:b1' })).toBe(false);
    const { list, unsure } = patchTaskList({ tasks: [], cursor: '900.x' }, [{ seq: 901, id: 't9', task: task('t9') }], { search: 'plan' });
    expect(list.tasks).toEqual([]);
    expect(unsure).toBe(true);
  });

  it('match a board read with stage counts as one without, and put a status-only change in place on any list', () => {
    expect(taskMatches(task('t1'), { status: 'open', counts: 'stage' })).toBe(true);
    const held = task('t1');
    const moved = { ...held, status_line: 'working' };
    // A filter only the server answers would read the list again (resetting its pages); a status change does not.
    const { list, unsure } = patchTaskList({ tasks: [held], cursor: '900.x' }, [{ seq: 901, id: 't1', kind: 'run', kinds: ['run'], task: moved }], { waiting: 'human:me' });
    expect(unsure).toBe(false);
    expect(list.tasks).toEqual([moved]);
    const away = patchTaskList({ tasks: [], cursor: '900.x' }, [{ seq: 902, id: 't2', kind: 'status', kinds: ['status'], task: task('t2') }], { waiting: 'human:me' });
    expect(away.unsure).toBe(false);
    expect(away.list.tasks).toEqual([]);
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

describe('a claimable list (Needs you All)', () => {
  it('reads again for a task that may join it, not for every edit of a task it does not hold', () => {
    const all = keys.tasks.flow({ claimable: true, status: 'open', limit: 100, brief: true });
    let seq = 900;
    const reads = (kind: string, over: Record<string, unknown> = {}, extra: Record<string, unknown> = {}) => {
      resetPatchState();
      queryClient.setQueryData(all, { pages: [{ tasks: [task('held')], cursor: '900' }], pageParams: [null] });
      seq++;
      FakeEventSource.last.feed(frame(seq, 'tasks', { seq, actor: 'human:p1', at: AT, id: 't1', kind, kinds: [kind], task: task('t1', over), ...extra }));
      flushFrame();
      return !!queryClient.getQueryState(all)?.isInvalidated;
    };
    expect(reads('update', { title: 'Renamed' }), 'an edit elsewhere').toBe(false);
    expect(reads('tags'), 'a label elsewhere').toBe(false);
    expect(reads('insert'), 'a new task').toBe(true);
    expect(reads('snooze'), 'snoozed or woken').toBe(true);
    expect(reads('update', { owner_id: 'human:p2' }, { was: { owner: 'bot:b1', status: 'open', pipeline: 'p1' } }), 'given to someone').toBe(true);
    expect(reads('update', { status: 'done' }, { was: { owner: 'bot:b1', status: 'open', pipeline: 'p1' } }), 'finished: not open').toBe(false);
    resetPatchState();
    // a task it holds always reads it again
    queryClient.setQueryData(all, { pages: [{ tasks: [task('t1')], cursor: '900' }], pageParams: [null] });
    FakeEventSource.last.feed(frame(990, 'tasks', { seq: 990, actor: 'human:p1', at: AT, id: 't1', kind: 'update', kinds: ['update'], task: task('t1', { title: 'Renamed' }) }));
    flushFrame();
    expect(queryClient.getQueryState(all)?.isInvalidated).toBe(true);
    resetPatchState();
  });
});

describe("a Flow shelf's status lines", () => {
  it('take a run or status change to a row a loaded page holds in place, reading nothing again, and never go back', () => {
    const all = keys.tasks.flow({ claimable: true, status: 'open', limit: 100, brief: true });
    resetPatchState();
    const first = { tasks: [task('t0')], cursor: '900' };
    queryClient.setQueryData(all, { pages: [first, { tasks: [task('t1', { version: 2 }), task('t2')], cursor: '900' }], pageParams: [null, 'c2'] });
    const status = (seq: number, version: number, focus: string) =>
      FakeEventSource.last.feed(frame(seq, 'tasks', { seq, actor: 'human:p1', at: AT, id: 't1', kind: 'status', kinds: ['status'], task: task('t1', { version, focus }) }));
    status(901, 3, 'Running the tests');
    flushFrame();
    const held = () => queryClient.getQueryData<{ pages: TaskList[] }>(all);
    expect(queryClient.getQueryState(all)?.isInvalidated).toBe(false);
    expect(held()?.pages[1]?.tasks.map((t) => [t.id, (t as { focus?: string }).focus])).toEqual([['t1', 'Running the tests'], ['t2', undefined]]);
    expect(held()?.pages[0]).toEqual(first);
    // an older status line than the row's is no change
    status(902, 1, 'Queued');
    flushFrame();
    expect((held()?.pages[1]?.tasks[0] as { focus?: string }).focus).toBe('Running the tests');
    expect(queryClient.getQueryState(all)?.isInvalidated).toBe(false);
    resetPatchState();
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
});

describe('slow reads', () => {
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

  it('a Needs you change marks the snoozed asks stale without reading them, even when it lands during their read', async () => {
    const snoozed = onScreen(['flow-snoozed'], false);
    try {
      await vi.waitFor(() => expect(snoozed.reads()).toBe(1));
      FakeEventSource.last.feed(frame(901, 'needs', { seq: 901, actor: 'human:p1', at: AT }));
      flushFrame();
      snoozed.answer();
      await vi.advanceTimersByTimeAsync(HEAVY_GAP_MS * 2);
      expect(snoozed.reads()).toBe(1);
      expect(queryClient.getQueryState(['flow-snoozed'])?.isInvalidated).toBe(true);
    } finally {
      snoozed.stop();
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

  it("reads Flow's All lists again when who is available changes, and leaves a person's Mine lists alone", () => {
    const all = keys.tasks.flow({ claimable: true, status: 'open', limit: 100, brief: true });
    const mine = keys.tasks.flow({ owner: 'human:p1', exact: true, status: 'open', limit: 100, brief: true });
    for (const key of [all, mine]) queryClient.setQueryData(key, { pages: [], pageParams: [] });
    FakeEventSource.last.feed(frame(901, 'setup', { seq: 901, actor: 'human:p1', at: AT, area: 'availability' }));
    flushFrame();
    expect([all, mine].map((key) => queryClient.getQueryState(key)?.isInvalidated)).toEqual([true, false]);
  });

  it("reads the holds on screen again on a `needs` frame, so a held reply follows its hold's decision without polling", () => {
    const held = ['rules', 'holds', 'one', 'h1'];
    queryClient.setQueryData(held, { id: 'h1', state: 'held' });
    FakeEventSource.last.feed(frame(901, 'needs', { seq: 901, actor: 'human:p1', at: AT, count: 0, changed: [], removed: [] }));
    flushFrame();
    expect(queryClient.getQueryState(held)?.isInvalidated).toBe(true);
  });

  it('reads Needs you again only when a `needs` frame names a version other than the one held', () => {
    const list = (version: string, sorting = false) => queryClient.setQueryData(['flow'], { count: 1, items: [], version, sorting });
    const needs = (seq: number, version: string) => {
      FakeEventSource.last.feed(frame(seq, 'needs', { seq, actor: 'human:p1', at: AT, count: 1, version, base: version, changed: [], removed: [] }));
      flushFrame();
    };
    const stale = (key: unknown[]) => queryClient.getQueryState(key)?.isInvalidated;
    list('v1');
    queryClient.setQueryData(['flow', 'count'], { count: 1, wakeAt: null });
    needs(901, 'v1');
    expect([stale(['flow']), stale(['flow', 'count'])]).toEqual([false, true]);
    // Tico mid-sort: its end may leave the version as it was, and the list says it sorts until read again
    list('v1', true);
    needs(902, 'v1');
    expect(stale(['flow'])).toBe(true);
    list('v1');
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

    it('reads the list again when a marked thread has activity: a reply from elsewhere may have answered it', async () => {
      queryClient.setQueryData(keys.threads.list(), list([{ ...brief, task_id: 'task-1', mentioned: true, me: { unread: 0 } }]));
      send(901, { kind: 'activity', message_id: 'm2', unread: false, unread_count: 0, counters: { last_seq: 2, last_unread_seq: 1 }, thread: brief });
      flushFrame();
      expect(stale()).toBe(true);
      await vi.runAllTimersAsync();
      queryClient.setQueryData(keys.threads.list(), list([{ ...brief, me: { unread: 0 } }]));
      send(902, { kind: 'activity', message_id: 'm3', unread: false, unread_count: 0, counters: { last_seq: 3, last_unread_seq: 1 }, thread: brief });
      flushFrame();
      expect(stale()).toBe(false); // an unmarked thread's activity is patched in place, no read
    });

    it("takes a DM read out of the menu's Dots at once, before Catch up's count is read again", () => {
      queryClient.setQueryData(keys.threads.catchUp(), { count: 2, ids: ['k1', 'd2'], mentions: [], dms: [{ id: 'k1', with: 'human:p2' }, { id: 'd2', with: 'human:p3' }] });
      send(901, { kind: 'read', last_read_seq: 9 });
      flushFrame();
      expect(queryClient.getQueryData<{ dms: unknown[] }>(keys.threads.catchUp())?.dms).toEqual([{ id: 'd2', with: 'human:p3' }]);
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
