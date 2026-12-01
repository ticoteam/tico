import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '@/api/client';
import { queryClient } from '@/data';
import { accessQuery, factoriesQuery, listeningStatsQuery, revenueQuery, spendQuery } from './queries';

beforeEach(() => {
  queryClient.clear();
  queryClient.setDefaultOptions({ queries: { ...queryClient.getDefaultOptions().queries, retry: false } });
});

afterEach(() => {
  vi.unstubAllGlobals();
});

const stubStatus = (status: number) =>
  vi.stubGlobal('fetch', async () => new Response(JSON.stringify({ error: { code: 'err', detail: 'err' } }), { status, headers: { 'Content-Type': 'application/json' } }));

const stubAbort = () =>
  vi.stubGlobal('fetch', async () => {
    throw new DOMException('Aborted', 'AbortError');
  });

describe('company queries error handling', () => {
  const cases = [
    ['revenueQuery', revenueQuery, null],
    ['spendQuery', spendQuery, null],
    ['listeningStatsQuery', listeningStatsQuery, null],
    ['factoriesQuery', factoriesQuery, null],
    ['accessQuery', accessQuery, { you: null, owner: null }],
  ] as const;

  for (const [name, q, fallback] of cases) {
    it(`${name} returns fallback on 403 and 404, but rethrows 500 and AbortError`, async () => {
      stubStatus(403);
      expect(await queryClient.fetchQuery(q as never)).toEqual(fallback);
      queryClient.clear();

      stubStatus(404);
      expect(await queryClient.fetchQuery(q as never)).toEqual(fallback);
      queryClient.clear();

      stubStatus(500);
      await expect(queryClient.fetchQuery(q as never)).rejects.toBeInstanceOf(ApiError);
      queryClient.clear();

      stubAbort();
      await expect(queryClient.fetchQuery(q as never)).rejects.toMatchObject({ name: 'AbortError' });
    });
  }
});
