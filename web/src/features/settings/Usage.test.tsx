import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRouter, RouterProvider } from '@tanstack/react-router';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { useState, type ReactNode } from 'react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { ActionsRoot } from '@/actions';
import { run } from '@/actions/run';
import { queryClient } from '@/data';
import { agentsQuery } from '@/features/team/exports';
import { Toasts } from '@/kit/Toast';
import type { UsageLimitView } from '@/api/schema';
import { halfHour } from './actions';
import { agentUsageQuery, limitsQuery, taskCapsQuery, usageQuery, type UsagePool } from './queries';
import { loadUsage } from './routing';
import { UsagePage } from './Usage';

vi.mock('@/search', () => ({ SearchDialog: () => null }));
vi.mock('@/tico/dot', () => ({ Dot: () => null, dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null } }));

type Reply = { status: number; body: unknown };
let sent: { url: string; method: string; body: unknown }[] = [];
let read: string[] = [];
/** Anything `reply` leaves (undefined) answers 200 with {}. */
function serve(reply: (url: string, method: string) => Reply | Promise<Reply> | undefined = () => undefined) {
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    const method = init?.method ?? 'GET';
    if (method === 'GET') read.push(String(url));
    else sent.push({ url: String(url), method, body: typeof init?.body === 'string' ? JSON.parse(init.body) : init?.body });
    const r = (await reply(String(url), method)) ?? ok({});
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

async function pick(box: HTMLElement, name: RegExp) {
  fireEvent.click(box);
  const option = await screen.findByRole('option', { name });
  fireEvent.pointerDown(option, { pointerType: 'mouse' });
  fireEvent.click(option);
}

const NO_USAGE_CHOICES = { departments: [], dimensions: {}, labels: {} };
const FIG = { share: 0, runs: 0, input_tokens: 0, cached_tokens: 0, cache_write_tokens: 0, output_tokens: 0, est_cost_usd: 0, subscription_equiv_usd: 0, low_estimate_runs: 0, unpriced_runs: 0, empty_runs: 0, empty_usd: 0, cold_runs: 0, cold_usd: 0, cold_cache_write_tokens: 0 };
const NONE = { daily_usd: null, hourly_usd: null, per_30m_usd: null, weekly_usd: null };
const SPENT = { '30m': 0, hour: 0, day: 0, week: 0, month: 0 };
const LIM = {
  ...NONE,
  blocked: null,
  blocked_by: null,
  monthly_usd: 10,
  month_spent: 2,
  spent: { ...SPENT, month: 2 },
  '30m_spent': null,
  day_spent: null,
  hour_spent: null,
  week_spent: null,
  percent: 20,
  may_edit: true,
  own_monthly_usd: 10,
  own_daily_usd: null,
  own_hourly_usd: null,
  own_per_30m_usd: null,
  own_weekly_usd: null,
  source: { daily: null, hourly: null, monthly: 'bot', per_30m: null, weekly: null },
  pools: [],
} satisfies UsageLimitView;
const pool = (o: Partial<UsagePool>): UsagePool => ({
  ...NONE,
  ...{ monthly_usd: null, month_spent: 0, '30m_spent': null, hour_spent: null, day_spent: null, week_spent: null, percent: 0, blocked: null },
  ...o,
  spent: { ...SPENT, ...o.spent },
});
const POOLS = {
  company: pool({ monthly_usd: 500, month_spent: 100, percent: 20 }),
  groups: {
    g1: pool({ name: 'Product', parent: null, monthly_usd: 200, month_spent: 50, percent: 25 }),
    g2: pool({ name: 'Design', parent: 'g1', month_spent: 20 }),
  },
};
const CAPS = { caps: [{ sender: 'bot:builder', receiver: 'person:p1', per_day: 5, count: 2, closed: 0, updated_at: '', updated_by: '' }], proposals: [] };
const AGENT = { id: 'builder', slug: 'builder', display_name: 'Builder', team: 'g2', revision: 7 };

function seedLimits() {
  queryClient.setQueryData(limitsQuery.queryKey, { bots: { builder: LIM }, default: { ...NONE, monthly_usd: 50, count_subscription: false }, leads: [], may_edit_default: true, pools: POOLS });
}

beforeAll(() => {
  queryClient.setDefaultOptions({ queries: { ...queryClient.getDefaultOptions().queries, retry: false } });
});
beforeEach(() => {
  sent = [];
  read = [];
  queryClient.clear();
  queryClient.setQueryData(['me'], { id: 'human:p1', email: 'ana@example.test', role: 'owner', slug: null });
  queryClient.setQueryData(['directory'], { actors: [], byId: {} });
  queryClient.setQueryData(['config'], { company_name: 'Sample Co', owner_email: 'owner@example.test', version: '0.0.1', app_name: 'Tico', public_url: '' });
});
afterEach(() => vi.unstubAllGlobals());

describe('Usage', () => {
  it('an agent row opens that agent in the address @s1066 @s1086', async () => {
    serve(() => ({ status: 200, body: { from: '', to: '', totals: FIG, rows: [] } }));
    const one = { ...FIG, bot: '0190-builder', name: 'Builder', model: 'Example model', runs: 4, est_cost_usd: 2.5 };
    queryClient.setQueryData(usageQuery('7d', 'bot').queryKey, { from: '2026-11-13', to: '2026-11-19', choices: NO_USAGE_CHOICES, totals: one, rows: [one] });
    queryClient.setQueryData(usageQuery('7d', 'day').queryKey, { from: '2026-11-13', to: '2026-11-19', choices: NO_USAGE_CHOICES, totals: one, rows: [] });
    show(<UsagePage search={{}} />, '/company/usage');
    const row = await screen.findByTitle('Builder');
    expect(row.getAttribute('href')).toBe('/company/usage?open=0190-builder');
    // The model comes on the row: the whole roster is not read for it.
    expect(within(row).getByText('Example model')).toBeTruthy();
    expect(read).not.toContain('/api/employees');
    expect(screen.getByRole('heading', { level: 1, name: 'Usage' })).toBeTruthy();
  });
});

describe('Usage › an agent, opened', () => {
  it('shows its spend, the share from cache, its tokens by kind and its tasks @s1093', async () => {
    serve(() => ({ status: 200, body: { from: '', to: '', totals: FIG, rows: [] } }));
    const one = { ...FIG, bot: 'builder', name: 'Builder', runs: 4, est_cost_usd: 2.5, input_tokens: 10, cached_tokens: 90 };
    queryClient.setQueryData(usageQuery('7d', 'bot').queryKey, { from: '2026-11-13', to: '2026-11-19', choices: NO_USAGE_CHOICES, totals: one, rows: [one] });
    queryClient.setQueryData(usageQuery('7d', 'day').queryKey, { from: '2026-11-13', to: '2026-11-19', choices: NO_USAGE_CHOICES, totals: one, rows: [] });
    queryClient.setQueryData(agentUsageQuery('7d', 'builder').queryKey, {
      totals: one,
      tasks: [{ ...FIG, value: '12', name: 'Plan the launch', runs: 3, est_cost_usd: 2, share: 0.8 }],
      models: [],
    });
    show(<UsagePage search={{ open: 'builder' }} />, '/company/usage?open=builder');
    expect(await screen.findByRole('img', { name: 'Tokens by kind' })).toBeTruthy();
    expect(screen.getByText('90%').parentElement?.textContent).toBe('90% from cache');
    expect(screen.getByTitle('Plan the launch')).toBeTruthy();
    // No empty and no cold runs: both counts still read, as zeros.
    expect(screen.getByText('changed nothing', { exact: false }).textContent).toBe('0 changed nothing');
    expect(screen.getByText('cold starts', { exact: false }).textContent).toBe('0 cold starts');
  });

  it('says how many runs changed nothing and how many were cold starts, and what each cost', async () => {
    serve(() => ok({ from: '', to: '', totals: FIG, rows: [] }));
    const one = {
      ...FIG,
      bot: 'builder',
      name: 'Builder',
      runs: 3,
      est_cost_usd: 5,
      empty_runs: 1,
      empty_usd: 2,
      cold_runs: 1,
      cold_usd: 1.5,
      cold_cache_write_tokens: 6_300_000,
    };
    queryClient.setQueryData(usageQuery('7d', 'bot').queryKey, { from: '2026-11-13', to: '2026-11-19', choices: NO_USAGE_CHOICES, totals: one, rows: [one] });
    queryClient.setQueryData(usageQuery('7d', 'day').queryKey, { from: '2026-11-13', to: '2026-11-19', choices: NO_USAGE_CHOICES, totals: one, rows: [] });
    queryClient.setQueryData(agentUsageQuery('7d', 'builder').queryKey, { totals: one, tasks: [], models: [] });
    show(<UsagePage search={{ open: 'builder' }} />, '/company/usage?open=builder');
    expect(await screen.findByRole('img', { name: 'Tokens by kind' })).toBeTruthy();
    expect(screen.getByText('changed nothing', { exact: false }).textContent).toBe('1 changed nothing · $2.00');
    expect(screen.getByText('cold start', { exact: false }).textContent).toBe('1 cold start · $1.50 (6.3M tokens re-written)');
  });
});

describe('Usage › Spend: a filter', () => {
  it('the filter narrows the read by a team or a model, nothing else @s1086', async () => {
    serve(() => ok({ from: '', to: '', totals: FIG, rows: [], departments: ['Eng', 'Ops'], dimensions: { model: ['haiku', 'opus'], harness: ['claude', 'codex'] }, dimension_labels: {} }));
    show(<UsagePage search={{}} />, '/company/usage');
    fireEvent.click(await screen.findByRole('button', { name: 'Filter' }));
    expect(screen.queryByRole('combobox', { name: 'Harness' })).toBeNull();
    await pick(await screen.findByRole('combobox', { name: 'Model' }), /^Claude Haiku$/);
    await waitFor(() => expect(read.some((u) => u.includes('model=haiku') && u.includes('group=bot'))).toBe(true));
    expect(read.filter((u) => u.includes('group=bot') && !u.includes('model=')).length).toBe(1);
    expect(await screen.findByRole('button', { name: 'Filter, 1 on', hidden: true })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Custom' })).toBeNull();
  });
});

describe('Loading Usage', () => {
  it('another grouping keeps the page and its controls up while it is read', async () => {
    let release!: () => void;
    const model = new Promise<void>((resolve) => { release = resolve; });
    serve(async (url) => {
      if (url.includes('group=model')) await model;
      return ok({ from: '', to: '', totals: { ...FIG, runs: 7 }, rows: [] });
    });
    function Page() {
      const [by, setBy] = useState<'model' | undefined>();
      return (
        <>
          <button onClick={() => setBy('model')}>Regroup</button>
          <UsagePage search={{ by }} />
        </>
      );
    }
    show(<Page />, '/company/usage');
    const range = await screen.findByText('30 days');
    fireEvent.click(screen.getByRole('button', { name: 'Regroup' }));
    await waitFor(() => expect(read.some((u) => u.includes('group=model'))).toBe(true));
    expect(range.isConnected).toBe(true);
    expect(screen.queryByText('No runs in this range')).toBeNull();
    release();
    expect(await screen.findByText('No runs in this range')).toBeTruthy();
    expect(range.isConnected).toBe(true);
  });

  it('a range with no runs says so once, with no empty chart over it', async () => {
    let runs = 0;
    serve(async () => ok({ from: '', to: '', totals: { ...FIG, runs }, rows: [] }));
    const chart = () => screen.queryByRole('heading', { name: 'By day' });
    show(<UsagePage search={{}} />, '/company/usage');
    expect(await screen.findByText('No runs in this range')).toBeTruthy();
    expect(chart()).toBeNull();
    cleanup();
    runs = 3;
    show(<UsagePage search={{ range: '30d' }} />, '/company/usage');
    await waitFor(() => expect(chart()).toBeTruthy());
  });

  it('another range never says it had no runs before its answer is in, and marks the last one', async () => {
    let release!: () => void;
    const month = new Promise<void>((resolve) => { release = resolve; });
    let held = false;
    serve(async () => {
      if (held) await month;
      return ok({ from: '', to: '', totals: FIG, rows: [] });
    });
    function Page() {
      const [range, setRange] = useState<'today' | '30d'>('today');
      return (
        <>
          <button onClick={() => setRange('30d')}>Longer</button>
          <UsagePage search={{ range }} />
        </>
      );
    }
    show(<Page />, '/company/usage');
    expect(await screen.findByText('No runs in this range')).toBeTruthy();
    held = true;
    fireEvent.click(screen.getByRole('button', { name: 'Longer' }));
    await waitFor(() => expect(document.querySelector('.usage-page.is-reading')).toBeTruthy());
    expect(screen.queryByText('No runs in this range')).toBeNull();
    release();
    expect(await screen.findByText('No runs in this range')).toBeTruthy();
    expect(document.querySelector('.usage-page.is-reading')).toBeNull();
  });

  it('starts the chart and the selected model grouping together', async () => {
    let releaseDay!: () => void;
    const day = new Promise<void>((resolve) => { releaseDay = resolve; });
    serve(async (url) => {
      if (url.includes('group=day')) await day;
      return ok({ from: '', to: '', totals: FIG, rows: [] });
    });
    await loadUsage(queryClient, { by: 'model' });
    expect(read.map((url) => new URLSearchParams(url.split('?')[1]).get('group'))).toEqual(['day', 'model']);
    expect(queryClient.getQueryData(usageQuery('7d', 'model').queryKey)?.totals).toEqual(FIG);
    const chart = queryClient.ensureQueryData(usageQuery('7d', 'day'));
    releaseDay();
    await chart;
  });
});

describe('Usage › Tico lowers-only guards', () => {
  beforeEach(async () => {
    const router = show(null, '/company/usage');
    await router.load();
  });

  it('Tico may lower a limit but never raise or remove one @s313 @s1114', async () => {
    serve();
    seedLimits();
    expect(await run('usage.setPoolLimit', { scope: 'company', monthly: 900 }, { via: 'tico' })).toMatchObject({ ok: false, error: 'not_allowed' });
    expect(await run('usage.setPoolLimit', { scope: 'company' }, { via: 'tico' })).toMatchObject({ ok: false, error: 'not_allowed' });
    expect(await run('usage.setDefaultLimit', { monthly: 100 }, { via: 'tico' })).toMatchObject({ ok: false, error: 'not_allowed' });
    expect(await run('usage.setLimit', { agent: 'builder', monthly: 20 }, { via: 'tico' })).toMatchObject({ ok: false, error: 'not_allowed' });
    expect(await run('usage.setLimit', { agent: 'builder', monthly: 500 }, { via: 'tico' })).toMatchObject({ ok: false, error: 'not_allowed' });
    expect(await run('usage.setPoolLimit', { scope: 'company', monthly: 300 }, { via: 'tico' })).toMatchObject({ ok: true });
    expect(await run('usage.setLimit', { agent: 'builder', monthly: 5 }, { via: 'tico' })).toMatchObject({ ok: true });
    expect(await run('usage.setDefaultLimit', { monthly: 25 }, { via: 'tico' })).toMatchObject({ ok: true });
    expect(sent.map((s) => [s.url, s.body])).toEqual([
      ['/api/v2/usage/pools/company', { monthly_usd: 300 }],
      ['/api/v2/usage/limits/builder', { monthly_usd: 5 }],
      [expect.stringContaining('/api/v2/usage/limits'), expect.objectContaining({ monthly_usd: 25 })],
    ]);
  });

  it('Tico may lower a daily limit, never raise it', async () => {
    serve();
    queryClient.setQueryData(limitsQuery.queryKey, {
      bots: { builder: { ...LIM, daily_usd: 1, own_daily_usd: 1 } },
      default: { ...NONE, monthly_usd: 50, count_subscription: false },
      leads: [],
      may_edit_default: true,
      pools: null,
    });
    expect(await run('usage.setLimit', { agent: 'builder', monthly: 500, period: 'daily' }, { via: 'tico' })).toMatchObject({ ok: false, error: 'not_allowed' });
    expect(sent).toEqual([]);
    expect(await run('usage.setLimit', { agent: 'builder', monthly: 0.5, period: 'daily' }, { via: 'tico' })).toMatchObject({ ok: true });
    expect(sent[0]).toMatchObject({ url: '/api/v2/usage/limits/builder', method: 'PUT', body: { daily_usd: 0.5 } });
    expect(Object.keys(sent[0]!.body as object)).toEqual(['daily_usd']);
  });

  it('Tico may set an hour’s limit only when the half hour stored in its place lowers the 30-minute cap and the hour', async () => {
    serve();
    // a 30-minute cap of $1 in force, no hour of its own
    queryClient.setQueryData(limitsQuery.queryKey, {
      bots: { builder: { ...LIM, per_30m_usd: 1, own_per_30m_usd: 1, hourly_usd: null, own_hourly_usd: null } },
      default: { ...NONE, monthly_usd: 50, count_subscription: false },
      leads: [],
      may_edit_default: true,
      pools: null,
    });
    // $10 an hour is stored as $5 a half hour: a raise of the $1 cap, however the hour reads
    expect(await run('usage.setLimit', { agent: 'builder', monthly: 10, period: 'hourly' }, { via: 'tico' })).toMatchObject({ ok: false, error: 'not_allowed' });
    expect(sent).toEqual([]);
    // $1.50 an hour is $0.80 a half hour: it lowers, and goes as the hour (the server halves it)
    expect(await run('usage.setLimit', { agent: 'builder', monthly: 1.5, period: 'hourly' }, { via: 'tico' })).toMatchObject({ ok: true });
    expect(sent[0]).toMatchObject({ url: '/api/v2/usage/limits/builder', method: 'PUT', body: { hourly_usd: 1.5 } });
  });

  it('Tico may not trade a stricter hour for a looser half hour', async () => {
    serve();
    // an hour of $2 and no 30-minute cap: $6 an hour would clear the hour for $3 a half hour
    queryClient.setQueryData(limitsQuery.queryKey, {
      bots: { builder: { ...LIM, per_30m_usd: null, own_per_30m_usd: null, hourly_usd: 2, own_hourly_usd: 2 } },
      default: { ...NONE, monthly_usd: 50, count_subscription: false },
      leads: [],
      may_edit_default: true,
      pools: null,
    });
    expect(await run('usage.setLimit', { agent: 'builder', monthly: 6, period: 'hourly' }, { via: 'tico' })).toMatchObject({ ok: false, error: 'not_allowed' });
    expect(sent).toEqual([]);
  });

  it('halves an hour as the server does, up to the next ten cents', () => {
    expect([halfHour(1.5), halfHour(3), halfHour(0.3), halfHour(10)]).toEqual([0.8, 1.5, 0.2, 5]);
  });

  it('Count plan runs is a switch; Tico may turn it on, never off @s1087', async () => {
    serve();
    seedLimits();
    expect(await run('usage.countPlanRuns', { on: false }, { via: 'tico' })).toMatchObject({ ok: false, error: 'not_allowed' });
    expect(await run('usage.countPlanRuns', { on: true }, { via: 'tico' })).toMatchObject({ ok: true });
    expect(sent.map((x) => [x.url, x.body])).toEqual([['/api/v2/usage/limits', { count_subscription: true }]]);
  });

  it('Tico may add or lower a task cap, never raise one @s368', async () => {
    serve();
    queryClient.setQueryData(agentsQuery.queryKey, [AGENT] as never);
    queryClient.setQueryData(taskCapsQuery.queryKey, CAPS as never);
    expect(await run('usage.setTaskCap', { sender: 'bot:builder', receiver: 'person:p1', perDay: 10 }, { via: 'tico' })).toMatchObject({ ok: false, error: 'not_allowed' });
    expect(await run('usage.setTaskCap', { sender: 'bot:builder', receiver: 'person:p1' }, { via: 'tico' })).toMatchObject({ ok: false, error: 'not_allowed' });
    expect(await run('usage.setTaskCap', { sender: 'bot:builder', receiver: 'person:p1', perDay: 1 }, { via: 'tico' })).toMatchObject({ ok: true });
    expect(sent).toHaveLength(1);
  });

  it('clearQueue purges company or team scope for a person; Tico cannot @s1115', async () => {
    serve((url) => (url === '/api/v2/usage/queues/purge' ? ok({ cancelled: 3, kept_people: 1, still_running: 0 }) : undefined));
    expect(await run('usage.clearQueue', { scope: 'company' }, { via: 'tico' })).toMatchObject({ ok: false, error: 'not_allowed' });
    expect(sent).toHaveLength(0);
    expect(await run('usage.clearQueue', { scope: 'company' }, { via: 'click' })).toMatchObject({ ok: true });
    expect(sent.at(-1)).toMatchObject({ url: '/api/v2/usage/queues/purge', method: 'POST', body: { scope: 'company' } });
    expect(await run('usage.clearQueue', { scope: 'group:g1' }, { via: 'click' })).toMatchObject({ ok: true });
    expect(sent.at(-1)).toMatchObject({ url: '/api/v2/usage/queues/purge', method: 'POST', body: { scope: 'group:g1' } });
  });
});
