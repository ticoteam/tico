import { act, renderHook } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { setThemeChoice, useTheme } from './theme';

function fakeSystem(light: boolean) {
  const listeners = new Set<() => void>();
  const q = {
    get matches() {
      return light;
    },
    addEventListener: (_: string, fn: () => void) => listeners.add(fn),
    removeEventListener: (_: string, fn: () => void) => listeners.delete(fn),
  };
  vi.stubGlobal('matchMedia', () => q);
  return {
    flip(to: boolean) {
      light = to;
      for (const fn of [...listeners]) fn();
    },
    listeners,
  };
}

afterEach(() => {
  vi.unstubAllGlobals();
  localStorage.clear();
});

describe('useTheme', () => {
  it('follows the device while the choice is system, and stops once a theme is chosen', () => {
    const system = fakeSystem(false);
    setThemeChoice('system');
    renderHook(() => useTheme());
    expect(document.documentElement.dataset.theme).toBe('dark');
    act(() => system.flip(true));
    expect(document.documentElement.dataset.theme).toBe('light');

    act(() => setThemeChoice('dark'));
    expect(document.documentElement.dataset.theme).toBe('dark');
    expect(system.listeners.size).toBe(0);
    act(() => system.flip(false));
    expect(document.documentElement.dataset.theme).toBe('dark');
  });

  it('keeps the theme-color on the page’s ground, so a browser’s bar and the iPhone app’s chrome follow the theme', () => {
    fakeSystem(false);
    const tone = () => document.querySelector<HTMLMetaElement>('meta[name="theme-color"]')?.content;
    setThemeChoice('light');
    expect(tone()).toBe('#E9E9E9');
    setThemeChoice('dark');
    expect(tone()).toBe('#0B0B0B');
    expect(document.querySelectorAll('meta[name="theme-color"]')).toHaveLength(1);
  });
});
