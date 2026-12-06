import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { InboxItem } from './queries';
import { ReplyBar } from './ReplyBar';
import { forgetReplies } from './replies';
import type * as Replies from './replies';

/* The box under the Inbox's deck, with the real box (Composer): each lane's own route for free words, to whom it says
   it replies, no box where a card has no words to send (an approval); a reply still going is not sent twice from a box
   drawn again for its card; a failed one keeps its words and a Retry under the same request identity; a held one is
   said apart from a failure. Fictional people only. */
const sent = vi.hoisted(() => ({ settled: [] as string[], message: vi.fn(), failed: vi.fn(() => false), answer: vi.fn(), mail: vi.fn(), toast: vi.fn(), ask: null as unknown }));
vi.mock('@/conversation', async (real) => ({ ...(await real<Record<string, unknown>>()), sendMessage: sent.message, sendFailed: sent.failed }));
vi.mock('@/data', async (real) => ({ ...(await real<Record<string, unknown>>()), meQuery: { queryKey: ['me', 'test'], queryFn: async () => ({ id: 'human:dana' }) } }));
vi.mock('@/data/directory', () => ({ useActorIdentity: (id: string | null | undefined) => (id ? { id, name: id === 'bot:rm' ? 'Release Manager' : 'Builder' } : undefined) }));
vi.mock('@/features/task/exports', () => ({ answerQuestion: sent.answer }));
vi.mock('@/features/threads/routing', () => ({ replyMail: sent.mail, senderName: ({ from_header }: { from_header?: string | null }) => from_header?.split(' <')[0] ?? '' }));
vi.mock('@/kit/Toast', () => ({ toast: sent.toast }));
vi.mock('./ask', () => ({ useAsk: () => sent.ask }));
vi.mock('./queries', () => ({ rereadInbox: vi.fn() }));
// what the draft holds as each reply settles (the box is drawn again from it then)
vi.mock('./replies', async (real) => {
  const m = await real<typeof Replies>();
  const { readDraft } = await import('@/conversation');
  return { ...m, settleReply: (card: string, failed: boolean) => (sent.settled.push(readDraft('human:dana', `inbox:${card}`)), m.settleReply(card, failed)) };
});

const base = { created_at: '2026-12-05T10:00:00.000000Z', item_version: '1', pinned: false, section: 'main', line: '', score: 1 } as const;
const thread = (n: number): InboxItem => ({ ...base, item_ref: `thread:t${n}`, lane: 'threads', kind: 'thread', thread_id: `t${n}`, title: `Thread ${n}`, sender: 'bot:b' });
const question: InboxItem = { ...base, item_ref: 'ask:q1', lane: 'tasks', kind: 'question', title: 'Pick the date', task_id: 'task1', needs_id: 'qmark:q1', sender: 'bot:rm' };
const approval: InboxItem = { ...base, item_ref: 'ask:v1:r1', lane: 'tasks', kind: 'ask', title: 'Send this email?', task_id: 'task2', needs_id: 'v1:r1', sender: 'bot:rm' };
const mail: InboxItem = { ...base, item_ref: 'mail:m1', lane: 'mail', kind: 'mail', title: 'Invoice', mailbox: 'dana@example.com', mail_thread_id: 'g1', sender: 'Priya Shah <priya@example.com>' };

const client = () => new QueryClient({ defaultOptions: { queries: { retry: false } } });
function draw(item: InboxItem) {
  const c = client();
  const tree = (i: InboxItem) => (
    <QueryClientProvider client={c}>
      <ReplyBar item={i} />
    </QueryClientProvider>
  );
  const r = render(tree(item));
  return (next: InboxItem) => r.rerender(tree(next));
}
const box = (to: string) => screen.findByRole('textbox', { name: `Reply to ${to}` });
async function reply(to: string, text: string) {
  fireEvent.change(await box(to), { target: { value: text } });
  fireEvent.click(screen.getByRole('button', { name: 'Send' }));
}
const retryId = (call: number) => (sent.message.mock.calls[call]![0] as { retry: string }).retry;

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  sent.failed.mockReturnValue(false);
  sent.ask = null;
  forgetReplies();
  localStorage.clear();
});

describe('the Inbox’s reply box', () => {
  it('a Threads card: writes in the thread, to its sender, and the box empties', async () => {
    sent.message.mockResolvedValue({ id: 'm1' });
    draw(thread(1));
    await reply('Builder', 'Thursday works');
    await waitFor(() => expect(sent.message).toHaveBeenCalledWith({ id: 't1', variant: 'side', text: 'Thursday works', me: 'human:dana', retry: expect.stringMatching(/^tmp:/) }));
    await waitFor(async () => expect((await box('Builder')) as HTMLTextAreaElement).toHaveProperty('value', ''));
  });

  it('a Tasks card with a ❓: answers it on its task, to whoever asked', async () => {
    sent.ask = { task: 'task1', question: { id: 'qmark:q1', line: 'Tuesday or Thursday?', choices: [], by: 'bot:rm' } };
    sent.answer.mockResolvedValue(null);
    draw(question);
    await reply('Release Manager', 'Thursday works');
    await waitFor(() => expect(sent.answer).toHaveBeenCalledWith('task1', 'qmark:q1', 'Thursday works', expect.any(String)));
  });

  it('a Mail card: replies by mail, to the sender’s name', async () => {
    sent.mail.mockResolvedValue(undefined);
    draw(mail);
    await reply('Priya Shah', 'Paid, thanks');
    await waitFor(() => expect(sent.mail).toHaveBeenCalledWith('dana@example.com', 'g1', 'Paid, thanks', expect.any(String)));
  });

  it('an approval has no words to send: no box', async () => {
    draw(approval);
    await waitFor(() => expect(document.querySelector('.ibx-foot.is-none')).toBeTruthy());
    expect(screen.queryByRole('textbox')).toBeNull();
  });

  it('a reply still going is not sent again from its card come back to (A → B → A), and its box empties once it lands', async () => {
    let land!: (m: unknown) => void;
    sent.message.mockReturnValueOnce(new Promise((r) => (land = r)));
    const to = draw(thread(1));
    await reply('Builder', 'Thursday works');
    await waitFor(() => expect(sent.message).toHaveBeenCalledOnce());
    to(thread(2));
    await box('Builder');
    to(thread(1));
    const again = (await box('Builder')) as HTMLTextAreaElement;
    expect(again.value).toBe('Thursday works');
    fireEvent.click(screen.getByRole('button', { name: 'Send' }));
    expect(sent.message).toHaveBeenCalledOnce();
    await act(async () => land({ id: 'm1' }));
    await waitFor(async () => expect(((await box('Builder')) as HTMLTextAreaElement).value).toBe(''));
    expect(sent.message).toHaveBeenCalledOnce();
  });

  it('a thread send that failed (sendMessage’s null, its row kept) keeps the words, and Retry sends the same request', async () => {
    sent.message.mockResolvedValueOnce(null);
    sent.failed.mockReturnValueOnce(true);
    draw(thread(1));
    await reply('Builder', 'Thursday works');
    await waitFor(() => expect(sent.toast).toHaveBeenCalledWith({ text: 'Not sent. Try again.', kind: 'failed' }));
    expect(((await box('Builder')) as HTMLTextAreaElement).value).toBe('Thursday works');
    expect(screen.getByRole('status').textContent).toContain('Not sent');
    sent.message.mockResolvedValueOnce({ id: 'm1' });
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await waitFor(() => expect(sent.message).toHaveBeenCalledTimes(2));
    expect(retryId(1)).toBe(retryId(0));
    await waitFor(async () => expect(((await box('Builder')) as HTMLTextAreaElement).value).toBe(''));
    expect(screen.queryByRole('button', { name: 'Retry' })).toBeNull();
  });

  it('a thread send a company rule held says so, apart from a failure: no Retry, the box empties', async () => {
    sent.message.mockResolvedValueOnce(null);
    draw(thread(1));
    await reply('Builder', 'Thursday works');
    await waitFor(() => expect(sent.toast).toHaveBeenCalledWith({ text: 'Held · Held for review' }));
    expect(sent.toast).not.toHaveBeenCalledWith(expect.objectContaining({ kind: 'failed' }));
    await waitFor(async () => expect(((await box('Builder')) as HTMLTextAreaElement).value).toBe(''));
    expect(screen.queryByRole('button', { name: 'Retry' })).toBeNull();
  });

  it('a reply that lands has left the draft before it settles, so the box drawn again comes up empty', async () => {
    sent.settled.length = 0;
    sent.message.mockResolvedValue({ id: 'm1' });
    draw(thread(1));
    await reply('Builder', 'Thursday works');
    await waitFor(() => expect(sent.settled).toHaveLength(1));
    expect(sent.settled[0]).toBe('');
  });

  it('a failure keeps the same box: its words, and the focus where it was', async () => {
    sent.message.mockResolvedValueOnce(null);
    sent.failed.mockReturnValueOnce(true);
    draw(thread(1));
    const before = await box('Builder');
    await reply('Builder', 'Thursday works');
    await waitFor(() => expect(screen.getByRole('button', { name: 'Retry' })).toBeTruthy());
    expect(await box('Builder')).toBe(before);
    expect((before as HTMLTextAreaElement).value).toBe('Thursday works');
  });
});
