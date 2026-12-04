import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { OperationAnswer, OperationInput } from '@/api/client';
import { queryClient } from '@/data';
import {
  accessQuery,
  addReading,
  addStripeHook,
  archiveKpi,
  balanceQuery,
  billsQuery,
  briefQuery,
  budgetHistoryQuery,
  budgetsQuery,
  cardsQuery,
  connectSource,
  customersQuery,
  decide,
  docChartQuery,
  docQuery,
  draftsQuery,
  hooksQuery,
  inboxQuery,
  invoicesQuery,
  journalChartQuery,
  kpiQuery,
  lineQuery,
  lineShareQuery,
  mercuryUsersQuery,
  metricQuery,
  payFromQuery,
  placedKpisQuery,
  placeKpi,
  pnlQuery,
  previewStatement,
  rulesQuery,
  serviceKeys,
  setBillsAddress,
  sourcesQuery,
  taxQuery,
  transactionsQuery,
  tryDecision,
  createKpi,
  updateKpi,
  vendorsQuery,
  type Budget,
  type LineDetail,
} from './queries';

/* What the typed Finance calls (operation, src/api/client.ts) put on the wire: the same method, URL, body and
   Idempotency-Key the hand-built `api` calls sent before them. `view_as` is a typed query parameter now, still sent
   last and only when reading as a teammate; a bill and an invoice are two operations, picked by kind. Growth, the
   books sign-in and the key writes on Tools stay outside the public contract, on `api`. Fixed dates only. */

const ok = (body: unknown) => new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });

let sent: { method: string; url: string; body: unknown; key: string | null }[];
let answer: (url: string, method: string) => unknown;

beforeEach(() => {
  sent = [];
  answer = () => ({});
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    const method = init?.method ?? 'GET';
    const body = typeof init?.body === 'string' ? JSON.parse(init.body) : (init?.body ?? null);
    sent.push({ method, url, body, key: new Headers(init?.headers).get('Idempotency-Key') });
    return ok(answer(url, method));
  });
});
afterEach(() => {
  queryClient.clear();
  vi.unstubAllGlobals();
});

const urls = () => sent.map((s) => `${s.method} ${s.url}`);
const noKeys = () => sent.map(({ key: _key, ...s }) => s);
const AS = 'human:sam';
const span = { start: '2026-03-01', end: '2026-03-31' };
const pnl = { start: '2026-01-01', end: '2026-03-31', period: 'month', basis: 'cash' } as const;

describe('Finance reads by operation', () => {
  it('reads the books in the company view', async () => {
    answer = () => ({ bills: [], invoices: [], rows: [], cards: [], groups: [], teammates: [], budgets: [], columns: [] });
    for (const q of [
      pnlQuery(pnl),
      lineQuery('acct/1', span),
      sourcesQuery(),
      accessQuery,
      metricQuery('cash'),
      billsQuery(),
      invoicesQuery(undefined, 1),
      inboxQuery(),
      briefQuery(),
      cardsQuery(),
      balanceQuery('2026-03-31'),
      balanceQuery(),
      taxQuery(),
      rulesQuery,
      budgetsQuery('2026-03-15'),
      budgetHistoryQuery('2025-04-01', '2026-03-31'),
      payFromQuery,
      mercuryUsersQuery,
      lineShareQuery('line 1'),
      vendorsQuery,
      customersQuery,
      journalChartQuery,
      docChartQuery('invoice'),
    ])
      await queryClient.fetchQuery(q as Parameters<typeof queryClient.fetchQuery>[0]);
    expect(urls()).toEqual([
      'GET /api/v2/finance/pnl?start=2026-01-01&end=2026-03-31&period=month&basis=cash',
      'GET /api/v2/finance/lines/acct%2F1?start=2026-03-01&end=2026-03-31&top_n=8&limit=12',
      'GET /api/v2/finance/sources',
      'GET /api/v2/finance/access',
      'GET /api/v2/finance/metrics/cash',
      'GET /api/v2/finance/bills?status=unpaid&limit=200',
      'GET /api/v2/finance/invoices?status=unpaid&limit=1',
      'GET /api/v2/finance/inbox?limit=20',
      'GET /api/v2/finance/brief',
      'GET /api/v2/finance/cards?limit=200',
      'GET /api/v2/finance/balance-sheet?as_of=2026-03-31',
      'GET /api/v2/finance/balance-sheet',
      'GET /api/v2/finance/tax/sales-tax',
      'GET /api/v2/finance/attribution-rules',
      'GET /api/v2/finance/budgets?at=2026-03-15&limit=500',
      'GET /api/v2/finance/reports/budget_vs_actual?period=month&start=2025-04-01&end=2026-03-31&top_n=200',
      'GET /api/v2/finance/pay-from',
      'GET /api/v2/finance/mercury-users',
      'GET /api/v2/finance/lines/line%201/attribution',
      'GET /api/v2/finance/contacts?kind=vendor&limit=200',
      'GET /api/v2/finance/contacts?kind=customer&limit=200',
      'GET /api/v2/finance/chart?for=journal',
      'GET /api/v2/finance/chart?for=invoice',
    ]);
  });

  it('sends view_as last, and only when reading as a teammate', async () => {
    answer = () => ({ bills: [], invoices: [], rows: [], groups: [], budgets: [], columns: [] });
    for (const q of [
      pnlQuery(pnl, AS),
      lineQuery('acct-1', span, AS),
      sourcesQuery(AS),
      metricQuery('cash', AS),
      billsQuery(AS),
      inboxQuery(AS),
      briefQuery(AS),
      cardsQuery(AS),
      balanceQuery(undefined, AS),
      taxQuery(AS),
      budgetsQuery('2026-03-15', AS),
      budgetHistoryQuery('2025-04-01', '2026-03-31', AS, 'quarter'),
      lineShareQuery('line-1', AS),
    ])
      await queryClient.fetchQuery(q as Parameters<typeof queryClient.fetchQuery>[0]);
    expect(urls()).toEqual([
      'GET /api/v2/finance/pnl?start=2026-01-01&end=2026-03-31&period=month&basis=cash&view_as=human%3Asam',
      'GET /api/v2/finance/lines/acct-1?start=2026-03-01&end=2026-03-31&top_n=8&limit=12&view_as=human%3Asam',
      'GET /api/v2/finance/sources?view_as=human%3Asam',
      'GET /api/v2/finance/metrics/cash?view_as=human%3Asam',
      'GET /api/v2/finance/bills?status=unpaid&limit=200&view_as=human%3Asam',
      'GET /api/v2/finance/inbox?limit=20&view_as=human%3Asam',
      'GET /api/v2/finance/brief?view_as=human%3Asam',
      'GET /api/v2/finance/cards?limit=200&view_as=human%3Asam',
      'GET /api/v2/finance/balance-sheet?view_as=human%3Asam',
      'GET /api/v2/finance/tax/sales-tax?view_as=human%3Asam',
      'GET /api/v2/finance/budgets?at=2026-03-15&limit=500&view_as=human%3Asam',
      'GET /api/v2/finance/reports/budget_vs_actual?period=quarter&start=2025-04-01&end=2026-03-31&top_n=200&view_as=human%3Asam',
      'GET /api/v2/finance/lines/line-1/attribution?view_as=human%3Asam',
    ]);
  });

  it('pages transactions with the filter and the viewer through each cursor', async () => {
    answer = (url) => ({ rows: [], next: url.includes('cursor') ? null : 'c 2' });
    const q = transactionsQuery(AS, { src: 'feed', status: 'new', line: 'acct-9' });
    await queryClient.fetchInfiniteQuery({ ...q, pages: 2 });
    expect(urls()).toEqual([
      'GET /api/v2/finance/transactions?limit=200&source=feed&status=new&account_id=acct-9&view_as=human%3Asam',
      'GET /api/v2/finance/transactions?limit=200&cursor=c+2&source=feed&status=new&account_id=acct-9&view_as=human%3Asam',
    ]);
  });

  it('reads a bill or an invoice, and their drafts, by kind', async () => {
    answer = (url) => (url.includes('status=draft') ? { bills: [{ id: 'b1' }], invoices: [{ id: 'i1' }] } : { id: 'x' });
    await expect(queryClient.fetchQuery(draftsQuery('bill'))).resolves.toEqual([{ id: 'b1' }]);
    await expect(queryClient.fetchQuery(draftsQuery('invoice', AS))).resolves.toEqual([{ id: 'i1' }]);
    await queryClient.fetchQuery(docQuery('bill', 'b/1'));
    await queryClient.fetchQuery(docQuery('invoice', 'i 1', AS));
    expect(urls()).toEqual([
      'GET /api/v2/finance/bills?status=draft&limit=200',
      'GET /api/v2/finance/invoices?status=draft&limit=200&view_as=human%3Asam',
      'GET /api/v2/finance/bills/b%2F1',
      'GET /api/v2/finance/invoices/i%201?view_as=human%3Asam',
    ]);
  });

  it('gives budget vs actual as its columns and rows, empty when the report has none', async () => {
    answer = () => ({ kind: 'budget_vs_actual', columns: [{ start: '2026-01-01', end: '2026-01-31', label: 'Jan' }], budgets: [{ id: 'b1', budget: [500], actual: null }] });
    await expect(queryClient.fetchQuery(budgetHistoryQuery('2026-01-01', '2026-01-31'))).resolves.toEqual({
      columns: [{ start: '2026-01-01', end: '2026-01-31', label: 'Jan' }],
      budgets: [{ id: 'b1', budget: [500], actual: null }],
    });
    queryClient.clear();
    answer = () => ({ kind: 'budget_vs_actual' });
    await expect(queryClient.fetchQuery(budgetHistoryQuery('2026-01-01', '2026-01-31'))).resolves.toEqual({ columns: [], budgets: [] });
  });
});

describe('Finance writes by operation', () => {
  it('tries a decision, then sends it under one key; a resend after a lost answer reuses it', async () => {
    let lost = true;
    vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
      const body = JSON.parse(String(init?.body));
      sent.push({ method: init?.method ?? 'GET', url, body, key: new Headers(init?.headers).get('Idempotency-Key') });
      // A gateway's 502 on the first real send: the server may have acted, so its key is kept for the next press.
      if (!body.dry_run && lost) {
        lost = false;
        return new Response('Bad gateway', { status: 502 });
      }
      return ok({ status: body.dry_run ? 'needs_approval' : 'committed', kind: body.kind, approver: 'human:ana' });
    });
    const payload = { method: 'internal', from_account: 'm1', to_account: 'm2', amount: 500 };
    await expect(tryDecision('transfer', payload)).resolves.toMatchObject({ status: 'needs_approval', approver: 'human:ana' });
    await expect(decide('transfer', payload)).rejects.toMatchObject({ status: 502 });
    await expect(decide('transfer', payload)).resolves.toMatchObject({ status: 'committed' });
    expect(noKeys()).toEqual([
      { method: 'POST', url: '/api/v2/finance/actions', body: { kind: 'transfer', payload, dry_run: true } },
      { method: 'POST', url: '/api/v2/finance/actions', body: { kind: 'transfer', payload } },
      { method: 'POST', url: '/api/v2/finance/actions', body: { kind: 'transfer', payload } },
    ]);
    expect(sent.every((s) => !!s.key)).toBe(true);
    expect(sent[1]?.key).toBe(sent[2]?.key);
    expect(sent[0]?.key).not.toBe(sent[1]?.key);
  });

  it('connects a source with a key already on Tools, sets the bills address and previews a statement', async () => {
    answer = (url) => (url.endsWith('/connections') ? { status: 'committed', kind: 'connection_create' } : { address: null, token: 't' });
    await connectSource('mercury', 'Mercury', { id: 'key-1' }, { history_from: '2026-01-01' });
    await setBillsAddress('bills@acme.example');
    await setBillsAddress(null);
    await previewStatement('m1', 'QUJD', 'march.csv', 'auto');
    expect(noKeys()).toEqual([
      { method: 'POST', url: '/api/v2/finance/connections', body: { provider: 'mercury', credential_id: 'key-1', name: 'Mercury', history_from: '2026-01-01' } },
      { method: 'PUT', url: '/api/v2/finance/bills-address', body: { address: 'bills@acme.example' } },
      { method: 'PUT', url: '/api/v2/finance/bills-address', body: { address: null } },
      { method: 'POST', url: '/api/v2/finance/statements/preview', body: { money_account_id: 'm1', file: 'QUJD', file_name: 'march.csv', signs: 'auto' } },
    ]);
    expect(sent.every((s) => !!s.key)).toBe(true);
  });

  it('adds the Stripe webhook and signs it; reads the hooks', async () => {
    answer = (url, method) =>
      method === 'GET' ? { triggers: [] } : url.endsWith('/signing') ? { trigger: { id: 't/1', replayed: false, signing_secret: 'whsec' } } : { trigger: { id: 't/1', url: 'https://hooks.example/t1', replayed: false } };
    await expect(addStripeHook(undefined)).resolves.toEqual([
      ['Address', 'https://hooks.example/t1'],
      ['Signing secret', 'whsec'],
    ]);
    await addStripeHook('given');
    await queryClient.fetchQuery(hooksQuery);
    expect(noKeys()).toEqual([
      { method: 'POST', url: '/api/v2/triggers', body: { name: 'Stripe (Finance)' } },
      { method: 'POST', url: '/api/v2/triggers/t%2F1/signing', body: { preset: 'stripe_finance' } },
      { method: 'POST', url: '/api/v2/triggers', body: { name: 'Stripe (Finance)' } },
      { method: 'POST', url: '/api/v2/triggers/t%2F1/signing', body: { preset: 'stripe_finance', secret: 'given' } },
      { method: 'GET', url: '/api/v2/triggers', body: null },
    ]);
  });

  it('finds a service’s keys on Tools: the index, then each API tool it can open', async () => {
    answer = (url) =>
      url.startsWith('/api/v2/tool-index')
        ? {
            rows: [
              { id: 'api:t 1', kind: 'api', name: 'Mercury', service: 'Mercury' },
              { id: 'api:t2', kind: 'api', name: 'Mercury (asked)', service: 'mercury', requestable: true },
              { id: 'api:t3', kind: 'api', name: 'Brex', service: 'brex' },
            ],
          }
        : { keys: [{ id: 'k1', name: 'Read', access_level: 'read', preview: '…a1', stored: true }] };
    await expect(serviceKeys('mercury')).resolves.toEqual({
      tools: [{ id: 't 1', name: 'Mercury', keys: [{ id: 'k1', name: 'Read', access_level: 'read', preview: '…a1', stored: true }] }],
    });
    expect(urls()).toEqual(['GET /api/v2/tool-index', 'GET /api/v2/api-tools/t%201']);
  });
});

describe('KPIs on Growth', () => {
  it('reads a KPI and the placed KPIs; logs a reading, edits, places and archives one', async () => {
    answer = (url) => (url.includes('/growth/') ? { kpis: [] } : { kpi: { id: 'k 1', name: 'MRR', link: null }, links: [{ goal_id: 'g 1' }], readings: [] });
    await queryClient.fetchQuery(kpiQuery('k 1'));
    await queryClient.fetchQuery(placedKpisQuery);
    await addReading('k/1', 4.5, 'human:ana');
    const kpi = { name: 'MRR', unit: 'USD', direction: 'up', owner: 'human:ana', target: 100, deadline: '2026-12-31' } as never;
    await updateKpi('k 1', 'g 1', kpi);
    // a goal it is not linked to yet: linked with the target, never a target for a link that is not there (a 404)
    await updateKpi('k 1', 'g 2', kpi);
    await updateKpi('k 2', null, kpi);
    await archiveKpi('k/1');
    await placeKpi('k1', 'k0', null);
    answer = () => ({ kpi: { id: 'k9', name: 'Repeat buyers' }, links: [], readings: [] });
    await createKpi('g 1', kpi);
    await createKpi(null, kpi);
    expect(sent.map((x) => `${x.method} ${x.url} ${x.body === null ? '' : JSON.stringify(x.body)}`.trim())).toEqual([
      'GET /api/v2/kpis/k%201',
      'GET /api/v2/growth/kpis',
      'POST /api/v2/kpis/k%2F1/readings {"value":4.5}',
      'POST /api/v2/kpis/k%201 {"name":"MRR","unit":"USD","direction":"up","owner":"human:ana"}',
      'POST /api/v2/goals/g%201/kpis/k%201 {"kind":"improve","target":100,"deadline":"2026-12-31"}',
      'POST /api/v2/kpis/k%201 {"name":"MRR","unit":"USD","direction":"up","owner":"human:ana"}',
      'POST /api/v2/goals/g%202/kpis {"kpi_id":"k 1","kind":"improve","target":100,"deadline":"2026-12-31"}',
      'POST /api/v2/kpis/k%202 {"name":"MRR","unit":"USD","direction":"up","owner":"human:ana"}',
      'POST /api/v2/kpis/k%2F1/archive {}',
      'POST /api/v2/kpis/k1 {"parent_kpi_id":"k0","growth_role":null}',
      'POST /api/v2/kpis {"name":"MRR","unit":"USD","direction":"up","owner":"human:ana","goal_id":"g 1","kind":"improve","target":100,"deadline":"2026-12-31"}',
      'POST /api/v2/kpis {"name":"MRR","unit":"USD","direction":"up","owner":"human:ana","kind":"none"}',
    ]);
  });
});

describe('the contract the Finance calls are typed by', () => {
  it('declares what a line, the budgets, budget vs actual and the access list carry', () => {
    // Typed only, never called: each reads a field the declared answer types, and a cast `{}` would throw at run time.
    // @ts-expect-error: a line hidden from the reader has a null total
    const total = (line: LineDetail): number => line.total;
    // @ts-expect-error: an entry's source is one of the ledger's sources
    const source: LineDetail['entries'][number]['source'] = 'paypal';
    // @ts-expect-error: a budget's actual is null over private lines the reader cannot see
    const actual = (b: OperationAnswer<'GET /api/v2/finance/budgets'>): number => b.budgets[0]!.state.actual;
    // Each listed row is what the budget pages read.
    const listed = (b: OperationAnswer<'GET /api/v2/finance/budgets'>): Budget[] => b.budgets;
    // @ts-expect-error: budget vs actual's spend is null for a budget over private lines
    const spent = (r: OperationAnswer<'GET /api/v2/finance/reports/{kind}'>): number[] => r.budgets![0]!.actual;
    // @ts-expect-error: the transactions route filters by its own statuses
    const status: NonNullable<OperationInput<'GET /api/v2/finance/transactions'>['query']>['status'] = 'cleared';
    // @ts-expect-error: a grant is the teammate's own, their team's or the company's
    const whose: OperationAnswer<'GET /api/v2/finance/access'>['teammates'][number]['grants'][number]['whose'] = 'everyone';
    expect([total, source, actual, listed, spent, status, whose]).toHaveLength(7);
  });
});
