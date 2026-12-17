import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRouter, RouterProvider } from '@tanstack/react-router';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ActionsRoot } from '@/actions';
import { queryClient } from '@/data';
import { CloudPoolSummary } from './CloudPoolSummary';
import type * as Parts from './parts';
import { cloudMachinesQuery, type CloudCluster, type CloudMachines, type CloudPool } from './queries';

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
    { key: '_shared', label: 'Shared cloud machine', state: 'running', runner_id: 'r1', provider: 'boat', runtime: 'vm', bots: 3, disk_free_pct: 62, disk_free_gb: 61.5, low_disk: false, problem: '' },
    { key: '_shared:2', label: 'Shared cloud machine 2', state: 'stopped', runner_id: 'r2', provider: 'boat', runtime: 'vm', bots: 1, disk_free_pct: 9, disk_free_gb: 9.1, low_disk: true, problem: '' },
  ],
  overflow_running: 0,
  overflow: [],
  working_bots: 3,
  health: 'healthy',
  problem: '',
  last_change: { at: Date.now() / 1000 - 3600, from: 1, to: 2, reason: 'load', by: 'tico', summary: 'Added a Base: overflow busy every day' },
};

const provider = (id: 'boat' | 'agent37' | 'aws', label: string, on: boolean, runtime = 'vm') => ({
  id, label, enabled: on, available: on, runtime, runtimes: on ? [runtime] : [], size: 'large', sizes: ['large'], machines: 0,
});
const BOAT_ONLY: CloudCluster = {
  default_provider: 'boat',
  providers: [provider('boat', 'Boat', true), provider('agent37', 'Agent37', false, 'gvisor'), provider('aws', 'AWS', false)],
  routing: { docker_or_heavy_provider: 'boat', default_sandbox_provider: 'agent37' },
  sandboxes: { provider: 'agent37', runtime: 'gvisor', awake: 0, asleep: 0, total: 0 },
};
const MULTI: CloudCluster = {
  ...BOAT_ONLY,
  providers: [provider('boat', 'Boat', true), provider('agent37', 'Agent37', true, 'gvisor'), { ...provider('aws', 'AWS', true), enabled: false }],
  sandboxes: { provider: 'agent37', runtime: 'gvisor', awake: 4, asleep: 82, total: 86 },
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

  it('keeps the Boat-only card and its Settings free of provider choices', async () => {
    show({ ...cloud(POOL), cluster: BOAT_ONLY });
    const card = await screen.findByRole('region', { name: 'Tico Cloud' });
    expect(within(card).getAllByText('Boat · VM')).toHaveLength(2);
    expect(card.textContent).not.toContain('Sandboxes');
    expect(card.textContent).not.toContain('Default');
    fireEvent.click(within(card).getByRole('button', { name: /Settings/ }));
    const settings = screen.getByRole('group', { name: 'Settings' });
    expect(within(settings).queryByText('Default provider')).toBeNull();
    expect(within(settings).getAllByRole('switch')).toHaveLength(1);
  });

  it('labels each provider and collapses the sandboxes into one row', async () => {
    const bases = [POOL.bases[0]!, { ...POOL.bases[1]!, provider: 'aws' }];
    const overflow = [{ key: '_burst:1', label: 'Overflow 1', runner_id: 'ovf-1', provider: 'boat', runtime: 'vm', guests: 2 }];
    show({ ...cloud({ ...POOL, bases, overflow }), cluster: MULTI });
    const card = await screen.findByRole('region', { name: 'Tico Cloud' });
    expect(within(card).getAllByText('Boat · VM')).toHaveLength(2);
    expect(within(card).getByText('AWS · EC2')).toBeTruthy();
    expect(within(card).getAllByText('Agent37 · gVisor')).toHaveLength(1);
    expect(within(card).getByText('4 awake / 82 asleep')).toBeTruthy();
    expect(within(card).getByText('86 bots')).toBeTruthy();
  });

  it('lets an admin enable a provider, make it the default, and not disable the one in use', async () => {
    let now = MULTI;
    vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
      if ((init?.method ?? 'GET') !== 'GET') {
        const body = JSON.parse(init!.body as string) as Pick<Partial<CloudCluster>, 'default_provider'> & { providers?: Record<string, { enabled: boolean }> };
        sent.push({ url: String(url), body });
        now = {
          ...now,
          default_provider: body.default_provider ?? now.default_provider,
          providers: now.providers.map((p) => ({ ...p, ...body.providers?.[p.id] })),
        };
      }
      return new Response(JSON.stringify({ ...cloud(POOL), cluster: now }), { status: 200, headers: { 'Content-Type': 'application/json' } });
    });
    show({ ...cloud(POOL), cluster: MULTI });
    fireEvent.click(await screen.findByRole('button', { name: /Settings/ }));
    const toggle = (name: string) => within(screen.getByRole('group', { name: 'Settings' })).getByRole('switch', { name });
    expect(screen.queryByRole('switch', { name: 'Boat' })).toBeNull();

    fireEvent.click(toggle('AWS'));
    await waitFor(() => expect(sent).toEqual([{ url: '/api/v2/cloud-machines/cluster', body: { providers: { aws: { enabled: true } } } }]));
    await waitFor(() => expect(toggle('AWS').getAttribute('aria-checked')).toBe('true'));

    sent = [];
    fireEvent.click(screen.getByRole('combobox', { name: 'Default provider' }));
    const option = await screen.findByRole('option', { name: 'Agent37' });
    fireEvent.pointerDown(option, { pointerType: 'mouse' });
    fireEvent.click(option);
    await waitFor(() => expect(sent).toEqual([{ url: '/api/v2/cloud-machines/cluster', body: { default_provider: 'agent37' } }]));
    expect(await screen.findByText('Default: Agent37 · Automatic · min 1')).toBeTruthy();
    expect(toggle('Agent37').getAttribute('aria-disabled') ?? toggle('Agent37').getAttribute('data-disabled')).not.toBeNull();
  });

  it('keeps the card, and the way back to Boat, for a company with only sandboxes', async () => {
    show({ ...cloud(null), cluster: { ...MULTI, default_provider: 'agent37' } });
    const card = await screen.findByRole('region', { name: 'Tico Cloud' });
    expect(within(card).getByText('86 bots')).toBeTruthy();
    fireEvent.click(within(card).getByRole('button', { name: /Settings/ }));
    expect(screen.getByRole('combobox', { name: 'Default provider' })).toBeTruthy();
    expect(screen.queryByRole('switch', { name: 'Always on' })).toBeNull();
  });

  it('shows read-only scaling summary without Settings controls for non-admin members', async () => {
    admin = false;
    show(cloud(POOL));
    const card = await screen.findByRole('region', { name: 'Tico Cloud' });
    expect(within(card).getByText('Automatic · min 1')).toBeTruthy();
    expect(within(card).queryByRole('button', { name: /Settings/ })).toBeNull();
  });
});
