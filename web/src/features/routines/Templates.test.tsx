import { QueryClientProvider } from '@tanstack/react-query';
import { render, screen } from '@testing-library/react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { queryClient } from '@/data';
import { filledQuery, templatesQuery } from './queries';
import { ApplyTemplate } from './Templates';
import type { Routine } from './types';

beforeAll(() => {
  queryClient.setDefaultOptions({ queries: { ...queryClient.getDefaultOptions().queries, retry: false } });
});

beforeEach(() => {
  queryClient.clear();
  queryClient.setQueryData(['directory'], { actors: [], byId: {} });
});

afterEach(() => vi.unstubAllGlobals());

describe('ApplyTemplate', () => {
  it('surfaces applyFlow refusal message instead of crashing React render', async () => {
    const routine = {
      id: 'r1',
      name: 'Support inbox',
      enabled: true,
      can_edit: true,
      owner_id: 'group:g1',
      trigger: { type: 'message', inbox: 'support' },
      steps: [{ id: 's1', type: 'llm', prompt: 'x'.repeat(8001) }],
    } as unknown as Routine;

    const filled = {
      destinations: [
        { id: 'd1', name: 'Urgent', then: [] },
        { id: 'd2', name: 'Later', then: [] },
      ],
      steps: [
        { id: 'sd', type: 'decide', out: 'd1', questions: { to: { type: 'choice', instructions: 'Sort', criteria: { d1: 'Urgent', d2: 'Later' } } } },
        {
          id: 'sf',
          type: 'filter',
          rules: [
            { when: [{ field: 'd1.to', op: 'is', value: 'd1' }], match: 'all', then: [], to: 'd1', next: 'end' },
            { when: [{ field: 'd1.to', op: 'is', value: 'd2' }], match: 'all', then: [], to: 'd2', next: 'end' },
            { when: [], match: 'all', then: [], to: 'd2', next: 'end' },
          ],
        },
      ],
    };

    queryClient.setQueryData(templatesQuery.queryKey, [{ id: 't1', name: 'Triage', destinations: ['Urgent', 'Later'] }] as never);
    queryClient.setQueryData(filledQuery('t1', 'group:g1', 'support').queryKey, filled as never);

    render(
      <QueryClientProvider client={queryClient}>
        <ApplyTemplate routine={routine} onClose={() => {}} />
      </QueryClientProvider>,
    );

    expect(await screen.findByText(/over 8,000 characters/i)).toBeTruthy();
    const apply = screen.getByRole('button', { name: 'Apply' });
    expect(apply.hasAttribute('disabled')).toBe(true);
  });
});
