import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRouter, RouterProvider } from '@tanstack/react-router';
import { act, cleanup, fireEvent, render, renderHook, screen, waitFor, within } from '@testing-library/react';
import { useContext, useState, type ReactNode } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { timelineKey, timelineQuery } from '@/conversation';
import { keys, queryClient } from '@/data';
import { Toasts } from '@/kit/Toast';
import { Commits, UNDO_MS, useCommits } from './commits';
import { CardHead, InboxCard } from './InboxCard';
import { InboxDeck, PUSH_BACK } from './InboxDeck';
import type { InboxItem } from './queries';
import type * as TaskExports from '@/features/task/exports';
import { leftCount, markRead, pendingKey, readAfterReply, shownReads, visible, type Pending, type Triage } from './triage';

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

// The task's own decision (its tests are the task's): Approve tells the card its answer was taken, Refused that it was not.
vi.mock('@/features/task/exports', async (actual) => {
  const real = await actual<typeof TaskExports>();
  return {
    ...real,
    Decision: ({ requirement }: { requirement: string }) => {
      const done = useContext(real.AnswerDone);
      return (
        <div aria-label={`decision ${requirement}`}>
          <button type="button" onClick={() => done?.(true)}>
            Approve
          </button>
          <button type="button" onClick={() => done?.(false)}>
            Refused
          </button>
        </div>
      );
    },
  };
});

interface Sent {
  method: string;
  url: string;
  body: unknown;
  keepalive: boolean;
}
const sent: Sent[] = [];
let answer: () => Response | Promise<Response> = () => new Response('{}', { status: 200, headers: { 'Content-Type': 'application/json' } });
/** What a GET answers, by its address: unset, `{}`; null, never (still loading). */
let reads: (url: string) => unknown = () => ({});
beforeEach(() => {
  chats.length = 0;
  sent.length = 0;
  reads = () => ({});
  answer = () => new Response('{}', { status: 200, headers: { 'Content-Type': 'application/json' } });
  queryClient.clear();
  vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
    const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
    const method = init?.method ?? 'GET';
    if (method === 'GET') {
      const body = reads(url);
      if (body === null) return new Promise<Response>(() => undefined);
      if (body instanceof Response) return body;
      return new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });
    }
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
const HOLD: InboxItem = { ...base, item_ref: 'hold:w1', lane: 'tasks', kind: 'hold', title: 'A held write', href: '/rules' };

/** The thread's chat as the card drew it: messages up to `seq` in the root conversation. */
function shown(root: string, seqs: number[]) {
  queryClient.setQueryData(timelineKey(root), {
    pages: [{ messages: seqs.map((seq) => ({ id: `m${seq}`, seq, conversation_id: root })) }],
    pageParams: [null],
  });
}

function draw(ui: ReactNode, task: Record<string, unknown> | null = { id: 'k1', version: 3 }, requests: unknown[] = []) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  client.setQueryData(keys.directory(), { actors: [], byId: {} });
  if (task) client.setQueryData(keys.tasks.detail('k1'), task);
  client.setQueryData(['flow'], { items: [], requests, order: [], waits: {} });
  const root = createRootRoute({
    component: () => (
      <>
        <Toasts />
        {ui}
      </>
    ),
  });
  const router = createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: ['/inbox'] }) });
  drawn.router = router;
  return render(
    <QueryClientProvider client={client}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
}

const drawn: { router?: { state: { location: { pathname: string } } } } = {};

function triage(commits = new Commits()) {
  const held: string[] = [];
  const release = vi.fn<(item: InboxItem, focus?: boolean) => void>();
  const t: Triage = { commits, hold: (i: InboxItem) => void held.push(i.item_ref), release };
  return Object.assign(t, { held, release });
}

describe('an Inbox card', () => {
  it('reads a thread in place without marking it read: the chat is the page’s reader and nothing is sent', async () => {
    draw(<InboxCard item={THREAD} triage={triage()} />);
    await screen.findByTestId('chat');
    expect(chats.at(-1)).toMatchObject({ id: 'th1', pageReads: true });
    expect(sent).toEqual([]);
  });

  it('opens an @’d thread on its @, not at the chat’s bottom', async () => {
    draw(<InboxCard item={{ ...THREAD, focus_message_id: 'm7' }} triage={triage()} />);
    await screen.findByTestId('chat');
    expect(chats.at(-1)).toMatchObject({ id: 'th1', focus: 'm7' });
  });

  it('answers a task’s ask and offers no Done', async () => {
    draw(<InboxDeck items={[ASK]} current={ASK} triage={triage()} onStep={() => undefined} />);
    expect(await screen.findByRole('button', { name: 'Answer' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Snooze' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: /done|mark read/i })).toBeNull();
  });

  it('reviews a held write where it waits', async () => {
    draw(<InboxDeck items={[HOLD]} current={HOLD} triage={triage()} onStep={() => undefined} />);
    expect((await screen.findByRole('button', { name: 'Review' })).hasAttribute('disabled')).toBe(false);
  });

  it('a held write that will not open is reviewed where it waits, its line said, never a blank card', async () => {
    const held: InboxItem = { ...HOLD, hold_id: 'w1', href: '/threads/th1', line: 'You may not read what it says' };
    reads = (url) => (url.endsWith('/rule-holds/w1') ? new Response('{}', { status: 404, headers: { 'Content-Type': 'application/json' } }) : {});
    draw(<InboxDeck items={[held]} current={held} triage={triage()} onStep={() => undefined} />);
    const review = await screen.findByRole('button', { name: 'Review' });
    expect(screen.getByText('You may not read what it says')).toBeTruthy();
    fireEvent.click(review);
    await waitFor(() => expect(drawn.router?.state.location.pathname).toBe('/threads/th1'));
  });

  it('a held reply with no review task is decided on its card: who it was for, what it says, the rule, Keep or Send', async () => {
    const held: InboxItem = { ...HOLD, hold_id: 'w1', href: '/threads/th1', line: 'Builder: Moved 57 tasks to people' };
    const hold = {
      id: 'w1',
      operation: 'reply',
      author: 'bot:builder',
      state: 'held',
      outcome: 'blocked',
      rules: [{ id: 'r1', kind: 'internal', text: 'Tell Security first', if_broken: 'block' }],
      to: ['Ana'],
      task_id: null,
      created_at: base.created_at,
      can_send: true,
      can_withdraw: false,
      text: 'Moved 57 tasks to people',
      nonce: 'n1',
    };
    reads = (url) => (url.endsWith('/rule-holds/w1') ? hold : {});
    draw(<InboxDeck items={[held]} current={held} triage={triage()} onStep={() => undefined} />);
    expect(await screen.findByText('Moved 57 tasks to people')).toBeTruthy();
    expect(screen.getByText('Reply to Ana')).toBeTruthy();
    expect(screen.getByText('Tell Security first')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Send anyway' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Review' })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Keep blocked' }));
    await waitFor(() => expect(sent.map((s) => [s.method, s.url])).toEqual([['POST', expect.stringMatching(/\/api\/v2\/rule-holds\/w1\/keep$/)]]));
  });

  it('says an access request once: who asks for what is the title, and the block under it only why', async () => {
    const title = 'Ops asks for GitHub · Read and write';
    const access = { id: 'a1', subject: 'bot:ops', subject_name: 'Ops', resource_name: 'GitHub', level: 'read_write', why: 'To open pull requests' };
    const item: InboxItem = { ...HOLD, item_ref: 'access:a1', kind: 'access', needs_id: 'a1', title, line: title };
    draw(<InboxCard item={item} triage={triage()} slot={null} />, null, [{ id: 'a1', kind: 'access', line: title, from_id: 'bot:ops', access }]);
    const card = await screen.findByLabelText('Access request');
    expect(card.textContent).toBe('To open pull requests');
    expect(screen.getAllByText(/asks for GitHub/)).toHaveLength(1);
  });

  it('in the Snoozed view a card is brought back: Unsnooze clears its snooze and the next shows', async () => {
    const t = triage();
    draw(<InboxDeck items={[THREAD, MAIL]} current={THREAD} triage={t} onStep={() => undefined} section="snoozed" />);
    const bar = within(await screen.findByRole('toolbar', { name: 'Triage' }));
    expect(bar.getAllByRole('button').filter((b) => !b.classList.contains('ibx-guide-btn')).map((b) => b.textContent)).toEqual(['Unsnooze']);
    fireEvent.click(bar.getByRole('button', { name: 'Unsnooze' }));
    expect(t.held).toEqual(['thread:th1']);
    await waitFor(() => expect(t.release).toHaveBeenCalledWith(THREAD));
    expect(sent).toEqual([{ method: 'PUT', url: expect.stringMatching(/\/api\/v2\/inbox\/marks$/), body: { item_ref: 'thread:th1', clear_state: true }, keepalive: false }]);
  });

  it('maps system sender "keeper" to Tico with its dot, and passes directory hue to Avatar', async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
    const bot = { id: 'bot:builder', kind: 'agent' as const, name: 'Builder', hue: 127 };
    client.setQueryData(keys.directory(), { actors: [bot], byId: { [bot.id]: bot } });
    client.setQueryData(['flow'], { items: [], requests: [], order: [], waits: {} });
    const root = createRootRoute({
      component: () => (
        <>
          <InboxCard item={{ ...THREAD, sender: 'keeper' }} triage={triage()} />
          <InboxCard item={{ ...THREAD, item_ref: 'thread:th2', thread_id: 'th2', sender: 'bot:builder' }} triage={triage()} />
        </>
      ),
    });
    const router = createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: ['/inbox'] }) });
    const { container } = render(
      <QueryClientProvider client={client}>
        <RouterProvider router={router} />
      </QueryClientProvider>,
    );
    expect(await screen.findByText('Tico')).toBeTruthy();
    expect(screen.queryByText('keeper')).toBeNull();
    expect(container.querySelector('.av-dot')).toBeTruthy();
    expect(await screen.findByText('Builder')).toBeTruthy();
    const av = container.querySelector<HTMLElement>('.av');
    expect(av?.style.getPropertyValue('--h')).toBe('127');
  });

  it('shows a not-connected message and Email settings link on mail 403 not_connected instead of Retry', async () => {
    reads = (url) =>
      url.includes('/api/v2/mail/threads/')
        ? new Response(JSON.stringify({ error: { code: 'not_connected', detail: 'No Google grant' } }), { status: 403, headers: { 'Content-Type': 'application/json' } })
        : {};
    draw(<InboxCard item={MAIL} triage={triage()} />);
    expect(await screen.findByText(/Mail isn’t connected/)).toBeTruthy();
    expect(screen.getByRole('link', { name: 'Email settings' }).getAttribute('href')).toBe('/library/tools?tool=mailbox');
    expect(screen.queryByText(/Gmail didn't answer/)).toBeNull();
    expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
  });
});

describe('a task’s card', () => {
  it('says its kind and stage quietly, its title with the ↗ that opens it, who asks in the ask’s block, and its request once', async () => {
    const task = { id: 'k1', version: 3, title: 'Write the launch note', stage: { id: 's1', name: 'To do' }, request: { text: 'Draft it for the owners.' }, conversation_id: 'c1' };
    draw(<InboxCard item={{ ...ASK, sender: 'human:ana' }} triage={triage()} />, task);
    expect(await screen.findByText('Draft it for the owners.')).toBeTruthy();
    expect(screen.getByText('Task')).toBeTruthy();
    expect(screen.getByText('To do')).toBeTruthy();
    expect(screen.getByRole('heading', { name: 'Write the launch note' })).toBeTruthy();
    expect(screen.getByRole('link', { name: 'Open task' }).getAttribute('href')).toBe('/task/7');
    // who asks heads the ask's block, not the top line; the task's comments are on the task, never repeated here
    const block = document.querySelector('.ibx-askb');
    expect(block?.querySelector('.ibx-from')).toBeTruthy();
    expect(document.querySelector('.ibx-head .ibx-from')).toBeNull();
    expect(screen.getAllByText('Draft it for the owners.')).toHaveLength(1);
    expect(screen.queryByText('Recent activity')).toBeNull();
    expect(chats).toEqual([]);
  });

  it('uses stage_name or pipeline_name on CardHead without fetching task detail', async () => {
    const fetchedUrls: string[] = [];
    reads = (url) => {
      fetchedUrls.push(url);
      return {};
    };
    const withStage: InboxItem = { ...ASK, stage_name: 'Review', pipeline_name: 'Engineering' };
    draw(<CardHead item={withStage} />, null);
    expect(await screen.findByText('Review')).toBeTruthy();
    expect(fetchedUrls.some((u) => u.includes('/api/v2/tasks/'))).toBe(false);

    cleanup();
    fetchedUrls.length = 0;
    const withPipelineOnly: InboxItem = { ...ASK, pipeline_name: 'Engineering' };
    draw(<CardHead item={withPipelineOnly} />, null);
    expect(await screen.findByText('Engineering')).toBeTruthy();
    expect(fetchedUrls.some((u) => u.includes('/api/v2/tasks/'))).toBe(false);
  });
});

describe('a card’s summary', () => {
  const FREE: InboxItem = { ...ASK, needs_id: 'v1:r2', requirement_id: 'r2', rewrite: { ask: 'Can the launch note go out today?', context: 'Ana finished the draft.' } };
  const need = { requirement_id: 'r2', kind: 'ok', line: 'OK the launch note?', met: false, may: ['ok', 'no'] };
  const task = (over: object = {}) => ({ id: 'k1', version: 3, request: { text: 'Draft it for the owners.' }, to_leave: [{ ...need, ...over }] });
  const noGrant = (url: string) => (url.includes('/api/v2/oks/') ? new Response('{}', { status: 404, headers: { 'Content-Type': 'application/json' } }) : {});

  it('heads a thread with its FYI statement as written, over its own title and messages', async () => {
    draw(<InboxCard item={{ ...THREAD, rewrite: { ask: 'The lease was renewed until June.', context: 'Ben signed it.' } }} triage={triage()} />);
    expect(await screen.findByRole('heading', { name: 'The lease was renewed until June.' })).toBeTruthy();
    expect(screen.getAllByRole('heading')).toHaveLength(1);
    expect(screen.getByText('Ben signed it.')).toBeTruthy();
    expect(screen.getByText('Lease')).toBeTruthy();
    expect(screen.getByTestId('chat')).toBeTruthy();
    expect(screen.queryByRole('button')).toBeNull();
  });

  it('heads a free-text task ask with its question and keeps its title, sender, request, link and decision', async () => {
    reads = noGrant;
    draw(<InboxCard item={FREE} triage={triage()} />, task());
    expect(await screen.findByRole('heading', { name: 'Can the launch note go out today?' })).toBeTruthy();
    expect(screen.getByText('Ana finished the draft.')).toBeTruthy();
    expect(screen.getByText('Write the launch note')).toBeTruthy();
    expect(document.querySelector('.ibx-askb .ibx-from')).toBeTruthy();
    expect(screen.getByText('Draft it for the owners.')).toBeTruthy();
    expect(screen.getByRole('link', { name: 'Open task' }).getAttribute('href')).toBe('/task/7');
    expect(screen.getByLabelText('decision r2')).toBeTruthy();
  });

  it('never says the ask or the title twice when the summary repeats them', async () => {
    draw(<InboxCard item={{ ...THREAD, rewrite: { ask: 'Lease', context: 'Lease' } }} triage={triage()} />);
    await screen.findByTestId('chat');
    expect(screen.getAllByText('Lease')).toHaveLength(1);
    cleanup();

    reads = noGrant;
    draw(<InboxCard item={{ ...FREE, rewrite: { ask: FREE.line, context: 'Ana finished the draft.' } }} triage={triage()} />, task());
    expect(await screen.findByText('Ana finished the draft.')).toBeTruthy();
    expect(screen.getByRole('heading', { name: 'Write the launch note' })).toBeTruthy();
    expect(screen.getAllByText('Write the launch note')).toHaveLength(1);
    expect(screen.queryByText(FREE.line)).toBeNull();
  });

  it('never swaps a late summary in while the card is read; Show summary reveals it for this version only', async () => {
    let show: (next: InboxItem) => void = () => undefined;
    const Host = () => {
      const [item, setItem] = useState<InboxItem>(THREAD);
      show = setItem;
      return <InboxCard item={item} triage={triage()} />;
    };
    draw(<Host />);
    expect(await screen.findByRole('heading', { name: 'Lease' })).toBeTruthy();
    const rewrite = { ask: 'The lease was renewed until June.' };
    act(() => show({ ...THREAD, rewrite }));
    expect(screen.getByRole('heading', { name: 'Lease' })).toBeTruthy();
    expect(screen.queryByRole('heading', { name: rewrite.ask })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Show summary' }));
    expect(screen.getByRole('heading', { name: rewrite.ask })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Show summary' })).toBeNull();
    act(() => show({ ...THREAD, rewrite: { ask: 'The lease ends in May.' } }));
    expect(screen.getByRole('heading', { name: rewrite.ask })).toBeTruthy();
    act(() => show({ ...THREAD, item_version: '42' }));
    expect(screen.getByRole('heading', { name: 'Lease' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Show summary' })).toBeNull();
    act(() => show({ ...THREAD, item_version: '43', rewrite }));
    expect(screen.getByRole('heading', { name: rewrite.ask })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Show summary' })).toBeNull();
  });

  it('never heads mail, a held write or a request', async () => {
    const rewrite = { ask: 'Made-up summary' };
    const access: InboxItem = { ...HOLD, item_ref: 'access:a1', kind: 'access', needs_id: 'a1', title: 'Repository access' };
    for (const item of [MAIL, HOLD, access]) {
      draw(<InboxCard item={{ ...item, rewrite }} triage={triage()} />);
      expect(await screen.findByRole('heading', { name: item.title })).toBeTruthy();
      expect(screen.queryByText(rewrite.ask)).toBeNull();
      cleanup();
    }
  });

  it('never heads an ask that shows an email, or one whose OK is bound by a grant', async () => {
    reads = noGrant;
    draw(<InboxCard item={FREE} triage={triage()} />, task({ shows: ['email:e1'] }));
    expect(await screen.findByLabelText('decision r2')).toBeTruthy();
    expect(screen.getByRole('heading', { name: 'Write the launch note' })).toBeTruthy();
    cleanup();

    let asked = 0;
    reads = (url) => {
      if (!url.includes('/api/v2/oks/')) return {};
      asked += 1;
      return { subject: 'webhook:w1', shown_hash: 'h1', content: {} };
    };
    draw(<InboxCard item={FREE} triage={triage()} />, task());
    await waitFor(() => expect(asked).toBe(1));
    await act(async () => undefined);
    expect(screen.getByRole('heading', { name: 'Write the launch note' })).toBeTruthy();
    expect(screen.queryByText('Can the launch note go out today?')).toBeNull();
  });
});

describe('answered on the card', () => {
  const APPROVAL: InboxItem = { ...ASK, item_ref: 'ask:v1:r2', needs_id: 'v1:r2', requirement_id: 'r2', title: 'Approve the launch note' };
  const TASK: InboxItem = { ...base, item_ref: 'k1', lane: 'tasks', kind: 'task', needs_id: 'k1', task_id: 'k1', task_number: 7, title: 'Ship the launch note' };

  it('an approval is decided on the card: once taken the card leaves (the next shows) and is let go after the read', async () => {
    const t = triage();
    draw(<InboxDeck items={[APPROVAL, THREAD]} current={APPROVAL} triage={t} onStep={() => undefined} />);
    expect(await screen.findByLabelText('decision r2')).toBeTruthy();
    // its bar puts it aside or pushes it back, Approve is the card's; the ↗ beside the title opens the task
    const bar = within(screen.getByRole('toolbar', { name: 'Triage' }));
    expect(bar.getAllByRole('button').filter((b) => !b.classList.contains('ibx-guide-btn')).map((b) => b.textContent)).toEqual(['Snooze', 'Push back', 'Pass']);
    expect(screen.getByRole('link', { name: 'Open task' }).getAttribute('href')).toBe('/task/7');
    fireEvent.click(screen.getByRole('button', { name: 'Approve' }));
    expect(t.held).toEqual(['ask:v1:r2']);
    await waitFor(() => expect(t.release).toHaveBeenCalledWith(APPROVAL));
    expect(t.release).not.toHaveBeenCalledWith(APPROVAL, true);
  });

  it('Push back sends the ask back as changes asked, in its set words, and the card leaves', async () => {
    const t = triage();
    draw(<InboxDeck items={[APPROVAL, THREAD]} current={APPROVAL} triage={t} onStep={() => undefined} />);
    fireEvent.click(await screen.findByRole('button', { name: 'Push back' }));
    await waitFor(() => expect(sent.some((x) => x.url.endsWith('/api/v2/tasks/k1/asks/r2/answer'))).toBe(true));
    expect(sent.find((x) => x.url.endsWith('/asks/r2/answer'))?.body).toMatchObject({ value: 'no', note: PUSH_BACK });
    await waitFor(() => expect(t.held).toEqual(['ask:v1:r2']));
  });

  it('a refused answer keeps the card on screen, never taken out, and a toast says so', async () => {
    const t = triage();
    draw(<InboxDeck items={[APPROVAL]} current={APPROVAL} triage={t} onStep={() => undefined} />);
    fireEvent.click(await screen.findByRole('button', { name: 'Refused' }));
    expect(t.held).toEqual([]);
    expect(t.release).toHaveBeenCalledWith(APPROVAL, true);
    expect(await screen.findByText("Couldn't save that answer")).toBeTruthy();
  });

  it('a task waiting on a share is never marked done from the Inbox: its button opens the task', async () => {
    const t = triage();
    draw(<InboxDeck items={[TASK]} current={TASK} triage={t} onStep={() => undefined} />);
    const bar = within(await screen.findByRole('toolbar', { name: 'Triage' }));
    expect(screen.queryByRole('button', { name: /done/i })).toBeNull();
    fireEvent.click(bar.getByRole('button', { name: 'Open task ↗' }));
    await waitFor(() => expect(drawn.router?.state.location.pathname).toBe('/task/7'));
    expect(sent).toEqual([]);
    expect(t.held).toEqual([]);
  });

  it('Push back waits for the task, then answers the version of the page the person was shown', async () => {
    const t = triage();
    reads = (url) => (url.includes('/api/v2/tasks/k1') ? null : {});
    const { unmount } = draw(<InboxDeck items={[APPROVAL]} current={APPROVAL} triage={t} onStep={() => undefined} />, null);
    expect((await screen.findByRole('button', { name: 'Push back' })).hasAttribute('disabled')).toBe(true);
    unmount();
    const ask = { requirement_id: 'r2', met: false, may: ['ok', 'no'], shows: ['email:e1'], page: { file_id: 'f1', version: 4 } };
    draw(<InboxDeck items={[APPROVAL]} current={APPROVAL} triage={t} onStep={() => undefined} />, { id: 'k1', version: 3, visit_id: 'vis1', to_leave: [ask] });
    fireEvent.click(await screen.findByRole('button', { name: 'Push back' }));
    await waitFor(() => expect(sent.some((x) => x.url.endsWith('/asks/r2/answer'))).toBe(true));
    expect(sent.find((x) => x.url.endsWith('/asks/r2/answer'))?.body).toEqual({ value: 'no', note: PUSH_BACK, page_version: 'f1@4', visit_id: 'vis1' });
  });

  it('a document’s approval is given where the document is read: the card opens its tab with the ask, never approves blind', async () => {
    const ask = { requirement_id: 'r2', met: false, may: ['ok', 'no'], approval: { file_id: 'f1', version: 2 } };
    draw(<InboxDeck items={[APPROVAL]} current={APPROVAL} triage={triage()} onStep={() => undefined} />, {
      id: 'k1',
      number: 7,
      pipeline_id: 'eng',
      version: 3,
      to_leave: [ask],
      documents: [{ file_id: 'f1', name: 'Launch note', version: 2 }],
    });
    const review = await screen.findByRole('link', { name: 'Review the document ↗' });
    expect(review.getAttribute('href')).toMatch(/^\/tasks\/eng\/7\/[\w-]+\?ask=r2$/);
    expect(screen.queryByLabelText('decision r2')).toBeNull();
  });

  it('a plain ok ask with a shows reference page stays decidable in place with a quiet View document link', async () => {
    const ask = {
      requirement_id: 'r2',
      kind: 'ok',
      line: 'Fix the failed Google Workspace payment before Jan 4? Yes means you pay it in Google Admin billing.',
      met: false,
      may: ['ok', 'no'],
      shows: ['page:f1'],
    };
    draw(<InboxDeck items={[APPROVAL]} current={APPROVAL} triage={triage()} onStep={() => undefined} />, {
      id: 'k1',
      number: 7,
      status: 'open',
      can_close: true,
      pipeline_id: 'general',
      version: 3,
      to_leave: [ask],
      documents: [{ file_id: 'f1', name: 'Billing notice', version: 1 }],
    });
    expect(await screen.findByLabelText('decision r2')).toBeTruthy();
    const refLink = screen.getByRole('link', { name: 'View document ↗' });
    expect(refLink.getAttribute('href')).toMatch(/^\/tasks\/general\/7\/[\w-]+\?ask=r2$/);
    expect(screen.queryByRole('link', { name: 'Review the document ↗' })).toBeNull();
  });

  it('a bound version-pinned file review stays behind Review the document and never approves blind', async () => {
    const ask = {
      requirement_id: 'r2',
      kind: 'ok',
      line: 'Approve the uploaded contract file?',
      met: false,
      may: ['ok', 'no'],
      shows: ['file:f1@1'],
    };
    draw(<InboxDeck items={[APPROVAL]} current={APPROVAL} triage={triage()} onStep={() => undefined} />, {
      id: 'k1',
      number: 7,
      status: 'open',
      pipeline_id: 'general',
      version: 3,
      to_leave: [ask],
      documents: [{ file_id: 'f1', name: 'Contract', version: 1 }],
    });
    expect(await screen.findByRole('link', { name: 'Review the document ↗' })).toBeTruthy();
    expect(screen.queryByLabelText('decision r2')).toBeNull();
  });

  it('a document approval on a movable task offers Move forward (when next work stage exists) or Mark done with versioned Undo, and respects rule holds and unrelated gates', async () => {
    const ask = {
      requirement_id: 'r2',
      line: 'Full untruncated ask text for the launch note.',
      met: false,
      may: ['ok', 'no'],
      approval: { file_id: 'f1', version: 2 },
    };
    answer = () =>
      new Response(JSON.stringify({ task: { id: 'k1', version: 4 }, moved: true, version: 4 }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    const t = triage();
    const { unmount } = draw(
      <InboxDeck items={[{ ...APPROVAL, line: 'Short...' }]} current={{ ...APPROVAL, line: 'Short...' }} triage={t} onStep={() => undefined} />,
      {
        id: 'k1',
        number: 7,
        status: 'open',
        can_close: true,
        pipeline_id: 'eng',
        stage_id: 'spec',
        next: { id: 'qa', name: 'QA' },
        version: 3,
        to_leave: [ask],
        documents: [{ file_id: 'f1', name: 'Launch note', version: 2 }],
      },
    );
    expect(await screen.findByText('Full untruncated ask text for the launch note.')).toBeTruthy();
    const bar = within(screen.getByRole('toolbar', { name: 'Triage' }));
    fireEvent.click(await bar.findByRole('button', { name: 'Move forward' }));
    await waitFor(() => expect(sent.some((x) => x.url.endsWith('/api/v2/tasks/k1/move'))).toBe(true));
    expect(sent.find((x) => x.url.endsWith('/api/v2/tasks/k1/move'))?.body).toEqual({ to: 'next', why: 'Moved forward from Inbox' });
    await waitFor(() => expect(t.held).toEqual(['ask:v1:r2']));
    unmount();

    // On a general task whose `next` is the Done stage, the primary button is Mark done (not Move forward), and Undo sends the new version.
    sent.length = 0;
    const t2 = triage();
    const { unmount: unmount2 } = draw(<InboxDeck items={[APPROVAL]} current={APPROVAL} triage={t2} onStep={() => undefined} />, {
      id: 'k1',
      number: 7,
      status: 'open',
      can_close: true,
      pipeline_id: 'general',
      stage_id: 'todo',
      next: { id: 'general-done', name: 'Done' },
      version: 3,
      to_leave: [ask],
      documents: [{ file_id: 'f1', name: 'Launch note', version: 2 }],
    });
    const bar2 = within(await screen.findByRole('toolbar', { name: 'Triage' }));
    fireEvent.click(bar2.getByRole('button', { name: 'Mark done' }));
    await waitFor(() => expect(sent.some((x) => x.url.endsWith('/api/v2/tasks/k1/move'))).toBe(true));
    expect(sent.find((x) => x.url.endsWith('/api/v2/tasks/k1/move'))?.body).toEqual({ to: 'done', why: 'Marked done from Inbox' });
    fireEvent.click(await screen.findByRole('button', { name: 'Undo' }));
    await waitFor(() =>
      expect(sent.at(-1)?.body).toEqual({ to: 'reopen', why: 'Undid mark done', undo: true, version: 4 }),
    );
    unmount2();

    // Unrelated unmet gate (e.g. pr_merged) omits `why` so fixed gates aren't silently bypassed, and a rule `held` answer keeps the card.
    sent.length = 0;
    answer = () =>
      new Response(JSON.stringify({ task: { id: 'k1', version: 3 }, held: { id: 'h1', text: 'Held by rule' } }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    const t3 = triage();
    draw(<InboxDeck items={[APPROVAL]} current={APPROVAL} triage={t3} onStep={() => undefined} />, {
      id: 'k1',
      number: 7,
      status: 'open',
      can_close: true,
      pipeline_id: 'eng',
      stage_id: 'spec',
      next: { id: 'qa', name: 'QA' },
      version: 3,
      to_leave: [ask, { requirement_id: 'pr1', kind: 'pr_merged', met: false }],
      documents: [{ file_id: 'f1', name: 'Launch note', version: 2 }],
    });
    const bar3 = within(await screen.findByRole('toolbar', { name: 'Triage' }));
    fireEvent.click(await bar3.findByRole('button', { name: 'Move forward' }));
    await waitFor(() => expect(sent.some((x) => x.url.endsWith('/api/v2/tasks/k1/move'))).toBe(true));
    expect(sent.find((x) => x.url.endsWith('/api/v2/tasks/k1/move'))?.body).toEqual({ to: 'next' });
    expect(await screen.findByText('Held by rule')).toBeTruthy();
    expect(t3.held).toEqual([]);
  });

  it('falls back to detail.next when pipelinesQuery succeeds without the task’s pipeline (e.g. retired pipeline)', async () => {
    reads = (url) => (url.includes('/api/v2/pipelines') ? { pipelines: [] } : {});
    const ask = { requirement_id: 'r2', line: 'Review retired pipeline doc.', met: false, may: ['ok', 'no'], approval: { file_id: 'f1', version: 2 } };
    draw(<InboxDeck items={[APPROVAL]} current={APPROVAL} triage={triage()} onStep={() => undefined} />, {
      id: 'k1',
      number: 7,
      status: 'open',
      can_close: true,
      pipeline_id: 'retired-pipe',
      stage_id: 'spec',
      next: { id: 'qa', name: 'QA' },
      version: 3,
      to_leave: [ask],
      documents: [{ file_id: 'f1', name: 'Doc', version: 2 }],
    });
    const bar = within(await screen.findByRole('toolbar', { name: 'Triage' }));
    expect(await bar.findByRole('button', { name: 'Move forward' })).toBeTruthy();
  });

  it('unkeyed TriageBar clears per-card busy state even when the write settles after switching to another card and back', async () => {
    let settleAsk!: (r: Response) => void;
    answer = () => new Promise<Response>((r) => (settleAsk = r));
    const t = triage();
    let setActive: ((next: InboxItem) => void) | null = null;
    const Host = () => {
      const [cur, setCur] = useState<InboxItem>(APPROVAL);
      setActive = setCur;
      return <InboxDeck items={[APPROVAL, THREAD]} current={cur} triage={t} onStep={() => undefined} />;
    };
    draw(<Host />);
    const pushBtn = await screen.findByRole('button', { name: 'Push back' });
    fireEvent.click(pushBtn);
    await waitFor(() => expect(pushBtn.hasAttribute('disabled')).toBe(true));

    // Switch to Card B while Card A's Push back is in flight, then fail Card A.
    act(() => setActive?.(THREAD));
    await screen.findByTestId('chat');
    await act(async () => settleAsk(new Response('{}', { status: 500, headers: { 'Content-Type': 'application/json' } })));

    // Returning to Card A must show Push back enabled (not permanently wedged busy).
    act(() => setActive?.(APPROVAL));
    const backBtn = await screen.findByRole('button', { name: 'Push back' });
    expect(backBtn.hasAttribute('disabled')).toBe(false);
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

  it('a thread replied to is read up to the reply, with no Done and no version (never a conflict), and the card leaves', async () => {
    shown('th1', [1, 2]);
    const t = triage();
    await readAfterReply(t, THREAD, { thread_id: 'th1', seq: 3 });
    expect(t.held).toEqual(['thread:th1']);
    expect(t.release).toHaveBeenCalledWith(THREAD);
    expect(sent).toEqual([
      { method: 'PUT', url: expect.stringMatching(/\/api\/v2\/inbox\/marks$/), body: { item_ref: 'thread:th1', read_marks: [{ thread_id: 'th1', seq: 3 }] }, keepalive: false },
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

  it('fails closed when a thread timeline failed or came back empty, retries prefetch without auto-marking, snapshots on retry, and preserves mention-only Done', async () => {
    const unreadThread: InboxItem = { ...THREAD, item_ref: 'thread:th2', thread_id: 'th2', mention: false };
    let timelineGets = 0;
    let timelineReply: () => unknown = () =>
      new Response(JSON.stringify({ error: { code: 'server_error', detail: 'Down' } }), { status: 500, headers: { 'Content-Type': 'application/json' } });
    reads = (url) => {
      if (url.includes('/api/v2/threads/th2/timeline')) {
        timelineGets += 1;
        return timelineReply();
      }
      return {};
    };

    render(<Toasts />);
    await queryClient.prefetchInfiniteQuery(timelineQuery('th2'));
    expect(shownReads('th2')).toEqual([]);

    // Failed prefetch: fail closed, toast, and re-trigger prefetch without holding or scheduling.
    const t = triage();
    const beforeFailedTap = timelineGets;
    timelineReply = () => ({ messages: [], next_cursor: null });
    markRead(t, unreadThread);
    expect(t.held).toEqual([]);
    expect(t.commits.size).toBe(0);
    expect(await screen.findByText("Messages haven't loaded. Try again.")).toBeTruthy();
    await vi.waitFor(() => expect(timelineGets).toBeGreaterThan(beforeFailedTap));
    await vi.waitFor(() => expect(queryClient.getQueryState(timelineKey('th2'))?.status).toBe('success'));
    expect(shownReads('th2')).toEqual([]);

    // Empty cached timeline: still fails closed and triggers a fresh prefetch; newly loaded messages are never auto-marked.
    const beforeEmptyTap = timelineGets;
    timelineReply = () => ({ messages: [{ id: 'm7', seq: 7, conversation_id: 'th2' }], next_cursor: null });
    markRead(t, unreadThread);
    expect(t.held).toEqual([]);
    expect(t.commits.size).toBe(0);
    await vi.waitFor(() => expect(timelineGets).toBeGreaterThan(beforeEmptyTap));
    await vi.waitFor(() => expect(shownReads('th2')).toEqual([{ thread_id: 'th2', seq: 7 }]));
    expect(t.held).toEqual([]);
    expect(t.commits.size).toBe(0);
    expect(sent).toEqual([]);

    // Retry with loaded timeline: Undo cancels cleanly, and commit uses the tap-time snapshot even if seq 8 arrives during Undo.
    markRead(t, unreadThread);
    expect(t.held).toEqual(['thread:th2']);
    expect(t.commits.size).toBe(1);
    expect(t.commits.undoLast()).toBe(true);
    expect(t.release).toHaveBeenCalledWith(unreadThread, true);
    expect(sent).toEqual([]);

    markRead(t, unreadThread);
    shown('th2', [7, 8]);
    t.commits.flush();
    await vi.waitFor(() => expect(t.release).toHaveBeenCalledTimes(2));
    expect(sent).toEqual([
      {
        method: 'PUT',
        url: expect.stringMatching(/\/api\/v2\/inbox\/marks$/),
        body: { item_ref: 'thread:th2', read_marks: [{ thread_id: 'th2', seq: 7 }] },
        keepalive: false,
      },
    ]);

    // Open @ mention Done still works with no timeline loaded.
    sent.length = 0;
    const mentionOnly: InboxItem = { ...THREAD, item_ref: 'thread:th3', thread_id: 'th3', mention: true };
    const t2 = triage();
    markRead(t2, mentionOnly);
    expect(t2.held).toEqual(['thread:th3']);
    t2.commits.flush();
    await vi.waitFor(() => expect(t2.release).toHaveBeenCalledWith(mentionOnly));
    expect(sent).toEqual([
      {
        method: 'PUT',
        url: expect.stringMatching(/\/api\/v2\/inbox\/marks$/),
        body: { item_ref: 'thread:th3', state: 'done', expected_version: '41' },
        keepalive: false,
      },
    ]);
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

describe('card swiping and action info popovers', () => {
  function deck(item: InboxItem, opts: { items?: InboxItem[]; onStep?: (by: 1 | -1) => void; section?: 'main' | 'snoozed' } = {}) {
    const commits = new Commits();
    const t: Triage = { hold: vi.fn(), release: vi.fn(), commits };
    const onStep = opts.onStep ?? vi.fn();
    const list = opts.items ?? [item];
    const root = createRootRoute({
      component: () => (
        <>
          <InboxDeck items={list} current={item} triage={t} onStep={onStep} section={opts.section} />
          <Toasts />
        </>
      ),
    });
    const router = createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: ['/inbox'] }) });
    render(
      <QueryClientProvider client={queryClient}>
        <RouterProvider router={router} />
      </QueryClientProvider>,
    );
    return { t, onStep, commits };
  }

  function swipeTouch(el: HTMLElement, fromX: number, toX: number) {
    fireEvent.pointerDown(el, { pointerId: 1, pointerType: 'touch', isPrimary: true, clientX: fromX, clientY: 120 });
    fireEvent.pointerMove(el, { pointerId: 1, pointerType: 'touch', isPrimary: true, clientX: toX, clientY: 122 });
    fireEvent.pointerUp(el, { pointerId: 1, pointerType: 'touch', isPrimary: true, clientX: toX, clientY: 122 });
  }

  it('swipes left on Mail to mark read and archive, and opens the single (i) guide explaining all actions', async () => {
    const { t, commits } = deck(MAIL);
    const stage = await screen.findByTestId('inbox-card-swipe');
    fireEvent.click(screen.getByRole('button', { name: 'What these actions do' }));
    expect(await screen.findByText(/moves it out of your Gmail Inbox to All Mail/)).toBeTruthy();

    swipeTouch(stage, 260, 120);
    expect(t.hold).toHaveBeenCalledWith(MAIL, 'read');
    commits.flush();
    await vi.waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0]?.body).toMatchObject({ action: 'read_and_archive' });
  });

  it('swipes left on a Task to skip to the next card without changing it, and right on a snoozable Task to snooze', async () => {
    const { onStep, t } = deck(ASK, { items: [ASK, THREAD] });
    const stage = await screen.findByTestId('inbox-card-swipe');
    swipeTouch(stage, 260, 120);
    expect(onStep).toHaveBeenCalledWith(1);
    expect(sent).toHaveLength(0);

    swipeTouch(stage, 80, 220);
    await vi.waitFor(() => expect(t.hold).toHaveBeenCalledWith(ASK, 'snooze'));
    await vi.waitFor(() => expect(sent.some((s) => s.method === 'PUT')).toBe(true));
  });

  it('archives a task assigned to the person as a mark on their Inbox, leaving the task alone', async () => {
    const task: InboxItem = { ...ASK, item_ref: 'assignment:k1', kind: 'task', requirement_id: undefined, snoozable: true };
    const { t } = deck(task);
    fireEvent.click(await screen.findByRole('button', { name: 'Archive' }));
    expect(t.hold).toHaveBeenCalledWith(task, 'read');
    await vi.waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0]).toMatchObject({ method: 'PUT', body: { item_ref: 'assignment:k1', state: 'done', expected_version: task.item_version } });
  });

  it('aborts an in-flight drag cleanly if the active card changes mid-swipe', async () => {
    const commits = new Commits();
    const t: Triage = { hold: vi.fn(), release: vi.fn(), commits };
    const onStep = vi.fn();
    let setActive: ((next: InboxItem | undefined) => void) | null = null;
    const Host = () => {
      const [cur, setCur] = useState<InboxItem | undefined>(MAIL);
      setActive = setCur;
      return <InboxDeck items={cur ? [cur] : []} current={cur} triage={t} onStep={onStep} />;
    };
    const root = createRootRoute({ component: Host });
    const router = createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: ['/inbox'] }) });
    render(
      <QueryClientProvider client={queryClient}>
        <RouterProvider router={router} />
      </QueryClientProvider>,
    );
    const stage = await screen.findByTestId('inbox-card-swipe');
    fireEvent.pointerDown(stage, { pointerId: 1, pointerType: 'touch', isPrimary: true, clientX: 260, clientY: 120 });
    fireEvent.pointerMove(stage, { pointerId: 1, pointerType: 'touch', isPrimary: true, clientX: 120, clientY: 122 });
    // Deck empties mid-drag and later gets a new card: neither commits the old swipe nor wedges future swipes
    act(() => setActive?.(undefined));
    expect(await screen.findByText('Nothing waiting on you')).toBeTruthy();
    act(() => setActive?.(THREAD));
    const nextStage = await screen.findByTestId('inbox-card-swipe');
    expect(t.hold).not.toHaveBeenCalled();
    swipeTouch(nextStage, 260, 120);
    expect(t.hold).toHaveBeenCalledWith(THREAD, 'read');
  });

  it('ignores touches near the right edge (Android back gesture) and mounts a fresh swipe wrapper per card', async () => {
    const commits = new Commits();
    const t: Triage = { hold: vi.fn(), release: vi.fn(), commits };
    const onStep = vi.fn();
    let setActive: ((next: InboxItem | undefined) => void) | null = null;
    const Host = () => {
      const [cur, setCur] = useState<InboxItem | undefined>(MAIL);
      setActive = setCur;
      return <InboxDeck items={cur ? [cur] : []} current={cur} triage={t} onStep={onStep} />;
    };
    const root = createRootRoute({ component: Host });
    const router = createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: ['/inbox'] }) });
    render(
      <QueryClientProvider client={queryClient}>
        <RouterProvider router={router} />
      </QueryClientProvider>,
    );
    const stage = await screen.findByTestId('inbox-card-swipe');
    const firstSlot = document.querySelector('.ibx-slot');
    const firstCardWrap = document.querySelector('.ibx-swipe-card');
    // Touch starting within 20px of the right edge must not trigger a card swipe
    swipeTouch(stage, window.innerWidth - 5, window.innerWidth - 180);
    expect(t.hold).not.toHaveBeenCalled();
    // Switching cards keeps the exact same .ibx-slot (no AskSlot portal remount) while mounting a fresh .ibx-swipe-card
    act(() => setActive?.(THREAD));
    await screen.findByTestId('chat');
    expect(document.querySelector('.ibx-slot')).toBe(firstSlot);
    expect(document.querySelector('.ibx-swipe-card')).not.toBe(firstCardWrap);
  });

  it('shows Email|Team switch on items with a linked side chat and Send back on delegate cards', async () => {
    const mailWithSide: InboxItem = {
      ...MAIL,
      side: { thread_id: 'side-1', unread: 2, last_line: 'Looks good', members: ['human:ana'], passed: false },
    };
    const onSegmentChange = vi.fn();
    draw(<InboxCard item={mailWithSide} triage={triage()} segment="source" onSegmentChange={onSegmentChange} />);
    const teamTab = await screen.findByRole('button', { name: 'Team · 2' });
    fireEvent.click(teamTab);
    expect(onSegmentChange).toHaveBeenCalledWith('team');
    cleanup();

    const delegated: InboxItem = {
      ...THREAD,
      passed_from: { owner: 'human:ben', owner_name: 'Ben', waiting: true },
    };
    const t = triage();
    draw(<InboxDeck items={[delegated]} current={delegated} triage={t} onStep={() => undefined} />);
    expect(await screen.findByText('Passed by Ben')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Send back' }));
    await waitFor(() => expect(sent.some((x) => x.url.endsWith('/api/v2/inbox/pass/return'))).toBe(true));
    expect(sent.find((x) => x.url.endsWith('/api/v2/inbox/pass/return'))?.body).toEqual({ thread_id: 'th1' });
  });
});
