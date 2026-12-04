import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRouter, RouterProvider } from '@tanstack/react-router';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import type { ReactNode } from 'react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { ActionsRoot, run } from '@/actions';
import { keys, queryClient } from '@/data';
import { Toasts } from '@/kit/Toast';
import { listParams, pipelineIdFor, pipelinesQuery, type Pipeline } from './queries';
import { PipelinePage } from './PipelinePage';
import { TasksPage } from './TasksPage';

vi.mock('@/tico/dot', () => ({ Dot: () => <span className="dot" />, dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null } }));

type Reply = { status: number; body: unknown };
let posts: { url: string; body: Record<string, unknown> }[] = [];
function serve(reply: (url: string, method: string) => Reply) {
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    const method = init?.method ?? 'GET';
    if (method === 'POST') posts.push({ url: String(url), body: typeof init?.body === 'string' ? JSON.parse(init.body) : {} });
    const r = reply(String(url), method);
    return new Response(JSON.stringify(r.body), { status: r.status, headers: { 'Content-Type': 'application/json' } });
  });
}

function show(node: ReactNode, at: string) {
  const root = createRootRoute({
    component: () => (
      <>
        <ActionsRoot dot={() => null} fold={() => undefined} />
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

const PIPE: Pipeline = {
  id: 'ops',
  name: 'Orders',
  stages: [
    { id: 'o1', name: 'Inbox' },
    { id: 'o2', name: 'Packing' },
  ],
  owner: null,
  done: null,
  closed: null,
  mayChange: true,
};
const REC = {
  id: 'ops',
  name: 'Orders',
  goal: 'Every order out the door',
  prefix: 'O',
  manager_id: null,
  factory_id: null,
  settings_version: 5,
  may_change: true,
  done: null,
  closed: null,
  stages: [
    { id: 'o1', name: 'Inbox', side: false, purpose: '', owner: null, task_limit: null, requirements: [] },
    { id: 'o2', name: 'Packing', side: false, purpose: '', owner: null, task_limit: null, requirements: [{ kind: 'owner_done' }] },
  ],
};
const ACTORS = [
  { id: 'human:ana', kind: 'person', name: 'Ana Ruiz' },
  { id: 'bot:packer', kind: 'agent', name: 'Packer' },
];

const pick = async (combo: HTMLElement, name: string) => {
  fireEvent.click(combo);
  const option = await screen.findByRole('option', { name });
  fireEvent.pointerDown(option, { pointerType: 'mouse' });
  fireEvent.click(option);
};

beforeAll(() => {
  queryClient.setDefaultOptions({ queries: { ...queryClient.getDefaultOptions().queries, retry: false } });
});
beforeEach(() => {
  posts = [];
  localStorage.clear();
  queryClient.clear();
  queryClient.setQueryData(['me'], { id: 'human:me', email: '', role: 'owner', slug: null });
  queryClient.setQueryData(['directory'], { actors: ACTORS, byId: Object.fromEntries(ACTORS.map((a) => [a.id, a])) });
  queryClient.setQueryData(['tags'], []);
  queryClient.setQueryData(['flow'], { count: 0, items: [] });
  queryClient.setQueryData(pipelinesQuery.queryKey, [PIPE]);
  queryClient.setQueryData(keys.tasks.list(listParams('ops', {})), { tasks: [], cursor: null });
  queryClient.setQueryData(['pipelines', 'factories'], [{ id: 'f1', name: 'Fulfillment' }]);
});
afterEach(() => vi.unstubAllGlobals());

describe('Pipeline editor @s138', () => {
  it('saves the pipeline’s Goal, Manager and Prefix and a stage’s Goal, Owner and Limit @s138', async () => {
    serve((url, method) => {
      if (url === '/api/v2/pipelines/ops' && method === 'GET') return { status: 200, body: { pipeline: REC } };
      if (url === '/api/v2/pipelines/ops') return { status: 200, body: { pipeline: { ...REC, settings_version: 6 } } };
      return { status: 200, body: {} };
    });
    show(<PipelinePage pipeline="ops" fresh={false} />, '/tasks/ops/edit');
    const goal = await screen.findByRole('textbox', { name: 'Goal' });
    expect((goal as HTMLInputElement).value).toBe('Every order out the door');
    fireEvent.change(goal, { target: { value: 'Every order out the same day' } });
    await pick(screen.getByRole('combobox', { name: /Manager/ }), 'Packer');
    fireEvent.change(screen.getByRole('textbox', { name: 'Prefix' }), { target: { value: 'or' } });
    fireEvent.click(screen.getByRole('button', { name: 'Rules, Packing' }));
    const stage = screen.getByRole('button', { name: 'Rules, Packing' }).closest('.ps') as HTMLElement;
    fireEvent.change(within(stage).getByRole('textbox', { name: 'Goal' }), { target: { value: 'Packed and labeled' } });
    await pick(within(stage).getByRole('combobox', { name: /Owner/ }), 'Ana Ruiz');
    fireEvent.change(within(stage).getByRole('spinbutton', { name: 'Limit' }), { target: { value: '4' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(posts).toHaveLength(1));
    expect(posts[0]!.body).toMatchObject({
      settings_version: 5,
      goal: 'Every order out the same day',
      manager_id: 'bot:packer',
      prefix: 'OR',
      stages: [
        { id: 'o1', name: 'Inbox', task_limit: null },
        { id: 'o2', name: 'Packing', purpose: 'Packed and labeled', owner: 'human:ana', task_limit: 4, requirements: [{ kind: 'owner_done' }] },
      ],
    });
  });

  it('an Admin chooses who owns the pipeline; anyone else sees the Owner field but cannot change it', async () => {
    serve((url, method) => {
      if (url === '/api/v2/pipelines/ops' && method === 'GET') return { status: 200, body: { pipeline: { ...REC, may_choose_owner: true } } };
      if (url === '/api/v2/pipelines/ops') return { status: 200, body: { pipeline: { ...REC, owner_id: 'human:ana', settings_version: 6 } } };
      return { status: 200, body: {} };
    });
    show(<PipelinePage pipeline="ops" fresh={false} />, '/tasks/ops/edit');
    const owner = await screen.findByRole('combobox', { name: /Owner/ });
    await pick(owner, 'Ana Ruiz');
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(posts).toHaveLength(1));
    expect(posts[0]!.body).toMatchObject({ owner_id: 'human:ana', settings_version: 5 });
    expect(posts[0]!.body).not.toHaveProperty('may_choose_owner');
  });

  it('the Owner field is read-only for a board owner who is not an Admin', async () => {
    serve((url) => (url === '/api/v2/pipelines/ops' ? { status: 200, body: { pipeline: { ...REC, owner_id: 'human:ana', may_choose_owner: false } } } : { status: 200, body: {} }));
    show(<PipelinePage pipeline="ops" fresh={false} />, '/tasks/ops/edit');
    await screen.findByRole('textbox', { name: 'Goal' });
    const owner = screen.getAllByRole('combobox', { name: /Owner/ })[0]!;
    expect(owner.hasAttribute('disabled') || owner.getAttribute('aria-disabled') === 'true').toBe(true);
  });

  it('one who may not choose the owner saves over an Admin\'s new owner with Save mine, not over it', async () => {
    const theirs = { ...REC, settings_version: 6, owner_id: 'human:ana' };
    let read = 0;
    serve((url, method) => {
      if (url === '/api/v2/pipelines/ops' && method === 'GET') return { status: 200, body: { pipeline: read++ === 0 ? REC : theirs } };
      if (url === '/api/v2/pipelines/ops' && posts.length === 1) return { status: 409, body: { error: { code: 'task_changed', detail: 'The pipeline changed since you looked.' } } };
      if (url === '/api/v2/pipelines/ops') return { status: 200, body: { pipeline: { ...theirs, settings_version: 7 } } };
      return { status: 200, body: {} };
    });
    show(<PipelinePage pipeline="ops" fresh={false} />, '/tasks/ops/edit');
    fireEvent.change(await screen.findByRole('textbox', { name: 'Prefix' }), { target: { value: 'D' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Save mine' }));
    await waitFor(() => expect(posts).toHaveLength(2));
    expect(posts[0]!.body).toMatchObject({ owner_id: null });
    expect(posts[1]!.body).toMatchObject({ settings_version: 6, owner_id: 'human:ana', prefix: 'D' });
  });

  it('a refused save shows the server\'s reason, such as the OK it would loosen', async () => {
    const why = "This change loosens the person's OK on Packing. Only the person it names or an Admin can make it.";
    serve((url, method) => {
      if (url === '/api/v2/pipelines/ops' && method === 'GET') return { status: 200, body: { pipeline: REC } };
      if (url === '/api/v2/pipelines/ops') return { status: 403, body: { error: { code: 'not_allowed', detail: why } } };
      return { status: 200, body: {} };
    });
    show(<PipelinePage pipeline="ops" fresh={false} />, '/tasks/ops/edit');
    fireEvent.change(await screen.findByRole('textbox', { name: 'Prefix' }), { target: { value: 'D' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    // A toast and the held line show the server's first sentence, not the generic words.
    expect((await screen.findAllByText(/loosens the person's OK on Packing/)).length).toBeGreaterThan(0);
    expect(screen.queryByText(/can change this board/)).toBeNull();
  });

  it('someone who may not change it reads who may, by name', async () => {
    queryClient.setQueryData(pipelinesQuery.queryKey, [{ ...PIPE, mayChange: false, boardOwner: 'human:ana', manager: 'bot:packer' }]);
    serve(() => ({ status: 200, body: {} }));
    show(<PipelinePage pipeline="ops" fresh={false} />, '/tasks/ops/edit');
    expect(await screen.findByText('Only Ana Ruiz (owner), Packer (manager) and Admins can change this board.')).toBeTruthy();
  });

  it('when someone saved first, says what they changed and keeps the edits: Save mine goes at their version @s138', async () => {
    const theirs = { ...REC, settings_version: 6, goal: 'Same-day orders', stages: [REC.stages[0], { ...REC.stages[1], name: 'Pack' }] };
    let read = 0;
    serve((url, method) => {
      if (url === '/api/v2/pipelines/ops' && method === 'GET') return { status: 200, body: { pipeline: read++ === 0 ? REC : theirs } };
      if (url === '/api/v2/pipelines/ops' && posts.length === 1) return { status: 409, body: { error: { code: 'task_changed', detail: 'The pipeline changed since you looked.' } } };
      if (url === '/api/v2/pipelines/ops') return { status: 200, body: { pipeline: { ...theirs, settings_version: 7 } } };
      return { status: 200, body: {} };
    });
    show(<PipelinePage pipeline="ops" fresh={false} />, '/tasks/ops/edit');
    const prefix = await screen.findByRole('textbox', { name: 'Prefix' });
    fireEvent.change(prefix, { target: { value: 'D' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toContain('Someone saved this pipeline');
    expect(alert.textContent).toContain('Goal, Pack');
    // The edits stay on screen, not overwritten by theirs.
    expect((screen.getByRole('textbox', { name: 'Prefix' }) as HTMLInputElement).value).toBe('D');
    fireEvent.click(screen.getByRole('button', { name: 'Save mine' }));
    await waitFor(() => expect(posts).toHaveLength(2));
    expect(posts[0]!.body).toMatchObject({ settings_version: 5, prefix: 'D' });
    expect(posts[1]!.body).toMatchObject({ settings_version: 6, prefix: 'D' });
  });

  it('Load theirs puts their record in place of the edits @s138', async () => {
    const theirs = { ...REC, settings_version: 6, goal: 'Same-day orders' };
    let read = 0;
    serve((url, method) => {
      if (url === '/api/v2/pipelines/ops' && method === 'GET') return { status: 200, body: { pipeline: read++ === 0 ? REC : theirs } };
      if (url === '/api/v2/pipelines/ops') return { status: 409, body: { error: { code: 'task_changed', detail: 'The pipeline changed since you looked.' } } };
      return { status: 200, body: {} };
    });
    show(<PipelinePage pipeline="ops" fresh={false} />, '/tasks/ops/edit');
    fireEvent.change(await screen.findByRole('textbox', { name: 'Prefix' }), { target: { value: 'D' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Load theirs' }));
    await waitFor(() => expect((screen.getByRole('textbox', { name: 'Goal' }) as HTMLInputElement).value).toBe('Same-day orders'));
    expect((screen.getByRole('textbox', { name: 'Prefix' }) as HTMLInputElement).value).toBe('O');
    expect(posts).toHaveLength(1);
  });

  it('New pipeline sits in the page’s ⋯ and opens the editor’s page @s138', async () => {
    serve(() => ({ status: 200, body: {} }));
    const router = show(<TasksPage pipeline="ops" search={{}} />, '/tasks/ops');
    fireEvent.click(await screen.findByRole('button', { name: 'More' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'New pipeline' }));
    await waitFor(() => expect(router.state.location.pathname).toBe('/tasks/ops/edit'));
    expect(router.state.location.search).toMatchObject({ new: true });
  });

  it('the New pipeline page sends the name, facts and stages @s138', async () => {
    serve((url, method) => {
      if (url === '/api/v2/pipelines' && method === 'GET') return { status: 200, body: { pipelines: [REC] } };
      if (url === '/api/v2/pipelines/returns' && method === 'POST')
        return { status: 200, body: { pipeline: { ...REC, id: 'returns', name: 'Returns', settings_version: 1, stages: [{ ...REC.stages[0], id: 'r1', name: 'Received' }] } } };
      return { status: 200, body: {} };
    });
    const router = show(<PipelinePage pipeline="ops" fresh />, '/tasks/ops/edit?new=1');
    const save = await screen.findByRole('button', { name: 'Save' });
    expect(save.hasAttribute('disabled') || save.getAttribute('aria-disabled') === 'true').toBe(true);
    fireEvent.change(screen.getByRole('textbox', { name: 'Name' }), { target: { value: 'Returns' } });
    fireEvent.change(screen.getByRole('textbox', { name: 'Goal' }), { target: { value: 'Every return refunded' } });
    await pick(screen.getByRole('combobox', { name: /Factory/ }), 'Fulfillment');
    fireEvent.click(screen.getByRole('button', { name: 'Add stage' }));
    const stages = document.querySelectorAll('.pe-stages .ps:not(.is-add)');
    fireEvent.change(within(stages[0] as HTMLElement).getByRole('textbox', { name: 'Name' }), { target: { value: 'Received' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(posts).toHaveLength(1));
    expect(posts[0]).toMatchObject({
      url: '/api/v2/pipelines/returns',
      body: { name: 'Returns', goal: 'Every return refunded', factory_id: 'f1', stages: [{ name: 'Received', side: false, requirements: [] }] },
    });
    expect(posts[0]!.body).not.toHaveProperty('settings_version');
    await waitFor(() => expect(router.state.location.pathname).toBe('/tasks/returns'));
  });

  it('a new id never lands on a pipeline in use or a reserved path @s138', () => {
    expect(pipelineIdFor('Returns & Refunds', new Set())).toBe('returns-refunds');
    expect(pipelineIdFor('Returns', new Set(['returns', 'returns-2']))).toBe('returns-3');
    expect(pipelineIdFor('New', new Set())).toBe('new-2');
  });

  it('removing a stage that holds tasks is closed to Tico; the rest of a save is open @s138', async () => {
    serve((url, method) => {
      if (url === '/api/v2/pipelines/ops' && method === 'GET') return { status: 200, body: { pipeline: REC } };
      if (url === '/api/v2/pipelines/ops') return { status: 200, body: { pipeline: { ...REC, settings_version: 6 } } };
      return { status: 200, body: {} };
    });
    show(<TasksPage pipeline="ops" search={{}} />, '/tasks/ops');
    await screen.findByRole('heading', { level: 1, name: 'Orders' });
    const stages = [{ id: 'o1', name: 'Inbox', side: false }];
    expect(await run('tasks.savePipeline', { pipeline: 'ops', stages, move_to: { pipeline: 'ops', stage: 'o1' } }, { via: 'tico' })).toMatchObject({
      ok: false,
      error: 'not_allowed',
    });
    expect(posts).toHaveLength(0);
    expect(await run('tasks.savePipeline', { pipeline: 'ops', goal: 'Faster', stages: REC.stages.map(({ id, name, side }) => ({ id, name, side })) }, { via: 'tico' })).toMatchObject({
      ok: true,
    });
    expect(posts[0]!.body).toMatchObject({ goal: 'Faster', settings_version: 5 });
  });

  it('Edit pipeline saves the stages whole; a removed stage that holds tasks asks where they go @s138', async () => {
    let saves = 0;
    serve((url, method) => {
      if (url === '/api/v2/pipelines/ops' && method === 'GET') return { status: 200, body: { pipeline: REC } };
      if (url === '/api/v2/pipelines') return { status: 200, body: { pipelines: [REC] } };
      if (url === '/api/v2/pipelines/ops' && method === 'POST') {
        saves += 1;
        if (saves === 1) return { status: 409, body: { error: { code: 'stage_has_tasks', detail: 'Packing holds tasks' } } };
        return { status: 200, body: { pipeline: { ...REC, settings_version: 6, stages: [REC.stages[0]] } } };
      }
      return { status: 200, body: {} };
    });
    show(<PipelinePage pipeline="ops" fresh={false} />, '/tasks/ops/edit');
    fireEvent.click(await screen.findByRole('button', { name: 'More, Packing' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Remove stage' }));
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    expect(await screen.findByRole('alert')).toBeTruthy();
    expect(posts[0]?.body).toMatchObject({ settings_version: 5, stages: [{ id: 'o1', name: 'Inbox', side: false }] });
    fireEvent.click(screen.getByRole('button', { name: 'Move tasks' }));
    await waitFor(() => expect(posts).toHaveLength(2));
    expect(posts[1]?.body).toMatchObject({ move_tasks_to: { pipeline: 'ops', stage: 'o1' } });
  });

  it('Edit pipeline opens a stage to show its rules @s115 @s142', async () => {
    const rec = { ...REC, stages: [REC.stages[0], { ...REC.stages[1], by_hand: false, requirements: [{ kind: 'checks_pass' }] }] };
    const rule = { id: 'sr1', name: '', pipeline_id: 'ops', pipeline_name: 'Orders', stages: ['o2'], stage_names: ['Packing'], scope: 'stage', event: 'enters' };
    const full = { ...rule, timer: null, cond: {}, jev: '', then: 'block', status: 'active', revision: 1, can_edit: true };
    serve((url) => {
      if (url === '/api/v2/pipelines/ops') return { status: 200, body: { pipeline: rec } };
      if (url.startsWith('/api/v2/stage-rules')) return { status: 200, body: { items: [full], built_in: [], may_add: true } };
      return { status: 200, body: {} };
    });
    show(<PipelinePage pipeline="ops" fresh={false} />, '/tasks/ops/edit');
    const open = await screen.findByRole('button', { name: 'Rules, Packing' });
    expect(open.getAttribute('aria-expanded')).toBe('false');
    fireEvent.click(open);
    expect(open.getAttribute('aria-expanded')).toBe('true');
    const enter = await screen.findByRole('region', { name: 'Skip this stage when…' });
    expect(await within(enter).findByTitle('Enters Packing, Block')).toBeTruthy();
    expect(within(screen.getByRole('region', { name: 'Hard gates' })).getByTitle('Checks pass')).toBeTruthy();
    fireEvent.click(within(enter).getByRole('button', { name: 'Add rule' }));
    expect(within(enter).getByRole('textbox', { name: 'Name' })).toBeTruthy();
  });

  it('a saved side stage shows its notes, to retire them, but no rules', async () => {
    const side = { id: 'o3', name: 'Returns desk', side: true, purpose: '', owner: null, task_limit: null, requirements: [] };
    const rec = { ...REC, may_change: true, stages: [...REC.stages, side] };
    const note = { id: 'n_s1', stage_id: 'o3', note: 'Photograph the box first.', why: 'Two claims had no proof.', since: '2026-11-18', evidence: '#12', guard: '', state: 'active', revision: 1, created_by: 'human:ana', changes: [] };
    serve((url) => {
      if (url === '/api/v2/pipelines/ops') return { status: 200, body: { pipeline: rec } };
      if (url.startsWith('/api/v2/pipelines/ops/notes')) return { status: 200, body: { notes: [], stages: [{ id: 'o3', name: 'Returns desk', notes: [note] }] } };
      return { status: 200, body: {} };
    });
    show(<PipelinePage pipeline="ops" fresh={false} />, '/tasks/ops/edit');
    fireEvent.click(await screen.findByRole('button', { name: 'Open, Returns desk' }));
    const notes = await screen.findByRole('region', { name: 'Notes' });
    expect(await within(notes).findByText('Photograph the box first.')).toBeTruthy();
    expect(within(notes).getByRole('button', { name: 'Retire' })).toBeTruthy();
    expect(screen.queryByRole('region', { name: 'Hard gates' })).toBeNull();
  });

  it('offers Cancel, Close, and a breadcrumb link back to the pipeline even with no edits', async () => {
    serve((url) => (url === '/api/v2/pipelines/ops' ? { status: 200, body: { pipeline: REC } } : { status: 200, body: {} }));
    const router = show(<PipelinePage pipeline="ops" fresh={false} />, '/tasks/ops/edit');
    await screen.findByRole('textbox', { name: 'Goal' });
    const crumb = screen.getByRole('link', { name: 'Orders' });
    expect(crumb.getAttribute('href')).toBe('/tasks/ops');
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    await waitFor(() => expect(router.state.location.pathname).toBe('/tasks/ops'));
  });

  it('Close button exits New pipeline back to the pipeline it was opened from', async () => {
    serve(() => ({ status: 200, body: {} }));
    const router = show(<PipelinePage pipeline="ops" fresh />, '/tasks/ops/edit?new=1');
    await screen.findByRole('textbox', { name: 'Name' });
    expect(screen.getByRole('link', { name: 'Orders' }).getAttribute('href')).toBe('/tasks/ops');
    fireEvent.click(screen.getByRole('button', { name: 'Close' }));
    await waitFor(() => expect(router.state.location.pathname).toBe('/tasks/ops'));
  });
});

describe('A stage’s rules, saved with the pipeline', () => {
  const SKIP = { id: 'sr9', name: 'Skip Packing', pipeline_id: 'ops', stages: ['o2'], stage_names: ['Packing'], scope: 'stage', event: 'enters', timer: null, cond: {}, jev: 'Only a gift card', then: 'skip', status: 'active', revision: 3, can_edit: true };
  const rulesOf = (items: unknown[]) => ({ status: 200, body: { items, built_in: [], may_add: true } });
  /** The pipeline record and its stage rules; `post` answers each write by its address. */
  const backend = (rec: Record<string, unknown>, items: unknown[], post: (url: string) => Reply = () => ({ status: 200, body: { pipeline: { ...rec, settings_version: 6 } } })) =>
    serve((url, method) => {
      if (method === 'GET' && url === '/api/v2/pipelines/ops') return { status: 200, body: { pipeline: rec } };
      if (method === 'GET' && url.startsWith('/api/v2/stage-rules')) return rulesOf(items);
      if (method === 'POST') return post(url);
      return { status: 200, body: {} };
    });
  const open = async (name: string) => {
    fireEvent.click(await screen.findByRole('button', { name: `Rules, ${name}` }));
    return screen.getByRole('button', { name: `Rules, ${name}` }).closest('.ps') as HTMLElement;
  };
  const step = (stage: HTMLElement, name: string) => within(stage).getByRole('region', { name });

  it('saves Ready to leave when, a hard gate and the snooze limits in the one record, at the version read', async () => {
    backend(REC, []);
    show(<PipelinePage pipeline="ops" fresh={false} />, '/tasks/ops/edit');
    const packing = await open('Packing');
    fireEvent.change(within(step(packing, 'Ready to leave when…')).getByRole('textbox', { name: 'Ready to leave when…' }), { target: { value: 'Packed and labeled ' } });
    fireEvent.click(within(step(packing, 'Hard gates')).getByRole('button', { name: 'Add hard gate' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: /Person OK/ }));
    fireEvent.change(screen.getByRole('spinbutton', { name: 'Max snoozes' }), { target: { value: '4' } });
    fireEvent.change(screen.getByRole('spinbutton', { name: 'Max snooze hours' }), { target: { value: '12' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(posts).toHaveLength(1));
    expect(posts[0]).toMatchObject({
      url: '/api/v2/pipelines/ops',
      body: {
        settings_version: 5,
        max_snoozes: 4,
        max_snooze_hours: 12,
        stages: [
          { id: 'o1', requirements: [] },
          { id: 'o2', requirements: [{ kind: 'owner_done' }, { kind: 'check', settings: { rubric: 'Packed and labeled' } }, { kind: 'ok', who_oks: 'people_only' }] },
        ],
      },
    });
  });

  it('a snooze limit past the most the server takes holds Save back', async () => {
    backend(REC, []);
    show(<PipelinePage pipeline="ops" fresh={false} />, '/tasks/ops/edit');
    fireEvent.change(await screen.findByRole('spinbutton', { name: 'Max snoozes' }), { target: { value: '500' } });
    expect(screen.getByText('From 1 to 100')).toBeTruthy();
    const save = screen.getByRole('button', { name: 'Save' });
    expect(save.hasAttribute('disabled') || save.getAttribute('aria-disabled') === 'true').toBe(true);
  });

  it('saves Skip this stage when inside the pipeline’s one save, as a stage that had no rule when it was read', async () => {
    backend(REC, []);
    const router = show(<PipelinePage pipeline="ops" fresh={false} />, '/tasks/ops/edit');
    const packing = await open('Packing');
    fireEvent.change(within(step(packing, 'Skip this stage when…')).getByRole('textbox', { name: 'Skip this stage when…' }), { target: { value: ' Only a gift card ' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(posts).toHaveLength(1));
    expect(posts[0]!.url).toBe('/api/v2/pipelines/ops');
    const [inbox, packed] = posts[0]!.body.stages as Record<string, unknown>[];
    expect(inbox).not.toHaveProperty('skip_rule');
    expect(packed!.skip_rule).toEqual({ question: 'Only a gift card' });
    await waitFor(() => expect(router.state.location.pathname).toBe('/tasks/ops'));
  });

  it('clears a skip and adds the gate it conflicts with in one request, at the rule as it was read', async () => {
    backend(REC, [SKIP]);
    show(<PipelinePage pipeline="ops" fresh={false} />, '/tasks/ops/edit');
    const packing = await open('Packing');
    const skip = (await within(step(packing, 'Skip this stage when…')).findByDisplayValue('Only a gift card')) as HTMLTextAreaElement;
    fireEvent.click(within(step(packing, 'Hard gates')).getByRole('button', { name: 'Add hard gate' }));
    expect((await screen.findByRole('menuitem', { name: /PR merged/ })).getAttribute('aria-disabled')).toBe('true');
    fireEvent.keyDown(document.activeElement ?? document.body, { key: 'Escape' });
    fireEvent.change(skip, { target: { value: '' } });
    fireEvent.click(within(step(packing, 'Hard gates')).getByRole('button', { name: 'Add hard gate' }));
    const merged = await screen.findByRole('menuitem', { name: /PR merged/ });
    await waitFor(() => expect(merged.getAttribute('aria-disabled')).not.toBe('true'));
    fireEvent.click(merged);
    expect(within(step(packing, 'Skip this stage when…')).getByText(/Packing has PR merged, which nobody moves a task past/)).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(posts).toHaveLength(1));
    expect(posts[0]).toMatchObject({
      url: '/api/v2/pipelines/ops',
      body: {
        settings_version: 5,
        stages: [{ id: 'o1' }, { id: 'o2', requirements: [{ kind: 'owner_done' }, { kind: 'item', source: 'github', condition: 'pr_merged' }], skip_rule: { question: '', rule_id: 'sr9', revision: 3 } }],
      },
    });
  });

  it('a skip someone changed since it was read refuses the save and keeps every edit; Save again goes at the rule as it is now', async () => {
    let rules = [SKIP];
    serve((url, method) => {
      if (method === 'GET' && url === '/api/v2/pipelines/ops') return { status: 200, body: { pipeline: REC } };
      if (method === 'GET' && url.startsWith('/api/v2/stage-rules')) return rulesOf(rules);
      if (url === '/api/v2/pipelines/ops' && posts.length === 1) {
        rules = [{ ...SKIP, jev: 'Gift cards and stickers', revision: 4 }];
        return { status: 409, body: { error: { code: 'rule_changed', detail: 'Someone changed Skip this stage when on Packing since you read it. Read it again.' } } };
      }
      return { status: 200, body: { pipeline: { ...REC, settings_version: 6 } } };
    });
    const router = show(<PipelinePage pipeline="ops" fresh={false} />, '/tasks/ops/edit');
    fireEvent.change(await screen.findByRole('textbox', { name: 'Goal' }), { target: { value: 'Faster' } });
    const packing = await open('Packing');
    const skip = await within(step(packing, 'Skip this stage when…')).findByDisplayValue('Only a gift card');
    fireEvent.change(skip, { target: { value: 'Only a gift card or a sticker' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    expect(await screen.findByText(/Someone changed Skip this stage when since you read it. Yours is kept/)).toBeTruthy();
    expect(posts[0]!.body.stages).toMatchObject([{ id: 'o1' }, { id: 'o2', skip_rule: { question: 'Only a gift card or a sticker', rule_id: 'sr9', revision: 3 } }]);
    expect(router.state.location.pathname).toBe('/tasks/ops/edit');
    expect((within(step(packing, 'Skip this stage when…')).getByRole('textbox', { name: 'Skip this stage when…' }) as HTMLTextAreaElement).value).toBe('Only a gift card or a sticker');
    expect((screen.getAllByRole('textbox', { name: 'Goal' })[0] as HTMLInputElement).value).toBe('Faster');
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(posts).toHaveLength(2));
    expect(posts[1]!.body).toMatchObject({ goal: 'Faster', stages: [{ id: 'o1' }, { id: 'o2', skip_rule: { question: 'Only a gift card or a sticker', rule_id: 'sr9', revision: 4 } }] });
    await waitFor(() => expect(router.state.location.pathname).toBe('/tasks/ops'));
  });

  it('after a refused skip, a question changed back to the one first read still goes over theirs', async () => {
    let rules = [SKIP];
    serve((url, method) => {
      if (method === 'GET' && url === '/api/v2/pipelines/ops') return { status: 200, body: { pipeline: REC } };
      if (method === 'GET' && url.startsWith('/api/v2/stage-rules')) return rulesOf(rules);
      if (url === '/api/v2/pipelines/ops' && posts.length === 1) {
        rules = [{ ...SKIP, jev: 'Gift cards and stickers', revision: 4 }];
        return { status: 409, body: { error: { code: 'rule_changed', detail: 'Someone changed Skip this stage when on Packing since you read it.' } } };
      }
      return { status: 200, body: { pipeline: { ...REC, settings_version: 6 } } };
    });
    show(<PipelinePage pipeline="ops" fresh={false} />, '/tasks/ops/edit');
    const packing = await open('Packing');
    const skip = await within(step(packing, 'Skip this stage when…')).findByDisplayValue('Only a gift card');
    fireEvent.change(skip, { target: { value: 'Only a sticker' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await screen.findByText(/Yours is kept/);
    await waitFor(() => expect(skip.hasAttribute('disabled') || skip.getAttribute('aria-disabled') === 'true').toBe(false));
    fireEvent.change(skip, { target: { value: 'Only a gift card' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(posts).toHaveLength(2));
    expect(posts[1]!.body.stages).toMatchObject([{ id: 'o1' }, { id: 'o2', skip_rule: { question: 'Only a gift card', rule_id: 'sr9', revision: 4 } }]);
  });

  /** The record with ids on Packing's requirements, as the server reads them, and theirs a save later. */
  const IDS = { ...REC, stages: [REC.stages[0], { ...REC.stages[1], requirements: [{ id: 'r1', kind: 'owner_done' }, { id: 'c1', kind: 'check', settings: { rubric: 'Packed' } }] }] };
  const clashWith = (theirs: Record<string, unknown>) => {
    let read = 0;
    serve((url, method) => {
      if (method === 'GET' && url === '/api/v2/pipelines/ops') return { status: 200, body: { pipeline: read++ === 0 ? IDS : theirs } };
      if (method === 'GET' && url.startsWith('/api/v2/stage-rules')) return rulesOf([]);
      if (url === '/api/v2/pipelines/ops' && posts.length === 1) return { status: 409, body: { error: { code: 'task_changed', detail: 'The pipeline changed since you looked.' } } };
      return { status: 200, body: { pipeline: { ...theirs, settings_version: 7 } } };
    });
  };
  const editRubric = async (text: string) => {
    show(<PipelinePage pipeline="ops" fresh={false} />, '/tasks/ops/edit');
    const packing = await open('Packing');
    fireEvent.change(within(step(packing, 'Ready to leave when…')).getByRole('textbox', { name: 'Ready to leave when…' }), { target: { value: text } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await screen.findByRole('button', { name: 'Save mine' });
  };

  it('Save mine puts this editor’s check on theirs, keeping the Person OK they added meanwhile', async () => {
    const theirs = { ...IDS, settings_version: 6, stages: [IDS.stages[0], { ...IDS.stages[1], requirements: [...IDS.stages[1]!.requirements, { id: 'r2', kind: 'ok', who_oks: 'people_only' }] }] };
    clashWith(theirs);
    await editRubric('Packed and labeled');
    fireEvent.click(screen.getByRole('button', { name: 'Save mine' }));
    await waitFor(() => expect(posts).toHaveLength(2));
    expect(posts[1]!.body).toMatchObject({
      settings_version: 6,
      stages: [{ id: 'o1' }, { id: 'o2', requirements: [{ id: 'r1', kind: 'owner_done' }, { id: 'c1', kind: 'check', settings: { rubric: 'Packed and labeled' } }, { id: 'r2', kind: 'ok', who_oks: 'people_only' }] }],
    });
  });

  it('Save mine reads a check cleared here and removed by them as the same removal, not a clash', async () => {
    const theirs = { ...IDS, settings_version: 6, stages: [IDS.stages[0], { ...IDS.stages[1], requirements: [{ id: 'r1', kind: 'owner_done' }] }] };
    clashWith(theirs);
    await editRubric('');
    fireEvent.click(screen.getByRole('button', { name: 'Save mine' }));
    await waitFor(() => expect(posts).toHaveLength(2));
    expect(screen.queryByText(/You both changed/)).toBeNull();
    expect((posts[1]!.body.stages as Record<string, unknown>[])[1]!.requirements).toEqual([{ id: 'r1', kind: 'owner_done' }]);
  });

  it('Save mine waits when both changed the same check, and says which', async () => {
    const theirs = { ...IDS, settings_version: 6, stages: [IDS.stages[0], { ...IDS.stages[1], requirements: [{ id: 'r1', kind: 'owner_done' }, { id: 'c1', kind: 'check', settings: { rubric: 'Packed today' } }] }] };
    clashWith(theirs);
    await editRubric('Packed and labeled');
    fireEvent.click(screen.getByRole('button', { name: 'Save mine' }));
    expect(await screen.findByText(/You both changed Decision model check on Packing/)).toBeTruthy();
    const mine = screen.getByRole('button', { name: 'Save mine' });
    expect(mine.hasAttribute('disabled') || mine.getAttribute('aria-disabled') === 'true').toBe(true);
    expect(posts).toHaveLength(1);
  });

  it('while a save is out nothing on the page can change, so no edit is lost when it lands', async () => {
    let land: (r: Response) => void = () => {};
    vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
      const method = init?.method ?? 'GET';
      if (method === 'POST') {
        posts.push({ url: String(url), body: JSON.parse(String(init?.body)) });
        return new Promise<Response>((resolve) => (land = resolve));
      }
      const body = String(url).startsWith('/api/v2/stage-rules') ? { items: [], built_in: [], may_add: true } : { pipeline: REC };
      return new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });
    });
    show(<PipelinePage pipeline="ops" fresh={false} />, '/tasks/ops/edit');
    const packing = await open('Packing');
    fireEvent.change(screen.getAllByRole('textbox', { name: 'Goal' })[0]!, { target: { value: 'Faster' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(posts).toHaveLength(1));
    const off = (el: HTMLElement) => el.hasAttribute('disabled') || el.getAttribute('aria-disabled') === 'true';
    await waitFor(() => expect(off(screen.getAllByRole('textbox', { name: 'Goal' })[0]!)).toBe(true));
    expect(off(within(step(packing, 'Skip this stage when…')).getByRole('textbox', { name: 'Skip this stage when…' }))).toBe(true);
    expect(off(within(step(packing, 'Ready to leave when…')).getByRole('textbox', { name: 'Ready to leave when…' }))).toBe(true);
    expect(within(packing).queryByRole('button', { name: 'Add hard gate' })).toBeNull();
    expect(off(screen.getByRole('spinbutton', { name: 'Max snoozes' }))).toBe(true);
    land(new Response(JSON.stringify({ pipeline: { ...REC, goal: 'Faster', settings_version: 6 } }), { status: 200, headers: { 'Content-Type': 'application/json' } }));
    await waitFor(() => expect(posts).toHaveLength(1));
  });

  it('the first stage cannot take a skip: the reason stands in place of the question', async () => {
    backend(REC, []);
    show(<PipelinePage pipeline="ops" fresh={false} />, '/tasks/ops/edit');
    const inbox = await open('Inbox');
    const skip = step(inbox, 'Skip this stage when…');
    expect(within(skip).queryByRole('textbox')).toBeNull();
    expect(within(skip).getByText("Inbox is the pipeline's first stage: a new task would skip it as it is filed.")).toBeTruthy();
  });

  it('one the record says may not change the pipeline changes nothing on it, though the board listing says they may', async () => {
    backend({ ...REC, may_change: false, max_snoozes: 3 }, [SKIP]);
    show(<PipelinePage pipeline="ops" fresh={false} />, '/tasks/ops/edit');
    const off = (el: HTMLElement) => el.hasAttribute('disabled') || el.getAttribute('aria-disabled') === 'true';
    const snoozes = (await screen.findByRole('spinbutton', { name: 'Max snoozes' })) as HTMLInputElement;
    expect(snoozes.value).toBe('3');
    expect(off(snoozes)).toBe(true);
    expect(off(screen.getByRole('textbox', { name: 'Goal' }))).toBe(true);
    expect(off(screen.getByRole('textbox', { name: 'Prefix' }))).toBe(true);
    expect(off(screen.getByRole('combobox', { name: 'Manager' }))).toBe(true);
    expect(off(screen.getByRole('button', { name: 'Add stage' }))).toBe(true);
    expect(off(screen.getByRole('button', { name: 'Save' }))).toBe(true);
    const packing = await open('Packing');
    expect(off(within(packing).getAllByRole('textbox', { name: 'Name' })[0]!)).toBe(true);
    expect(off(within(packing).getByRole('textbox', { name: 'Goal' }))).toBe(true);
    expect(off(within(packing).getByRole('combobox', { name: 'Owner' }))).toBe(true);
    expect(off(within(packing).getByRole('spinbutton', { name: 'Limit' }))).toBe(true);
    expect(off(within(packing).getByRole('switch', { name: 'Side' }))).toBe(true);
    fireEvent.click(within(packing).getByRole('button', { name: 'More, Packing' }));
    for (const name of ['Move up', 'Move down', 'Remove stage']) expect((await screen.findByRole('menuitem', { name })).getAttribute('aria-disabled')).toBe('true');
    fireEvent.keyDown(document.activeElement ?? document.body, { key: 'Escape' });
    const skip = await within(step(packing, 'Skip this stage when…')).findByDisplayValue('Only a gift card');
    expect(off(skip)).toBe(true);
    expect(within(packing).queryByRole('button', { name: 'Add hard gate' })).toBeNull();
    expect(within(packing).queryByRole('button', { name: 'Test on last 5 tasks' })).toBeNull();
  });
});
