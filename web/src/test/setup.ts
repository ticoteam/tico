import { cleanup, configure } from '@testing-library/react';
import type { QueryClient } from '@tanstack/react-query';
import { afterAll, afterEach, beforeAll, beforeEach, vi } from 'vitest';

// findBy/waitFor wait up to 4s: a whole-suite run on a busy machine can take over the default 1s to draw a lazy page.
// Nothing waits that long when the code is right; it only stops false failures under load. It stays under vitest's 5s
// test timeout so a wait that never comes true fails with its own message and the page it saw. At 5s the test timeout
// won the race and a real bug read as a flaky "Test timed out in 5000ms" (root.test.tsx's failed read by priority, #5170).
configure({ asyncUtilTimeout: 4000 });

/* jsdom has no scrolling: the router's scroll restoration calls window.scrollTo on each navigation, and jsdom's
   "Not implemented" line for each call filled the test output. */
window.scrollTo = () => {};

// A laptop's window. At jsdom's own 1024 sheets tuck to their edges (shell/layout.ts, Layers), out of reach of a test
// that reads them; a test that wants another width resizes.
beforeEach(() => {
  Object.defineProperty(window, 'innerWidth', { value: 1440, configurable: true });
});

/* Each file reads with the app's shared client (data/query-client.ts), never trying a failed read or write again: a
   test that serves a failure sees it at once. It is imported here, after the file's vi.mock calls, so a file that mocks
   what the client imports still gets its mock. Each test then starts with nothing read and no stubbed globals. */
let shared: QueryClient | undefined;
beforeAll(async () => {
  ({ queryClient: shared } = await import('@/data/query-client'));
  const { queries, mutations } = shared.getDefaultOptions();
  shared.setDefaultOptions({ queries: { ...queries, retry: false }, mutations: { ...mutations, retry: false } });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  shared?.clear();
  localStorage.clear();
});

/* TanStack Query hands its observers their news in a batch on the next timer (notifyManager's setTimeout 0). A read
   that answered as a file's last test ended leaves one pending: under a whole-suite load it ran after the file's jsdom
   was taken down, and React, told of the change, read `window` ("window is not defined", seen in Usage and Lists).
   One timer turn at the end of each file lets it run while the window is still there. */
afterAll(async () => {
  if (!vi.isFakeTimers()) await new Promise((done) => setTimeout(done, 0));
});
