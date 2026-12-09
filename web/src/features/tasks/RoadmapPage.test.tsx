import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRouter, RouterProvider } from '@tanstack/react-router';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import type { ReactNode } from 'react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { keys, queryClient } from '@/data';
import { Toasts } from '@/kit/Toast';
import { nearEnd, watchNear } from '@/test/near';
import { listParams, pipelinesQuery, shelfParams, type Pipeline, type Requester, type TaskItem } from './queries';
import { RequestersDialog } from './Requesters';
import { RoadmapPage } from './RoadmapPage';

vi.mock('@/tico/dot', () => ({ Dot: () => <span className="dot" />, dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null } }));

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

function show(node: ReactNode, at: string) {
  const root = createRootRoute({ component: () => node });
  const router = createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: [at] }) });
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
      <Toasts />
    </QueryClientProvider>,
  );
  return router;
}

const ME = 'human:me';
const ENG: Pipeline = { id: 'eng', name: 'Engineering', stages: [{ id: 'e1', name: 'Build' }], owner: null, done: null, closed: null, mayChange: true, preset: 'engineering' };
const FEAT: Pipeline = {
  id: 'feat',
  name: 'Features',
  stages: ['Pitch', 'Spec', 'OK spec', 'Build', 'QA', 'Release'].map((n) => ({ id: n.toLowerCase().replace(' ', '-'), name: n })),
  owner: null,
  manager: null,
  done: { id: 'done', name: 'Done' },
  closed: { id: 'closed', name: 'Closed' },
  mayChange: true,
  preset: 'features',
};
const task = (id: string, number: number, title: string, stage: string, extra: Partial<TaskItem> = {}): TaskItem => ({
  id,
  number,
  title,
  status: 'open',
  pipeline_id: 'feat',
  stage_id: stage,
  owner_id: null,
  labels: [],
  turn: null,
  updated_at: '2030-01-01T00:00:00Z',
  version: 1,
  visibility: 'public',
  ...extra,
});
const seed = (open: TaskItem[], done: TaskItem[] = []) => {
  queryClient.setQueryData(pipelinesQuery.queryKey, [ENG, FEAT]);
  queryClient.setQueryData(keys.tasks.list(listParams('feat', {})), { tasks: open, cursor: 'c1' });
  queryClient.setQueryData(keys.tasks.list(shelfParams('feat', 'done', {})), { tasks: done, cursor: 'c1' });
};

beforeAll(() => {
  queryClient.setDefaultOptions({ queries: { ...queryClient.getDefaultOptions().queries, retry: false } });
});
beforeEach(() => {
  posts = [];
  localStorage.clear();
  queryClient.clear();
  queryClient.setQueryData(['me'], { id: ME, email: '', role: 'person', slug: null });
  queryClient.setQueryData(['directory'], { actors: [], byId: {} });
  queryClient.setQueryData(['tags'], []);
});
afterEach(() => {
  vi.unstubAllGlobals();
  delete document.documentElement.dataset.layout;
});

describe('Roadmap @s2', () => {
  it('hides a refused shared list and offers a retry from Roadmap', async () => {
    const params = listParams('feat', {});
    const row = task('t1', 1, 'Cached feature', 'build');
    const first = { tasks: [row], cursor: 'c1', next_after: 'p2' };
    serve((url) => url.includes('after=p2')
      ? { status: 403, body: { error: { code: 'forbidden', detail: 'No access' } } }
      : { status: 200, body: first });
    seed([row]);
    queryClient.setQueryData(keys.tasks.list(params), first);
    show(<RoadmapPage search={{}} />, '/roadmap');
    expect(await screen.findByRole('link', { name: /Cached feature/ })).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: 'More tasks' }));
    expect(await screen.findByText("Open features didn't load · no access")).toBeTruthy();
    expect(screen.queryByRole('link', { name: /Cached feature/ })).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    expect(await screen.findByRole('link', { name: /Cached feature/ })).toBeTruthy();
  });

  it('hides refused Shipped rows and retries them independently', async () => {
    const shippedFeature = task('t1', 1, 'Import receipts', 'done', { status: 'done' });
    const first = { tasks: [shippedFeature], cursor: 'c1', next_after: 'next', counts: { total: 3 } };
    serve((url) => url.includes('after=next')
      ? { status: 403, body: { error: { code: 'forbidden', detail: 'No access' } } }
      : { status: 200, body: first });
    seed([task('t3', 3, 'Review invoices', 'build')]);
    queryClient.setQueryData(keys.tasks.list(shelfParams('feat', 'done', {})), first);
    show(<RoadmapPage search={{}} />, '/roadmap');

    const shipped = await screen.findByRole('region', { name: 'Shipped' });
    fireEvent.click(within(shipped).getByRole('button', { name: /^Shipped/ }));
    expect(within(shipped).getByRole('link', { name: /Import receipts/ })).toBeTruthy();
    fireEvent.click(within(shipped).getByRole('button', { name: 'More tasks' }));
    expect(await screen.findByText("Shipped features didn't load · no access")).toBeTruthy();
    expect(screen.queryByRole('region', { name: 'Shipped' })).toBeNull();
    expect(screen.getByRole('link', { name: /Review invoices/ })).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    expect(await screen.findByRole('link', { name: /Import receipts/ })).toBeTruthy();
  });

  it('can load the next page of shipped features', async () => {
    serve((url) =>
      url.includes('after=next')
        ? { status: 200, body: { tasks: [task('t2', 2, 'Export receipts', 'done', { status: 'done' })], cursor: 'c2' } }
        : { status: 200, body: {} },
    );
    seed([task('t3', 3, 'Review invoices', 'build')]);
    queryClient.setQueryData(keys.tasks.list(shelfParams('feat', 'done', {})), {
      tasks: [task('t1', 1, 'Import receipts', 'done', { status: 'done' })],
      cursor: 'c1',
      next_after: 'next',
    });
    show(<RoadmapPage search={{}} />, '/roadmap');
    const shipped = await screen.findByRole('region', { name: 'Shipped' });
    fireEvent.click(within(shipped).getByRole('button', { name: 'Shipped' }));
    fireEvent.click(within(shipped).getByRole('button', { name: 'More tasks' }));
    expect(await within(shipped).findByRole('link', { name: /Export receipts/ })).toBeTruthy();
  });

  it('past 12 rows a horizon shows every feature, and the next page of open features comes in as its end nears @3535', async () => {
    watchNear();
    const reads: string[] = [];
    serve((url) => {
      if (!url.includes('after=next')) return { status: 200, body: {} };
      reads.push(url);
      return { status: 200, body: { tasks: [task('n1', 99, 'Feature from the next page', 'build')], cursor: 'c2' } };
    });
    seed([]);
    const open = Array.from({ length: 20 }, (_, i) => task(`b${i}`, i + 1, `Feature ${i + 1}`, 'build'));
    queryClient.setQueryData(keys.tasks.list(listParams('feat', {})), { tasks: open, cursor: 'c1', next_after: 'next' });
    show(<RoadmapPage search={{}} />, '/roadmap');
    await screen.findByText('Feature 20');
    expect(screen.getAllByText(/^Feature \d+$/)).toHaveLength(20);
    expect(screen.queryByRole('button', { name: /^\d+\+? more$|^More tasks$/ })).toBeNull();
    expect(reads).toEqual([]);
    await nearEnd();
    expect(await screen.findByText('Feature from the next page')).toBeTruthy();
    expect(reads).toHaveLength(1);
  });

  it('a stage the first read cut short (fifty a stage) reads its own next features as the end nears @3535', async () => {
    watchNear();
    const reads: string[] = [];
    serve((url) => {
      if (!url.includes('stage=build')) return { status: 200, body: {} };
      reads.push(url);
      return { status: 200, body: { tasks: Array.from({ length: 10 }, (_, i) => task(`c${i}`, 51 + i, `Feature ${51 + i}`, 'build')), cursor: 'c2', next_after: null } };
    });
    seed([]);
    const open = Array.from({ length: 50 }, (_, i) => task(`b${i}`, i + 1, `Feature ${i + 1}`, 'build'));
    queryClient.setQueryData(keys.tasks.list(listParams('feat', {})), { tasks: open, cursor: 'c1', counts: { total: 60, stage: { build: 60 } }, counted: { build: 50 } });
    show(<RoadmapPage search={{}} />, '/roadmap');
    await screen.findByText('Feature 50');
    expect(reads).toEqual([]);
    await nearEnd();
    expect(await screen.findByText('Feature 60')).toBeTruthy();
    expect(screen.getAllByText(/^Feature \d+$/)).toHaveLength(60);
    expect(reads).toHaveLength(1);
  });

  it('shows the Features pipeline as Now, Next and Later, with Shipped drawn shut', async () => {
    serve(() => ({ status: 200, body: {} }));
    seed(
      [
        task('a', 7, 'Share a list by link', 'qa'),
        task('b', 8, 'Bulk orders', 'spec', { turn: { state: 'person', who: ME } as TaskItem['turn'] }),
        task('c', 9, 'Seed box', 'pitch', { visibility: 'private' }),
      ],
      [task('d', 3, 'Gift cards', 'done', { status: 'done' })],
    );
    // the Dot: what Needs you names
    queryClient.setQueryData(['flow'], { count: 1, items: [], task_ids: ['b'] });
    show(<RoadmapPage search={{}} />, '/roadmap');
    const now = await screen.findByRole('region', { name: 'Now' });
    const row = within(now).getByTitle('Share a list by link');
    expect(row.getAttribute('href')).toBe('/tasks/feat/7');
    expect(within(row).getByRole('img', { name: 'QA' })).toBeTruthy();
    expect(within(row).queryByTitle('Not public')).toBeNull();
    const next = screen.getByRole('region', { name: 'Next' });
    expect(within(next).getByTitle('Bulk orders').querySelector('.row-mark .flow, .row-mark [class*="flow"]')).toBeTruthy();
    expect(within(screen.getByRole('region', { name: 'Later' })).getByTitle('Not public')).toBeTruthy();
    // Shipped is drawn shut: its count shows, its rows do not
    const shipped = screen.getByRole('region', { name: 'Shipped' });
    expect(within(shipped).queryByTitle('Gift cards')).toBeNull();
    expect(within(shipped).getByText('1')).toBeTruthy();
  });

  it('a company without a Features pipeline says so, with a way to Tasks', async () => {
    serve(() => ({ status: 200, body: {} }));
    queryClient.setQueryData(pipelinesQuery.queryKey, [ENG]);
    show(<RoadmapPage search={{}} />, '/roadmap');
    expect(await screen.findByText('No Features pipeline')).toBeTruthy();
    expect(screen.getByRole('link', { name: 'Open Tasks' }).getAttribute('href')).toBe('/tasks');
  });

  it('with no features yet, the empty state offers New feature', async () => {
    serve(() => ({ status: 200, body: {} }));
    seed([]);
    show(<RoadmapPage search={{}} />, '/roadmap');
    expect(await screen.findByText('No features yet')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'New feature' })).toBeTruthy();
  });
});

describe('Roadmap head and Shipped, computer and phone', () => {
  const OWNED: Pipeline = { ...FEAT, owner: 'bot:f00d-1', manager: 'bot:f00d-1' };
  // the page's "⋯"; each row has its own
  const pageMore = () => document.querySelector('[data-target="roadmap:more"]') as HTMLElement;
  const seedOwned = () => {
    seed([task('a', 7, 'Share a list by link', 'qa')], [task('d', 3, 'Gift cards', 'done', { status: 'done' })]);
    queryClient.setQueryData(pipelinesQuery.queryKey, [ENG, OWNED]);
    const fern = { id: 'bot:f00d-1', kind: 'agent', name: 'Fern Planner' };
    queryClient.setQueryData(['directory'], { actors: [fern], byId: { [fern.id]: fern } });
  };

  it('a computer draws Shipped once, as its section; the phone line is not there', async () => {
    serve(() => ({ status: 200, body: {} }));
    seedOwned();
    show(<RoadmapPage search={{}} />, '/roadmap');
    expect(await screen.findByRole('region', { name: 'Shipped' })).toBeTruthy();
    expect(screen.queryByRole('link', { name: '1 feature' })).toBeNull();
    // Filter is in the head, not the "⋯"
    expect(screen.getByRole('button', { name: 'Filter' })).toBeTruthy();
    fireEvent.click(pageMore());
    expect(await screen.findByRole('menuitem', { name: 'Open Features' })).toBeTruthy();
    expect(screen.queryByRole('menuitem', { name: 'Filter' })).toBeNull();
  });

  it('a phone folds Shipped to one line, keeps New feature, and moves Filter into the "⋯"', async () => {
    document.documentElement.dataset.layout = 'cards';
    serve(() => ({ status: 200, body: {} }));
    seedOwned();
    show(<RoadmapPage search={{}} />, '/roadmap');
    const line = await screen.findByRole('link', { name: '1 feature' });
    expect(line.getAttribute('href')).toBe('/tasks/feat?view=archived');
    expect(screen.queryByRole('region', { name: 'Shipped' })).toBeNull();
    expect(screen.getByRole('button', { name: 'New feature' }).hasAttribute('data-phone')).toBe(true);
    fireEvent.click(pageMore());
    expect(await screen.findByRole('menuitem', { name: 'Filter' })).toBeTruthy();
  });

  it("a long press on a row offers the row's menu, Requesters first", async () => {
    document.documentElement.dataset.layout = 'cards';
    serve(() => ({ status: 200, body: {} }));
    seedOwned();
    const router = show(<RoadmapPage search={{}} />, '/roadmap');
    fireEvent.contextMenu(await screen.findByTitle('Share a list by link'));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Requesters' }));
    await waitFor(() => expect((router.state.location.search as Record<string, unknown>).requesters).toBe('a'));
  });
});

const person = (id: string, name: string, extra: Partial<Requester> = {}): Requester => ({
  id,
  kind: 'external',
  actor: null,
  name,
  email: '',
  phone: '',
  other: '',
  organization: '',
  note: '',
  source: 'manual',
  important: 0,
  created_at: '2030-01-01T00:00:00Z',
  ...extra,
});
const seedRequesters = (rows: Requester[]) =>
  queryClient.setQueryData(['requesters', 't1'], { pages: [{ requesters: rows, next_offset: null, my_requester_id: null }], pageParams: [0] });

describe('Requesters @s36', () => {
  it('reads every page: the next one comes on More requesters, after the first', async () => {
    const asked: string[] = [];
    serve((url) => {
      asked.push(url);
      return url.includes('offset=100')
        ? { status: 200, body: { requesters: [person('r2', 'Sam Sample')], next_offset: null, my_requester_id: null } }
        : { status: 200, body: { requesters: [person('r1', 'Ada Example')], next_offset: 100, my_requester_id: null } };
    });
    show(<RequestersDialog task="t1" title="Bulk orders" onClose={() => {}} />, '/roadmap?requesters=t1');
    expect(await screen.findByTitle('Ada Example')).toBeTruthy();
    expect(screen.queryByTitle('Sam Sample')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'More requesters' }));
    expect(await screen.findByTitle('Sam Sample')).toBeTruthy();
    expect(screen.getByTitle('Ada Example')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'More requesters' })).toBeNull();
    expect(asked).toEqual(['/api/v2/tasks/t1/requesters?limit=100', '/api/v2/tasks/t1/requesters?limit=100&offset=100']);
  });

  it('adds someone outside the team; the answer\'s removal token is never kept or shown', async () => {
    const rows = [person('r1', 'Ada Example', { important: 1, organization: 'Example Co' })];
    serve((url, method) => {
      if (method === 'POST') return { status: 200, body: { id: 'r2', requester_token: 'tok-made-up' } };
      if (url.includes('/requesters')) return { status: 200, body: { requesters: [...rows, person('r2', 'Sam Sample')], next_offset: null, my_requester_id: null } };
      return { status: 200, body: {} };
    });
    seedRequesters(rows);
    show(<RequestersDialog task="t1" title="Bulk orders" onClose={() => {}} />, '/roadmap?requesters=t1');
    expect(await screen.findByText('Important, Example Co')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Add requester' }));
    fireEvent.change(screen.getByLabelText('Name'), { target: { value: 'Sam Sample' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    expect(await screen.findByTitle('Sam Sample')).toBeTruthy();
    expect(posts[0]).toMatchObject({ url: '/api/v2/tasks/t1/requesters', body: { name: 'Sam Sample', important: false } });
    expect(JSON.stringify(queryClient.getQueryCache().getAll().map((q) => q.state.data))).not.toContain('tok-made-up');
    expect(screen.queryByText('tok-made-up')).toBeNull();
  });

  it('a removal waits for the server, and the reason shows when it refuses', async () => {
    let refuse: (() => void) | undefined;
    serve((_url, method) => {
      if (method === 'POST') return new Promise<Reply>((r) => (refuse = () => r({ status: 403, body: { error: { code: 'forbidden', detail: 'Only the owner can do that' } } })));
      return { status: 200, body: { requesters: [person('r1', 'Ada Example')], next_offset: null, my_requester_id: null } };
    });
    seedRequesters([person('r1', 'Ada Example')]);
    show(<RequestersDialog task="t1" title="Bulk orders" onClose={() => {}} />, '/roadmap?requesters=t1');
    fireEvent.click(await screen.findByRole('button', { name: 'Edit Ada Example' }));
    fireEvent.click(screen.getByRole('button', { name: 'Remove' }));
    await waitFor(() => expect(refuse).toBeDefined());
    expect(screen.getByTitle('Ada Example')).toBeTruthy();
    refuse?.();
    expect(await screen.findByText('Only the owner can do that')).toBeTruthy();
    expect(await screen.findByTitle('Ada Example')).toBeTruthy();
  });

  it("changes an outside requester's details in place; who they are is fixed once added", async () => {
    serve((_url, method) => (method === 'POST' ? { status: 200, body: {} } : { status: 200, body: { requesters: [person('r1', 'Ada Example')], next_offset: null, my_requester_id: null } }));
    seedRequesters([person('r1', 'Ada Example', { email: 'ada@example.com' })]);
    show(<RequestersDialog task="t1" title="Bulk orders" onClose={() => {}} />, '/roadmap?requesters=t1');
    fireEvent.click(await screen.findByRole('button', { name: 'Edit Ada Example' }));
    expect(screen.getByRole('dialog', { name: 'Edit requester' })).toBeTruthy();
    expect((screen.getByLabelText('Email') as HTMLInputElement).value).toBe('ada@example.com');
    fireEvent.change(screen.getByLabelText('Organization'), { target: { value: 'Example Co' } });
    fireEvent.click(screen.getByRole('checkbox', { name: 'Important' }));
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    // back on the list at once, the change shown before the server answers
    expect(await screen.findByText('Important, Example Co')).toBeTruthy();
    await waitFor(() => expect(posts).toHaveLength(1));
    expect(posts[0]).toMatchObject({ url: '/api/v2/tasks/t1/requesters/r1', body: { name: 'Ada Example', email: 'ada@example.com', organization: 'Example Co', important: true, source: 'manual' } });
  });

  it('a teammate requester has no contact fields or source to fill', async () => {
    serve(() => ({ status: 200, body: {} }));
    const ana = { id: 'human:ana', kind: 'person', name: 'Ana Ruiz' };
    queryClient.setQueryData(['directory'], { actors: [ana], byId: { [ana.id]: ana } });
    seedRequesters([person('r2', '', { kind: 'teammate', actor: 'human:ana' })]);
    show(<RequestersDialog task="t1" title="Bulk orders" onClose={() => {}} />, '/roadmap?requesters=t1');
    fireEvent.click(await screen.findByRole('button', { name: 'Edit Ana Ruiz' }));
    expect(screen.queryByLabelText('Email')).toBeNull();
    expect(screen.queryByLabelText('Source')).toBeNull();
    expect(screen.getByLabelText('Organization')).toBeTruthy();
  });
});
