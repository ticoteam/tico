import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRouter, RouterProvider } from '@tanstack/react-router';
import { act, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { queryClient } from '@/data';
import { AdminOnly } from './AdminOnly';
import { accessQuery } from './queries';

vi.mock('@/search', () => ({ SearchDialog: () => null }));
vi.mock('@/tico/dot', () => ({ Dot: () => null, dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null } }));

/** The server as one person sees it: their role in /me and their answer from the roster (a member's is refused). */
function serve(role: 'owner' | 'human', you: 'owner' | 'admin' | null) {
  vi.stubGlobal('fetch', async (url: string) => {
    const [status, body] = String(url).endsWith('/api/v2/me')
      ? [200, { actor: 'human:p1', email: 'ana@acme.example', role }]
      : String(url).endsWith('/api/v2/access')
        ? you ? [200, { you, people: [] }] : [403, { error: { code: 'forbidden', detail: 'Owners and admins only' } }]
        : [200, {}];
    return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
  });
}

function show() {
  const root = createRootRoute({
    component: () => (
      <AdminOnly title="Style guide" path="/settings/style-guide">
        <p>Component showcase</p>
      </AdminOnly>
    ),
  });
  const router = createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: ['/settings/style-guide'] }) });
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
}

describe('AdminOnly', () => {
  beforeEach(() => {
    queryClient.clear();
    vi.stubEnv('DEV', false);
  });
  afterEach(() => {
    vi.unstubAllEnvs();
    vi.unstubAllGlobals();
  });

  it.each([
    ['the owner', 'owner', 'owner'],
    ['an admin', 'human', 'admin'],
  ] as const)('shows the page to %s in a production build', async (_who, role, you) => {
    serve(role, you);
    show();
    expect(await screen.findByText('Component showcase')).toBeTruthy();
  });

  it('refuses a member in a production build without mounting the page', async () => {
    serve('human', null);
    show();
    expect(await screen.findByText("You don't have access to this page")).toBeTruthy();
    expect(screen.getByText('Owners and admins only.')).toBeTruthy();
    expect(screen.queryByText('Component showcase')).toBeNull();
  });

  it('refuses an admin demoted in the same session once the roster read is refused, despite the cached role', async () => {
    serve('human', 'admin');
    show();
    expect(await screen.findByText('Component showcase')).toBeTruthy();
    serve('human', null);
    await act(() => queryClient.invalidateQueries({ queryKey: accessQuery.queryKey }));
    expect(await screen.findByText("You don't have access to this page")).toBeTruthy();
    expect(screen.queryByText('Component showcase')).toBeNull();
  });

  it('shows the page to a member in a dev build', async () => {
    vi.stubEnv('DEV', true);
    serve('human', null);
    show();
    expect(await screen.findByText('Component showcase')).toBeTruthy();
  });
});
