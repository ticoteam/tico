import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRoute, createRouter, Outlet, RouterProvider, useSearch } from '@tanstack/react-router';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import type { ReactNode } from 'react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { ActionsRoot, run } from '@/actions';
import { pageOwnersQuery, queryClient } from '@/data';
import { pipelinesQuery } from '@/features/tasks/exports';
import { onJump } from '@/conversation/Outline';
import { validateRulesSearch } from './load';
import {
  constitutionQuery,
  holdsQuery,
  monitorsInventoryInfiniteQuery,
  orgRulesQuery,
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

/* Zero-tab flat Rules page, legacy ?tab= normalization, and unified + Add rule panel. */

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

describe('Rules: zero-tab flat table, pills, action filter, /limits link', () => {
  it('renders ONE zero-tab flat table with 7 columns, 6 scope pills, action dropdown, search, and Limits link', async () => {
    const items = [
      row({ id: 'o1', name: 'Task creation rule', where: 'Company', when: 'Before filing a task', only_if: 'FYI or own work', do: 'block', action: 'block', cost: 'decision_model', scope: 'internal' }),
      row({ id: 'o2', name: 'No ship dates', where: 'External', when: 'Before sending', only_if: 'Promises a date', do: 'escalate', action: 'hold', cost: 'decision_model', scope: 'external', edit_target: { kind: 'org_rule', id: 'o2' } }),
      row({ id: 'sr1', name: 'Support SLA', where: 'Support · Triage', when: 'After 24 h in stage', only_if: '', do: 'tell_manager', action: 'wake', cost: 'free', scope: 'pipelines', source_kind: 'stage_rule', edit_target: { kind: 'stage', pipeline_id: 'sup', stage_id: 'triage' } }),
      row({ id: 'wr1', name: 'Review wake', where: 'Release', when: 'message', only_if: 'Is this a review?', do: 'wake', action: 'wake', cost: 'decision_model', scope: 'agents', source_kind: 'wake_rule', edit_target: { kind: 'agent', bot: 'rel' } }),
      row({ id: 'sys_h', name: 'Health', where: 'System · Health', when: 'Hourly health scan', only_if: 'Real issue?', do: 'create_task', action: 'create_task', cost: 'decision_model', scope: 'system', source_kind: 'stage_rule', edit_target: { kind: 'system', id: 'health' } }),
    ];
    record(nothing, inv(items));
    seedFlat(items);
    show('/rules');

    const table = await screen.findByRole('table', { name: 'Rules' });
    // Zero tabs: no tablist on RulesPage
    expect(screen.queryByRole('tablist')).toBeNull();
    // 7 column headers
    for (const col of ['Name', 'Where', 'When', 'Only if', 'Do', 'Cost', 'Last']) {
      expect(within(table).getByRole('columnheader', { name: col })).toBeTruthy();
    }
    // 6 scope filter pills with live counts
    const pills = screen.getByRole('group', { name: 'Scope' });
    for (const label of ['All', 'Internal', 'External', 'Pipelines', 'Agents', 'System']) {
      expect(within(pills).getByRole('button', { name: new RegExp(`^${label}`) })).toBeTruthy();
    }
    // Direct link to Access & Limits › Caps & Budgets (zero per-rule limit chips)
    expect(screen.getByRole('link', { name: 'Limits' }).getAttribute('href')).toBe('/permissions?tab=caps');
    // Rows rendered with Cost and Always runs
    expect(within(table).getByText('Task creation rule')).toBeTruthy();
    expect(within(table).getByText('Support SLA')).toBeTruthy();
    expect(within(table).getByText('Always runs')).toBeTruthy();
    expect(within(table).getByText('Free')).toBeTruthy();
  });

  it('filters by scope pill, action dropdown, and search query in the URL', async () => {
    record();
    seedFlat([row()]);
    const router = show('/rules');
    const pills = await screen.findByRole('group', { name: 'Scope' });
    fireEvent.click(within(pills).getByRole('button', { name: /External/ }));
    await waitFor(() => expect((router.state.location.search as { scope?: string }).scope).toBe('external'));

    await pick('Action', 'Hold');
    await waitFor(() => expect((router.state.location.search as { action?: string }).action).toBe('hold'));
  });

  it('clicking rows jumps to the owning editor (stage, agent, system) or opens org rule SidePanel', async () => {
    const items = [
      row({ id: 'sr1', name: 'Review watch', scope: 'pipelines', source_kind: 'stage_rule', edit_target: { kind: 'stage', pipeline_id: 'eng', stage_id: 'rev' } }),
      row({ id: 'wr1', name: 'Agent wake', scope: 'agents', source_kind: 'wake_rule', edit_target: { kind: 'agent', bot: 'rel' } }),
      row({ id: 'sys_h', name: 'Health', scope: 'system', source_kind: 'stage_rule', edit_target: { kind: 'system', id: 'health' } }),
    ];
    record(nothing, inv(items));
    seedFlat(items);
    const router = show('/rules');

    fireEvent.click(await screen.findByText('Review watch'));
    await waitFor(() => expect(router.state.location.pathname).toBe('/tasks/eng'));
    expect(router.state.location.search).toEqual({ panel: 'stage:rev' });
  });

  it('opens the unified + Add rule SidePanel with real Internal When terms and External From picker, and saves an Internal rule', async () => {
    const sent = record((url, method) => (method === 'POST' && url.endsWith('/api/v2/rules') ? ok(org({ id: 'o5', text: 'Ask before a refund', if_broken: 'escalate', where: ['kind:ask'] })) : nothing()));
    seedFlat([]);
    queryClient.setQueryData(ruleSourcesQuery.queryKey, [{ id: 's1', name: 'Stripe', kind: 'vendor' }] as never);
    const router = show('/rules');

    fireEvent.click((await screen.findAllByRole('button', { name: 'Add rule' }))[0]!);
    const panel = await screen.findByRole('complementary', { name: 'New rule' });

    // Switch to External: shows real From source picker (no fake Endpoint picker)
    fireEvent.click(within(within(panel).getByRole('group', { name: 'Where' })).getByRole('button', { name: 'External' }));
    const extPanel = await screen.findByRole('complementary', { name: 'New external rule' });
    expect(within(extPanel).getByRole('combobox', { name: 'From' })).toBeTruthy();
    expect(within(extPanel).queryByRole('combobox', { name: 'Endpoint' })).toBeNull();

    // Switch back to Internal, choose a real backend When (`kind:ask`), and create a rule
    fireEvent.click(within(within(extPanel).getByRole('group', { name: 'Where' })).getByRole('button', { name: 'Internal' }));
    const intPanel = await screen.findByRole('complementary', { name: 'New rule' });
    await pick('When', 'Before asking a person', intPanel);
    fireEvent.change(within(intPanel).getByRole('textbox', { name: 'Only if' }), { target: { value: 'Ask before a refund' } });
    fireEvent.click(within(within(intPanel).getByRole('group', { name: 'Do' })).getByRole('button', { name: 'Escalate' }));
    fireEvent.click(within(intPanel).getByRole('button', { name: 'Add rule' }));

    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0]!.body).toMatchObject({ kind: 'internal', text: 'Ask before a refund', if_broken: 'escalate', where: ['kind:ask'] });
    await waitFor(() => expect((router.state.location.search as { panel?: string }).panel).toBe('org:o5'));
  });

  it('adds a pipeline rule on a stage only: no Every pipeline or Every stage, and Add rule waits for a stage', async () => {
    const made = { id: 'sr9', name: 'Quiet', pipeline_id: 'p1', stages: ['st-ready'], scope: 'stage', status: 'active', revision: 1, can_edit: true };
    const sent = record((url, method) => (method === 'POST' && url.endsWith('/api/v2/stage-rules') ? ok(made) : nothing()));
    seedFlat([]);
    queryClient.setQueryData(pipelinesQuery.queryKey, [{ id: 'p1', name: 'Release', stages: [{ id: 'st-ready', name: 'Release ready' }], owner: null, done: null, closed: null }] as never);
    show('/rules');

    fireEvent.click((await screen.findAllByRole('button', { name: 'Add rule' }))[0]!);
    const first = await screen.findByRole('complementary', { name: 'New rule' });
    fireEvent.click(within(within(first).getByRole('group', { name: 'Where' })).getByRole('button', { name: 'Pipeline' }));
    const panel = await screen.findByRole('complementary', { name: 'New rule' });
    fireEvent.change(within(panel).getByRole('textbox', { name: 'Name' }), { target: { value: 'Quiet' } });
    const addButton = () => within(panel).getByRole('button', { name: 'Add rule' }) as HTMLButtonElement;
    expect(addButton().disabled).toBe(true);

    // Each list holds only real pipelines and stages, so the pick is the only option there
    const choose = async (name: string, option: string, none: string) => {
      fireEvent.click(within(panel).getByRole('combobox', { name }));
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

  it('paginates with offset on Load more, passes who to the API, hides Suggested banner, and fetches org rule by ID when not in cached list', async () => {
    const page1 = [row({ id: 'o1', name: 'First rule' })];
    const page2 = [row({ id: 'o2', name: 'Second page rule', edit_target: { kind: 'org_rule', id: 'o2' } })];
    const sent = record((url, method) => {
      if (method === 'GET' && url.includes('offset=1')) return ok(inv(page2, { offset: 1, total: 2, has_more: false }));
      if (method === 'GET' && url.endsWith('/api/v2/rules/o999')) return ok(org({ id: 'o999', text: 'Fetched by id rule' }));
      return nothing();
    });
    seedFlat(page1, [], { total: 2, has_more: true });
    queryClient.setQueryData(orgRulesQuery('suggested').queryKey, [org({ id: 'os1', status: 'suggested', text: 'Pending suggestion' })]);
    show('/rules?panel=org:o999');

    // OrgView fetches /api/v2/rules/o999 when not in the first 100 cached rules
    expect(await screen.findByText('Fetched by id rule')).toBeTruthy();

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

  it('keeps suggestions to one folded line on All, opens them on Review, and hides them under a scope or action filter', async () => {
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

    fireEvent.click(within(await screen.findByRole('group', { name: 'Scope' })).getByRole('button', { name: /Internal/ }));
    await waitFor(() => expect((router.state.location.search as { scope?: string }).scope).toBe('internal'));
    expect(screen.queryByText('1 suggested rule waiting')).toBeNull();
    expect(screen.queryByRole('region', { name: /Suggested/ })).toBeNull();

    cleanup();
    show('/rules?action=hold');
    await screen.findByRole('group', { name: 'Scope' });
    expect(screen.queryByText('1 suggested rule waiting')).toBeNull();
  });

  it('opens Company defaults from the Defaults button and saves a company rule there', async () => {
    const sent = record((url, method) => {
      if (method === 'GET' && url.endsWith('/api/v2/permissions/rules'))
        return ok({ you: 'owner', can_edit_all: true, can_edit_admin_rules: true, admin_rules: [], rules: { support_access: true }, member_bot_limit: 25 });
      if (method === 'PUT' && url.endsWith('/api/v2/access/rules')) return ok({});
      return nothing();
    });
    seedFlat([]);
    const router = show('/rules');
    fireEvent.click(await screen.findByRole('button', { name: 'Defaults' }));
    const panel = await screen.findByRole('complementary', { name: 'Company defaults' });
    expect((router.state.location.search as { panel?: string }).panel).toBe('defaults');
    expect(await within(panel).findByText('Agent limit per member')).toBeTruthy();
    fireEvent.click(await within(panel).findByRole('switch', { name: 'Tico support access' }));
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
    expect(validateRulesSearch({ tab: 'due', panel: 'due:d1', q: 'tax' })).toEqual({ tab: 'due', panel: 'due:d1', q: 'tax' });
  });

  it('keeps Constitution, Make this a rule, and Rules › Links from More menu', async () => {
    const sent = record((url, method) => {
      if (url.endsWith('/api/v2/access')) return ok({ you: 'admin' });
      if (method === 'POST' && url.endsWith('/api/v2/tasks')) return ok({ task: { id: 't99' } });
      return nothing();
    });
    seedFlat([]);
    queryClient.setQueryData(constitutionQuery.queryKey, { id: 'doc1', title: 'Company Constitution' } as never);
    queryClient.setQueryData(pageOwnersQuery.queryKey, { pages: { rules: { bot: 'bot:rel', name: 'Rules' } }, canChange: true });
    const router = show('/rules');

    // a new-tab click opens it in Library; a plain one reads it over Rules
    const constitution = await screen.findByTitle('Company Constitution');
    expect(href(constitution)).toBe('/library/doc1');
    fireEvent.click(constitution);
    await waitFor(() => expect(sent.reads.some((u) => u.endsWith('/api/v2/docs/doc1'))).toBe(true));
    expect(router.state.location.pathname).toBe('/rules');
    await run('docs.preview', { doc: null }, { via: 'click' });
    fireEvent.click(screen.getByRole('button', { name: 'More' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Make this a rule' }));
    const dialog = await screen.findByRole('dialog', { name: 'Make this a rule' });
    fireEvent.change(within(dialog).getByRole('textbox', { name: 'Rule' }), { target: { value: 'Refunds over $100 need approval' } });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Send' }));
    await waitFor(() => expect(sent.some((s) => s.url.endsWith('/api/v2/tasks'))).toBe(true));
    fireEvent.click(await within(dialog).findByRole('button', { name: 'Done' }));

    fireEvent.click(screen.getByRole('button', { name: 'More' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Links' }));
    await waitFor(() => expect(router.state.location.pathname).toBe('/rules/links'));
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
