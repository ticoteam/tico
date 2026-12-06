import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRouter, RouterProvider } from '@tanstack/react-router';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { queryClient } from '@/data';
import { ThreadDock } from './Dock';
import type { AsstThread } from './model';
import { asstSnoozedKey, asstThreadsKey, keysFor } from './queries';
import { openNow, setOpenNow } from './state';
import { ThreadMenu } from './ThreadMenu';

// Snooze from a thread's menu (never Main's), the dock's Snoozed fold while any is snoozed, and Unsnooze from it. A
// message in a snoozed thread reads both lists again: it is back in the open one.

vi.mock('@/tico/dot', () => ({ Dot: () => null, dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null } }));
vi.mock('@/kit/Toast', () => ({ toast: () => {} }));

const MAIN: AsstThread = { id: 'main', title: 'Main', main: true };
const HIRING: AsstThread = { id: 'h', title: 'Hiring' };
let snoozed: AsstThread[] = [];
let sent: { url: string; body: unknown }[] = [];

beforeEach(() => {
  snoozed = [];
  sent = [];
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    const u = String(url);
    const json = (data: unknown) => new Response(JSON.stringify(data), { status: 200, headers: { 'Content-Type': 'application/json' } });
    if (init?.method === 'POST') {
      const body = JSON.parse(String(init.body)) as { until: string | null };
      sent.push({ url: u, body });
      return json({ id: 'h', snoozed_until: body.until });
    }
    if (u.includes('/api/v2/assistant/threads?snoozed=1')) return json({ threads: snoozed, next_cursor: null });
    if (u.includes('/api/v2/assistant/threads?')) return json({ threads: [MAIN, HIRING], next_cursor: null });
    return json({});
  });
});
afterEach(() => {
  queryClient.clear();
  vi.unstubAllGlobals();
  setOpenNow(null);
});

function draw(node: () => React.ReactNode) {
  const root = createRootRoute({ component: node });
  const router = createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: ['/'] }) });
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
}

it('a side thread’s menu snoozes it till a time picked; Main has no menu', async () => {
  queryClient.setQueryData(asstThreadsKey(false), [MAIN, HIRING]);
  queryClient.setQueryData(asstSnoozedKey, []);
  render(
    <>
      <ThreadMenu t={HIRING}>
        <div>Hiring row</div>
      </ThreadMenu>
      <ThreadMenu t={MAIN}>
        <div>Main row</div>
      </ThreadMenu>
    </>,
  );
  act(() => {
    fireEvent.contextMenu(screen.getByText('Main row'));
  });
  expect(screen.queryByRole('menu')).toBeNull();
  act(() => {
    fireEvent.contextMenu(screen.getByText('Hiring row'));
  });
  fireEvent.click(await screen.findByRole('menuitem', { name: 'Snooze' }));
  fireEvent.click(await screen.findByRole('menuitem', { name: 'Tomorrow morning' }));
  await waitFor(() => expect(sent).toHaveLength(1));
  expect(sent[0]!.url).toContain('/api/v2/assistant/threads/h/snooze');
  const until = new Date((sent[0]!.body as { until: string }).until);
  expect([until.getHours(), until.getMinutes()]).toEqual([9, 0]);
  await waitFor(() => expect(queryClient.getQueryData<AsstThread[]>(asstThreadsKey(false))?.map((t) => t.id)).toEqual(['main']));
});

it('the dock shows Snoozed only while a thread is, and a pick there brings it back and opens it', async () => {
  draw(() => <ThreadDock list={[MAIN]} shown={null} onOpen={() => {}} />);
  await waitFor(() => expect(queryClient.getQueryData(asstSnoozedKey)).toEqual([]));
  expect(screen.queryByRole('button', { name: 'Snoozed' })).toBeNull();
  snoozed = [{ ...HIRING, snoozed_until: '2099-01-05T17:00:00.000Z' }];
  await act(() => queryClient.invalidateQueries({ queryKey: asstSnoozedKey }));
  fireEvent.click(await screen.findByRole('button', { name: 'Snoozed' }));
  fireEvent.click(await screen.findByRole('menuitem', { name: /Hiring/ }));
  await waitFor(() => expect(sent).toHaveLength(1));
  expect(sent[0]).toEqual({ url: expect.stringContaining('/api/v2/assistant/threads/h/snooze'), body: { until: null } });
  await waitFor(() => expect(openNow()).toBe('h'));
});

it('a message in a snoozed thread reads the open list and the snoozed one again', () => {
  queryClient.setQueryData(asstThreadsKey(false), [MAIN]);
  queryClient.setQueryData(asstSnoozedKey, [HIRING]);
  expect(keysFor({ thread_id: 'h', kind: 'activity' })).toEqual([asstThreadsKey(false), asstSnoozedKey]);
  expect(keysFor({ thread_id: 'h', kind: 'archived' })).toEqual([asstThreadsKey(false), asstThreadsKey(true), asstSnoozedKey]);
});
