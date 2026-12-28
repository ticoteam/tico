import { QueryClient, QueryObserver } from '@tanstack/react-query';
import { expect, it, vi } from 'vitest';
import { doneTasksQuery, paidByQuery } from './queries';

it('refreshes a payer wait once at its advertised reset', async () => {
  vi.useFakeTimers();
  const client = new QueryClient();
  const options = paidByQuery('ops', true);
  const until = new Date(Date.now() + 5_000).toISOString();
  const wait = { subscriptions: {}, last_turn: { payers: [], at: null, waits: [{ reason: 'At limit', until, fixer: 'Owner' }] } };
  client.setQueryData(options.queryKey, wait);
  const read = vi.fn(async () => wait);
  const observer = new QueryObserver(client, { ...options, queryFn: read, refetchOnMount: false });
  const stop = observer.subscribe(() => {});
  try {
    await vi.advanceTimersByTimeAsync(4_999);
    expect(read).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(1);
    expect(read).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(5_000);
    expect(read).toHaveBeenCalledTimes(1);
  } finally {
    stop();
    client.clear();
    vi.useRealTimers();
  }
});

it('reads every page of a teammate\'s list into one list, in order, each task once', async () => {
  const row = (id: string) => ({ id, number: 1, title: id, status: 'done' });
  const pages: Record<string, { tasks: ReturnType<typeof row>[]; next_after: string | null; cursor?: string }> = {
    '': { tasks: [row('t1'), row('t2')], next_after: 'a', cursor: '7' },
    a: { tasks: [row('t2'), row('t3')], next_after: 'b' },
    b: { tasks: [row('t4')], next_after: null },
  };
  const afters: string[] = [];
  vi.stubGlobal('fetch', async (url: string) => {
    const after = new URL(String(url), 'http://x').searchParams.get('after') ?? '';
    afters.push(after);
    return new Response(JSON.stringify(pages[after]), { status: 200, headers: { 'Content-Type': 'application/json' } });
  });
  const client = new QueryClient();
  try {
    const got = await client.fetchQuery(doneTasksQuery('bot:qa', '2026-11-30'));
    expect(got.tasks.map((t) => t.id)).toEqual(['t1', 't2', 't3', 't4']);
    expect(got).toMatchObject({ cursor: '7', next_after: null });
    expect(afters).toEqual(['', 'a', 'b']);
  } finally {
    client.clear();
    vi.unstubAllGlobals();
  }
});
