import { QueryClientProvider } from '@tanstack/react-query';
import { act, cleanup, renderHook, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { queryClient } from '@/data';
import { flowCountQuery, useContactNames, useFlowCountRefresh } from './queries';

beforeAll(() => {
  queryClient.setDefaultOptions({ queries: { ...queryClient.getDefaultOptions().queries, retry: false } });
});

beforeEach(() => {
  queryClient.clear();
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

const wrapper = ({ children }: { children: ReactNode }) => <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>;

describe('useFlowCountRefresh', () => {
  it('enforces a minimum 1_000 ms floor when snooze_refresh_in_ms <= 0 so it never storms at 0 ms', async () => {
    vi.useFakeTimers({ toFake: ['Date', 'performance', 'setTimeout', 'clearTimeout'] });
    let calls = 0;
    vi.stubGlobal('fetch', async () => {
      calls += 1;
      return Response.json({ actor: 'human:me', count: 1, flow_count: 1, snooze_refresh_in_ms: 0 });
    });

    renderHook(() => useFlowCountRefresh(true), { wrapper });
    await vi.waitFor(() => expect(calls).toBe(1));

    // Advance 999 ms: must NOT have triggered a refetch storm
    await act(() => vi.advanceTimersByTimeAsync(999));
    expect(calls).toBe(1);

    // At 1,000 ms: triggers exactly one refresh
    await act(() => vi.advanceTimersByTimeAsync(1));
    await vi.waitFor(() => expect(calls).toBe(2));

    // Cleanup timer before test exits
    cleanup();
    queryClient.removeQueries({ queryKey: flowCountQuery.queryKey });
  });
});

describe('useContactNames', () => {
  it('keeps existing contact names visible while a background refetch is in flight', async () => {
    let resolveSecond!: (r: Response) => void;
    let calls = 0;
    vi.stubGlobal('fetch', async () => {
      calls += 1;
      if (calls === 1) return Response.json({ names: { 'org/acme': 'Acme Corp' } });
      return new Promise<Response>((res) => {
        resolveSecond = res;
      });
    });

    const pages = [[{ entity_id: 'org/acme' }]];
    const { result } = renderHook(() => useContactNames(pages), { wrapper });
    await waitFor(() => expect(result.current.get('org/acme')).toBe('Acme Corp'));

    // Trigger background refetch (e.g. window focus / invalidation)
    act(() => {
      void queryClient.invalidateQueries({ queryKey: ['contacts', 'names'] });
    });
    await waitFor(() => expect(calls).toBe(2));

    // While the refetch is still pending, Acme Corp must NOT blank out
    expect(result.current.get('org/acme')).toBe('Acme Corp');

    await act(async () => {
      resolveSecond(Response.json({ names: { 'org/acme': 'Acme Corp' } }));
    });
    expect(result.current.get('org/acme')).toBe('Acme Corp');
  });
});
