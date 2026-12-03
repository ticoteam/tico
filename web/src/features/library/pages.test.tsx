import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRoute, createRouter, Outlet, RouterProvider } from '@tanstack/react-router';
import { cleanup, render, screen, within } from '@testing-library/react';
import type { ReactNode } from 'react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { queryClient } from '@/data';
import { PagesPage } from './PagesPage';

/* Pages: the list's rows. Made-up pages only. */

// jsdom lays nothing out, so the virtual list would draw no rows: here it draws them all (its own tests cover the rest).
vi.mock('@/kit/VirtualList', () => ({
  VirtualList: <T,>({ items, getKey, renderItem, label }: { items: readonly T[]; getKey: (t: T) => string; renderItem: (t: T, i: number) => ReactNode; label?: string }) => (
    <div role="list" aria-label={label}>
      {items.map((t, i) => (
        <div key={getKey(t)}>{renderItem(t, i)}</div>
      ))}
    </div>
  ),
}));
vi.mock('@/tico/dot', () => ({ Dot: () => <span className="dot" />, dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null } }));

const page = (over: Record<string, unknown>) => ({
  file_id: 'f1',
  title: 'Launch report',
  bot_id: 'bot:writer',
  bot_name: 'Writer',
  version: 3,
  updated_at: '2026-11-30T10:00:00Z',
  updated_by: 'bot:writer',
  updated_by_name: 'Writer',
  cadence: 'none',
  as_of: null,
  stale_days: null,
  replaced_by_id: null,
  archived: false,
  task_id: null,
  src: null,
  writers: [{ actor: 'bot:writer', name: 'Writer', versions: 3, last_at: '2026-11-30T10:00:00Z' }],
  ...over,
});

beforeAll(() => queryClient.setDefaultOptions({ queries: { ...queryClient.getDefaultOptions().queries, retry: false } }));
beforeEach(() => {
  queryClient.clear();
  queryClient.setQueryData(['me'], { id: 'human:me', email: '', role: 'person', slug: null });
  queryClient.setQueryData(['directory'], { actors: [], byId: {} });
  const pages = [page({}), page({ file_id: 'f2', title: 'Creative library', has_app: true, live: true })];
  vi.stubGlobal('fetch', async (url: string) => {
    const body = String(url).includes('/api/v2/tags') ? { tags: [] } : { pages, next_cursor: null };
    return new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });
  });
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

function at(path: string, node: ReactNode) {
  const root = createRootRoute({ component: Outlet });
  const route = createRoute({ getParentRoute: () => root, path: path.split('?')[0] ?? '/', component: () => node });
  const any = createRoute({ getParentRoute: () => root, path: '$', component: () => null });
  const router = createRouter({ routeTree: root.addChildren([route, any]), history: createMemoryHistory({ initialEntries: [path] }) });
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
}

describe('Pages list', () => {
  it('draws each row as the library row: its kind as the lead, the title, its marks, who wrote it and when', async () => {
    at('/library/pages', <PagesPage search={{}} />);
    const app = (await screen.findByText('Creative library')).closest('.page-line') as HTMLElement;
    const plain = screen.getByText('Launch report').closest('.page-line') as HTMLElement;

    // the lead tells an app from a page, so the title starts on the heading's edge, not 24px left of it
    expect(app.querySelector(':scope > .lead')?.getAttribute('title')).toBe('App');
    expect(plain.querySelector(':scope > .lead')?.getAttribute('title')).toBe('Page');
    expect(app.querySelector(':scope > .lead')?.innerHTML).not.toBe(plain.querySelector(':scope > .lead')?.innerHTML);
    // the e2e journey finds an app page by its row and its App tag
    expect(within(app).getByText('App').classList.contains('tag')).toBe(true);
    expect(within(app).getByText('Live').classList.contains('tag')).toBe(true);
    expect(within(plain).queryByText('App')).toBeNull();
    // who wrote the current version, and when
    expect(within(plain).getByRole('img', { name: /Writer/ })).toBeTruthy();
    expect(plain.querySelector('time.row-age')?.getAttribute('datetime')).toBe('2026-11-30T10:00:00.000Z');
  });

  it('draws a row whose times a Date cannot read (an import\'s compact ISO) without an age instead of failing', async () => {
    const pages = [page({ updated_at: '20261130T100000Z', writers: [{ actor: 'bot:writer', name: 'Writer', versions: 1, last_at: '20261130T100000Z' }] })];
    vi.stubGlobal('fetch', async () => new Response(JSON.stringify({ pages, next_cursor: null, tags: [] }), { status: 200, headers: { 'Content-Type': 'application/json' } }));
    at('/library/pages', <PagesPage search={{}} />);
    const row = (await screen.findByText('Launch report')).closest('.page-line') as HTMLElement;
    expect(row.querySelector('time')).toBeNull();
    expect(within(row).getByRole('img', { name: /Writer/ })).toBeTruthy();
  });

  it('names who wrote the current version when searching, as the list does', async () => {
    // the search read has no updated_by: its writers come newest first, whatever form their times take
    const results = [{
      id: 'f1', title: 'Launch report', kind: 'html', library_kind: 'page', bot: 'bot:writer', bot_name: 'Writer', version: 4,
      updated_at: '2026-11-30T10:00:00Z', url: null, page: true, excerpt: '', score: 1,
      writers: [
        { actor: 'bot:editor', name: 'Editor', versions: 1, last_at: '2026-11-30T10:00:00Z' },
        { actor: 'bot:writer', name: 'Writer', versions: 3, last_at: '20261201T100000Z' },
      ],
    }];
    vi.stubGlobal('fetch', async () => new Response(JSON.stringify({ results, pages: [], next_cursor: null, tags: [] }), { status: 200, headers: { 'Content-Type': 'application/json' } }));
    at('/library/pages?q=launch', <PagesPage search={{ q: 'launch' }} />);
    const row = (await screen.findByText('Launch report')).closest('.page-line') as HTMLElement;
    expect(within(row).getByRole('img', { name: /Editor/ })).toBeTruthy();
    expect(row.querySelector('time')?.getAttribute('datetime')).toBe('2026-11-30T10:00:00.000Z');
  });
});
