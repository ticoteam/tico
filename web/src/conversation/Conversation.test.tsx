import { notifyManager, QueryClientProvider } from '@tanstack/react-query';
import { act, fireEvent, render, screen, waitFor, cleanup, within } from '@testing-library/react';
import type { ReactNode } from 'react';
import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { keys, queryClient, type Actor } from '@/data';
import { connectionChanged } from '@/data/held';
import { stopLive, upsertMessage, type TimelineData } from '@/live';
import type * as Live from '@/live';
import { Composer } from './Composer';
import { Toasts } from '@/kit/Toast';
import { fmtWhen } from '@/lib/format';
import { Conversation } from './Conversation';
import { jumpTo } from './Outline';
import { Message } from './Message';
import { TicoDot } from './TicoDot';
import { YourTurn } from './Stream';
import { showPageName } from '@/tico/pageName';
import type { Session } from './Session';
import { markRead, waitsQuery, type Timeline } from './queries';
import { feedLines } from '@/tico/feed';
import { doneLines } from './taskDots';
import type { ChatMessage } from './types';

// Read with node's fs (tests load no CSS), as QuestionCard.test.tsx does.
const fs = (await import(/* @vite-ignore */ 'node:' + 'fs')) as { readFileSync(file: URL, encoding: 'utf8'): string };
const here = import.meta.url;

/* The stream, stood in for: handlers register as they do in the app; `emit` applies one frame. A `messages` frame
   first does what live/patch.ts's built-in patcher does (upsert by id into the timeline), then the module's own. */
const { followScope } = vi.hoisted(() => ({ followScope: vi.fn() }));
const handlers = vi.hoisted(() => new Map<string, Set<(batch: unknown[]) => void>>());
vi.mock('@/live', async (actual) => ({
  ...(await actual<typeof Live>()),
  useFollow: followScope,
  onTopic: (topic: string, h: (batch: unknown[]) => void) => {
    const set = handlers.get(topic) ?? new Set();
    handlers.set(topic, set.add(h));
    return () => set.delete(h);
  },
}));
const ran = vi.hoisted(() => vi.fn(async () => ({ ok: true })));
// The run module, not `@/actions`: the registry loads the conversation while `@/actions` itself is still loading.
vi.mock('@/actions/run', async (actual) => ({ ...(await actual<Record<string, unknown>>()), run: ran }));
vi.mock('@/tico/dot', () => ({ Dot: () => <span className="dot" />, dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null } }));

const ME = 'human:me';
const T = 't1';
const key = ['thread', T, 'timeline'];

function emit(topic: string, batch: Record<string, unknown>[]) {
  act(() => {
    if (topic === 'messages')
      for (const e of batch) {
        const data = queryClient.getQueryData<TimelineData>(key);
        if (data && e.message) queryClient.setQueryData(key, upsertMessage(data, T, e.message as ChatMessage));
      }
    for (const h of handlers.get(topic) ?? []) h(batch);
  });
}

// Noon today, a minute apart: the same day whenever the test runs.
const at = (min: number) => new Date(new Date().setHours(12, min, 0, 0)).toISOString();
const msg = (seq: number, sender: string, body: string, extra: Partial<ChatMessage> = {}): ChatMessage => ({
  id: `m${seq}`, seq, thread_id: T, conversation_id: T, sender_id: sender, body, created_at: at(seq), ...extra,
});

function seed(messages: ChatMessage[]) {
  queryClient.setQueryData(['me'], { id: ME, email: '', role: 'person', slug: null });
  queryClient.setQueryData(key, { pages: [{ messages, next_cursor: null, read_marks: { [T]: 2 } }], pageParams: [null] });
}

type Reply = { status: number; body: unknown } | Promise<{ status: number; body: unknown }>;
let posts: { url: string; body: unknown }[] = [];
// each post's Idempotency-Key, by the post
const keyOf = new WeakMap<object, string | null>();
const sends = () => posts.filter((p) => p.url.endsWith('/messages'));
function serve(reply: (url: string) => Reply) {
  vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
    if (init?.method === 'POST') {
      const post = { url, body: typeof init.body === 'string' ? JSON.parse(init.body) : init.body };
      keyOf.set(post, new Headers(init.headers).get('Idempotency-Key'));
      posts.push(post);
    }
    const r = await reply(url);
    return new Response(JSON.stringify(r.body), { status: r.status, headers: { 'Content-Type': 'application/json' } });
  });
}

const FROM = { page: 'tasks', label: 'Tasks', item: { kind: 'pipeline', id: 'engineering' } };
const chat = (id: string) => <Conversation id={id} variant="side" title="Ana" actor="bot:qa" from={FROM} />;
const show = () =>
  render(chat(T), { wrapper: ({ children }) => <QueryClientProvider client={queryClient}>{children}</QueryClientProvider> });

const type = (text: string) => {
  const box = screen.getByRole('textbox', { name: 'Message Ana' });
  fireEvent.change(box, { target: { value: text } });
  fireEvent.keyDown(box, { key: 'Enter' });
};

/* jsdom lays nothing out. A stand-in: every box is 300 tall, every row 50, a scroller is as tall as the virtual
   list's spacer says, its place never passes its end, and scrolling tells its listeners a moment later, as a
   browser does. */
const ROW = 50;
const VIEW = 300;
const layout: Record<string, PropertyDescriptor> = {
  clientHeight: { get: () => VIEW },
  clientWidth: { get: () => 400 },
  offsetHeight: { get: () => ROW },
  scrollHeight: {
    get(this: HTMLElement) {
      return parseFloat((this.querySelector('.vl-space') as HTMLElement | null)?.style.height ?? '') || VIEW;
    },
  },
  scrollTop: {
    get(this: HTMLElement & { _top?: number }) {
      return Math.max(0, Math.min(this._top ?? 0, this.scrollHeight - VIEW));
    },
    set(this: HTMLElement & { _top?: number }, v: number) {
      this._top = v;
    },
  },
  scrollTo: {
    value(this: HTMLElement, o: ScrollToOptions) {
      this.scrollTop = o.top ?? 0;
      queueMicrotask(() => this.dispatchEvent(new Event('scroll')));
    },
  },
};
const saved = Object.keys(layout).map((k) => [k, Object.getOwnPropertyDescriptor(HTMLElement.prototype, k)] as const);

// The cache tells React at once (the app waits a tick), so each step's act() draws it.
beforeAll(() => {
  notifyManager.setScheduler((cb) => cb());
  for (const [k, d] of Object.entries(layout)) Object.defineProperty(HTMLElement.prototype, k, { configurable: true, ...d });
});
afterAll(() => {
  for (const [k, d] of saved) if (d) Object.defineProperty(HTMLElement.prototype, k, d);
    else delete (HTMLElement.prototype as unknown as Record<string, unknown>)[k];
});
beforeEach(() => {
  posts = [];
  seed([msg(1, 'bot:qa', 'Morning'), msg(2, ME, 'Hi')]);
});
afterEach(() => {
  ran.mockClear();
  followScope.mockClear();
  // sends left unsent go with the session, as at a sign-out
  connectionChanged('signed-out');
  queryClient.clear();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe('Conversation', () => {
  it('shows a sent message at once, with the page it came from, and never twice when the stream echoes it', async () => {
    let answer!: (r: { status: number; body: unknown }) => void;
    serve(() => new Promise((res) => (answer = res)));
    show();
    type('Can you check the label?');
    expect(screen.getByText('Can you check the label?')).toBeTruthy();
    expect(sends()[0]).toEqual({ url: `/api/v2/threads/${T}/messages`, body: { text: 'Can you check the label?', refs: { from_page: { page: 'tasks', label: 'Tasks' } } } });

    const real = msg(3, ME, 'Can you check the label?');
    emit('messages', [{ id: real.id, conversation_id: T, message: real }]);
    expect(screen.getAllByText('Can you check the label?')).toHaveLength(1);

    await act(async () => answer({ status: 200, body: real }));
    expect(screen.getAllByText('Can you check the label?')).toHaveLength(1);
  });

  it("sends a task chat's words as a comment on the task, to the session of the agent named, and shows the comment once", async () => {
    const real = msg(3, ME, 'Use the new label');
    serve(() => ({ status: 200, body: { comment: real } }));
    const task = { id: 't1', to: 'bot:qa' };
    render(<Conversation id={T} variant="side" title="Ana" actor="bot:qa" task={task} />, {
      wrapper: ({ children }) => <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>,
    });
    type('Use the new label');
    await waitFor(() => expect(posts).toHaveLength(1));
    expect(posts[0]).toEqual({ url: '/api/v2/tasks/t1/comments', body: { text: 'Use the new label', to: 'bot:qa' } });
    emit('messages', [{ id: real.id, conversation_id: T, message: real }]);
    await waitFor(() => expect(screen.queryByText(/^Not sent/)).toBeNull());
    expect(screen.getAllByText('Use the new label')).toHaveLength(1);
  });

  it('grows a streamed reply in place, then hands it to the posted message', () => {
    show();
    emit('runs', [{ run_id: 'r1', conversation_id: T, bot_id: 'qa', state: 'running' }]);
    // the server's bot status names the run: its row
    emit('threads', [{ kind: 'bot_status', thread_id: T, bots: [{ actor: 'bot:qa', name: 'QA', state: 'working', detail: 'Thinking', since: at(3), run_id: 'r1', fix: null, message_id: 'm2' }] }]);
    const row = document.querySelector('.msg.is-live');
    expect(row?.textContent).toContain('Working…');

    emit('runs', [{ run_id: 'r1', conversation_id: T, output: { kind: 'delta', payload: { text: 'Checking the' } } }]);
    emit('runs', [{ run_id: 'r1', conversation_id: T, output: { kind: 'delta', payload: { text: ' label service' } } }]);
    expect(document.querySelector('.msg.is-live')).toBe(row);
    expect(row?.textContent).toContain('Checking the label service');

    const reply = msg(3, 'bot:qa', 'Checking the label service again.', { refs: { turn_id: 'r1' } });
    emit('messages', [{ id: reply.id, conversation_id: T, message: reply }]);
    emit('threads', [{ kind: 'bot_status', thread_id: T, bots: [{ actor: 'bot:qa', name: 'QA', state: 'replied', detail: '', since: at(3), run_id: null, fix: null, message_id: 'm2' }] }]);
    expect(document.querySelector('.msg.is-live')).toBeNull();
    expect(screen.getAllByText('Checking the label service again.')).toHaveLength(1);
  });

  it('says what a running reply is doing from its tool step label, and keeps it while the call ends', () => {
    show();
    emit('runs', [{ run_id: 'r1', conversation_id: T, bot_id: 'qa', state: 'running' }]);
    emit('threads', [{ kind: 'bot_status', thread_id: T, bots: [{ actor: 'bot:qa', name: 'QA', state: 'working', detail: 'Thinking', since: at(3), run_id: 'r1', fix: null, message_id: 'm2' }] }]);
    const tool = (seq: number, label?: string) => ({ run_id: 'r1', conversation_id: T, output: { kind: 'tool', compact: true, seq, ...(label && { label }) } });
    emit('runs', [tool(1, 'Reading Finance')]);
    const row = document.querySelector('.msg.is-live');
    expect(row?.textContent).toContain('Reading Finance');
    expect(row?.textContent).not.toContain('Working');
    emit('runs', [tool(2)]);
    expect(row?.textContent).toContain('Reading Finance');
    emit('runs', [tool(3, 'Filing a task')]);
    expect(row?.textContent).toContain('Filing a task');
  });

  it('keeps a failed send on screen, marked, and sends it again on Retry', async () => {
    let fail = true;
    serve(() => (fail ? { status: 500, body: { error: { code: 'boom', detail: 'Broke' } } } : { status: 200, body: msg(3, ME, 'Ship it') }));
    show();
    type('Ship it');
    expect(await screen.findByText(/^Not sent/)).toBeTruthy();
    expect(screen.getByText('Ship it')).toBeTruthy();

    fail = false;
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await waitFor(() => expect(screen.queryByText(/^Not sent/)).toBeNull());
    expect(screen.getAllByText('Ship it')).toHaveLength(1);
    expect(sends()).toHaveLength(2);
    // the server may have written the first before its answer was lost: Retry sends it under the same key, so it lands once
    expect(keyOf.get(sends()[1]!)).toBe(keyOf.get(sends()[0]!));
  });

  it('draws one muted line in the box\'s place where the person may read but not write', () => {
    seed([msg(1, 'bot:qa', 'Old news')]);
    render(<Conversation id={T} variant="side" title="Ana" actor="bot:qa" from={FROM} canPost={false} readOnly="Archived · read only" />, {
      wrapper: ({ children }) => <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>,
    });
    expect(screen.queryByRole('textbox')).toBeNull();
    expect(screen.getByRole('note').textContent).toBe('Archived · read only');
  });

  it('keeps the first key once a send may have landed, even when a later try is refused (an archived thread), so it never lands twice', async () => {
    let reply: Reply = { status: 500, body: { error: { code: 'boom', detail: 'Broke' } } };
    serve(() => reply);
    show();
    type('Ship it');
    expect(await screen.findByText(/^Not sent/)).toBeTruthy();
    // archived meanwhile: the replay of the first is refused, which says nothing of whether it landed
    reply = { status: 422, body: { error: { code: 'archived', detail: 'This thread is archived' } } };
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await waitFor(() => expect(sends()).toHaveLength(2));
    expect(await screen.findByText(/^Not sent/)).toBeTruthy();
    // open again: the retry is the first send's, under its key
    reply = { status: 200, body: msg(3, ME, 'Ship it') };
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await waitFor(() => expect(sends()).toHaveLength(3));
    expect(new Set(sends().map((p) => keyOf.get(p))).size).toBe(1);
  });

  it('keeps a failed send, its files and its Retry when a 409 reads the timeline again without it', async () => {
    let fail = true;
    serve((url) =>
      url.includes('/timeline')
        ? { status: 200, body: { messages: [msg(1, 'bot:qa', 'Morning')], next_cursor: null, read_marks: {} } }
        : fail
          ? { status: 409, body: { error: { code: 'conflict', detail: 'Changed' } } }
          : { status: 200, body: msg(3, ME, 'Ship it') },
    );
    show();
    const box = screen.getByRole('textbox', { name: 'Message Ana' });
    fireEvent.change(box, { target: { value: 'Ship it' } });
    fireEvent.keyDown(box, { key: 'Enter' });
    expect(await screen.findByText(/^Not sent/)).toBeTruthy();
    // the 409's read of the timeline has landed: the server's page holds no such row, and the words are still here
    await waitFor(() => expect(screen.getByText('Morning')).toBeTruthy());
    await waitFor(() => expect(queryClient.getQueryData<{ pages: { messages: ChatMessage[] }[] }>(key)?.pages[0]?.messages.some((m) => m.id.startsWith('tmp:'))).toBe(false));
    expect(screen.getByText('Ship it')).toBeTruthy();
    fail = false;
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await waitFor(() => expect(screen.queryByText(/^Not sent/)).toBeNull());
    expect(screen.getAllByText('Ship it')).toHaveLength(1);
  });

  it('keeps a failed send where the thread went read-only, without Retry, and offers Retry once it may post again', async () => {
    serve(() => ({ status: 500, body: { error: { code: 'boom', detail: 'Broke' } } }));
    const at = (canPost: boolean) => <Conversation id={T} variant="side" title="Ana" actor="bot:qa" from={FROM} canPost={canPost} readOnly="Archived · read only" />;
    const view = render(at(true), { wrapper: ({ children }) => <QueryClientProvider client={queryClient}>{children}</QueryClientProvider> });
    type('Ship it');
    expect(await screen.findByText(/^Not sent/)).toBeTruthy();
    view.rerender(at(false));
    expect(screen.getByText('Ship it')).toBeTruthy();
    expect(screen.getByText(/^Not sent/)).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Retry' })).toBeNull();
    expect(screen.getByRole('note').textContent).toBe('Archived · read only');
    view.rerender(at(true));
    expect(screen.getByRole('button', { name: 'Retry' })).toBeTruthy();
  });

  it('retries a send the server refused under a new key, so the retry is not answered with the saved refusal', async () => {
    let fail = true;
    serve(() => (fail ? { status: 422, body: { error: { code: 'invalid', detail: 'Too long' } } } : { status: 200, body: msg(3, ME, 'Ship it') }));
    show();
    type('Ship it');
    expect(await screen.findByText(/^Not sent/)).toBeTruthy();
    fail = false;
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await waitFor(() => expect(sends()).toHaveLength(2));
    expect(keyOf.get(sends()[1]!)).not.toBe(keyOf.get(sends()[0]!));
  });

  it("sends the Agent bar's words to the sender's DM with that agent, found by the server, not the thread id it holds @4857", async () => {
    serve(() => ({ status: 200, body: msg(3, ME, 'Ship it') }));
    render(<Conversation id={T} variant="side" title="Ana" actor="bot:qa" from={FROM} toDm="bot:qa" />, {
      wrapper: ({ children }) => <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>,
    });
    type('Ship it');
    await waitFor(() => expect(sends()).toHaveLength(1));
    expect(sends()[0]).toEqual({ url: '/api/v2/threads/dm/messages', body: { text: 'Ship it', to_dm: 'bot:qa', refs: { from_page: { page: 'tasks', label: 'Tasks' } } } });
  });

  it('switches the Agent bar to the thread the server wrote to when it is not the one shown @4857-S31', async () => {
    seed([]);
    serve(() => ({ status: 200, body: { ...msg(3, ME, 'Ship it'), conversation_id: 'dm-new', thread_id: 'dm-new' } }));
    const onMoved = vi.fn();
    render(<Conversation id={T} variant="side" title="Ana" actor="bot:qa" from={FROM} toDm="bot:qa" onMoved={onMoved} />, {
      wrapper: ({ children }) => <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>,
    });
    type('Ship it');
    await waitFor(() => expect(onMoved).toHaveBeenCalledWith('dm-new'));
    expect(screen.queryByText('Ship it')).toBeNull();
  });

  it("puts a failed bar send's words back in its box, keeps them through the DM switch, and sends them again @4882", async () => {
    seed([]);
    let reply: Reply = { status: 409, body: { error: { code: 'dm_changed', detail: 'Your chat with bot:qa changed; send it again', retryable: true } } };
    serve(() => reply);
    const onMoved = vi.fn();
    const bar = (id: string) => <Conversation id={id} variant="side" title="Ana" actor="bot:qa" from={FROM} toDm="bot:qa" onMoved={onMoved} />;
    const view = render(bar(T), { wrapper: ({ children }) => <QueryClientProvider client={queryClient}>{children}</QueryClientProvider> });
    const box = () => screen.getByRole('textbox', { name: 'Message Ana' }) as HTMLTextAreaElement;
    type('Ship it');
    await waitFor(() => expect(onMoved).toHaveBeenCalledWith(''));
    // no failed row: the words are back in the box
    expect(screen.queryByText(/^Not sent/)).toBeNull();
    await waitFor(() => expect(box().value).toBe('Ship it'));
    // the bar reads its DM again and shows another thread: the words are still in its box (kept by the agent)
    queryClient.setQueryData(['thread', 'T2', 'timeline'], { pages: [{ messages: [], next_cursor: null, read_marks: {} }], pageParams: [null] });
    view.rerender(bar('T2'));
    await waitFor(() => expect(box().value).toBe('Ship it'));
    // a refusal puts them back too
    reply = { status: 403, body: { error: { code: 'forbidden', detail: 'You can see bot:qa but not message them' } } };
    fireEvent.keyDown(box(), { key: 'Enter' });
    await waitFor(() => expect(sends()).toHaveLength(2));
    await waitFor(() => expect(box().value).toBe('Ship it'));
    reply = { status: 200, body: { ...msg(3, ME, 'Ship it'), conversation_id: 'T2', thread_id: 'T2' } };
    fireEvent.keyDown(box(), { key: 'Enter' });
    await waitFor(() => expect(sends()).toHaveLength(3));
    expect(sends()[2]).toMatchObject({ url: '/api/v2/threads/dm/messages', body: { text: 'Ship it', to_dm: 'bot:qa' } });
    await waitFor(() => expect(box().value).toBe(''));
  });

  it('never writes a failed bar send over newer words: they stay, through the DM switch, and the toast keeps the unsent words @4882-S16', async () => {
    seed([]);
    let answer!: (r: { status: number; body: unknown }) => void;
    serve(() => new Promise((r) => (answer = r)));
    const bar = (id: string) => <Conversation id={id} variant="side" title="Ana" actor="bot:qa" from={FROM} toDm="bot:qa" onMoved={() => undefined} />;
    const view = render(
      <>
        {bar(T)}
        <Toasts />
      </>,
      { wrapper: ({ children }) => <QueryClientProvider client={queryClient}>{children}</QueryClientProvider> },
    );
    const box = () => screen.getByRole('textbox', { name: 'Message Ana' }) as HTMLTextAreaElement;
    type('Ship it');
    await waitFor(() => expect(answer).toBeTypeOf('function'));
    fireEvent.change(box(), { target: { value: 'Newer words' } });
    await act(async () => answer({ status: 409, body: { error: { code: 'dm_changed', detail: 'Your chat changed', retryable: true } } }));
    expect(box().value).toBe('Newer words');
    expect(await screen.findByText('Ship it')).toBeTruthy();
    queryClient.setQueryData(['thread', 'T2', 'timeline'], { pages: [{ messages: [], next_cursor: null, read_marks: {} }], pageParams: [null] });
    view.rerender(
      <>
        {bar('T2')}
        <Toasts />
      </>,
    );
    await waitFor(() => expect(box().value).toBe('Newer words'));
  });

  it("says a held bar send was held @4882-S2", async () => {
    seed([]);
    serve(() => ({ status: 200, body: { hold: { id: 'h1' } } }));
    render(
      <>
        <Conversation id={T} variant="side" title="Ana" actor="bot:qa" from={FROM} toDm="bot:qa" />
        <Toasts />
      </>,
      { wrapper: ({ children }) => <QueryClientProvider client={queryClient}>{children}</QueryClientProvider> },
    );
    type('Ship it');
    expect(await screen.findByText('Held for a check')).toBeTruthy();
  });

  it('sends a retry with the page it was first written on, not the one shown now @4857-S15', async () => {
    let fail = true;
    serve(() => (fail ? { status: 500, body: { error: { code: 'boom', detail: 'Broke' } } } : { status: 200, body: msg(3, ME, 'Ship it') }));
    const view = show();
    type('Ship it');
    expect(await screen.findByText(/^Not sent/)).toBeTruthy();
    view.rerender(<Conversation id={T} variant="side" title="Ana" actor="bot:qa" from={{ page: 'docs', label: 'Docs' }} />);
    fail = false;
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await waitFor(() => expect(sends()).toHaveLength(2));
    expect((sends()[1]?.body as { refs: unknown }).refs).toEqual({ from_page: { page: 'tasks', label: 'Tasks' } });
  });

  it('keeps loaded messages through a temporary fetch error and hides them after a refused read', async () => {
    const messages = [msg(2, 'bot:qa', 'Private chat message')];
    seed(messages);
    let status = 503;
    serve(() => ({
      status,
      body: status === 200 ? { messages, next_cursor: null } : { error: { code: 'read_failed', detail: 'Read failed', retryable: false } },
    }));
    show();
    expect(await screen.findByText('Private chat message')).toBeTruthy();

    await act(() => queryClient.refetchQueries({ queryKey: key, exact: true }));
    expect(queryClient.getQueryState(key)?.status).toBe('error');
    expect(screen.getByText('Private chat message')).toBeTruthy();

    status = 403;
    await act(() => queryClient.refetchQueries({ queryKey: key, exact: true }));
    expect(await screen.findByText("This chat didn't load · no access")).toBeTruthy();
    expect(screen.queryByText('Private chat message')).toBeNull();

    const echo = msg(3, ME, 'A message I sent elsewhere');
    emit('messages', [{ id: echo.id, conversation_id: T, message: echo }]);
    expect(queryClient.getQueryState(key)?.status).toBe('error');
    expect(screen.queryByText('Private chat message')).toBeNull();

    status = 503;
    await act(() => queryClient.refetchQueries({ queryKey: key, exact: true }));
    expect(screen.queryByText('Private chat message')).toBeNull();

    status = 200;
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    expect(await screen.findByText('Private chat message')).toBeTruthy();
  });

  it('pages back for a jump when the first page came empty with older pages behind it', async () => {
    // the chat-activity cutoff can leave the first page with no messages and a cursor (backend/threads.py)
    queryClient.setQueryData(key, { pages: [{ messages: [], next_cursor: 'c1', read_marks: {} }], pageParams: [null] });
    const asked: string[] = [];
    serve((url) => {
      asked.push(url);
      return { status: 200, body: { messages: [msg(5, 'bot:qa', 'The one')], next_cursor: null, read_marks: {} } };
    });
    jumpTo(T, 'm5');
    show();
    await waitFor(() => expect(asked.some((u) => u.includes('/timeline') && u.includes('cursor=c1'))).toBe(true));
  });

  it('cancels an in-flight Outline jump loop when switching chats so it does not keep paging or toast on the new chat', async () => {
    const T2 = 't2';
    queryClient.setQueryData(key, { pages: [{ messages: [msg(1, 'bot:qa', 'Chat 1')], next_cursor: 'p2', read_marks: {} }], pageParams: [null] });
    queryClient.setQueryData(['thread', T2, 'timeline'], { pages: [{ messages: [msg(10, 'bot:qa', 'Chat 2')], next_cursor: null, read_marks: {} }], pageParams: [null] });
    let releasePage!: () => void;
    let p2Fetches = 0;
    let p3Fetches = 0;
    vi.stubGlobal(
      'fetch',
      vi.fn((url: string) => {
        if (url.includes(`/threads/${T}/timeline`) && url.includes('cursor=p2')) {
          p2Fetches += 1;
          return new Promise<Response>((res) => {
            releasePage = () =>
              res(new Response(JSON.stringify({ messages: [msg(2, 'bot:qa', 'Older')], next_cursor: 'p3', read_marks: {} }), { status: 200, headers: { 'Content-Type': 'application/json' } }));
          });
        }
        if (url.includes(`/threads/${T}/timeline`) && url.includes('cursor=p3')) {
          p3Fetches += 1;
        }
        return Promise.resolve(new Response(JSON.stringify({ messages: [], next_cursor: null, read_marks: {} }), { status: 200, headers: { 'Content-Type': 'application/json' } }));
      }),
    );

    const view = render(
      <QueryClientProvider client={queryClient}>
        <Conversation id={T} variant="side" title="Ana" />
        <Toasts />
      </QueryClientProvider>,
    );
    jumpTo(T, 'missing-msg');
    await waitFor(() => expect(p2Fetches).toBeGreaterThanOrEqual(1));

    // Switch to Chat 2 before Chat 1's page request finishes
    view.rerender(
      <QueryClientProvider client={queryClient}>
        <Conversation id={T2} variant="side" title="Ben" />
        <Toasts />
      </QueryClientProvider>,
    );
    releasePage();
    await new Promise((r) => setTimeout(r, 40));

    expect(p3Fetches).toBe(0);
    expect(screen.queryByText('That message is not in this chat')).toBeNull();
  });

  it("takes a DM the person reads out of the menu's Dots at once, before Catch up's count is read again", () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({}), { status: 200, headers: { 'Content-Type': 'application/json' } })));
    queryClient.setQueryData(keys.threads.catchUp(), { count: 2, ids: ['dm-read', 'd2'], mentions: [], dms: [{ id: 'dm-read', with: 'human:p2' }, { id: 'd2', with: 'human:p3' }] });
    markRead('dm-read', 9);
    expect(queryClient.getQueryData<{ dms: unknown[] }>(keys.threads.catchUp())?.dms).toEqual([{ id: 'd2', with: 'human:p3' }]);
  });

  it('keeps a DM read out of the Dots when an older read of the count lands, and shows it again when the read fails', async () => {
    let fail!: (e: Error) => void;
    vi.stubGlobal('fetch', vi.fn(() => new Promise<Response>((_, no) => (fail = no))));
    const key = keys.threads.catchUp();
    const before = { count: 1, ids: [], mentions: [], dms: [{ id: 'dm-older', with: 'human:p2' }] };
    queryClient.setQueryData(key, before);
    // a read of the count that left before the DM was read: it answers with the DM still unread
    let land!: (v: unknown) => void;
    const older = queryClient.fetchQuery({ queryKey: key, queryFn: () => new Promise((go) => (land = go)), staleTime: 0 }).catch(() => null);
    markRead('dm-older', 3);
    land(before);
    await older;
    expect(queryClient.getQueryData<{ dms: unknown[] }>(key)?.dms).toEqual([]);
    // the read is refused: the Dots are read again from the server
    await act(async () => fail(new TypeError('Failed to fetch')));
    await waitFor(() => expect(queryClient.getQueryState(key)?.isInvalidated).toBe(true));
  });

  it('resets in-memory read marks on signed-out and stopLive()', () => {
    const fetchMock = vi.fn(async () => new Response(JSON.stringify({}), { status: 200, headers: { 'Content-Type': 'application/json' } }));
    vi.stubGlobal('fetch', fetchMock);

    markRead('th-reset-marks', 10);
    markRead('th-reset-marks', 10);
    expect(fetchMock).toHaveBeenCalledTimes(1);

    connectionChanged('signed-out');
    markRead('th-reset-marks', 10);
    expect(fetchMock).toHaveBeenCalledTimes(2);

    stopLive();
    markRead('th-reset-marks', 10);
    expect(fetchMock).toHaveBeenCalledTimes(3);
  });

  it('follows and reads new messages at the bottom, and waits for the reader to scroll back otherwise', async () => {
    const settle = () => act(async () => {});
    const reads = () => posts.filter((p) => p.url === `/api/v2/threads/${T}/read`).map((p) => p.body);
    serve(() => ({ status: 200, body: {} }));
    seed(Array.from({ length: 20 }, (_, i) => msg(i + 1, 'bot:qa', `Line ${i + 1}`)));
    show();
    await settle();
    const log = screen.getByRole('log', { name: 'Chat with Ana' });
    const bottom = () => log.scrollHeight - VIEW;
    expect(log.scrollTop).toBe(bottom());

    emit('messages', [{ id: 'm21', conversation_id: T, message: msg(21, 'bot:qa', 'One more thing') }]);
    await settle();
    expect(log.scrollTop).toBe(bottom());
    expect(reads()).toContainEqual({ seq: 21 });

    log.scrollTo({ top: 200 });
    await settle();
    emit('messages', [{ id: 'm22', conversation_id: T, message: msg(22, 'bot:qa', 'And another') }]);
    await settle();
    expect(log.scrollTop).toBe(200);
    expect(bottom()).toBeGreaterThan(200);
    expect(reads()).not.toContainEqual({ seq: 22 });

    log.scrollTo({ top: bottom() });
    await settle();
    expect(reads()).toContainEqual({ seq: 22 });
  });

  it('draws a "New" line before the first message from someone else past the read mark', () => {
    seed([msg(1, 'bot:qa', 'Old'), msg(2, ME, 'Mine'), msg(3, 'bot:qa', 'Fresh')]);
    show();
    const line = screen.getByText('New').parentElement;
    expect(line?.className).toBe('day is-new');
    expect(line?.closest('.vl-item')?.nextElementSibling?.textContent).toContain('Fresh');
  });

  it('uses each thread’s read mark when the timeline includes a sub-thread', async () => {
    const branch = { thread_id: 'child', conversation_id: 'child' };
    serve(() => ({ status: 200, body: {} }));
    queryClient.setQueryData(key, {
      pages: [{
        messages: [
          msg(1, 'bot:qa', 'Already read', branch),
          msg(3, 'bot:qa', 'Unread reply', branch),
          msg(4, 'bot:qa', 'Read in the root'),
          msg(5, 'bot:qa', '', { ...branch, hidden: true }),
        ],
        next_cursor: null,
        read_marks: { [T]: 4, child: 1 },
      }],
      pageParams: [null],
    });
    show();
    const line = screen.getByText('New');
    expect(line.closest('.vl-item')?.nextElementSibling?.textContent).toContain('Unread reply');
    await waitFor(() => expect(posts.filter((p) => p.url.endsWith('/read'))).toEqual([
      { url: '/api/v2/threads/child/read', body: { seq: 3 } },
    ]));
  });

  it('opens the newest messages when switching to a cached conversation', async () => {
    const other = 't2';
    const messages = Array.from({ length: 20 }, (_, i) => msg(i + 1, 'bot:qa', `Line ${i + 1}`));
    seed(messages);
    queryClient.setQueryData(['thread', other, 'timeline'], {
      pages: [{ messages: messages.map((m) => ({ ...m, id: `other-${m.id}`, thread_id: other, conversation_id: other })), next_cursor: null }],
      pageParams: [null],
    });
    serve(() => ({ status: 200, body: {} }));
    const { rerender } = show();
    const log = () => screen.getByRole('log', { name: 'Chat with Ana' });
    await act(async () => {});
    log().scrollTo({ top: 100 });
    await act(async () => {});
    rerender(chat(other));
    await act(async () => {});
    expect(log().scrollTop).toBe(log().scrollHeight - VIEW);
  });
});

describe('Message', () => {
  it('draws what `card` gives in place of the text, mine or another\'s, and the text when it gives nothing', () => {
    seed([msg(1, 'bot:qa', 'Call', { refs: { call: { id: 'c1', card: true } } }), msg(2, ME, 'Call', { refs: { call: { id: 'c2', card: true } } }), msg(3, 'bot:qa', 'Plain words')]);
    const card = (m: ChatMessage) => {
      const c = m.refs?.call as { id?: string } | undefined;
      return c?.id ? <div role="group" aria-label={`Card ${c.id}`} /> : null;
    };
    render(
      <QueryClientProvider client={queryClient}>
        <Conversation id={T} variant="page" title="Ana" card={card} />
      </QueryClientProvider>,
    );
    expect(screen.getByRole('group', { name: 'Card c1' })).toBeTruthy();
    expect(screen.getByRole('group', { name: 'Card c2' })).toBeTruthy();
    expect(screen.queryByText('Call')).toBeNull();
    expect(screen.getByText('Plain words')).toBeTruthy();
  });

  it('opens a file over the page on a plain click, and leaves a modified click to the browser', () => {
    const files = [{ id: 'f1', name: 'brief.pdf', content_type: 'application/pdf' }];
    render(
      <QueryClientProvider client={queryClient}>
        <Message m={msg(1, 'bot:qa', 'See this', { refs: { attachments: files } })} variant="page" me={ME} />
      </QueryClientProvider>,
    );
    const link = screen.getByRole('link', { name: /brief\.pdf/ });
    expect(link.getAttribute('href')).toBe('/api/v2/files/f1');
    expect(fireEvent.click(link)).toBe(false);
    expect(ran).toHaveBeenCalledExactlyOnceWith(
      'files.preview',
      { file: 'f1', held: { url: '/api/v2/files/f1', mime: 'application/pdf', name: 'brief.pdf', filename: 'brief.pdf' } },
      { via: 'click' },
    );
    expect(fireEvent.click(link, { metaKey: true })).toBe(true);
    expect(fireEvent.click(link, { button: 1 })).toBe(true);
    expect(ran).toHaveBeenCalledTimes(1);
  });
});

describe('Conversation loading @s157', () => {
  it('keeps an unsent draft editable when the chat fails to load and enables sending after retry', async () => {
    queryClient.setDefaultOptions({ queries: { ...queryClient.getDefaultOptions().queries, retry: false } });
    queryClient.removeQueries({ queryKey: key });
    let fail = true;
    serve((url) =>
      url.includes('/timeline') || url.includes('/messages')
        ? fail
          ? { status: 409, body: { detail: 'refused' } }
          : { status: 200, body: { messages: [msg(1, 'bot:qa', 'Back again')], next_cursor: null, read_marks: {} } }
        : { status: 200, body: [] },
    );
    show();
    // a refusal: only Try again reads it again (a server's failure is read again by itself once the stream is back)
    expect(await screen.findByRole('heading', { name: "This chat didn't load · request refused" })).toBeTruthy();
    const box = screen.getByRole<HTMLTextAreaElement>('textbox', { name: 'Message Ana' });
    const send = screen.getByRole<HTMLButtonElement>('button', { name: 'Send' });
    fireEvent.change(box, { target: { value: 'My draft' } });
    fireEvent.keyDown(box, { key: 'Enter' });
    expect(box.value).toBe('My draft');
    expect(send.disabled).toBe(true);
    expect(sends()).toHaveLength(0);
    fail = false;
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    expect(await screen.findByText('Back again')).toBeTruthy();
    expect(send.disabled).toBe(false);
  });
});

describe('Composer', () => {
  const wrapper = ({ children }: { children: ReactNode }) => <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>;
  it('keeps a draft when the box is closed immediately, and clears it once sent', () => {
    const onSend = vi.fn();
    const box = () => screen.getByRole('textbox', { name: 'Message Tico' }) as HTMLTextAreaElement;
    const first = render(<Composer id={T} me={ME} to="Tico" onSend={onSend} />, { wrapper });
    fireEvent.change(box(), { target: { value: 'Half a thought' } });
    first.unmount();

    render(<Composer id={T} me={ME} to="Tico" onSend={onSend} />, { wrapper });
    expect(box().value).toBe('Half a thought');

    fireEvent.keyDown(box(), { key: 'Enter', shiftKey: true });
    expect(onSend).not.toHaveBeenCalled();
    fireEvent.keyDown(box(), { key: 'Enter' });
    expect(onSend).toHaveBeenCalledWith('Half a thought', []);
    expect(box().value).toBe('');
  });
});

describe('the page it sits beside', () => {
  it('draws no chip for it, and sends the page with each message; what is open there, by its head name, only to Tico @4857', async () => {
    seed([]);
    serve(() => ({ status: 200, body: {} }));
    window.history.pushState({}, '', '/library/d1');
    document.title = 'Records production - Tico';
    render(<Conversation id={T} variant="side" title="Ana" actor="bot:qa" />, {
      wrapper: ({ children }) => <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>,
    });
    act(() => showPageName('Records production'));
    expect(screen.queryByText('Records production')).toBeNull();
    expect(document.querySelector('.look')).toBeNull();
    type('Is this right?');
    await waitFor(() => expect(sends()).toHaveLength(1));
    // another chat's members may not read the doc: they are told the page alone
    expect((sends()[0]?.body as { refs: unknown }).refs).toEqual({ from_page: { page: 'docs', label: 'Docs' } });
    cleanup();
    render(<Conversation id={T} variant="tico" />, {
      wrapper: ({ children }) => <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>,
    });
    act(() => showPageName('Records production'));
    const box = screen.getByRole('textbox', { name: 'Message Tico' });
    fireEvent.change(box, { target: { value: 'Who wrote this?' } });
    fireEvent.keyDown(box, { key: 'Enter' });
    await waitFor(() => expect(sends()).toHaveLength(2));
    expect((sends()[1]?.body as { from_page: unknown }).from_page).toEqual({
      page: 'docs',
      label: 'Docs',
      item: { kind: 'doc', id: 'd1' },
    });
    act(() => showPageName(''));
    window.history.pushState({}, '', '/');
  });

  it('opens on words to start with while it is empty: a press puts them in the box and sends nothing', async () => {
    seed([]);
    serve(() => ({ status: 200, body: {} }));
    render(<Conversation id={T} variant="side" title="Ana" actor="bot:qa" from={FROM} starters={['What needs me on Tasks?']} />, {
      wrapper: ({ children }) => <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>,
    });
    fireEvent.click(await screen.findByRole('button', { name: 'What needs me on Tasks?' }));
    expect((screen.getByRole('textbox', { name: 'Message Ana' }) as HTMLTextAreaElement).value).toBe('What needs me on Tasks?');
    expect(sends()).toHaveLength(0);
  });

  it("draws a finished task's ✓ line in green among the messages, and keeps the starters while the chat has none of its own", async () => {
    seed([]);
    serve(() => ({ status: 200, body: {} }));
    const done = doneLines([[{ id: 'k1', title: 'Fix the login bug', status: 'done', updated_at: at(1), done_at: at(2) }]], 'bot:qa');
    render(<Conversation id={T} variant="side" title="Ana" actor="bot:qa" from={FROM} starters={['What needs me on Tasks?']} extra={done} />, {
      wrapper: ({ children }) => <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>,
    });
    expect(await screen.findByRole('button', { name: 'What needs me on Tasks?' })).toBeTruthy();
    expect(screen.getByText('Fix the login bug').closest('.did')?.classList.contains('is-done')).toBe(true);
  });

  it("on an agent's page folds a run of three finished tasks into one line that opens in place; a run of two stays", async () => {
    seed([msg(5, 'bot:qa', 'Next up: the pricing page')]);
    serve(() => ({ status: 200, body: {} }));
    const task = (id: string, title: string, min: number) => ({ id, title, status: 'done', updated_at: at(min), done_at: at(min) });
    const done = doneLines([[task('k1', 'Fix the login bug', 1), task('k2', 'Ship the report', 2), task('k3', 'Write the docs', 3), task('k4', 'Tag the photos', 6), task('k5', 'Sort the inbox', 7)]], 'bot:qa');
    render(<Conversation id={T} variant="page" title="Ana" actor="bot:qa" from={FROM} extra={done} foldDone />, {
      wrapper: ({ children }) => <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>,
    });
    const run = await screen.findByRole('button', { name: /3 tasks done · today/ });
    expect(run.getAttribute('aria-expanded')).toBe('false');
    expect(screen.queryByText('Fix the login bug')).toBeNull();
    // after the message, two in a row stay as they are
    expect(screen.getByText('Tag the photos').closest('.did')?.classList.contains('is-done')).toBe(true);
    expect(screen.getByText('Sort the inbox')).toBeTruthy();
    fireEvent.click(run);
    expect(run.getAttribute('aria-expanded')).toBe('true');
    expect(screen.getByText('Fix the login bug').closest('.did')?.classList.contains('is-done')).toBe(true);
    expect(screen.getByText('Write the docs')).toBeTruthy();
    fireEvent.click(run);
    expect(screen.queryByText('Fix the login bug')).toBeNull();
  });

  it('never folds a stored message whose refs say done: only the task lists finish tasks', async () => {
    seed([msg(5, 'bot:qa', '', { refs: { did: ['Merged the branch', 'Closed the ticket', 'Told the team'], done: true } })]);
    serve(() => ({ status: 200, body: {} }));
    render(<Conversation id={T} variant="page" title="Ana" actor="bot:qa" from={FROM} foldDone />, {
      wrapper: ({ children }) => <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>,
    });
    expect(await screen.findByText('Merged the branch')).toBeTruthy();
    expect(screen.getByText('Told the team')).toBeTruthy();
    expect(screen.queryByRole('button', { name: /tasks done/ })).toBeNull();
  });

  it('an open run stays open when a new finish joins it and the oldest leaves the list', async () => {
    seed([]);
    serve(() => ({ status: 200, body: {} }));
    const task = (id: string, title: string, min: number) => ({ id, title, status: 'done', updated_at: at(min), done_at: at(min) });
    const k1 = task('k1', 'Fix the login bug', 1);
    const k2 = task('k2', 'Ship the report', 2);
    const k3 = task('k3', 'Write the docs', 3);
    const k4 = task('k4', 'Tag the photos', 4);
    const wrapper = ({ children }: { children: ReactNode }) => <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>;
    const { rerender } = render(<Conversation id={T} variant="page" title="Ana" actor="bot:qa" from={FROM} extra={doneLines([[k1, k2, k3]], 'bot:qa')} foldDone />, { wrapper });
    fireEvent.click(await screen.findByRole('button', { name: /3 tasks done/ }));
    expect(screen.getByText('Fix the login bug')).toBeTruthy();
    // the lists keep the newest few: k4 comes, k1 goes
    rerender(<Conversation id={T} variant="page" title="Ana" actor="bot:qa" from={FROM} extra={doneLines([[k2, k3, k4]], 'bot:qa')} foldDone />);
    const run = screen.getByRole('button', { name: /3 tasks done/ });
    expect(run.getAttribute('aria-expanded')).toBe('true');
    expect(screen.getByText('Tag the photos')).toBeTruthy();
    expect(screen.queryByText('Fix the login bug')).toBeNull();
  });

  it("in Tico's chat leaves out a finished task's ✓ line that a loaded report back on that finish covers", async () => {
    seed([
      msg(3, 'bot:assistant', 'Back on the login bug', { refs: { report_back: true, task: 'k1' } }),
      msg(4, 'bot:assistant', 'Back on the docs', { refs: { report_back: true, task: 'k3' } }),
    ]);
    serve(() => ({ status: 200, body: {} }));
    const rows = [
      { id: 'k1', title: 'Fix the login bug', status: 'done', updated_at: at(3), done_at: at(2) },
      { id: 'k2', title: 'Ship the report', status: 'done', updated_at: at(5), done_at: at(5) },
      // reported on at 4, reopened and finished again at 6 by its requester, who gets no second report
      { id: 'k3', title: 'Write the docs', status: 'done', updated_at: at(6), done_at: at(6) },
    ];
    render(<Conversation id={T} variant="tico" extra={doneLines([rows], ME)} />, {
      wrapper: ({ children }) => <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>,
    });
    expect(await screen.findByText('Ship the report')).toBeTruthy();
    expect([...document.querySelectorAll('.did')].map((d) => d.textContent)).toEqual(['Ship the report', 'Write the docs']);
  });

  it("Tico's feed: a day's group is one line that opens in place to its links, a day with only a group has no divider, a hold has Fix", async () => {
    const yesterday = new Date(new Date().setHours(12, 0, 0, 0) - 86_400_000);
    const ymd = (d: Date) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
    serve(() => ({ status: 200, body: {} }));
    const drawn = feedLines({
      tz: 'UTC',
      days: [
        { day: ymd(new Date()), mine: [], done: null, notices: { count: 1, at: at(5), items: [{ id: 'n1', line: 'GitHub disconnected', at: at(5), from_id: 'keeper' }] } },
        { day: ymd(yesterday), mine: [], done: { count: 60, at: yesterday.toISOString(), tasks: [{ id: 'k1', number: 7, title: 'Tag the photos', done_at: yesterday.toISOString() }] }, notices: null },
      ],
      blockers: [{ id: 'notice:usage_limit:ops', line: 'Ops reached its daily limit', since: at(6), until: at(30), from_id: 'bot:ops', bot: 'ops', period: 'daily' }],
    });
    render(<Conversation id={T} variant="tico" extra={drawn.extra} feed={drawn.lines} />, {
      wrapper: ({ children }) => <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>,
    });
    const group = await screen.findByRole('button', { name: /^60 done/ });
    // yesterday held only its group: no divider of its own; today's messages have theirs
    expect([...document.querySelectorAll('.day')].map((d) => d.textContent)).toEqual(['Today']);
    expect(screen.queryByRole('link', { name: 'Tag the photos' })).toBeNull();
    fireEvent.click(group);
    expect(group.getAttribute('aria-expanded')).toBe('true');
    expect(screen.getByRole('link', { name: 'Tag the photos' }).getAttribute('href')).toBe('/task/7');
    expect(screen.getByText('59 more')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: /^1 notice/ }));
    expect(screen.getByText('GitHub disconnected')).toBeTruthy();
    const hold = document.querySelector<HTMLElement>('.feed-blocker')!;
    expect(hold.textContent).toContain('Ops reached its daily limit');
    // Fix opens the limit that holds it: Usage › Limits, the bot's daily limit
    expect(within(hold).getByRole('link', { name: 'Fix' }).getAttribute('href')).toBe('/limits?scope=bot%3Aops&period=daily');
    // the lines among the messages are no one's: no Reply on them
    expect(within(hold).queryByRole('button', { name: /Reply/ })).toBeNull();
  });

  it('keeps an active blocker visible at the live end even when its since predates older unloaded pages', async () => {
    const oldSince = new Date(Date.now() - 20 * 86_400_000).toISOString();
    queryClient.setQueryData(key, {
      pages: [{ messages: [msg(1, ME, 'Older loaded message'), msg(2, 'bot:qa', 'Newest loaded message')], next_cursor: 'cursor-older' }],
      pageParams: [null],
    });
    serve(() => ({ status: 200, body: {} }));
    const drawn = feedLines({
      tz: 'UTC',
      days: [],
      blockers: [{ id: 'notice:usage_limit:ops', line: 'Ops hit its monthly limit', since: oldSince, until: at(60), from_id: 'bot:ops', bot: 'ops', period: 'monthly' }],
    });
    render(<Conversation id={T} variant="tico" extra={drawn.extra} feed={drawn.lines} />, {
      wrapper: ({ children }) => <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>,
    });
    const newest = await screen.findByText('Newest loaded message');
    const hold = document.querySelector<HTMLElement>('.feed-blocker');
    expect(hold).not.toBeNull();
    expect(hold?.textContent).toContain('Ops hit its monthly limit');
    // The active blocker must appear at the live end (after the newest message), not buried above scrollback
    expect(newest.compareDocumentPosition(hold!) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it('a stored message whose refs say group or blocker is drawn as the message it is, never as a feed line', async () => {
    seed([
      msg(1, 'bot:qa', 'Here is the summary', { refs: { group: { kind: 'done', label: '99 done today', rows: [], more: 0 } } }),
      msg(2, 'bot:qa', 'And the hold', { refs: { blocker: { line: 'Pay now', href: 'https://evil.example' } } }),
    ]);
    serve(() => ({ status: 200, body: {} }));
    render(<Conversation id={T} variant="tico" />, {
      wrapper: ({ children }) => <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>,
    });
    expect(await screen.findByText('Here is the summary')).toBeTruthy();
    expect(screen.getByText('And the hold')).toBeTruthy();
    expect(document.querySelector('.feed-group, .feed-blocker')).toBeNull();
    expect(screen.queryByText('99 done today')).toBeNull();
  });

  it('a starter left open ends where the typing goes on, in a focused box, and never replaces words typed there', async () => {
    seed([]);
    serve(() => ({ status: 200, body: {} }));
    render(<Conversation id={T} variant="side" title="Ana" actor="bot:qa" from={FROM} starters={['Add a widget showing…', 'What did you make?']} />, {
      wrapper: ({ children }) => <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>,
    });
    const box = (await screen.findByRole('textbox', { name: 'Message Ana' })) as HTMLTextAreaElement;
    fireEvent.click(await screen.findByRole('button', { name: 'Add a widget showing…' }));
    expect(box.value).toBe('Add a widget showing ');
    expect(document.activeElement).toBe(box);
    expect(box.selectionStart).toBe('Add a widget showing '.length);
    fireEvent.change(box, { target: { value: 'Hide Files please' } });
    fireEvent.click(screen.getByRole('button', { name: 'What did you make?' }));
    expect(box.value).toBe('Hide Files please');
    expect(sends()).toHaveLength(0);
  });

  it('the starters step away when the person clicks or tabs into the box, and come back when they leave it empty', async () => {
    const style = document.createElement('style');
    style.textContent = fs.readFileSync(new URL('../shell/Menu.css', here), 'utf8');
    document.head.append(style);
    try {
      seed([]);
      serve(() => ({ status: 200, body: {} }));
      render(<Conversation id={T} variant="side" title="Ana" actor="bot:qa" from={FROM} starters={['What needs me on Tasks?']} />, {
        wrapper: ({ children }) => <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>,
      });
      const box = (await screen.findByRole('textbox', { name: 'Message Ana' })) as HTMLTextAreaElement;
      const shown = () => getComputedStyle(document.querySelector('.qchips')!).display !== 'none';
      expect(shown()).toBe(true);
      // Tico putting the cursor there (Cmd+J, the phone's Tico button) is not the person's move: they stay
      act(() => box.focus());
      expect(shown()).toBe(true);
      // a click or tap in the box
      fireEvent.pointerDown(box);
      expect(shown()).toBe(false);
      // out again with the box empty
      act(() => box.blur());
      expect(shown()).toBe(true);
      // in by Tab: the key comes up in the box
      act(() => box.focus());
      fireEvent.keyUp(box, { key: 'Tab' });
      expect(shown()).toBe(false);
      act(() => box.blur());
      expect(shown()).toBe(true);
      // typed and wiped without leaving: still away until they leave
      act(() => box.focus());
      fireEvent.change(box, { target: { value: 'Hi' } });
      fireEvent.change(box, { target: { value: '' } });
      expect(shown()).toBe(false);
      // words left in the box keep them away after leaving (as before)
      fireEvent.change(box, { target: { value: 'Hi' } });
      act(() => box.blur());
      expect(shown()).toBe(false);
    } finally {
      style.remove();
    }
  });

  it("on a phone with the keyboard up over Tico, Tico's own focus keeps the starters; a press or typing puts them away", async () => {
    const style = document.createElement('style');
    style.textContent = ['../shell/Menu.css', '../shell/phone/phone.css'].map((f) => fs.readFileSync(new URL(f, here), 'utf8')).join('\n');
    document.head.append(style);
    try {
      seed([]);
      serve(() => ({ status: 200, body: {} }));
      // the phone shell's state once the Tico button has focused the box and the keyboard is up (PhoneCards.tsx)
      render(<Conversation id={T} variant="side" title="Ana" actor="bot:qa" from={FROM} starters={['What needs me on Tasks?']} />, {
        wrapper: ({ children }) => (
          <QueryClientProvider client={queryClient}>
            <div className="phone" data-typing="tico">
              <div className="ly ly-tico is-up" data-slot="tico">
                {children}
              </div>
            </div>
          </QueryClientProvider>
        ),
      });
      const box = (await screen.findByRole('textbox', { name: 'Message Ana' })) as HTMLTextAreaElement;
      const shown = () => getComputedStyle(document.querySelector('.qchips')!).display !== 'none';
      act(() => box.focus());
      expect(shown()).toBe(true);
      fireEvent.pointerDown(box);
      expect(shown()).toBe(false);
      act(() => box.blur());
      expect(shown()).toBe(true);
      act(() => box.focus());
      expect(shown()).toBe(true);
      fireEvent.change(box, { target: { value: 'Hi' } });
      expect(shown()).toBe(false);
    } finally {
      style.remove();
    }
  });

  it("a starter's words stay in the chat they were pressed in: another chat shown in its place neither takes them nor the focus", async () => {
    seed([]);
    queryClient.setQueryData(['thread', 't2', 'timeline'], { pages: [{ messages: [], next_cursor: null, read_marks: {} }], pageParams: [null] });
    serve(() => ({ status: 200, body: {} }));
    const starters = ['Add a widget showing…'];
    const { rerender } = render(<Conversation id={T} variant="side" title="Ana" actor="bot:qa" from={FROM} starters={starters} />, {
      wrapper: ({ children }) => <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>,
    });
    fireEvent.click(await screen.findByRole('button', { name: 'Add a widget showing…' }));
    expect((screen.getByRole('textbox', { name: 'Message Ana' }) as HTMLTextAreaElement).value).toBe('Add a widget showing ');
    (document.activeElement as HTMLElement).blur();
    rerender(<Conversation id="t2" variant="side" title="Bob" actor="bot:bob" from={FROM} />);
    const bob = (await screen.findByRole('textbox', { name: 'Message Bob' })) as HTMLTextAreaElement;
    expect(bob.value).toBe('');
    expect(document.activeElement).not.toBe(bob);
  });
});

describe('scrolled up', () => {
  const settle = () => act(async () => {});
  const foot = () => document.querySelector('.chat-foot')!;
  const jump = () => document.querySelector('.jump')!;
  async function long() {
    serve(() => ({ status: 200, body: {} }));
    seed(Array.from({ length: 20 }, (_, i) => msg(i + 1, 'bot:qa', `Line ${i + 1}`)));
    show();
    await settle();
    const log = screen.getByRole('log', { name: 'Chat with Ana' });
    const to = async (fromEnd: number) => {
      log.scrollTo({ top: log.scrollHeight - VIEW - fromEnd });
      await settle();
    };
    return { log, to };
  }

  it('marks the foot while up past the asks, so they fade, and clears it only back at the end', async () => {
    const { to } = await long();
    expect(foot().hasAttribute('data-up')).toBe(false);
    await to(80);
    expect(foot().hasAttribute('data-up')).toBe(false);
    await to(150);
    expect(foot().hasAttribute('data-up')).toBe(true);
    // the room the asks give back brings the end nearer: it stays up until the reader is at the end
    await to(60);
    expect(foot().hasAttribute('data-up')).toBe(true);
    await to(0);
    expect(foot().hasAttribute('data-up')).toBe(false);
  });

  it('shows Jump to latest a window up, counts what came in since, and goes to the end on a press', async () => {
    const { log, to } = await long();
    expect(jump().classList.contains('is-on')).toBe(false);
    await to(VIEW - 20);
    expect(jump().classList.contains('is-on')).toBe(false);
    await to(VIEW * 2);
    expect(jump().classList.contains('is-on')).toBe(true);
    const button = screen.getByRole('button', { name: 'Jump to latest' });
    expect(button.textContent).toBe('');

    emit('messages', [{ id: 'm21', conversation_id: T, message: msg(21, 'bot:qa', 'One more thing') }]);
    emit('messages', [{ id: 'm22', conversation_id: T, message: msg(22, ME, 'Mine, from another tab') }]);
    emit('messages', [{ id: 'm23', conversation_id: T, message: msg(23, 'bot:qa', 'And another') }]);
    await settle();
    expect(screen.getByRole('button', { name: 'Jump to latest, 2 new' })).toBe(button);
    expect(document.querySelector('.jump-n')?.textContent).toBe('2');

    fireEvent.click(button);
    await waitFor(() => expect(log.scrollTop).toBe(log.scrollHeight - VIEW));
    await settle();
    expect(jump().classList.contains('is-on')).toBe(false);
    expect(document.querySelector('.jump-n')).toBeNull();
    expect(foot().hasAttribute('data-up')).toBe(false);
  });

  it('counts nothing for older messages loaded above', async () => {
    const { to } = await long();
    await to(VIEW * 2);
    act(() => {
      queryClient.setQueryData<Timeline>(key, (d) => d && { pages: [...d.pages, { messages: [msg(0, 'bot:qa', 'Older')], next_cursor: null }], pageParams: [...d.pageParams, 'c'] });
    });
    await settle();
    expect(screen.getByRole('button', { name: 'Jump to latest' })).toBeTruthy();
  });
});

describe('the head', () => {
  it('says under the name which chat this is: a task’s own, to the task, or the agent’s main chat', () => {
    serve(() => ({ status: 200, body: {} }));
    const wrapper = ({ children }: { children: ReactNode }) => <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>;
    const head = (session: Session) => (
      <Conversation id={T} variant="side" title="Legal Owner" actor="bot:qa" session={session} />
    );
    const { rerender } = render(head({ task: 'k9', title: 'Randazzo: reply letter' }), { wrapper });
    expect(screen.getByRole('link', { name: 'Randazzo: reply letter' }).getAttribute('href')).toBe('/task/k9');
    expect(screen.queryByText('Main chat')).toBeNull();
    // The box still names only the agent.
    expect(screen.getByRole('textbox', { name: 'Message Legal Owner' })).toBeTruthy();

    rerender(head('main'));
    expect(screen.getByText('Main chat')).toBeTruthy();
    expect(screen.queryByRole('link', { name: 'Randazzo: reply letter' })).toBeNull();
  });
});

describe('a chat head', () => {
  const scout: Actor = { id: 'bot:0190-sc', kind: 'agent', name: 'Scout', slug: 'scout' };
  const head = (actor: string | undefined, title: string) => {
    serve(() => ({ status: 200, body: {} }));
    queryClient.setQueryData(['directory'], { actors: [scout], byId: { [scout.id]: scout } });
    render(<Conversation id={T} variant="side" title={title} actor={actor} from={null} />, {
      wrapper: ({ children }) => <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>,
    });
  };

  it("links an agent's name to its page, by slug", () => {
    head(scout.id, 'Scout');
    expect(screen.getByRole('link', { name: 'Scout' }).getAttribute('href')).toBe('/team/scout');
  });

  it("links a person's name to their page, by id", () => {
    head('human:p7', 'Kim Roe');
    expect(screen.getByRole('link', { name: 'Kim Roe' }).getAttribute('href')).toBe('/team/p7');
  });

  it('draws a plain name when the chat names no teammate', () => {
    head(undefined, 'Launch');
    expect(screen.getByText('Launch')).toBeTruthy();
    expect(screen.queryByRole('link', { name: 'Launch' })).toBeNull();
  });
});

describe('an agent answering', () => {
  const qa: Actor = { id: 'bot:qa', kind: 'agent', name: 'QA Owner', slug: 'qa-owner' };
  type State = 'up_next' | 'cant_reply' | 'working' | 'replied' | 'no_reply' | 'stopped';
  const wait = (state: State, message: string, more: Record<string, unknown> = {}) => ({
    actor: 'bot:qa', name: 'QA Owner', state, detail: 'Starting', since: at(3), run_id: null, fix: null, message_id: message, ...more,
  });
  const waiting = (...bots: Record<string, unknown>[]) => emit('threads', [{ kind: 'bot_status', thread_id: T, root_id: T, bots }]);
  const live = () => document.querySelector('.msg.is-live')?.textContent ?? null;
  const wrapper = ({ children }: { children: ReactNode }) => <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>;
  const words = (text: string) => emit('runs', [{ run_id: 'r1', conversation_id: T, output: { kind: 'delta', payload: { text } } }]);
  const starts = (run = 'r1') => emit('runs', [{ run_id: run, conversation_id: T, bot_id: 'qa', state: 'running' }]);
  beforeEach(() => {
    serve(() => ({ status: 200, body: {} }));
    queryClient.setQueryData(['directory'], { actors: [qa], byId: { [qa.id]: qa } });
  });

  it('keeps the Tico bar on the thread status stream when it opens', () => {
    const bar = render(<TicoDot id={T} />, { wrapper });
    expect(followScope).toHaveBeenLastCalledWith({ thread: T });

    bar.rerender(<Conversation id={T} variant="tico" />);
    expect(followScope).toHaveBeenLastCalledWith({ thread: T });

    waiting(wait('up_next', 'm2'));
    expect(live()).toContain('Got it');
    starts();
    waiting(wait('working', 'm2', { run_id: 'r1', detail: 'Thinking' }));
    words('I found the task');
    expect(live()).toContain('I found the task');

    waiting(wait('replied', 'm2'));
    expect(live()).toBeNull();
  });

  it("on a task's comments: the agent an @mention woke got it, then writes its reply under the comment, then the reply takes its place", () => {
    const view = { comments: true } as const;
    const comments = ['thread', T, 'timeline', view];
    const ask = msg(3, ME, '@qa-owner can you see why this page looks bad?');
    queryClient.setQueryData(comments, { pages: [{ messages: [msg(1, 'bot:qa', 'QA report'), ask], next_cursor: null }], pageParams: [null] });
    render(<Conversation id={T} variant="task" view={view} task={{ id: 'k1' }} />, { wrapper });
    expect(live()).toBeNull();

    waiting(wait('up_next', ask.id));
    expect(live()).toContain('QA Owner');
    expect(live()).toContain('Got it');
    waiting(wait('up_next', ask.id, { detail: 'Busy with other work' }));
    expect(live()).toContain('Got it · Busy with other work');

    // its run starts: the same row, now at work, and its words as they come
    starts();
    waiting(wait('working', ask.id, { run_id: 'r1', detail: 'Thinking' }));
    expect(document.querySelectorAll('.msg.is-live')).toHaveLength(1);
    expect(live()).toContain('Working…');
    words('The page loads an old stylesheet');
    expect(live()).toContain('The page loads an old stylesheet');

    // an agent's work for anything else stays in its session, not here
    emit('runs', [{ run_id: 'r2', conversation_id: T, bot_id: 'builder', state: 'running' }]);
    expect(document.querySelectorAll('.msg.is-live')).toHaveLength(1);

    const reply = msg(4, 'bot:qa', 'The page loads an old stylesheet: fixed.', { in_reply_to: ask.id, refs: { turn_id: 'r1' } });
    act(() => {
      const d = queryClient.getQueryData<TimelineData>(comments);
      if (d) queryClient.setQueryData(comments, upsertMessage(d, T, reply));
    });
    emit('messages', [{ id: reply.id, conversation_id: T, message: reply }]);
    waiting(wait('replied', ask.id));
    expect(live()).toBeNull();
    expect(screen.getAllByText('The page loads an old stylesheet: fixed.')).toHaveLength(1);
  });

  it("says in one line that the run ended with no reply, and an unrelated later message of the agent's leaves its row and that line", () => {
    show();
    waiting(wait('up_next', 'm2'));
    starts();
    waiting(wait('working', 'm2', { run_id: 'r1', detail: 'Thinking' }));
    // the agent posts about something else: the server still says it works on m2
    const other = msg(3, 'bot:qa', 'Unrelated: the nightly report is out.');
    emit('messages', [{ id: other.id, conversation_id: T, message: other }]);
    expect(live()).toContain('Working…');

    waiting(wait('no_reply', 'm2'));
    expect(live()).toBeNull();
    expect(screen.getByText('QA Owner finished without replying')).toBeTruthy();
    const another = msg(4, 'bot:qa', 'Also unrelated.');
    emit('messages', [{ id: another.id, conversation_id: T, message: another }]);
    expect(screen.getByText('QA Owner finished without replying')).toBeTruthy();
    // a minute on the server lists it no more
    waiting();
    expect(screen.queryByText(/without replying/)).toBeNull();
  });

  it('says the agent stopped when its run fails before a reply, and its next run takes the line away', () => {
    show();
    starts();
    waiting(wait('working', 'm2', { run_id: 'r1' }));
    waiting(wait('stopped', 'm2', { wake_id: 'w1', retryable: false, retry_id: null }));
    expect(live()).toBeNull();
    expect(screen.getByText('Stopped before replying')).toBeTruthy();
    // not retryable for this reader: no Retry
    expect(screen.queryByRole('button', { name: 'Retry' })).toBeNull();

    starts('r2');
    waiting(wait('working', 'm2', { run_id: 'r2', detail: 'Thinking' }), wait('stopped', 'm2'));
    expect(screen.queryByText(/Stopped before replying/)).toBeNull();
    expect(live()).toContain('Working…');
  });

  it('retries a stopped wake once with its stopped run, busy until the status moves on', async () => {
    // the status read after the Retry answers only when let go: the push of the new status comes first
    let readAgain!: () => void;
    const reread = new Promise<{ status: number; body: unknown }>((done) => (readAgain = () => done({ status: 200, body: { bots: [wait('up_next', 'm2', { wake_id: 'w1' })] } })));
    serve((url) => (url.includes('/retry') ? { status: 200, body: { wake_id: 'w1', retry_id: 'run1', job_id: 'j1', state: 'queued', at: at(4) } } : reread));
    show();
    waiting(wait('stopped', 'm2', { wake_id: 'w1', retryable: true, retry_id: 'run1' }));
    expect(screen.getByText('Stopped before replying ·')).toBeTruthy();
    const retry = screen.getByRole('button', { name: 'Retry' });
    fireEvent.click(retry);
    fireEvent.click(retry);
    expect(retry.getAttribute('aria-busy')).toBe('true');
    await waitFor(() => expect(posts.filter((p) => p.url.includes('/retry'))).toHaveLength(1));
    expect(posts.find((p) => p.url.includes('/retry'))).toMatchObject({ url: '/api/v2/wakes/w1/retry', body: { retry_id: 'run1' } });
    expect(keyOf.get(posts.find((p) => p.url.includes('/retry'))!)).toBeTruthy();
    // still busy until the status says what became of it: queued again, the agent got it
    expect(screen.getByRole('button', { name: 'Retry' }).getAttribute('aria-busy')).toBe('true');
    waiting(wait('up_next', 'm2', { wake_id: 'w1' }));
    expect(screen.queryByRole('button', { name: 'Retry' })).toBeNull();
    expect(live()).toContain('Got it');
    await act(async () => readAgain());
  });

  it('keeps a refused Retry said while the status read again offers no Retry, and drops it for a new run of the wake', async () => {
    serve((url) => (url.includes('/retry') ? { status: 409, body: { error: { code: 'paused', detail: 'QA Owner is paused' } } } : new Promise(() => {})));
    show();
    waiting(wait('stopped', 'm2', { wake_id: 'w1', retryable: true, retry_id: 'run1' }));
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    expect((await screen.findByRole('alert')).textContent).toBe('QA Owner is paused');
    // paused: the same wake, no Retry now; the refusal says why
    waiting(wait('stopped', 'm2', { wake_id: 'w1', retryable: false, retry_id: null }));
    expect(screen.queryByRole('button', { name: 'Retry' })).toBeNull();
    expect(screen.getByRole('alert').textContent).toBe('QA Owner is paused');
    // a new run of it stopped too, and may be retried: the old refusal is not its
    waiting(wait('stopped', 'm2', { wake_id: 'w1', retryable: true, retry_id: 'run2' }));
    expect(screen.getByRole('button', { name: 'Retry' })).toBeTruthy();
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('says nothing when a Retry finds the wake answered already', async () => {
    serve((url) => (url.includes('/retry') ? { status: 409, body: { error: { code: 'answered', detail: 'It replied already' } } } : new Promise(() => {})));
    show();
    waiting(wait('stopped', 'm2', { wake_id: 'w1', retryable: true, retry_id: 'run1' }));
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await waitFor(() => expect(posts.filter((p) => p.url.includes('/retry'))).toHaveLength(1));
    await waitFor(() => expect(screen.getByRole('button', { name: 'Retry' }).getAttribute('aria-busy')).toBeNull());
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it("draws a sub-thread's stopped agent from its root's status, as the stream sends it, and a Retry reads the root's again", async () => {
    const SUB = 'sub1';
    const reads: string[] = [];
    serve((url) => {
      reads.push(url);
      if (url.includes(`/threads/${SUB}/timeline`)) return { status: 200, body: { messages: [msg(5, ME, 'In the sub-thread', { thread_id: SUB, conversation_id: SUB })], next_cursor: null, read_marks: {}, thread: { root_id: T }, bot_status: [] } };
      if (url.includes('/retry')) return { status: 200, body: { wake_id: 'w1', retry_id: 'run1', job_id: 'j1', state: 'queued', at: at(6) } };
      return { status: 200, body: { bots: [] } };
    });
    queryClient.setQueryData(['me'], { id: ME, email: '', role: 'person', slug: null });
    render(chat(SUB), { wrapper: ({ children }) => <QueryClientProvider client={queryClient}>{children}</QueryClientProvider> });
    expect(await screen.findByText('In the sub-thread')).toBeTruthy();
    // the stream names the root
    emit('threads', [{ kind: 'bot_status', thread_id: T, root_id: T, bots: [wait('stopped', 'm5', { wake_id: 'w1', retryable: true, retry_id: 'run1' })] }]);
    expect(screen.getByText('Stopped before replying ·')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await waitFor(() => expect(reads.some((u) => u.endsWith(`/threads/${T}/bot-status`))).toBe(true));
    expect(reads.some((u) => u.includes(`/threads/${SUB}/bot-status`))).toBe(false);
  });

  it("says a refused Retry under the line and offers it again, but says nothing when the wake already moved on", async () => {
    let refusal = { code: 'paused', detail: 'QA Owner is paused' };
    serve((url) => (url.includes('/retry') ? { status: 409, body: { error: refusal } } : { status: 200, body: { bots: [wait('stopped', 'm2', { wake_id: 'w1', retryable: true, retry_id: 'run1' })], version: 0 } }));
    show();
    waiting(wait('stopped', 'm2', { wake_id: 'w1', retryable: true, retry_id: 'run1' }));
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    expect((await screen.findByRole('alert')).textContent).toBe('QA Owner is paused');
    expect(screen.getByRole('button', { name: 'Retry' }).getAttribute('aria-busy')).toBeNull();

    refusal = { code: 'superseded', detail: 'A newer message superseded it' };
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await waitFor(() => expect(posts.filter((p) => p.url.includes('/retry'))).toHaveLength(2));
    await waitFor(() => expect(screen.queryByRole('alert')).toBeNull());
  });

  it('counts the minutes on a working line once it has gone two', () => {
    show();
    starts();
    const ago = (min: number) => new Date(Date.now() - min * 60_000).toISOString();
    waiting(wait('working', 'm2', { run_id: 'r1', detail: 'Thinking', since: ago(1) }));
    expect(live()).toContain('Working…');
    expect(live()).not.toMatch(/min/);
    waiting(wait('working', 'm2', { run_id: 'r1', detail: 'Thinking', since: ago(3) }));
    expect(live()).toContain('Working… 3 min');
    // a screen reader hears what it does and for how long; never its streaming words
    const heard = () => [...document.querySelectorAll('.sr-only[role="status"]')].map((e) => e.textContent).join('|');
    expect(heard()).toContain('QA Owner: Working… 3 min');
    words('Half way there');
    expect(heard()).not.toContain('Half way');
    expect(heard()).not.toContain('Working');
  });

  it("draws nothing for a run the server lists no row for, and says what stops an agent that can't reply", () => {
    show();
    starts();
    words('Working on something else');
    expect(live()).toBeNull();

    const href = '/settings/computers?open=computer%3Ar1';
    waiting(wait('cant_reply', 'm2', { detail: 'Its computer is offline', fix: { label: 'Fix', href } }));
    expect(screen.getByText("QA Owner can't reply. Its computer is offline")).toBeTruthy();
    expect(screen.getByRole('link', { name: 'Fix it' }).getAttribute('href')).toBe(href);
  });

  it("names a plan at its usage limit with Switch model and Wait, and Wait hides the line (#3967)", () => {
    show();
    const until = '2026-11-26T17:40:00+00:00';
    const sent = 'It hit its Antigravity usage limit (resets Nov 26 17:40 UTC)';
    waiting(wait('cant_reply', 'm2', { detail: sent, code: 'payer_wait', until, fix: { label: 'Switch model', href: '#/bot/qa-owner/model' } }));
    // The server's UTC reset reads in the person's own time.
    const limit = `It hit its Antigravity usage limit (resets ${fmtWhen(until)})`;
    expect(screen.getByText(`QA Owner can't reply. ${limit}`)).toBeTruthy();
    // Switch model opens the agent's model picker, not its whole settings.
    const fix = screen.getByRole('link', { name: 'Switch model' });
    expect(fix.getAttribute('href')).toContain('/team/qa-owner?tab=model');
    fireEvent.click(screen.getByRole('button', { name: 'Wait' }));
    expect(screen.queryByText(`QA Owner can't reply. ${limit}`)).toBeNull();
    // Another cause comes back with its own fix, and no Wait: only a usage limit can be sat out.
    waiting(wait('cant_reply', 'm2', { detail: 'Its checkout is on Shared cloud machine', code: 'worktree_home', fix: { label: 'Open Computers', href: '#/settings/computers' } }));
    expect(screen.getByRole('link', { name: 'Open Computers' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Wait' })).toBeNull();
  });

  it('offers Wake now when a wake ran nothing, and taking it asks the server to wake the machine (#3967)', async () => {
    serve(() => ({ status: 200, body: { woken: true } }));
    show();
    const spent = 'Its cloud machine was woken at 21:40 UTC and ran nothing; it is not woken again for this work';
    waiting(wait('cant_reply', 'm2', { detail: spent, code: 'wake_spent', fix: { label: 'Wake now', href: null, post: '/api/v2/bots/qa/cloud-machine/wake' } }));
    fireEvent.click(screen.getByRole('button', { name: 'Wake now' }));
    await waitFor(() => expect(posts.some((p) => p.url.endsWith('/api/v2/bots/qa/cloud-machine/wake'))).toBe(true));
    await waitFor(() => expect(screen.queryByText(`QA Owner can't reply. ${spent}`)).toBeNull());
  });

  it('counts a reply the agent posted with a tool: no typing comes back while its run goes on', () => {
    show();
    starts();
    waiting(wait('working', 'm2', { run_id: 'r1' }));
    words('Let me file it');
    expect(live()).toContain('Let me file it');
    const posted = msg(3, 'bot:qa', 'Filed it: see the task.', { refs: { by_run: 'r1' } });
    emit('messages', [{ id: posted.id, conversation_id: T, message: posted }]);
    waiting(wait('replied', 'm2'));
    expect(live()).toBeNull();
    words(' and more');
    emit('runs', [{ run_id: 'r1', conversation_id: T, output: { kind: 'tool', compact: true, seq: 9, label: 'Reading Finance' } }]);
    expect(live()).toBeNull();
  });

  it('shows the agent at work from the thread status when the chat opens mid-run', () => {
    queryClient.setQueryData(['thread', T, 'waits'], { bots: [wait('working', 'm2', { run_id: 'r9', detail: 'Reading Finance' })], version: 0 });
    show();
    expect(live()).toContain('Reading Finance');
  });

  it('draws nothing on opening for a run the stream last had under way when the server lists no row', () => {
    queryClient.setQueryData(['thread', T, 'live'], [{ run: 'r0', bot: 'bot:qa', parts: ['Old words'], typing: null, doing: 'type', ended: false }]);
    queryClient.setQueryData(['thread', T, 'waits'], { bots: [], version: 0 });
    show();
    expect(live()).toBeNull();
    expect(screen.queryByText('Old words')).toBeNull();
  });

  it('keeps the newest status when an older read lands after it', async () => {
    const v1 = 4;
    const v2 = 7;
    let read: () => void = () => {};
    serve((url) =>
      url.includes('/bot-status')
        ? new Promise((done) => (read = () => done({ status: 200, body: { bots: [wait('working', 'm2', { run_id: 'r1', detail: 'Thinking' })], version: v1 } })))
        : { status: 200, body: {} },
    );
    show();
    // a read starts (the stream said the status moved without carrying it), then the stream's newer status lands
    emit('threads', [{ kind: 'bot_status', thread_id: T }]);
    emit('threads', [{ kind: 'bot_status', thread_id: T, bots: [wait('no_reply', 'm2')], version: v2 }]);
    expect(screen.getByText('QA Owner finished without replying')).toBeTruthy();
    await act(async () => read());
    await waitFor(() => expect(queryClient.isFetching({ queryKey: ['thread', T, 'waits'] })).toBe(0));
    expect(live()).toBeNull();
    expect(screen.getByText('QA Owner finished without replying')).toBeTruthy();
    expect(queryClient.getQueryData<{ version: number }>(['thread', T, 'waits'])?.version).toBe(v2);
  });

  it("keeps the agent's \"Got it\" when a read made before the thread's first status change lands after it", async () => {
    let read: () => void = () => {};
    serve((url) =>
      url.includes('/bot-status') ? new Promise((done) => (read = () => done({ status: 200, body: { bots: [], version: 0 } }))) : { status: 200, body: {} },
    );
    show();
    emit('threads', [{ kind: 'bot_status', thread_id: T }]);
    emit('threads', [{ kind: 'bot_status', thread_id: T, bots: [wait('up_next', 'm2')], version: 3 }]);
    expect(live()).toContain('Got it');
    await act(async () => read());
    await waitFor(() => expect(queryClient.isFetching({ queryKey: ['thread', T, 'waits'] })).toBe(0));
    expect(live()).toContain('Got it');
  });

  it('reads the status again every few minutes only while a row could still end without the stream saying so', () => {
    const every = waitsQuery(T).refetchInterval as unknown as (q: { state: { data?: { bots: unknown[] } } }) => number | false;
    expect(every({ state: { data: { bots: [wait('replied', 'm2')] } } })).toBe(false);
    expect(every({ state: { data: { bots: [] } } })).toBe(false);
    expect(every({ state: { data: { bots: [wait('replied', 'm2'), wait('up_next', 'm3')] } } })).toBe(5 * 60_000);
  });

  it("an agent's session opened mid task turn shows its reply being written, though no person's message woke it", () => {
    queryClient.setQueryData(['thread', T, 'live'], [
      { run: 'r5', bot: 'bot:qa', parts: [], typing: 'Fixing the header', doing: 'type', ended: false },
      { run: 'r6', bot: 'bot:builder', parts: [], typing: 'Another agent', doing: 'type', ended: false },
    ]);
    queryClient.setQueryData(['thread', T, 'waits'], { bots: [], version: 0 });
    const view = { session: 'bot:qa' } as const;
    queryClient.setQueryData(['thread', T, 'timeline', view], { pages: [{ messages: [], next_cursor: null }], pageParams: [null] });
    render(<Conversation id={T} variant="task" view={view} task={{ id: 'k1' }} />, { wrapper });
    expect(document.querySelectorAll('.msg.is-live')).toHaveLength(1);
    expect(live()).toContain('Fixing the header');
  });

  it("an agent's session drops its run's row once the run posts with a tool, though a caller's turn_id names another run", () => {
    queryClient.setQueryData(['thread', T, 'live'], [{ run: 'r5', bot: 'bot:qa', parts: ['Fixing the header'], typing: null, doing: 'type', ended: false }]);
    queryClient.setQueryData(['thread', T, 'waits'], { bots: [], version: 0 });
    const view = { session: 'bot:qa' } as const;
    queryClient.setQueryData(['thread', T, 'timeline', view], { pages: [{ messages: [], next_cursor: null }], pageParams: [null] });
    render(<Conversation id={T} variant="task" view={view} task={{ id: 'k1' }} />, { wrapper });
    expect(live()).toContain('Fixing the header');
    const posted = msg(3, 'bot:qa', 'Fixed the header.', { refs: { by_run: 'r5', turn_id: 'r0' } });
    emit('messages', [{ id: posted.id, conversation_id: T, message: posted }]);
    expect(live()).toBeNull();
  });

  it('tells a screen reader the agent got the message, and how its run ended', () => {
    show();
    const said = () => screen.queryAllByRole('status').map((e) => e.textContent);
    waiting(wait('up_next', 'm2'));
    expect(said()).toContain('QA Owner got your message');
    waiting(wait('no_reply', 'm2'));
    expect(said()).toContain('QA Owner finished without replying');
  });

  it('never gives a queued @mention the agent run on something else: the comment shows it got it, not that work', () => {
    const view = { comments: true } as const;
    const ask = msg(3, ME, '@qa-owner can you check this?');
    queryClient.setQueryData(['thread', T, 'timeline', view], { pages: [{ messages: [ask], next_cursor: null }], pageParams: [null] });
    render(<Conversation id={T} variant="task" view={view} task={{ id: 'k1' }} />, { wrapper });
    starts();
    words('Filing the report');
    waiting(wait('working', 'm9', { run_id: 'r1', detail: 'Thinking' }), wait('up_next', ask.id, { detail: 'Busy with other work' }));
    expect(document.querySelectorAll('.msg.is-live')).toHaveLength(1);
    expect(live()).toContain('Got it · Busy with other work');
    expect(screen.queryByText('Filing the report')).toBeNull();
  });

  it('draws one row for an agent with two runs: the one the server lists first', () => {
    queryClient.setQueryData(['thread', T, 'live'], [{ run: 'r0', bot: 'bot:qa', parts: ['Old words'], typing: null, doing: 'type', ended: false }]);
    show();
    starts('r2');
    waiting(wait('working', 'm2', { run_id: 'r2', detail: 'Thinking' }), wait('working', 'm1', { run_id: 'r0' }));
    emit('runs', [{ run_id: 'r2', conversation_id: T, output: { kind: 'delta', payload: { text: 'New words' } } }]);
    expect(document.querySelectorAll('.msg.is-live')).toHaveLength(1);
    expect(live()).toContain('New words');
  });
});

describe("a task's Comments (R1 to R4)", () => {
  const wrapper = ({ children }: { children: ReactNode }) => <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>;
  const comments = (more: Partial<Parameters<typeof Conversation>[0]> = {}) =>
    render(<Conversation id={T} variant="task" title="Builder" task={{ id: 'task1' }} pageReads {...more} />, { wrapper });
  // read at `readAt` (a minute of today's noon hour, as `at` gives): the newest page's window reaches that time
  const seedMore = (messages: ChatMessage[], more: boolean, readAt = at(59)) =>
    queryClient.setQueryData(key, { pages: [{ messages, next_cursor: more ? 1 : null, read_marks: { [T]: 9 } }], pageParams: [null] }, { updatedAt: Date.parse(readAt) });
  const texts = () => [...document.querySelectorAll('.vl-item')].map((el) => el.textContent ?? '');

  it('draws event lines among the messages by time, only inside the time the loaded messages cover', () => {
    serve(() => ({ status: 200, body: {} }));
    // the oldest loaded message to the newest, or to when the newest page was read
    seedMore([msg(10, 'bot:qa', 'Staging passed'), msg(12, 'bot:qa', 'Ready')], true, at(15));
    const lines = [
      { key: 'old', at: at(5), icon: 'close', text: 'Closed' },
      { key: 'mid', at: at(11), icon: 'arrow', who: 'Builder', to: 'QA Owner', text: '' },
      { key: 'end', at: at(14), icon: 'check', text: 'Done', via: 'Slack' },
      { key: 'later', at: at(20), icon: 'refresh', text: 'Reopened by Ana' },
    ] as const;
    comments({ lines: [...lines] });
    const rows = texts();
    expect(rows.some((r) => r.includes('Closed') || r.includes('Reopened'))).toBe(false);
    const order = ['Staging passed', 'Builder to QA Owner', 'Ready', 'Done via Slack'].map((w) => rows.findIndex((r) => r.includes(w)));
    expect(order.every((i, n) => i >= 0 && (n === 0 || i > order[n - 1]!))).toBe(true);
    // each line's mark a drawn icon and its parts apart by spacing: no typed glyph, no middle dot
    const marks = [...document.querySelectorAll('.stream-ev')];
    expect(marks.length).toBe(2);
    for (const line of marks) {
      expect(line.querySelector('.stream-ev-ico svg.ico')).toBeTruthy();
      expect(line.textContent).not.toMatch(/[·✓✕↺⇄▸→]/);
    }
    cleanup();
    // all loaded: still nothing from before the oldest message
    seedMore([msg(10, 'bot:qa', 'Staging passed')], false, at(15));
    comments({ lines: [...lines] });
    expect(texts().some((r) => r.includes('Closed'))).toBe(false);
    expect(texts().some((r) => r.includes('Done'))).toBe(true);
    cleanup();
    // no message loaded, or only one being sent: no window, no history
    seedMore([msg(10, ME, 'Sending', { pending: 'sending', id: 'tmp:1', seq: undefined })], false, at(59));
    comments({ lines: [...lines] });
    expect(texts().some((r) => r.includes('Done') || r.includes('Builder to QA Owner'))).toBe(false);
  });

  it('opens a bundle in place', () => {
    serve(() => ({ status: 200, body: {} }));
    seedMore([msg(1, 'bot:qa', 'Morning'), msg(2, ME, 'Hi')], false, at(5));
    comments({ lines: [{ key: 'b', at: at(3), icon: 'chevron', who: 'Builder', text: '2 files', items: [{ key: 'f1', text: 'release-report' }, { key: 'f2', text: 'CI run', href: 'https://ci.acme.example/7' }] }] });
    expect(screen.queryByText('release-report')).toBeNull();
    const bundle = screen.getByRole('button', { name: /Builder 2 files/ });
    // its parts stand apart by spacing, never a middle dot; its mark a drawn chevron, not a typed one
    expect(bundle.textContent).not.toMatch(/[·▸▾]/);
    expect(bundle.querySelector('.stream-ev-ico svg.ico')).toBeTruthy();
    fireEvent.click(bundle);
    expect(bundle.getAttribute('aria-expanded')).toBe('true');
    expect(screen.getByText('release-report')).toBeTruthy();
    expect(screen.getByRole('link', { name: 'CI run' }).getAttribute('href')).toBe('https://ci.acme.example/7');
  });

  it('draws an ask under the message that asks it with the amber dot, and folds an older same question to "Asked again below"', () => {
    serve(() => ({ status: 200, body: {} }));
    seedMore([msg(1, 'bot:qa', 'Which DSN, old?'), msg(2, 'bot:qa', 'Which DSN?')], false);
    comments({
      asks: [
        { key: 'qmark:a', message: 'm1', who: 'bot:qa', node: <button type="button">Old answer</button>, again: true },
        { key: 'qmark:b', message: 'm2', who: 'bot:qa', node: <button type="button">Existing</button> },
      ],
    });
    expect(screen.getAllByRole('img', { name: 'Your turn' })).toHaveLength(1);
    expect(screen.getByRole('button', { name: 'Existing' })).toBeTruthy();
    expect(screen.queryByText('Which DSN, old?')).toBeNull();
    const again = screen.getByRole('button', { name: /Asked again below/ });
    expect(again.textContent).not.toMatch(/[·↻]/);
    fireEvent.click(again);
    expect(screen.getByText('Which DSN, old?')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Old answer' })).toBeTruthy();
  });

  it('says Your turn with its count and a drawn arrow up, no middle dot or typed arrow', () => {
    const onGo = vi.fn();
    render(<YourTurn n={3} onGo={onGo} />);
    const go = screen.getByRole('button', { name: 'Your turn (3)' });
    expect(go.textContent).toBe('Your turn3');
    expect(go.querySelector('svg.ico.flip')).toBeTruthy();
    fireEvent.click(go);
    expect(onGo).toHaveBeenCalledOnce();
  });

  it('draws an ask no loaded message backs as a row of its own, at the top of the loaded messages when it is older', () => {
    serve(() => ({ status: 200, body: {} }));
    seedMore([msg(10, 'bot:qa', 'Staging passed')], true);
    comments({ asks: [{ key: 'qmark:c', who: 'bot:qa', at: at(1), text: 'Which DSN should production use?' }] });
    const rows = texts();
    const ask = rows.findIndex((r) => r.includes('Which DSN should production use?'));
    expect(ask).toBeGreaterThanOrEqual(0);
    expect(ask).toBeLessThan(rows.findIndex((r) => r.includes('Staging passed')));
  });

  it('lands a deep link to an ask on the message that asks it, lit for a moment', async () => {
    serve(() => ({ status: 200, body: {} }));
    seedMore([msg(1, 'bot:qa', 'Staging passed'), msg(2, 'bot:qa', 'Which DSN?'), msg(3, 'bot:qa', 'Later')], false);
    comments({ asks: [{ key: 'qmark:b', message: 'm2', who: 'bot:qa' }], focus: 'qmark:b' });
    await waitFor(() => expect(document.querySelector('.is-lit')?.textContent).toContain('Which DSN?'));
  });

  it('lights the row a link lands on in its own frame: the message is never drawn afresh', async () => {
    serve(() => ({ status: 200, body: {} }));
    seedMore([msg(1, 'bot:qa', 'Staging passed'), msg(2, 'bot:qa', 'Which DSN?')], false);
    comments({ asks: [{ key: 'qmark:b', message: 'm2', who: 'bot:qa' }], focus: 'qmark:b' });
    const words = screen.getByText('Which DSN?');
    await waitFor(() => expect(words.closest('.vl-item')?.classList.contains('is-lit')).toBe(true));
    expect(document.contains(words)).toBe(true);
  });

  it('draws an ask’s answers as a row of their own right under its message, where a link to it lands', async () => {
    serve(() => ({ status: 200, body: {} }));
    seedMore([msg(1, 'bot:qa', 'Which DSN?'), msg(2, 'bot:qa', 'Later')], false);
    comments({ asks: [{ key: 'qmark:a', message: 'm1', who: 'bot:qa', node: <button type="button">New one</button> }], focus: 'qmark:a' });
    const answers = screen.getByRole('button', { name: 'New one' }).closest('.vl-item')!;
    expect(answers.querySelector('.ask-under')).toBeTruthy();
    expect(answers.previousElementSibling?.textContent).toContain('Which DSN?');
    expect(screen.getByText('Which DSN?').closest('.vl-item')?.querySelector('button')?.textContent).not.toContain('New one');
    // the link lights its answers and the message that asks
    await waitFor(() => expect(answers.classList.contains('is-lit')).toBe(true));
    expect(answers.previousElementSibling?.classList.contains('is-lit')).toBe(true);
  });

  it('reads the next older page at once while the loaded ones draw nothing the reader may see', async () => {
    serve((url) => (url.includes('cursor=5') ? { status: 200, body: { messages: [msg(1, 'bot:qa', 'Older words')], next_cursor: null } } : { status: 200, body: {} }));
    queryClient.setQueryData(key, { pages: [{ messages: [{ id: 'h1', seq: 6, hidden: true }, { id: 'h2', seq: 7, hidden: true }], next_cursor: 5, read_marks: { [T]: 9 } }], pageParams: [null] });
    comments();
    expect(await screen.findByText('Older words')).toBeTruthy();
  });

  it('says so when the older page a blank one needs does not load, and stops there', async () => {
    let reads = 0;
    serve((url) => (url.includes('cursor=5') ? (reads++, { status: 500, body: { error: { code: 'internal', detail: 'Broken' } } }) : { status: 200, body: {} }));
    queryClient.setQueryData(key, { pages: [{ messages: [{ id: 'h1', seq: 6, hidden: true }], next_cursor: 5, read_marks: { [T]: 9 } }], pageParams: [null] });
    render(
      <>
        <Toasts />
        <Conversation id={T} variant="task" title="Builder" task={{ id: 'task1' }} pageReads />
      </>,
      { wrapper },
    );
    expect(await screen.findByText("Older messages didn't load")).toBeTruthy();
    // its read's own retries done, the page is not asked for again by itself
    const asked = reads;
    await act(async () => {
      await new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)));
    });
    expect(reads).toBe(asked);
  });

  it('stops paging back to a linked message once the link’s target goes, saying nothing', async () => {
    let answer: (v: { status: number; body: unknown }) => void = () => {};
    serve((url) => (url.includes('cursor=7') ? new Promise((r) => (answer = r)) : { status: 200, body: {} }));
    queryClient.setQueryData(key, { pages: [{ messages: [msg(10, 'bot:qa', 'Newest')], next_cursor: 7, read_marks: { [T]: 9 } }], pageParams: [null] });
    const view = render(
      <>
        <Toasts />
        <Conversation id={T} variant="task" title="Builder" task={{ id: 'task1' }} pageReads focus="m99" />
      </>,
      { wrapper },
    );
    await waitFor(() => expect(answer).not.toBe(undefined));
    view.rerender(
      <>
        <Toasts />
        <Conversation id={T} variant="task" title="Builder" task={{ id: 'task1' }} pageReads focus={null} />
      </>,
    );
    await act(async () => {
      answer({ status: 200, body: { messages: [msg(1, 'bot:qa', 'Oldest')], next_cursor: null } });
      await screen.findByText('Oldest');
      await new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)));
    });
    expect(screen.queryByText('That message is not in this chat')).toBeNull();
  });

  it('replies to a sub-thread’s message in that thread, and only where the person may post there', async () => {
    const sub = { thread_id: 'sub1', conversation_id: 'sub1' };
    const shut = { thread_id: 'sub2', conversation_id: 'sub2' };
    serve((url) =>
      url.endsWith('/api/v2/threads/sub1')
        ? { status: 200, body: { id: 'sub1', me: { can_post: true } } }
        : url.endsWith('/api/v2/threads/sub2')
          ? { status: 200, body: { id: 'sub2', me: { can_post: false } } }
          : url.endsWith('/messages')
            ? { status: 200, body: { id: 'r1', seq: 9, thread_id: 'sub1', sender_id: ME, body: 'Yes', created_at: at(9) } }
            : { status: 200, body: {} },
    );
    seedMore([msg(1, 'bot:qa', 'In the root'), msg(2, 'bot:qa', 'Under it', sub), msg(3, 'bot:qa', 'Closed to me', shut)], false);
    comments();
    const replyOn = (words: string) => screen.getByText(words).closest('.msg')?.querySelector<HTMLButtonElement>('button[aria-label="Reply"]') ?? null;
    await waitFor(() => expect(replyOn('Under it')).toBeTruthy());
    expect(replyOn('Closed to me')).toBeNull();
    fireEvent.click(replyOn('Under it')!);
    const box = screen.getByRole('textbox', { name: /Message|comment/i });
    fireEvent.change(box, { target: { value: 'Yes' } });
    fireEvent.keyDown(box, { key: 'Enter' });
    await waitFor(() => expect(posts.map((p) => [p.url, (p.body as { in_reply_to?: string }).in_reply_to])).toEqual([['/api/v2/threads/sub1/messages', 'm2']]));
  });

  it('puts ↩ beside the time of every message, which quotes it over the box', () => {
    serve(() => ({ status: 200, body: {} }));
    comments();
    const replies = screen.getAllByRole('button', { name: 'Reply' });
    expect(replies).toHaveLength(2);
    expect(replies.every((b) => b.closest('.msg-meta'))).toBe(true);
    fireEvent.click(replies[0]!);
    expect(screen.getByRole('group', { name: 'Replying to' }).textContent).toContain('Morning');
  });

  it('folds a message drawn past forty lines, measured as drawn, never measuring one too short to; Read all opens it whole', async () => {
    serve(() => ({ status: 200, body: {} }));
    // as drawn: the long one is 41 lines of 20px, the medium one 31 (stays open), the short one 3, a long single line of words wraps to 2
    const drawn = Object.getOwnPropertyDescriptor(HTMLElement.prototype, 'scrollHeight')!;
    const real = window.getComputedStyle.bind(window);
    const style = vi
      .spyOn(window, 'getComputedStyle')
      .mockImplementation((el, pseudo) => (el.classList.contains('msg-body') ? ({ lineHeight: '20px', fontSize: '14px' } as CSSStyleDeclaration) : real(el, pseudo)));
    Object.defineProperty(HTMLElement.prototype, 'scrollHeight', {
      configurable: true,
      get(this: HTMLElement) {
        if (!this.classList.contains('msg-body')) return drawn.get!.call(this);
        if (this.textContent?.includes('Step 45')) return 820;
        if (this.textContent?.includes('Mid 30')) return 620;
        return this.textContent?.includes('Short') ? 60 : 40;
      },
    });
    try {
      const long = Array.from({ length: 45 }, (_, i) => `Step ${i + 1}`).join('\n\n');
      const medium = Array.from({ length: 30 }, (_, i) => `Mid ${i + 1}`).join('\n\n');
      seedMore([msg(1, 'bot:qa', long), msg(2, 'bot:qa', medium), msg(3, 'bot:qa', 'Short\n\nstill\n\nshort'), msg(4, 'bot:qa', 'Wide '.repeat(400))], false);
      comments();
      expect(screen.getAllByRole('button', { name: 'Read all ›' })).toHaveLength(1);
      // the short one is never measured: no style read of its frame
      const read = style.mock.calls.map(([el]) => el as Element).filter((el) => el.classList.contains('msg-body'));
      expect(read.some((el) => el.textContent?.includes('Step 45'))).toBe(true);
      expect(read.some((el) => el.textContent?.includes('Mid 30'))).toBe(true);
      expect(read.some((el) => el.textContent?.includes('Short'))).toBe(false);
      fireEvent.click(screen.getByRole('button', { name: 'Read all ›' }));
      expect((await screen.findByRole('dialog', { name: 'Qa' })).textContent).toContain('Step 45');
    } finally {
      Object.defineProperty(HTMLElement.prototype, 'scrollHeight', drawn);
      style.mockRestore();
    }
  });

  it('marks nothing read itself: its page keeps one read mark per task', async () => {
    serve(() => ({ status: 200, body: {} }));
    const own = { thread_id: 'task-own', conversation_id: 'task-own' };
    queryClient.setQueryData(['thread', 'task-own', 'timeline'], { pages: [{ messages: [msg(1, 'bot:qa', 'Unread', own)], next_cursor: null, read_marks: { 'task-own': 0 } }], pageParams: [null] });
    render(<Conversation id="task-own" variant="task" title="Builder" task={{ id: 'task1' }} pageReads />, { wrapper });
    // another chat, not a task's own thread, drawn after it, marks what it shows read as it always did: once its read
    // is sent, Comments' would have been too
    queryClient.setQueryData(['thread', 'side-read', 'timeline'], { pages: [{ messages: [msg(1, 'bot:qa', 'Hello', { thread_id: 'side-read', conversation_id: 'side-read' })], next_cursor: null, read_marks: { 'side-read': 0 } }], pageParams: [null] });
    render(<Conversation id="side-read" variant="side" title="Ana" actor="bot:qa" />, { wrapper });
    await waitFor(() => expect(posts.filter((p) => p.url.endsWith('/read')).map((p) => p.url)).toEqual(['/api/v2/threads/side-read/read']));
  });
});
