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

function show(view: CloudMachines | Record<string, never>) {
  queryClient.setQueryData(cloudMachinesQuery.queryKey, view as CloudMachines);
  const root = createRootRoute({
    component: () => (
      <>
        <ActionsRoot dot={() => null} fold={() => {}} />
        <CloudPoolSummary />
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

  it('heads Computers with the mode, health, working bots and Bases, and names overflow only while some runs', async () => {
    show(cloud(POOL));
    const head = await screen.findByRole('button', { name: /Cloud compute · Automatic/ });
    expect(head.textContent).toContain('Healthy');
    expect(head.textContent).toContain('3 bots working · 2 Bases');
    expect(head.textContent).not.toContain('overflow');
    expect(head.getAttribute('aria-expanded')).toBe('false');
  });

  it('counts the overflow running, and says Fixed N and the problem when there is one', async () => {
    show(cloud({ ...POOL, mode: 'fixed', overflow_running: 1, health: 'attention', problem: 'Shared cloud machine 2 is nearly out of disk' }));
    const head = await screen.findByRole('button', { name: /Cloud compute · Fixed 2/ });
    expect(head.textContent).toContain('2 Bases, 1 overflow running');
    expect(head.textContent).toContain('Shared cloud machine 2 is nearly out of disk');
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

  it('opens to each Base with its disk and bots, the overflow running and the last change and why', async () => {
    show(cloud({ ...POOL, overflow_running: 1, overflow: [{ key: '_burst:1', label: 'Overflow 1', guests: 2 }] }));
    fireEvent.click(await screen.findByRole('button', { name: /Cloud compute/ }));
    const facts = screen.getByRole('group', { name: 'Cloud compute' });
    expect(within(facts).getByText(/Running · 3 bots · 62% disk free/)).toBeTruthy();
    expect(within(facts).getByText(/Asleep · 1 bot · 9% disk free/)).toBeTruthy();
    expect(within(facts).getByText('Nearly out of disk')).toBeTruthy();
    expect(within(facts).getByText(/Overflow · 2 bots visiting/)).toBeTruthy();
    expect(within(facts).getByText(/Added a Base: overflow busy every day/)).toBeTruthy();
  });

  it('lets an owner or admin switch Automatic and Fixed and set the floor', async () => {
    serve((body) => cloud(body.bases_mode === 'fixed' ? { ...POOL, mode: 'fixed', count: Number(body.bases) } : { ...POOL, min: Number(body.bases_min) }));
    show(cloud(POOL));
    fireEvent.click(await screen.findByRole('button', { name: /Cloud compute · Automatic/ }));
    fireEvent.click(screen.getByText('Advanced'));
    const advanced = screen.getByRole('group', { name: 'Advanced' });
    expect(within(advanced).getByText('Keep at least')).toBeTruthy();
    fireEvent.click(within(advanced).getByRole('button', { name: 'Fixed' }));
    await waitFor(() => expect(sent).toEqual([{ url: '/api/v2/cloud-machines/shared', body: { bases_mode: 'fixed', bases: 2 } }]));
    expect(await screen.findByRole('button', { name: /Cloud compute · Fixed 2/ })).toBeTruthy();
    expect(within(screen.getByRole('group', { name: 'Advanced' })).getByText('Number of Bases')).toBeTruthy();

    sent = [];
    fireEvent.click(within(screen.getByRole('group', { name: 'Advanced' })).getByRole('button', { name: 'Automatic' }));
    await waitFor(() => expect(sent[0]?.body).toEqual({ bases_mode: 'auto', bases_min: 1 }));
    await screen.findByRole('button', { name: /Cloud compute · Automatic/ });

    sent = [];
    fireEvent.click(screen.getByRole('combobox', { name: 'Keep at least' }));
    const three = await screen.findByRole('option', { name: '3' });
    fireEvent.pointerDown(three, { pointerType: 'mouse' });
    fireEvent.click(three);
    await waitFor(() => expect(sent[0]?.body).toEqual({ bases_mode: 'auto', bases_min: 3 }));
  });

  it('shows a member the pool but no way to change it', async () => {
    admin = false;
    show(cloud(POOL));
    fireEvent.click(await screen.findByRole('button', { name: /Cloud compute/ }));
    expect(screen.getByRole('group', { name: 'Cloud compute' })).toBeTruthy();
    expect(screen.queryByText('Advanced')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Fixed' })).toBeNull();
  });
});
