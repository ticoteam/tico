import { describe, expect, it } from 'vitest';
import { atUsageLimit, providerBadge } from './providerStatus';
import { subscriptionsRefresh } from './queries';
import { listedPlan } from './subscriptionFixture';

const base = listedPlan({
  id: 'sub-1',
  kind: 'claude_login',
  label: 'Claude plan',
  name: "Ana's Claude plan",
  in_use_on: [],
  computers: [],
  owner_id: 'human:p1',
  owner_name: 'Ana Test',
  added_by: 'human:p1',
  added_by_name: 'Ana Test',
  status: 'working',
  status_at: null,
  status_detail: '',
  expired: false,
  runtime: 'claude',
  preview: 'ana@acme.example',
  usage: null,
  order: 1,
  revision: 1,
  created_at: '',
  updated_at: '',
});

describe('providerStatus', () => {
  it('marks Claude plans at 100% or 99.5% as At limit even when near is set and no quota hold exists', () => {
    const resets_at = '2099-07-01T00:00:00Z';
    const full = listedPlan({
      ...base,
      usage: { used_pct: 100, window: 'week', cost_usd_month: null, resets_at, near: true },
    });
    const threshold = listedPlan({
      ...base,
      usage: { used_pct: 99.5, window: '5h', cost_usd_month: null, resets_at: null, near: true },
    });

    expect(atUsageLimit(full)).toBe(true);
    expect(providerBadge(full).label).toBe('At limit');
    expect(providerBadge(full).detail).toMatch(/^Resets /);

    expect(atUsageLimit(threshold)).toBe(true);
    expect(providerBadge(threshold)).toEqual({ label: 'At limit' });
  });

  it('marks ChatGPT plans at 100% as At limit instead of Ready or Next', () => {
    const chatgpt = listedPlan({
      ...base,
      kind: 'codex_login',
      runtime: 'codex',
      label: 'ChatGPT plan',
      next_in_rotation: true,
      usage: { used_pct: 100, window: 'week', cost_usd_month: null, resets_at: '2099-07-01T00:00:00Z' },
    });
    expect(atUsageLimit(chatgpt)).toBe(true);
    expect(providerBadge(chatgpt).label).toBe('At limit');
    expect(providerBadge(chatgpt).detail).toMatch(/^Resets /);
  });

  it('keeps Needs connection, Problem, and quota_hold_until ahead of usage limit', () => {
    const usage = { used_pct: 100, window: 'week' as const, cost_usd_month: null, resets_at: '2099-07-01T00:00:00Z' };
    expect(providerBadge({ ...base, problem: 'Billing failed', usage })).toEqual({ label: 'Problem', detail: 'Billing failed' });
    expect(providerBadge({ ...base, status: 'needs_reconnect', status_detail: 'Signed out', problem: 'Billing failed', usage })).toEqual({ label: 'Needs connection', detail: 'Signed out' });
    expect(providerBadge({ ...base, usage: { ...usage, quota_hold_until: usage.resets_at } }).label).toMatch(/^At limit until /);
  });

  it('does not flag plans below 99.5% as At limit', () => {
    const near = listedPlan({
      ...base,
      usage: { used_pct: 99.4, window: 'week', cost_usd_month: null, resets_at: null, near: true },
    });
    expect(atUsageLimit(near)).toBe(false);
    expect(providerBadge(near)).toEqual({ label: 'Near limit' });
  });
});

describe('a plan deadline read again', () => {
  const usage = (ends: Record<string, string>) => ({ usage: ends }) as never;
  const at = (iso: string) => Date.parse(iso);

  it('reads past a deadline once, and one a good read already came after never polls or hides a later one', () => {
    const plans = [usage({ quota_hold_until: '2026-12-02T10:00:00Z' }), usage({ resets_at: '2026-12-02T12:00:00Z' })];
    // read before the hold ended: wake at its end
    expect(subscriptionsRefresh(plans, at('2026-12-02T09:00:00Z'), at('2026-12-02T09:00:00Z'))).toBe(3_600_000);
    // read after it ended and it is still named: only the reset is waited for
    expect(subscriptionsRefresh(plans, at('2026-12-02T10:00:01Z'), at('2026-12-02T10:00:01Z'))).toBe(7_199_000);
    // every deadline already read past: no timer at all
    expect(subscriptionsRefresh(plans, at('2026-12-02T12:00:01Z'), at('2026-12-02T12:30:00Z'))).toBe(false);
  });

  it('tries a read that failed after its deadline again no faster than every 5 s', () => {
    const plans = [usage({ capacity_until: '2026-12-02T10:00:00Z' })];
    expect(subscriptionsRefresh(plans, at('2026-12-02T09:00:00Z'), at('2026-12-02T10:00:03Z'))).toBe(5_000);
  });
});
