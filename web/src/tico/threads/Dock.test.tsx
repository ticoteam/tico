import { QueryClientProvider } from '@tanstack/react-query';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { queryClient } from '@/data';
import { ThreadDock } from './Dock';
import type { AsstThread } from './model';

vi.mock('@tanstack/react-router', async (real) => ({ ...(await real<object>()), useNavigate: () => vi.fn() }));

const thread = (id: string): AsstThread => ({ id, title: `Thread ${id}`, created_at: '2026-12-01T10:00:00Z' }) as AsstThread;
const dock = (list: AsstThread[] | undefined, shown: string | null = null) => (
  <QueryClientProvider client={queryClient}>
    <ThreadDock list={list} shown={shown} onOpen={() => {}} />
  </QueryClientProvider>
);
const places = (el: HTMLElement) => el.querySelectorAll('.th-scroll .th-row').length;

beforeEach(() => vi.stubGlobal('fetch', async () => new Response('{}', { status: 200, headers: { 'content-type': 'application/json' } })));
afterEach(() => {
  cleanup();
  queryClient.clear();
  localStorage.clear();
  vi.unstubAllGlobals();
});

it("holds the threads' place while they are read, as many rows as last time", () => {
  const first = render(dock([thread('a'), thread('b')]));
  expect(places(first.container)).toBe(2);
  first.unmount();

  // the next load: nothing read yet, and the menu under the threads is already where it will be
  const next = render(dock(undefined));
  expect(places(next.container)).toBe(2);
  expect(screen.queryByText('Thread a')).toBeNull();
  next.rerender(dock([thread('a'), thread('b')]));
  expect(places(next.container)).toBe(2);
  expect(screen.getByText('Thread a')).toBeTruthy();
});

it('gives the place back when there are no threads', () => {
  render(dock([thread('a')])).unmount();
  const none = render(dock([]));
  expect(places(none.container)).toBe(0);
  none.unmount();
  expect(places(render(dock(undefined)).container)).toBe(0);
});

it('archives the open thread by its keys, but not from behind an open dialog', async () => {
  const sent: string[] = [];
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    if (init?.method && init.method !== 'GET') sent.push(String(url));
    return Response.json({});
  });
  render(dock([thread('a')], 'a'));
  const keys = () => fireEvent.keyDown(document.body, { key: 'S', metaKey: true, shiftKey: true });
  const dialog = document.body.appendChild(Object.assign(document.createElement('div'), { role: 'dialog' }));
  keys();
  expect(screen.getByRole('button', { name: 'Archive Thread a' }).hasAttribute('disabled')).toBe(false);
  dialog.remove();
  keys();
  await waitFor(() => expect(sent).toHaveLength(1));
});
