import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRoute, createRouter, Outlet, RouterProvider } from '@tanstack/react-router';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { queryClient, type Actor } from '@/data';
import { AlignmentPage } from './AlignmentPage';
import { alignmentSearch } from './routing';

vi.mock('@/tico/dot', () => ({ Dot: () => <span className="dot" />, dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null } }));

/* Alignment on its reads: the company's goals over the chart, My team by default, each goal's dot and title changed in
   place, the cadence tag, and an update opened beside its author. Made-up teammates at Acme only. */

type Reply = { status: number; body: unknown };
const ok = (body: unknown): Reply => ({ status: 200, body });
const posts: { path: string; body: unknown }[] = [];

const actor = (id: string, kind: 'person' | 'agent', name: string, reportsTo?: string, slug?: string): Actor => ({ id, kind, name, ...(reportsTo && { reportsTo }), ...(slug && { slug }) });
const ACTORS = [
  actor('human:ana', 'person', 'Ana'),
  actor('human:bo', 'person', 'Bo', 'human:ana'),
  actor('human:cy', 'person', 'Cy', 'human:ana'),
  actor('human:dev', 'person', 'Dev', 'human:bo'),
  actor('bot:ops', 'agent', 'Ops', 'human:bo', 'ops'),
];
const goal = (id: string, owner: string, title: string, more: Record<string, unknown> = {}) => ({
  id,
  title,
  owner_id: owner,
  parent_id: null,
  rank: null,
  status: null,
  created_at: '2026-11-01T00:00:00Z',
  kpis: [],
  open_tasks: 0,
  may_edit: true,
  ...more,
});
const TREE = {
  goals: [
    goal('g0', 'company', 'Reach 1,000 Acme customers', { may_edit: false, status: 'green' }),
    goal('g1', 'human:bo', 'Answer every lead in a day', { rank: 1, status: 'green', checkin: { id: 'c1', goal_id: 'g1', created_at: '2026-12-01T00:00:00Z', author: 'human:bo', sender_id: 'human:bo', body: 'Two leads waited', signal: 'at_risk' } }),
    goal('g2', 'human:bo', 'Close the books by the 5th', { rank: 2 }),
    goal('g3', 'bot:ops', 'Send every invoice on time', { status: 'red' }),
    goal('g4', 'human:cy', 'Hire two cooks', { may_edit: false }),
  ],
  owners: {},
  unaligned: {},
  other_kpis: [],
  proposals: [],
};
const U1 = { id: 'u1', bot: 'ops', kind: 'daily', created_at: '2026-12-02T09:00:00Z', headline: 'Invoices sent', body: 'Invoices sent\n\nAll twelve went out.', read: false, archived: false, slides: { done: 'Twelve invoices', focus: 'Reminders', blockers: '' } };
const U0 = { id: 'u0', bot: 'ops', kind: 'daily', created_at: '2026-12-01T09:00:00Z', headline: 'Ledger checked', body: 'Ledger checked', read: true, archived: true };
let needs: unknown[] = [];
/** What the server holds now: a colour or cadence sent is what the next read gives back. */
let tree = structuredClone(TREE);
let every = 7;

function serve() {
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    const u = new URL(String(url), 'http://x');
    const path = u.pathname.replace('/api/v2', '');
    if ((init?.method ?? 'GET') === 'POST') {
      const body = JSON.parse(String(init?.body ?? '{}')) as Record<string, unknown>;
      posts.push({ path, body });
      const colour = /^\/goals\/([^/]+)\/status$/.exec(path);
      if (colour) tree = { ...tree, goals: tree.goals.map((g) => (g.id === colour[1] ? { ...g, status: body.status as never } : g)) };
      if (path === '/bots/ops/updates') every = body.every_days as number;
      return new Response('{}', { status: 200, headers: { 'Content-Type': 'application/json' } });
    }
    const r: Reply =
      path === '/goals/tree'
        ? ok(tree)
        : path === '/goals/needs-you'
          ? ok({ items: needs })
          : path === '/updates' && u.searchParams.get('bot')
            ? ok({ updates: [U1, U0], unread: 1 })
            : path === '/updates'
              ? ok({ updates: [U1], unread: 1, next_before: null, cadence: { ops: { every_days: every, may_edit: true } } })
              : path === '/updates/u1'
                ? ok({ update: U1, thread: [] })
                : { status: 404, body: {} };
    return new Response(JSON.stringify(r.body), { status: r.status, headers: { 'Content-Type': 'application/json' } });
  });
}

function show(at = '/alignment') {
  const root = createRootRoute({ component: Outlet });
  const page = createRoute({ getParentRoute: () => root, path: '/alignment', validateSearch: alignmentSearch, component: () => <AlignmentPage search={page.useSearch()} /> });
  const growth = createRoute({ getParentRoute: () => root, path: '/company/growth', component: () => <p>Growth</p> });
  const router = createRouter({ routeTree: root.addChildren([page, growth]), history: createMemoryHistory({ initialEntries: [at] }) });
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  return router;
}
const row = (name: string) => screen.getByText(name, { selector: '.al-name' }).closest<HTMLElement>('.al-row')!;
const strip = () => screen.getByRole('region', { name: 'Company goals' });
const named = () => screen.getAllByText(/^(Ana|Bo|Cy|Dev|Ops)$/, { selector: '.al-name' }).map((e) => e.textContent);

beforeAll(() => queryClient.setDefaultOptions({ queries: { ...queryClient.getDefaultOptions().queries, retry: false } }));
beforeEach(() => {
  queryClient.clear();
  posts.length = 0;
  needs = [];
  tree = structuredClone(TREE);
  every = 7;
  queryClient.setQueryData(['me'], { id: 'human:bo', email: '', role: 'person', slug: null });
  const byId: Record<string, Actor> = {};
  for (const a of ACTORS) Object.assign(byId, { [a.id]: a, ...(a.slug && { [a.slug]: a }) });
  queryClient.setQueryData(['directory'], { actors: ACTORS, byId });
  serve();
});
afterEach(() => vi.unstubAllGlobals());

describe('Alignment', () => {
  it('shows the company’s goals over My team: each teammate’s goals, cadence and newest update, with no tabs or scorecard', async () => {
    show();
    expect(within(await screen.findByRole('region', { name: 'Company goals' })).getByText('Reach 1,000 Acme customers')).toBeTruthy();
    // My team: the viewer and everyone under them; Ana and Cy are outside it.
    await screen.findByText('Ops', { selector: '.al-name' });
    expect(named()).toEqual(['Bo', 'Dev', 'Ops']);
    expect(within(row('Bo')).getByText('No update yet')).toBeTruthy();
    expect(await within(row('Ops')).findByText('Invoices sent')).toBeTruthy();
    expect(within(row('Ops')).getByRole('button', { name: /Writes every 7 days/ }).textContent).toBe('7-day');
    expect(within(row('Ops')).getByRole('img', { name: 'Unread' })).toBeTruthy();
    expect(screen.queryByRole('tab')).toBeNull();
    // A company goal is not the viewer's to change: its dot and title stay still.
    expect((within(strip()).getByRole('button', { name: 'Green' }) as HTMLButtonElement).disabled).toBe(true);
  });

  it('All shows everyone; Yellow & red keeps those with such a goal and their managers', async () => {
    const router = show();
    await screen.findByText('Ops', { selector: '.al-name' });
    fireEvent.click(within(screen.getByRole('group', { name: 'Whose goals' })).getByRole('button', { name: 'All' }));
    await waitFor(() => expect(router.state.location.search).toEqual({ scope: 'all' }));
    expect(named()).toEqual(['Ana', 'Bo', 'Dev', 'Ops', 'Cy']);
    fireEvent.click(screen.getByRole('button', { name: /Yellow & red/ }));
    await waitFor(() => expect(router.state.location.search).toEqual({ scope: 'all', status: 'at_risk' }));
    expect(named()).toEqual(['Ana', 'Bo', 'Ops']);
    expect(row('Ana').classList.contains('is-context')).toBe(true);
  });

  it('a tap on a dot makes it the next colour at once and sends it with an empty note', async () => {
    show();
    const bo = await waitFor(() => row('Bo'));
    fireEvent.click(within(bo).getByRole('button', { name: 'Green, make it yellow' }));
    expect(await within(row('Bo')).findByRole('button', { name: 'Yellow, make it red' })).toBeTruthy();
    await waitFor(() => expect(posts).toContainEqual({ path: '/goals/g1/status', body: { status: 'yellow', note: '' } }));
  });

  it('renames a goal in place: Enter saves, Escape puts it back', async () => {
    show();
    const bo = await waitFor(() => row('Bo'));
    fireEvent.click(within(bo).getByRole('button', { name: 'Close the books by the 5th' }));
    const box = within(bo).getByRole('textbox', { name: 'Goal' });
    fireEvent.change(box, { target: { value: 'Close the books by the 3rd' } });
    fireEvent.keyDown(box, { key: 'Escape' });
    expect(within(bo).getByRole('button', { name: 'Close the books by the 5th' })).toBeTruthy();
    fireEvent.click(within(bo).getByRole('button', { name: 'Close the books by the 5th' }));
    const again = within(bo).getByRole('textbox', { name: 'Goal' });
    fireEvent.change(again, { target: { value: 'Close the books by the 3rd' } });
    fireEvent.keyDown(again, { key: 'Enter' });
    await waitFor(() => expect(posts).toEqual([{ path: '/goals/g2', body: { title: 'Close the books by the 3rd' } }]));
  });

  it('adds a goal for a teammate, and moves one down its list with Alt+ArrowDown', async () => {
    show();
    const dev = await waitFor(() => row('Dev'));
    fireEvent.click(within(dev).getByRole('button', { name: '+ Add goal' }));
    const box = within(dev).getByRole('textbox', { name: 'New goal' });
    fireEvent.change(box, { target: { value: 'Fix the oven' } });
    fireEvent.keyDown(box, { key: 'Enter' });
    await waitFor(() => expect(posts).toContainEqual({ path: '/goals', body: expect.objectContaining({ title: 'Fix the oven', owner: 'human:dev' }) }));
    posts.length = 0;
    const first = row('Bo').querySelector<HTMLElement>('[data-goal="g1"]')!;
    fireEvent.keyDown(first, { key: 'ArrowDown', altKey: true });
    await waitFor(() =>
      expect(posts).toEqual([
        { path: '/goals/g2', body: { rank: 1 } },
        { path: '/goals/g1', body: { rank: 2 } },
      ]),
    );
  });

  it('changes an agent’s cadence from its tag', async () => {
    show();
    const ops = await waitFor(() => row('Ops'));
    fireEvent.click(await within(ops).findByRole('button', { name: /Writes every 7 days/ }));
    fireEvent.click(await screen.findByRole('menuitem', { name: '14-day' }));
    await waitFor(() => expect(posts).toContainEqual({ path: '/bots/ops/updates', body: { every_days: 14 } }));
    expect(await within(row('Ops')).findByRole('button', { name: /Writes every 14 days/ })).toBeTruthy();
  });

  it('opens an update beside its author: the whole update, check-ins, past updates; reading it marks it read; Escape closes', async () => {
    const router = show('/alignment?scope=all');
    const ops = await waitFor(() => row('Ops'));
    fireEvent.click(await within(ops).findByRole('button', { name: /Invoices sent/ }));
    await waitFor(() => expect(router.state.location.search).toEqual({ scope: 'all', open: 'u1' }));
    const panel = await screen.findByRole('complementary', { name: 'Invoices sent' });
    expect(within(panel).getByText('All twelve went out.')).toBeTruthy();
    expect(within(panel).getByText('Twelve invoices')).toBeTruthy();
    expect(within(panel).getByText('7-day')).toBeTruthy();
    expect(await within(panel).findByText('Ledger checked')).toBeTruthy();
    await waitFor(() => expect(posts).toContainEqual({ path: '/updates/read', body: expect.objectContaining({ ids: ['u1'] }) }));
    act(() => void fireEvent.keyDown(panel, { key: 'Escape' }));
    await waitFor(() => expect(router.state.location.search).toEqual({ scope: 'all' }));
  });

  it('has no Proposals button while nothing waits', async () => {
    show();
    await screen.findByText('Bo', { selector: '.al-name' });
    expect(screen.queryByRole('button', { name: /Proposals/ })).toBeNull();
  });
});

describe('Alignment proposals', () => {
  it('opens what waits beside the chart, a stale KPI linking to its Growth panel', async () => {
    needs = [{ id: 'n1', kind: 'kpi_stale', title: 'KPIs to read', kpis: [{ kpi_id: 'k1', kpi_name: 'Weekly signups', reason: 'No reading in 14 days' }] }];
    const router = show();
    fireEvent.click(await screen.findByRole('button', { name: /Proposals/ }));
    await waitFor(() => expect(router.state.location.search).toEqual({ panel: 'proposals' }));
    const panel = await screen.findByRole('complementary', { name: /Proposals/ });
    expect(within(panel).getByText('Weekly signups').closest('a')?.getAttribute('href')).toBe('/company/growth?panel=kpi%3Ak1');
  });
});
