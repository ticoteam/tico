import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRouter, RouterProvider } from '@tanstack/react-router';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ActionsRoot } from '@/actions';
import { queryClient } from '@/data';
import { CloudPoolSummary } from './CloudPoolSummary';
import type * as Parts from './parts';
import { cloudMachinesQuery, type CloudMachines, type CloudPool } from './queries';

let admin = true;
vi.mock('./parts', async (orig) => {
  const actual = await orig<typeof Parts>();
  return { ...actual, useAdmin: () => admin };
});
vi.mock('@/tico/dot', () => ({ Dot: () => null, dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null } }));

const POOL: CloudPool = {
  mode: 'auto',
  min: 1,
  max: 4,
  count: 2,
  always_on: false,
  pause_minutes: 30,
  bases: [
    { key: '_shared', label: 'Shared cloud machine', state: 'running', runner_id: 'r1', bots: 3, disk_free_pct: 62, disk_free_gb: 61.5, low_disk: false, problem: '' },
    { key: '_shared:2', label: 'Shared cloud machine 2', state: 'stopped', runner_id: 'r2', bots: 1, disk_free_pct: 9, disk_free_gb: 9.1, low_disk: true, problem: '' },
  ],
  overflow_running: 0,
  overflow: [],
  working_bots: 3,
  health: 'healthy',
  problem: '',
  last_change: { at: Date.now() / 1000 - 3600, from: 1, to: 2, reason: 'load', by: 'tico', summary: 'Added a Base: overflow busy every day' },
};

let sent: { url: string; body: unknown }[] = [];

function serve(answer: (body: Record<string, unknown>) => CloudMachines) {
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    const method = init?.method ?? 'GET';
    const body = typeof init?.body === 'string' ? (JSON.parse(init.body) as Record<string, unknown>) : {};
    if (method !== 'GET') sent.push({ url: String(url), body });
    const reply = method === 'GET' ? queryClient.getQueryData(cloudMachinesQuery.queryKey) : { shared: answer(body).shared };
    return new Response(JSON.stringify(reply ?? {}), { status: 200, headers: { 'Content-Type': 'application/json' } });
  });
}

function show(view: CloudMachines | Record<string, never>, open?: string) {
  queryClient.setQueryData(cloudMachinesQuery.queryKey, view as CloudMachines);
  const root = createRootRoute({
    component: () => (
      <>
        <ActionsRoot dot={() => null} fold={() => {}} />
        <CloudPoolSummary open={open} />
      </>
    ),
  });
  const router = createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: ['/settings/computers'] }) });
  return render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
}

const cloud = (pool: CloudPool | null): CloudMachines => ({ offered: true, shared: { pool } });

describe('CloudPoolSummary', () => {
  beforeEach(() => {
    queryClient.clear();
    sent = [];
    admin = true;
    serve(() => cloud(POOL));
  });
  afterEach(() => {
    queryClient.clear();
    vi.unstubAllGlobals();
  });

  it('shows the always-open Tico Cloud card with Bases, disk free, bots, and omits overflow when idle', async () => {
    show(cloud(POOL));
    const card = await screen.findByRole('region', { name: 'Tico Cloud' });
    expect(within(card).getByText('Tico Cloud')).toBeTruthy();
    expect(within(card).getByText('3 working')).toBeTruthy();
    expect(within(card).getByText('Healthy')).toBeTruthy();
    expect(within(card).getByText('Base 1')).toBeTruthy();
    expect(within(card).getByText('61.5 GB free')).toBeTruthy();
    expect(within(card).getByText('Base 2')).toBeTruthy();
    expect(within(card).getByText('9.1 GB free · low')).toBeTruthy();
    expect(card.textContent).not.toContain('Overflow');
  });

  it('shows active overflow rows and attention problems when present', async () => {
    show(
      cloud({
        ...POOL,
        mode: 'fixed',
        overflow_running: 1,
        overflow: [{ key: '_burst:1', label: 'Overflow 1', runner_id: 'ovf-1', guests: 2 }],
        health: 'attention',
        problem: 'Shared cloud machine 2 is nearly out of disk',
      }),
    );
    const card = await screen.findByRole('region', { name: 'Tico Cloud' });
    expect(within(card).getByText('Shared cloud machine 2 is nearly out of disk')).toBeTruthy();
    expect(within(card).getByText('Overflow 1')).toBeTruthy();
    expect(within(card).getByText('2 visiting')).toBeTruthy();
    expect(within(card).getByText('Fixed · 2')).toBeTruthy();
  });

  it('renders nothing for a self-hosted company or before the first shared Base', async () => {
    const offCloud = show({ offered: false, shared: null });
    await act(async () => {});
    expect(offCloud.container.textContent).toBe('');
    offCloud.unmount();
    const noPool = show(cloud(null));
    await act(async () => {});
    expect(noPool.container.textContent).toBe('');
  });

  it('lets an owner or admin open Settings to switch Automatic/Fixed, Always on, and see Last change', async () => {
    serve((body) => {
      if ('always_on' in body) return cloud({ ...POOL, always_on: Boolean(body.always_on) });
      return cloud(body.bases_mode === 'fixed' ? { ...POOL, mode: 'fixed', count: Number(body.bases) } : { ...POOL, min: Number(body.bases_min) });
    });
    show(cloud(POOL));
    fireEvent.click(await screen.findByRole('button', { name: /Settings/ }));
    const settings = screen.getByRole('group', { name: 'Settings' });
    expect(within(settings).getByText('Min Bases')).toBeTruthy();
    expect(within(settings).getByText(/Added a Base: overflow busy every day/)).toBeTruthy();

    fireEvent.click(within(settings).getByRole('button', { name: 'Fixed' }));
    await waitFor(() => expect(sent).toEqual([{ url: '/api/v2/cloud-machines/shared', body: { bases_mode: 'fixed', bases: 2 } }]));
    expect(await screen.findByText('Fixed · 2')).toBeTruthy();

    sent = [];
    fireEvent.click(within(screen.getByRole('group', { name: 'Settings' })).getByRole('switch', { name: 'Always on' }));
    await waitFor(() => expect(sent).toEqual([{ url: '/api/v2/cloud-machines/shared', body: { always_on: true } }]));
  });

  it('shows read-only scaling summary without Settings controls for non-admin members', async () => {
    admin = false;
    show(cloud(POOL));
    const card = await screen.findByRole('region', { name: 'Tico Cloud' });
    expect(within(card).getByText('Automatic · min 1')).toBeTruthy();
    expect(within(card).queryByRole('button', { name: /Settings/ })).toBeNull();
  });
});
