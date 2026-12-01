// Contract test: every backend health _fix() and #/... route resolves cleanly in web, and Billing live states stay in sync.
import { describe, expect, it } from 'vitest';
import { newAddressFor } from '@/oldAddress/map';
import { fixHref } from './fixes';
import { BILLING_LIVE_STATES } from './queries';

// Read with node's fs (web's browser tsconfig intentionally leaves @types/node out).
const fs = (await import(/* @vite-ignore */ 'node:' + 'fs')) as { readFileSync(file: URL, encoding: 'utf8'): string };
const here = import.meta.url; // not inline: Vite would treat `new URL('...', import.meta.url)` as an asset import
const healthPy = fs.readFileSync(new URL('../../../../backend/health.py', here), 'utf8');
const billingPy = fs.readFileSync(new URL('../../../../backend/company_billing.py', here), 'utf8');

describe('backend health _fix() and hash-route contracts', () => {
  it('resolves every literal _fix(label, href[, tab]) and click="#new-version" in backend/health.py', () => {
    const literalFixes: { line: number; href?: string; tab?: string; click?: string }[] = [];
    const lines = healthPy.split('\n');

    lines.forEach((line: string, idx: number) => {
      const re = /_fix\(\s*["'][^"']+["']\s*,\s*["']([^"']+)["'](?:\s*,\s*["']([^"']+)["'])?\s*\)/g;
      let m: RegExpExecArray | null;
      while ((m = re.exec(line)) !== null) {
        literalFixes.push({ line: idx + 1, href: m[1], tab: m[2] });
      }
      const clickRe = /_fix\(\s*["'][^"']+["']\s*,\s*click=["']([^"']+)["']\s*\)/g;
      while ((m = clickRe.exec(line)) !== null) {
        literalFixes.push({ line: idx + 1, click: m[1] });
      }
    });

    expect(literalFixes.length).toBeGreaterThan(15);

    const unresolved: string[] = [];
    for (const f of literalFixes) {
      const resolved = fixHref({ href: f.href, tab: f.tab, click: f.click });
      if (!resolved) {
        unresolved.push(`backend/health.py:${f.line} -> ${JSON.stringify(f)}`);
      }
    }
    expect(unresolved).toEqual([]);
  });

  it('resolves every literal #/... hash route in backend/health.py via fixHref or newAddressFor', () => {
    const rawMatches = [...healthPy.matchAll(/["'](#\/[a-zA-Z0-9_/?=&-]+)["']/g)].map((m) => m[1] ?? '');
    const unique = [...new Set(rawMatches)].filter((href) => href && href !== '#/settings' && href !== '#/welcome');
    expect(unique.length).toBeGreaterThan(5);

    const broken: string[] = [];
    for (const raw of unique) {
      const sample = raw.endsWith('/') ? `${raw}sample-id` : raw;
      const resolved = fixHref({ href: sample }) ?? newAddressFor(sample);
      if (!resolved) broken.push(raw);
    }
    expect(broken).toEqual([]);
  });
});

describe('backend company_billing.py STATES contract', () => {
  it('matches BILLING_LIVE_STATES in settings/queries.ts', () => {
    const m = /^STATES\s*=\s*\(([^)]+)\)/m.exec(billingPy);
    expect(m?.[1]).toBeTruthy();
    const backendStates = [...(m?.[1] ?? '').matchAll(/["']([^"']+)["']/g)].map((x) => x[1]);
    expect(backendStates).toEqual([...BILLING_LIVE_STATES]);
  });
});
