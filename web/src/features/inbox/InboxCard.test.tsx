import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRouter, RouterProvider } from '@tanstack/react-router';
import { act, cleanup, fireEvent, render, renderHook, screen } from '@testing-library/react';
import type { ReactNode } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { timelineKey } from '@/conversation';
import { keys, queryClient } from '@/data';
import { Toasts } from '@/kit/Toast';
import { Commits, UNDO_MS, useCommits } from './commits';
import { InboxCard } from './InboxCard';
import { InboxDeck } from './InboxDeck';
import type { InboxItem } from './queries';
import { leftCount, markRead, pendingKey, visible, type Pending, type Triage } from './triage';

/* The Inbox's cards: a thread is read in place without being marked read by it (only Mark read does that, after its
   Undo window, as one write up to what the card showed), and a task's ask is answered, never marked Done. The chat
   stands in: its own tests guard that `pageReads` sends no read mark. Fictional people only. */
const chats = vi.hoisted(() => [] as Record<string, unknown>[]);
vi.mock('@/conversation', async (actual) => ({
  ...(await actual<object>()),
  Conversation: (p: Record<string, unknown>) => {
    chats.push(p);
    return <div data-testid="chat" />;
  },
}));

// a ❓'s answer card is the task feature's own (its tests are its); the deck only places it
vi.mock('@/features/task/exports', () => ({ QuestionCard: () => null }));

interface Sent {
  method: string;
  url: string;
  body: unknown;
  keepalive: boolean;
}
const sent: Sent[] = [];
let answer: () => Response = () => new Response('{}', { status: 200, headers: { 'Content-Type': 'application/json' } });
beforeEach(() => {
  chats.length = 0;
  sent.length = 0;
  answer = () => new Response('{}', { status: 200, headers: { 'Content-Type': 'application/json' } });
  queryClient.clear();
  vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
    const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
    const method = init?.method ?? 'GET';
    if (method === 'GET') return new Response('{}', { status: 200, headers: { 'Content-Type': 'application/json' } });
    sent.push({ method, url, body: init?.body ? JSON.parse(String(init.body)) : null, keepalive: !!init?.keepalive });
    return answer();
  });
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
  queryClient.clear();
});

const base = { created_at: '2026-12-05T10:00:00.000000Z', item_version: '41', pinned: false, score: 0.5, section: 'main', line: '' } as const;
const THREAD: InboxItem = { ...base, item_ref: 'thread:th1', lane: 'threads', kind: 'thread', thread_id: 'th1', title: 'Lease', mention: true };
const MAIL: InboxItem = {
  ...base,
  item_ref: 'mail:box-ana:t9',
  lane: 'mail',
  kind: 'mail',
  mailbox: 'ana@acme.example',
  mail_thread_id: 't9',
  msg_ids: ['m1', 'm2'],
  title: 'Invoice',
  sender: 'Ben <ben@acme.example>',
};
const ASK: InboxItem = {
  ...base,
  item_ref: 'ask:v1:r1',
  lane: 'tasks',
  kind: 'ask',
  needs_id: 'v1:r1',
  task_id: 'k1',
  task_number: 7,
  title: 'Write the launch note',
  line: 'OK the launch note?',
  sender: 'human:ana',
  snoozable: true,
};
const HOLD: InboxItem = { ...base, item_ref: 'hold:w1', lane: 'tasks', kind: 'hold', title: 'A held write', href: '/company/rules' };

/** The thread's chat as the card drew it: messages up to `seq` in the root conversation. */
function shown(root: string, seqs: number[]) {
  queryClient.setQueryData(timelineKey(root), {
    pages: [{ messages: seqs.map((seq) => ({ id: `m${seq}`, seq, conversation_id: root })) }],
    pageParams: [null],
  });
}

function draw(ui: ReactNode) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  client.setQueryData(keys.directory(), { actors: [], byId: {} });
  client.setQueryData(['flow'], { items: [], requests: [], order: [], waits: {} });
  const root = createRootRoute({
    component: () => (
      <>
        <Toasts />
        {ui}
      </>
    ),
  });
  const router = createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: ['/inbox'] }) });
  return render(
    <QueryClientProvider client={client}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
}

function triage(commits = new Commits()) {
  const held: string[] = [];
  const release = vi.fn<(item: InboxItem, focus?: boolean) => void>();
  const t: Triage = { commits, hold: (i: InboxItem) => void held.push(i.item_ref), release };
  return Object.assign(t, { held, release });
}

describe('an Inbox card', () => {
  it('reads a thread in place without marking it read: the chat is the page’s reader and nothing is sent', async () => {
    draw(<InboxCard item={THREAD} />);
    await screen.findByTestId('chat');
    expect(chats.at(-1)).toMatchObject({ id: 'th1', pageReads: true });
    expect(sent).toEqual([]);
  });

  it('answers a task’s ask and offers no Done', async () => {
    draw(<InboxDeck items={[ASK]} current={ASK} triage={triage()} onStep={() => undefined} />);
    expect(await screen.findByRole('button', { name: 'Answer' })).toBeTruthy();
    expect(screen.getByRole('button', { name: /Snooze/ })).toBeTruthy();
    expect(screen.queryByRole('button', { name: /done|mark read/i })).toBeNull();
  });

  it('reviews a held write where it waits', async () => {
    draw(<InboxDeck items={[HOLD]} current={HOLD} triage={triage()} onStep={() => undefined} />);
    expect((await screen.findByRole('button', { name: 'Review' })).hasAttribute('disabled')).toBe(false);
  });
});

describe('Mark read', () => {
  it('waits out its Undo window, then reads only what the card showed and marks its @ Done in one write', async () => {
    shown('th1', [1, 2, 3]);
    const t = triage();
    draw(<InboxDeck items={[THREAD]} current={THREAD} triage={t} onStep={() => undefined} />);
    const mark = await screen.findByRole('button', { name: 'Mark read' });
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    await act(async () => void fireEvent.click(mark));
    expect(t.held).toEqual(['thread:th1']);
    await act(async () => void fireEvent.click(screen.getByRole('button', { name: 'Undo' })));
    await act(async () => void vi.advanceTimersByTime(UNDO_MS + 100));
    expect(t.release).toHaveBeenCalledWith(THREAD, true);
    expect(sent).toEqual([]);

    await act(async () => void fireEvent.click(screen.getByRole('button', { name: 'Mark read' })));
    // a reply comes while the Undo waits: the person never saw it, so it stays unread
    shown('th1', [1, 2, 3, 4]);
    await act(async () => void vi.advanceTimersByTime(UNDO_MS - 100));
    expect(sent).toEqual([]);
    await act(async () => void vi.advanceTimersByTime(200));
    vi.useRealTimers();
    await vi.waitFor(() => expect(t.release).toHaveBeenCalledTimes(2));
    expect(sent).toEqual([
      {
        method: 'PUT',
        url: expect.stringMatching(/\/api\/v2\/inbox\/marks$/),
        body: { item_ref: 'thread:th1', read_marks: [{ thread_id: 'th1', seq: 3 }], state: 'done', expected_version: '41' },
        keepalive: false,
      },
    ]);
  });

  it('reads and archives mail in one Gmail change', async () => {
    const t = triage();
    markRead(t, MAIL, true);
    t.commits.flush();
    await vi.waitFor(() => expect(t.release).toHaveBeenCalledOnce());
    expect(sent).toEqual([
      {
        method: 'POST',
        url: expect.stringMatching(/\/api\/v2\/mail\/messages\/organize$/),
        body: { mailbox: 'ana@acme.example', action: 'read_and_archive', ids: ['m1', 'm2'] },
        keepalive: false,
      },
    ]);
  });

  it('sends what waits as the tab goes, one request each, with keepalive', async () => {
    shown('th1', [5]);
    const { result } = renderHook(() => useCommits());
    const t = triage(result.current);
    markRead(t, THREAD);
    markRead(t, MAIL, true);
    expect(sent).toEqual([]);
    window.dispatchEvent(new Event('pagehide'));
    await vi.waitFor(() => expect(t.release).toHaveBeenCalledTimes(2));
    expect(sent.map((s) => [s.method, s.keepalive])).toEqual([
      ['PUT', true],
      ['POST', true],
    ]);
    expect(result.current.size).toBe(0);
  });

  it('puts the card back when the write fails or the item moved on', async () => {
    answer = () => new Response(JSON.stringify({ error: { code: 'version', detail: 'Changed' } }), { status: 409, headers: { 'Content-Type': 'application/json' } });
    shown('th1', [2]);
    const t = triage();
    markRead(t, THREAD);
    t.commits.flush();
    await vi.waitFor(() => expect(t.release).toHaveBeenCalledWith(THREAD));
    expect(sent).toHaveLength(1);
  });
});

describe('a pending triage', () => {
  const pending = (item: InboxItem, kind: Pending) => new Map([[pendingKey(item), kind]]);

  it('hides its card until it settles, but never a newer version of it', () => {
    const p = pending(THREAD, 'read');
    expect(visible([THREAD, ASK], p, 'main')).toEqual([ASK]);
    const replied = { ...THREAD, item_version: '42' };
    expect(visible([replied, ASK], p, 'main')).toEqual([replied, ASK]);
    expect(visible([THREAD, ASK], new Map(), 'main')).toEqual([THREAD, ASK]);
  });

  it('keeps a snoozed card in the Snoozed view', () => {
    expect(visible([ASK], pending(ASK, 'snooze'), 'snoozed')).toEqual([ASK]);
    expect(visible([ASK], pending(ASK, 'read'), 'snoozed')).toEqual([]);
  });

  it('takes a card off N Left once: not again after the server stops listing it', () => {
    const p = pending(THREAD, 'read');
    expect(leftCount(5, [THREAD, ASK], p, 'main')).toBe(4);
    expect(leftCount(4, [ASK], p, 'main')).toBe(4);
    expect(leftCount(5, [THREAD], p, 'snoozed')).toBe(5);
  });
});
