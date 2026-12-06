// The web app's journeys (journeys.ts), each on its own fresh made-up company (hub/seeded.py). `npm run e2e` builds the
// app first; `npm run e2e:repeat` runs every journey three times, the bar a journey clears before it lands.
import { defineConfig } from '@playwright/test';

export default defineConfig({
  testDir: '.',
  testMatch: ['journeys.ts', 'ui-health.ts'],
  // Nothing is shared between journeys: each starts its own seeded.py, on a port of its own over a world of its own. CI's
  // four cores run two at once; a computer here runs one, light on the machine.
  workers: process.env.CI ? 2 : 1,
  fullyParallel: false,
  // a flaky journey is a broken journey: Playwright's default of no retries stands
  timeout: 120_000,
  expect: { timeout: 15_000 },
  reporter: process.env.CI ? [['list'], ['github']] : 'list',
  outputDir: process.env.TICO_E2E_OUT || '../../build/web-e2e',
  use: {
    headless: true,
    // TICO_BROWSER_CHANNEL=chrome uses the installed Chrome; by default Playwright's own Chromium
    ...(process.env.TICO_BROWSER_CHANNEL ? { channel: process.env.TICO_BROWSER_CHANNEL } : {}),
    serviceWorkers: 'block',
    // Keep action/network traces and screenshots on failure, but disable DOM snapshots: Playwright's snapshot init
    // script runs in every frame and makes Chromium log blocked-script console errors on scriptless sandboxed srcdocs.
    trace: { mode: 'retain-on-failure', snapshots: false, screenshots: true },
    screenshot: 'only-on-failure',
  },
});
