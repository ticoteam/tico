import { ApiError } from '@/api/client';
import { keys, queryClient } from '@/data';
import { describe, expect, it } from 'vitest';
import { applyThreadEvents, mentionMayHaveMoved, patchThreadList, type ThreadListData, type ThreadListRow } from './patch';

const at = (min: number) => new Date(Date.UTC(2026, 0, 1, 12, min)).toISOString();
const row = (id: string, min: number, extra: Partial<ThreadListRow> & { title?: string } = {}) => ({ id, title: `Thread ${id}`, last_message_at: at(min), ...extra });
type Row = ReturnType<typeof row>;
const list = (...rows: Row[]): ThreadListData<Row> => ({ pages: [{ rows, next: null }], pageParams: [null] });
const ids = (d: ThreadListData<Row> | null) => d?.pages.flatMap((p) => p.rows.map((t) => t.id));

describe('the Threads list from the threads topic', () => {
  it('keeps a refused list hidden when a thread is renamed, until the list is fetched again', async () => {
    const key = keys.threads.list();
    const denied = new ApiError(403, 'forbidden', 'No access', false);
    const cached = list(row('public', 5), row('private', 1));
    queryClient.setQueryData(key, cached);
    try {
      await expect(queryClient.fetchQuery({
        queryKey: key,
        queryFn: () => Promise.reject(denied),
        staleTime: 0,
        retry: false,
      })).rejects.toBe(denied);
      applyThreadEvents([{ kind: 'renamed', thread_id: 'public', root_id: 'public', thread: row('public', 5, { title: 'Renamed' }) }]);
      expect(queryClient.getQueryState(key)?.error).toBe(denied);

      const allowed = list(row('public', 5, { title: 'Renamed' }));
      await queryClient.fetchQuery({ queryKey: key, queryFn: () => Promise.resolve(allowed) });
      expect(queryClient.getQueryState(key)?.status).toBe('success');
      expect(queryClient.getQueryData(key)).toEqual(allowed);
    } finally {
      queryClient.removeQueries({ queryKey: key, exact: true });
    }
  });

  it('moves a thread with new activity to the top and shows its unread count', () => {
    const next = patchThreadList(list(row('a', 5), row('b', 1)), { kind: 'activity', thread_id: 'b', root_id: 'b', unread_count: 3, thread: { id: 'b', last_message_at: at(9) } });
    expect(ids(next)).toEqual(['b', 'a']);
    expect(next?.pages[0]?.rows[0]?.me?.unread).toBe(3);
  });

  it('asks for a read when activity comes for a thread it never held and cannot place', () => {
    expect(patchThreadList(list(row('a', 5)), { kind: 'activity', thread_id: 'x/sub', root_id: 'x' })).toBeNull();
  });

  it('takes an archived thread out and puts a renamed one right in place', () => {
    const start = list(row('a', 5), row('b', 1));
    expect(ids(patchThreadList(start, { kind: 'archived', thread_id: 'a', root_id: 'a' }))).toEqual(['b']);
    const renamed = patchThreadList(start, { kind: 'renamed', thread_id: 'b', root_id: 'b', thread: { ...row('b', 1), title: 'Launch plan' } });
    expect(renamed?.pages[0]?.rows.find((t) => t.id === 'b')?.title).toBe('Launch plan');
  });

  it('asks for a list read on every attention event, and on activity in a marked thread', () => {
    const start = list(row('plain', 5), row('task', 4, { task_id: 'k1' }), row('marked', 3, { mentioned: true }));
    const moved = (kind: string, id: string) => mentionMayHaveMoved(start, { kind, thread_id: id, root_id: id });
    expect(['task', 'marked', 'new', 'plain'].map((id) => moved('attention', id))).toEqual([true, true, true, true]);
    expect(['marked', 'task', 'plain'].map((id) => moved('activity', id))).toEqual([true, false, false]);
    expect(patchThreadList(start, { kind: 'attention', thread_id: 'task', root_id: 'task' })).toBe(start);
  });

  it('clears the unread count on read, and leaves the list as it was when nothing changed', () => {
    const start = list(row('a', 5, { me: { unread: 4 } }));
    expect(patchThreadList(start, { kind: 'read', thread_id: 'a', root_id: 'a', last_read_seq: 9 })?.pages[0]?.rows[0]?.me?.unread).toBe(0);
    expect(patchThreadList(start, { kind: 'counters', thread_id: 'zz', root_id: 'zz' })).toBe(start);
  });

  it('adds activity unread_count as a delta on held rows and sets it on newly added rows', () => {
    const held = list(row('a', 5, { me: { unread: 2 } }));
    const bumped = patchThreadList(held, { kind: 'activity', thread_id: 'a', root_id: 'a', unread: true, unread_count: 1, thread: { id: 'a', last_message_at: at(9) } });
    expect(bumped?.pages[0]?.rows[0]?.me?.unread).toBe(3);

    const added = patchThreadList(list(row('a', 5)), { kind: 'activity', thread_id: 'b', root_id: 'b', unread: true, unread_count: 2, thread: { id: 'b', last_message_at: at(10) } });
    expect(added?.pages[0]?.rows[0]?.id).toBe('b');
    expect(added?.pages[0]?.rows[0]?.me?.unread).toBe(2);
  });

  it('removes a thread on members gone, reads nested counters, updates pinned, and asks for a read on ranked', () => {
    const start = list(row('a', 5, { last_seq: 1, last_unread_seq: 1 }), row('b', 1));
    expect(ids(patchThreadList(start, { kind: 'members', thread_id: 'a', gone: true }))).toEqual(['b']);

    const counted = patchThreadList(start, { kind: 'counters', thread_id: 'a', root_id: 'a', counters: { last_seq: 9, last_unread_seq: 7 } });
    expect(counted?.pages[0]?.rows[0]).toMatchObject({ id: 'a', last_seq: 9, last_unread_seq: 7 });

    const pinned = patchThreadList(start, { kind: 'pinned', thread_id: 'a', root_id: 'a', pinned: true, pinned_for_everyone: true });
    expect(pinned?.pages[0]?.rows[0]).toMatchObject({ id: 'a', pinned: true, pinned_for_everyone: true });

    expect(patchThreadList(start, { kind: 'ranked', thread_id: 'a', root_id: 'a' })).toBeNull();
  });
});
