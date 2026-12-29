import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRoute, createRouter, Outlet, RouterProvider, useSearch } from '@tanstack/react-router';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import type { ReactNode } from 'react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { ActionsRoot } from '@/actions';
import { queryClient } from '@/data';
import { pipelinesQuery } from '@/features/tasks/exports';
import { onJump } from '@/conversation/Outline';
import { validateRulesSearch } from './load';
import {
  constitutionQuery,
  holdsQuery,
  monitorsInventoryInfiniteQuery,
  orgRulesQuery,
  placeMonitorsQuery,
  ruleBreaksQuery,
  ruleHistoryQuery,
  ruleSourcesQuery,
  stageRulesQuery,
  teamsQuery,
  type MonitorInventory,
  type MonitorInventoryRow,
  type StageRules,
} from './queries';
import { RulesPage } from './RulesPage';
import type { OrgRule } from './types';

/* Zero-tab flat Rules page: the three-column table, legacy ?tab= normalization, and a dialog for every click. */

vi.mock('@/tico/dot', () => ({ Dot: () => <span className="dot" />, dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null } }));

const people = (actors: { id: string; kind: string; name: string }[]) =>
  queryClient.setQueryData(['directory'], { actors, byId: Object.fromEntries(actors.map((a) => [a.id, a])) });

beforeAll(() => queryClient.setDefaultOptions({ queries: { ...queryClient.getDefaultOptions().queries, retry: false } }));

const EMPTY_COUNTS = { all: 0, internal: 0, external: 0, pipelines: 0, agents: 0, system: 0 };

const inv = (items: MonitorInventoryRow[], over: Partial<MonitorInventory> = {}): MonitorInventory => {
  const counts = { ...EMPTY_COUNTS, all: items.length };
  for (const r of items) counts[r.scope] = (counts[r.scope] ?? 0) + 1;
  return { scope: 'all', items, total: items.length, counts, offset: 0, limit: 50, has_more: false, ...over };
};

const row = (over: Partial<MonitorInventoryRow> = {}): MonitorInventoryRow => ({
  id: 'o1',
  name: 'Never merge on red',
  where: 'Company',
  when: 'Before sending or acting',
  only_if: 'Never merge on red',
  do: 'block',
  action: 'block',
  cost: 'decision_model',
  last: '2026-12-01T10:00:00Z',
  enabled: true,
  scope: 'internal',
  source_kind: 'org_rule',
  revision: 1,
  can_edit: true,
  edit_target: { kind: 'org_rule', id: 'o1' },
  ...over,
});

beforeEach(() => {
  queryClient.clear();
  queryClient.setQueryData(['me'], { id: 'human:me', email: '', role: 'person', slug: null });
  people([
    { id: 'bot:rel', kind: 'agent', name: 'Release' },
    { id: 'human:ann', kind: 'person', name: 'Ann Lee' },
  ]);
  queryClient.setQueryData(pipelinesQuery.queryKey, [] as never);
  queryClient.setQueryData(holdsQuery.queryKey, []);
  queryClient.setQueryData(teamsQuery.queryKey, [{ id: 'g1', name: 'Engineering', bots: ['rel'], people: [] }] as never);
  queryClient.setQueryData(orgRulesQuery('suggested').queryKey, []);
  queryClient.setQueryData<StageRules>(stageRulesQuery('suggested').queryKey, { items: [], built_in: [], may_add: true });
});
afterEach(() => vi.unstubAllGlobals());

type Reply = { status: number; body: unknown };
type Sent = { url: string; method: string; body: unknown };
const ok = (body: unknown): Reply => ({ status: 200, body });
const nothing = (): Reply => ({ status: 404, body: { error: { code: 'not_found', detail: 'Not found' } } });

function record(reply: (url: string, method: string) => Reply | Promise<Reply> = nothing, defaultInventory: MonitorInventory = inv([])) {
  const sent = Object.assign([] as Sent[], { reads: [] as string[] });
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    const method = init?.method ?? 'GET';
    const u = String(url);
    if (method === 'GET') sent.reads.push(u);
    else sent.push({ url: u, method, body: init?.body ? JSON.parse(String(init.body)) : undefined });
    const r = await reply(u, method);
    if (r.status === 404 && method === 'GET' && u.includes('/api/v2/monitors?scope=')) {
      return new Response(JSON.stringify(defaultInventory), { status: 200, headers: { 'Content-Type': 'application/json' } });
    }
    return new Response(JSON.stringify(r.body), { status: r.status, headers: { 'Content-Type': 'application/json' } });
  });
  return sent;
}

const pick = async (name: string | RegExp, option: string | RegExp, scope: HTMLElement = document.body) => {
  fireEvent.click(within(scope).getByRole('combobox', { name }));
  const o = await screen.findByRole('option', { name: option });
  fireEvent.pointerDown(o, { pointerType: 'mouse' });
  fireEvent.click(o);
};
const href = (el: HTMLElement) => decodeURIComponent((el.tagName === 'A' ? el : el.querySelector('a') ?? el.closest('a'))?.getAttribute('href') ?? '');

function show(at: string, node?: ReactNode) {
  const Live = () => <RulesPage search={useSearch({ strict: false })} />;
  const root = createRootRoute({ component: Outlet });
  const page = createRoute({
    getParentRoute: () => root,
    path: node ? (at.split('?')[0] ?? '/') : '/rules',
    validateSearch: validateRulesSearch,
    component: () => (
      <>
        {node ?? <Live />}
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

const org = (over: Partial<OrgRule> = {}): OrgRule => ({
  id: 'o1',
  kind: 'internal',
  text: 'Never merge on red',
  status: 'active',
  version: 1,
  can_edit: true,
  who: { everyone: true },
  if_broken: 'block',
  ...over,
});

const seedFlat = (items: MonitorInventoryRow[], rules: OrgRule[] = [], over: Partial<MonitorInventory> = {}) => {
  queryClient.setQueryData(monitorsInventoryInfiniteQuery({ scope: 'all', action: '', q: '', who: '' }).queryKey, {
    pages: [inv(items, over)],
    pageParams: [0],
  });
  queryClient.setQueryData(orgRulesQuery('active').queryKey, rules);
};

const dialog = (name: string | RegExp) => screen.findByRole('dialog', { name });
const noPanel = () => expect(screen.queryByRole('complementary')).toBeNull();

describe('Rules: one table of rules, scope pills, and every click a dialog', () => {
  it('a rule whose reads failed is not said to be gone', async () => {
    record((url) => (url.includes('/rules') ? { status: 500, body: { error: { code: 'internal', detail: 'Down' } } } : nothing()));
    seedFlat([row()]);
    queryClient.removeQueries({ queryKey: orgRulesQuery('active').queryKey });
    show('/rules?panel=org:o1');
    expect(await screen.findByText("This rule didn't load · server error")).toBeTruthy();
    expect(screen.queryByText('This rule is gone')).toBeNull();
  });

  it('says neither "No rules yet" nor zero counts before the rules are read, nor when they do not load', async () => {
    let answer: (r: Reply) => void = () => undefined;
    record((url) => (url.includes('/api/v2/monitors?scope=') ? new Promise<Reply>((done) => (answer = done)) : nothing()));
    show('/rules');
    const all = within(await screen.findByRole('group', { name: 'Scope' })).getByRole('button', { name: 'All' });
    expect(await screen.findByRole('status', { name: 'Loading the rules' })).toBeTruthy();
    answer({ status: 403, body: { error: { code: 'forbidden', detail: 'No.' } } });
    expect(await screen.findByText("Rules didn't load · no access")).toBeTruthy();
    expect(screen.queryByText('No rules yet')).toBeNull();
    expect(all.textContent).toBe('All');
  });

  it('shows three columns (Rule, Applies to, Then), plain scope pills, and no action pick, Limits link or filler', async () => {
    const items = [
      row({ id: 'o1', name: 'Task creation rule', where: 'Company', when: 'Before sending or acting', only_if: 'Never file FYI work as a task', do: 'warn', action: 'block', scope: 'internal' }),
      row({ id: 'o2', name: 'No ship dates', where: 'Outside', when: 'Before asking a person', only_if: 'Promises a ship date', do: 'escalate', action: 'hold', scope: 'external', edit_target: { kind: 'org_rule', id: 'o2' } }),
      row({ id: 'sr1', name: 'Stuck check', where: 'Support · Triage', when: 'After 24 h in stage', only_if: '', do: 'tell_manager', action: 'wake', cost: 'free', scope: 'pipelines', source_kind: 'stage_rule', edit_target: { kind: 'stage', pipeline_id: 'sup', stage_id: 'triage' } }),
      row({ id: 'sr2', name: 'Stuck check', where: 'Engineering · Review', when: 'No activity for 2 hours', only_if: 'Always runs', do: 'wake_owner', action: 'wake', scope: 'pipelines', source_kind: 'stage_rule', edit_target: { kind: 'stage', pipeline_id: 'eng', stage_id: 'rev' } }),
      row({ id: 'wr1', name: 'Review wake', where: 'Release', when: 'A comment on a review task', only_if: 'Is this a review?', do: 'wake', action: 'wake', scope: 'agents', source_kind: 'wake_rule', enabled: false, edit_target: { kind: 'agent', bot: 'rel' } }),
    ];
    record(nothing, inv(items));
    seedFlat(items);
    show('/rules');

    const table = await screen.findByRole('table', { name: 'Rules' });
    expect(screen.queryByRole('tablist')).toBeNull();
    expect(within(table).getAllByRole('columnheader').map((h) => h.textContent)).toEqual(['Rule', 'Applies to', 'Then']);
    const pills = screen.getByRole('group', { name: 'Scope' });
    expect(within(pills).getAllByRole('button').map((b) => b.querySelector('span')?.textContent)).toEqual(['All', 'Company', 'Outside', 'Pipelines', 'Agents', 'System']);
    expect(screen.queryByRole('combobox', { name: 'Action' })).toBeNull();
    expect(screen.queryByRole('link', { name: 'Limits' })).toBeNull();

    const cells = (id: string) => within(document.querySelector(`[data-target="rule:${id}"]`) as HTMLElement).getAllByRole('cell');
    // A company rule reads as its sentence once; the default "Before sending or acting" says nothing, so it is left out
    expect(cells('o1')[0]!.textContent).toBe('Never file FYI work as a task');
    expect(within(table).getAllByText('Never file FYI work as a task')).toHaveLength(1);
    expect(cells('o1')[2]!.textContent).toBe('Ask: block or not');
    // A narrowed outside rule keeps its When, muted under the sentence
    expect(cells('o2')[0]!.textContent).toBe('Promises a ship dateBefore asking a person');
    // A pipeline rule leads with its When, never its repeated name, and never "Always runs"
    expect(cells('sr1')[0]!.textContent).toBe('After 24 h in stage');
    expect(cells('sr2')[0]!.textContent).toBe('No activity for 2 hours');
    expect(cells('sr2')[1]!.textContent).toBe('Engineering · Review');
    expect(cells('sr2')[2]!.textContent).toBe('Wake owner');
    expect(within(table).queryByText('Stuck check')).toBeNull();
    expect(within(table).queryByText('Always runs')).toBeNull();
    // A rule that is off is dimmed with a quiet Off beside it
    const off = document.querySelector('[data-target="rule:wr1"]') as HTMLElement;
    expect(off.className).toContain('is-off');
    expect(within(off).getByText('Off')).toBeTruthy();
    expect(within(off).getByText('Is this a review?')).toBeTruthy();
  });

  it('filters by a scope pill in the address', async () => {
    record();
    seedFlat([row()]);
    const router = show('/rules');
    const pills = await screen.findByRole('group', { name: 'Scope' });
    fireEvent.click(within(pills).getByRole('button', { name: /Outside/ }));
    await waitFor(() => expect((router.state.location.search as { scope?: string }).scope).toBe('external'));
  });

  it('names the team or teammate a filter is for, never their raw id', async () => {
    record();
    show('/rules?who=group:g1');
    expect((await screen.findByRole('status')).textContent).toContain('Filtered for Engineering');
    cleanup();
    show('/rules?who=bot:rel');
    expect((await screen.findByRole('status')).textContent).toContain('Filtered for Release');
  });

  it('opens every kind of row in a dialog over the table, never a side panel or another page', async () => {
    const items = [
      row({ id: 'o1', only_if: 'Never merge on red' }),
      row({ id: 'sr1', name: 'Review watch', when: 'Task enters stage', only_if: '', do: 'block', scope: 'pipelines', source_kind: 'stage_rule', edit_target: { kind: 'stage', pipeline_id: 'eng', stage_id: 'rev' } }),
      row({ id: 'wr1', name: 'Agent wake', where: 'Release', when: 'A new comment', only_if: 'Is it for Release?', do: 'wake', scope: 'agents', source_kind: 'wake_rule', edit_target: { kind: 'agent', bot: 'rel' } }),
      row({ id: 'sys_h', name: 'Health', where: 'System · Health', when: 'Hourly health scan', only_if: 'A real issue', do: 'create_task', scope: 'system', source_kind: 'stage_rule', edit_target: { kind: 'system', id: 'health' } }),
    ];
    record(nothing, inv(items));
    seedFlat(items, [org({ id: 'o1' })]);
    queryClient.setQueryData(ruleHistoryQuery('o1').queryKey, { versions: [], holds: [], versions_next: null, holds_next: null });
    queryClient.setQueryData<StageRules>(stageRulesQuery('active').queryKey, {
      items: [{ id: 'sr1', name: 'Review watch', pipeline_id: 'eng', pipeline_name: 'Engineering', stages: ['rev'], scope: 'stage', event: 'enters', then: 'block', status: 'active', revision: 1, can_edit: true } as never],
      built_in: [],
      may_add: true,
    });
    queryClient.setQueryData(placeMonitorsQuery('system:health').queryKey, {
      on: 'system:health',
      truncated: false,
      groups: [{ level: 'system', monitors: [{ id: 'sys_h', name: 'Health', status: 'active', revision: 3, ask: 'A real issue', can_edit: true }] }],
    } as never);
    const router = show('/rules');
    const stays = (panel: string) => {
      expect(router.state.location.pathname).toBe('/rules');
      expect((router.state.location.search as { panel?: string }).panel).toBe(panel);
      noPanel();
    };
    const close = async (d: HTMLElement) => {
      fireEvent.click(within(d).getByRole('button', { name: 'Close' }));
      await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    };

    const table = await screen.findByRole('table', { name: 'Rules' });
    fireEvent.click(within(table).getByText('Never merge on red'));
    let d = await dialog('Rule');
    expect(within(d).getByText('Never merge on red')).toBeTruthy();
    expect(within(d).queryByRole('button', { name: 'Add date' })).toBeNull();
    stays('org:o1');
    await close(d);

    fireEvent.click(within(table).getByText('Task enters stage'));
    d = await dialog('Review watch');
    expect(within(d).getByText('Engineering')).toBeTruthy();
    expect(within(d).queryByRole('link')).toBeNull();
    stays('stage:sr1');
    await close(d);

    fireEvent.click(within(table).getByText('A new comment'));
    d = await dialog('A new comment');
    expect(within(d).getByText('Is it for Release?')).toBeTruthy();
    expect(within(d).getByText('Release')).toBeTruthy();
    expect(within(d).getByText('On')).toBeTruthy();
    stays('rule:wake:wr1');
    await close(d);

    fireEvent.click(within(table).getByText('Hourly health scan'));
    d = await dialog('Health rule');
    expect((within(d).getByRole('textbox', { name: 'Only if' }) as HTMLTextAreaElement).value).toBe('A real issue');
    stays('rule:system:sys_h');
  });

  it('keeps one Add rule dialog open while Applies to changes (Company, Outside, Pipeline only) and saves a company rule', async () => {
    const sent = record((url, method) => (method === 'POST' && url.endsWith('/api/v2/rules') ? ok(org({ id: 'o5', text: 'Ask before a refund', if_broken: 'escalate', where: ['kind:ask'] })) : nothing()));
    seedFlat([]);
    queryClient.setQueryData(ruleSourcesQuery.queryKey, [{ id: 's1', name: 'Stripe', kind: 'vendor' }] as never);
    const router = show('/rules');

    fireEvent.click(await screen.findByRole('button', { name: 'Add rule' }));
    const d = await dialog('New rule');
    noPanel();
    const where = within(d).getByRole('group', { name: 'Applies to' });
    expect(within(where).getAllByRole('button').map((b) => b.textContent)).toEqual(['Company', 'Outside', 'Pipeline']);

    fireEvent.click(within(where).getByRole('button', { name: 'Outside' }));
    expect(await within(d).findByRole('combobox', { name: 'From' })).toBeTruthy();
    expect(await dialog('New rule')).toBe(d);

    fireEvent.click(within(where).getByRole('button', { name: 'Company' }));
    await pick('When', 'Before asking a person', d);
    fireEvent.change(within(d).getByRole('textbox', { name: 'Only if' }), { target: { value: 'Ask before a refund' } });
    fireEvent.click(within(within(d).getByRole('group', { name: 'Do' })).getByRole('button', { name: 'Escalate' }));
    fireEvent.click(within(d).getByRole('button', { name: 'Add rule' }));

    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0]!.body).toMatchObject({ kind: 'internal', text: 'Ask before a refund', if_broken: 'escalate', where: ['kind:ask'] });
    await waitFor(() => expect((router.state.location.search as { panel?: string }).panel).toBe('org:o5'));
    expect(router.state.location.pathname).toBe('/rules');
  });

  it('opens Make this a rule and Read a document from the quiet links in Add rule', async () => {
    record();
    seedFlat([]);
    const router = show('/rules?panel=rule:new');
    const d = await dialog('New rule');
    fireEvent.click(within(d).getByRole('button', { name: 'Describe it in your own words' }));
    expect(await dialog('Make this a rule')).toBeTruthy();
    await waitFor(() => expect((router.state.location.search as { panel?: string }).panel).toBeUndefined());
    expect(screen.queryByRole('dialog', { name: 'New rule' })).toBeNull();
  });

  it('adds a pipeline rule on a stage only: no Every pipeline or Every stage, and Add rule waits for a stage', async () => {
    const made = { id: 'sr9', name: 'Quiet', pipeline_id: 'p1', stages: ['st-ready'], scope: 'stage', status: 'active', revision: 1, can_edit: true };
    const sent = record((url, method) => (method === 'POST' && url.endsWith('/api/v2/stage-rules') ? ok(made) : nothing()));
    seedFlat([]);
    queryClient.setQueryData(pipelinesQuery.queryKey, [{ id: 'p1', name: 'Release', stages: [{ id: 'st-ready', name: 'Release ready' }], owner: null, done: null, closed: null }] as never);
    show('/rules');

    fireEvent.click(await screen.findByRole('button', { name: 'Add rule' }));
    const d = await dialog('New rule');
    fireEvent.click(within(within(d).getByRole('group', { name: 'Applies to' })).getByRole('button', { name: 'Pipeline' }));
    fireEvent.change(await within(d).findByRole('textbox', { name: 'Name' }), { target: { value: 'Quiet' } });
    const addButton = () => within(d).getByRole('button', { name: 'Add rule' }) as HTMLButtonElement;
    expect(addButton().disabled).toBe(true);

    // Each list holds only real pipelines and stages, so the pick is the only option there
    const choose = async (name: string, option: string, none: string) => {
      fireEvent.click(within(d).getByRole('combobox', { name }));
      const o = await screen.findByRole('option', { name: option });
      expect(screen.queryByRole('option', { name: none })).toBeNull();
      fireEvent.pointerDown(o, { pointerType: 'mouse' });
      fireEvent.click(o);
    };
    await choose('Pipeline', 'Release', 'Every pipeline');
    expect(addButton().disabled).toBe(true);
    await choose('Stage', 'Release ready', 'Every stage');
    await waitFor(() => expect(addButton().disabled).toBe(false));

    fireEvent.click(addButton());
    await waitFor(() => expect(sent.filter((s) => s.url.endsWith('/api/v2/stage-rules'))).toHaveLength(1));
    expect(sent.find((s) => s.url.endsWith('/api/v2/stage-rules'))!.body).toMatchObject({ pipeline: 'p1', stages: ['st-ready'] });
  });

  it('paginates with offset on Load more, hides the Suggested banner, and fetches an org rule by ID when not in the cached list', async () => {
    const page1 = [row({ id: 'o1', only_if: 'First rule' })];
    const page2 = [row({ id: 'o2', only_if: 'Second page rule', edit_target: { kind: 'org_rule', id: 'o2' } })];
    const sent = record((url, method) => {
      if (method === 'GET' && url.includes('offset=1')) return ok(inv(page2, { offset: 1, total: 2, has_more: false }));
      if (method === 'GET' && url.endsWith('/api/v2/rules/o999')) return ok(org({ id: 'o999', text: 'Fetched by id rule' }));
      return nothing();
    });
    seedFlat(page1, [], { total: 2, has_more: true });
    queryClient.setQueryData(orgRulesQuery('suggested').queryKey, [org({ id: 'os1', status: 'suggested', text: 'Pending suggestion' })]);
    show('/rules?panel=org:o999');

    // OrgView fetches /api/v2/rules/o999 when not in the first 100 cached rules
    const d = await dialog('Rule');
    expect(await within(d).findByText('Fetched by id rule')).toBeTruthy();
    fireEvent.click(within(d).getByRole('button', { name: 'Close' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());

    // Review opens the suggestions in place, and Hide folds them back to the one-line bar
    fireEvent.click(screen.getByRole('button', { name: 'Review' }));
    expect(await screen.findByRole('region', { name: /Suggested/ })).toBeTruthy();
    const sugg = document.querySelector('[data-target="section:suggested-bar"]') as HTMLElement;
    fireEvent.click(within(sugg).getByRole('button', { name: 'Hide' }));
    await waitFor(() => expect(screen.queryByRole('region', { name: /Suggested/ })).toBeNull());

    // Load more appends page 2 via offset=1
    fireEvent.click(screen.getByRole('button', { name: 'Load more' }));
    expect(await screen.findByText('Second page rule')).toBeTruthy();
    expect(sent.reads.some((u) => u.includes('offset=1'))).toBe(true);
  });

  it('keeps suggestions to one folded line on All, opens them on Review, and hides them under a scope filter', async () => {
    record();
    seedFlat([row()]);
    queryClient.setQueryData(orgRulesQuery('suggested').queryKey, [org({ id: 'os1', status: 'suggested', text: 'Log all refunds' })]);
    const router = show('/rules');
    expect(await screen.findByText('1 suggested rule waiting')).toBeTruthy();
    expect(screen.queryByRole('region', { name: /Suggested/ })).toBeNull();
    expect(screen.queryByText('Log all refunds')).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: 'Review' }));
    const sec = await screen.findByRole('region', { name: /Suggested/ });
    expect(within(sec).getByText('Log all refunds')).toBeTruthy();

    fireEvent.click(within(await screen.findByRole('group', { name: 'Scope' })).getByRole('button', { name: /Company/ }));
    await waitFor(() => expect((router.state.location.search as { scope?: string }).scope).toBe('internal'));
    expect(screen.queryByText('1 suggested rule waiting')).toBeNull();
    expect(screen.queryByRole('region', { name: /Suggested/ })).toBeNull();
  });

  it('opens Company defaults in a dialog from the Defaults button and saves a company rule there', async () => {
    const sent = record((url, method) => {
      if (method === 'GET' && url.endsWith('/api/v2/permissions/rules'))
        return ok({ you: 'owner', can_edit_all: true, can_edit_admin_rules: true, admin_rules: [], rules: { support_access: true }, member_bot_limit: 25 });
      if (method === 'PUT' && url.endsWith('/api/v2/access/rules')) return ok({});
      return nothing();
    });
    seedFlat([]);
    const router = show('/rules');
    fireEvent.click(await screen.findByRole('button', { name: 'Defaults' }));
    const d = await dialog('Company defaults');
    noPanel();
    expect((router.state.location.search as { panel?: string }).panel).toBe('defaults');
    expect(await within(d).findByText('Agent limit per member')).toBeTruthy();
    expect(within(d).queryByText('Links')).toBeNull();
    fireEvent.click(await within(d).findByRole('switch', { name: 'Tico support access' }));
    await waitFor(() => expect(sent).toContainEqual(expect.objectContaining({ url: expect.stringContaining('/api/v2/access/rules'), method: 'PUT', body: { support_access: false } })));
  });

  it('normalizes legacy ?tab= URLs while preserving panel, q, and who', () => {
    expect(validateRulesSearch({ tab: 'outside', q: 'refund', who: 'bot:rel', panel: 'org:o1' })).toEqual({
      scope: 'external',
      q: 'refund',
      who: 'bot:rel',
      panel: 'org:o1',
    });
    expect(validateRulesSearch({ tab: 'stages', q: 'sla' })).toEqual({ scope: 'pipelines', q: 'sla' });
    expect(validateRulesSearch({ tab: 'wakes' })).toEqual({ scope: 'agents' });
    expect(validateRulesSearch({ tab: 'built-in' })).toEqual({ scope: 'system' });
    expect(validateRulesSearch({ tab: 'suggested', q: 'new' })).toEqual({ suggested: true, q: 'new' });
    expect(validateRulesSearch({ panel: 'defaults' })).toEqual({ panel: 'defaults' });
    expect(validateRulesSearch({ panel: 'rule:wake:wr1' })).toEqual({ panel: 'rule:wake:wr1' });
    expect(validateRulesSearch({ tab: 'due', panel: 'due:d1', q: 'tax' })).toEqual({ tab: 'due', panel: 'due:d1', q: 'tax' });
  });

  it('edits the human-written constitution in a plain Markdown dialog, and has no More menu, Links or Add due date', async () => {
    const sent = record((url, method) => {
      if (method === 'PATCH' && url.endsWith('/api/v2/docs/doc1')) {
        return ok({ doc: { id: 'doc1', title: 'Company Constitution', body: 'Updated principles.', version: 2 } });
      }
      if (url.endsWith('/api/v2/docs/doc1')) {
        return ok({ doc: { id: 'doc1', title: 'Company Constitution', body: '# Company Constitution\n\nAgents never spend money without a person.', version: 1 } });
      }
      return nothing();
    });
    seedFlat([]);
    queryClient.setQueryData(constitutionQuery.queryKey, { id: 'doc1', title: 'Company Constitution' } as never);
    const router = show('/rules');

    fireEvent.click(await screen.findByRole('button', { name: 'Constitution' }));
    const d = await dialog('Company Constitution');
    const editor = (await within(d).findByRole('textbox', { name: 'Company Constitution' })) as HTMLTextAreaElement;
    expect(editor.value).toContain('Agents never spend money without a person.');
    expect(document.querySelector('a[href^="/library"]')).toBeNull();
    expect(router.state.location.pathname).toBe('/rules');

    fireEvent.change(editor, { target: { value: 'Updated principles.' } });
    fireEvent.click(within(d).getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(sent.some((s) => s.method === 'PATCH' && s.url.endsWith('/api/v2/docs/doc1'))).toBe(true));

    expect(screen.queryByRole('button', { name: 'More' })).toBeNull();
    expect(screen.queryByText('Links')).toBeNull();
    expect(screen.queryByText('Add due date')).toBeNull();
  });

  it('shows no Constitution button until the company has one', async () => {
    record();
    seedFlat([]);
    queryClient.setQueryData(constitutionQuery.queryKey, null as never);
    show('/rules');
    await screen.findByRole('button', { name: 'Add rule' });
    expect(screen.queryByRole('button', { name: 'Constitution' })).toBeNull();
  });

  it('shows Suggested banner when suggested=true and lets you accept or set aside suggestions', async () => {
    const sent = record((url, method) => (method === 'POST' && url.includes('/accept') ? ok({}) : nothing()));
    seedFlat([]);
    queryClient.setQueryData(orgRulesQuery('suggested').queryKey, [org({ id: 'os1', status: 'suggested', text: 'Log all refunds' })]);
    show('/rules?tab=suggested');
    const sec = await screen.findByRole('region', { name: /Suggested/ });
    expect(within(sec).getByText('Log all refunds')).toBeTruthy();
    fireEvent.click(within(sec).getByRole('button', { name: 'Add' }));
    await waitFor(() => expect(sent[0]?.url).toContain('/api/v2/rules/os1/accept'));
  });
});

describe('Rules: RulePanel breaks and history', () => {
  const ASKS = "A bot's ask to a person is in plain words";
  const brk = (over: Record<string, unknown>) => ({
    id: 'b1',
    rule_id: 'o5',
    rule_text: ASKS,
    bot: 'bot:rel',
    bot_name: 'Release',
    first_line: 'Should QA retest the fix?',
    message_id: 'm1',
    task_id: 't7',
    conversation_id: 'c7',
    created_at: '2026-11-25T10:00:00Z',
    answer: null,
    answered_by: null,
    answered_by_name: null,
    answered_at: null,
    note: null,
    bot_told: null,
    may_answer: true,
    may_undo: false,
    ...over,
  });

  it('lists the rule breaks of the last 30 days with tally and answers an open one', async () => {
    const sent = record((url, method) =>
      method === 'POST' && url.endsWith('/rule-breaks/b3/answer')
        ? ok({ break: brk({ id: 'b3', answer: 'block', answered_by: 'human:me', answered_by_name: 'Me', answered_at: '2026-11-26T09:00:00Z', may_answer: false, may_undo: true }) })
        : nothing(),
    );
    seedFlat([], [org({ id: 'o5', text: ASKS, if_broken: 'warn' })]);
    queryClient.setQueryData(ruleHistoryQuery('o5').queryKey, { versions: [], holds: [], versions_next: null, holds_next: null });
    queryClient.setQueryData(ruleBreaksQuery('o5').queryKey, {
      tally: { breaks: 3, block: 1, pass: 1, open: 1 },
      breaks: [
        brk({ id: 'b3', task_id: null, conversation_id: 'c9', first_line: 'Sent only to bots: ship it?' }),
        brk({ id: 'b2', answer: 'pass', answered_by: 'human:ann', answered_by_name: 'Ann Lee', answered_at: '2026-11-25T12:00:00Z', may_answer: false, first_line: 'Is the build green?' }),
        brk({ id: 'b1', answer: 'block', answered_by: 'human:ann', answered_by_name: 'Ann Lee', answered_at: '2026-11-25T11:00:00Z', note: 'No Markdown', may_answer: false }),
      ],
    });
    show('/rules?panel=org:o5');
    const breaks = await screen.findByRole('region', { name: 'Breaks' });
    expect(within(breaks).getByText("Last 30 days: 3 breaks \u00b7 1 Yes, block \u00b7 1 Don't block \u00b7 1 not answered")).toBeTruthy();
    expect(href(within(breaks).getByRole('link', { name: 'Should QA retest the fix?' }))).toBe('/task/t7');
    const jumped: string[] = [];
    const stop = onJump('c7', (m) => jumped.push(m));
    fireEvent.click(within(breaks).getByRole('link', { name: 'Should QA retest the fix?' }));
    stop();
    expect(jumped).toEqual(['m1']);
    fireEvent.click(within(breaks).getByRole('button', { name: 'Yes, block' }));
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0]).toMatchObject({ method: 'POST', url: '/api/v2/rule-breaks/b3/answer', body: { answer: 'block' } });
  });
});
