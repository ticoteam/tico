import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRouter, RouterProvider } from '@tanstack/react-router';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { useState, type ReactNode } from 'react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { Pipeline } from '@/features/tasks/routing';
import { Details } from './Details';
import type { TaskData } from './queries';
import { singleStage, stageSlot, stepsOf, titleTags, viewOf } from './shell';
import { StageSheet } from './StageSheet';
import type { Tab } from './tabs';

/* The task's shell (paradigms v3.2): what its address opens, the crumb's stage slot, the stage sheet's moves (Back,
   Next, Done, Close, Reopen with a reason, Unsnooze, a held move asking "Move anyway"), and Details' Pages and files. */

const { run } = vi.hoisted(() => ({ run: vi.fn(async (..._args: unknown[]): Promise<{ ok: boolean; error?: string }> => ({ ok: true })) }));
vi.mock('@/actions', async (orig) => ({ ...(await orig<object>()), run }));

const stage = (id: string, name: string, side = false) => ({ id, name, side });
const DEV: Pipeline = {
  id: 'dev',
  name: 'Dev',
  stages: [stage('deck', 'On Deck'), stage('prog', 'In progress'), stage('rej', 'Rejected', true), stage('bot', 'Bot QA'), stage('human', 'Human QA'), stage('ready', 'Release ready')],
  owner: null,
  done: null,
  closed: null,
  mayChange: true,
};
const GENERAL: Pipeline = { ...DEV, id: 'gen', name: 'General', stages: [stage('todo', 'To do')] };

const task = (more: Partial<TaskData> = {}): TaskData =>
  ({
    id: 't1',
    number: 12,
    title: '(B) (SHIP ASAP) – Turn on web Sentry',
    status: 'open',
    pipeline_id: 'dev',
    pipeline: { id: 'dev', name: 'Dev' },
    stage_id: 'human',
    stage: { id: 'human', name: 'Human QA' },
    owner_id: 'bot:ro',
    requester_id: 'human:me',
    labels: [],
    created_at: '2026-11-01T10:00:00Z',
    documents: [],
    to_leave: [],
    waits: [],
    links: [],
    runs: [],
    children: [],
    parent: null,
    can_comment: true,
    mover: true,
    ...more,
  }) as unknown as TaskData;

function wrap(node: ReactNode, pipelines: Pipeline[] = [DEV, GENERAL]) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  client.setQueryData(['pipelines'], pipelines);
  client.setQueryData(['me'], { id: 'human:me', email: '', role: 'person', slug: null });
  client.setQueryData(['directory'], { actors: [], byId: {} });
  return render(<QueryClientProvider client={client}>{node}</QueryClientProvider>);
}
/** Under a router, as Details draws (its links, the open task's words). */
function routed(node: ReactNode, at = '/tasks?task=12') {
  const router = createRouter({ routeTree: createRootRoute({ component: () => node }), history: createMemoryHistory({ initialEntries: [at] }) });
  return wrap(<RouterProvider router={router} />);
}
const sheet = () => screen.getByRole('dialog', { name: 'Dev' });

beforeEach(() => {
  run.mockReset();
  run.mockResolvedValue({ ok: true });
  vi.stubGlobal('fetch', async () => new Response(JSON.stringify({ files: [] }), { status: 200, headers: { 'Content-Type': 'application/json' } }));
});

describe('what the address opens', () => {
  it('Comments by default and for an old chat link, Details by name, and any other tab as a preview over Comments', () => {
    expect(viewOf(undefined)).toEqual({ view: 'comments' });
    expect(viewOf('chat')).toEqual({ view: 'comments' });
    expect(viewOf('details')).toEqual({ view: 'details' });
    expect(viewOf('release-report')).toEqual({ view: 'comments', preview: 'release-report' });
    // a page called "Comments" keeps its slug: its preview, and its approval, stay reachable
    expect(viewOf('comments')).toEqual({ view: 'comments', preview: 'comments' });
  });
});

describe('the crumb and its steps', () => {
  it('names the stage while open, else the state: Snoozed with its day, Done, Closed', () => {
    expect(stageSlot(task())).toBe('Human QA');
    expect(stageSlot(task({ snoozed: true, snooze: { by: 'human:me', until: '2026-12-07T12:00:00', why: null } }))).toBe('Snoozed · Mon');
    expect(stageSlot(task({ status: 'done' }))).toBe('✓ Done');
    expect(stageSlot(task({ status: 'closed' }))).toBe('Closed');
  });

  it('steps over side stages, and has none past either end or off the open stages', () => {
    expect(stepsOf(DEV.stages, task()).back?.name).toBe('Bot QA');
    expect(stepsOf(DEV.stages, task({ stage_id: 'prog' })).next?.name).toBe('Bot QA');
    expect(stepsOf(DEV.stages, task({ stage_id: 'deck' })).back).toBeNull();
    expect(stepsOf(DEV.stages, task({ stage_id: 'ready' })).next).toBeNull();
    expect(stepsOf(DEV.stages, task({ status: 'done' }))).toEqual({ back: null, next: null });
    expect(singleStage(GENERAL.stages)).toBe(true);
    expect(singleStage(DEV.stages)).toBe(false);
  });

  it('reads the tags written before a title, keeping square-bracket ids in it', () => {
    expect(titleTags('(B) (SHIP ASAP) – Turn on web Sentry')).toEqual(['B', 'SHIP ASAP']);
    expect(titleTags('[ID-4] Fix (the) checkout')).toEqual([]);
  });
});

describe('the stage sheet', () => {
  it('Back and Next name their stages and move there; Done and Close move the task to them', async () => {
    wrap(<StageSheet t={task()} onClose={() => undefined} />);
    const s = sheet();
    expect(within(s).getByRole('list', { name: 'Stages' }).querySelectorAll('li')).toHaveLength(6);
    fireEvent.click(within(s).getByRole('button', { name: 'Back to Bot QA' }));
    await waitFor(() => expect(run).toHaveBeenLastCalledWith('task.move', { task: 't1', to: 'bot' }, { via: 'click' }));
    fireEvent.click(within(s).getByRole('button', { name: 'Next: Release ready' }));
    await waitFor(() => expect(run).toHaveBeenLastCalledWith('task.move', { task: 't1', to: 'ready' }, { via: 'click' }));
    fireEvent.click(within(s).getByRole('button', { name: '✓ Done' }));
    await waitFor(() => expect(run).toHaveBeenLastCalledWith('task.move', { task: 't1', to: 'done' }, { via: 'click' }));
    fireEvent.click(within(s).getByRole('button', { name: 'Close' }));
    await waitFor(() => expect(run).toHaveBeenLastCalledWith('task.move', { task: 't1', to: 'closed' }, { via: 'click' }));
  });

  it('a move the stage holds for what is missing asks Move anyway with a reason, and sends it', async () => {
    run.mockResolvedValueOnce({ ok: false, error: 'task_not_met: Not met: QA report.\n- QA report: not approved' });
    wrap(<StageSheet t={task()} onClose={() => undefined} />);
    fireEvent.click(within(sheet()).getByRole('button', { name: 'Next: Release ready' }));
    const held = await screen.findByRole('dialog', { name: 'Move to Release ready?' });
    expect(within(held).getByText('QA report: not approved')).toBeTruthy();
    const anyway = within(held).getByRole('button', { name: 'Move anyway' });
    expect(anyway).toHaveProperty('disabled', true);
    fireEvent.change(within(held).getByRole('textbox'), { target: { value: 'Signed off in the call' } });
    fireEvent.click(anyway);
    await waitFor(() => expect(run).toHaveBeenLastCalledWith('task.moveAnyway', { task: 't1', to: 'ready', why: 'Signed off in the call' }, { via: 'click' }));
  });

  it('a move shown at once and refused later still asks Move anyway: the sheet stays until the move settles', async () => {
    let refuse!: (r: { ok: boolean; error?: string }) => void;
    run.mockImplementationOnce(() => new Promise((done) => (refuse = done)));
    const closed = vi.fn();
    // the task as its cache has it: the move shows at once, and the refusal puts it back
    function Moving() {
      const [t, setT] = useState(task());
      moved = setT;
      return <StageSheet t={t} onClose={closed} />;
    }
    let moved!: (t: TaskData) => void;
    wrap(<Moving />);
    fireEvent.click(within(sheet()).getByRole('button', { name: 'Next: Release ready' }));
    act(() => moved(task({ stage_id: 'ready', stage: { id: 'ready', name: 'Release ready' } as TaskData['stage'] })));
    expect(closed).not.toHaveBeenCalled();
    await act(async () => {
      refuse({ ok: false, error: 'task_not_met: Not met: QA report.\n- QA report: not approved' });
      moved(task());
    });
    expect(await screen.findByRole('dialog', { name: 'Move to Release ready?' })).toBeTruthy();
    expect(closed).not.toHaveBeenCalled();
  });

  it('a requirement that cannot be pushed past stays blocked: Move anyway goes', async () => {
    run.mockResolvedValueOnce({ ok: false, error: 'task_not_met: Not met: PR merged.\n- PR merged: open' });
    run.mockResolvedValueOnce({ ok: false, error: "task_no_push_past: PR merged can't be pushed past. Move back or close.\n- PR merged: open" });
    wrap(<StageSheet t={task()} onClose={() => undefined} />);
    fireEvent.click(within(sheet()).getByRole('button', { name: 'Next: Release ready' }));
    const held = await screen.findByRole('dialog', { name: 'Move to Release ready?' });
    fireEvent.change(within(held).getByRole('textbox'), { target: { value: 'Ship it' } });
    fireEvent.click(within(held).getByRole('button', { name: 'Move anyway' }));
    await waitFor(() => expect(within(held).queryByRole('button', { name: 'Move anyway' })).toBeNull());
    expect(within(held).getByText("PR merged can't be pushed past. Move back or close.")).toBeTruthy();
  });

  it('a done task reopens only with a reason, and shows no stages to move between', async () => {
    wrap(<StageSheet t={task({ status: 'done' })} onClose={() => undefined} />);
    const s = sheet();
    expect(within(s).queryByRole('list', { name: 'Stages' })).toBeNull();
    expect(within(s).queryByRole('button', { name: '✓ Done' })).toBeNull();
    fireEvent.click(within(s).getByRole('button', { name: 'Reopen' }));
    const ask = await screen.findByRole('dialog', { name: 'Reopen it?' });
    fireEvent.change(within(ask).getByRole('textbox'), { target: { value: 'Errors came back' } });
    fireEvent.click(within(ask).getByRole('button', { name: 'Reopen' }));
    await waitFor(() => expect(run).toHaveBeenLastCalledWith('task.move', { task: 't1', to: 'reopen', why: 'Errors came back' }, { via: 'click' }));
  });

  it('a snoozed task shows Unsnooze in place of Done and Close', async () => {
    wrap(<StageSheet t={task({ snoozed: true })} onClose={() => undefined} />);
    expect(within(sheet()).queryByRole('button', { name: 'Close' })).toBeNull();
    fireEvent.click(within(sheet()).getByRole('button', { name: 'Unsnooze' }));
    await waitFor(() => expect(run).toHaveBeenLastCalledWith('task.snooze', { task: 't1', until: null }, { via: 'click' }));
  });

  it('a one-stage pipeline shows only Done and Close', () => {
    wrap(<StageSheet t={task({ pipeline_id: 'gen', pipeline: { id: 'gen', name: 'Dev' } as TaskData['pipeline'], stage_id: 'todo', stage: { id: 'todo', name: 'To do' } as TaskData['stage'] })} onClose={() => undefined} />);
    const s = sheet();
    expect(within(s).queryByRole('list', { name: 'Stages' })).toBeNull();
    expect(within(s).queryByRole('button', { name: /^Back to|^Next:/ })).toBeNull();
    expect(within(s).getByRole('button', { name: '✓ Done' })).toBeTruthy();
    expect(within(s).getByRole('button', { name: 'Close' })).toBeTruthy();
  });
});

describe('Details', () => {
  it('counts the pages and files that had tabs of their own, each opening in the preview sheet, with the title tags as labels', async () => {
    const things: Tab[] = [
      { slug: 'release-report', label: 'Release report', mark: 'ask', doc: { file_id: 'f1', name: 'Release report', version: 2 } as Tab['doc'] },
      { slug: 'checks-pdf', label: 'checks', file: { id: 'f2', name: 'checks.pdf', current_version: 1, versions: [], mime: 'application/pdf', archived: false } as unknown as Tab['file'] },
    ];
    routed(<Details t={task()} things={things} />);
    const files = await screen.findByRole('region', { name: 'Pages and files' });
    expect(within(files).getByText('2')).toBeTruthy();
    fireEvent.click(within(files).getByRole('button', { name: /Pages and files/ }));
    const report = await within(files).findByRole('link', { name: /Release report/ });
    expect(report.getAttribute('href')).toBe('/tasks/dev/12/release-report');
    expect(within(screen.getByText('Labels').parentElement!).getByText('SHIP ASAP')).toBeTruthy();
  });

  it('opens a requirement about a page from its row with that ask, keeps a plain check a row, and folds what is met into one row', async () => {
    const doc = { file_id: 'f1', name: 'Release report', title: 'Release report', kind: 'page', version: 2, versions: [], state: 'pending' };
    const to_leave = [
      { requirement_id: 'r1', line: 'OK the release report', met: false, may: ['ok', 'no'], who: 'human:me', approval: { file_id: 'f1' } },
      { requirement_id: 'r2', line: 'Checks pass', met: false, may: [], who: 'github' },
      { requirement_id: 'r3', line: 'Tests written', met: true, may: [], who: 'github' },
    ];
    const things: Tab[] = [{ slug: 'release-report', label: 'Release report', mark: 'ask', doc: doc as unknown as Tab['doc'] }];
    routed(<Details t={task({ to_leave, documents: [doc] } as unknown as Partial<TaskData>)} things={things} />);
    const leave = await screen.findByRole('region', { name: 'Done when' });
    // a checklist under its progress: one of the three met
    expect(within(leave).getByText('1 of 3')).toBeTruthy();
    expect(within(leave).getByRole('progressbar').getAttribute('aria-valuenow')).toBe('1');
    const review = await within(leave).findByRole('link', { name: /OK the release report/ });
    expect(review.getAttribute('href')).toBe('/tasks/dev/12/release-report?ask=r1');
    expect(within(review).getByText('Review ›')).toBeTruthy();
    expect(within(leave).getByText('Checks pass').closest('a')).toBeNull();
    expect(within(leave).queryByText('Tests written')).toBeNull();
    fireEvent.click(within(leave).getByRole('button', { name: /1 met/ }));
    expect(within(leave).getByText('Tests written')).toBeTruthy();
  });

  it('one fact a row, Stage among them opening the stage sheet; the foot is the number and Facts', async () => {
    routed(<Details t={task({ title: 'Turn on web Sentry' })} stage />);
    fireEvent.click(await screen.findByRole('button', { name: 'Stage: Human QA' }));
    expect(sheet()).toBeTruthy();
    const keys = [...document.querySelectorAll('.dt-now .dt-k')].map((k) => k.textContent);
    expect(keys).toEqual(['Owner', 'Requester', 'Stage', 'Due', 'Opened']);
    const foot = document.querySelector('.dt-foot')!;
    expect(foot.textContent).toBe('#12Facts');
  });

  it('leaves Stage out where the head carries the crumb', async () => {
    routed(<Details t={task()} />);
    await screen.findByText('Requester');
    expect(screen.queryByRole('button', { name: /^Stage: / })).toBeNull();
  });

  it('names each role the owner or the requester holds, but not their plain human role', async () => {
    routed(<Details t={task({ roles: { human: ['human:me'], approver: ['human:me'] } } as unknown as Partial<TaskData>)} />);
    const roles = (await screen.findByText('Roles')).parentElement!;
    expect(roles.textContent).toContain('You (approver)');
    expect(roles.textContent).not.toContain('(human)');
  });

  it('a page opened from a requirement keeps the agent session open beside it', async () => {
    const doc = { file_id: 'f1', name: 'Release report', title: 'Release report', kind: 'page', version: 2, versions: [], state: 'pending' };
    const to_leave = [{ requirement_id: 'r1', line: 'OK the release report', met: false, may: ['ok', 'no'], who: 'human:me', approval: { file_id: 'f1' } }];
    const things: Tab[] = [{ slug: 'release-report', label: 'Release report', mark: 'ask', doc: doc as unknown as Tab['doc'] }];
    routed(<Details t={task({ to_leave, documents: [doc] } as unknown as Partial<TaskData>)} things={things} />, '/tasks?task=12&task.session=bot%3Aqa');
    const leave = await screen.findByRole('region', { name: 'Done when' });
    const review = await within(leave).findByRole('link', { name: /OK the release report/ });
    const href = new URL(review.getAttribute('href')!, 'http://x');
    expect([href.pathname, href.searchParams.get('ask'), href.searchParams.get('session')]).toEqual(['/tasks/dev/12/release-report', 'r1', 'bot:qa']);
  });
});
