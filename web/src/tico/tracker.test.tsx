import { QueryClientProvider } from '@tanstack/react-query';
import { cleanup, fireEvent, render, waitFor, within } from '@testing-library/react';
import type { ReactNode } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { queryClient } from '@/data';
import { headOrder, LIST_ROWS, moreText } from '@/conversation/headMarks';
import { AskStrip, shownOf } from './AskStrip';
import { followed, trackDots } from './tracker';

vi.mock('@/live/follow', () => ({ useFollow: vi.fn(), follow: vi.fn(() => () => {}) }));
const run = vi.hoisted(() => vi.fn(async () => ({ ok: true })));
vi.mock('@/actions', async (real) => ({ ...(await real<object>()), run }));

/* Tico's tracker as "Tidy dots": at most five marks, amber for what waits on the person first, then a hollow ring for
   each open task they asked for that someone else is on, then "+N"; the list waits-on-you first, a hairline, the work
   newest first and stale work last, each row opening its task (an ask with no task, the Inbox). Made-up rows: Ana
   asked for seven tasks; one waits on her, one has had no change for days, and one ask has no task. */

const ANA = 'human:ana';
const ago = (min: number) => new Date(Date.now() - min * 60_000).toISOString();
const task = (id: string, owner: string, min: number, more: object = {}) => ({ id, number: Number(id.slice(1)), title: `Task ${id}`, status: 'open', owner_id: owner, requester_id: ANA, created_at: ago(600), updated_at: ago(min), ...more });

const TASKS = [
  task('t0', 'bot:qa', 30), // waits on Ana (its ask is the amber dot): no ring of its own
  task('k1', 'bot:ops', 5, { turn: { state: 'bot', who: 'bot:ops', running: true } }),
  task('k2', 'human:sam', 1),
  task('k3', ANA, 2), // she holds it herself: not followed
  task('k4', 'bot:ops', 3, { snoozed: true }), // snoozed: out until it ends
  task('k5', 'human:sam', 10),
  task('k6', null as unknown as string, 4), // no one holds it: no one is on it
  task('k7', 'human:sam', 60 * 24 * 5), // no change for five days: stale, last
];
const NEEDS = [
  {
    id: 'v1:r0',
    kind: 'ask',
    task_id: 't0',
    requirement_id: 'r0',
    line: 'Approve release 0?',
    since: ago(30),
    item_version: 'iv7',
    task: { id: 't0', number: 100, title: 'Task t0', pipeline_id: 'eng', stage_id: 'qa', owner_id: 'bot:qa', late: false, stuck: false },
  },
  // an ask with no task (a key QA needs): answered in the Inbox
  { id: 'key:q1', kind: 'key', line: 'QA needs a Sentry key', since: ago(20), from_id: 'bot:qa' },
];

let needs: object[] = NEEDS;
let tasks: object[] = TASKS;
let sent: { method: string; path: string; body: unknown }[] = [];

beforeEach(() => {
  needs = NEEDS;
  tasks = TASKS;
  sent = [];
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    const u = new URL(String(url), 'http://x');
    const method = (init?.method ?? 'GET').toUpperCase();
    if (method !== 'GET') sent.push({ method, path: u.pathname, body: init?.body ? JSON.parse(String(init.body)) : null });
    const body =
      u.pathname === '/api/v2/needs-you'
        ? { items: needs, next: null }
        : u.pathname === '/api/v2/tasks'
          ? { tasks: u.searchParams.get('status') === 'open' ? tasks : [], next_after: null }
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
  vi.unstubAllGlobals();
});

const wrap = (ui: ReactNode) => render(<QueryClientProvider client={queryClient}>{ui}</QueryClientProvider>);
const dots = (page: HTMLElement) => [...page.querySelectorAll<HTMLElement>('.as > i')].map((d) => `${d.className}:${d.dataset.key}`);
const lines = (page: HTMLElement) => [...page.querySelectorAll('.hl-drop .hl-line')].map((l) => l.textContent);
const rowOf = (page: HTMLElement, title: string) => [...page.querySelectorAll<HTMLElement>('.hl-drop .hl-row')].find((r) => r.textContent?.includes(title))!;
const itemOf = (page: HTMLElement, title: string) => rowOf(page, title).closest('li')!;

async function opened() {
  const { container } = wrap(<AskStrip me={ANA} />);
  const button = await waitFor(() => {
    const b = container.querySelector<HTMLButtonElement>('button.as');
    expect(b?.querySelectorAll('i')).toHaveLength(5);
    return b!;
  });
  return { page: container, button };
}

describe("Tico's tracker dots", () => {
  it('are amber for what waits on the person, first, then a hollow ring per followed task, newest change first, five at most and "+N"', async () => {
    const { page, button } = await opened();
    // the stale one is the sixth: past the five, in "+1"
    expect(dots(page)).toEqual(['as-dot:v1:r0', 'as-dot:key:q1', 'as-on:t:k2', 'as-on:t:k1', 'as-on:t:k5']);
    expect(button.querySelector('.as-more')?.textContent).toBe('+1');
    expect(button.getAttribute('aria-label')).toBe('2 things wait on you, 4 tasks you follow');
  });

  it('fill the five with what waits on the person: 43 asks and 6 tasks are five amber and "+44"', async () => {
    needs = Array.from({ length: 43 }, (_, i) => ({ id: `key:q${i}`, kind: 'key', line: `Key ${i}`, since: ago(i), from_id: 'bot:qa' }));
    tasks = Array.from({ length: 6 }, (_, i) => task(`k${i + 1}`, 'bot:ops', i));
    const { container } = wrap(<AskStrip me={ANA} />);
    await waitFor(() => expect(container.querySelector('.as-more')?.textContent).toBe('+44'));
    expect([...container.querySelectorAll('.as > i')].map((d) => d.className)).toEqual(Array(5).fill('as-dot'));
    // the list shows its first ten, then a quiet "N more"
    fireEvent.click(container.querySelector('button.as')!);
    expect(container.querySelectorAll('.hl-drop .hl-row')).toHaveLength(LIST_ROWS);
    expect(container.querySelector('.hl-foot')?.textContent).toBe('39 more');
  });

  it('one ask and four tasks are one amber and four rings, no "+N"', async () => {
    needs = [NEEDS[1]!];
    tasks = Array.from({ length: 4 }, (_, i) => task(`k${i + 1}`, 'bot:ops', i));
    const { container } = wrap(<AskStrip me={ANA} />);
    await waitFor(() => expect(container.querySelectorAll('.as > i')).toHaveLength(5));
    expect([...container.querySelectorAll('.as > i')].map((d) => d.className)).toEqual(['as-dot', 'as-on', 'as-on', 'as-on', 'as-on']);
    expect(container.querySelector('.as-more')).toBeNull();
  });

  it('follow only open tasks someone else holds that no ask names, never snoozed ones', () => {
    const lines = [{ key: 'v1:r0', task: 't0', line: 'Approve?', who: 'bot:qa', since: ago(1), href: null }];
    const on = followed(TASKS, lines, ANA);
    expect(on.map((t) => t.id)).toEqual(['k2', 'k1', 'k5', 'k7']);
    expect(trackDots(lines, on).map((d) => [d.kind, d.key])).toEqual([
      ['ask', 'v1:r0'],
      ['on', 't:k2'],
      ['on', 't:k1'],
      ['on', 't:k5'],
      ['on', 't:k7'],
    ]);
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

  it('"+N" stays short however many more there are', () => {
    expect(moreText(5)).toBe('+5');
    expect(moreText(99)).toBe('+99');
    expect(moreText(100)).toBe('99+');
    expect(moreText(1234)).toBe('99+');
  });
});

describe("Tico's tracker list", () => {
  it('waits on the person first, a hairline, then the work newest first, stale work last and dimmed; each row its mark, face and age', async () => {
    const { page, button } = await opened();
    fireEvent.click(button);
    expect(lines(page)).toEqual(['Approve release 0?', 'QA needs a Sentry key', 'Task k2', 'Task k1', 'Task k5', 'Task k7']);
    expect(rowOf(page, 'Approve release 0?').querySelector('.hl-mark')?.className).toBe('hl-mark is-wait');
    expect(rowOf(page, 'Task k1').querySelector('.hl-mark')?.className).toBe('hl-mark is-work');
    expect(rowOf(page, 'Task k7').querySelector('.hl-mark')?.className).toBe('hl-mark is-stale');
    expect(itemOf(page, 'Task k2').className).toBe('is-after-wait');
    expect(itemOf(page, 'Task k7').className).toBe('is-stale');
    expect(rowOf(page, 'Task k2').querySelector('.hl-face .sr-only')?.textContent).toBe(', Sam Lee');
    expect(rowOf(page, 'Task k2').querySelector('.hl-age')?.textContent).toBe('1m');
    expect(rowOf(page, 'Task k7').querySelector('.hl-age')?.textContent).toBe('5d');
  });

  it('headOrder: waits first as given, then work newest first, stale last', () => {
    const now = Date.parse('2026-12-06T12:00:00Z');
    const r = (key: string, kind: 'wait' | 'work', at: string) => ({ key, kind, at });
    const out = headOrder([r('w1', 'work', '2026-12-06T10:00:00Z'), r('a1', 'wait', '2026-11-01T00:00:00Z'), r('w2', 'work', '2026-12-01T00:00:00Z'), r('w3', 'work', '2026-12-06T11:00:00Z'), r('a2', 'wait', '2026-12-06T11:59:00Z')], now);
    expect(out.map((x) => [x.key, x.stale])).toEqual([
      ['a1', false],
      ['a2', false],
      ['w3', false],
      ['w1', false],
      ['w2', true],
    ]);
  });

  it('opens each row where it is answered: a task’s ask its task, an ask with no task the Inbox, a followed task itself', async () => {
    const { page, button } = await opened();
    fireEvent.click(button);
    expect(rowOf(page, 'Approve release 0?').getAttribute('href')).toBe('/task/100');
    expect(rowOf(page, 'QA needs a Sentry key').getAttribute('href')).toBe('/inbox');
    expect(rowOf(page, 'Task k1').getAttribute('href')).toBe('/task/1');
  });

  it('has Done on a task’s row and Snooze on an ask the person may snooze, from the actions that exist', async () => {
    const { page, button } = await opened();
    fireEvent.click(button);
    const acts = (title: string) => [...itemOf(page, title).querySelectorAll('.sw-act')].map((b) => b.getAttribute('aria-label'));
    expect(acts('Approve release 0?')).toEqual(['Snooze until tomorrow', 'Done']);
    // an ask with no task is answered in the Inbox: nothing here
    expect(acts('QA needs a Sentry key')).toEqual([]);
    expect(acts('Task k1')).toEqual(['Done']);
    fireEvent.click(within(itemOf(page, 'Task k1')).getByRole('button', { name: 'Done' }));
    await waitFor(() => expect(run).toHaveBeenCalledWith('task.done', { task: 'k1' }, { via: 'click' }));
    fireEvent.click(within(itemOf(page, 'Approve release 0?')).getByRole('button', { name: 'Snooze until tomorrow' }));
    await waitFor(() => expect(sent.find((s) => s.path === '/api/v2/inbox/marks')).toMatchObject({ method: 'PUT', body: { state: 'snoozed', expected_version: 'iv7' } }));
  });
});
