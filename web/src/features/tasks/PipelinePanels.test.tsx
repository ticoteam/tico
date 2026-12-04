import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRoute, createRouter, Outlet, RouterProvider } from '@tanstack/react-router';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { ActionsRoot } from '@/actions';
import { directoryQuery, meQuery, queryClient } from '@/data';
import { Route as EditRoute } from '@/routes/tasks.$pipeline.edit';
import './actions';
import { pipelinesQuery, pipelineSettingsQuery, type Pipeline, type PipelineSettingsRecord } from './queries';
import { TasksPage } from './TasksPage';
import { validateTasksSearch } from './search';

const PIPE: Pipeline = {
  id: 'eng',
  name: 'Engineering',
  owner: 'bot:ops',
  manager: 'bot:ops',
  boardOwner: 'human:maya',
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
  owner_id: 'human:maya',
  factory_id: null,
  max_snoozes: null,
  max_snooze_hours: null,
  settings_version: 5,
  may_change: true,
  may_choose_owner: true,
  done: { id: 'done', name: 'Done', side: false },
  closed: { id: 'closed', name: 'Closed', side: false },
  stages: [
    { id: 'triage', name: 'Triage', purpose: 'Check clarity', owner: 'bot:ops', side: false, by_hand: false, requests_move_on: false, task_limit: null, on_enter: {}, requirements: [] },
    { id: 'review', name: 'Review', purpose: 'Check tests and security', owner: 'bot:rev', side: false, by_hand: false, requests_move_on: false, task_limit: null, on_enter: {}, requirements: [{ id: 'req1', kind: 'check', settings: { rubric: 'PR is approved' } }] },
    { id: 'release', name: 'Release', purpose: 'Ship to users', owner: 'human:maya', side: false, by_hand: false, requests_move_on: false, task_limit: null, on_enter: {}, requirements: [] },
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
                ? { status: 200, body: { notes: [{ id: 'n1', stage_id: null, note: 'Check billing twice', why: 'Billing rule', since: '2026-11-01', evidence: '', guard: '', state: 'active', revision: 1, created_by: 'human:maya', changes: [] }], stages: [] } }
                : url.startsWith('/api/v2/stage-rules')
                  ? { status: 200, body: { items: [], built_in: [], may_add: true } }
                  : url.startsWith('/api/v2/factories')
                    ? { status: 200, body: { factories: [{ id: 'f1', name: 'Acme web app' }] } }
                    : url.startsWith('/api/v2/needs-you')
                      ? { status: 200, body: { count: 0, items: [] } }
                      : { status: 200, body: {} });
    return new Response(JSON.stringify(out.body), { status: out.status, headers: { 'Content-Type': 'application/json' } });
  });
}

function showAt(initial: string) {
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
  it('opens inline over TasksPage with v4.2 controls: Off main flow, Allow skipping, plain Instructions, Rules, and unified Preview', async () => {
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

    showAt('/tasks/eng?panel=stage:review');
    const panel = await screen.findByRole('complementary', { name: 'Edit stage Review' });

    // Plain Instructions textarea with saved stage purpose
    const instr = (await within(panel).findByRole('textbox', { name: 'Instructions' })) as HTMLTextAreaElement;
    expect(instr.value).toBe('Check tests and security');

    // No Limit or Max snoozes or Goal field on stage
    expect(within(panel).queryByLabelText('Limit')).toBeNull();
    expect(within(panel).queryByLabelText('Max snoozes')).toBeNull();
    expect(within(panel).queryByLabelText('Goal')).toBeNull();

    // Inherited pipeline rule + stage rule shown
    expect(await within(panel).findByText('Is the PR waiting on a reviewer?')).toBeTruthy();
    expect(within(panel).getByText('Has it stalled?')).toBeTruthy();

    // Allow skipping toggle expands required Skip to Release when… textarea
    const skipToggle = within(panel).getByRole('switch', { name: 'Allow skipping' });
    expect(within(panel).queryByRole('textbox', { name: 'Skip to Release when…' })).toBeNull();
    fireEvent.click(skipToggle);
    const skipBox = await within(panel).findByRole('textbox', { name: 'Skip to Release when…' });
    // Save is disabled while Allow skipping is ON and Skip textarea is blank
    expect((within(panel).getByRole('button', { name: 'Save' }) as HTMLButtonElement).disabled).toBe(true);
    fireEvent.change(skipBox, { target: { value: 'Only docs changed' } });
    expect((within(panel).getByRole('button', { name: 'Save' }) as HTMLButtonElement).disabled).toBe(false);

    // Unified Preview on recent tasks sends Skip + Watch Rules + Leave on the same 5-task sample
    fireEvent.click(within(panel).getByRole('button', { name: 'Preview on recent tasks' }));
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
    expect((previewReq?.body as { watch_rules: unknown[] }).watch_rules.length).toBe(2);

    // Off main flow shows helper text and hides Allow skipping
    fireEvent.click(within(panel).getByRole('switch', { name: 'Off main flow' }));
    expect(within(panel).getByText('Moved here by hand; returns to its previous stage when done.')).toBeTruthy();
    expect(within(panel).queryByRole('switch', { name: 'Allow skipping' })).toBeNull();
  });

  it('hides Off main flow and Allow skipping on Stage 1, and disables Allow skipping with a muted note on the last stage', async () => {
    serve();
    showAt('/tasks/eng?panel=stage:triage');
    const firstPanel = await screen.findByRole('complementary', { name: 'Edit stage Triage' });
    await within(firstPanel).findByRole('textbox', { name: 'Instructions' });
    expect(within(firstPanel).queryByRole('switch', { name: 'Off main flow' })).toBeNull();
    expect(within(firstPanel).queryByRole('switch', { name: 'Allow skipping' })).toBeNull();

    cleanup();
    showAt('/tasks/eng?panel=stage:release');
    const lastPanel = await screen.findByRole('complementary', { name: 'Edit stage Release' });
    const skipToggle = await within(lastPanel).findByRole('switch', { name: 'Allow skipping' });
    expect(skipToggle.getAttribute('aria-disabled') === 'true' || (skipToggle as HTMLButtonElement).disabled).toBe(true);
    expect(within(lastPanel).getByText(/last stage before Done/i)).toBeTruthy();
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

    const router = showAt('/tasks/eng?panel=pipeline');
    const panel = await screen.findByRole('complementary', { name: 'Edit pipeline Engineering' });

    // Pipeline instructions loaded from notes
    const pipeInstr = (await within(panel).findByRole('textbox', { name: 'Pipeline instructions' })) as HTMLTextAreaElement;
    await waitFor(() => expect(pipeInstr.value).toBe('- Check billing twice'));

    // No Max snoozes fields
    expect(within(panel).queryByLabelText('Max snoozes')).toBeNull();
    expect(within(panel).queryByLabelText('Max snooze hours')).toBeNull();

    // Clicking a stage row pushes Edit stage with Back button back to Edit pipeline
    fireEvent.click(panel.querySelector('[data-target="stage-row:review"]')!);
    const stagePanel = await screen.findByRole('complementary', { name: 'Edit stage Review' });
    expect(router.state.location.search).toMatchObject({ panel: 'stage:review' });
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
});
