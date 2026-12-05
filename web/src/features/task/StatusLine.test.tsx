import { QueryClientProvider } from '@tanstack/react-query';
import { render } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type { Task } from '@/api/schema';
import { queryClient } from '@/data';
import { StatusLine, TaskStatus } from './StatusLine';

/* A task's own status line (its head, over its chat) marks Needs you as Needs you names the task, from the read the
   shell already holds: no read of its own, and no Dot until there is one. */

const ME = 'human:maya';
const turn = (who: string, state: 'person' | 'bot') => ({ state, who, line: 'Ship it?', requirement_id: null, since: null, until: null, ask: false }) as Task['turn'];
// the agent works on while an OK further down its waits is hers; and her own turn on a task she holds, nothing asked
const AGENTS = { id: 'a3', status_line: 'working', turn: turn('bot:qa', 'bot') } as const;
const HERS = { id: 'a2', status_line: 'needs_you', turn: turn(ME, 'person') } as const;

let reads: string[] = [];
beforeEach(() => {
  reads = [];
  queryClient.clear();
  queryClient.setQueryData(['me'], { id: ME, email: '', role: 'person', slug: null });
  vi.stubGlobal('fetch', async (url: string) => {
    reads.push(String(url));
    return new Response(JSON.stringify({ items: [] }), { status: 200, headers: { 'Content-Type': 'application/json' } });
  });
});
afterEach(() => vi.unstubAllGlobals());

const line = (t: typeof AGENTS | typeof HERS) => {
  const { container, unmount } = render(
    <QueryClientProvider client={queryClient}>
      <TaskStatus t={t} />
    </QueryClientProvider>,
  );
  const el = container.querySelector('.status-line');
  const shown = el ? { state: el.getAttribute('data-state'), dot: !!el.querySelector('.dot.flow') } : null;
  unmount();
  return shown;
};

it('says Needs you, with the Dot, where Needs you names the task, not by its turn', () => {
  queryClient.setQueryData(['flow'], { count: 1, items: [], task_ids: ['a3'] });
  expect(line(AGENTS)).toEqual({ state: 'needs_you', dot: true });
  expect(line(HERS)).toBeNull();
  expect(reads).toEqual([]);
});

it('marks no Dot, and reads nothing, until the app has read Needs you', () => {
  expect(line(AGENTS)).toEqual({ state: 'working', dot: false });
  expect(line(HERS)).toBeNull();
  expect(reads).toEqual([]);
});

it('a limit’s hold reads Paused by a limit, with when it starts again (only if in the future), and offers no Fix: it ends by itself', () => {
  const future = new Date(Date.now() + 3_600_000).toISOString();
  const past = new Date(Date.now() - 3_600_000).toISOString();
  const held = {
    status_line: 'paused',
    turn: { state: 'paused', who: 'bot:qa', line: 'QA is paused by a rate limit: its run starts by itself', requirement_id: null, since: null, until: future, ask: false, href: '#/settings/computers' },
  } as const;
  const { container, unmount } = render(<StatusLine t={held as never} me={ME} />);
  const el = container.querySelector('.status-line');
  expect(el?.textContent).toMatch(/^Paused by a limit, until .+/);
  expect(el?.querySelector('a')).toBeNull();
  unmount();
  const elapsed = { ...held, turn: { ...held.turn, until: past } };
  const { container: cPast, unmount: uPast } = render(<StatusLine t={elapsed as never} me={ME} />);
  expect(cPast.querySelector('.status-line')?.textContent).toBe('Paused by a limit');
  uPast();
  const other = { ...held, turn: { ...held.turn, line: 'QA has no computer', until: null } };
  const { container: c2 } = render(<StatusLine t={other as never} me={ME} />);
  expect(c2.querySelector('.status-line')?.textContent).toBe('Paused · Fix');
});
