import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRoute, createRouter, Outlet, RouterProvider } from '@tanstack/react-router';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { queryClient, type Actor } from '@/data';
import { goalsTreeQuery } from '@/features/company/exports';
import { closeKeyboard } from '@/lib/keyboard';
import { AlignmentPage } from './AlignmentPage';
import { takesGoal } from './parts';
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
    // Bo sits above Ops: he may hand its goal on
    goal('g3', 'bot:ops', 'Send every invoice on time', { status: 'red', may_move: true }),
    goal('g4', 'human:cy', 'Hire two cooks', { may_edit: false }),
  ],
  owners: {},
  unaligned: {},
  other_kpis: [],
  proposals: [],
};
const U1 = { id: 'u1', bot: 'ops', kind: 'daily', created_at: '2026-12-02T09:00:00Z', headline: 'Invoices sent', body: 'Invoices sent\n\nAll twelve went out.', archived: false, slides: { done: 'Twelve invoices', focus: 'Reminders', blockers: '' } };
const U0 = { id: 'u0', bot: 'ops', kind: 'daily', created_at: '2026-12-01T09:00:00Z', headline: 'Ledger checked', body: 'Ledger checked', archived: true };
let needs: unknown[] = [];
let planPages: unknown[] = [];
let libraryPages: unknown[] = [];
/** What the server holds now: a colour or cadence sent is what the next read gives back. */
let tree = structuredClone(TREE);
let every = 168;
/** The updates as the server holds them now: an archive sent is what the next read gives back. */
let held: Record<string, typeof U1> = {};

function serve() {
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    const u = new URL(String(url), 'http://x');
    const path = u.pathname.replace('/api/v2', '');
    if ((init?.method ?? 'GET') === 'POST') {
      const body = JSON.parse(String(init?.body ?? '{}')) as Record<string, unknown>;
      posts.push({ path, body });
      const colour = /^\/goals\/([^/]+)\/status$/.exec(path);
      if (colour) tree = { ...tree, goals: tree.goals.map((g) => (g.id === colour[1] ? { ...g, status: body.status as never } : g)) };
      if (path === '/bots/ops/updates') every = body.every_hours as number;
      for (const id of (body.ids as string[] | undefined) ?? []) {
        if (path === '/updates/archive' && held[id]) held[id] = { ...held[id], archived: body.archived as boolean };
      }
      return new Response('{}', { status: 200, headers: { 'Content-Type': 'application/json' } });
    }
    const r: Reply =
      path === '/goals/tree'
        ? ok(tree)
        : path === '/goals/needs-you'
          ? ok({ items: needs })
          : path === '/pages'
            ? ok({ pages: u.searchParams.get('role') === 'plan' ? planPages : libraryPages })
            : path === '/updates' && u.searchParams.get('bot')
            ? ok({ updates: [held.u1, U0] })
            : path === '/updates'
              ? ok({ updates: [held.u1].filter((x) => !x!.archived), next_before: null, cadence: { ops: { every_hours: every, may_edit: true } } })
              : path === '/updates/u1'
                ? ok({ update: held.u1 })
                : { status: 404, body: {} };
    return new Response(JSON.stringify(r.body), { status: r.status, headers: { 'Content-Type': 'application/json' } });
  });
}

async function show(at = '/alignment') {
  // The goals, read before the page draws: the page waits on them, and React holds back what shows once a wait ends
  // for 300ms after its fallback.
  await queryClient.prefetchQuery(goalsTreeQuery);
  const root = createRootRoute({ component: Outlet });
  const page = createRoute({ getParentRoute: () => root, path: '/alignment', validateSearch: alignmentSearch, component: () => <AlignmentPage search={page.useSearch()} /> });
  const growth = createRoute({ getParentRoute: () => root, path: '/company/strategy', component: () => <p>Growth</p> });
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

beforeAll(() => {
  queryClient.setDefaultOptions({ queries: { ...queryClient.getDefaultOptions().queries, retry: false } });
  // jsdom draws nothing, so it has no scrollIntoView: a goal the address names is brought into view with it
  Element.prototype.scrollIntoView ??= () => {};
});
beforeEach(() => {
  queryClient.clear();
  posts.length = 0;
  needs = [];
  planPages = [];
  libraryPages = [];
  tree = structuredClone(TREE);
  every = 168;
  held = { u1: { ...U1 } };
  queryClient.setQueryData(['me'], { id: 'human:bo', email: '', role: 'person', slug: null });
  const byId: Record<string, Actor> = {};
  for (const a of ACTORS) Object.assign(byId, { [a.id]: a, ...(a.slug && { [a.slug]: a }) });
  queryClient.setQueryData(['directory'], { actors: ACTORS, byId });
  serve();
});
afterEach(() => vi.unstubAllGlobals());

describe('Alignment', () => {
  it('shows the company’s goals over My team: each teammate’s goals, cadence and newest update, with no tabs or scorecard', async () => {
    await show();
    expect(within(await screen.findByRole('region', { name: 'Company goals' })).getByText('Reach 1,000 Acme customers')).toBeTruthy();
    // My team: the viewer and everyone under them; Ana and Cy are outside it.
    await screen.findByText('Ops', { selector: '.al-name' });
    expect(named()).toEqual(['Bo', 'Dev', 'Ops']);
    // A person writes no update: their row has no update or cadence.
    expect(within(row('Bo')).queryByText('No update yet')).toBeNull();
    expect(await within(row('Ops')).findByText('Invoices sent')).toBeTruthy();
    expect(within(row('Ops')).getByRole('button', { name: /Writes every 7 days/ }).textContent).toBe('7-day');
    expect(screen.queryByRole('tab')).toBeNull();
    // A company goal is not the viewer's to change: its dot and title stay still.
    expect((within(strip()).getByRole('button', { name: 'Green' }) as HTMLButtonElement).disabled).toBe(true);
  });

  it('All shows everyone; Yellow & red keeps those with such a goal and their managers', async () => {
    const router = await show();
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
    await show();
    const bo = await waitFor(() => row('Bo'));
    fireEvent.click(within(bo).getByRole('button', { name: 'Green, make it yellow' }));
    expect(await within(row('Bo')).findByRole('button', { name: 'Yellow, make it red' })).toBeTruthy();
    await waitFor(() => expect(posts).toContainEqual({ path: '/goals/g1/status', body: { status: 'yellow', note: '' } }));
  });

  it('renames a goal in place: Enter saves, Escape puts it back', async () => {
    await show();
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
    await show();
    const dev = await waitFor(() => row('Dev'));
    fireEvent.click(within(dev).getByRole('button', { name: '+ Add goal' }));
    const box = within(dev).getByRole('textbox', { name: 'New goal' });
    fireEvent.change(box, { target: { value: 'Fix the oven' } });
    fireEvent.keyDown(box, { key: 'Enter' });
    await waitFor(() => expect(posts).toContainEqual({ path: '/goals', body: expect.objectContaining({ title: 'Fix the oven', owner: 'human:dev' }) }));
    posts.length = 0;
    const first = row('Bo').querySelector<HTMLElement>('[data-goal="g1"]')!;
    fireEvent.keyDown(first, { key: 'ArrowDown', altKey: true });
    // one write: the server takes the whole order or none of it
    await waitFor(() => expect(posts).toEqual([{ path: '/goals/g1', body: { order: ['g2', 'g1'] } }]));
  });

  it('offers a drop only on a list the viewer may put in order, another owner’s only for a goal they may hand on', async () => {
    await show('/alignment?scope=all');
    const ops = await waitFor(() => row('Ops'));
    const theirs = ops.querySelector<HTMLElement>('[data-goal="g3"]')!;
    const mine = row('Bo').querySelector<HTMLElement>('[data-goal="g1"]')!;
    const list = (name: string) => row(name).querySelector('.al-goals')!;
    expect(takesGoal(list('Dev'), theirs)).toBe(true);
    expect(takesGoal(mine, theirs)).toBe(true); // before Bo's own goal
    expect(takesGoal(list('Cy'), theirs)).toBe(false); // Cy is not under Bo: the server would refuse her new order
    expect(takesGoal(list('Ana'), theirs)).toBe(false);
    expect(takesGoal(strip().querySelector('.al-goals')!, theirs)).toBe(false); // the company's is its owner's
    expect(takesGoal(list('Bo'), mine)).toBe(true); // a new place in its own list
    expect(takesGoal(list('Dev'), mine)).toBe(false); // Bo may not hand his own goal on
  });

  it('hands a goal on from ⋯ Move to, to the lists the viewer may put in order, last in its new list', async () => {
    await show();
    const ops = await waitFor(() => row('Ops'));
    fireEvent.click(within(ops).getByRole('button', { name: 'More for Send every invoice on time' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Move to' }));
    const dev = await screen.findByRole('menuitem', { name: 'Dev' });
    expect(screen.getByRole('menuitem', { name: 'Bo' })).toBeTruthy();
    for (const no of ['Ops', 'Cy', 'Ana', 'Company']) expect(screen.queryByRole('menuitem', { name: no })).toBeNull();
    fireEvent.click(dev);
    await waitFor(() => expect(posts).toEqual([{ path: '/goals/g3', body: { owner: 'human:dev', order: ['g3'] } }]));
    // a goal the viewer may not hand on has no Move to
    fireEvent.click(within(row('Bo')).getByRole('button', { name: 'More for Answer every lead in a day' }));
    await screen.findByRole('menuitem', { name: 'Mark done' });
    expect(screen.queryByRole('menuitem', { name: 'Move to' })).toBeNull();
  });

  it('closing the iPhone keyboard with a drag saves nothing and keeps the draft, new goal or edited title', async () => {
    await show();
    const dev = await waitFor(() => row('Dev'));
    fireEvent.click(within(dev).getByRole('button', { name: '+ Add goal' }));
    const box = within(dev).getByRole<HTMLInputElement>('textbox', { name: 'New goal' });
    fireEvent.change(box, { target: { value: 'Fix the oven' } });
    act(() => closeKeyboard());
    expect(document.activeElement).not.toBe(box);
    expect(within(row('Dev')).getByRole<HTMLInputElement>('textbox', { name: 'New goal' }).value).toBe('Fix the oven');
    const bo = row('Bo');
    fireEvent.click(within(bo).getByRole('button', { name: 'Close the books by the 5th' }));
    const title = within(bo).getByRole<HTMLInputElement>('textbox', { name: 'Goal' });
    fireEvent.change(title, { target: { value: 'Close the books by the 3rd' } });
    act(() => closeKeyboard());
    expect(within(row('Bo')).getByRole<HTMLInputElement>('textbox', { name: 'Goal' }).value).toBe('Close the books by the 3rd');
    // the field's own save still works, and it is the only write: neither drag saved the new goal or the title
    const again = within(row('Bo')).getByRole<HTMLInputElement>('textbox', { name: 'Goal' });
    act(() => again.focus());
    fireEvent.keyDown(again, { key: 'Enter' });
    await waitFor(() => expect(posts).toEqual([{ path: '/goals/g2', body: { title: 'Close the books by the 3rd' } }]));
  });

  it('a new goal the iPhone keyboard’s drag left unsaved is saved when the page is left, not lost', async () => {
    await show();
    const dev = await waitFor(() => row('Dev'));
    fireEvent.click(within(dev).getByRole('button', { name: '+ Add goal' }));
    fireEvent.change(within(dev).getByRole('textbox', { name: 'New goal' }), { target: { value: 'Fix the oven' } });
    act(() => closeKeyboard());
    expect(posts).toEqual([]);
    cleanup();
    await waitFor(() => expect(posts).toContainEqual({ path: '/goals', body: expect.objectContaining({ title: 'Fix the oven', owner: 'human:dev' }) }));
  });

  it('a goal the iPhone keyboard’s drag left unsaved is saved when a filter hides its row, as leaving the field does', async () => {
    const router = await show();
    const dev = await waitFor(() => row('Dev'));
    fireEvent.click(within(dev).getByRole('button', { name: '+ Add goal' }));
    fireEvent.change(within(dev).getByRole('textbox', { name: 'New goal' }), { target: { value: 'Fix the oven' } });
    act(() => closeKeyboard());
    expect(posts).toEqual([]);
    // Yellow & red leaves Dev (no goal in trouble) off the chart: the held goal is saved once, not dropped
    fireEvent.click(screen.getByRole('button', { name: /Yellow & red/ }));
    await waitFor(() => expect(router.state.location.search).toMatchObject({ status: 'at_risk' }));
    expect(named()).not.toContain('Dev');
    await waitFor(() => expect(posts).toEqual([{ path: '/goals', body: expect.objectContaining({ title: 'Fix the oven', owner: 'human:dev' }) }]));
  });

  it('hands the focus back to the title after Enter or Escape', async () => {
    await show();
    const bo = await waitFor(() => row('Bo'));
    const title = (name: string | RegExp) => within(row('Bo')).getByRole('button', { name });
    fireEvent.click(title('Close the books by the 5th'));
    fireEvent.keyDown(within(bo).getByRole('textbox', { name: 'Goal' }), { key: 'Escape' });
    await waitFor(() => expect(document.activeElement).toBe(title('Close the books by the 5th')));
    fireEvent.click(title('Close the books by the 5th'));
    const box = within(bo).getByRole('textbox', { name: 'Goal' });
    fireEvent.change(box, { target: { value: 'Close the books by the 3rd' } });
    fireEvent.keyDown(box, { key: 'Enter' });
    await waitFor(() => expect(document.activeElement).toBe(title(/^Close the books by the/)));
  });

  it('a goal named outside My team shows All; My team lets it go, and stays', async () => {
    const router = await show('/alignment?goal=g4');
    await screen.findByText('Cy', { selector: '.al-name' });
    expect(named()).toEqual(['Ana', 'Bo', 'Dev', 'Ops', 'Cy']);
    fireEvent.click(within(screen.getByRole('group', { name: 'Whose goals' })).getByRole('button', { name: 'My team' }));
    await waitFor(() => expect(router.state.location.search).toEqual({}));
    expect(named()).toEqual(['Bo', 'Dev', 'Ops']);
  });

  it('archiving the open update says so at once; an author with no update out of the archive keeps a way to theirs', async () => {
    const router = await show('/alignment?open=u1');
    const panel = await screen.findByRole('complementary', { name: 'Invoices sent' });
    fireEvent.click(within(panel).getByRole('button', { name: 'Archive' }));
    expect(await within(panel).findByRole('button', { name: 'Move back' })).toBeTruthy();
    await waitFor(() => expect(posts).toContainEqual({ path: '/updates/archive', body: { ids: ['u1'], archived: true } }));
    // Ops's newest is archived now: its "No update yet" opens its past updates, the archived ones too
    fireEvent.click(await within(row('Ops')).findByRole('button', { name: 'Past updates from Ops' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Ledger checked' }));
    await waitFor(() => expect(router.state.location.search).toEqual({ open: 'u0' }));
  });

  it('changes an agent’s cadence from its tag', async () => {
    await show();
    const ops = await waitFor(() => row('Ops'));
    fireEvent.click(await within(ops).findByRole('button', { name: /Writes every 7 days/ }));
    fireEvent.click(await screen.findByRole('menuitem', { name: '4-hour' }));
    await waitFor(() => expect(posts).toContainEqual({ path: '/bots/ops/updates', body: { every_hours: 4 } }));
    expect(await within(row('Ops')).findByRole('button', { name: /Writes every 4 hours/ })).toBeTruthy();
  });

  it('opens an update beside its author: the whole update, check-ins, past updates; Escape closes', async () => {
    const router = await show('/alignment?scope=all');
    const ops = await waitFor(() => row('Ops'));
    fireEvent.click(await within(ops).findByRole('button', { name: /Invoices sent/ }));
    await waitFor(() => expect(router.state.location.search).toEqual({ scope: 'all', open: 'u1' }));
    const panel = await screen.findByRole('complementary', { name: 'Invoices sent' });
    expect(within(panel).getByText('All twelve went out.')).toBeTruthy();
    expect(within(panel).getByText('Twelve invoices')).toBeTruthy();
    expect(within(panel).getByText('7-day')).toBeTruthy();
    expect(await within(panel).findByText('Ledger checked')).toBeTruthy();
    expect(posts.some((p) => p.path === '/updates/read')).toBe(false);
    act(() => void fireEvent.keyDown(panel, { key: 'Escape' }));
    await waitFor(() => expect(router.state.location.search).toEqual({ scope: 'all' }));
  });

  it('has no Proposals button while nothing waits', async () => {
    await show();
    await screen.findByText('Bo', { selector: '.al-name' });
    expect(screen.queryByRole('button', { name: /Proposals/ })).toBeNull();
  });

  it('shows linked Plan chips pointing straight to Library Pages and + Plan for linking', async () => {
    planPages = [
      { file_id: 'f-co', title: 'Q4 Company Plan', links: [{ target: 'company:company', role: 'plan' }] },
      { file_id: 'f-ops', title: 'Ops Delivery Plan', links: [{ target: 'bot:ops', role: 'plan' }] },
    ];
    libraryPages = [
      { file_id: 'f-bo', title: 'Bo Q4 Plan', links: [] },
    ];
    await show();
    await screen.findByText('Bo', { selector: '.al-name' });
    const companyChip = await within(strip()).findByRole('link', { name: 'Q4 Company Plan' });
    expect(companyChip.getAttribute('href')).toBe('/library/pages?file=f-co');
    const opsChip = await within(row('Ops')).findByRole('link', { name: 'Ops Delivery Plan' });
    expect(opsChip.getAttribute('href')).toBe('/library/pages?file=f-ops');
    // Bo has no plan yet -> clicking + Plan lists available pages and links the chosen one
    const addBtn = within(row('Bo')).getByRole('button', { name: /\+ Plan|Link plan/ });
    fireEvent.click(addBtn);
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Bo Q4 Plan' }));
    await waitFor(() =>
      expect(posts).toContainEqual({ path: '/pages/f-bo/links', body: { target: 'human:bo', role: 'plan' } }),
    );
  });
});

describe('Alignment proposals', () => {
  it('an update opened beside the chart takes the proposals’ place; Escape on it closes the update first', async () => {
    needs = [{ id: 'n1', kind: 'kpi_stale', title: 'KPIs to read', kpis: [{ kpi_id: 'k1', kpi_name: 'Weekly signups' }] }];
    const router = await show('/alignment?panel=proposals&open=u1');
    const update = await screen.findByRole('complementary', { name: 'Invoices sent' });
    act(() => void fireEvent.keyDown(update, { key: 'Escape' }));
    await waitFor(() => expect(router.state.location.search).toEqual({ panel: 'proposals' }));
    expect(await screen.findByRole('complementary', { name: /Proposals/ })).toBeTruthy();
    fireEvent.click(await within(row('Ops')).findByRole('button', { name: /Invoices sent/ }));
    await waitFor(() => expect(router.state.location.search).toEqual({ open: 'u1' }));
  });

  it('opens what waits beside the chart, a stale KPI linking to its Growth panel', async () => {
    needs = [{ id: 'n1', kind: 'kpi_stale', title: 'KPIs to read', kpis: [{ kpi_id: 'k1', kpi_name: 'Weekly signups', reason: 'No reading in 14 days' }] }];
    const router = await show();
    fireEvent.click(await screen.findByRole('button', { name: /Proposals/ }));
    await waitFor(() => expect(router.state.location.search).toEqual({ panel: 'proposals' }));
    const panel = await screen.findByRole('complementary', { name: /Proposals/ });
    expect(within(panel).getByText('Weekly signups').closest('a')?.getAttribute('href')).toBe('/company/strategy?panel=kpi%3Ak1');
  });
});
