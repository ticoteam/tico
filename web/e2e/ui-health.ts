// Structural runtime UI health invariants for release candidates (runs inside ci.yml web-journeys alongside journeys.ts).
// Checks axe-core WCAG 2.1 AA, horizontal overflow, task modal resize and dismissal, phone sheet transitions, and idle
// style-recalc count (count, never wall-clock ms). Reuses hub/fixture.ts error/API monitoring.
// The app's chrome is found by data-target or data-testid where available (see journeys.ts).
/// <reference lib="dom" />
import axe from 'axe-core';
import type { Page } from '@playwright/test';
import { clean, DESKTOP, expect, open, PHONE, test } from './hub/fixture.ts';

const TASKS_ROUTE = '/tasks/launch?view=list';
const ROUTES = ['/', TASKS_ROUTE, '/settings/general'] as const;
const ticoSheet = (page: Page) => page.locator('[data-target="sheet:tico"]');
const mainRail = (page: Page) => page.getByRole('navigation', { name: 'Main', exact: true });

async function checkTeamRail(page: Page) {
  const team = mainRail(page).getByRole('region', { name: 'Team', exact: true });
  const teammate = team.getByRole('link', { name: 'Omar', exact: true });
  await expect(teammate.getByText('Omar', { exact: true })).toBeVisible();
  await expect(teammate.locator('.av')).toBeVisible();
  // Axe checks the label's contrast. Decorative avatars also need to keep their full opacity.
  await expect(teammate).toHaveCSS('opacity', '1');
  await expect(teammate.locator('.av')).toHaveCSS('opacity', '1');
}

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

// A shrinking list can move the field out from under the pointer. Measure the actual
// input after the sheet settles, and check that a tap at its center reaches it.
async function checkOwnerSearch(page: Page, phone: boolean) {
  const trigger = page.locator('[data-target="tasks:filter"]:visible').first();
  await trigger.click();
  const owner = page.getByRole('menuitem', { name: 'Owner', exact: true });
  if (phone) await owner.tap();
  else await owner.hover();
  const field = page.getByLabel('Search Owner', { exact: true });
  await expect(field).toBeVisible();
  await field.focus();
  await settleAnimations(page);
  const position = () => field.evaluate((input) => {
    const { x, y, width, height } = input.getBoundingClientRect();
    return { x: Math.round(x), y: Math.round(y), hit: document.elementFromPoint(x + width / 2, y + height / 2) === input };
  });
  const start = await position();
  expect(start.hit).toBe(true);
  await field.fill('no matching owner');
  await expect(page.getByText('No matches', { exact: true })).toBeVisible();
  await settleAnimations(page);
  expect(await position()).toEqual(start);
  await field.fill('Dana');
  const match = page.getByRole('menuitem', { name: 'Dana', exact: true });
  await expect(match).toBeVisible();
  expect(await position()).toEqual(start);
  if (phone) await match.tap();
  else await field.press('Enter');
  await expect.poll(() => new URL(page.url()).searchParams.has('owner')).toBe(true);
}

test('ui-health: desktop light/dark, mobile a11y, overflow, task resize, phone sheets, and idle recalcs', async ({ browser, hub }) => {
  const draft = hub.facts.board.tasks[0]!;
  const taskRow = (page: Page) => page.locator(`[data-target="task:${draft.number}"]`);
  // 1. Desktop Light & Dark: axe-core + overflow across core routes + idle style-recalc count
  for (const scheme of ['light', 'dark'] as const) {
    const page = await open(browser, hub, '/', { ...DESKTOP, colorScheme: scheme, appTheme: scheme, bypassCSP: true });
    try {
      await expect(page.locator('html')).toHaveAttribute('data-theme', scheme);
      for (const route of ROUTES) {
        if (route !== '/') await page.goto(`${hub.url}${route}`);
        if (route === '/') {
          await expect(ticoSheet(page)).toBeVisible();
          await checkTeamRail(page);
        } else if (route === TASKS_ROUTE) {
          await expect(taskRow(page)).toBeVisible();
        } else {
          await expect(page.getByRole('main')).toBeVisible();
        }
        await checkNoOverflow(page, `desktop-${scheme} ${route}`);
        await runAxe(page, `desktop-${scheme} ${route}`);
        if (route === TASKS_ROUTE && scheme === 'light') await checkOwnerSearch(page, false);
      }

      if (scheme === 'dark') {
        // An open task survives the resize and Tasks accepts input again after it closes.
        await page.goto(`${hub.url}${TASKS_ROUTE}`);
        const row = taskRow(page);
        const task = page.getByTestId(/^layer:/).filter({ has: page.getByTestId(/^task-page:/) });
        await page.setViewportSize({ width: 1000, height: 900 });
        await row.click();
        await expect(task).toBeVisible();
        await page.setViewportSize({ width: 1300, height: 900 });
        await expect(task).toBeVisible();
        await page.keyboard.press('Escape');
        await expect(task).toHaveCount(0);
        await row.click({ trial: true });
        await expect(mainRail(page)).toBeVisible();
        await expect(page.locator('[data-target^="sheet:"][inert]:visible')).toHaveCount(0);

        // Idle style-recalc count (count, never ms): guards against runaway idle <Dot>/CSS animation loops.
        await page.goto(`${hub.url}/`);
        await expect(ticoSheet(page)).toBeVisible();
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

  // 2. Mobile 390x844: axe-core, overflow, and one dialog after opening Search from Menu.
  const phone = await open(browser, hub, '/', { ...PHONE, bypassCSP: true });
  try {
    const bar = phone.getByRole('navigation', { name: 'Bar' });
    for (const route of ROUTES) {
      if (route !== '/') await phone.goto(`${hub.url}${route}`);
      if (route === TASKS_ROUTE) await expect(taskRow(phone)).toBeVisible();
      else await expect(phone.locator('main, [data-target^="sheet:"]').filter({ visible: true }).first()).toBeVisible();
      await expect(bar.getByRole('button', { name: 'Message Tico', exact: true })).toBeVisible();
      await checkNoOverflow(phone, `mobile ${route}`);
      await runAxe(phone, `mobile ${route}`);
      if (route === TASKS_ROUTE) await checkOwnerSearch(phone, true);
    }

    await bar.getByRole('button', { name: 'Menu', exact: true }).tap();
    await phone.getByRole('dialog', { name: 'Menu', exact: true }).getByRole('button', { name: 'Search', exact: true }).tap();
    await expect(phone.getByRole('dialog', { name: 'Search', exact: true })).toBeVisible();
    await expect(phone.getByRole('dialog')).toHaveCount(1);

    clean(phone);
  } finally {
    await phone.context().close();
  }
});
