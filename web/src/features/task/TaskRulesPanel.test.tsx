import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRouter, RouterProvider } from '@tanstack/react-router';
import { fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { queryClient } from '@/data';
import { MoreMenu } from './Head';
import type { TaskData } from './queries';

vi.mock('@/tico/dot', () => ({ Dot: () => <span className="dot" />, dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null } }));

beforeAll(() => queryClient.setDefaultOptions({ queries: { ...queryClient.getDefaultOptions().queries, retry: false } }));

const TASK = {
  id: 't418',
  number: 418,
  title: 'Fix payment webhook retry',
  status: 'open',
  pipeline_id: 'eng',
  stage_id: 'review',
  owner_id: 'bot:rev',
  requester_id: 'human:maya',
  mover: true,
} as unknown as TaskData;

beforeEach(() => {
  queryClient.clear();
  queryClient.setQueryData(['me'], { id: 'human:maya', email: '', role: 'person', slug: null });
  queryClient.setQueryData(['directory'], { actors: [], byId: {} });
  queryClient.setQueryData(['pipelines'], [{ id: 'eng', name: 'Engineering', stages: [{ id: 'review', name: 'Review' }] }]);
});
afterEach(() => vi.unstubAllGlobals());

function show() {
  const root = createRootRoute({ component: () => <MoreMenu t={TASK} /> });
  const router = createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: ['/task/418'] }) });
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  return router;
}

describe('Task ⋯ → Rules on this task', () => {
  it('opens a read-only SidePanel listing all applying rules narrowest-first with Edit where it lives links', async () => {
    vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
      const method = init?.method ?? 'GET';
      const u = String(url);
      if (method === 'GET' && u.includes('/api/v2/monitors?on=task%3At418')) {
        return new Response(
          JSON.stringify({
            on: 'task:t418',
            truncated: false,
            groups: [
              {
                level: 'stage',
                monitors: [
                  {
                    id: 'sr_skip',
                    name: 'Skip tiny fixes',
                    status: 'active',
                    revision: 1,
                    pipeline_id: 'eng',
                    stages: ['review'],
                    event: 'on_enter',
                    ask: 'Docs only change?',
                    do: 'move_forward',
                    cost: 'decision_model',
                    on_kind: 'stage',
                    can_edit: true,
                  },
                  {
                    id: 'req:r1',
                    name: 'Ready to leave when…',
                    status: 'active',
                    revision: 1,
                    pipeline_id: 'eng',
                    stages: ['review'],
                    event: 'to_leave',
                    ask: 'Tests pass on CI',
                    do: 'move_forward',
                    cost: 'decision_model',
                    on_kind: 'stage',
                    can_edit: false,
                  },
                  {
                    id: 'sr_stage',
                    name: 'Review watch',
                    status: 'active',
                    revision: 1,
                    pipeline_id: 'eng',
                    stages: ['review'],
                    timer: { kind: 'quiet', hours: 4 },
                    ask: 'Is the PR waiting on a reviewer?',
                    do: 'wake_owner',
                    cost: 'decision_model',
                    on_kind: 'stage',
                    can_edit: true,
                  },
                ],
              },
              {
                level: 'pipeline',
                monitors: [
                  {
                    id: 'sr_pipe',
                    name: 'Stuck check',
                    status: 'active',
                    revision: 2,
                    pipeline_id: 'eng',
                    timer: { kind: 'quiet', hours: 2 },
                    ask: '',
                    do: 'tell_manager',
                    cost: 'free',
                    on_kind: 'pipeline',
                    can_edit: true,
                  },
                ],
              },
              {
                level: 'company',
                monitors: [
                  {
                    id: 'org:o1',
                    name: 'Never merge on red',
                    status: 'active',
                    revision: 1,
                    event: 'Before sending or acting',
                    ask: 'Never merge on red',
                    do: 'block',
                    cost: 'decision_model',
                    on_kind: 'company',
                    can_edit: false,
                  },
                ],
              },
              {
                level: 'floor',
                monitors: [
                  {
                    id: 'floor:quiet-72h',
                    name: '72h Quiet floor',
                    status: 'active',
                    revision: 1,
                    timer: { kind: 'quiet', hours: 72 },
                    ask: '',
                    do: 'ask_person',
                    builtin: true,
                    cost: 'free',
                    on_kind: 'floor',
                    can_edit: false,
                  },
                ],
              },
            ],
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      return new Response(JSON.stringify({}), { status: 200, headers: { 'Content-Type': 'application/json' } });
    });

    show();
    fireEvent.click(await screen.findByRole('button', { name: 'More' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Rules on this task' }));

    const panel = await screen.findByRole('complementary', { name: 'Rules on #418' });
    expect(within(panel).getByText('Read only. Edit each rule where it lives.')).toBeTruthy();
    expect(within(panel).queryByRole('button', { name: 'Add' })).toBeNull();
    expect(within(panel).queryByRole('button', { name: 'Save' })).toBeNull();

    expect(await within(panel).findByText('Stage')).toBeTruthy();
    expect(within(panel).getByText('On enter → Skip')).toBeTruthy();
    expect(within(panel).getByText('To leave → Move forward')).toBeTruthy();
    expect(within(panel).getByText('After 4 h quiet → Wake owner')).toBeTruthy();
    expect(within(panel).getByText('Pipeline')).toBeTruthy();
    expect(within(panel).getByText('After 2 h quiet → Wake manager')).toBeTruthy();
    expect(within(panel).getByText('Company')).toBeTruthy();
    expect(within(panel).getByText('Before sending or acting → Block')).toBeTruthy();
    expect(within(panel).getByText('Floor')).toBeTruthy();
    expect(within(panel).getByText('3 days quiet → Ask a person')).toBeTruthy();

    const links = within(panel).getAllByRole('link', { name: 'Edit where it lives' }).map((a) => a.getAttribute('href'));
    expect(links).toContain('/tasks/eng?panel=stage%3Areview');
    expect(links).toContain('/tasks/eng?panel=pipeline');
    expect(links).toContain('/company/rules?panel=org%3Ao1');
    expect(within(panel).getByText('Built in')).toBeTruthy();
  });
});
