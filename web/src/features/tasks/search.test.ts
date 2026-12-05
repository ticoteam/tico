import { beforeAll, afterEach, describe, expect, it, vi } from 'vitest';
import { loadAllActions, registry, type Ctx } from '@/actions';
import { directoryQuery, queryClient, type Actor } from '@/data';
import type { SearchHit } from '@/search/define';
import { inOrder, listParams, pipelinesQuery, type Pipeline } from './queries';
import { NEW_TITLE, pipelinesSearch, sortOf, tasksSearch, validateRoadmapSearch, validateTasksSearch } from './search';

// every area's actions, as Search loads them on its first open
beforeAll(async () => {
  await loadAllActions();
});

// Made-up rows only.
const sig = () => new AbortController().signal;
const valid = (h: SearchHit) => registry.get(h.run.id)?.input.safeParse(h.run.input).success;
const pipeline: Pipeline = { id: 'p1', name: 'Garden', stages: [{ id: 's1', name: 'Sowing' }], owner: null, done: null, closed: null, mayChange: true };
const owner: Actor = { id: 'bot:helper', kind: 'agent', name: 'Seed Helper', hue: 3 };

afterEach(() => {
  vi.unstubAllGlobals();
  queryClient.clear();
});

describe('tasks search', () => {
  it('asks the server for the words and opens the task over the page, the hits as its list', async () => {
    queryClient.setQueryData(pipelinesQuery.queryKey, [pipeline]);
    queryClient.setQueryData(directoryQuery.queryKey, { actors: [owner], byId: { [owner.id]: owner } });
    const urls: string[] = [];
    vi.stubGlobal('fetch', async (url: string) => {
      urls.push(url);
      const tasks = [
        { id: 't7', number: 7, title: 'Frost dates', pipeline_id: 'p1', stage_id: 's1', owner_id: 'bot:helper' },
        { id: 't8', number: 8, title: 'Frost cloth', pipeline_id: null, stage_id: null, owner_id: null },
      ];
      return new Response(JSON.stringify({ tasks, cursor: 'c' }), { status: 200, headers: { 'Content-Type': 'application/json' } });
    });
    const hits = await tasksSearch.find('frost', sig());
    expect(new URL(urls[0]!, 'http://x').searchParams.get('search')).toBe('frost');
    expect(hits.map((h) => [h.title, h.meta, h.run])).toEqual([
      // opened over the page, with the search's hits as its list
      ['Frost dates', 'Sowing', { id: 'task.open', input: { task: 7, list: 'search:frost' } }],
      ['Frost cloth', undefined, { id: 'task.open', input: { task: 8, list: 'search:frost' } }],
    ]);
    expect(hits[0]!.lead).toMatchObject({ face: { initials: 'SH', bot: true } });
    expect(hits.map((h) => h.name)).toEqual(['#7', '#8']); // "7" or "#7" finds it by number
    expect(hits.every(valid)).toBe(true);
  });

  it('finds a pipeline by its name and opens its board', async () => {
    queryClient.setQueryData(pipelinesQuery.queryKey, [pipeline, { ...pipeline, id: 'p2', name: 'Seed orders' }]);
    const hits = await pipelinesSearch.find('garden', sig());
    expect(hits.map((h) => [h.title, h.run])).toEqual([['Garden', { id: 'tasks.open', input: { pipeline: 'p1' } }]]);
    expect(hits.every(valid)).toBe(true);
    expect(await pipelinesSearch.find('', sig())).toEqual([]);
  });

  it('finds a task by the id its board shows (G35001), by its exact number, first, and by the words as well', async () => {
    queryClient.setQueryData(pipelinesQuery.queryKey, [pipeline]);
    const asked: string[] = [];
    vi.stubGlobal('fetch', async (url: string) => {
      const params = new URL(url, 'http://x').searchParams;
      const words = params.get('search') ?? `number=${params.get('number')}`;
      if (url.startsWith('/api/v2/tasks?')) asked.push(words);
      const tasks = params.get('number') === '35001' ? [{ id: 't1', number: 35001, title: 'Frost dates', pipeline_id: 'p1', stage_id: 's1', owner_id: null }] : [];
      return new Response(JSON.stringify({ tasks }), { status: 200, headers: { 'Content-Type': 'application/json' } });
    });
    const hits = await tasksSearch.find('G35001', sig());
    expect(asked.sort()).toEqual(['G35001', 'number=35001']);
    expect(hits.map((h) => [h.title, h.name])).toEqual([['Frost dates', 'G35001']]);
    // words that only look like an id ("v2") are words
    asked.length = 0;
    await tasksSearch.find('v2', sig());
    expect(asked).toEqual(['v2']);
  });

  it('says which hits are done or closed, their number, and their pipeline for rows that share a title', async () => {
    queryClient.setQueryData(pipelinesQuery.queryKey, [pipeline]);
    vi.stubGlobal('fetch', async () => {
      const tasks = [
        { id: 't7', number: 7, title: 'Frost dates', status: 'open', pipeline_id: 'p1', stage_id: 's1', owner_id: null },
        { id: 't8', number: 8, title: 'Frost dates', status: 'done', pipeline_id: 'p1', stage_id: null, owner_id: null },
        { id: 't9', number: 9, title: 'Frost cloth', status: 'closed', pipeline_id: null, stage_id: null, owner_id: null },
      ];
      return new Response(JSON.stringify({ tasks }), { status: 200, headers: { 'Content-Type': 'application/json' } });
    });
    const hits = await tasksSearch.find('frost', sig());
    expect(hits.map((h) => [h.number, h.ended, h.aside])).toEqual([
      [7, undefined, 'Garden'],
      [8, 'done', 'Garden'],
      [9, 'closed', undefined],
    ]);
  });

  it('asks for the server’s search ranking, and reads the plain search from a server without it', async () => {
    queryClient.setQueryData(pipelinesQuery.queryKey, [pipeline]);
    queryClient.setQueryData(directoryQuery.queryKey, { actors: [], byId: {} });
    const asked: (string | null)[] = [];
    let ranks: 'yes' | 'no words' | 'unknown' = 'no words';
    vi.stubGlobal('fetch', async (url: string) => {
      const rank = new URL(url, 'http://x').searchParams.get('rank');
      if (url.startsWith('/api/v2/tasks?')) asked.push(rank);
      const json = { 'Content-Type': 'application/json' };
      if (rank && ranks === 'unknown')
        return new Response(JSON.stringify({ error: { code: 'filter', detail: 'Unknown filter: rank.' } }), { status: 422, headers: json });
      if (rank && ranks === 'no words')
        return new Response(JSON.stringify({ error: { code: 'rank', detail: 'rank=search is one page of a search' } }), { status: 422, headers: json });
      return new Response(JSON.stringify({ tasks: [{ id: 't7', number: 7, title: 'Frost dates', pipeline_id: null, stage_id: null, owner_id: null }] }), { status: 200, headers: json });
    });
    // words the server cannot rank: read plainly this once, ranked again the next time
    expect((await tasksSearch.find('--', sig())).map((h) => h.title)).toEqual(['Frost dates']);
    ranks = 'yes';
    await tasksSearch.find('frost', sig());
    expect(asked).toEqual(['search', null, 'search']);
    // a server from before the ranking: the plain search, and it is not asked for again
    asked.length = 0;
    ranks = 'unknown';
    expect((await tasksSearch.find('frost cloth', sig())).map((h) => h.title)).toEqual(['Frost dates']);
    await tasksSearch.find('frost dates', sig());
    expect(asked).toEqual(['search', null, null]);
  });

  it('finds nothing for no words, without asking', async () => {
    const fetch = vi.fn();
    vi.stubGlobal('fetch', fetch);
    expect(await tasksSearch.find(' ', sig())).toEqual([]);
    expect(fetch).not.toHaveBeenCalled();
  });
});

describe('the tasks address', () => {
  it('opens the New task box with the words search’s Add carries in the step’s state, not in the address', async () => {
    queryClient.setQueryData(pipelinesQuery.queryKey, [pipeline]);
    const navigate = vi.fn(async () => {});
    const ctx = { router: { navigate }, queryClient, via: 'search' } as unknown as Ctx;
    await registry.get('tasks.compose')!.run(ctx, { title: '  web sentry dsn  ' });
    expect(navigate).toHaveBeenCalledWith({ to: '/tasks/p1', search: { new: 1 }, state: { [NEW_TITLE]: 'web sentry dsn' } });
    navigate.mockClear();
    await registry.get('tasks.compose')!.run(ctx, {});
    expect(navigate).toHaveBeenCalledWith({ to: '/tasks/p1', search: { new: 1 } });
  });

  it('keeps new=1 (the New task box up) and inline editor panel on a pipeline, not on the Roadmap, and drops late', () => {
    expect(validateTasksSearch({ new: '1', q: 'frost', late: 'true' })).toEqual({ q: 'frost', new: 1 });
    expect(validateTasksSearch({ new: 'yes' })).toEqual({});
    expect(validateTasksSearch({ panel: 'pipeline' })).toEqual({ panel: 'pipeline' });
    expect(validateTasksSearch({ panel: 'new-pipeline' })).toEqual({ panel: 'new-pipeline' });
    expect(validateTasksSearch({ panel: 'stage:review' })).toEqual({ panel: 'stage:review' });
    expect(validateTasksSearch({ panel: 'bogus' })).toEqual({});
    expect(validateRoadmapSearch({ new: '1', panel: 'pipeline', late: 'true' })).toEqual({});
  });
});

describe('a list’s sort', () => {
  it('is the list’s own, Priority, newest or oldest; the board’s order is the default and names none; a board’s address never takes one', () => {
    expect(sortOf({ sort: 'newest' })).toBe('newest');
    expect(sortOf({ sort: 'oldest' })).toBe('oldest');
    expect(sortOf({ sort: 'priority' })).toBe('priority');
    expect(sortOf({ sort: 'board' })).toBeUndefined();
    expect(sortOf({ sort: 'sideways' })).toBeUndefined();
    expect(validateTasksSearch({ sort: 'newest' })).not.toHaveProperty('sort');
  });

  it('asks the server for it, so its pages come in that order; Priority asks for the server’s own', () => {
    expect(listParams('p1', { sort: 'newest' }).sort).toBe('newest');
    expect(listParams('p1', { sort: 'oldest' }).sort).toBe('oldest');
    expect(listParams('p1', { sort: 'priority' })).not.toHaveProperty('sort');
    expect(listParams('p1', {})).not.toHaveProperty('sort');
  });

  it('draws rows by when they were made, a row with no date first in Oldest, as the server pages them', () => {
    const rows = [
      { id: 'b', created_at: '2026-11-02T00:00:00Z' },
      { id: 'a', created_at: '2026-11-02T00:00:00Z' },
      { id: 'c', created_at: undefined },
      { id: 'd', created_at: '2026-11-01T00:00:00Z' },
    ];
    expect(inOrder(rows, 'oldest').map((r) => r.id)).toEqual(['c', 'd', 'a', 'b']);
    expect(inOrder(rows, 'newest').map((r) => r.id)).toEqual(['b', 'a', 'd', 'c']);
    expect(inOrder(rows, undefined)).toBe(rows);
  });
});
