import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRouteWithContext, createRoute, createRouter, Outlet, RouterProvider } from '@tanstack/react-router';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { ActionsRoot } from '@/actions';
import { queryClient } from '@/data';
import { Route as flowRoute } from '@/routes/flow.index';
import { Route as needsRoute } from '@/routes/needs-you';
import { Route as tasksRoute } from '@/routes/tasks.index';

vi.mock('@/live/follow', () => ({ useFollow: vi.fn(), follow: vi.fn(() => () => {}) }));
vi.mock('@/tico/dot', () => ({ Dot: () => <span className="dot" />, dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null } }));

/* Tasks is a row of pills over one list: For you (one row per item that waits on you), Snoozed while asks are snoozed,
   then one pill per pipeline. Needs you's old views (All, Snoozed, Done) keep their addresses. Made-up rows. */

const ME = 'human:me';
const brief = (id: string, number: number, title: string, pipeline: string) => ({
  id,
  number,
  title,
  pipeline_id: pipeline,
  stage_id: 's1',
  owner_id: 'bot:qa',
  late: false,
  stuck: false,
  stage_since: '2026-11-20T09:00:00Z',
});
const ask = (task: ReturnType<typeof brief>) => ({ id: `v1:${task.id}`, kind: 'ask', task_id: task.id, line: 'Ship it?', since: '2026-11-20T09:00:00Z', task });
const PIPELINES = [
  { id: 'eng', name: 'Engineering', stages: [{ id: 's1', name: 'Inbox' }] },
  { id: 'ops', name: 'Ops', stages: [{ id: 's1', name: 'Inbox' }] },
  // retired: never a pill, though every record (a private pipeline's too) is read
  { id: 'legal-old', name: 'Legal', private: true, retired_at: '2026-11-01T00:00:00Z', stages: [{ id: 's1', name: 'Inbox' }] },
];
let needs: unknown[] = [];
let pipes: unknown[] = PIPELINES;
// Needs you's views: claimable work (All), the person's snoozed and done tasks, and the asks they snoozed
const row = (id: string, number: number, title: string) => ({ ...brief(id, number, title, 'eng'), status: 'open', labels: [], turn: null, updated_at: '2026-11-20T09:00:00Z', version: 1 });
// an ask the person snoozed, as their Inbox's snoozed Tasks list it (GET /api/v2/inbox?section=snoozed)
const snoozedItem = (needs: string, line: string) => ({
  item_ref: `ask:${needs}`, lane: 'tasks', kind: 'ask', title: 'Pay the plumber', line, created_at: '2026-11-20T09:00:00Z', item_version: 'iv1',
  section: 'snoozed', score: 0, pinned: false, needs_id: needs, task_id: 't9', task_number: 9, snoozed_until: '2099-01-01T00:00:00Z',
});
const SNOOZED_ASK = snoozedItem('v1:t9', 'Approve the transfer');
let snoozedAsks: unknown[] = [];
let posts: { url: string; body: unknown }[] = [];
// the Inbox marks written (PUT /api/v2/inbox/marks)
let marks: Record<string, unknown>[] = [];
// every address read or written, in order
let reads: string[] = [];
// how Needs you's own read answers: as it is, never (still on its way), or refused
let needsRead: 'ok' | 'hang' | 'fail' = 'ok';

function show(at: string) {
  const root = createRootRouteWithContext<{ queryClient: typeof queryClient }>()({
    component: () => (
      <>
        <ActionsRoot dot={() => null} fold={() => undefined} />
        <Outlet />
      </>
    ),
  });
  const routeTree = root.addChildren([
    tasksRoute.update({ getParentRoute: () => root, id: '/tasks/', path: '/tasks/' } as never),
    needsRoute.update({ getParentRoute: () => root, id: '/needs-you', path: '/needs-you' } as never),
    flowRoute.update({ getParentRoute: () => root, id: '/flow/', path: '/flow/' } as never),
    // where an old plain Needs you address lands: the Inbox's own page is its tests'
    createRoute({ getParentRoute: () => root, path: '/inbox', component: () => <h1>Inbox</h1> }),
  ]);
  const router = createRouter({ routeTree, context: { queryClient }, history: createMemoryHistory({ initialEntries: [at] }) });
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  return router;
}

beforeAll(() => queryClient.setDefaultOptions({ queries: { ...queryClient.getDefaultOptions().queries, retry: false } }));
beforeEach(() => {
  needs = [ask(brief('t7', 7, 'Ship the export', 'eng')), ask(brief('t12', 12, 'Renew the lease', 'ops'))];
  queryClient.clear();
  queryClient.setQueryData(['me'], { id: ME, email: '', role: 'person', slug: null });
  queryClient.setQueryData(['directory'], { actors: [], byId: {} });
  snoozedAsks = [SNOOZED_ASK];
  posts = [];
  marks = [];
  reads = [];
  needsRead = 'ok';
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    const u = new URL(String(url), 'http://x');
    const q = u.searchParams;
    reads.push(u.pathname);
    if (init?.method === 'POST') {
      posts.push({ url: u.pathname, body: JSON.parse(String(init.body)) });
    }
    if (init?.method === 'PUT' && u.pathname === '/api/v2/inbox/marks') {
      const mark = JSON.parse(String(init.body)) as Record<string, unknown>;
      marks.push(mark);
      if (mark.clear_state) snoozedAsks = snoozedAsks.filter((it) => (it as { item_ref: string }).item_ref !== mark.item_ref);
    }
    const tasks = (list: unknown[]) => ({ tasks: list, cursor: 'c1', next_after: null });
    if (u.pathname === '/api/v2/needs-you' && q.has('limit') && needsRead !== 'ok') {
      if (needsRead === 'hang') return new Promise<Response>(() => {});
      return new Response(JSON.stringify({ error: { code: 'forbidden', detail: 'No.' } }), { status: 403, headers: { 'Content-Type': 'application/json' } });
    }
    const body =
      u.pathname === '/api/v2/needs-you' && q.has('limit')
        ? { actor: ME, items: needs, next: null }
        : u.pathname === '/api/v2/inbox' && q.get('section') === 'snoozed'
          ? { items: snoozedAsks, next_cursor: null, counts: { main: 0, hidden: 0, snoozed: snoozedAsks.length, capped: false, lanes: { tasks: 0, threads: 0, mail: 0 } } }
          : u.pathname === '/api/v2/pipelines'
            ? { pipelines: pipes }
            : u.pathname === '/api/v2/tasks'
              ? q.get('claimable')
                ? tasks([row('t20', 20, 'Sort the inbox')])
                : q.get('owner') === ME && q.get('snoozed') === 'only'
                  ? tasks([row('t21', 21, 'Call the plumber')])
                  : q.get('owner') === ME && q.get('status') === 'done'
                    ? tasks([{ ...row('t22', 22, 'Pay the invoice'), status: 'done' }])
                    : tasks([])
              : {};
    return new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });
  });
});
afterEach(() => {
  pipes = PIPELINES;
  cleanup();
  vi.unstubAllGlobals();
  delete document.documentElement.dataset.layout;
});

describe('Tasks', () => {
  /** The pill row: each pill's name, its count ('' for none) and where it goes. */
  const pills = async () => {
    const nav = await screen.findByRole('navigation', { name: 'Tasks pages' });
    return within(nav)
      .getAllByRole('link')
      .map((a) => [a.querySelector('[data-t]')?.textContent, a.querySelector('.count')?.textContent ?? '', a.getAttribute('href')]);
  };
  /** For you's rows, by their title (what each asks, else the task's title). */
  const forYou = () => [...document.querySelectorAll('.ny-list .flow-item .task')].map((r) => r.getAttribute('title'));

  const opens = async () => {
    expect(await screen.findByRole('heading', { name: 'Tasks', level: 1 })).toBeTruthy();
    await waitFor(() => expect(forYou()).toEqual(['Ship it?', 'Ship it?']));
    const rows = [...document.querySelectorAll<HTMLElement>('.ny-list .flow-item .task')];
    expect(rows.map((r) => r.getAttribute('href'))).toEqual(['/task/7', '/task/12']);
    // no section heads: the counts live in the pills
    expect(screen.queryByRole('region', { name: 'Needs you' })).toBeNull();
    expect(screen.queryByRole('region', { name: 'Pipelines' })).toBeNull();
    await waitFor(async () =>
      expect(await pills()).toEqual([
        ['For you', '2', '/tasks'],
        ['Snoozed', '1', '/tasks?pill=snoozed'],
        ['This thread', '', '/tasks?pill=thread'],
        ['Engineering', '', '/tasks/eng'],
        ['Ops', '', '/tasks/ops'],
      ]),
    );
  };

  it('opens on For you, then Snoozed, then each pipeline still in use, on its own address', async () => {
    const router = show('/tasks');
    await opens();
    expect(router.state.location.pathname).toBe('/tasks');
  });

  it('a task with two open asks is one For you card with a line saying what each asks, and the pill counts the cards', async () => {
    const task = brief('t7', 7, 'Ship the export', 'eng');
    const ok = (id: string, line: string) => ({
      ...ask(task),
      id,
      line,
      requirement_id: id,
      ask: { requirement_id: id, kind: 'ok', line, met: false, may: ['ok', 'no'], shows: [], asked_by: 'bot:qa', answer: null },
    });
    needs = [ok('r-copy', 'Approve the release copy'), ok('r-price', 'OK the new price')];
    show('/tasks');
    await waitFor(() => expect(forYou()).toEqual(['Approve the release copy', 'OK the new price']));
    // both open the one task
    expect([...document.querySelectorAll('.ny-list .flow-item .task')].map((r) => r.getAttribute('href'))).toEqual(['/task/7', '/task/7']);
    expect(document.querySelectorAll('.ny-list .flow-item')).toHaveLength(1);
    expect((await pills())[0]).toEqual(['For you', '1', '/tasks']);
  });

  it('an approval stays a row that opens its task: no decision box, and no read of its preview or its task', async () => {
    const ok = (task: ReturnType<typeof brief>, kind: string, shows: string[]) => ({
      ...ask(task),
      requirement_id: `r-${task.id}`,
      ask: { requirement_id: `r-${task.id}`, kind, line: 'Ship it?', met: false, may: ['ok', 'no'], shows, asked_by: 'bot:qa', answer: null },
    });
    needs = [ok(brief('t7', 7, 'Ship the export', 'eng'), 'ok', []), ok(brief('t12', 12, 'Renew the lease', 'ops'), 'page', ['page:f1@2'])];
    show('/tasks');
    await opens();
    expect(screen.queryByRole('region', { name: 'The decision' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Approve' })).toBeNull();
    // reading an OK's preview counts as showing it to the person (GET /oks/{id}): never from the list
    expect(reads.filter((path) => path.startsWith('/api/v2/oks/') || /^\/api\/v2\/tasks\/[^/]+$/.test(path))).toEqual([]);
  });

  it('the head is one line, "Tasks" once with ＋ as its only button, and the rows all yours carry no dot @P1 @P3', async () => {
    document.documentElement.dataset.layout = 'cards';
    show('/tasks');
    await opens();
    const head = document.querySelector('header.pk-head') as HTMLElement;
    expect(within(head).getByRole('navigation', { name: 'Breadcrumb' })).toBeTruthy();
    expect(document.querySelectorAll('h1')).toHaveLength(1);
    expect(within(head).getAllByText('Tasks')).toHaveLength(1);
    // ＋ is an icon with its name read aloud, kept on a phone; no "New" words, no Back arrow
    const plus = within(head).getByRole('button', { name: 'New task' });
    expect(within(head).getAllByRole('button')).toEqual([plus]);
    expect(plus.textContent).toBe('');
    expect(plus.hasAttribute('data-phone')).toBe(true);
    expect(within(head).queryByText(/New/)).toBeNull();
    // every row of For you waits on you: none carries the dot
    expect(document.querySelector('.ny-list')?.querySelector('.dot')).toBeNull();
    fireEvent.click(plus);
    expect(await screen.findByRole('dialog')).toBeTruthy();
  });

  it('on a phone, the same pills over the same list', async () => {
    document.documentElement.dataset.layout = 'cards';
    show('/tasks');
    await opens();
  });

  it('has the Roadmap pill where the company has a Features pipeline, as the old menu had it', async () => {
    pipes = [...PIPELINES, { id: 'product', name: 'Features', stages: [{ id: 's1', name: 'Inbox' }] }];
    show('/tasks');
    await waitFor(async () => expect((await pills()).at(-1)).toEqual(['Roadmap', '', '/roadmap']));
  });

  it('never has a Done pill; Snoozed shows only while an ask is snoozed', async () => {
    snoozedAsks = [];
    show('/tasks');
    await waitFor(() => expect(forYou()).toHaveLength(2));
    await waitFor(() => expect(reads).toContain('/api/v2/inbox'));
    expect((await pills()).map(([name]) => name)).toEqual(['For you', 'This thread', 'Engineering', 'Ops']);
    cleanup();
    snoozedAsks = [SNOOZED_ASK];
    queryClient.removeQueries({ queryKey: ['flow-snoozed'] });
    show('/tasks');
    await waitFor(async () => expect((await pills()).map(([name]) => name)).toEqual(['For you', 'Snoozed', 'This thread', 'Engineering', 'Ops']));
    expect((await pills()).some(([name]) => name === 'Done')).toBe(false);
  });

  it('Snoozed gives each snoozed item on one task its own Unsnooze, by its own id', async () => {
    snoozedAsks = [SNOOZED_ASK, snoozedItem('v1:r2', 'Approve the refund')];
    show('/tasks?pill=snoozed');
    expect(await screen.findByTitle('Approve the refund')).toBeTruthy();
    expect(screen.getByTitle('Approve the transfer')).toBeTruthy();
    const buttons = screen.getAllByRole('button', { name: 'Unsnooze' });
    expect(buttons).toHaveLength(2);
    fireEvent.click(buttons[1]!);
    await waitFor(() => expect(marks).toEqual([{ item_ref: 'ask:v1:r2', clear_state: true }]));
  });

  it('with nothing waiting on you, For you says so and its pill has no count', async () => {
    needs = [];
    show('/tasks');
    expect(await screen.findByRole('heading', { name: 'Nothing waits on you' })).toBeTruthy();
    expect((await pills())[0]).toEqual(['For you', '', '/tasks']);
  });

  it('Snoozed lists the snoozed asks, rows only; Unsnooze brings one back, and the pill stays while it is open', async () => {
    const router = show('/tasks');
    await opens();
    fireEvent.click(within(screen.getByRole('navigation', { name: 'Tasks pages' })).getByRole('link', { name: /Snoozed/ }));
    await waitFor(() => expect(router.state.location.search).toEqual({ pill: 'snoozed' }));
    expect(await screen.findByTitle('Approve the transfer')).toBeTruthy();
    expect(forYou()).toEqual([]);
    expect(screen.queryByRole('region', { name: 'Asks' })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Unsnooze' }));
    await waitFor(() => expect(screen.queryByTitle('Approve the transfer')).toBeNull());
    expect(marks).toEqual([{ item_ref: SNOOZED_ASK.item_ref, clear_state: true }]);
    expect(posts).toEqual([]);
    expect(await screen.findByText('Nothing snoozed')).toBeTruthy();
    expect((await pills())[1]).toEqual(['Snoozed', '', '/tasks?pill=snoozed']);
  });

  it('an old Needs you address, whatever view it names, opens the Inbox; an old Flow one opens Tasks, or the Inbox for a view', async () => {
    for (const at of ['/needs-you', '/needs-you?view=mine', '/needs-you?view=all', '/needs-you?view=snoozed', '/flow?view=done']) {
      const router = show(at);
      await waitFor(() => expect(router.state.location.pathname).toBe('/inbox'));
      expect(await screen.findByRole('heading', { name: 'Inbox' })).toBeTruthy();
      cleanup();
    }
    const router = show('/flow');
    await waitFor(() => expect(router.state.location.pathname).toBe('/tasks'));
    expect(await screen.findByRole('navigation', { name: 'Tasks pages' })).toBeTruthy();
    cleanup();
    // an open chat in the old address stays open
    for (const [at, to, search] of [
      ['/needs-you?chat=agent%3Alo', '/inbox', { chat: 'agent:lo' }],
      ['/needs-you?view=all&chat=agent%3Alo', '/inbox', { chat: 'agent:lo' }],
      ['/flow?chat=agent%3Alo', '/tasks', { chat: 'agent:lo' }],
      ['/flow?view=all&chat=agent%3Alo', '/inbox', { chat: 'agent:lo' }],
    ] as const) {
      const router = show(at);
      await waitFor(() => expect(router.state.location.pathname).toBe(to));
      expect(router.state.location.search).toEqual(search);
      cleanup();
    }
  });

  it('shows the pills at once, For you filling on its own; a failed For you read says so there alone', async () => {
    needsRead = 'hang';
    show('/tasks');
    await waitFor(async () => expect((await pills()).map(([name]) => name)).toContain('Engineering'));
    expect(screen.getAllByRole('status').map((el) => el.textContent)).toContain('Loading');
    cleanup();
    queryClient.clear();
    queryClient.setQueryData(['me'], { id: ME, email: '', role: 'person', slug: null });
    queryClient.setQueryData(['directory'], { actors: [], byId: {} });
    needsRead = 'fail';
    show('/tasks');
    const retry = await screen.findByRole('button', { name: 'Try again' });
    expect((await pills()).map(([name]) => name)).toContain('Ops');
    expect(screen.getByRole('heading', { name: 'Tasks', level: 1 })).toBeTruthy();
    needsRead = 'ok';
    fireEvent.click(retry);
    await waitFor(() => expect(forYou()).toHaveLength(2));
  });
});
