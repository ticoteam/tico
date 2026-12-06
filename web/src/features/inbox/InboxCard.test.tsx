import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRouter, RouterProvider } from '@tanstack/react-router';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import type { ReactNode } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { keys } from '@/data';
import { Toasts } from '@/kit/Toast';
import { UNDO_MS } from './commits';
import { InboxCard } from './InboxCard';
import { InboxDeck } from './InboxDeck';
import type { InboxItem } from './queries';
import type { Triage } from './triage';
import { Commits } from './commits';

/* The Inbox's cards: a thread is read in place without being marked read by it (only Mark read does that, after its
   Undo window), and a task's ask is answered, never marked Done. The chat stands in: its own tests guard that
   `pageReads` sends no read mark. Fictional people only. */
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

const posts: string[] = [];
beforeEach(() => {
  chats.length = 0;
  posts.length = 0;
  vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
    const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
    if ((init?.method ?? 'GET') !== 'GET') posts.push(`${init?.method} ${url}`);
    return new Response('{}', { status: 200, headers: { 'Content-Type': 'application/json' } });
  });
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

const base = { created_at: '2026-12-05T10:00:00.000000Z', item_version: '41', pinned: false, score: 0.5, section: 'main', line: '' } as const;
const THREAD: InboxItem = { ...base, item_ref: 'thread:th1', lane: 'threads', kind: 'thread', thread_id: 'th1', title: 'Lease', mention: true };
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

function triage(): Triage & { left: string[]; back: ReturnType<typeof vi.fn> } {
  const left: string[] = [];
  return { commits: new Commits(), leave: (i: InboxItem) => void left.push(i.item_ref), back: vi.fn(), left };
}

describe('an Inbox card', () => {
  it('reads a thread in place without marking it read: the chat is the page’s reader and nothing is sent', async () => {
    draw(<InboxCard item={THREAD} />);
    await screen.findByTestId('chat');
    expect(chats.at(-1)).toMatchObject({ id: 'th1', pageReads: true });
    expect(posts.filter((p) => p.includes('/read'))).toEqual([]);
  });

  it('answers a task’s ask and offers no Done', async () => {
    draw(<InboxDeck items={[ASK]} current={ASK} triage={triage()} onStep={() => undefined} />);
    expect(await screen.findByRole('button', { name: 'Answer' })).toBeTruthy();
    expect(screen.getByRole('button', { name: /Snooze/ })).toBeTruthy();
    expect(screen.queryByRole('button', { name: /done|mark read/i })).toBeNull();
  });
});

describe('Mark read', () => {
  it('waits out its Undo window: Undo sends nothing and puts the card back; else it is read after the window', async () => {
    const t = triage();
    draw(<InboxDeck items={[THREAD]} current={THREAD} triage={t} onStep={() => undefined} />);
    const mark = await screen.findByRole('button', { name: 'Mark read' });
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    await act(async () => void fireEvent.click(mark));
    expect(t.left).toEqual(['thread:th1']);
    await act(async () => void fireEvent.click(screen.getByRole('button', { name: 'Undo' })));
    await act(async () => void vi.advanceTimersByTime(UNDO_MS + 100));
    expect(t.back).toHaveBeenCalledOnce();
    expect(posts).toEqual([]);

    await act(async () => void fireEvent.click(screen.getByRole('button', { name: 'Mark read' })));
    await act(async () => void vi.advanceTimersByTime(UNDO_MS - 100));
    expect(posts).toEqual([]);
    await act(async () => void vi.advanceTimersByTime(200));
    vi.useRealTimers();
    await vi.waitFor(() => expect(posts.some((p) => p.endsWith('/api/v2/threads/th1/read-all'))).toBe(true));
    // the open @ is marked Done at the version the person saw
    await vi.waitFor(() => expect(posts.some((p) => p.startsWith('PUT') && p.endsWith('/api/v2/inbox/marks'))).toBe(true));
  });

  it('sends what waits at once when the page goes', () => {
    const sent = vi.fn(async () => undefined);
    const commits = new Commits();
    commits.schedule('thread:th1', 'Marked read', sent, () => undefined);
    expect(sent).not.toHaveBeenCalled();
    commits.flush();
    expect(sent).toHaveBeenCalledOnce();
    expect(commits.size).toBe(0);
  });
});
