import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRoute, createRouter, Outlet, RouterProvider } from '@tanstack/react-router';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import type * as Actions from '@/actions';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { queryClient, type Actor } from '@/data';
import { goalsTreeQuery } from '@/features/company/exports';
import { Toasts } from '@/kit/Toast';
import { closeKeyboard } from '@/lib/keyboard';
import { AlignmentPage } from './AlignmentPage';
import { takesGoal } from './parts';
import { alignmentSearch, loadAlignment } from './routing';

const asked = vi.hoisted(() => [] as unknown[]);
const previewed = vi.hoisted(() => [] as unknown[]);
// Tico's own sheet and the file layer are not on this page: New plan's ask and a plan's preview are caught here, every
// other action runs as it would.
vi.mock('@/actions', async (importOriginal) => {
  const real = await importOriginal<typeof Actions>();
  return {
    ...real,
    run: (id: string, input: unknown, opts: { via: 'click' }) => {
      if (id === 'files.preview') previewed.push(input);
      else if (id === 'tico.ask') asked.push(input);
      else return real.run(id, input, opts);
      return Promise.resolve({ ok: true });
    },
  };
});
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
  proposals: [],
};
const U1 = { id: 'u1', bot: 'ops', kind: 'daily', day: '2026-12-02', created_at: '2026-12-02T09:00:00Z', headline: 'Invoices sent', body: 'Invoices sent\n\nAll twelve went out.', archived: false, slides: { done: 'Twelve invoices', focus: 'Reminders', blockers: '' } };
const U0 = { id: 'u0', bot: 'ops', kind: 'daily', created_at: '2026-12-01T09:00:00Z', headline: 'Ledger checked', body: 'Ledger checked', archived: true };
let needs: unknown[] = [];
let planPages: unknown[] = [];
let libraryPages: unknown[] = [];
/** What the server holds now: a colour or cadence sent is what the next read gives back. */
let tree = structuredClone(TREE);
let every = 168;
/** The updates as the server holds them now: an archive sent is what the next read gives back. */
let held: Record<string, typeof U1> = {};
let missed: { bot: string; day: string; reason: string }[] = [];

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
              ? ok({ updates: [held.u1].filter((x) => !x!.archived), next_before: null, missed, cadence: { ops: { every_hours: every, may_edit: true } } })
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
  const router = createRouter({ routeTree: root.addChildren([page]), history: createMemoryHistory({ initialEntries: [at] }) });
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
  missed = [];
  queryClient.clear();
  posts.length = 0;
  asked.length = 0;
  previewed.length = 0;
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
// Unmount before the fake server goes: a draft saved as its page closes must reach it, not the real fetch, whose
// network failure the client retries into a later test.
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe('Alignment', () => {
  it('shows the company’s goals over My team: each teammate’s goals, cadence and newest update, with no tabs or scorecard', async () => {
    await show();
    expect(within(await screen.findByRole('region', { name: 'Company goals' })).getByText('Reach 1,000 Acme customers')).toBeTruthy();
    // My team: the viewer and everyone under them; Ana and Cy are outside it.
    await screen.findByText('Ops', { selector: '.al-name' });
    expect(named()).toEqual(['Bo', 'Dev', 'Ops']);
    // A person writes no update: their row has no update or cadence.
    expect(within(row('Bo')).queryByText('No update yet')).toBeNull();
    // One control per agent: its cadence and when it last wrote; the headline waits in the peek, not the row.
    const cell = await within(row('Ops')).findByRole('button', { name: /Latest update from Ops: Invoices sent/ });
    expect(cell.querySelector('.al-cad')?.textContent).toBe('7-day');
    expect(cell.querySelector('.al-peek-t')?.textContent).toBe('Invoices sent');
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
    fireEvent.click(within(dev).getByRole('button', { name: 'Add goal for Dev' }));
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
    fireEvent.click(within(dev).getByRole('button', { name: 'Add goal for Dev' }));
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
    fireEvent.click(within(dev).getByRole('button', { name: 'Add goal for Dev' }));
    fireEvent.change(within(dev).getByRole('textbox', { name: 'New goal' }), { target: { value: 'Fix the oven' } });
    act(() => closeKeyboard());
    expect(posts).toEqual([]);
    cleanup();
    await waitFor(() => expect(posts).toContainEqual({ path: '/goals', body: expect.objectContaining({ title: 'Fix the oven', owner: 'human:dev' }) }));
  });

  it('a goal the iPhone keyboard’s drag left unsaved is saved when a filter hides its row, as leaving the field does', async () => {
    const router = await show();
    const dev = await waitFor(() => row('Dev'));
    fireEvent.click(within(dev).getByRole('button', { name: 'Add goal for Dev' }));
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

  it('the update’s pop-up has no Archive; Get update asks the bot now, and says so', async () => {
    await show('/alignment?open=u1');
    render(<Toasts />);
    const panel = await screen.findByRole('dialog', { name: 'Invoices sent' });
    expect(within(panel).queryByRole('button', { name: 'Archive' })).toBeNull();
    fireEvent.click(within(panel).getByRole('button', { name: 'Get update' }));
    await waitFor(() => expect(posts).toContainEqual({ path: '/bots/ops/updates/request', body: {} }));
    expect(await screen.findByText('Update requested')).toBeTruthy();
  });

  it('an agent with no update opens its pop-up from the chart: its schedule, Get update and its past ones', async () => {
    held = { u1: { ...U1, archived: true } };
    const router = await show();
    const cell = await within(await waitFor(() => row('Ops'))).findByRole('button', { name: 'Updates from Ops: none yet' });
    expect(cell.textContent).toMatch(/^7-day·—/);
    expect(cell.querySelector('.al-peek')?.textContent).toMatch(/No updates yet/);
    fireEvent.click(cell);
    await waitFor(() => expect(router.state.location.search).toEqual({ open: 'bot:ops' }));
    const panel = await screen.findByRole('dialog', { name: 'Updates' });
    expect(within(panel).getByText('No updates yet')).toBeTruthy();
    expect(within(panel).getByRole('button', { name: /Writes every 7 days/ })).toBeTruthy();
    expect(within(panel).getByRole('button', { name: 'Get update' })).toBeTruthy();
    fireEvent.click(await within(panel).findByRole('button', { name: /Ledger checked/ }));
    await waitFor(() => expect(router.state.location.search).toEqual({ open: 'u0' }));
  });

  it('shows the reason a recent update was missed in the chart and its pop-up', async () => {
    held = { u1: { ...U1, archived: true } };
    missed = [{ bot: 'ops', day: '2026-12-03', reason: 'it was still onboarding' }];
    await show();
    const cell = await within(await waitFor(() => row('Ops'))).findByRole('button', { name: 'Missed update from Ops' });
    expect(cell.querySelector('.al-peek')?.textContent).toContain('it was still onboarding');
    fireEvent.click(cell);
    const panel = await screen.findByRole('dialog', { name: 'Updates' });
    expect(within(panel).getByText(/it was still onboarding/)).toBeTruthy();
  });

  it('shows the reason an update was missed on the phone chart, where no pop-up opens over it', async () => {
    held = { u1: { ...U1, archived: true } };
    missed = [{ bot: 'ops', day: '2026-12-03', reason: 'it was still onboarding' }];
    document.documentElement.dataset.layout = 'cards';
    try {
      await show();
      const cell = await within(await waitFor(() => row('Ops'))).findByRole('button', { name: 'Missed update from Ops' });
      const shown = [...cell.querySelectorAll('*')].filter((el) => el.textContent?.includes('it was still onboarding') && !hidden(el, cell));
      expect(shown.length).toBeGreaterThan(0);
    } finally {
      delete document.documentElement.dataset.layout;
    }
  });

  it('shows the latest update after an older miss', async () => {
    missed = [{ bot: 'ops', day: '2026-12-01', reason: 'it was still onboarding' }];
    await show();
    const cell = await within(await waitFor(() => row('Ops'))).findByRole('button', { name: /Latest update from Ops/ });
    expect(cell.querySelector('.al-peek')?.textContent).toContain('Invoices sent');
    fireEvent.click(cell);
    const panel = await screen.findByRole('dialog', { name: 'Invoices sent' });
    expect(within(panel).queryByText(/it was still onboarding/)).toBeNull();
  });

  it('says Overdue in place of the date once the cadence has passed, with no dot; never while updates are off', async () => {
    await show();
    // u1 was written on Dec 2, more than seven days ago
    const cell = await within(await waitFor(() => row('Ops'))).findByRole('button', { name: /Invoices sent, overdue/ });
    expect(cell.querySelector('.al-late')?.textContent).toBe('Overdue');
    expect(cell.querySelector('.al-dot')).toBeNull();
    expect(cell.querySelector('.al-peek-k')?.textContent).toMatch(/· Overdue$/);
    every = 0;
    await queryClient.invalidateQueries({ queryKey: ['updates'] });
    await waitFor(() => expect(within(row('Ops')).getByRole('button', { name: /Latest update from Ops/ }).querySelector('.al-cad')?.textContent).toBe('Off'));
    expect(row('Ops').querySelector('.al-late')).toBeNull();
  });

  it('changes an agent’s cadence from its update’s pop-up', async () => {
    await show('/alignment?open=u1');
    const panel = await screen.findByRole('dialog', { name: 'Invoices sent' });
    fireEvent.click(within(panel).getByRole('button', { name: /Writes every 7 days/ }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Every 4 hours' }));
    await waitFor(() => expect(posts).toContainEqual({ path: '/bots/ops/updates', body: { every_hours: 4 } }));
    expect(await within(row('Ops')).findByText('4-hour')).toBeTruthy();
  });

  it('opens an update in a pop-up over the chart: the whole update, check-ins, past updates; Escape closes', async () => {
    const router = await show('/alignment?scope=all');
    const ops = await waitFor(() => row('Ops'));
    fireEvent.click(await within(ops).findByRole('button', { name: /Invoices sent/ }));
    await waitFor(() => expect(router.state.location.search).toEqual({ scope: 'all', open: 'u1' }));
    const panel = await screen.findByRole('dialog', { name: 'Invoices sent' });
    expect(within(panel).getByText('All twelve went out.')).toBeTruthy();
    expect(within(panel).getByText('Twelve invoices')).toBeTruthy();
    expect(within(panel).getByRole('button', { name: /Writes every 7 days/ }).textContent).toBe('Every 7 days');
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

  it('shows linked Plan chips that open the plan over the page, never in Files, and + Plan searches pages and links the chosen one', async () => {
    planPages = [
      { file_id: 'f-co', title: 'Q4 Company Plan', links: [{ target: 'company:company', role: 'plan' }] },
      { file_id: 'f-ops', title: 'Ops Delivery Plan', links: [{ target: 'bot:ops', role: 'plan' }] },
    ];
    libraryPages = [
      { file_id: 'f-bo', title: 'Bo Q4 Plan', links: [] },
      { file_id: 'f-menu', title: 'Winter menu', links: [] },
      { file_id: 'f-ro', title: 'Read-only notes', links: [], may_write: false },
    ];
    const router = await show();
    await screen.findByText('Bo', { selector: '.al-name' });
    const companyChip = await within(strip()).findByRole('link', { name: 'Q4 Company Plan' });
    // a new-tab click still has the plan's place in Files; a plain one opens it over Alignment
    expect(companyChip.getAttribute('href')).toBe('/library/files?file=f-co');
    // a teammate's plan is a page icon and its date, its title in a peek over the chart
    const opsChip = await within(row('Ops')).findByRole('link', { name: 'Plan: Ops Delivery Plan' });
    expect(opsChip.querySelector('.al-plan-t')).toBeNull();
    expect(opsChip.querySelector('.al-peek-t')?.textContent).toBe('Ops Delivery Plan');
    fireEvent.click(opsChip);
    expect(previewed).toEqual([{ file: 'f-ops' }]);
    expect(router.state.location.pathname).toBe('/alignment');
    // Bo has no plan yet: + Plan lists the pages the viewer may write, and the search keeps the ones whose title matches
    fireEvent.click(within(row('Bo')).getByRole('button', { name: 'Add plan for Bo' }));
    const pop = await screen.findByRole('dialog', { name: 'Add a plan' });
    await within(pop).findByRole('button', { name: /Winter menu/ });
    expect(within(pop).queryByRole('button', { name: /Read-only notes/ })).toBeNull();
    fireEvent.change(within(pop).getByRole('searchbox', { name: 'Search pages' }), { target: { value: 'q4' } });
    expect(within(pop).queryByRole('button', { name: /Winter menu/ })).toBeNull();
    fireEvent.click(within(pop).getByRole('button', { name: /Bo Q4 Plan/ }));
    await waitFor(() => expect(posts).toContainEqual({ path: '/pages/f-bo/links', body: { target: 'human:bo', role: 'plan' } }));
    await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Add a plan' })).toBeNull());
  });

  it('+ Plan’s New plan asks Tico to draft and link a plan for that teammate', async () => {
    await show();
    fireEvent.click(await within(await waitFor(() => row('Dev'))).findByRole('button', { name: 'Add plan for Dev' }));
    const pop = await screen.findByRole('dialog', { name: 'Add a plan' });
    fireEvent.click(within(pop).getByRole('button', { name: 'New plan' }));
    await waitFor(() => expect(asked).toEqual([{ text: expect.stringMatching(/Dev's goals.*human:dev/) }]));
    expect(posts).toEqual([]);
    await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Add a plan' })).toBeNull());
  });

  it('a teammate row adds a goal from a quiet +: on its own line only while the list is empty', async () => {
    await show();
    await screen.findByText('Bo', { selector: '.al-name' });
    expect(screen.queryByRole('button', { name: '+ Add goal' })).toBeNull();
    expect(within(row('Dev')).getByRole('button', { name: 'Add goal for Dev' }).closest('li')?.classList.contains('is-tucked')).toBe(false);
    expect(within(row('Bo')).getByRole('button', { name: 'Add goal for Bo' }).closest('li')?.classList.contains('is-tucked')).toBe(true);
  });

  it('names the chart’s columns over the teammates', async () => {
    await show();
    await screen.findByText('Bo', { selector: '.al-name' });
    const head = screen.getByRole('region', { name: 'Teammates' }).querySelector('.al-head')!;
    expect([...head.children].map((c) => c.textContent)).toEqual(['Teammate', 'Goals', 'Plan', 'Updates']);
    // a person writes no update: a quiet dash, not an empty cell
    expect(within(row('Bo')).getByText('—')).toBeTruthy();
  });

  it('links each teammate row to their teammate chat modal (/team/<who>)', async () => {
    await show();
    await screen.findByText('Ops', { selector: '.al-name' });
    const opsLink = within(row('Ops')).getByRole('link', { name: 'Ops' });
    expect(opsLink.getAttribute('href')).toBe('/team/ops');
    expect(opsLink.getAttribute('title')).toBe('Ops');
    const boLink = within(row('Bo')).getByRole('link', { name: 'Bo' });
    expect(boLink.getAttribute('href')).toBe('/team/bo');
  });

  it('shows loading placeholders instead of + Company plan, +, No teammates yet, or No updates yet while queries are pending', async () => {
    let resolvePlans!: (r: Response) => void;
    let resolveUpdates!: (r: Response) => void;
    let resolveOrg!: (r: Response) => void;
    queryClient.setQueryData(['me'], { id: 'human:bo', email: '', role: 'owner', slug: null });
    queryClient.removeQueries({ queryKey: ['directory'] });
    vi.stubGlobal('fetch', async (url: string) => {
      const u = new URL(String(url), 'http://x');
      const path = u.pathname.replace('/api/v2', '');
      if (path === '/goals/tree') return new Response(JSON.stringify(tree), { status: 200, headers: { 'Content-Type': 'application/json' } });
      if (path === '/pages') return new Promise<Response>((r) => { resolvePlans = r; });
      if (path === '/updates') return new Promise<Response>((r) => { resolveUpdates = r; });
      if (path === '/org') return new Promise<Response>((r) => { resolveOrg = r; });
      return new Response('{}', { status: 200, headers: { 'Content-Type': 'application/json' } });
    });

    await show();
    const coStrip = await screen.findByRole('region', { name: 'Company goals' });
    // While plans and directory are pending: never show "+ Company plan" or "No teammates yet".
    expect(within(coStrip).getByRole('status', { name: 'Loading company plan' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: /\+ Company plan/ })).toBeNull();
    expect(screen.getByText('Loading teammates')).toBeTruthy();
    expect(screen.queryByText('No teammates yet')).toBeNull();

    // Once directory resolves while plans & updates are still pending: teammate rows show plan & update loading states, never "+".
    await act(async () => {
      resolveOrg(
        new Response(
          JSON.stringify({
            people: [
              { id: 'ana', name: 'Ana' },
              { id: 'bo', name: 'Bo', reports_to: 'human:ana' },
            ],
            bots: [{ id: 'ops', slug: 'ops', display_name: 'Ops', reports_to: 'human:bo' }],
            org_groups: [],
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        ),
      );
    });
    await screen.findByText('Ops', { selector: '.al-name' });
    expect(within(row('Bo')).getByRole('status', { name: 'Loading plan' })).toBeTruthy();
    expect(within(row('Bo')).queryByRole('button', { name: 'Add plan for Bo' })).toBeNull();
    expect(within(row('Ops')).getByRole('status', { name: 'Loading updates for Ops' })).toBeTruthy();
    expect(within(row('Ops')).queryByText('No updates yet')).toBeNull();
    expect(within(row('Ops')).queryByText('—')).toBeNull();

    await act(async () => {
      resolvePlans(new Response(JSON.stringify({ pages: [] }), { status: 200, headers: { 'Content-Type': 'application/json' } }));
      resolveUpdates(new Response(JSON.stringify({ updates: [], next_before: null, cadence: {} }), { status: 200, headers: { 'Content-Type': 'application/json' } }));
    });
    expect(await within(strip()).findByRole('button', { name: '+ Company plan' })).toBeTruthy();
  });

  it('shows non-destructive Retry buttons instead of + when plans or directory fail to load, and recovers on retry', async () => {
    queryClient.setQueryData(['me'], { id: 'human:bo', email: '', role: 'owner', slug: null });
    let failPlans = true;
    vi.stubGlobal('fetch', async (url: string) => {
      const u = new URL(String(url), 'http://x');
      const path = u.pathname.replace('/api/v2', '');
      if (path === '/goals/tree') return new Response(JSON.stringify(tree), { status: 200, headers: { 'Content-Type': 'application/json' } });
      if (path === '/pages') {
        if (failPlans) return new Response(JSON.stringify({ error: { code: 'internal', detail: 'Boom' } }), { status: 500, headers: { 'Content-Type': 'application/json' } });
        return new Response(
          JSON.stringify({
            pages: [{ file_id: 'f-co', title: 'Q4 Company Plan', links: [{ target: 'company:company', role: 'plan' }] }],
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      if (path === '/updates') return new Response(JSON.stringify({ updates: [], next_before: null, cadence: {} }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      return new Response('{}', { status: 200, headers: { 'Content-Type': 'application/json' } });
    });

    await show();
    const coStrip = await screen.findByRole('region', { name: 'Company goals' });
    const retry = await within(coStrip).findByRole('button', { name: 'Retry loading company plan' });
    expect(within(coStrip).queryByRole('button', { name: /\+ Company plan/ })).toBeNull();
    expect(within(row('Bo')).getByRole('button', { name: 'Retry loading plan' })).toBeTruthy();
    expect(within(row('Bo')).queryByRole('button', { name: 'Add plan for Bo' })).toBeNull();

    failPlans = false;
    fireEvent.click(retry);
    expect(await within(coStrip).findByRole('link', { name: 'Q4 Company Plan' })).toBeTruthy();
  });

  it('shows Couldn’t load teammates with Retry when directory fails to load, and recovers on retry', async () => {
    queryClient.removeQueries({ queryKey: ['directory'] });
    let failOrg = true;
    vi.stubGlobal('fetch', async (url: string) => {
      const u = new URL(String(url), 'http://x');
      const path = u.pathname.replace('/api/v2', '');
      if (path === '/goals/tree') return new Response(JSON.stringify(tree), { status: 200, headers: { 'Content-Type': 'application/json' } });
      if (path === '/pages') return new Response(JSON.stringify({ pages: [] }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      if (path === '/updates') return new Response(JSON.stringify({ updates: [], next_before: null, cadence: {} }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      if (path === '/org') {
        if (failOrg) return new Response(JSON.stringify({ error: { code: 'internal', detail: 'Down' } }), { status: 500, headers: { 'Content-Type': 'application/json' } });
        return new Response(
          JSON.stringify({
            people: [{ id: 'bo', name: 'Bo' }],
            bots: [{ id: 'ops', slug: 'ops', display_name: 'Ops', reports_to: 'human:bo' }],
            org_groups: [],
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      return new Response('{}', { status: 200, headers: { 'Content-Type': 'application/json' } });
    });

    await show();
    expect(await screen.findByText("Couldn't load teammates")).toBeTruthy();
    expect(screen.queryByText('No teammates yet')).toBeNull();
    failOrg = false;
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    expect(await screen.findByText('Ops', { selector: '.al-name' })).toBeTruthy();
  });

  it('loadAlignment prefetches plans and directory alongside goals tree and updates', async () => {
    const requested: string[] = [];
    queryClient.clear();
    vi.stubGlobal('fetch', async (url: string) => {
      requested.push(String(url));
      const u = new URL(String(url), 'http://x');
      const path = u.pathname.replace('/api/v2', '');
      if (path === '/goals/tree') return new Response(JSON.stringify(tree), { status: 200, headers: { 'Content-Type': 'application/json' } });
      if (path === '/pages') return new Response(JSON.stringify({ pages: [] }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      if (path === '/org') return new Response(JSON.stringify({ people: [], bots: [], org_groups: [] }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      if (path === '/updates') return new Response(JSON.stringify({ updates: [], next_before: null, cadence: {} }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      return new Response('{}', { status: 200, headers: { 'Content-Type': 'application/json' } });
    });
    await loadAlignment(queryClient);
    await waitFor(() => expect(requested.some((u) => u.includes('/api/v2/pages?role=plan'))).toBe(true));
    expect(requested.some((u) => u.includes('/api/v2/org'))).toBe(true);
    expect(requested.some((u) => u.includes('/api/v2/updates'))).toBe(true);
    expect(requested.some((u) => u.includes('/api/v2/goals/tree'))).toBe(true);
  });
});

/* jsdom lays nothing out, so the phone test reads `display` from alignment.css the way a browser's cascade picks it:
   of the rules whose selector matches, the most specific wins, and the later one on a tie (as Records.test.tsx does).
   The @container block is left out: on a phone the same rules apply under :root[data-layout="cards"]. */
// Read with node's fs: web's types leave node out, and `?raw` CSS is empty under vitest.
const fs = (await import(/* @vite-ignore */ 'node:' + 'fs')) as { readFileSync(file: URL, encoding: 'utf8'): string };
const here = import.meta.url; // not inline: Vite would turn `new URL('…', import.meta.url)` into an asset import
const DISPLAY_RULES = fs
  .readFileSync(new URL('./alignment.css', here), 'utf8')
  .replace(/\/\*[\s\S]*?\*\//g, '')
  .replace(/@container[^{]*\{(?:[^{}]*\{[^{}]*\})*[^{}]*\}/g, '')
  .split('}')
  .map((r) => r.split('{'))
  .filter((r): r is [string, string] => r.length === 2)
  .flatMap(([sel, body], order) => {
    const m = /(?:^|;)\s*display\s*:\s*([^;]+)/.exec(body);
    return m ? sel.split(/,(?![^(]*\))/).map((s) => ({ sel: s.trim(), value: m[1]!.trim(), order })) : [];
  });

/** A selector's specificity as one number: ids, then classes, attributes and pseudo-classes, then elements. */
function specificity(sel: string): number {
  const s = sel.replace(/"[^"]*"/g, '""').replace(/:(?:has|not|is)\(/g, ' (');
  const ids = (s.match(/#[\w-]+/g) ?? []).length;
  const classes = (s.match(/\.[\w-]+|\[[^\]]*\]|:(?!:)[\w-]+/g) ?? []).length;
  const elements = (s.replace(/\[[^\]]*\]/g, '').match(/(?:^|[\s>+~(])[a-z][\w-]*/gi) ?? []).length;
  return ids * 10000 + classes * 100 + elements;
}

function matches(el: Element, sel: string): boolean {
  try {
    return el.matches(sel);
  } catch {
    return false; // a pseudo-class jsdom does not know (:focus-visible) is not in force on a page nobody touched
  }
}

/** Whether alignment.css hides `el`, or a parent of it up to `upTo`, with display:none. */
function hidden(el: Element, upTo: Element): boolean {
  for (let e: Element | null = el; e && e !== upTo.parentElement; e = e.parentElement) {
    let best: { spec: number; order: number; value: string } | undefined;
    for (const r of DISPLAY_RULES) {
      if (r.sel.includes('::') || !matches(e, r.sel)) continue;
      const spec = specificity(r.sel);
      if (!best || spec > best.spec || (spec === best.spec && r.order >= best.order)) best = { spec, order: r.order, value: r.value };
    }
    if (best?.value === 'none') return true;
  }
  return false;
}
