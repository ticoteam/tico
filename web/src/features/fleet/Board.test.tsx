import { createMemoryHistory, createRootRoute, createRoute, createRouter, Link as RouterLink, Outlet, RouterProvider, useNavigate } from '@tanstack/react-router';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { setLinkComponent, type LinkProps } from '@/kit/Link';
import { Board, resetFleetFolds } from './Board';
import type { Objective, Person } from './model';
import { validateFleetSearch, type FleetSearch } from './routing';

const PEOPLE: Person[] = [
  { id: 'human:maya', name: 'Maya', human: true },
  { id: 'human:larissa', name: 'Larissa', human: true, parent: 'human:maya', team: 'Success' },
  { id: 'human:thomaz', name: 'Thomaz', human: true, parent: 'human:maya', team: 'Growth' },
  { id: 'human:sam', name: 'Sam', human: true, parent: 'human:larissa', team: 'Support' },
  { id: 'bot:concierge', name: 'Concierge Bot', human: false, slug: 'concierge', parent: 'human:sam', team: 'Support' },
  { id: 'bot:helper', name: 'Helper Bot', human: false, slug: 'helper', parent: 'human:thomaz', team: 'Growth' },
];

const GOALS: Objective[] = [
  { id: 'g-root', title: 'Grow revenue', owner: 'company', status: 'green' },
  { id: 'g-mid', title: 'Automate support', owner: 'human:larissa', parent: 'g-root', status: 'yellow' },
  { id: 'g-leaf', title: 'Reply under 1m', owner: 'bot:concierge', parent: 'g-mid', status: 'red' },
];

beforeEach(() => {
  setLinkComponent(({ href, ...rest }: LinkProps) => <RouterLink to={href as never} {...rest} />);
});

afterEach(() => {
  cleanup();
  resetFleetFolds();
});

function renderFleet(initial = '/fleet') {
  let away = '/fleet';
  // Pass raw search through the root (as __root.tsx does) so the route's selector is tested against leaked non-string params.
  const root = createRootRoute({ validateSearch: (s: Record<string, unknown>) => s, component: () => <Outlet /> });
  const fleet = createRoute({
    getParentRoute: () => root,
    path: '/fleet',
    validateSearch: validateFleetSearch,
    component: function FleetHarness() {
      const search = fleet.useSearch({ select: (s) => validateFleetSearch(s as Record<string, unknown>), structuralSharing: true });
      const navigate = useNavigate();
      away = router.state.location.href;
      return (
        <Board
          people={PEOPLE}
          viewer="human:maya"
          goals={GOALS}
          chat={(a) => `/team/${a.slug ?? a.id}`}
          plan={() => null}
          detail={() => null}
          search={search}
          onSearchChange={(patch, opts) => {
            void navigate({
              to: '/fleet',
              search: (prev) => {
                const next: Record<string, unknown> = { ...prev, ...patch };
                for (const k of ['by', 'view', 'focus', 'scope', 'status', 'q'] as const) {
                  if (next[k] === undefined) delete next[k];
                }
                return next as FleetSearch;
              },
              replace: !opts?.push,
            });
          }}
        />
      );
    },
  });
  const mate = createRoute({
    getParentRoute: () => root,
    path: '/team/$who',
    component: function MateHarness() {
      const { who } = mate.useParams();
      const navigate = useNavigate();
      return (
        <div role="dialog" aria-label="Teammate">
          <h2>{who}</h2>
          <button onClick={() => void navigate({ href: away })}>Close</button>
        </div>
      );
    },
  });
  const router = createRouter({
    routeTree: root.addChildren([fleet, mate]),
    history: createMemoryHistory({ initialEntries: [initial] }),
  });
  render(<RouterProvider router={router} />);
  return router;
}

describe('validateFleetSearch', () => {
  it('keeps clean /fleet for defaults and drops unknown or empty values', () => {
    expect(validateFleetSearch({})).toEqual({});
    expect(validateFleetSearch({ by: 'org', view: 'graph', focus: '   ', scope: 'team', status: 'green', q: '  ', extra: 'nope' })).toEqual({});
  });

  it('parses valid Home view parameters, coerces finite numbers, and gives focus precedence over scope=all', () => {
    expect(validateFleetSearch({ by: 'goals', view: 'table', focus: 'g-mid', scope: 'all', status: 'at_risk', q: 'reply ' })).toEqual({
      by: 'goals',
      view: 'table',
      focus: 'g-mid',
      status: 'at_risk',
      q: 'reply ',
    });
    expect(validateFleetSearch({ scope: 'all' })).toEqual({ scope: 'all' });
    expect(validateFleetSearch({ q: 2026, focus: 42 })).toEqual({ q: '2026', focus: '42' });
    expect(validateFleetSearch({ q: true, focus: {} })).toEqual({});
  });
});

describe('Home view persistence across opening and closing a bot', () => {
  it('stays on a deeply nested Org Graph branch after opening a bot and closing it', async () => {
    const router = renderFleet();
    await screen.findByTestId('home-focus');
    expect(screen.getByTestId('home-focus').textContent).toContain('Maya');

    fireEvent.click(screen.getByRole('button', { name: 'Explore Larissa' }));
    await waitFor(() => expect(screen.getByTestId('home-focus').textContent).toContain('Larissa'));

    fireEvent.click(screen.getByRole('button', { name: 'Explore Sam' }));
    await waitFor(() => expect(screen.getByTestId('home-focus').textContent).toContain('Sam'));
    expect(router.state.location.search).toEqual({ focus: 'human:sam' });

    fireEvent.click(screen.getAllByRole('link', { name: 'Chat with Concierge Bot' })[0]!);
    await screen.findByRole('dialog', { name: 'Teammate' });
    expect(router.state.location.pathname).toBe('/team/concierge');

    fireEvent.click(screen.getByRole('button', { name: 'Close' }));
    await waitFor(() => expect(screen.getByTestId('home-focus').textContent).toContain('Sam'));
    expect(router.state.location.pathname).toBe('/fleet');
    expect(router.state.location.search).toEqual({ focus: 'human:sam' });

    // Browser Back from the teammate modal also returns to Sam.
    await act(() => router.navigate({ href: '/team/concierge' }));
    await screen.findByRole('dialog', { name: 'Teammate' });
    act(() => {
      router.history.back();
    });
    await waitFor(() => expect(screen.getByTestId('home-focus').textContent).toContain('Sam'));

    // Clicking the default root breadcrumb returns to clean /fleet without a redundant focus param.
    fireEvent.click(screen.getByRole('button', { name: 'Maya' }));
    await waitFor(() => expect(router.state.location.href).toBe('/fleet'));
    expect(screen.getByTestId('home-focus').textContent).toContain('Maya');

    // Hand-entered numeric or non-string query params never crash Home.
    await act(() => router.navigate({ href: '/fleet?q=2026' }));
    await waitFor(() => expect((screen.getByRole('searchbox', { name: 'Search' }) as HTMLInputElement).value).toBe('2026'));
    await act(() => router.navigate({ href: '/fleet?q=true&focus=%7B%7D' }));
    await waitFor(() => expect((screen.getByRole('searchbox', { name: 'Search' }) as HTMLInputElement).value).toBe(''));
  });

  it('keeps All people (scope=all) and Goals subgoal drill-downs across bot open and close', async () => {
    const router = renderFleet();
    await screen.findByTestId('home-focus');

    fireEvent.click(screen.getByRole('button', { name: 'Explore Larissa' }));
    await waitFor(() => expect(screen.getByTestId('home-focus').textContent).toContain('Larissa'));
    fireEvent.click(screen.getByRole('button', { name: 'All people' }));
    await waitFor(() => expect(router.state.location.search).toEqual({ scope: 'all' }));

    fireEvent.click(screen.getAllByRole('link', { name: 'Chat with Maya' })[0]!);
    await screen.findByRole('dialog', { name: 'Teammate' });
    fireEvent.click(screen.getByRole('button', { name: 'Close' }));
    await waitFor(() => expect(router.state.location.search).toEqual({ scope: 'all' }));
    expect(screen.queryByTestId('home-focus')).toBeNull();

    // Switch to Goals, drill into Automate support, open bot, close -> stays on Automate support.
    fireEvent.click(screen.getByRole('button', { name: 'Goals' }));
    await waitFor(() => expect(router.state.location.search).toEqual({ by: 'goals' }));
    fireEvent.click(screen.getByRole('button', { name: 'Explore Automate support' }));
    await waitFor(() => expect(screen.getByTestId('home-focus').textContent).toContain('Automate support'));

    fireEvent.click(screen.getAllByRole('link', { name: 'Chat with Concierge Bot' })[0]!);
    await screen.findByRole('dialog', { name: 'Teammate' });
    fireEvent.click(screen.getByRole('button', { name: 'Close' }));
    await waitFor(() => expect(screen.getByTestId('home-focus').textContent).toContain('Automate support'));
    expect(router.state.location.search).toEqual({ by: 'goals', focus: 'g-mid' });
  });

  it('keeps Table mode, expanded rows, At risk, and Search across bot open and close, and clears cleanly', async () => {
    const router = renderFleet();
    await screen.findByTestId('home-focus');

    fireEvent.click(screen.getByRole('button', { name: 'Table' }));
    await waitFor(() => expect(router.state.location.search).toEqual({ view: 'table' }));

    // Expand Larissa, then Sam, then open Concierge Bot and close.
    fireEvent.click(screen.getByRole('button', { name: 'Expand Larissa' }));
    fireEvent.click(screen.getByRole('button', { name: 'Expand Sam' }));
    expect(screen.getAllByRole('link', { name: 'Chat with Concierge Bot' }).length).toBeGreaterThan(0);

    fireEvent.click(screen.getByRole('button', { name: 'At risk' }));
    await waitFor(() => expect(router.state.location.search).toEqual({ view: 'table', status: 'at_risk' }));
    const searchbox = screen.getByRole('searchbox', { name: 'Search' });
    fireEvent.change(searchbox, { target: { value: 'concierge ' } });
    expect((searchbox as HTMLInputElement).value).toBe('concierge ');
    await waitFor(() => expect(router.state.location.search).toEqual({ view: 'table', status: 'at_risk', q: 'concierge ' }));

    fireEvent.click(screen.getAllByRole('link', { name: 'Chat with Concierge Bot' })[0]!);
    await screen.findByRole('dialog', { name: 'Teammate' });
    fireEvent.click(screen.getByRole('button', { name: 'Close' }));

    await waitFor(() => expect(screen.getByRole('button', { name: 'Table' }).getAttribute('aria-pressed')).toBe('true'));
    expect(screen.getByRole('button', { name: 'At risk' }).getAttribute('aria-pressed')).toBe('true');
    expect((screen.getByRole('searchbox', { name: 'Search' }) as HTMLInputElement).value).toBe('concierge ');

    // Clear search and At risk -> Table folds remain expanded!
    fireEvent.change(screen.getByRole('searchbox', { name: 'Search' }), { target: { value: '' } });
    fireEvent.click(screen.getByRole('button', { name: 'At risk' }));
    await waitFor(() => expect(router.state.location.search).toEqual({ view: 'table' }));
    expect(screen.getByRole('button', { name: 'Collapse Larissa' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Collapse Sam' })).toBeTruthy();

    // Back to Graph -> clean /fleet with no search params.
    fireEvent.click(screen.getByRole('button', { name: 'Graph' }));
    await waitFor(() => expect(router.state.location.href).toBe('/fleet'));
  });
});
