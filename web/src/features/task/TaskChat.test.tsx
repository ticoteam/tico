import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRouter, RouterProvider } from '@tanstack/react-router';
import { act, cleanup, render, screen, waitFor, within } from '@testing-library/react';
import type { ReactNode } from 'react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { ActionsRoot } from '@/actions';
import type { Aim, AimChanges, StreamAsk } from '@/conversation';
import { queryClient } from '@/data';
import { openTasksOver } from '@/lib';
// eslint-disable-next-line no-restricted-imports -- the test hands the chat a stream event, as the shell's startLive does
import { dispatch, installPatchers } from '@/live/patch';
import { onAnswered, type Answered } from './answered';
import { TaskChat } from './TaskPage';

vi.mock('@/live/follow', () => ({ useFollow: vi.fn() }));
vi.mock('@/tico/dot', () => ({ Dot: () => <span className="dot" />, dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null } }));
// The conversation itself is tested in its own folder: here, only which one the task's chat opens.
vi.mock('@/conversation', async (actual) => ({
  ...(await actual<Record<string, unknown>>()),
  Conversation: ({ id, title, foot, mentionFirst, view, task, compose, canSend, asks, focus, aim, sendChanges, extra }: { id: string; title: string; foot?: ReactNode; mentionFirst?: readonly string[]; view?: unknown; task?: unknown; compose?: string; canSend?: boolean; asks?: StreamAsk[]; focus?: string | null; aim?: Aim | null; sendChanges?: (c: AimChanges, note: string) => Promise<boolean>; extra?: { id: string }[] }) => (
    <section aria-label={`Chat with ${title}`} data-conversation={id} data-mention-first={mentionFirst?.join(' ')} data-view={JSON.stringify(view ?? null)} data-extra={JSON.stringify((extra ?? []).map((m) => m.id))}
      data-send={JSON.stringify(task ?? null)} data-compose={compose ?? ''} data-can-send={String(canSend ?? true)}
      data-aim={JSON.stringify(aim === undefined ? 'none' : aim && { ...aim, replyTo: aim.replyTo?.id })}
      data-asks={JSON.stringify((asks ?? []).map(({ node: _n, ...a }) => a))} data-focus={focus ?? ''}>
      {/* what waits on the person is drawn in the stream: here, each ask's own part */}
      {asks?.map((a) => (
        <div key={a.key} data-ask={a.key}>
          {a.node}
        </div>
      ))}
      {foot}
      {/* the box's send of a restored Request changes note, as the real one makes it */}
      {sendChanges && (
        <button type="button" onClick={() => void sendChanges({ requirement: 'r1', pin: 'v1' }, 'Shorter')}>
          Note from the box
        </button>
      )}
    </section>
  ),
  MessageBones: () => <div role="status" aria-label="Loading messages" />,
}));

/* Made-up rows only. */
const task = {
  id: 't1',
  number: 12,
  title: 'Fix the sign-in page',
  status: 'open',
  pipeline_id: 'p1',
  pipeline: { id: 'p1', name: 'Product' },
  stage_id: 's2',
  stage: { id: 's2', name: 'Review' },
  owner_id: 'bot:a1',
  conversation_id: 'c7',
  status_line: 'up_next',
  version: 1,
  labels: [],
  documents: [],
  to_leave: [],
  links: [],
};

/** What the server holds: the task's detail and the person's Needs you. */
let detail: Record<string, unknown> = task;
/** What the detail adds beside the task: whether the person may message its agents, its sessions. */
let top: Record<string, unknown> = {};
let needs: unknown[] = [];
/** The task thread's messages. */
let said: unknown[] = [];
/** What the person sent, each body in order. */
let posted: unknown[] = [];
/** The thread read fails this many times before it answers. */
let roomFails = 0;
/** Other tasks' details by id (a "Send:" sub-task). */
let others: Record<string, Record<string, unknown>> = {};

function show(node: ReactNode, at: string, { over = false } = {}) {
  const root = createRootRoute({
    component: () => (
      <>
        <ActionsRoot dot={() => null} fold={() => undefined} />
        {node}
      </>
    ),
  });
  const router = createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: [at] }) });
  // as the app does where a test says so: a task's address opens it over the page it was opened on
  if (over) openTasksOver(router);
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  return router;
}

beforeAll(() => {
  queryClient.setDefaultOptions({ queries: { ...queryClient.getDefaultOptions().queries, retry: false } });
  installPatchers();
});
beforeEach(() => {
  detail = task;
  top = {};
  needs = [];
  said = [];
  posted = [];
  roomFails = 0;
  others = {};
  queryClient.clear();
  queryClient.setQueryData(['me'], { id: 'human:me', email: '', role: 'person', slug: null });
  const actors = [
    { id: 'bot:a1', kind: 'agent', name: 'Birch Builder' },
    { id: 'bot:r2', kind: 'agent', name: 'Rowan Reviewer' },
  ];
  queryClient.setQueryData(['directory'], { actors, byId: Object.fromEntries(actors.map((a) => [a.id, a])) });
  serveRoom({ id: 'c7', task_id: 't1', title: task.title });
});
afterEach(() => vi.unstubAllGlobals());

/** The task's own room (`task_id` is the task), or its owner's main chat (none). */
function serveRoom(room: Record<string, unknown>) {
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    const u = String(url);
    if (init?.method === 'POST') {
      posted.push(JSON.parse(String(init.body)));
      return new Response(JSON.stringify({ comment: { id: 'c9' } }), { status: 200, headers: { 'Content-Type': 'application/json' } });
    }
    if (u.endsWith('/api/v2/threads/c7') && roomFails > 0 && roomFails--)
      return new Response(JSON.stringify({ error: { code: 'refused', detail: 'Refused' } }), { status: 409, headers: { 'Content-Type': 'application/json' } });
    const other = Object.keys(others).find((id) => new RegExp(`/api/v2/tasks/${id}(\\?|$)`).test(u));
    const body = other
      ? { task: others[other], runs: [], children: [] }
      : u.includes('/api/v2/tasks/')
      ? { task: detail, runs: [], children: [], comments: [], events: [], messages: [], has_more: false, ...top }
        : u.includes('/api/v2/needs-you')
        ? { items: needs, version: 'v1', count: needs.length }
        : u.includes('/api/v2/threads/c7/timeline')
        ? { messages: said, next_cursor: null }
        : u.includes('/api/v2/threads/c7')
        ? room
        : {};
    return new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });
  });
}

describe('a task’s chat', () => {
  it.each([
    ['Connect your AI', '/settings/providers'],
    ['Check OpenRouter access', '/library/tools'],
  ])('links the missing connection from the task and drops it once work starts (%s)', async (line, href) => {
    detail = { ...task, turn: { state: 'bot', who: task.owner_id, line, href: '#' + href } };
    show(<TaskChat task="12" />, '/tasks/p1?task=12');
    expect((await screen.findByRole('link', { name: line })).getAttribute('href')).toBe(href);
    act(() => dispatch('tasks', [{ seq: 2, id: 't1', kind: 'run', kinds: ['run'], task: { ...detail, version: 2, status_line: 'working' } }]));
    await waitFor(() => expect(screen.queryByRole('link', { name: line })).toBeNull());
  });

  it('names who has the task and opens their conversation on it @s53', async () => {
    show(<TaskChat task="12" />, '/tasks/p1?task=12');
    const chat = await screen.findByRole('region', { name: 'Chat with Birch Builder' });
    expect(chat.getAttribute('data-conversation')).toBe('c7');
    // The name goes to the owner's page.
    expect(screen.getByRole('link', { name: 'Birch Builder' }).getAttribute('href')).toBe('/team/a1');
  });

  it('lists who asked, who it is for, who has it and its roles’ people first after an @, each once', async () => {
    detail = { ...task, requester_id: 'human:ana', assignee_id: 'bot:r2', roles: { reviewer: ['human:ben', 'bot:a1'] } };
    show(<TaskChat task="12" />, '/tasks/p1?task=12');
    const chat = await screen.findByRole('region', { name: 'Chat with Birch Builder' });
    expect(chat.getAttribute('data-mention-first')).toBe('human:ana bot:r2 bot:a1 human:ben');
  });

  it('names no session under the name in the task’s own chat: the head over it already carries the title', async () => {
    show(<TaskChat task="12" />, '/tasks/p1?task=12');
    await screen.findByRole('region', { name: 'Chat with Birch Builder' });
    expect(screen.queryByRole('link', { name: 'Fix the sign-in page' })).toBeNull();
    expect(screen.queryByText('Main chat')).toBeNull();
  });

  it('says its one status line over the message box, and the next one when the stream sends the task again; queued says nothing', async () => {
    show(<TaskChat task="12" />, '/tasks/p1?task=12');
    const chat = await screen.findByRole('region', { name: 'Chat with Birch Builder' });
    // the chat is named for the task's agent, so the task is read: queued says nothing
    expect(within(chat).queryByText('Up next')).toBeNull();
    act(() => dispatch('tasks', [{ seq: 2, id: 't1', kind: 'run', kinds: ['run'], task: { ...task, version: 2, status_line: 'working' } }]));
    expect(await within(chat).findByText('Working')).toBeTruthy();
  });

  it('says "Main chat" when the task was filed in its owner’s main chat', async () => {
    serveRoom({ id: 'c7', task_id: null, title: 'Chat with Birch Builder' });
    show(<TaskChat task="12" />, '/tasks/p1?task=12');
    await screen.findByText('Main chat');
    expect(screen.queryByRole('link', { name: 'Fix the sign-in page' })).toBeNull();
  });
});

describe('what waits on the person, drawn in Comments', () => {
  const asksOf = (el: HTMLElement) => JSON.parse(el.getAttribute('data-asks') ?? '[]') as { key: string; who?: string }[];

  it('aims the box at a Reply to the newest comment asking the person they have not answered, else @ the owner, else @ the assignee', async () => {
    const aimOf = async () => {
      const chat = await screen.findByRole('region', { name: /^Chat with / });
      await waitFor(() => expect(chat.getAttribute('data-aim')).not.toBe('"none"'));
      return JSON.parse(chat.getAttribute('data-aim')!) as Record<string, unknown> | null;
    };
    // a fresh page for each task: what the last one read is gone
    const again = (next: Record<string, unknown>) => {
      cleanup();
      const [me, directory] = [queryClient.getQueryData(['me']), queryClient.getQueryData(['directory'])];
      queryClient.clear();
      queryClient.setQueryData(['me'], me);
      queryClient.setQueryData(['directory'], directory);
      detail = next;
      show(<TaskChat task="12" />, '/tasks/p1?task=12');
    };
    const asking = (id: string, seq: number, sender: string, body: string, asks: string) => ({ id, seq, sender_id: sender, body, created_at: `2026-11-30T1${seq}:00:00Z`, refs: { asks } });
    // the newest of two asking them; one asking someone else never sets it
    said = [asking('msg1', 1, 'bot:r2', 'Keep the old page?', 'human:me'), asking('msg2', 2, 'bot:r2', 'Ship it on Friday morning?', 'human:me'), asking('msg3', 3, 'bot:a1', 'Can Pat check?', 'human:pat')];
    show(<TaskChat task="12" />, '/tasks/p1?task=12');
    await waitFor(async () => expect((await aimOf())?.key).toBe('reply:msg2'));
    expect(await aimOf()).toEqual({ key: 'reply:msg2', who: 'bot:r2', words: 'Ship it on…', replyTo: 'msg2' });
    // once they post after it, nothing asks them: @ the owner, as its @ list writes it
    said = [...said, { id: 'msg4', seq: 4, sender_id: 'human:me', body: 'Yes, Friday.', created_at: '2026-11-30T14:00:00Z', refs: {} }];
    again({ ...task, assignee_id: 'bot:r2' });
    expect(await aimOf()).toEqual({ key: 'at:bot:a1', who: 'bot:a1', at: '@Birch Builder' });
    // their own task: @ the assignee
    again({ ...task, owner_id: 'human:me', assignee_id: 'bot:r2' });
    expect(await aimOf()).toEqual({ key: 'at:bot:r2', who: 'bot:r2', at: '@Rowan Reviewer' });
    // their own, and theirs to do: no one
    again({ ...task, owner_id: 'human:me', assignee_id: 'human:me' });
    expect(await aimOf()).toBeNull();
  });

  it('sends a note restored with its draft as Request changes, and goes on as after any answer', async () => {
    const heard: (Answered | null)[] = [];
    const stop = onAnswered((a) => heard.push(a));
    try {
      show(<TaskChat task="12" />, '/tasks/p1?task=12');
      const chat = await screen.findByRole('region', { name: 'Chat with Birch Builder' });
      act(() => within(chat).getByRole('button', { name: 'Note from the box' }).click());
      await waitFor(() => expect(posted.at(-1)).toEqual({ value: 'no', note: 'Shorter' }));
      await waitFor(() => expect(heard).toHaveLength(1));
    } finally {
      stop();
    }
  });

  it('draws an OK waiting on the person as a row of its own in Comments, its card answering it there', async () => {
    const ok = { requirement_id: 'r1', kind: 'ok', line: 'OK the release?', met: false, may: ['ok', 'no'], shows: [], asked_by: 'bot:r2', answer: null, standing: 'waiting', who: 'human:me' };
    detail = { ...task, to_leave: [ok], waits: [{ state: 'person', who: 'human:me', line: 'OK the release?', requirement_id: 'r1', since: '2026-11-30T09:00:00Z', until: null, ask: true }] };
    show(<TaskChat task="12" />, '/tasks/p1?task=12');
    const chat = await screen.findByRole('region', { name: 'Chat with Birch Builder' });
    await waitFor(() => expect(asksOf(chat)).toEqual([{ key: 'r1', who: 'bot:r2', at: '2026-11-30T09:00:00Z', bare: true }]));
    expect(await within(chat).findByRole('button', { name: /Approve/ })).toBeTruthy();
  });

  const okOn = (rid: string, more: Record<string, unknown> = {}) => ({ requirement_id: rid, kind: 'ok', line: `OK ${rid}?`, met: false, may: ['ok', 'no'], shows: [], asked_by: 'bot:r2', answer: null, standing: 'waiting', who: 'human:me', ...more });

  it('draws one row per OK waiting on the person, each Review › opening its own thing with its own ask', async () => {
    const docs = [
      { file_id: 'f1', name: 'spec.md', title: 'Spec', kind: 'page', version: 1 },
      { file_id: 'f2', name: 'plan.md', title: 'Plan', kind: 'page', version: 1 },
    ];
    detail = { ...task, documents: docs, to_leave: [okOn('r1', { shows: ['page:f1'] }), okOn('r2', { shows: ['page:f2'] }), okOn('r3')] };
    const router = show(<TaskChat task="12" />, '/tasks/p1?task=12');
    const chat = await screen.findByRole('region', { name: 'Chat with Birch Builder' });
    await waitFor(() => expect(asksOf(chat).map((a) => a.key)).toEqual(['r1', 'r2', 'r3']));
    const reviews = await within(chat).findAllByRole('button', { name: 'Review ›' });
    expect(reviews).toHaveLength(2);
    act(() => reviews[1]!.click());
    await waitFor(() => expect(router.state.location.pathname).toBe('/tasks/p1/12/plan-md'));
    expect(router.state.location.search).toMatchObject({ ask: 'r2' });
  });

  it('flattens the Review › row of the thing open in a computer’s preview to "Reviewing" in place; the others keep Review ›', async () => {
    const docs = [
      { file_id: 'f1', name: 'spec.md', title: 'Spec', kind: 'page', version: 1 },
      { file_id: 'f2', name: 'plan.md', title: 'Plan', kind: 'page', version: 1 },
    ];
    detail = { ...task, documents: docs, to_leave: [okOn('r1', { shows: ['page:f1'] }), okOn('r2', { shows: ['page:f2'] })] };
    show(<TaskChat task="12" />, '/tasks/p1?task=12&task.tab=spec-md');
    const chat = await screen.findByRole('region', { name: 'Chat with Birch Builder' });
    await waitFor(() => expect(within(chat).getAllByRole('button', { name: 'Review ›' })).toHaveLength(1));
    const open = within(chat).getByText('Reviewing').closest('.askcard')!;
    expect(open.classList.contains('is-current')).toBe(true);
    expect(open.getAttribute('data-target')).toBe('task-review:spec-md');
    expect(asksOf(chat).map((a) => a.key)).toEqual(['r1', 'r2']);
    cleanup();
    // on a phone the preview covers the chat: every row keeps Review ›
    document.documentElement.dataset.layout = 'cards';
    try {
      show(<TaskChat task="12" />, '/tasks/p1?task=12&task.tab=spec-md');
      const phone = await screen.findByRole('region', { name: 'Chat with Birch Builder' });
      await waitFor(() => expect(within(phone).getAllByRole('button', { name: 'Review ›' })).toHaveLength(2));
      expect(within(phone).queryByText('Reviewing')).toBeNull();
    } finally {
      delete document.documentElement.dataset.layout;
    }
  });

  it('with two asks about one thing, says "Reviewing" only on the one the preview was opened for, and on neither when none is named', async () => {
    const docs = [{ file_id: 'f1', name: 'spec.md', title: 'Spec', kind: 'page', version: 1 }];
    detail = { ...task, documents: docs, to_leave: [okOn('r1', { shows: ['page:f1'] }), okOn('r2', { shows: ['page:f1'] })] };
    const row = (chat: HTMLElement, rid: string) => chat.querySelector<HTMLElement>(`[data-ask="${rid}"]`)!;
    show(<TaskChat task="12" />, '/tasks/p1?task=12&task.tab=spec-md&task.ask=r2');
    let chat = await screen.findByRole('region', { name: 'Chat with Birch Builder' });
    await waitFor(() => expect(within(row(chat, 'r2')).getByText('Reviewing')).toBeTruthy());
    expect(within(row(chat, 'r1')).getByRole('button', { name: 'Review ›' })).toBeTruthy();
    cleanup();
    show(<TaskChat task="12" />, '/tasks/p1?task=12&task.tab=spec-md');
    chat = await screen.findByRole('region', { name: 'Chat with Birch Builder' });
    await waitFor(() => expect(within(chat).getAllByRole('button', { name: 'Review ›' })).toHaveLength(2));
    expect(within(chat).queryByText('Reviewing')).toBeNull();
  });

  it('hands focus to the top of the preview Review › opened, as its button goes', async () => {
    const docs = [{ file_id: 'f1', name: 'spec.md', title: 'Spec', kind: 'page', version: 1 }];
    detail = { ...task, documents: docs, to_leave: [okOn('r1', { shows: ['page:f1'] })] };
    show(
      <>
        <TaskChat task="12" />
        {/* the preview beside it, as the task's page draws it on a computer */}
        <section className="tv-pane" aria-label="Spec preview">
          <div className="tv-crumb">
            <button type="button" className="tv-crumb-back">
              Details
            </button>
          </div>
        </section>
      </>,
      '/tasks/p1?task=12',
      { over: true },
    );
    const chat = await screen.findByRole('region', { name: 'Chat with Birch Builder' });
    const review = await within(chat).findByRole('button', { name: 'Review ›' });
    review.focus();
    act(() => review.click());
    await waitFor(() => expect(within(chat).getByText('Reviewing')).toBeTruthy());
    await waitFor(() => expect(document.activeElement).toBe(screen.getByRole('button', { name: 'Details' })));
  });

  const needsItem = (id: string, rid: string, shows: string[]) => ({
    kind: 'ask',
    id: `${id}:${rid}`,
    task_id: id,
    line: `OK ${rid}?`,
    since: '2026-11-30T09:00:00Z',
    task: { id, number: 12, title: task.title, pipeline_id: 'p1', stage_id: 's2', owner_id: 'bot:a1' },
    ask: { requirement_id: rid, kind: 'ok', line: `OK ${rid}?`, met: false, asked_by: 'bot:r2', shows, may: ['ok', 'no'] },
  });

  it('keeps the card of a "Send:" task’s other OK on the email the task’s own row draws: no live row draws that very ask', async () => {
    const send = { id: 't5', number: 15, title: 'Send: Records → lee@acme.example', status: 'open' };
    detail = { ...task, to_leave: [okOn('r1', { shows: ['email:s1'] })] };
    top = { children: [send] };
    others = { t5: { ...task, id: 't5', number: 15, title: send.title, conversation_id: null, to_leave: [okOn('r5', { shows: ['email:s5'] }), okOn('r6', { shows: ['email:s1'] })] } };
    needs = [needsItem('t1', 'r1', ['email:s1']), needsItem('t5', 'r5', ['email:s5']), needsItem('t5', 'r6', ['email:s1'])];
    show(<TaskChat task="12" />, '/tasks/p1?task=12');
    const chat = await screen.findByRole('region', { name: 'Chat with Birch Builder' });
    await waitFor(() => expect(within(chat).getAllByRole('button', { name: 'Review ›' })).toHaveLength(2));
    await waitFor(() => expect(JSON.parse(chat.getAttribute('data-extra') ?? '[]')).toEqual(['approval:t5:r6']));
  });

  it('keeps an email’s card while its row says changes were asked: that row is no live Review ›', async () => {
    detail = { ...task, to_leave: [okOn('r1', { shows: ['email:s1'], answer: { id: 'a1', value: 'no', note: 'Shorter', by: 'human:me', at: '2026-11-30T10:00:00Z' } })] };
    needs = [needsItem('t1', 'r1', ['email:s1'])];
    show(<TaskChat task="12" />, '/tasks/p1?task=12');
    const chat = await screen.findByRole('region', { name: 'Chat with Birch Builder' });
    await waitFor(() => expect(asksOf(chat).map((a) => a.key)).toEqual(['r1']));
    await waitFor(() => expect(JSON.parse(chat.getAttribute('data-extra') ?? '[]')).toEqual(['approval:t1:r1']));
    expect(within(chat).queryByRole('button', { name: 'Review ›' })).toBeNull();
  });

  it('draws an email OK once, as its Review › row, never again as an approval card; a "Send:" task’s other OK keeps its card', async () => {
    const send = { id: 't5', number: 15, title: 'Send: Records → lee@acme.example', status: 'open' };
    detail = { ...task, to_leave: [okOn('r1', { shows: ['email:s1'] })] };
    top = { children: [send] };
    others = { t5: { ...task, id: 't5', number: 15, title: send.title, conversation_id: null, to_leave: [okOn('r5')] } };
    needs = [needsItem('t1', 'r1', ['email:s1']), needsItem('t5', 'r5', [])];
    show(<TaskChat task="12" />, '/tasks/p1?task=12');
    const chat = await screen.findByRole('region', { name: 'Chat with Birch Builder' });
    expect(await within(chat).findByRole('button', { name: 'Review ›' })).toBeTruthy();
    await waitFor(() => expect(JSON.parse(chat.getAttribute('data-extra') ?? '[]')).toEqual(['approval:t5:r5']));
  });

  it('keeps an OK’s row while its answer is on its way', async () => {
    detail = { ...task, to_leave: [okOn('r1', { may: [], answer: { id: 'pending', value: 'ok', note: null, by: 'human:me', at: '2026-11-30T12:00:00Z' } })] };
    show(<TaskChat task="12" />, '/tasks/p1?task=12');
    const chat = await screen.findByRole('region', { name: 'Chat with Birch Builder' });
    await waitFor(() => expect(asksOf(chat).map((a) => a.key)).toEqual(['r1']));
  });

  it('lands a link to an OK on its own row, and one already answered nowhere', async () => {
    detail = { ...task, to_leave: [okOn('r1'), okOn('r2'), okOn('r3', { met: true, may: [] })] };
    show(<TaskChat task="12" />, '/tasks/p1?task=12&task.ask=r2');
    expect((await screen.findByRole('region', { name: 'Chat with Birch Builder' })).getAttribute('data-focus')).toBe('r2');
    cleanup();
    show(<TaskChat task="12" />, '/tasks/p1?task=12&task.ask=r3');
    expect((await screen.findByRole('region', { name: 'Chat with Birch Builder' })).getAttribute('data-focus')).toBe('');
  });

  it('lands a link to one message on it, read from the router’s hash, and follows it as it changes', async () => {
    const router = show(<TaskChat task="12" />, '/tasks/p1?task=12#msg-m42');
    const chat = await screen.findByRole('region', { name: 'Chat with Birch Builder' });
    expect(chat.getAttribute('data-focus')).toBe('m42');
    await act(() => router.navigate({ to: '.', search: true as never, hash: 'msg-m43' } as never));
    await waitFor(() => expect(chat.getAttribute('data-focus')).toBe('m43'));
  });

});

describe("a task's comments and its agents' sessions", () => {
  const chat = async () => screen.findByRole('region', { name: /^Chat with / });
  const data = (el: HTMLElement, k: string) => JSON.parse(el.getAttribute(`data-${k}`) ?? 'null');

  it('shows Comments, the whole thread, whose box writes a plain comment that names no agent (it wakes nobody)', async () => {
    top = { can_direct: true };
    show(<TaskChat task="12" />, '/tasks/p1?task=12');
    const c = await chat();
    // every agent's session and the comments, one conversation: no view of the thread
    expect(data(c, 'view')).toBeNull();
    expect(data(c, 'send')).toEqual({ id: 't1' });
    expect(c.getAttribute('data-compose')).toBe('Comment');
  });


  it("opens the agent's session the address names: its name heads it, the box writes to it, ✕ goes back to the comments", async () => {
    top = { can_direct: true, sessions: [{ agent: 'bot:a1', last_seq: 4 }, { agent: 'bot:r2', last_seq: 9 }] };
    const router = show(<TaskChat task="12" />, '/tasks/p1?task=12&task.session=bot%3Ar2');
    const c = await screen.findByRole('region', { name: 'Chat with Rowan Reviewer' });
    expect(data(c, 'view')).toEqual({ session: 'bot:r2' });
    expect(data(c, 'send')).toEqual({ id: 't1', to: 'bot:r2' });
    expect(c.getAttribute('data-can-send')).toBe('true');
    expect(screen.getByRole('link', { name: 'Rowan Reviewer' }).getAttribute('href')).toBe('/team/r2');
    act(() => screen.getByRole('button', { name: 'Back to comments' }).click());
    await waitFor(() => expect(router.state.location.search).toEqual({ task: 12 }));
    expect(data(await screen.findByRole('region', { name: 'Chat with Birch Builder' }), 'view')).toBeNull();
  });

  it('shows a session to someone who may not message its agent, with a box that sends nothing', async () => {
    top = { can_direct: false };
    show(<TaskChat task="12" />, '/tasks/p1?task=12&task.session=bot%3Ar2');
    const c = await screen.findByRole('region', { name: 'Chat with Rowan Reviewer' });
    expect(c.getAttribute('data-can-send')).toBe('false');
  });

  it('has no comments or sessions for a task filed in its owner’s main chat: that chat, as it is', async () => {
    serveRoom({ id: 'c7', task_id: null, title: 'Chat with Birch Builder' });
    show(<TaskChat task="12" />, '/tasks/p1?task=12&task.session=bot%3Ar2');
    const c = await screen.findByRole('region', { name: 'Chat with Birch Builder' });
    expect(data(c, 'view')).toBeNull();
    expect(data(c, 'send')).toEqual({ id: 't1' });
  });
});

describe('a task chat whose thread did not read', () => {
  it('says so with Try again in place of the chat, and opens it when the read works', async () => {
    roomFails = 1;
    show(<TaskChat task="12" />, '/tasks/p1?task=12');
    expect(await screen.findByText("This chat didn't load · request refused")).toBeTruthy();
    expect(screen.queryByRole('status', { name: 'Loading messages' })).toBeNull();
    act(() => screen.getByRole('button', { name: 'Try again' }).click());
    expect(await screen.findByRole('region', { name: 'Chat with Birch Builder' })).toBeTruthy();
  });
});

describe('a task by its number alone', () => {
  it('shows message bones while the task is read', () => {
    vi.stubGlobal('fetch', () => new Promise(() => undefined));
    show(<TaskChat task="12" />, '/tasks/p1?task=12');
    return screen.findByRole('status', { name: 'Loading messages' });
  });
});
