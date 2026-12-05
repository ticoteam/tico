import { QueryClientProvider, QueryObserver } from '@tanstack/react-query';
import { createMemoryHistory, createRootRouteWithContext, createRoute, createRouter, Outlet, RouterProvider } from '@tanstack/react-router';
import { act, cleanup, fireEvent, render, renderHook, screen, waitFor, within } from '@testing-library/react';
import type { ReactNode } from 'react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { ActionsRoot } from '@/actions';
import { keys, queryClient } from '@/data';
import { Toasts } from '@/kit/Toast';
// eslint-disable-next-line no-restricted-imports -- the test hands the page a stream event, as the shell's startLive does
import { dispatch, installPatchers, resetPatchState } from '@/live/patch';
import { follow, resetFollows } from '@/live/follow';
import { forgetPlaces, hearListClicks, openTasksOver } from '@/lib';
import { writePref } from '@/prefs';
import { dragTo } from '@/test/drag';
import type * as VirtualListModule from '@/kit/VirtualList';
import { leaveNeedsYou, needsYouWithout, useNeedsYou } from './needs';
import { NeedsYouPage } from './NeedsYouPage';
import { NeedsYouViews } from './NeedsYouViews';
import { flowCountQuery, flowListParams, flowListQuery, flowQuery, listParams, loadMoreOf, pipelinesQuery, pipelineTasksQuery, refreshLoaded, shelfQuery, STATUS_BACKSTOP_MS, useFlowCountRefresh, type Pipeline, type TaskItem } from './queries';
import { TasksPage } from './TasksPage';
import { NEW_TITLE } from './search';

vi.mock('@/tico/dot', () => ({ Dot: () => <span className="dot" />, dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null } }));
type VirtualLists = typeof VirtualListModule;
// The real long list, with what each draw was asked to do kept (a long Needs you measures its rows).
const virtual = vi.hoisted(() => ({ measure: [] as (boolean | undefined)[], keys: [] as string[][] }));
vi.mock('@/kit/VirtualList', async (orig) => {
  const real = await orig<VirtualLists>();
  return {
    ...real,
    VirtualList: (p: Parameters<typeof real.VirtualList>[0]) => {
      virtual.measure.push(p.measure);
      virtual.keys.push(p.items.map((it) => p.getKey(it)));
      return real.VirtualList(p);
    },
  };
});

type Reply = { status: number; body: unknown };
let posts: { url: string; body: unknown }[] = [];
function serve(reply: (url: string, method: string) => Reply | Promise<Reply>) {
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    const method = init?.method ?? 'GET';
    if (method === 'POST') posts.push({ url: String(url), body: typeof init?.body === 'string' ? JSON.parse(init.body) : init?.body });
    const r = await reply(String(url), method);
    return new Response(JSON.stringify(r.body), { status: r.status, headers: { 'Content-Type': 'application/json' } });
  });
}

function show(node: ReactNode, at: string, state?: Record<string, unknown>) {
  const flow = at.split('?')[0] === '/needs-you';
  // The shell's ActionsRoot lends the router to the action layer: a view action (Filter, View) runs through it.
  const root = createRootRouteWithContext<{ queryClient: typeof queryClient }>()({
    component: function TestShell() {
      useFlowCountRefresh(flow);
      return (
        <>
          <ActionsRoot dot={() => null} fold={() => undefined} />
          {flow ? <Outlet /> : node}
        </>
      );
    },
  });
  // the Needs you page as its route was before it moved to the top of Tasks: Mine's list read first
  const needs = createRoute({
    getParentRoute: () => root,
    path: '/needs-you',
    validateSearch: (s: Record<string, unknown>): { view?: 'all' } => (s.view === 'all' ? { view: 'all' } : {}),
    loaderDeps: ({ search }) => ({ all: search.view === 'all' }),
    loader: ({ deps }) => (deps.all ? undefined : queryClient.ensureQueryData(flowQuery)),
    component: () => node,
  });
  const routeTree = flow ? root.addChildren([needs]) : root;
  const router = createRouter({ routeTree, context: { queryClient }, history: createMemoryHistory({ initialEntries: [at] }) });
  if (state) router.history.replace(at, state as never);
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
      <Toasts />
    </QueryClientProvider>,
  );
  return router;
}

const ME = 'human:me';
const PIPE: Pipeline = {
  id: 'eng',
  name: 'Engineering',
  stages: [
    { id: 's1', name: 'Inbox' },
    { id: 's2', name: 'Doing' },
  ],
  owner: null,
  done: { id: 'sd', name: 'Done' },
  closed: { id: 'sc', name: 'Closed' },
  mayChange: true,
};
const ago = (min: number) => new Date(Date.now() - min * 60_000).toISOString();
const task = (id: string, number: number, title: string, stage: string, extra: Partial<TaskItem> = {}): TaskItem => ({
  id,
  number,
  title,
  status: 'open',
  pipeline_id: 'eng',
  stage_id: stage,
  owner_id: null,
  labels: [],
  turn: null,
  updated_at: ago(30),
  stage_since: ago(30),
  version: 1,
  ...extra,
});
const listKey = keys.tasks.list(listParams('eng', {}));
const seed = (tasks: TaskItem[]) => {
  queryClient.setQueryData(pipelinesQuery.queryKey, [PIPE]);
  queryClient.setQueryData(listKey, { tasks, cursor: 'c1' });
  queryClient.setQueryData(['flow'], { count: 0, items: [] });
};
const stageOf = (id: string) => queryClient.getQueryData<{ tasks: TaskItem[] }>(listKey)?.tasks.find((t) => t.id === id)?.stage_id;

beforeAll(() => {
  queryClient.setDefaultOptions({ queries: { ...queryClient.getDefaultOptions().queries, retry: false } });
  installPatchers();
});
beforeEach(() => {
  posts = [];
  // the row the person is on in Needs you, and the order it was drawn in, start over
  forgetPlaces();
  resetPatchState();
  resetFollows();
  localStorage.clear();
  queryClient.clear();
  queryClient.setQueryData(['me'], { id: ME, email: '', role: 'person', slug: null });
  queryClient.setQueryData(['directory'], { actors: [], byId: {} });
  queryClient.setQueryData(['tags'], []);
  queryClient.setQueryData(flowCountQuery.queryKey, { count: 0, wakeAt: null });
});
afterEach(() => vi.unstubAllGlobals());

it('finishes the route’s pipeline read when the shell unsubscribes', async () => {
  let respond!: (reply: Reply) => void;
  serve(() => new Promise((resolve) => { respond = resolve; }));
  const loaded = queryClient.ensureQueryData(pipelinesQuery);
  const stop = new QueryObserver(queryClient, pipelinesQuery).subscribe(() => {});
  stop();
  respond({ status: 200, body: { pipelines: [{ id: PIPE.id, name: PIPE.name, stages: PIPE.stages }] } });
  await expect(loaded).resolves.toEqual([expect.objectContaining({ id: PIPE.id })]);
});

it('names the agents with a ❓ question or an ask waiting on the person, not those with tasks, pauses or requests @4857-S9', async () => {
  serve(() => ({
    status: 200,
    body: {
      items: [
        { id: 'q1', kind: 'question', from_id: 'bot:qa', conversation_id: 'home-qa' },
        { id: 'a1', kind: 'ask', ask: { kind: 'ok', asked_by: 'bot:fin' }, task: { id: 't9', pipeline_id: 'finance' } },
        { id: 'a2', kind: 'ask', ask: { kind: 'ok', asked_by: null }, task: { id: 't8', pipeline_id: 'eng', owner_id: 'human:me', requester_id: 'bot:eng' } },
        { id: 't1', kind: 'task', from_id: 'bot:ops' },
        { id: 'p1', kind: 'paused', bots: ['bot:ops'] },
        { id: 'r1', kind: 'access', from_id: 'bot:tools' },
      ],
    },
  }));
  expect((await queryClient.fetchQuery(flowQuery)).asks).toEqual([
    { id: 'q1', kind: 'question', by: 'bot:qa', pipeline: null, href: '/threads/home-qa', task: null, wait: 'q1' },
    { id: 'a1', kind: 'ask', by: 'bot:fin', pipeline: 'finance', href: '/task/t9', task: 't9', wait: 'a1' },
    { id: 'a2', kind: 'ask', by: 'bot:eng', pipeline: 'eng', href: '/task/t8', task: 't8', wait: 'a2' },
  ]);
});

it('finishes the route’s Needs you read when the shell unsubscribes', async () => {
  let respond!: (reply: Reply) => void;
  serve(() => new Promise((resolve) => { respond = resolve; }));
  const loaded = queryClient.ensureQueryData(flowQuery);
  const stop = new QueryObserver(queryClient, flowQuery).subscribe(() => {});
  stop();
  respond({ status: 200, body: { items: [] } });
  await expect(loaded).resolves.toEqual({ count: 0, items: [], requests: [], task_ids: [], waits: {}, approvals: [], asks: [], order: [], sorting: false, sortingUntil: null, version: null, itemIds: [], rowIds: [], itemOrder: [], nextWake: null });
});

it('keeps the Reconcile summary on a Needs you row that folds several items of one task', async () => {
  const brief = { id: 't1', number: 3, title: 'Make the shots', pipeline_id: 'p', stage_id: 's', owner_id: 'bot:ops' };
  const ask = { kind: 'ask', task_id: 't1', requirement_id: 'r1', line: 'OK the cut?', since: ago(60), task: brief };
  const shots = { kind: 'ask', task_id: 't1', requirement_id: 'paid_render:t1', line: 'Reconcile 1 shot', since: ago(30), task: brief };
  serve(() => ({ status: 200, body: { items: [ask, shots] } }));
  const flow = await queryClient.fetchQuery(flowQuery);
  expect(flow.items.map((i) => i.about)).toEqual(['Reconcile 1 shot · Make the shots']);
  // the one row waits on both: an answer to the OK leaves it waiting on the shots
  expect(flow.waits).toEqual({ t1: ['r1', 'paid_render:t1'] });
});

it('a board card shows its shots to reconcile apart from its turn and status line', async () => {
  serve(() => ({ status: 200, body: {} }));
  seed([task('a1', 7, 'Fix the export', 's1', { reconcile: { who: 'human:me', line: 'Reconcile 2 shots' } })]);
  show(<TasksPage pipeline="eng" search={{}} />, '/tasks/eng');
  expect(within(await screen.findByTitle('Fix the export')).getByText('Reconcile 2 shots')).toBeTruthy();
});

it('a list row shows its shots to reconcile, as its card does', async () => {
  serve(() => ({ status: 200, body: {} }));
  seed([task('a1', 7, 'Fix the export', 's1', { reconcile: { who: 'human:me', line: 'Reconcile 2 shots' } })]);
  show(<TasksPage pipeline="eng" search={{ view: 'list' }} />, '/tasks/eng?view=list');
  const row = (await screen.findByTitle('Fix the export')).closest('a') as HTMLElement;
  expect(row.querySelector('.row-pills')?.textContent).toBe('Reconcile 2 shots');
});

it('keeps Needs you cached when returning to Tasks, where the live needs topic stays followed', async () => {
  seed([]);
  show(<NeedsYouPage />, '/needs-you');
  await screen.findByRole('heading', { name: 'Nothing waits on you' });
  cleanup();
  expect(queryClient.getQueryState(flowQuery.queryKey)?.isInvalidated).toBe(false);
});

describe('Tasks board and list @s0 @s9 @s10', () => {
  it('a board card opens its task under the pipeline, with a count per stage @s8', async () => {
    serve(() => ({ status: 200, body: {} }));
    seed([task('a1', 7, 'Fix the export', 's1'), task('a2', 8, 'Write the notes', 's2')]);
    show(<TasksPage pipeline="eng" search={{}} />, '/tasks/eng');
    const card = await screen.findByTitle('Fix the export');
    expect(card.getAttribute('href')).toBe('/tasks/eng/7');
    expect(within(card).queryByText('Late')).toBeNull();
    expect(within(screen.getByTitle('Write the notes')).queryByText('Late')).toBeNull();
  });

  it('the head is one crumb line ending in the pipeline as its pick, then only ＋ and "⋯" @P1', async () => {
    serve(() => ({ status: 200, body: {} }));
    seed([task('a1', 7, 'Fix the export', 's1')]);
    show(<TasksPage pipeline="eng" search={{}} />, '/tasks/eng');
    await screen.findByTitle('Fix the export');
    const head = document.querySelector('header.pk-head') as HTMLElement;
    const crumb = within(head).getByRole('navigation', { name: 'Breadcrumb' });
    // the pipeline's name once, as the pick to another pipeline, in the h1: no second title under the head
    expect(within(crumb).getByRole('heading', { level: 1 }).textContent).toBe('Engineering');
    expect(within(head).getAllByText('Engineering')).toHaveLength(1);
    expect(document.querySelectorAll('h1')).toHaveLength(1);
    // the right side: ＋ (an icon, its name read aloud only) and "⋯"; Filter and the view switch are in "⋯"
    const buttons = within(head).getAllByRole('button').filter((b) => !crumb.contains(b));
    expect(buttons.map((b) => b.getAttribute('aria-label'))).toEqual(['New task', 'More']);
    expect(within(head).getByRole('button', { name: 'New task' }).textContent).toBe('');
    expect(within(head).queryByRole('button', { name: 'Filter' })).toBeNull();
    expect(within(head).queryByRole('radiogroup')).toBeNull();
    // Search is in "⋯" too: no field in the head until it is asked for
    expect(within(head).queryByRole('textbox', { name: 'Search tasks' })).toBeNull();
    fireEvent.click(within(head).getByRole('button', { name: 'More' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Search' }));
    expect(await within(head).findByRole('textbox', { name: 'Search tasks' })).toBeTruthy();
    // no Back arrow: Tasks is the way back
    expect(within(head).queryByRole('link', { name: /^Back/ })).toBeNull();
  });

  it('a plain press on a board card opens its task over the board, with the board as its list', async () => {
    serve(() => ({ status: 200, body: {} }));
    seed([task('a1', 7, 'Fix the export', 's1'), task('a2', 8, 'Write the notes', 's1')]);
    const router = show(<TasksPage pipeline="eng" search={{}} />, '/tasks/eng');
    // as the app's router does (lib openOver)
    openTasksOver(router);
    hearListClicks(document);
    // pressed with Cmd it opens elsewhere: nothing opens here
    fireEvent.click(await screen.findByTitle('Fix the export'), { metaKey: true });
    expect(router.state.location.search).toEqual({});
    fireEvent.click(screen.getByTitle('Fix the export'));
    await waitFor(() => expect(router.state.location.search).toEqual({ task: 7, list: 'eng' }));
    expect(router.state.location.pathname).toBe('/tasks/eng');
  });

  it('a list row opens its task under the pipeline', async () => {
    serve(() => ({ status: 200, body: {} }));
    seed([task('a1', 7, 'Fix the export', 's1')]);
    show(<TasksPage pipeline="eng" search={{ view: 'list' }} />, '/tasks/eng?view=list');
    const row = await screen.findByTitle('Fix the export');
    expect(row.closest('a')?.getAttribute('href')).toBe('/tasks/eng/7');
  });

  it('a list row is one line: the amber dot only where it waits on you, its title without leading tags, the card\'s pills, its face and age @P2 @P3', async () => {
    serve(() => ({ status: 200, body: {} }));
    seed([
      task('a1', 7, '(B) (SHIP ASAP) - Fix the export', 's1'),
      task('a2', 8, '(B) [SEC-004] Remove credentials', 's1', { stuck: true, blocks: [{ id: 'b1', number: 613, label: 'E613' }] }),
    ]);
    queryClient.setQueryData(['flow'], { count: 1, items: [], task_ids: ['a1'] });
    show(<TasksPage pipeline="eng" search={{ view: 'list' }} />, '/tasks/eng?view=list');
    const mine = (await screen.findByTitle('(B) (SHIP ASAP) - Fix the export')).closest('a') as HTMLElement;
    const other = screen.getByTitle('(B) [SEC-004] Remove credentials').closest('a') as HTMLElement;
    await waitFor(() => expect(within(mine).getByRole('img', { name: 'Waits on you' })).toBeTruthy());
    expect(mine.querySelector('.row-title')?.textContent).toBe('Fix the export');
    expect(other.querySelector('.row-title')?.textContent).toBe('[SEC-004] Remove credentials');
    // one mark, still and amber: no glint, no stopped mark
    const dot = within(mine).getByRole('img', { name: 'Waits on you' });
    expect(dot.className).toBe('dot flow');
    expect([...dot.children].map((c) => c.tagName)).toEqual(['I']);
    expect(other.querySelector('.row-mark')?.childElementCount).toBe(0);
    expect(within(other).queryByText(/Stopped/)).toBeNull();
    // Blocks as the board's card says them, in the row's pills; a task without any has none
    const pills = other.querySelector('.row-pills') as HTMLElement;
    expect([...pills.children].map((c) => c.textContent)).toEqual(['Blocks E613']);
    expect(mine.querySelector('.row-pills')?.childElementCount).toBe(0);
  });

  it('a list row sits in the board’s list, so a press on it opens its task with that list', async () => {
    serve(() => ({ status: 200, body: {} }));
    seed([task('a1', 7, 'Fix the export', 's1')]);
    show(<TasksPage pipeline="eng" search={{ view: 'list' }} />, '/tasks/eng?view=list');
    const row = await screen.findByTitle('Fix the export');
    expect(row.closest('[data-list]')?.getAttribute('data-list')).toBe('eng');
  });

  it('puts the stage paging buttons outside the scrolling board', async () => {
    const width = vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get').mockReturnValue(220);
    try {
      serve(() => ({ status: 200, body: {} }));
      seed([task('a1', 7, 'Fix the export', 's1'), task('a2', 8, 'Review the export', 's2')]);
      show(<TasksPage pipeline="eng" search={{ view: 'board' }} />, '/tasks/eng?view=board');
      const next = await screen.findByRole('button', { name: 'Later stages' });
      expect(next.closest('.board-wrap')).toBeTruthy();
      expect(next.closest('.board')).toBeNull();
      fireEvent.click(next);
      expect(await screen.findByRole('button', { name: 'Earlier stages' })).toBeTruthy();
    } finally {
      width.mockRestore();
    }
  });

  it('the arrow past the edge counts what waits on you there, again as Needs you changes', async () => {
    const width = vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get').mockReturnValue(220);
    try {
      serve(() => ({ status: 200, body: {} }));
      seed([task('a1', 7, 'Fix the export', 's1'), task('a2', 8, 'Review the export', 's2')]);
      show(<TasksPage pipeline="eng" search={{ view: 'board' }} />, '/tasks/eng?view=board');
      const later = (await screen.findByRole('button', { name: 'Later stages' })).closest('.board-more') as HTMLElement;
      expect(later.querySelector('.col-flow')).toBeNull();
      // Needs you now names the task in Doing, past the edge; the cards and folds are as they were
      act(() => {
        queryClient.setQueryData(['flow'], { count: 1, items: [], task_ids: ['a2'] });
      });
      await waitFor(() => expect(later.querySelector('.col-flow > b')?.textContent).toBe('1'));
      act(() => {
        queryClient.setQueryData(['flow'], { count: 0, items: [], task_ids: [] });
      });
      await waitFor(() => expect(later.querySelector('.col-flow')).toBeNull());
    } finally {
      width.mockRestore();
    }
  });

  it('a Needs you read that names the same tasks keeps the same set, so nothing that reads it draws again', async () => {
    seed([]);
    queryClient.setQueryData(['flow'], { count: 1, items: [{ id: 'a1', title: 'Fix the export' }], task_ids: ['a1'] });
    const { result } = renderHook(() => useNeedsYou(), { wrapper: ({ children }) => <QueryClientProvider client={queryClient}>{children}</QueryClientProvider> });
    const first = result.current;
    expect(first && [...first]).toEqual(['a1']);
    act(() => {
      queryClient.setQueryData(['flow'], { count: 1, items: [{ id: 'a1', title: 'Fix the export, renamed' }], task_ids: ['a1'] });
    });
    // the read's news reaches the hook a moment later
    await act(() => new Promise((r) => setTimeout(r, 20)));
    expect(queryClient.getQueryData<{ items: { title: string }[] }>(['flow'])?.items[0]?.title).toBe('Fix the export, renamed');
    expect(result.current).toBe(first);
    act(() => {
      queryClient.setQueryData(['flow'], { count: 2, items: [], task_ids: ['a1', 'a2'] });
    });
    await waitFor(() => expect(result.current && [...result.current]).toEqual(['a1', 'a2']));
  });

  it('with the whole list unread, the Dot is the count\'s tasks (never a read of the list), and an answer takes its task out at once', async () => {
    seed([]);
    queryClient.removeQueries({ queryKey: ['flow'], exact: true });
    queryClient.setQueryData(['flow', 'count'], { count: 2, wakeAt: null, taskIds: ['a1', 'a2'] });
    const { result } = renderHook(() => useNeedsYou(), { wrapper: ({ children }) => <QueryClientProvider client={queryClient}>{children}</QueryClientProvider> });
    await waitFor(() => expect(result.current && [...result.current]).toEqual(['a1', 'a2']));
    expect(queryClient.getQueryCache().find({ queryKey: ['flow'], exact: true })?.isActive() ?? false).toBe(false);
    act(() => void leaveNeedsYou('a1'));
    await waitFor(() => expect(result.current && [...result.current]).toEqual(['a2']));
    expect(queryClient.getQueryData<{ count: number }>(['flow', 'count'])?.count).toBe(1);
  });

  it('a move shows at once and is taken back with the reason when the server refuses it', async () => {
    let refuse!: () => void;
    const rows = [task('a1', 7, 'Fix the export', 's1'), task('a2', 8, 'Write the notes', 's2')];
    // After a refusal the list is read again; the server still has the task where it was.
    serve((url, method) => {
      if (method === 'POST' && url.endsWith('/move'))
        return new Promise<Reply>((r) => (refuse = () => r({ status: 409, body: { error: { code: 'requirement', detail: 'Needs a review first' } } })));
      if (url.startsWith('/api/v2/tasks?')) return { status: 200, body: { tasks: rows, cursor: 'c2' } };
      return { status: 200, body: {} };
    });
    seed(rows);
    show(<TasksPage pipeline="eng" search={{ view: 'list' }} />, '/tasks/eng?view=list');
    const row = await screen.findByTitle('Fix the export');
    const item = row.closest('.tk-item') as HTMLElement;
    fireEvent.click(within(item).getByRole('button', { name: 'Move to' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Doing' }));

    await waitFor(() => expect(stageOf('a1')).toBe('s2'));
    expect(posts[0]).toEqual({ url: '/api/v2/tasks/a1/move', body: { to: 's2', version: 1 } });
    await waitFor(() => expect(refuse).toBeTypeOf('function'));
    await act(async () => refuse());
    await waitFor(() => expect(stageOf('a1')).toBe('s1'));
    expect(await screen.findByText('Needs a review first')).toBeTruthy();
  });

  it('a card dragged onto another stage moves there and says so; onto another card it only moves', async () => {
    serve((url, method) => {
      if (method === 'POST' && url.endsWith('/move')) return { status: 200, body: { task: task('a1', 7, 'Fix the export', 's2', { version: 2 }) } };
      return { status: 404, body: {} };
    });
    seed([task('a1', 7, 'Fix the export', 's1'), task('a2', 8, 'Write the notes', 's2'), task('a3', 9, 'Plan the week', 's1')]);
    show(<TasksPage pipeline="eng" search={{}} />, '/tasks/eng');
    const card = (title: string) => screen.getByTitle(title).closest('.tk-item') as HTMLElement;
    await screen.findByTitle('Fix the export');
    const column = (name: string) => screen.getByRole('region', { name });

    // its own stage, or let go nowhere: nothing moves
    dragTo(card('Fix the export'), column('Inbox'));
    dragTo(card('Fix the export'), null);
    expect(posts).toEqual([]);

    dragTo(card('Fix the export'), column('Doing').querySelector('.col-head'));
    await waitFor(() => expect(posts).toEqual([{ url: '/api/v2/tasks/a1/move', body: { to: 's2', version: 1 } }]));
    expect(await screen.findByText('Moved #7 to Doing')).toBeTruthy();
    expect(document.querySelector('[data-drop], .is-drag')).toBeNull();

    // over another card it lands in that card's column: a move, never a subtask or a merge
    posts = [];
    dragTo(card('Plan the week'), screen.getByTitle('Write the notes'));
    await waitFor(() => expect(posts).toEqual([{ url: '/api/v2/tasks/a3/move', body: { to: 's2', version: 1 } }]));
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(document.querySelector('[data-drop], .is-drag')).toBeNull();
  });

  it('says so when the pipeline has nothing open, offering New task, and keeps every stage head', async () => {
    serve(() => ({ status: 200, body: {} }));
    seed([]);
    show(<TasksPage pipeline="eng" search={{}} />, '/tasks/eng');
    expect(await screen.findByRole('heading', { name: 'Nothing in Engineering' })).toBeTruthy();
    expect(screen.getAllByRole('button', { name: 'New task' }).length).toBeGreaterThan(0);
    expect(screen.getByRole('region', { name: 'Inbox' })).toBeTruthy();
    expect(screen.getByRole('region', { name: 'Doing' })).toBeTruthy();
  });

  it('the empty list keeps the stages folded on one line under the line and New task', async () => {
    serve(() => ({ status: 200, body: {} }));
    seed([]);
    show(<TasksPage pipeline="eng" search={{ view: 'list' }} />, '/tasks/eng?view=list');
    expect(await screen.findByRole('heading', { name: 'Nothing in Engineering' })).toBeTruthy();
    expect(screen.getByRole('heading', { name: /Inbox/ }).closest('.stage-line')).toBeTruthy();
  });

  it('what waits on you leads its stage past the cap, on the board and in the list; a bulk move keeps the stage order', async () => {
    serve(() => ({ status: 200, body: { batch_id: 'b', moved: [], moved_unseen: 0, skipped: [] } }));
    const turn = (who: string) => ({ state: 'person' as const, who, line: 'Approve it', requirement_id: null, since: null, until: null, ask: false });
    const many = Array.from({ length: 13 }, (_, i) => task(`a${i + 1}`, i + 1, `Task ${i + 1}`, 's1'));
    many[11] = task('a12', 12, 'Ana approves', 's1', { turn: turn('human:ana') });
    many[12] = task('a13', 13, 'You approve', 's1', { turn: turn(ME) });
    const titles = () => screen.getAllByTitle(/^(Task \d+|Ana approves|You approve)$/).map((el) => el.getAttribute('title'));
    for (const view of ['board', 'list'] as const) {
      seed(many);
      // what waits on you is what Needs you names
      queryClient.setQueryData(['flow'], { count: 1, items: [], task_ids: ['a13'] });
      show(<TasksPage pipeline="eng" search={{ view }} />, `/tasks/eng?view=${view}`);
      await screen.findByTitle('You approve');
      // Only yours leads: a turn that is someone else's keeps its place.
      expect(titles().slice(0, 2)).toEqual(['You approve', 'Task 1']);
      expect(titles()).not.toContain('Ana approves'); // still past the cap, behind "more"
      cleanup();
    }
    seed(many);
    show(<TasksPage pipeline="eng" search={{ view: 'list' }} />, '/tasks/eng?view=list');
    fireEvent.click(await screen.findByRole('button', { name: 'More, Inbox' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Close all' }));
    await waitFor(() => expect(posts.length).toBe(1));
    expect(posts[0]!.body).toEqual({ ids: many.map((x) => x.id), to: 'closed' });
  });

  it('a card and a row say which tasks they block', async () => {
    serve(() => ({ status: 200, body: {} }));
    seed([task('a1', 7, 'Fix the export', 's1', { blocks: [{ id: 'b1', number: 613, label: 'E613' }, { id: 'b2', number: 633, label: null }] })]);
    show(<TasksPage pipeline="eng" search={{}} />, '/tasks/eng');
    expect(within(await screen.findByTitle('Fix the export')).getByText('Blocks E613, #633')).toBeTruthy();
  });

  it('a task that holds up many names two in its Blocks pill and the rest as +N, every one in its tooltip', async () => {
    serve(() => ({ status: 200, body: {} }));
    const blocks = Array.from({ length: 12 }, (_, i) => ({ id: `b${i}`, number: 600 + i, label: `E${i + 1}` }));
    seed([task('a1', 7, 'Fix the export', 's1', { blocks })]);
    show(<TasksPage pipeline="eng" search={{ view: 'list' }} />, '/tasks/eng?view=list');
    const pill = within((await screen.findByTitle('Fix the export')).closest('a') as HTMLElement).getByText('Blocks E1, E2 +10');
    expect(pill.getAttribute('title')).toBe(`Blocks ${blocks.map((b) => b.label).join(', ')}`);
  });

  it("a phone's head keeps ＋ and \"⋯\": Search, Filter and the other view are in it", async () => {
    document.documentElement.dataset.layout = 'cards';
    try {
      serve(() => ({ status: 200, body: {} }));
      seed([task('a1', 7, 'Fix the export', 's1')]);
      show(<TasksPage pipeline="eng" search={{}} />, '/tasks/eng');
      await screen.findByTitle('Fix the export');
      expect(screen.queryByRole('link', { name: 'Flow' })).toBeNull();
      expect(screen.queryByRole('textbox', { name: 'Search tasks' })).toBeNull();
      fireEvent.click(document.querySelector('[data-target="tasks:more"]') as HTMLElement);
      expect(screen.getByRole('button', { name: 'New task' }).hasAttribute('data-phone')).toBe(true);
      for (const name of ['Search', 'List', 'Archived', 'Select']) expect(await screen.findByRole('menuitem', { name })).toBeTruthy();
      expect(screen.getByText('Filter')).toBeTruthy();
      fireEvent.click(screen.getByRole('menuitem', { name: 'Search' }));
      expect(await screen.findByRole('textbox', { name: 'Search tasks' })).toBeTruthy();
    } finally {
      delete document.documentElement.dataset.layout;
    }
  });

  it('shows the filters set in the address as chips', async () => {
    serve(() => ({ status: 200, body: {} }));
    queryClient.setQueryData(keys.tasks.list(listParams('eng', { due: 'overdue' })), { tasks: [], cursor: 'c1' });
    seed([]);
    show(<TasksPage pipeline="eng" search={{ due: 'overdue' }} />, '/tasks/eng?due=overdue');
    expect(await screen.findByRole('button', { name: 'Clear Overdue' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Clear' })).toBeTruthy();
  });

  it('Filter › Due puts the filter in the address @s17', async () => {
    serve(() => ({ status: 200, body: { tasks: [], cursor: 'c1' } }));
    seed([]);
    const router = show(<TasksPage pipeline="eng" search={{}} />, '/tasks/eng');
    fireEvent.click(await screen.findByRole('button', { name: 'More' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Filter' }));
    expect(screen.queryByRole('menuitem', { name: 'Late' })).toBeNull();
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Due' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Overdue' }));
    await waitFor(() => expect(router.state.location.search).toMatchObject({ due: 'overdue' }));
  });

  it('reads tags when the filter opens', async () => {
    queryClient.removeQueries({ queryKey: ['tags'] });
    const get = vi.fn((url: string) => ({ status: 200, body: url.includes('/tags?') ? { tags: [{ key: 'review' }] } : {} }));
    serve(get);
    seed([]);
    show(<TasksPage pipeline="eng" search={{}} />, '/tasks/eng');
    fireEvent.click(await screen.findByRole('button', { name: 'More' }));
    const filter = await screen.findByRole('menuitem', { name: 'Filter' });
    expect(get).not.toHaveBeenCalledWith(expect.stringContaining('/api/v2/tags?'), 'GET');
    fireEvent.click(filter);
    expect(await screen.findByRole('menuitem', { name: 'Tag' })).toBeTruthy();
    expect(get.mock.calls.filter(([url]) => url.includes('/api/v2/tags?'))).toHaveLength(1);
  });
});

describe('Tasks: more of the page @s0 @s9 @s10', () => {
  const rows = () => [task('a1', 7, 'Fix the export', 's1'), task('a2', 8, 'Write the notes', 's1')];

  it('Archived shows snoozed, done and closed tasks, each naming its stage @s12 @s13 @s14', async () => {
    const reads: URLSearchParams[] = [];
    serve((url) => {
      if (url.startsWith('/api/v2/tasks?')) reads.push(new URL(url, 'http://localhost').searchParams);
      if (url.includes('snoozed=only')) return { status: 200, body: { tasks: [task('z1', 3, 'Try the new font', 's1', { snoozed: true })], cursor: 'c' } };
      // Done holds more than one page: its count is the server's total
      if (url.includes('status=done'))
        return { status: 200, body: { tasks: [task('d1', 2, 'Ship the price page', 'sd', { status: 'done' })], cursor: 'c', next_after: 'x', counts: { total: 340, stage: {} } } };
      if (url.includes('status=closed')) return { status: 200, body: { tasks: [], cursor: 'c' } };
      return { status: 200, body: {} };
    });
    seed([]);
    show(<TasksPage pipeline="eng" search={{ view: 'archived' }} />, '/tasks/eng?view=archived');
    expect(await screen.findByRole('heading', { level: 1, name: 'Archived' })).toBeTruthy();
    // one crumb line back to the pipeline's open tasks; no search field until "⋯" › Search
    const head = document.querySelector('header.pk-head') as HTMLElement;
    expect(within(within(head).getByRole('navigation', { name: 'Breadcrumb' })).getByRole('link', { name: 'Engineering' }).getAttribute('href')).toBe('/tasks/eng');
    expect(within(head).queryByRole('textbox', { name: 'Search tasks' })).toBeNull();
    const done = await screen.findByRole('region', { name: 'Done' });
    const row = within(done).getByTitle('Ship the price page');
    expect(row.getAttribute('href')).toBe('/tasks/eng/2');
    expect(within(row).getByText('Done')).toBeTruthy();
    expect(within(done).getByText('340')).toBeTruthy();
    expect(within(screen.getByRole('region', { name: 'Snoozed' })).getByText('Inbox')).toBeTruthy();
    expect(screen.queryByRole('region', { name: 'Closed' })).toBeNull();
    expect(reads.map((params) => params.get('brief'))).toEqual(['true', 'true', 'true']);
  });

  it('positions an expanded phone archive using the measured row heights', async () => {
    const viewportHeight = vi.spyOn(Element.prototype, 'clientHeight', 'get').mockImplementation(function (this: Element) {
      return this.classList.contains('tk-long') ? 528 : 0;
    });
    const height = vi.spyOn(HTMLElement.prototype, 'offsetHeight', 'get').mockImplementation(function (this: HTMLElement) {
      if (this.classList.contains('vl-item')) return this.dataset.index === '0' ? 68 : 44;
      return 0;
    });
    document.documentElement.dataset.layout = 'cards';
    try {
      const archived = Array.from({ length: 101 }, (_, i) => task(`d${i}`, i + 1, `Archived task ${i + 1}`, 'sd', { status: 'done' }));
      seed([]);
      queryClient.setQueryData(shelfQuery('eng', 'snoozed', {}).queryKey, { tasks: [], cursor: 'c' });
      queryClient.setQueryData(shelfQuery('eng', 'done', {}).queryKey, { tasks: archived, cursor: 'c' });
      queryClient.setQueryData(shelfQuery('eng', 'closed', {}).queryKey, { tasks: [], cursor: 'c' });
      show(<TasksPage pipeline="eng" search={{ view: 'archived' }} />, '/tasks/eng?view=archived');
      fireEvent.click(await screen.findByRole('button', { name: '91 more' }));
      const [, second] = screen.getAllByRole('listitem');
      expect(second?.style.transform).toContain(', 68px,');
    } finally {
      delete document.documentElement.dataset.layout;
      height.mockRestore();
      viewportHeight.mockRestore();
    }
  });

  it('an archived row with shots to reconcile keeps them on its one line, in a track of their own', async () => {
    const fs = (await import(/* @vite-ignore */ 'node:' + 'fs')) as { readFileSync(file: URL, encoding: 'utf8'): string };
    const style = document.createElement('style');
    const here = import.meta.url; // not inline: Vite would turn `new URL('…', import.meta.url)` into an asset import
    style.textContent = fs.readFileSync(new URL('./tasks.css', here), 'utf8');
    document.head.append(style);
    try {
      const done = [task('d1', 1, 'Paid shots', 'sd', { status: 'done', reconcile: { who: 'human:me', line: 'Reconcile 2 shots' } }), task('d2', 2, 'Plain', 'sd', { status: 'done' })];
      seed([]);
      queryClient.setQueryData(shelfQuery('eng', 'snoozed', {}).queryKey, { tasks: [], cursor: 'c' });
      queryClient.setQueryData(shelfQuery('eng', 'done', {}).queryKey, { tasks: done, cursor: 'c' });
      queryClient.setQueryData(shelfQuery('eng', 'closed', {}).queryKey, { tasks: [], cursor: 'c' });
      show(<TasksPage pipeline="eng" search={{ view: 'archived' }} />, '/tasks/eng?view=archived');
      const paid = (await screen.findByTitle('Paid shots')).closest('.task') as HTMLElement;
      const plain = screen.getByTitle('Plain').closest('.task') as HTMLElement;
      // jsdom computes no grid: the tracks are the last tasks.css rule that sets them and matches the row, one per cell
      const tracks = (row: HTMLElement) => {
        const rule = [...style.sheet!.cssRules].filter((r): r is CSSStyleRule => r instanceof CSSStyleRule && !!r.style.gridTemplateColumns && row.matches(r.selectorText)).at(-1)!;
        const sizes = rule.style.gridTemplateColumns.match(/(?:[^\s(]+|\([^)]*\))+/g)!;
        return new Map([...row.children].map((cell, i) => [cell.className, sizes[i]] as const));
      };
      const cells = tracks(paid);
      expect(cells.size).toBe(paid.children.length);
      // the stage in its fixed column, as on every archived row; the reconcile pill after it, as wide as its words
      expect([cells.get('row-stage'), cells.get('pill')]).toEqual(['104px', 'auto']);
      expect(tracks(plain).get('row-stage')).toBe('104px');
      expect([...tracks(plain).values()].every(Boolean)).toBe(true);
    } finally {
      style.remove();
    }
  });

  it('keeps the Archived filter in the phone header', async () => {
    document.documentElement.dataset.layout = 'cards';
    try {
      serve(() => ({ status: 200, body: { tasks: [], cursor: null } }));
      seed([]);
      const router = show(<TasksPage pipeline="eng" search={{ view: 'archived' }} />, '/tasks/eng?view=archived');
      const filter = await screen.findByRole('button', { name: 'Filter' });
      expect(filter.hasAttribute('data-phone')).toBe(true);
      fireEvent.click(filter);
      fireEvent.click(await screen.findByRole('menuitem', { name: 'Due' }));
      fireEvent.click(await screen.findByRole('menuitem', { name: 'Overdue' }));
      await waitFor(() => expect(router.state.location.search).toMatchObject({ view: 'archived', due: 'overdue' }));
    } finally {
      delete document.documentElement.dataset.layout;
    }
  });

  it('keeps Select controls reachable on the phone list', async () => {
    document.documentElement.dataset.layout = 'cards';
    try {
      serve(() => ({ status: 200, body: {} }));
      seed(rows());
      show(<TasksPage pipeline="eng" search={{ view: 'list' }} />, '/tasks/eng?view=list');
      fireEvent.click(await screen.findByRole('button', { name: 'More' }));
      fireEvent.click(await screen.findByRole('menuitem', { name: 'Select' }));
      const bar = await screen.findByRole('group', { name: 'Selected tasks' });
      expect(bar.hasAttribute('data-phone')).toBe(true);
      fireEvent.click(screen.getByTitle('Fix the export'));
      expect(within(bar).getByRole('button', { name: 'Change' })).toBeTruthy();
      fireEvent.click(within(bar).getByRole('button', { name: 'Cancel' }));
      expect(screen.queryByRole('group', { name: 'Selected tasks' })).toBeNull();
    } finally {
      delete document.documentElement.dataset.layout;
    }
  });

  it('Select picks rows instead of opening them; a bulk move shows at once and comes back when the server skips it', async () => {
    let skip!: () => void;
    serve((url, method) => {
      if (method === 'POST' && url === '/api/v2/tasks/move')
        return new Promise<Reply>(
          (r) =>
            (skip = () => r({ status: 200, body: { batch_id: 'b', moved: [], moved_unseen: 0, skipped: [{ code: 'requirement', id: 'a1', reason: 'Needs a review first' }] } })),
        );
      if (url.startsWith('/api/v2/tasks?')) return { status: 200, body: { tasks: rows(), cursor: 'c2' } };
      return { status: 200, body: {} };
    });
    seed(rows());
    show(<TasksPage pipeline="eng" search={{ view: 'list' }} />, '/tasks/eng?view=list');
    fireEvent.click(await screen.findByRole('button', { name: 'More' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Select' }));
    const bar = await screen.findByRole('group', { name: 'Selected tasks' });
    expect(within(bar).getByText('0 selected')).toBeTruthy();
    const row = screen.getByTitle('Fix the export').closest('a') as HTMLElement;
    fireEvent.click(row);
    expect(within(bar).getByText('1 selected')).toBeTruthy();
    expect(row.getAttribute('aria-pressed')).toBe('true');

    fireEvent.click(within(bar).getByRole('button', { name: 'Change' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Move to' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Doing' }));
    await waitFor(() => expect(stageOf('a1')).toBe('s2'));
    expect(posts[0]).toEqual({ url: '/api/v2/tasks/move', body: { ids: ['a1'], to: 's2' } });
    await waitFor(() => expect(skip).toBeTypeOf('function'));
    await act(async () => skip());
    await waitFor(() => expect(stageOf('a1')).toBe('s1'));
    expect(await screen.findByText('Needs a review first')).toBeTruthy();
  });

  it("a stage's ⋯ closes every task in it, with Undo", async () => {
    serve((url, method) => {
      if (method === 'POST' && url === '/api/v2/tasks/move')
        return { status: 200, body: { batch_id: 'b', moved: ['a1', 'a2'], moved_unseen: 0, skipped: [] } };
      return { status: 200, body: {} };
    });
    seed(rows());
    show(<TasksPage pipeline="eng" search={{ view: 'list' }} />, '/tasks/eng?view=list');
    fireEvent.click(await screen.findByRole('button', { name: 'More, Inbox' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Close all' }));
    await waitFor(() => expect(screen.queryByTitle('Fix the export')).toBeNull());
    expect(posts[0]).toEqual({ url: '/api/v2/tasks/move', body: { ids: ['a1', 'a2'], to: 'closed' } });
    expect(await screen.findByText('Closed 2 tasks')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Undo' })).toBeTruthy();
  });

  it('undoes only the tasks the bulk close actually moved', async () => {
    serve((url, method) => {
      if (method === 'POST' && url === '/api/v2/tasks/move')
        return {
          status: 200,
          body: { batch_id: 'b', moved: ['a1'], moved_unseen: 0, skipped: [{ code: 'task_turn_running', id: 'a2', reason: 'A turn is running' }] },
        };
      if (url.startsWith('/api/v2/tasks?')) return { status: 200, body: { tasks: [rows()[1]], cursor: 'c2' } };
      return { status: 200, body: {} };
    });
    seed(rows());
    show(<TasksPage pipeline="eng" search={{ view: 'list' }} />, '/tasks/eng?view=list');
    fireEvent.click(await screen.findByRole('button', { name: 'More, Inbox' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Close all' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Undo' }));
    await waitFor(() => expect(posts).toHaveLength(2));
    expect(posts[1]?.body).toEqual({ ids: ['a1'], to: 'reopen' });
  });

  it("search's New task lands with the box up; closing it takes new=1 out of the address", async () => {
    serve(() => ({ status: 200, body: {} }));
    seed([task('a1', 7, 'Fix the export', 's2')]);
    const router = show(<TasksPage pipeline="eng" search={{ new: 1 }} />, '/tasks/eng?new=1');
    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByLabelText('Title')).toBeTruthy();
    fireEvent.keyDown(within(dialog).getByLabelText('Title'), { key: 'Escape' });
    await waitFor(() => expect(router.state.location.search).not.toHaveProperty('new'));
  });

  it("search's Add lands with the box up and the words searched for as its title", async () => {
    serve(() => ({ status: 200, body: {} }));
    seed([task('a1', 7, 'Fix the export', 's2')]);
    show(<TasksPage pipeline="eng" search={{ new: 1 }} />, '/tasks/eng?new=1', { [NEW_TITLE]: 'web sentry dsn' });
    const dialog = await screen.findByRole('dialog');
    expect((within(dialog).getByLabelText('Title') as HTMLInputElement).value).toBe('web sentry dsn');
  });

  it("a stage's + files the task, then moves it into that stage @s24", async () => {
    serve((url, method) => {
      if (method === 'POST' && url === '/api/v2/tasks') return { status: 200, body: { task: task('n1', 9, 'Check the copy', 's1') } };
      if (method === 'POST' && url === '/api/v2/tasks/n1/move') return { status: 200, body: { task: task('n1', 9, 'Check the copy', 's2', { version: 2 }) } };
      return { status: 200, body: {} };
    });
    seed([task('a1', 7, 'Fix the export', 's2')]);
    show(<TasksPage pipeline="eng" search={{ view: 'list' }} />, '/tasks/eng?view=list');
    fireEvent.click(await screen.findByRole('button', { name: 'New task in Doing' }));
    const dialog = await screen.findByRole('dialog');
    fireEvent.change(within(dialog).getByLabelText('Title'), { target: { value: 'Check the copy' } });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Add' }));
    await waitFor(() => expect(posts.map((x) => x.url)).toEqual(['/api/v2/tasks', '/api/v2/tasks/n1/move']));
    expect(posts[1]?.body).toEqual({ to: 's2', version: 1 });
    await waitFor(() => expect(stageOf('n1')).toBe('s2'));
    // it lands in sight, at the top of an open stage: no "Added to"
    expect(document.querySelector('.toasts')?.textContent ?? '').not.toContain('Added to');
  });

  it('a stage drawn shut hides the new task: "Added to Engineering ›" says where it went', async () => {
    serve((url, method) => {
      if (method === 'POST' && url === '/api/v2/tasks') return { status: 200, body: { task: task('n1', 9, 'Check the copy', 's1') } };
      if (method === 'POST' && url === '/api/v2/tasks/n1/move') return { status: 200, body: { task: task('n1', 9, 'Check the copy', 's2', { version: 2 }) } };
      return { status: 200, body: {} };
    });
    writePref('tasks.fold.v1:eng', ['s2']);
    seed([task('a1', 7, 'Fix the export', 's2')]);
    show(<TasksPage pipeline="eng" search={{ view: 'list' }} />, '/tasks/eng?view=list');
    fireEvent.click(await screen.findByRole('button', { name: 'New task in Doing' }));
    const dialog = await screen.findByRole('dialog');
    fireEvent.change(within(dialog).getByLabelText('Title'), { target: { value: 'Check the copy' } });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Add' }));
    await waitFor(() => expect(document.querySelector('.toasts')?.textContent).toContain('Added to Engineering'));
  });

  it("the list read asks for stage counts; a column shows the server's count, 0 when its stage is not in it", async () => {
    const reads: string[] = [];
    serve((url) => {
      if (url.startsWith('/api/v2/tasks?')) {
        reads.push(url);
        return { status: 200, body: { tasks: rows(), cursor: 'c1', next_after: 'x', counts: { total: 1200, stage: { s1: 1200 } } } };
      }
      return { status: 200, body: {} };
    });
    queryClient.setQueryData(pipelinesQuery.queryKey, [PIPE]);
    queryClient.setQueryData(['flow'], { count: 0, items: [] });
    show(<TasksPage pipeline="eng" search={{}} />, '/tasks/eng');
    const inbox = await screen.findByRole('region', { name: 'Inbox' });
    await waitFor(() => expect(within(inbox).getByText('1200')).toBeTruthy());
    const params = new URLSearchParams(reads[0]?.split('?')[1]);
    expect(params.get('counts')).toBe('stage');
    expect(params.get('per_stage_limit')).toBe('50');
    expect(params.get('brief')).toBe('true');
    expect(within(screen.getByRole('region', { name: 'Doing' })).getByText('0')).toBeTruthy();
  });

  it('loads remaining rows for a truncated stage without dropping its count', async () => {
    const reads: string[] = [];
    serve((url) => {
      if (url.startsWith('/api/v2/tasks?')) {
        reads.push(url);
        const params = new URLSearchParams(url.split('?')[1]);
        if (params.get('stage') === 's1') {
          return {
            status: 200,
            body: { tasks: [task('a1', 7, 'Fix the export', 's1'), task('a2', 8, 'Verify staging', 's1')], cursor: 'c2' },
          };
        }
        return {
          status: 200,
          body: { tasks: [task('a1', 7, 'Fix the export', 's1')], cursor: 'c1', counts: { total: 2, stage: { s1: 2 } } },
        };
      }
      return { status: 200, body: {} };
    });
    queryClient.setQueryData(pipelinesQuery.queryKey, [PIPE]);
    queryClient.setQueryData(['flow'], { count: 0, items: [] });
    show(<TasksPage pipeline="eng" search={{}} />, '/tasks/eng');
    const inbox = await screen.findByRole('region', { name: 'Inbox' });
    fireEvent.click(await within(inbox).findByRole('button', { name: 'More tasks' }));
    expect(await screen.findByRole('link', { name: /Verify staging/ })).toBeTruthy();
    expect(within(inbox).getByText('2')).toBeTruthy();
    expect(reads.some((u) => u.includes('stage=s1') && u.includes('limit=500'))).toBe(true);
  });

  it('opens the next server page when no stage has enough rows to virtualize', async () => {
    const reads: string[] = [];
    serve((url) => {
      if (!url.includes('after=next')) return { status: 200, body: {} };
      reads.push(url);
      return { status: 200, body: { tasks: [task('a2', 8, 'Review the export', 's2')], cursor: 'c2' } };
    });
    seed([]);
    queryClient.setQueryData(listKey, {
      tasks: [task('a1', 7, 'Fix the export', 's1')],
      cursor: 'c1',
      next_after: 'next',
      counts: { total: 2, stage: { s1: 1, s2: 1 } },
      counted: { s1: 1 },
    });
    show(<TasksPage pipeline="eng" search={{ view: 'list' }} />, '/tasks/eng?view=list');
    const more = await screen.findByRole('button', { name: 'More tasks' });
    expect(within(screen.getByRole('heading', { name: /Doing/ })).getByText('1')).toBeTruthy();
    fireEvent.click(more);
    expect(await screen.findByRole('link', { name: /Review the export/ })).toBeTruthy();
    expect(reads.map((url) => new URL(url, 'http://localhost').searchParams.get('brief'))).toEqual(['true']);
    expect(screen.queryByRole('button', { name: 'More tasks' })).toBeNull();
  });

  it('keeps the loaded tasks and allows another attempt when a page fails', async () => {
    let reads = 0;
    serve((url) => {
      if (!url.includes('after=next')) return { status: 200, body: {} };
      if (++reads === 1) return { status: 500, body: {} };
      return { status: 200, body: { tasks: [task('a2', 8, 'Review the export', 's2')], cursor: 'c2' } };
    });
    seed([]);
    queryClient.setQueryData(listKey, { tasks: [task('a1', 7, 'Fix the export', 's1')], cursor: 'c1', next_after: 'next' });
    show(<TasksPage pipeline="eng" search={{ view: 'list' }} />, '/tasks/eng?view=list');
    const more = await screen.findByRole('button', { name: 'More tasks' });
    fireEvent.click(more);
    expect(await screen.findByText("Couldn't read more")).toBeTruthy();
    expect(screen.getByTitle('Fix the export')).toBeTruthy();
    fireEvent.click(more);
    expect(await screen.findByTitle('Review the export')).toBeTruthy();
  });

  it("a move changes both stages' counts at once, and the next read sets them", async () => {
    let answer!: (r: Reply) => void;
    let counts = { s1: 40, s2: 7 };
    const held = [task('a1', 7, 'Fix the export', 's1'), task('a3', 9, 'Check the copy', 's1'), task('a2', 8, 'Write the notes', 's2')];
    serve((url, method) => {
      if (method === 'POST' && url.endsWith('/move')) return new Promise<Reply>((r) => (answer = r));
      if (url.startsWith('/api/v2/tasks?')) return { status: 200, body: { tasks: held, cursor: 'c1', next_after: 'x', counts: { total: 47, stage: counts } } };
      return { status: 200, body: {} };
    });
    queryClient.setQueryData(pipelinesQuery.queryKey, [PIPE]);
    queryClient.setQueryData(['flow'], { count: 0, items: [] });
    show(<TasksPage pipeline="eng" search={{ view: 'list' }} />, '/tasks/eng?view=list');
    const inbox = await screen.findByRole('region', { name: 'Inbox' });
    await waitFor(() => expect(within(inbox).getByText('40')).toBeTruthy());
    const item = screen.getByTitle('Fix the export').closest('.tk-item') as HTMLElement;
    fireEvent.click(within(item).getByRole('button', { name: 'Move to' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Doing' }));
    await waitFor(() => expect(within(screen.getByRole('region', { name: 'Inbox' })).getByText('39')).toBeTruthy());
    expect(within(screen.getByRole('region', { name: 'Doing' })).getByText('8')).toBeTruthy();
    counts = { s1: 39, s2: 9 };
    await act(async () => answer({ status: 200, body: { task: task('a1', 7, 'Fix the export', 's2', { version: 2 }) } }));
    await act(async () => queryClient.invalidateQueries({ queryKey: listKey }));
    await waitFor(() => expect(within(screen.getByRole('region', { name: 'Doing' })).getByText('9')).toBeTruthy());
  });

  it('shows Waiting on, Asked by and Due as chips', async () => {
    serve(() => ({ status: 200, body: {} }));
    const f = { waiting: 'human:x', due: 'week' as const };
    queryClient.setQueryData(keys.tasks.list(listParams('eng', f)), { tasks: [], cursor: 'c1' });
    seed([]);
    show(<TasksPage pipeline="eng" search={f} />, '/tasks/eng');
    expect(await screen.findByRole('button', { name: 'Clear Waiting on someone' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Clear Due this week' })).toBeTruthy();
  });
});

describe('Needs you @s5 @s112', () => {
  const item = { id: 'a1', number: 7, title: 'Approve the copy', pipeline_id: 'eng', stage_id: 's2', owner_id: null, late: false, stuck: false, since: ago(5) };
  // what waits on you and its Snoozed view (a link in its head on Tasks), side by side
  const MineAndSnoozed = () => (
    <>
      <NeedsYouPage />
      <NeedsYouViews view="snoozed" />
    </>
  );

  it('keeps the top 5 rows on the page live while Tico sorts, applies the order when the push lands below the row you are on', async () => {
    const tasks = [1, 2, 3, 4, 5, 6].map((n) => `t${n}`);
    const order0 = ['r1', 't1', 't2', 't3', 't4', 't5', 't6'];
    const need = (id: string) => id === 'r1'
      ? { kind: 'access', id: 'r1', from_id: 'bot:tools', line: 'Tools asks for the repo', since: ago(70), access: { id: 'x1', subject: 'bot:tools', subject_name: 'Tools', resource_name: 'the repo', level: 'read' } }
      : { kind: 'ask', id: `v:${id}`, task_id: id, requirement_id: `r${id}`, line: '', since: ago(60),
        task: { id, number: tasks.indexOf(id) + 1, title: `Task ${tasks.indexOf(id) + 1}`, pipeline_id: 'eng', stage_id: 's2', owner_id: null, ...(id === 't5' || id === 't1' ? { entity_id: 'organization/acme' } : {}) } };
    let order = order0;
    let sorting = true;
    serve((url) => {
      if (url.endsWith('/entities/names')) return { status: 200, body: { names: { 'organization/acme': 'Acme' } } };
      if (!url.includes('/needs-you?limit=')) return { status: 200, body: { items: [] } };
      return { status: 200, body: { items: order.map(need), next: null, sorting, sorting_until: sorting ? new Date(Date.now() + 60_000).toISOString() : null } };
    });
    show(<NeedsYouPage />, '/needs-you');
    const item = async (n: number) => (await screen.findByTitle(`Task ${n}`)).closest('.flow-item')!;
    const shown = () => [...document.querySelectorAll('.flow-item')].map((r) => r.querySelector('[title^="Task "]')?.getAttribute('title') ?? 'request');
    const dimmed = () => [...document.querySelectorAll('.flow-item')].map((r) => r.classList.contains('flow-wait'));
    const status = await screen.findByText('Tico is sorting…');
    expect(status.closest('.flow-mine')).toBeNull(); // in the page's header line, not above the rows
    await item(6);
    // One list in Tico's order, the request among the rows: the first five on the page are live, whatever their kind.
    expect(shown()).toEqual(['request', 'Task 1', 'Task 2', 'Task 3', 'Task 4', 'Task 5', 'Task 6']);
    expect(dimmed()).toEqual([false, false, false, false, false, true, true]);
    await waitFor(() => expect(within(screen.getByTitle('Task 5')).getByText('Acme')).toBeTruthy());

    fireEvent.pointerDown((await item(2)).querySelector('a')!); // the person is on Task 2
    order = ['t6', 't5', 't4', 't3', 'r1', 't2', 't1'];
    sorting = false;
    act(() => dispatch('needs', [{ seq: 2, count: 7 }]));
    await waitFor(() => expect(screen.queryByText('Tico is sorting…')).toBeNull());
    expect(document.querySelector('.flow-sorting')).toBeTruthy(); // still there, empty: nothing below it moves
    // The rows down to Task 2 stay where they were; only the rows below it take the new order.
    expect(shown()).toEqual(['request', 'Task 1', 'Task 2', 'Task 6', 'Task 5', 'Task 4', 'Task 3']);
    expect(dimmed().some(Boolean)).toBe(false);
  });

  it('only the Needs you page asks Tico to sort: the shared list read and its refresh never do', async () => {
    const urls: string[] = [];
    const need = (n: number) => ({ kind: 'ask', id: `v:t${n}`, task_id: `t${n}`, requirement_id: `r${n}`, line: '', since: ago(60 - n),
      task: { id: `t${n}`, number: n, title: `Task ${n}`, pipeline_id: 'eng', stage_id: 's2', owner_id: null } });
    serve((url) => {
      urls.push(url);
      return { status: 200, body: url.includes('/needs-you?') ? { items: [1, 2].map(need), next: null, sorting: false } : { items: [] } };
    });
    const sorts = () => urls.filter((u) => u.endsWith('/needs-you/sort')).length;
    const stop = new QueryObserver(queryClient, flowQuery).subscribe(() => {}); // Tools, a task's chat, the Tracker
    await waitFor(() => expect(urls.some((u) => u.includes('/needs-you?limit='))).toBe(true));
    await act(() => queryClient.refetchQueries({ queryKey: ['flow'] })); // the five-minute refresh
    expect(urls.filter((u) => u.includes('/needs-you?limit=200')).length).toBe(2);
    expect(sorts()).toBe(0);
    stop();
    show(<NeedsYouPage />, '/needs-you');
    expect(await screen.findByTitle('Task 2')).toBeTruthy();
    await waitFor(() => expect(sorts()).toBe(1));
    const reads = urls.length;
    await act(() => queryClient.refetchQueries({ queryKey: ['flow'] })); // a push or the refresh reads the list again
    expect(urls.length).toBeGreaterThan(reads);
    expect(sorts()).toBe(1); // the same items: no second ask
  });

  it('shows the list live again when a sort’s claim runs out with no push, and reads it again, even if that read fails', async () => {
    vi.useFakeTimers({ toFake: ['Date', 'performance', 'setTimeout', 'clearTimeout'] });
    try {
      let reads = 0;
      const until = new Date(Date.now() + 60_000).toISOString();
      const need = (n: number) => ({ kind: 'ask', id: `v:t${n}`, task_id: `t${n}`, requirement_id: `r${n}`, line: '', since: ago(60 - n),
        task: { id: `t${n}`, number: n, title: `Task ${n}`, pipeline_id: 'eng', stage_id: 's2', owner_id: null } });
      serve((url) => {
        if (!url.includes('/needs-you?limit=')) return { status: 200, body: { items: [] } };
        // The read again fails, and for good: a retryable failure would be read again for a minute (api/client.ts
        // RETRY_FOR_MS), past this test and into the next ones' mocks.
        if (++reads > 1) return { status: 500, body: { error: { code: 'internal', detail: 'The read failed', retryable: false } } };
        return { status: 200, body: { items: [1, 2, 3, 4, 5, 6].map(need), next: null, sorting: true, sorting_until: until } };
      });
      show(<NeedsYouPage />, '/needs-you');
      await vi.waitFor(() => expect(screen.getByText('Tico is sorting…')).toBeTruthy());
      expect(document.querySelector('.flow-wait')).toBeTruthy();
      await act(() => vi.advanceTimersByTimeAsync(60_000)); // the claim runs out, with no push
      await vi.waitFor(() => expect(reads).toBeGreaterThan(1));
      expect(screen.queryByText('Tico is sorting…')).toBeNull();
      expect(document.querySelector('.flow-wait')).toBeNull();
    } finally {
      cleanup();
      vi.useRealTimers();
    }
  });

  it("asks Tico to sort again when a new task joins the list, never for a second thing on a task's row", async () => {
    const urls: string[] = [];
    const ask = (n: number, id = `v:t${n}`) => ({ kind: 'ask', id, task_id: `t${n}`, requirement_id: id, line: '', since: ago(60 - n),
      task: { id: `t${n}`, number: n, title: `Task ${n}`, pipeline_id: 'eng', stage_id: 's2', owner_id: null } });
    let items = [ask(1), ask(2)];
    serve((url) => {
      urls.push(url);
      return { status: 200, body: url.includes('/needs-you?') ? { items, next: null, sorting: false } : { items: [] } };
    });
    const sorts = () => urls.filter((u) => u.endsWith('/needs-you/sort')).length;
    show(<NeedsYouPage />, '/needs-you');
    expect(await screen.findByTitle('Task 2')).toBeTruthy();
    await waitFor(() => expect(sorts()).toBe(1));
    items = [ask(1), ask(1, 'v:t1:second'), ask(2)]; // the same two rows, three things asked: Tico's order is the same
    await act(() => queryClient.refetchQueries({ queryKey: ['flow'] }));
    expect(sorts()).toBe(1);
    items = [...items, ask(3)];
    await act(() => queryClient.refetchQueries({ queryKey: ['flow'] }));
    await waitFor(() => expect(sorts()).toBe(2));
  });

  it('a slow answer to the ask to sort never dims a list whose newer order is already shown', async () => {
    let answer!: (r: Reply) => void;
    const need = (n: number) => ({ kind: 'ask', id: `v:t${n}`, task_id: `t${n}`, requirement_id: `r${n}`, line: '', since: ago(60 - n),
      task: { id: `t${n}`, number: n, title: `Task ${n}`, pipeline_id: 'eng', stage_id: 's2', owner_id: null } });
    serve((url) => {
      if (url.endsWith('/needs-you/sort')) return new Promise<Reply>((r) => (answer = r));
      return { status: 200, body: url.includes('/needs-you?') ? { items: [1, 2, 3, 4, 5, 6].map(need), next: null, sorting: false } : { items: [] } };
    });
    show(<NeedsYouPage />, '/needs-you');
    expect(await screen.findByTitle('Task 6')).toBeTruthy();
    await waitFor(() => expect(answer).toBeTruthy());
    // That sort ran and finished before its answer came: the list read since says it is done.
    await act(async () => answer({ status: 200, body: { sorting: true, sorting_until: new Date(Date.now() + 60_000).toISOString() } }));
    await waitFor(() => expect(queryClient.getQueriesData({ queryKey: ['needs-you-sort'] }).map(([, d]) => d)).toEqual([expect.objectContaining({ sorting: true })]));
    expect(screen.queryByText('Tico is sorting…')).toBeNull();
    expect(document.querySelector('.flow-wait')).toBeNull();
  });

  it('lets go of the row the person was on once they click or focus anything outside the list', async () => {
    const need = (n: number) => ({ kind: 'ask', id: `v:t${n}`, task_id: `t${n}`, requirement_id: `r${n}`, line: '', since: ago(60 - n),
      task: { id: `t${n}`, number: n, title: `Task ${n}`, pipeline_id: 'eng', stage_id: 's2', owner_id: null } });
    let order = [1, 2, 3];
    serve((url) => ({ status: 200, body: url.includes('/needs-you?') ? { items: order.map(need), next: null, sorting: false } : { items: [] } }));
    show(<NeedsYouPage />, '/needs-you');
    const shown = () => [...document.querySelectorAll('.flow-item [title^="Task "]')].map((r) => r.getAttribute('title'));
    fireEvent.pointerDown((await screen.findByTitle('Task 3')).closest('.flow-item')!.querySelector('a')!); // the last row
    order = [3, 2, 1];
    await act(() => queryClient.refetchQueries({ queryKey: ['flow'] }));
    expect(shown()).toEqual(['Task 1', 'Task 2', 'Task 3']); // held: the rows down to it stay
    fireEvent.pointerDown(document.body); // somewhere else on the page lets the completed read's order show
    await waitFor(() => expect(shown()).toEqual(['Task 3', 'Task 2', 'Task 1']));
  });

  it('moving up to another row keeps only the rows down to it; the rest take the latest order', async () => {
    const need = (n: number) => ({ kind: 'ask', id: `v:t${n}`, task_id: `t${n}`, requirement_id: `r${n}`, line: '', since: ago(60 - n),
      task: { id: `t${n}`, number: n, title: `Task ${n}`, pipeline_id: 'eng', stage_id: 's2', owner_id: null } });
    let order = [1, 2, 3, 4, 5, 6];
    serve((url) => ({ status: 200, body: url.includes('/needs-you?') ? { items: order.map(need), next: null, sorting: false } : { items: [] } }));
    show(<NeedsYouPage />, '/needs-you');
    const shown = () => [...document.querySelectorAll('.flow-item [title^="Task "]')].map((r) => r.getAttribute('title'));
    const row = async (n: number) => (await screen.findByTitle(`Task ${n}`)).closest('.flow-item')!.querySelector('a')!;
    fireEvent.pointerDown(await row(3));
    order = [6, 5, 4, 3, 2, 1];
    await act(() => queryClient.refetchQueries({ queryKey: ['flow'] }));
    await waitFor(() => expect(shown()).toEqual(['Task 1', 'Task 2', 'Task 3', 'Task 6', 'Task 5', 'Task 4']));
    fireEvent.pointerDown(await row(1)); // up to the first row
    expect(shown()).toEqual(['Task 1', 'Task 6', 'Task 5', 'Task 4', 'Task 3', 'Task 2']);
  });

  it('keeps the row the person is on drawn when a new item pushes the list past its cap', async () => {
    const need = (n: number) => ({ kind: 'ask', id: `v:t${n}`, task_id: `t${n}`, requirement_id: `r${n}`, line: '', since: ago(60 - n),
      task: { id: `t${n}`, number: n, title: `Task ${n}`, pipeline_id: 'eng', stage_id: 's2', owner_id: null } });
    let order = Array.from({ length: 12 }, (_, i) => i + 1);
    serve((url) => ({ status: 200, body: url.includes('/needs-you?') ? { items: order.map(need), next: null, sorting: false } : { items: [] } }));
    show(<NeedsYouPage />, '/needs-you');
    fireEvent.pointerDown((await screen.findByTitle('Task 12')).closest('.flow-item')!.querySelector('a')!); // the last row
    order = [13, ...order];
    await act(() => queryClient.refetchQueries({ queryKey: ['flow'] }));
    await waitFor(() => expect(queryClient.getQueryData<{ count: number }>(['flow'])?.count).toBe(13));
    expect(screen.getByTitle('Task 12')).toBeTruthy();
  });

  it('lists Mine as one list, each row named by what it asks, with its relationship', async () => {
    serve(() => ({ status: 200, body: { names: { 'organization/acme': 'Acme', 'organization/acme-partners': 'Acme' } } }));
    const entity = { entity_id: 'organization/acme' };
    queryClient.setQueryData(['flow'], { count: 4, items: [
      { ...item, ...entity, reason: 'Needs your approval' },
      { ...item, ...entity, id: 'a2', number: 8, title: 'Check the delivery', pipeline_id: 'support', stage_id: 'inbox' },
      { ...item, ...entity, entity_id: 'organization/acme-partners', id: 'a3', number: 9, title: 'Sign the lease' },
      { ...item, id: 'a4', number: 10, title: 'Review the agenda' },
    ] });
    show(<NeedsYouPage />, '/needs-you');
    const row = await screen.findByTitle('Needs your approval');
    expect(row.closest('a')?.getAttribute('href')).toBe('/task/7');
    await waitFor(() => expect(within(row).getByText('Acme')).toBeTruthy());
    expect(within(screen.getByTitle('Sign the lease')).getByText('Acme')).toBeTruthy();
    expect(within(screen.getByTitle('Review the agenda')).queryByText('Acme')).toBeNull();
    expect(screen.queryByRole('region', { name: 'Acme' })).toBeNull();
    expect(posts).toEqual([{ url: '/api/v2/entities/names', body: { ids: ['organization/acme', 'organization/acme-partners'] } }]);
  });

  it('answers a ❓ in place: its answers and a reply box under the row, a tap sends one and the row leaves Needs you', async () => {
    const question = { kind: 'question', id: 'qmark:q1', task_id: 't1', from_id: 'bot:gm', line: '❓ Switch the HeyGen check to the new address?', detail: '1. Keep the old one as a fallback?', choices: ['Yes', 'Not now'], since: ago(5),
      task: { id: 't1', number: 7, title: 'Fix the HeyGen check', pipeline_id: 'eng', stage_id: 's2', owner_id: 'bot:gm' } };
    let answered = false;
    serve((url, method) => {
      if (method === 'POST' && url === '/api/v2/tasks/t1/comments') {
        answered = true;
        return { status: 200, body: { comment: { id: 'm9' } } };
      }
      // Needs you read again after the answer never comes back: the row leaves without it
      if (url.includes('/needs-you?limit=')) return answered ? new Promise<Reply>(() => {}) : { status: 200, body: { items: [question], next: null } };
      return { status: 200, body: { items: [] } };
    });
    show(<NeedsYouPage />, '/needs-you');
    // the row says what it asks, without its mark; it opens the task
    const row = await screen.findByTitle('Switch the HeyGen check to the new address?');
    expect(row.closest('a')?.getAttribute('href')).toBe('/task/7');
    // the row says the question whole (is-q: its title wraps), and the card under it holds the rest (slim): never its
    // first line again, nor who asks
    expect(row.closest('.flow-row')?.classList.contains('is-q')).toBe(true);
    const card = screen.getByRole('region', { name: 'Question' });
    expect(card.textContent).not.toContain('Switch the HeyGen check to the new address?');
    expect(card.querySelector('.askcard-top')).toBeNull();
    expect(within(card).getByText('1. Keep the old one as a fallback?')).toBeTruthy();
    expect(within(card).getByRole('textbox', { name: 'Reply' })).toBeTruthy();
    fireEvent.click(within(card).getByRole('button', { name: 'Yes' }));
    await waitFor(() => expect(document.querySelector('.flow-item')).toBeNull());
    expect(queryClient.getQueryData<{ count: number }>(flowQuery.queryKey)?.count).toBe(0);
    expect(posts).toContainEqual({ url: '/api/v2/tasks/t1/comments', body: { text: 'Yes', ask: 'qmark:q1' } });
  });

  it('a ❓ answered on a task that waits on another keeps its row, and its card shows the next ❓', () => {
    const one = { id: 'qmark:q1', line: 'Switch it?', choices: ['Yes'], by: 'bot:gm' };
    const two = { id: 'qmark:q2', line: 'Keep the old one?', choices: [], by: 'bot:gm' };
    const row = { ...item, id: 't1', reason: 'Switch it?', questions: [one, two] };
    const read = { count: 1, items: [row], waits: { t1: ['qmark:q1', 'qmark:q2'] }, task_ids: ['t1'], order: ['t1'] };
    const after = needsYouWithout('t1', 'qmark:q1', read)(read) as typeof read;
    expect(after.items.map((w) => [w.id, w.questions, w.reason])).toEqual([['t1', [two], undefined]]);
    expect(after.waits.t1).toEqual(['qmark:q2']);
    expect(after.count).toBe(1);
  });

  it('answering one of two asks on a task takes its own For you row and keeps the other', () => {
    const entry = (id: string, line: string) => ({ id, wait: id, line });
    const row = { ...item, id: 't1', entries: [entry('r-copy', 'Approve the copy'), entry('r-price', 'OK the price')] };
    const read = { count: 1, items: [row], waits: { t1: ['r-copy', 'r-price'] }, task_ids: ['t1'], order: ['t1'] };
    const after = needsYouWithout('t1', 'r-copy', read)(read) as typeof read;
    expect(after.items.map((w) => w.entries)).toEqual([[entry('r-price', 'OK the price')]]);
  });

  it('the menu count takes the list\'s own count when an answer leaves it, so a live count read meanwhile never falls twice', () => {
    const q = (id: string) => ({ ...item, id, number: null, questions: [{ id: `qmark:${id}`, line: 'Ship it?', choices: [], by: 'bot:gm' }] });
    queryClient.setQueryData(flowQuery.queryKey, { count: 2, items: [q('t1'), q('t2')], waits: { t1: ['qmark:t1'], t2: ['qmark:t2'] }, task_ids: ['t1', 't2'], order: ['t1', 't2'] });
    // a live event already read the count without the answered ❓; the list still has its row
    queryClient.setQueryData(flowCountQuery.queryKey, { count: 1, wakeAt: null });
    leaveNeedsYou('t1', 'qmark:t1');
    expect(queryClient.getQueryData<{ count: number }>(flowQuery.queryKey)?.count).toBe(1);
    expect(queryClient.getQueryData<{ count: number }>(flowCountQuery.queryKey)?.count).toBe(1);
  });

  it('a long Needs you, opened past its cap, measures each row it draws, so a ❓ card never overlaps the rows below', async () => {
    virtual.measure.length = 0;
    const rows = Array.from({ length: 120 }, (_, n) => ({ ...item, id: `t${n}`, number: n + 1, title: `Task ${n + 1}` }));
    rows[0] = { ...rows[0]!, questions: [{ id: 'qmark:q1', line: 'Ship it on Friday?', choices: ['Yes'], by: 'bot:gm' }] } as (typeof rows)[number];
    queryClient.setQueryData(flowQuery.queryKey, { count: rows.length, items: rows, order: rows.map((r) => r.id) });
    serve(() => ({ status: 200, body: { items: [] } }));
    show(<NeedsYouPage />, '/needs-you');
    fireEvent.click(await screen.findByRole('button', { name: '110 more' }));
    await waitFor(() => expect(virtual.measure.length).toBeGreaterThan(0));
    expect(virtual.measure.every((m) => m === true)).toBe(true); // a computer as a phone: no fixed 34 px rows
  });

  it("two asks on one task are one card at the first one's place, each its own line, never another ask's about", async () => {
    const dana = { id: 't1', number: 7, title: 'Reply to Dana', pipeline_id: 'eng', stage_id: 's2', owner_id: 'bot:so' };
    const lease = { id: 't2', number: 8, title: 'Renew the lease', pipeline_id: 'eng', stage_id: 's2', owner_id: 'bot:so' };
    // A1, B1, A2: the email OK on Dana's task, an ask on the lease, then a ❓ on Dana's task
    const email = { kind: 'ask', id: 'ask:t1', task_id: 't1', requirement_id: 'r-mail', line: 'Send this email?', about: 'Email to Dana Price', since: ago(9),
      ask: { requirement_id: 'r-mail', kind: 'ok', line: 'Send this email?', met: false, may: ['ok', 'no'], shows: ['email:s1'], asked_by: 'bot:so', answer: null }, task: dana };
    const renew = { kind: 'ask', id: 'ask:t2', task_id: 't2', requirement_id: 'r-lease', line: 'Renew for a year?', since: ago(7), task: lease };
    const question = { kind: 'question', id: 'qmark:q1', task_id: 't1', from_id: 'bot:so', line: '❓ Cc the landlord too?', choices: ['Yes', 'No'], since: ago(5), task: dana };
    serve((url) => (url.includes('/needs-you?limit=') ? { status: 200, body: { items: [email, renew, question], next: null } } : { status: 200, body: { items: [] } }));
    show(<NeedsYouPage />, '/needs-you');
    await screen.findByTitle('Renew for a year?');
    const rows = [...document.querySelectorAll('.flow-item')];
    const said = (r: Element, attr: string) => [...r.querySelectorAll('.task')].map((t) => t.getAttribute(attr));
    expect(rows.map((r) => said(r, 'title'))).toEqual([['Send this email?', 'Cc the landlord too?'], ['Renew for a year?']]);
    expect(rows.map((r) => said(r, 'href'))).toEqual([['/task/7', '/task/7'], ['/task/8']]);
    // the email's about is its own line's; the ❓ on the same task never takes it
    const [mail, cc] = [...rows[0]!.querySelectorAll<HTMLElement>('.flow-wait-line')];
    expect(within(mail!).getByText('Email to Dana Price')).toBeTruthy();
    expect(within(cc!).queryByText('Email to Dana Price')).toBeNull();
    // its card answers it under the line that says it, without saying it again
    const card = within(cc!).getByRole('region', { name: 'Question' });
    expect(within(card).getByRole('button', { name: 'Yes' })).toBeTruthy();
    expect(card.textContent).not.toContain('Cc the landlord too?');
  });

  it('tasks with two asks each past the long-list cap are drawn under keys of their own, one card per task', async () => {
    virtual.keys.length = 0;
    const needs = Array.from({ length: 120 }, (_, n) => {
      const t = { id: `t${n}`, number: n + 1, title: `Task ${n + 1}`, pipeline_id: 'eng', stage_id: 's2', owner_id: null };
      return [
        { kind: 'ask', id: `a:${n}:1`, task_id: t.id, requirement_id: `r${n}a`, line: `First ask ${n + 1}`, since: ago(9), task: t },
        { kind: 'ask', id: `a:${n}:2`, task_id: t.id, requirement_id: `r${n}b`, line: `Second ask ${n + 1}`, since: ago(8), task: t },
      ];
    }).flat();
    serve((url) => (url.includes('/needs-you?limit=') ? { status: 200, body: { items: needs, next: null } } : { status: 200, body: { items: [] } }));
    show(<NeedsYouPage />, '/needs-you');
    fireEvent.click(await screen.findByRole('button', { name: '110 more' }));
    await waitFor(() => expect(virtual.keys.length).toBeGreaterThan(0));
    const keys = virtual.keys.at(-1)!;
    expect(keys).toHaveLength(120);
    expect(new Set(keys).size).toBe(120);
    expect(keys.slice(0, 2)).toEqual(['task:t0', 'task:t1']);
  });

  it('All (its link picks it) lists claimable work and explains a row on demand; no tabs, no archive of its own', async () => {
    const reads: string[] = [];
    const relationship = { entity_id: 'organization/acme' };
    const active = task('a2', 8, 'Help with the order', 's1', { ...relationship });
    serve((url) => {
      reads.push(url);
      if (url.endsWith('/entities/names')) return { status: 200, body: { names: { [relationship.entity_id]: 'Acme' } } };
      if (url.includes('/origins/')) return { status: 200, body: { cause: { type: 'automation', name: 'Support intake' } } };
      if (url.includes('claimable=true')) return { status: 200, body: { tasks: [active] } };
      return { status: 200, body: { items: [] } };
    });
    show(<NeedsYouPage />, '/needs-you?view=all');
    expect((await screen.findByTitle('Help with the order')).getAttribute('href')).toBe('/task/8');
    expect(screen.getByRole('heading', { level: 1, name: 'All' })).toBeTruthy();
    // one list, each row's relationship a chip on it, never a section of its own
    await waitFor(() => expect(within(screen.getByTitle('Help with the order')).getByText('Acme')).toBeTruthy());
    expect(screen.queryByRole('region', { name: 'Acme' })).toBeNull();
    expect(within(screen.getByRole('region', { name: 'Tasks' })).getByTitle('Help with the order')).toBeTruthy();
    // the link in Needs you's head on Tasks picked the view; Snoozed and Done are its other links
    for (const name of ['Mine', 'All']) expect(screen.queryByRole('link', { name })).toBeNull();
    for (const name of ['Snoozed', 'Done', 'Hide archive']) expect(screen.queryByRole('button', { name })).toBeNull();
    expect(reads.some((u) => u.includes('/needs-you/sort'))).toBe(false);

    // Why here is a quiet ⓘ, always there, named for its row
    const why = screen.getByRole('button', { name: 'Why here for Help with the order' });
    expect(why.className).toContain('ib-quiet');
    expect(why.textContent).toBe('');
    fireEvent.click(why);
    expect(await within(await screen.findByRole('dialog', { name: 'Why here' })).findByText('Support intake')).toBeTruthy();
  });

  it('opens All independently of Needs you and keeps later pages when a task is completed live', async () => {
    queryClient.removeQueries({ queryKey: flowCountQuery.queryKey });
    const active = task('a1', 7, 'Approve the copy', 's1');
    let done = false;
    let reads = 0;
    let needsReads = 0;
    serve((url) => {
      const search = new URL(url, 'http://localhost').searchParams;
      if (search.has('count')) return { status: 200, body: { count: 2, flow_count: 2 } };
      if (!search.has('claimable')) {
        needsReads += 1;
        return { status: 503, body: {} };
      }
      reads += 1;
      return {
        status: 200,
        body: search.has('after')
          ? { tasks: [task('a3', 9, 'Review the agenda', 's1')], cursor: done ? '2.read' : '1.read' }
          : { tasks: [...(done ? [] : [active]), task('a2', 8, 'Check the totals', 's1')], next_after: 'page-2', cursor: done ? '2.read' : '1.read' },
      };
    });
    show(<NeedsYouPage />, '/needs-you?view=all');
    expect(await screen.findByTitle('Approve the copy')).toBeTruthy();
    await waitFor(() => expect(queryClient.getQueryData<{ count: number }>(flowCountQuery.queryKey)?.count).toBe(2));
    fireEvent.click(screen.getByRole('button', { name: 'Show more' }));
    expect(await screen.findByTitle('Review the agenda')).toBeTruthy();
    done = true;
    act(() => dispatch('tasks', [{ seq: 2, id: active.id, kind: 'update', task: { ...active, status: 'done', version: 2 } }]));
    await waitFor(() => expect(screen.queryByTitle('Approve the copy')).toBeNull());
    expect(screen.getByTitle('Check the totals')).toBeTruthy();
    expect(screen.getByTitle('Review the agenda')).toBeTruthy();
    expect(reads).toBe(4);
    expect(needsReads).toBe(0);
  });

  it('removes a reassigned task from Snoozed on a live event', async () => {
    const held = task('a3', 9, 'Send the quote', 's1', { owner_id: ME, snoozed: true });
    let reassigned = false;
    serve((url) => {
      if (url.includes('snoozed=only')) return { status: 200, body: { tasks: reassigned ? [] : [held], cursor: '1.read' } };
      return { status: 200, body: { items: [] } };
    });
    show(<NeedsYouViews view="snoozed" />, '/needs-you?view=snoozed');
    expect(await screen.findByTitle('Send the quote')).toBeTruthy();
    reassigned = true;
    act(() => dispatch('tasks', [{ seq: 2, id: held.id, kind: 'update', task: { ...held, owner_id: 'human:teammate', version: 2 } }]));
    await waitFor(() => expect(screen.queryByTitle('Send the quote')).toBeNull());
  });

  it('refreshes All after a task completes during its first read', async () => {
    const active = task('a1', 7, 'Approve the copy', 's1');
    let finishFirst: ((reply: Reply) => void) | undefined;
    let reads = 0;
    serve(() => {
      reads += 1;
      if (reads > 1) return { status: 200, body: { tasks: [], cursor: '2.read' } };
      return new Promise((resolve) => { finishFirst = resolve; });
    });
    show(<NeedsYouPage />, '/needs-you?view=all');
    await waitFor(() => expect(finishFirst).toBeDefined());
    await act(async () => {
      dispatch('tasks', [{ seq: 2, id: active.id, kind: 'update', task: { ...active, status: 'done', version: 2 } }]);
      finishFirst?.({ status: 200, body: { tasks: [active], cursor: '1.read' } });
    });
    expect(await screen.findByText('No work to claim')).toBeTruthy();
    expect(reads).toBe(2);
  });

  it('drops a revoked relationship\'s chip when Contacts is read again', async () => {
    const related = { ...item, entity_id: 'organization/acme-shop' };
    const shelf = task('a3', 9, 'Send the quote', 's1', { owner_id: ME, snoozed: true, entity_id: related.entity_id });
    let visible = true;
    let taskReads = 0;
    serve((url) => {
      if (url.endsWith('/entities/names')) return { status: 200, body: { names: visible ? { [related.entity_id]: 'Acme Shop' } : {} } };
      if (url.includes('/tasks?')) {
        taskReads++;
        return { status: 200, body: { tasks: [shelf] } };
      }
      if (url.includes('/needs-you?limit=')) {
        taskReads++;
        return { status: 200, body: { items: [{ kind: 'task', id: 'n1', task: related }] } };
      }
      return { status: 200, body: { items: [] } };
    });
    show(<MineAndSnoozed />, '/needs-you');
    await waitFor(() => expect(screen.getAllByText('Acme Shop')).toHaveLength(2));
    visible = false;
    await act(() => queryClient.invalidateQueries({ queryKey: ['contacts', 'names'] }));
    await waitFor(() => expect(screen.queryByText('Acme Shop')).toBeNull());
    expect(within(screen.getByRole('region', { name: 'Needs you' })).getByTitle('Approve the copy')).toBeTruthy();
    expect(within(screen.getByRole('region', { name: 'Tasks' })).getByTitle('Send the quote')).toBeTruthy();
    expect(taskReads).toBe(2);
  });

  it('refreshes claimable work when availability changes', async () => {
    const held = task('a1', 7, 'Help with the order', 's1');
    let off = true;
    serve((url) => ({
      status: 200,
      body: url.includes('claimable=true') ? { tasks: off ? [held] : [] } : { items: [] },
    }));
    show(<NeedsYouPage />, '/needs-you?view=all');
    expect(await screen.findByTitle('Help with the order')).toBeTruthy();
    off = false;
    act(() => dispatch('setup', [{ area: 'availability' }]));
    expect(await screen.findByText('No work to claim')).toBeTruthy();
  });

  it('marks cached Needs you pages stale when the all-task subscription ends', async () => {
    vi.useFakeTimers();
    try {
      const queryKey = flowListQuery(flowListParams(undefined, 'open')).queryKey;
      queryClient.setQueryData(queryKey, { pages: [{ tasks: [], cursor: '1.read' }], pageParams: [null] });
      const stop = follow({ allTasks: true });
      stop();
      expect(queryClient.getQueryState(queryKey)?.isInvalidated).toBe(false);
      await vi.advanceTimersByTimeAsync(5_000);
      expect(queryClient.getQueryState(queryKey)?.isInvalidated).toBe(true);
    } finally {
      vi.useRealTimers();
    }
  });

  it('brings back an ask from Snoozed even when someone else owns the task', async () => {
    const ask = {
      id: 'ask:pay',
      kind: 'ask',
      line: 'Approve the transfer',
      since: ago(5),
      snoozed_until: '2099-01-01T00:00:00Z',
      task: { ...item, owner_id: 'human:teammate' },
    };
    let snoozed = true;
    serve((url, method) => {
      if (method === 'POST' && url.endsWith('/needs-you/unsnooze')) {
        snoozed = false;
        return { status: 200, body: {} };
      }
      if (url.endsWith('/needs-you/snoozed')) return { status: 200, body: { items: snoozed ? [ask] : [] } };
      if (url.includes('/needs-you?limit=')) return { status: 200, body: { items: snoozed ? [] : [ask] } };
      return { status: 200, body: url.includes('/tasks?') ? { tasks: [] } : { count: +!snoozed } };
    });
    show(<MineAndSnoozed />, '/needs-you');
    const shelf = await screen.findByRole('region', { name: 'Asks' });
    expect(await within(shelf).findByTitle('Approve the transfer')).toBeTruthy();
    fireEvent.click(within(shelf).getByRole('button', { name: 'Unsnooze' }));
    // back in Mine, named by what it asks
    await waitFor(() => expect(document.querySelector('.flow-item [title="Approve the transfer"]')).toBeTruthy());
    await waitFor(() => expect(screen.queryByRole('region', { name: 'Asks' })).toBeNull());
    expect(posts).toEqual([{ url: '/api/v2/needs-you/unsnooze', body: { id: ask.id } }]);
  });

  it('refreshes Mine and Snoozed at the API’s next expiry', async () => {
    vi.useFakeTimers({ toFake: ['Date', 'performance', 'setTimeout', 'clearTimeout'] });
    try {
      queryClient.removeQueries({ queryKey: flowCountQuery.queryKey });
      const expiry = 65_000;
      const until = new Date(Date.now() - 60_000).toISOString(); // the browser clock is ahead
      const ask = { id: 'ask:pay', kind: 'ask', line: 'Approve the transfer', snoozed_until: until, task: item };
      let countdowns = 0;
      serve((url) => {
        const snoozed = performance.now() < expiry;
        if (url.endsWith('/needs-you/snoozed')) return { status: 200, body: { items: snoozed ? [ask] : [], next: snoozed ? until : null } };
        // the list on screen times the snooze's end itself (no count read beside it), by the server's clock
        if (url.includes('/needs-you?limit=')) {
          countdowns++;
          const left = snoozed ? (countdowns === 1 ? 60_000 : expiry - performance.now()) : null;
          return { status: 200, body: { items: snoozed ? [] : [ask], snoozed_until: snoozed ? until : null, snooze_refresh_in_ms: left } };
        }
        return { status: 200, body: url.includes('/tasks?') ? { tasks: [] } : { count: +!snoozed, flow_count: +!snoozed } };
      });
      show(<MineAndSnoozed />, '/needs-you');
      const mine = () => document.querySelector('.flow-item [title="Approve the transfer"]');
      await vi.waitFor(() => expect(screen.getByTitle('Approve the transfer')).toBeTruthy());
      expect(mine()).toBeNull();
      await act(() => vi.advanceTimersByTimeAsync(60_000));
      expect(countdowns).toBe(2);
      expect(screen.getByTitle('Approve the transfer')).toBeTruthy();
      await act(() => vi.advanceTimersByTimeAsync(5_000));
      await vi.waitFor(() => {
        expect(mine()).toBeTruthy();
        // Snoozed holds no ask now (its Asks go)
        expect(screen.queryByRole('region', { name: 'Asks' })).toBeNull();
      });
      expect(posts).toEqual([]);
    } finally {
      cleanup();
      vi.useRealTimers();
    }
  });

  it('a Needs you change heard while the list is off screen reads it when next shown, its snooze end the new one', async () => {
    let reads = 0;
    serve((url) => {
      if (url.includes('/needs-you?limit=')) {
        reads++;
        return { status: 200, body: { items: [], snoozed_until: null, snooze_refresh_in_ms: reads === 1 ? 600_000 : 5_000 } };
      }
      return { status: 200, body: url.includes('/tasks?') ? { tasks: [] } : { items: [] } };
    });
    show(<NeedsYouPage />, '/needs-you');
    await waitFor(() => expect(queryClient.getQueryData(flowQuery.queryKey)).toBeTruthy());
    cleanup();
    // a snooze ended in another tab: its ask is not in this list's Agent bar, so nothing here is taken out of it
    act(() => dispatch('needs', [{ count: 1, version: 2, base: 1, changed: ['ask:pay'], removed: ['ask:elsewhere'] }]));
    show(<NeedsYouPage />, '/needs-you');
    await waitFor(() => expect(reads).toBe(2));
    await waitFor(() => expect(queryClient.getQueryData<{ nextWake: number }>(flowQuery.queryKey)!.nextWake - performance.now()).toBeLessThanOrEqual(5_000));
  });

  it('refreshes the count on All at expiry and on the five-minute backstop', async () => {
    vi.useFakeTimers({ toFake: ['Date', 'performance', 'setTimeout', 'clearTimeout'] });
    try {
      queryClient.removeQueries({ queryKey: flowCountQuery.queryKey });
      let count = 0;
      serve((url) => url.includes('count=true')
        ? { status: 200, body: { count: ++count, flow_count: 0, snooze_refresh_in_ms: count === 1 ? 60_000 : null } }
        : { status: 200, body: { tasks: [] } });
      show(<NeedsYouPage />, '/needs-you?view=all');
      await vi.waitFor(() => expect(queryClient.getQueryData<{ count: number }>(flowCountQuery.queryKey)?.count).toBe(1));
      await act(() => vi.advanceTimersByTimeAsync(60_000));
      await vi.waitFor(() => expect(queryClient.getQueryData<{ count: number }>(flowCountQuery.queryKey)?.count).toBe(2));
      await act(() => vi.advanceTimersByTimeAsync(STATUS_BACKSTOP_MS));
      await vi.waitFor(() => expect(queryClient.getQueryData<{ count: number }>(flowCountQuery.queryKey)?.count).toBe(3));
    } finally {
      cleanup();
      vi.useRealTimers();
    }
  });

  it('reads every page of what waits on you, starting over when the list moved between pages', async () => {
    const need = (id: string, number: number, title: string) => ({ id: `n-${id}`, kind: 'task', line: title, since: ago(5), task: { ...item, id, number, title } });
    const asked: string[] = [];
    let moved = true;
    serve((url) => {
      asked.push(url);
      if (!url.includes('/needs-you')) return { status: 200, body: {} };
      if (!url.includes('cursor=')) return { status: 200, body: { actor: ME, items: [need('a1', 7, 'Approve the copy')], version: 'v1', next: 'v1.1' } };
      if (moved) {
        moved = false;
        return { status: 200, body: { actor: ME, items: [need('a3', 9, 'Sign the lease')], version: 'v2', next: 'v2.1', restart: true } };
      }
      return { status: 200, body: { actor: ME, items: [need('a2', 8, 'Check the totals')], version: 'v2', next: null } };
    });
    queryClient.setQueryData(pipelinesQuery.queryKey, [PIPE]);
    show(<NeedsYouPage />, '/needs-you');
    expect(await screen.findByTitle('Check the totals')).toBeTruthy();
    expect(screen.getByTitle('Sign the lease')).toBeTruthy();
    expect(screen.queryByTitle('Approve the copy')).toBeNull();
    // the version the rows are from: the page it started over at (a live `needs` event naming it reads nothing)
    expect(queryClient.getQueryData<{ count: number; version: string }>(['flow'])).toMatchObject({ count: 2, version: 'v2' });
    expect(asked.filter((u) => u.includes('/needs-you?')).map((u) => new URL(u, 'http://x').searchParams.get('cursor'))).toEqual([null, 'v1.1', 'v2.1']);
  });

  it("an ask's row says what it is about, on a desktop and a phone, whichever of its task's items comes first", async () => {
    const task = { ...item, id: 'a4', number: 10, title: 'OK a Finance action' };
    const mention = { id: 'n-m4', kind: 'mention', line: 'Can you look?', since: ago(9), task };
    const pay = { id: 'n-a4', kind: 'ask', line: 'OK this in Finance?', about: 'Pay 540.00 USD to Figma by ach', since: ago(5), task };
    serve((url) => (url.includes('/needs-you') ? { status: 200, body: { actor: ME, items: [mention, pay], next: null } } : { status: 200, body: {} }));
    queryClient.setQueryData(pipelinesQuery.queryKey, [PIPE]);
    for (const layout of ['', 'cards']) {
      if (layout) document.documentElement.dataset.layout = layout;
      try {
        queryClient.removeQueries({ queryKey: ['flow'] });
        show(<NeedsYouPage />, '/needs-you');
        expect((await screen.findByTitle('Pay 540.00 USD to Figma by ach')).closest('a')?.getAttribute('href')).toBe('/task/10');
        expect(screen.queryByTitle('OK a Finance action')).toBeNull();
        // One row, named by the ask's `about`, keeping its oldest item's own fields (no ask: a mention's).
        const flow = queryClient.getQueryData<{ count: number; items: { about?: string; ask?: unknown }[] }>(['flow']);
        expect(flow?.count).toBe(1);
        expect(flow?.items[0]?.ask).toBeUndefined();
        cleanup();
      } finally {
        delete document.documentElement.dataset.layout;
      }
    }
  });

  it('says so when nothing waits on you', async () => {
    serve(() => ({ status: 200, body: {} }));
    queryClient.setQueryData(pipelinesQuery.queryKey, [PIPE]);
    queryClient.setQueryData(['flow'], { count: 0, items: [] });
    show(<NeedsYouPage />, '/needs-you');
    expect(await screen.findByRole('heading', { name: 'Nothing waits on you' })).toBeTruthy();
    expect(screen.getByRole('link', { name: 'Open Tasks' }).getAttribute('href')).toBe('/tasks');
    // a plain list under its own name: no Flow to enter or leave
    expect(screen.getByRole('heading', { level: 1, name: 'Needs you' })).toBeTruthy();
    expect(screen.queryByRole('link', { name: 'Flow' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Exit Flow' })).toBeNull();
  });
});

describe('an approved email on its card @s0', () => {
  afterEach(() => vi.useRealTimers());

  it('the card shows its send from its own row: Sending with the time left, then Sent when the stream sends the row again', async () => {
    vi.useFakeTimers({ toFake: ['Date'] });
    vi.setSystemTime(Date.parse('2026-11-19T13:20:00Z'));
    const sending = { id: 's1', state: 'pending' as const, send_after: '2026-11-19T13:21:40Z', finished_at: null, detail: '' };
    // No memory on this device: the row the server sent carries the send, for every device and every person.
    const card = task('a1', 7, 'Acme lease: reply letter', 's1', { email_send: sending });
    let rows: TaskItem[] = [card];
    const reads: string[] = [];
    serve((url) => {
      reads.push(url);
      return { status: 200, body: url.includes('/api/v2/tasks?') ? { tasks: rows, cursor: '9' } : {} };
    });
    seed([card]);
    show(<TasksPage pipeline="eng" search={{ view: 'board' }} />, '/tasks/eng?view=board');
    const el = (await screen.findByTitle('Acme lease: reply letter')).closest('.card') as HTMLElement;
    expect(await within(el).findByText('Sending · 1:40')).toBeTruthy();
    const at = '2026-11-19T13:21:41Z';
    const sent: TaskItem = { ...card, version: 2, email_send: { ...sending, state: 'sent', finished_at: at } };
    // the stream says the row moved; the board's list reads it again, never the send
    rows = [sent];
    act(() => dispatch('tasks', [{ seq: 2, id: 'a1', kind: 'email_send', kinds: ['email_send'], task: sent }]));
    const time = new Intl.DateTimeFormat('en-US', { hour: 'numeric', minute: '2-digit' }).format(new Date(at));
    expect(await within(el).findByText(`Sent ${time}`)).toBeTruthy();
    expect(reads.filter((u) => u.includes('/email/sends/'))).toEqual([]);
  });

  it('a card shows its one status line, and the next one when the stream sends the row again', async () => {
    serve((url) => ({ status: 200, body: url.includes('/api/v2/tasks?') ? { tasks: queryClient.getQueryData<{ tasks: TaskItem[] }>(listKey)?.tasks ?? [], cursor: '1' } : {} }));
    const bot = { state: 'bot' as const, who: 'bot:b1', line: 'Fix the export', requirement_id: null, since: null, until: null, ask: false };
    const card = task('a1', 7, 'Fix the export', 's1', { owner_id: 'bot:b1', turn: bot, status_line: 'up_next' });
    seed([card]);
    show(<TasksPage pipeline="eng" search={{ view: 'board' }} />, '/tasks/eng?view=board');
    const el = (await screen.findByTitle('Fix the export')).closest('.card') as HTMLElement;
    expect(within(el).getByText('Up next')).toBeTruthy();
    const send = (seq: number, more: Partial<TaskItem>) =>
      act(() => dispatch('tasks', [{ seq, id: 'a1', kind: 'run', kinds: ['run'], task: { ...card, version: seq, ...more } }]));
    send(2, { status_line: 'working' });
    expect(await within(el).findByText('Working')).toBeTruthy();
    // Needs you is said only to the person it waits on: no "You" mark for anyone else.
    send(3, { status_line: 'needs_you', turn: { ...bot, state: 'person', who: 'human:ana' } });
    await waitFor(() => expect(within(el).queryByText('Working')).toBeNull());
    expect(el.querySelector('.status-line')).toBeNull();
    // One dot, one meaning: a turn that is yours says Needs you only once Needs you names the task.
    send(4, { status_line: 'needs_you', turn: { ...bot, state: 'person', who: ME } });
    await waitFor(() => expect(queryClient.getQueryData<{ tasks: TaskItem[] }>(listKey)?.tasks[0]?.version).toBe(4));
    expect(el.querySelector('.status-line')).toBeNull();
    act(() => {
      queryClient.setQueryData(['flow'], { count: 1, items: [], task_ids: ['a1'] });
    });
    expect(await within(el).findByText('Needs you')).toBeTruthy();
    act(() => {
      queryClient.setQueryData(['flow'], { count: 0, items: [], task_ids: [] });
    });
    await waitFor(() => expect(el.querySelector('.status-line')).toBeNull());
    send(5, { status_line: 'paused', turn: { ...bot, state: 'paused', line: 'Birch has no computer', href: '#/settings/computers' } });
    const line = await within(el).findByTitle('Birch has no computer');
    expect(line.textContent).toBe('Paused · Fix');
    // Fix is a link of its own beside the card's (a link may not hold a link), so the keyboard reaches it.
    const fix = screen.getByRole('link', { name: 'Fix: Birch has no computer' });
    expect(fix.getAttribute('href')).toBe('/settings/computers');
    expect(fix.closest('a.card, .card')).toBeNull();
    expect(fix.closest('.tk-item')).toBe(el.closest('.tk-item'));
    // Stopped by the ladder with no line: the Stopped mark stays.
    send(6, { status_line: null, stuck: true });
    expect(await within(el).findByTitle('Stopped')).toBeTruthy();
    expect(el.querySelector('.status-line')).toBeNull();
    // Stopped stays beside a line too.
    send(7, { status_line: 'working', stuck: true, turn: bot });
    expect(await within(el).findByText('Working')).toBeTruthy();
    expect(within(el).getByTitle('Stopped')).toBeTruthy();
  });

  it("the backstop reads a list's loaded rows again in place, every page kept", async () => {
    const rows = [task('a1', 7, 'One', 's1', { status_line: 'up_next' }), task('a2', 8, 'Two', 's1'), task('a3', 9, 'Three', 's2')];
    seed(rows);
    const reads: string[] = [];
    serve((url) => {
      reads.push(url);
      return { status: 200, body: { tasks: [{ ...rows[0], status_line: 'paused' }], cursor: '2' } };
    });
    await refreshLoaded(listParams('eng', {}));
    const held = queryClient.getQueryData<{ tasks: TaskItem[] }>(listKey)?.tasks ?? [];
    expect(held.map((t) => t.id)).toEqual(['a1', 'a2', 'a3']);
    expect(held[0]?.status_line).toBe('paused');
    expect(new URLSearchParams(reads[0]?.split('?')[1]).get('ids')).toBe('a1,a2,a3');
  });

  it('the backstop puts back only the status, and leaves a row the stream changed while it read', async () => {
    const rows = [task('a1', 7, 'One', 's1', { status_line: 'up_next' }), task('a2', 8, 'Two', 's1', { status_line: 'up_next' })];
    seed(rows);
    let answer!: (r: Reply) => void;
    serve(() => new Promise<Reply>((done) => (answer = done)));
    const read = refreshLoaded(listParams('eng', {}));
    // The stream changes a2 while the read is out.
    const streamed = { ...rows[1]!, status_line: 'working' as const };
    queryClient.setQueryData<{ tasks: TaskItem[]; cursor: string }>(listKey, (cur) => cur && { ...cur, tasks: [cur.tasks[0]!, streamed] });
    await vi.waitFor(() => expect(answer).toBeTruthy());
    answer({ status: 200, body: { tasks: [{ ...rows[0], title: 'Renamed', status_line: 'paused' }, { ...rows[1], status_line: 'up_next' }], cursor: '2' } });
    await read;
    const held = queryClient.getQueryData<{ tasks: TaskItem[] }>(listKey)?.tasks ?? [];
    expect([held[0]?.title, held[0]?.status_line]).toEqual(['One', 'paused']);
    expect(held[1]?.status_line).toBe('working');
  });

  it('keeps the list fault when an older status backstop finishes after a refused More', async () => {
    const params = listParams('eng', {});
    const row = task('a1', 7, 'One', 's1', { status_line: 'up_next' });
    queryClient.setQueryData(listKey, { tasks: [row], cursor: 'c1', next_after: 'p2' });
    let answer!: (r: Reply) => void;
    serve((url) => url.includes('ids=')
      ? new Promise<Reply>((done) => (answer = done))
      : { status: 403, body: { error: { code: 'forbidden', detail: 'No access' } } });

    const refresh = refreshLoaded(params);
    await loadMoreOf(params);
    expect(queryClient.getQueryState(listKey)?.status).toBe('error');

    answer({ status: 200, body: { tasks: [{ ...row, status_line: 'paused' }] } });
    await refresh;
    expect(queryClient.getQueryState(listKey)?.status).toBe('error');

    dispatch('tasks', [{ seq: 2, id: row.id, kind: 'run', task: { ...row, version: 2, status_line: 'working' } }]);
    expect(queryClient.getQueryState(listKey)?.status).toBe('error');
  });
});

describe('a list in made order (the list beside an open task, Newest)', () => {
  it('starts again from its first page for a live insert while it has more: a More on its way is dropped, so no row goes missing', async () => {
    const filters = { sort: 'newest' as const };
    const key = keys.tasks.list(listParams('eng', filters));
    let page2: (r: Reply) => void = () => {};
    serve((url) => {
      if (url.includes('after=k8')) return new Promise<Reply>((r) => (page2 = r));
      // the first page as it is now: the new task on top moved the page's end up a row
      return { status: 200, body: { tasks: [task('t10', 10, 'Ten', 'todo'), task('t9', 9, 'Nine', 'todo')], cursor: '3', next_after: 'k9' } };
    });
    queryClient.setQueryData(key, { tasks: [task('t9', 9, 'Nine', 'todo'), task('t8', 8, 'Eight', 'todo')], cursor: '1', next_after: 'k8' });
    const watch = new QueryObserver(queryClient, { ...pipelineTasksQuery('eng', filters), staleTime: Infinity });
    const stop = watch.subscribe(() => {});
    try {
      const ids = () => queryClient.getQueryData<{ tasks: TaskItem[] }>(key)?.tasks.map((t) => t.id);
      const more = loadMoreOf(listParams('eng', filters));
      act(() => dispatch('tasks', [{ seq: 2, id: 't10', kind: 'create', kinds: ['create'], task: task('t10', 10, 'Ten', 'todo') }]));
      await waitFor(() => expect(ids()).toEqual(['t10', 't9']));
      // the More read from the old end lands after the list started again: dropped, and 8 is still to read from k9
      page2({ status: 200, body: { tasks: [task('t7', 7, 'Seven', 'todo')], next_after: null } });
      await more;
      expect(ids()).toEqual(['t10', 't9']);
      expect(queryClient.getQueryData<{ next_after: string }>(key)?.next_after).toBe('k9');
    } finally {
      stop();
    }
  });

  it.each(['list', 'board'] as const)('hides refused %s rows even after a cache-only update during More', async (view) => {
    const row = task('a1', 7, 'Cached task', 's1');
    const first = {
      tasks: [row],
      cursor: 'c1',
      ...(view === 'board' ? { stageAfter: { s1: 'p2' } } : { next_after: 'p2' }),
    };
    let refuse: ((r: Reply) => void) | undefined;
    serve((url) => url.includes('after=p2')
      ? new Promise<Reply>((done) => (refuse = done))
      : { status: 200, body: first });
    seed([row]);
    queryClient.setQueryData(listKey, first);
    show(<TasksPage pipeline="eng" search={{ view }} />, `/tasks/eng?view=${view}`);
    expect(await screen.findByTitle('Cached task')).toBeTruthy();

    fireEvent.click(await screen.findByRole('button', { name: 'More tasks' }));
    await waitFor(() => expect(refuse).toBeDefined());
    await act(async () => {
      queryClient.setQueryData(listKey, { ...first, tasks: [{ ...row, title: 'Patched while paging' }] });
      refuse?.({ status: 403, body: { error: { code: 'forbidden', detail: 'No access' } } });
    });

    expect(await screen.findByText("Tasks didn't load · no access")).toBeTruthy();
    expect(screen.queryByTitle('Patched while paging')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    expect(await screen.findByTitle('Cached task')).toBeTruthy();
  });

  it('keeps a refreshed first page when an older More refuses the same cursor', async () => {
    const params = listParams('eng', {});
    const query = pipelineTasksQuery('eng', {});
    const first = { tasks: [task('a1', 7, 'One', 's1')], cursor: 'c1', next_after: 'p2' };
    queryClient.setQueryData(query.queryKey, first);
    let refuse!: (r: Reply) => void;
    serve((url) => url.includes('after=p2')
      ? new Promise<Reply>((done) => (refuse = done))
      : { status: 200, body: first });

    const more = loadMoreOf(params);
    await queryClient.fetchQuery({ ...query, staleTime: 0 });
    refuse({ status: 403, body: { error: { code: 'forbidden', detail: 'No access' } } });
    await more;
    expect(queryClient.getQueryState(query.queryKey)?.status).toBe('success');
  });
});

describe('A board owner on the board (board settings, part 2)', () => {
  const PEOPLE = [
    { id: 'human:dana', kind: 'person', name: 'Dana Ito' },
    { id: 'bot:pm', kind: 'agent', name: 'Product Manager' },
  ];
  const REC = {
    id: 'eng',
    name: 'Engineering',
    goal: '',
    prefix: null,
    manager_id: 'bot:pm',
    owner_id: 'human:dana',
    factory_id: null,
    settings_version: 3,
    done: null,
    closed: null,
    stages: [
      { id: 's1', name: 'Inbox', side: false, purpose: 'New work', owner: null, task_limit: null, requirements: [] },
      { id: 's2', name: 'Doing', side: false, purpose: '', owner: null, task_limit: 5, requirements: [] },
    ],
  };
  const named = () => queryClient.setQueryData(['directory'], { actors: PEOPLE, byId: Object.fromEntries(PEOPLE.map((a) => [a.id, a])) });
  const seedAs = (p: Partial<Pipeline>) => {
    seed([task('a1', 7, 'Fix the export', 's1'), task('a2', 8, 'Write the notes', 's2')]);
    queryClient.setQueryData(pipelinesQuery.queryKey, [{ ...PIPE, manager: 'bot:pm', boardOwner: 'human:dana', ...p }]);
  };

  it('the head names no board owner or manager: one crumb line, names only in details @P14', async () => {
    serve(() => ({ status: 200, body: {} }));
    named();
    seedAs({});
    show(<TasksPage pipeline="eng" search={{}} />, '/tasks/eng');
    await screen.findByTitle('Fix the export');
    expect(screen.queryByText(/Dana Ito/)).toBeNull();
    expect(screen.queryByText(/^Manager:/)).toBeNull();
  });

  it('Rename in a column menu edits the name in its head; Enter saves it and every task keeps its stage', async () => {
    serve((url, method) => {
      if (url === '/api/v2/pipelines/eng' && method === 'GET') return { status: 200, body: { pipeline: REC } };
      if (url === '/api/v2/pipelines/eng') {
        const body = posts.at(-1)!.body as typeof REC;
        return { status: 200, body: { pipeline: { ...REC, stages: body.stages, settings_version: 4 } } };
      }
      return { status: 200, body: {} };
    });
    named();
    seedAs({});
    show(<TasksPage pipeline="eng" search={{}} />, '/tasks/eng');
    fireEvent.click(await screen.findByRole('button', { name: 'More, Inbox' }));
    expect(screen.getByRole('menuitem', { name: 'Edit stage' })).toBeTruthy();
    fireEvent.click(screen.getByRole('menuitem', { name: 'Rename' }));
    const box = await screen.findByRole('textbox', { name: 'Stage name' });
    fireEvent.change(box, { target: { value: 'Bot ideas' } });
    fireEvent.keyDown(box, { key: 'Enter' });
    await waitFor(() => expect(posts).toHaveLength(1));
    // The whole record goes back at the version read, with only the one name changed: nothing else in it is lost.
    expect(posts[0]!.body).toMatchObject({ settings_version: 3, owner_id: 'human:dana', stages: [{ ...REC.stages[0], name: 'Bot ideas' }, REC.stages[1]] });
    expect(await screen.findByRole('region', { name: 'Bot ideas' })).toBeTruthy();
    // The head shows the new name, and every other column keeps its own.
    expect(screen.getByRole('heading', { name: /Bot ideas/ })).toBeTruthy();
    expect(screen.getByRole('heading', { name: /Doing/ })).toBeTruthy();
    expect(within(screen.getByRole('region', { name: 'Bot ideas' })).getByTitle('Fix the export')).toBeTruthy();
    expect(stageOf('a1')).toBe('s1');
  });

  it('Esc leaves the name as it was and saves nothing', async () => {
    serve(() => ({ status: 200, body: {} }));
    seedAs({});
    show(<TasksPage pipeline="eng" search={{}} />, '/tasks/eng');
    fireEvent.click(await screen.findByRole('button', { name: 'More, Inbox' }));
    fireEvent.click(screen.getByRole('menuitem', { name: 'Rename' }));
    const box = await screen.findByRole('textbox', { name: 'Stage name' });
    fireEvent.change(box, { target: { value: 'Bot ideas' } });
    fireEvent.keyDown(box, { key: 'Escape' });
    await waitFor(() => expect(screen.queryByRole('textbox', { name: 'Stage name' })).toBeNull());
    expect(screen.getByRole('heading', { name: /Inbox/ })).toBeTruthy();
    expect(posts).toHaveLength(0);
  });

  it('a list section renames the same way', async () => {
    serve((url, method) => {
      if (url === '/api/v2/pipelines/eng' && method === 'GET') return { status: 200, body: { pipeline: REC } };
      if (url === '/api/v2/pipelines/eng') return { status: 200, body: { pipeline: { ...REC, stages: [{ ...REC.stages[0], name: 'Bot ideas' }, REC.stages[1]], settings_version: 4 } } };
      return { status: 200, body: {} };
    });
    seedAs({});
    show(<TasksPage pipeline="eng" search={{ view: 'list' }} />, '/tasks/eng?view=list');
    fireEvent.click(await screen.findByRole('button', { name: 'More, Inbox' }));
    fireEvent.click(screen.getByRole('menuitem', { name: 'Rename' }));
    const box = await screen.findByRole('textbox', { name: 'Stage name' });
    fireEvent.change(box, { target: { value: 'Bot ideas' } });
    fireEvent.keyDown(box, { key: 'Enter' });
    await waitFor(() => expect(posts).toHaveLength(1));
    expect(posts[0]!.body).toMatchObject({ stages: [{ id: 's1', name: 'Bot ideas' }, { id: 's2', name: 'Doing' }] });
  });

  it('clicking in a list section\'s rename box leaves the section open', async () => {
    serve(() => ({ status: 200, body: {} }));
    seedAs({});
    show(<TasksPage pipeline="eng" search={{ view: 'list' }} />, '/tasks/eng?view=list');
    fireEvent.click(await screen.findByRole('button', { name: 'More, Inbox' }));
    fireEvent.click(screen.getByRole('menuitem', { name: 'Rename' }));
    const box = await screen.findByRole('textbox', { name: 'Stage name' });
    fireEvent.click(box);
    // The box is not inside the fold button: placing the caret folds nothing, and the section's tasks stay on screen.
    expect(box.closest('button')).toBeNull();
    expect(within(screen.getByRole('region', { name: 'Inbox' })).getByText('Fix the export')).toBeTruthy();
    expect(posts).toHaveLength(0);
  });

  it('a rename confirmed inside an input method saves nothing', async () => {
    serve(() => ({ status: 200, body: {} }));
    seedAs({});
    show(<TasksPage pipeline="eng" search={{}} />, '/tasks/eng');
    fireEvent.click(await screen.findByRole('button', { name: 'More, Inbox' }));
    fireEvent.click(screen.getByRole('menuitem', { name: 'Rename' }));
    const box = await screen.findByRole('textbox', { name: 'Stage name' });
    fireEvent.change(box, { target: { value: 'ボット' } });
    fireEvent.keyDown(box, { key: 'Enter', isComposing: true });
    expect(screen.getByRole('textbox', { name: 'Stage name' })).toBeTruthy();
    expect(posts).toHaveLength(0);
  });

  it('a rename after someone else renamed the stage first saves nothing and says who won', async () => {
    const theirs = { ...REC, settings_version: 4, stages: [{ ...REC.stages[0], name: 'Triage' }, REC.stages[1]] };
    serve((url, method) => {
      if (url === '/api/v2/pipelines/eng' && method === 'GET') return { status: 200, body: { pipeline: theirs } };
      if (url === '/api/v2/pipelines' && method === 'GET') return { status: 200, body: { pipelines: [{ ...theirs, may_change: true }] } };
      return { status: 200, body: {} };
    });
    seedAs({});
    show(<TasksPage pipeline="eng" search={{}} />, '/tasks/eng');
    fireEvent.click(await screen.findByRole('button', { name: 'More, Inbox' }));
    fireEvent.click(screen.getByRole('menuitem', { name: 'Rename' }));
    const box = await screen.findByRole('textbox', { name: 'Stage name' });
    fireEvent.change(box, { target: { value: 'Bot ideas' } });
    fireEvent.keyDown(box, { key: 'Enter' });
    expect(await screen.findByText('Someone renamed Inbox to Triage first')).toBeTruthy();
    expect(posts).toHaveLength(0);
    // The board reads its stages again: the column now shows the name that won, not the stale one.
    expect(await screen.findByRole('region', { name: 'Triage' })).toBeTruthy();
  });

  it('a rename of a stage removed meanwhile saves nothing', async () => {
    const theirs = { ...REC, settings_version: 4, stages: [REC.stages[1]] };
    serve((url, method) => (url === '/api/v2/pipelines/eng' && method === 'GET' ? { status: 200, body: { pipeline: theirs } } : { status: 200, body: {} }));
    seedAs({});
    show(<TasksPage pipeline="eng" search={{}} />, '/tasks/eng');
    fireEvent.click(await screen.findByRole('button', { name: 'More, Inbox' }));
    fireEvent.click(screen.getByRole('menuitem', { name: 'Rename' }));
    const box = await screen.findByRole('textbox', { name: 'Stage name' });
    fireEvent.change(box, { target: { value: 'Bot ideas' } });
    fireEvent.keyDown(box, { key: 'Enter' });
    expect(await screen.findByText('Inbox is no longer on this board')).toBeTruthy();
    expect(posts).toHaveLength(0);
  });

  it('an empty board still gives each column Rename and Edit stage, and a rename saves', async () => {
    serve((url, method) => {
      if (url === '/api/v2/pipelines/eng' && method === 'GET') return { status: 200, body: { pipeline: REC } };
      if (url === '/api/v2/pipelines/eng') return { status: 200, body: { pipeline: { ...REC, stages: [{ ...REC.stages[0], name: 'Bot ideas' }, REC.stages[1]], settings_version: 4 } } };
      return { status: 200, body: {} };
    });
    seed([]);
    queryClient.setQueryData(pipelinesQuery.queryKey, [{ ...PIPE, manager: 'bot:pm', boardOwner: 'human:dana' }]);
    show(<TasksPage pipeline="eng" search={{}} />, '/tasks/eng');
    expect(await screen.findByText('Nothing in Engineering')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'More, Doing' }));
    expect(screen.getByRole('menuitem', { name: 'Edit stage' })).toBeTruthy();
    fireEvent.click(screen.getByRole('menuitem', { name: 'Rename' }));
    const box = await screen.findByRole('textbox', { name: 'Stage name' });
    fireEvent.change(box, { target: { value: 'Building' } });
    fireEvent.keyDown(box, { key: 'Enter' });
    await waitFor(() => expect(posts).toHaveLength(1));
    expect(posts[0]!.body).toMatchObject({ stages: [{ id: 's1', name: 'Inbox' }, { id: 's2', name: 'Building' }] });
  });

  it('an empty list and the list\'s empty stages give the same menu; someone who may not change the board gets none', async () => {
    serve(() => ({ status: 200, body: {} }));
    seed([task('a1', 7, 'Fix the export', 's1')]);
    queryClient.setQueryData(pipelinesQuery.queryKey, [{ ...PIPE }]);
    show(<TasksPage pipeline="eng" search={{ view: 'list' }} />, '/tasks/eng?view=list');
    fireEvent.click(await screen.findByRole('button', { name: 'More, Doing' }));
    expect(await screen.findByRole('menuitem', { name: 'Rename' })).toBeTruthy();
    cleanup();
    seed([]);
    queryClient.setQueryData(pipelinesQuery.queryKey, [{ ...PIPE, mayChange: false }]);
    show(<TasksPage pipeline="eng" search={{ view: 'list' }} />, '/tasks/eng?view=list');
    expect(await screen.findByText('Nothing in Engineering')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'More, Inbox' })).toBeNull();
  });

  const LOG = {
    learned: [],
    log: [
      {
        at: '2026-11-26T14:05:00Z',
        text: "Dana Ito changed Doing's limit from 5 to 3 and 2 more changes",
        task_id: null,
        by: 'human:dana',
        why: '',
        version: 21,
        changes: ["Dana Ito changed Doing's limit from 5 to 3", "changed Doing's goal from none to Ship it", 'renamed the stage Inbox to Bot ideas'],
      },
      { at: '2026-11-26T14:02:00Z', text: 'Dana Ito renamed the stage Ideas to Inbox', task_id: null, by: 'human:dana', why: '', version: 20, changes: ['Dana Ito renamed the stage Ideas to Inbox'] },
      { at: '2026-11-26T13:00:00Z', text: 'Builder moved Fix the export past Doing', task_id: 'a1', by: 'bot:b', why: 'stuck', version: null },
    ],
  };

  it("the page's Log lists each change with its version; and N more changes opens the save's full list", async () => {
    serve((url) => (url === '/api/v2/pipelines/eng/log' ? { status: 200, body: LOG } : { status: 200, body: {} }));
    seedAs({ mayChange: false });
    show(<TasksPage pipeline="eng" search={{}} />, '/tasks/eng');
    fireEvent.click(await screen.findByRole('button', { name: 'More' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Log' }));
    const log = await screen.findByRole('dialog', { name: 'Log' });
    expect(await within(log).findByText('Dana Ito renamed the stage Ideas to Inbox')).toBeTruthy();
    expect(within(log).getByText(/version 20/)).toBeTruthy();
    expect(within(log).getByText('Builder moved Fix the export past Doing')).toBeTruthy();
    // The first change reads whole; the rest wait behind "and 2 more changes".
    expect(within(log).getByText("Dana Ito changed Doing's limit from 5 to 3")).toBeTruthy();
    expect(within(log).queryByText('renamed the stage Inbox to Bot ideas')).toBeNull();
    fireEvent.click(within(log).getByRole('button', { name: 'and 2 more changes' }));
    expect(within(log).getByText("changed Doing's goal from none to Ship it")).toBeTruthy();
    expect(within(log).getByText('renamed the stage Inbox to Bot ideas')).toBeTruthy();
  });

  it('a board with nothing in its Log says so', async () => {
    serve((url) => (url === '/api/v2/pipelines/eng/log' ? { status: 200, body: { log: [], learned: [] } } : { status: 200, body: {} }));
    seedAs({});
    show(<TasksPage pipeline="eng" search={{}} />, '/tasks/eng');
    fireEvent.click(await screen.findByRole('button', { name: 'More' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Log' }));
    const log = await screen.findByRole('dialog', { name: 'Log' });
    expect(await within(log).findByText('Nothing has changed on Engineering yet')).toBeTruthy();
  });

  it('someone who may not change the board gets no Rename and no Edit stage in a stage menu', async () => {
    serve(() => ({ status: 200, body: {} }));
    seedAs({ mayChange: false });
    show(<TasksPage pipeline="eng" search={{}} />, '/tasks/eng');
    fireEvent.click(await screen.findByRole('button', { name: 'More, Inbox' }));
    expect(await screen.findByRole('menuitem', { name: 'Close all' })).toBeTruthy();
    expect(screen.queryByRole('menuitem', { name: 'Rename' })).toBeNull();
    expect(screen.queryByRole('menuitem', { name: 'Edit stage' })).toBeNull();
  });
});

describe("a pipeline's pills", () => {
  // what waits on the person: two asks on one Engineering task, one on an Ops task
  const waiting = (id: string, number: number, pipeline: string, entries: { id: string; line: string }[]) => ({
    id, number, title: `Task ${number}`, pipeline_id: pipeline, stage_id: 's1', owner_id: null, stuck: false, since: ago(5),
    entries: entries.map((e) => ({ ...e, wait: e.id })),
  });
  const FLOW = {
    count: 2,
    items: [
      waiting('t1', 1, 'eng', [{ id: 'r-copy', line: 'Approve the release copy' }, { id: 'r-price', line: 'OK the new price' }]),
      waiting('t9', 9, 'ops', [{ id: 'r-ops', line: 'Renew the lease?' }]),
    ],
    order: ['t1', 't9'],
  };
  // each shelf's total, as its one-row read answers it
  let totals: Record<'snoozed' | 'done' | 'closed', number>;
  let asked: string[];
  // the page is titled by its pipeline, so its pill row is named for it
  const pills = () =>
    within(screen.getByRole('navigation', { name: 'Engineering pages' }))
      .getAllByRole('link')
      .map((a) => [a.querySelector('[data-t]')?.textContent, a.querySelector('.count')?.textContent ?? '']);
  const open = (search: Parameters<typeof TasksPage>[0]['search']) => {
    seed([task('t1', 1, 'Task 1', 's1'), task('t2', 2, 'Task 2', 's1')]);
    queryClient.setQueryData(['flow'], FLOW);
    show(<TasksPage pipeline="eng" search={search} />, '/tasks/eng');
  };
  beforeEach(() => {
    totals = { snoozed: 0, done: 3, closed: 0 };
    asked = [];
    serve((url) => {
      asked.push(url);
      const q = new URL(url, 'http://x').searchParams;
      const shelf = q.get('snoozed') === 'only' ? 'snoozed' : q.get('status') === 'done' ? 'done' : q.get('status') === 'closed' ? 'closed' : null;
      // a stage's own read: Doing's three tasks, none of them on the pipeline's first page
      if (!shelf && q.get('stage') === 's2') {
        const doing = [3, 4, 5].map((n) => task(`t${n}`, n, `Task ${n}`, 's2'));
        return { status: 200, body: { tasks: doing, cursor: 'c', next_after: null, counts: { stage: { s2: 3 }, total: 3 } } };
      }
      // the pipeline's own read again (a live change in its queue order reads it again)
      if (!shelf) return { status: 200, body: url.includes('/api/v2/tasks') ? { tasks: [task('t1', 1, 'Task 1', 's1'), task('t2', 2, 'Task 2', 's1')], cursor: 'c2' } : {} };
      const rows = Array.from({ length: q.get('limit') === '1' ? Math.min(1, totals[shelf]) : totals[shelf] }, (_, i) =>
        task(`${shelf}${i}`, 100 + i, `${shelf} ${i}`, 's1', { status: shelf === 'snoozed' ? 'open' : shelf }));
      return { status: 200, body: { tasks: rows, cursor: 'c', next_after: null, counts: { stage: {}, total: totals[shelf] } } };
    });
  });
  afterEach(() => cleanup());

  it('are All · For you · stages with tasks · Done, each counting the rows of its own list; Snoozed and Closed only when they hold one', async () => {
    open({ view: 'list' });
    await waitFor(() => expect(pills()).toEqual([['All', '2'], ['For you', '1'], ['Inbox', '2'], ['Done', '3']]));
    cleanup();
    totals = { snoozed: 1, done: 3, closed: 4 };
    queryClient.removeQueries({ queryKey: ['tasks'] });
    open({ view: 'list' });
    await waitFor(() => expect(pills()).toEqual([['All', '2'], ['For you', '1'], ['Inbox', '2'], ['Snoozed', '1'], ['Done', '3'], ['Closed', '4']]));
    // the pipeline's Snoozed is its snoozed tasks, never the asks the person snoozed
    expect(asked.some((u) => u.includes('/needs-you/snoozed'))).toBe(false);
  });

  it('a task reopened live out of Closed reads the Closed count again: its last one takes the pill away', async () => {
    totals = { snoozed: 0, done: 3, closed: 1 };
    open({ view: 'list' });
    await waitFor(() => expect(pills().find(([name]) => name === 'Closed')).toEqual(['Closed', '1']));
    totals = { snoozed: 0, done: 3, closed: 0 };
    // a status change carries what the task was (`was`), as the server sends it
    act(() => dispatch('tasks', [{ seq: 9, id: 'c1', kind: 'update', task: task('c1', 50, 'Reopened', 's1', { version: 3 }), was: { owner: null, status: 'closed' } }]));
    await waitFor(() => expect(pills().some(([name]) => name === 'Closed')).toBe(false));
  });

  it("For you lists this pipeline's asks, a card per task with a line saying what each asks: as many cards as its pill counts", async () => {
    open({ view: 'board', pill: 'for-you' });
    const rows = () => [...document.querySelectorAll('.ny-list .flow-item .task')].map((r) => r.getAttribute('title'));
    await waitFor(() => expect(rows()).toEqual(['Approve the release copy', 'OK the new price']));
    const cards = document.querySelectorAll('.ny-list .flow-item').length;
    expect(cards).toBe(1);
    expect(pills().find(([name]) => name === 'For you')).toEqual(['For you', String(cards)]);
    // a pill is a list whatever All's view: no board under it
    expect(screen.queryByRole('region', { name: 'Stages' })).toBeNull();
  });

  it("a stage pill reads that stage on its own: its tasks past the pipeline's first page are listed, and counted the same", async () => {
    // the pipeline's first page holds only Inbox's two; the server counts three in Doing past it
    queryClient.setQueryData(pipelinesQuery.queryKey, [PIPE]);
    queryClient.setQueryData(listKey, { tasks: [task('t1', 1, 'Task 1', 's1'), task('t2', 2, 'Task 2', 's1')], cursor: 'c1', next_after: 'p2', counts: { stage: { s1: 2, s2: 3 }, total: 5 }, counted: { s1: 2 } });
    queryClient.setQueryData(['flow'], FLOW);
    show(<TasksPage pipeline="eng" search={{ view: 'list', stage: 's2' }} />, '/tasks/eng');
    expect(await screen.findByTitle('Task 5')).toBeTruthy();
    const rows = [...document.querySelectorAll('.task[title^="Task "]')].map((r) => r.getAttribute('title'));
    expect(rows).toEqual(['Task 3', 'Task 4', 'Task 5']);
    expect(screen.queryByText('Nothing in Doing')).toBeNull();
    expect(screen.queryByRole('region', { name: 'Doing' })).toBeNull(); // no section head
    expect(pills().find(([name]) => name === 'Doing')).toEqual(['Doing', String(rows.length)]);
    expect(asked.some((u) => new URL(u, 'http://x').searchParams.get('stage') === 's2')).toBe(true);
  });

  it("a shelf pill lists its tasks; For you has no search or filter, since it lists what waits on you whatever they are", async () => {
    open({ view: 'list', pill: 'done' });
    expect(await screen.findByTitle('done 2')).toBeTruthy();
    await waitFor(() => expect(pills().find(([name]) => name === 'Done')).toEqual(['Done', '3']));
    // Search and Filter are in "⋯"
    fireEvent.click(screen.getByRole('button', { name: 'More' }));
    expect(await screen.findByRole('menuitem', { name: 'Filter' })).toBeTruthy();
    expect(screen.getByRole('menuitem', { name: 'Search' })).toBeTruthy();
    cleanup();
    queryClient.setQueryData(keys.tasks.list(listParams('eng', { owner: 'bot:qa' })), { tasks: [], cursor: 'c1' });
    open({ view: 'list', pill: 'for-you', owner: 'bot:qa' });
    await waitFor(() => expect(document.querySelectorAll('.ny-list .flow-item .task')).toHaveLength(2));
    fireEvent.click(screen.getByRole('button', { name: 'More' }));
    expect(await screen.findByRole('menuitem', { name: 'Archived' })).toBeTruthy();
    expect(screen.queryByRole('menuitem', { name: 'Filter' })).toBeNull();
    expect(screen.queryByRole('menuitem', { name: 'Search' })).toBeNull();
    expect(screen.queryByRole('searchbox')).toBeNull();
    expect(screen.queryByLabelText('Search tasks')).toBeNull();
  });
});
