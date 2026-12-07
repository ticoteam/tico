// Structural runtime UI health invariants for release candidates (runs inside ci.yml web-journeys alongside journeys.ts).
// Checks axe-core WCAG 2.1 AA, horizontal overflow, active-pane inertness on resize, phone sheet stacking, and idle
// style-recalc count (count, never wall-clock ms). Reuses hub/fixture.ts error/API monitoring.
// The app's chrome is found by its `data-target="<kind>:<id>"` where Tico acts on it (src/motion/target.ts), otherwise
// by its `data-testid`; never by CSS classes or words, which a redesign changes (journeys.ts says the rule in full).
/// <reference lib="dom" />
import axe from 'axe-core';
import type { Page } from '@playwright/test';
import { clean, DESKTOP, expect, open, PHONE, test } from './hub/fixture.ts';

const ROUTES = ['/', '/tasks', '/settings/general'] as const;
/** The drawn frame: a sheet shown (`sheet:<id>`), the desk's Tico or page (shell/desk), or a shell pane open. */
const PLACE = '[data-target^="sheet:"]:not([data-shut]):visible';

async function settleAnimations(page: Page) {
  // Wait for running finite entry animations/fades (e.g., .qchips @starting-style opacity transition) before axe runs.
  // Never await paused or infinite animations, and bound the wait so a stalled animation cannot hang the test.
  await page.evaluate(async () => {
    const deadline = performance.now() + 1000;
    while (performance.now() < deadline) {
      const finite = document
        .getAnimations()
        .filter((a) => a.playState === 'running' && Number.isFinite(a.effect?.getComputedTiming().iterations ?? Infinity));
      const fading = Array.from(document.querySelectorAll<HTMLElement>('.qchips')).some((el) => {
        const s = getComputedStyle(el);
        return s.display !== 'none' && parseFloat(s.opacity) < 0.99;
      });
      if (!finite.length && !fading) break;
      await Promise.race([
        Promise.all(finite.map((a) => a.finished.catch(() => undefined))),
        new Promise((r) => setTimeout(r, 50)),
      ]);
    }
  });
}

async function runAxe(page: Page, label: string) {
  await page.addScriptTag({ content: axe.source });
  // On desktop, the Tico dock's .qchips mount asynchronously with an @starting-style opacity fade-in;
  // wait briefly for them to appear (when present) and finish fading before axe samples contrast.
  await page.locator('.qchips').first().waitFor({ state: 'visible', timeout: 1000 }).catch(() => undefined);
  await settleAnimations(page);
  const result = await page.evaluate(async () => {
    const w = window as unknown as {
      axe: {
        run(
          ctx: { exclude: string[][] },
          opts: { runOnly: { type: string; values: string[] }; rules: Record<string, { enabled: boolean }> },
        ): Promise<{ violations: { id: string; impact?: string; nodes: { target: string[]; html: string }[] }[] }>;
      };
    };
    return w.axe.run(
      { exclude: [['.shell-handle']] },
      {
        runOnly: { type: 'tag', values: ['wcag2a', 'wcag2aa', 'wcag21aa'] },
        rules: { region: { enabled: false } },
      },
    );
  });
  const summary = result.violations.map(
    (v) => `${v.id} (${v.impact ?? 'unknown'}): ${v.nodes.slice(0, 2).map((n) => `${n.target.join(' ')} ${n.html.slice(0, 140)}`).join(', ')}`,
  );
  expect(summary, `${label}: axe-core WCAG 2.1 AA violations`).toEqual([]);
}

async function checkNoOverflow(page: Page, label: string) {
  const { sw, iw } = await page.evaluate(() => ({ sw: document.documentElement.scrollWidth, iw: window.innerWidth }));
  expect(sw, `${label}: horizontal overflow (${sw} > ${iw} + 2)`).toBeLessThanOrEqual(iw + 2);
}

test('ui-health: desktop light/dark, mobile a11y, overflow, resize inert, phone sheets, and idle recalcs', async ({ browser, hub }) => {
  // 1. Desktop Light & Dark: axe-core + overflow across core routes + idle style-recalc count
  for (const scheme of ['light', 'dark'] as const) {
    const page = await open(browser, hub, '/', { ...DESKTOP, colorScheme: scheme, appTheme: scheme, bypassCSP: true });
    try {
      await expect(page.locator('html')).toHaveAttribute('data-theme', scheme);
      for (const route of ROUTES) {
        if (route !== '/') await page.goto(`${hub.url}${route}`);
        await page.locator(PLACE).first().waitFor({ state: 'visible' });
        await checkNoOverflow(page, `desktop-${scheme} ${route}`);
        await runAxe(page, `desktop-${scheme} ${route}`);
      }

      if (scheme === 'dark') {
        // Resize with a task modal open (1000 -> 1300 px) must not leave active shell panes locked inert after close.
        await page.goto(`${hub.url}/tasks`);
        // the seeded company always has tasks waiting: the check never skips
        const firstTask = page.locator('[data-target^="stage:"] [data-target^="task:"]').first();
        await expect(firstTask).toBeVisible();
        {
          await page.setViewportSize({ width: 1000, height: 900 });
          await firstTask.click();
          await expect(page.getByRole('dialog')).toBeVisible();
          await page.setViewportSize({ width: 1300, height: 900 });
          await page.keyboard.press('Escape');
          await expect(page.getByRole('dialog')).toHaveCount(0);
          // nothing of the desk (or an open shell pane) stays locked inert once the task is closed
          const lockedActive = await page.evaluate(() =>
            Array.from(document.querySelectorAll('.desk, .desk *, .shell-place:not([data-shut])')).filter((el) => (el as HTMLElement).inert).length,
          );
          expect(lockedActive, 'active shell pane must not remain inert after resize').toBe(0);
        }

        // Idle style-recalc count (count, never ms): guards against runaway idle <Dot>/CSS animation loops.
        await page.goto(`${hub.url}/`);
        await page.locator(PLACE).first().waitFor({ state: 'visible' });
        await page.waitForTimeout(300);
        const cdp = await page.context().newCDPSession(page);
        await cdp.send('Performance.enable');
        const readRecalcs = async () => {
          const { metrics } = await cdp.send('Performance.getMetrics');
          return metrics.find((m) => m.name === 'RecalcStyleCount')?.value ?? 0;
        };
        const before = await readRecalcs();
        await page.waitForTimeout(2000);
        const after = await readRecalcs();
        await cdp.detach();
        expect(after - before, `idle RecalcStyleCount over 2 s (${after - before})`).toBeLessThanOrEqual(60);
      }

      clean(page);
    } finally {
      await page.context().close();
    }
  }

  // 2. Mobile 390x844: axe-core, overflow, and rapid-tap single-dialog invariant
  const phone = await open(browser, hub, '/', { ...PHONE, bypassCSP: true });
  try {
    for (const route of ROUTES) {
      if (route !== '/') await phone.goto(`${hub.url}${route}`);
      await phone.locator('main, [data-target^="sheet:"]').filter({ visible: true }).first().waitFor();
      await checkNoOverflow(phone, `mobile ${route}`);
      await runAxe(phone, `mobile ${route}`);
    }

    const searchBtn = phone.getByRole('button', { name: /Search/i }).first();
    if (await searchBtn.isVisible()) {
      await Promise.all([searchBtn.click(), searchBtn.click()]);
      await phone.waitForTimeout(100);
      const openDialogs = await phone.locator('[role="dialog"]').count();
      expect(openDialogs, 'rapid tap must not stack multiple dialogs').toBeLessThanOrEqual(1);
    }

    clean(phone);
  } finally {
    await phone.context().close();
  }
});
