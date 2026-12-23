import { QueryClientProvider, QueryObserver } from '@tanstack/react-query';
import { createMemoryHistory, createRootRouteWithContext, createRouter, RouterProvider } from '@tanstack/react-router';
import { act, cleanup, fireEvent, render, renderHook, screen, waitFor, within } from '@testing-library/react';
import { useState, type ReactNode } from 'react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, onTestFinished, vi } from 'vitest';
import { ActionsRoot } from '@/actions';
import { keys, queryClient } from '@/data';
import { Toasts } from '@/kit/Toast';
// eslint-disable-next-line no-restricted-imports -- the test hands the page a stream event, as the shell's startLive does
import { dispatch, installPatchers, resetPatchState } from '@/live/patch';
import { resetFollows } from '@/live/follow';
import { forgetPlaces, hearListClicks, openTasksOver } from '@/lib';
import { writePref } from '@/prefs';
import { dragTo } from '@/test/drag';
import { nearEnd, watchNear } from '@/test/near';
import type * as VirtualListModule from '@/kit/VirtualList';
import { ArchivedSections } from './Archived';
import { leaveNeedsYou, needsYouWithout, useNeedsYou } from './needs';
import { allTasksParams, flowCountQuery, flowQuery, listParams, loadMoreOf, pipelinesQuery, pipelineTasksQuery, refreshLoaded, shelfQuery, type Pipeline, type TaskItem } from './queries';
import { TasksPending } from './Pending';
import { TasksPage } from './TasksPage';
import { AllTasksPage, byPipeline } from './AllTasks';
import { tasksHome } from './home';
import { ALL_TASKS, NEW_TITLE, type TasksSearch } from './search';

vi.mock('@/tico/dot', () => ({ Dot: () => <span className="dot" />, dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null } }));
type VirtualLists = typeof VirtualListModule;
// The real long list, with what each draw was asked to do kept (a long Needs you measures its rows).
const virtual = vi.hoisted(() => ({ measure: [] as (boolean | undefined)[], keys: [] as string[][], scrollParent: [] as (string | undefined)[], className: [] as (string | undefined)[] }));
vi.mock('@/kit/VirtualList', async (orig) => {
  const real = await orig<VirtualLists>();
  return {
    ...real,
    VirtualList: (p: Parameters<typeof real.VirtualList>[0]) => {
      virtual.measure.push(p.measure);
      virtual.keys.push(p.items.map((it) => p.getKey(it)));
      virtual.scrollParent.push(p.scrollParent);
      virtual.className.push(p.className);
      return real.VirtualList(p);
    },
  };
});

type Reply = { status: number; body: unknown };
let posts: { url: string; body: unknown }[] = [];
function serve(reply: (url: string, method: string) => Reply | Promise<Reply>) {
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    const method = init?.method ?? 'GET';
    if (method === 'POST' || method === 'PUT') posts.push({ url: String(url), body: typeof init?.body === 'string' ? JSON.parse(init.body) : init?.body });
    const r = await reply(String(url), method);
    return new Response(JSON.stringify(r.body), { status: r.status, headers: { 'Content-Type': 'application/json' } });
  });
}

function show(node: ReactNode, at: string, state?: Record<string, unknown>) {
  // The shell's ActionsRoot lends the router to the action layer: a view action (Filter, View) runs through it.
  const routeTree = createRootRouteWithContext<{ queryClient: typeof queryClient }>()({
    component: function TestShell() {
      return (
        <>
          <ActionsRoot dot={() => null} fold={() => undefined} />
          {node}
        </>
      );
    },
  });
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

it('draws the head it will have while a board’s tasks are read, so its name does not move or change as they arrive', async () => {
  seed([]);
  show(<TasksPending />, '/tasks/eng');
  expect(await screen.findByRole('heading', { name: 'Engineering' })).toBeTruthy();
});

it('waits with a column for each stage of the pipeline', async () => {
  seed([]);
  show(<TasksPending />, '/tasks/eng');
  await waitFor(() => expect(document.querySelectorAll('.board.is-loading .col')).toHaveLength(PIPE.stages.length));
});

it('waits for All tasks as the list it is, never a board', async () => {
  seed([]);
  show(<TasksPending />, '/tasks/all');
  const page = await screen.findByRole('main', { name: 'Tasks' });
  expect(page.className).toContain('pk-list');
});

it('names the agents with an ask waiting on the person, not those with tasks, pauses or requests @4857-S9', async () => {
  serve(() => ({
    status: 200,
    body: {
      items: [
        { id: 'a1', kind: 'ask', ask: { kind: 'ok', asked_by: 'bot:fin' }, task: { id: 't9', pipeline_id: 'finance' } },
        { id: 'a2', kind: 'ask', ask: { kind: 'ok', asked_by: null }, task: { id: 't8', pipeline_id: 'eng', owner_id: 'human:me', requester_id: 'bot:eng' } },
        { id: 't1', kind: 'task', from_id: 'bot:ops' },
        { id: 'p1', kind: 'paused', bots: ['bot:ops'] },
        { id: 'r1', kind: 'access', from_id: 'bot:tools' },
      ],
    },
  }));
  expect((await queryClient.fetchQuery(flowQuery)).asks).toEqual([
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
  await expect(loaded).resolves.toEqual({ count: 0, items: [], requests: [], task_ids: [], waits: {}, approvals: [], asks: [], order: [], version: null, itemIds: [], itemOrder: [], nextWake: null });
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
    expect(within(other).queryByRole('img', { name: 'Waits on you' })).toBeNull();
    // Blocks as the board's card says them, in the row's pills; a task without any has none
    const pills = other.querySelector('.row-pills') as HTMLElement;
    expect([...pills.children].map((c) => c.textContent)).toEqual(['Blocks E613']);
    expect(mine.querySelector('.row-pills')?.childElementCount).toBe(0);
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

  it('a live update plans nothing again: the arrows count, the columns keep their width and the board its place', async () => {
    const width = vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get').mockReturnValue(220);
    const written = vi.spyOn(CSSStyleDeclaration.prototype, 'setProperty');
    try {
      serve(() => ({ status: 200, body: {} }));
      seed([task('a1', 7, 'Fix the export', 's1'), task('a2', 8, 'Review the export', 's2')]);
      show(<TasksPage pipeline="eng" search={{ view: 'board' }} />, '/tasks/eng?view=board');
      const later = (await screen.findByRole('button', { name: 'Later stages' })).closest('.board-more') as HTMLElement;
      const board = document.querySelector('.board') as HTMLElement;
      const plans = () => written.mock.calls.filter(([name]) => name === '--col-w').length;
      const before = plans();
      expect(before).toBeGreaterThan(0);
      const place = vi.spyOn(board, 'scrollLeft', 'set');
      // a scroll in flight, then Needs you changes under it: the same columns and folds, so only the count is new
      fireEvent.scroll(board);
      act(() => {
        queryClient.setQueryData(['flow'], { count: 1, items: [], task_ids: ['a2'] });
      });
      await waitFor(() => expect(later.querySelector('.col-flow > b')?.textContent).toBe('1'));
      expect(plans()).toBe(before);
      expect(place).not.toHaveBeenCalled();
    } finally {
      written.mockRestore();
      width.mockRestore();
    }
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

  it('what waits on you leads its stage, on the board and in the list; a bulk move keeps the stage order', async () => {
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
      expect(titles().at(-1)).toBe('Ana approves'); // every row shows; someone else's turn keeps its place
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

  it('shows the filters set in the address as chips', async () => {
    serve(() => ({ status: 200, body: {} }));
    queryClient.setQueryData(keys.tasks.list(listParams('eng', { due: 'overdue' })), { tasks: [], cursor: 'c1' });
    seed([]);
    show(<TasksPage pipeline="eng" search={{ due: 'overdue' }} />, '/tasks/eng?due=overdue');
    expect(await screen.findByRole('button', { name: 'Clear Overdue' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Clear' })).toBeTruthy();
  });

  it('offers one search field for owners and none for the filter categories', async () => {
    serve(() => ({ status: 200, body: { tasks: [], cursor: 'c1' } }));
    seed([]);
    show(<TasksPage pipeline="eng" search={{}} />, '/tasks/eng');
    fireEvent.click(await screen.findByRole('button', { name: 'Filter' }));
    const owner = await screen.findByRole('menuitem', { name: 'Owner' });
    expect(screen.queryByLabelText('Search menu')).toBeNull();
    fireEvent.click(owner);
    expect(await screen.findByLabelText('Search Owner')).toBeTruthy();
    expect(document.querySelectorAll('.menu-search input')).toHaveLength(1);
  });

  it('Filter › Due puts the filter in the address @s17', async () => {
    serve(() => ({ status: 200, body: { tasks: [], cursor: 'c1' } }));
    seed([]);
    const router = show(<TasksPage pipeline="eng" search={{}} />, '/tasks/eng');
    fireEvent.click(await screen.findByRole('button', { name: 'Filter' }));
    expect(screen.queryByRole('menuitem', { name: 'Late' })).toBeNull();
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Due' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Overdue' }));
    await waitFor(() => expect(router.state.location.search).toMatchObject({ due: 'overdue' }));
  });

  it('Filter › For you shows what waits on you', async () => {
    serve(() => ({ status: 200, body: { tasks: [], cursor: 'c1' } }));
    seed([]);
    const router = show(<TasksPage pipeline="eng" search={{}} />, '/tasks/eng');
    fireEvent.click(await screen.findByRole('button', { name: 'Filter' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'For you' }));
    await waitFor(() => expect(router.state.location.search).toMatchObject({ waiting: ME }));
  });

  it('reads tags when the filter opens', async () => {
    queryClient.removeQueries({ queryKey: ['tags'] });
    const get = vi.fn((url: string) => ({ status: 200, body: url.includes('/tags?') ? { tags: [{ key: 'review' }] } : {} }));
    serve(get);
    seed([]);
    show(<TasksPage pipeline="eng" search={{}} />, '/tasks/eng');
    const filter = await screen.findByRole('button', { name: 'Filter' });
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

  it('positions a long phone archive using the measured row heights', async () => {
    const viewportHeight = vi.spyOn(Element.prototype, 'clientHeight', 'get').mockImplementation(function (this: Element) {
      return this.hasAttribute('data-scroll') ? 528 : 0;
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
      // no "N more": the 101 run on in the page's own scroller
      await waitFor(() => expect(screen.getAllByRole('listitem').length).toBeGreaterThan(1));
      const [, second] = screen.getAllByRole('listitem');
      expect(second?.style.transform).toContain(', 68px,');
    } finally {
      delete document.documentElement.dataset.layout;
      height.mockRestore();
      viewportHeight.mockRestore();
    }
  });

  it('keeps the Archived filter in the phone header', async () => {
    document.documentElement.dataset.layout = 'cards';
    try {
      serve(() => ({ status: 200, body: { tasks: [], cursor: null } }));
      seed([]);
      // the shelves, read before the page draws: it waits on them, and React holds back what shows once a wait ends
      // for 300ms after its fallback
      await Promise.all((['snoozed', 'done', 'closed'] as const).map((shelf) => queryClient.prefetchQuery(shelfQuery('eng', shelf, {}))));
      const router = show(<TasksPage pipeline="eng" search={{ view: 'archived' }} />, '/tasks/eng?view=archived');
      fireEvent.click(await screen.findByRole('button', { name: 'Filter' }));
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
      fireEvent.click(screen.getByTitle('Fix the export'));
      expect(within(bar).getByRole('button', { name: 'Change' })).toBeTruthy();
      fireEvent.click(within(bar).getByRole('button', { name: 'Cancel' }));
      expect(screen.queryByRole('group', { name: 'Selected tasks' })).toBeNull();
    } finally {
      delete document.documentElement.dataset.layout;
    }
  });

  it('keeps only the new pick when a bulk change finishes after another click', async () => {
    let finish!: (reply: Reply) => void;
    serve((url, method) => {
      if (method === 'POST' && url === '/api/v2/tasks/move') return new Promise<Reply>((resolve) => (finish = resolve));
      return { status: 200, body: { tasks: rows(), cursor: 'c2' } };
    });
    seed(rows());
    show(<TasksPage pipeline="eng" search={{ view: 'list' }} />, '/tasks/eng?view=list');
    fireEvent.click(await screen.findByRole('button', { name: 'More' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Select' }));
    fireEvent.click(screen.getByTitle('Fix the export'));
    fireEvent.click(screen.getByRole('button', { name: 'Change' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Close' }));
    await waitFor(() => expect(posts).toHaveLength(1));
    fireEvent.click(screen.getByTitle('Write the notes'));
    expect(screen.getByText('2 selected')).toBeTruthy();
    await act(async () => finish({ status: 200, body: { moved: ['a1'], moved_unseen: 0, skipped: [] } }));
    expect(await screen.findByText('1 selected')).toBeTruthy();
    expect(screen.getByTitle('Write the notes').closest('a')?.getAttribute('aria-pressed')).toBe('true');
  });

  it('keeps both picks on refusal and only the skipped task after a partial move', async () => {
    serve((url, method) => {
      if (method === 'POST' && url === '/api/v2/tasks/move') {
        if (posts.length === 1) return { status: 403, body: { error: { code: 'forbidden', detail: 'No move' } } };
        return { status: 200, body: { moved: ['a1'], moved_unseen: 0, skipped: [{ code: 'requirement', id: 'a2', reason: 'Not ready' }] } };
      }
      return { status: 200, body: { tasks: rows(), cursor: 'c2' } };
    });
    seed(rows());
    show(<TasksPage pipeline="eng" search={{ view: 'list' }} />, '/tasks/eng?view=list');
    fireEvent.click(await screen.findByRole('button', { name: 'More' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Select' }));
    for (const name of ['Fix the export', 'Write the notes']) fireEvent.click(screen.getByTitle(name));
    const move = async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Change' }));
      fireEvent.click(await screen.findByRole('menuitem', { name: 'Move to' }));
      fireEvent.click(await screen.findByRole('menuitem', { name: 'Doing' }));
    };
    await move();
    await waitFor(() => expect(posts).toHaveLength(1));
    await waitFor(() => expect(stageOf('a1')).toBe('s1'));
    expect(screen.getByText('2 selected')).toBeTruthy();
    await move();
    expect(await screen.findByText('1 selected')).toBeTruthy();
    expect(screen.getByTitle('Write the notes').closest('a')?.getAttribute('aria-pressed')).toBe('true');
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
    expect(screen.queryByRole('button', { name: 'Move to' })).toBeNull();
    fireEvent.contextMenu(row);
    expect(screen.queryByRole('menu')).toBeNull();

    fireEvent.click(within(bar).getByRole('button', { name: 'Change' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Move to' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Doing' }));
    await waitFor(() => expect(stageOf('a1')).toBe('s2'));
    expect(posts[0]).toEqual({ url: '/api/v2/tasks/move', body: { ids: ['a1'], to: 's2' } });
    await waitFor(() => expect(skip).toBeTypeOf('function'));
    await act(async () => skip());
    await waitFor(() => expect(stageOf('a1')).toBe('s1'));
    expect(await screen.findByText('Needs a review first')).toBeTruthy();
    expect(screen.getByText('1 selected')).toBeTruthy();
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

  it('a bulk close a company rule holds says why, and the tasks come back', async () => {
    serve((url, method) => {
      if (method === 'POST' && url === '/api/v2/tasks/move')
        return { status: 200, body: { batch_id: 'b', moved: [], moved_unseen: 0, skipped: [], held: { text: 'Ask Legal first' } } };
      if (url.startsWith('/api/v2/tasks?')) return { status: 200, body: { tasks: rows(), cursor: 'c2' } };
      return { status: 200, body: {} };
    });
    seed(rows());
    show(<TasksPage pipeline="eng" search={{ view: 'list' }} />, '/tasks/eng?view=list');
    fireEvent.click(await screen.findByRole('button', { name: 'More, Inbox' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Close all' }));
    expect(await screen.findByText('Ask Legal first')).toBeTruthy();
    expect(screen.getByTitle('Fix the export')).toBeTruthy();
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
    expect(posts[1]?.body).toEqual({ ids: ['a1'], to: 'reopen', why: 'Undid the close', undo: true });
  });

  it('says why a bulk close could not be undone', async () => {
    serve((url, method) => {
      if (method !== 'POST' || url !== '/api/v2/tasks/move') return { status: 200, body: {} };
      const undo = posts.length > 1;
      const skipped = [{ code: 'not_found', id: 'a1', reason: 'Its stage is gone' }];
      return { status: 200, body: { batch_id: 'b', moved: undo ? [] : ['a1'], moved_unseen: 0, skipped: undo ? skipped : [] } };
    });
    seed([task('a1', 7, 'Fix the export', 's1')]);
    show(<TasksPage pipeline="eng" search={{ view: 'list' }} />, '/tasks/eng?view=list');
    fireEvent.click(await screen.findByRole('button', { name: 'More, Inbox' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Close all' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Undo' }));
    expect(await screen.findByText('Its stage is gone')).toBeTruthy();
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
        if (params.get('snoozed') === 'only') {
          return { status: 200, body: { tasks: [], cursor: 'c1', counts: { total: 0, stage: {} } } };
        }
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
    // the list, read before the page draws: it waits on it, and React holds back what shows once a wait ends for 300ms
    // after its fallback
    await queryClient.prefetchQuery(pipelineTasksQuery('eng', {}));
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

describe('Task lists run on, with no "more" @3535', () => {
  const many = (n: number, stage = 's1', from = 0) => Array.from({ length: n }, (_, i) => task(`a${from + i}`, from + i + 1, `Task ${from + i + 1}`, stage));
  const titles = () => screen.queryAllByTitle(/^Task \d+$/);
  // "21 more", "21+ more", "More tasks", "Show more": not the stage's or a row's own "More" menu
  const noMore = () => expect(screen.queryByRole('button', { name: /^\d+\+? more$|^More tasks$|^Show more$/ })).toBeNull();

  it('a List-view stage of 30 tasks shows all 30 rows, with no "more" under it', async () => {
    serve(() => ({ status: 200, body: {} }));
    seed(many(30));
    show(<TasksPage pipeline="eng" search={{ view: 'list' }} />, '/tasks/eng?view=list');
    await screen.findByTitle('Task 30');
    expect(titles()).toHaveLength(30);
    noMore();
  });

  it('a Board column of 20 cards shows all 20, with no "more" under it', async () => {
    serve(() => ({ status: 200, body: {} }));
    seed(many(20));
    show(<TasksPage pipeline="eng" search={{}} />, '/tasks/eng');
    const inbox = await screen.findByRole('region', { name: 'Inbox' });
    await within(inbox).findByTitle('Task 20');
    expect(within(inbox).getAllByTitle(/^Task \d+$/)).toHaveLength(20);
    noMore();
  });

  it('a stage of 300 runs on in the page’s own scroll (the board’s on a board), drawing only the rows near the screen', async () => {
    serve(() => ({ status: 200, body: {} }));
    // the page's scroller has a height, so the long list draws what fits in it
    const tall = vi.spyOn(Element.prototype, 'clientHeight', 'get').mockImplementation(function (this: Element) {
      return this.hasAttribute('data-scroll') ? 600 : 0;
    });
    onTestFinished(() => tall.mockRestore());
    for (const view of ['list', 'board'] as const) {
      virtual.scrollParent.length = 0;
      virtual.className.length = 0;
      seed(many(300));
      show(<TasksPage pipeline="eng" search={{ view }} />, `/tasks/eng?view=${view}`);
      await waitFor(() => expect(titles().length).toBeGreaterThan(0));
      expect(titles().length).toBeLessThan(300);
      noMore();
      // no box of its own: the list scrolls with what holds the page (List's body, the board), which is marked data-scroll
      expect(virtual.scrollParent.at(-1)).toBe('[data-scroll]');
      expect(virtual.className.at(-1)).toBeUndefined();
      const list = screen.getByRole('list');
      expect(list.closest('[data-scroll]')).toBe(document.querySelector(view === 'board' ? '.board' : '.pk-body'));
      cleanup();
    }
  });

  it('reads the next page by itself as the end nears, adding below with the stage counts kept', async () => {
    const near = watchNear();
    const reads: string[] = [];
    serve((url) => {
      if (!url.includes('after=next')) return { status: 200, body: {} };
      reads.push(url);
      return { status: 200, body: { tasks: [task('b1', 90, 'Review the export', 's2')], cursor: 'c2' } };
    });
    seed([]);
    queryClient.setQueryData(listKey, { tasks: many(20), cursor: 'c1', next_after: 'next', counts: { total: 21, stage: { s1: 20, s2: 1 } }, counted: { s1: 20 } });
    show(<TasksPage pipeline="eng" search={{ view: 'list' }} />, '/tasks/eng?view=list');
    await screen.findByTitle('Task 20');
    noMore();
    expect(reads).toEqual([]); // nothing read until the end comes near
    // watched against the page's own scroller, a little before the end shows
    expect(near.watched()).toHaveLength(1);
    expect(near.inits()[0]?.root).toBe(document.querySelector('.pk-body'));
    await nearEnd();
    expect(await screen.findByTitle('Review the export')).toBeTruthy();
    expect(reads).toHaveLength(1);
    expect(within(screen.getByRole('heading', { name: /Inbox/ })).getByText('20')).toBeTruthy();
    expect(within(screen.getByRole('heading', { name: /Doing/ })).getByText('1')).toBeTruthy();
    // the server has no more: nothing left to watch
    await waitFor(() => expect(near.watched()).toHaveLength(0));
  });

  it('a stage the board read cut short reads its own next rows as its end nears, in List view and on the board', async () => {
    for (const view of ['list', 'board'] as const) {
      const near = watchNear();
      const reads: string[] = [];
      serve((url) => {
        if (!url.includes('stage=s1')) return { status: 200, body: {} };
        reads.push(url);
        return { status: 200, body: { tasks: many(10, 's1', 20), cursor: 'c2', next_after: null } };
      });
      seed([]);
      // twenty a stage on the first read; the server counts thirty in Inbox
      queryClient.setQueryData(listKey, { tasks: [...many(20), task('d1', 200, 'Write the notes', 's2')], cursor: 'c1', counts: { total: 31, stage: { s1: 30, s2: 1 } }, counted: { s1: 20, s2: 1 } });
      show(<TasksPage pipeline="eng" search={{ view }} />, `/tasks/eng?view=${view}`);
      await screen.findByTitle('Task 20');
      noMore();
      expect(reads).toEqual([]);
      // only the stage that holds more is watched
      expect(near.watched()).toHaveLength(1);
      await nearEnd();
      expect(await screen.findByTitle('Task 30')).toBeTruthy();
      expect(reads).toHaveLength(1);
      expect(new URL(reads[0]!, 'http://localhost').searchParams.get('stage')).toBe('s1');
      await waitFor(() => expect(near.watched()).toHaveLength(0));
      cleanup();
      vi.unstubAllGlobals();
    }
  });

  it('on a board, a column’s end reads the next page', async () => {
    watchNear();
    serve((url) => (url.includes('after=next') ? { status: 200, body: { tasks: [task('b1', 90, 'Review the export', 's2')], cursor: 'c2' } } : { status: 200, body: {} }));
    seed([]);
    queryClient.setQueryData(listKey, { tasks: many(20), cursor: 'c1', next_after: 'next' });
    show(<TasksPage pipeline="eng" search={{}} />, '/tasks/eng');
    await screen.findByTitle('Task 20');
    noMore();
    await nearEnd();
    expect(await within(screen.getByRole('region', { name: 'Doing' })).findByTitle('Review the export')).toBeTruthy();
  });

  it('a page that fails to read leaves a "Try again" row that reads it again', async () => {
    watchNear();
    let reads = 0;
    serve((url) => {
      if (!url.includes('after=next')) return { status: 200, body: {} };
      if (++reads === 1) return { status: 500, body: {} };
      return { status: 200, body: { tasks: [task('b1', 90, 'Review the export', 's1')], cursor: 'c2' } };
    });
    seed([]);
    queryClient.setQueryData(listKey, { tasks: [task('a1', 7, 'Fix the export', 's1')], cursor: 'c1', next_after: 'next' });
    show(<TasksPage pipeline="eng" search={{ view: 'list' }} />, '/tasks/eng?view=list');
    await screen.findByTitle('Fix the export');
    await nearEnd();
    const again = await screen.findByRole('button', { name: 'Try again' });
    // a failed read is not tried again by scrolling alone
    await nearEnd();
    expect(reads).toBe(1);
    fireEvent.click(again);
    expect(await screen.findByTitle('Review the export')).toBeTruthy();
    expect(reads).toBe(2);
    expect(screen.getByTitle('Fix the export')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
  });

  it('a filter change starts the end over: no "Try again" or running read is kept from the list before (board and list)', async () => {
    const near = watchNear();
    const mine = keys.tasks.list(listParams('eng', { owner: ME }));
    let pending: ((r: Reply) => void) | undefined;
    const reads: string[] = [];
    serve((url) => {
      if (!url.includes('after=')) return { status: 200, body: {} };
      reads.push(url);
      // everyone's next page fails; mine's first one hangs until let go, its second comes in
      if (url.includes('after=all')) return { status: 500, body: {} };
      if (url.includes('after=mine') && !pending) return new Promise<Reply>((done) => (pending = done));
      return { status: 200, body: { tasks: [task('m9', 99, 'Mine from the next page', 's1', { owner_id: ME })], cursor: 'c3' } };
    });
    let to: (s: TasksSearch) => void = () => {};
    function Switch({ view }: { view: 'list' | 'board' }) {
      const [search, setSearch] = useState<TasksSearch>({ view });
      to = (s) => setSearch({ view, ...s });
      return <TasksPage pipeline="eng" search={search} />;
    }
    for (const view of ['board', 'list'] as const) {
      reads.length = 0;
      pending = undefined;
      seed([]);
      queryClient.setQueryData(listKey, { tasks: many(20), cursor: 'c1', next_after: 'all' });
      queryClient.setQueryData(mine, { tasks: [task('m1', 50, 'Mine', 's1', { owner_id: ME })], cursor: 'c2', next_after: 'mine' });
      show(<Switch view={view} />, `/tasks/eng?view=${view}`);
      await screen.findByTitle('Task 20');
      await nearEnd();
      expect(await screen.findByRole('button', { name: 'Try again' })).toBeTruthy();
      // to a cached list that has more: its end is watched again, with no "Try again" from the list before
      act(() => to({ owner: ME }));
      await screen.findByTitle('Mine');
      expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
      expect(near.watched()).toHaveLength(1);
      await nearEnd();
      await waitFor(() => expect(reads.filter((u) => u.includes('after=mine'))).toHaveLength(1));
      // back to everyone's while mine's read is still running: that read does not hold its end
      act(() => to({}));
      await screen.findByTitle('Task 20');
      expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
      await nearEnd();
      await waitFor(() => expect(reads.filter((u) => u.includes('after=all'))).toHaveLength(2));
      // and mine's read, let go, lands in mine's list
      await act(async () => pending?.({ status: 200, body: { tasks: [task('m2', 51, 'Mine, read late', 's1', { owner_id: ME })], cursor: 'c3', next_after: 'mine2' } }));
      act(() => to({ owner: ME }));
      expect(await screen.findByTitle('Mine, read late')).toBeTruthy();
      expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
      cleanup();
    }
  });

  it('Archived and All tasks past 12 rows show every row, and read their next page as the end nears', async () => {
    const near = watchNear();
    serve((url) => (url.includes('after=more') ? { status: 200, body: { tasks: [task('z1', 99, 'From the next page', 's1')], cursor: 'c2' } } : { status: 200, body: {} }));
    // each shelf as its read holds it
    const read = (tasks: TaskItem[]) => ({ status: 'success', isError: false, error: null, data: { tasks, cursor: 'c' } }) as unknown as Parameters<typeof ArchivedSections>[0]['shelves']['done'];
    const done = many(13, 'sd').map((t) => ({ ...t, status: 'done' as const }));
    show(<ArchivedSections p={PIPE} filters={{}} shelves={{ snoozed: read([]), done: read(done), closed: read([]) }} />, '/tasks/eng');
    await screen.findByTitle('Task 13');
    expect(titles()).toHaveLength(13);
    noMore();
    cleanup();
    queryClient.setQueryData(pipelinesQuery.queryKey, [PIPE]);
    queryClient.setQueryData(keys.tasks.list(allTasksParams({})), { tasks: many(13), cursor: 'c1', next_after: 'more' });
    show(<AllTasksPage search={{}} />, '/tasks/all');
    await screen.findByTitle('Task 13');
    expect(titles()).toHaveLength(13);
    noMore();
    expect(near.watched()).toHaveLength(1);
    await nearEnd();
    expect(await screen.findByTitle('From the next page')).toBeTruthy();
  });
});

describe('Needs you @s5 @s112', () => {
  const item = { id: 'a1', number: 7, title: 'Approve the copy', pipeline_id: 'eng', stage_id: 's2', owner_id: null, late: false, stuck: false, since: ago(5) };

  it('answering one of two asks on a task takes that ask alone and keeps the other', () => {
    const entry = (id: string, line: string) => ({ id, wait: id, line });
    const row = { ...item, id: 't1', entries: [entry('r-copy', 'Approve the copy'), entry('r-price', 'OK the price')] };
    const read = { count: 1, items: [row], waits: { t1: ['r-copy', 'r-price'] }, task_ids: ['t1'], order: ['t1'] };
    const after = needsYouWithout('t1', 'r-copy', read)(read) as typeof read;
    expect(after.items.map((w) => w.entries)).toEqual([[entry('r-price', 'OK the price')]]);
  });

  it('the menu count takes the list\'s own count when an answer leaves it, so a live count read meanwhile never falls twice', () => {
    const q = (id: string) => ({ ...item, id, number: null, entries: [{ id: `r-${id}`, wait: `r-${id}`, line: 'Ship it?' }] });
    queryClient.setQueryData(flowQuery.queryKey, { count: 2, items: [q('t1'), q('t2')], waits: { t1: ['r-t1'], t2: ['r-t2'] }, task_ids: ['t1', 't2'], order: ['t1', 't2'] });
    // a live event already read the count without the answered ask; the list still has its row
    queryClient.setQueryData(flowCountQuery.queryKey, { count: 1, wakeAt: null });
    leaveNeedsYou('t1', 'r-t1');
    expect(queryClient.getQueryData<{ count: number }>(flowQuery.queryKey)?.count).toBe(1);
    expect(queryClient.getQueryData<{ count: number }>(flowCountQuery.queryKey)?.count).toBe(1);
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

  it('a card says its state as a mark, never words, and the next one when the stream sends the row again', async () => {
    serve((url) => ({ status: 200, body: url.includes('/api/v2/tasks?') ? { tasks: queryClient.getQueryData<{ tasks: TaskItem[] }>(listKey)?.tasks ?? [], cursor: '1' } : {} }));
    const bot = { state: 'bot' as const, who: 'bot:b1', line: 'Fix the export', requirement_id: null, since: null, until: null, ask: false };
    const card = task('a1', 7, 'Fix the export', 's1', { owner_id: 'bot:b1', turn: bot, status_line: 'up_next' });
    seed([card]);
    show(<TasksPage pipeline="eng" search={{ view: 'board' }} />, '/tasks/eng?view=board');
    const el = (await screen.findByTitle('Fix the export')).closest('.card') as HTMLElement;
    // queued shows nothing: no "Up next", no mark, no ring
    expect(within(el).queryByText('Up next')).toBeNull();
    expect(el.querySelector('.card-mark, .status-line, .av.is-live')).toBeNull();
    const send = (seq: number, more: Partial<TaskItem>) =>
      act(() => dispatch('tasks', [{ seq, id: 'a1', kind: 'run', kinds: ['run'], task: { ...card, version: seq, ...more } }]));
    // working: the ring on the owner's face, no words
    send(2, { status_line: 'working' });
    await waitFor(() => expect(el.querySelector('.av.is-live')).toBeTruthy());
    expect(within(el).queryByText('Working')).toBeNull();
    // Needs you is marked only for the person it waits on.
    send(3, { status_line: 'needs_you', turn: { ...bot, state: 'person', who: 'human:ana' } });
    await waitFor(() => expect(el.querySelector('.av.is-live')).toBeNull());
    expect(el.querySelector('.card-mark')).toBeNull();
    // One dot, one meaning: a turn that is yours is marked only once Needs you names the task.
    send(4, { status_line: 'needs_you', turn: { ...bot, state: 'person', who: ME } });
    await waitFor(() => expect(queryClient.getQueryData<{ tasks: TaskItem[] }>(listKey)?.tasks[0]?.version).toBe(4));
    expect(el.querySelector('.card-mark')).toBeNull();
    act(() => {
      queryClient.setQueryData(['flow'], { count: 1, items: [], task_ids: ['a1'] });
    });
    expect(await within(el).findByRole('img', { name: 'Waits on you' })).toBeTruthy();
    expect(within(el).queryByText('Waiting on you')).toBeNull();
    act(() => {
      queryClient.setQueryData(['flow'], { count: 0, items: [], task_ids: [] });
    });
    await waitFor(() => expect(el.querySelector('.card-mark')).toBeNull());
    // paused: the pause sign, its why on hover; the task's own head carries the Fix
    send(5, { status_line: 'paused', turn: { ...bot, state: 'paused', line: 'Birch has no computer', href: '#/settings/computers' } });
    expect(await within(el).findByTitle('Paused: Birch has no computer')).toBeTruthy();
    expect(screen.queryByRole('link', { name: 'Fix: Birch has no computer' })).toBeNull();
    // Stopped by the ladder with no line: the Stopped mark.
    send(6, { status_line: null, stuck: true });
    expect(await within(el).findByTitle('Stopped')).toBeTruthy();
    // Stopped stays beside the working ring.
    send(7, { status_line: 'working', stuck: true, turn: bot });
    await waitFor(() => expect(el.querySelector('.av.is-live')).toBeTruthy());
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

describe("A board's Manager on the board (board settings, part 2)", () => {
  const PEOPLE = [
    { id: 'human:dana', kind: 'person', name: 'Dana Ito' },
    { id: 'bot:pm', kind: 'agent', name: 'Product Manager' },
  ];
  const REC = {
    id: 'eng',
    name: 'Engineering',
    goal: '',
    prefix: null,
    manager_id: 'human:dana',
    settings_version: 3,
    done: null,
    closed: null,
    stages: [
      { id: 's1', name: 'Inbox', side: false, purpose: 'New work', owner: null, requirements: [] },
      { id: 's2', name: 'Doing', side: false, purpose: '', owner: null, requirements: [] },
    ],
  };
  const named = () => queryClient.setQueryData(['directory'], { actors: PEOPLE, byId: Object.fromEntries(PEOPLE.map((a) => [a.id, a])) });
  const seedAs = (p: Partial<Pipeline>) => {
    seed([task('a1', 7, 'Fix the export', 's1'), task('a2', 8, 'Write the notes', 's2')]);
    queryClient.setQueryData(pipelinesQuery.queryKey, [{ ...PIPE, manager: 'human:dana', ...p }]);
  };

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
    expect(posts[0]!.body).toMatchObject({ settings_version: 3, manager_id: 'human:dana', stages: [{ ...REC.stages[0], name: 'Bot ideas' }, REC.stages[1]] });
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
    queryClient.setQueryData(pipelinesQuery.queryKey, [{ ...PIPE, manager: 'bot:pm' }]);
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
    expect(screen.getByRole('menuitem', { name: 'Edit stage' })).toBeTruthy();
    expect(screen.queryByRole('menuitem', { name: /^Rules/ })).toBeNull();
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

describe('Snoozed, Done and Closed on the board', () => {
  // each shelf's total, as its one-row read answers it
  let totals: Record<'snoozed' | 'done' | 'closed', number>;
  let asked: string[];
  // the board's columns, in order, by name
  const columns = () => [...document.querySelectorAll('.col')].map((c) => c.getAttribute('aria-label'));
  const column = (name: string) => screen.getByRole('region', { name });
  const open = (search: Parameters<typeof TasksPage>[0]['search']) => {
    seed([task('t1', 1, 'Task 1', 's1'), task('t2', 2, 'Task 2', 's1')]);
    return show(<TasksPage pipeline="eng" search={search} />, '/tasks/eng');
  };
  beforeEach(() => {
    totals = { snoozed: 0, done: 3, closed: 0 };
    asked = [];
    serve((url, method) => {
      asked.push(url);
      if (method === 'POST') return { status: 200, body: { task: task('t1', 1, 'Task 1', 's1', { version: 2 }) } };
      const q = new URL(url, 'http://x').searchParams;
      const shelf = q.get('snoozed') === 'only' ? 'snoozed' : q.get('status') === 'done' ? 'done' : q.get('status') === 'closed' ? 'closed' : null;
      if (!shelf) return { status: 200, body: url.includes('/api/v2/tasks') ? { tasks: [task('t1', 1, 'Task 1', 's1'), task('t2', 2, 'Task 2', 's1')], cursor: 'c2' } : {} };
      const rows = Array.from({ length: q.get('limit') === '1' ? Math.min(1, totals[shelf]) : totals[shelf] }, (_, i) =>
        task(`${shelf}${i}`, 100 + i, `${shelf} ${i}`, 's1', { status: shelf === 'snoozed' ? 'open' : shelf }));
      return { status: 200, body: { tasks: rows, cursor: 'c', next_after: null, counts: { stage: {}, total: totals[shelf] } } };
    });
  });
  afterEach(() => cleanup());

  it('no tabs: the stages, then Done with its count; Closed only when it holds one; Snoozed folds under its stage', async () => {
    open({ view: 'board' });
    await waitFor(() => expect(columns()).toEqual(['Inbox', 'Doing', 'Done']));
    await waitFor(() => expect(column('Done').querySelector('.stage-n')?.textContent).toBe('3'));
    expect(screen.queryByRole('tablist')).toBeNull();
    expect(screen.queryByRole('navigation', { name: 'Engineering pages' })).toBeNull();
    // an empty stage is a thin quiet column
    expect(column('Doing').classList.contains('is-fold')).toBe(true);
    expect(column('Doing').classList.contains('is-quiet')).toBe(true);
    cleanup();
    totals = { snoozed: 1, done: 3, closed: 4 };
    queryClient.removeQueries({ queryKey: ['tasks'] });
    open({ view: 'board' });
    await waitFor(() => expect(columns()).toEqual(['Inbox', 'Doing', 'Done', 'Closed']));
    const snoozed = await within(column('Inbox')).findByRole('button', { name: /Snoozed/ });
    expect(snoozed.getAttribute('aria-expanded')).toBe('false');
    expect(screen.queryByTitle('snoozed 0')).toBeNull();
    // Full snoozed shelf (limit=200) stays deferred until a Snoozed fold is actually opened; only limit=1 count ran.
    expect(asked.some((u) => u.includes('snoozed=only') && !u.includes('limit=1'))).toBe(false);
    fireEvent.click(snoozed);
    expect(await within(column('Inbox')).findByTitle('snoozed 0')).toBeTruthy();
    expect(asked.some((u) => u.includes('snoozed=only') && !u.includes('limit=1'))).toBe(true);
    // the pipeline's Snoozed is its snoozed tasks, never the asks the person snoozed
    expect(asked.some((u) => u.includes('section=snoozed'))).toBe(false);
  });

  it('Done opens like a stage, listing its tasks', async () => {
    open({ view: 'board' });
    const done = await within(await screen.findByRole('region', { name: 'Done' })).findByRole('button', { name: /Done/ });
    fireEvent.click(done);
    expect(await within(column('Done')).findByTitle('done 2')).toBeTruthy();
  });

  it('a task reopened live out of Closed reads the Closed count again: its last one takes the column away', async () => {
    totals = { snoozed: 0, done: 3, closed: 1 };
    open({ view: 'board' });
    await waitFor(() => expect(columns()).toContain('Closed'));
    totals = { snoozed: 0, done: 3, closed: 0 };
    // a status change carries what the task was (`was`), as the server sends it
    act(() => dispatch('tasks', [{ seq: 9, id: 'c1', kind: 'update', task: task('c1', 50, 'Reopened', 's1', { version: 3 }), was: { owner: null, status: 'closed' } }]));
    await waitFor(() => expect(columns()).not.toContain('Closed'));
  });

  it('the old addresses open what they named, then leave the address: ?pill=done, ?pill=snoozed and ?stage=', async () => {
    let router = open({ view: 'board', pill: 'done' });
    expect(await within(await screen.findByRole('region', { name: 'Done' })).findByTitle('done 2')).toBeTruthy();
    await waitFor(() => expect(router.state.location.search).not.toHaveProperty('pill'));
    cleanup();
    totals = { snoozed: 1, done: 3, closed: 0 };
    queryClient.removeQueries({ queryKey: ['tasks'] });
    open({ view: 'board', pill: 'snoozed' });
    expect(await screen.findByTitle('snoozed 0')).toBeTruthy();
    cleanup();
    writePref('tasks.fold.v1:eng', ['s1']);
    router = open({ view: 'board', stage: 's1' });
    expect(await screen.findByTitle('Task 1')).toBeTruthy();
    await waitFor(() => expect(router.state.location.search).not.toHaveProperty('stage'));
  });

  it('Find and Filter sit in the head, not in "⋯"', async () => {
    open({ view: 'board' });
    expect(await screen.findByRole('button', { name: 'Filter' })).toBeTruthy();
    expect(screen.getByRole('textbox', { name: /Search tasks|Find/ })).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'More' }));
    await screen.findAllByRole('menuitem');
    expect(screen.queryByRole('menuitem', { name: 'Filter' })).toBeNull();
    expect(screen.queryByRole('menuitem', { name: 'Search' })).toBeNull();
  });

  it('the list ends with Done and Closed, and a stage lists its Snoozed under its rows', async () => {
    totals = { snoozed: 1, done: 3, closed: 4 };
    open({ view: 'list' });
    expect(await screen.findByRole('region', { name: 'Done' })).toBeTruthy();
    expect(await screen.findByRole('region', { name: 'Closed' })).toBeTruthy();
    expect(await within(screen.getByRole('region', { name: 'Inbox' })).findByRole('button', { name: /Snoozed/ })).toBeTruthy();
  });

  it('with nothing open, Done keeps its place while it holds a task; with nothing ended either, the board says so', async () => {
    const none = (url: string) => {
      asked.push(url);
      const q = new URL(url, 'http://x').searchParams;
      const shelf = q.get('status') === 'done' ? 'done' : q.get('status') === 'closed' ? 'closed' : null;
      const rows = shelf && totals[shelf] ? [task(`${shelf}0`, 100, `${shelf} 0`, 's1', { status: shelf })] : [];
      return { status: 200, body: url.includes('/api/v2/tasks') ? { tasks: rows, cursor: 'c', next_after: null, counts: { stage: {}, total: shelf ? totals[shelf] : 0 } } : {} };
    };
    serve(none);
    seed([]);
    show(<TasksPage pipeline="eng" search={{ view: 'board' }} />, '/tasks/eng');
    await waitFor(() => expect(columns()).toEqual(['Inbox', 'Doing', 'Done']));
    expect(column('Done').querySelector('.stage-n')?.textContent).toBe('3');
    expect(screen.queryByText('Nothing in Engineering')).toBeNull();
    cleanup();
    totals = { snoozed: 0, done: 0, closed: 0 };
    asked = [];
    queryClient.removeQueries({ queryKey: ['tasks'] });
    seed([]);
    show(<TasksPage pipeline="eng" search={{ view: 'board' }} />, '/tasks/eng');
    expect(await screen.findByText('Nothing in Engineering')).toBeTruthy();
    await waitFor(() => expect(asked.some((u) => new URL(u, 'http://x').searchParams.get('status') === 'done')).toBe(true));
    expect(screen.queryByRole('region', { name: 'Done' })).toBeNull();
  });

  it("a card's Snooze and Done run at once from the card, each busy until the server answers", async () => {
    let answer!: (r: Reply) => void;
    serve((url, method) => {
      if (method === 'POST') return new Promise((resolve) => { answer = resolve; });
      return { status: 200, body: url.includes('/api/v2/tasks') ? { tasks: [], cursor: 'c', next_after: null, counts: { stage: {}, total: 0 } } : {} };
    });
    open({ view: 'board' });
    const item = (await screen.findByTitle('Task 1')).closest('.tk-item') as HTMLElement;
    const snooze = within(item).getByRole('button', { name: 'Snooze until tomorrow' });
    fireEvent.click(snooze);
    await waitFor(() => expect(posts.some((p) => p.url.includes('/tasks/t1/snooze'))).toBe(true));
    expect((posts.find((p) => p.url.includes('/tasks/t1/snooze'))?.body as { until?: string }).until).toBeTruthy();
    await waitFor(() => expect((snooze as HTMLButtonElement).disabled).toBe(true));
    await act(async () => answer({ status: 200, body: { task: task('t1', 1, 'Task 1', 's1', { version: 2 }) } }));
    const other = (await screen.findByTitle('Task 2')).closest('.tk-item') as HTMLElement;
    fireEvent.click(within(other).getByRole('button', { name: 'Done' }));
    await waitFor(() => expect(posts.some((p) => p.url.includes('/tasks/t2/done'))).toBe(true));
    await act(async () => answer({ status: 200, body: { task: task('t2', 2, 'Task 2', 'sd', { version: 2, status: 'done' }) } }));
  });
});

describe('All tasks (/tasks/all)', () => {
  const OPS: Pipeline = { ...PIPE, id: 'ops', name: 'Operations' };
  const PRODUCT: Pipeline = { ...PIPE, id: 'product', name: 'Product' };

  it('groups the open tasks by pipeline in the pipelines’ order and leaves out a pipeline the person cannot see', () => {
    const rows = [task('o1', 3, 'Ops task', 's1', { pipeline_id: 'ops' }), task('e1', 1, 'Eng task', 's1'), task('x1', 9, 'Hidden', 's1', { pipeline_id: 'secret' })];
    expect(byPipeline([PIPE, OPS], rows).map(({ p, rows }) => [p.name, rows.map((t) => t.id)])).toEqual([
      ['Engineering', ['e1']],
      ['Operations', ['o1']],
    ]);
  });

  it('lists every pipeline’s tasks under its name, with no For you pill, and leaves the last pipeline remembered (`/tasks` goes back to it)', async () => {
    localStorage.setItem('tico-next:tasks.pipeline.v1', JSON.stringify('ops'));
    serve((url) => (url.includes('/api/v2/tasks') ? { status: 200, body: { tasks: [], cursor: null, next_after: null } } : { status: 200, body: {} }));
    queryClient.setQueryData(pipelinesQuery.queryKey, [PIPE, OPS, PRODUCT]);
    queryClient.setQueryData(keys.tasks.list(allTasksParams({})), {
      tasks: [task('e1', 1, 'Eng task', 's1'), task('o1', 2, 'Ops task', 's1', { pipeline_id: 'ops' })],
      cursor: null,
      next_after: null,
    });
    queryClient.setQueryData(['flow'], { count: 0, items: [] });
    show(<AllTasksPage search={{}} />, '/tasks/all');
    expect(await screen.findByText('Eng task')).toBeTruthy();
    expect(screen.getByText('Ops task')).toBeTruthy();
    const heads = screen.getAllByRole('heading').map((h) => h.textContent ?? '');
    expect(heads.findIndex((t) => t.includes('Engineering'))).toBeLessThan(heads.findIndex((t) => t.includes('Operations')));
    expect(heads.some((t) => t.includes('Product'))).toBe(false);
    expect(screen.queryByText('For you')).toBeNull();
    expect(JSON.parse(localStorage.getItem('tico-next:tasks.pipeline.v1') ?? 'null')).toBe('ops');
    expect(tasksHome([PIPE, OPS, PRODUCT])).toBe('ops');
    expect(tasksHome([])).toBe(ALL_TASKS);
    // the crumb switches to a pipeline, or back to All tasks
    fireEvent.click(screen.getByRole('button', { name: 'All tasks' }));
    expect(await screen.findByRole('menuitem', { name: 'Engineering' })).toBeTruthy();
    expect(screen.getByRole('menuitem', { name: /All tasks/ })).toBeTruthy();
  });
});
