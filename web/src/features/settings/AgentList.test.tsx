import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRouter, RouterProvider, useLocation, useSearch } from '@tanstack/react-router';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import type { ReactNode } from 'react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { ActionsRoot } from '@/actions';
import { run } from '@/actions/run';
import { keys, queryClient } from '@/data';
import { agentsQuery, computersQuery, PaidBy } from '@/features/team/exports';
import { Toasts } from '@/kit/Toast';
import { dragTo } from '@/test/drag';
import { nearEnd, watchNear } from '@/test/near';
import { AddComputer, Agents, Computers } from './Agents';
import {
  botAccessQuery,
  botMailQuery,
  botsQuery,
  hostedQuery,
  limitsQuery,
  modelsQuery,
  providersQuery,
  stoppedRunsQuery,
  subscriptionsQuery,
  type Subscription,
} from './queries';
import { AgentList } from './AgentList';
import { SettingsPage } from './SettingsPage';
import { listedPlan, plansList } from './subscriptionFixture';

vi.mock('@/search', () => ({ SearchDialog: () => null }));
vi.mock('@/tico/dot', () => ({ Dot: () => null, dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null } }));

type Reply = { status: number; body: unknown };
let sent: { url: string; method: string; body: unknown }[] = [];
/** Anything `reply` leaves (undefined) answers 200 with {} or the default idle view. */
function serve(reply: (url: string, method: string) => Reply | Promise<Reply | undefined> | undefined = () => undefined) {
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    const method = init?.method ?? 'GET';
    if (method !== 'GET') sent.push({ url: String(url), method, body: typeof init?.body === 'string' ? JSON.parse(init.body) : init?.body });
    const r = (await reply(String(url), method)) ?? ok(url === '/api/v2/sleep' ? { sleep: { hosted: false } } : {});
    return new Response(JSON.stringify(r.body), { status: r.status, headers: { 'Content-Type': 'application/json' } });
  });
}

const ok = (body: unknown): Reply => ({ status: 200, body });

function show(node: ReactNode, at: string) {
  const root = createRootRoute({
    component: () => (
      <>
        <ActionsRoot dot={() => null} fold={() => {}} />
        {node}
      </>
    ),
  });
  const router = createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: [at] }) });
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
      <Toasts />
    </QueryClientProvider>,
  );
  return router;
}

const ACTORS = [
  { id: 'bot:a1', kind: 'agent', name: 'Alpha Agent', slug: 'alpha', team: 'Product', hue: 1 },
  { id: 'bot:b2', kind: 'agent', name: 'Beta Agent', slug: 'beta', team: 'Growth', hue: 2 },
  { id: 'human:p1', kind: 'person', name: 'Ana Test', hue: 3 },
];
const ROWS = [
  { id: 'a1', slug: 'alpha', harness: 'claude', resolved_runtime: 'claude', model: 'model-one', resolved_model_label: 'Model One', revision: 3, can_manage: true, machine: { generation: 7 } },
  { id: 'b2', slug: 'beta', harness: 'codex', resolved_runtime: 'codex', model: 'model-one', resolved_model_label: 'Model One', revision: 5, can_manage: true, machine: { generation: 2 } },
];
/** An agent the caller may see, read and change. */
const SEES = { see: true, read: true, write: true };
const MODELS = {
  models: [
    { id: 'model-one', provider: 'anthropic', label: 'Model One', harnesses: ['claude'] },
    { id: 'model-two', provider: 'anthropic', label: 'Model Two', harnesses: ['claude'], efforts: ['low', 'high'] },
  ],
  enabled_providers: ['anthropic'],
  harnesses: [{ id: 'claude', name: 'Claude Code' }],
  default: { model: 'model-one' },
};

beforeAll(() => {
  queryClient.setDefaultOptions({ queries: { ...queryClient.getDefaultOptions().queries, retry: false } });
});
beforeEach(() => {
  sent = [];
  localStorage.clear();
  queryClient.clear();
  queryClient.setQueryData(['me'], { id: 'human:p1', email: 'ana@example.test', role: 'owner', slug: null });
  queryClient.setQueryData(['directory'], { actors: ACTORS, byId: Object.fromEntries(ACTORS.map((a) => [a.id, a])) });
  queryClient.setQueryData(['config'], { company_name: 'Sample Co', owner_email: 'owner@example.test', version: '0.0.1', app_name: 'Tico', public_url: '' });
  queryClient.setQueryData(subscriptionsQuery.queryKey, plansList({ kinds: [], subscriptions: [] }));
  queryClient.setQueryData(agentsQuery.queryKey, ROWS);
  queryClient.setQueryData(modelsQuery.queryKey, MODELS);
  queryClient.setQueryData(limitsQuery.queryKey, { bots: {}, default: { count_subscription: false, daily_usd: null, hourly_usd: null, monthly_usd: null, per_30m_usd: null, weekly_usd: null }, leads: [], may_edit_default: true, pools: null });
  queryClient.setQueryData(botsQuery.queryKey, [{ id: 'c3', slug: 'gamma', display_name: 'Gamma Agent', state: 'archived', owner_id: 'p1', access: SEES, owners: [] }]);
});
afterEach(() => vi.unstubAllGlobals());

describe('Settings › Agents', () => {
  it('shows an editable Paid by column for the agent’s current tool', async () => {
    const path = '/api/v2/bots/a1/subscriptions';
    serve((url) => url === path ? ok({ can_edit: true, subscriptions: {} }) : undefined);
    show(<SettingsPage section="agents" />, '/settings/agents');
    expect(await screen.findByText('Paid by')).toBeTruthy();
    const alpha = within(await screen.findByTitle('Alpha Agent'));
    const button = await alpha.findByRole('button', { name: 'Paid by for Claude' });
    expect(button.textContent).toBe('Not set');
    fireEvent.click(button);
    expect(await screen.findByRole('menuitem', { name: 'Not set' })).toBeTruthy();
  });

  it('reads who pays for an agent only once its row comes near the screen', async () => {
    watchNear();
    const read: string[] = [];
    serve((url) => {
      if (!url.endsWith('/subscriptions')) return undefined;
      read.push(url);
      return ok({ can_edit: true, subscriptions: {} });
    });
    show(<SettingsPage section="agents" />, '/settings/agents');
    expect(await screen.findByTitle('Beta Agent')).toBeTruthy();
    expect(read).toEqual([]);
    await nearEnd();
    await waitFor(() => expect(screen.getAllByRole('button', { name: /^Paid by for/ })).toHaveLength(2));
    expect(read.sort()).toEqual(['/api/v2/bots/a1/subscriptions', '/api/v2/bots/b2/subscriptions']);
  });

  it('checking agents shows how many, and Change model moves each one on its own harness @s713', async () => {
    serve(() => ({ status: 200, body: {} }));
    show(<SettingsPage section="agents" />, '/settings/agents');
    expect(await screen.findByRole('checkbox', { name: 'Check Alpha Agent' })).toBeTruthy();
    fireEvent.click(screen.getByRole('checkbox', { name: 'Check Alpha Agent' }));
    fireEvent.click(screen.getByRole('checkbox', { name: 'Check Beta Agent' }));
    expect(await screen.findByText('2 checked')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Change model' })).toBeTruthy();

    const r = await run('settings.changeModels', { agents: ['alpha', 'beta'], model: 'model-two', effort: 'high' }, { via: 'click' });
    expect(r).toMatchObject({ ok: true, did: 'Changed 2' });
    const moves = sent.filter((s) => s.url.endsWith('/transitions'));
    expect(moves.map((m) => m.url).sort()).toEqual(['/api/v2/bots/alpha/transitions', '/api/v2/bots/beta/transitions']);
    // Beta's own harness cannot run the model: it moves to one that can.
    expect(moves.find((m) => m.url.includes('beta'))?.body).toMatchObject({ kind: 'model', model: 'model-two', effort: 'high', harness: 'claude' });
    expect(moves.find((m) => m.url.includes('alpha'))?.body).toMatchObject({ harness: 'claude', expected_generation: 7, expected_revision: 3 });
  });

  it('says before Apply that a working agent finishes its turn on its current model', async () => {
    const working = ACTORS.map((a) => (a.id === 'bot:a1' ? { ...a, working: true } : a));
    const byId = Object.fromEntries(working.flatMap((a) => [[a.id, a], [a.id.replace(/^bot:/, ''), a]]));
    queryClient.setQueryData(['directory'], { actors: working, byId });
    serve((url) => (url === '/api/v2/models' ? ok(MODELS) : url === '/api/employees' ? ok(ROWS) : undefined));
    show(<SettingsPage section="agents" />, '/settings/agents');
    fireEvent.click(await screen.findByRole('button', { name: "Alpha Agent's model" }));
    const picker = within(await screen.findByRole('dialog', { name: 'Model' }));
    expect(picker.queryByRole('note')).toBeNull();
    fireEvent.click(await picker.findByText('Model Two'));
    expect(picker.getByRole('note').textContent).toContain('this turn finishes on its current model; the new default model applies from the next turn');
  });

  it("a model pick starts at that model's own default effort, the one a Codex plan lists", async () => {
    // The plan's default (high) differs from Alpha's saved effort (low) and from the first offered one.
    const plan = { ...MODELS, models: MODELS.models.map((m) => (m.id === 'model-two' ? { ...m, default_effort: 'high' } : m)) };
    queryClient.setQueryData(modelsQuery.queryKey, plan);
    const rows = ROWS.map((r) => (r.slug === 'alpha' ? { ...r, reasoning_effort: 'low' } : r));
    queryClient.setQueryData(agentsQuery.queryKey, rows);
    serve((url) => (url === '/api/v2/models' ? ok(plan) : url === '/api/employees' ? ok(rows) : undefined));
    show(<SettingsPage section="agents" />, '/settings/agents');

    fireEvent.click(await screen.findByRole('button', { name: "Alpha Agent's model" }));
    const picker = within(await screen.findByRole('dialog', { name: 'Model' }));
    fireEvent.click(await picker.findByText('Model Two'));
    fireEvent.click(picker.getByRole('button', { name: 'Apply' }));
    await waitFor(() => expect(sent.find((s) => s.url.endsWith('/alpha/transitions'))?.body).toMatchObject({ model: 'model-two', effort: 'high' }));

    sent = [];
    fireEvent.click(await screen.findByRole('checkbox', { name: 'Check Beta Agent' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Change model' }));
    const bulk = within(await screen.findByRole('dialog', { name: 'Change model' }));
    fireEvent.click(bulk.getByRole('combobox', { name: 'Model' }));
    const two = await screen.findByRole('option', { name: 'Model Two' });
    fireEvent.pointerDown(two, { pointerType: 'mouse' });
    fireEvent.click(two);
    fireEvent.click(bulk.getByRole('button', { name: 'Change' }));
    await waitFor(() => expect(sent.find((s) => s.url.endsWith('/beta/transitions'))?.body).toMatchObject({ model: 'model-two', effort: 'high' }));
  });

  it('Change model leaves out a harness no longer offered', async () => {
    queryClient.setQueryData(modelsQuery.queryKey, {
      ...MODELS,
      models: [
        ...MODELS.models,
        { id: 'model-c', provider: '', label: 'Model C', harnesses: ['codex', 'cursor'] },
        { id: 'model-d', provider: '', label: 'Model D', harnesses: ['cursor'] },
      ],
      harnesses: [{ id: 'claude', name: 'Claude Code' }, { id: 'codex', name: 'Codex' }, { id: 'cursor', name: 'Cursor', offered: false }],
    });
    serve(() => ({ status: 200, body: {} }));
    show(<SettingsPage section="agents" />, '/settings/agents');
    fireEvent.click(await screen.findByRole('checkbox', { name: 'Check Alpha Agent' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Change model' }));
    const dialog = await screen.findByRole('dialog', { name: 'Change model' });
    fireEvent.click(within(dialog).getByRole('combobox', { name: 'Harness' }));
    // Codex runs only a model with no provider: it stays.
    expect(await screen.findByRole('option', { name: 'Codex' })).toBeTruthy();
    expect(screen.queryByRole('option', { name: 'Cursor' })).toBeNull();
    // Each its own: a model only that harness runs is left out too, so no agent is sent to it.
    fireEvent.click(screen.getByRole('option', { name: 'Each its own' }));
    fireEvent.click(within(dialog).getByRole('combobox', { name: 'Model' }));
    expect(await screen.findByRole('option', { name: 'Model C' })).toBeTruthy();
    expect(screen.queryByRole('option', { name: 'Model D' })).toBeNull();
  });

  it('the search narrows the list by name, team or model @s1074', async () => {
    serve(() => ({ status: 200, body: {} }));
    show(<SettingsPage section="agents" />, '/settings/agents');
    fireEvent.change(await screen.findByRole('textbox', { name: 'Search agents, models or computers' }), { target: { value: 'growth' } });
    expect(await screen.findByText('1 agent')).toBeTruthy();
    expect(screen.queryByTitle('Alpha Agent')).toBeNull();
    expect(screen.getByTitle('Beta Agent')).toBeTruthy();
  });

  it("one row's model opens the team's model picker, and Add agent opens Add teammate", async () => {
    serve(() => ({ status: 200, body: {} }));
    show(<SettingsPage section="agents" />, '/settings/agents');
    fireEvent.click(await screen.findByRole('button', { name: "Alpha Agent's model" }));
    expect(await screen.findByRole('radiogroup', { name: 'Model' })).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    fireEvent.click(screen.getByRole('button', { name: 'Add agent' }));
    expect(await screen.findByRole('button', { name: /New agent/ })).toBeTruthy();
  });

  it('never says there are no agents while the directory is unread', async () => {
    queryClient.removeQueries({ queryKey: ['directory'] });
    serve(() => new Promise<undefined>(() => {}));
    show(
      <>
        <p>Drawn</p>
        <AgentList />
      </>,
      '/settings/agents',
    );
    expect(await screen.findByText('Drawn')).toBeTruthy();
    expect(screen.queryByText('No agents yet')).toBeNull();
  });

  it('by computer, every computer is a group; checked agents move to one at once', async () => {
    queryClient.setQueryData(computersQuery.queryKey, [
      { id: 'r1', label: 'Shared One', online: true },
      { id: 'r2', label: 'Spare Two', online: false },
    ]);
    queryClient.setQueryData(agentsQuery.queryKey, [{ ...ROWS[0], machine: { runner_id: 'r1', label: 'Shared One', generation: 7 } }, ROWS[1]] as never);
    serve(() => ({ status: 200, body: {} }));
    show(<SettingsPage section="agents" />, '/settings/agents');
    fireEvent.click(await screen.findByRole('button', { name: 'Computer' }));
    expect(await screen.findByRole('button', { name: /Spare Two/ })).toBeTruthy();
    expect(screen.getByText('No agents yet')).toBeTruthy();
    expect(screen.getByRole('button', { name: /No computer/ })).toBeTruthy();
    fireEvent.click(screen.getByRole('checkbox', { name: 'Check Alpha Agent' }));
    fireEvent.click(screen.getByRole('checkbox', { name: 'Check Beta Agent' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Move' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: /Spare Two/ }));
    await waitFor(() => expect(sent.filter((s) => s.url.endsWith('/transitions'))).toHaveLength(2));
    for (const m of sent) expect(m.body).toMatchObject({ kind: 'machine', runner_id: 'r2' });
  });

  it("what an agent's tasks run on goes to the server with its revision; empty is the agent's own", async () => {
    serve(() => ({ status: 200, body: {} }));
    show(<SettingsPage section="agents" />, '/settings/agents');
    await screen.findByRole('checkbox', { name: 'Check Alpha Agent' });
    expect(await run('settings.taskModel', { agent: 'alpha', model: 'model-two', effort: 'low' }, { via: 'tico' })).toMatchObject({ ok: true });
    expect(sent.at(-1)).toMatchObject({
      url: '/api/v2/bots/a1/task-model',
      body: { task_model: { model: 'model-two', harness: 'claude', effort: 'low' }, expected_revision: 3 },
    });
    await run('settings.taskModel', { agent: 'beta', model: '' }, { via: 'click' });
    expect(sent.at(-1)).toMatchObject({ url: '/api/v2/bots/b2/task-model', body: { task_model: null, expected_revision: 5 } });
  });
});

describe('Settings › Providers', () => {
  const claude = { kind: 'claude_token' as const, label: 'Claude plan', runtime: 'claude' as const, secret_label: 'Setup token', help: '', owned: true, connect: true, paste: true };

  const payerPath = '/api/v2/bots/a1/subscriptions';

  it('offers a member no way to add, change or remove the OpenRouter key', async () => {
    queryClient.setQueryData(['me'], { id: 'human:p2', email: 'ben@example.test', role: 'human', slug: null });
    serve((url) => (url === '/api/v2/providers' ? ok({ enabled: [], default: {}, revision: 1, openrouter_connected: true }) : undefined));
    show(<SettingsPage section="providers" />, '/settings/providers');
    const section = within(await screen.findByRole('region', { name: 'OpenRouter' }));
    expect(section.getByText(/Saved/)).toBeTruthy();
    expect(section.queryByRole('button', { name: 'Change' })).toBeNull();
    expect(section.queryByRole('button', { name: 'Remove' })).toBeNull();
  });

  it('keeps foreign picks visible and disabled, and saves the chosen tool or Not set immediately', async () => {
    const mine = { ...plan, owner_name: 'Zoe', can_assign: true };
    const catalog = plansList({ kinds: [claude], subscriptions: [
      { ...plan, id: 'other', owner_id: 'human:p2', owner_name: 'Abe', name: 'Other plan', can_assign: false },
      { ...mine, id: 'key', name: 'My key', kind: 'anthropic_key' as const },
      { ...mine, id: 'codex', name: 'Codex plan', runtime: 'codex' as const, kind: 'codex_login' as const },
    ] });
    queryClient.setQueryData(subscriptionsQuery.queryKey, catalog);
    let subscriptions: Record<string, { kind: string; person?: string; subscription_id?: string } | null> = {
      claude: { kind: 'pool', person: 'human:p2' },
      codex: { kind: 'plan', subscription_id: 'codex' },
    };
    let resolveSave!: () => void;
    const saved = new Promise<void>((resolve) => { resolveSave = resolve; });
    serve(async (url, method) => {
      if (url === '/api/v2/model-subscriptions') return ok(catalog);
      if (!url.startsWith(payerPath)) return ok({});
      if (method === 'PUT') {
        await saved;
        const { subscriptions: changed } = sent.at(-1)!.body as { subscriptions: typeof subscriptions };
        subscriptions = { ...subscriptions, ...changed };
        if (!subscriptions.claude) delete subscriptions.claude;
      }
      return ok({
        can_edit: true,
        subscriptions,
        ...(method === 'GET' && {
          last_turn: { payers: [subscriptions.claude?.kind === 'key' ? 'New payer' : 'Old payer'], at: null, waits: [] },
        }),
      });
    });
    show(<PaidBy bot="a1" />, '/team/alpha?tab=settings');
    const picker = await screen.findByRole('button', { name: 'Paid by for Claude' });
    expect(picker.textContent).toBe("Abe's pool");
    fireEvent.click(picker);
    const own = await screen.findByRole('menuitem', { name: /^Zoe's pool/ });
    const foreign = screen.getByRole('menuitem', { name: /^Abe's pool/ });
    expect(own.compareDocumentPosition(foreign)).toBe(Node.DOCUMENT_POSITION_FOLLOWING);
    expect(own.textContent).toContain('0 Claude plans');
    expect(own.getAttribute('aria-disabled')).not.toBe('true');
    expect(foreign.getAttribute('aria-disabled')).toBe('true');
    expect(screen.getByRole('menuitem', { name: /^Other plan/ }).getAttribute('aria-disabled')).toBe('true');
    expect(screen.queryByRole('menuitem', { name: /Codex plan/ })).toBeNull();
    fireEvent.click(screen.getByRole('menuitem', { name: /^My key/ }));
    await waitFor(() => expect(sent).toEqual([{
      url: payerPath, method: 'PUT', body: { subscriptions: { claude: { kind: 'key', subscription_id: 'key' } } },
    }]));
    expect(screen.queryByRole('dialog')).toBeNull();
    await act(async () => resolveSave());
    expect(await screen.findByText('New payer')).toBeTruthy();
    const select = () => screen.getByRole('button', { name: 'Paid by for Claude' });
    await waitFor(() => expect(select().textContent).toBe('My key'));
    fireEvent.click(select());
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Not set' }));
    await waitFor(() => expect(select().textContent).toBe('Not set'));
    expect(sent.at(-1)?.body).toEqual({ subscriptions: { claude: null } });
    expect(screen.getByRole('button', { name: 'Paid by for Codex' }).textContent).toBe('Codex plan');
  });

  it('shows the removal impact before confirming and refreshes cached agent picks', async () => {
    const catalog = plansList({ kinds: [], subscriptions: [{ ...plan, removal_agents: 1 }] });
    const payer = [...keys.team.paidBy(), 'a1', false];
    queryClient.setQueryData(subscriptionsQuery.queryKey, catalog);
    queryClient.setQueryData(payer, { subscriptions: { claude: { kind: 'plan', subscription_id: plan.id } } });
    serve((url, method) => url === '/api/v2/model-subscriptions'
      ? ok(sent.some((s) => s.method === 'DELETE') ? { ...catalog, subscriptions: [] } : catalog)
      : method === 'DELETE' ? ok({ deleted: true }) : undefined);
    show(<SettingsPage section="providers" />, '/settings/providers');
    fireEvent.click(await screen.findByRole('button', { name: 'More for Work plan' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Remove' }));
    const dialog = screen.getByRole('alertdialog', { name: 'Remove Work plan?', description: '1 agent will lose Paid by.' });
    expect(sent).toHaveLength(0);
    fireEvent.click(within(dialog).getByRole('button', { name: 'Remove' }));
    await waitFor(() => expect(queryClient.getQueryState(payer)?.isInvalidated).toBe(true));
    expect(sent).toEqual([{ url: `/api/v2/model-subscriptions/${plan.id}?confirm=true`, method: 'DELETE', body: null }]);
  });

  it('adds Claude from the kinds the server lists and offers a setup token when Connect is offline', async () => {
    const catalog = plansList({
      // A kind this app does not know (a newer server's): outside the contract on purpose, so typed by hand.
      kinds: [claude, { ...claude, kind: 'toString' as (typeof claude)['kind'], label: 'Unknown plan' }],
      subscriptions: [],
    });
    queryClient.setQueryData([...subscriptionsQuery.queryKey], catalog);
    let save!: (reply: Reply) => void;
    const pending = new Promise<Reply>((resolve) => { save = resolve; });
    serve((url, method) => {
      if (method === 'GET') return url === '/api/v2/model-subscriptions' ? ok(catalog) : undefined;
      if (url.endsWith('/connect')) return { status: 409, body: { error: { code: 'offline', detail: 'No computer can sign in' } } };
      return pending;
    });
    show(<SettingsPage section="providers" />, '/settings/providers');
    fireEvent.click(await screen.findByRole('button', { name: 'Add' }));
    expect(screen.queryByRole('menuitem', { name: /Unknown plan/ })).toBeNull();
    fireEvent.click(await screen.findByRole('menuitem', { name: /Claude plan/ }));
    fireEvent.click(await screen.findByRole('button', { name: 'Paste instead' }));
    expect(sent).toEqual([{ url: '/api/v2/model-subscriptions/connect', method: 'POST', body: { kind: 'claude_token' } }]);
    fireEvent.change(await screen.findByLabelText('Setup token'), { target: { value: 'sk-ant-test-token' } });
    const submit = screen.getByRole<HTMLButtonElement>('button', { name: 'Connect' });
    fireEvent.click(submit);
    expect(submit.disabled).toBe(true);
    fireEvent.click(submit);
    await waitFor(() => expect(sent.at(-1)).toEqual({
      url: '/api/v2/model-subscriptions',
      method: 'POST',
      body: { kind: 'claude_token', secret: 'sk-ant-test-token' },
    }));
    expect(sent).toHaveLength(2);
    save(ok({ id: 'plan-1', name: 'Work plan' }));
    expect(await screen.findByText('Work plan connected')).toBeTruthy();
  });

  const plan = listedPlan({
    id: 'plan-1', kind: 'claude_login', label: 'Claude plan', name: 'Work plan',
    in_use_on: [], computers: [], owner_id: 'human:p1', owner_name: 'Ana Test', added_by: 'human:p1', added_by_name: 'Ana Test',
    status: 'needs_reconnect', status_at: null, status_detail: '', expired: false, runtime: 'claude', preview: '', usage: null,
    order: null, revision: 1, created_at: '', updated_at: '',
  });
  const restart = { status: 409, body: { error: { code: 'confirm_restart', detail: '2 running runs will stop and start again', running: 2 } } };

  it('reconnects the selected plan only after confirming the restart', async () => {
    queryClient.setQueryData(subscriptionsQuery.queryKey, plansList({ kinds: [claude], subscriptions: [plan] }));
    const url = '/api/v2/model-subscriptions/connect';
    serve((path) => {
      if (path !== url) return;
      if ((sent.at(-1)?.body as { confirm?: boolean } | undefined)?.confirm) {
        return ok({ id: 'login-1', runner_id: 'r1', state: 'waiting', url: 'https://example.test/sign-in' });
      }
      return restart;
    });
    show(<SettingsPage section="providers" open={plan.id} />, '/settings/providers?open=plan-1');
    fireEvent.click(await screen.findByRole('button', { name: 'More for Work plan' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Reconnect' }));
    const ask = await screen.findByRole('alertdialog', { name: 'Restart runs?' });
    expect(ask.textContent).toContain(restart.body.error.detail);
    expect(sent).toEqual([{ url, method: 'POST', body: { subscription: plan.id } }]);
    fireEvent.click(within(ask).getByRole('button', { name: 'Reconnect' }));
    expect(await screen.findByRole('link', { name: 'Open Claude' })).toBeTruthy();
    expect(sent.at(-1)).toEqual({ url, method: 'POST', body: { subscription: plan.id, confirm: true } });
  });

  it('pasting during Reconnect updates the same plan and waits for restart approval', async () => {
    queryClient.setQueryData(subscriptionsQuery.queryKey, plansList({ kinds: [claude], subscriptions: [plan] }));
    const url = `/api/v2/model-subscriptions/${plan.id}`;
    let save!: (reply: Reply) => void;
    const pending = new Promise<Reply>((resolve) => { save = resolve; });
    serve((path, method) => {
      if (path.endsWith('/connect')) return { status: 409, body: { error: { code: 'offline', detail: 'No computer can sign in' } } };
      if (path === url && method === 'POST') return sent.filter((s) => s.url === url).length > 1 ? pending : restart;
      if (path === '/api/v2/model-subscriptions') return ok({ kinds: [claude], subscriptions: [plan] });
    });
    show(<SettingsPage section="providers" open={plan.id} />, '/settings/providers?open=plan-1');
    fireEvent.click(await screen.findByRole('button', { name: 'More for Work plan' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Reconnect' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Paste instead' }));
    fireEvent.change(await screen.findByLabelText('Setup token'), { target: { value: 'sk-ant-replacement-token' } });
    fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Reconnect' }));
    const ask = await screen.findByRole('alertdialog', { name: 'Restart runs?' });
    expect(sent.at(-1)).toEqual({ url, method: 'POST', body: { secret: 'sk-ant-replacement-token' } });
    const approve = within(ask).getByRole<HTMLButtonElement>('button', { name: 'Reconnect' });
    fireEvent.click(approve);
    expect(approve.disabled).toBe(true);
    fireEvent.click(approve);
    await waitFor(() => expect(sent.at(-1)).toEqual({ url, method: 'POST', body: { secret: 'sk-ant-replacement-token', confirm: true } }));
    expect(sent.filter((s) => s.url === url)).toHaveLength(2);
    save(ok(plan));
    expect(await screen.findByText('Work plan connected')).toBeTruthy();
  });

  it.each(['offline', 'runner_version'])('carries restart approval into paste when sign-in returns %s', async (code) => {
    const catalog = plansList({ kinds: [claude], subscriptions: [plan] });
    queryClient.setQueryData(subscriptionsQuery.queryKey, catalog);
    serve((url, method) => {
      if (url.endsWith('/connect')) {
        const approved = (sent.at(-1)?.body as { confirm?: boolean }).confirm;
        return approved ? { status: 409, body: { error: { code, detail: 'No computer can sign in' } } } : restart;
      }
      if (method === 'POST') return ok(plan);
      return ok(catalog);
    });
    show(<SettingsPage section="providers" open={plan.id} />, '/settings/providers?open=plan-1');
    fireEvent.click(await screen.findByRole('button', { name: 'More for Work plan' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Reconnect' }));
    const ask = await screen.findByRole('alertdialog', { name: 'Restart runs?' });
    fireEvent.click(within(ask).getByRole('button', { name: 'Reconnect' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Paste instead' }));
    fireEvent.change(await screen.findByLabelText('Setup token'), { target: { value: 'sk-ant-replacement-token' } });
    fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Reconnect' }));
    await waitFor(() => expect(sent.at(-1)).toMatchObject({
      url: `/api/v2/model-subscriptions/${plan.id}`, body: { secret: 'sk-ant-replacement-token', confirm: true },
    }));
  });

  it('warns before opening sign-in on someone else’s computer and waits for cancellation before paste', async () => {
    const catalog = plansList({ kinds: [claude], subscriptions: [plan] });
    const login = { id: 'login-1', runner_id: 'r1', state: 'waiting', url: 'https://example.test/sign-in' };
    queryClient.setQueryData(subscriptionsQuery.queryKey, catalog);
    let finishCancel!: (reply: Reply) => void;
    const pending = new Promise<Reply>((resolve) => { finishCancel = resolve; });
    serve((url) => {
      if (url.endsWith('/connect')) return ok({ ...login, computer: 'Acme Mac', not_yours: true });
      if (url.endsWith('/cancel')) return sent.filter((s) => s.url === url).length === 1
        ? pending : ok({ ...login, state: 'canceled' });
      if (url.endsWith('/logins/login-1')) return ok(login);
      if (url === '/api/v2/model-subscriptions') return ok(catalog);
    });
    show(<SettingsPage section="providers" open={plan.id} />, '/settings/providers?open=plan-1');
    fireEvent.click(await screen.findByRole('button', { name: 'More for Work plan' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Reconnect' }));
    expect(await screen.findByRole('link', { name: 'Open Claude' })).toBeTruthy();
    expect(screen.getByRole('dialog', { description: /credential passes through someone else's computer.*Acme Mac/i })).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Paste instead' }));
    expect(screen.queryByLabelText('Setup token')).toBeNull();
    finishCancel({ status: 409, body: { error: { code: 'state', detail: 'The sign-in is finishing' } } });
    expect(await screen.findByText('The sign-in is finishing')).toBeTruthy();
    expect(screen.queryByLabelText('Setup token')).toBeNull();
    expect(sent.map(({ url }) => url)).toEqual(['/api/v2/model-subscriptions/connect', '/api/v2/computers/r1/logins/login-1/cancel']);
    fireEvent.click(screen.getByRole('button', { name: 'Paste instead' }));
    expect(await screen.findByLabelText('Setup token')).toBeTruthy();
  });

  it('follows a sign-in that queues after the computer wake deadline until the server ends it', async () => {
    vi.useFakeTimers();
    try {
      queryClient.setQueryData(subscriptionsQuery.queryKey, plansList({ kinds: [claude], subscriptions: [plan] }));
      let finishStart!: (reply: Reply) => void;
      const pending = new Promise<Reply>((resolve) => { finishStart = resolve; });
      let expired = false;
      serve((url) => {
        if (url.endsWith('/connect')) return pending;
        if (url.endsWith('/logins/login-1')) return ok({ state: expired ? 'expired' : 'waiting', url: 'https://example.test/sign-in' });
      });
      show(<SettingsPage section="providers" open={plan.id} />, '/settings/providers?open=plan-1');
      await act(() => vi.advanceTimersByTimeAsync(0));
      fireEvent.click(screen.getByRole('button', { name: 'More for Work plan' }));
      fireEvent.click(screen.getByRole('menuitem', { name: 'Reconnect' }));
      await act(() => vi.advanceTimersByTimeAsync(5 * 60_000));
      expect(sent).toHaveLength(1);
      expect(screen.queryByRole('button', { name: 'Paste instead' })).toBeNull();
      await act(async () => { finishStart(ok({ id: 'login-1', runner_id: 'r1', state: 'waiting' })); });
      expect(screen.getByRole('link', { name: 'Open Claude' })).toBeTruthy();
      expect(screen.queryByRole('button', { name: 'Paste instead' })).toBeNull();
      expired = true;
      await act(() => vi.advanceTimersByTimeAsync(2000));
      await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Paste instead' })); });
      expect(sent).toHaveLength(1);
      expect(screen.getByLabelText('Setup token')).toBeTruthy();
    } finally {
      vi.useRealTimers();
    }
  });

  it('cancels a sign-in queued after the dialog was dismissed', async () => {
    queryClient.setQueryData(subscriptionsQuery.queryKey, plansList({ kinds: [], subscriptions: [plan] }));
    let finishStart!: (reply: Reply) => void;
    const pending = new Promise<Reply>((resolve) => { finishStart = resolve; });
    const connect = '/api/v2/model-subscriptions/connect';
    const cancel = '/api/v2/computers/r1/logins/login-1/cancel';
    serve((url) => {
      if (url === connect) return pending;
      if (url === cancel) return ok({ state: 'canceled' });
    });
    show(<SettingsPage section="providers" open={plan.id} />, '/settings/providers?open=plan-1');
    fireEvent.click(await screen.findByRole('button', { name: 'More for Work plan' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Reconnect' }));
    await waitFor(() => expect(sent.map(({ url }) => url)).toEqual([connect]));

    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    expect(screen.queryByRole('dialog', { name: 'Reconnect Claude plan' })).toBeNull();
    await act(async () => { finishStart(ok({ id: 'login-1', runner_id: 'r1', state: 'requested' })); });
    expect(sent.map(({ url }) => url)).toEqual([connect, cancel]);
  });

  it.each(['member', 'admin'])('shows Add and controls for another pool according to the %s role', async (role) => {
    queryClient.setQueryData(['me'], { id: 'human:p2', email: 'ben@example.test', role: 'person', slug: null });
    const key = { ...claude, kind: 'anthropic_key' as const, label: 'Anthropic API key', secret_label: 'API key', connect: false, owned: false };
    queryClient.setQueryData(subscriptionsQuery.queryKey, plansList({ kinds: [claude, key], subscriptions: [{ ...plan, can_remove: false }] }));
    serve((url) => url === '/api/v2/access'
      ? role === 'admin' ? ok({ you: role, people: [{ id: 'p1', name: 'Ana Test', sign_in: true, left: false }] }) : { status: 403, body: { error: { code: 'forbidden' } } }
      : undefined);
    show(<SettingsPage section="providers" open={plan.id} />, '/settings/providers?open=plan-1');
    expect(await screen.findByTitle(plan.name)).toBeTruthy();
    fireEvent.click(await screen.findByRole('button', { name: 'Add' }));
    expect(await screen.findByRole('menuitem', { name: /^Claude plan/ })).toBeTruthy();
    const keyItem = screen.getByRole('menuitem', { name: /^Anthropic key/ });
    if (role === 'admin') {
      expect(await screen.findByRole('menuitem', { name: 'Add for a teammate' })).toBeTruthy();
    } else {
      expect(screen.queryByRole('menuitem', { name: 'Add for a teammate' })).toBeNull();
      expect(screen.queryByRole('button', { name: 'More for Work plan' })).toBeNull();
      fireEvent.click(keyItem);
      fireEvent.change(await screen.findByLabelText('API key'), { target: { value: 'sk-ant-test-key' } });
      fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Add' }));
      await waitFor(() => expect(sent).toEqual([{
        url: '/api/v2/model-subscriptions', method: 'POST', body: { kind: 'anthropic_key', secret: 'sk-ant-test-key' },
      }]));
    }
  });

  it('does not offer a paste write when another sign-in is already in progress', async () => {
    queryClient.setQueryData(subscriptionsQuery.queryKey, plansList({ kinds: [], subscriptions: [plan] }));
    serve((url) => url.endsWith('/connect')
      ? { status: 409, body: { error: { code: 'state', detail: 'Someone else is connecting' } } } : undefined);
    show(<SettingsPage section="providers" open={plan.id} />, '/settings/providers?open=plan-1');
    fireEvent.click(await screen.findByRole('button', { name: 'More for Work plan' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Reconnect' }));
    expect(await screen.findByText('Someone else is connecting')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Paste instead' })).toBeNull();
  });

  it('replaces a company key in place after restart confirmation', async () => {
    const key = { ...plan, id: 'key-1', name: 'Company key', kind: 'anthropic_key' as const, owner_id: '', status: 'working' as const };
    const catalog = plansList({ kinds: [], subscriptions: [key] });
    const path = '/api/v2/model-subscriptions/key-1';
    queryClient.setQueryData(subscriptionsQuery.queryKey, catalog);
    serve((url, method) => {
      if (url === path && method === 'POST') return sent.length === 1 ? restart : ok(key);
      if (url === '/api/v2/model-subscriptions') return ok(catalog);
    });
    show(<SettingsPage section="providers" />, '/settings/providers');
    fireEvent.click(await screen.findByRole('button', { name: 'More for Company key' }));
    expect(screen.queryByRole('menuitem', { name: 'Refresh usage' })).toBeNull();
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Replace key' }));
    const dialog = await screen.findByRole('dialog', { name: 'Replace key for Company key' });
    fireEvent.change(within(dialog).getByLabelText('API key'), { target: { value: 'made-up-api-key' } });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Replace key' }));
    const confirm = await screen.findByRole('alertdialog', { name: 'Restart runs?' });
    expect(sent).toEqual([{ url: path, method: 'POST', body: { secret: 'made-up-api-key' } }]);
    fireEvent.click(within(confirm).getByRole('button', { name: 'Replace key' }));
    await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull());
    expect(sent.at(-1)).toEqual({ url: path, method: 'POST', body: { secret: 'made-up-api-key', confirm: true } });
  });

  it('groups pool plans by provider without counts, uses account email as primary title, and offers inline Refresh for missing Claude usage', async () => {
    const rows: Subscription[] = [
      {
        ...plan,
        id: 'c1',
        name: "Ana's Claude plan",
        preview: 'ana@acme.example',
        status: 'working',
        order: 1,
        usage: { used_pct: null, window: null, cost_usd_month: null, reason: 'Waiting for a computer to report' },
      },
      {
        ...plan,
        id: 'c2',
        name: 'Primary work',
        preview: 'ana+2@acme.example',
        status: 'working',
        order: 2,
        usage: { used_pct: 45, window: 'week', cost_usd_month: null, resets_at: null },
      },
      {
        ...plan,
        id: 'g1',
        kind: 'codex_login',
        runtime: 'codex',
        label: 'ChatGPT plan',
        name: "Ana's ChatGPT plan",
        preview: 'ana@openai.example',
        status: 'working',
        order: 1,
        usage: { used_pct: 100, window: 'week', cost_usd_month: null, resets_at: '2099-07-01T00:00:00Z' },
      },
    ];
    queryClient.setQueryData(subscriptionsQuery.queryKey, plansList({ kinds: [], subscriptions: rows }));
    serve((url, method) => {
      if (url === '/api/v2/model-subscriptions') return ok({ kinds: [], subscriptions: rows });
      if (method === 'POST' && url.endsWith('/usage-refresh')) return ok({ queued: true });
    });
    show(<SettingsPage section="providers" />, '/settings/providers');
    const mine = within(await screen.findByRole('region', { name: 'Your pool' }));
    expect(mine.getAllByRole('heading', { level: 4 }).map((h) => h.textContent)).toEqual(['Claude', 'ChatGPT']);
    expect(mine.getByText('ana@acme.example')).toBeTruthy();
    expect(mine.queryByText("Ana's Claude plan")).toBeNull();
    expect(mine.getByText('ana+2@acme.example')).toBeTruthy();
    expect(mine.getByText('Primary work')).toBeTruthy();
    expect(mine.getByText('ana@openai.example')).toBeTruthy();
    expect(mine.queryByText("Ana's ChatGPT plan")).toBeNull();
    expect(mine.queryByText('Ana Test')).toBeNull();
    expect(mine.queryByText('Claude plan')).toBeNull();
    expect(mine.queryByText('ChatGPT plan')).toBeNull();
    expect(mine.getByTitle('ana@openai.example').querySelector('.pill')?.textContent).toBe('At limit');
    expect(mine.getByTitle('ana@openai.example').querySelector('.meter')?.classList.contains('is-over')).toBe(true);

    const refresh = within(mine.getByTitle('ana@acme.example')).getByRole('button', { name: 'Refresh' });
    fireEvent.click(refresh);
    await waitFor(() => expect(sent).toContainEqual({ url: '/api/v2/model-subscriptions/c1/usage-refresh', method: 'POST', body: {} }));

    fireEvent.click(mine.getByRole('button', { name: 'More for ana@acme.example' }));
    expect(await screen.findByRole('menuitem', { name: 'Refresh usage' })).toBeTruthy();
  });

  it('offers inline Refresh and Refresh usage menu item for Antigravity plans even when at 100% usage', async () => {
    const agyPlan: Subscription = {
      ...plan,
      id: 'ag1',
      kind: 'antigravity_login',
      runtime: 'antigravity',
      label: 'Antigravity plan',
      name: "Ana's Antigravity plan",
      preview: 'Google sign-in',
      status: 'working',
      order: 1,
      usage: { used_pct: 100, window: 'week', cost_usd_month: null, resets_at: '2099-07-01T00:00:00Z' },
    };
    const agyChecking: Subscription = {
      ...agyPlan,
      id: 'ag2',
      name: "Ana's Antigravity plan 2",
      order: 2,
      usage_refresh: { state: 'requested', requested_at: '2099-01-01T00:00:00Z' },
    };
    queryClient.setQueryData(subscriptionsQuery.queryKey, plansList({ kinds: [], subscriptions: [agyPlan, agyChecking] }));
    serve((url, method) => {
      if (url === '/api/v2/model-subscriptions') return ok({ kinds: [], subscriptions: [agyPlan, agyChecking] });
      if (method === 'POST' && url.endsWith('/usage-refresh')) return ok({ state: 'requested', requested_at: '2099-01-01T00:00:00Z' });
    });
    show(<SettingsPage section="providers" />, '/settings/providers');
    const mine = within(await screen.findByRole('region', { name: 'Your pool' }));
    const firstRow = mine.getByTitle("Ana's Antigravity plan");
    const refreshBtn = within(firstRow).getByRole('button', { name: 'Refresh' });
    fireEvent.click(refreshBtn);
    await waitFor(() =>
      expect(sent).toContainEqual({ url: '/api/v2/model-subscriptions/ag1/usage-refresh', method: 'POST', body: {} }),
    );
    const secondRow = mine.getByTitle("Ana's Antigravity plan 2");
    expect(within(secondRow).getByRole('button', { name: 'Checking…' })).toBeTruthy();

    fireEvent.click(mine.getByRole('button', { name: "More for Ana's Antigravity plan" }));
    expect(await screen.findByRole('menuitem', { name: 'Refresh usage' })).toBeTruthy();
  });

  it('shows each pool’s exit and lets an eligible viewer change it', async () => {
    queryClient.setQueryData(['me'], { id: 'human:p1', role: 'member' });
    const other = { ...plan, id: 'other', name: 'Other plan', owner_id: 'human:p2', owner_name: 'Ben Sample' };
    const catalogPath = '/api/v2/model-subscriptions';
    const exitPath = `${catalogPath}/plan-exits/p1`;
    const office = { id: 'r1', label: 'Office Mac' };
    const studio = { id: 'r2', label: 'Studio Mac' };
    let exit = { person_id: 'p1', runner_id: office.id, runner_label: office.label, generation: 1, can_change: true };
    const catalog = () => (plansList({ kinds: [], subscriptions: [plan, other], plan_exits: [
      exit, { person_id: 'p2', runner_id: null, runner_label: null, generation: 0, can_change: false },
    ] }));
    queryClient.setQueryData(subscriptionsQuery.queryKey, catalog());
    serve((url, method) => {
      if (url === catalogPath) return ok(catalog());
      if (url !== exitPath) return;
      if (method === 'PUT') {
        exit = { ...exit, runner_id: studio.id, runner_label: studio.label, generation: 2 };
        return ok(exit);
      }
      return ok({ ...exit, computers: [office, studio], next_after: null });
    });
    show(<SettingsPage section="providers" />, '/settings/providers');
    const mine = within(await screen.findByRole('region', { name: 'Your pool' }));
    const theirs = within(screen.getByRole('region', { name: "Ben Sample's pool" }));
    expect(mine.getByText('Exit: Office Mac')).toBeTruthy();
    expect(theirs.getByText('Exit: None')).toBeTruthy();
    expect(theirs.queryByRole('button', { name: 'Change' })).toBeNull();

    fireEvent.click(mine.getByRole('button', { name: 'Change' }));
    const dialog = within(await screen.findByRole('dialog', { name: 'Change exit computer' }));
    const computer = await dialog.findByRole('combobox', { name: 'Computer' });
    await waitFor(() => expect(computer.textContent).toBe('Office Mac'));
    fireEvent.click(computer);
    const option = await screen.findByRole('option', { name: 'Studio Mac' });
    fireEvent.pointerDown(option, { pointerType: 'mouse' });
    fireEvent.click(option);
    fireEvent.click(dialog.getByRole('button', { name: 'Save' }));

    expect(await mine.findByText('Exit: Studio Mac')).toBeTruthy();
    expect(sent).toEqual([{ url: exitPath, method: 'PUT', body: { runner_id: studio.id } }]);
  });

  it('the exit picker says why its computers did not load, with Try again for a refusal', async () => {
    queryClient.setQueryData(['me'], { id: 'human:p1', role: 'member' });
    const exitPath = '/api/v2/model-subscriptions/plan-exits/p1';
    const exit = { person_id: 'p1', runner_id: 'r1', runner_label: 'Office Mac', generation: 1, can_change: true };
    queryClient.setQueryData(subscriptionsQuery.queryKey, plansList({ kinds: [], subscriptions: [plan], plan_exits: [exit] }));
    let refuse = true;
    serve((url) => (url === exitPath ? (refuse ? { status: 403, body: { error: { code: 'forbidden', detail: 'No.' } } } : ok({ ...exit, computers: [{ id: 'r1', label: 'Office Mac' }], next_after: null })) : undefined));
    show(<SettingsPage section="providers" />, '/settings/providers');
    const mine = within(await screen.findByRole('region', { name: 'Your pool' }));
    fireEvent.click(mine.getByRole('button', { name: 'Change' }));
    const dialog = within(await screen.findByRole('dialog', { name: 'Change exit computer' }));
    expect(await dialog.findByText("Computers didn't load · no access")).toBeTruthy();
    refuse = false;
    fireEvent.click(dialog.getByRole('button', { name: 'Try again' }));
    expect(await dialog.findByRole('combobox', { name: 'Computer' })).toBeTruthy();
  });

  it('lets members edit their own plan limit from the menu and read other plans’ limits', async () => {
    queryClient.setQueryData(['me'], { id: 'human:p1', role: 'member' });
    let mine = { ...plan, max_live_turns: 20 };
    const other = { ...mine, id: 'other', name: 'Other plan', owner_id: 'human:p2', owner_name: 'Ben Sample', can_remove: false };
    const key = { ...plan, id: 'key', name: 'My key', kind: 'anthropic_key' as const };
    const catalog = () => (plansList({ kinds: [], subscriptions: [mine, other, key] }));
    queryClient.setQueryData(subscriptionsQuery.queryKey, catalog());
    serve((url, method) => {
      if (url === '/api/v2/model-subscriptions') return ok(catalog());
      if (method === 'POST' && url.endsWith(`/model-subscriptions/${plan.id}`)) {
        mine = { ...mine, max_live_turns: 12 };
        return ok(mine);
      }
    });
    function Page() {
      const { open } = useSearch({ strict: false }) as { open?: string };
      return <SettingsPage section="providers" open={open} />;
    }
    show(<Page />, '/settings/providers');
    expect(await screen.findByTitle('Work plan')).toBeTruthy();
    expect(screen.queryByRole('spinbutton', { name: 'Max live turns' })).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: 'More for Work plan' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: /^Max live turns/ }));
    const dialog = within(await screen.findByRole('dialog', { name: 'Max live turns' }));
    const input = dialog.getByRole<HTMLInputElement>('spinbutton', { name: 'Max live turns' });
    const save = dialog.getByRole<HTMLButtonElement>('button', { name: 'Save' });
    expect(input.valueAsNumber).toBe(20);
    expect(save.disabled).toBe(true);
    fireEvent.change(input, { target: { value: '201' } });
    expect(save.disabled).toBe(true);
    expect(sent).toEqual([]);
    fireEvent.change(input, { target: { value: '12' } });
    expect(save.disabled).toBe(false);
    fireEvent.click(save);
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(sent).toEqual([{ url: `/api/v2/model-subscriptions/${plan.id}`, method: 'POST', body: { max_live_turns: 12 } }]);

    fireEvent.click(screen.getByRole('button', { name: "Ben Sample's pool" }));
    expect(screen.queryByRole('button', { name: 'More for Other plan' })).toBeNull();
    fireEvent.click(screen.getByRole('link', { name: 'Other plan' }));
    expect(await screen.findByText('Max live turns')).toBeTruthy();
    expect(screen.getByText('20')).toBeTruthy();
  });

  it('names the provider that answers Decide, and leaves the line out when an older server sends none', async () => {
    const catalog = plansList({ subscriptions: [], kinds: [] });
    let decide: unknown = { mode: 'byo_env', label: 'Local endpoint (llama3.3)' };
    serve((url) => url === '/api/v2/model-subscriptions' ? ok(catalog)
      : url === '/api/v2/providers' ? ok({ enabled: [], default: {}, revision: 1, ...(decide ? { decide } : {}) }) : undefined);
    show(<SettingsPage section="providers" />, '/settings/providers');
    const line = (await screen.findByText('Local endpoint (llama3.3)')).closest('.fact')!;
    expect(line.textContent).toBe('Runs onLocal endpoint (llama3.3)');
    // its own section: it may run with no Agent Tools key at all
    expect(line.closest('section')!.textContent).not.toContain('Agent Tools');
    decide = undefined;
    await act(() => queryClient.invalidateQueries({ queryKey: providersQuery.queryKey }));
    await waitFor(() => expect(screen.queryByText('Decide')).toBeNull());
  });

  it('shows the Agent Tools limit only while Agent Tools is connected', async () => {
    queryClient.setQueryData(['me'], { id: 'human:p1', email: 'ana@example.test', role: 'owner', slug: null });
    let connected = false;
    serve((url) => url === '/api/v2/model-subscriptions' ? ok(plansList({ subscriptions: [], kinds: [] }))
      : url === '/api/v2/providers/gateway' ? ok({ connected, source: connected ? 'settings' : '', editable: true, automatic: false, url: '', default_url: 'https://gateway.acme.example' })
      : undefined);
    show(<SettingsPage section="providers" />, '/settings/providers');
    expect(await screen.findByText('Agent Tools key')).toBeTruthy();
    // the value has a box of its own, so Change stands clear of it
    expect(screen.getByText('None').nextElementSibling?.textContent).toBe('Change');
    expect(screen.queryByText('Agent Tools limit')).toBeNull();
    connected = true;
    await act(() => queryClient.invalidateQueries({ queryKey: ['settings', 'gateway'] }));
    expect(await screen.findByText('Agent Tools limit')).toBeTruthy();
  });

  it.each(['owner', 'human'])('offers a company key to owners and admins only, and names the new Decide provider at once (%s)', async (role) => {
    queryClient.setQueryData(['me'], { id: 'human:p1', email: 'ana@example.test', role, slug: null });
    const catalog = plansList({ subscriptions: [], kinds: [{ kind: 'anthropic_key' as const, runtime: 'claude' as const, label: 'Anthropic API key', secret_label: 'API key', connect: false, help: '', owned: false, paste: true }] });
    let label = 'Off';
    queryClient.setQueryData(subscriptionsQuery.queryKey, catalog);
    serve((url, method) => {
      if (url === '/api/v2/providers') return ok({ enabled: [], default: {}, revision: 1, decide: { mode: 'off', label } });
      if (url !== '/api/v2/model-subscriptions') return undefined;
      if (method !== 'POST') return ok(catalog);
      label = 'Own Anthropic key';
      return ok({ id: 'key' });
    });
    show(<SettingsPage section="providers" />, '/settings/providers');
    expect(await screen.findByText('Off')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Add' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: /Anthropic key/ }));
    const dialog = within(await screen.findByRole('dialog', { name: 'Add API key' }));
    fireEvent.change(dialog.getByLabelText('API key'), { target: { value: 'made-up-api-key' } });
    const box = dialog.queryByRole('checkbox', { name: /^Company key/ });
    expect(!!box).toBe(role === 'owner');
    if (box) fireEvent.click(box);
    fireEvent.click(dialog.getByRole('button', { name: 'Add' }));
    expect(await screen.findByText('Own Anthropic key')).toBeTruthy();
    expect(sent.map((s) => s.body)).toEqual([{ kind: 'anthropic_key', secret: 'made-up-api-key', ...(role === 'owner' && { owner_id: '' }) }]);
  });

  it('shows the empty state inside Your pool and holds Add while the key is saving', async () => {
    const catalog = plansList({ subscriptions: [], kinds: [{ kind: 'anthropic_key' as const, runtime: 'claude' as const, label: 'Anthropic API key', secret_label: 'API key', connect: false, help: '', owned: false, paste: true }] });
    let finish!: (reply: Reply) => void;
    const pending = new Promise<Reply>((resolve) => { finish = resolve; });
    queryClient.setQueryData(subscriptionsQuery.queryKey, catalog);
    serve((url, method) => url === '/api/v2/model-subscriptions' ? method === 'POST' ? pending : ok(catalog) : undefined);
    show(<SettingsPage section="providers" />, '/settings/providers');
    const pool = await screen.findByRole('region', { name: 'Your pool' });
    expect(within(pool).getByText('empty')).toBeTruthy();
    expect(within(pool).queryByText('Picked by 0 agents', { selector: '.provider-pool-count' })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Add' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: /Anthropic key/ }));
    const dialog = within(await screen.findByRole('dialog', { name: 'Add API key' }));
    fireEvent.change(dialog.getByLabelText('API key'), { target: { value: 'made-up-api-key' } });
    const add = dialog.getByRole<HTMLButtonElement>('button', { name: 'Add' });
    fireEvent.click(add);
    fireEvent.click(add);
    expect(add.disabled).toBe(true);
    expect(add.getAttribute('aria-busy')).toBe('true');
    expect(sent).toHaveLength(1);
    finish(ok({ id: 'key' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  });
});

describe('Settings › Agents and Computers', () => {
  it('counts a restored agent when its owner returns to the warm Computers list @s693', async () => {
    function Page() {
      const path = useLocation({ select: (where) => where.pathname });
      const { open } = useSearch({ strict: false }) as { open?: string };
      return path === '/settings/computers' ? <Computers open={open} /> : <Agents />;
    }

    let restored = false;
    const gamma = { id: 'c3', slug: 'gamma', display_name: 'Gamma Agent', machine: { runner_id: 'r1' } };
    serve((url, method) => {
      if (url === '/api/v2/bots/c3/restore' && method === 'POST') {
        restored = true;
        return ok({ status: 'active', restored: true });
      }
      if (url === '/api/v2/bots?include_archived=1&fields=id%2Cslug%2Cdisplay_name%2Cstate%2Cowner_id%2Cbot_owners') return ok([{ ...gamma, state: restored ? 'active' : 'archived', owner_id: 'p1' }]);
      if (url === '/api/employees') return ok(restored ? [...ROWS, gamma] : ROWS);
      if (url === '/api/v2/operations') return ok({ computers: [{ ...MACHINES[0], bots: restored ? ['a1', 'c3'] : ['a1'] }] });
      return undefined;
    });
    const router = show(<Page />, '/settings/computers');
    const initial = await screen.findByRole('link', { name: /^Shared One/ });
    expect(within(initial).getByText('1 agent')).toBeTruthy();
    void router.navigate({ to: '/settings/$section', params: { section: 'agents' } });
    fireEvent.click(await screen.findByRole('button', { name: /Retired/ }));
    fireEvent.click(await screen.findByRole('button', { name: 'Restore' }));
    await waitFor(() => expect(queryClient.getQueryData(agentsQuery.queryKey)).toContainEqual(gamma));
    expect(sent.at(-1)).toMatchObject({ url: '/api/v2/bots/c3/restore', method: 'POST' });
    void router.navigate({ to: '/settings/$section', params: { section: 'computers' }, search: { open: 'computer:r1' } });
    const row = await screen.findByRole('link', { name: /^Shared One/ });
    expect(await within(row).findByText('2 agents')).toBeTruthy();
    const panel = await screen.findByRole('complementary', { name: 'Shared One' });
    expect(within(panel).getByRole('link', { name: /Gamma Agent/ })).toBeTruthy();
  });

  it('refreshes the computer assignments once after a partially successful bulk move settles', async () => {
    const agents = [...ROWS, { id: 'c3', slug: 'gamma', machine: { runner_id: 'r1' } }];
    queryClient.setQueryData(agentsQuery.queryKey, agents);
    queryClient.setQueryData(computersQuery.queryKey, MACHINES);
    let reads = 0;
    let refuse!: (reply: Reply) => void;
    const last = new Promise<Reply>((resolve) => { refuse = resolve; });
    serve((url) => {
      if (url === '/api/v2/operations') {
        reads++;
        return ok({ computers: [{ ...MACHINES[0], bots: ['c3'] }, { ...MACHINES[1], bots: ['a1', 'b2'] }] });
      }
      if (url === '/api/employees') return ok(agents.map((row) => row.slug === 'gamma' ? row : { ...row, machine: { runner_id: 'r2' } }));
      if (url === '/api/v2/bots/gamma/transitions') return last;
      if (url.endsWith('/transitions')) return ok({ id: 'tr1' });
      return undefined;
    });
    show(<SettingsPage section="agents" />, '/settings/agents');
    await screen.findByRole('checkbox', { name: 'Check Alpha Agent' });
    let move!: ReturnType<typeof run>;
    try {
      await act(async () => {
        move = run('settings.moveAgents', { agents: ['alpha', 'beta', 'gamma'], computer: 'r2' }, { via: 'click' });
      });
      expect(sent.filter((request) => request.url.endsWith('/transitions'))).toHaveLength(3);
      expect(reads).toBe(0);
    } finally {
      refuse({ status: 403, body: { detail: 'Move refused' } });
      await act(async () => { await move; });
    }
    expect(await move).toMatchObject({ ok: true, out: { moved: 2, failed: ['gamma'] } });
    expect(reads).toBe(1);
  });
});

const MACHINES = [
  { id: 'r1', label: 'Shared One', cloud_machine: { shared: true }, online: true, platform: 'linux', version: '0.0.9', screen_available: true, screen: 'view', bots: ['a1'], gateway_fallback: false },
  { id: 'r2', label: 'Spare Two', online: false, gateway_fallback: false },
];
/** A small server: the computers and agents read back as written (a write re-reads its list). */
const byComputer = () => {
  const machines = MACHINES.map((m) => ({ ...m }));
  const agents = [{ ...ROWS[0], machine: { runner_id: 'r1', label: 'Shared One', generation: 7 } }, ROWS[1]];
  queryClient.setQueryData(computersQuery.queryKey, machines);
  queryClient.setQueryData(agentsQuery.queryKey, agents as never);
  serve((url, method) => {
    const label = /^\/api\/v2\/computers\/r1\/label$/.test(url) && method === 'POST';
    if (label) machines[0]!.label = (sent.at(-1)?.body as { label: string }).label;
    if (url === '/api/v2/operations') return { status: 200, body: { computers: machines } };
    if (url === '/api/employees') return { status: 200, body: agents };
    if (url === '/api/v2/sleep') return ok({ sleep: { hosted: false } });
    return { status: 200, body: {} };
  });
};

describe('Settings › Agents › a computer', () => {
  it('the panel shows its facts and agents; Restart asks, then restarts; the screen setting saves', async () => {
    byComputer();
    const router = show(<SettingsPage section="agents" open="computer:r1" />, '/settings/agents?open=computer%3Ar1');
    const panel = await screen.findByRole('complementary', { name: 'Shared One' });
    expect(within(panel).getByText('Online')).toBeTruthy();
    expect(within(panel).getByText('linux')).toBeTruthy();
    expect(within(panel).getByRole('link', { name: /Alpha Agent/ }).getAttribute('href')).toBe('/team/alpha');
    expect(within(panel).queryByText('Beta Agent')).toBeNull();
    // Opened from a link, the list is grouped by computer.
    expect(screen.getByRole('link', { name: 'Open Spare Two' })).toBeTruthy();

    fireEvent.click(within(panel).getByRole('button', { name: 'Control' }));
    await waitFor(() => expect(sent.at(-1)).toMatchObject({ url: '/api/v2/computers/r1/screen', body: { mode: 'control' } }));

    fireEvent.click(within(panel).getByRole('button', { name: 'Restart' }));
    const ask = await screen.findByRole('dialog', { name: 'Restart Shared One?' });
    fireEvent.click(within(ask).getByRole('button', { name: 'Restart' }));
    await waitFor(() => expect(sent.at(-1)).toMatchObject({ url: '/api/v2/computers/r1/restart', method: 'POST' }));

    fireEvent.click(within(panel).getByRole('button', { name: 'Close' }));
    await waitFor(() => expect(router.state.location.search).toEqual({}));
  });

  it('rename and remove change the list at once', async () => {
    byComputer();
    show(<SettingsPage section="agents" open="computer:r1" />, '/settings/agents?open=computer%3Ar1');
    const panel = await screen.findByRole('complementary', { name: 'Shared One' });
    fireEvent.click(within(panel).getByRole('button', { name: 'Rename' }));
    fireEvent.change(await screen.findByRole('textbox', { name: 'Name' }), { target: { value: 'Shared Three' } });
    fireEvent.click(within(screen.getByRole('dialog', { name: 'Rename computer' })).getByRole('button', { name: 'Rename' }));
    await waitFor(() => expect(sent.at(-1)).toMatchObject({ url: '/api/v2/computers/r1/label', body: { label: 'Shared Three' } }));
    await waitFor(() => expect(queryClient.getQueryData<{ id: string; label: string }[]>(computersQuery.queryKey)?.[0]?.label).toBe('Shared Three'));

    fireEvent.click(within(await screen.findByRole('complementary', { name: 'Shared Three' })).getByRole('button', { name: 'Remove' }));
    fireEvent.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Remove' }));
    await waitFor(() => expect(sent.at(-1)).toMatchObject({ url: '/api/v2/computers/r1/revoke', method: 'POST' }));
  });

  it('Settings › Computers opens the same panel with its Tico models setting on the first read @s1075', async () => {
    let reads = 0;
    serve((url) => {
      if (url === '/api/v2/operations') {
        reads++;
        return ok({ computers: [{ ...MACHINES[0], gateway_fallback: true }] });
      }
      return undefined;
    });
    show(<SettingsPage section="computers" open="r1" />, '/settings/computers?open=r1');
    const panel = await screen.findByRole('complementary', { name: 'Shared One' });
    expect(within(panel).getByText('Tico machine')).toBeTruthy();
    const gateway = within(panel).getByRole('switch', { name: 'Fall back to Tico models', checked: true });
    expect(reads).toBe(1);
    fireEvent.click(gateway);
    await waitFor(() => expect(sent.at(-1)).toMatchObject({ url: '/api/v2/computers/r1/gateway-fallback', body: { on: false } }));
  });

  it.each([true, false])('with the fallback off, offers it only to a company already on Tico models (%s)', async (served) => {
    const row = { id: 'tico-medium-1.0', label: 'Medium', provider: 'tico', runtime: 'pi', served };
    const catalog = { ...MODELS, models: [...MODELS.models, row] };
    queryClient.setQueryData(modelsQuery.queryKey, catalog as never);
    serve((url) => (url === '/api/v2/operations' ? ok({ computers: [MACHINES[0]] }) : url === '/api/v2/models' ? ok(catalog) : undefined));
    show(<SettingsPage section="computers" open="r1" />, '/settings/computers?open=r1');
    const panel = await screen.findByRole('complementary', { name: 'Shared One' });
    expect(!!within(panel).queryByRole('switch', { name: 'Fall back to Tico models' })).toBe(served);
  });
});

describe('Settings › Computers', () => {
  it('keeps the saved turn limit when a pause is cancelled or refused', async () => {
    serve((url) => {
      if (url === '/api/v2/operations') return ok({ computers: [{ ...MACHINES[0], turns_at_once: 12, turn_limit: 12 }] });
      if (url.endsWith('/turns-at-once')) return { status: 403, body: { error: { code: 'forbidden', detail: 'Only admins may pause it' } } };
      return undefined;
    });
    show(<SettingsPage section="computers" open="r1" />, '/settings/computers?open=r1');
    const limit = await screen.findByRole('combobox', { name: 'Turns at once' });
    const pause = async () => {
      fireEvent.click(limit);
      const option = await screen.findByRole('option', { name: 'Pause' });
      fireEvent.pointerDown(option, { pointerType: 'mouse' });
      fireEvent.click(option);
      return within(await screen.findByRole('alertdialog', { name: 'Pause this computer?' }));
    };
    fireEvent.click((await pause()).getByRole('button', { name: 'Cancel' }));
    expect(sent.filter((r) => r.url.endsWith('/turns-at-once'))).toHaveLength(0);
    fireEvent.click((await pause()).getByRole('button', { name: 'Pause' }));
    expect(await screen.findByText('Only admins may pause it')).toBeTruthy();
    expect(limit.textContent).toBe('12');
  });

  it('validates a custom limit, confirms pausing, and restores Automatic with its effective limit', async () => {
    let saved: number | null = null;
    const state = () => ({ turns_at_once: saved, turn_limit: saved ?? 8 });
    serve((url, method) => {
      if (url === '/api/v2/operations') return ok({ computers: [{ ...MACHINES[0], ...state() }] });
      if (method === 'POST' && url.endsWith('/turns-at-once')) {
        saved = (sent.at(-1)?.body as { turns_at_once: number | null }).turns_at_once;
        return ok(state());
      }
      return undefined;
    });
    show(<SettingsPage section="computers" open="r1" />, '/settings/computers?open=r1');
    const limit = await screen.findByRole('combobox', { name: 'Turns at once' });
    const choose = async (label: string) => {
      fireEvent.click(limit);
      const option = await screen.findByRole('option', { name: label });
      fireEvent.pointerDown(option, { pointerType: 'mouse' });
      fireEvent.click(option);
    };
    const custom = async () => {
      await choose('Set a limit');
      return within(await screen.findByRole('dialog', { name: 'Turns at once' }));
    };
    const writeLimit = (dialog: ReturnType<typeof within>, value: string) => {
      fireEvent.change(dialog.getByRole('spinbutton', { name: 'Limit' }), { target: { value } });
      fireEvent.click(dialog.getByRole('button', { name: 'Save' }));
    };
    const dialog = await custom();
    for (const invalid of ['0', '', '1.5', '257']) {
      writeLimit(dialog, invalid);
      expect(dialog.getByText('Enter 1 to 256')).toBeTruthy();
      expect(sent.filter((r) => r.url.endsWith('/turns-at-once'))).toEqual([]);
    }
    writeLimit(dialog, '1');
    await waitFor(() => expect(limit.textContent).toBe('1'));
    writeLimit(await custom(), '256');
    await waitFor(() => expect(limit.textContent).toBe('256'));

    await choose('Pause');
    const pause = within(await screen.findByRole('alertdialog', { name: 'Pause this computer?' }));
    expect(pause.getByText(/Running turns finish.*including turns started by a person’s message/)).toBeTruthy();
    fireEvent.click(pause.getByRole('button', { name: 'Pause' }));
    await waitFor(() => expect(limit.textContent).toBe('Paused'));
    const row = await screen.findByRole('link', { name: /^Shared One/ });
    expect(within(row).getByText('Paused')).toBeTruthy();

    await choose('Automatic');
    await waitFor(() => expect(limit.textContent).toBe('Automatic (8)'));
    expect(sent.filter((r) => r.url.endsWith('/turns-at-once')).map((r) => r.body)).toEqual([
      { turns_at_once: 1 }, { turns_at_once: 256 }, { turns_at_once: 0 }, { turns_at_once: null },
    ]);
  });

  it('reads a paused computer for a member without offering its turn limit editor', async () => {
    queryClient.setQueryData(['me'], { id: 'human:p1', role: 'member' });
    serve((url) => {
      if (url === '/api/v2/access') return { status: 403, body: {} };
      if (url === '/api/v2/operations') return ok({ computers: [{ ...MACHINES[0], turns_at_once: 0, turn_limit: 0 }] });
      return undefined;
    });
    show(<SettingsPage section="computers" open="r1" />, '/settings/computers?open=r1');
    const row = await screen.findByRole('link', { name: /^Shared One/ });
    expect(within(row).getByText('Paused')).toBeTruthy();
    const panel = within(await screen.findByRole('complementary', { name: 'Shared One' }));
    expect(panel.getAllByText('Paused')).toHaveLength(2);
    expect(panel.queryByRole('combobox', { name: 'Turns at once' })).toBeNull();
  });

  it('lists each active computer once with its reported kind, state, version and agent count @s1075', async () => {
    const computers = [
      { id: 'r1', label: 'Shared One', cloud_machine: { shared: true }, online: true, version: '0.0.9', bots: ['a1', 'b2'] },
      { id: 'r2', label: 'Build Cloud', cloud_machine: { shared: false }, online: true, restarting: '2026-11-22T20:00:00Z', version: '0.0.8', bots: ['d4'] },
      { id: 'r3', label: 'Studio', online: false, version: '0.0.7', bots: [] },
      { id: 'r4', label: 'Revoked', online: false, revoked_at: '2026-11-22T20:00:00Z' },
    ];
    queryClient.setQueryData(['directory'], { actors: [], byId: {} });
    queryClient.setQueryData(agentsQuery.queryKey, [...ROWS, { id: 'd4', slug: 'delta' }]);
    serve((url) => {
      if (url === '/api/v2/operations') return ok({ computers });
      if (url === '/api/v2/sleep') return ok({ sleep: { hosted: true, hours: 0 } });
      return undefined;
    });
    show(<SettingsPage section="computers" />, '/settings/computers');
    const shared = await screen.findByRole('link', { name: /^Shared One/ });
    const cloud = screen.getByRole('link', { name: /^Build Cloud/ });
    const own = screen.getByRole('link', { name: /^Studio/ });
    for (const [row, facts] of [
      [shared, ['Tico machine', 'Online', '0.0.9', '2 agents']],
      [cloud, ['Tico machine (dedicated)', 'Restarting', '0.0.8', '1 agent']],
      [own, ['Your computer', 'Offline', '0.0.7', '0 agents']],
    ] as const) {
      for (const fact of facts) expect(within(row).getByText(fact)).toBeTruthy();
    }
    expect(screen.getAllByRole('link').filter((link) => link.getAttribute('href')?.startsWith('/settings/computers?open='))).toHaveLength(3);
  });

  it('opens the selected machine’s existing panel from its row and closes it again', async () => {
    function Page() {
      const { open } = useSearch({ strict: false }) as { open?: string };
      return <SettingsPage section="computers" open={open} />;
    }
    byComputer();
    const router = show(<Page />, '/settings/computers');
    const row = await screen.findByRole('link', { name: /^Spare Two/ });
    fireEvent.click(row);
    const panel = await screen.findByRole('complementary', { name: 'Spare Two' });
    expect(router.state.location.search).toEqual({ open: 'computer:r2' });
    expect(row.getAttribute('aria-expanded')).toBe('true');
    fireEvent.click(within(panel).getByRole('button', { name: 'Close' }));
    await waitFor(() => expect(screen.queryByRole('complementary', { name: 'Spare Two' })).toBeNull());
    expect(row.getAttribute('aria-expanded')).toBe('false');
  });

  it('refreshes both counts after a move while the computers list is closed', async () => {
    function Page() {
      const path = useLocation({ select: (where) => where.pathname });
      return path === '/settings/computers' ? <SettingsPage section="computers" /> : <span>Agent settings</span>;
    }
    let moved = false;
    let reads = 0;
    const agents = [{ ...ROWS[0]!, machine: { runner_id: 'r1', generation: 7 } }, ROWS[1]!];
    queryClient.setQueryData(computersQuery.queryKey, [
      { ...MACHINES[0]!, bots: ['a1', 'b2'] },
      { ...MACHINES[1]!, bots: [] },
    ]);
    queryClient.setQueryData(agentsQuery.queryKey, agents);
    serve((url, method) => {
      if (url === '/api/v2/bots/alpha/transitions' && method === 'POST') {
        moved = true;
        return ok({ id: 'tr1' });
      }
      if (url === '/api/v2/operations') {
        reads++;
        return ok({
          computers: [
            { ...MACHINES[0], bots: moved ? ['b2'] : ['a1', 'b2'] },
            { ...MACHINES[1], bots: moved ? ['a1'] : [] },
          ],
        });
      }
      if (url === '/api/employees') return ok(moved ? [{ ...agents[0], machine: { runner_id: 'r2', generation: 8 } }, agents[1]] : agents);
      return undefined;
    });
    const router = show(<Page />, '/team/alpha');
    await screen.findByText('Agent settings');
    expect(await run('agents.move', { slug: 'alpha', computer: 'r2' }, { via: 'click' })).toMatchObject({ ok: true });
    await router.navigate({ to: '/settings/$section', params: { section: 'computers' } });
    const from = await screen.findByRole('link', { name: /^Shared One/ });
    const to = screen.getByRole('link', { name: /^Spare Two/ });
    expect(await within(from).findByText('1 agent')).toBeTruthy();
    expect(await within(to).findByText('1 agent')).toBeTruthy();
    expect(reads).toBe(1);
  });

  it('counts only the assigned agents the operator can see in the roster', async () => {
    queryClient.setQueryData(['me'], { id: 'human:p1', role: 'person' });
    queryClient.setQueryData(computersQuery.queryKey, [
      { ...MACHINES[0]!, owner_id: 'p1', may_manage: true, bots: ['a1', 'hidden'] },
    ]);
    // A see-only agent has no machine in the roster.
    queryClient.setQueryData(agentsQuery.queryKey, [{ id: 'a1', slug: 'alpha', display_name: 'Alpha Agent' }]);
    serve((url) => url === '/api/v2/access' ? { status: 403, body: { detail: 'Admins only' } } : undefined);
    show(<SettingsPage section="computers" open="r1" />, '/settings/computers?open=r1');
    expect(within(await screen.findByRole('link', { name: /^Shared One/ })).getByText('1 agent')).toBeTruthy();
    const panel = screen.getByRole('complementary', { name: 'Shared One' });
    expect(within(panel).getAllByRole('link')).toHaveLength(1);
    expect(within(panel).getByRole('link', { name: /Alpha Agent/ })).toBeTruthy();
  });

  it('an operator can restart or remove their empty computer but cannot rename it or change its fallback to Tico models', async () => {
    queryClient.setQueryData(['me'], { id: 'human:p1', role: 'person' });
    queryClient.setQueryData(computersQuery.queryKey, [{ ...MACHINES[1]!, owner_id: 'p1', may_manage: true, bots: [], gateway_fallback: true }]);
    serve((url) => url === '/api/v2/access' ? { status: 403, body: { detail: 'Admins only' } } : undefined);
    show(<SettingsPage section="computers" open="r2" />, '/settings/computers?open=r2');
    const panel = within(await screen.findByRole('complementary', { name: 'Spare Two' }));
    expect(panel.getByRole<HTMLButtonElement>('button', { name: 'Restart' }).disabled).toBe(false);
    expect(panel.getByRole<HTMLButtonElement>('button', { name: 'Remove' }).disabled).toBe(false);
    expect(panel.queryByRole('button', { name: 'Rename' })).toBeNull();
    expect(panel.getByRole('switch', { name: 'Fall back to Tico models' }).getAttribute('aria-disabled')).toBe('true');
  });

  it('hides the last computer and its panel while removal is pending, and restores both if refused', async () => {
    let finish!: (reply: Reply) => void;
    const removal = new Promise<Reply>((resolve) => { finish = resolve; });
    queryClient.setQueryData(computersQuery.queryKey, [MACHINES[1]!]);
    serve((url, method) => url === '/api/v2/computers/r2/revoke' && method === 'POST' ? removal : undefined);
    show(<SettingsPage section="computers" open="r2" />, '/settings/computers?open=r2');
    const panel = await screen.findByRole('complementary', { name: 'Spare Two' });
    fireEvent.click(within(panel).getByRole('button', { name: 'Remove' }));
    fireEvent.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Remove' }));
    try {
      expect(await screen.findByText('No computers yet')).toBeTruthy();
      expect(screen.queryByRole('link', { name: /^Spare Two/ })).toBeNull();
      expect(screen.queryByRole('complementary', { name: 'Spare Two' })).toBeNull();
    } finally {
      finish({ status: 403, body: { detail: 'Removal refused' } });
    }
    expect(await screen.findByRole('link', { name: /^Spare Two/ })).toBeTruthy();
    expect(screen.getByRole('complementary', { name: 'Spare Two' })).toBeTruthy();
  });

  it.each([false, true])('clears the removed computer’s selection and preserves a new selection (%s)', async (selectAnother) => {
    function Page() {
      const { open } = useSearch({ strict: false }) as { open?: string };
      return <SettingsPage section="computers" open={open} />;
    }

    let finish!: (reply: Reply) => void;
    const removal = new Promise<Reply>((resolve) => { finish = resolve; });
    queryClient.setQueryData(computersQuery.queryKey, MACHINES);
    serve((url) => url === '/api/v2/computers/r1/revoke' ? removal : undefined);
    const router = show(<Page />, '/settings/computers?open=r1');
    const panel = await screen.findByRole('complementary', { name: 'Shared One' });
    fireEvent.click(within(panel).getByRole('button', { name: 'Remove' }));
    fireEvent.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Remove' }));
    try {
      await waitFor(() => expect(screen.queryByRole('link', { name: /^Shared One/ })).toBeNull());
      if (selectAnother) {
        fireEvent.click(screen.getByRole('link', { name: /^Spare Two/ }));
        await screen.findByRole('complementary', { name: 'Spare Two' });
      }
    } finally {
      await act(async () => { finish(ok({})); });
    }
    expect(router.state.location.search).toEqual(selectAnother ? { open: 'computer:r2' } : {});
    if (selectAnother) expect(screen.getByRole('complementary', { name: 'Spare Two' })).toBeTruthy();
  });

  it('a stopped hosted server starts for an owner, says why when held with a link to Tico support, and Tico cannot start it @s704', async () => {
    serve((url) =>
      url === '/api/v2/hosted-servers/h1/start' ? ok({ state: 'paused', message: 'Out of credit', credit_url: 'https://help.example.test/credit' }) : undefined,
    );
    queryClient.setQueryData(computersQuery.queryKey, []);
    queryClient.setQueryData(hostedQuery.queryKey, { state: 'ok', servers: [{ server_id: 'h1', kind: 'tico', power: 'stopped' }] });
    show(<Computers />, '/settings/computers');
    const line = (await screen.findByText('Tico server')).closest('.row') as HTMLElement;
    expect(within(line).getByText('Stopped')).toBeTruthy();
    fireEvent.click(within(line).getByRole('button', { name: 'Start' }));
    await waitFor(() => expect(sent.at(-1)).toMatchObject({ url: '/api/v2/hosted-servers/h1/start', method: 'POST' }));
    expect(await within(line).findByText('Out of credit')).toBeTruthy();
    expect(within(line).getByRole('link', { name: 'Tico support' }).getAttribute('href')).toBe('https://help.example.test/credit');
    sent = [];
    expect(await run('settings.startServer', { server: 'h1' }, { via: 'tico' })).toMatchObject({ ok: false, error: 'not_allowed' });
    expect(sent).toHaveLength(0);
  });

  it('Add computer makes a one-time code in the dialog; Tico cannot @s728', async () => {
    queryClient.setQueryData(computersQuery.queryKey, []);
    serve((url, method) => (url === '/api/v2/enrollments' && method === 'POST' ? ok({ code: 'JOIN-4821' }) : undefined));
    show(<AddComputer />, '/settings/computers');
    fireEvent.click(await screen.findByRole('button', { name: 'Add computer' }));
    const dlg = await screen.findByRole('dialog', { name: 'Add a computer' });
    fireEvent.change(within(dlg).getByRole('textbox', { name: 'Name' }), { target: { value: 'Studio' } });
    fireEvent.click(within(dlg).getByRole('button', { name: 'Get code' }));
    expect((await within(dlg).findAllByText(/JOIN-4821/)).length).toBeGreaterThan(0);
    expect(sent).toContainEqual({ url: '/api/v2/enrollments', method: 'POST', body: { operator: 'p1' } });
    expect(await run('settings.addComputer', {}, { via: 'tico' })).toMatchObject({ ok: false, error: 'not_allowed' });
  });
});

describe('Settings › Agents › drag', () => {
  const group = (id: string) => document.querySelector(`section[data-target="group:computer:${id}"]`) as Element;
  const row = (slug: string) => document.querySelector(`[data-target="agent:${slug}"]`) as Element;

  it("a row dropped on another computer's group moves there; checked rows go with it", async () => {
    byComputer();
    show(<SettingsPage section="agents" />, '/settings/agents');
    fireEvent.click(await screen.findByRole('button', { name: 'Computer' }));
    await screen.findByRole('link', { name: 'Open Spare Two' });
    dragTo(row('beta'), group('r2').querySelector('.stage-head'));
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0]).toMatchObject({ url: '/api/v2/bots/beta/transitions', body: { kind: 'machine', runner_id: 'r2' } });
    expect(document.querySelector('[data-drop], .is-drag')).toBeNull();

    sent = [];
    fireEvent.click(screen.getByRole('checkbox', { name: 'Check Alpha Agent' }));
    fireEvent.click(screen.getByRole('checkbox', { name: 'Check Beta Agent' }));
    dragTo(row('alpha'), group('r2'));
    await waitFor(() => expect(sent).toHaveLength(2));
    expect(sent.map((x) => x.url).sort()).toEqual(['/api/v2/bots/alpha/transitions', '/api/v2/bots/beta/transitions']);
  });

  it('a drop on "No computer", on its own group, or a drag from a control or a touch moves nothing', async () => {
    byComputer();
    show(<SettingsPage section="agents" />, '/settings/agents');
    fireEvent.click(await screen.findByRole('button', { name: 'Computer' }));
    await screen.findByRole('link', { name: 'Open Spare Two' });
    const alpha = row('alpha');
    expect(alpha.getAttribute('draggable')).toBe('true');
    dragTo(alpha, group(''));
    dragTo(alpha, group('r1'));
    dragTo(alpha, group('r2'), { press: within(alpha as HTMLElement).getByRole('checkbox') });
    dragTo(alpha, group('r2'), { pointerType: 'touch' });
    await act(async () => {});
    expect(sent).toEqual([]);
  });

  it('grouped by team, rows do not drag', async () => {
    byComputer();
    show(<SettingsPage section="agents" />, '/settings/agents');
    await screen.findByRole('link', { name: 'Alpha Agent' });
    expect(row('alpha').getAttribute('draggable')).toBeNull();
  });
});

describe('Settings actions', () => {
  it('person-only changes are refused when Tico asks, and nothing is sent', async () => {
    serve(() => ({ status: 200, body: {} }));
    show(<SettingsPage section="agents" />, '/settings/agents');
    await screen.findByRole('checkbox', { name: 'Check Alpha Agent' });
    const asks: [string, unknown][] = [
      ['settings.makeOwner', { person: 'p2', keepAdmin: true }],
      ['settings.changeEmail', { email: 'new@example.test', again: 'new@example.test' }],
      ['settings.removePerson', { person: 'p2' }],
      ['settings.agentOwners', { agent: 'a1', add: ['p2'], remove: [] }],
      ['settings.agentMail', { agent: 'a1', on: true }],
      ['settings.saveDirectory', { source: 'scim', interval: 60, massLeave: 10, groups: [], orgUnits: [], domains: [] }],
      ['settings.scimToken', {}],
      ['settings.syncDirectory', { plan: 'h1', confirm: true }],
    ];
    for (const [id, input] of asks) expect(await run(id, input, { via: 'tico' })).toEqual({ ok: false, error: 'not_allowed' });
    expect(sent).toEqual([]);
  });

  it('the default model shows at once and goes back when the server refuses @s711 @s1076', async () => {
    let refuse!: () => void;
    serve((url, method) =>
      method === 'PUT' && url === '/api/v2/providers'
        ? new Promise<Reply>((r) => (refuse = () => r({ status: 409, body: { error: { code: 'version_conflict', detail: 'Changed' } } })))
        : { status: 200, body: {} },
    );
    queryClient.setQueryData(providersQuery.queryKey, { enabled: ['anthropic'], default: { model: 'model-one' }, revision: 4, meeting_model: '' });
    show(<SettingsPage section="agents" />, '/settings/agents');
    await screen.findByText('Defaults');
    const done = run('settings.defaultModel', { model: 'model-two' }, { via: 'click' });
    await waitFor(() => expect(queryClient.getQueryData<{ default: { model: string } }>(providersQuery.queryKey)?.default.model).toBe('model-two'));
    expect(sent[0]).toMatchObject({ url: '/api/v2/providers', method: 'PUT', body: { enabled: ['anthropic'], model: 'model-two', expected_revision: 4 } });
    expect((sent[0]?.body as Record<string, unknown>).meeting_model).toBeUndefined();
    refuse();
    expect((await done).ok).toBe(false);
  });
});

describe('Settings search', () => {
  it('offers only the settings the reader may change @s1130', async () => {
    queryClient.setQueryData(['me'], { id: 'human:p2', email: 'ben@example.test', role: 'person', slug: null });
    serve((url) => {
      if (url.startsWith('/api/v2/access')) return { status: 403, body: { error: { code: 'forbidden', detail: 'Admins' } } };
      return { status: 200, body: {} };
    });
    show(<SettingsPage section="agents" />, '/settings/agents');
    const box = await screen.findByRole('textbox', { name: 'Search settings' });
    fireEvent.change(box, { target: { value: 'alerts' } });
    expect((await screen.findByRole('link', { name: 'Notifications' })).getAttribute('href')).toBe('/settings/account?open=setting:notify_browser');
    fireEvent.change(box, { target: { value: 'company name' } });
    expect(await screen.findByText('No settings found')).toBeTruthy();
  });
});

describe('Settings › Agents › an opened agent', () => {
  const EVERY = { everyone: true, people: [], teams: [], bots: [] };
  const PEOPLE = [...ACTORS, { id: 'human:p2', kind: 'person', name: 'Ben Sample', hue: 4 }];
  const agent = (id: string, slug: string, name: string) => ({ id, slug, display_name: name, state: 'active' as const, owner_id: 'human:p1', bot_owners: [], access: SEES, owners: [] });
  /** Alpha opened; `teams` are the groups its access may name, `stopped` its stopped runs. */
  const open = ({ teams, stopped = [] }: { teams?: { id: string; name: string }[]; stopped?: unknown[] } = {}) => {
    queryClient.setQueryData(['directory'], { actors: PEOPLE, byId: Object.fromEntries(PEOPLE.map((a) => [a.id, a])) });
    queryClient.setQueryData(botsQuery.queryKey, [agent('a1', 'alpha', 'Alpha Agent'), agent('b2', 'beta', 'Beta Agent')]);
    queryClient.setQueryData(botAccessQuery('a1').queryKey, { bot: 'a1', see: EVERY, read: EVERY, write: EVERY, revision: 2, ...(teams ? { teams } : {}) });
    queryClient.setQueryData(botMailQuery('a1').queryKey, { outbound_send: false, company_send: true } as never);
    queryClient.setQueryData(stoppedRunsQuery('a1').queryKey, stopped as never);
    serve((_url, method) => (method === 'GET' ? { status: 404, body: { detail: 'not_found' } } : { status: 200, body: {} }));
    show(<SettingsPage section="agents" open="alpha" />, '/settings/agents?open=alpha');
  };

  it('Access: Private with one person sends the same people for see, read and write; Tico cannot @s1112', async () => {
    open();
    const line = (await screen.findByText('Open')).closest('.fact') as HTMLElement;
    fireEvent.click(within(line).getByRole('button', { name: 'Edit' }));
    const dlg = await screen.findByRole('dialog', { name: 'Who can use Alpha Agent' });
    fireEvent.click(within(dlg).getByRole('button', { name: 'Private' }));
    fireEvent.click(within(dlg).getByRole('checkbox', { name: 'Ben Sample' }));
    fireEvent.click(within(dlg).getByRole('button', { name: 'Save' }));
    const only = { everyone: false, people: ['p2'], teams: [], bots: [] };
    await waitFor(() => expect(sent[0]).toMatchObject({ url: '/api/v2/bots/a1/access', method: 'PUT', body: { see: only, read: only, write: only, revision: 2 } }));
    expect(await run('settings.agentAccess', { agent: 'a1', see: EVERY, read: EVERY, write: EVERY }, { via: 'tico' })).toMatchObject({ ok: false, error: 'not_allowed' });
  });

  it('Owners: the maker stays, a checked person is added @s1113', async () => {
    open();
    const line = (await screen.findByText('Owners')).closest('.fact') as HTMLElement;
    fireEvent.click(within(line).getByRole('button', { name: 'Edit' }));
    const dlg = await screen.findByRole('dialog', { name: 'Who owns Alpha Agent' });
    expect(within(dlg).getByRole('checkbox', { name: 'Ana Test' }).hasAttribute('data-disabled')).toBe(true);
    fireEvent.click(within(dlg).getByRole('checkbox', { name: 'Ben Sample' }));
    fireEvent.click(within(dlg).getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(sent[0]).toMatchObject({ url: '/api/v2/bots/a1/co-owners', method: 'POST', body: { add: ['p2'], remove: [] } }));
  });

  it('Access: Private can name a group and another agent, not only people @s1112', async () => {
    open({ teams: [{ id: 'product', name: 'Product' }] });
    const line = (await screen.findByText('Open')).closest('.fact') as HTMLElement;
    fireEvent.click(within(line).getByRole('button', { name: 'Edit' }));
    const dlg = await screen.findByRole('dialog', { name: 'Who can use Alpha Agent' });
    fireEvent.click(within(dlg).getByRole('button', { name: 'Private' }));
    expect(within(dlg).queryByRole('checkbox', { name: 'Alpha Agent' })).toBeNull();
    fireEvent.click(within(dlg).getByRole('checkbox', { name: 'Product' }));
    fireEvent.click(within(dlg).getByRole('checkbox', { name: 'Beta Agent' }));
    fireEvent.click(within(dlg).getByRole('button', { name: 'Save' }));
    const only = { everyone: false, people: [], teams: ['product'], bots: ['b2'] };
    await waitFor(() => expect(sent[0]).toMatchObject({ url: '/api/v2/bots/a1/access', method: 'PUT', body: { see: only, read: only, write: only } }));
  });

  it('mail: the switch lets it send without asking; Tico may stop it mailing on its own, but not start it @s1111', async () => {
    open();
    fireEvent.click(await screen.findByRole('switch', { name: 'Send mail without asking' }));
    await waitFor(() => expect(sent.at(-1)).toMatchObject({ url: '/api/v2/bots/a1/mail-settings', method: 'POST', body: { outbound_send: true } }));
    sent = [];
    expect(await run('settings.agentMail', { agent: 'a1', on: true }, { via: 'tico' })).toMatchObject({ ok: false, error: 'not_allowed' });
    expect(sent).toHaveLength(0);
    expect(await run('settings.agentMail', { agent: 'a1', on: false }, { via: 'tico' })).toMatchObject({ ok: true });
    expect(sent.at(-1)).toMatchObject({ url: '/api/v2/bots/a1/mail-settings', body: { outbound_send: false } });
  });

  it('mail: a non-admin manager cannot turn on sending without asking', async () => {
    queryClient.setQueryData(['me'], { id: 'human:p1', role: 'human' });
    open();
    const toggle = await screen.findByRole('switch', { name: 'Send mail without asking' });
    fireEvent.click(toggle);
    expect(sent).toEqual([]);
  });

  it('stopped runs: Review opens them, Try again reconciles with the note; Tico cannot @s1110', async () => {
    open({ stopped: [{ id: 'j1', run_id: 'r9', stopped: 'changed', reason: 'The computer restarted', task: { title: 'Send the weekly note' } }] });
    const line = (await screen.findByText('Stopped runs')).closest('.fact') as HTMLElement;
    fireEvent.click(within(line).getByRole('button', { name: 'Review' }));
    const dlg = await screen.findByRole('dialog', { name: 'Stopped runs' });
    expect(within(dlg).getByText('Send the weekly note')).toBeTruthy();
    expect(within(dlg).getByText('Trying again could repeat work that already finished.')).toBeTruthy();
    fireEvent.change(within(dlg).getByLabelText('Note for the agent'), { target: { value: 'Nothing was sent' } });
    fireEvent.click(within(dlg).getByRole('button', { name: 'Try again' }));
    await waitFor(() => expect(sent.at(-1)).toMatchObject({ url: '/api/v2/jobs/j1/reconcile', method: 'POST', body: { run_id: 'r9', decision: 'resume' } }));
    expect((sent.at(-1)?.body as { note: string }).note).toContain('Details: Nothing was sent');
    sent = [];
    expect(await run('settings.stoppedRun', { agent: 'a1', job: 'j1', run: 'r9', decision: 'dismiss' }, { via: 'tico' })).toMatchObject({ ok: false });
    expect(sent).toHaveLength(0);
  });

  it('stopped runs: a decision already saved keeps its buttons off and says Saved @s1110', async () => {
    open({ stopped: [{ id: 'j1', run_id: 'r1', stopped: 'read', task: { title: 'Sum up the week' }, pending_decision: { decision: 'resume' } }] });
    const line = (await screen.findByText('Stopped runs')).closest('.fact') as HTMLElement;
    fireEvent.click(within(line).getByRole('button', { name: 'Review' }));
    const dlg = await screen.findByRole('dialog', { name: 'Stopped runs' });
    expect(within(dlg).getByText('Sum up the week')).toBeTruthy();
    expect((within(dlg).getByRole('button', { name: 'Try again' }) as HTMLButtonElement).disabled).toBe(true);
    expect((within(dlg).getByRole('button', { name: 'Dismiss' }) as HTMLButtonElement).disabled).toBe(true);
    expect(within(dlg).getByText('Saved')).toBeTruthy();
  });
});
