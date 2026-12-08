import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRoute, createRouter, Outlet, RouterProvider } from '@tanstack/react-router';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { ActionsRoot } from '@/actions';
import { directoryQuery, meQuery, queryClient } from '@/data';
import { Route as EditRoute } from '@/routes/tasks.$pipeline.edit';
import './actions';
import { pipelinesQuery, pipelineSettingsQuery, pipelineTasksQuery, type Pipeline, type PipelineSettingsRecord } from './queries';
import { TasksPage } from './TasksPage';
import { validateTasksSearch } from './search';

const PIPE: Pipeline = {
  id: 'eng',
  name: 'Engineering',
  owner: 'bot:ops',
  manager: 'bot:ops',
  mayChange: true,
  stages: [
    { id: 'triage', name: 'Triage', side: false, owner: 'bot:ops' },
    { id: 'review', name: 'Review', side: false, owner: 'bot:rev' },
    { id: 'release', name: 'Release', side: false, owner: 'human:maya' },
  ],
  done: { id: 'done', name: 'Done' },
  closed: { id: 'closed', name: 'Closed' },
};

const REC: PipelineSettingsRecord = {
  id: 'eng',
  name: 'Engineering',
  goal: 'Ship reviewed work',
  prefix: 'E',
  manager_id: 'bot:ops',
  settings_version: 5,
  may_change: true,
  may_choose_manager: true,
  done: { id: 'done', name: 'Done', side: false },
  closed: { id: 'closed', name: 'Closed', side: false },
  stages: [
    { id: 'triage', name: 'Triage', purpose: 'Check clarity', owner: 'bot:ops', side: false, by_hand: false, requests_move_on: false, on_enter: {}, requirements: [] },
    { id: 'review', name: 'Review', purpose: 'Check tests and security', owner: 'bot:rev', side: false, by_hand: false, requests_move_on: false, on_enter: {}, requirements: [{ id: 'req1', kind: 'check', settings: { rubric: 'PR is approved' } }] },
    { id: 'release', name: 'Release', purpose: 'Ship to users', owner: 'human:maya', side: false, by_hand: false, requests_move_on: false, on_enter: {}, requirements: [] },
  ],
};

const ACTORS = [
  { id: 'bot:ops', kind: 'agent' as const, name: 'Agent Ops', hue: 205 },
  { id: 'bot:rev', kind: 'agent' as const, name: 'Reviewer', hue: 160 },
  { id: 'human:maya', kind: 'person' as const, name: 'Maya Chen', hue: 25 },
];

type Req = { url: string; method: string; body: unknown };
let sent: Req[] = [];

function serve(handler: (url: string, method: string, body: unknown) => { status: number; body: unknown } | undefined = () => undefined) {
  vi.stubGlobal('fetch', async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = typeof input === 'string' ? input : input.toString();
    const method = (init?.method ?? 'GET').toUpperCase();
    const body = typeof init?.body === 'string' ? JSON.parse(init.body) : undefined;
    if (method !== 'GET') sent.push({ url, method, body });
    const custom = handler(url, method, body);
    const out =
      custom ??
      (url === '/api/v2/pipelines' && method === 'GET'
        ? { status: 200, body: { pipelines: [REC] } }
        : url === '/api/v2/pipelines/eng' && method === 'GET'
          ? { status: 200, body: { pipeline: REC } }
        : url.startsWith('/api/v2/tasks?')
          ? { status: 200, body: { tasks: [], cursor: 'c1', counts: { total: 0, stage: {} } } }
          : url.startsWith('/api/v2/monitors?on=stage')
            ? {
                status: 200,
                body: {
                  on: 'stage:review',
                  truncated: false,
                  groups: [
                    {
                      level: 'stage',
                      monitors: [
                        {
                          id: 'm_rev',
                          name: 'Waiting on reviewer',
                          status: 'active',
                          revision: 1,
                          pipeline_id: 'eng',
                          stages: ['review'],
                          target_id: '',
                          timer: { kind: 'quiet', hours: 4 },
                          cond: {},
                          then: 'monitor',
                          ask: 'Is the PR waiting on a reviewer?',
                          do: 'wake_owner',
                          reason: '',
                          cost: 'decision_model',
                          on_kind: 'stage',
                          can_edit: true,
                        },
                      ],
                    },
                    {
                      level: 'pipeline',
                      monitors: [
                        {
                          id: 'm_stuck',
                          name: 'Stuck check',
                          status: 'active',
                          revision: 1,
                          pipeline_id: 'eng',
                          stages: [],
                          target_id: '',
                          timer: { kind: 'quiet', hours: 2 },
                          cond: {},
                          then: 'monitor',
                          ask: 'Has it stalled?',
                          do: 'wake_owner',
                          reason: '',
                          cost: 'decision_model',
                          on_kind: 'pipeline',
                          can_edit: true,
                        },
                      ],
                    },
                  ],
                },
              }
            : url.startsWith('/api/v2/monitors?on=pipeline')
              ? {
                  status: 200,
                  body: {
                    on: 'pipeline:eng',
                    truncated: false,
                    groups: [
                      {
                        level: 'pipeline',
                        monitors: [
                          {
                            id: 'm_stuck',
                            name: 'Stuck check',
                            status: 'active',
                            revision: 1,
                            pipeline_id: 'eng',
                            stages: [],
                            target_id: '',
                            timer: { kind: 'quiet', hours: 2 },
                            cond: {},
                            then: 'monitor',
                            ask: 'Has it stalled?',
                            do: 'wake_owner',
                            reason: '',
                            cost: 'decision_model',
                            on_kind: 'pipeline',
                            can_edit: true,
                          },
                        ],
                      },
                    ],
                  },
                }
              : url.startsWith('/api/v2/pipelines/eng/notes')
                ? {
                    status: 200,
                    body: {
                      notes: [
                        { id: 'n1', stage_id: null, note: 'Check billing twice', why: 'Billing rule', since: '2026-11-01', evidence: '', guard: '', state: 'active', revision: 1, created_by: 'human:maya', changes: [] },
                        { id: 'n2', stage_id: null, note: 'Flag PCI diffs', why: 'Compliance', since: '2026-11-02', evidence: '', guard: '', state: 'proposed', revision: 1, created_by: 'bot:ops', changes: [] },
                      ],
                      stages: [
                        {
                          id: 'review',
                          name: 'Review',
                          notes: [
                            { id: 'sn1', stage_id: 'review', note: 'Verify migrations are reversible', why: 'Zero downtime', since: '2026-11-03', evidence: '', guard: '', state: 'active', revision: 1, created_by: 'human:maya', changes: [] },
                          ],
                        },
                      ],
                    },
                  }
                : url.startsWith('/api/v2/stage-rules')
                  ? { status: 200, body: { items: [], built_in: [], may_add: true } }
                  : url.startsWith('/api/v2/needs-you')
                    ? { status: 200, body: { count: 0, items: [] } }
                    : { status: 200, body: {} });
    return new Response(JSON.stringify(out.body), { status: out.status, headers: { 'Content-Type': 'application/json' } });
  });
}

async function showAt(initial: string) {
  // The board's tasks, read before the page draws: the page waits on them, and React holds back what shows once a
  // wait ends for 300ms after its fallback.
  await queryClient.prefetchQuery(pipelineTasksQuery('eng', {}));
  const root = createRootRoute({
    component: () => (
      <>
        <ActionsRoot dot={() => null} fold={() => undefined} />
        <Outlet />
      </>
    ),
  });
  const pipeRoute = createRoute({
    getParentRoute: () => root,
    path: '/tasks/$pipeline',
    validateSearch: validateTasksSearch,
    component: function Page() {
      const { pipeline } = pipeRoute.useParams();
      const search = pipeRoute.useSearch();
      return <TasksPage pipeline={pipeline} search={search} />;
    },
  });
  const router = createRouter({
    routeTree: root.addChildren([pipeRoute]),
    history: createMemoryHistory({ initialEntries: [initial] }),
  });
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  return router;
}

/** Open a block's "+" and pick `item` from its menu. */
async function plus(panel: HTMLElement, block: string, item: RegExp) {
  fireEvent.click(within(panel).getByRole('button', { name: `Add to ${block}` }));
  fireEvent.click(await screen.findByRole('menuitem', { name: item }));
}

/** A When stuck line by its "After …" words. */
const stuckLine = (text: string) => (_: string, el: Element | null) => !!el?.classList.contains('sp-ln-when') && el.textContent === text;

/** Choose `label` in the open list of the `box` select. */
async function choose(panel: HTMLElement, box: string, label: string) {
  const option = await screen.findByRole('option', { name: label });
  fireEvent.pointerDown(option, { pointerType: 'mouse' });
  fireEvent.click(option);
  await waitFor(() => expect(within(panel).getByRole('combobox', { name: box }).textContent).toBe(label));
}

beforeAll(() => {
  queryClient.setDefaultOptions({ queries: { ...queryClient.getDefaultOptions().queries, retry: false } });
});

beforeEach(() => {
  sent = [];
  queryClient.clear();
  queryClient.setQueryData(pipelinesQuery.queryKey, [PIPE]);
  queryClient.setQueryData(meQuery.queryKey, { id: 'human:maya', role: 'owner', email: 'maya@acme.example', slug: 'maya' });
  queryClient.setQueryData(directoryQuery.queryKey, {
    actors: ACTORS,
    byId: Object.fromEntries(ACTORS.map((a) => [a.id, a])),
  });
  queryClient.setQueryData(['flow'], { count: 0, items: [], task_ids: [] });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  queryClient.clear();
});

describe('Inline Edit stage SidePanel', () => {
  it('opens inline over TasksPage: Share goal, Skip if, When stuck, Move on when and Try on recent tasks', async () => {
    serve((url, method) => {
      if (url === '/api/v2/pipelines/eng/stages/review/preview' && method === 'POST') {
        return {
          status: 200,
          body: {
            pipeline_id: 'eng',
            stage_id: 'review',
            items: [
              {
                task_id: 't1',
                title: 'Docs update',
                status: 'open',
                current_stage_id: 'triage',
                gates_met: null,
                skip_result: 'skips',
                skip_reason: 'Only docs changed',
                veto_reason: null,
                previous_skip_result: 'runs',
                exit_result: null,
                exit_reason: null,
                failed_parts: [],
                previous_exit_result: null,
                watch_results: [
                  { rule_id: 'm_rev', name: 'Waiting on reviewer', do: 'wake_owner', result: 'fires', reason: 'Quiet 5h', free: false },
                ],
              },
              {
                task_id: 't2',
                title: 'Payment webhook retry',
                status: 'open',
                current_stage_id: 'review',
                gates_met: true,
                skip_result: 'runs',
                skip_reason: 'Touches payments/',
                veto_reason: null,
                previous_skip_result: null,
                exit_result: 'ready',
                exit_reason: 'PR approved',
                failed_parts: [],
                previous_exit_result: 'not_yet',
                watch_results: [],
              },
            ],
            open_impact: {
              open_tasks_in_stage: 1,
              could_leave_now: 1,
              open_tasks_before_stage: 1,
              could_skip_now: 1,
              evaluated: { tasks: 2, skips: 1, runs: 1, vetoed: 0, ready: 1, not_yet: 0 },
            },
            truncated_or_capped: false,
            notices: [],
          },
        };
      }
      return undefined;
    });

    await showAt('/tasks/eng?panel=stage:review');
    const panel = await screen.findByRole('complementary', { name: 'Edit stage Review' });

    // The stage's purpose is the Share goal box at the top of When a task arrives
    const instr = (await within(panel).findByRole('textbox', { name: 'Share goal' })) as HTMLTextAreaElement;
    expect(instr.value).toBe('Check tests and security');
    expect(instr.getAttribute('placeholder')).toBe('What this stage is for and what the agent should know.');
    expect(instr.closest('section')?.getAttribute('aria-label')).toBe('When a task arrives');
    expect(within(panel).queryByRole('heading', { name: 'Goal' })).toBeNull();

    // No Limit or Max snoozes on stage
    expect(within(panel).queryByLabelText('Limit')).toBeNull();
    expect(within(panel).queryByLabelText('Max snoozes')).toBeNull();

    // When stuck: the stage's own lines, its question in its edit view; a line on the whole pipeline is not listed here
    const stuck = within(panel).getByRole('region', { name: 'When stuck' });
    expect(await within(stuck).findByText(stuckLine('After 4 h quiet'))).toBeTruthy();
    expect(within(stuck).queryByText(stuckLine('After 2 h quiet'))).toBeNull();
    expect(within(stuck).queryByText('Is the PR waiting on a reviewer?')).toBeNull();
    expect(within(stuck).queryByText('Has it stalled?')).toBeNull();
    expect(within(panel).queryByText('Verify migrations are reversible')).toBeNull();
    fireEvent.click(within(stuck).getByRole('button', { name: 'Edit After 4 h quiet' }));
    expect((within(stuck).getByRole('textbox', { name: 'Only if' }) as HTMLTextAreaElement).value).toBe('Is the PR waiting on a reviewer?');
    fireEvent.click(within(stuck).getByRole('button', { name: 'Done' }));

    // No pill names where a task goes next, anywhere in the panel
    expect(panel.querySelector('.sp-to')).toBeNull();
    expect(within(panel).queryByRole('combobox', { name: /Skipping/ })).toBeNull();

    // Skip if… from When a task arrives opens its text in place; blank, it holds Save back
    expect(within(panel).queryByRole('textbox', { name: 'Skip if' })).toBeNull();
    await plus(panel, 'When a task arrives', /^Skip if…/);
    const skipBox = await within(panel).findByRole('textbox', { name: 'Skip if' });
    expect((within(panel).getByRole('button', { name: 'Save' }) as HTMLButtonElement).disabled).toBe(true);
    expect(within(panel).getByText('Say when a task can skip')).toBeTruthy();
    fireEvent.change(skipBox, { target: { value: 'Only docs changed' } });
    expect((within(panel).getByRole('button', { name: 'Save' }) as HTMLButtonElement).disabled).toBe(false);
    fireEvent.click(within(panel).getByRole('button', { name: 'Done' }));
    expect(within(panel).queryByRole('textbox', { name: 'Skip if' })).toBeNull();
    expect(panel.querySelector('[data-target="skip:review"]')?.textContent).toBe('Skip if Only docs changed');

    // Try on recent tasks sends Skip + When stuck + Leave on the same 5-task sample
    fireEvent.click(within(panel).getByRole('button', { name: 'Try on recent tasks' }));
    expect(await within(panel).findByText('Docs update')).toBeTruthy();
    expect(within(panel).getByText('Skips → Release')).toBeTruthy();
    expect(within(panel).getByText('Would wake Reviewer')).toBeTruthy();
    expect(within(panel).getByText('Leaves → Release')).toBeTruthy();

    const previewReq = sent.find((r) => r.url === '/api/v2/pipelines/eng/stages/review/preview');
    expect(previewReq?.body).toMatchObject({
      skip_rule: { question: 'Only docs changed' },
      check_rubric: 'PR is approved',
      limit: 5,
    });
    // The pipeline's line still acts on the stage, so the preview asks it as well.
    expect((previewReq?.body as { watch_rules: unknown[] }).watch_rules.length).toBe(2);

    // Edit opens the words again; Remove takes the line away
    fireEvent.click(within(panel).getByRole('button', { name: 'Edit Skip if' }));
    expect(((await within(panel).findByRole('textbox', { name: 'Skip if' })) as HTMLTextAreaElement).value).toBe('Only docs changed');
    fireEvent.click(within(panel).getByRole('button', { name: 'Done' }));
    fireEvent.click(within(panel).getByRole('button', { name: 'Remove Skip if' }));
    expect(panel.querySelector('[data-target="skip:review"]')).toBeNull();

    // Always skip takes the stage off the main flow: one line, its sentence on hover, and the exit goes back
    await plus(panel, 'When a task arrives', /^Always skip/);
    const always = within(panel).getByText('Always skip').closest('.sp-ln')!;
    expect(always.getAttribute('title')).toBe('Tasks only come here by hand and go back where they came from.');
    expect(within(panel).queryByText('Tasks only come here by hand and go back where they came from.')).toBeNull();
    expect(within(panel).getByRole('heading', { name: 'Goes back when' })).toBeTruthy();
  });

  it('Always skip saves the stage as a side stage, and Stage 1 offers no skipping', async () => {
    serve((url, method, body) => (url === '/api/v2/pipelines/eng' && method === 'POST' ? { status: 200, body: { pipeline: { ...REC, settings_version: 6, ...(body as object) } } } : undefined));
    await showAt('/tasks/eng?panel=stage:review');
    const panel = await screen.findByRole('complementary', { name: 'Edit stage Review' });
    await within(panel).findByRole('textbox', { name: 'Share goal' });
    await plus(panel, 'When a task arrives', /^Always skip/);
    fireEvent.click(within(panel).getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(sent.filter((r) => r.url === '/api/v2/pipelines/eng' && r.method === 'POST')).toHaveLength(1));
    const saved = (sent.find((r) => r.method === 'POST')!.body as { stages: Array<{ id: string; side: boolean }> }).stages;
    expect(saved.find((s) => s.id === 'review')?.side).toBe(true);

    cleanup();
    await showAt('/tasks/eng?panel=stage:triage');
    const first = await screen.findByRole('complementary', { name: 'Edit stage Triage' });
    await within(first).findByRole('textbox', { name: 'Share goal' });
    fireEvent.click(within(first).getByRole('button', { name: 'Add to When a task arrives' }));
    expect(await screen.findByRole('menuitem', { name: /^Queue PRs/ })).toBeTruthy();
    expect(screen.queryByRole('menuitem', { name: /^Skip if/ })).toBeNull();
    expect(screen.queryByRole('menuitem', { name: /^Always skip/ })).toBeNull();
  });

  it('shows each line with its pencil and × in view, the built-in No merge conflict locked, and When stuck + opening a line in edit', async () => {
    const queued: PipelineSettingsRecord = {
      ...REC,
      stages: REC.stages.map((s) =>
        s.id === 'release'
          ? { ...s, on_enter: { act: 'github.queue' } }
          : s.id === 'review'
            ? { ...s, requirements: [...s.requirements, { id: 'req9', kind: 'item', source: 'github', condition: 'pr_merged' }] }
            : s,
      ),
    };
    serve((url, method) => (url === '/api/v2/pipelines/eng' && method === 'GET' ? { status: 200, body: { pipeline: queued } } : undefined));
    await showAt('/tasks/eng?panel=stage:review');
    const panel = await screen.findByRole('complementary', { name: 'Edit stage Review' });
    const stuck = within(panel).getByRole('region', { name: 'When stuck' });
    await within(stuck).findByText(stuckLine('After 4 h quiet'));
    // No hover needed: the tools are in the line from the start
    expect(within(stuck).getByRole('button', { name: 'Edit After 4 h quiet' })).toBeTruthy();
    expect(within(stuck).getByRole('button', { name: 'Remove After 4 h quiet' })).toBeTruthy();

    const exit = within(panel).getByRole('region', { name: 'Move on when' });
    const merged = within(exit).getByText('PR merged').closest('.sp-ln')!;
    expect(merged.textContent).toBe('and PR merged');
    const conflict = within(exit).getByText('No merge conflict').closest('.sp-ln')!;
    expect(within(conflict as HTMLElement).getByRole('img', { name: 'No merge conflict is locked' })).toBeTruthy();
    expect(within(conflict as HTMLElement).queryByRole('button')).toBeNull();
    expect(within(panel).queryByText(/Add gate/)).toBeNull();

    // A requirement's × takes its line away
    fireEvent.click(within(exit).getByRole('button', { name: 'Remove PR merged' }));
    await waitFor(() => expect(within(exit).queryByText('PR merged')).toBeNull());

    // + on When stuck adds a line already open in edit, labelled After / Only if / Do
    fireEvent.click(within(stuck).getByRole('button', { name: 'Add to When stuck' }));
    const edit = stuck.querySelector('[data-target^="rule-edit:"]') as HTMLElement;
    expect([...edit.querySelectorAll('.sp-ml-lab')].map((l) => l.textContent)).toEqual(['After', 'Only if', 'Do']);
    expect(within(edit).getByRole('button', { name: 'Remove' })).toBeTruthy();
    expect(within(edit).getByRole('button', { name: 'Done' })).toBeTruthy();
    expect(within(stuck).queryByText('None')).toBeNull();
  });

  it('lists conditions under Move on when, says whom Human approval asks, and keeps what a task gets on arrival apart', async () => {
    const extra: PipelineSettingsRecord = {
      ...REC,
      stages: REC.stages.map((s) =>
        s.id === 'review'
          ? {
              ...s,
              by_hand: true,
              requirements: [
                { id: 'req1', kind: 'check', settings: { rubric: 'PR is approved' } },
                { id: 'req2', kind: 'check', settings: { rubric: 'Docs updated' } },
              ],
            }
          : s,
      ),
    };
    serve((url, method) => (url === '/api/v2/pipelines/eng' && method === 'GET' ? { status: 200, body: { pipeline: extra } } : undefined));
    await showAt('/tasks/eng?panel=stage:review');
    const panel = await screen.findByRole('complementary', { name: 'Edit stage Review' });
    expect(await within(panel).findByText('Moves on by hand')).toBeTruthy();
    expect(within(panel).queryByText('OK from anyone')).toBeNull();
    // A check that did not fit the one text is shown to fold in, with no box of its own
    expect(within(panel).getByText(/One more check did not fit in this text: Docs updated/)).toBeTruthy();
    expect(within(panel).queryByRole('textbox', { name: /Another check/ })).toBeNull();

    // Move on when's + holds conditions only; Review's owner is a bot, so Human approval asks whoever the task falls to
    fireEvent.click(panel.querySelector('[data-target="gate:review:add"]')!);
    const approval = await screen.findByRole('menuitem', { name: /^Human approval/ });
    expect(screen.getByRole('menuitem', { name: /^PR merged/ })).toBeTruthy();
    expect(screen.getByRole('menuitem', { name: /^In a release/ })).toBeTruthy();
    expect(screen.queryByRole('menuitem', { name: /Queue PRs|File into|Skip if/ })).toBeNull();
    expect(within(approval).getByText('Asks the person this task falls to')).toBeTruthy();
    fireEvent.click(approval);
    const line = (await within(panel).findByText('Human approval')).closest('.sp-ln')!;
    expect(line.getAttribute('title')).toBe('Asks the person this task falls to');
    expect(within(line as HTMLElement).getByRole('button', { name: 'Remove Human approval' })).toBeTruthy();
    fireEvent.click(panel.querySelector('[data-target="gate:review:add"]')!);
    const again = await screen.findByRole('menuitem', { name: /^Human approval/ });
    expect(again.getAttribute('aria-disabled')).toBe('true');
    expect(within(again).getByText('Already on this stage')).toBeTruthy();
    fireEvent.keyDown(screen.getByRole('menu'), { key: 'Escape' });
    await waitFor(() => expect(screen.queryByRole('menuitem', { name: /^Human approval/ })).toBeNull());
    fireEvent.click(within(panel).getByRole('button', { name: 'Remove Human approval' }));
    await waitFor(() => expect(within(panel).queryByText('Human approval')).toBeNull());

    // What a task gets on arrival is one action, from When a task arrives's +
    await plus(panel, 'When a task arrives', /^Queue PRs/);
    expect(await within(panel).findByText('Queue PRs')).toBeTruthy();
    fireEvent.click(panel.querySelector('[data-target="arrive:review:add"]')!);
    const skipIf = await screen.findByRole('menuitem', { name: /^Skip if/ });
    expect(skipIf.getAttribute('aria-disabled')).toBe('true');
    expect(within(skipIf).getByText('Review queues PRs to merge when a task enters it: a skip would leave that undone.')).toBeTruthy();
    expect(within(screen.getByRole('menuitem', { name: /^File into/ })).getByText('Remove Queue PRs first')).toBeTruthy();
    fireEvent.keyDown(screen.getByRole('menu'), { key: 'Escape' });
    await waitFor(() => expect(screen.queryByRole('menuitem', { name: /^Skip if/ })).toBeNull());

    // A side stage takes no action, so the one set stays in view with its remove until it goes
    await plus(panel, 'When a task arrives', /^Always skip/);
    expect(within(panel).getByText('Queue PRs')).toBeTruthy();
    fireEvent.click(within(panel).getByRole('button', { name: 'Remove Queue PRs' }));
    await waitFor(() => expect(within(panel).queryByText('Queue PRs')).toBeNull());
  });

  it('With a Skip if set, an arrival action asks for it to go first', async () => {
    serve((url) =>
      url.startsWith('/api/v2/stage-rules')
        ? { status: 200, body: { items: [{ id: 'sr_rev', pipeline_id: 'eng', stages: ['review'], then: 'skip', jev: 'Docs only', revision: 1, status: 'active' }], built_in: [], may_add: true } }
        : undefined,
    );
    await showAt('/tasks/eng?panel=stage:review');
    const panel = await screen.findByRole('complementary', { name: 'Edit stage Review' });
    await waitFor(() => expect(panel.querySelector('[data-target="skip:review"]')?.textContent).toBe('Skip if Docs only'));
    fireEvent.click(panel.querySelector('[data-target="arrive:review:add"]')!);
    const queue = await screen.findByRole('menuitem', { name: /^Queue PRs/ });
    expect(queue.getAttribute('aria-disabled')).toBe('true');
    expect(within(queue).getByText('Remove Skip if first')).toBeTruthy();
    expect(screen.getByRole('menuitem', { name: /^Skip if/ }).getAttribute('aria-disabled')).toBe('true');
  });

  it('Worked by offers the assignee, a group, Manager assigns and each teammate; a group picks from agents only', async () => {
    serve((url, method, body) => (url === '/api/v2/pipelines/eng' && method === 'POST' ? { status: 200, body: { pipeline: { ...REC, settings_version: 6, ...(body as object) } } } : undefined));
    await showAt('/tasks/eng?panel=stage:triage');
    const panel = await screen.findByRole('complementary', { name: 'Edit stage Triage' });
    await within(panel).findByRole('textbox', { name: 'Share goal' });
    expect(within(panel).queryByRole('combobox', { name: 'Owner' })).toBeNull();
    fireEvent.click(within(panel).getByRole('combobox', { name: 'Worked by' }));
    const options = (await screen.findAllByRole('option')).map((o) => o.textContent);
    expect(options).toEqual(["The task's assignee", 'A group', 'Manager assigns', 'Agent Ops', 'Reviewer', 'Maya Chen']);
    await choose(panel, 'Worked by', 'A group');
    const group = within(panel).getByRole('group', { name: "The group's agents" });
    expect(within(group).getAllByRole('checkbox').map((b) => b.closest('label')?.textContent)).toEqual(['Agent Ops', 'Reviewer']);
    fireEvent.click(within(group).getAllByRole('checkbox')[1]!);
    await waitFor(() => expect(within(group).getAllByRole('checkbox')[1]!.getAttribute('aria-checked')).toBe('true'));
    fireEvent.click(within(panel).getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(sent.filter((r) => r.url === '/api/v2/pipelines/eng' && r.method === 'POST')).toHaveLength(1));
    const saved = (sent.find((r) => r.method === 'POST')!.body as { stages: Array<{ id: string; owner: string | null; pick?: { bots: string[] } }> }).stages;
    expect(saved.find((s) => s.id === 'triage')).toMatchObject({ owner: 'pick', pick: { bots: ['bot:rev'] } });
  });

  it('names the person a Human approval asks when the stage is a person’s', async () => {
    serve();
    await showAt('/tasks/eng?panel=stage:release');
    const panel = await screen.findByRole('complementary', { name: 'Edit stage Release' });
    await within(panel).findByRole('textbox', { name: 'Share goal' });
    fireEvent.click(panel.querySelector('[data-target="gate:release:add"]')!);
    expect(await screen.findByText('Asks Maya Chen in Needs you')).toBeTruthy();
  });

  it('disables Skip if… on a stage a gate keeps from being skipped, and a kept Skip if shows off with its remove', async () => {
    const queued: PipelineSettingsRecord = {
      ...REC,
      stages: REC.stages.map((s) => (s.id === 'review' ? { ...s, on_enter: { act: 'github.queue' } } : s)),
    };
    serve((url, method) => {
      if (url === '/api/v2/pipelines/eng' && method === 'GET') return { status: 200, body: { pipeline: queued } };
      if (url.startsWith('/api/v2/stage-rules'))
        return { status: 200, body: { items: [{ id: 'sr_rev', pipeline_id: 'eng', stages: ['review'], then: 'skip', jev: 'Docs only', revision: 1, status: 'active' }], built_in: [], may_add: true } };
      return undefined;
    });
    await showAt('/tasks/eng?panel=stage:review');
    const panel = await screen.findByRole('complementary', { name: 'Edit stage Review' });
    const why = 'Review queues PRs to merge when a task enters it: a skip would leave that undone.';
    expect((await within(panel).findByText(why)).getAttribute('data-target')).toBe('skip:review:locked');
    fireEvent.click(panel.querySelector('[data-target="arrive:review:add"]')!);
    const skipIf = await screen.findByRole('menuitem', { name: /^Skip if/ });
    expect(skipIf.getAttribute('aria-disabled')).toBe('true');
    expect(within(skipIf).getByText(why)).toBeTruthy();
    expect(screen.getByRole('menuitem', { name: /^Always skip/ }).getAttribute('aria-disabled')).not.toBe('true');
    fireEvent.keyDown(screen.getByRole('menu'), { key: 'Escape' });
    await waitFor(() => expect(screen.queryByRole('menu')).toBeNull());
    fireEvent.click(panel.querySelector('[data-target="skip:review:clear"]')!);
    await waitFor(() => expect(within(panel).queryByText(why)).toBeNull());
    expect(within(panel).queryByText('Docs only')).toBeNull();
  });

  it('removing Always skip retires a Skip if stored on the side stage, as Never skip did', async () => {
    const side: PipelineSettingsRecord = { ...REC, stages: REC.stages.map((s) => (s.id === 'review' ? { ...s, side: true } : s)) };
    serve((url, method, body) => {
      if (url === '/api/v2/pipelines/eng' && method === 'GET') return { status: 200, body: { pipeline: side } };
      if (url === '/api/v2/pipelines/eng' && method === 'POST') return { status: 200, body: { pipeline: { ...side, settings_version: 6, ...(body as object) } } };
      if (url.startsWith('/api/v2/stage-rules'))
        return { status: 200, body: { items: [{ id: 'sr_rev', pipeline_id: 'eng', stages: ['review'], then: 'skip', jev: 'Docs only', revision: 2, status: 'active' }], built_in: [], may_add: true } };
      return undefined;
    });
    await showAt('/tasks/eng?panel=stage:review');
    const panel = await screen.findByRole('complementary', { name: 'Edit stage Review' });
    fireEvent.click(await within(panel).findByRole('button', { name: 'Remove Always skip' }));
    expect(panel.querySelector('[data-target="skip:review"]')).toBeNull();
    fireEvent.click(within(panel).getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(sent.filter((r) => r.url === '/api/v2/pipelines/eng' && r.method === 'POST')).toHaveLength(1));
    const stages = (sent.find((r) => r.method === 'POST')!.body as { stages: Array<{ id: string; side: boolean; skip_rule?: unknown }> }).stages;
    expect(stages.find((s) => s.id === 'review')).toMatchObject({ side: false, skip_rule: { question: '', rule_id: 'sr_rev', revision: 2 } });
  });

  it('a removed Skip if stays gone when Queue PRs is added after it', async () => {
    serve((url) =>
      url.startsWith('/api/v2/stage-rules')
        ? { status: 200, body: { items: [{ id: 'sr_rev', pipeline_id: 'eng', stages: ['review'], then: 'skip', jev: 'Docs only', revision: 1, status: 'active' }], built_in: [], may_add: true } }
        : undefined,
    );
    await showAt('/tasks/eng?panel=stage:review');
    const panel = await screen.findByRole('complementary', { name: 'Edit stage Review' });
    fireEvent.click(await within(panel).findByRole('button', { name: 'Remove Skip if' }));
    await plus(panel, 'When a task arrives', /^Queue PRs/);
    expect(await within(panel).findByText('Queue PRs')).toBeTruthy();
    expect(within(panel).queryByText('Docs only')).toBeNull();
    expect(within(panel).queryByRole('button', { name: 'Remove Skip if' })).toBeNull();
    expect(panel.querySelector('[data-target="skip:review:locked"]')).toBeNull();
  });

  it('File into: the pencil moves focus to the picker, and a choice gives it back to the pencil', async () => {
    const filed: PipelineSettingsRecord = { ...REC, stages: REC.stages.map((s) => (s.id === 'review' ? { ...s, on_enter: { file_into: 'ops' } } : s)) };
    queryClient.setQueryData(pipelinesQuery.queryKey, [PIPE, { ...PIPE, id: 'ops', name: 'Operations' }, { ...PIPE, id: 'sales', name: 'Sales' }]);
    serve((url, method) => (url === '/api/v2/pipelines/eng' && method === 'GET' ? { status: 200, body: { pipeline: filed } } : undefined));
    await showAt('/tasks/eng?panel=stage:review');
    const panel = await screen.findByRole('complementary', { name: 'Edit stage Review' });
    fireEvent.click(await within(panel).findByRole('button', { name: 'Edit File into Operations' }));
    const picker = await within(panel).findByRole('combobox', { name: 'File into' });
    await waitFor(() => expect(document.activeElement).toBe(picker));
    fireEvent.click(picker);
    const option = await screen.findByRole('option', { name: 'Sales' });
    fireEvent.pointerDown(option, { pointerType: 'mouse' });
    fireEvent.click(option);
    const pencil = await within(panel).findByRole('button', { name: 'Edit File into Sales' });
    await waitFor(() => expect(document.activeElement).toBe(pencil));
  });

  it('keeps a Skip if on the last stage when something else is saved', async () => {
    serve((url, method) => {
      if (url.startsWith('/api/v2/stage-rules')) {
        return {
          status: 200,
          body: {
            items: [
              {
                id: 'sr_last',
                pipeline_id: 'eng',
                stages: ['release'],
                then: 'skip',
                jev: 'Hotfix already rolled out',
                revision: 3,
                status: 'active',
              },
            ],
            built_in: [],
            may_add: true,
          },
        };
      }
      if (url === '/api/v2/pipelines/eng' && method === 'POST') {
        return { status: 200, body: { pipeline: { ...REC, settings_version: 6 } } };
      }
      return undefined;
    });
    await showAt('/tasks/eng?panel=stage:release');
    const lastPanel = await screen.findByRole('complementary', { name: 'Edit stage Release' });
    await waitFor(() => expect(lastPanel.querySelector('[data-target="skip:release"]')?.textContent).toBe('Skip if Hotfix already rolled out'));
    expect(within(lastPanel).getByRole('heading', { name: 'Done when' })).toBeTruthy();

    // Editing an unrelated field on the last stage must NOT silently retire its Skip if
    const instr = within(lastPanel).getByRole('textbox', { name: 'Share goal' });
    fireEvent.change(instr, { target: { value: 'Ship cleanly to users' } });
    fireEvent.click(within(lastPanel).getByRole('button', { name: 'Save' }));
    await waitFor(() => {
      const saveReq = sent.find((r) => r.url === '/api/v2/pipelines/eng' && r.method === 'POST');
      expect(saveReq).toBeTruthy();
      const stages = (saveReq!.body as { stages: Array<{ id: string; purpose: string; skip_rule?: unknown }> }).stages;
      const rel = stages.find((s) => s.id === 'release');
      expect(rel?.purpose).toBe('Ship cleanly to users');
      expect(rel?.skip_rule).toBeUndefined();
    });
  });

  it('Stage Save mine preserves a teammate’s newly added on_enter action and Load theirs discards local edits', async () => {
    let postCount = 0;
    const theirsRec: PipelineSettingsRecord = {
      ...REC,
      settings_version: 6,
      stages: REC.stages.map((s) => (s.id === 'review' ? { ...s, on_enter: { act: 'github.queue' } } : s)),
    };
    serve((url, method) => {
      if (url === '/api/v2/pipelines/eng' && method === 'POST') {
        postCount += 1;
        if (postCount === 1) {
          return { status: 409, body: { error: { code: 'task_changed', detail: 'Changed' } } };
        }
        return { status: 200, body: { pipeline: { ...theirsRec, settings_version: 7 } } };
      }
      if (url === '/api/v2/pipelines/eng' && method === 'GET' && postCount >= 1) {
        return { status: 200, body: { pipeline: theirsRec } };
      }
      return undefined;
    });

    await showAt('/tasks/eng?panel=stage:review');
    const panel = await screen.findByRole('complementary', { name: 'Edit stage Review' });
    await within(panel).findByRole('textbox', { name: 'Share goal' });

    // Edit only the Goal while teammate concurrently added on_enter: { act: 'github.queue' }
    fireEvent.change(within(panel).getByRole('textbox', { name: 'Share goal' }), { target: { value: 'Check tests thoroughly' } });
    fireEvent.click(within(panel).getByRole('button', { name: 'Save' }));

    expect(await within(panel).findByRole('button', { name: 'Save mine' })).toBeTruthy();
    fireEvent.click(within(panel).getByRole('button', { name: 'Save mine' }));

    await waitFor(() => expect(sent.filter((r) => r.url === '/api/v2/pipelines/eng' && r.method === 'POST')).toHaveLength(2));
    const retryBody = sent.filter((r) => r.url === '/api/v2/pipelines/eng' && r.method === 'POST')[1]!.body as {
      settings_version: number;
      stages: Array<{ id: string; purpose: string; on_enter?: Record<string, unknown> }>;
    };
    expect(retryBody.settings_version).toBe(6);
    const rev = retryBody.stages.find((s) => s.id === 'review')!;
    expect(rev.purpose).toBe('Check tests thoroughly');
    // Crucial: must preserve teammate's newly added on_enter instead of overwriting with stale {}
    expect(rev.on_enter).toEqual({ act: 'github.queue' });

    // Verify Load theirs discards local draft and reloads server values
    postCount = 0;
    cleanup();
    await showAt('/tasks/eng?panel=stage:review');
    const panel2 = await screen.findByRole('complementary', { name: 'Edit stage Review' });
    const instr2 = (await within(panel2).findByRole('textbox', { name: 'Share goal' })) as HTMLTextAreaElement;
    fireEvent.change(instr2, { target: { value: 'Will be discarded' } });
    fireEvent.click(within(panel2).getByRole('button', { name: 'Save' }));
    fireEvent.click(await within(panel2).findByRole('button', { name: 'Load theirs' }));
    await waitFor(() => expect((within(panel2).getByRole('textbox', { name: 'Share goal' }) as HTMLTextAreaElement).value).toBe('Check tests and security'));
  });

  it('recovers from 409 rule_changed by refetching stage rules and keeping the user’s skip draft', async () => {
    let postCount = 0;
    let rulesFetch = 0;
    serve((url, method) => {
      if (url.startsWith('/api/v2/stage-rules')) {
        rulesFetch += 1;
        return {
          status: 200,
          body: {
            items: [
              {
                id: 'sr_rev',
                pipeline_id: 'eng',
                stages: ['review'],
                then: 'skip',
                jev: rulesFetch === 1 ? 'Old question' : 'Teammate question',
                revision: rulesFetch === 1 ? 1 : 2,
                status: 'active',
              },
            ],
            built_in: [],
            may_add: true,
          },
        };
      }
      if (url === '/api/v2/pipelines/eng' && method === 'POST') {
        postCount += 1;
        if (postCount === 1) {
          return { status: 409, body: { error: { code: 'rule_changed', detail: 'Skip rule changed' } } };
        }
        return { status: 200, body: { pipeline: { ...REC, settings_version: 6 } } };
      }
      return undefined;
    });

    await showAt('/tasks/eng?panel=stage:review');
    const panel = await screen.findByRole('complementary', { name: 'Edit stage Review' });
    fireEvent.click(await within(panel).findByRole('button', { name: 'Edit Skip if' }));
    const skipBox = (await within(panel).findByRole('textbox', { name: 'Skip if' })) as HTMLTextAreaElement;
    expect(skipBox.value).toBe('Old question');

    fireEvent.change(skipBox, { target: { value: 'My updated skip rule' } });
    fireEvent.click(within(panel).getByRole('button', { name: 'Save' }));

    expect(await within(panel).findByText(/Someone changed Skip if/i)).toBeTruthy();
    // User's skip draft is preserved
    expect((within(panel).getByRole('textbox', { name: 'Skip if' }) as HTMLTextAreaElement).value).toBe('My updated skip rule');

    // Second Save sends updated revision 2
    fireEvent.click(within(panel).getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(sent.filter((r) => r.url === '/api/v2/pipelines/eng' && r.method === 'POST')).toHaveLength(2));
    const retryStages = (sent.filter((r) => r.url === '/api/v2/pipelines/eng' && r.method === 'POST')[1]!.body as {
      stages: Array<{ id: string; skip_rule?: { question: string; rule_id?: string; revision?: number } }>;
    }).stages;
    expect(retryStages.find((s) => s.id === 'review')?.skip_rule).toEqual({
      question: 'My updated skip rule',
      rule_id: 'sr_rev',
      revision: 2,
    });
  });

  it('Delete stage sends no move_to first, never claims no tasks, and prompts Move to only on 409 stage_has_tasks', async () => {
    serve((url, method, body) => {
      if (url === '/api/v2/pipelines/eng' && method === 'POST') {
        const b = body as Record<string, unknown>;
        if (!b.move_tasks_to) {
          return { status: 409, body: { error: { code: 'stage_has_tasks', detail: 'Stage holds tasks' } } };
        }
        return { status: 200, body: { pipeline: { ...REC, settings_version: 6, stages: b.stages } } };
      }
      return undefined;
    });

    await showAt('/tasks/eng?panel=stage:review');
    const panel = await screen.findByRole('complementary', { name: 'Edit stage Review' });
    await within(panel).findByRole('textbox', { name: 'Share goal' });

    fireEvent.click(within(panel).getByRole('button', { name: 'More, stage' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Delete stage' }));

    const dialog = await within(panel).findByRole('alertdialog', { name: 'Delete stage' });
    expect(within(dialog).queryByText(/holds no tasks/i)).toBeNull();
    fireEvent.click(within(dialog).getByRole('button', { name: 'Delete stage' }));

    // First POST must NOT silently include move_tasks_to
    await waitFor(() => expect(sent.filter((r) => r.url === '/api/v2/pipelines/eng' && r.method === 'POST')).toHaveLength(1));
    expect((sent[0]!.body as Record<string, unknown>).move_tasks_to).toBeUndefined();

    // After 409 stage_has_tasks, Move to picker and Move tasks button appear
    expect(await within(dialog).findByText(/holds tasks\. Choose where they move/i)).toBeTruthy();
    fireEvent.click(within(dialog).getByRole('button', { name: 'Move tasks' }));

    await waitFor(() => expect(sent.filter((r) => r.url === '/api/v2/pipelines/eng' && r.method === 'POST')).toHaveLength(2));
    expect((sent[1]!.body as Record<string, unknown>).move_tasks_to).toEqual({ pipeline: 'eng', stage: 'triage' });
  });

  it('partial-save retry skips already-saved pipeline settings and already-created rules', async () => {
    let monitorPosts = 0;
    serve((url, method) => {
      if (url === '/api/v2/pipelines/eng' && method === 'POST') {
        return { status: 200, body: { pipeline: { ...REC, settings_version: 6 } } };
      }
      if (url.startsWith('/api/v2/monitors/') && method === 'POST') {
        monitorPosts += 1;
        if (monitorPosts === 2) {
          return { status: 500, body: { error: { code: 'server_error', detail: 'Temporary rule failure' } } };
        }
        return { status: 200, body: { monitor: { id: `m_new_${monitorPosts}` } } };
      }
      return undefined;
    });

    await showAt('/tasks/eng?panel=stage:review');
    const panel = await screen.findByRole('complementary', { name: 'Edit stage Review' });
    await within(panel).findByText(stuckLine('After 4 h quiet'));

    // Edit the stage's Goal AND add 2 watch rules
    fireEvent.change(within(panel).getByRole('textbox', { name: 'Share goal' }), { target: { value: 'Updated once' } });
    fireEvent.click(within(panel).getByRole('button', { name: 'Add to When stuck' }));
    fireEvent.change(within(panel).getByRole('textbox', { name: 'Only if' }), { target: { value: 'Rule one?' } });
    fireEvent.click(within(panel).getByRole('button', { name: 'Done' }));

    fireEvent.click(within(panel).getByRole('button', { name: 'Add to When stuck' }));
    fireEvent.change(within(panel).getByRole('textbox', { name: 'Only if' }), { target: { value: 'Rule two?' } });
    fireEvent.click(within(panel).getByRole('button', { name: 'Done' }));

    // First Save: pipeline settings succeed, rule #1 succeeds, rule #2 fails
    fireEvent.click(within(panel).getByRole('button', { name: 'Save' }));
    expect(await within(panel).findByText(/Temporary rule failure/i)).toBeTruthy();

    expect(sent.filter((r) => r.url === '/api/v2/pipelines/eng' && r.method === 'POST')).toHaveLength(1);
    expect(sent.filter((r) => r.url.startsWith('/api/v2/monitors/') && r.method === 'POST')).toHaveLength(2);

    // Retry Save: must NOT re-POST pipeline settings and must NOT duplicate rule #1!
    fireEvent.click(within(panel).getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(sent.filter((r) => r.url.startsWith('/api/v2/monitors/') && r.method === 'POST')).toHaveLength(3));
    expect(sent.filter((r) => r.url === '/api/v2/pipelines/eng' && r.method === 'POST')).toHaveLength(1);
    const retried = sent.filter((r) => r.url.startsWith('/api/v2/monitors/') && r.method === 'POST')[2]!.body as { ask: string };
    expect(retried.ask).toBe('Rule two?');
  });

  it('preserves late-arriving rules, full cond keys, do=file, and read-only can_edit=false rows', async () => {
    let releaseMonitors!: () => void;
    const monitorsGate = new Promise<void>((resolve) => {
      releaseMonitors = resolve;
    });
    vi.stubGlobal('fetch', async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input.toString();
      const method = (init?.method ?? 'GET').toUpperCase();
      const body = typeof init?.body === 'string' ? JSON.parse(init.body) : undefined;
      if (method !== 'GET') sent.push({ url, method, body });
      if (url.startsWith('/api/v2/monitors?on=stage')) {
        await monitorsGate;
        return new Response(
          JSON.stringify({
            on: 'stage:review',
            truncated: false,
            groups: [
              {
                level: 'stage',
                monitors: [
                  {
                    id: 'm_complex',
                    name: 'Escalation',
                    status: 'active',
                    revision: 2,
                    pipeline_id: 'eng',
                    stages: ['review'],
                    target_id: '',
                    timer: { kind: 'quiet', hours: 6 },
                    cond: { turn: 'bot', label: 'urgent', snooze_hours_over: 12 },
                    then: 'monitor',
                    ask: 'Still stuck?',
                    do: 'file',
                    reason: '',
                    cost: 'decision_model',
                    on_kind: 'stage',
                    can_edit: true,
                  },
                  {
                    id: 'm_ro',
                    name: 'Locked org rule',
                    status: 'active',
                    revision: 1,
                    pipeline_id: 'eng',
                    stages: ['review'],
                    target_id: '',
                    timer: { kind: 'in_stage', hours: 24 },
                    cond: { owner_kind: 'person' },
                    then: 'monitor',
                    ask: 'Check SLA',
                    do: 'tell_manager',
                    reason: '',
                    cost: 'decision_model',
                    on_kind: 'stage',
                    can_edit: false,
                  },
                ],
              },
            ],
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      if (url === '/api/v2/pipelines/eng' && method === 'GET') return Response.json({ pipeline: REC });
      if (url === '/api/v2/pipelines/eng' && method === 'POST') return Response.json({ pipeline: { ...REC, settings_version: 6 } });
      if (url.startsWith('/api/v2/monitors/') && method === 'POST') return Response.json({ monitor: { id: 'm_complex' } });
      if (url.startsWith('/api/v2/tasks?')) return Response.json({ tasks: [], cursor: 'c1', counts: { total: 0, stage: {} } });
      if (url.startsWith('/api/v2/pipelines/eng/notes')) return Response.json({ notes: [], stages: [] });
      if (url.startsWith('/api/v2/stage-rules')) return Response.json({ items: [], built_in: [], may_add: true });
      if (url.startsWith('/api/v2/needs-you')) return Response.json({ count: 0, items: [] });
      return Response.json({});
    });

    await showAt('/tasks/eng?panel=stage:review');
    const panel = await screen.findByRole('complementary', { name: 'Edit stage Review' });
    const instr = await within(panel).findByRole('textbox', { name: 'Share goal' });

    // Edit the Goal BEFORE monitors finish loading
    fireEvent.change(instr, { target: { value: 'Edited early' } });
    releaseMonitors();

    // Once loaded, both rules show as one line each, their questions and tag filter only in the edit view; m_ro has no
    // Edit/Remove buttons
    expect(await within(panel).findByText(stuckLine('After 6 h quiet'))).toBeTruthy();
    expect(within(panel).getByText(stuckLine('After 24 h in stage'))).toBeTruthy();
    expect(within(panel).queryByText('Still stuck?')).toBeNull();
    expect(within(panel).queryByText('#urgent')).toBeNull();
    // m_ro has no edit view here: its question is on its line's title instead, and a lock stands for its tools
    const ro = within(panel).getByText(stuckLine('After 24 h in stage')).closest('.sp-ln') as HTMLElement;
    expect(ro.getAttribute('title')).toBe('Only if: Check SLA');
    expect(within(ro).queryByRole('button')).toBeNull();
    expect(within(ro).getByRole('img', { name: 'After 24 h in stage is locked' })).toBeTruthy();
    expect(within(panel).getAllByRole('button', { name: /^Edit After/ })).toHaveLength(1);
    expect(within(panel).getAllByRole('button', { name: /^Remove After/ })).toHaveLength(1);

    // Edit m_complex's ask only — must preserve turn, label, snooze_hours_over, and do='file'
    fireEvent.click(within(panel).getByRole('button', { name: 'Edit After 6 h quiet' }));
    fireEvent.change(within(panel).getByRole('textbox', { name: 'Only if' }), { target: { value: 'Still stuck after 6h?' } });
    fireEvent.click(within(panel).getByRole('button', { name: 'Done' }));

    fireEvent.click(within(panel).getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(sent.some((r) => r.url.startsWith('/api/v2/monitors/'))).toBe(true));

    // Must NOT have retired any monitor
    expect(sent.some((r) => r.url.includes('/retire'))).toBe(false);
    const savedMon = sent.find((r) => r.url.startsWith('/api/v2/monitors/'))!.body as {
      monitor_id: string;
      ask: string;
      do: string;
      cond: Record<string, unknown>;
    };
    expect(savedMon.monitor_id).toBe('m_complex');
    expect(savedMon.ask).toBe('Still stuck after 6h?');
    expect(savedMon.do).toBe('file');
    expect(savedMon.cond).toEqual({ turn: 'bot', label: 'urgent', snooze_hours_over: 12 });
  });

  it('exposes all backend requirement kinds in Move on when + menu and lets users inspect & edit Page approval', async () => {
    const clean: PipelineSettingsRecord = {
      ...REC,
      stages: REC.stages.map((s) => (s.id === 'review' ? { ...s, requirements: [] } : s)),
    };
    serve((url, method) => (url === '/api/v2/pipelines/eng' && method === 'GET' ? { status: 200, body: { pipeline: clean } } : undefined));
    await showAt('/tasks/eng?panel=stage:review');
    const panel = await screen.findByRole('complementary', { name: 'Edit stage Review' });
    await within(panel).findByRole('textbox', { name: 'Move on when' });

    fireEvent.click(panel.querySelector('[data-target="gate:review:add"]')!);
    for (const label of [
      /^Human approval/,
      /^Page approval/,
      /^Owner says done/,
      /^PR open/,
      /^Checks pass/,
      /^PR merged/,
      /^In a release/,
      /^Linked work done/,
      /^Related input/,
    ]) {
      expect(await screen.findByRole('menuitem', { name: label })).toBeTruthy();
    }

    // Add Page approval — opens inline editor with free-form Document input, Approval, Approver, Check rubric, and options
    fireEvent.click(await screen.findByRole('menuitem', { name: /^Page approval/ }));
    const docBox = await within(panel).findByRole('textbox', { name: 'Document' });
    fireEvent.change(docBox, { target: { value: 'Launch plan' } });
    const rubricBox = await within(panel).findByRole('textbox', { name: 'Page check rubric' });
    fireEvent.change(rubricBox, { target: { value: 'Must include test results.' } });
    fireEvent.click(within(panel).getByRole('button', { name: 'Done' }));

    // View mode shows clear summary and pencil button to edit again
    expect(await within(panel).findByText(/Approve Launch plan/)).toBeTruthy();
    expect(within(panel).getByText(/People only · Checked by model/)).toBeTruthy();
    expect(within(panel).getByRole('button', { name: 'Edit Approve Launch plan' })).toBeTruthy();

    // Save sends the exact `page` requirement payload with the custom document label
    fireEvent.click(within(panel).getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(sent.some((r) => r.url === '/api/v2/pipelines/eng' && r.method === 'POST')).toBe(true));
    const saved = sent.find((r) => r.url === '/api/v2/pipelines/eng' && r.method === 'POST')!.body as {
      stages: Array<{ id: string; requirements?: Array<Record<string, unknown>> }>;
    };
    const rev = saved.stages.find((s) => s.id === 'review');
    expect(rev?.requirements).toEqual([
      {
        kind: 'page',
        who_oks: 'people_only',
        settings: { document: 'Launch plan', rubric: 'Must include test results.' },
      },
    ]);
  });
});

describe('Inline Edit pipeline & New pipeline SidePanels', () => {
  it('opens Edit pipeline inline without Max snoozes, pushes into Edit stage with Back, and handles version conflicts & move_to', async () => {
    let failMode: 'none' | 'clash' | 'has_tasks' = 'has_tasks';
    serve((url, method, body) => {
      if (url === '/api/v2/pipelines/eng' && method === 'POST') {
        const b = body as Record<string, unknown>;
        if (failMode === 'has_tasks' && !b.move_tasks_to) {
          return { status: 409, body: { error: { code: 'stage_has_tasks', detail: 'Stage holds tasks' } } };
        }
        if (failMode === 'clash') {
          failMode = 'none';
          return { status: 409, body: { error: { code: 'task_changed', detail: 'Changed' } } };
        }
        return { status: 200, body: { pipeline: { ...REC, settings_version: 6, stages: b.stages ?? REC.stages } } };
      }
      if (url === '/api/v2/pipelines/eng' && method === 'GET' && failMode === 'none') {
        return { status: 200, body: { pipeline: { ...REC, goal: 'Updated by someone else', settings_version: 6 } } };
      }
      return undefined;
    });

    const router = await showAt('/tasks/eng?panel=pipeline');
    const panel = await screen.findByRole('complementary', { name: 'Edit pipeline Engineering' });

    // The pipeline's Goal is a multi-line box; its notes are lines of it, with no Notes section
    const pipeGoal = (await within(panel).findByRole('textbox', { name: 'Goal' })) as HTMLTextAreaElement;
    expect(pipeGoal.tagName).toBe('TEXTAREA');
    expect(pipeGoal.value).toBe('Ship reviewed work');
    expect(within(panel).queryByText('Check billing twice')).toBeNull();

    // No Max snoozes fields, and no rules: a rule watches a stage, in its own panel
    expect(within(panel).queryByLabelText('Max snoozes')).toBeNull();
    expect(within(panel).queryByLabelText('Max snooze hours')).toBeNull();
    expect(within(panel).queryByRole('region', { name: 'When stuck' })).toBeNull();

    // The prefix is out of the way until Change prefix, in the pipeline's ⋯ menu
    expect(within(panel).queryByRole('textbox', { name: 'Prefix' })).toBeNull();
    fireEvent.click(within(panel).getByRole('button', { name: 'More, pipeline' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: /^Change prefix/ }));
    expect(((await within(panel).findByRole('textbox', { name: 'Prefix' })) as HTMLInputElement).value).toBe('E');

    // Clicking a stage row pushes history so Browser Back returns to Edit pipeline
    fireEvent.click(panel.querySelector('[data-target="stage-row:review"]')!);
    await screen.findByRole('complementary', { name: 'Edit stage Review' });
    expect(router.state.location.search).toMatchObject({ panel: 'stage:review' });
    router.history.back();
    const pipeAfterBrowserBack = await screen.findByRole('complementary', { name: 'Edit pipeline Engineering' });
    expect(router.state.location.search).toMatchObject({ panel: 'pipeline' });

    // Inline Back button also returns to Edit pipeline
    fireEvent.click(pipeAfterBrowserBack.querySelector('[data-target="stage-row:review"]')!);
    const stagePanel = await screen.findByRole('complementary', { name: 'Edit stage Review' });
    fireEvent.click(within(stagePanel).getByRole('button', { name: 'Back to Engineering' }));
    const pipeAgain = await screen.findByRole('complementary', { name: 'Edit pipeline Engineering' });
    expect(router.state.location.search).toMatchObject({ panel: 'pipeline' });

    // Removing a stage with tasks prompts Move to picker and sends move_tasks_to
    fireEvent.click(within(pipeAgain).getByRole('button', { name: 'Remove Review' }));
    fireEvent.click(within(pipeAgain).getByRole('button', { name: 'Save' }));
    expect(await within(pipeAgain).findByText(/A removed stage holds tasks/)).toBeTruthy();
    fireEvent.click(within(pipeAgain).getByRole('button', { name: 'Move tasks' }));
    await waitFor(() => {
      const saveReq = sent.filter((r) => r.url === '/api/v2/pipelines/eng' && r.method === 'POST').at(-1);
      expect((saveReq?.body as Record<string, unknown>)?.move_tasks_to).toEqual({ pipeline: 'eng', stage: 'triage' });
    });

    // Version conflict resolution shows Load theirs / Save mine
    failMode = 'clash';
    queryClient.setQueryData(pipelineSettingsQuery('eng').queryKey, REC);
    await router.navigate({ to: '/tasks/$pipeline', params: { pipeline: 'eng' }, search: { panel: 'pipeline' } });
    const clashPanel = await screen.findByRole('complementary', { name: 'Edit pipeline Engineering' });
    fireEvent.change(within(clashPanel).getByRole('textbox', { name: 'Goal' }), { target: { value: 'My goal' } });
    fireEvent.click(within(clashPanel).getByRole('button', { name: 'Save' }));
    expect(await within(clashPanel).findByRole('button', { name: 'Load theirs' })).toBeTruthy();
    expect(within(clashPanel).getByRole('button', { name: 'Save mine' })).toBeTruthy();
  });

  it('shows each stage worker as their face in the stage list, and keeps the dot when no one person or agent works it', async () => {
    const mixed: PipelineSettingsRecord = {
      ...REC,
      stages: REC.stages.map((s) => (s.id === 'triage' ? { ...s, owner: 'assignee' } : s)),
    };
    serve((url, method) => (url === '/api/v2/pipelines/eng' && method === 'GET' ? { status: 200, body: { pipeline: mixed } } : undefined));
    await showAt('/tasks/eng?panel=pipeline');
    const panel = await screen.findByRole('complementary', { name: 'Edit pipeline Engineering' });
    const row = async (id: string) => (await waitFor(() => panel.querySelector(`[data-target="stage-row:${id}"]`)!.parentElement!)) as HTMLElement;
    const review = await row('review');
    expect(within(review).getByRole('img', { name: 'Reviewer' }).className).toContain('is-agent');
    expect(review.querySelector('.sp-ps-node')).toBeNull();
    const release = await row('release');
    expect(within(release).getByRole('img', { name: 'Maya Chen' }).className).toContain('is-person');
    const triage = await row('triage');
    expect(triage.querySelector('.sp-ps-node')).toBeTruthy();
    expect(within(triage).queryByRole('img')).toBeNull();
  });

  it('has one Manager picker, people and agents both, and no Owner; the save sends the Manager alone', async () => {
    serve((url, method) => (url === '/api/v2/pipelines/eng' && method === 'POST' ? { status: 200, body: { pipeline: { ...REC, manager_id: 'human:maya', settings_version: 6 } } } : undefined));
    await showAt('/tasks/eng?panel=pipeline');
    const panel = await screen.findByRole('complementary', { name: 'Edit pipeline Engineering' });
    await within(panel).findByRole('textbox', { name: 'Goal' });
    expect(within(panel).queryByRole('combobox', { name: 'Owner' })).toBeNull();
    fireEvent.click(within(panel).getByRole('combobox', { name: 'Manager' }));
    expect((await screen.findAllByRole('option')).map((o) => o.textContent)).toEqual(['Not set', 'Maya Chen', 'Agent Ops', 'Reviewer']);
    await choose(panel, 'Manager', 'Maya Chen');
    fireEvent.click(within(panel).getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(sent.filter((r) => r.url === '/api/v2/pipelines/eng' && r.method === 'POST')).toHaveLength(1));
    const body = sent.find((r) => r.method === 'POST')!.body as Record<string, unknown>;
    expect(body.manager_id).toBe('human:maya');
    expect(body).not.toHaveProperty('owner_id');
  });

  it('redirects legacy /tasks/<pipeline>/edit and /tasks/<pipeline>/edit?new=1 to distinct inline panel addresses', () => {
    const runBeforeLoad = (search: Record<string, unknown>) => {
      try {
        (EditRoute.options.beforeLoad as (ctx: { params: { pipeline: string }; search: Record<string, unknown> }) => void)({
          params: { pipeline: 'ops' },
          search,
        });
      } catch (e) {
        return e as { options?: { to: string; params?: Record<string, string>; search?: Record<string, unknown> } };
      }
      return null;
    };

    const editRedirect = runBeforeLoad({});
    expect(editRedirect?.options).toMatchObject({
      to: '/tasks/$pipeline',
      params: { pipeline: 'ops' },
      search: { panel: 'pipeline' },
    });

    const newRedirect = runBeforeLoad({ new: true });
    expect(newRedirect?.options).toMatchObject({
      to: '/tasks/$pipeline',
      params: { pipeline: 'ops' },
      search: { panel: 'new-pipeline' },
    });

    // Ensure validateTasksSearch keeps panel
    expect(validateTasksSearch({ panel: 'new-pipeline' })).toEqual({ panel: 'new-pipeline' });
  });

  it('S12: + menu check routes to rubric, In a release edits repo/prereleases, and document approver preserves person_ids', async () => {
    const withReqs: PipelineSettingsRecord = {
      ...REC,
      stages: REC.stages.map((s) =>
        s.id === 'triage'
          ? {
              ...s,
              requirements: [
                {
                  id: 'req-rel',
                  kind: 'item',
                  source: 'github',
                  condition: 'in_release',
                  settings: { release_repo: 'acme/app', prereleases: true },
                },
                {
                  id: 'req-doc',
                  kind: 'page',
                  who_oks: 'people_only',
                  person_ids: ['human:alex'],
                  settings: { document: 'QA report' },
                },
              ],
            }
          : s,
      ),
    };
    serve((url, method, body) => {
      if (url === '/api/v2/pipelines/eng' && method === 'GET') return { status: 200, body: { pipeline: withReqs } };
      if (url === '/api/v2/pipelines/eng' && method === 'POST') return { status: 200, body: { pipeline: { ...withReqs, settings_version: 6, ...(body as object) } } };
      return undefined;
    });

    await showAt('/tasks/eng?panel=stage:triage');
    const panel = await screen.findByRole('complementary', { name: 'Edit stage Triage' });
    const exit = within(panel).getByRole('region', { name: 'Move on when' });

    // 1) + menu includes Decision model check and focuses the existing rubric textarea
    await plus(panel, 'Move on when', /^Decision model check/);
    const rubricArea = within(exit).getByRole('textbox', { name: 'Move on when' });
    await waitFor(() => expect(document.activeElement).toBe(rubricArea));

    // 2) Edit In a release chip: inspect & edit release_repo and prereleases
    fireEvent.click(within(exit).getByRole('button', { name: 'Edit In a release' }));
    const repoInput = (await within(exit).findByRole('textbox', { name: 'Release repository' })) as HTMLInputElement;
    expect(repoInput.value).toBe('acme/app');
    fireEvent.change(repoInput, { target: { value: 'acme/releases' } });
    const preCheck = within(exit).getByRole('checkbox', { name: 'Include pre-releases' });
    fireEvent.click(preCheck);
    fireEvent.click(within(exit).getByRole('button', { name: 'Done' }));

    // 3) Edit Page approval with person_ids: preserves existing person_ids when adding another approver
    fireEvent.click(within(exit).getByRole('button', { name: 'Edit Approve QA report' }));
    expect(await within(exit).findByRole('button', { name: 'Remove approver human:alex' })).toBeTruthy();
    fireEvent.click(within(exit).getByRole('combobox', { name: 'Add approver' }));
    const mayaOpt = await screen.findByRole('option', { name: 'Maya Chen' });
    fireEvent.pointerDown(mayaOpt, { pointerType: 'mouse' });
    fireEvent.click(mayaOpt);
    expect(await within(exit).findByRole('button', { name: 'Remove approver Maya Chen' })).toBeTruthy();
    fireEvent.click(within(exit).getByRole('button', { name: 'Done' }));

    fireEvent.click(within(panel).getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(sent.filter((r) => r.url === '/api/v2/pipelines/eng' && r.method === 'POST')).toHaveLength(1));
    const savedStages = (sent.find((r) => r.method === 'POST')!.body as { stages: Array<{ id: string; requirements: Array<Record<string, unknown>> }> }).stages;
    const savedTriage = savedStages.find((s) => s.id === 'triage')!;
    const savedRel = savedTriage.requirements.find((r) => r.id === 'req-rel')!;
    expect(savedRel.settings).toEqual({ release_repo: 'acme/releases', prereleases: false });
    const savedDoc = savedTriage.requirements.find((r) => r.id === 'req-doc')!;
    expect(savedDoc.person_ids).toEqual(['human:alex', 'human:maya']);
  });
});
