import { QueryClientProvider } from '@tanstack/react-query';
import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { queryClient } from '@/data';
import { ThreadDock } from './Dock';
import type { AsstThread } from './model';

vi.mock('@tanstack/react-router', async (real) => ({ ...(await real<object>()), useNavigate: () => vi.fn() }));

const thread = (id: string): AsstThread => ({ id, title: `Thread ${id}`, created_at: '2026-12-01T10:00:00Z' }) as AsstThread;
const dock = (list: AsstThread[] | undefined) => (
  <QueryClientProvider client={queryClient}>
    <ThreadDock list={list} shown={null} onOpen={() => {}} />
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
