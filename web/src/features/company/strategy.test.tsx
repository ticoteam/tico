import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRoute, createRouter, Outlet, RouterProvider, useLocation } from '@tanstack/react-router';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { queryClient } from '@/data';
// eslint-disable-next-line no-restricted-imports -- the router's error component, as the app wires it
import { PageFault } from '@/shell/PageFault';
import type { StrategySections } from '@/api/schema';
import {
  brandProposalsQuery,
  brandQuery,
  brandVersionQuery,
  marketSpendQuery,
  strategyQuery,
  strategyVersionQuery,
  strategyVersionsQuery,
  type Brand,
  type MarketSpend,
  type Strategy,
} from './queries';
import { StrategyPage, type StrategyTab } from './StrategyPage';

/* Strategy's own tabs: the strategy and its versions, and the Brand book. Sample data only. */

vi.mock('@/tico/dot', () => ({ Dot: () => <span className="dot" />, dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null } }));
const toasts = vi.hoisted(() => vi.fn());
vi.mock('@/kit/Toast', async (real) => ({ ...(await real<object>()), toast: toasts }));

beforeAll(() => queryClient.setDefaultOptions({ queries: { ...queryClient.getDefaultOptions().queries, retry: false } }));
beforeEach(() => {
  queryClient.clear();
  toasts.mockClear();
  queryClient.setQueryData(['me'], { id: 'human:me', email: '', role: 'person', slug: null });
  queryClient.setQueryData(['directory'], { actors: [], byId: {} });
});
afterEach(() => vi.unstubAllGlobals());

type Reply = { status: number; body: unknown };
type Sent = { url: string; method: string; body: unknown };
/** Answers every read with `reply`, and keeps each write. */
function serve(reply: (url: string, method: string) => Reply | Promise<Reply>): Sent[] {
  const sent: Sent[] = [];
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    const method = init?.method ?? 'GET';
    if (method !== 'GET') sent.push({ url: String(url), method, body: init?.body ? JSON.parse(String(init.body)) : null });
    const r = await reply(String(url), method);
    return new Response(JSON.stringify(r.body), { status: r.status, headers: { 'Content-Type': 'application/json' } });
  });
  return sent;
}
const nothing = (): Reply => ({ status: 404, body: { detail: 'not_found' } });
const ok = (body: unknown = {}): Reply => ({ status: 200, body });

/** A Strategy tab at its own address; with no `search` it reads the address's search, as the route does. */
function show(tab: StrategyTab, at: string, search?: Record<string, unknown>) {
  function Routed() {
    const live = useLocation({ select: (l) => l.search as Record<string, unknown> });
    return <StrategyPage tab={tab} search={search ?? live} />;
  }
  const root = createRootRoute({ component: Outlet });
  const route = createRoute({ getParentRoute: () => root, path: at.split('?')[0] ?? '/', component: Routed });
  const router = createRouter({ routeTree: root.addChildren([route]), history: createMemoryHistory({ initialEntries: [at] }), defaultErrorComponent: PageFault });
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  return router;
}
const href = (el: HTMLElement) => decodeURIComponent(el.closest('a')?.getAttribute('href') ?? '');

// ---------------------------------------------------------------- Strategy

/** Every section the server sends (backend/strategy.py _sections), blank unless given. */
const sections = (o: Partial<StrategySections> = {}): StrategySections => ({ serve: '', sell: '', proof: '', now: '', know: '', how: '', not: '', extra: {}, ...o });
const page = { label: 'Strategy', may_edit: false, goals_by_bet: {}, health_by_bet: {} };

const strategy: Strategy = {
  ...page,
  current: { n: 3, summary: 'Sell kits to new gardeners.', sections: sections({ serve: 'First gardeners.\n\nRenters with a balcony.' }), published_by: 'bot:strat', published_at: '2026-11-18T10:00:00Z', bets: [] },
  bets: [{ id: 'b1', statement: 'Balcony kits', status: 'active' }],
};

describe('Strategy versions @s355', () => {
  it('shows the version in the head and the strategy as written, with no change marks; a past one reads at its own address', async () => {
    serve(nothing);
    queryClient.setQueryData(strategyQuery.queryKey, strategy);
    queryClient.setQueryData(strategyVersionsQuery.queryKey, [{ n: 3 }, { n: 2, published_at: '2026-11-12T10:00:00Z' }]);
    queryClient.setQueryData(strategyVersionQuery(2).queryKey, { n: 2, summary: 'Sell kits to gardeners.', sections: sections(), bets: [], published_by: 'human:me' });
    const router = show('strategy', '/company/strategy');
    expect(await screen.findByText('Sell kits to new gardeners.')).toBeTruthy();
    expect(screen.getByText('Renters with a balcony.').tagName).toBe('P');
    expect(screen.getByText('Balcony kits').tagName).toBe('SPAN');
    expect(document.querySelector('ins, del')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'v3' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: /v2/ }));
    await waitFor(() => expect(router.state.location.search).toEqual({ v: 2 }));
    expect(await screen.findByText('Sell kits to gardeners.')).toBeTruthy();
    expect(screen.queryByText('Sell kits to new gardeners.')).toBeNull();
  });
});

describe('Strategy: where we play @s304', () => {
  const spend = {
    segments: [
      { id: 'sg1', name: 'Balcony growers', self: true, size: { spend_usd: 2_400_000 }, players: [{ entity_id: 'e1', name: 'Sprout Co' }, { entity_id: 'e2', name: 'Leafbox' }] },
      { id: 'sg2', name: 'Gift buyers', rolled_usd: { spend_usd: 310_000 }, players: [{ entity_id: 'e1', name: 'Sprout Co' }] },
      { id: 'sg3', name: 'Schools', players: [] },
    ],
  } as unknown as MarketSpend;
  let asked = 0;
  /** Every read answers `status`; the market's spend, read for real only at 200, is counted. */
  function market(status: number) {
    asked = 0;
    serve((url) => {
      if (!url.includes('/market/spend')) return { status, body: { detail: 'down' } };
      asked += 1;
      return status === 200 ? ok(spend) : { status, body: { detail: status === 403 ? 'forbidden' : 'down' } };
    });
  }
  const plain: Strategy = { ...page, current: { n: 3, summary: 'Sell kits to new gardeners.', sections: sections(), published_by: 'bot:strat', published_at: '2026-11-18T10:00:00Z', bets: [] }, bets: [] };
  beforeEach(() => {
    queryClient.setQueryData(strategyQuery.queryKey, plain);
    queryClient.setQueryData(strategyVersionsQuery.queryKey, [{ n: 3 }]);
  });

  it('lists the market’s segments with their sizes, each opening its Market panel @s304', async () => {
    market(404);
    queryClient.setQueryData(marketSpendQuery.queryKey, spend);
    show('strategy', '/company/strategy');
    const balcony = await screen.findByText('Balcony growers');
    expect(href(balcony)).toBe('/company/strategy/market?panel=segment:sg1');
    expect(within(balcony.closest('a')!).getByText('$2.4M')).toBeTruthy();
    expect(within(screen.getByText('Gift buyers').closest('a')!).getByText('$310k')).toBeTruthy();
    expect(within(screen.getByText('Schools').closest('a')!).getByText('Not sized')).toBeTruthy();
    // The mock's share column has no server number behind it: no percent is shown.
    expect(screen.queryByText(/%$/)).toBeNull();
  });

  it('leaves Where we play out when the market has no segments @s304', async () => {
    market(404);
    queryClient.setQueryData(marketSpendQuery.queryKey, { segments: [] } as unknown as MarketSpend);
    show('strategy', '/company/strategy');
    expect(await screen.findByText('Sell kits to new gardeners.')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Where we play' })).toBeNull();
    expect(screen.queryByText('None yet')).toBeNull();
  });

  it('offers Try again when the market was refused, and reads it again @s304', async () => {
    market(409);
    show('strategy', '/company/strategy');
    expect(await screen.findByText("Market didn't load · request refused")).toBeTruthy();
    market(200);
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    expect(await screen.findByText('Balcony growers')).toBeTruthy();
    expect(asked).toBe(1);
  });

  it('leaves Where we play out, with no Try again, when the market is closed to this person @s304', async () => {
    market(403);
    show('strategy', '/company/strategy');
    expect(await screen.findByText('Sell kits to new gardeners.')).toBeTruthy();
    await waitFor(() => expect(asked).toBeGreaterThan(0));
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Where we play' })).toBeNull());
    expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
  });
});

// ---------------------------------------------------------------- Brand

const book = (over: Partial<Brand> = {}): Brand => ({
  published: { n: 2, body: { name: 'Fieldkit Co', positioning: 'Kits for first gardeners' }, published_at: '2026-11-18T10:00:00Z', published_by: 'human:me' },
  draft: null,
  versions: [
    { n: 2, published_at: '2026-11-18T10:00:00Z', published_by: 'human:me' },
    { n: 1, published_at: '2026-11-10T10:00:00Z', published_by: 'human:me' },
  ],
  may_edit: false,
  ...over,
});
const frame = () => screen.getByTitle('Brand book').getAttribute('srcdoc') ?? '';
const BRAND = '/company/strategy/brand';

describe('Brand @s307', () => {
  it('shows the published book in its frame, with Edit only for those who may edit it', async () => {
    serve(nothing);
    queryClient.setQueryData(brandQuery.queryKey, book());
    show('brand', BRAND);
    await screen.findByTitle('Brand book');
    expect(frame()).toContain('Fieldkit Co');
    expect(frame()).toContain('Kits for first gardeners');
    expect(screen.queryByRole('button', { name: 'Edit' })).toBeNull();
    cleanup();
    queryClient.setQueryData(brandQuery.queryKey, book({ may_edit: true }));
    show('brand', BRAND);
    expect(await screen.findByRole('button', { name: 'Edit' })).toBeTruthy();
  });

  it('draws the book in its own look: colours as swatches, what we say and never say, and its version', async () => {
    serve(nothing);
    const body = {
      name: 'Fieldkit Co',
      visual: { colors: [{ name: 'Moss (buttons)', hex: '#2F4A36' }, { name: 'Cream', hex: '#F6F1E7' }], fonts: ['Georgia'] },
      examples: [
        { text: 'Plant these on Saturday.', verdict: 'on' as const },
        { text: 'Unlock your green thumb', verdict: 'off' as const },
      ],
      voice: [{ trait: 'Plain', do: 'Say it plainly.', dont: "Don't hype it" }],
    };
    queryClient.setQueryData(brandQuery.queryKey, book({ published: { n: 2, body, published_at: '2026-11-18T10:00:00Z', published_by: 'human:me' } }));
    show('brand', BRAND);
    await screen.findByTitle('Brand book');
    const doc = frame();
    expect(doc).toContain('Brand book, v2');
    expect(doc).toContain('#2F4A36');
    expect(doc).toContain('<b>Moss</b><span>buttons</span>');
    expect(doc).toContain('We never say');
    expect(doc).toContain('<s>Unlock your green thumb</s>');
    // one stop at a sentence's end, never two
    expect(doc).toContain('Say it plainly.<i>');
    expect(doc).not.toContain('..');
  });

  it('says so when there is no book yet, offering Edit to an editor', async () => {
    serve(nothing);
    queryClient.setQueryData(brandQuery.queryKey, { published: null, draft: null, versions: [], may_edit: true } as Brand);
    show('brand', BRAND);
    expect(await screen.findByText('No brand book yet')).toBeTruthy();
    // one Edit, in the empty state; the head does not repeat it
    expect(screen.getAllByRole('button', { name: 'Edit' })).toHaveLength(1);
  });

  it('lists the versions in the head and reads a past one at its own address, without Edit @s370', async () => {
    serve(nothing);
    queryClient.setQueryData(brandQuery.queryKey, book({ may_edit: true }));
    queryClient.setQueryData(brandVersionQuery(1).queryKey, { n: 1, body: { name: 'Fieldkit' } });
    const router = show('brand', BRAND);
    fireEvent.click(await screen.findByRole('button', { name: 'v2' }));
    expect(await screen.findByRole('menuitem', { name: /v2/ })).toBeTruthy();
    fireEvent.click(screen.getByRole('menuitem', { name: /v1/ }));
    await waitFor(() => expect(router.state.location.search).toEqual({ v: 1 }));
    await waitFor(() => expect(frame()).not.toContain('Fieldkit Co'));
    expect(frame()).toContain('Fieldkit');
    expect(screen.queryByRole('button', { name: 'Edit' })).toBeNull();
  });
});

describe('Brand edit @s308', () => {
  it('saves only the brand sections that changed onto the draft, then offers Publish', async () => {
    const draft: Brand = { published: { n: 1, body: { name: 'Fieldkit', voice: [{ trait: 'Plain', do: '', dont: '', level: 'warn' } as never] } }, draft: null, versions: [{ n: 1 }], may_edit: true };
    const sent = serve((url, method) =>
      method === 'PUT' && url.endsWith('/brand/draft') ? ok({ ...draft, draft: { body: { ...draft.published!.body, name: 'Fieldkit Co' }, revision: 1, changed: ['name'] } }) : nothing(),
    );
    queryClient.setQueryData(brandQuery.queryKey, draft);
    show('brand', `${BRAND}?edit=true`, { edit: true });
    fireEvent.change(await screen.findByRole('textbox', { name: 'Name' }), { target: { value: 'Fieldkit Co' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(sent.map((x) => x.body)).toEqual([{ sections: { name: 'Fieldkit Co' } }]));
    expect(await screen.findByRole('button', { name: 'Publish' })).toBeTruthy();
  });

  it('adds a suggested change to the draft from the rail', async () => {
    const sent = serve((_url, method) => (method === 'POST' ? ok({ proposal: { id: 'bp1' } }) : nothing()));
    queryClient.setQueryData(brandQuery.queryKey, book({ draft: null, versions: [], may_edit: true }));
    queryClient.setQueryData(brandProposalsQuery.queryKey, [{ id: 'bp1', kind: 'brand_draft', goal_id: null, kpi_id: null, payload: {}, status: 'pending', reason: 'Say kit, not bundle', proposed_by: 'bot:writer', proposed_at: '2026-11-18T10:00:00Z' }]);
    show('brand', `${BRAND}?edit=true`);
    const rail = await screen.findByRole('region', { name: 'Suggested' });
    expect(within(rail).getByText('Say kit, not bundle')).toBeTruthy();
    fireEvent.click(within(rail).getByRole('button', { name: 'Accept' }));
    await waitFor(() => expect(sent).toEqual([{ url: '/api/v2/proposals/bp1/decide', method: 'POST', body: { decision: 'confirm' } }]));
    await waitFor(() => expect(screen.queryByRole('region', { name: 'Suggested' })).toBeNull());
  });
});
