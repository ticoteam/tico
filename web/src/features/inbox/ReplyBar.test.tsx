import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { InboxItem } from './queries';
import { ReplyBar } from './ReplyBar';

/* The box under the Inbox's deck: each lane's own route for free words, to whom it says it replies, and no box where a
   card has no words to send (an approval). Fictional people only. */
const sent = vi.hoisted(() => ({ message: vi.fn(), answer: vi.fn(), mail: vi.fn(), toast: vi.fn(), ask: null as unknown }));
vi.mock('@/conversation', () => ({
  sendMessage: sent.message,
  Composer: ({ label, onSend }: { label: string; onSend: (text: string) => Promise<boolean> }) => (
    <button type="button" onClick={() => void onSend('Thursday works').then((ok) => !ok && sent.toast('kept'))}>
      {label}
    </button>
  ),
}));
vi.mock('@/data', () => ({ meQuery: { queryKey: ['me'], queryFn: async () => ({ id: 'human:dana' }) } }));
vi.mock('@/data/directory', () => ({ useActorIdentity: (id: string | null | undefined) => (id ? { id, name: id === 'bot:rm' ? 'Release Manager' : 'Builder' } : undefined) }));
vi.mock('@/features/task/exports', () => ({ answerQuestion: sent.answer }));
vi.mock('@/features/threads/routing', () => ({ replyMail: sent.mail, senderName: ({ from_header }: { from_header?: string | null }) => from_header?.split(' <')[0] ?? '' }));
vi.mock('@/kit/Toast', () => ({ toast: sent.toast }));
vi.mock('./ask', () => ({ useAsk: () => sent.ask }));
vi.mock('./queries', () => ({ rereadInbox: vi.fn() }));

const base = { created_at: '2026-12-05T10:00:00.000000Z', item_version: '1', pinned: false, section: 'main', line: '', score: 1 } as const;
const thread: InboxItem = { ...base, item_ref: 'thread:t1', lane: 'threads', kind: 'thread', thread_id: 't1', title: 'Launch date', sender: 'bot:b' };
const question: InboxItem = { ...base, item_ref: 'ask:q1', lane: 'tasks', kind: 'question', title: 'Pick the date', task_id: 'task1', needs_id: 'qmark:q1', sender: 'bot:rm' };
const approval: InboxItem = { ...base, item_ref: 'ask:v1:r1', lane: 'tasks', kind: 'ask', title: 'Send this email?', task_id: 'task2', needs_id: 'v1:r1', sender: 'bot:rm' };
const mail: InboxItem = { ...base, item_ref: 'mail:m1', lane: 'mail', kind: 'mail', title: 'Invoice', mailbox: 'dana@example.com', mail_thread_id: 'g1', sender: 'Priya Shah <priya@example.com>' };

function draw(item: InboxItem) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <ReplyBar item={item} />
    </QueryClientProvider>,
  );
}
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  sent.ask = null;
});

describe('the Inbox’s reply box', () => {
  it('a Threads card: writes in the thread, to its sender', async () => {
    draw(thread);
    fireEvent.click(await screen.findByRole('button', { name: 'Reply to Builder' }));
    await waitFor(() => expect(sent.message).toHaveBeenCalledWith({ id: 't1', variant: 'side', text: 'Thursday works', me: 'human:dana' }));
  });

  it('a Tasks card with a ❓: answers it on its task, to whoever asked', async () => {
    sent.ask = { task: 'task1', question: { id: 'qmark:q1', line: 'Tuesday or Thursday?', choices: [], by: 'bot:rm' } };
    sent.answer.mockResolvedValue(null);
    draw(question);
    fireEvent.click(await screen.findByRole('button', { name: 'Reply to Release Manager' }));
    await waitFor(() => expect(sent.answer).toHaveBeenCalledWith('task1', 'qmark:q1', 'Thursday works'));
  });

  it('a Mail card: replies by mail, to the sender’s name', async () => {
    draw(mail);
    fireEvent.click(await screen.findByRole('button', { name: 'Reply to Priya Shah' }));
    await waitFor(() => expect(sent.mail).toHaveBeenCalledWith('dana@example.com', 'g1', 'Thursday works'));
  });

  it('an approval has no words to send: no box', async () => {
    draw(approval);
    await waitFor(() => expect(document.querySelector('.ibx-foot.is-none')).toBeTruthy());
    expect(screen.queryByRole('button')).toBeNull();
  });

  it('a send that fails says so and keeps the words', async () => {
    sent.message.mockRejectedValue(new Error('down'));
    draw(thread);
    fireEvent.click(await screen.findByRole('button', { name: 'Reply to Builder' }));
    await waitFor(() => expect(sent.toast).toHaveBeenCalledWith({ text: 'Not sent. Try again.', kind: 'failed' }));
    expect(sent.toast).toHaveBeenCalledWith('kept');
  });
});
