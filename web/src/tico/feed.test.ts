import { QueryObserver } from '@tanstack/react-query';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { queryClient } from '@/data';
import { dispatch, HEAVY_GAP_MS, resetPatchState } from '@/live/patch';
import { ticoFeedQuery, type TicoFeed } from './feed';

// What reads Tico's feed again (GET /api/v2/assistant/feed): only a change that may move what it draws. Every task's
// events, a run's status line among them, used to read it again on every open page.

const EMPTY: TicoFeed = { tz: 'UTC', days: [], blockers: [] };
const HOLD = { id: 'notice:usage_limit:ops', line: 'ops is held', since: '2026-11-30T00:00:00Z', until: '2026-12-01T00:00:00Z', from_id: null, bot: 'ops', period: 'daily' };

beforeEach(() => {
  resetPatchState();
  queryClient.setQueryData(ticoFeedQuery.queryKey, EMPTY);
});

afterEach(() => {
  resetPatchState();
  queryClient.clear();
  vi.unstubAllGlobals();
});

/** Whether `events` of `topic` marked the feed for a read again; each case starts from a fresh read. */
function reads(topic: string, ...events: unknown[]): boolean {
  resetPatchState();
  queryClient.setQueryData(ticoFeedQuery.queryKey, queryClient.getQueryData(ticoFeedQuery.queryKey) ?? EMPTY);
  dispatch(topic, events);
  return !!queryClient.getQueryState(ticoFeedQuery.queryKey)?.isInvalidated;
}

const t = (status: string) => ({ id: 't1', status, pipeline_id: 'p1', stage_id: 's1' });

it('a task read again only when it finishes, opens again from done, or goes: never for its status line or an open move', () => {
  expect(reads('tasks', { seq: 1, id: 't1', kind: 'run', kinds: ['run'], task: t('done') }), 'a run moved its status line').toBe(false);
  expect(reads('tasks', { seq: 1, id: 't1', kind: 'update', kinds: ['update'], task: { ...t('open'), stage_id: 's2' } }), 'a stage move while open').toBe(false);
  expect(reads('tasks', { seq: 1, id: 't1', kind: 'update', kinds: ['update'], task: t('open'), was: { owner: 'bot:a', status: 'open' } }), 'a new owner').toBe(false);
  expect(reads('tasks', { seq: 1, id: 't1', kind: 'update', kinds: ['update'], task: t('done'), was: { owner: 'bot:a', status: 'open' } }), 'done').toBe(true);
  expect(reads('tasks', { seq: 1, id: 't1', kind: 'update', kinds: ['update'], task: t('open'), was: { owner: 'bot:a', status: 'done' } }), 'opened again').toBe(true);
  expect(reads('tasks', { seq: 1, id: 't1', kind: 'delete', kinds: ['delete'], gone: true }), 'deleted').toBe(true);
  expect(reads('tasks', { seq: 1, kind: 'bulk', bulk: true }), 'many at once').toBe(true);
  // one already done: only a change to what its line draws, or to whether it is drawn
  expect(reads('tasks', { seq: 1, id: 't1', kind: 'update', kinds: ['update'], task: { ...t('done'), title: 'Renamed' } }), 'renamed while done').toBe(true);
  expect(reads('tasks', { seq: 1, id: 't1', kind: 'tags', kinds: ['tags'], task: t('done') }), 'labelled while done').toBe(true);
  expect(reads('tasks', { seq: 1, id: 't1', kind: 'relation', kinds: ['relation'], task: t('done') }), 'a relation while done').toBe(false);
  expect(reads('tasks', { seq: 1, id: 't1', kind: 'link', kinds: ['link', 'files'], task: t('done') }), 'a link and a file while done').toBe(false);
});

it('a notice coming or going is read from its notice room, not from any other room', () => {
  expect(reads('threads', { thread_id: 'c1', kind: 'activity', thread: { id: 'c1', kind: 'notice' } })).toBe(true);
  expect(reads('threads', { thread_id: 'c2', kind: 'activity', thread: { id: 'c2', kind: 'chat' } })).toBe(false);
  expect(reads('threads', { thread_id: 'c1', kind: 'read' })).toBe(false);
});

it('Needs you moving reads the feed only when its holds may have: their count, or one the feed draws, moved', () => {
  expect(reads('needs', { by_kind: { task: 3 }, changed: ['t1'], removed: [] }), 'an ask came').toBe(false);
  expect(reads('needs', { by_kind: { task: 3, notice: 1 }, changed: [HOLD.id], removed: [] }), 'a hold began').toBe(true);
  expect(reads('needs', { by_kind: { task: 3 }, changed: null, removed: null }), 'too many moved to name').toBe(true);
  queryClient.setQueryData(ticoFeedQuery.queryKey, { ...EMPTY, blockers: [HOLD] });
  expect(reads('needs', { by_kind: { task: 2, notice: 1 }, changed: [], removed: ['t1'] }), 'an ask went, the hold stays').toBe(false);
  expect(reads('needs', { by_kind: { task: 2 }, changed: [], removed: [HOLD.id] }), 'the hold cleared').toBe(true);
  expect(reads('needs', { by_kind: { notice: 1 }, changed: [HOLD.id], removed: [] }), 'the hold moved (a new end)').toBe(true);
  expect(reads('needs', { count: 1, items: [{ id: HOLD.id, kind: 'notice' }] }), 'the whole list, the same hold').toBe(false);
});

it('a notice that comes while the first read is out is read after it, a gap after it settles: that read may have begun before it', async () => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'Date'] });
  queryClient.removeQueries({ queryKey: ticoFeedQuery.queryKey });
  const answers: ((r: Response) => void)[] = [];
  vi.stubGlobal('fetch', () => new Promise<Response>((done) => answers.push(done)));
  const answer = (feed: TicoFeed) => answers.shift()!(new Response(JSON.stringify(feed), { status: 200, headers: { 'Content-Type': 'application/json' } }));
  const shown = new QueryObserver(queryClient, ticoFeedQuery).subscribe(() => {});
  try {
    await vi.waitFor(() => expect(answers).toHaveLength(1));
    dispatch('threads', [{ thread_id: 'c1', kind: 'activity', thread: { id: 'c1', kind: 'notice' } }]);
    answer(EMPTY);
    await vi.advanceTimersByTimeAsync(HEAVY_GAP_MS - 100);
    expect(answers).toHaveLength(0);
    await vi.advanceTimersByTimeAsync(200);
    expect(answers).toHaveLength(1);
    answer({ ...EMPTY, blockers: [HOLD] });
    await vi.waitFor(() => expect(queryClient.getQueryData<TicoFeed>(ticoFeedQuery.queryKey)?.blockers).toEqual([HOLD]));
  } finally {
    shown();
    resetPatchState();
    vi.useRealTimers();
  }
});
