import { act, renderHook } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { applyTheme } from './theme';
import { readPref, removePref, usePref, writePref } from './prefs';

afterEach(() => {
  vi.restoreAllMocks();
  localStorage.clear();
});

describe('prefs', () => {
  it('returns the fallback, then what was written, under the tico-next: prefix', () => {
    const { result } = renderHook(() => usePref('theme.v1', 'system'));
    expect(result.current[0]).toBe('system');

    act(() => result.current[1]('light'));
    expect(result.current[0]).toBe('light');
    expect(localStorage.getItem('tico-next:theme.v1')).toBe('"light"');

    act(() => removePref('theme.v1'));
    expect(result.current[0]).toBe('system');
    expect(localStorage.getItem('tico-next:theme.v1')).toBeNull();
  });

  it('falls back on a value that is not JSON', () => {
    localStorage.setItem('tico-next:width.v1', 'not json');
    expect(readPref('width.v1', 320)).toBe(320);
    writePref('width.v1', 400);
    expect(readPref('width.v1', 320)).toBe(400);
  });

  it('serves the in-memory fallback when setItem throws QuotaExceededError, and clears it once writes succeed again', () => {
    writePref('quota.v1', 'old');
    const setItem = vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => {
      throw new DOMException('QuotaExceededError', 'QuotaExceededError');
    });

    writePref('quota.v1', 'new');
    expect(readPref('quota.v1', 'default')).toBe('new');

    setItem.mockRestore();
    writePref('quota.v1', 'persisted');
    expect(localStorage.getItem('tico-next:quota.v1')).toBe('"persisted"');
    // Clearing the memory fallback means direct localStorage updates are observed again
    localStorage.setItem('tico-next:quota.v1', '"from-storage"');
    expect(readPref('quota.v1', 'default')).toBe('from-storage');
  });
});

describe('pref subscriptions', () => {
  it('a write tells only that pref\'s readers; another tab\'s change and a cleared storage still reach them', () => {
    let a = 0;
    let b = 0;
    const one = renderHook(() => (a++, usePref('one.v1', 0)));
    const two = renderHook(() => (b++, usePref('two.v1', 0)));
    const [a0, b0] = [a, b];

    // the old fan-out read every pref back on any write; now two.v1 is not even read
    const reads = vi.spyOn(Storage.prototype, 'getItem');
    act(() => writePref('one.v1', 1));
    expect(one.result.current[0]).toBe(1);
    expect(reads.mock.calls.some(([k]) => k === 'tico-next:two.v1')).toBe(false);
    expect(b).toBe(b0);
    reads.mockRestore();

    // another tab wrote two.v1: only its reader draws again
    localStorage.setItem('tico-next:two.v1', '2');
    const a1 = a;
    act(() => void window.dispatchEvent(new StorageEvent('storage', { key: 'tico-next:two.v1' })));
    expect(two.result.current[0]).toBe(2);
    expect(a).toBe(a1);

    // another tab cleared storage: every reader reads its default again
    localStorage.clear();
    act(() => void window.dispatchEvent(new StorageEvent('storage', { key: null })));
    expect(one.result.current[0]).toBe(0);
    expect(two.result.current[0]).toBe(0);
    expect(a).toBeGreaterThan(a0);
  });
});

it('shares the pending boot stylesheet, retries on error and uses the latest theme when it loads', () => {
  const root = document.documentElement;
  const boot = document.createElement('link');
  boot.id = 'tico-palettes';
  document.head.append(boot);
  const palette = () => document.querySelector<HTMLLinkElement>('#tico-palettes');
  try {
    applyTheme('sky');
    expect(palette()).toBe(boot);
    boot.dispatchEvent(new Event('error'));
    expect(palette()).toBeNull();
    applyTheme('garden');
    const retry = palette();
    expect(retry?.href).toContain('looks/palettes.css');
    applyTheme('dark');
    retry?.dispatchEvent(new Event('load'));
    expect(root.dataset.skin).toBeUndefined();
    expect(root.dataset.theme).toBe('dark');
  } finally {
    palette()?.remove();
    document.querySelector('meta[name="theme-color"]')?.remove();
    delete root.dataset.theme;
    delete root.dataset.skin;
  }
});
