import { notifyManager, QueryClientProvider } from '@tanstack/react-query';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { queryClient } from '@/data';
import { connectionChanged } from '@/data/held';
import type { TimelineView } from '@/live';
import { dispatch, installPatchers } from '@/live/patch';
import { useAimBox, type Aim } from './aim';
import { Conversation } from './Conversation';
import { sendMessage, type TaskSend } from './queries';
import type { ChatMessage, StreamAsk } from './types';

/* A task's thread seen through its views (comments, one agent's session): the real stream patchers, a stand-in server. */

vi.mock('@/live/follow', () => ({ useFollow: vi.fn(), follow: vi.fn() }));
vi.mock('@/tico/dot', () => ({ Dot: () => <span className="dot" />, dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null } }));

const ME = 'human:me';
const T = 'th1';
const at = (min: number) => new Date(new Date().setHours(12, min, 0, 0)).toISOString();
const msg = (seq: number, sender: string, body: string, extra: Partial<ChatMessage> & { session_agent_id?: string | null } = {}): ChatMessage =>
  ({ id: `m${seq}`, seq, thread_id: T, conversation_id: T, sender_id: sender, body, created_at: at(seq), ...extra }) as ChatMessage;

/** What the stand-in server answers: the timeline per view (by its address), who a Reply reaches, a posted comment. */
let pages: { comments: ChatMessage[]; session: ChatMessage[] };
let reach: { actor: string }[];
/** The thread's read mark the timeline reads with. */
let mark: number;
let calls: { url: string; method: string; body: unknown }[];
const json = (body: unknown) => new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });

function serve() {
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    const method = init?.method ?? 'GET';
    calls.push({ url, method, body: typeof init?.body === 'string' ? JSON.parse(init.body) : undefined });
    if (url.includes('/timeline')) {
      const messages = url.includes('comments=true') ? pages.comments : url.includes('session=') ? pages.session : [...pages.comments, ...pages.session];
      return json({ messages, next_cursor: null, read_marks: { [T]: mark } });
    }
    if (url.includes('/reach')) return json({ thread_id: T, reaches: reach, outside: [] });
    if (url.includes('/comments')) {
      const body = JSON.parse(String(init?.body));
      return json({ comment: msg(90, ME, body.text, { in_reply_to: body.in_reply_to ?? null }) });
    }
    return json({});
  });
}

const actors = [
  { id: 'bot:qa', kind: 'agent', name: 'QA agent' },
  { id: 'bot:build', kind: 'agent', name: 'Build agent' },
  { id: 'human:ana', kind: 'person', name: 'Ana Lee' },
];

function show(view: TimelineView, task: TaskSend = { id: 't1' }) {
  return render(<Conversation id={T} variant="task" title="QA agent" view={view} task={task} {...('comments' in view && { compose: 'Add a comment' })} />, {
    wrapper: ({ children }) => <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>,
  });
}

const frame = (m: ChatMessage) => act(() => dispatch('messages', [{ id: m.id, conversation_id: T, message: m }]));
const timelines = () => calls.filter((c) => c.url.includes('/timeline'));

/* jsdom lays nothing out: every box is 1000 tall and every row 50, so the whole chat is drawn. */
const layout: Record<string, PropertyDescriptor> = {
  clientHeight: { get: () => 1000 },
  clientWidth: { get: () => 400 },
  offsetHeight: { get: () => 50 },
  scrollHeight: {
    get(this: HTMLElement) {
      return parseFloat((this.querySelector('.vl-space') as HTMLElement | null)?.style.height ?? '') || 1000;
    },
  },
  scrollTop: {
    get(this: HTMLElement & { _top?: number }) {
      return Math.max(0, Math.min(this._top ?? 0, this.scrollHeight - 1000));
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

beforeAll(() => {
  notifyManager.setScheduler((cb) => cb());
  for (const [k, d] of Object.entries(layout)) Object.defineProperty(HTMLElement.prototype, k, { configurable: true, ...d });
  installPatchers();
});
afterAll(() => {
  for (const [k, d] of saved) if (d) Object.defineProperty(HTMLElement.prototype, k, d);
    else delete (HTMLElement.prototype as unknown as Record<string, unknown>)[k];
});
beforeEach(() => {
  calls = [];
  reach = [{ actor: 'bot:qa' }];
  mark = 1;
  pages = {
    comments: [
      msg(1, 'human:ana', 'Ship it Friday?'),
      msg(2, 'keeper', 'Moved to Review'),
      msg(4, 'bot:qa', 'Checked, it passes', { in_reply_to: 'm1', session_agent_id: 'bot:qa' }),
      msg(5, 'human:ana', 'Thanks', { in_reply_to: 'm4' }),
      msg(6, 'bot:build', 'Build is green'),
    ],
    session: [msg(3, 'bot:qa', 'Running the checks', { session_agent_id: 'bot:qa' })],
  };
  queryClient.setQueryData(['me'], { id: ME, email: '', role: 'person', slug: null });
  queryClient.setQueryData(['directory'], { actors, byId: Object.fromEntries(actors.map((a) => [a.id, a])) });
  serve();
});
afterEach(() => {
  queryClient.clear();
  vi.unstubAllGlobals();
  // a failed send is kept until a sign-out (queries.ts unsent): none is left for the next test
  connectionChanged('signed-out');
  connectionChanged('connecting');
});

describe("a task's comments", () => {
  it('reads only the comments, and puts each reply under its comment, a reply to a reply under the same one', async () => {
    show({ comments: true });
    await screen.findByText('Ship it Friday?');
    expect(timelines()[0]?.url).toContain('comments=true');
    expect(screen.queryByText('Running the checks')).toBeNull();
    const order = [...document.querySelectorAll('[data-target^="message:"]')].map((e) => e.getAttribute('data-target'));
    // m4 answers m1 and m5 answers m4: both under m1, ahead of m2 (a Tico line written between them), as replies
    expect(order).toEqual(['message:m1', 'message:m4', 'message:m5', 'message:m2', 'message:m6']);
    const under = [...document.querySelectorAll('.msg-under [data-target]')].map((e) => e.getAttribute('data-target'));
    expect(under).toEqual(['message:m4', 'message:m5']);
  });

  it('draws the New line once, before the first unread message as the list reads: a reply under an older comment', async () => {
    // read up to m4: unread are m5 (a reply under m1, drawn before m2) and m6
    mark = 4;
    show({ comments: true });
    await screen.findByText('Thanks');
    const order = [...document.querySelectorAll('[data-target^="message:"], .day.is-new')].map((e) => e.getAttribute('data-target') ?? 'New');
    expect(order).toEqual(['message:m1', 'message:m4', 'New', 'message:m5', 'message:m2', 'message:m6']);
  });

  it('has Reply on a person’s and an agent’s comment, never on a Tico line', async () => {
    show({ comments: true });
    await screen.findByText('Ship it Friday?');
    const replyOn = (id: string) => !!document.querySelector(`[data-target="message:${id}"] button[aria-label="Reply"]`);
    expect(replyOn('m1')).toBe(true);
    expect(replyOn('m4')).toBe(true);
    expect(replyOn('m2')).toBe(false);
  });

  it('replies in place under the comment with the chat’s box, says who it reaches, and sends in_reply_to as a task comment', async () => {
    reach = [{ actor: 'bot:build' }];
    show({ comments: true });
    await screen.findByText('Build is green');
    fireEvent.click(document.querySelector('[data-target="message:m6"] button[aria-label="Reply"]')!);
    const box = await screen.findByRole('group', { name: 'Reply to Build agent' });
    // its words once the reach is read, not only the line that will hold them
    await waitFor(() => expect(within(box).getByRole('status').textContent).toBe('Reaches Build agent'));
    expect(calls.some((c) => c.url === `/api/v2/threads/${T}/reach?in_reply_to=m6`)).toBe(true);
    const text = within(box).getByRole('textbox', { name: 'Reply to Build agent' });
    fireEvent.change(text, { target: { value: 'Which run?' } });
    fireEvent.keyDown(text, { key: 'Enter' });
    await waitFor(() => expect(calls.find((c) => c.method === 'POST')).toEqual({ url: '/api/v2/tasks/t1/comments', method: 'POST', body: { text: 'Which run?', in_reply_to: 'm6' } }));
    // sent: the box goes, the reply shows under the comment it answers
    expect(screen.queryByRole('group', { name: 'Reply to Build agent' })).toBeNull();
    await waitFor(() => expect(document.querySelector('.msg-under [data-target="message:m90"]')).toBeTruthy());
  });

  it('says "Reaches nobody" before sending a Reply that reaches no one (an agent that cannot be reached)', async () => {
    reach = [];
    show({ comments: true });
    await screen.findByText('Ship it Friday?');
    fireEvent.click(document.querySelector('[data-target="message:m4"] button[aria-label="Reply"]')!);
    const box = await screen.findByRole('group', { name: 'Reply to QA agent' });
    expect(await within(box).findByText('Reaches nobody')).toBeTruthy();
    // a reply to a reply opens under the same comment: after the last reply there
    const order = [...document.querySelectorAll('[data-target^="message:"], .reply-box')].map((e) => e.getAttribute('data-target') ?? 'box');
    expect(order).toEqual(['message:m1', 'message:m4', 'message:m5', 'box', 'message:m2', 'message:m6']);
  });

  it('takes a comment from the stream, drops a session message, and reads again for an answer it cannot place', async () => {
    show({ comments: true });
    await screen.findByText('Ship it Friday?');
    frame(msg(7, 'human:ana', 'Also the copy'));
    expect(screen.getByText('Also the copy')).toBeTruthy();
    frame(msg(8, 'bot:qa', 'Looking at the logs', { session_agent_id: 'bot:qa' }));
    expect(screen.queryByText('Looking at the logs')).toBeNull();
    // an agent's answer to a comment on screen: shown under it
    frame(msg(9, 'bot:build', 'Copy fixed', { session_agent_id: 'bot:build', in_reply_to: 'm7' }));
    expect(document.querySelector('.msg-under [data-target="message:m9"]')).toBeTruthy();
    // its answer to a message this view does not hold: only the server can say, so the view reads again
    const before = timelines().length;
    frame(msg(10, 'bot:build', 'Done there', { session_agent_id: 'bot:build', in_reply_to: 'gone' }));
    expect(screen.queryByText('Done there')).toBeNull();
    await waitFor(() => expect(timelines().length).toBe(before + 1));
    expect(timelines().at(-1)?.url).toContain('comments=true');
  });

  it('keeps Reply a tap away on a touch screen, where other message actions wait for a long press, never over the words', async () => {
    show({ comments: true });
    await screen.findByText('Ship it Friday?');
    expect(document.querySelector('.chat-body.is-comments')).toBeTruthy();
    // Read with node's fs (tests load no CSS), and web's types leave node out.
    const fs = (await import(/* @vite-ignore */ 'node:' + 'fs')) as { readFileSync(file: URL, encoding: 'utf8'): string };
    const here = import.meta.url;
    const css = fs.readFileSync(new URL('./conversation.css', here), 'utf8');
    const touch = /@media \(hover:none\)\{\s*\.chat-body\.is-comments \.msg-acts\{display:flex;opacity:1\}([^@]*)\}/.exec(css)?.[1] ?? '';
    // a comment keeps room above its author row for the 44px target, which ends level with that row
    expect(touch).toContain('.chat-body.is-comments .msg:not(.is-mine):has(> .msg-acts){padding-top:var(--s-6)}');
    expect(touch).toContain('.chat-body.is-comments .msg:not(.is-mine) > .msg-acts{top:0}');
  });

  it('gives each comment its author row, one after another from the same author too (where a phone’s Reply sits)', async () => {
    pages.comments = [...pages.comments, msg(7, 'bot:build', 'Lint is green too')];
    show({ comments: true });
    const next = (await screen.findByText('Lint is green too')).closest('.msg')!;
    expect(next.classList.contains('is-cont')).toBe(false);
    expect(within(next as HTMLElement).getByText('Build agent')).toBeTruthy();
  });

  it('drops a Reply with Escape', async () => {
    show({ comments: true });
    await screen.findByText('Build is green');
    fireEvent.click(document.querySelector('[data-target="message:m6"] button[aria-label="Reply"]')!);
    const box = await screen.findByRole('group', { name: 'Reply to Build agent' });
    // only the Reply: the phone card around the chat sees it taken, the frame (on the document) never sees it
    const frame = vi.fn();
    document.addEventListener('keydown', frame);
    try {
      expect(fireEvent.keyDown(within(box).getByRole('textbox'), { key: 'Escape' })).toBe(false);
      expect(frame).not.toHaveBeenCalled();
    } finally {
      document.removeEventListener('keydown', frame);
    }
    expect(screen.queryByRole('group', { name: 'Reply to Build agent' })).toBeNull();
  });

  it('takes files with a plain comment', async () => {
    show({ comments: true });
    await screen.findByText('Ship it Friday?');
    expect(within(document.querySelector('.chat-foot')!).queryByRole('button', { name: 'Attach a file' })).toBeTruthy();
  });

  it('sends no files with a message to an agent, whatever the box held (the comment route carries no upload yet)', async () => {
    await sendMessage({ id: T, variant: 'task', text: 'To you', files: [new File(['x'], 'ledger.csv')], me: ME, task: { id: 't1', to: 'bot:qa' }, view: { session: 'bot:qa' } });
    expect(calls.filter((c) => c.method === 'POST')).toEqual([{ url: '/api/v2/tasks/t1/comments', method: 'POST', body: { text: 'To you', to: 'bot:qa' } }]);
  });

  it('names the ❓ a comment answers, alone or with a Reply to its message, never on a message to an agent', async () => {
    const task = { id: 't1', ask: 'qmark:q2' };
    await sendMessage({ id: T, variant: 'task', text: 'Friday', me: ME, task });
    await sendMessage({ id: T, variant: 'task', text: 'On this one', me: ME, task, replyTo: 'm1' });
    await sendMessage({ id: T, variant: 'task', text: 'To you', me: ME, task: { ...task, to: 'bot:qa' }, view: { session: 'bot:qa' } });
    expect(calls.filter((c) => c.method === 'POST').map((c) => c.body)).toEqual([
      { text: 'Friday', ask: 'qmark:q2' },
      { text: 'On this one', in_reply_to: 'm1', ask: 'qmark:q2' },
      { text: 'To you', to: 'bot:qa' },
    ]);
  });

  it('sends the words once more answering nothing, under a key of their own, when its ❓ was answered meanwhile', async () => {
    const sent: { body: Record<string, unknown>; key: string | null }[] = [];
    vi.stubGlobal('fetch', async (_url: string, init?: RequestInit) => {
      const body = JSON.parse(String(init?.body)) as Record<string, unknown>;
      sent.push({ body, key: new Headers(init?.headers).get('Idempotency-Key') });
      if (body.ask) return new Response(JSON.stringify({ error: { code: 'answered', detail: 'Already answered' } }), { status: 409, headers: { 'Content-Type': 'application/json' } });
      return json({ comment: msg(90, ME, String(body.text)) });
    });
    const posted = await sendMessage({ id: T, variant: 'task', text: 'Friday', me: ME, task: { id: 't1', ask: 'qmark:q2' } });
    expect(posted?.body).toBe('Friday');
    // a Reply to the ❓'s message is still that Reply, marked to answer nothing (the server would pin it from its message)
    await sendMessage({ id: T, variant: 'task', text: 'Monday', me: ME, task: { id: 't1', ask: 'qmark:q2' }, replyTo: 'm1' });
    expect(sent.map((s) => s.body)).toEqual([
      { text: 'Friday', ask: 'qmark:q2' },
      { text: 'Friday' },
      { text: 'Monday', in_reply_to: 'm1', ask: 'qmark:q2' },
      { text: 'Monday', in_reply_to: 'm1', no_answer: true },
    ]);
    expect(sent[1]?.key).toBe(`${sent[0]?.key}:plain`);
    expect(sent[3]?.key).toBe(`${sent[2]?.key}:plain`);
  });

  it('sends a failed comment again on Retry as the same request under the same key, so one that landed is written once', async () => {
    const sent: { body: unknown; key: string | null }[] = [];
    let fail = true;
    vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
      if (!url.includes('/comments')) return json({ messages: [], next_cursor: null });
      sent.push({ body: JSON.parse(String(init?.body)), key: new Headers(init?.headers).get('Idempotency-Key') });
      // the first one reached the server; its answer never came back
      if (fail) return new Response(JSON.stringify({ error: { code: 'timeout', detail: 'Timed out' } }), { status: 504, headers: { 'Content-Type': 'application/json' } });
      return json({ comment: msg(90, ME, 'Friday') });
    });
    queryClient.setQueryData(['thread', T, 'timeline'], { pages: [{ messages: [], next_cursor: null }], pageParams: [null] });
    await sendMessage({ id: T, variant: 'task', text: 'Friday', me: ME, task: { id: 't1', ask: 'qmark:q2' }, replyTo: 'm1' });
    const failed = queryClient.getQueryData<{ pages: { messages: ChatMessage[] }[] }>(['thread', T, 'timeline'])?.pages[0]?.messages.find((m) => m.pending === 'failed');
    expect(failed).toBeTruthy();
    fail = false;
    // Retry from the row: whatever the box aims at by now, the same words to the same ❓ under the same key
    await sendMessage({ id: T, variant: 'task', text: 'Friday', me: ME, task: { id: 't1' }, retry: failed!.id });
    expect(sent.map((s) => s.body)).toEqual([
      { text: 'Friday', in_reply_to: 'm1', ask: 'qmark:q2' },
      { text: 'Friday', in_reply_to: 'm1', ask: 'qmark:q2' },
    ]);
    expect(sent[1]?.key).toBe(sent[0]?.key);
  });

  /** The server: each POST's url, body and key; `answer` says what it answers. */
  const recordPosts = (answer: (url: string, body: Record<string, unknown>) => Response) => {
    const sent: { url: string; body: Record<string, unknown>; key: string | null }[] = [];
    vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
      if (init?.method !== 'POST') return json({ messages: [], next_cursor: null });
      const body = JSON.parse(String(init.body)) as Record<string, unknown>;
      sent.push({ url, body, key: new Headers(init.headers).get('Idempotency-Key') });
      return answer(url, body);
    });
    return sent;
  };
  const refused = (status: number, code: string) => new Response(JSON.stringify({ error: { code, detail: code } }), { status, headers: { 'Content-Type': 'application/json' } });
  const seedTimeline = () => queryClient.setQueryData(['thread', T, 'timeline'], { pages: [{ messages: [], next_cursor: null }], pageParams: [null] });
  const failedRow = () => queryClient.getQueryData<{ pages: { messages: ChatMessage[] }[] }>(['thread', T, 'timeline'])?.pages[0]?.messages.find((m) => m.pending === 'failed');

  it('names the ❓ of a reply in a sub-thread on the thread route; answered meanwhile, sends it again without, under <key>:plain', async () => {
    const sent = recordPosts((_u, body) => (body.ask ? refused(409, 'answered') : json({ message: msg(91, ME, String(body.text)) })));
    await sendMessage({ id: T, variant: 'task', text: 'Friday', me: ME, task: { id: 't1', ask: 'qmark:q3' }, replyTo: 'm7', under: 'sub1' });
    expect(sent.map(({ url, body }) => [url, body])).toEqual([
      ['/api/v2/threads/sub1/messages', { text: 'Friday', refs: {}, in_reply_to: 'm7', ask: 'qmark:q3' }],
      // the thread route takes no no_answer: a Reply there pins only a ❓ still open
      ['/api/v2/threads/sub1/messages', { text: 'Friday', refs: {}, in_reply_to: 'm7' }],
    ]);
    expect(sent[1]?.key).toBe(`${sent[0]?.key}:plain`);
  });

  it('sends a row that went on as the plain request again as that one on Retry, never its ❓ again', async () => {
    let down = true;
    const sent = recordPosts((_u, body) => (body.ask ? refused(409, 'answered') : down ? refused(504, 'timeout') : json({ comment: msg(90, ME, 'Friday') })));
    seedTimeline();
    await sendMessage({ id: T, variant: 'task', text: 'Friday', me: ME, task: { id: 't1', ask: 'qmark:q2' }, replyTo: 'm1' });
    expect(failedRow()?.resend?.plain).toBe(true);
    down = false;
    await sendMessage({ id: T, variant: 'task', text: 'Friday', me: ME, task: { id: 't1', ask: 'qmark:q2' }, replyTo: 'm1', retry: failedRow()!.id });
    expect(sent.map((x) => x.body)).toEqual([
      { text: 'Friday', in_reply_to: 'm1', ask: 'qmark:q2' },
      { text: 'Friday', in_reply_to: 'm1', no_answer: true },
      { text: 'Friday', in_reply_to: 'm1', no_answer: true },
    ]);
    expect(sent[2]?.key).toBe(sent[1]?.key);
    expect(sent[1]?.key).toBe(`${sent[0]?.key}:plain`);
  });

  it('keeps what Retry sends with the failed row, through a read of the timeline again, until a sign-out', async () => {
    const sent = recordPosts(() => refused(504, 'timeout'));
    seedTimeline();
    await sendMessage({ id: T, variant: 'task', text: 'Friday', me: ME, task: { id: 't1', ask: 'qmark:q2' } });
    const row = failedRow()!;
    expect(row.resend).toEqual({ request: expect.objectContaining({ text: 'Friday', task: { id: 't1', ask: 'qmark:q2' } }) });
    // the timeline read again without it: Retry still sends the same words to the same ❓ under the same key
    queryClient.clear();
    seedTimeline();
    await sendMessage({ id: T, variant: 'task', text: 'Friday', me: ME, task: { id: 't1' }, retry: row.id });
    expect(sent[1]).toEqual({ ...sent[0], body: { text: 'Friday', ask: 'qmark:q2' } });
    // signed out: nothing of it is kept for whoever signs in next, the words as given now go under a new key
    connectionChanged('signed-out');
    connectionChanged('connecting');
    queryClient.clear();
    seedTimeline();
    await sendMessage({ id: T, variant: 'task', text: 'Friday', me: ME, task: { id: 't1' }, retry: row.id });
    expect(sent[2]?.body).toEqual({ text: 'Friday' });
    expect(sent[2]?.key).not.toBe(sent[0]?.key);
  });

  it('shows a deleted reply as a reload would: no longer under what it answered, its own replies under it', async () => {
    const quote = { id: 'm4', author: 'bot:qa', author_name: 'QA agent', excerpt: 'Checked, it passes' };
    pages.comments = pages.comments.map((m) =>
      m.id === 'm4'
        ? { ...m, recipient_id: 'human:ana', refs: { attachments: [{ id: 'f1', name: 'report.pdf' }] }, reply_to: { id: 'm1', excerpt: 'Ship it Friday?' } }
        : m.id === 'm5'
          ? { ...m, reply_to: quote }
          : m,
    );
    show({ comments: true });
    await screen.findByText('Thanks');
    const order = () =>
      [...document.querySelectorAll('[data-target^="message:"]')].map((e) => `${e.closest('.msg-under') ? '  ' : ''}${e.getAttribute('data-target')}`);
    act(() => dispatch('messages', [{ id: 'm4', conversation_id: T, deleted: true, revision: 2 }]));
    const live = order();
    // m4 answers nothing now: it takes its own place in time, m5 still under it
    expect(live).toEqual(['message:m1', 'message:m2', 'message:m4', '  message:m5', 'message:m6']);
    // what it was, as the rows hold it: no words, files, recipient or quote, and the reply under it quotes nothing
    const held = () => {
      const rows = queryClient.getQueryData<{ pages: { messages: ChatMessage[] }[] }>(['thread', T, 'timeline', { comments: true }])!.pages[0]!.messages;
      const of = (id: string) => rows.find((m) => m.id === id)!;
      const { body, refs, recipient_id, in_reply_to, reply_to } = of('m4') as ChatMessage & { recipient_id?: string | null };
      return { m4: { body, refs, recipient_id, in_reply_to, reply_to: reply_to ?? null }, m5: of('m5').reply_to };
    };
    const liveRows = held();
    expect(liveRows).toEqual({ m4: { body: null, refs: {}, recipient_id: null, in_reply_to: null, reply_to: null }, m5: { ...quote, excerpt: '' } });
    // read again, as after a reconnect: the server's tombstone (threads._message_out), and a quote of it that says nothing
    pages.comments = pages.comments.map((m) =>
      m.id === 'm4'
        ? { ...m, deleted: true, body: null, refs: {}, recipient_id: null, in_reply_to: null, reply_to: null, revision: 2 }
        : m.id === 'm5'
          ? { ...m, reply_to: { ...quote, excerpt: '' } }
          : m,
    );
    const before = timelines().length;
    await act(async () => queryClient.invalidateQueries());
    await waitFor(() => expect(timelines().length).toBe(before + 1));
    expect(order()).toEqual(live);
    expect(held()).toEqual(liveRows);
  });

  it('reads the comments again on a reconnect, still only the comments', async () => {
    show({ comments: true });
    await screen.findByText('Ship it Friday?');
    pages.comments = [...pages.comments, msg(20, 'human:ana', 'Missed while away')];
    pages.session = [...pages.session, msg(21, 'bot:qa', 'Session words while away', { session_agent_id: 'bot:qa' })];
    // the stream could not replay: everything is read again (live/stream.ts `reset`)
    act(() => {
      void queryClient.invalidateQueries(undefined, { cancelRefetch: false });
      dispatch('reset', [{ seq: 1 }]);
    });
    expect(await screen.findByText('Missed while away')).toBeTruthy();
    expect(timelines().at(-1)?.url).toContain('comments=true');
    expect(screen.queryByText('Session words while away')).toBeNull();
  });

  it('keeps its own draft apart from each agent’s session', async () => {
    const view = show({ comments: true });
    fireEvent.change(await screen.findByRole('textbox', { name: 'Add a comment' }), { target: { value: 'For everyone' } });
    view.unmount();
    show({ session: 'bot:qa' }, { id: 't1', to: 'bot:qa' });
    const box = (await screen.findByRole('textbox', { name: 'Message QA agent' })) as HTMLTextAreaElement;
    expect(box.value).toBe('');
  });

  it('never marks the thread read by itself', async () => {
    show({ comments: true });
    await screen.findByText('Ship it Friday?');
    frame(msg(7, 'human:ana', 'Also the copy'));
    expect(calls.some((c) => c.url.endsWith('/read'))).toBe(false);
  });
});

describe("an agent's session", () => {
  it('reads only that session, writes to that agent, and keeps its own live messages and edits', async () => {
    show({ session: 'bot:qa' }, { id: 't1', to: 'bot:qa' });
    await screen.findByText('Running the checks');
    expect(timelines()[0]?.url).toContain('session=bot%3Aqa');
    expect(screen.queryByText('Ship it Friday?')).toBeNull();
    frame(msg(11, 'bot:build', 'Build log', { session_agent_id: 'bot:build' }));
    frame(msg(12, 'human:ana', 'Plain note'));
    expect(screen.queryByText('Build log')).toBeNull();
    expect(screen.queryByText('Plain note')).toBeNull();
    frame(msg(3, 'bot:qa', 'Running the checks again', { session_agent_id: 'bot:qa', revision: 2 }));
    expect(screen.getByText('Running the checks again')).toBeTruthy();
    // an @mention of it is in its session only by the server's word: the view reads again
    const before = timelines().length;
    frame(msg(13, 'human:ana', '@qa look at this'));
    await waitFor(() => expect(timelines().length).toBe(before + 1));

    const text = screen.getByRole('textbox', { name: 'Message QA agent' });
    fireEvent.change(text, { target: { value: 'Run them on staging' } });
    fireEvent.keyDown(text, { key: 'Enter' });
    await waitFor(() => expect(calls.find((c) => c.method === 'POST')).toEqual({ url: '/api/v2/tasks/t1/comments', method: 'POST', body: { text: 'Run them on staging', to: 'bot:qa' } }));
  });

  it('reads again for another agent’s message that may @mention its agent, and drops one that cannot', async () => {
    show({ session: 'bot:qa' });
    await screen.findByText('Running the checks');
    const before = timelines().length;
    frame(msg(14, 'bot:build', 'Build log only', { session_agent_id: 'bot:build' }));
    expect(screen.queryByText('Build log only')).toBeNull();
    expect(timelines().length).toBe(before);
    pages.session = [...pages.session, msg(15, 'bot:build', '@qa the build is ready for you', { session_agent_id: 'bot:build' })];
    frame(msg(15, 'bot:build', '@qa the build is ready for you', { session_agent_id: 'bot:build' }));
    expect(await screen.findByText('@qa the build is ready for you')).toBeTruthy();
    expect(timelines().length).toBe(before + 1);
  });

  it('has no Reply (a reply lives in the comments) and takes no files (a file would not reach the agent)', async () => {
    show({ session: 'bot:qa' }, { id: 't1', to: 'bot:qa' });
    await screen.findByText('Running the checks');
    expect(document.querySelector('button[aria-label="Reply"]')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Attach a file' })).toBeNull();
  });

  it('shows only its own agent’s reply being written', async () => {
    show({ session: 'bot:qa' });
    await screen.findByText('Running the checks');
    const working = (bot: string, run: string) => ({ actor: bot, name: bot, state: 'working', detail: 'Thinking', since: '', run_id: run, fix: null, message_id: 'm1' });
    act(() => {
      dispatch('runs', [{ run_id: 'r1', conversation_id: T, bot_id: 'build', state: 'running' }]);
      dispatch('threads', [{ kind: 'bot_status', thread_id: T, bots: [working('bot:build', 'r1')] }]);
    });
    expect(document.querySelector('.msg.is-live')).toBeNull();
    act(() => {
      dispatch('runs', [{ run_id: 'r2', conversation_id: T, bot_id: 'qa', state: 'running' }]);
      dispatch('threads', [{ kind: 'bot_status', thread_id: T, bots: [working('bot:build', 'r1'), working('bot:qa', 'r2')] }]);
    });
    expect(document.querySelector('.msg.is-live')).toBeTruthy();
  });

  it('shows the box but sends nothing when the person may not message the agent', async () => {
    render(<Conversation id={T} variant="task" title="QA agent" view={{ session: 'bot:qa' }} task={{ id: 't1', to: 'bot:qa' }} canSend={false} />, {
      wrapper: ({ children }) => <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>,
    });
    const text = await screen.findByRole('textbox', { name: 'Message QA agent' });
    fireEvent.change(text, { target: { value: 'Hello' } });
    fireEvent.keyDown(text, { key: 'Enter' });
    expect((screen.getByRole('button', { name: 'Send' }) as HTMLButtonElement).disabled).toBe(true);
    expect(calls.some((c) => c.method === 'POST')).toBe(false);
  });
});

describe("a task's Comments box: whom it writes to", () => {
  // where each box was aimed is kept with its draft: none from another test
  beforeEach(() => localStorage.clear());
  const wrapper = ({ children }: { children: React.ReactNode }) => <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>;
  const box = (aim: Aim | null, asks?: StreamAsk[]) => <Conversation id={T} variant="task" title="QA agent" task={{ id: 't1' }} compose="Add a comment" aim={aim} asks={asks} />;
  const posts = () => calls.filter((c) => c.method === 'POST' && c.url.endsWith('/comments')).map((c) => c.body);
  const write = async (words: string, label = 'Add a comment') => {
    const text = screen.getByRole('textbox', { name: label });
    fireEvent.change(text, { target: { value: words } });
    fireEvent.keyDown(text, { key: 'Enter' });
  };
  const chip = () => document.querySelector('.composer-drop:not([hidden]) .composer-aim-text')?.textContent ?? null;
  const replyOn = (id: string) => fireEvent.click(within(document.querySelector<HTMLElement>(`[data-target="message:${id}"]`)!).getAllByRole('button', { name: 'Reply' })[0]!);

  it('answers the ❓ its chip names, as a Reply to its message; × leaves that draft a plain comment, and the chip comes back', async () => {
    const asked = pages.comments[0]!;
    render(box({ key: 'ask:qmark:q1', who: 'human:ana', words: 'Ship it Friday?', ask: 'qmark:q1', replyTo: asked }), { wrapper });
    await screen.findByText('Build is green');
    expect(chip()).toBe('↩ Ana Lee: Ship it Friday?');
    await write('Yes');
    await waitFor(() => expect(posts()).toEqual([{ text: 'Yes', in_reply_to: 'm1', ask: 'qmark:q1' }]));
    expect(chip()).toBe('↩ Ana Lee: Ship it Friday?');
    fireEvent.click(screen.getByRole('button', { name: 'Remove ↩ Ana Lee: Ship it Friday?' }));
    expect(chip()).toBeNull();
    await write('Unrelated: the logo is off');
    await waitFor(() => expect(posts()).toHaveLength(2));
    expect(posts()[1]).toEqual({ text: 'Unrelated: the logo is off' });
    expect(chip()).toBe('↩ Ana Lee: Ship it Friday?');
  });

  it('↩ on a message aims the box at it, answering the ❓ it asks the person; its × goes back to the box’s own aim', async () => {
    render(box(null, [{ key: 'qmark:q6', message: 'm6', who: 'bot:build', answers: true }]), { wrapper });
    await screen.findByText('Build is green');
    expect(chip()).toBeNull();
    replyOn('m6');
    expect(chip()).toBe('↩ Build agent: Build is green');
    await write('Ship it');
    await waitFor(() => expect(posts()).toEqual([{ text: 'Ship it', in_reply_to: 'm6', ask: 'qmark:q6' }]));
    // a message that asks nothing: a Reply alone
    replyOn('m4');
    expect(chip()).toBe('↩ QA agent: Checked, it passes');
    await write('Thanks');
    await waitFor(() => expect(posts()[1]).toEqual({ text: 'Thanks', in_reply_to: 'm4' }));
    replyOn('m1');
    fireEvent.click(screen.getByRole('button', { name: 'Remove ↩ Ana Lee: Ship it Friday?' }));
    expect(chip()).toBeNull();
  });

  it('puts an @ token’s name first, once, and leaves it out once ×’d', async () => {
    render(box({ key: 'at:bot:build', who: 'bot:build', at: '@build' }), { wrapper });
    await screen.findByText('Build is green');
    expect(chip()).toBe('@build');
    await write('Is it green?');
    await write('@build and the docs?');
    fireEvent.click(screen.getByRole('button', { name: 'Remove @build' }));
    await write('Noted');
    await waitFor(() => expect(posts()).toEqual([{ text: '@build Is it green?' }, { text: '@build and the docs?' }, { text: 'Noted' }]));
  });

  it('keeps the ❓ it began answering while the words are typed, though a newer one takes the box meanwhile', async () => {
    const first: Aim = { key: 'ask:qmark:q1', who: 'human:ana', words: 'Ship it Friday?', ask: 'qmark:q1' };
    const view = render(box(first), { wrapper });
    await screen.findByText('Build is green');
    fireEvent.change(screen.getByRole('textbox', { name: 'Add a comment' }), { target: { value: 'Friday, after the' } });
    view.rerender(box({ key: 'ask:qmark:q2', who: 'bot:qa', words: 'Keep the old…', ask: 'qmark:q2' }));
    expect(chip()).toBe('↩ Ana Lee: Ship it Friday?');
    await write('Friday, after the release');
    await waitFor(() => expect(posts()).toEqual([{ text: 'Friday, after the release', ask: 'qmark:q1' }]));
    // sent: the box holds the newest one now
    expect(chip()).toBe('↩ QA agent: Keep the old…');
  });

  /** A row whose Request changes aims the box at approval `rid`'s note, its card's own send `send`. */
  const changesOn = (rid: string, pin: string, send?: (note: string) => Promise<boolean>) => {
    function Changes() {
      const aimAt = useAimBox();
      const aim: Aim = { key: `changes:${rid}`, who: 'bot:qa', words: `changes to ${rid}`, label: 'What should change?', changes: { requirement: rid, pin } };
      return (
        <button type="button" onClick={() => aimAt?.(aim, send)}>
          Request changes {rid}
        </button>
      );
    }
    return { key: rid, who: 'bot:qa', at: null, node: <Changes />, bare: true } satisfies StreamAsk;
  };

  it('sends Request changes’ note from a box of its own as that answer, never as a comment, then goes back to its own aim', async () => {
    const notes: string[] = [];
    let take = false;
    render(box({ key: 'at:bot:build', who: 'bot:build', at: '@build' }, [changesOn('r1', 'v1', async (note) => (notes.push(note), take))]), { wrapper });
    fireEvent.click(await screen.findByRole('button', { name: 'Request changes r1' }));
    expect(chip()).toBe('↩ QA agent: changes to r1');
    // the note takes no files, and the comment's box is out of sight meanwhile
    expect(screen.queryByRole('textbox', { name: 'Add a comment' })).toBeNull();
    expect(within(document.querySelector('.chat-foot')!).queryByRole('button', { name: 'Attach a file' })).toBeNull();
    // refused: the words stay for another try
    await write('Shorter', 'What should change?');
    await waitFor(() => expect(notes).toEqual(['Shorter']));
    expect(screen.getByRole('textbox', { name: 'What should change?' })).toHaveProperty('value', 'Shorter');
    take = true;
    fireEvent.keyDown(screen.getByRole('textbox', { name: 'What should change?' }), { key: 'Enter' });
    await waitFor(() => expect(chip()).toBe('@build'));
    expect(notes).toEqual(['Shorter', 'Shorter']);
    expect(posts()).toEqual([]);
  });

  it('keeps the comment’s words and staged files through Request changes, and a note draft per approval', async () => {
    render(box(null, [changesOn('r1', 'v1', async () => true), changesOn('r2', 'v1', async () => true)]), { wrapper });
    const comment = await screen.findByRole('textbox', { name: 'Add a comment' });
    fireEvent.change(comment, { target: { value: 'The logo is off' } });
    const picker = document.querySelector<HTMLInputElement>('.chat-foot input[type=file]')!;
    fireEvent.change(picker, { target: { files: [new File(['x'], 'shot.png', { type: 'image/png' })] } });
    expect(screen.getByRole('button', { name: 'Remove shot.png' })).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Request changes r1' }));
    fireEvent.change(screen.getByRole('textbox', { name: 'What should change?' }), { target: { value: 'Shorter intro' } });
    // another approval's note is a draft of its own; back to the first, its words are there
    fireEvent.click(screen.getByRole('button', { name: 'Request changes r2' }));
    expect(screen.getByRole('textbox', { name: 'What should change?' })).toHaveProperty('value', '');
    fireEvent.click(screen.getByRole('button', { name: 'Request changes r1' }));
    expect(screen.getByRole('textbox', { name: 'What should change?' })).toHaveProperty('value', 'Shorter intro');
    fireEvent.keyDown(screen.getByRole('textbox', { name: 'What should change?' }), { key: 'Enter' });
    // sent: the comment's box is back as it was, its file still staged
    await waitFor(() => expect(screen.getByRole('textbox', { name: 'Add a comment' })).toHaveProperty('value', 'The logo is off'));
    expect(screen.getByRole('button', { name: 'Remove shot.png' })).toBeTruthy();
  });

  it('× on a picked ↩ leaves the draft a plain comment, never back to the default aim', async () => {
    render(box({ key: 'at:bot:build', who: 'bot:build', at: '@build' }), { wrapper });
    await screen.findByText('Build is green');
    replyOn('m4');
    expect(chip()).toBe('↩ QA agent: Checked, it passes');
    fireEvent.click(screen.getByRole('button', { name: 'Remove ↩ QA agent: Checked, it passes' }));
    expect(chip()).toBeNull();
    await write('Plain words');
    await waitFor(() => expect(posts()).toEqual([{ text: 'Plain words' }]));
    expect(chip()).toBe('@build');
  });

  it('↩ on a message whose ❓ is to the person names it, though no open ask lists it (a sub-thread’s)', async () => {
    pages.comments = pages.comments.map((m) => (m.id === 'm6' ? { ...m, refs: { question: { id: 'q9', to: ME } } } : m));
    render(box(null), { wrapper });
    await screen.findByText('Build is green');
    replyOn('m6');
    await write('Yes');
    await waitFor(() => expect(posts()).toEqual([{ text: 'Yes', in_reply_to: 'm6', ask: 'qmark:q9' }]));
  });

  it('restores where a draft was aimed with it: the ❓ it began answering, a plain draft, an open Request changes', async () => {
    const q1: Aim = { key: 'ask:qmark:q1', who: 'human:ana', words: 'Ship it Friday?', ask: 'qmark:q1' };
    const q2: Aim = { key: 'ask:qmark:q2', who: 'bot:qa', words: 'Keep the old…', ask: 'qmark:q2' };
    let view = render(box(q1), { wrapper });
    await screen.findByText('Build is green');
    fireEvent.change(screen.getByRole('textbox', { name: 'Add a comment' }), { target: { value: 'Friday' } });
    view.unmount();
    // reloaded with a newer ❓ the default: the draft still answers the first
    view = render(box(q2), { wrapper });
    await screen.findByText('Build is green');
    expect(chip()).toBe('↩ Ana Lee: Ship it Friday?');
    await write('Friday');
    await waitFor(() => expect(posts()).toEqual([{ text: 'Friday', ask: 'qmark:q1' }]));
    // × then a reload: still plain
    fireEvent.click(screen.getByRole('button', { name: 'Remove ↩ QA agent: Keep the old…' }));
    fireEvent.change(screen.getByRole('textbox', { name: 'Add a comment' }), { target: { value: 'Unrelated' } });
    view.unmount();
    view = render(box(q2), { wrapper });
    await screen.findByText('Build is green');
    expect(chip()).toBeNull();
    await write('Unrelated');
    await waitFor(() => expect(posts()[1]).toEqual({ text: 'Unrelated' }));
    view.unmount();
    // Request changes left open with its note: back with the same pin, sent as the page sends it (no card's send now)
    const asked: { requirement: string; pin: string; note: string }[] = [];
    const sendChanges = async (c: { requirement: string; pin: string }, note: string) => (asked.push({ requirement: c.requirement, pin: c.pin, note }), true);
    view = render(box(q2, [changesOn('r1', 'v7')]), { wrapper });
    fireEvent.click(await screen.findByRole('button', { name: 'Request changes r1' }));
    fireEvent.change(screen.getByRole('textbox', { name: 'What should change?' }), { target: { value: 'Shorter' } });
    view.unmount();
    render(<Conversation id={T} variant="task" title="QA agent" task={{ id: 't1' }} compose="Add a comment" aim={q2} sendChanges={sendChanges} />, { wrapper });
    const note = await screen.findByRole('textbox', { name: 'What should change?' });
    expect(note).toHaveProperty('value', 'Shorter');
    fireEvent.keyDown(note, { key: 'Enter' });
    await waitFor(() => expect(asked).toEqual([{ requirement: 'r1', pin: 'v7', note: 'Shorter' }]));
    expect(posts()).toHaveLength(2);
  });

  it('tells the page an answer was taken only when its ❓ took it: not held, not sent again answering nothing', async () => {
    const said: string[] = [];
    const answering = { start: (ask: string) => said.push(`start ${ask}`), taken: (ask: string) => said.push(`taken ${ask}`) };
    let answer: (body: Record<string, unknown>) => Response = (body) => json({ comment: msg(90, ME, String(body.text)) });
    vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
      if (!url.includes('/comments')) return json({ messages: pages.comments, next_cursor: null, read_marks: { [T]: mark } });
      return answer(JSON.parse(String(init?.body)) as Record<string, unknown>);
    });
    const q1: Aim = { key: 'ask:qmark:q1', who: 'human:ana', words: 'Ship it Friday?', ask: 'qmark:q1' };
    render(<Conversation id={T} variant="task" title="QA agent" task={{ id: 't1' }} compose="Add a comment" aim={q1} answering={answering} />, { wrapper });
    await screen.findByText('Build is green');
    await write('Yes');
    await waitFor(() => expect(said).toEqual(['start qmark:q1', 'taken qmark:q1']));
    // held by a rule: asked, not taken
    answer = () => json({ hold: { id: 'h1', reason: 'Check first' } });
    await write('Yes, Friday');
    await waitFor(() => expect(said).toHaveLength(3));
    // answered elsewhere meanwhile: the plain one answers nothing
    answer = (body) => (body.ask ? new Response(JSON.stringify({ error: { code: 'answered', detail: 'Already answered' } }), { status: 409, headers: { 'Content-Type': 'application/json' } }) : json({ comment: msg(91, ME, String(body.text)) }));
    await write('Friday then');
    await waitFor(() => expect(said).toHaveLength(4));
    await act(async () => {});
    expect(said).toEqual(['start qmark:q1', 'taken qmark:q1', 'start qmark:q1', 'start qmark:q1']);
  });
});
