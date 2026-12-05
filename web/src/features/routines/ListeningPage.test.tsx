import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRootRouteWithContext, createRoute, createRouter, Outlet, RouterProvider, useSearch } from '@tanstack/react-router';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { ActionsRoot, run } from '@/actions';
import { queryClient } from '@/data';
import { fmtDate } from '@/lib';
import { Route as oldListeningRoute } from '@/routes/company.listening';
import { Route as marketRoute } from '@/routes/company.market';
import { Route as strategyTabRoute } from '@/routes/company.strategy_.$tab';
import { ListeningPage, WatchesSection, type ListeningSearch } from './ListeningPage';
import { validateListeningSearch } from './load';
import { watchesQuery, watchQuery } from './queries';
import type { Routine } from './types';

/* Listening: the watches (a section of Market), one watch's sources and matches, and the addresses that open them.
   Sample rows only. */

vi.mock('@/tico/dot', () => ({ Dot: () => <span className="dot" />, dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null } }));

beforeAll(() => queryClient.setDefaultOptions({ queries: { ...queryClient.getDefaultOptions().queries, retry: false } }));
beforeEach(() => {
  queryClient.clear();
  queryClient.setQueryData(['me'], { id: 'human:me', email: '', role: 'person', slug: null });
  queryClient.setQueryData(['directory'], { actors: [], byId: {} });
});
afterEach(() => vi.unstubAllGlobals());

type Reply = { status: number; body: unknown };
type Sent = { url: string; method: string; body: unknown };
const ok = (body: unknown): Reply => ({ status: 200, body });
const nothing = (): Reply => ({ status: 404, body: { error: { code: 'not_found', detail: 'Not found' } } });
/** Answers every call with `reply`, keeping each write the page sends. */
function record(reply: (url: string, method: string) => Reply = nothing): Sent[] {
  const sent: Sent[] = [];
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    const method = init?.method ?? 'GET';
    if (method !== 'GET') sent.push({ url: String(url), method, body: init?.body ? JSON.parse(String(init.body)) : undefined });
    const r = reply(String(url), method);
    return new Response(JSON.stringify(r.body), { status: r.status, headers: { 'Content-Type': 'application/json' } });
  });
  return sent;
}
const pick = async (name: string | RegExp, option: string | RegExp, scope: HTMLElement) => {
  fireEvent.click(within(scope).getByRole('combobox', { name }));
  const o = await screen.findByRole('option', { name: option });
  fireEvent.pointerDown(o, { pointerType: 'mouse' });
  fireEvent.click(o);
};
const href = (el: HTMLElement) => decodeURIComponent((el.tagName === 'A' ? el : el.closest('a'))?.getAttribute('href') ?? '');

/** The watches or one watch at Market's address, as its route picks them, reading the search from the router so an
    action's move lands, with the action layer bound. */
function show(at: string) {
  const Live = () => {
    const s = useSearch({ strict: false }) as ListeningSearch;
    return s.watch ? <ListeningPage search={s} /> : <WatchesSection q={s.q} />;
  };
  const root = createRootRoute({ component: Outlet });
  const page = createRoute({
    getParentRoute: () => root,
    path: '/company/market',
    validateSearch: validateListeningSearch,
    component: () => (
      <>
        <Live />
        <ActionsRoot dot={() => null} fold={() => {}} />
      </>
    ),
  });
  const router = createRouter({ routeTree: root.addChildren([page]), history: createMemoryHistory({ initialEntries: [at] }) });
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  return router;
}

const watch = (over: Partial<Routine> = {}) =>
  ({
    id: 'w1',
    name: 'Mentions of us',
    enabled: true,
    can_edit: true,
    can_pause: true,
    owner_id: 'human:me',
    trigger: { type: 'listening', sources: [{ id: 'a', kind: 'search', site: 'reddit.com', target: 'raised bed' }], rules: [], limits: [{ count: 10, per: 'day' }], at: '08:00', tz: 'UTC' },
    steps: [],
    ...over,
  }) as unknown as Routine;

describe('The watches', () => {
  it('lists each watch, opening it', async () => {
    record();
    queryClient.setQueryData(watchesQuery.queryKey, [watch()]);
    show('/company/market');
    const row = await screen.findByTitle('Mentions of us');
    expect(href(row)).toBe('/company/market?watch=w1');
    expect(within(row).getByText('1 source')).toBeTruthy();
    expect(within(row).getByText('10 a day')).toBeTruthy();
  });

  it('with none says so @s516', async () => {
    record();
    queryClient.setQueryData(watchesQuery.queryKey, []);
    show('/company/market');
    expect(await screen.findByText('No watches yet')).toBeTruthy();
  });

  it('the watches are searched in the address, and one not reading says so @s516', async () => {
    record();
    queryClient.setQueryData(watchesQuery.queryKey, [watch({ listening: { dot: 'hollow' } }), watch({ id: 'w2', name: 'Seed talk', trigger: { type: 'listening', sources: [], limits: [] } as Routine['trigger'] })]);
    show('/company/market?q=raised');
    const row = await screen.findByTitle('Mentions of us');
    expect(within(row).getByText('Not reading')).toBeTruthy();
    expect(screen.queryByTitle('Seed talk')).toBeNull();
    expect(validateListeningSearch({ q: 'raised' })).toEqual({ q: 'raised' });
  });

  it('adds a watch, off and with no sources, and opens its sources; a paused one is marked @s516', async () => {
    const sent = record((url, method) => (method === 'POST' && url.endsWith('/api/v2/automations') ? ok(watch({ id: 'w9', name: 'Seed talk', enabled: false })) : nothing()));
    queryClient.setQueryData(watchesQuery.queryKey, [watch({ enabled: false })]);
    const router = show('/company/market');
    expect((await screen.findByTitle('Mentions of us')).className).toContain('is-off');
    fireEvent.click(screen.getByRole('button', { name: 'Add watch' }));
    const dialog = await screen.findByRole('dialog', { name: 'Add watch' });
    fireEvent.change(within(dialog).getByRole('textbox', { name: 'Name' }), { target: { value: 'Seed talk' } });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Add' }));
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0]!.body).toMatchObject({ name: 'Seed talk', enabled: false, trigger: { type: 'listening', sources: [] } });
    await waitFor(() => expect(router.state.location.search).toMatchObject({ watch: 'w9', tab: 'sources' }));
  });
});

describe('One watch', () => {
  it('shows the health of a source when its storage id differs from its trigger key', async () => {
    const w = watch({ trigger: { type: 'listening', sources: [{ id: 'release-feed', kind: 'github', target: 'sample/widgets' }] } as Routine['trigger'] });
    queryClient.setQueryData(watchesQuery.queryKey, [w]);
    record((url) => {
      if (url.endsWith('/automations/w1')) return ok(w);
      if (url.startsWith('/api/v2/listening/sources?')) return ok({ sources: [{ id: 'db-source-1', key: 'release-feed', kind: 'github', status: 'blocked' }] });
      return nothing();
    });
    show('/company/market?watch=w1&tab=sources');
    const source = within(await screen.findByTitle('sample/widgets'));
    expect(await source.findByText('Blocked')).toBeTruthy();
  });

  it('its sources, and Add source puts one in its trigger @s540', async () => {
    const sent = record((url, method) => (method === 'PATCH' && url.endsWith('/automations/w1') ? ok(watch()) : nothing()));
    queryClient.setQueryData(watchQuery('w1').queryKey, watch());
    show('/company/market?watch=w1&tab=sources');
    expect(within(await screen.findByRole('region', { name: 'Sources' })).getByTitle('raised bed')).toBeTruthy();
    expect(screen.getByRole('link', { name: 'Matches' })).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Add source' }));
    const dialog = await screen.findByRole('dialog', { name: 'Add source' });
    fireEvent.change(within(dialog).getByRole('textbox', { name: 'Words' }), { target: { value: 'seed kit' } });
    fireEvent.change(within(dialog).getByRole('textbox', { name: 'Site' }), { target: { value: 'reddit.com' } });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Add' }));
    await waitFor(() => expect(sent).toHaveLength(1));
    const sources = (sent[0]!.body as { trigger: { sources: { kind: string; target: string; site?: string }[] } }).trigger.sources;
    expect(sources).toHaveLength(2);
    expect(sources[1]).toMatchObject({ kind: 'search', target: 'seed kit', site: 'reddit.com' });
  });

  it('renamed, its rules changed, and a GitHub source added; a push source is not Tico’s @s540', async () => {
    const sent = record((url, method) => (method === 'PATCH' && url.endsWith('/automations/w1') ? ok(watch()) : nothing()));
    queryClient.setQueryData(watchQuery('w1').queryKey, watch());
    show('/company/market?watch=w1&tab=sources');
    await screen.findByRole('region', { name: 'Sources' });
    fireEvent.click(screen.getByRole('button', { name: 'More' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Edit' }));
    const dialog = await screen.findByRole('dialog', { name: 'Edit watch' });
    fireEvent.change(within(dialog).getByRole('textbox', { name: 'Name' }), { target: { value: 'Brand mentions' } });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Add rule' }));
    const rule = within(dialog).getByRole('group', { name: 'Rule 1' });
    fireEvent.change(within(rule).getByRole('textbox', { name: 'Tag' }), { target: { value: 'asks' } });
    fireEvent.change(within(rule).getByRole('textbox', { name: 'Sentence' }), { target: { value: 'Someone asks for a kit' } });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0]!.body).toMatchObject({
      name: 'Brand mentions',
      trigger: { type: 'listening', rules: [{ do: 'keep', tag: 'asks', text: 'Someone asks for a kit' }], limits: [{ count: 10, per: 'day' }] },
    });

    await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Edit watch' })).toBeNull());
    fireEvent.click(screen.getByRole('button', { name: 'Add source' }));
    const add = await screen.findByRole('dialog', { name: 'Add source' });
    fireEvent.click(within(within(add).getByRole('group', { name: 'Kind' })).getByRole('button', { name: 'GitHub' }));
    fireEvent.change(within(add).getByRole('textbox', { name: 'Repository' }), { target: { value: 'https://github.com/acme/widgets' } });
    await pick('Follow', 'Releases', add);
    fireEvent.click(within(add).getByRole('button', { name: 'Add' }));
    await waitFor(() => expect(sent).toHaveLength(2));
    const sources = (sent[1]!.body as { trigger: { sources: unknown[] } }).trigger.sources;
    expect(sources[1]).toMatchObject({ kind: 'github', site: 'github', target: 'acme/widgets', follow: 'releases' });
    expect((await run('listening.addSource', { watch: 'w1', kind: 'push', site: 'Support form' }, { via: 'tico' })).ok).toBe(false);
  });

  it('an ended watch says so on its row and page, and Edit saves a later end with its other edits', async () => {
    const endsAt = new Date(2026, 10, 29).toISOString();
    const ended = `Ended ${fmtDate(new Date(2026, 10, 28, 12))}`;
    const sent = record((url, method) => (method === 'PATCH' && url.endsWith('/automations/w1') ? ok(watch({ ends_at: new Date(2026, 11, 1).toISOString() })) : nothing()));
    queryClient.setQueryData(watchesQuery.queryKey, [watch({ ended: true, ends_at: endsAt })]);
    queryClient.setQueryData(watchQuery('w1').queryKey, watch({ ended: true, ends_at: endsAt }));
    const router = show('/company/market');
    expect(within(await screen.findByTitle('Mentions of us')).getByText(ended)).toBeTruthy();
    await router.navigate({ to: '/company/market', search: { watch: 'w1', tab: 'sources' } });
    await screen.findByRole('region', { name: 'Sources' });
    expect(screen.getAllByText(ended).length).toBeGreaterThan(0);
    fireEvent.click(screen.getByRole('button', { name: 'More' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Edit' }));
    const dialog = await screen.findByRole('dialog', { name: 'Edit watch' });
    fireEvent.click(within(dialog).getByRole('button', { name: /^Ends/ }));
    fireEvent.click(await screen.findByRole('button', { name: 'Monday, November 30' }));
    expect(sent).toHaveLength(0); // kept in the dialog until Save, so Cancel drops it
    fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0]).toMatchObject({ method: 'PATCH', body: { name: 'Mentions of us', ends_at: new Date(2026, 11, 1).toISOString() } });
    await waitFor(() => expect(queryClient.getQueryData<Routine>(watchQuery('w1').queryKey)?.ends_at).toBe(new Date(2026, 11, 1).toISOString()));
  });

  it('a name-only Save leaves an end date that arrived while Edit was open; the end is never Tico’s', async () => {
    const ends = new Date(2026, 11, 1).toISOString();
    let refreshed = false;
    const sent = record((url) => (url.endsWith('/automations/w1') ? ok(watch(refreshed ? { ends_at: ends } : {})) : nothing()));
    queryClient.setQueryData(watchQuery('w1').queryKey, watch());
    show('/company/market?watch=w1&tab=sources');
    await screen.findByRole('region', { name: 'Sources' });
    fireEvent.click(screen.getByRole('button', { name: 'More' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Edit' }));
    const dialog = await screen.findByRole('dialog', { name: 'Edit watch' });
    refreshed = true; // someone else set an end while the dialog is open
    await act(() => queryClient.refetchQueries({ queryKey: watchQuery('w1').queryKey }));
    expect(queryClient.getQueryData<Routine>(watchQuery('w1').queryKey)?.ends_at).toBe(ends);
    fireEvent.change(within(dialog).getByRole('textbox', { name: 'Name' }), { target: { value: 'Brand mentions' } });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0]!.body).not.toHaveProperty('ends_at');
    expect((await run('listening.update', { watch: 'w1', endsAt: null }, { via: 'tico' })).ok).toBe(false);
    expect((await run('listening.edit', { watch: 'w1', endsAt: null }, { via: 'tico' })).ok).toBe(false);
  });

  it('with no matches says so in the page, and one that failed has Try again @s540', async () => {
    let n = 0;
    record((u) => (u.includes('/listening/items') ? (n++ ? ok({ items: [] }) : { status: 409, body: { error: { code: 'boom', detail: 'boom' } } }) : nothing()));
    queryClient.setQueryData(watchQuery('w1').queryKey, watch({ trigger: { type: 'listening', sources: [] } as unknown as Routine['trigger'] }));
    show('/company/market?watch=w1');
    fireEvent.click(await screen.findByRole('button', { name: 'Try again' }));
    expect(await screen.findByText('No matches yet')).toBeTruthy();
  });

  it('with more matches than a page says how many of how many, and Show more reads on until all are shown', async () => {
    const at = new Date(Date.now() - 3 * 86_400_000).toISOString();
    const match = (n: number) => ({ id: `m${n}`, source: 'r1', site: 'Reddit', title: `Post ${n}`, text: '', status: 'kept', created_at: at, posted_at: at });
    const asked: string[] = [];
    record((u) => {
      if (!u.includes('/listening/items')) return nothing();
      asked.push(u);
      const from = u.includes('cursor=c100') ? 100 : 0;
      const items = Array.from({ length: from ? 50 : 100 }, (_, i) => match(from + i));
      return ok({ items, total: 150, counts: { kept: 150 }, next_cursor: from ? null : 'c100' });
    });
    queryClient.setQueryData(watchQuery('w1').queryKey, watch());
    show('/company/market?watch=w1');
    expect(await screen.findByText('Showing 100 of 150')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Show more' }));
    expect(await screen.findByText('Showing 150 of 150')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Show more' })).toBeNull();
    expect(asked.map((u) => new URL(u, 'http://x').searchParams.get('cursor'))).toEqual([null, 'c100']);
  });

  it('a link to a match past the first page reads on until that match opens', async () => {
    // Each day group stays at 100 or fewer, so all its rows are drawn (a longer group scrolls in a virtual list).
    const at = (n: number) => new Date(Date.now() - (n < 100 ? 3 : 0) * 86_400_000).toISOString();
    const match = (n: number) => ({ id: `m${n}`, source: 'r1', site: 'Reddit', title: `Post ${n}`, text: `Text of post ${n}`, status: 'kept', created_at: at(n), posted_at: at(n) });
    record((u) => {
      if (!u.includes('/listening/items')) return nothing();
      const from = u.includes('cursor=c100') ? 100 : 0;
      return ok({ items: Array.from({ length: from ? 50 : 100 }, (_, i) => match(from + i)), total: 150, counts: { kept: 150 }, next_cursor: from ? null : 'c100' });
    });
    queryClient.setQueryData(watchQuery('w1').queryKey, watch());
    show('/company/market?watch=w1&match=m120');
    expect(await screen.findByText('Text of post 120')).toBeTruthy();
  });

  it('a later page that fails keeps the loaded matches, stops reading on, and Try again reads it', async () => {
    const at = (n: number) => new Date(Date.now() - (n < 100 ? 3 : 0) * 86_400_000).toISOString();
    const match = (n: number) => ({ id: `m${n}`, source: 'r1', site: 'Reddit', title: `Post ${n}`, text: `Text of post ${n}`, status: 'kept', created_at: at(n), posted_at: at(n) });
    let second = 0;
    record((u) => {
      if (!u.includes('/listening/items')) return nothing();
      if (!u.includes('cursor=c100')) return ok({ items: Array.from({ length: 100 }, (_, i) => match(i)), total: 150, counts: { kept: 150 }, next_cursor: 'c100' });
      return second++ ? ok({ items: Array.from({ length: 50 }, (_, i) => match(100 + i)), total: 150, counts: { kept: 150 }, next_cursor: null }) : { status: 503, body: { error: { code: 'busy', detail: 'busy' } } };
    });
    queryClient.setQueryData(watchQuery('w1').queryKey, watch());
    show('/company/market?watch=w1&match=m120');
    const retry = await screen.findByRole('button', { name: 'Try again' });
    expect(screen.getByText('Post 5')).toBeTruthy();
    expect(screen.getByText('Showing 100 of 150')).toBeTruthy();
    await new Promise((r) => setTimeout(r, 50));
    expect(second).toBe(1);
    fireEvent.click(retry);
    expect(await screen.findByText('Text of post 120')).toBeTruthy();
    expect(second).toBe(2);
  });

  it('does not render Open source link for non-http(s) match URLs', async () => {
    const at = new Date().toISOString();
    record((u) => {
      if (!u.includes('/listening/items')) return nothing();
      return ok({
        items: [{ id: 'm1', source: 'r1', site: 'Reddit', title: 'Bad link', text: 'Malicious payload', url: 'javascript:alert(1)', status: 'kept', created_at: at, posted_at: at }],
        total: 1,
        counts: { kept: 1 },
        next_cursor: null,
      });
    });
    queryClient.setQueryData(watchQuery('w1').queryKey, watch());
    show('/company/market?watch=w1&match=m1');
    expect(await screen.findByText('Malicious payload')).toBeTruthy();
    expect(screen.queryByRole('link', { name: 'Open source' })).toBeNull();
  });
});

/** The app's own Market route and the old Listening and Strategy › Market addresses, as the route tree mounts them, with the loaders' query client. */
function app(at: string) {
  const root = createRootRouteWithContext<{ queryClient: typeof queryClient }>()({
    component: () => (
      <>
        <Outlet />
        <ActionsRoot dot={() => null} fold={() => {}} />
      </>
    ),
  });
  const routeTree = root.addChildren([
    marketRoute.update({ getParentRoute: () => root, id: '/company/market', path: '/company/market' } as never),
    oldListeningRoute.update({ getParentRoute: () => root, id: '/company/listening', path: '/company/listening' } as never),
    strategyTabRoute.update({ getParentRoute: () => root, id: '/company/strategy_/$tab', path: '/company/strategy/$tab' } as never),
  ]);
  const router = createRouter({ routeTree, context: { queryClient }, history: createMemoryHistory({ initialEntries: [at] }) });
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  return router;
}

describe("Market's address", () => {
  it('an old Listening link opens Market with its watch, tab, match and search, replacing itself', async () => {
    record();
    queryClient.setQueryData(watchQuery('w1').queryKey, watch());
    const router = app('/company/listening?watch=w1&match=m1&tab=sources&q=foo');
    await waitFor(() => expect(router.state.location.pathname).toBe('/company/market'));
    expect(router.state.location.search).toEqual({ watch: 'w1', tab: 'sources', match: 'm1', q: 'foo' });
    expect(router.history.length).toBe(1);
    const list = app('/company/listening?q=raised');
    await waitFor(() => expect(list.state.location.pathname).toBe('/company/market'));
    expect(list.state.location.search).toEqual({ q: 'raised' });
  });

  it("Strategy's old Market tab opens Market with its panel, an id with spaces included", async () => {
    record();
    const router = app('/company/strategy/market?panel=segment:s1');
    await waitFor(() => expect(router.state.location.pathname).toBe('/company/market'));
    expect(router.state.location.search).toEqual({ panel: 'segment:s1' });
    const spaced = app(`/company/strategy/market?panel=${encodeURIComponent('segment:seed market')}`);
    await waitFor(() => expect(spaced.state.location.pathname).toBe('/company/market'));
    expect(spaced.state.location.search).toEqual({ panel: 'segment:seed market' });
  });

  it('both old addresses keep the thread beside the page and an open task through the redirect', async () => {
    record();
    queryClient.setQueryData(watchQuery('w1').queryKey, watch());
    const thread = 'chat=thread%3Ath1&via=thread&task=12';
    const listening = app(`/company/listening?watch=w1&match=m1&${thread}`);
    await waitFor(() => expect(listening.state.location.pathname).toBe('/company/market'));
    expect(listening.state.location.search).toEqual({ watch: 'w1', match: 'm1', chat: 'thread:th1', via: 'thread', task: 12 });
    cleanup();
    const strategy = app(`/company/strategy/market?panel=definition&v=2&${thread}`);
    await waitFor(() => expect(strategy.state.location.pathname).toBe('/company/market'));
    expect(strategy.state.location.search).toEqual({ panel: 'definition', chat: 'thread:th1', via: 'thread', task: 12 });
  });

  it('clears a word the address parsed as something other than text, and draws Market', async () => {
    record();
    queryClient.setQueryData(watchesQuery.queryKey, [watch()]);
    const router = app('/company/market?watch=true&panel=42&tab=sources&match=7');
    expect(await screen.findByRole('region', { name: 'Watches' })).toBeTruthy();
    expect(router.state.matches.find((m) => m.routeId === '/company/market')?.search).toEqual({});
    expect(screen.getByRole('heading', { level: 1, name: 'Market' })).toBeTruthy();
  });

  it('?watch= opens that watch and its match in place of the market', async () => {
    const at = new Date().toISOString();
    record((u) =>
      u.includes('/listening/items')
        ? ok({ items: [{ id: 'm1', source: 'r1', site: 'Reddit', title: 'Price talk', text: 'Too dear for us', status: 'kept', created_at: at, posted_at: at }], total: 1, counts: { kept: 1 }, next_cursor: null })
        : nothing(),
    );
    queryClient.setQueryData(watchQuery('w1').queryKey, watch());
    app('/company/listening?watch=w1&match=m1');
    expect(await screen.findByRole('heading', { level: 1, name: 'Mentions of us' })).toBeTruthy();
    await waitFor(() => expect(document.querySelector('article.match-open[data-target="match:m1"]')?.textContent).toContain('Too dear for us'));
    expect(screen.queryByRole('region', { name: 'Watches' })).toBeNull();
    expect(screen.queryByRole('heading', { level: 1, name: 'Market' })).toBeNull();
  });

  it('a market never set up still lists the watches to someone who is not the owner', async () => {
    record((u) => {
      if (u.includes('/market/entities')) return ok({ total: 0, entities: [] });
      if (u.includes('/market/spend')) return ok({ segments: [] });
      if (u.includes('/market/briefings/latest')) return ok({ briefing: null });
      return nothing();
    });
    queryClient.setQueryData(watchesQuery.queryKey, [watch()]);
    app('/company/market');
    expect(await screen.findByText('Nothing here yet')).toBeTruthy();
    const watches = screen.getByRole('region', { name: 'Watches' });
    expect(href(within(watches).getByTitle('Mentions of us'))).toBe('/company/market?watch=w1');
    expect(screen.getByRole('heading', { level: 1, name: 'Market' })).toBeTruthy();
  });
});
