import { createMemoryHistory, createRootRoute, createRoute, createRouter, Outlet, RouterProvider } from '@tanstack/react-router';
import { cleanup, render, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';
import { validateListeningSearch } from '@/features/routines/routing';
import { Route as marketRoute } from '@/routes/company.market';
import { Route as strategyTabRoute } from '@/routes/company.strategy_.$tab';

/* Market is gone: its old address and Strategy's old Market tab land on Listening, keeping a watch and the shell's words
   and dropping Market's own panel. Listening itself is a stand-in here (its page has its own tests). */

afterEach(cleanup);

function app(at: string) {
  const root = createRootRoute({ component: Outlet });
  const routeTree = root.addChildren([
    marketRoute.update({ getParentRoute: () => root, id: '/company/market', path: '/company/market' } as never),
    strategyTabRoute.update({ getParentRoute: () => root, id: '/company/strategy_/$tab', path: '/company/strategy/$tab' } as never),
    createRoute({ getParentRoute: () => root, path: '/company/listening', validateSearch: validateListeningSearch, component: () => null }),
  ]);
  const router = createRouter({ routeTree, history: createMemoryHistory({ initialEntries: [at] }) });
  render(<RouterProvider router={router} />);
  return router;
}

describe("Market's old addresses", () => {
  it('open Listening with the watch, its tab and match, replacing themselves', async () => {
    const router = app('/company/market?watch=w1&tab=sources&match=m1&panel=definition');
    await waitFor(() => expect(router.state.location.pathname).toBe('/company/listening'));
    expect(router.state.location.search).toEqual({ watch: 'w1', tab: 'sources', match: 'm1' });
    expect(router.history.length).toBe(1);
  });

  it("Strategy's old Market tab opens Listening with only the shell's words", async () => {
    const router = app('/company/strategy/market?panel=segment:s1&chat=t1');
    await waitFor(() => expect(router.state.location.pathname).toBe('/company/listening'));
    expect(router.state.location.search).toEqual({ chat: 't1' });
  });
});
