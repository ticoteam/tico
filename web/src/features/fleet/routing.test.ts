import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { queryClient } from '@/data';
import { goalsTreeQuery } from '@/features/company/routing';
import { Route } from '@/routes/fleet';

const answers = new Map<string, (status: number) => void>();
beforeEach(() => {
  queryClient.clear();
  answers.clear();
  vi.stubGlobal('fetch', (url: string) => {
    const path = new URL(String(url), 'http://x').pathname.replace('/api/v2', '');
    const body = path === '/org' ? { people: [], bots: [], org_groups: [] } : path === '/updates' ? { updates: [], next_before: null, cadence: {} } : path === '/pages' ? { pages: [] } : { goals: [] };
    return new Promise<Response>((r) => {
      answers.set(path, (status) => r(new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })));
    });
  });
});
afterEach(() => vi.unstubAllGlobals());

it('opens Home once its teammates, the person, goals, updates and plans are read, and is not held by one that failed', async () => {
  let open = false;
  const load = Route.options.loader as unknown as (at: object) => Promise<unknown>;
  void load({ context: { queryClient } }).then(() => (open = true));
  await vi.waitFor(() => expect([...answers.keys()]).toEqual(expect.arrayContaining(['/goals/tree', '/org', '/status', '/me', '/pages', '/updates'])));
  for (const path of ['/goals/tree', '/org', '/status', '/me', '/pages']) answers.get(path)!(200);
  await vi.waitFor(() => expect(queryClient.getQueryData(goalsTreeQuery.queryKey)).toBeTruthy());
  expect(open).toBe(false);
  answers.get('/updates')!(403);
  await vi.waitFor(() => expect(open).toBe(true));
});
