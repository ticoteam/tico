import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRouter, RouterProvider } from '@tanstack/react-router';
import { fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { queryClient } from '@/data';
import { DuePanel } from './DuePanel';
import { orgRulesQuery } from './queries';
import type { DueDetail } from './types';
import { dueOneQuery } from './queries';

beforeAll(() => {
  queryClient.setDefaultOptions({ queries: { ...queryClient.getDefaultOptions().queries, retry: false } });
});

beforeEach(() => {
  queryClient.clear();
  queryClient.setQueryData(['me'], { id: 'human:me', email: 'me@example.test', role: 'owner', slug: null });
  queryClient.setQueryData(['directory'], {
    actors: [{ id: 'human:me', kind: 'person', name: 'Me' }],
    byId: { 'human:me': { id: 'human:me', kind: 'person', name: 'Me' } },
  });
});

afterEach(() => vi.unstubAllGlobals());

function show(id: string) {
  const root = createRootRoute({ component: () => <DuePanel id={id} onClose={() => {}} /> });
  const router = createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: ['/'] }) });
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
}

describe('DuePanel', () => {
  it('treats blank Days before input as invalid instead of 0', async () => {
    const due = {
      id: 'due1',
      rule: { id: 'rule1', text: 'File quarterly taxes' },
      due_on: '2026-12-31',
      repeats: 'quarterly',
      owner: 'human:me',
      task_days: 14,
      status: 'upcoming',
      can_edit: true,
      can_satisfy: false,
    } as unknown as DueDetail;

    queryClient.setQueryData(dueOneQuery('due1').queryKey, due);
    queryClient.setQueryData(orgRulesQuery('active').queryKey, []);

    show('due1');
    fireEvent.click(await screen.findByRole('button', { name: 'Edit' }));

    const daysInput = await screen.findByLabelText('Days before');
    const saveBtn = screen.getByRole('button', { name: 'Save' });
    expect(saveBtn.hasAttribute('disabled')).toBe(false);

    fireEvent.change(daysInput, { target: { value: '' } });

    expect(screen.getByText('A whole number up to 366')).toBeTruthy();
    expect(saveBtn.hasAttribute('disabled')).toBe(true);
  });
});
