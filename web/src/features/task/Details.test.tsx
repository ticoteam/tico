import '@/actions';
import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRouter, RouterProvider } from '@tanstack/react-router';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
// eslint-disable-next-line no-restricted-imports -- the test lends its router to dispatch, as the shell's ActionsRoot does
import { bind } from '@/actions/bind';
import { queryClient } from '@/data';
import { Toasts } from '@/kit/Toast';
import { removePref, writePref } from '@/prefs';
import { answered, answering, onAnswered, type Answered } from './answered';
import { Details } from './Details';
import type { TaskData } from './queries';

vi.mock('@/tico/dot', () => ({ Dot: () => <span className="dot" />, dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null } }));

beforeAll(() => {
  queryClient.setDefaultOptions({ queries: { ...queryClient.getDefaultOptions().queries, retry: false } });
});

beforeEach(() => {
  queryClient.clear();
  queryClient.setQueryData(['me'], { id: 'human:me', email: '', role: 'person', slug: null });
  queryClient.setQueryData(['directory'], { actors: [], byId: {} });
  queryClient.setQueryData(['flow'], { count: 0, items: [], waits: {} });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

const sampleTask = (extra: Partial<TaskData> = {}): TaskData =>
  ({
    id: 't1',
    number: 12,
    title: 'Ship release',
    status: 'open',
    pipeline_id: 'eng',
    stage_id: 's1',
    stage: { id: 's1', name: 'Doing' },
    owner_id: 'human:me',
    requester_id: 'human:me',
    labels: [],
    due_at: '2026-12-15T00:00:00Z',
    late: false,
    created_at: '2026-11-01T00:00:00Z',
    updated_at: '2026-11-01T00:00:00Z',
    version: 1,
    children: [],
    relations: {},
    inputs: [],
    links: [],
    events: [],
    waits: [],
    to_leave: [],
    acceptance_criteria: [],
    can_comment: true,
    ...extra,
  }) as unknown as TaskData;

function show(task: TaskData) {
  const root = createRootRoute({ component: () => <Details t={task} /> });
  const router = createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: ['/task/12'] }) });
  bind({ router });
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
      <Toasts />
    </QueryClientProvider>,
  );
  return router;
}

describe('Your own name', () => {
  afterEach(() => removePref('my-id.v1'));

  it('says You from the first paint, before the read of who you are lands', async () => {
    vi.stubGlobal('fetch', (url: string) => (String(url).endsWith('/api/v2/me') ? new Promise(() => {}) : Promise.resolve(Response.json(String(url).includes('/files') ? { files: [] } : {}))));
    queryClient.removeQueries({ queryKey: ['me'] });
    const ana = { id: 'human:me', name: 'Ana Rivera', kind: 'person' };
    queryClient.setQueryData(['directory'], { actors: [ana], byId: { 'human:me': ana } });
    writePref('my-id.v1', 'human:me');
    show(sampleTask({ owner_id: 'bot:qa', assignee_id: 'human:me' }));
    expect(await screen.findAllByText('You')).toHaveLength(2);
    expect(screen.queryByText('Ana Rivera')).toBeNull();
  });
});

describe('Details Due date editing', () => {
  it('surfaces errors via toast and keeps the editor open when task.setDue fails', async () => {
    vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
      if (init?.method && init.method !== 'GET') {
        return Response.json({ error: { code: 'forbidden', detail: 'Not allowed' } }, { status: 403 });
      }
      if (String(url).includes('/files')) return Response.json({ files: [] });
      return Response.json({});
    });
    show(sampleTask());

    const dueRow = await screen.findByText('Due');
    const trigger = dueRow.closest('[data-target="task-due:t1"]')!.querySelector('button')!;
    fireEvent.click(trigger);

    const clear = await screen.findByRole('button', { name: 'Clear' });
    fireEvent.click(clear);

    // Must surface the failure in a toast AND keep the editor open (Clear/Cancel still present)
    expect(await screen.findByText('You can’t do that on this task')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Clear' })).toBeTruthy();
  });

  it('guards against concurrent Clear clicks while task.setDue is in flight', async () => {
    let resolveWrite!: (r: Response) => void;
    let writes = 0;
    vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
      if (init?.method && init.method !== 'GET') {
        writes += 1;
        return new Promise<Response>((res) => {
          resolveWrite = res;
        });
      }
      if (String(url).includes('/files')) return Response.json({ files: [] });
      return Response.json({});
    });
    show(sampleTask());

    const dueRow = await screen.findByText('Due');
    fireEvent.click(dueRow.closest('[data-target="task-due:t1"]')!.querySelector('button')!);
    const clear = await screen.findByRole<HTMLButtonElement>('button', { name: 'Clear' });

    fireEvent.click(clear);
    fireEvent.click(clear);
    expect(writes).toBe(1);
    expect(clear.disabled).toBe(true);

    await act(async () => {
      resolveWrite(Response.json({ task: sampleTask({ due_at: null }) }));
    });
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Clear' })).toBeNull());
  });
});

describe('answered bus', () => {
  it('consumes given on answered() so stale state is not replayed, and supports multiple listeners', () => {
    const a: (Answered | null)[] = [];
    const b: (Answered | null)[] = [];
    const offA = onAnswered((v) => a.push(v));
    const offB = onAnswered((v) => b.push(v));
    try {
      answering('t1', null);
      answered();
      answered();
      expect(a).toEqual([{ task: 't1', more: false }, null]);
      expect(b).toEqual([{ task: 't1', more: false }, null]);
    } finally {
      offA();
      offB();
    }
  });
});
