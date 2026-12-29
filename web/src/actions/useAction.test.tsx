import { createMemoryHistory, createRootRoute, createRouter, RouterProvider } from '@tanstack/react-router';
import { act, render, screen, waitFor } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { z } from 'zod';
import { defineAction } from './types';
import { LAZY } from './registry';
import { useAction } from './run';

describe('useAction lazy chunk retry', () => {
  it('keeps the button pressable when mount-time loadAction fails and retries on click', async () => {
    const file = '/src/features/tasks/actions.ts';
    const orig = LAZY[file]!;
    let attempts = 0;
    const ran = vi.fn();
    LAZY[file] = async () => {
      attempts++;
      if (attempts === 1) throw new Error('Failed to fetch dynamically imported module');
      return {
        editPipeline: defineAction({
          id: 'tasks.editPipeline',
          title: 'Edit pipeline',
          kind: 'view',
          input: z.object({}),
          run: () => {
            ran();
          },
        }),
      };
    };

    try {
      function Btn() {
        const actState = useAction('tasks.editPipeline', {});
        return (
          <button type="button" disabled={actState.disabled} onClick={() => void actState.run({})}>
            Edit
          </button>
        );
      }

      const root = createRootRoute({ component: Btn });
      const router = createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: ['/'] }) });
      render(<RouterProvider router={router} />);

      const btn = await screen.findByRole<HTMLButtonElement>('button', { name: 'Edit' });
      await waitFor(() => expect(attempts).toBe(1));
      await waitFor(() => expect(btn.disabled).toBe(false));

      act(() => btn.click());
      await waitFor(() => expect(attempts).toBe(2));
      await waitFor(() => expect(ran).toHaveBeenCalledTimes(1));
    } finally {
      LAZY[file] = orig;
    }
  });
});
