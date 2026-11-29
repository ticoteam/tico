import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { queryClient } from '@/data';
import {
  accessQuery,
  acceptSize,
  addMatter,
  addMatterDate,
  addMatterFile,
  addReading,
  archiveKpi,
  brandProposalsQuery,
  brandQuery,
  brandVersionQuery,
  changeMatterDate,
  closeGoal,
  createFactory,
  createGoal,
  createKpi,
  createProduct,
  createRisk,
  decideBrandProposal,
  decideNeed,
  decideProposal,
  factoriesQuery,
  fileSearchQuery,
  floorQuery,
  goalNeedsQuery,
  goalQuery,
  goalsTreeQuery,
  kpiQuery,
  listeningStatsQuery,
  loadMoreStageTasks,
  markDate,
  marketBriefingQuery,
  marketCountQuery,
  marketNoteQuery,
  marketSetupQuery,
  marketSpendQuery,
  matterDatesQuery,
  matterFilesQuery,
  mattersQuery,
  partySearchQuery,
  placedKpisQuery,
  placeKpi,
  productsQuery,
  publishBrand,
  removeMatterDate,
  repositoriesQuery,
  revenueQuery,
  riskQuery,
  risksQuery,
  ruleLinksQuery,
  saveBrandDraft,
  setMatter,
  setProductList,
  setSizeParam,
  setUpMarket,
  sizeMarket,
  spendQuery,
  stageTasksQuery,
  strategyQuery,
  strategyVersionQuery,
  strategyVersionsQuery,
  updateGoal,
  updateKpi,
  updateProduct,
  updateRisk,
} from './queries';

/* What the company, strategy, market, goals, products and risk calls put on the wire: method, URL, body and
   Idempotency-Key (a fresh key reads `key`; a key the call derives from its write's key keeps its suffix). The typed
   calls (operation, src/api/client.ts) must send what the hand-built `api` calls sent before them, but for one: the file search writes its space as `+`
   (URLSearchParams), which the server reads the same as `%20`. The clock is fixed
   (a Sunday, which no call reads) so the dated reads have one URL. */

const ok = (body: unknown) => new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });

/** One answer every call here can read without crashing: each list empty, one page, one made task. */
const anything = {
  tasks: [],
  matters: [],
  next_offset: null,
  risk: { id: 'r1' },
  task: { id: 't 9' },
  results: [{ id: 'f1', title: 'Deed' }],
  obligations: [],
  files: [{ id: 'f2', archived: false }],
  repositories: [{ full_name: 'acme/app' }],
  proposals: [{ id: 'p1', kind: 'brand_draft' }],
  links: [],
  market: { step: 1 },
  items: [],
  factory: { id: 'fac1' },
  total: 3,
  kpis: [],
  rows: [{ id: 'e1', name: 'Ana' }],
  you: 'owner',
  owner: { person: 'human:ana' },
};

let sent: { method: string; url: string; body: unknown; key: string | null }[];

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['Date'] });
  vi.setSystemTime(new Date('2026-11-29T12:00:00Z'));
  sent = [];
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    const method = init?.method ?? 'GET';
    const raw = init?.body;
    const body = typeof raw === 'string' ? JSON.parse(raw) : raw instanceof FormData ? `form:${[...raw.keys()].join(',')}` : (raw ?? null);
    const key = new Headers(init?.headers).get('Idempotency-Key');
    sent.push({ method, url, body, key: key && key.replace(/^[^:]+/, 'key') });
    return ok(anything);
  });
});
afterEach(() => {
  queryClient.clear();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

const urls = () => sent.map((s) => `${s.method} ${s.url}`);
const writes = () => sent.filter((s) => s.method !== 'GET').map((s) => `${s.method} ${s.url} ${JSON.stringify(s.body)} ${s.key}`);

describe('company reads', () => {
  it('reads the floor, a stage page and the figures', async () => {
    await queryClient.fetchQuery(floorQuery);
    await queryClient.fetchQuery(stageTasksQuery('eng ops', 'build'));
    await loadMoreStageTasks('eng ops', 'build', 'c/2');
    await queryClient.fetchQuery(revenueQuery);
    await queryClient.fetchQuery(spendQuery);
    expect(urls()).toMatchInlineSnapshot(`
      [
        "GET /api/v2/company/floor",
        "GET /api/v2/tasks?brief=true&pipeline=eng+ops&stage=build&status=open&snoozed=all&limit=20",
        "GET /api/v2/tasks?brief=true&pipeline=eng+ops&stage=build&status=open&snoozed=all&limit=20&after=c%2F2",
        "GET /api/v2/finance/metrics/revenue?days=7",
        "GET /api/v2/usage?group=day&from=2026-10-31&to=2026-11-29",
      ]
    `);
  });

  it('reads strategy, market, factories, access and the brand', async () => {
    await queryClient.fetchQuery(strategyQuery);
    await queryClient.fetchQuery(strategyVersionsQuery);
    await queryClient.fetchQuery(strategyVersionQuery(3));
    await queryClient.fetchQuery(marketSpendQuery);
    await queryClient.fetchQuery(marketBriefingQuery);
    await expect(queryClient.fetchQuery(marketCountQuery)).resolves.toBe(3);
    await queryClient.fetchQuery(marketNoteQuery('org/1'));
    await expect(queryClient.fetchQuery(marketSetupQuery)).resolves.toEqual({ step: 1 });
    await queryClient.fetchQuery(listeningStatsQuery);
    await queryClient.fetchQuery(factoriesQuery);
    await expect(queryClient.fetchQuery(accessQuery)).resolves.toEqual({ you: 'owner', owner: 'human:ana' });
    await queryClient.fetchQuery(brandQuery);
    await queryClient.fetchQuery(brandVersionQuery(2));
    await queryClient.fetchQuery(brandProposalsQuery);
    expect(urls()).toMatchInlineSnapshot(`
      [
        "GET /api/v2/strategy",
        "GET /api/v2/strategy/versions?limit=50",
        "GET /api/v2/strategy/versions/3",
        "GET /api/v2/market/spend?dimension=offering",
        "GET /api/v2/market/briefings/latest",
        "GET /api/v2/market/entities?status=active&limit=1",
        "GET /api/v2/market/entities/org%2F1?names=true",
        "GET /api/v2/librarian/setup",
        "GET /api/v2/listening/stats?since=2026-11-15T12%3A00%3A00.000Z",
        "GET /api/v2/factories?period=7d",
        "GET /api/v2/access",
        "GET /api/v2/brand",
        "GET /api/v2/brand/versions/2",
        "GET /api/v2/proposals",
      ]
    `);
  });

  it('reads goals, KPIs, products, risks and their matters', async () => {
    await queryClient.fetchQuery(goalsTreeQuery);
    await queryClient.fetchQuery(goalQuery('g/1'));
    await queryClient.fetchQuery(kpiQuery('k 1'));
    await queryClient.fetchQuery(placedKpisQuery);
    await queryClient.fetchQuery(goalNeedsQuery);
    await queryClient.fetchQuery(productsQuery);
    await expect(queryClient.fetchQuery(repositoriesQuery)).resolves.toEqual(['acme/app']);
    await queryClient.fetchQuery(risksQuery);
    await queryClient.fetchQuery(riskQuery('r 1'));
    await queryClient.fetchQuery(mattersQuery('open'));
    await queryClient.fetchQuery(mattersQuery('disputes'));
    await expect(queryClient.fetchQuery(fileSearchQuery('deed & co'))).resolves.toEqual([{ id: 'f1', title: 'Deed' }]);
    await queryClient.fetchQuery(matterDatesQuery('r/1'));
    await queryClient.fetchQuery(matterFilesQuery('t 1'));
    await expect(queryClient.fetchQuery(partySearchQuery('Ana B'))).resolves.toHaveLength(2);
    await queryClient.fetchQuery(ruleLinksQuery);
    expect(urls()).toMatchInlineSnapshot(`
      [
        "GET /api/v2/goals/tree",
        "GET /api/v2/goals/g%2F1",
        "GET /api/v2/kpis/k%201",
        "GET /api/v2/growth/kpis",
        "GET /api/v2/goals/needs-you",
        "GET /api/v2/products",
        "GET /api/v2/repositories",
        "GET /api/v2/risks",
        "GET /api/v2/risks/r%201?limit=200",
        "GET /api/v2/matters?open=true&limit=200&offset=0",
        "GET /api/v2/matters?kind=dispute&limit=200&offset=0",
        "GET /api/v2/files/search?q=deed+%26+co&limit=6",
        "GET /api/v2/risk/obligations?risk=r%2F1",
        "GET /api/v2/tasks/t%201/files",
        "GET /api/v2/entities/find/person?name=Ana%20B&limit=5",
        "GET /api/v2/entities/find/organization?name=Ana%20B&limit=5",
        "GET /api/v2/rule-links",
      ]
    `);
  });

  it('reads every page of a risk past its first', async () => {
    let page = 0;
    vi.stubGlobal('fetch', async (url: string) => {
      sent.push({ method: 'GET', url, body: null, key: null });
      page++;
      return ok(page === 1 ? { risk: { id: 'r1' }, matters: [{ task: { id: 'a' } }], next_offset: 200 } : { matters: [{ task: { id: 'b' } }], next_offset: null });
    });
    const d = await queryClient.fetchQuery(riskQuery('r1'));
    expect(d.matters).toHaveLength(2);
    expect(urls()).toEqual(['GET /api/v2/risks/r1?limit=200', 'GET /api/v2/matters?risk=r1&limit=200&offset=200']);
  });
});

describe('company writes', () => {
  it('sets up and sizes the market', async () => {
    await setUpMarket({ offering: 'Payroll' } as never, 2, 'save');
    await sizeMarket('Payroll for shops');
    await acceptSize('s/1');
    await setSizeParam('s 1', 'price', 12);
    await createFactory('Sales', '');
    await createFactory('Ops', 'Run it');
    expect(writes()).toMatchInlineSnapshot(`
      [
        "POST /api/v2/librarian/setup/market {"answers":{"offering":"Payroll"},"step":2,"action":"save"} key",
        "POST /api/v2/market/spend/research {"description":"Payroll for shops"} key",
        "POST /api/v2/market/sizes/s%2F1/accept {} key",
        "POST /api/v2/market/sizes/s%201/params {"params":{"price":12}} key",
        "POST /api/v2/factories {"name":"Sales"} key",
        "POST /api/v2/factories {"name":"Ops","goal":"Run it"} key",
      ]
    `);
  });

  it('edits the brand', async () => {
    await saveBrandDraft({ voice: 'Plain' } as never, 4);
    await saveBrandDraft({ voice: null } as never);
    await publishBrand('First');
    await decideBrandProposal('p/1', 'confirm');
    expect(writes()).toMatchInlineSnapshot(`
      [
        "PUT /api/v2/brand/draft {"sections":{"voice":"Plain"},"revision":4} key",
        "PUT /api/v2/brand/draft {"sections":{"voice":null}} key",
        "POST /api/v2/brand/publish {"note":"First"} key",
        "POST /api/v2/proposals/p%2F1/decide {"decision":"confirm"} key",
      ]
    `);
  });

  it('writes goals and KPIs', async () => {
    await decideProposal('p 1', 'confirm');
    await createGoal({ title: 'Grow', owner: 'human:ana' } as never);
    await updateGoal('g/1', { title: 'Grow more' });
    await closeGoal('g 1', 'done');
    await addReading('k/1', 4.5, 'human:ana');
    const kpi = { name: 'MRR', unit: 'USD', direction: 'up', owner: 'human:ana', target: 100, deadline: '2026-12-31' } as never;
    await createKpi('g1', kpi);
    await updateKpi('k 1', 'g 1', kpi);
    await archiveKpi('k/1');
    await placeKpi('k1', 'k0', null);
    await decideNeed('p/2', 'reject');
    await decideNeed('p 3', 'confirm', 0);
    expect(writes()).toMatchInlineSnapshot(`
      [
        "POST /api/v2/proposals/p%201/decide {"decision":"confirm"} key",
        "POST /api/v2/goals {"title":"Grow","owner":"human:ana"} key",
        "POST /api/v2/goals/g%2F1 {"title":"Grow more"} key",
        "POST /api/v2/goals/g%201/status {"status":"done","note":""} key",
        "POST /api/v2/kpis/k%2F1/readings {"value":4.5} key",
        "POST /api/v2/kpis {"goal_id":"g1","name":"MRR","unit":"USD","direction":"up","kind":"improve","target":100,"deadline":"2026-12-31","owner":"human:ana"} key",
        "POST /api/v2/kpis/k%201 {"name":"MRR","unit":"USD","direction":"up","owner":"human:ana"} key",
        "POST /api/v2/goals/g%201/kpis/k%201 {"kind":"improve","target":100,"deadline":"2026-12-31"} key:target",
        "POST /api/v2/kpis/k%2F1/archive {} key",
        "POST /api/v2/kpis/k1 {"parent_kpi_id":"k0","growth_role":null} key",
        "POST /api/v2/proposals/p%2F2/decide {"decision":"reject"} key",
        "POST /api/v2/proposals/p%203/decide {"decision":"confirm","option":0} key",
      ]
    `);
  });

  it('writes products, risks and matters', async () => {
    await updateProduct('pay roll', { name: 'Payroll' } as never);
    await createProduct('Ledger');
    await setProductList('pay/roll', 'depends_on', ['ledger']);
    await updateRisk('r/1', { label: 'Tax' } as never, 3);
    await createRisk('Privacy');
    await addMatter({ id: 'r1', key: 'risk-tax' }, 'Audit', 'dispute' as never);
    await markDate('r1', 'due/1', '2026-12-01', { outcome: 'waived', note: 'n/a' });
    await addMatterFile('t 1', new File(['x'], 'deed.pdf'));
    await setMatter('t/1', { side: 'ours' } as never, 2);
    await setMatter('t1', { claim: null } as never, undefined);
    await addMatterDate('t 1', { label: 'Hearing', due_at: '2026-12-02T09:00:00Z' } as never);
    await changeMatterDate('t 1', 'd/1', { done: true } as never);
    await removeMatterDate('t1', 'd 1');
    expect(writes()).toMatchInlineSnapshot(`
      [
        "POST /api/v2/products/pay%20roll {"name":"Payroll"} key",
        "POST /api/v2/products {"name":"Ledger","status":"planned"} key",
        "POST /api/v2/products/pay%2Froll {"depends_on":["ledger"]} key",
        "POST /api/v2/risks/r%2F1 {"label":"Tax","version":3} key",
        "POST /api/v2/risks {"label":"Privacy"} key",
        "POST /api/v2/tasks {"title":"Audit","labels":["risk-tax"]} key",
        "POST /api/v2/tasks/t%209/matter {"kind":"dispute"} key:matter",
        "POST /api/v2/rule-due/due%2F1/satisfied {"due_on":"2026-12-01","outcome":"waived","note":"n/a"} key",
        "POST /api/v2/tasks/t%201/files "form:file" key",
        "POST /api/v2/tasks/t%2F1/matter {"side":"ours","version":2} key",
        "POST /api/v2/tasks/t1/matter {"claim":null} key",
        "POST /api/v2/tasks/t%201/matter/dates {"label":"Hearing","due_at":"2026-12-02T09:00:00Z"} key",
        "POST /api/v2/tasks/t%201/matter/dates/d%2F1 {"done":true} key",
        "DELETE /api/v2/tasks/t1/matter/dates/d%201 null key",
      ]
    `);
  });
});
