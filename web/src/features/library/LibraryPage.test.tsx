import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRoute, createRouter, Outlet, RouterProvider } from '@tanstack/react-router';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { configQuery, queryClient } from '@/data';
import { pageVersionQuery } from '@/features/task/routing';
import { agentsQuery, groupsQuery, peopleQuery } from '@/features/team/routing';
import { LibraryPage } from './LibraryPage';
import { PageActionDialog } from './PageActionDialog';
import { fileVersionsQuery, libraryPageQuery } from './queries';

vi.mock('@/tico/dot', () => ({ Dot: () => <span className="dot" />, dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null } }));

beforeAll(() => queryClient.setDefaultOptions({ queries: { ...queryClient.getDefaultOptions().queries, retry: false } }));
beforeEach(() => {
  queryClient.clear();
  queryClient.setQueryData(['me'], { id: 'human:me', email: '', role: 'person', slug: null });
  queryClient.setQueryData(['directory'], { actors: [], byId: {} });
  queryClient.setQueryData(configQuery.queryKey, {} as never);
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

function at(path: string, node: ReactNode) {
  const root = createRootRoute({ component: Outlet });
  const page = createRoute({ getParentRoute: () => root, path: path.split('?')[0] ?? '/', component: () => node });
  const any = createRoute({ getParentRoute: () => root, path: '$', component: () => null });
  const router = createRouter({ routeTree: root.addChildren([page, any]), history: createMemoryHistory({ initialEntries: [path] }) });
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  return router;
}

describe('LibraryPage sandbox', () => {
  const seedPage = () => {
    queryClient.setQueryData(libraryPageQuery('p1').queryKey, {
      page: {
        id: 'p1',
        title: 'Launch report',
        version: 2,
        archived: false,
        src: null,
        app: false,
        updated_at: '2026-11-01T00:00:00Z',
        may_write: true,
      },
      can_manage: true,
      can_delete: true,
    } as never);
    queryClient.setQueryData(fileVersionsQuery('p1').queryKey, [
      { version: 2, current: true, name: 'report.html', size: 50, mime: 'text/html', actor: null, created_at: '2026-11-02T00:00:00Z', url: '' },
      { version: 1, current: false, name: 'report.html', size: 40, mime: 'text/html', actor: null, created_at: '2026-11-01T00:00:00Z', url: '' },
    ]);
    queryClient.setQueryData(pageVersionQuery('p1', 2).queryKey, '<p>Updated report</p>');
    queryClient.setQueryData(pageVersionQuery('p1', 1).queryKey, '<p>Initial report</p>');
  };

  it('omits allow-scripts from sandbox when rendering an unmarked srcDoc page, and keeps it only when marked (comparing versions)', async () => {
    seedPage();
    at('/library/pages?file=p1', <LibraryPage id="p1" search={{ file: 'p1' }} />);
    await waitFor(() => expect(document.querySelector('iframe[title="Launch report"]')).toBeTruthy());
    const unmarked = document.querySelector('iframe[title="Launch report"]')!;
    expect(unmarked.getAttribute('sandbox')).not.toContain('allow-scripts');
    expect(unmarked.getAttribute('sandbox')).toContain('allow-popups');
    expect(unmarked.getAttribute('srcdoc')).not.toContain('<script');
    expect(unmarked.getAttribute('srcdoc')).toContain("script-src 'none'");
    cleanup();

    at('/library/pages?file=p1&vs=1', <LibraryPage id="p1" search={{ file: 'p1', vs: 1 }} />);
    await waitFor(() => expect(document.querySelector('iframe[title="Launch report"]')).toBeTruthy());
    const marked = document.querySelector('iframe[title="Launch report"]')!;
    expect(marked.getAttribute('sandbox')).toContain('allow-scripts');
    expect(marked.getAttribute('srcdoc')).toMatch(/<script nonce="[a-z0-9]+">/);
  });

  it('says when without middle dots, offers its versions in the head, and marks an archived page', async () => {
    seedPage();
    const shown = queryClient.getQueryData(libraryPageQuery('p1').queryKey) as { page: Record<string, unknown> };
    queryClient.setQueryData(libraryPageQuery('p1').queryKey, { ...shown, page: { ...shown.page, archived: true } } as never);
    const router = at('/library/pages?file=p1', <LibraryPage id="p1" search={{ file: 'p1' }} />);
    const pick = await screen.findByRole('button', { name: 'v2, versions' });
    const head = pick.closest('header')!;
    expect(head.textContent).not.toContain('·');
    expect(pick.textContent).toBe('v2');
    expect(document.querySelector('.page-meta time')?.getAttribute('datetime')).toBe('2026-11-02T00:00:00.000Z');
    expect(screen.getByText('Archived').classList.contains('pill')).toBe(true);

    fireEvent.click(pick);
    fireEvent.click(await screen.findByRole('menuitem', { name: /v1/ }));
    await waitFor(() => expect(router.state.location.search).toMatchObject({ file: 'p1', v: 1 }));
  });

  it('draws a page whose times a Date cannot read (an import\'s compact ISO) without an age instead of failing', async () => {
    seedPage();
    const shown = queryClient.getQueryData(libraryPageQuery('p1').queryKey) as { page: Record<string, unknown> };
    queryClient.setQueryData(libraryPageQuery('p1').queryKey, { ...shown, page: { ...shown.page, updated_at: '20261130T100000Z' } } as never);
    const versions = queryClient.getQueryData(fileVersionsQuery('p1').queryKey)!;
    queryClient.setQueryData(fileVersionsQuery('p1').queryKey, versions.map((v) => ({ ...v, created_at: '20261130T100000Z' })));
    at('/library/pages?file=p1', <LibraryPage id="p1" search={{ file: 'p1' }} />);
    const pick = await screen.findByRole('button', { name: 'v2, versions' });
    expect(document.querySelector('.page-meta')).toBeTruthy();
    expect(document.querySelector('.page-meta time')).toBeNull();
    fireEvent.click(pick);
    expect(await screen.findByRole('menuitem', { name: /v1/ })).toBeTruthy();
  });

  describe('on a phone', () => {
    beforeEach(() => { document.documentElement.dataset.layout = 'cards'; });
    afterEach(() => { delete document.documentElement.dataset.layout; });

    it('keeps Latest and Close changes in Page actions, so the head has room for the menu', async () => {
      seedPage();
      const router = at('/library/pages?file=p1&v=1', <LibraryPage id="p1" search={{ file: 'p1', v: 1 }} />);
      const menu = await screen.findByRole('button', { name: 'Page actions' });
      expect(screen.queryByRole('button', { name: 'Latest' })).toBeNull();
      fireEvent.click(menu);
      fireEvent.click(await screen.findByRole('menuitem', { name: 'Latest' }));
      await waitFor(() => expect(router.state.location.search).toEqual({ file: 'p1' }));
    });
  });

  it('shows Same as <container> and a one-click Convert button for pre-migration pages', async () => {
    seedPage();
    const shown = queryClient.getQueryData(libraryPageQuery('p1').queryKey) as { page: Record<string, unknown> };
    queryClient.setQueryData(libraryPageQuery('p1').queryKey, {
      ...shown,
      can_convert: true,
      can_share: true,
      page: {
        ...shown.page,
        file_id: 'p1',
        audience: null,
        audience_mode: 'inherit',
        audience_container: { kind: 'bot', id: 'legal-desk', label: 'Legal desk' },
      },
    } as never);
    const calls: Array<{ url: string; method: string }> = [];
    vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
      calls.push({ url: String(url), method: init?.method ?? 'GET' });
      return new Response(
        JSON.stringify({
          converted: true,
          can_manage: true,
          can_share: true,
          can_convert: false,
          can_request_access: false,
          page: { ...shown.page, file_id: 'p1', audience_mode: 'listed', audience: { everyone: false, people: ['ben'], teams: [], bots: [] } },
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      );
    });
    at('/library/pages?file=p1', <LibraryPage id="p1" search={{ file: 'p1' }} />);
    expect(await screen.findByText('Same as Legal desk')).toBeTruthy();
    const convertBtn = screen.getByRole('button', { name: 'Convert' });
    fireEvent.click(convertBtn);
    await waitFor(() =>
      expect(calls.some((c) => c.url.includes('/api/v2/pages/p1/convert') && c.method === 'POST')).toBe(true),
    );
  });

  it('offers one-click Share with participants when share_offer.can_share is true', async () => {
    seedPage();
    const shown = queryClient.getQueryData(libraryPageQuery('p1').queryKey) as { page: Record<string, unknown> };
    queryClient.setQueryData(libraryPageQuery('p1').queryKey, {
      ...shown,
      can_share: true,
      can_request_access: false,
      share_offer: { target: 'task:t1', missing_count: 2, can_share: true, can_request_access: false },
      page: { ...shown.page, file_id: 'p1', audience_mode: 'listed' },
    } as never);
    const calls: Array<{ url: string; method: string; body?: string }> = [];
    vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
      calls.push({ url: String(url), method: init?.method ?? 'GET', body: typeof init?.body === 'string' ? init.body : undefined });
      return new Response(
        JSON.stringify({
          target: 'task:t1',
          added: { people: ['cara'], teams: [], bots: [] },
          can_manage: true,
          can_share: true,
          can_convert: false,
          can_request_access: false,
          page: { ...shown.page, file_id: 'p1', audience_mode: 'listed' },
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      );
    });
    at('/library/pages?file=p1', <LibraryPage id="p1" search={{ file: 'p1' }} />);
    const shareBtn = await screen.findByRole('button', { name: 'Share (2)' });
    fireEvent.click(shareBtn);
    await waitFor(() =>
      expect(
        calls.some(
          (c) => c.url.includes('/api/v2/pages/p1/share') && c.method === 'POST' && c.body?.includes('task:t1'),
        ),
      ).toBe(true),
    );
  });

  it('offers Request access for non-maintainers and calls request-access', async () => {
    seedPage();
    const shown = queryClient.getQueryData(libraryPageQuery('p1').queryKey) as { page: Record<string, unknown> };
    queryClient.setQueryData(libraryPageQuery('p1').queryKey, {
      ...shown,
      can_manage: false,
      can_share: false,
      can_request_access: true,
      page: { ...shown.page, file_id: 'p1', audience_mode: 'listed' },
    } as never);
    const calls: Array<{ url: string; method: string }> = [];
    vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
      calls.push({ url: String(url), method: init?.method ?? 'GET' });
      return new Response(
        JSON.stringify({ requested: true, can_share: false, can_request_access: true }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      );
    });
    at('/library/pages?file=p1', <LibraryPage id="p1" search={{ file: 'p1' }} />);
    const reqBtn = await screen.findByRole('button', { name: 'Request access' });
    fireEvent.click(reqBtn);
    await waitFor(() =>
      expect(calls.some((c) => c.url.includes('/api/v2/pages/p1/request-access') && c.method === 'POST')).toBe(true),
    );
    expect(await screen.findByRole('button', { name: 'Access requested' })).toBeTruthy();
  });

  it('shows Same as <container> and Convert in PageActionDialog for a pre-migration inherited Listed page', async () => {
    queryClient.setQueryData(agentsQuery.queryKey, [] as never);
    queryClient.setQueryData(peopleQuery.queryKey, [] as never);
    queryClient.setQueryData(groupsQuery.queryKey, [] as never);
    const shown = {
      page: {
        file_id: 'p1',
        title: 'Legacy Listed',
        bot_id: 'legal',
        bot_name: 'Legal desk',
        version: 1,
        updated_at: '2026-11-01T00:00:00Z',
        updated_by: 'human:ben',
        cadence: 'none',
        as_of: null,
        stale_days: null,
        replaced_by_id: null,
        archived: false,
        task_id: null,
        src: null,
        audience_mode: 'inherit',
        audience_container: { kind: 'bot', id: 'legal', label: 'Legal desk' },
        audience: { everyone: false, people: ['ben'], teams: [], bots: [] },
      },
      can_manage: true,
      can_convert: true,
      can_share: true,
    } as never;
    const calls: Array<{ url: string; method: string }> = [];
    vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
      calls.push({ url: String(url), method: init?.method ?? 'GET' });
      if (String(url).includes('/convert')) {
        return new Response(
          JSON.stringify({
            converted: true,
            can_manage: true,
            can_share: true,
            can_convert: false,
            can_request_access: false,
            page: { ...(shown as { page: Record<string, unknown> }).page, audience_mode: 'listed' },
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      return new Response(JSON.stringify({ people: [], groups: [], bots: [] }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    });
    render(
      <QueryClientProvider client={queryClient}>
        <PageActionDialog action="access" data={shown} onClose={() => {}} onLeave={async () => {}} onDuplicate={async () => {}} />
      </QueryClientProvider>,
    );
    expect(await screen.findByText(/Follows Legal desk until converted/)).toBeTruthy();
    const convertBtn = screen.getByRole('button', { name: 'Convert' });
    fireEvent.click(convertBtn);
    await waitFor(() =>
      expect(calls.some((c) => c.url.includes('/api/v2/pages/p1/convert') && c.method === 'POST')).toBe(true),
    );
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Convert' })).toBeNull());
  });

  it('persists owned Listed permissions when saving a pre-migration inherited Listed page as Only listed', async () => {
    queryClient.setQueryData(agentsQuery.queryKey, [] as never);
    queryClient.setQueryData(peopleQuery.queryKey, [] as never);
    queryClient.setQueryData(groupsQuery.queryKey, [] as never);
    const shown = {
      page: {
        file_id: 'p1',
        title: 'Legacy Listed',
        bot_id: 'legal',
        bot_name: 'Legal desk',
        version: 1,
        updated_at: '2026-11-01T00:00:00Z',
        updated_by: 'human:ben',
        cadence: 'none',
        as_of: null,
        stale_days: null,
        replaced_by_id: null,
        archived: false,
        task_id: null,
        src: null,
        audience_mode: 'inherit',
        audience_container: { kind: 'bot', id: 'legal', label: 'Legal desk' },
        audience: { everyone: false, people: ['ben'], teams: [], bots: [] },
      },
      can_manage: true,
      can_convert: true,
      can_share: true,
    } as never;
    const calls: Array<{ url: string; method: string; body?: string }> = [];
    vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
      calls.push({ url: String(url), method: init?.method ?? 'GET', body: typeof init?.body === 'string' ? init.body : undefined });
      return new Response(
        JSON.stringify({
          page: { ...(shown as { page: Record<string, unknown> }).page, audience_mode: 'listed' },
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      );
    });
    render(
      <QueryClientProvider client={queryClient}>
        <PageActionDialog action="access" data={shown} onClose={() => {}} onLeave={async () => {}} onDuplicate={async () => {}} />
      </QueryClientProvider>,
    );
    fireEvent.click(await screen.findByRole('button', { name: 'Only listed' }));
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() =>
      expect(
        calls.some(
          (c) =>
            c.url.includes('/api/v2/pages/p1') &&
            c.method === 'PATCH' &&
            c.body?.includes('"people":["ben"]'),
        ),
      ).toBe(true),
    );
  });
});
