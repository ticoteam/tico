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
const SNOOZED_ASK = { ...ask(brief('t9', 9, 'Pay the plumber', 'eng')), line: 'Approve the transfer', snoozed_until: '2099-01-01T00:00:00Z' };
let snoozedAsks: unknown[] = [];
let posts: { url: string; body: unknown }[] = [];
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
  reads = [];
  needsRead = 'ok';
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    const u = new URL(String(url), 'http://x');
    const q = u.searchParams;
    reads.push(u.pathname);
    if (init?.method === 'POST') {
      posts.push({ url: u.pathname, body: JSON.parse(String(init.body)) });
      if (u.pathname === '/api/v2/needs-you/unsnooze') snoozedAsks = [];
    }
    const tasks = (list: unknown[]) => ({ tasks: list, cursor: 'c1', next_after: null });
    if (u.pathname === '/api/v2/needs-you' && q.has('limit') && needsRead !== 'ok') {
      if (needsRead === 'hang') return new Promise<Response>(() => {});
      return new Response(JSON.stringify({ error: { code: 'forbidden', detail: 'No.' } }), { status: 403, headers: { 'Content-Type': 'application/json' } });
    }
    const body =
      u.pathname === '/api/v2/needs-you' && q.has('limit')
        ? { actor: ME, items: needs, next: null }
        : u.pathname === '/api/v2/needs-you/snoozed'
          ? { items: snoozedAsks }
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

  it('never has a Done pill; Snoozed shows only while an ask is snoozed', async () => {
    snoozedAsks = [];
    show('/tasks');
    await waitFor(() => expect(forYou()).toHaveLength(2));
    await waitFor(() => expect(reads).toContain('/api/v2/needs-you/snoozed'));
    expect((await pills()).map(([name]) => name)).toEqual(['For you', 'Engineering', 'Ops']);
    cleanup();
    snoozedAsks = [SNOOZED_ASK];
    queryClient.removeQueries({ queryKey: ['flow-snoozed'] });
    show('/tasks');
    await waitFor(async () => expect((await pills()).map(([name]) => name)).toEqual(['For you', 'Snoozed', 'Engineering', 'Ops']));
    expect((await pills()).some(([name]) => name === 'Done')).toBe(false);
  });

  it("Snoozed gives each snoozed item on one task's row its own Unsnooze, by its own id", async () => {
    const t = brief('t9', 9, 'Pay the plumber', 'eng');
    const until = '2099-01-01T00:00:00Z';
    snoozedAsks = [{
      ...SNOOZED_ASK,
      children: [
        { id: 'v1:t9', kind: 'ask', task_id: 't9', line: 'Approve the transfer', since: '2026-11-20T09:00:00Z', snoozed_until: until },
        { id: 'qmark:m9', kind: 'question', task_id: 't9', line: 'Which account?', since: '2026-11-21T09:00:00Z', snoozed_until: until, href: '/threads/c9' },
      ],
      task: t,
    }];
    show('/tasks?pill=snoozed');
    expect(await screen.findByTitle('Which account?')).toBeTruthy();
    expect(screen.getByTitle('Approve the transfer')).toBeTruthy();
    const buttons = screen.getAllByRole('button', { name: 'Unsnooze' });
    expect(buttons).toHaveLength(2);
    fireEvent.click(buttons[1]!);
    await waitFor(() => expect(posts.filter((p) => p.url === '/api/v2/needs-you/unsnooze')).toEqual([{ url: '/api/v2/needs-you/unsnooze', body: { id: 'qmark:m9' } }]));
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
    expect(posts.filter((p) => p.url !== '/api/v2/needs-you/sort')).toEqual([{ url: '/api/v2/needs-you/unsnooze', body: { id: SNOOZED_ASK.id } }]);
    expect(await screen.findByText('Nothing snoozed')).toBeTruthy();
    expect((await pills())[1]).toEqual(['Snoozed', '', '/tasks?pill=snoozed']);
  });

  it("Needs you's old views keep their addresses: All, Snoozed and Done each open as before", async () => {
    for (const [view, title] of [
      ['all', 'Sort the inbox'],
      ['snoozed', 'Call the plumber'],
      ['done', 'Pay the invoice'],
    ] as const) {
      const router = show(`/needs-you?view=${view}`);
      await waitFor(() => expect(router.state.location.pathname).toBe('/needs-you'));
      expect(await screen.findByTitle(title)).toBeTruthy();
      cleanup();
    }
  });

  it('a plain old Needs you address opens the Inbox and Flow opens Tasks; one that names a view opens that view', async () => {
    for (const at of ['/needs-you', '/needs-you?view=mine']) {
      const router = show(at);
      await waitFor(() => expect(router.state.location.pathname).toBe('/inbox'));
      expect(await screen.findByRole('heading', { name: 'Inbox' })).toBeTruthy();
      cleanup();
    }
    const router = show('/flow');
    await waitFor(() => expect(router.state.location.pathname).toBe('/tasks'));
    expect(await screen.findByRole('navigation', { name: 'Tasks pages' })).toBeTruthy();
    cleanup();
    for (const at of ['/needs-you?view=all', '/flow?view=all']) {
      const router = show(at);
      await waitFor(() => expect(router.state.location.pathname).toBe('/needs-you'));
      expect(router.state.location.search).toEqual({ view: 'all' });
      expect(await screen.findByTitle('Sort the inbox')).toBeTruthy();
      cleanup();
    }
    // an open chat in the old address stays open
    for (const [at, to, search] of [
      ['/needs-you?chat=agent%3Alo', '/inbox', { chat: 'agent:lo' }],
      ['/flow?chat=agent%3Alo', '/tasks', { chat: 'agent:lo' }],
      ['/flow?view=all&chat=agent%3Alo', '/needs-you', { view: 'all', chat: 'agent:lo' }],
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
