import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRouter, RouterProvider } from '@tanstack/react-router';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { bind } from '@/actions/bind';
import { keys, queryClient } from '@/data';
import type * as Live from '@/live';
import { Conversation } from './Conversation';
import { CompactRuleBreaks } from './RuleBreaks';
import { timelineKey, timelineQuery } from './queries';
import type { ChatMessage, RuleBreak } from './types';

/* A Warn rule's break on a bot's message (Spec "Rule warning asks Block or Don't block", AC 1-4, 8-10): the question in
   place of the warning line, the message folded after "Yes, block", and Undo. Sample rows only. */

vi.mock('@/live', async (actual) => ({ ...(await actual<typeof Live>()), useFollow: () => {}, onTopic: () => () => {} }));
vi.mock('@/tico/dot', () => ({ Dot: () => <span className="dot" />, dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null } }));

const T = 't1';
const ME = 'human:me';
const RULE = "A bot's ask or task for a person is in plain words, says in one line why it matters, and uses no Markdown or file paths.";
const RULE2 = 'Never name a customer in a question';
const WARNED = `Warning: Engineering Manager's message may break the rule '${RULE}'.\n\nShould QA retest the fix on staging before Friday?`;
const saved = Object.getOwnPropertyDescriptor(Element.prototype, 'clientHeight');
const savedScroll = Object.getOwnPropertyDescriptor(Element.prototype, 'scrollTo');
beforeAll(() => {
  Object.defineProperty(Element.prototype, 'clientHeight', { configurable: true, get: () => 600 });
  Object.defineProperty(Element.prototype, 'scrollTo', { configurable: true, writable: true, value: () => {} });
  queryClient.setDefaultOptions({ queries: { ...queryClient.getDefaultOptions().queries, retry: false } });
});
afterAll(() => {
  if (saved) Object.defineProperty(Element.prototype, 'clientHeight', saved);
  if (savedScroll) Object.defineProperty(Element.prototype, 'scrollTo', savedScroll);
  else delete (Element.prototype as { scrollTo?: unknown }).scrollTo;
});
afterEach(() => vi.unstubAllGlobals());

const brk = (over: Partial<RuleBreak> = {}): RuleBreak => ({
  id: 'b1',
  rule_id: 'r1',
  rule_text: RULE,
  bot: 'bot:em',
  bot_name: 'Engineering Manager',
  first_line: 'Should QA retest the fix on staging before Friday?',
  message_id: 'm1',
  task_id: null,
  conversation_id: T,
  created_at: '2026-11-25T10:00:00Z',
  answer: null,
  answered_by: null,
  answered_by_name: null,
  answered_at: null,
  note: null,
  bot_told: null,
  may_answer: true,
  may_undo: false,
  ...over,
});
const msg = (breaks: RuleBreak[], body = WARNED): ChatMessage => ({
  id: 'm1',
  seq: 1,
  thread_id: T,
  conversation_id: T,
  sender_id: 'bot:em',
  sender_name: 'Engineering Manager',
  body,
  created_at: new Date().toISOString(),
  rule_breaks: breaks,
});

type Reply = { status: number; body: unknown };
const calls: { url: string; method: string; body: unknown }[] = [];
function serve(reply: (url: string, method: string, body: unknown) => Reply | Promise<Reply> | undefined = () => undefined) {
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    const method = init?.method ?? 'GET';
    const body = typeof init?.body === 'string' ? JSON.parse(init.body) : undefined;
    if (method !== 'GET') calls.push({ url: String(url), method, body });
    const r = (await reply(String(url), method, body)) ?? { status: 200, body: { messages: [], next_cursor: null } };
    return new Response(JSON.stringify(r.body), { status: r.status, headers: { 'Content-Type': 'application/json' } });
  });
}
/** The server's answer to an answer or an undo: the break as it is now. */
const answered = (b: RuleBreak): Reply => ({ status: 200, body: { break: b } });

function show(messages: ChatMessage[], compact = false) {
  queryClient.setQueryData(['me'], { id: ME, email: '', role: 'person', slug: null });
  queryClient.setQueryData(keys.directory(), { actors: [], byId: {} });
  queryClient.setQueryData(timelineKey(T), { pages: [{ messages, next_cursor: null, read_marks: {} }], pageParams: [null] });
  const root = createRootRoute({
    component: () => (
      <CompactRuleBreaks.Provider value={compact}>
        <Conversation id={T} variant="page" />
      </CompactRuleBreaks.Provider>
    ),
  });
  const router = createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: ['/threads/t1'] }) });
  bind({ router });
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  queryClient.clear();
  calls.length = 0;
});

const question = () => screen.findByRole('group', { name: 'Rule check' });

describe('A Warn rule asks Block or Don’t block on the message', () => {
  it('shows "Your rule "<full rule>" would block this" with Yes, block and Don’t block, in place of the warning line (AC 1)', async () => {
    serve();
    show([msg([brk()])]);
    const q = await question();
    expect(q.textContent).toContain(`Your rule “${RULE}” would block this`);
    expect(within(q).getByRole('button', { name: 'Yes, block' })).toBeTruthy();
    expect(within(q).getByRole('button', { name: "Don't block" })).toBeTruthy();
    expect(screen.getByText('Should QA retest the fix on staging before Friday?')).toBeTruthy();
    expect(screen.queryByText(/may break the rule/)).toBeNull();
  });

  it('asks once per rule, and each is answered on its own (AC 2)', async () => {
    serve((url) => (url.endsWith('/rule-breaks/b2/answer') ? answered(brk({ id: 'b2', rule_id: 'r2', rule_text: RULE2, answer: 'pass', answered_by: ME, answered_by_name: 'Me', answered_at: '2026-11-25T11:00:00Z', may_answer: false, may_undo: true })) : undefined));
    show([msg([brk(), brk({ id: 'b2', rule_id: 'r2', rule_text: RULE2 })])]);
    await screen.findByText(`Your rule “${RULE2}” would block this`, { exact: false });
    const asks = screen.getAllByRole('group', { name: 'Rule check' });
    expect(asks).toHaveLength(2);
    fireEvent.click(within(asks[1]!).getByRole('button', { name: "Don't block" }));
    await screen.findByText(`You said this doesn't break “${RULE2}”`, { exact: false });
    expect(calls.map((c) => c.url)).toEqual(['/api/v2/rule-breaks/b2/answer']);
    // the other rule still asks
    expect(within(screen.getAllByRole('group', { name: 'Rule check' })[0]!).getByRole('button', { name: 'Yes, block' })).toBeTruthy();
  });

  it('Don’t block keeps the message as it is and says who said so and when, with Undo (AC 3)', async () => {
    serve(() => answered(brk({ answer: 'pass', answered_by: ME, answered_by_name: 'Ana Lima', answered_at: '2026-11-25T11:00:00Z', may_answer: false, may_undo: true })));
    show([msg([brk()])]);
    fireEvent.click(within(await question()).getByRole('button', { name: "Don't block" }));
    const line = await screen.findByText(`You said this doesn't break “${RULE}”`, { exact: false });
    expect(line.textContent).toMatch(/· Ana Lima, /);
    expect(calls[0]).toMatchObject({ method: 'POST', url: '/api/v2/rule-breaks/b1/answer', body: { answer: 'pass' } });
    expect(screen.getByText('Should QA retest the fix on staging before Friday?')).toBeTruthy();
    expect(within(await question()).getByRole('button', { name: 'Undo' })).toBeTruthy();
  });

  it('Yes, block sends the note and folds the message behind "Blocked by your rule", with Show message (AC 4)', async () => {
    serve(() => answered(brk({ answer: 'block', answered_by: ME, answered_by_name: 'Ana Lima', answered_at: '2026-11-25T11:00:00Z', note: 'No Markdown', bot_told: true, may_answer: false, may_undo: true })));
    show([msg([brk()])]);
    const q = await question();
    fireEvent.change(within(q).getByRole('textbox', { name: 'Note' }), { target: { value: 'No Markdown' } });
    fireEvent.click(within(q).getByRole('button', { name: 'Yes, block' }));
    await screen.findByText(`Blocked by your rule “${RULE}”`, { exact: false });
    expect(calls[0]).toMatchObject({ url: '/api/v2/rule-breaks/b1/answer', body: { answer: 'block', note: 'No Markdown' } });
    expect(screen.queryByText('Should QA retest the fix on staging before Friday?')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Show message' }));
    expect(screen.getByText('Should QA retest the fix on staging before Friday?')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Hide message' }));
    expect(screen.queryByText('Should QA retest the fix on staging before Friday?')).toBeNull();
  });

  it('a message blocked before is folded when the chat opens', async () => {
    serve();
    show([msg([brk({ answer: 'block', answered_by: 'human:ann', answered_by_name: 'Ann Lee', answered_at: '2026-11-25T11:00:00Z', may_answer: false })])]);
    const q = await question();
    expect(q.textContent).toContain('Ann Lee');
    expect(within(q).queryByRole('button', { name: 'Undo' })).toBeNull();
    expect(screen.queryByText('Should QA retest the fix on staging before Friday?')).toBeNull();
  });

  it('Undo takes the answer back: the message shows again and so does the question (AC 10)', async () => {
    serve((url) => (url.endsWith('/undo') ? answered(brk()) : undefined));
    show([msg([brk({ answer: 'block', answered_by: ME, answered_by_name: 'Ana Lima', answered_at: '2026-11-25T11:00:00Z', may_answer: false, may_undo: true })])]);
    fireEvent.click(within(await question()).getByRole('button', { name: 'Undo' }));
    await screen.findByRole('button', { name: 'Yes, block' });
    expect(calls[0]).toMatchObject({ method: 'POST', url: '/api/v2/rule-breaks/b1/undo' });
    expect(screen.getByText('Should QA retest the fix on staging before Friday?')).toBeTruthy();
  });

  it('a reader who may not answer sees no buttons (AC 8)', async () => {
    serve();
    show([msg([brk({ may_answer: false })])]);
    const q = await question();
    expect(within(q).queryByRole('button')).toBeNull();
    expect(q.textContent).toContain(RULE);
  });

  it('a refused answer says why and keeps the question (AC 9)', async () => {
    serve(() => ({ status: 409, body: { error: { code: 'answered', detail: 'Already answered by Ann Lee' } } }));
    show([msg([brk()])]);
    fireEvent.click(within(await question()).getByRole('button', { name: 'Yes, block' }));
    expect(await screen.findByText('Already answered by Ann Lee')).toBeTruthy();
    expect(screen.getByText('Should QA retest the fix on staging before Friday?')).toBeTruthy();
  });

  it('a message with no saved break strips legacy "may break the rule" warning lines', async () => {
    serve();
    show([msg([])]);
    expect(await screen.findByText('Should QA retest the fix on staging before Friday?')).toBeTruthy();
    expect(screen.queryByText(/may break the rule/)).toBeNull();
    expect(screen.queryByRole('group', { name: 'Rule check' })).toBeNull();
  });
});

describe('the chat it is in', () => {
  it('keeps the answer in the chat as read, so the message reads the same when drawn again', async () => {
    serve(() => answered(brk({ answer: 'pass', answered_by: ME, answered_by_name: 'Ana Lima', answered_at: '2026-11-25T11:00:00Z', may_answer: false, may_undo: true })));
    show([msg([brk()])]);
    fireEvent.click(within(await question()).getByRole('button', { name: "Don't block" }));
    await waitFor(() => {
      const d = queryClient.getQueryData<{ pages: { messages: ChatMessage[] }[] }>(timelineKey(T));
      expect(d?.pages[0]?.messages[0]?.rule_breaks?.[0]?.answer).toBe('pass');
    });
  });
});

describe('Review fixes: the fold follows each new block, and a late read never undoes an answer', () => {
  const blockedBy = (id: string, at: string, more: Partial<RuleBreak> = {}) =>
    brk({ id, answer: 'block', answered_by: ME, answered_by_name: 'Ana Lima', answered_at: at, may_answer: false, may_undo: true, ...more });

  it('a second rule blocked after Show message folds the message again', async () => {
    serve((url) => (url.endsWith('/rule-breaks/b2/answer') ? answered(blockedBy('b2', '2026-11-25T12:00:00Z', { rule_id: 'r2', rule_text: RULE2 })) : undefined));
    show([msg([blockedBy('b1', '2026-11-25T11:00:00Z'), brk({ id: 'b2', rule_id: 'r2', rule_text: RULE2 })])]);
    fireEvent.click(await screen.findByRole('button', { name: 'Show message' }));
    expect(screen.getByText('Should QA retest the fix on staging before Friday?')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Yes, block' }));
    await waitFor(() => expect(screen.queryByText('Should QA retest the fix on staging before Friday?')).toBeNull());
  });

  it('Show message, Undo, then Yes, block again folds the message again', async () => {
    serve((url) => (url.endsWith('/undo') ? answered(brk()) : url.endsWith('/answer') ? answered(blockedBy('b1', '2026-11-25T13:00:00Z')) : undefined));
    show([msg([blockedBy('b1', '2026-11-25T11:00:00Z')])]);
    fireEvent.click(await screen.findByRole('button', { name: 'Show message' }));
    fireEvent.click(screen.getByRole('button', { name: 'Undo' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Yes, block' }));
    await screen.findByRole('button', { name: 'Show message' });
    expect(screen.queryByText('Should QA retest the fix on staging before Friday?')).toBeNull();
  });

  it('a blocked message folds its attachments too', async () => {
    serve();
    const shot = { id: 'f2', name: 'shot.png', content_type: 'image/png' };
    show([{ ...msg([blockedBy('b1', '2026-11-25T11:00:00Z')]), refs: { attachments: [shot] } } as ChatMessage]);
    await screen.findByRole('button', { name: 'Show message' });
    expect(screen.queryByRole('button', { name: 'shot.png' })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Show message' }));
    expect(screen.getByRole('button', { name: 'shot.png' })).toBeTruthy();
  });

  it('a chat read begun before the answer, landing after it, does not bring the question back', async () => {
    let land: (r: Reply) => void = () => {};
    const late = new Promise<Reply>((r) => (land = r));
    serve((url, method) =>
      method === 'GET' && url.includes('/timeline')
        ? late
        : url.endsWith('/answer')
          ? answered(brk({ answer: 'pass', answered_by: ME, answered_by_name: 'Ana Lima', answered_at: '2026-11-25T11:00:00Z', may_answer: false, may_undo: true }))
          : undefined,
    );
    show([msg([brk()])]);
    await question();
    // a read of the chat starts before the answer, and returns the break as it was then
    void queryClient.refetchQueries({ queryKey: timelineKey(T) });
    fireEvent.click(screen.getByRole('button', { name: "Don't block" }));
    await screen.findByText(`You said this doesn't break \u201c${RULE}\u201d`, { exact: false });
    land({ status: 200, body: { messages: [msg([brk()])], next_cursor: null } });
    await act(async () => {});
    expect(screen.queryByRole('button', { name: "Don't block" })).toBeNull();
    expect(screen.getByText(`You said this doesn't break \u201c${RULE}\u201d`, { exact: false })).toBeTruthy();
  });
});

describe('Review fixes, round 2', () => {
  it('a folded long message offers no Read: its words open only with Show message', async () => {
    serve();
    const long = `${WARNED}\n\n${'More detail. '.repeat(200)}`;
    show([msg([brk({ answer: 'block', answered_by: 'human:ann', answered_by_name: 'Ann Lee', answered_at: '2026-11-25T11:00:00Z', may_answer: false })], long)]);
    await screen.findByRole('button', { name: 'Show message' });
    expect(screen.queryByRole('button', { name: 'Read' })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Show message' }));
    expect(screen.getByRole('button', { name: 'Read' })).toBeTruthy();
  });

  it('an answer leaves alone a read of another chat still loading', async () => {
    serve((url, method) =>
      method === 'GET' && url.includes('/threads/t2/')
        ? new Promise<Reply>(() => {})
        : url.endsWith('/answer')
          ? answered(brk({ answer: 'pass', answered_by: ME, answered_by_name: 'Ana Lima', answered_at: '2026-11-25T11:00:00Z', may_answer: false, may_undo: true }))
          : undefined,
    );
    show([msg([brk()])]);
    await question();
    void queryClient.prefetchInfiniteQuery(timelineQuery('t2'));
    await waitFor(() => expect(queryClient.getQueryState(timelineKey('t2'))?.fetchStatus).toBe('fetching'));
    fireEvent.click(screen.getByRole('button', { name: "Don't block" }));
    await screen.findByText(`You said this doesn't break \u201c${RULE}\u201d`, { exact: false });
    expect(queryClient.getQueryState(timelineKey('t2'))?.fetchStatus).toBe('fetching');
  });
});

describe('Compact rule checks in Inbox', () => {
  it('folds an unanswered actionable check behind Review, keeps typed note across Hide/Review, and leaves read-only and answered checks alone', async () => {
    serve((url) =>
      url.endsWith('/answer')
        ? answered(brk({ answer: 'block', answered_by: ME, answered_by_name: 'Ana Lima', answered_at: '2026-11-25T11:00:00Z', may_answer: false, may_undo: true }))
        : undefined,
    );
    show(
      [
        msg([
          brk(),
          brk({ id: 'b-ro', rule_id: 'r2', rule_text: RULE2, may_answer: false }),
          brk({ id: 'b-done', rule_id: 'r3', rule_text: 'Keep it brief', answer: 'pass', answered_by: ME, answered_by_name: 'Ana Lima', answered_at: '2026-11-25T11:00:00Z', may_answer: false, may_undo: true }),
        ]),
      ],
      true,
    );
    const groups = await screen.findAllByRole('group', { name: 'Rule check' });
    expect(groups).toHaveLength(3);
    // Unanswered actionable check starts folded behind Review
    expect(within(groups[0]!).getByRole('button', { name: 'Review' }).getAttribute('aria-expanded')).toBe('false');
    expect(within(groups[0]!).queryByRole('button', { name: 'Yes, block' })).toBeNull();
    // Read-only and answered checks render unchanged
    expect(groups[1]!.textContent).toContain(`Your rule \u201c${RULE2}\u201d would block this`);
    expect(groups[2]!.textContent).toContain('You said this doesn\'t break \u201cKeep it brief\u201d');

    fireEvent.click(within(groups[0]!).getByRole('button', { name: 'Review' }));
    const note = within(groups[0]!).getByPlaceholderText('Note (optional)') as HTMLInputElement;
    fireEvent.change(note, { target: { value: 'Too verbose' } });
    fireEvent.click(within(groups[0]!).getByRole('button', { name: 'Hide' }));
    expect(within(groups[0]!).queryByRole('button', { name: 'Yes, block' })).toBeNull();
    fireEvent.click(within(groups[0]!).getByRole('button', { name: 'Review' }));
    expect((within(groups[0]!).getByPlaceholderText('Note (optional)') as HTMLInputElement).value).toBe('Too verbose');

    fireEvent.click(within(groups[0]!).getByRole('button', { name: 'Yes, block' }));
    await screen.findByText(`Blocked by your rule \u201c${RULE}\u201d`, { exact: false });
    expect(screen.queryByText('Should QA retest the fix on staging before Friday?')).toBeNull();
  });

  it('keeps an undone compact rule check expanded so it can be re-answered immediately', async () => {
    serve((url) => (url.endsWith('/undo') ? answered(brk()) : undefined));
    show(
      [
        msg([
          brk({ answer: 'pass', answered_by: ME, answered_by_name: 'Ana Lima', answered_at: '2026-11-25T11:00:00Z', may_answer: false, may_undo: true }),
        ]),
      ],
      true,
    );
    fireEvent.click(await screen.findByRole('button', { name: 'Undo' }));
    await screen.findByRole('button', { name: 'Yes, block' });
    expect(screen.getByRole('button', { name: 'Hide' })).toBeTruthy();
  });
});
