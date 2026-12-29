import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRouter, RouterProvider } from '@tanstack/react-router';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { queryClient } from '@/data';
import { Toasts } from '@/kit/Toast';
import { changeBoardSearch, forgetPlaces, keepRows, NEEDS_YOU, nextInList } from '@/lib';
import { TaskList, type TaskListProps } from './TaskLists';

/* The list beside a task open over a page (the task modal's left column): the list it was opened from, the task in it. */

vi.mock('@/live/follow', () => ({ useFollow: vi.fn() }));

const ENG = { id: 'eng', name: 'Engineering', stages: [{ id: 'review', name: 'Review' }, { id: 'qa', name: 'QA' }], done: null };
const row = (n: number, title: string, stage: string, more: Record<string, unknown> = {}) => ({ id: `t${n}`, number: n, title, status: 'open', pipeline_id: 'eng', stage_id: stage, owner_id: 'bot:qa', labels: [], turn: null, updated_at: '2026-11-18T09:00:00Z', created_at: `2026-11-0${n % 9 || 1}T00:00:00Z`, version: 1, ...more });

/** The open task as the modal read it. */
const cur = (r: object) => r as TaskListProps['current'];

let tasks: (params: URLSearchParams) => unknown;
const calls: string[] = [];
beforeAll(() => {
  queryClient.setDefaultOptions({ queries: { ...queryClient.getDefaultOptions().queries, retry: false, staleTime: Infinity } });
});
beforeEach(() => {
  calls.length = 0;
  queryClient.clear();
  queryClient.setQueryData(['pipelines'], [ENG]);
  queryClient.setQueryData(['directory'], { actors: [{ id: 'bot:qa', kind: 'agent', name: 'QA Agent' }], byId: { 'bot:qa': { id: 'bot:qa', kind: 'agent', name: 'QA Agent' } } });
  queryClient.setQueryData(['flow'], { count: 0, items: [] });
  tasks = () => ({ tasks: [] });
  vi.stubGlobal('fetch', async (url: string) => {
    calls.push(String(url));
    const u = new URL(String(url), 'http://x');
    const body = u.pathname === '/api/v2/tasks' ? tasks(u.searchParams) : {};
    return new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });
  });
});
afterEach(() => {
  vi.unstubAllGlobals();
  forgetPlaces();
});

function show(props: TaskListProps) {
  const root = createRootRoute({ component: () => <TaskList {...props} /> });
  const router = createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: [`/tasks?task=${props.open}`] }) });
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
}
const titles = () => [...document.querySelectorAll('.li-title')].map((t) => t.textContent);
const head = () => document.querySelector('.li-head') as HTMLElement;

describe("a pipeline's list", () => {
  const rows = [row(7, 'Bulk edit stock', 'review'), row(8, 'Postal codes', 'qa'), row(5, 'Rate fallback', 'review')];
  beforeEach(() => {
    // the pipeline's read, and a stage's read by priority (Tico's order)
    tasks = (p) => (p.get('sort') === 'priority' ? { tasks: rows.filter((t) => t.stage_id === p.get('stage')).reverse() } : { tasks: rows });
  });

  it("shows the open task's stage in the board's order, the task chosen; another stage from its head", async () => {
    show({ list: 'eng', open: '7', current: cur(row(7, 'Bulk edit stock', 'review')) });
    await waitFor(() => expect(titles()).toEqual(['Bulk edit stock', 'Rate fallback']));
    expect(head().textContent).toBe('EngineeringReview2');
    expect(screen.getByRole('link', { name: /Bulk edit stock/ }).getAttribute('aria-current')).toBe('true');
    // the board's own read, never Tico's per-person order unless it is picked
    expect(calls.some((c) => c.includes('sort=priority'))).toBe(false);
    fireEvent.click(within(head()).getByRole('button', { name: /^Engineering/ }));
    fireEvent.click(await screen.findByRole('menuitem', { name: /^QA/ }));
    await waitFor(() => expect(titles()).toEqual(['Postal codes']));
  });

  it('goes on in the board’s order, past a stage’s last row to the next stage’s first; a sort changes the order it goes on in', async () => {
    show({ list: 'eng', open: '7', current: cur(row(7, 'Bulk edit stock', 'review')) });
    await waitFor(() => expect(titles()).toEqual(['Bulk edit stock', 'Rate fallback']));
    expect(nextInList('t7', 'eng')).toBe('5');
    expect(nextInList('t5', 'eng')).toBe('8');
    expect(nextInList('t8', 'eng')).toBeNull();
    act(() => changeBoardSearch('eng', { sort: 'priority' }));
    await waitFor(() => expect(titles()).toEqual(['Rate fallback', 'Bulk edit stock']));
    expect(calls.some((c) => c.includes('stage=review') && c.includes('sort=priority'))).toBe(true);
    expect(nextInList('t5', 'eng')).toBe('7');
    expect(nextInList('t7', 'eng')).toBe('8');
    act(() => changeBoardSearch('eng', { sort: null }));
    await waitFor(() => expect(titles()).toEqual(['Bulk edit stock', 'Rate fallback']));
  });

  it('puts what waits on the person first in its stage, as the board does, and goes on in that order', async () => {
    queryClient.setQueryData(['flow'], { count: 1, items: [], task_ids: ['t5'] });
    show({ list: 'eng', open: '7', current: cur(row(7, 'Bulk edit stock', 'review')) });
    await waitFor(() => expect(titles()).toEqual(['Rate fallback', 'Bulk edit stock']));
    expect(nextInList('t5', 'eng')).toBe('7');
    expect(nextInList('t7', 'eng')).toBe('8');
    // filtered, the same: what is left of the stage, waiting first
    act(() => changeBoardSearch('eng', { owner: 'bot:qa' }));
    await waitFor(() => expect(calls.some((c) => c.includes('owner=bot%3Aqa'))).toBe(true));
    await waitFor(() => expect(titles()).toEqual(['Rate fallback', 'Bulk edit stock']));
  });

  it('reads a task the pointer rests on, never one it sweeps past or the one open', async () => {
    show({ list: 'eng', open: '7', current: cur(row(7, 'Bulk edit stock', 'review')) });
    const rate = await screen.findByRole('link', { name: /Rate fallback/ });
    const bulk = screen.getByRole('link', { name: /Bulk edit stock/ });
    const reads = (n: number) => calls.filter((c) => c.includes(`/api/v2/tasks/%23${n}`));
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    try {
      fireEvent.pointerEnter(rate);
      vi.advanceTimersByTime(30);
      fireEvent.pointerLeave(rate);
      fireEvent.pointerEnter(bulk);
      vi.advanceTimersByTime(200);
      expect(reads(5)).toEqual([]);
      expect(reads(7)).toEqual([]);
      fireEvent.pointerEnter(rate);
      vi.advanceTimersByTime(60);
    } finally {
      vi.useRealTimers();
    }
    await waitFor(() => expect(reads(5)).toHaveLength(1));
    expect(reads(7)).toEqual([]);
  });

  it('keeps task rows when More fails temporarily and hides them if the next page refuses access', async () => {
    let status = 503;
    const first = { tasks: [rows[0], rows[2]], next_after: 'p2', counts: { stage: { review: 3 }, total: 3 } };
    vi.stubGlobal('fetch', async (url: string) => {
      const u = new URL(String(url), 'http://x');
      if (u.pathname !== '/api/v2/tasks') return Response.json({});
      return u.searchParams.has('after')
        ? Response.json({ error: { code: 'read_failed', detail: 'Read failed', retryable: false } }, { status })
        : Response.json(first);
    });

    render(<Toasts />);
    show({ list: 'eng', open: '7' });
    fireEvent.click(await screen.findByRole('button', { name: 'More tasks' }));
    expect(await screen.findByText("Couldn't read more")).toBeTruthy();
    expect(titles()).toEqual(['Bulk edit stock', 'Rate fallback', 'More tasks']);
    expect(nextInList('t7', 'eng')).toBe('5');

    status = 403;
    fireEvent.click(screen.getByRole('button', { name: 'More tasks' }));
    expect(await screen.findByText("These tasks didn't load · no access")).toBeTruthy();
    expect(titles()).toEqual([]);
    expect(nextInList('t7', 'eng')).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    expect(await screen.findByText('Rate fallback')).toBeTruthy();
  });

  it('sorted, a failed read says why, though the open task names its stage', async () => {
    changeBoardSearch('eng', { sort: 'oldest' });
    vi.stubGlobal('fetch', async (url: string) => {
      calls.push(String(url));
      return new Response('{}', { status: 500, headers: { 'Content-Type': 'application/json' } });
    });
    show({ list: 'eng', open: '7', current: cur(row(7, 'Bulk edit stock', 'review')) });
    expect(await screen.findByText("These tasks didn't load · server error")).toBeTruthy();
    // a server error is read again by itself once the stream is back
    expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
  });
});

describe("the open task's row", () => {
  it('is brought into view when its list opens with it far down, and stays put for one already in view', async () => {
    const many = Array.from({ length: 40 }, (_, i) => row(i + 1, `Task ${i + 1}`, 'review'));
    tasks = () => ({ tasks: many });
    // a box 400 high, its rows 34 each
    vi.spyOn(Element.prototype, 'getBoundingClientRect').mockImplementation(function (this: Element) {
      const at = [...document.querySelectorAll('.li')].indexOf(this);
      const box = document.querySelector('.li-body');
      return at < 0 ? new DOMRect(0, 0, 300, 400) : new DOMRect(0, at * 34 - (box?.scrollTop ?? 0), 300, 34);
    });
    try {
      show({ list: 'eng', open: '30', current: cur(many[29]!) });
      await waitFor(() => expect(titles()).toHaveLength(40));
      // the 30th row, 986 down, in the middle of the box
      expect(document.querySelector('.li-body')!.scrollTop).toBe(986 - 183);
      cleanup();
      show({ list: 'bot:qa', open: '3', current: cur(many[2]!) });
      await waitFor(() => expect(titles()).toHaveLength(40));
      expect(document.querySelector('.li-body')!.scrollTop).toBe(0);
    } finally {
      vi.restoreAllMocks();
    }
  });
});

describe('a list that is gone', () => {
  it('a pipeline the pipelines read lacks (retired, mistyped) is Needs you, its rows opening with Needs you', async () => {
    const item = { id: 't3', number: 3, title: 'Approve the note', pipeline_id: 'eng', stage_id: 'qa', owner_id: 'bot:qa', stuck: false, since: '2026-11-18T09:00:00Z' };
    queryClient.setQueryData(['flow'], { count: 1, items: [item] });
    show({ list: 'retired-pipe', open: '3' });
    await waitFor(() => expect(head().textContent).toBe('Inbox'));
    expect(titles()).toEqual(['Approve the note']);
    expect(screen.getByRole('link', { name: /Approve the note/ }).closest('[data-list]')?.getAttribute('data-list')).toBe('');
  });
});

describe("a list a page drew (an agent's own list, its done tasks)", () => {
  it('is those rows in their order, the open task among them, and an answer goes on down them', async () => {
    keepRows('rows:qa:launch', 'Launch', [row(9, 'Pick the date', 'qa'), row(4, 'Write the note', 'qa', { status: 'done' }), row(6, 'Send it', 'qa')]);
    show({ list: 'rows:qa:launch', open: '4' });
    await waitFor(() => expect(titles()).toEqual(['Pick the date', 'Write the note', 'Send it']));
    expect(head().textContent).toBe('Launch');
    expect(calls.some((c) => c.includes('owner='))).toBe(false);
    expect(nextInList('t4', 'rows:qa:launch')).toBe('6');
  });

  it('not drawn since the app loaded (a link, a reload): Needs you', async () => {
    show({ list: 'rows:qa:launch', open: '4' });
    await waitFor(() => expect(head().textContent).toBe('Inbox'));
  });
});

describe('Needs you', () => {
  it('lists what waits on the person in its order, the task chosen; an answer goes on down it', async () => {
    const item = (n: number, title: string) => ({ id: `t${n}`, number: n, title, pipeline_id: 'eng', stage_id: 'qa', owner_id: 'bot:qa', stuck: false, since: '2026-11-18T09:00:00Z' });
    queryClient.setQueryData(['flow'], { count: 2, items: [item(3, 'Approve the note'), item(4, '(B) (SHIP ASAP) - Pick the date')] });
    show({ list: undefined, open: '3' });
    await waitFor(() => expect(titles()).toEqual(['Approve the note', 'Pick the date']));
    expect(head().textContent).toBe('Inbox');
    // every row is the person's: no dot on any; a row shows its title without leading tags, the whole one on hover
    expect(screen.queryByRole('img', { name: 'Waits on you' })).toBeNull();
    expect(screen.getByRole('link', { name: /Pick the date/ }).getAttribute('title')).toBe('(B) (SHIP ASAP) - Pick the date');
    expect(screen.getByRole('link', { name: /Approve the note/ }).getAttribute('aria-current')).toBe('true');
    expect(nextInList('t3', NEEDS_YOU)).toBe('4');
  });
});

describe("a teammate's list", () => {
  it('reads one page of their open tasks, their id exact, and has the task opened from it though it is done', async () => {
    tasks = () => ({ tasks: [row(7, 'Bulk edit stock', 'qa')] });
    show({ list: 'bot:qa', open: '12', current: cur(row(12, 'Shipped the fix', 'qa', { status: 'done' })) });
    await waitFor(() => expect(titles()).toEqual(['Shipped the fix', 'Bulk edit stock']));
    expect(head().textContent).toBe('QA Agent');
    const read = new URL(calls.find((c) => c.includes('owner='))!, 'http://x').searchParams;
    expect(Object.fromEntries(read)).toEqual({ owner: 'bot:qa', status: 'open', brief: 'true', exact: 'true', limit: '200', links: 'false' });
    expect(calls.filter((c) => c.includes('owner='))).toHaveLength(1);
    expect(nextInList('t12', 'bot:qa')).toBe('7');
  });

  it('rows on screen whose read is then refused hide and say why', async () => {
    let refuse = false;
    tasks = () => ({ tasks: [row(7, 'Bulk edit stock', 'qa')] });
    vi.stubGlobal('fetch', async (url: string) => {
      const u = new URL(String(url), 'http://x');
      if (refuse && u.searchParams.get('owner')) return Response.json({ error: { code: 'forbidden', detail: 'No.' } }, { status: 403 });
      return Response.json(u.pathname === '/api/v2/tasks' ? tasks(u.searchParams) : {});
    });
    show({ list: 'bot:qa', open: '12' });
    await waitFor(() => expect(titles()).toEqual(['Bulk edit stock']));
    refuse = true;
    await act(() => queryClient.refetchQueries({ predicate: (q) => JSON.stringify(q.queryKey).includes('bot:qa') }));
    expect(await screen.findByText("These tasks didn't load · no access")).toBeTruthy();
    expect(titles()).toEqual([]);
  });

    it('one the roster does not know is Needs you, never every task, and their list is never read', async () => {
    queryClient.setQueryData(['flow'], { count: 0, items: [] });
    show({ list: 'bot:gone', open: '12' });
    await waitFor(() => expect(head().textContent).toBe('Inbox'));
    expect(calls.some((c) => c.includes('owner='))).toBe(false);
  });
});

describe('search hits', () => {
  it("are Cmd+K's: the same few, the id a board shows found by its number first, the task picked among them", async () => {
    tasks = (p) => (p.get('number') === '412' ? { tasks: [row(412, 'Rate fallback', 'qa')] } : { tasks: [row(7, 'G412 notes', 'qa')] });
    show({ list: 'search:G412', open: '412', current: cur(row(412, 'Rate fallback', 'qa')) });
    await waitFor(() => expect(titles()).toEqual(['Rate fallback', 'G412 notes']));
    expect(head().textContent).toBe('“G412”');
    // the words, Cmd+K's few; the id a board shows, by its exact number: that one task
    const asked = calls.map((c) => new URL(c, 'http://x').searchParams).filter((p) => p.has('search') || p.has('number'));
    expect(asked.map((p) => [p.get('search') ?? `number=${p.get('number')}`, p.get('limit')])).toEqual([
      ['G412', '8'],
      ['number=412', '1'],
    ]);
    expect(screen.getByRole('link', { name: /Rate fallback/ }).getAttribute('aria-current')).toBe('true');
  });
});
