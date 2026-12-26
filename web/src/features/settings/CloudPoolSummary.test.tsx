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
let autoscale = false;

function serve() {
  const pool = {
    id: 'default', name: 'Default', is_default: true, bot_count: 4, bots: ['one'],
    tico_machines_mode: 'auto', tico_machines_min: 1, tico_machines_count: 2,
    always_on: false, burst_enabled: true, guidance: '',
    members: POOL.bases.map((b) => ({ runner_id: b.runner_id, tier: 1, online: true })),
  };
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    const method = init?.method ?? 'GET';
    const body = typeof init?.body === 'string' ? JSON.parse(init.body) : {};
    if (method !== 'GET') sent.push({ url: String(url), body });
    if (method === 'PATCH') {
      Object.assign(pool, body);
      if (body.burst_enabled) autoscale = true;
    }
    if (url.includes('/settings/burst-autoscale')) return Response.json({ enabled: autoscale });
    if (url.includes('/pools/default')) return Response.json(pool);
    if (url.includes('/pools')) return Response.json({ pools: [pool], next_offset: null });
    if (url.includes('/cloud-machines')) return Response.json(queryClient.getQueryData(cloudMachinesQuery.queryKey));
    return Response.json({});
  });
}

function show(view?: CloudMachines | Record<string, never>, open?: string) {
  queryClient.setQueryData(['directory'], { actors: [{ kind: 'agent', slug: 'one', working: true }] });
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
    autoscale = false;
    serve();
  });
  afterEach(() => {
    queryClient.clear();
    vi.unstubAllGlobals();
  });

  it('shows the always-open Default card with Bases, disk free, bots, and omits overflow when idle', async () => {
    show(cloud(POOL));
    const card = await screen.findByRole('region', { name: 'Default' });
    expect(within(card).getByText('Default')).toBeTruthy();
    expect(within(card).getByText('1 working · 4 assigned')).toBeTruthy();
    expect(within(card).getByText('Healthy')).toBeTruthy();
    expect(within(card).getByText('Tico machine')).toBeTruthy();
    expect(within(card).getByText('61.5 GB free')).toBeTruthy();
    expect(within(card).getByText('Tico machine 2')).toBeTruthy();
    expect(within(card).getByText('9.1 GB free')).toBeTruthy();
    expect(within(card).getByText('Low disk')).toBeTruthy();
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
    const card = await screen.findByRole('region', { name: 'Default' });
    expect(within(card).getByText('Tico machine 2 is nearly out of disk')).toBeTruthy();
    expect(within(card).getByText('Overflow 1')).toBeTruthy();
    expect(within(card).getByText('2 visiting')).toBeTruthy();
  });

  it('reads every page on a self-hosted company and keeps draining machines in their Pool', async () => {
    vi.stubGlobal('fetch', async (url: string) => {
      if (url.endsWith('/pools/dev')) return Response.json({
        id: 'dev', name: 'Dev', bots: [], bot_count: 0, tico_machines_mode: 'off',
        members: [{ runner_id: 'r', label: 'Studio', tier: 0, online: true, draining: true, blocked: 'A turn is still running here' }],
      });
      if (url.includes('/pools')) return Response.json(url.includes('offset=1')
        ? { pools: [{ id: 'dev' }], next_offset: null } : { pools: [], next_offset: 1 });
      return Response.json({});
    });
    show({ offered: false, shared: null });
    const card = await screen.findByRole('region', { name: 'Dev' });
    expect(within(card).getByRole('link', { name: /Studio.*Draining.*A turn is still running here/ })).toBeTruthy();
    fireEvent.click(within(card).getByRole('button', { name: /Settings/ }));
    expect(within(card).queryByRole('button', { name: 'Delete pool' })).toBeNull();
  });

  const billing = 'https://cloud.acme.example/hosting/cloud/self-run/w1/billing';
  const selfHosted = (hybrid: Partial<NonNullable<CloudMachines['hybrid']>>): CloudMachines => ({
    offered: false, shared: null, hybrid: { mode: 'hybrid', reason: '', billing_url: null, linked: true, ...hybrid },
  });

  it('offers a standalone server Tico Cloud as an extra and keeps its Pools in reach', async () => {
    const { container } = show(selfHosted({ mode: 'standalone', linked: false }));
    const link = await screen.findByRole('link', { name: 'Settings › General' });
    expect(link.getAttribute('href')).toBe('/settings/general');
    expect(container.textContent).toContain(
      'Optional: link a Tico Cloud company in Settings › General to burst busy queues onto Tico Cloud machines — never required to run Tico on your own computers.',
    );
    expect(screen.getByRole('region', { name: 'Default' })).toBeTruthy();
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('on a standalone server shows no control for machines it cannot have, and still takes guidance and deletes an empty Pool', async () => {
    const pools = [
      { id: 'default', name: 'Default', is_default: true, bot_count: 1, bots: [], members: [], tico_machines_mode: 'auto', tico_machines_min: 1 },
      { id: 'spare', name: 'Spare', is_default: false, bot_count: 0, bots: [], members: [], tico_machines_mode: 'off' },
    ];
    vi.stubGlobal('fetch', async (url: string) => {
      const one = pools.find((p) => url.endsWith(`/pools/${p.id}`));
      return Response.json(one ?? (url.includes('/pools') ? { pools, next_offset: null } : selfHosted({ mode: 'standalone', linked: false })));
    });
    show(selfHosted({ mode: 'standalone', linked: false }));
    const spare = await screen.findByRole('region', { name: 'Spare' });
    const standard = screen.getByRole('region', { name: 'Default' });
    fireEvent.click(within(standard).getByRole('button', { name: /Settings/ }));
    expect(within(standard).getByRole('textbox', { name: 'Guidance' })).toBeTruthy();
    expect(within(standard).queryByRole('button', { name: 'Delete pool' })).toBeNull();
    fireEvent.click(within(spare).getByRole('button', { name: /Settings/ }));
    expect(within(spare).getByRole('button', { name: 'Delete pool' })).toBeTruthy();
    for (const label of ['Tico machines', 'Always on', 'Burst overflow']) expect(screen.queryByText(label)).toBeNull();
  });

  it('offers no Pool control until it knows which kind of server this is', async () => {
    const pool = { id: 'default', name: 'Default', is_default: true, bot_count: 1, bots: [], members: [], tico_machines_mode: 'auto', tico_machines_min: 1 };
    let answer!: (r: Response) => void;
    vi.stubGlobal('fetch', async (url: string) =>
      url.includes('/cloud-machines') ? new Promise<Response>((r) => (answer = r)) : Response.json(url.includes('/pools/') ? pool : { pools: [pool], next_offset: null }));
    show();
    const card = await screen.findByRole('region', { name: 'Default' });
    expect(within(card).queryByRole('button', { name: /Settings/ })).toBeNull();
    answer(Response.json(selfHosted({})));
    expect(await within(card).findByRole('button', { name: /Settings/ })).toBeTruthy();
  });

  it('a linked Pool left on while the company settings are off says so, and one press turns them on', async () => {
    show(selfHosted({}));
    fireEvent.click(await screen.findByRole('button', { name: /Settings/ }));
    expect(await screen.findByText('Off for the company')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Turn on' }));
    await waitFor(() => expect(sent).toEqual([{ url: '/api/v2/pools/default', body: { burst_enabled: true } }]));
    await waitFor(() => expect(screen.queryByText('Off for the company')).toBeNull());
  });

  it.each([
    ['payment_method_required', 'Add a payment method in Tico Cloud to turn on Cloud Burst (not needed to run Tico on your own computers).'],
    ['frozen', 'Cloud burst paused (out of Tico Cloud credit) — your own computers keep running.'],
  ])('links a linked server waiting on %s to its billing page and leaves Pools usable', async (reason, text) => {
    show(selfHosted({ reason, billing_url: billing }));
    const note = await screen.findByRole('status', { name: 'Cloud Burst' });
    expect(note.textContent).toContain(text);
    expect(within(note).getByRole('link').getAttribute('href')).toBe(billing);
    fireEvent.click(screen.getByRole('button', { name: /Settings/ }));
    fireEvent.click(screen.getByRole('switch', { name: /Burst overflow/ }));
    await waitFor(() => expect(sent).toEqual([{ url: '/api/v2/pools/default', body: { burst_enabled: false } }]));
  });

  it('never links a billing address that is not https', async () => {
    show(selfHosted({ reason: 'frozen', billing_url: 'javascript:alert(1)' }));
    const note = await screen.findByRole('status', { name: 'Cloud Burst' });
    expect(within(note).queryByRole('link')).toBeNull();
  });

  it('says nothing about Cloud Burst when machines are ready or the company is on Tico Cloud', async () => {
    show({ ...cloud(POOL), hybrid: { mode: 'hosted', reason: 'frozen', billing_url: billing, linked: false } });
    await screen.findByRole('region', { name: 'Default' });
    expect(screen.queryByRole('status', { name: 'Cloud Burst' })).toBeNull();
    act(() => {
      queryClient.setQueryData(cloudMachinesQuery.queryKey, { ...cloud(POOL), hybrid: selfHosted({}).hybrid });
    });
    expect(screen.queryByRole('status', { name: 'Cloud Burst' })).toBeNull();
  });

  it('switches scaling modes and Always on for just the chosen Pool', async () => {
    show(cloud(POOL));
    fireEvent.click(await screen.findByRole('button', { name: /Settings/ }));
    const settings = screen.getByRole('group', { name: 'Settings' });
    expect(within(settings).getByText('Min')).toBeTruthy();
    expect(within(settings).getByText(/Added a Base: overflow busy every day/)).toBeTruthy();

    fireEvent.click(within(settings).getByRole('button', { name: 'Fixed' }));
    await waitFor(() => expect(sent).toEqual([{ url: '/api/v2/pools/default', body: { tico_machines_mode: 'fixed' } }]));
    expect(await screen.findByText('Fixed · 2')).toBeTruthy();

    sent = [];
    fireEvent.click(within(screen.getByRole('group', { name: 'Settings' })).getByRole('button', { name: 'Automatic' }));
    await waitFor(() => expect(sent).toEqual([{ url: '/api/v2/pools/default', body: { tico_machines_mode: 'auto' } }]));
    expect(await screen.findByText('Automatic · min 1')).toBeTruthy();

    sent = [];
    fireEvent.click(within(screen.getByRole('group', { name: 'Settings' })).getByRole('switch', { name: 'Always on' }));
    await waitFor(() => expect(sent).toEqual([{ url: '/api/v2/pools/default', body: { always_on: true } }]));

    sent = [];
    const guidance = within(screen.getByRole('group', { name: 'Settings' })).getByRole('textbox', { name: 'Guidance' });
    fireEvent.blur(guidance);
    fireEvent.change(guidance, { target: { value: 'Keep QA off studio ' } });
    fireEvent.blur(guidance);
    await waitFor(() => expect(sent).toEqual([{ url: '/api/v2/pools/default', body: { guidance: 'Keep QA off studio' } }]));
  });

  it('keeps the Boat-only card and its Settings free of provider choices', async () => {
    show({ ...cloud(POOL), cluster: BOAT_ONLY });
    const card = await screen.findByRole('region', { name: 'Default' });
    expect(within(card).getAllByText('Boat · VM')).toHaveLength(2);
    expect(card.textContent).not.toContain('Sandboxes');
    expect(card.textContent).not.toContain('Default: Boat');
    fireEvent.click(within(card).getByRole('button', { name: /Settings/ }));
    const settings = screen.getByRole('group', { name: 'Settings' });
    expect(within(settings).queryByText('Default provider')).toBeNull();
    expect(within(settings).getAllByRole('switch')).toHaveLength(2);
  });

  it('labels each provider and collapses the sandboxes into one row', async () => {
    const bases = [POOL.bases[0]!, { ...POOL.bases[1]!, provider: 'aws' }];
    const overflow = [{ key: '_burst:1', label: 'Overflow 1', runner_id: 'ovf-1', provider: 'boat', runtime: 'vm', guests: 2 }];
    show({ ...cloud({ ...POOL, bases, overflow }), cluster: MULTI });
    const card = await screen.findByRole('region', { name: 'Default' });
    expect(within(card).getAllByText('Boat · VM')).toHaveLength(2);
    expect(within(card).getByText('AWS · EC2')).toBeTruthy();
    expect(within(card).getAllByText('Agent37 · gVisor')).toHaveLength(1);
    expect(within(card).getByText('4 awake / 82 asleep')).toBeTruthy();
    expect(within(card).getByText('86 agents')).toBeTruthy();
  });

  it('lets an admin enable a provider, make it the default, and not disable the one in use', async () => {
    let now = MULTI;
    const fetchPool = globalThis.fetch;
    vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
      if (!url.includes('/cloud-machines')) return fetchPool(url, init);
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
    vi.stubGlobal('fetch', async () => Response.json({ pools: [], next_offset: null }));
    show({ ...cloud(null), cluster: { ...MULTI, default_provider: 'agent37' } });
    const card = await screen.findByRole('region', { name: 'Tico machines' });
    expect(within(card).getByText('86 agents')).toBeTruthy();
    fireEvent.click(within(card).getByRole('button', { name: /Settings/ }));
    expect(screen.getByRole('combobox', { name: 'Default provider' })).toBeTruthy();
    expect(screen.queryByRole('switch', { name: 'Always on' })).toBeNull();
  });

  it('shows read-only scaling summary without Settings controls for non-admin members', async () => {
    admin = false;
    show(cloud(POOL));
    const card = await screen.findByRole('region', { name: 'Default' });
    expect(within(card).getByText('Automatic · min 1')).toBeTruthy();
    expect(within(card).queryByRole('button', { name: /Settings/ })).toBeNull();
  });
});
