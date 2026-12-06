import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRouter, RouterProvider } from '@tanstack/react-router';
import { act, cleanup, fireEvent, render, renderHook, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { queryClient } from '@/data';
import { useInboxAsker } from './asker';
import { InboxPage } from './InboxPage';
import type { Inbox, InboxItem } from './queries';

/* The Inbox page as Decide's answers land: a read again (the live `inbox` signal) reorders the list, and the card on
   screen stays the one the person was reading, past the pages loaded too; a page read after the order moved starts
   the list again (`reset`) with no card twice; the page says when it is still sorting by their rules, and when their
   rules are paused. The card itself is its own tests' (InboxCard.test.tsx). Fictional people only. */
const chose = vi.hoisted(() => vi.fn());
vi.mock('./InboxCard', () => ({
  InboxCard: ({ item }: { item: InboxItem }) => (
    <article className="ibx-card">
      <div data-testid="card">{item.title}</div>
      {['Tuesday', 'Thursday'].map((c) => (
        <button key={c} type="button" className="askcard-choice" onClick={() => chose(item.title, c)}>
          {c}
        </button>
      ))}
    </article>
  ),
}));
vi.mock('./HiddenDrawer', () => ({ HiddenDrawer: () => null }));
vi.mock('./RulesSheet', () => ({ RulesSheet: () => null }));

const base = { created_at: '2026-12-05T10:00:00.000000Z', item_version: '1', pinned: false, section: 'main', line: '' } as const;
const item = (n: number, score: number): InboxItem => ({ ...base, item_ref: `thread:t${n}`, lane: 'threads', kind: 'thread', thread_id: `t${n}`, title: `Thread ${n}`, score });

function page(items: InboxItem[], more: Partial<Inbox> = {}): Inbox {
  return {
    items,
    next_cursor: null,
    reset: false,
    section: 'main',
    lane: 'all',
    counts: { main: items.length, hidden: 0, snoozed: 0, capped: false, lanes: { tasks: 0, threads: items.length, mail: 0 } },
    mail_status: 'unconfigured',
    partial_coverage: false,
    ranked_by: 'rules',
    scoring: false,
    rules: 'Hide newsletters.',
    previous_rules: null,
    can_revert: false,
    ...more,
  };
}

let answer: Inbox = page([]);
/** The answer to a read with `cursor`, when one is set; `answer` otherwise. */
let paged: ((cursor: string | null) => Inbox) | null = null;
beforeEach(() => {
  queryClient.clear();
  paged = null;
  vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
    const cursor = new URL(String(input instanceof Request ? input.url : input), 'http://x').searchParams.get('cursor');
    const body = paged ? paged(cursor) : answer;
    return new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });
  });
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  queryClient.clear();
});

function draw() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const root = createRootRoute({ component: InboxPage });
  const router = createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: ['/inbox'] }) });
  render(
    <QueryClientProvider client={client}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  return client;
}

describe('the Inbox page', () => {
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

  it('keeps the card on screen when the order moves it past the pages loaded, and starts the list again on a reset', async () => {
    // Two pages: Thread 1 and 2, then Thread 3. The person reads Thread 3.
    paged = (cursor) => (cursor === 'c1' ? page([item(3, 0.3)]) : page([item(1, 0.5), item(2, 0.4)], { next_cursor: 'c1' }));
    const client = draw();
    await screen.findByTestId('card');
    fireEvent.click(screen.getByRole('button', { name: 'More' }));
    await waitFor(() => expect(screen.queryByRole('button', { name: 'More' })).toBeNull());
    fireEvent.keyDown(window, { key: 'j' });
    fireEvent.keyDown(window, { key: 'j' });
    expect(screen.getByTestId('card').textContent).toBe('Thread 3');
    // Answers landed between the two reads of the refetch: the second page is the first again (reset), Thread 3 now
    // past it.
    paged = (cursor) =>
      cursor ? page([item(4, 0.9), item(1, 0.5)], { reset: true, next_cursor: 'c3' }) : page([item(1, 0.5), item(2, 0.4)], { next_cursor: 'c2' });
    await act(() => client.invalidateQueries({ queryKey: ['inbox'] }));
    await waitFor(() => expect(client.getQueryData<{ pages: Inbox[] }>(['inbox', 'list', 'all', 'main'])?.pages).toHaveLength(1));
    expect(screen.getByTestId('card').textContent).toBe('Thread 3');
    // The whole list read without it: it left, and the card in its place shows.
    paged = () => page([item(4, 0.9), item(1, 0.5)]);
    await act(() => client.invalidateQueries({ queryKey: ['inbox'] }));
    await waitFor(() => expect(screen.getByTestId('card').textContent).not.toBe('Thread 3'));
  });

  it('says the rules are paused when Decide is off, and nothing about sorting', async () => {
    answer = page([item(1, 0.5)], { ranked_by: 'rules_off' });
    draw();
    expect(await screen.findByText(/Your Rules are paused/)).toBeTruthy();
    expect(screen.queryByText('Sorting by your rules')).toBeNull();
  });

  it('reads a lane from its pill, answers the card on screen with 1 and 2, and names its asker for the Team column', async () => {
    answer = page([{ ...item(1, 0.5), sender: 'bot:builder' }, item(2, 0.4)]);
    draw();
    expect((await screen.findByTestId('card')).textContent).toBe('Thread 1');
    expect(renderHook(() => useInboxAsker()).result.current).toBe('bot:builder');
    fireEvent.keyDown(window, { key: '2' });
    expect(chose).toHaveBeenCalledWith('Thread 1', 'Thursday');
    fireEvent.keyDown(window, { key: 'j' });
    expect(screen.getByTestId('card').textContent).toBe('Thread 2');
    const threads = screen.getByRole('button', { name: /^Threads/ });
    expect(threads.getAttribute('aria-pressed')).toBe('false');
    fireEvent.click(threads);
    expect(threads.getAttribute('aria-pressed')).toBe('true');
    await waitFor(() => expect(vi.mocked(fetch).mock.calls.some(([u]) => String(u instanceof Request ? u.url : u).includes('lane=threads'))).toBe(true));
    cleanup();
    expect(renderHook(() => useInboxAsker()).result.current).toBeNull();
  });

  it('opens as the deck; List is one click away, and a row opens the deck on it', async () => {
    localStorage.clear();
    answer = page([item(1, 0.5), item(2, 0.4)]);
    draw();
    expect((await screen.findByTestId('card')).textContent).toBe('Thread 1');
    fireEvent.click(screen.getByRole('button', { name: 'List' }));
    expect(screen.queryByTestId('card')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: /Thread 2/ }));
    expect(screen.getByTestId('card').textContent).toBe('Thread 2');
    localStorage.clear();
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

  it('the pills count every lane though one lane is read; the deck counts the lane read', async () => {
    const lanes = { tasks: 4, threads: 2, mail: 0 };
    vi.mocked(fetch).mockImplementation(async (input) => {
      const lane = new URL(String(input instanceof Request ? input.url : input), 'http://x').searchParams.get('lane');
      const body =
        lane === 'threads'
          ? page([item(1, 0.5), item(2, 0.4)], { lane: 'threads', counts: { main: 2, hidden: 0, snoozed: 0, capped: false, lanes: { tasks: 0, threads: 2, mail: 0 } } })
          : page([item(1, 0.5), item(2, 0.4)], { counts: { main: 6, hidden: 0, snoozed: 0, capped: false, lanes } });
      return new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });
    });
    draw();
    await screen.findByTestId('card');
    fireEvent.click(screen.getByRole('button', { name: /^Threads/ }));
    await waitFor(() => expect(screen.getByRole('button', { name: /^Threads/ }).getAttribute('aria-pressed')).toBe('true'));
    await waitFor(() => expect(screen.getByRole('button', { name: /^All/ }).textContent).toContain('6'));
    expect(screen.getByRole('button', { name: /^Tasks/ }).textContent).toContain('4');
  });

  it('counts read from every lane (Hidden, the other pills) say 99+ as that read is capped, though the lane read is not', async () => {
    vi.mocked(fetch).mockImplementation(async (input) => {
      const lane = new URL(String(input instanceof Request ? input.url : input), 'http://x').searchParams.get('lane');
      const body =
        lane === 'threads'
          ? page([item(1, 0.5)], { lane: 'threads', counts: { main: 1, hidden: 0, snoozed: 0, capped: false, lanes: { tasks: 0, threads: 1, mail: 0 } } })
          : page([item(1, 0.5)], { counts: { main: 99, hidden: 40, snoozed: 0, capped: true, lanes: { tasks: 60, threads: 1, mail: 38 } } });
      return new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });
    });
    draw();
    await screen.findByTestId('card');
    fireEvent.click(screen.getByRole('button', { name: /^Threads/ }));
    await waitFor(() => expect(screen.getByRole('button', { name: /^Threads/ }).getAttribute('aria-pressed')).toBe('true'));
    await waitFor(() => expect(screen.getByRole('button', { name: /^Hidden/ }).textContent).toBe('Hidden 99+'));
    expect(screen.getByRole('button', { name: /^Tasks/ }).querySelector('.count')?.getAttribute('aria-label')).toBe('99+');
  });
});
