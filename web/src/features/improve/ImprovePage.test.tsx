import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRoute, createRouter, Outlet, RouterProvider } from '@tanstack/react-router';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ActionsRoot } from '@/actions';
import { queryClient } from '@/data';
import { ImprovePage } from './ImprovePage';
import { improveQuery, type ImproveGraph, type ImproveItem, type ImproveNode } from './queries';
import { improveSearch } from './routing';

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

function show(at = '/improve') {
  const root = createRootRoute({ component: Outlet });
  const page = createRoute({
    getParentRoute: () => root,
    path: '/improve',
    validateSearch: improveSearch,
    component: () => (
      <>
        <ImprovePage search={page.useSearch()} />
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
  sent.length = 0;
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    const method = init?.method ?? 'GET';
    const u = String(url);
    if (method !== 'GET') {
      sent.push({ url: u, method, body: init?.body ? JSON.parse(String(init.body)) : undefined });
      const id = u.split('/').pop()!;
      const was = GRAPH.items.find((i) => i.id === id)!;
      return new Response(JSON.stringify({ item: { ...was, status: 'dismissed' } }), { status: 200, headers: { 'Content-Type': 'application/json' } });
    }
    return new Response(JSON.stringify(u.includes('/api/v2/improve') ? GRAPH : {}), { status: 200, headers: { 'Content-Type': 'application/json' } });
  });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe('Suggestions', () => {
  it('opens on the queue of suggestions waiting, filters it, and decides one', async () => {
    const router = show();
    expect(await screen.findByRole('heading', { name: 'Suggestions' })).toBeTruthy();
    const queue = screen.getByRole('region', { name: 'List' });
    expect(within(queue).getByRole('button', { name: 'Waiting 1' }).getAttribute('aria-pressed')).toBe('true');
    const card = within(queue).getByRole('article', { name: 'Log all refunds' });
    expect(within(card).getByText('Company')).toBeTruthy();
    expect(within(queue).queryByText('Ask before discounts')).toBeNull();

    fireEvent.click(within(card).getByRole('button', { name: 'See change' }));
    const change = within(card).getByRole('definition');
    expect(within(card).getByRole('term').textContent).toBe('Company rule');
    expect(change.textContent).toBe('Log all refunds');
    expect(within(card).getByRole('button', { name: 'Hide change' })).toBeTruthy();

    fireEvent.click(within(card).getByRole('button', { name: 'Dismiss' }));
    await waitFor(() => expect(sent).toContainEqual(expect.objectContaining({ method: 'POST', body: { do: 'dismiss' } })));
    expect(sent[0]!.url).toContain('/api/v2/improve/items/i1');

    fireEvent.click(within(queue).getByRole('button', { name: 'Applied 1' }));
    await waitFor(() => expect((router.state.location.search as { show?: string }).show).toBe('applied'));
    const applied = await screen.findByRole('article', { name: 'Ask before discounts' });
    expect(within(applied).getByText('Sales')).toBeTruthy();
    expect(within(applied).getByRole('button', { name: 'Undo' })).toBeTruthy();
    expect(within(applied).queryByRole('button', { name: 'Accept' })).toBeNull();
  });

  it('switches to By area and opens a node’s suggestions in place', async () => {
    const router = show();
    fireEvent.click(await screen.findByRole('button', { name: 'By area' }));
    const chart = await screen.findByRole('region', { name: 'By area' });
    expect(screen.queryByRole('region', { name: 'List' })).toBeNull();
    expect((router.state.location.search as { view?: string }).view).toBe('chart');
    fireEvent.click(within(chart).getByRole('button', { name: /Company/ }));
    const card = await within(chart).findByRole('article', { name: 'Log all refunds' });
    expect(within(card).getByRole('button', { name: 'Accept' })).toBeTruthy();
    expect((router.state.location.search as { node?: string }).node).toBe('company:');
  });

  it('opens an old node address on By area', async () => {
    show('/improve?node=company%3A');
    expect(await screen.findByRole('region', { name: 'By area' })).toBeTruthy();
    expect(await screen.findByRole('article', { name: 'Log all refunds' })).toBeTruthy();
  });
});
