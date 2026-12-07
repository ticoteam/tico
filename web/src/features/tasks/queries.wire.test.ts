import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { queryClient } from '@/data';
import {
  flowCountQuery,
  flowOriginQuery,
  flowQuery,
  moveMany,
  pipelineSettingsQuery,
  pipelineTasksQuery,
  removeRequester,
  requestersQuery,
  shelfCountQuery,
  snoozeForYou,
  stagePriorityQuery,
  tagsQuery,
  taskHitsQuery,
  type Flow,
  type TaskListParams,
} from './queries';

/* What the typed calls (operation, src/api/client.ts) put on the wire: the same method, URL, body and
   Idempotency-Key the hand-built `api` calls sent before them, path parts encoded once. */

const ok = (body: unknown) => new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });
const page = { tasks: [], cursor: 'c' };

let sent: { method: string; url: string; body: unknown; key: string | null }[];
let answer: (url: string) => unknown;

beforeEach(() => {
  sent = [];
  answer = () => ({});
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    const body = typeof init?.body === 'string' ? JSON.parse(init.body) : (init?.body ?? null);
    sent.push({ method: init?.method ?? 'GET', url, body, key: new Headers(init?.headers).get('Idempotency-Key') });
    return ok(answer(url));
  });
});
afterEach(() => {
  queryClient.clear();
  vi.unstubAllGlobals();
});

const urls = () => sent.map((s) => `${s.method} ${s.url}`);

describe('task reads by operation', () => {
  it('reads a pipeline list with its params as the query, in their order', async () => {
    answer = () => page;
    await queryClient.fetchQuery(pipelineTasksQuery('p 1', { owner: 'human:ana', q: 'a b' }));
    expect(urls()).toEqual(['GET /api/v2/tasks?pipeline=p+1&status=open&per_stage_limit=50&counts=stage&brief=true&owner=human%3Aana&search=a+b']);
  });

  it('reads a shelf pill as one row and a stage by priority alone, never with the board’s per-stage page', async () => {
    answer = () => page;
    await queryClient.fetchQuery(shelfCountQuery('p1', 'done', {}));
    await queryClient.fetchQuery(stagePriorityQuery('p1', 's1', {}));
    const [count, stage] = sent.map((s) => new URL(s.url, 'http://x').searchParams);
    expect(count?.get('limit')).toBe('1');
    expect(count?.get('status')).toBe('done');
    expect(count?.has('per_stage_limit')).toBe(false);
    expect(stage?.get('sort')).toBe('priority');
    expect(stage?.get('stage')).toBe('s1');
    expect(stage?.has('per_stage_limit')).toBe(false);
    expect(stage?.has('counts')).toBe(false);
  });

  it('searches by words in the server’s search ranking, and by the number a board shows', async () => {
    answer = () => page;
    await queryClient.fetchQuery(taskHitsQuery('E-12', 5));
    expect(urls()).toEqual(['GET /api/v2/tasks?search=E-12&limit=5&brief=true&rank=search', 'GET /api/v2/tasks?number=12&limit=1&brief=true']);
  });

  it('reads requesters without an offset on the first page and with it after', async () => {
    answer = () => ({ requesters: [], next_offset: 100 });
    const q = requestersQuery('t 1');
    await queryClient.fetchInfiniteQuery({ ...q, pages: 2, getNextPageParam: (last) => last.next_offset ?? undefined });
    expect(urls()).toEqual(['GET /api/v2/tasks/t%201/requesters?limit=100', 'GET /api/v2/tasks/t%201/requesters?limit=100&offset=100']);
  });

  it('reads tags, a pipeline and an origin by their paths and queries', async () => {
    answer = (url) => (url.startsWith('/api/v2/tags') ? { tags: [] } : { pipeline: { stages: [] } });
    await queryClient.fetchQuery(tagsQuery);
    await queryClient.fetchQuery(pipelineSettingsQuery('p/1'));
    await queryClient.fetchQuery(flowOriginQuery('o:1'));
    expect(urls()).toEqual([
      'GET /api/v2/tags?is_template=false',
      'GET /api/v2/pipelines/p%2F1',
      'GET /api/v2/origins/o%3A1',
    ]);
    expect(sent.every((s) => s.key === null)).toBe(true);
  });

  it('reads the count of every item (not flow_count, one per task), and refuses an answer that is not the counts', async () => {
    answer = () => ({ actor: 'human:ana', count: 3, flow_count: 2, snooze_refresh_in_ms: null });
    await expect(queryClient.fetchQuery(flowCountQuery)).resolves.toEqual({ count: 3, wakeAt: null });
    expect(urls()).toEqual(['GET /api/v2/needs-you?count=true']);
    queryClient.clear();
    answer = () => ({ actor: 'human:ana', items: [] });
    await expect(queryClient.fetchQuery({ ...flowCountQuery, retry: false })).rejects.toThrow('without its counts');
  });
});

describe('a task list key', () => {
  // The keys these lists had before their params were typed: a boolean is written 'true', as in the URL, so cached
  // pages and the stream's patches still find them.
  it('keeps the string values the lists were cached under', () => {
    expect(pipelineTasksQuery('ops', { due: 'week' }).queryKey).toEqual([
      'tasks', 'list', { pipeline: 'ops', status: 'open', per_stage_limit: 50, counts: 'stage', brief: 'true', due: 'week' },
    ]);
    expect(taskHitsQuery('E-12', 5).queryKey).toEqual(['tasks', 'list', { search: 'E-12', limit: 5, brief: 'true', hits: 'true' }]);
  });

  it('sends the typed params on the wire while the cache keeps the written ones', async () => {
    answer = () => page;
    await queryClient.fetchQuery(pipelineTasksQuery('ops', {}));
    expect(urls()).toEqual(['GET /api/v2/tasks?pipeline=ops&status=open&per_stage_limit=50&counts=stage&brief=true']);
    expect(queryClient.getQueryData(['tasks', 'list', { pipeline: 'ops', status: 'open', per_stage_limit: 50, counts: 'stage', brief: 'true' }])).toEqual(page);
  });
});

describe('a task list query', () => {
  it('is checked against the spec by tsc', () => {
    // @ts-expect-error: `brief` is a boolean in the spec, not the string the URL carries
    const asText: TaskListParams = { brief: 'true' };
    // @ts-expect-error: the spec has no `pipline` parameter
    const misspelt: TaskListParams = { pipline: 'p1' };
    // @ts-expect-error: `limit` is a number
    const textLimit: TaskListParams = { limit: '500' };
    expect([asText, misspelt, textLimit]).toHaveLength(3);
  });
});

describe('task writes by operation', () => {
  it('moves many with its body and a fresh Idempotency-Key', async () => {
    answer = () => ({ batch_id: 'b1', moved: ['t1'], moved_unseen: 0, skipped: [] });
    await expect(moveMany(['t1'], 'done')).resolves.toEqual({ moved: ['t1'], movedUnseen: 0, skipped: { n: 0, why: '' } });
    expect(sent).toEqual([{ method: 'POST', url: '/api/v2/tasks/move', body: { ids: ['t1'], to: 'done' }, key: expect.any(String) }]);
  });

  it('removes a requester, path parts encoded', async () => {
    await removeRequester('t 1', 'r/1');
    expect(sent.filter((s) => s.method !== 'GET').map(({ key: _key, ...s }) => s)).toEqual([
      { method: 'POST', url: '/api/v2/tasks/t%201/requesters/r%2F1/delete', body: {} },
    ]);
    expect(sent.filter((s) => s.method !== 'GET').every((s) => !!s.key)).toBe(true);
  });
});

describe('Inbox snoozes', () => {
  it('snoozes a row at the version it was drawn at, with no read of the Inbox: a row that changed since is refused', async () => {
    const flow: Flow = {
      count: 1,
      items: [{ entries: [{ id: 'v1:r1', wait: 'r1', line: 'Ship it?', version: 'iv-drawn' }] }] as unknown as Flow['items'],
      requests: [{ id: 'access:a1', item_version: 'iv-access' }] as unknown as Flow['requests'],
    };
    queryClient.setQueryData(flowQuery.queryKey, flow);
    await snoozeForYou('v1:r1', '2026-12-07T08:00:00.000Z');
    await snoozeForYou('access:a1', '2026-12-07T08:00:00.000Z');
    await snoozeForYou('v9:r9', '2026-12-07T08:00:00.000Z', 'iv-undo');
    expect(urls().filter((u) => u.startsWith('GET'))).toEqual([]);
    expect(sent.map((s) => (s.body as { expected_version?: string }).expected_version)).toEqual(['iv-drawn', 'iv-access', 'iv-undo']);
  });
});
