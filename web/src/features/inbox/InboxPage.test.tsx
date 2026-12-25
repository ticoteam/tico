import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRouter, RouterProvider } from '@tanstack/react-router';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { timelineKey } from '@/conversation';
import { queryClient } from '@/data';
import { AskCard, AskSlot } from '@/features/task/exports';
import { InboxPage } from './InboxPage';
import type { Inbox, InboxItem, InboxTidied } from './queries';
import type { Triage } from './triage';

/* The Inbox page as Decide's answers land: a read again (the live `inbox` signal) reorders the list, and the card on
   screen stays the one the person was reading, past the pages loaded too; a page read after the order moved starts
   the list again (`reset`) with no card twice; the next page is read as the cards near the end, with no More; one feed,
   with no lanes or Deck and List, its narrowed views (Snoozed, All threads, a lane an address names) under the ⋯ and a
   way back; the page says when it is still sorting by their rules, and when their rules are paused. The card itself is
   its own tests' (InboxCard.test.tsx). Fictional people only. */
const chose = vi.hoisted(() => vi.fn());
// each card's triage as it was handed to it, by title: what an answer started on that card calls once it settles
const drawnWith = vi.hoisted(() => new Map<string, Triage>());
vi.mock('./InboxCard', () => ({
  InboxCard: ({ item, triage, slot }: { item: InboxItem; triage: Triage; slot?: HTMLElement | null }) => (
    drawnWith.set(item.title, triage),
    <article className="ibx-card">
      <div data-testid="card">{item.title}</div>
      <AskSlot value={slot === undefined ? false : slot}>
        <AskCard
          name={item.title}
          actions={
            <>
              {['Tuesday', 'Thursday', 'Friday'].map((c) => (
                <button key={c} type="button" onClick={() => chose(item.title, c)}>
                  {c}
                </button>
              ))}
            </>
          }
        />
      </AskSlot>
    </article>
  ),
}));
vi.mock('./HiddenDrawer', () => ({ HiddenDrawer: () => null }));
vi.mock('./TidiedDrawer', () => ({ TidiedDrawer: ({ open }: { open: boolean }) => (open ? <p>tidied list</p> : null) }));
// what the page hands the rules sheet (RulesSheet.test.tsx tests the sheet itself)
const sheetGot = vi.hoisted(() => ({
  props: null as null | { rules: string; readSeq: number; rewriteUnset?: boolean; onSaved?: () => void; onResort?: () => void },
}));
vi.mock('./RulesSheet', () => ({
  RulesSheet: (props: { rules: string; readSeq: number; rewriteUnset?: boolean; onSaved?: () => void; onResort?: () => void }) => (
    (sheetGot.props = props),
    null
  ),
}));
// every thread, as All threads draws them (features/threads tests the list itself)
vi.mock('@/features/threads/exports', () => ({ MenuThreads: () => <p>every thread</p> }));
vi.mock('@/features/threads/routing', async (real) => ({
  ...(await real<object>()),
  catchUpQuery: { queryKey: ['catch-up', 'test'], queryFn: async () => ({ count: 0, items: [] }) },
}));

const base = { created_at: '2026-12-05T10:00:00.000000Z', item_version: '1', pinned: false, section: 'main', line: '' } as const;
const item = (n: number, score: number): InboxItem => ({ ...base, item_ref: `thread:t${n}`, lane: 'threads', kind: 'thread', thread_id: `t${n}`, title: `Thread ${n}`, score });

function page(items: InboxItem[], more: Partial<Inbox> = {}): Inbox {
  return {
    items,
    next_cursor: null,
    reset: false,
    section: 'main',
    lane: 'all',
    counts: { main: items.length, hidden: 0, snoozed: 0, passed: 0, capped: false, lanes: { tasks: 0, threads: items.length, mail: 0 } },
    mail_status: 'unconfigured',
    partial_coverage: false,
    ranked_by: 'rules',
    scoring: false,
    quick: false,
    rules: 'Hide newsletters.',
    previous_rules: null,
    can_revert: false,
    ...more,
  };
}

let answer: Inbox = page([]);
/** What the daily tidy last cleared (GET /api/v2/inbox/tidied). */
let tidied: InboxTidied = { at: null, items: [] };
/** The answer to a read with `cursor`, when one is set (null: a read that never answers); `answer` otherwise. */
let paged: ((cursor: string | null) => Inbox | null | 'fail') | null = null;
beforeEach(() => {
  queryClient.clear();
  drawnWith.clear();
  paged = null;
  tidied = { at: null, items: [] };
  vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
    const url = new URL(String(input instanceof Request ? input.url : input), 'http://x');
    if (url.pathname === '/api/v2/inbox/tidied') return new Response(JSON.stringify(tidied), { status: 200, headers: { 'Content-Type': 'application/json' } });
    const cursor = url.searchParams.get('cursor');
    const body = paged ? paged(cursor) : answer;
    if (body === 'fail') return new Response(JSON.stringify({ error: { code: 'server_error', detail: 'Down' } }), { status: 500, headers: { 'Content-Type': 'application/json' } });
    if (!body) return new Promise<Response>(() => undefined);
    return new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });
  });
});

describe('matching threads', () => {
  const ask = (n: number, anchor?: string) => ({ ...item(n, 10 - n), sender: 'human:ana', ...(anchor ? { matching_thread_ref: anchor } : {}) }) as InboxItem;
  const cards = () => screen.getAllByTestId('card').map((c) => c.textContent);
  const group = () => within(screen.getByText('2 matching threads').closest('details')!);

  it('keeps the remaining request in front after reading one matching thread', async () => {
    answer = page([ask(1), ask(3), ask(2, 'thread:t1')]);
    draw();
    await screen.findByText('2 matching threads');
    act(() => drawnWith.get('Thread 1')!.hold(ask(1), 'read'));
    expect(screen.getByTestId('card').textContent).toBe('Thread 2');
  });

  it('shows one card for matching threads, names the reply destination, and keeps a picked sibling when its anchor goes', async () => {
    answer = page([ask(1), ask(2, 'thread:t1'), ask(3)]);
    const client = draw();
    fireEvent.click(await screen.findByText('2 matching threads'));
    expect(cards()).toContain('Thread 1');
    expect(cards()).not.toContain('Thread 2');
    expect(group().getByText('Replying to Thread 1')).toBeTruthy();
    fireEvent.click(group().getByRole('button', { name: 'Thread 2' }));
    await waitFor(() => expect(cards()).toContain('Thread 2'));
    expect(group().getByText('Replying to Thread 2')).toBeTruthy();
    expect(group().getByRole('button', { name: 'Thread 2' }).getAttribute('aria-current')).toBe('true');
    expect(group().getByRole('button', { name: 'Thread 1' }).getAttribute('aria-current')).toBeNull();
    answer = page([ask(2, 'thread:t1'), ask(3)]);
    await act(async () => {
      await client.invalidateQueries();
    });
    await waitFor(() => expect(screen.queryByText('2 matching threads')).toBeNull());
    expect(cards()).toContain('Thread 2');
  });
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  queryClient.clear();
});

function draw(open: Parameters<typeof InboxPage>[0] = {}) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const root = createRootRoute({ component: () => <InboxPage {...open} /> });
  const router = createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: ['/inbox'] }) });
  render(
    <QueryClientProvider client={client}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  return client;
}

describe('the Inbox page', () => {
  it('draws no card before the names it says are read, so none is first an id', async () => {
    answer = page([item(1, 0.5)]);
    let named = () => {};
    const read = vi.mocked(globalThis.fetch).getMockImplementation()!;
    vi.mocked(globalThis.fetch).mockImplementation(async (input, init) => {
      const { pathname } = new URL(String(input instanceof Request ? input.url : input), 'http://x');
      if (pathname === '/api/v2/org') await new Promise<void>((r) => (named = r));
      return read(input, init);
    });
    const client = draw();
    await waitFor(() => expect(client.getQueryCache().findAll({ queryKey: ['inbox'] }).some((q) => q.state.status === 'success')).toBe(true));
    expect(screen.queryByTestId('card')).toBeNull();
    act(() => named());
    expect((await screen.findByTestId('card')).textContent).toBe('Thread 1');
  });
  it('says how many items the daily tidy cleared, in one line that opens the list, and nothing when none', async () => {
    answer = page([item(1, 0.5)]);
    tidied = {
      at: '2026-12-19T06:00:00.000000Z',
      items: [
        { item_ref: 'thread:t8', lane: 'threads', title: 'The deploy finished', reason: 'Already past', state: 'done', until: null },
        { item_ref: 'thread:t9', lane: 'threads', title: 'Old notice', reason: 'Resolved elsewhere', state: 'done', until: null },
      ],
    };
    draw();
    fireEvent.click(await screen.findByRole('button', { name: 'Tidied 2 items' }));
    expect(await screen.findByText('tidied list')).toBeTruthy();
    cleanup();
    tidied = { at: null, items: [] };
    draw();
    await screen.findByTestId('card');
    expect(screen.queryByRole('button', { name: /^Tidied/ })).toBeNull();
  });

  it('leads to the Google sign-in when Gmail refused the mail, and only says so when Gmail did not answer', async () => {
    answer = page([item(1, 0.5)], { mail_status: 'refused' });
    draw();
    expect((await screen.findByRole('link', { name: 'Reconnect Google' })).getAttribute('href')).toBe('/library/tools?tool=mailbox');
    cleanup();
    answer = page([item(1, 0.5)], { mail_status: 'unavailable' });
    draw();
    expect(await screen.findByText(/^Gmail didn't answer/)).toBeTruthy();
    expect(screen.queryByRole('link', { name: 'Reconnect Google' })).toBeNull();
  });

  it('keeps the card on screen when answers land and reorder the list, and says when it is still sorting', async () => {
    answer = page([item(1, 0.5), item(2, 0.5)], { scoring: true });
    const client = draw();
    expect((await screen.findByTestId('card')).textContent).toBe('Thread 1');
    expect(screen.getByText('Sorting by your rules')).toBeTruthy();
    answer = page([item(2, 1.0), item(1, 0.2)]);
    await act(() => client.invalidateQueries({ queryKey: ['inbox'] }));
    await waitFor(() => expect(screen.queryByText('Sorting by your rules')).toBeNull());
    expect(screen.getByTestId('card').textContent).toBe('Thread 1');
    // The card on screen left the list (the rules hid it): the one that took its place shows.
    answer = page([item(2, 1.0), item(3, 0.4)]);
    await act(() => client.invalidateQueries({ queryKey: ['inbox'] }));
    await waitFor(() => expect(screen.getByTestId('card').textContent).toBe('Thread 3'));
  });

  it('draws the quick read’s cards while the full read is out, then the full read’s order from its top', async () => {
    let full: (r: Response) => void = () => undefined;
    const json = (body: Inbox) => new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });
    vi.mocked(fetch).mockImplementation(async (input) => {
      const url = new URL(String(input instanceof Request ? input.url : input), 'http://x');
      if (url.pathname !== '/api/v2/inbox') return json(page([]));
      if (url.searchParams.get('quick') === 'true') return json(page([item(3, 0.3), item(4, 0.2)], { quick: true }));
      return new Promise<Response>((r) => (full = r));
    });
    draw();
    expect((await screen.findByTestId('card')).textContent).toBe('Thread 3');
    // the queue beside it waits, to be drawn once in the full read's order
    expect(screen.queryByRole('list', { name: 'Queue items' })).toBeNull();
    full(json(page([item(1, 0.9), item(2, 0.5), item(3, 0.3), item(4, 0.2)], { quick: false })));
    // Still on the first card: the full read's top card (a thread the quick read could not draw) takes its place.
    await waitFor(() => expect(screen.getByTestId('card').textContent).toBe('Thread 1'));
    expect(screen.getByRole('list', { name: 'Queue items' }).children).toHaveLength(4);
    expect(screen.getByText(/1 of 4/)).toBeTruthy();
    fireEvent.keyDown(window, { key: 'j' });
    expect(screen.getByTestId('card').textContent).toBe('Thread 2');
  });

  it('keeps the card a person moved on to first when the full read lands', async () => {
    let full: (r: Response) => void = () => undefined;
    const json = (body: Inbox) => new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });
    vi.mocked(fetch).mockImplementation(async (input) => {
      const url = new URL(String(input instanceof Request ? input.url : input), 'http://x');
      if (url.pathname !== '/api/v2/inbox') return json(page([]));
      if (url.searchParams.get('quick') === 'true') return json(page([item(3, 0.3), item(4, 0.2)], { quick: true }));
      return new Promise<Response>((r) => (full = r));
    });
    draw();
    expect((await screen.findByTestId('card')).textContent).toBe('Thread 3');
    fireEvent.keyDown(window, { key: 'j' });
    expect(screen.getByTestId('card').textContent).toBe('Thread 4');
    full(json(page([item(1, 0.9), item(2, 0.5), item(3, 0.3), item(4, 0.2)], { quick: false })));
    await waitFor(() => expect(screen.getByText(/1 of 4/)).toBeTruthy());
    expect(screen.getByTestId('card').textContent).toBe('Thread 4');
    fireEvent.keyDown(window, { key: 'j' });
    expect(screen.getByTestId('card').textContent).toBe('Thread 1');
  });

  it('holds a card the person touched on the first card, and re-sorts silently when they touched nothing', async () => {
    let full: (r: Response) => void = () => undefined;
    const json = (body: Inbox) => new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });
    vi.mocked(fetch).mockImplementation(async (input) => {
      const url = new URL(String(input instanceof Request ? input.url : input), 'http://x');
      if (url.pathname !== '/api/v2/inbox') return json(page([]));
      if (url.searchParams.get('quick') === 'true') return json(page([item(3, 0.3), item(4, 0.2)], { quick: true }));
      return new Promise<Response>((r) => (full = r));
    });
    draw();
    const card = await screen.findByTestId('card');
    expect(card.textContent).toBe('Thread 3');
    fireEvent.pointerDown(card);
    full(json(page([item(1, 0.9), item(2, 0.5), item(3, 0.3), item(4, 0.2)], { quick: false })));
    await waitFor(() => expect(screen.getByText(/1 of 4/)).toBeTruthy());
    expect(screen.getByTestId('card').textContent).toBe('Thread 3');
  });

  it('lets the quick read’s card go when the full read leaves it out, though more pages wait', async () => {
    let full: (r: Response) => void = () => undefined;
    vi.mocked(fetch).mockImplementation(async (input) => {
      const url = new URL(String(input instanceof Request ? input.url : input), 'http://x');
      const ok = (body: Inbox) => new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });
      if (url.pathname !== '/api/v2/inbox') return ok(page([]));
      if (url.searchParams.get('quick') === 'true') return ok(page([item(3, 0.3)], { quick: true }));
      if (url.searchParams.get('cursor')) return new Promise<Response>(() => undefined);
      return new Promise<Response>((r) => (full = r));
    });
    draw();
    expect((await screen.findByTestId('card')).textContent).toBe('Thread 3');
    full(new Response(JSON.stringify(page([item(1, 0.9), item(2, 0.5)], { next_cursor: 'c1' })), { status: 200, headers: { 'Content-Type': 'application/json' } }));
    await waitFor(() => expect(screen.getByTestId('card').textContent).toBe('Thread 1'));
  });

  it('a full read that fails says so, never leaving the quick read’s cards as the Inbox', async () => {
    let full: (r: Response) => void = () => undefined;
    vi.mocked(fetch).mockImplementation(async (input) => {
      const url = new URL(String(input instanceof Request ? input.url : input), 'http://x');
      const ok = (body: Inbox) => new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });
      if (url.pathname !== '/api/v2/inbox') return ok(page([]));
      if (url.searchParams.get('quick') === 'true') return ok(page([item(3, 0.3)], { quick: true }));
      return new Promise<Response>((r) => (full = r));
    });
    draw();
    expect((await screen.findByTestId('card')).textContent).toBe('Thread 3');
    full(new Response(JSON.stringify({ error: { code: 'server_error', detail: 'Down' } }), { status: 500, headers: { 'Content-Type': 'application/json' } }));
    expect(await screen.findByText(/Your Inbox didn't load/)).toBeTruthy();
    expect(screen.queryByTestId('card')).toBeNull();
    // nor does the queue beside it say there is nothing
    expect(screen.queryByText('Nothing here')).toBeNull();
  });

  it('keeps the card on screen when the order moves it past the pages loaded, and starts the list again on a reset', async () => {
    // Two pages: Thread 1 and 2, then Thread 3. The person reads Thread 3.
    paged = (cursor) => (cursor === 'c1' ? page([item(3, 0.3)]) : page([item(1, 0.5), item(2, 0.4)], { next_cursor: 'c1' }));
    const client = draw();
    await screen.findByTestId('card');
    // near the end of what is loaded, the next page is read with no More
    await waitFor(() => expect(client.getQueryData<{ pages: Inbox[] }>(['inbox', 'list', 'all', 'main'])?.pages).toHaveLength(2));
    fireEvent.keyDown(window, { key: 'j' });
    fireEvent.keyDown(window, { key: 'j' });
    expect(screen.getByTestId('card').textContent).toBe('Thread 3');
    // Answers landed between the two reads of the refetch: the second page is the first again (reset), Thread 3 now
    // past it, and the page after that still being read.
    paged = (cursor) =>
      cursor === 'c3'
        ? null
        : cursor
          ? page([item(4, 0.9), item(1, 0.5)], { reset: true, next_cursor: 'c3' })
          : page([item(1, 0.5), item(2, 0.4)], { next_cursor: 'c2' });
    await act(() => client.invalidateQueries({ queryKey: ['inbox'] }));
    await waitFor(() => expect(client.getQueryData<{ pages: Inbox[] }>(['inbox', 'list', 'all', 'main'])?.pages).toHaveLength(1));
    expect(screen.getByTestId('card').textContent).toBe('Thread 3');
    // The whole list read without it: it left, and the card in its place shows.
    paged = () => page([item(4, 0.9), item(1, 0.5)]);
    await act(() => client.invalidateQueries({ queryKey: ['inbox'] }));
    await waitFor(() => expect(screen.getByTestId('card').textContent).not.toBe('Thread 3'));
  });

  it('hands the rules sheet the rules of the page whose read started last, with that read’s number', async () => {
    // The first page was read before a save; the next page, read after it, carries the rules saved since.
    paged = (cursor) =>
      cursor === 'c1'
        ? page([item(3, 0.3)], { rules: 'Hide receipts.', previous_rules: 'Hide newsletters.', can_revert: true })
        : page([item(1, 0.5), item(2, 0.4)], { next_cursor: 'c1' });
    const client = draw();
    await screen.findByTestId('card');
    await waitFor(() => expect(client.getQueryData<{ pages: Inbox[] }>(['inbox', 'list', 'all', 'main'])?.pages).toHaveLength(2));
    await waitFor(() => expect(sheetGot.props?.rules).toBe('Hide receipts.'));
    const seqs = client.getQueryData<{ pages: (Inbox & { read_seq?: number })[] }>(['inbox', 'list', 'all', 'main'])!.pages.map((p) => p.read_seq);
    expect(seqs[1]).toBeGreaterThan(seqs[0]!);
    expect(sheetGot.props!.readSeq).toBe(seqs[1]);
  });

  it('tells the rules sheet when no summary setting was ever saved, from the rules read the open sheet makes', async () => {
    answer = page([item(1, 0.5)], { rewrite_unset: true } as Partial<Inbox>);
    draw();
    await screen.findByTestId('card');
    expect(sheetGot.props?.rewriteUnset).toBe(false);
    fireEvent.click(screen.getByRole('button', { name: 'Inbox filters' }));
    await waitFor(() => expect(sheetGot.props?.rewriteUnset).toBe(true));
  });

  it('a next page that failed is not read again by itself: it says so quietly, and Retry reads it', async () => {
    paged = (cursor) => (cursor === 'c1' ? 'fail' : page([item(1, 0.5), item(2, 0.4)], { next_cursor: 'c1' }));
    draw();
    await screen.findByTestId('card');
    const reads = () => vi.mocked(fetch).mock.calls.filter(([u]) => String(u instanceof Request ? u.url : u).includes('cursor=c1')).length;
    expect(await screen.findByText(/Couldn't load more/)).toBeTruthy();
    fireEvent.keyDown(window, { key: 'j' });
    fireEvent.keyDown(window, { key: 'k' });
    expect(reads()).toBe(1);
    paged = (cursor) => (cursor === 'c1' ? page([item(3, 0.3)]) : page([item(1, 0.5), item(2, 0.4)], { next_cursor: 'c1' }));
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await waitFor(() => expect(screen.queryByText(/Couldn't load more/)).toBeNull());
    expect(reads()).toBe(2);
  });

  it('an answer that settles after the person moved on leaves them where they are: no jump back, no Undo pulling them back', async () => {
    answer = page([item(1, 0.5), item(2, 0.4), item(3, 0.3)]);
    draw();
    expect((await screen.findByTestId('card')).textContent).toBe('Thread 1');
    const first = drawnWith.get('Thread 1')!;
    fireEvent.keyDown(window, { key: 'j' });
    fireEvent.keyDown(window, { key: 'j' });
    expect(screen.getByTestId('card').textContent).toBe('Thread 3');
    act(() => first.hold(item(1, 0.5), 'read'));
    expect(screen.getByTestId('card').textContent).toBe('Thread 3');
    act(() => first.release(item(1, 0.5), true));
    expect(screen.getByTestId('card').textContent).toBe('Thread 3');
    // on its own card, it leaves for the next, and Undo opens it again while the person is still there
    fireEvent.keyDown(window, { key: 'k' });
    expect(screen.getByTestId('card').textContent).toBe('Thread 2');
    const second = drawnWith.get('Thread 2')!;
    act(() => second.hold(item(2, 0.4), 'read'));
    expect(screen.getByTestId('card').textContent).toBe('Thread 3');
    act(() => second.release(item(2, 0.4), true));
    expect(screen.getByTestId('card').textContent).toBe('Thread 2');
  });

  it('says the rules are paused when Decide is off, and nothing about sorting', async () => {
    answer = page([item(1, 0.5)], { ranked_by: 'rules_off' });
    draw();
    expect(await screen.findByText(/Your filters are paused/)).toBeTruthy();
    expect(screen.queryByText('Sorting by your rules')).toBeNull();
  });

  it('is one feed: no lanes, no Deck or List, no More; 1 and 2 answer the card on screen and J moves on', async () => {
    answer = page([{ ...item(1, 0.5), sender: 'bot:builder' }, item(2, 0.4)]);
    draw();
    expect((await screen.findByTestId('card')).textContent).toBe('Thread 1');
    for (const name of [/^Tasks/, /^Threads/, /^Mail/, 'List', 'Deck']) expect(screen.queryByRole('button', { name })).toBeNull();
    expect(screen.queryByRole('navigation', { name: 'Lanes' })).toBeNull();
    fireEvent.keyDown(window, { key: '2' });
    expect(chose).toHaveBeenCalledWith('Thread 1', 'Thursday');
    fireEvent.keyDown(window, { key: 'j' });
    expect(screen.getByTestId('card').textContent).toBe('Thread 2');
    const urls = vi.mocked(fetch).mock.calls.map(([u]) => String(u instanceof Request ? u.url : u));
    expect(urls.every((u) => !u.includes('lane='))).toBe(true);
  });

  it('All threads, from the ⋯, lists every thread in the deck’s place; Back to Inbox brings the deck back', async () => {
    answer = page([item(1, 0.5)]);
    draw();
    await screen.findByTestId('card');
    fireEvent.click(screen.getByRole('button', { name: 'More' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: /All threads/ }));
    expect(await screen.findByText('every thread')).toBeTruthy();
    // the deck's keys are off while the list shows: nothing is snoozed or read from under it
    for (const key of ['s', 'e', 'E', '1', 'r']) fireEvent.keyDown(window, { key });
    expect(vi.mocked(fetch).mock.calls.some(([, init]) => (init?.method ?? 'GET') !== 'GET')).toBe(false);
    expect(screen.getByRole('status').textContent).toContain('All threads');
    expect(screen.queryByTestId('card')).toBeNull();
    expect(screen.queryByRole('textbox')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Show all' }));
    expect(await screen.findByTestId('card')).toBeTruthy();
    expect(screen.queryByText('every thread')).toBeNull();
  });

  it('Snoozed, from the ⋯, reads the snoozed section and says so; Hidden’s count is its own, not main’s 99+', async () => {
    answer = page([item(1, 0.5)], { counts: { main: 99, hidden: 40, snoozed: 3, passed: 2, capped: true, lanes: { tasks: 60, threads: 1, mail: 38 } } });
    draw();
    await screen.findByTestId('card');
    fireEvent.click(screen.getByRole('button', { name: 'More' }));
    const hidden = await screen.findByRole('menuitem', { name: /Hidden/ });
    expect(hidden.textContent).toContain('40');
    expect(hidden.textContent).not.toContain('99+');
    fireEvent.click(screen.getByRole('menuitem', { name: /Snoozed/ }));
    await waitFor(() => expect(screen.getByRole('status').textContent).toContain('Snoozed'));
    const urls = vi.mocked(fetch).mock.calls.map(([u]) => String(u instanceof Request ? u.url : u));
    expect(urls.some((u) => u.includes('section=snoozed'))).toBe(true);
  });

  it('opens on what the address names: an old Threads link on All threads, Snoozed, a lane narrowed with the way back', async () => {
    answer = page([item(1, 0.5)]);
    draw({ lane: 'threads' });
    expect(await screen.findByText('every thread')).toBeTruthy();
    cleanup();
    draw({ section: 'snoozed' });
    await screen.findByTestId('card');
    expect(screen.getByRole('status').textContent).toContain('Snoozed');
    cleanup();
    vi.mocked(fetch).mockClear();
    draw({ lane: 'tasks' });
    await screen.findByTestId('card');
    expect(screen.getByRole('status').textContent).toContain('Tasks only');
    const urls = () => vi.mocked(fetch).mock.calls.map(([u]) => String(u instanceof Request ? u.url : u));
    expect(urls().some((u) => u.includes('lane=tasks'))).toBe(true);
    fireEvent.click(screen.getByRole('button', { name: 'Show all' }));
    await waitFor(() => expect(screen.queryByText('Tasks only')).toBeNull());
    expect(urls().some((u) => !u.includes('lane='))).toBe(true);
  });

  it('Sources renders generic provider groups with Switch and Segmented controls while Tico & direct messages stay on', async () => {
    let sources = [
      {
        id: 'email:b1',
        provider: 'email',
        provider_label: 'Email',
        name: 'ana@acme.example',
        detail: '',
        mode: 'all' as 'all' | 'mentions' | 'off',
        modes: ['all', 'off'] as ('all' | 'mentions' | 'off')[],
        status: 'ok' as const,
      },
      {
        id: 'email:b2',
        provider: 'email',
        provider_label: 'Email',
        name: 'legal@acme.example',
        detail: 'Shared inbox',
        mode: 'off' as 'all' | 'mentions' | 'off',
        modes: ['all', 'off'] as ('all' | 'mentions' | 'off')[],
        status: 'ok' as const,
      },
      {
        id: 'slack:th-1',
        provider: 'slack',
        provider_label: 'Slack',
        name: '#concierge-main',
        detail: '',
        mode: 'mentions' as 'all' | 'mentions' | 'off',
        modes: ['mentions', 'all', 'off'] as ('all' | 'mentions' | 'off')[],
        status: 'ok' as const,
      },
    ];
    const puts: unknown[] = [];
    answer = page([item(1, 0.5)]);
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = String(input instanceof Request ? input.url : input);
      const method = (init?.method ?? (input instanceof Request ? input.method : 'GET')).toUpperCase();
      if (url.includes('/api/v2/inbox/sources')) {
        if (method === 'PUT') {
          const body = JSON.parse(String(init?.body ?? '{}')) as { modes?: Record<string, 'mentions' | 'all' | 'off'> };
          puts.push(body);
          sources = sources.map((s) => (body.modes && s.id in body.modes ? { ...s, mode: body.modes[s.id]! } : s));
        }
        return new Response(JSON.stringify({ sources }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      return new Response(JSON.stringify(answer), { status: 200, headers: { 'Content-Type': 'application/json' } });
    });

    draw();
    await screen.findByTestId('card');
    fireEvent.click(screen.getByRole('button', { name: 'Sources' }));
    expect(await screen.findByText(/Tico & direct messages/)).toBeTruthy();
    expect(screen.getByText('Always included')).toBeTruthy();
    // Active sources show immediately; off sources live under inline Add source.
    expect(await screen.findByRole('switch', { name: /ana@acme\.example/ })).toBeTruthy();
    expect(screen.queryByText('legal@acme.example')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Add source' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Add legal@acme.example' }));
    await waitFor(() => expect(puts).toContainEqual({ modes: { 'email:b2': 'all' } }));
    expect(await screen.findByText(/Everything connected is already in your Inbox/)).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Back to sources' }));
    expect(await screen.findByRole('switch', { name: /legal@acme\.example/ })).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Off' }));
    await waitFor(() => expect(puts).toContainEqual({ modes: { 'slack:th-1': 'off' } }));
  });

  it('the keys do nothing to a card out of reach (the page inert under a phone’s card or sheet), and a held key answers once', async () => {
    chose.mockClear();
    answer = page([item(1, 0.5), item(2, 0.4)]);
    draw();
    await screen.findByTestId('card');
    const main = document.querySelector('main.ibx')!;
    main.setAttribute('inert', '');
    fireEvent.keyDown(window, { key: '1' });
    fireEvent.keyDown(window, { key: 'j' });
    expect(chose).not.toHaveBeenCalled();
    expect(screen.getByTestId('card').textContent).toBe('Thread 1');
    main.removeAttribute('inert');
    fireEvent.keyDown(window, { key: '1' });
    fireEvent.keyDown(window, { key: '1', repeat: true });
    expect(chose).toHaveBeenCalledOnce();
  });

  it('a visible toast (.kit-toast[role="dialog"]) never blocks Inbox keyboard shortcuts', async () => {
    chose.mockClear();
    answer = page([item(1, 0.5), item(2, 0.4)]);
    draw();
    await screen.findByTestId('card');
    const toast = document.body.appendChild(document.createElement('div'));
    toast.className = 'toast kit-toast';
    toast.setAttribute('role', 'dialog');
    fireEvent.keyDown(window, { key: '3' });
    expect(chose).toHaveBeenCalledWith('Thread 1', 'Friday');
    fireEvent.keyDown(window, { key: 'j' });
    expect(screen.getByTestId('card').textContent).toBe('Thread 2');
    toast.remove();
  });

  it('places the Rules icon next to Inbox, omits Refresh, and re-sorts to the newly top-ranked card when rules are saved', async () => {
    answer = page([item(1, 0.5), item(2, 0.4)]);
    draw();
    expect((await screen.findByTestId('card')).textContent).toBe('Thread 1');
    expect(screen.queryByRole('button', { name: 'Refresh' })).toBeNull();
    const head = document.querySelector('header.pk-head')!;
    const kids = [...head.children];
    expect(kids[0]?.querySelector('h1')?.textContent).toBe('Inbox');
    expect(kids[1]?.getAttribute('aria-label')).toBe('Inbox filters');

    vi.mocked(fetch).mockClear();
    answer = page([item(2, 0.9), item(1, 0.2)]);
    act(() => sheetGot.props?.onSaved?.());
    await waitFor(() => expect(screen.getByTestId('card').textContent).toBe('Thread 2'));
    const urls = vi.mocked(fetch).mock.calls.map(([u]) => String(u instanceof Request ? u.url : u));
    expect(urls.some((u) => u.includes('refresh=true'))).toBe(true);
  });

  it('opening All threads (?lane=threads) skips inbox list fetches and mail prefetches', async () => {
    const mail: InboxItem = { ...base, item_ref: 'mail:box:m1', lane: 'mail', kind: 'mail', mailbox: 'ana@acme.example', mail_thread_id: 'm1', title: 'Invoice', score: 0.6 };
    answer = page([mail]);
    vi.mocked(fetch).mockClear();
    draw({ lane: 'threads' });
    expect(await screen.findByText('every thread')).toBeTruthy();
    const urls = vi.mocked(fetch).mock.calls.map(([u]) => String(u instanceof Request ? u.url : u));
    expect(urls.some((u) => u.includes('/api/v2/inbox') || u.includes('/api/v2/mail/'))).toBe(false);
  });

  it('resets .ibx-main scrollTop to 0 on card change, freezes deck order across normal rereads, and supports Z undo without repeated E nuking cards', async () => {
    answer = page([item(1, 0.9), item(2, 0.5), item(3, 0.2)]);
    const client = draw();
    expect((await screen.findByTestId('card')).textContent).toBe('Thread 1');
    const scroller = document.querySelector<HTMLElement>('.ibx-main')!;
    expect(scroller.hasAttribute('data-scroll')).toBe(true);
    scroller.scrollTop = 420;
    fireEvent.keyDown(window, { key: 'j' });
    expect(screen.getByTestId('card').textContent).toBe('Thread 2');
    expect(scroller.scrollTop).toBe(0);

    // Background reread returns a reshuffled order while scoring is false: deck order stays frozen until Re-sort, with
    // no line on the page about it.
    answer = page([item(3, 0.95), item(1, 0.5), item(2, 0.1)]);
    await act(() => client.invalidateQueries({ queryKey: ['inbox'] }));
    expect(screen.queryByText(/Order updated/)).toBeNull();
    expect(screen.getByTestId('card').textContent).toBe('Thread 2');
    // J still advances to Thread 3 (the original neighbor), not reshuffled out from under the person.
    fireEvent.keyDown(window, { key: 'j' });
    expect(screen.getByTestId('card').textContent).toBe('Thread 3');
    expect(screen.getByText(/3 of 3/)).toBeTruthy();
    // The Rules sheet's Re-sort adopts the server order while keeping the current card.
    act(() => sheetGot.props?.onResort?.());
    await waitFor(() => expect(screen.getByText(/1 of 3/)).toBeTruthy());
    expect(screen.getByTestId('card').textContent).toBe('Thread 3');

    // Held E (repeat: true) only triages one card; Z undoes it and brings it right back.
    for (const id of ['t1', 't2', 't3'])
      queryClient.setQueryData(timelineKey(id), { pages: [{ messages: [{ id: `m-${id}`, seq: 1, conversation_id: id }] }], pageParams: [null] });
    fireEvent.keyDown(window, { key: 'e' });
    fireEvent.keyDown(window, { key: 'e', repeat: true });
    expect(screen.getByTestId('card').textContent).toBe('Thread 1');
    fireEvent.keyDown(window, { key: 'z' });
    expect(screen.getByTestId('card').textContent).toBe('Thread 3');
  });
});
