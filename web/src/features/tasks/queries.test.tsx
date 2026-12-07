import { QueryClientProvider } from '@tanstack/react-query';
import { act, cleanup, renderHook, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { queryClient } from '@/data';
import { keys } from '@/data/keys';
import { useForYouCount } from './needs';
import { createTask, flowCountQuery, flowQuery, listParams, movesThread, pipelineTasksQuery, shelfParams, shelfQuery, useContactNames, useFlowCountRefresh, type TaskItem, type TaskPage } from './queries';

beforeAll(() => {
  queryClient.setDefaultOptions({ queries: { ...queryClient.getDefaultOptions().queries, retry: false } });
});

beforeEach(() => {
  queryClient.clear();
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

const wrapper = ({ children }: { children: ReactNode }) => <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>;

describe('useFlowCountRefresh', () => {
  it('enforces a minimum 1_000 ms floor when snooze_refresh_in_ms <= 0 so it never storms at 0 ms', async () => {
    vi.useFakeTimers({ toFake: ['Date', 'performance', 'setTimeout', 'clearTimeout'] });
    let calls = 0;
    vi.stubGlobal('fetch', async () => {
      calls += 1;
      return Response.json({ actor: 'human:me', count: 1, flow_count: 1, snooze_refresh_in_ms: 0 });
    });

    renderHook(() => useFlowCountRefresh(true), { wrapper });
    await vi.waitFor(() => expect(calls).toBe(1));

    // Advance 999 ms: must NOT have triggered a refetch storm
    await act(() => vi.advanceTimersByTimeAsync(999));
    expect(calls).toBe(1);

    // At 1,000 ms: triggers exactly one refresh
    await act(() => vi.advanceTimersByTimeAsync(1));
    await vi.waitFor(() => expect(calls).toBe(2));

    // Cleanup timer before test exits
    cleanup();
    queryClient.removeQueries({ queryKey: flowCountQuery.queryKey });
  });
});

describe('useContactNames', () => {
  it('keeps existing contact names visible while a background refetch is in flight', async () => {
    let resolveSecond!: (r: Response) => void;
    let calls = 0;
    vi.stubGlobal('fetch', async () => {
      calls += 1;
      if (calls === 1) return Response.json({ names: { 'org/acme': 'Acme Corp' } });
      return new Promise<Response>((res) => {
        resolveSecond = res;
      });
    });

    const pages = [[{ entity_id: 'org/acme' }]];
    const { result } = renderHook(() => useContactNames(pages), { wrapper });
    await waitFor(() => expect(result.current.get('org/acme')).toBe('Acme Corp'));

    // Trigger background refetch (e.g. window focus / invalidation)
    act(() => {
      void queryClient.invalidateQueries({ queryKey: ['contacts', 'names'] });
    });
    await waitFor(() => expect(calls).toBe(2));

    // While the refetch is still pending, Acme Corp must NOT blank out
    expect(result.current.get('org/acme')).toBe('Acme Corp');

    await act(async () => {
      resolveSecond(Response.json({ names: { 'org/acme': 'Acme Corp' } }));
    });
    expect(result.current.get('org/acme')).toBe('Acme Corp');
  });
});

const row = (id: string, stage = 's1') => ({ id, number: 1, title: id, status: 'open', pipeline_id: 'p1', stage_id: stage, owner_id: null, labels: [], turn: null, updated_at: '2026-01-01T00:00:00Z', version: 1 }) as TaskItem;
const json = (body: unknown) => new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });

describe('a list read again (a live change, the person’s own write)', () => {
  it('keeps the rows its More pages added: it reads on until it holds as many as before', async () => {
    const params = shelfParams('p1', 'done', {});
    const urls: string[] = [];
    vi.stubGlobal('fetch', async (url: string) => {
      urls.push(url);
      return json(new URL(url, 'http://x').searchParams.get('after') === 'k2' ? { tasks: [row('t3')], cursor: '9', next_after: null } : { tasks: [row('t1'), row('t2')], cursor: '9', next_after: 'k2' });
    });
    queryClient.setQueryData<TaskPage>(keys.tasks.list(params), { tasks: [row('t1'), row('t2'), row('t3')], cursor: '8', next_after: null });
    const page = await queryClient.fetchQuery({ ...shelfQuery('p1', 'done', {}), staleTime: 0 });
    expect(page.tasks.map((t) => t.id)).toEqual(['t1', 't2', 't3']);
    expect(urls).toHaveLength(2);
  });

  it('reads a board as many rows a stage as its fullest stage held, up to the server’s most', async () => {
    const urls: string[] = [];
    vi.stubGlobal('fetch', async (url: string) => (urls.push(url), json({ tasks: [], cursor: '9', counts: { stage: {} } })));
    const key = keys.tasks.list(listParams('p1', {}));
    const per = () => new URL(urls.at(-1)!, 'http://x').searchParams.get('per_stage_limit');
    queryClient.setQueryData<TaskPage>(key, { tasks: Array.from({ length: 60 }, (_, i) => row(`a${i}`)), cursor: '8' });
    await queryClient.fetchQuery({ ...pipelineTasksQuery('p1', {}), staleTime: 0 });
    expect(per()).toBe('60');
    queryClient.setQueryData<TaskPage>(key, { tasks: Array.from({ length: 300 }, (_, i) => row(`a${i}`)), cursor: '8' });
    await queryClient.fetchQuery({ ...pipelineTasksQuery('p1', {}), staleTime: 0 });
    expect(per()).toBe('200');
  });
});

describe('createTask', () => {
  it('shows the task it made even when a read of the list landed while it was sent and dropped the pending row', async () => {
    const key = keys.tasks.list(listParams('p1', {}));
    let answer!: (r: Response) => void;
    vi.stubGlobal('fetch', (_url: string, init?: RequestInit) => (init?.method === 'POST' ? new Promise<Response>((r) => (answer = r)) : Promise.resolve(json({}))));
    queryClient.setQueryData<TaskPage>(key, { tasks: [row('t1')], cursor: '8' });
    const made = createTask({ title: 'New one', pipeline: 'p1', stage: 's1' }, [key]);
    await waitFor(() => expect(answer).toBeDefined());
    expect(queryClient.getQueryData<TaskPage>(key)?.tasks).toHaveLength(2);
    // the stream's change elsewhere read the list again before the task was made: the pending row is gone
    queryClient.setQueryData<TaskPage>(key, { tasks: [row('t1')], cursor: '9' });
    answer(json({ task: row('t9') }));
    await made;
    expect(queryClient.getQueryData<TaskPage>(key)?.tasks.map((t) => t.id)).toEqual(['t9', 't1']);
  });
});

describe('a thread’s tasks (This thread, the Team column’s lights)', () => {
  it('read again only for a change to one of its tasks, a task the person asked for (a new one from the thread), or a bulk change', () => {
    const held = new Set(['t1']);
    const me = 'human:maya';
    expect(movesThread([{ id: 't1', kind: 'update' }], held, me)).toBe(true);
    expect(movesThread([{ id: 't9', kind: 'create', task: { id: 't9', requester_id: me } }], held, me)).toBe(true);
    expect(movesThread([{ bulk: true }] as never, held, me)).toBe(true);
    // another person's task, or another of the company's, moves nothing here
    expect(movesThread([{ id: 't8', kind: 'update', task: { id: 't8', requester_id: 'human:dana' } }], held, me)).toBe(false);
  });
});

it("the menu count takes For you's own rows only while that list is current: a list left behind never stands over a newer count", async () => {
  const at = Date.now();
  // the list read on Tasks, then left: it held nothing
  queryClient.setQueryData(flowQuery.queryKey, { count: 0, items: [], requests: [] }, { updatedAt: at });
  // a newer count, read after it: two asks came
  queryClient.setQueryData(flowCountQuery.queryKey, { count: 2, wakeAt: null }, { updatedAt: at + 1_000 });
  const { result } = renderHook(() => useForYouCount(false), { wrapper });
  expect(result.current).toBe(2);
  // the list read again, newer than the count: its own rows
  const one = { id: 't1', number: 1, title: 'Ship it', pipeline_id: 'eng', stage_id: 'review', owner_id: null, late: false, stuck: false, since: '2026-11-20T09:00:00Z', entries: [{ id: 'v1:r1', wait: 'r1', line: 'Ship it?' }] };
  act(() => void queryClient.setQueryData(flowQuery.queryKey, { count: 1, items: [one], requests: [] }, { updatedAt: at + 2_000 }));
  await waitFor(() => expect(result.current).toBe(1));
  // marked for a read again that no page makes (nothing draws it): the count stands
  await act(() => queryClient.invalidateQueries({ queryKey: flowQuery.queryKey, exact: true, refetchType: 'none' }));
  await waitFor(() => expect(result.current).toBe(2));
});
