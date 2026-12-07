import { createMemoryHistory, createRootRoute, createRouter, RouterProvider } from '@tanstack/react-router';
import { act, render, screen, waitFor } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { openSearch, searchState } from '@/search/state';
import { ActionsRoot } from './ActionsRoot';

// the palette's chunk is gone (a release replaced it): its import fails
vi.mock('@/search/SearchDialog', () => {
  throw new Error('Failed to fetch dynamically imported module');
});
vi.mock('@/live', async (real) => ({ ...(await real<object>()), onTopic: vi.fn(() => () => {}) }));

/* The palette loads the first time search opens. When it cannot, search closes and the cursor goes back to what held
   it, rather than staying in the hidden catcher with nothing drawn. */
describe('search that cannot load', () => {
  it('closes, notifies the shell, and gives the cursor back to the button that opened it', async () => {
    const onSearchLoadError = vi.fn();
    const root = createRootRoute({
      component: () => (
        <>
          <button type="button">Search</button>
          <ActionsRoot dot={() => null} fold={() => {}} onSearchLoadError={onSearchLoadError} />
        </>
      ),
    });
    const router = createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: ['/tasks'] }) });
    render(<RouterProvider router={router} />);
    const button = await screen.findByRole('button', { name: 'Search' });
    button.focus();
    act(() => openSearch());
    expect(searchState().open).toBe(true);
    await waitFor(() => expect(searchState().open).toBe(false));
    expect(document.activeElement).toBe(button);
    expect(onSearchLoadError).toHaveBeenCalledTimes(1);
  });
});
