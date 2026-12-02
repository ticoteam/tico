import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRoute, createRouter, Outlet, RouterProvider } from '@tanstack/react-router';
import { cleanup, render, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { configQuery, queryClient } from '@/data';
import { pageVersionQuery } from '@/features/task/routing';
import { LibraryPage } from './LibraryPage';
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
});
