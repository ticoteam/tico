import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRouter, RouterProvider } from '@tanstack/react-router';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import type * as Power from './power';
import { TicoSheet } from './TicoSheet';

let broken = true;
vi.mock('./power', async (original) => {
  const real = await original<typeof Power>();
  return {
    ...real,
    useTicoPower: () => {
      if (broken) throw new Error('a message that cannot draw');
      return real.useTicoPower();
    },
  };
});

afterEach(cleanup);

it('keeps a render failure inside Tico\'s sheet: the page beside it stays, and Try again draws the sheet afresh', async () => {
  vi.spyOn(console, 'error').mockImplementation(() => {});
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  client.setQueryData(['me'], { id: 'human:ana', email: '', role: 'person', slug: null });
  const tree = () => (
    <>
      <main>the page</main>
      <TicoSheet />
    </>
  );
  const router = createRouter({ routeTree: createRootRoute({ component: tree }), history: createMemoryHistory({ initialEntries: ['/'] }) });
  const { container } = render(
    <QueryClientProvider client={client}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  expect(await screen.findByText('Could not load Tico')).toBeTruthy();
  expect(screen.getByText('the page')).toBeTruthy();
  // still Tico's sheet, with its head (and its fold), the failure in place of the chat
  expect(container.querySelector('aside[aria-label="Tico"] .tico-head')).toBeTruthy();

  broken = false;
  fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
  await vi.waitFor(() => expect(screen.queryByText('Could not load Tico')).toBeNull());
  expect(container.querySelector('.tico-head')).toBeTruthy();
  expect(screen.getByText('the page')).toBeTruthy();
});
