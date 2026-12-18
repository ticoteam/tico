import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRoute, createRouter, Outlet, RouterProvider } from '@tanstack/react-router';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ActionsRoot } from '@/actions';
import { queryClient } from '@/data';
import { ImprovePage } from './ImprovePage';
import { improveQuery, type ImproveGraph, type ImproveItem, type ImproveNode } from './queries';

vi.mock('@/tico/dot', () => ({ Dot: () => null, dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null } }));

const node = (kind: ImproveNode['kind'], id: string, name: string, parents: string[]): ImproveNode => ({ kind, id, name, parents, pending: 0, applied: 0 });
const item = (id: string, title: string, status: ImproveItem['status'], node_kind: ImproveItem['node_kind'], node_id: string): ImproveItem =>
  ({
    id,
    scope_kind: 'company',
    scope_id: '',
    node_kind,
    node_id,
    object: 'org_rule',
    op: 'add',
    kind: null,
    target: null,
    native_id: null,
    title,
    why: `Why ${title}`,
    status,
    sources: [],
    diff: { before: null, after: title },
    before_version: null,
    after_version: null,
    task_id: null,
    created_at: '2026-12-01T10:00:00Z',
    decided_by: null,
    decided_by_name: null,
    decided_at: status === 'pending' ? null : '2026-12-02T10:00:00Z',
  }) as ImproveItem;

const GRAPH = {
  nodes: [node('company', '', 'Company', []), node('pipeline', 'sales', 'Sales', ['company:'])],
  items: [item('i1', 'Log all refunds', 'pending', 'company', ''), item('i2', 'Ask before discounts', 'applied', 'pipeline', 'sales')],
  pending: 1,
  can_decide: true,
} as unknown as ImproveGraph;

const sent: { url: string; method: string; body: unknown }[] = [];
// the server's copy: an undo stays undone when the page reads it again
let live: ImproveGraph = GRAPH;

function show(at = '/improve') {
  const root = createRootRoute({ component: Outlet });
  const page = createRoute({
    getParentRoute: () => root,
    path: '/improve',
    component: () => (
      <>
        <ImprovePage />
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

beforeEach(() => {
  queryClient.clear();
  queryClient.setQueryData(improveQuery.queryKey, GRAPH);
  live = structuredClone(GRAPH);
  sent.length = 0;
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    const method = init?.method ?? 'GET';
    const u = String(url);
    if (method !== 'GET') {
      sent.push({ url: u, method, body: init?.body ? JSON.parse(String(init.body)) : undefined });
      const id = u.split('/').pop()!;
      live = { ...live, items: live.items.map((i) => (i.id === id ? { ...i, status: 'undone' } : i)) };
      return new Response(JSON.stringify({ item: live.items.find((i) => i.id === id) }), { status: 200, headers: { 'Content-Type': 'application/json' } });
    }
    return new Response(JSON.stringify(u.includes('/api/v2/improve') ? live : {}), { status: 200, headers: { 'Content-Type': 'application/json' } });
  });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe('Changes', () => {
  it('lists what was applied, opens its change in words, and undoes it', async () => {
    show();
    expect(await screen.findByRole('heading', { name: 'Changes' })).toBeTruthy();
    const list = screen.getByRole('region', { name: 'Changes' });
    expect(within(list).queryByText('Log all refunds')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Accept' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Dismiss' })).toBeNull();
    const row = within(list).getByRole('article', { name: 'Ask before discounts' });
    expect(within(row).getByText('Sales')).toBeTruthy();

    fireEvent.click(within(row).getByRole('button', { name: /Ask before discounts/, expanded: false }));
    expect(within(row).getByRole('term').textContent).toBe('Company rule');
    expect(within(row).getByRole('definition').textContent).toBe('Ask before discounts');

    fireEvent.click(within(row).getByRole('button', { name: 'Undo' }));
    await waitFor(() => expect(sent).toContainEqual(expect.objectContaining({ method: 'POST', body: { do: 'undo' } })));
    expect(sent[0]!.url).toContain('/api/v2/improve/items/i2');
    expect(await within(row).findByText('Undone')).toBeTruthy();
    expect(within(row).queryByRole('button', { name: 'Undo' })).toBeNull();
  });

  it('lands an old Suggestions link on the history', async () => {
    show('/improve?node=company%3A&show=all&view=chart');
    expect(await screen.findByRole('article', { name: 'Ask before discounts' })).toBeTruthy();
    expect(screen.queryByRole('region', { name: 'By area' })).toBeNull();
  });
});
