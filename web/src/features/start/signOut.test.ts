import { afterEach, describe, expect, it, vi } from 'vitest';
import type { Ctx } from '@/actions/types';
import { clearHeld, heldCount, noteView, recentViewsNow, setRecentHere } from '@/data';
import { hold } from '@/data/held';
import { signOut } from './actions';

afterEach(() => {
  clearHeld();
  localStorage.clear();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe('start.signOut', () => {
  it('clears held writes and recent views before leaving for /api/v2/logout', async () => {
    const assign = vi.fn();
    vi.stubGlobal('location', { assign });
    const held = hold(async () => 'x').catch((e: unknown) => e);
    setRecentHere('co\0human:p1', 'page:/tasks');
    noteView({ key: 'page:/inbox', to: '/inbox', trail: ['Inbox'] }, 'co\0human:p1');
    expect(recentViewsNow()).toHaveLength(1);

    await signOut.run({} as Ctx, {});
    expect(await held).toBeInstanceOf(Error);
    expect(heldCount()).toBe(0);
    expect(recentViewsNow()).toEqual([]);
    expect(assign).toHaveBeenCalledWith('/api/v2/logout');
  });
});
