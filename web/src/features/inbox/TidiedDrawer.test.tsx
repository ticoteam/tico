import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { queryClient } from '@/data';
import type { InboxTidied } from './queries';
import { TidiedDrawer } from './TidiedDrawer';

/* What the daily Inbox tidy cleared: each item with its reason, and an Undo that clears its mark (PUT
   /api/v2/inbox/marks `clear_state`) and takes it off the list. Fictional items only. */
const json = (body: unknown) => new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });
let sent: { method: string; body: unknown }[] = [];

beforeEach(() => {
  queryClient.clear();
  sent = [];
  const run: InboxTidied = {
    at: '2026-12-19T06:00:00.000000Z',
    items: [
      { item_ref: 'thread:t1', lane: 'threads', title: 'The deploy finished', reason: 'Already past', state: 'done', until: null },
      { item_ref: 'ask:v1:r1', lane: 'tasks', title: 'Vendor contract', reason: 'Resolved elsewhere', state: 'snoozed', until: '2026-12-26T06:00:00.000000Z' },
    ],
  };
  vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
    const url = new URL(String(input instanceof Request ? input.url : input), 'http://x');
    const method = (input instanceof Request ? input.method : init?.method) ?? 'GET';
    if (method !== 'GET') {
      const raw = input instanceof Request ? await input.clone().text() : String(init?.body ?? '');
      sent.push({ method: `${method} ${url.pathname}`, body: raw ? JSON.parse(raw) : null });
      return json({ item_ref: 'thread:t1', lane: 'threads', state: null, until: null, pinned: false, item_version: '3' });
    }
    if (url.pathname === '/api/v2/inbox/tidied') return json(run);
    return json({});
  });
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  queryClient.clear();
});

describe('the Tidied list', () => {
  it('lists each item with its reason, and Undo clears its mark and takes it off', async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <TidiedDrawer open onOpenChange={() => undefined} />
      </QueryClientProvider>,
    );
    expect(await screen.findByText('The deploy finished')).toBeTruthy();
    expect(screen.getByText('Already past')).toBeTruthy();
    expect(screen.getByText('Resolved elsewhere')).toBeTruthy();
    fireEvent.click(screen.getAllByRole('button', { name: 'Undo' })[0]!);
    await waitFor(() => expect(screen.queryByText('The deploy finished')).toBeNull());
    expect(sent).toEqual([{ method: 'PUT /api/v2/inbox/marks', body: { item_ref: 'thread:t1', clear_state: true } }]);
    expect(screen.getByText('Vendor contract')).toBeTruthy();
  });
});
