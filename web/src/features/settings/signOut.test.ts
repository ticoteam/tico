import { afterEach, describe, expect, it, vi } from 'vitest';
import type { Ctx } from '@/actions/types';
import { clearHeld, heldCount, noteView, recentViewsNow, setRecentHere } from '@/data';
import { hold } from '@/data/held';
import type { TicoDesktop } from '@/desktop';
import { signOut } from './actions';

afterEach(() => {
  clearHeld();
  localStorage.clear();
  delete (window as { tico?: TicoDesktop }).tico;
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe('sign out', () => {
  it('tells the desktop app, clears held writes and recent views, then leaves for the server’s sign-out', async () => {
    const order: string[] = [];
    (window as { tico?: TicoDesktop }).tico = {
      signingOut: async () => {
        await Promise.resolve();
        order.push('told the app');
      },
    } as unknown as TicoDesktop;
    vi.stubGlobal('location', { assign: (to: string) => order.push(`left for ${to}`) });

    const held = hold(async () => 'x').catch((e: unknown) => e);
    setRecentHere('co\0human:p1', 'page:/tasks');
    noteView({ key: 'page:/inbox', to: '/inbox', trail: ['Inbox'] }, 'co\0human:p1');
    expect(heldCount()).toBe(1);
    expect(recentViewsNow()).toHaveLength(1);

    await signOut.run({} as Ctx, {});
    expect(await held).toBeInstanceOf(Error);
    expect(heldCount()).toBe(0);
    expect(recentViewsNow()).toEqual([]);
    expect(order).toEqual(['told the app', 'left for /api/v2/logout']);
  });

  it('in a browser, goes straight to the server’s sign-out', async () => {
    const assign = vi.fn();
    vi.stubGlobal('location', { assign });
    await signOut.run({} as Ctx, {});
    expect(assign).toHaveBeenCalledWith('/api/v2/logout');
  });
});
