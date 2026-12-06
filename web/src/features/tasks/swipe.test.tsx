import { QueryClientProvider, queryOptions, useQuery } from '@tanstack/react-query';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { keys, queryClient } from '@/data';
import { Swipe } from '@/kit/Swipe';
import { Toasts } from '@/kit/Toast';
import type { ForYouRow } from './needs';
import type { Pipeline, TaskItem, TaskPage } from './queries';
import { snoozeSide, StepSwipe, stepsOf, tomorrowMorning, unsnoozeAskSide, unsnoozeTaskSide } from './swipe';

/* Swipe on lists (P10): a linear pipeline's work-stage pill moves a task one stage on or back, past the last to Done;
   the Undo bar shows only for a move the server saved, and takes it back at the version that move answered. A refusal
   every unmet rule of which may be pushed past asks for Move anyway; a hold says why and has no Undo. For you snoozes
   until tomorrow; Snoozed unsnoozes. Made-up rows; every answer is stubbed. */

const DEV: Pipeline = {
  id: 'dev',
  name: 'Dev',
  owner: null,
  manager: 'bot:gm',
  done: { id: 'dev-done', name: 'Done' },
  closed: { id: 'dev-closed', name: 'Closed' },
  mayChange: true,
  stages: [
    { id: 's1', name: 'On deck' },
    { id: 'side', name: 'Parked', side: true },
    { id: 's2', name: 'In progress' },
    { id: 's3', name: 'Bot QA' },
  ],
};
const task = (stage: string, version = 3): TaskItem => ({
  id: 't7',
  number: 7,
  title: 'Ship the export',
  status: 'open',
  pipeline_id: 'dev',
  stage_id: stage,
  owner_id: null,
  labels: [],
  turn: null,
  updated_at: '2026-11-29T09:00:00Z',
  version,
});

type Reply = { status?: number; body: unknown };
let posts: { url: string; body: Record<string, unknown> }[] = [];
let marks: Record<string, unknown>[] = [];
let calls: string[] = [];
let replies: Record<string, Reply[]> = {};

const json = ({ status = 200, body }: Reply) => new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
const refuse = (code: string, detail: string, missing: string[] = []): Reply => ({ status: 409, body: { error: { code, detail, missing, version: 3 } } });
const saved = (stage: string | null, version: number, status = 'open'): Reply => ({ body: { task: { ...task(stage ?? 's3', version), status }, moved: true, version } });

beforeAll(() => queryClient.setDefaultOptions({ queries: { ...queryClient.getDefaultOptions().queries, retry: false } }));
beforeEach(() => {
  posts = [];
  marks = [];
  calls = [];
  replies = {};
  queryClient.clear();
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    const u = new URL(String(url), 'http://x');
    calls.push(`${init?.method ?? 'GET'} ${u.pathname}`);
    if (init?.method === 'POST') posts.push({ url: u.pathname, body: JSON.parse(String(init.body ?? '{}')) as Record<string, unknown> });
    if (init?.method === 'PUT' && u.pathname === '/api/v2/inbox/marks') marks.push(JSON.parse(String(init.body ?? '{}')) as Record<string, unknown>);
    const next = replies[`${init?.method ?? 'GET'} ${u.pathname}`]?.shift();
    return json(next ?? { body: {} });
  });
});
afterEach(() => vi.unstubAllGlobals());

const answer = (route: string, ...r: Reply[]) => (replies[route] = [...(replies[route] ?? []), ...r]);
const MOVE = 'POST /api/v2/tasks/t7/move';

function stageRow(t: TaskItem, p = DEV) {
  queryClient.setQueryData<TaskPage>(keys.tasks.list({ pipeline: 'dev', stage: t.stage_id }), { tasks: [t], cursor: '' });
  render(
    <QueryClientProvider client={queryClient}>
      <Toasts />
      <StepSwipe t={t} p={p}>
        <a href="#t7">{t.title}</a>
      </StepSwipe>
    </QueryClientProvider>,
  );
}

const bar = async (text: string) => (await screen.findByText(text)).closest('.toast') as HTMLElement;

describe('which stage pills swipe', () => {
  it('a linear pipeline’s work stages: back one and on one, past the last to Done; side stages and others never', () => {
    expect(stepsOf(DEV, 's1')).toEqual({ back: null, next: DEV.stages[2] });
    expect(stepsOf(DEV, 's2')).toEqual({ back: DEV.stages[0], next: DEV.stages[3] });
    expect(stepsOf(DEV, 's3')).toEqual({ back: DEV.stages[2], next: 'done' });
    expect(stepsOf(DEV, 'side')).toBeNull();
    // no manager, or one work stage (General, Support): a category pipeline, no swipe
    expect(stepsOf({ ...DEV, manager: null }, 's2')).toBeNull();
    expect(stepsOf({ ...DEV, stages: [DEV.stages[0]!, DEV.stages[1]!] }, 's1')).toBeNull();
  });

  it('snoozes For you until tomorrow at 8:00 local', () => {
    const at = new Date(tomorrowMorning(new Date(2026, 10, 30, 22, 15)));
    expect([at.getFullYear(), at.getMonth(), at.getDate(), at.getHours(), at.getMinutes()]).toEqual([2026, 11, 1, 8, 0]);
  });
});

describe('a stage pill', () => {
  it('moves on one stage at the version shown, and its Undo moves it back at the saved move’s version', async () => {
    answer(MOVE, saved('s3', 8), saved('s2', 9));
    stageRow(task('s2'));
    expect(screen.getByRole('button', { name: 'Back to On deck' })).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Move to Bot QA' }));
    const toast = await bar('Moved to Bot QA');
    expect(posts).toEqual([{ url: '/api/v2/tasks/t7/move', body: { to: 's3', version: 3 } }]);
    fireEvent.click(within(toast).getByRole('button', { name: 'Undo' }));
    await waitFor(() => expect(posts).toHaveLength(2));
    expect(posts[1]!.body).toEqual({ to: 's2', version: 8 });
  });

  it('on the last work stage is Done, and its Undo is the Done’s own (reopen, undo, its version)', async () => {
    answer(MOVE, saved('s3', 12, 'done'));
    stageRow(task('s3', 11));
    fireEvent.click(screen.getByRole('button', { name: 'Done' }));
    const toast = await bar('Done');
    expect(posts[0]!.body).toEqual({ to: 'done', version: 11 });
    fireEvent.click(within(toast).getByRole('button', { name: 'Undo' }));
    await waitFor(() => expect(posts).toHaveLength(2));
    expect(posts[1]!.body).toEqual({ to: 'reopen', undo: true, version: 12 });
  });

  it('the first stage has no back: only on', () => {
    stageRow(task('s1'));
    expect(screen.queryByRole('button', { name: /^Back to/ })).toBeNull();
    expect(screen.getByRole('button', { name: 'Move to In progress' })).toBeTruthy();
  });

  it('a company rule’s hold saved nothing: it says why, with no Undo', async () => {
    answer(MOVE, { body: { task: task('s2'), held: { id: 'h1', operation: 'move', outcome: 'blocked', reviewer: null, rules: [], text: 'Moves wait for review' } } });
    stageRow(task('s2'));
    fireEvent.click(screen.getByRole('button', { name: 'Move to Bot QA' }));
    const toast = await bar('Moves wait for review');
    expect(within(toast).queryByRole('button', { name: 'Undo' })).toBeNull();
  });

  it('what is missing, every rule of it pushable: Move anyway with a reason, then the Undo bar', async () => {
    answer(MOVE, refuse('task_not_met', 'Not met: QA report', ['QA report: not approved']), saved('s3', 8));
    stageRow(task('s2'));
    fireEvent.click(screen.getByRole('button', { name: 'Move to Bot QA' }));
    const dialog = await screen.findByRole('dialog', { name: 'Move to Bot QA?' });
    expect(within(dialog).getByText('QA report: not approved')).toBeTruthy();
    const go = within(dialog).getByRole('button', { name: 'Move anyway' }) as HTMLButtonElement;
    expect(go.disabled).toBe(true);
    fireEvent.change(within(dialog).getByLabelText('Why'), { target: { value: 'Checked by hand' } });
    fireEvent.click(go);
    await bar('Moved to Bot QA');
    expect(posts[1]!.body).toEqual({ to: 's3', version: 3, why: 'Checked by hand' });
    await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Move to Bot QA?' })).toBeNull());
  });

  it('a rule that can’t be pushed past offers no Move anyway: the row springs back with why', async () => {
    answer(MOVE, refuse('task_no_push_past', "PR merged can't be pushed past. Move back or close."));
    stageRow(task('s2'));
    fireEvent.click(screen.getByRole('button', { name: 'Move to Bot QA' }));
    await screen.findByText("PR merged can't be pushed past.");
    expect(screen.queryByRole('dialog', { name: 'Move to Bot QA?' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Undo' })).toBeNull();
  });

  it('an Undo the server refuses (the task changed since) says why', async () => {
    answer(MOVE, saved('s3', 8), refuse('task_changed', 'The task changed since'));
    stageRow(task('s2'));
    fireEvent.click(screen.getByRole('button', { name: 'Move to Bot QA' }));
    fireEvent.click(within(await bar('Moved to Bot QA')).getByRole('button', { name: 'Undo' }));
    await screen.findByText('The task changed since');
  });
});

describe('a swipe sends what the row showed', () => {
  const LIST = keys.tasks.list({ pipeline: 'dev', stage: 's2' });
  const OTHER = keys.tasks.list({ pipeline: 'dev' });

  it('the rendered row’s version and stage, never a newer cached one; Move anyway sends the same; Undo goes back from that stage', async () => {
    answer(MOVE, refuse('task_not_met', 'Not met: QA report', ['QA report: not approved']), saved('s3', 8), saved('s2', 9));
    const t = task('s2', 3);
    stageRow(t);
    // another list read since holds the task at a newer version
    queryClient.setQueryData<TaskPage>(OTHER, { tasks: [task('s2', 6)], cursor: '' });
    fireEvent.click(screen.getByRole('button', { name: 'Move to Bot QA' }));
    const dialog = await screen.findByRole('dialog', { name: 'Move to Bot QA?' });
    expect(posts[0]!.body).toEqual({ to: 's3', version: 3 });
    queryClient.setQueryData<TaskPage>(OTHER, { tasks: [task('s1', 9)], cursor: '' });
    fireEvent.change(within(dialog).getByLabelText('Why'), { target: { value: 'Checked by hand' } });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Move anyway' }));
    const toast = await bar('Moved to Bot QA');
    expect(posts[1]!.body).toEqual({ to: 's3', version: 3, why: 'Checked by hand' });
    fireEvent.click(within(toast).getByRole('button', { name: 'Undo' }));
    await waitFor(() => expect(posts).toHaveLength(3));
    expect(posts[2]!.body).toEqual({ to: 's2', version: 8 });
  });

  it('a late receipt never writes over what the lists hold now: they are read again instead', async () => {
    answer(MOVE, saved('s3', 5));
    stageRow(task('s2', 3));
    // the stream brought a newer change before the move's answer
    queryClient.setQueryData<TaskPage>(LIST, { tasks: [task('s3', 6)], cursor: '' });
    fireEvent.click(screen.getByRole('button', { name: 'Move to Bot QA' }));
    await bar('Moved to Bot QA');
    expect(queryClient.getQueryData<TaskPage>(LIST)?.tasks[0]?.version).toBe(6);
    expect(queryClient.getQueryState(LIST)?.isInvalidated).toBe(true);
  });

  it('a read already on its way is let finish, never cut', async () => {
    answer(MOVE, saved('s3', 8));
    let signal: AbortSignal | undefined;
    let land!: (page: TaskPage) => void;
    // the list as a page reads it, its read held on its way
    const read = queryOptions({
      queryKey: LIST,
      staleTime: 0,
      queryFn: ({ signal: s }) => {
        // the first read, the one on its way when the move lands
        signal ??= s;
        return new Promise<TaskPage>((done) => (land = done));
      },
    });
    function Probe() {
      const page = useQuery(read).data;
      return <span>{`read v${page?.tasks[0]?.version}`}</span>;
    }
    const t = task('s2', 3);
    // the list was read before: its read again as the page shows is on its way
    queryClient.setQueryData<TaskPage>(LIST, { tasks: [t], cursor: '' });
    render(
      <QueryClientProvider client={queryClient}>
        <Toasts />
        <Probe />
        <StepSwipe t={t} p={DEV}>
          <a href="#t7">{t.title}</a>
        </StepSwipe>
      </QueryClientProvider>,
    );
    await waitFor(() => expect(signal).toBeDefined());
    fireEvent.click(screen.getByRole('button', { name: 'Move to Bot QA' }));
    await waitFor(() => expect(posts).toHaveLength(1));
    expect(signal!.aborted).toBe(false);
    await act(async () => land({ tasks: [task('s3', 8)], cursor: '' }));
    await bar('Moved to Bot QA');
    expect(signal!.aborted).toBe(false);
    expect(await screen.findByText('read v8')).toBeTruthy();
  });

  it('an Undo the stage it goes back to refuses (what is missing on the fresh visit) says why', async () => {
    answer(MOVE, saved('s1', 8), refuse('task_not_met', 'Not met: Spec approved.'));
    stageRow(task('s2', 3));
    fireEvent.click(screen.getByRole('button', { name: 'Back to On deck' }));
    fireEvent.click(within(await bar('Moved to On deck')).getByRole('button', { name: 'Undo' }));
    await waitFor(() => expect(posts[1]!.body).toEqual({ to: 's2', version: 8 }));
    const said = await bar('Not met: Spec approved.');
    expect(said.textContent).toContain("Couldn't undo");
  });
});

describe('a pipeline’s Snoozed pill', () => {
  const UNSNOOZE = 'POST /api/v2/tasks/t7/unsnooze';
  const later = new Date(Date.now() + 3 * 86_400_000).toISOString();

  function snoozedRow(t: TaskItem, detail?: { version: number; snooze: { until: string | null; waiting_for_reply?: boolean } | null }) {
    if (detail) queryClient.setQueryData(keys.tasks.detail(t.id), { id: t.id, ...detail });
    render(
      <QueryClientProvider client={queryClient}>
        <Toasts />
        <Swipe right={unsnoozeTaskSide(t, DEV)}>
          <a href="#t7">{t.title}</a>
        </Swipe>
      </QueryClientProvider>,
    );
  }

  it('unsnoozes with no read first; Undo puts back the plain timed snooze the row showed, at the version Unsnooze answered', async () => {
    answer(UNSNOOZE, { body: { task: task('s2', 5) } });
    snoozedRow(task('s2', 4), { version: 4, snooze: { until: later } });
    fireEvent.click(screen.getByRole('button', { name: 'Unsnooze' }));
    const toast = await bar('Unsnoozed');
    expect(calls.filter((c) => !c.startsWith('GET /api/v2/tasks?'))[0]).toBe(UNSNOOZE);
    expect(calls).not.toContain('GET /api/v2/tasks/t7');
    fireEvent.click(within(toast).getByRole('button', { name: 'Undo' }));
    await waitFor(() => expect(posts[1]).toEqual({ url: '/api/v2/tasks/t7/snooze', body: { until: later, version: 5 } }));
  });

  it('an Unsnooze tapped while the press’s read of the task is still out waits for it, and its Undo puts the snooze back', async () => {
    answer(UNSNOOZE, { body: { task: task('s2', 5) } });
    let land: (detail: unknown) => void = () => {};
    // the row's press began the read (Archived), which has not answered yet
    void queryClient.prefetchQuery({ queryKey: keys.tasks.detail('t7'), queryFn: () => new Promise((done) => (land = done)) });
    snoozedRow(task('s2', 4));
    fireEvent.click(screen.getByRole('button', { name: 'Unsnooze' }));
    await act(async () => land({ id: 't7', version: 4, snooze: { until: later } }));
    const toast = await bar('Unsnoozed');
    fireEvent.click(within(toast).getByRole('button', { name: 'Undo' }));
    await waitFor(() => expect(posts[1]).toEqual({ url: '/api/v2/tasks/t7/snooze', body: { until: later, version: 5 } }));
  });

  it.each([
    ['on ice (no end)', { version: 4, snooze: { until: null } }],
    ['waiting on a reply', { version: 4, snooze: { until: later, waiting_for_reply: true } }],
    ['read at another version', { version: 3, snooze: { until: later } }],
    ['never read', undefined],
  ])('a snooze %s is never put back as a timed one: no Undo', async (_name, detail) => {
    answer(UNSNOOZE, { body: { task: task('s2', 5) } });
    snoozedRow(task('s2', 4), detail);
    fireEvent.click(screen.getByRole('button', { name: 'Unsnooze' }));
    const toast = await bar('Unsnoozed');
    expect(within(toast).queryByRole('button', { name: 'Undo' })).toBeNull();
    expect(posts).toHaveLength(1);
  });
});

describe('For you and Snoozed', () => {
  const askRow = (snoozable: boolean): ForYouRow => ({
    key: 'v1:r1',
    id: 't7',
    task: { id: 't7', number: 7, title: 'Ship the export', pipeline_id: 'dev', stage_id: 's2', owner_id: null, stuck: false, since: '2026-11-29T09:00:00Z' },
    entry: { id: 'v1:r1', wait: 'r1', line: 'Ship it?', snoozable },
    entries: [{ id: 'v1:r1', wait: 'r1', line: 'Ship it?', snoozable }],
  });

  function forYou(row: ForYouRow) {
    const left = snoozeSide(row);
    render(
      <QueryClientProvider client={queryClient}>
        <Toasts />
        <Swipe left={left}>
          <a href="#t7">Ship it?</a>
        </Swipe>
      </QueryClientProvider>,
    );
    return left;
  }

  // the item's version, from the Inbox's Tasks lane, which a snooze holds
  const inboxHas = () => answer('GET /api/v2/inbox', { body: { items: [{ item_ref: 'ask:v1:r1', item_version: 'iv1' }], next_cursor: null } });

  it('snoozes an ask until tomorrow once the server takes it, and Undo brings it back', async () => {
    inboxHas();
    forYou(askRow(true));
    fireEvent.click(screen.getByRole('button', { name: 'Snooze until tomorrow' }));
    const toast = await bar('Snoozed until tomorrow');
    expect(marks[0]).toEqual({ item_ref: 'ask:v1:r1', state: 'snoozed', until: tomorrowMorning(), expected_version: 'iv1' });
    fireEvent.click(within(toast).getByRole('button', { name: 'Undo' }));
    await waitFor(() => expect(marks[1]).toEqual({ item_ref: 'ask:v1:r1', clear_state: true }));
  });

  it('a row the server says may not be snoozed does not swipe', () => {
    expect(forYou(askRow(false))).toBeUndefined();
    expect(screen.queryByRole('button')).toBeNull();
  });

  it('a row without a task snoozes as the server allows it (snoozable), and not before it says so', () => {
    const request = (extra: object) => ({ key: 'access:r1', id: 'access:r1', request: { id: 'access:r1', kind: 'access', line: 'Read access', since: '2026-11-29T09:00:00Z', ...extra } }) as unknown as ForYouRow;
    expect(snoozeSide(request({}))).toBeUndefined();
    expect(snoozeSide(request({ snoozable: true }))).toBeDefined();
    expect(snoozeSide(request({ snoozable: false }))).toBeUndefined();
  });

  it('Snoozed: unsnoozes, and Undo snoozes it again until it would have ended', async () => {
    const right = unsnoozeAskSide('v1:r1', '2026-12-04T08:00:00.000Z');
    render(
      <QueryClientProvider client={queryClient}>
        <Toasts />
        <Swipe right={right}>
          <a href="#t7">Ship it?</a>
        </Swipe>
      </QueryClientProvider>,
    );
    fireEvent.click(screen.getByRole('button', { name: 'Unsnooze' }));
    const toast = await bar('Unsnoozed');
    expect(marks[0]).toEqual({ item_ref: 'ask:v1:r1', clear_state: true });
    inboxHas();
    await act(async () => fireEvent.click(within(toast).getByRole('button', { name: 'Undo' })));
    await waitFor(() => expect(marks[1]).toEqual({ item_ref: 'ask:v1:r1', state: 'snoozed', until: '2026-12-04T08:00:00.000Z', expected_version: 'iv1' }));
  });

  it('Snoozed: Undo snoozes again at the version the row was drawn at, with no read of the Inbox', async () => {
    const right = unsnoozeAskSide('v1:r1', '2026-12-04T08:00:00.000Z', 'iv-drawn');
    render(
      <QueryClientProvider client={queryClient}>
        <Toasts />
        <Swipe right={right}>
          <a href="#t7">Ship it?</a>
        </Swipe>
      </QueryClientProvider>,
    );
    fireEvent.click(screen.getByRole('button', { name: 'Unsnooze' }));
    const toast = await bar('Unsnoozed');
    await act(async () => fireEvent.click(within(toast).getByRole('button', { name: 'Undo' })));
    await waitFor(() => expect(marks[1]).toEqual({ item_ref: 'ask:v1:r1', state: 'snoozed', until: '2026-12-04T08:00:00.000Z', expected_version: 'iv-drawn' }));
    expect(calls).not.toContain('GET /api/v2/inbox');
  });
});
