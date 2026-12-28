import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRoute, createRouter, Outlet, RouterProvider } from '@tanstack/react-router';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import type * as Actions from '@/actions';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { queryClient, type Actor } from '@/data';
import { FleetPage } from './FleetPage';
import { validateFleetSearch } from './routing';

/* Home's two pop-ups: a goal added, and a goal opened. Made-up teammates at Acme only. */

const ran = vi.hoisted(() => [] as { id: string; input: unknown }[]);
const answer = vi.hoisted(() => ({ next: Promise.resolve({ ok: true }) as Promise<unknown> }));
vi.mock('@/actions', async (importOriginal) => ({
  ...(await importOriginal<typeof Actions>()),
  run: (id: string, input: unknown) => {
    ran.push({ id, input });
    return answer.next;
  },
  useAction: () => ({ run: () => Promise.resolve({ ok: true }), disabled: false }),
}));

const ACTORS: Actor[] = [
  { id: 'human:ana', kind: 'person', name: 'Ana' },
  { id: 'bot:ops', kind: 'agent', name: 'Ops', slug: 'ops', reportsTo: 'human:ana' },
];
const GOAL = { id: 'g1', title: 'Send every invoice on time', owner_id: 'bot:ops', parent_id: null, rank: null, status: 'red', created_at: '2026-11-01T00:00:00Z', open_tasks: 1, may_edit: true };

let goalStatus = 200;
function serve() {
  vi.stubGlobal('fetch', async (url: string) => {
    const path = new URL(String(url), 'http://x').pathname.replace('/api/v2', '');
    const body =
      path === '/goals/tree'
        ? { goals: [GOAL], owners: {}, unaligned: {}, proposals: [] }
        : path === '/goals/g1'
          ? {
              goal: {
                ...GOAL,
                body: '',
                status_note: 'Three went out late',
                checkins: [],
                tasks: [
                  { id: 't1', title: 'Chase the bank', status: 'open', owner_id: 'human:ana' },
                  { id: 't2', title: 'Print the labels', status: 'done', owner_id: 'human:ana' },
                ],
              },
            }
          : path === '/updates'
            ? { updates: [], next_before: null, cadence: {} }
            : path === '/pipelines'
              ? { pipelines: [] }
              : { pages: [] };
    return new Response(JSON.stringify(body), { status: path === '/goals/g1' ? goalStatus : 200, headers: { 'Content-Type': 'application/json' } });
  });
}

function show(at = '/fleet?by=goals&view=table') {
  const root = createRootRoute({ component: Outlet });
  const page = createRoute({
    getParentRoute: () => root,
    path: '/fleet',
    validateSearch: validateFleetSearch,
    component: () => <FleetPage search={validateFleetSearch(page.useSearch())} />,
  });
  const router = createRouter({ routeTree: root.addChildren([page]), history: createMemoryHistory({ initialEntries: [at] }) });
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
}

beforeAll(() => queryClient.setDefaultOptions({ queries: { ...queryClient.getDefaultOptions().queries, retry: false } }));
beforeEach(() => {
  queryClient.clear();
  ran.length = 0;
  goalStatus = 200;
  answer.next = Promise.resolve({ ok: true });
  queryClient.setQueryData(['me'], { id: 'human:ana', email: '', role: 'owner', slug: null });
  queryClient.setQueryData(['directory'], { actors: ACTORS, byId: { 'human:ana': ACTORS[0], 'bot:ops': ACTORS[1], ops: ACTORS[1] } });
  serve();
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("Home's goals", () => {
  it('adds a goal for the company, and Enter in its name adds it too', async () => {
    show();
    fireEvent.click(await screen.findByRole('button', { name: 'Add goal' }));
    const form = await screen.findByRole('dialog', { name: 'Add goal' });
    const add = within(form).getByRole<HTMLButtonElement>('button', { name: 'Add goal' });
    expect(add.disabled).toBe(true);
    const title = within(form).getByRole('textbox', { name: 'Goal' });
    fireEvent.change(title, { target: { value: ' Lower costs ' } });
    expect(add.disabled).toBe(false);
    fireEvent.keyDown(title, { key: 'Enter' });
    await waitFor(() => expect(ran).toEqual([{ id: 'goals.create', input: { title: 'Lower costs', owner: 'company', parent: undefined } }]));
    await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Add goal' })).toBeNull());
  });

  it('keeps the words when the goal could not be added', async () => {
    answer.next = Promise.resolve({ ok: false, error: 'Not allowed' });
    show();
    fireEvent.click(await screen.findByRole('button', { name: 'Add goal' }));
    const form = await screen.findByRole('dialog', { name: 'Add goal' });
    fireEvent.change(within(form).getByRole('textbox', { name: 'Goal' }), { target: { value: 'Lower costs' } });
    fireEvent.click(within(form).getByRole('button', { name: 'Add goal' }));
    await waitFor(() => expect(within(form).getByRole<HTMLButtonElement>('button', { name: 'Add goal' }).disabled).toBe(false));
    expect(within(form).getByRole<HTMLInputElement>('textbox', { name: 'Goal' }).value).toBe('Lower costs');
  });

  it('opens a goal with who holds it, its last word and its open tasks', async () => {
    show();
    fireEvent.click((await screen.findAllByRole('button', { name: /Send every invoice on time/ })).at(-1)!);
    const box = await screen.findByRole('dialog', { name: GOAL.title });
    expect(within(box).getByText('Off track')).toBeTruthy();
    expect(within(box).getByRole('link', { name: 'Ops' }).getAttribute('href')).toContain('ops');
    expect(await within(box).findByText('Three went out late')).toBeTruthy();
    expect(within(box).getByRole('link', { name: 'Chase the bank' }).getAttribute('href')).toBe('/task/t1');
    expect(within(box).queryByText('Print the labels')).toBeNull();
    fireEvent.click(within(box).getByRole('button', { name: 'Done' }));
    await waitFor(() => expect(screen.queryByRole('dialog', { name: GOAL.title })).toBeNull());
  });

  it('says so when a goal does not load, and still names who holds it', async () => {
    goalStatus = 403;
    show();
    fireEvent.click((await screen.findAllByRole('button', { name: /Send every invoice on time/ })).at(-1)!);
    const box = await screen.findByRole('dialog', { name: GOAL.title });
    expect(await within(box).findByText(/Tasks didn't load/)).toBeTruthy();
    expect(within(box).getByRole('link', { name: 'Ops' })).toBeTruthy();
  });
});

describe("Home's org", () => {
  const TEAM: Actor[] = [
    { id: 'human:ana', kind: 'person', name: 'Ana' },
    { id: 'bot:amber', kind: 'agent', name: 'Amber', slug: 'amber', team: 'Sales', reportsTo: 'human:ana' },
    { id: 'human:bo', kind: 'person', name: 'Bo', team: 'Product', reportsTo: 'human:ana' },
    { id: 'bot:ops', kind: 'agent', name: 'Ops', slug: 'ops', team: 'Engineering', reportsTo: 'human:ana' },
  ];
  const hold = (actors: Actor[]) => act(() => void queryClient.setQueryData(['directory'], { actors, byId: Object.fromEntries(actors.map((a) => [a.id, a])) }));
  const names = (within: string) => [...document.querySelectorAll(`${within} .mc-copy > b`)].map((el) => el.textContent);

  for (const [view, reports] of [
    ['graph', '.mc-branches'],
    ['table', '.mc-table'],
  ] as const) {
    it(`lists reports in their saved order, else people then agents by name, and labels a paused agent (${view})`, async () => {
      const top = view === 'table' ? ['Ana'] : [];
      hold(TEAM);
      show(view === 'table' ? '/fleet?view=table' : '/fleet');
      await screen.findByText('Ops');
      expect(names(reports)).toEqual([...top, 'Bo', 'Amber', 'Ops']);
      expect(screen.queryByText('Paused')).toBeNull();
      const places: Record<string, number> = { 'bot:ops': 0, 'human:bo': 1, 'bot:amber': 2 };
      const ordered = TEAM.map((a) => (a.id in places ? { ...a, reportPosition: places[a.id] } : a));
      hold(ordered.map((a) => (a.id === 'bot:amber' ? { ...a, lifecycle: 'paused' } : a)));
      await waitFor(() => expect(names(reports)).toEqual([...top, 'Ops', 'Bo', 'Amber']));
      expect(screen.getByText('Paused').closest('.mc-person')?.querySelector('b')?.textContent).toBe('Amber');
      hold(ordered.map((a) => (a.id === 'bot:amber' ? { ...a, lifecycle: 'active' } : a)));
      await waitFor(() => expect(screen.queryByText('Paused')).toBeNull());
    });
  }
});
