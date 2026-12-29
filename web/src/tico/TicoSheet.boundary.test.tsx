import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRouter, RouterProvider } from '@tanstack/react-router';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { configQuery } from '@/data';
import type * as Power from './power';
import { setOpenNow } from './threads/state';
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

let chunkGone = true;
vi.mock('@/features/start/exports', () => ({
  get SetupChat() {
    if (chunkGone) throw new Error('Failed to fetch dynamically imported module');
    return () => <p>the setup</p>;
  },
}));

beforeEach(() => {
  vi.spyOn(console, 'error').mockImplementation(() => {});
});
afterEach(() => {
  cleanup();
  setOpenNow(null);
});

function show(role = 'person', setup = false) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  client.setQueryData(['me'], { id: 'human:ana', email: '', role, slug: null });
  if (setup) client.setQueryData(configQuery.queryKey, { onboarding_needed: true } as never);
  const tree = () => (
    <>
      <main>the page</main>
      <TicoSheet />
    </>
  );
  const router = createRouter({ routeTree: createRootRoute({ component: tree }), history: createMemoryHistory({ initialEntries: ['/'] }) });
  return render(
    <QueryClientProvider client={client}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
}

it('keeps a render failure inside Tico\'s sheet: the page beside it stays, and Try again draws the sheet afresh', async () => {
  broken = true;
  const { container } = show();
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

it('another thread picked draws the sheet afresh, and one that broke offers the way back to Main', async () => {
  broken = true;
  setOpenNow('th2');
  show();
  expect(await screen.findByText('Could not load Tico')).toBeTruthy();
  broken = false;
  fireEvent.click(screen.getByRole('button', { name: 'Open Main' }));
  await vi.waitFor(() => expect(screen.queryByText('Could not load Tico')).toBeNull());
});

it('Try again loads code that did not load the first time', async () => {
  broken = false;
  show('owner', true);
  expect(await screen.findByText('Could not load Tico')).toBeTruthy();
  chunkGone = false;
  fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
  expect(await screen.findByText('the setup')).toBeTruthy();
});
