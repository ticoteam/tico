import { notifyManager, QueryClientProvider, QueryObserver } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRouter, RouterProvider } from '@tanstack/react-router';
import { act, fireEvent, render, renderHook, screen, waitFor, within } from '@testing-library/react';
import { useState, type ReactNode } from 'react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { liveText, seedRun, stepRun } from '@/conversation/queries';
import { keys, queryClient } from '@/data';
import { CardsContext } from '@/kit/Popover';
// eslint-disable-next-line no-restricted-imports -- the test hands the page stream frames, as the shell's startLive does
import { dispatch, installPatchers } from '@/live/patch';
import { sessionRunQuery, type TaskData } from './queries';
import { Sessions, SessionRun, sessionsAfter, snapshotRun, useTaskLive, useTaskReadMark, useThreadRead } from './sessions';

/* The Sessions list on a task's Details, the read mark it counts new from, and an agent's run over its session box. */

vi.mock('@/live/follow', () => ({ useFollow: vi.fn(), follow: vi.fn() }));

const t = {
  id: 't1',
  number: 12,
  pipeline_id: 'p1',
  conversation_id: 'c7',
  owner_id: 'bot:a1',
  sessions: [
    { agent: 'bot:a1', last_seq: 4 },
    { agent: 'bot:r2', last_seq: 9 },
  ],
} as unknown as TaskData;

/* A thread's read mark is sent once per page load (conversation markRead): a test that marks one reads its own thread. */
const on = (thread: string) => ({ ...t, conversation_id: thread }) as TaskData;
// Comments reads the task's whole thread: its plain timeline
const commentsOf = (thread: string) => ['thread', thread, 'timeline'];
const comments = commentsOf('c7');
const page = (mark: number, seqs: number[] = [], thread = 'c7') => ({
  pages: [{ messages: seqs.map((seq) => ({ id: `m${seq}`, seq, thread_id: thread, sender_id: 'human:ana', body: 'x' })), next_cursor: null, read_marks: { [thread]: mark } }],
  pageParams: [null],
});

let calls: { url: string; method: string; body: unknown }[] = [];
let run: unknown = null;
/** The task's thread: its own (`task_id` is the task), or its owner's main chat. */
let room: Record<string, unknown> | null = null;

function show(node: ReactNode, at: string, cards = false) {
  const root = createRootRoute({ component: () => <CardsContext value={cards}>{node}</CardsContext> });
  const router = createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: [at] }) });
  return render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
}

beforeAll(() => {
  // the cache tells React at once (the app waits a tick), so fake timers below hold only the page's own wait
  notifyManager.setScheduler((cb) => cb());
  installPatchers();
});
beforeEach(() => {
  calls = [];
  run = null;
  room = null;
  queryClient.clear();
  queryClient.setQueryData(['me'], { id: 'human:me', email: '', role: 'person', slug: null });
  const actors = [
    { id: 'bot:a1', kind: 'agent', name: 'Birch Builder' },
    { id: 'bot:r2', kind: 'agent', name: 'Rowan Reviewer' },
    { id: 'bot:q3', kind: 'agent', name: 'Quill QA' },
  ];
  queryClient.setQueryData(['directory'], { actors, byId: Object.fromEntries(actors.map((a) => [a.id, a])) });
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    calls.push({ url, method: init?.method ?? 'GET', body: typeof init?.body === 'string' ? JSON.parse(init.body) : undefined });
    const thread = /^\/api\/v2\/threads\/([^/?]+)$/.exec(url)?.[1];
    const body = url.includes('/execution') ? { execution: run } : thread ? (room ?? { id: thread, task_id: 't1' }) : {};
    return new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });
  });
});
afterEach(() => vi.unstubAllGlobals());

describe('Sessions', () => {
  it('lists one pill per agent, each opening its session with the address’s other words kept, new past the mark the page opened with', async () => {
    queryClient.setQueryData(comments, page(5));
    show(<Page t={t} />, '/tasks/p1?task=12&list=p1&task.tab=details&task.ask=r-k1');
    const list = await screen.findByRole('region', { name: 'Sessions' });
    // one property of Details' grid: its label, then the agents as pills
    expect(list.querySelector(':scope > .dt-k')?.textContent).toBe('Sessions');
    const builder = within(list).getByRole('link', { name: 'Birch Builder' });
    const reviewer = within(list).getByRole('link', { name: 'Rowan Reviewer' });
    expect([builder, reviewer].map((x) => x.closest('.dt-v') === list.querySelector('.dt-v') && x.classList.contains('dt-sess'))).toEqual([true, true]);
    expect(builder.getAttribute('href')).toBe('/tasks/p1/12/details?ask=r-k1&session=bot%3Aa1');
    // a1's newest (4) is older than the mark (5); r2's (9) is past it
    expect(builder.className).not.toContain('is-unread');
    expect(reviewer.className).toContain('is-unread');
    // the page marks the task read: the rows keep counting from the mark it opened with
    await waitFor(() => expect(calls.some((c) => c.url === '/api/v2/threads/c7/read')).toBe(true));
    expect(within(list).getByRole('link', { name: 'Rowan Reviewer' }).className).toContain('is-unread');
  });

  it('opened again from what it holds, counts nothing it already marked read as new', async () => {
    queryClient.setQueryData(commentsOf('c8'), page(5, [], 'c8'));
    const first = show(<Page t={on('c8')} />, '/tasks/p1/12/details');
    await waitFor(() => expect(calls.find((c) => c.method === 'POST')).toEqual({ url: '/api/v2/threads/c8/read', method: 'POST', body: { seq: 9 } }));
    // the held comments carry the new mark: the next visit opens with it
    expect(queryClient.getQueryData<ReturnType<typeof page>>(commentsOf('c8'))?.pages[0]?.read_marks.c8).toBe(9);
    first.unmount();
    show(<Page t={on('c8')} />, '/tasks/p1/12/details');
    const list = await screen.findByRole('region', { name: 'Sessions' });
    expect(within(list).getByRole('link', { name: 'Rowan Reviewer' }).className).not.toContain('is-unread');
  });

  it('adds an agent at work on the thread before the task read lists it, and on a phone opens the chat card', async () => {
    queryClient.setQueryData(comments, page(5));
    queryClient.setQueryData(['thread', 'c7', 'live'], [{ run: 'r1', bot: 'bot:q3', parts: [], typing: null, doing: 'think', ended: false }]);
    show(<Sessions t={t} />, '/tasks/p1/12/details', true);
    const qa = await screen.findByRole('link', { name: 'Quill QA' });
    expect(qa.getAttribute('href')).toBe('/tasks/p1/12/chat?session=bot%3Aq3');
  });

  it('has none for a task filed in its owner’s main chat, even with an agent at work there', async () => {
    room = { id: 'c7', task_id: null };
    queryClient.setQueryData(['thread', 'c7', 'live'], [{ run: 'r1', bot: 'bot:q3', parts: [], typing: null, doing: 'think', ended: false }]);
    show(<Sessions t={t} />, '/tasks/p1/12/details');
    await waitFor(() => expect(calls.some((c) => c.url === '/api/v2/threads/c7')).toBe(true));
    await act(async () => {});
    expect(screen.queryByRole('region', { name: 'Sessions' })).toBeNull();
  });

  it('shows nothing for a task no agent has a session on', async () => {
    show(<Sessions t={{ ...t, sessions: [] }} />, '/tasks/p1/12/details');
    await act(async () => {});
    expect(screen.queryByRole('region', { name: 'Sessions' })).toBeNull();
  });

  it('keeps the task’s sessions current from its thread’s messages, reading the task again only for what only the server says', async () => {
    const detail = keys.tasks.detail('t1');
    queryClient.setQueryData(detail, t);
    // the task page open on a document: no Details, no Sessions list
    show(<Live t={t} />, '/tasks/p1/12/spec');
    await act(async () => {});
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    try {
      const spy = vi.spyOn(queryClient, 'invalidateQueries');
      const reads = () => spy.mock.calls.filter(([f]) => JSON.stringify(f?.queryKey) === JSON.stringify(detail) && f?.refetchType !== 'none');
      act(() => {
        // a listed agent's own message, a plain comment, and a listed agent's run: all in place
        dispatch('messages', [{ id: 'm20', conversation_id: 'c7', message: { id: 'm20', seq: 20, thread_id: 'c7', session_agent_id: 'bot:r2', body: 'x' } }]);
        dispatch('messages', [{ id: 'm21', conversation_id: 'c7', message: { id: 'm21', seq: 21, thread_id: 'c7', body: 'y' } }]);
        dispatch('runs', [{ run_id: 'a1', conversation_id: 'c7', bot_id: 'r2', state: 'running' }]);
        // another thread's message moves nothing here
        dispatch('messages', [{ id: 'm5', conversation_id: 'c9', message: { id: 'm5', seq: 5, thread_id: 'c9', session_agent_id: 'bot:a1', body: 'z' } }]);
      });
      expect(queryClient.getQueryData<TaskData>(detail)?.sessions).toEqual([
        { agent: 'bot:a1', last_seq: 4 },
        { agent: 'bot:r2', last_seq: 20 },
      ]);
      act(() => {
        vi.advanceTimersByTime(5000);
      });
      expect(reads()).toHaveLength(0);
      // an agent the read does not list, and an @mention in the same frame: one read
      act(() =>
        dispatch('messages', [
          { id: 'm22', conversation_id: 'c7', message: { id: 'm22', seq: 22, thread_id: 'c7', session_agent_id: 'bot:q3', body: 'x' } },
          { id: 'm23', conversation_id: 'c7', message: { id: 'm23', seq: 23, thread_id: 'c7', body: '@Quill look' } },
        ]),
      );
      act(() => {
        vi.advanceTimersByTime(1000);
      });
      expect(reads()).toHaveLength(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it('reads the task again after a read out that may undo a newest message put in place, so the pill stays current', async () => {
    const detail = keys.tasks.detail('t1');
    const answers: ((v: TaskData) => void)[] = [];
    queryClient.setQueryData(detail, t);
    const seen = new QueryObserver(queryClient, { queryKey: detail, queryFn: () => new Promise<TaskData>((done) => answers.push(done)), staleTime: Infinity });
    const stop = seen.subscribe(() => {});
    show(<Live t={t} />, '/tasks/p1/12/spec');
    await act(async () => {});
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    try {
      void seen.refetch();
      expect(answers).toHaveLength(1);
      act(() => dispatch('messages', [{ id: 'm20', conversation_id: 'c7', message: { id: 'm20', seq: 20, thread_id: 'c7', session_agent_id: 'bot:r2', body: 'x' } }]));
      expect(queryClient.getQueryData<TaskData>(detail)?.sessions[1]?.last_seq).toBe(20);
      // the read out answers from before the message: one more read follows it, and its answer holds 20
      await act(async () => answers[0]!(t));
      expect(queryClient.getQueryData<TaskData>(detail)?.sessions[1]?.last_seq).toBe(9);
      await act(() => vi.advanceTimersByTimeAsync(1000));
      await vi.waitFor(() => expect(answers).toHaveLength(2));
      const now = { ...t, sessions: [t.sessions[0]!, { agent: 'bot:r2', last_seq: 20 }] } as TaskData;
      await act(async () => answers[1]!(now));
      expect(queryClient.getQueryData<TaskData>(detail)?.sessions[1]?.last_seq).toBe(20);
    } finally {
      stop();
      vi.useRealTimers();
    }
  });

  it('reads the task again when a waiting job is taken back from a listed agent with no message to show', async () => {
    const detail = keys.tasks.detail('t1');
    const waiting = { ...t, sessions: [...t.sessions, { agent: 'bot:q3', last_seq: null }] } as unknown as TaskData;
    queryClient.setQueryData(detail, waiting);
    show(<Live t={waiting} />, '/tasks/p1/12/spec');
    await act(async () => {});
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    try {
      const spy = vi.spyOn(queryClient, 'invalidateQueries');
      const reads = () => spy.mock.calls.filter(([f]) => JSON.stringify(f?.queryKey) === JSON.stringify(detail) && f?.refetchType !== 'none');
      // a job taken back from an agent whose messages keep its session: nothing to read
      act(() => {
        dispatch('runs', [{ run_id: 'j1', conversation_id: 'c7', bot_id: 'r2', state: 'canceled' }]);
        vi.advanceTimersByTime(1000);
      });
      expect(reads()).toHaveLength(0);
      act(() => {
        dispatch('runs', [{ run_id: 'j2', conversation_id: 'c7', bot_id: 'q3', state: 'canceled' }]);
        vi.advanceTimersByTime(1000);
      });
      expect(reads()).toHaveLength(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it('listens to the task open now when switching tasks without unmounting, its run counts started again', async () => {
    const t2 = { ...t, id: 't2', conversation_id: 'c20' } as unknown as TaskData;
    const detail1 = keys.tasks.detail('t1');
    const detail2 = keys.tasks.detail('t2');
    queryClient.setQueryData(detail1, t);
    queryClient.setQueryData(detail2, t2);
    function Switchable() {
      const [cur, setCur] = useState<TaskData>(t);
      return (
        <>
          <Live t={cur} />
          <button type="button" onClick={() => setCur(t2)}>
            Switch task
          </button>
        </>
      );
    }
    show(<Switchable />, '/tasks/p1/12/spec');
    await act(async () => {});
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    try {
      const invalidateSpy = vi.spyOn(queryClient, 'invalidateQueries');
      const removeSpy = vi.spyOn(queryClient, 'removeQueries');
      const reads = (key: readonly unknown[]) =>
        invalidateSpy.mock.calls.filter(([f]) => JSON.stringify(f?.queryKey) === JSON.stringify(key) && f?.refetchType !== 'none');

      // a run on Task 1 records seen['bot:r2'] = 1
      act(() => {
        dispatch('runs', [{ run_id: 'r-t1', conversation_id: 'c7', bot_id: 'r2', state: 'running' }]);
      });
      fireEvent.click(screen.getByRole('button', { name: 'Switch task' }));
      invalidateSpy.mockClear();
      removeSpy.mockClear();

      // Task 1's thread is no longer listened to
      act(() => {
        dispatch('runs', [{ run_id: 'r-t1b', conversation_id: 'c7', bot_id: 'q3', state: 'running' }]);
        vi.advanceTimersByTime(1000);
      });
      expect(reads(detail1)).toHaveLength(0);

      // the same agent count (1) on Task 2 reads its run again; an agent Task 2 does not list reads Task 2 again
      act(() => {
        dispatch('runs', [{ run_id: 'r-t2', conversation_id: 'c20', bot_id: 'r2', state: 'running' }]);
      });
      expect(removeSpy.mock.calls.some(([f]) => JSON.stringify(f?.queryKey) === JSON.stringify(sessionRunQuery('t2', 'bot:r2').queryKey))).toBe(true);
      expect(reads(detail2)).toHaveLength(0);
      act(() => {
        dispatch('runs', [{ run_id: 'r-t2b', conversation_id: 'c20', bot_id: 'q3', state: 'running' }]);
        vi.advanceTimersByTime(1000);
      });
      expect(reads(detail2)).toHaveLength(1);
    } finally {
      vi.useRealTimers();
    }
  });
});

describe('a task’s sessions from a frame of its thread’s messages', () => {
  const rows = t.sessions;
  const msg = (id: string, m: Record<string, unknown>, e: Record<string, unknown> = {}) => ({ id, conversation_id: 'c7', ...e, message: { id, thread_id: 'c7', body: 'x', ...m } });

  it('moves a listed agent’s newest message in place, never back', () => {
    expect(sessionsAfter(rows, 'c7', [msg('m1', { seq: 30, session_agent_id: 'bot:a1' }), msg('m2', { seq: 3, session_agent_id: 'bot:r2' })])).toEqual({
      sessions: [
        { agent: 'bot:a1', last_seq: 30 },
        { agent: 'bot:r2', last_seq: 9 },
      ],
      unknown: false,
    });
  });

  it('holds the same rows for a plain comment, an edit, another thread or a chat goal', () => {
    const out = sessionsAfter(rows, 'c7', [
      msg('m1', { seq: 31 }),
      msg('m2', { seq: 4, session_agent_id: 'bot:a1', revision: 2 }),
      { id: 'm3', conversation_id: 'c8', message: { id: 'm3', thread_id: 'c8', seq: 1, session_agent_id: 'bot:q3' } },
      { conversation_id: 'c7', goal_id: 'g1' },
    ]);
    expect(out.sessions).toBe(rows);
    expect(out.unknown).toBe(false);
  });

  it('holds a listed agent’s own reply in place: a finished run’s answer adds no session', () => {
    expect(sessionsAfter(rows, 'c7', [msg('m1', { seq: 30, session_agent_id: 'bot:a1', in_reply_to: 'm0' })])).toEqual({
      sessions: [
        { agent: 'bot:a1', last_seq: 30 },
        { agent: 'bot:r2', last_seq: 9 },
      ],
      unknown: false,
    });
  });

  it('leaves to the server an agent it does not list, an @mention, a comment’s reply and a message taken back', () => {
    for (const e of [
      msg('m1', { seq: 31, session_agent_id: 'bot:q3' }),
      msg('m2', { seq: 32, body: 'ask @Rowan' }),
      msg('m3', { seq: 33, in_reply_to: 'm1' }),
      { id: 'm4', conversation_id: 'c7', deleted: true },
    ])
      expect(sessionsAfter(rows, 'c7', [e]).unknown).toBe(true);
  });
});

/** The task page's own subscription (TaskView): its sessions and its agents' runs kept current. */
function Live({ t, own = true }: { t: TaskData; own?: boolean }) {
  useTaskLive(t, own);
  return null;
}

function Marks({ t, own }: { t: TaskData; own: boolean }) {
  useTaskReadMark(t, own);
  return null;
}

/** The task page as the list reads it: it keeps and advances the read mark, Sessions shows the rows. */
const Page = ({ t }: { t: TaskData }) => (
  <>
    <Marks t={t} own />
    <Sessions t={t} />
  </>
);

describe('whether a task’s chat is its own thread', () => {
  const wrapper = ({ children }: { children: ReactNode }) => <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>;

  it('takes the thread’s own read over the task read’s word once it lands: a task since moved into its own room', async () => {
    room = { id: 'c2', task_id: 't1' };
    const { result } = renderHook(() => useThreadRead({ id: 't1', conversation_id: 'c2', own_thread: false, own_thread_of: 'c2' }), { wrapper });
    expect(result.current.own).toBe(false);
    await waitFor(() => expect(result.current.own).toBe(true));
  });

  it('holds no word from a task read said of another conversation: it waits for the thread', async () => {
    const { result } = renderHook(() => useThreadRead({ id: 't1', conversation_id: 'c2', own_thread: false, own_thread_of: 'c1' }), { wrapper });
    expect(result.current.own).toBeUndefined();
    await waitFor(() => expect(result.current.own).toBe(true));
  });
});

describe('one read mark per task', () => {
  it('marks the task read up to its newest message, a comment’s or a session’s, once it kept the mark it opened with', async () => {
    queryClient.setQueryData(commentsOf('c9'), page(3, [2, 6], 'c9'));
    show(<Marks t={on('c9')} own />, '/tasks/p1/12');
    await waitFor(() => expect(calls.find((c) => c.method === 'POST')).toEqual({ url: '/api/v2/threads/c9/read', method: 'POST', body: { seq: 9 } }));
  });

  it('marks a task opened in a tab behind once that tab comes forward, and not after the page has gone', async () => {
    let seen: DocumentVisibilityState = 'hidden';
    Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => seen });
    try {
      queryClient.setQueryData(commentsOf('c10'), page(3, [2, 6], 'c10'));
      const view = show(<Marks t={on('c10')} own />, '/tasks/p1/12');
      await act(async () => {});
      expect(calls.some((c) => c.method === 'POST')).toBe(false);
      seen = 'visible';
      act(() => void document.dispatchEvent(new Event('visibilitychange')));
      expect(calls.filter((c) => c.method === 'POST')).toEqual([{ url: '/api/v2/threads/c10/read', method: 'POST', body: { seq: 9 } }]);
      // gone: the tab coming forward again marks nothing (another task's thread, nothing marked there yet)
      view.unmount();
      queryClient.setQueryData(commentsOf('c11'), page(3, [2, 6], 'c11'));
      seen = 'hidden';
      const other = show(<Marks t={on('c11')} own />, '/tasks/p1/12');
      await act(async () => {});
      other.unmount();
      seen = 'visible';
      act(() => void document.dispatchEvent(new Event('visibilitychange')));
      expect(calls.some((c) => c.url === '/api/v2/threads/c11/read')).toBe(false);
    } finally {
      // back to jsdom's own (always visible)
      delete (document as unknown as Record<string, unknown>).visibilityState;
    }
  });

  it('marks nothing on a task filed in its owner’s main chat', async () => {
    queryClient.setQueryData(['thread', 'c7', 'timeline'], page(3, [2, 6]));
    show(<Marks t={t} own={false} />, '/tasks/p1/12');
    await act(async () => {});
    expect(calls.some((c) => c.method === 'POST')).toBe(false);
  });
});

describe("an agent's run over its session box", () => {
  it('says a run that waits or stopped, and nothing for one that finished', async () => {
    run = { state: 'uncertain', label: 'Stopped — saved for later', bot_id: 'r2' };
    show(<SessionRun t={t} agent="bot:r2" />, '/tasks/p1/12');
    expect(await screen.findByText('Stopped — saved for later')).toBeTruthy();
    expect(calls[0]?.url).toBe('/api/v2/tasks/t1/execution?agent=bot%3Ar2');
  });

  it('draws a run under way when the view opens as its reply so far, and reads it again on each of its job changes', async () => {
    run = { state: 'running', label: 'Working', bot_id: 'r2', attempt_id: 'a9', text: 'Half way through the ledger', parts: [{ kind: 'reply', text: 'Half way through the ledger' }] };
    show(
      <>
        <Live t={t} />
        <SessionRun t={t} agent="bot:r2" />
      </>,
      '/tasks/p1/12',
    );
    const live = () => queryClient.getQueryData<{ run: string; bot: string; parts: string[]; typing: string | null }[]>(['thread', 'c7', 'live']) ?? [];
    await waitFor(() => expect(live()).toEqual([expect.objectContaining({ run: 'a9', bot: 'bot:r2', parts: [], typing: 'Half way through the ledger' })]));
    expect(screen.queryByText('Working')).toBeNull();
    // another agent's change reads nothing; its own job's does, queued ones too
    run = { state: 'queued', label: 'Saved — queued', bot_id: 'r2', attempt_id: 'a9' };
    act(() => dispatch('runs', [{ conversation_id: 'c7', bot_id: 'q3', state: 'queued' }]));
    await act(async () => {});
    expect(calls.filter((c) => c.url.includes('/execution'))).toHaveLength(1);
    act(() => dispatch('runs', [{ conversation_id: 'c7', bot_id: 'r2', state: 'queued' }]));
    expect(await screen.findByText('Saved — queued')).toBeTruthy();
    // the snapshot's run is no longer under way: its row goes
    expect(live()).toEqual([]);
  });

  it('carries on from the reply so far: the stream’s next words join it, and the message that ends it takes its place once', () => {
    const seeded = snapshotRun(
      {
        state: 'running',
        label: 'Working',
        bot_id: 'r2',
        attempt_id: 'a9',
        text: 'Read the ledger.\n\nHalf way',
        parts: [
          { kind: 'reply', text: 'Read the ledger.' },
          { kind: 'tool', text: 'Reading Finance' },
          { kind: 'reply', text: 'Half way' },
        ],
      },
      'bot:r2',
    );
    let runs = [seeded];
    runs = stepRun(runs, { run_id: 'a9', output: { kind: 'delta', payload: { text: ' through the ledger' } } });
    expect(liveText(runs[0]!)).toBe('Read the ledger.\n\nHalf way through the ledger');
    runs = stepRun(runs, { run_id: 'a9', output: { kind: 'message', payload: { text: 'Half way through the ledger.' } } });
    expect(liveText(runs[0]!)).toBe('Read the ledger.\n\nHalf way through the ledger.');
    // a snapshot taken at a tool call: at work, its label said
    expect(snapshotRun({ state: 'running', label: 'Working', bot_id: 'r2', attempt_id: 'a9', parts: [{ kind: 'tool', text: 'Reading Finance' }] }, 'bot:r2')).toEqual(
      expect.objectContaining({ parts: [], typing: null, doing: 'work', label: 'Reading Finance' }),
    );
  });

  it('goes back to thinking from a tool call on a thought, and a thought never types', () => {
    const at = stepRun([], { run_id: 'a9', bot_id: 'r2', state: 'running', at: '2026-11-30T10:00:00.000Z' });
    const working = stepRun(at, { run_id: 'a9', output: { kind: 'tool', label: 'Ran Bash' } });
    expect(working[0]).toEqual(expect.objectContaining({ doing: 'work', label: 'Ran Bash' }));
    const thinking = stepRun(working, { run_id: 'a9', output: { kind: 'delta', compact: true } });
    expect(thinking[0]).toEqual(expect.objectContaining({ doing: 'think', typing: null, label: 'Thinking' }));
    expect(stepRun(thinking, { run_id: 'a9', output: { kind: 'delta', payload: { text: '', delta_kind: 'thought' } } })).toBe(thinking);
  });

  it('counts a run from its start, from its snapshot or its `running` change, a run the stream already drew included', () => {
    const started = '2026-11-30T10:00:00.000Z';
    expect(snapshotRun({ state: 'running', label: 'Working', bot_id: 'r2', attempt_id: 'a9', started_at: started }, 'bot:r2').since).toBe(started);
    // the stream's own `running` change: its time is the start
    const drawn = stepRun([], { run_id: 'a9', bot_id: 'r2', state: 'running', at: started });
    expect(drawn[0]?.since).toBe(started);
    // a run the stream drew from a `leased` change has no start yet; its `running` change gives it one
    const leased = stepRun([], { run_id: 'a9', bot_id: 'r2', state: 'leased', at: '2026-11-30T09:59:00.000Z' });
    expect(leased[0]?.since).toBeUndefined();
    expect(stepRun(leased, { run_id: 'a9', state: 'running', at: started })[0]?.since).toBe(started);
    // seeded after the stream drew it: the stream's row stays and takes the snapshot's start
    queryClient.setQueryData(['thread', 'c9', 'live'], leased);
    seedRun('c9', snapshotRun({ state: 'running', label: 'Working', bot_id: 'r2', attempt_id: 'a9', started_at: started }, 'bot:r2'));
    expect(queryClient.getQueryData<{ since?: string }[]>(['thread', 'c9', 'live'])?.map((r) => r.since)).toEqual([started]);
  });

  it('never brings back a run that ended while its session was closed', async () => {
    run = { state: 'running', label: 'Working', bot_id: 'r2', attempt_id: 'a9', text: 'Half way', parts: [{ kind: 'reply', text: 'Half way' }] };
    function Switch() {
      const [open, setOpen] = useState(true);
      return (
        <>
          <Live t={t} />
          <button type="button" onClick={() => setOpen(!open)}>
            Switch
          </button>
          {open && <SessionRun t={t} agent="bot:r2" />}
        </>
      );
    }
    show(<Switch />, '/tasks/p1/12');
    const live = () => queryClient.getQueryData<{ run: string }[]>(['thread', 'c7', 'live']) ?? [];
    await waitFor(() => expect(live().map((r) => r.run)).toEqual(['a9']));
    // another agent's session opens; meanwhile this agent's run ends and its reply is posted
    fireEvent.click(screen.getByRole('button', { name: 'Switch' }));
    run = { state: 'completed', label: 'Done', bot_id: 'r2', attempt_id: 'a9' };
    act(() => {
      dispatch('runs', [{ run_id: 'a9', conversation_id: 'c7', bot_id: 'r2', state: 'completed' }]);
      dispatch('messages', [{ id: 'm30', conversation_id: 'c7', message: { id: 'm30', seq: 30, thread_id: 'c7', session_agent_id: 'bot:r2', body: 'Done', refs: { turn_id: 'a9' } } }]);
    });
    expect(live()).toEqual([]);
    // the closed session's run is read afresh when it opens, never drawn from before
    expect(queryClient.getQueryState(sessionRunQuery('t1', 'bot:r2').queryKey)).toBeUndefined();
    const reads = calls.filter((c) => c.url.includes('/execution')).length;
    fireEvent.click(screen.getByRole('button', { name: 'Switch' }));
    // not even while it is read
    expect(live()).toEqual([]);
    await waitFor(() => expect(calls.filter((c) => c.url.includes('/execution'))).toHaveLength(reads + 1));
    await act(async () => {});
    expect(live()).toEqual([]);
  });

  it('says nothing while its reply is being written', async () => {
    run = { state: 'running', label: 'Working', bot_id: 'r2' };
    queryClient.setQueryData(['thread', 'c7', 'live'], [{ run: 'r1', bot: 'bot:r2', parts: [], typing: null, doing: 'think', ended: false }]);
    queryClient.setQueryData(['thread', 'c7', 'waits'], { bots: [{ actor: 'bot:r2', name: 'R2', state: 'working', detail: 'Thinking', since: '', run_id: 'r1', fix: null, message_id: 'm1' }], version: 0 });
    show(<SessionRun t={t} agent="bot:r2" />, '/tasks/p1/12');
    await waitFor(() => expect(calls.length).toBe(1));
    expect(screen.queryByText('Working')).toBeNull();
  });
});
