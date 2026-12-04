import { QueryClientProvider } from '@tanstack/react-query';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import type { ReactNode } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { queryClient } from '@/data';
import { useFollow } from '@/live/follow';
import { dispatch, installPatchers, resetPatchState } from '@/live/patch';
import { StatusDots, useDoneLines } from './StatusDots';
import { fit, openOf } from './taskDots';

vi.mock('@/live/follow', () => ({ useFollow: vi.fn(), follow: vi.fn(() => () => {}) }));

const QA = 'bot:qa';
const ANA = 'human:ana';
const ago = (min: number) => new Date(Date.now() - min * 60_000).toISOString();
type Row = { id: string; number?: number; title: string; status: string; owner_id?: string | null; requester_id?: string | null; assignee_id?: string | null; created_at?: string; updated_at: string; done_at?: string; snoozed?: boolean; turn?: { running?: boolean } | null };
const task = (id: string, extra: Partial<Row> = {}): Row => ({ id, number: Number(id.slice(1)), title: `Task ${id}`, status: 'open', owner_id: QA, created_at: ago(600), updated_at: ago(10), ...extra });

/* What the server answers: each list by its role and status; Needs you; the latest lines. */
let lists: Record<string, Row[]> = {};
let needs: unknown[] = [];
let needsHeld: Promise<void> | null = null;
let latest: Record<string, { line: string; by: string | null; at: string }[]> = {};
let needsRefused = false;
let gets: string[] = [];
const askOn = (id: string) => ({ id: `v1:${id}`, kind: 'ask', task_id: id, task: { id, number: 1, title: `Task ${id}` } });
const tasksRead = (status: string) => gets.filter((u) => u.startsWith('/api/v2/tasks?') && new URL(u, 'http://x').searchParams.get('status') === status);
const latestReads = () => gets.filter((u) => u.startsWith('/api/v2/tasks/latest'));

beforeEach(() => {
  lists = {};
  needs = [];
  needsHeld = null;
  latest = {};
  needsRefused = false;
  gets = [];
  vi.stubGlobal('fetch', async (url: string) => {
    const u = String(url);
    gets.push(u);
    const q = new URL(u, 'http://x').searchParams;
    let body: unknown = {};
    if (u.startsWith('/api/v2/tasks/latest')) body = { latest: Object.fromEntries((q.get('ids') ?? '').split(',').filter((id) => latest[id]).map((id) => [id, latest[id]!.slice(0, Number(q.get('n')))])) };
    else if (u.startsWith('/api/v2/tasks?')) {
      const role = ['owner', 'assignee', 'requester'].find((r) => q.has(r))!;
      body = { tasks: lists[`${role}:${q.get('status')}`] ?? [], next_after: null };
    } else if (u.startsWith('/api/v2/needs-you')) {
      await needsHeld;
      if (needsRefused) return new Response(JSON.stringify({ error: { code: 'forbidden', detail: 'No.' } }), { status: 403, headers: { 'Content-Type': 'application/json' } });
      body = { items: needs, next: null };
    }
    return new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });
  });
  queryClient.setQueryData(['me'], { id: ANA, email: '', role: 'person', slug: null });
  const actors = [
    { id: QA, kind: 'agent', name: 'QA Owner', slug: 'qa' },
    { id: 'bot:ops', kind: 'agent', name: 'Ops', slug: 'ops' },
    { id: ANA, kind: 'person', name: 'Ana' },
  ];
  queryClient.setQueryData(['directory'], { actors, byId: Object.fromEntries(actors.map((a) => [a.id, a])) });
  installPatchers();
});
afterEach(() => {
  resetPatchState();
  queryClient.clear();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

const wrap = (ui: ReactNode) => render(<QueryClientProvider client={queryClient}>{ui}</QueryClientProvider>);
const dots = () => [...document.querySelectorAll<HTMLElement>('.sd-g .sd-dot')].map((d) => d.dataset.id);
const asking = (...ids: string[]) => (needs = ids.map(askOn));
const tasksEvent = (seq: number, row: Row) => act(() => dispatch('tasks', [{ seq, id: row.id, kind: 'update', task: row }]));

function DoneTitles({ who }: { who: string }) {
  const lines = useDoneLines(who);
  return (
    <ul aria-label="done">
      {lines.map((m) => (
        <li key={m.id}>{String(m.refs?.did)}</li>
      ))}
    </ul>
  );
}

describe("an agent's status dots", () => {
  it('merge its open tasks by id across owner, assignee and requester, read exact and by id, on one party filter', async () => {
    asking('t1', 't2', 't3', 't4', 't5');
    lists = {
      'owner:open': [task('t1'), task('t2')],
      'assignee:open': [task('t2', { owner_id: 'human:ana', assignee_id: QA }), task('t3', { owner_id: 'bot:ops', assignee_id: QA })],
      // a row the stream left done in an open list gets no dot
      'requester:open': [task('t3', { owner_id: 'bot:ops' }), task('t4', { owner_id: null, requester_id: QA }), task('t5', { status: 'done' })],
    };
    wrap(<StatusDots who={QA} />);
    await waitFor(() => expect(dots()).toHaveLength(4));
    expect(dots().sort()).toEqual(['t1', 't2', 't3', 't4']);
    const reads = tasksRead('open').map((u) => Object.fromEntries(new URL(u, 'http://x').searchParams));
    expect(reads.map((r) => Object.keys(r).find((k) => ['owner', 'assignee', 'requester'].includes(k))).sort()).toEqual(['assignee', 'owner', 'requester']);
    for (const r of reads) {
      expect(r).toMatchObject({ exact: 'true', brief: 'true' });
      expect(Object.values(r)).toContain(QA); // the agent by id, never `me`
      expect(r.snoozed).toBeUndefined(); // the default snooze filter: snoozed tasks stay out
    }
    expect(vi.mocked(useFollow)).toHaveBeenLastCalledWith({ party: QA });
  });

  it('draw one amber dot per task that waits on the viewer, newest change first, and nothing before Needs you is read', async () => {
    let answer = () => {};
    needsHeld = new Promise((done) => (answer = done));
    asking('t4', 't1');
    lists = {
      'owner:open': [
        task('t1', { updated_at: ago(30) }),
        task('t2', { updated_at: ago(60 * 9), turn: { running: true } }), // the agent is on it: shown inside the task only
        task('t3', { updated_at: ago(60 * 7) }), // untouched for hours: no grey ring
        task('t4', { updated_at: ago(60 * 20) }),
      ],
    };
    wrap(<StatusDots who={QA} />);
    await waitFor(() => expect(tasksRead('open')).toHaveLength(3));
    await act(async () => {});
    // the lists are in, Needs you is not: no dot that goes a moment later
    expect(dots()).toEqual([]);
    answer();
    await waitFor(() => expect(dots()).toEqual(['t1', 't4']));
    // one kind of dot: no running, stale or open dots beside it
    expect([...document.querySelectorAll('.sd-dot')].map((d) => d.className)).toEqual(['sd-dot', 'sd-dot']);
    expect(screen.getByRole('button', { name: '2 tasks wait on you' })).toBeTruthy();
  });

  it("drop the dot, and the strip with it, when a flow event says the ask left the viewer's Needs you", async () => {
    asking('t1');
    lists = { 'owner:open': [task('t1')] };
    wrap(<StatusDots who={QA} />);
    await waitFor(() => expect(dots()).toEqual(['t1']));
    needs = [];
    act(() => dispatch('needs', [{ seq: 9, count: 0, changed: [], removed: ['v1:t1'] }]));
    await waitFor(() => expect(dots()).toEqual([]));
    expect(screen.queryByRole('button')).toBeNull();
  });

  it('let a snoozed task leave and come back when its snooze ends, live', async () => {
    asking('t1', 't2');
    lists = { 'owner:open': [task('t1'), task('t2')] };
    wrap(<StatusDots who={QA} />);
    await waitFor(() => expect(dots()).toHaveLength(2));
    // the event says the list moved; the list read again says how (a snoozed task is not an open one)
    lists = { 'owner:open': [task('t1')] };
    tasksEvent(10, task('t2', { snoozed: true }));
    await waitFor(() => expect(dots()).toEqual(['t1']));
    resetPatchState(); // past the gap between two reads of one list
    lists = { 'owner:open': [task('t1'), task('t2', { updated_at: ago(1) })] };
    tasksEvent(11, task('t2', { snoozed: false, updated_at: ago(1) }));
    await waitFor(() => expect(dots()).toEqual(['t2', 't1']));
  });

  it('show a finished task as a ✓ line, and when it reopens its dot again; each move reads the finished lists again', async () => {
    asking('t1', 't9');
    lists = { 'owner:open': [task('t1')], 'owner:done': [task('t9', { status: 'done', done_at: ago(5) })] };
    wrap(
      <>
        <StatusDots who={QA} />
        <DoneTitles who={QA} />
      </>,
    );
    const done = () => within(screen.getByRole('list', { name: 'done' })).queryAllByRole('listitem').map((li) => li.textContent);
    await waitFor(() => expect(done()).toEqual(['Task t9']));
    await waitFor(() => expect(dots()).toEqual(['t1']));
    // finished lists by when they finished, the newest 20, read by the same roles
    expect(Object.fromEntries(new URL(tasksRead('done')[0]!, 'http://x').searchParams)).toMatchObject({ sort: 'finished', limit: '20', exact: 'true' });
    const doneReads = tasksRead('done').length;
    // reopened: out of the finished list, back as a dot, and the finished lists read again
    lists = { 'owner:open': [task('t1'), task('t9', { updated_at: ago(0) })] };
    tasksEvent(20, task('t9', { updated_at: ago(0) }));
    await waitFor(() => expect(dots()).toEqual(['t9', 't1']));
    await waitFor(() => expect(done()).toEqual([]));
    await waitFor(() => expect(tasksRead('done').length).toBeGreaterThan(doneReads));
    // done again: its dot goes, its line comes back
    const again = tasksRead('done').length;
    resetPatchState(); // past the gap between two reads of one list
    lists = { 'owner:open': [task('t1')], 'owner:done': [task('t9', { status: 'done', done_at: ago(0) })] };
    tasksEvent(21, task('t9', { status: 'done', done_at: ago(0) }));
    await waitFor(() => expect(dots()).toEqual(['t1']));
    await waitFor(() => expect(tasksRead('done').length).toBeGreaterThan(again));
    await waitFor(() => expect(done()).toEqual(['Task t9']));
  });

  it('say why when Needs you fails, with no dots from half the reads, and read again when pressed', async () => {
    needsRefused = true;
    asking('t1');
    lists = { 'owner:open': [task('t1')] };
    vi.spyOn(console, 'warn').mockImplementation(() => undefined);
    wrap(<StatusDots who={QA} />);
    const retry = await screen.findByRole('button', { name: "Tasks didn't load · no access" });
    expect(dots()).toEqual([]);
    needsRefused = false;
    fireEvent.click(retry);
    await waitFor(() => expect(dots()).toEqual(['t1']));
  });

  it('show nothing for the Assistant: its tasks are everyone’s', async () => {
    queryClient.setQueryData(['directory'], { actors: [], byId: { 'bot:a1': { id: 'bot:a1', kind: 'agent', name: 'Assistant', template: 'assistant' } } });
    wrap(<StatusDots who="bot:a1" />);
    await act(async () => {});
    expect(tasksRead('open')).toEqual([]);
  });
});

describe("Tico's status dots", () => {
  it('are the open tasks the person asked for that someone else holds, unowned ones included as "No owner"', async () => {
    asking('t1', 't2', 't3');
    lists = { 'requester:open': [task('t1', { owner_id: ANA }), task('t2', { owner_id: 'bot:ops' }), task('t3', { owner_id: null })] };
    wrap(<StatusDots who={ANA} />);
    await waitFor(() => expect(dots().sort()).toEqual(['t2', 't3']));
    expect(tasksRead('open').map((u) => Object.fromEntries(new URL(u, 'http://x').searchParams))).toEqual([expect.objectContaining({ requester: ANA, status: 'open' })]);
    fireEvent.click(screen.getByRole('button', { name: '2 tasks wait on you' }));
    expect(screen.getByText('No owner', { exact: false })).toBeTruthy();
    expect(screen.getByText('Ops', { exact: false })).toBeTruthy();
  });
});

describe('the list under the dots', () => {
  it('reads the newest lines only while open, again when a shown task changes, and a tapped row its last 3 and the way to it', async () => {
    asking('t1', 't2');
    lists = { 'owner:open': [task('t1', { title: 'Fix the login bug' }), task('t2', { title: '(B) (SHIP ASAP) - Ship the report', owner_id: 'bot:ops' })] };
    latest = {
      t1: [
        { line: 'Pushed the fix', by: QA, at: ago(2) },
        { line: 'Found it', by: QA, at: ago(30) },
        { line: 'Looking', by: ANA, at: ago(90) },
      ],
    };
    wrap(
      <>
        <StatusDots who={QA} />
        <p>the chat</p>
      </>,
    );
    const button = await screen.findByRole('button', { name: '2 tasks wait on you' });
    expect(latestReads()).toEqual([]);
    fireEvent.click(button);
    expect(await screen.findByText('Pushed the fix')).toBeTruthy();
    // every row waits on the viewer: none carries a dot, and a row's title drops its leading tags
    expect(document.querySelector('.sd-drop .sd-dot')).toBeNull();
    expect(screen.getByText('Ship the report').getAttribute('title')).toBe('(B) (SHIP ASAP) - Ship the report');
    expect(latestReads()).toHaveLength(1);
    expect(new URL(latestReads()[0]!, 'http://x').searchParams.get('n')).toBe('1');
    // the owner shows only when it is not this agent
    const row = (title: string) => screen.getByText(title).closest('li')!;
    expect(within(row('Ship the report')).getByText('Ops', { exact: false })).toBeTruthy();
    expect(within(row('Fix the login bug')).queryByText('QA Owner', { exact: false })).toBeNull();
    // a shown task changed: its line is read again
    latest.t1 = [{ line: 'Merged', by: QA, at: ago(0) }, ...latest.t1!];
    lists['owner:open'] = [task('t1', { title: 'Fix the login bug', updated_at: ago(0) }), lists['owner:open']![1]!];
    tasksEvent(30, task('t1', { title: 'Fix the login bug', updated_at: ago(0) }));
    expect(await screen.findByText('Merged')).toBeTruthy();
    // tapped: its last 3 lines, who wrote each, and the task over the chat
    fireEvent.click(within(row('Fix the login bug')).getByRole('button'));
    expect(await screen.findByText('Found it')).toBeTruthy();
    expect(screen.getByText('Pushed the fix')).toBeTruthy();
    expect(screen.queryByText('Looking')).toBeNull();
    expect(screen.getByRole('link', { name: 'Open #1' }).getAttribute('href')).toBe('/task/1');
    // tapping the chat closes it
    fireEvent.pointerDown(screen.getByText('the chat'));
    await waitFor(() => expect(document.querySelector('.sd-drop')).toBeNull());
  });

  it('closes on Escape, which goes no further (a phone card would tuck on it), focus back on the dots', async () => {
    asking('t1');
    lists = { 'owner:open': [task('t1', { title: 'Fix the login bug' })] };
    const outer = vi.fn();
    wrap(
      <div onKeyDown={outer}>
        <StatusDots who={QA} />
      </div>,
    );
    const button = await screen.findByRole('button', { name: '1 task waits on you' });
    fireEvent.click(button);
    fireEvent.click(await screen.findByRole('button', { name: /Fix the login bug/ }));
    fireEvent.keyDown(document.activeElement!, { key: 'Escape' });
    await waitFor(() => expect(document.querySelector('.sd-drop')).toBeNull());
    expect(outer).not.toHaveBeenCalled();
    expect(document.activeElement).toBe(button);
  });

  it('fills one line, then two, sized to the head; when both are full the last spot is "+N"', async () => {
    expect(fit(8, 116)).toEqual({ lines: 1, shown: 8, more: 0 });
    expect(fit(14, 116)).toEqual({ lines: 2, shown: 14, more: 0 });
    // 10 spots a line; with room kept for "+N", 7 a line, the last spot giving way
    expect(fit(25, 116)).toEqual({ lines: 2, shown: 13, more: 12 });
    // not measured yet: 10 a line
    expect(fit(14, null)).toEqual({ lines: 2, shown: 14, more: 0 });
    // no room, or next to none: a dot or two, else one dot and "+N", never the unmeasured 10
    expect(fit(2, 0)).toEqual({ lines: 2, shown: 2, more: 0 });
    expect(fit(5, 0)).toEqual({ lines: 2, shown: 1, more: 4 });
    expect(fit(5, 20)).toEqual({ lines: 2, shown: 1, more: 4 });
    // the slot's least width while dots show (48px): 3 dots and "+N"
    expect(fit(9, 48)).toEqual({ lines: 2, shown: 3, more: 6 });
    // drawn: a head 116px wide
    vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get').mockReturnValue(116);
    vi.stubGlobal(
      'ResizeObserver',
      class {
        constructor(private fn: () => void) {}
        observe() {
          this.fn();
        }
        disconnect() {}
      },
    );
    asking(...Array.from({ length: 25 }, (_, i) => `t${i + 1}`));
    lists = { 'owner:open': Array.from({ length: 25 }, (_, i) => task(`t${i + 1}`, { updated_at: ago(i) })) };
    wrap(<StatusDots who={QA} />);
    await waitFor(() => expect(dots()).toHaveLength(13));
    expect(screen.getByText('+12')).toBeTruthy();
  });
});

describe('openOf', () => {
  it('keeps the newest copy of a task across role lists before it filters by status', () => {
    const at = (s: string) => `2026-11-28T10:${s}:00Z`;
    const t = (status: string, updated: string) => ({ id: 't1', status, owner_id: 'bot:a', requester_id: 'human:x', updated_at: at(updated) }) as never;
    expect(openOf([[t('open', '00')], [t('done', '05')]], 'bot:a')).toEqual([]);
    expect(openOf([[t('open', '00')], [t('open', '05')]], 'bot:a').map((r) => r.updated_at)).toEqual([at('05')]);
  });
});
