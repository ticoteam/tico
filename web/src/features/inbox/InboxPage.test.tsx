import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRouter, RouterProvider } from '@tanstack/react-router';
import { act, cleanup, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { queryClient } from '@/data';
import { InboxPage } from './InboxPage';
import type { Inbox, InboxItem } from './queries';

/* The Inbox page as Decide's answers land: a read again (the live `inbox` signal) reorders the list, and the card on
   screen stays the one the person was reading; the page says when it is still sorting by their rules, and when their
   rules are paused. The card itself is its own tests' (InboxCard.test.tsx). Fictional people only. */
vi.mock('./InboxCard', () => ({ InboxCard: ({ item }: { item: InboxItem }) => <div data-testid="card">{item.title}</div> }));
vi.mock('./HiddenDrawer', () => ({ HiddenDrawer: () => null }));
vi.mock('./RulesSheet', () => ({ RulesSheet: () => null }));

const base = { created_at: '2026-12-05T10:00:00.000000Z', item_version: '1', pinned: false, section: 'main', line: '' } as const;
const item = (n: number, score: number): InboxItem => ({ ...base, item_ref: `thread:t${n}`, lane: 'threads', kind: 'thread', thread_id: `t${n}`, title: `Thread ${n}`, score });

function page(items: InboxItem[], more: Partial<Inbox> = {}): Inbox {
  return {
    items,
    next_cursor: null,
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
beforeEach(() => {
  queryClient.clear();
  vi.spyOn(globalThis, 'fetch').mockImplementation(async () => new Response(JSON.stringify(answer), { status: 200, headers: { 'Content-Type': 'application/json' } }));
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

  it('says the rules are paused when Decide is off, and nothing about sorting', async () => {
    answer = page([item(1, 0.5)], { ranked_by: 'rules_off' });
    draw();
    expect(await screen.findByText(/Your Rules are paused/)).toBeTruthy();
    expect(screen.queryByText('Sorting by your rules')).toBeNull();
  });
});
