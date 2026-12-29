import { ApiError } from '@/api/client';
import { keys, queryClient } from '@/data';
import { afterEach, beforeAll, describe, expect, it } from 'vitest';
import { threadLost } from '@/data/lostThreads';
import { dispatch, installPatchers, resetPatchState } from './patch';

// The `threads` topic only says what moved: the list, Catch up and a thread's view are the server's to answer (its
// ranks, unread counts, @ marks), so each reads again and none is spliced here.

const list = { pages: [{ rows: [{ id: 'a', title: 'Thread a', me: { unread: 2 } }], next: null }], pageParams: [null] };
const view = { id: 'a', title: 'Thread a', members: { members: [] } };
const catchUp = { count: 1, ids: ['a'], mentions: [], dms: [{ id: 'a', with: 'human:p2' }] };

/** The cache held, one event of the topic, and which of the list, Catch up and the view are marked to read again. */
function stale(event: Record<string, unknown>): [boolean, boolean, boolean] {
  resetPatchState();
  queryClient.setQueryData(keys.threads.list(), list);
  queryClient.setQueryData(keys.threads.catchUp(), catchUp);
  queryClient.setQueryData(keys.threads.view('a'), view);
  dispatch('threads', [{ thread_id: 'a', root_id: 'a', ...event }]);
  const marked = (key: readonly unknown[]) => !!queryClient.getQueryState(key)?.isInvalidated;
  return [marked(keys.threads.list()), marked(keys.threads.catchUp()), marked(keys.threads.view('a'))];
}

beforeAll(() => installPatchers());
afterEach(() => {
  resetPatchState();
  queryClient.clear();
});

describe('the Threads list, Catch up and a view from the threads topic', () => {
  it('read again on a change that moves them, and keep what they hold until the server answers', () => {
    // [list, Catch up, view]
    expect(stale({ kind: 'activity', unread: true, unread_count: 1, thread: { id: 'a' } }), 'a message').toEqual([true, true, false]);
    expect(stale({ kind: 'read', last_read_seq: 9 }), 'read').toEqual([true, true, false]);
    expect(stale({ kind: 'archived', thread: { id: 'a' } }), 'archived').toEqual([true, true, true]);
    for (const kind of ['renamed', 'members', 'audience', 'pinned', 'sub_thread'])
      expect(stale({ kind, thread: { id: 'a' } }), kind).toEqual([true, false, true]);
    for (const kind of ['counters', 'ranked']) expect(stale({ kind }), kind).toEqual([true, false, false]);
    // an @ of the reader, an edit that adds one too, moves Catch up's Dot
    expect(stale({ kind: 'attention' }), 'attention').toEqual([true, true, false]);
    // nothing spliced in place: the rows, the Dots and the view are as the server last gave them
    expect(queryClient.getQueryData(keys.threads.list())).toBe(list);
    expect(queryClient.getQueryData(keys.threads.catchUp())).toBe(catchUp);
    expect(queryClient.getQueryData(keys.threads.view('a'))).toBe(view);
  });

  it("read the Inbox's count again on read, archived, attention, or DM activity, and never on generic activity or its cards", () => {
    const moved = (event: Record<string, unknown>) => {
      resetPatchState();
      queryClient.setQueryData(['inbox', 'count'], { count: 2 });
      queryClient.setQueryData(['inbox', 'list', 'all', 'open'], { pages: [], pageParams: [] });
      dispatch('threads', [{ thread_id: 'a', root_id: 'a', ...event }]);
      const marked = (key: readonly unknown[]) => !!queryClient.getQueryState(key)?.isInvalidated;
      return [marked(['inbox', 'count']), marked(['inbox', 'list', 'all', 'open'])];
    };
    for (const kind of ['read', 'archived', 'attention']) expect(moved({ kind }), kind).toEqual([true, false]);
    expect(moved({ kind: 'activity', thread: { audience: 'personal', dm_with: [{ actor: 'human:p2' }] } }), 'DM activity').toEqual([true, false]);
    expect(moved({ kind: 'activity', dm: true }), 'explicit dm activity').toEqual([true, false]);
    expect(moved({ kind: 'activity', attention: true }), 'attention activity').toEqual([true, false]);
    // Generic bot/company/task thread activity must not hammer GET /api/v2/inbox/count.
    expect(moved({ kind: 'activity' }), 'generic activity').toEqual([false, false]);
    expect(moved({ kind: 'activity', thread: { audience: 'task' } }), 'task thread activity').toEqual([false, false]);
    expect(moved({ kind: 'activity', thread: { audience: 'company' } }), 'company thread activity').toEqual([false, false]);
    for (const kind of ['renamed', 'counters', 'reactions', 'bot_status']) expect(moved({ kind }), kind).toEqual([false, false]);
  });

  it('leave them alone for what no row holds: reactions, routing, the agents at work, a call', () => {
    for (const kind of ['reactions', 'routed', 'bot_status', 'call.ring']) expect(stale({ kind }), kind).toEqual([false, false, false]);
  });

  it('drop a thread the reader lost at once, its view, its row and its Dot, and read the list and Catch up again', () => {
    const [read, caught] = stale({ kind: 'members', gone: true });
    expect(queryClient.getQueryData(keys.threads.view('a'))).toBeUndefined();
    expect(queryClient.getQueryData<typeof list>(keys.threads.list())?.pages[0]?.rows).toEqual([]);
    expect(queryClient.getQueryData(keys.threads.catchUp())).toEqual({ count: 0, ids: [], mentions: [], dms: [] });
    expect([read, caught]).toEqual([true, true]);
  });

  it("take a lost thread's card out of every Inbox page at once and read the Inbox again", () => {
    const card = (id: string) => ({ item_ref: `thread:${id}`, lane: 'threads', title: `Thread ${id}` });
    const inbox = (items: object[]) => ({ pages: [{ items, next_cursor: 'c1' }, { items: [card('c')], next_cursor: null }], pageParams: [null, 'c1'] });
    const all = ['inbox', 'list', 'all', 'main'];
    const threads = ['inbox', 'list', 'threads', 'main'];
    queryClient.setQueryData(all, inbox([card('a'), card('b')]));
    queryClient.setQueryData(threads, inbox([card('a')]));
    expect(threadLost('a')).toBe(false);
    stale({ kind: 'members', gone: true });
    const refs = (key: string[]) => queryClient.getQueryData<ReturnType<typeof inbox>>(key)?.pages.map((p) => p.items.map((i) => (i as { item_ref: string }).item_ref));
    expect(refs(all)).toEqual([['thread:b'], ['thread:c']]);
    expect(refs(threads)).toEqual([[], ['thread:c']]);
    expect(queryClient.getQueryState(all)?.isInvalidated).toBe(true);
    expect(threadLost('a')).toBe(true);
  });

  it('keep a refused list refused when a thread changes, until the list is read again', async () => {
    const key = keys.threads.list();
    const denied = new ApiError(403, 'forbidden', 'No access', false);
    queryClient.setQueryData(key, list);
    await expect(queryClient.fetchQuery({ queryKey: key, queryFn: () => Promise.reject(denied), staleTime: 0, retry: false })).rejects.toBe(denied);
    dispatch('threads', [{ kind: 'renamed', thread_id: 'a', root_id: 'a', thread: { id: 'a', title: 'Renamed' } }]);
    dispatch('threads', [{ kind: 'members', thread_id: 'a', gone: true }]);
    expect(queryClient.getQueryState(key)?.error).toBe(denied);
    const allowed = { pages: [{ rows: [{ id: 'a', title: 'Renamed' }], next: null }], pageParams: [null] };
    await queryClient.fetchQuery({ queryKey: key, queryFn: () => Promise.resolve(allowed) });
    expect(queryClient.getQueryState(key)?.status).toBe('success');
    expect(queryClient.getQueryData(key)).toEqual(allowed);
  });
});
