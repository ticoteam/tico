import { QueryClientProvider } from '@tanstack/react-query';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';
import type * as Actions from '@/actions';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { run } from '@/actions';
import { queryClient } from '@/data';
import { flowQuery } from '@/features/tasks/routing';
import { AskStrip, LEAVE_MS, shownOf } from './AskStrip';
import { FLING_MS, TrackSwipe } from './TrackSwipe';
import { byWorker, followed, swipeEnd, trackDots, type TrackRow } from './tracker';

vi.mock('@/live/follow', () => ({ useFollow: vi.fn(), follow: vi.fn(() => () => {}) }));
vi.mock('@/actions', async (orig) => ({ ...(await orig<typeof Actions>()), run: vi.fn(async () => ({ ok: true })) }));

/* Tico's tracker: amber dots for what waits on the person, then a green ring for each open task they asked for that
   someone else is on; the list sorted by who is on each row, waits-on-you first; a task's row swipes to Done, and an ask
   to Tomorrow (snoozed for the person alone). Made-up rows: Ana asked for six tasks; one waits on her. */

const ANA = 'human:ana';
const ago = (min: number) => new Date(Date.now() - min * 60_000).toISOString();
const task = (id: string, owner: string, min: number, more: object = {}) => ({ id, number: Number(id.slice(1)), title: `Task ${id}`, status: 'open', owner_id: owner, requester_id: ANA, created_at: ago(600), updated_at: ago(min), ...more });

const TASKS = [
  task('t0', 'bot:qa', 30), // waits on Ana (its ask is the amber dot): no green ring of its own
  task('k1', 'bot:ops', 5, { turn: { state: 'bot', who: 'bot:ops', running: true } }),
  task('k2', 'human:sam', 1),
  task('k3', ANA, 2), // she holds it herself: not followed
  task('k4', 'bot:ops', 3, { snoozed: true }), // snoozed: out until it ends
  task('k5', 'human:sam', 10),
  task('k6', null as unknown as string, 4), // no one holds it: no one is on it
];
const NEEDS = [
  {
    id: 'v1:r0',
    kind: 'ask',
    task_id: 't0',
    requirement_id: 'r0',
    line: 'Approve release 0?',
    since: ago(30),
    task: { id: 't0', number: 100, title: 'Task t0', pipeline_id: 'eng', stage_id: 'qa', owner_id: 'bot:qa', late: false, stuck: false },
  },
];
// what Needs-you answers, how often it was read, and what was posted
let needs: { id: string }[] = NEEDS;
let needsReads = 0;
let posts: { url: string; body: unknown }[] = [];

beforeEach(() => {
  vi.mocked(run).mockClear();
  needs = NEEDS;
  needsReads = 0;
  posts = [];
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    const u = new URL(String(url), 'http://x');
    if (init?.method === 'POST' || init?.method === 'PUT') {
      const body = JSON.parse(String(init.body ?? '{}')) as { item_ref?: string; state?: string };
      posts.push({ url: u.pathname, body });
      // a snoozed ask leaves the caller's Needs-you
      if (u.pathname === '/api/v2/inbox/marks' && body.state === 'snoozed') needs = needs.filter((n) => `ask:${n.id}` !== body.item_ref);
      return new Response('{}', { status: 200, headers: { 'Content-Type': 'application/json' } });
    }
    if (u.pathname === '/api/v2/needs-you') needsReads++;
    const body =
      u.pathname === '/api/v2/needs-you'
        ? { items: needs, next: null }
        : u.pathname === '/api/v2/inbox'
          ? { items: needs.map((n) => ({ item_ref: `ask:${n.id}`, item_version: 'iv1' })), next_cursor: null }
          : u.pathname === '/api/v2/tasks'
            ? { tasks: u.searchParams.get('status') === 'open' ? TASKS : [], next_after: null }
            : {};
    return new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });
  });
  queryClient.setQueryData(['me'], { id: ANA, email: '', role: 'person', slug: null });
  const actors = [
    { id: ANA, kind: 'person', name: 'Ana' },
    { id: 'human:sam', kind: 'person', name: 'Sam Lee' },
    { id: 'bot:qa', kind: 'agent', name: 'QA', slug: 'qa' },
    { id: 'bot:ops', kind: 'agent', name: 'Ops', slug: 'ops' },
  ];
  queryClient.setQueryData(['directory'], { actors, byId: Object.fromEntries(actors.map((a) => [a.id, a])) });
});
afterEach(() => {
  cleanup();
  queryClient.clear();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

const wrap = (ui: ReactNode) => render(<QueryClientProvider client={queryClient}>{ui}</QueryClientProvider>);
const dots = (page: HTMLElement) => [...page.querySelectorAll<HTMLElement>('.as > i')].map((d) => `${d.className}:${d.dataset.key}`);
const lines = (page: HTMLElement) => [...page.querySelectorAll('.as-drop .as-line')].map((l) => l.textContent);
const rowOf = (page: HTMLElement, title: string) => [...page.querySelectorAll<HTMLElement>('.as-drop .as-row')].find((r) => r.textContent?.includes(title))!;

const swipe = (el: Element, dx: number) => {
  const at = { pointerId: 1, pointerType: 'mouse', isPrimary: true, clientY: 100 };
  fireEvent.pointerDown(el, { ...at, clientX: 200 });
  fireEvent.pointerMove(el, { ...at, buttons: 1, clientX: 200 + dx / 2 });
  fireEvent.pointerMove(el, { ...at, buttons: 1, clientX: 200 + dx });
  fireEvent.pointerUp(el, { ...at, clientX: 200 + dx });
};

async function opened() {
  const { container } = wrap(<AskStrip me={ANA} />);
  const button = await waitFor(() => {
    const b = container.querySelector<HTMLButtonElement>('button.as');
    expect(b?.querySelectorAll('i')).toHaveLength(4);
    return b!;
  });
  return { page: container, button };
}

describe("Tico's tracker dots", () => {
  it('are amber for what waits on the person, first, then a green ring per followed task, newest change first', async () => {
    const { page, button } = await opened();
    expect(dots(page)).toEqual(['as-dot:v1:r0', 'as-on:t:k2', 'as-on:t:k1', 'as-on:t:k5']);
    expect(button.getAttribute('aria-label')).toBe('1 thing waits on you, 3 tasks you follow');
  });

  it('follow only open tasks someone else holds that no ask names, never snoozed ones', () => {
    const lines = [{ key: 'v1:r0', task: 't0', line: 'Approve?', who: 'bot:qa', since: ago(1), href: null }];
    const on = followed(TASKS, lines, ANA);
    expect(on.map((t) => t.id)).toEqual(['k2', 'k1', 'k5']);
    expect(trackDots(lines, on).map((d) => [d.kind, d.key])).toEqual([
      ['ask', 'v1:r0'],
      ['on', 't:k2'],
      ['on', 't:k1'],
      ['on', 't:k5'],
    ]);
  });
});

describe("Tico's tracker list", () => {
  it('sorts by who is on each row, what waits on the person first, with that face and its ring', async () => {
    const { page, button } = await opened();
    fireEvent.click(button);
    // the ask first; then Sam's two together (his newest came first), then Ops
    expect(lines(page)).toEqual(['Approve release 0?', 'Task k2', 'Task k5', 'Task k1']);
    expect(rowOf(page, 'Approve release 0?').querySelector('.as-face')?.className).toBe('as-face is-wait');
    expect(rowOf(page, 'Task k1').querySelector('.as-face')?.className).toBe('as-face is-work');
    expect(rowOf(page, 'Task k2').querySelector('.as-face')?.className).toBe('as-face');
  });

  it('byWorker: waits-on-you first, then each worker’s rows together in the order they came', () => {
    const r = (key: string, kind: 'ask' | 'on', worker: string | null): TrackRow => ({ key, kind, worker, line: key, at: '', href: null });
    const rows = [r('a1', 'ask', 'bot:qa'), r('a2', 'ask', null), r('a3', 'ask', 'bot:ops'), r('a4', 'ask', 'bot:qa'), r('o1', 'on', 'human:sam'), r('o2', 'on', null), r('o3', 'on', 'bot:ops'), r('o4', 'on', 'human:sam')];
    expect(byWorker(rows).map((x) => x.key)).toEqual(['a1', 'a4', 'a2', 'a3', 'o1', 'o4', 'o2', 'o3']);
    // needs-you rows stay first however the rest come
    expect(byWorker([rows[4]!, rows[0]!]).map((x) => x.key)).toEqual(['a1', 'o1']);
  });
});

describe("Tico's tracker swipe", () => {
  it('past the line flies the row out, then runs Done (the task action); a short swipe springs back and runs nothing', async () => {
    const { page, button } = await opened();
    fireEvent.click(button);
    // while it moves, its buttons are hidden (they would cover the word under it)
    const k2 = rowOf(page, 'Task k2');
    fireEvent.pointerDown(k2, { pointerId: 1, pointerType: 'mouse', isPrimary: true, clientX: 200, clientY: 100 });
    fireEvent.pointerMove(k2, { pointerId: 1, pointerType: 'mouse', isPrimary: true, buttons: 1, clientX: 240, clientY: 100 });
    expect(k2.closest('.tr')?.className).toBe('tr is-moving');
    fireEvent.pointerUp(k2, { pointerId: 1, pointerType: 'mouse', isPrimary: true, clientX: 240, clientY: 100 });
    expect(run).not.toHaveBeenCalled();
    expect(k2.closest('.tr')?.className).toBe('tr');
    swipe(rowOf(page, 'Task k1'), 140);
    // the fling first: the change is sent once the row is out of sight, so its patch drops it only then
    expect(run).not.toHaveBeenCalled();
    await waitFor(() => expect(run).toHaveBeenCalledExactlyOnceWith('task.done', { task: 'k1' }, { via: 'click' }));
  });

  it('sends a swipe the list closed on mid-fling: the row is gone, the change is not', async () => {
    const { page, button } = await opened();
    fireEvent.click(button);
    swipe(rowOf(page, 'Task k5'), 140);
    fireEvent.pointerDown(document.body);
    await waitFor(() => expect(page.querySelector('.as-drop')).toBeNull());
    await waitFor(() => expect(run).toHaveBeenCalledExactlyOnceWith('task.done', { task: 'k5' }, { via: 'click' }));
  });

  it('a button press refused says so, so the list may move again', async () => {
    const onStill = vi.fn();
    render(
      <TrackSwipe right={{ label: 'Done', name: 'Done', icon: 'check', run: async () => false }} onStill={onStill}>
        <a href="#t">Ship it</a>
      </TrackSwipe>,
    );
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Done' })));
    expect(onStill.mock.calls).toEqual([[true], [false]]);
  });

  it('left is Tomorrow on an ask the person may snooze, for them alone (an Inbox mark), never the whole task', async () => {
    const { page, button } = await opened();
    fireEvent.click(button);
    // a followed task's row waits on no one: no Tomorrow
    await act(async () => swipe(rowOf(page, 'Task k5'), -140));
    expect(posts).toEqual([]);
    // QA's task waits on Ana: Tomorrow snoozes her ask alone; QA's task is not paused
    const reads = needsReads;
    swipe(rowOf(page, 'Approve release 0?'), -140);
    await waitFor(() => expect(posts.filter((p) => p.url === '/api/v2/inbox/marks')).toEqual([{ url: '/api/v2/inbox/marks', body: { item_ref: 'ask:v1:r0', state: 'snoozed', until: expect.any(String), expected_version: 'iv1' } }]));
    expect(run).not.toHaveBeenCalled();
    // the ask is gone until tomorrow; QA's task she asked for stays followed (a green row, nothing waits on her)
    await waitFor(() => {
      expect(lines(page)).toEqual(['Task k2', 'Task k5', 'Task k1', 'Task t0']);
      // The row updates optimistically. Finish the snooze's background read while this test still owns fetch.
      expect(needsReads).toBe(reads + 1);
      expect(queryClient.getQueryState(flowQuery.queryKey)?.fetchStatus).toBe('idle');
    });
  });

  it('an ask’s Done saved takes the row and its dot away at once, with no new read (Needs-you has no patch for it)', async () => {
    const { page, button } = await opened();
    fireEvent.click(button);
    const reads = needsReads;
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    swipe(rowOf(page, 'Approve release 0?'), 140);
    await act(() => vi.advanceTimersByTimeAsync(FLING_MS));

    expect(run).toHaveBeenCalledExactlyOnceWith('task.done', { task: 't0' }, { via: 'click' });
    expect(needsReads).toBe(reads);
    expect(lines(page)).toEqual(['Task k2', 'Task k5', 'Task k1']);

    await act(() => vi.advanceTimersByTimeAsync(LEAVE_MS));
    expect(dots(page)).toEqual(['as-on:t:k2', 'as-on:t:k1', 'as-on:t:k5']);
    expect(needsReads).toBe(reads);
  });

  it('shownOf: a leaving dot shows only where it was in sight, the last ones too as the strip empties', () => {
    const d = (key: string, leaving = false) => ({ key, ...(leaving && { leaving }) });
    const eight = Array.from({ length: 8 }, (_, i) => d(`k${i}`));
    // one that was in "+N" never mounts to shrink out
    expect(shownOf([...eight, d('gone', true)], 8).map((x) => x.key)).toEqual(eight.map((x) => x.key));
    // one in sight shrinks out where it was
    expect(shownOf([d('gone', true), ...eight], 8)).toHaveLength(9);
    expect(shownOf([d('a', true), d('b', true)], 0)).toHaveLength(2);
  });

  it('swipeEnd: about 90px each way, and only to a side the row has', () => {
    expect(swipeEnd(95, { right: true, left: false })).toBe('right');
    expect(swipeEnd(60, { right: true, left: true })).toBeNull();
    expect(swipeEnd(-120, { right: true, left: false })).toBeNull();
    expect(swipeEnd(-120, { right: true, left: true })).toBe('left');
  });
});
