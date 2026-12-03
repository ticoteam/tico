import { afterEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '@/api/client';
import { asksGone, needsYouRead } from './needs';
import { queryClient } from './query-client';

/* Needs you read page after page (GET /api/v2/needs-you?limit=200): made-up items only. */

afterEach(() => {
  queryClient.clear();
  vi.unstubAllGlobals();
});

const page = (body: object) => new Response(JSON.stringify({ actor: 'human:me', count: 3, by_kind: {}, snoozed_until: null, snooze_refresh_in_ms: null, ...body }), { status: 200, headers: { 'Content-Type': 'application/json' } });

describe('Needs you, page after page', () => {
  it('keeps every page in order, and a page that starts again from the top drops what came before it', async () => {
    const seen: string[] = [];
    const answers: Record<string, object> = {
      '': { items: [{ id: 'a' }], next: 'c1', version: 'v1' },
      c1: { items: [{ id: 'b' }, { id: 'c' }], next: 'c2', version: 'v2', restart: true },
      c2: { items: [{ id: 'd' }], next: null, version: 'v2' },
    };
    vi.stubGlobal('fetch', async (url: string) => {
      seen.push(String(url));
      return page(answers[new URL(String(url), 'http://x').searchParams.get('cursor') ?? ''] ?? {});
    });
    const read = await needsYouRead();
    expect(read.items.map((it) => it.id)).toEqual(['b', 'c', 'd']);
    expect(read.version).toBe('v2');
    expect(seen).toEqual(['/api/v2/needs-you?limit=200', '/api/v2/needs-you?limit=200&cursor=c1', '/api/v2/needs-you?limit=200&cursor=c2']);
  });
});

it('keeps a refused Needs you list hidden when an ask is answered in another tab', async () => {
  const key = ['flow'];
  const denied = new ApiError(403, 'forbidden', 'No access', false);
  queryClient.setQueryData(key, { asks: [{ id: 'answered' }, { id: 'other' }] });
  await expect(queryClient.fetchQuery({
    queryKey: key,
    queryFn: () => Promise.reject(denied),
    staleTime: 0,
    retry: false,
  })).rejects.toBe(denied);

  asksGone(['answered']);
  expect(queryClient.getQueryState(key)?.error).toBe(denied);
});
