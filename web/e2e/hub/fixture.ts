// Shared Playwright fixture and watched-page helper for web/e2e/journeys.ts and web/e2e/ui-health.ts.
import { expect, test as base, type Browser, type BrowserContextOptions, type Page } from '@playwright/test';
import { startSeeded, type Seeded } from './seeded.ts';

export { expect, type Seeded };

export const DESKTOP: BrowserContextOptions = { viewport: { width: 1440, height: 900 } };
export const PHONE: BrowserContextOptions = { viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true, deviceScaleFactor: 3 };

/** What went wrong on a page the journey did not expect: page errors, console errors, refused or failed API calls. */
export type Watched = Page & { problems: string[] };

export const test = base.extend<{ hub: Seeded }>({
  // A fresh company for each test (and each repeat): no run sees what another one did.
  // Playwright reads a fixture's needs from its first argument's pattern: this one needs no other fixture
  // eslint-disable-next-line no-empty-pattern
  hub: async ({}, run) => {
    const hub = await startSeeded();
    try {
      await run(hub);
    } finally {
      await hub.stop();
    }
  },
});

/** A page signed in as Dana (the local owner link, as a loopback install signs in), watched from its first load. */
export async function open(browser: Browser, hub: Seeded, at: string, options: BrowserContextOptions = DESKTOP): Promise<Watched> {
  const context = await browser.newContext(options);
  const page = Object.assign(await context.newPage(), { problems: [] as string[] });
  page.on('pageerror', (e) => page.problems.push(`page error: ${e.message.slice(0, 300)}`));
  page.on('console', (m) => {
    // a refused call is counted once, as its answer below
    if (m.type() === 'error' && !/Failed to load resource/.test(m.text())) page.problems.push(`console: ${m.text().slice(0, 300)}`);
  });
  page.on('response', (r) => {
    const path = new URL(r.url()).pathname;
    if (path.startsWith('/api/') && r.status() >= 400) page.problems.push(`${r.status()} ${r.request().method()} ${path}`);
  });
  page.on('requestfailed', (r) => {
    const path = new URL(r.url()).pathname;
    // a request the page dropped itself (a navigation, a closed stream) is not a failure
    if (path.startsWith('/api/') && r.failure()?.errorText !== 'net::ERR_ABORTED') page.problems.push(`failed ${r.method()} ${path}`);
  });
  await page.goto(`${hub.url}/api/v2/local-signin?token=${encodeURIComponent(hub.token)}&next=${encodeURIComponent(at)}`);
  return page;
}

export function clean(page: Watched) {
  expect(page.problems, 'no page errors, console errors or refused calls').toEqual([]);
}
