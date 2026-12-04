import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRouter, RouterProvider } from '@tanstack/react-router';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { useState, type ReactNode } from 'react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { ActionsRoot } from '@/actions';
import { queryClient } from '@/data';
import { stageRulesQuery, teamsQuery, type StageRules as StageRuleList } from './queries';
import { leaveWords, lockedReq, skipBlocked, StageRules, type StageEdits, type StageLeave, type StageRulesProps } from './StageRules';
import type { StageRule } from './types';

/* A stage's rules as one column: Skip this stage when, Hard gates, Ready to leave when, Test on last 5 tasks. */

vi.mock('@/tico/dot', () => ({ Dot: () => <span className="dot" />, dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null } }));

type Reply = { status: number; body: unknown };
type Sent = { url: string; method: string; body: Record<string, unknown> };
function serve(reply: (url: string, method: string) => Reply = () => ({ status: 200, body: {} })) {
  const sent: Sent[] = [];
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    const method = init?.method ?? 'GET';
    if (method !== 'GET') sent.push({ url: String(url), method, body: init?.body ? JSON.parse(String(init.body)) : {} });
    const r = reply(String(url), method);
    return new Response(JSON.stringify(r.body), { status: r.status, headers: { 'Content-Type': 'application/json' } });
  });
  return sent;
}

const PIPES = [
  { id: 'p1', name: 'Engineering' },
  { id: 'p2', name: 'Product' },
];
const SAVED: StageLeave = { requirements: [{ id: 'q1', kind: 'owner_done' }], on_enter: {} };

/** The editor with its own draft, as the pipeline page holds it; `seen` gets each edit. */
function Editor({ seen = [], ...props }: Partial<StageRulesProps> & { seen?: StageEdits[] }) {
  const [edits, setEdits] = useState<StageEdits>({});
  return (
    <StageRules
      pipeline="p1"
      stage="s2"
      stageName="Review"
      leave={SAVED}
      pipelines={PIPES}
      edits={edits}
      onEdit={(e) => {
        seen.push(e);
        setEdits(e);
      }}
      {...props}
    />
  );
}

function show(node: ReactNode) {
  const root = createRootRoute({
    component: () => (
      <>
        <ActionsRoot dot={() => null} fold={() => {}} />
        {node}
      </>
    ),
  });
  const router = createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: ['/tasks/p1/edit'] }) });
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
}

const rules = (items: StageRule[]) => queryClient.setQueryData<StageRuleList>(stageRulesQuery('active').queryKey, { items, built_in: [], may_add: true });
const skipRule = { id: 'sr9', name: 'Skip Review', pipeline_id: 'p1', stages: ['s2'], stage_names: ['Review'], scope: 'stage', event: 'enters', timer: null, cond: {}, jev: 'Only docs changed', then: 'skip', status: 'active', revision: 2, can_edit: true } as StageRule;
const ownRule = { ...skipRule, id: 'sr1', name: 'Agents own the work', jev: '', then: 'block' } as StageRule;

const ANSWER = {
  pipeline_id: 'p1',
  stage_id: 's2',
  items: [
    { task_id: 't1', title: 'Fix the login page', status: 'open', current_stage_id: 's2', gates_met: true, skip_result: 'skips', skip_reason: 'Only docs changed', veto_reason: null, previous_skip_result: 'runs', exit_result: 'ready', exit_reason: null, failed_parts: [], previous_exit_result: 'not_yet' },
    { task_id: 't2', title: 'Rename the billing table', status: 'open', current_stage_id: 's1', gates_met: null, skip_result: 'vetoed', skip_reason: null, veto_reason: 'The PR changes a migration', previous_skip_result: 'vetoed', exit_result: 'not_yet', exit_reason: 'No review yet', failed_parts: ['review'], previous_exit_result: 'not_yet' },
    { task_id: 't3', title: 'Add a pricing page', status: 'done', current_stage_id: null, gates_met: null, skip_result: 'runs', skip_reason: null, veto_reason: null, previous_skip_result: null, exit_result: null, exit_reason: null, failed_parts: [], previous_exit_result: null },
  ],
  open_impact: { open_tasks_in_stage: 4, could_leave_now: 3, open_tasks_before_stage: 6, could_skip_now: 2, evaluated: { tasks: 3, skips: 1, runs: 1, vetoed: 1, ready: 1, not_yet: 1 } },
  truncated_or_capped: false,
  notices: ['Results are the decision model’s'],
};

beforeAll(() => queryClient.setDefaultOptions({ queries: { ...queryClient.getDefaultOptions().queries, retry: false } }));
beforeEach(() => {
  queryClient.clear();
  queryClient.setQueryData(['me'], { id: 'human:me', email: '', role: 'owner', slug: null });
  queryClient.setQueryData(['directory'], { actors: [], byId: {} });
  queryClient.setQueryData(teamsQuery.queryKey, [] as never);
  rules([]);
});
afterEach(() => vi.unstubAllGlobals());

const step = (name: string) => screen.getByRole('region', { name });

describe('A stage’s rules, one column', () => {
  it('runs top to bottom: Skip this stage when, Hard gates, Ready to leave when, Test on last 5 tasks', async () => {
    serve();
    show(<Editor />);
    await screen.findByRole('region', { name: 'Skip this stage when…' });
    expect(screen.getAllByRole('region').map((r) => r.getAttribute('aria-label') ?? r.querySelector('h3')?.textContent)).toEqual([
      'Skip this stage when…',
      'Hard gates',
      'Ready to leave when…',
      'Test on last 5 tasks',
    ]);
  });

  it('Test on last 5 tasks stays folded and asks nothing until pressed, then shows each verdict, what changed and the open tasks a save could move', async () => {
    const sent = serve((url, method) => (method === 'POST' && url === '/api/v2/pipelines/p1/stages/s2/preview' ? { status: 200, body: ANSWER } : { status: 200, body: {} }));
    show(<Editor />);
    const test = await screen.findByRole('button', { name: 'Test on last 5 tasks' });
    expect(test.getAttribute('aria-expanded')).toBe('false');
    expect(screen.queryByText('Fix the login page')).toBeNull();
    fireEvent.change(within(step('Skip this stage when…')).getByRole('textbox', { name: 'Skip this stage when…' }), { target: { value: 'Only docs changed' } });
    fireEvent.change(within(step('Ready to leave when…')).getByRole('textbox', { name: 'Ready to leave when…' }), { target: { value: 'A reviewer approved it ' } });
    expect(sent).toHaveLength(0);

    fireEvent.click(test);
    expect(test.getAttribute('aria-expanded')).toBe('true');
    await screen.findByText('Fix the login page');
    expect(sent).toEqual([{ url: '/api/v2/pipelines/p1/stages/s2/preview', method: 'POST', body: { skip_rule: { question: 'Only docs changed' }, check_rubric: 'A reviewer approved it', limit: 5 } }]);

    const drawer = step('Test on last 5 tasks');
    const login = within(drawer).getByText('Fix the login page').closest('li') as HTMLElement;
    expect(within(login).getByText('Skips')).toBeTruthy();
    expect(within(login).getByText('was Runs')).toBeTruthy();
    expect(within(login).getByText('Ready')).toBeTruthy();
    expect(within(login).getByText('was Not yet')).toBeTruthy();
    const billing = within(drawer).getByText('Rename the billing table').closest('li') as HTMLElement;
    expect(within(billing).getByText('Vetoed')).toBeTruthy();
    expect(within(billing).getByText('Not yet')).toBeTruthy();
    expect(within(billing).queryByText(/^was /)).toBeNull();
    expect(within(billing).getByText(/The PR changes a migration/).textContent).toContain('No review yet; review');
    const pricing = within(drawer).getByText('Add a pricing page').closest('li') as HTMLElement;
    expect(within(pricing).getByText('Runs')).toBeTruthy();
    expect(within(pricing).queryByText(/^was /)).toBeNull();

    const warn = within(drawer).getByRole('note');
    expect(warn.textContent).toContain('2 open tasks before this stage could skip it when you save.');
    expect(warn.textContent).toContain('3 open tasks in this stage have every hard gate met and could leave when you save.');
    expect(warn.textContent).toContain('estimates');

    fireEvent.click(test);
    expect(test.getAttribute('aria-expanded')).toBe('false');
    expect(screen.queryByText('Fix the login page')).toBeNull();
  });

  it('says plainly when the Decide spend cap stops a test, and never breaks', async () => {
    serve((url) => (url.endsWith('/preview') ? { status: 429, body: { error: { code: 'spend_cap', detail: 'The spend cap is reached' } } } : { status: 200, body: {} }));
    show(<Editor />);
    fireEvent.change(await screen.findByRole('textbox', { name: 'Ready to leave when…' }), { target: { value: 'Checks pass' } });
    fireEvent.click(screen.getByRole('button', { name: 'Test on last 5 tasks' }));
    const alert = await within(step('Test on last 5 tasks')).findByRole('alert');
    expect(alert.textContent).toContain('spend cap');
    expect(screen.getByRole('button', { name: 'Test again' })).toBeTruthy();
  });

  it('with nothing written, the test asks for words instead of calling the server', async () => {
    const sent = serve();
    show(<Editor />);
    fireEvent.click(await screen.findByRole('button', { name: 'Test on last 5 tasks' }));
    expect(screen.getByText(/then test/)).toBeTruthy();
    expect(sent).toHaveLength(0);
  });

  it('names a GitHub item by its condition, and locks the ones nobody moves a task past', async () => {
    serve();
    const leave: StageLeave = {
      requirements: [
        { kind: 'item', source: 'github', condition: 'pr_merged' },
        { kind: 'item', source: 'github', condition: 'in_release' },
        { kind: 'item', source: 'github', condition: 'checks_pass' },
      ],
    };
    show(<Editor leave={leave} />);
    const gates = await screen.findByRole('region', { name: 'Hard gates' });
    expect(within(gates).getByTitle('PR merged: nobody moves a task past it')).toBeTruthy();
    expect(within(gates).getByTitle('In a release: nobody moves a task past it')).toBeTruthy();
    expect(within(gates).getByTitle('Checks pass')).toBeTruthy();
    expect(within(gates).queryByText('pr_merged')).toBeNull();
    expect(leaveWords({ kind: 'item', condition: 'pr_open' })).toBe('PR open');
    expect(leaveWords({ kind: 'ok', who_oks: 'people_only' })).toBe('Person OK');
    expect(leaveWords({ kind: 'page', settings: { document: 'Spec' } })).toBe('Approve Spec');
    expect(lockedReq({ kind: 'item', condition: 'in_release' })).toBe(true);
    expect(lockedReq({ kind: 'pr_merged' })).toBe(true);
    expect(lockedReq({ kind: 'item', condition: 'checks_pass' })).toBe(false);
  });

  it.each([
    ['the first stage', { first: true }, "Review is the pipeline's first stage"],
    ['a stage that queues PRs on enter', { leave: { requirements: [], on_enter: { act: 'github.queue' } } }, 'Review queues PRs to merge when a task enters it'],
    ['a stage with PR merged', { leave: { requirements: [{ kind: 'item', source: 'github', condition: 'pr_merged' }] } }, 'Review has PR merged, which nobody moves a task past'],
    ['a stage with In a release', { leave: { requirements: [{ kind: 'item', source: 'github', condition: 'in_release' }] } }, 'Review has In a release, which nobody moves a task past'],
    ['a stage with Person OK', { leave: { requirements: [{ kind: 'ok', who_oks: 'people_only' }] } }, 'Review has Person OK, which only a person OKs'],
  ] as const)('locks Skip this stage when on %s, saying why as the server would', async (_name, props, why) => {
    serve();
    show(<Editor {...(props as Partial<StageRulesProps>)} />);
    const skip = await screen.findByRole('region', { name: 'Skip this stage when…' });
    expect(within(skip).queryByRole('textbox')).toBeNull();
    expect(within(skip).getByText(new RegExp(why.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'))).textContent).toBeTruthy();
  });

  it('adds and removes hard gates from one flat list, and adding Queue PRs on enter locks the skip', async () => {
    serve();
    const seen: StageEdits[] = [];
    show(<Editor seen={seen} />);
    const gates = await screen.findByRole('region', { name: 'Hard gates' });
    fireEvent.click(within(gates).getByRole('button', { name: 'Add hard gate' }));
    const items = await screen.findAllByRole('menuitem');
    expect(items.map((i) => i.textContent)).toEqual([
      expect.stringContaining('Person OK'),
      expect.stringContaining('PR merged'),
      expect.stringContaining('In a release'),
      expect.stringContaining('Queue PRs on enter'),
      expect.stringContaining('File into…'),
    ]);
    expect(items.some((i) => i.getAttribute('aria-haspopup'))).toBe(false);
    fireEvent.click(screen.getByRole('menuitem', { name: /PR merged/ }));
    await waitFor(() => expect(within(gates).getByTitle('PR merged: nobody moves a task past it')).toBeTruthy());
    expect(seen.at(-1)?.requirements).toEqual([{ id: 'q1', kind: 'owner_done' }, { kind: 'item', source: 'github', condition: 'pr_merged' }]);
    expect(within(step('Skip this stage when…')).getByText(/Review has PR merged/)).toBeTruthy();

    fireEvent.click(within(gates).getByRole('button', { name: 'Remove PR merged' }));
    expect(seen.at(-1)?.requirements).toEqual([{ id: 'q1', kind: 'owner_done' }]);
    expect(within(step('Skip this stage when…')).getByRole('textbox', { name: 'Skip this stage when…' })).toBeTruthy();

    fireEvent.click(within(gates).getByRole('button', { name: 'Add hard gate' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: /Queue PRs on enter/ }));
    await waitFor(() => expect(within(gates).getByTitle('Queue PRs on enter')).toBeTruthy());
    expect(seen.at(-1)?.on_enter).toEqual({ act: 'github.queue' });
    expect(within(step('Skip this stage when…')).getByText(/Review queues PRs to merge/)).toBeTruthy();
  });

  it('File into sets where the task is filed and keeps Linked work done beside it', async () => {
    serve();
    const seen: StageEdits[] = [];
    show(<Editor seen={seen} />);
    fireEvent.click(await within(await screen.findByRole('region', { name: 'Hard gates' })).findByRole('button', { name: 'Add hard gate' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: /File into/ }));
    await waitFor(() => expect(seen.at(-1)?.on_enter).toEqual({ file_into: 'p2' }));
    expect(seen.at(-1)?.requirements).toEqual([{ id: 'q1', kind: 'owner_done' }, { kind: 'linked_done' }]);
    const gates = step('Hard gates');
    expect(within(gates).getByTitle('File into Product')).toBeTruthy();
    expect(within(gates).getByTitle('Linked work done')).toBeTruthy();
    expect(within(gates).getByRole('combobox', { name: /File into/ })).toBeTruthy();
  });

  it('a written skip question turns off the gates it cannot sit beside', async () => {
    serve();
    show(<Editor />);
    fireEvent.change(await screen.findByRole('textbox', { name: 'Skip this stage when…' }), { target: { value: 'Only docs changed' } });
    fireEvent.click(within(step('Hard gates')).getByRole('button', { name: 'Add hard gate' }));
    const merged = await screen.findByRole('menuitem', { name: /PR merged/ });
    expect(merged.getAttribute('aria-disabled')).toBe('true');
    expect(merged.textContent).toContain('Clear Skip this stage when first');
  });

  it('Ready to leave when is the stage’s decision model check: written, cleared, and written again under its saved id', async () => {
    serve();
    const seen: StageEdits[] = [];
    const leave: StageLeave = { requirements: [{ id: 'q1', kind: 'owner_done' }, { id: 'c1', kind: 'check', settings: { rubric: 'Checks pass' } }] };
    show(<Editor seen={seen} leave={leave} />);
    const ready = (await screen.findByRole('textbox', { name: 'Ready to leave when…' })) as HTMLTextAreaElement;
    expect(ready.value).toBe('Checks pass');
    expect(within(step('Hard gates')).queryByTitle('Decision model check')).toBeNull();
    fireEvent.change(ready, { target: { value: 'Checks pass and a reviewer approved' } });
    expect(seen.at(-1)?.requirements).toEqual([{ id: 'q1', kind: 'owner_done' }, { id: 'c1', kind: 'check', settings: { rubric: 'Checks pass and a reviewer approved' } }]);
    fireEvent.change(ready, { target: { value: '' } });
    expect(seen.at(-1)?.requirements).toEqual([{ id: 'q1', kind: 'owner_done' }]);
    fireEvent.change(ready, { target: { value: 'A reviewer approved' } });
    expect(seen.at(-1)?.requirements).toEqual([{ id: 'q1', kind: 'owner_done' }, { id: 'c1', kind: 'check', settings: { rubric: 'A reviewer approved' } }]);
  });

  it('What the decision model reads is folded until opened, and says what stays in code', async () => {
    serve();
    show(<Editor />);
    const fold = await screen.findByRole('button', { name: 'What the decision model reads' });
    expect(fold.getAttribute('aria-expanded')).toBe('false');
    expect(screen.queryByText(/protected path/)).toBeNull();
    fireEvent.click(fold);
    expect(fold.getAttribute('aria-expanded')).toBe('true');
    expect(screen.getByText(/protected path/)).toBeTruthy();
    expect(screen.getByText(/never shown to it/)).toBeTruthy();
  });

  it('shows the saved skip question and the stage’s other rules on entering, apart', async () => {
    serve();
    rules([skipRule, ownRule]);
    show(<Editor />);
    const skip = await screen.findByRole('region', { name: 'Skip this stage when…' });
    expect(((await within(skip).findByRole('textbox', { name: 'Skip this stage when…' })) as HTMLTextAreaElement).value).toBe('Only docs changed');
    expect(within(skip).getByTitle('Enters Review, Block')).toBeTruthy();
    expect(within(skip).getAllByTitle(/^Enters Review/)).toHaveLength(1);
    expect(within(skip).getByRole('button', { name: 'Add rule' })).toBeTruthy();
  });

  it('reads only for one who may not change the pipeline: no typing, no gates, no test', async () => {
    serve();
    show(<StageRules pipeline="p1" stage="s2" stageName="Review" leave={{ requirements: [{ kind: 'item', condition: 'checks_pass' }] }} pipelines={PIPES} />);
    const skip = await screen.findByRole('textbox', { name: 'Skip this stage when…' });
    expect(skip.hasAttribute('disabled') || skip.getAttribute('aria-disabled') === 'true').toBe(true);
    const ready = screen.getByRole('textbox', { name: 'Ready to leave when…' });
    expect(ready.hasAttribute('disabled') || ready.getAttribute('aria-disabled') === 'true').toBe(true);
    expect(screen.queryByRole('button', { name: 'Add hard gate' })).toBeNull();
    expect(screen.queryByRole('button', { name: /^Remove / })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Test on last 5 tasks' })).toBeNull();
    expect(screen.getByTitle('Checks pass')).toBeTruthy();
  });

  it('never calls the decision model by another name in anything a person reads', async () => {
    serve((url) => (url.endsWith('/preview') ? { status: 200, body: ANSWER } : { status: 200, body: {} }));
    rules([skipRule, ownRule]);
    show(<Editor leave={{ requirements: [{ kind: 'check', settings: { rubric: 'Checks pass' } }, { kind: 'item', condition: 'pr_open' }] }} />);
    fireEvent.click(await screen.findByRole('button', { name: 'What the decision model reads' }));
    fireEvent.click(screen.getByRole('button', { name: 'Test on last 5 tasks' }));
    await screen.findByText('Fix the login page');
    fireEvent.click(within(step('Hard gates')).getByRole('button', { name: 'Add hard gate' }));
    await screen.findAllByRole('menuitem');
    const said = [
      document.body.textContent ?? '',
      ...[...document.querySelectorAll('[aria-label],[title],[placeholder]')].flatMap((el) => ['aria-label', 'title', 'placeholder'].map((a) => el.getAttribute(a) ?? '')),
    ].join('\n');
    expect(said).toContain('decision model');
    expect(said).not.toMatch(/\bjev\b|\bjav\b/i);
  });

  it('says why a skip cannot be set from the draft: first stage, a filing on enter; none for an ordinary stage', () => {
    expect(skipBlocked({ name: 'Inbox', first: true, on_enter: {}, requirements: [] })).toBe("Inbox is the pipeline's first stage: a new task would skip it as it is filed.");
    expect(skipBlocked({ name: 'Ship', first: false, on_enter: { file_into: 'p2' }, requirements: [] }, (id) => (id === 'p2' ? 'Product' : id))).toBe(
      'Ship files a task into Product when a task enters it: a skip would leave that undone.',
    );
    expect(skipBlocked({ name: 'Review', first: false, on_enter: {}, requirements: [{ kind: 'owner_done' }, { kind: 'ok' }] })).toBe('');
  });
});
