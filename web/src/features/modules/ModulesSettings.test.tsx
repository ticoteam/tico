import { QueryClientProvider } from '@tanstack/react-query';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import type { ModuleBlocker, ModuleView } from '@/api/schema';
import { queryClient } from '@/data';
import { Toasts } from '@/kit/Toast';
import { ModulesSettings } from './ModulesSettings';

/* Settings > Modules against a stubbed server (backend/module_state.py, finance/turn_off_routes.py): the Finance card's
   pill for each phase, the turning-off banner and its Cancel, the turn-off sheet's live blockers and inline resolves,
   the confirm offered only once nothing is open, and turning back on. Made-up rows only. */

const blocker = (id: string, label: string, count: number, more: Partial<ModuleBlocker> = {}): ModuleBlocker => ({
  id,
  label,
  count,
  owner: 'human:owner',
  resolve: '/company/finance?tab=payables',
  note: '',
  ...more,
});

const NONE = [
  blocker('approvals', 'Finance actions waiting on an OK', 0, { resolve: '/needs-you' }),
  blocker('payments', 'Payments not final', 0),
  blocker('cards', 'Active cards', 0, { resolve: '/company/finance?tab=cards', items: [] }),
  blocker('gateway_key', 'Agent Tools key cutoff', 0, { items: [{ id: 'gateway_key', state: 'clear', kept: false }] }),
];

const finance = (more: Partial<ModuleView> = {}): ModuleView => ({
  id: 'finance',
  state: 'on',
  off_at_restart: false,
  requested_at: null,
  requested_by: null,
  confirmed_at: null,
  confirmed_by: null,
  running: 'full',
  restart_pending: false,
  phase: 'on',
  readiness: { checked: true, ready: true, blockers: NONE, warnings: [] },
  ...more,
});

let mod = finance();
let freezes: Record<string, { status: string; reason: string }> = {};
const sent: { url: string; body: Record<string, unknown> }[] = [];

beforeAll(() => queryClient.setDefaultOptions({ queries: { ...queryClient.getDefaultOptions().queries, retry: false } }));
beforeEach(() => {
  sent.length = 0;
  mod = finance();
  freezes = {};
  queryClient.clear();
  // Only the routes this page calls, each by method and exact path: anything else is refused, so a wrong call fails.
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    const method = init?.method ?? 'GET';
    const path = new URL(String(url), 'http://tico.test').pathname;
    const body = typeof init?.body === 'string' ? (JSON.parse(init.body) as Record<string, unknown>) : {};
    let answer: unknown;
    if (method === 'GET' && path === '/api/v2/modules') answer = { modules: [mod] };
    else if (method === 'POST' && path === '/api/v2/modules/finance') {
      if (body.state === 'turning_off') mod = finance({ state: 'turning_off', phase: mod.readiness.ready ? 'ready' : 'turning_off', readiness: mod.readiness });
      if (body.state === 'on') mod = finance({ running: mod.running, phase: 'on' });
      if (body.off_at_restart !== undefined) mod = { ...mod, off_at_restart: body.off_at_restart as boolean };
      answer = mod;
    } else if (method === 'POST' && path === '/api/v2/finance/turn-off/freeze-cards') answer = { readiness: mod.readiness, cards: freezes };
    else if (method === 'POST' && path === '/api/v2/finance/turn-off/acknowledge') answer = mod.readiness;
    else throw new Error(`unexpected request: ${method} ${path}`);
    if (method !== 'GET') sent.push({ url: path, body });
    return new Response(JSON.stringify(answer), { status: 200, headers: { 'Content-Type': 'application/json' } });
  });
});
afterEach(() => vi.unstubAllGlobals());

const show = () =>
  render(
    <QueryClientProvider client={queryClient}>
      <Toasts />
      <ModulesSettings />
    </QueryClientProvider>,
  );

const open = (blockers: ModuleBlocker[]) => ({ checked: true, ready: blockers.every((b) => b.count === 0), blockers, warnings: [] });

describe('Settings > Modules: Finance', () => {
  it('shows the phase as a pill, what stops, what is kept and the computer minutes note', async () => {
    show();
    expect(await screen.findByText('On')).toBeTruthy();
    expect(screen.getByText('What stops')).toBeTruthy();
    expect(screen.getByText('What is kept')).toBeTruthy();
    expect(screen.getByText(/limit on computer minutes still applies/)).toBeTruthy();
  });

  it('starts turning off from the sheet, with live blockers and resolve links, and offers no confirm while one is open', async () => {
    mod = finance({ readiness: open([blocker('payments', 'Payments not final', 2, { note: 'Waiting on the bank, usually 1-3 business days' }), ...NONE.slice(2)]) });
    mod.phase = 'on';
    show();
    fireEvent.click(await screen.findByRole('button', { name: 'Turn off' }));
    const sheet = await screen.findByRole('dialog');
    expect(within(sheet).getByText('Payments not final')).toBeTruthy();
    expect(within(sheet).getByText('Waiting on the bank, usually 1-3 business days')).toBeTruthy();
    expect(within(sheet).getByRole('link', { name: 'Resolve' }).getAttribute('href')).toBe('/company/finance?tab=payables');
    expect(within(sheet).queryByText('Active cards')).toBeNull();
    fireEvent.click(within(sheet).getByRole('button', { name: 'Start turn-off' }));
    await waitFor(() => expect(sent.at(-1)?.body).toEqual({ state: 'turning_off' }));
    const confirm = await within(sheet).findByRole('button', { name: 'Confirm turn-off' });
    expect((confirm as HTMLButtonElement).disabled).toBe(true);
    expect(await screen.findByText('Turning off')).toBeTruthy();
  });

  it('resolves cards and the Gateway key inline while turning off', async () => {
    const cards = blocker('cards', 'Active cards', 2, {
      resolve: '/company/finance?tab=cards',
      items: [
        { id: 'card-1', label: 'Ads ••4242', kept: false },
        { id: 'card-2', label: 'Travel ••1111', kept: false },
      ],
    });
    const key = blocker('gateway_key', 'Agent Tools key cutoff', 1, { items: [{ id: 'gateway_key', state: 'cut', kept: false }] });
    mod = finance({ state: 'turning_off', phase: 'turning_off', readiness: open([cards, key]) });
    show();
    fireEvent.click(await screen.findByRole('button', { name: 'See blockers' }));
    const sheet = await screen.findByRole('dialog');
    freezes = { 'card-1': { status: 'committed', reason: '' }, 'card-2': { status: 'denied', reason: 'The card is already being changed' } };
    fireEvent.click(within(sheet).getByRole('button', { name: 'Freeze all' }));
    await waitFor(() => expect(sent.at(-1)?.url).toBe('/api/v2/finance/turn-off/freeze-cards'));
    // The card the freeze left active is named with its reason; the one it froze is not.
    const left = await within(sheet).findByRole('alert', { name: 'Not frozen' });
    expect(left.textContent).toBe('Not frozen, Travel ••1111: The card is already being changed');
    fireEvent.click(within(sheet).getAllByRole('button', { name: 'Keep active' })[1]!);
    await waitFor(() => expect(sent.at(-1)).toEqual({ url: '/api/v2/finance/turn-off/acknowledge', body: { what: 'card', card_id: 'card-2', keep: true } }));
    fireEvent.click(within(sheet).getByRole('button', { name: 'Keep stopped' }));
    await waitFor(() => expect(sent.at(-1)).toEqual({ url: '/api/v2/finance/turn-off/acknowledge', body: { what: 'gateway_key', keep: true } }));
  });

  it('confirms the turn-off at the next restart once nothing is open, and the banner cancels it', async () => {
    mod = finance({ state: 'turning_off', phase: 'ready' });
    show();
    expect(await screen.findByText('Ready')).toBeTruthy();
    const banner = screen.getByRole('status');
    expect(banner.textContent).toMatch(/new money obligations are refused/);
    fireEvent.click(screen.getByRole('button', { name: 'See blockers' }));
    const sheet = await screen.findByRole('dialog');
    fireEvent.click(within(sheet).getByRole('button', { name: 'Confirm turn-off' }));
    await waitFor(() => expect(sent.at(-1)?.body).toEqual({ off_at_restart: true }));
    expect(await within(sheet).findByRole('button', { name: 'Undo confirm' })).toBeTruthy();
    fireEvent.click(within(sheet).getByRole('button', { name: 'Close' }));
    await waitFor(() => expect(screen.getByRole('status').textContent).toMatch(/turns off at the next restart/));
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    await waitFor(() => expect(sent.at(-1)?.body).toEqual({ state: 'on' }));
    expect(await screen.findByText('On')).toBeTruthy();
    expect(screen.queryByRole('status')).toBeNull();
  });

  it('turns back on from off, saying it takes a restart', async () => {
    mod = finance({ state: 'off', phase: 'off', running: 'off', readiness: { checked: false, ready: false, blockers: [], warnings: [] } });
    show();
    expect(await screen.findByText('Off')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Turn on' }));
    await waitFor(() => expect(sent.at(-1)?.body).toEqual({ state: 'on' }));
    expect(await screen.findByText('Turns on at restart')).toBeTruthy();
  });
});
