import { QueryClientProvider } from '@tanstack/react-query';
import { act, renderHook } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { queryClient } from '@/data';
import { ticoFeedQuery, useFeedLines, type TicoFeed } from './feed';

afterEach(() => {
  vi.restoreAllMocks();
  vi.useRealTimers();
  queryClient.clear();
});

describe('useFeedLines blocker timer', () => {
  it('caps setTimeout hops at 2^31 - 1 ms and re-arms until a monthly hold actually expires', () => {
    vi.useFakeTimers();
    const start = Date.UTC(2026, 10, 1, 0, 0, 0);
    vi.setSystemTime(start);
    const thirtyDays = 30 * 86_400_000;
    const until = new Date(start + thirtyDays).toISOString();
    const feed: TicoFeed = {
      tz: 'UTC',
      days: [],
      blockers: [{ id: 'b1', line: 'Monthly cap reached', since: new Date(start).toISOString(), until, from_id: 'bot:ops', bot: 'ops', period: 'monthly' }],
    };
    queryClient.setQueryData(ticoFeedQuery.queryKey, feed);
    const setTimeoutSpy = vi.spyOn(globalThis, 'setTimeout');
    const invalidate = vi.spyOn(queryClient, 'invalidateQueries').mockResolvedValue();

    const { unmount } = renderHook(() => useFeedLines(true), {
      wrapper: ({ children }) => <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>,
    });

    // Every scheduled timer delay must stay within the 32-bit signed int limit (2_147_483_647 ms)
    const delays = setTimeoutSpy.mock.calls.map(([, ms]) => Number(ms));
    expect(delays.length).toBeGreaterThan(0);
    expect(delays.every((ms) => ms <= 2_147_483_647)).toBe(true);

    // Advancing past the first hop (2_147_483_647 ms) must re-arm rather than invalidate early
    act(() => {
      vi.advanceTimersByTime(2_147_483_647);
    });
    expect(invalidate).not.toHaveBeenCalled();

    // Advancing the remainder past until + 1000 invalidates once
    act(() => {
      vi.advanceTimersByTime(thirtyDays - 2_147_483_647 + 1000);
    });
    expect(invalidate).toHaveBeenCalledTimes(1);
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ticoFeedQuery.queryKey });
    unmount();
  });
});
