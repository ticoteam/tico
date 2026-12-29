import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRoute, createRouter, RouterProvider } from '@tanstack/react-router';
import { render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { queryClient } from '@/data';
import { agentsQuery, computersQuery, type AgentRow, type Computer } from '@/features/team/routing';
import type * as Parts from './parts';
import { ComputerList } from './ComputerList';

vi.mock('./parts', async (orig) => {
  const actual = await orig<typeof Parts>();
  return {
    ...actual,
    useAdmin: () => true,
    useAgentFaces: () => [{ id: 'bot:ops', slug: 'ops', name: 'Ops Bot', kind: 'agent' as const, hue: 1 }],
  };
});

const OPS: AgentRow = {
  id: 'ops',
  slug: 'ops',
  display_name: 'Ops Bot',
  model: 'claude-sonnet-4-6',
  machine: { runner_id: 'r-base', label: 'Base' },
};

function renderList(computers: Computer[], roster: AgentRow[], open?: string) {
  queryClient.setQueryData(computersQuery.queryKey, computers);
  queryClient.setQueryData(agentsQuery.queryKey, roster);
  const root = createRootRoute();
  const settings = createRoute({
    getParentRoute: () => root,
    path: '/settings/$section',
    component: () => <ComputerList open={open} />,
  });
  const router = createRouter({
    routeTree: root.addChildren([settings]),
    history: createMemoryHistory({ initialEntries: ['/settings/computers'] }),
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
}

describe('ComputerList overflow visibility', () => {
  beforeEach(() => queryClient.clear());
  afterEach(() => queryClient.clear());

  it('shows no overflow chrome for self-hosted computers without overflow', async () => {
    renderList(
      [{ id: 'r-mac', label: 'Office Mac', online: true, bots: ['ops'], overflow: false }],
      [OPS],
      'computer:r-mac',
    );
    expect((await screen.findAllByText('Your computer')).length).toBeGreaterThan(0);
    expect(screen.queryByText(/Overflow:/)).toBeNull();
    expect(screen.getByRole('button', { name: 'Rename' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Remove' })).toBeTruthy();
  });

  it('labels overflow computers, counts visiting guests, hides Rename, and keeps Restart and Remove', async () => {
    renderList(
      [
        {
          id: 'r-base',
          label: 'Shared Base',
          online: true,
          bots: [],
          overflow: false,
          cloud_machine: { size: 'large', shared: true },
        },
        {
          id: 'r-burst-1',
          label: 'Burst 1',
          online: true,
          bots: ['ops'],
          overflow: true,
          cloud_machine: { size: 'large', shared: false },
        },
        {
          id: 'r-burst-2',
          label: 'Burst 2',
          online: false,
          bots: [],
          overflow: true,
          cloud_machine: { size: 'large', shared: false },
        },
      ],
      [{ ...OPS, machine: { runner_id: 'r-burst-1', label: 'Burst 1' } }],
      'computer:r-burst-1',
    );
    expect(await screen.findByText('Overflow: 1 running (auto)')).toBeTruthy();
    expect(screen.getByText('1 visiting')).toBeTruthy();
    expect(screen.getByText('Visiting agents')).toBeTruthy();
    expect(screen.getByText('Ops Bot')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Restart' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Remove' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Rename' })).toBeNull();
  });
});
