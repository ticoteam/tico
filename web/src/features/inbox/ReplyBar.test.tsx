import { notifyManager, QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '@/api/client';
import type { InboxItem } from './queries';
import { ReplyBar } from './ReplyBar';
import { forgetReplies } from './replies';
import type * as Replies from './replies';

/* The box under the Inbox's deck, with the real box (Composer): each lane's own route for free words, to whom it says
   it replies (an ask on a task takes the words as changes asked, any other task as a comment), no box where a card has
   no task to write on (a request alone); a reply still going is not sent twice from a box
   drawn again for its card; a failed one keeps its words and a Retry under the same request identity; a held one is
   said apart from a failure. Fictional people only. */
const sent = vi.hoisted(() => ({
  settled: [] as string[],
  message: vi.fn(),
  failed: vi.fn<() => string | undefined>(),
  mail: vi.fn(),
  sendDraft: vi.fn(),
  discardDraft: vi.fn(),
  letters: {} as Record<string, unknown[]>,
  toast: vi.fn(),
  answer: vi.fn(),
  comment: vi.fn(),
}));
vi.mock('@/conversation', async (real) => ({ ...(await real<Record<string, unknown>>()), sendMessage: sent.message, sendFailure: sent.failed }));
vi.mock('@/data', async (real) => ({ ...(await real<Record<string, unknown>>()), meQuery: { queryKey: ['me', 'test'], queryFn: async () => ({ id: 'human:dana' }) } }));
vi.mock('@/data/directory', () => ({ useActorIdentity: (id: string | null | undefined) => (id ? { id, name: id === 'bot:rm' ? 'Release Manager' : 'Builder' } : undefined) }));
vi.mock('@/features/threads/routing', () => ({
  letterQuery: (box: string, id: string) => ({
    queryKey: ['mail', 'letter', box, id],
    queryFn: async () => sent.letters[`${box}:${id}`] ?? [],
  }),
  replyMail: sent.mail,
  sendMailDraft: sent.sendDraft,
  discardMailDraft: sent.discardDraft,
  senderName: ({ from_header }: { from_header?: string | null }) => from_header?.split(' <')[0] ?? '',
}));
vi.mock('@/kit/Toast', () => ({ toast: sent.toast }));
// the ask's task as the box reads it: `tasks[id]`, or never answered while it is missing
const tasks = vi.hoisted(() => ({}) as Record<string, unknown>);
vi.mock('@/features/task/exports', async () => {
  const { askKey } = await import('@/features/task/queries');
  return {
    answerAsk: sent.answer,
    askKey,
    taskDetailQuery: (id?: string) => ({ queryKey: ['task', id], queryFn: () => tasks[id ?? ''] ?? new Promise(() => undefined), enabled: !!id }),
  };
});
vi.mock('./queries', async (real) => ({ ...(await real<Record<string, unknown>>()), commentOnTask: sent.comment }));
// what the draft holds as each reply settles (the box is drawn again from it then)
vi.mock('./replies', async (real) => {
  const m = await real<typeof Replies>();
  const { readDraft } = await import('@/conversation');
  return { ...m, settleReply: (card: string, failed: boolean) => (sent.settled.push(readDraft('human:dana', `inbox:${card}`)), m.settleReply(card, failed)) };
});

const base = { created_at: '2026-12-05T10:00:00.000000Z', item_version: '1', pinned: false, section: 'main', line: '', score: 1 } as const;
const thread = (n: number): InboxItem => ({ ...base, item_ref: `thread:t${n}`, lane: 'threads', kind: 'thread', thread_id: `t${n}`, title: `Thread ${n}`, sender: 'bot:b' });
const approval: InboxItem = { ...base, item_ref: 'ask:v1:r1', lane: 'tasks', kind: 'ask', title: 'Send this email?', task_id: 'task2', requirement_id: 'r1', needs_id: 'v1:r1', sender: 'bot:rm' };
const task: InboxItem = { ...base, item_ref: 'task:task3', lane: 'tasks', kind: 'task', title: 'Draft the notes', task_id: 'task3', sender: 'bot:rm' };
const access: InboxItem = { ...base, item_ref: 'access:n1', lane: 'tasks', kind: 'access', title: 'GitHub access', needs_id: 'n1', sender: 'bot:rm' };
const mail: InboxItem = { ...base, item_ref: 'mail:m1', lane: 'mail', kind: 'mail', title: 'Invoice', mailbox: 'dana@example.com', mail_thread_id: 'g1', sender: 'Priya Shah <priya@example.com>' };

const client = () => new QueryClient({ defaultOptions: { queries: { retry: false } } });
let drawn = client();
function draw(item: InboxItem, onSent?: (item: InboxItem) => void) {
  const c = (drawn = client());
  const tree = (i: InboxItem) => (
    <QueryClientProvider client={c}>
      <ReplyBar item={i} onSent={onSent} />
    </QueryClientProvider>
  );
  const r = render(tree(item));
  return (next: InboxItem) => r.rerender(tree(next));
}
const box = (name: string) => screen.findByRole('textbox', { name });
async function reply(name: string, text: string) {
  fireEvent.change(await box(name), { target: { value: text } });
  fireEvent.click(screen.getByRole('button', { name: 'Send' }));
}
const retryId = (call: number) => (sent.message.mock.calls[call]![0] as { retry: string }).retry;

afterEach(() => {
  cleanup();
  for (const k of Object.keys(tasks)) delete tasks[k];
  vi.clearAllMocks();
  sent.failed.mockReturnValue(undefined);
  forgetReplies();
  localStorage.clear();
});

describe('the Inbox’s reply box', () => {
  it('a Threads card: writes in the thread, to its sender, and the box empties', async () => {
    sent.message.mockResolvedValue({ id: 'm1' });
    draw(thread(1));
    await reply('Reply to Builder', 'Thursday works');
    await waitFor(() => expect(sent.message).toHaveBeenCalledWith({ id: 't1', variant: 'side', text: 'Thursday works', me: 'human:dana', retry: expect.stringMatching(/^tmp:/) }));
    await waitFor(async () => expect((await box('Reply to Builder')) as HTMLTextAreaElement).toHaveProperty('value', ''));
  });

  it('an @ inside a sub-thread (a Slack thread reply): the reply goes into that sub-thread, not the top level', async () => {
    const onSent = vi.fn();
    sent.message.mockResolvedValue({ id: 'm1', seq: 12, conversation_id: 'sub1' });
    const item: InboxItem = { ...thread(1), focus_message_id: 'at1', reply_thread_id: 'sub1' };
    draw(item, onSent);
    await reply('Reply in thread to Builder', 'Checking now');
    await waitFor(() =>
      expect(sent.message).toHaveBeenCalledWith({ id: 't1', under: 'sub1', variant: 'side', text: 'Checking now', me: 'human:dana', retry: expect.stringMatching(/^tmp:/) }),
    );
    await waitFor(() => expect(onSent).toHaveBeenCalledWith(item, { thread_id: 'sub1', seq: 12 }));
  });

  it('a Threads card whose preview sender is the viewer uses a neutral label without changing delivery', async () => {
    sent.message.mockResolvedValue({ id: 'm1' });
    const to = draw({ ...thread(1), sender: 'human:dana' });
    await reply('Reply in chat', 'Follow up');
    await waitFor(() =>
      expect(sent.message).toHaveBeenCalledWith({ id: 't1', variant: 'side', text: 'Follow up', me: 'human:dana', retry: expect.stringMatching(/^tmp:/) }),
    );

    to({ ...thread(1), sender: 'human:dana', reply_thread_id: 'sub1' });
    await reply('Reply in thread', 'Subthread note');
    await waitFor(() =>
      expect(sent.message).toHaveBeenCalledWith({ id: 't1', under: 'sub1', variant: 'side', text: 'Subthread note', me: 'human:dana', retry: expect.stringMatching(/^tmp:/) }),
    );
  });

  it('a reply that went is told with its card and the message it became (the Inbox reads up to it); a held one is not', async () => {
    const onSent = vi.fn();
    sent.message.mockResolvedValueOnce({ id: 'm1', seq: 9, conversation_id: 't1' });
    draw(thread(1), onSent);
    await reply('Reply to Builder', 'Thursday works');
    await waitFor(() => expect(onSent).toHaveBeenCalledWith(thread(1), { thread_id: 't1', seq: 9 }));
    cleanup();
    onSent.mockClear();
    sent.message.mockResolvedValueOnce(null);
    draw(thread(2), onSent);
    await reply('Reply to Builder', 'Friday then');
    await waitFor(() => expect(sent.toast).toHaveBeenCalledWith({ text: 'Held · Held for review' }));
    expect(onSent).not.toHaveBeenCalled();
  });

  it('a Mail card: replies by mail, to the sender’s name', async () => {
    sent.mail.mockResolvedValue(undefined);
    draw(mail);
    await reply('Email Priya Shah', 'Paid, thanks');
    await waitFor(() => expect(sent.mail).toHaveBeenCalledWith('dana@example.com', 'g1', 'Paid, thanks', expect.any(String)));
  });

  it('an ask on a task: the words go back to whoever asked as changes asked, on the version shown, and the card is told it went', async () => {
    const onSent = vi.fn();
    sent.answer.mockResolvedValue({});
    tasks.task2 = { id: 'task2', visit_id: 'vis1', to_leave: [{ requirement_id: 'r1', met: false, may: ['no'], page: { file_id: 'f1', version: 2 } }] };
    draw(approval, onSent);
    await reply('Request changes from Release Manager', 'Use the March numbers');
    await waitFor(() => expect(sent.answer).toHaveBeenCalledWith('task2', 'r1', 'no', 'Use the March numbers', null, { page_version: 'f1@2', visit_id: 'vis1' }));
    await waitFor(() => expect(onSent).toHaveBeenCalledWith(approval));
    expect(sent.comment).not.toHaveBeenCalled();
  });

  it('an ask whose task has not loaded cannot be sent yet', async () => {
    draw(approval);
    fireEvent.change(await box('Request changes from Release Manager'), { target: { value: 'Use the March numbers' } });
    expect(screen.getByRole('button', { name: 'Send' }).hasAttribute('disabled')).toBe(true);
  });

  it('a Retry of an ask gives the version first shown, though the task was read again since', async () => {
    sent.answer.mockRejectedValueOnce(new Error('down'));
    const ask = (version: number) => ({ id: 'task2', to_leave: [{ requirement_id: 'r1', met: false, may: ['no'], page: { file_id: 'f1', version } }] });
    tasks.task2 = ask(2);
    draw(approval);
    await reply('Request changes from Release Manager', 'Use the March numbers');
    await waitFor(() => expect(screen.getByRole('button', { name: 'Retry' })).toBeTruthy());
    tasks.task2 = ask(3);
    // the box is drawn with the task read again before Retry is pressed
    notifyManager.setScheduler((cb) => cb());
    try {
      await act(() => drawn.refetchQueries({ queryKey: ['task', 'task2'] }));
    } finally {
      notifyManager.setScheduler((cb) => setTimeout(cb, 0));
    }
    sent.answer.mockResolvedValueOnce({});
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await waitFor(() => expect(sent.answer).toHaveBeenCalledTimes(2));
    expect(sent.answer.mock.calls[1]?.[5]).toEqual({ page_version: 'f1@2' });
  });

  it('a comment a company rule held is said as held, never as sent', async () => {
    const onSent = vi.fn();
    sent.comment.mockResolvedValueOnce({ held: { id: 'h1', state: 'held', can_withdraw: true, reason: 'Names a customer' } });
    draw(task, onSent);
    await reply('Comment on task', 'Acme said yes');
    await waitFor(() => expect(sent.toast).toHaveBeenCalledWith({ text: 'Held · Names a customer' }));
    expect(onSent).not.toHaveBeenCalled();
  });

  it('a task: the words are a comment on it, under the reply’s identity; a refused one is not told as sent', async () => {
    const onSent = vi.fn();
    sent.comment.mockRejectedValueOnce(new ApiError(403, 'delivery', 'This task has moved to another team.'));
    draw(task, onSent);
    await reply('Comment on task', 'On it tomorrow');
    await waitFor(() => expect(sent.toast).toHaveBeenCalledWith({ text: 'Not sent. Try again.', name: 'This task has moved to another team.', kind: 'failed' }));
    expect(onSent).not.toHaveBeenCalled();
    sent.comment.mockResolvedValueOnce({});
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await waitFor(() => expect(onSent).toHaveBeenCalledWith(task));
    expect(sent.comment.mock.calls[1]).toEqual(sent.comment.mock.calls[0]);
    expect(sent.comment.mock.calls[0]?.slice(0, 2)).toEqual(['task3', 'On it tomorrow']);
  });

  it('a request with no task has nowhere to write: no box', async () => {
    draw(access);
    await waitFor(() => expect(document.querySelector('.ibx-foot.is-none')).toBeTruthy());
    expect(screen.queryByRole('textbox')).toBeNull();
  });

  it('a reply still going is not sent again from its card come back to (A → B → A), and its box empties once it lands', async () => {
    let land!: (m: unknown) => void;
    sent.message.mockReturnValueOnce(new Promise((r) => (land = r)));
    const to = draw(thread(1));
    await reply('Reply to Builder', 'Thursday works');
    await waitFor(() => expect(sent.message).toHaveBeenCalledOnce());
    to(thread(2));
    await box('Reply to Builder');
    to(thread(1));
    const again = (await box('Reply to Builder')) as HTMLTextAreaElement;
    expect(again.value).toBe('Thursday works');
    fireEvent.click(screen.getByRole('button', { name: 'Send' }));
    expect(sent.message).toHaveBeenCalledOnce();
    await act(async () => land({ id: 'm1' }));
    await waitFor(async () => expect(((await box('Reply to Builder')) as HTMLTextAreaElement).value).toBe(''));
    expect(sent.message).toHaveBeenCalledOnce();
  });

  it('a thread send that failed (sendMessage’s null, its row kept) keeps the words, and Retry sends the same request', async () => {
    sent.message.mockResolvedValueOnce(null);
    sent.failed.mockReturnValueOnce('This thread was archived.');
    draw(thread(1));
    await reply('Reply to Builder', 'Thursday works');
    await waitFor(() => expect(sent.toast).toHaveBeenCalledWith({ text: 'This thread was archived.', kind: 'failed' }));
    expect(((await box('Reply to Builder')) as HTMLTextAreaElement).value).toBe('Thursday works');
    expect(screen.getByRole('status').textContent).toContain('Not sent');
    sent.message.mockResolvedValueOnce({ id: 'm1' });
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await waitFor(() => expect(sent.message).toHaveBeenCalledTimes(2));
    expect(retryId(1)).toBe(retryId(0));
    await waitFor(async () => expect(((await box('Reply to Builder')) as HTMLTextAreaElement).value).toBe(''));
    expect(screen.queryByRole('button', { name: 'Retry' })).toBeNull();
  });

  it('a thread send a company rule held says so, apart from a failure: no Retry, the box empties', async () => {
    sent.message.mockResolvedValueOnce(null);
    draw(thread(1));
    await reply('Reply to Builder', 'Thursday works');
    await waitFor(() => expect(sent.toast).toHaveBeenCalledWith({ text: 'Held · Held for review' }));
    expect(sent.toast).not.toHaveBeenCalledWith(expect.objectContaining({ kind: 'failed' }));
    await waitFor(async () => expect(((await box('Reply to Builder')) as HTMLTextAreaElement).value).toBe(''));
    expect(screen.queryByRole('button', { name: 'Retry' })).toBeNull();
  });

  it('a reply that lands has left the draft before it settles, so the box drawn again comes up empty', async () => {
    sent.settled.length = 0;
    sent.message.mockResolvedValue({ id: 'm1' });
    draw(thread(1));
    await reply('Reply to Builder', 'Thursday works');
    await waitFor(() => expect(sent.settled).toHaveLength(1));
    expect(sent.settled[0]).toBe('');
  });

  it('a failure keeps the same box: its words, and the focus where it was', async () => {
    sent.message.mockResolvedValueOnce(null);
    sent.failed.mockReturnValueOnce('This thread was archived.');
    draw(thread(1));
    const before = await box('Reply to Builder');
    await reply('Reply to Builder', 'Thursday works');
    await waitFor(() => expect(screen.getByRole('button', { name: 'Retry' })).toBeTruthy());
    expect(await box('Reply to Builder')).toBe(before);
    expect((before as HTMLTextAreaElement).value).toBe('Thursday works');
  });

  it('keeps the same textarea element mounted and focused across send and card switch so the mobile keyboard stays open', async () => {
    sent.message.mockResolvedValue({ id: 'm1' });
    const to = draw(thread(1));
    const el = (await box('Reply to Builder')) as HTMLTextAreaElement;
    el.focus();
    fireEvent.change(el, { target: { value: 'Looks good' } });
    fireEvent.click(screen.getByRole('button', { name: 'Send' }));
    await waitFor(() => expect(el.value).toBe(''));
    to(thread(2));
    const after = await box('Reply to Builder');
    expect(after).toBe(el);
    expect(document.activeElement).toBe(el);
  });

  it('switching to Card B while Card A is in flight keeps Card B editable and settling Card A never clears Card B’s draft', async () => {
    let landA!: (m: unknown) => void;
    sent.message.mockReturnValueOnce(new Promise((r) => (landA = r)));
    const to = draw(thread(1));
    await reply('Reply to Builder', 'Sending on A');
    await waitFor(() => expect(sent.message).toHaveBeenCalledOnce());

    to(thread(2));
    const elB = (await box('Reply to Builder')) as HTMLTextAreaElement;
    expect(elB.readOnly).toBe(false);
    fireEvent.change(elB, { target: { value: 'Draft on B' } });
    expect(screen.getByRole('button', { name: 'Send' }).hasAttribute('disabled')).toBe(false);

    await act(async () => landA({ id: 'm1' }));
    expect(elB.value).toBe('Draft on B');
  });

  it('Team segment keeps a completely separate draft from external Email, never calls replyMail or onSent, and posts only to the linked Team chat', async () => {
    const onSent = vi.fn();
    sent.message.mockResolvedValue({ id: 'm-team' });
    const mailWithSide: InboxItem = {
      ...mail,
      side: { thread_id: 'side-99', unread: 0, last_line: '', members: ['human:ana'], passed: false },
    };
    const c = (drawn = client());
    const r = render(
      <QueryClientProvider client={c}>
        <ReplyBar item={mailWithSide} segment="source" onSent={onSent} />
      </QueryClientProvider>,
    );
    const emailBox = (await box('Email Priya Shah')) as HTMLTextAreaElement;
    fireEvent.change(emailBox, { target: { value: 'Customer draft stays untouched' } });

    r.rerender(
      <QueryClientProvider client={c}>
        <ReplyBar item={mailWithSide} segment="team" onSent={onSent} />
      </QueryClientProvider>,
    );
    const teamBox = (await box('Message team')) as HTMLTextAreaElement;
    expect(teamBox.value).toBe('');
    expect(teamBox.getAttribute('aria-autocomplete')).toBe('list');
    fireEvent.change(teamBox, { target: { value: '@ana check discount' } });
    fireEvent.click(screen.getByRole('button', { name: 'Send' }));
    await waitFor(() =>
      expect(sent.message).toHaveBeenCalledWith({
        id: 'side-99',
        variant: 'side',
        text: '@ana check discount',
        me: 'human:dana',
        retry: expect.stringMatching(/^tmp:/),
      }),
    );
    expect(sent.mail).not.toHaveBeenCalled();
    expect(onSent).not.toHaveBeenCalled();

    // Switching back to Email restores the untouched customer draft.
    r.rerender(
      <QueryClientProvider client={c}>
        <ReplyBar item={mailWithSide} segment="source" onSent={onSent} />
      </QueryClientProvider>,
    );
    expect(((await box('Email Priya Shah')) as HTMLTextAreaElement).value).toBe('Customer draft stays untouched');
  });

  it('pre-fills an existing Gmail draft into an empty Email box, sends via sendMailDraft, and supports Discard', async () => {
    sent.sendDraft.mockResolvedValue({});
    sent.discardDraft.mockResolvedValue({});
    sent.letters['dana@example.com:g1'] = [
      { msg_id: 'm1', thread_id: 'g1', mailbox: 'dana@example.com', body: 'Can we renew?', labels: ['INBOX'] },
      {
        msg_id: 'm2',
        thread_id: 'g1',
        mailbox: 'dana@example.com',
        body: 'Yes, happy to renew at the same rate.',
        labels: ['DRAFT'],
        draft_id: 'r-900',
      },
    ];
    try {
      const onSent = vi.fn();
      draw(mail, onSent);
      const b = (await box('Email Priya Shah')) as HTMLTextAreaElement;
      await waitFor(() => expect(b.value).toBe('Yes, happy to renew at the same rate.'));
      expect(screen.getByText('Draft ready')).toBeTruthy();

      fireEvent.click(screen.getByRole('button', { name: 'Send draft' }));
      await waitFor(() => expect(sent.sendDraft).toHaveBeenCalledWith('dana@example.com', 'r-900', 'g1', expect.any(String)));
      expect(onSent).toHaveBeenCalledWith(mail);

      // Clearing the textarea disables Send draft so empty input never falls back to stale Gmail draft text
      cleanup();
      draw(mail);
      const b2 = (await box('Email Priya Shah')) as HTMLTextAreaElement;
      await waitFor(() => expect(b2.value).toBe('Yes, happy to renew at the same rate.'));
      fireEvent.change(b2, { target: { value: '   ' } });
      expect((screen.getByRole('button', { name: 'Send draft' }) as HTMLButtonElement).disabled).toBe(true);

      // Discard removes the draft cleanly
      fireEvent.click(screen.getByRole('button', { name: 'Discard' }));
      await waitFor(() => expect(sent.discardDraft).toHaveBeenCalledWith('dana@example.com', 'r-900', 'g1', 'm2'));
    } finally {
      delete sent.letters['dana@example.com:g1'];
    }
  });

  it('applies externalFill ("Use reply") once without overwriting later edits across segment switches', async () => {
    const mailWithSide: InboxItem = {
      ...mail,
      side: { thread_id: 'side-99', unread: 0, last_line: 'Draft from team', members: ['human:ana'], passed: false },
    };
    const c = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const ext = { key: mailWithSide.item_ref, id: 1, text: 'Team suggested reply' };
    const r = render(
      <QueryClientProvider client={c}>
        <ReplyBar item={mailWithSide} segment="source" externalFill={ext} />
      </QueryClientProvider>,
    );
    const emailBox = (await box('Email Priya Shah')) as HTMLTextAreaElement;
    expect(emailBox.value).toBe('Team suggested reply');

    // User edits the copied reply, switches to Team and back to Email — edits MUST stay intact.
    fireEvent.change(emailBox, { target: { value: 'Edited reply before sending' } });
    r.rerender(
      <QueryClientProvider client={c}>
        <ReplyBar item={mailWithSide} segment="team" externalFill={ext} />
      </QueryClientProvider>,
    );
    await box('Message team');
    r.rerender(
      <QueryClientProvider client={c}>
        <ReplyBar item={mailWithSide} segment="source" externalFill={ext} />
      </QueryClientProvider>,
    );
    expect(((await box('Email Priya Shah')) as HTMLTextAreaElement).value).toBe('Edited reply before sending');
  });
});
