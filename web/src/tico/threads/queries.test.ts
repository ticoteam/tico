import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { queryClient } from '@/data';
import { ticoPowerQuery } from '@/tico/queries';
import { shownThread, type AsstThread } from './model';
import { asstArchivedQuery, asstThreadsKey, asstThreadsQuery, keysFor, MAX_PAGES, showChat } from './queries';
import { openNow, setOpenNow } from './state';
import { ticoRoomQuery } from '@/conversation/queries';

// The open list reads every page, so a thread past the first is still found by its id; the archived one reads a page
// at a time. Only the person's own threads with Tico, and only what changes a row, read a list again.

const th = (id: string, over: Partial<AsstThread> = {}): AsstThread => ({ id, title: id, ...over });
let asked: string[] = [];
let pages: Record<string, unknown> = {};

beforeEach(() => {
  asked = [];
  pages = {
    'archived=0': { threads: [th('main', { main: true }), th('a')], next_cursor: 'c1' },
    // `a` moved to this page while the first was read: it shows once
    'archived=0&cursor=c1': { threads: [th('a'), th('b', { title: '', name: 'Book the dentist' }), th('c', { title: '' })], next_cursor: 'c2' },
    'archived=0&cursor=c2': { threads: [th('far')], next_cursor: null },
    'archived=1': { threads: [th('old1', { archived_at: 'x' })], next_cursor: 'k1' },
    'archived=1&cursor=k1': { threads: [th('old2', { archived_at: 'x' })] },
  };
  vi.stubGlobal('fetch', async (url: string) => {
    const q = String(url).split('?')[1] ?? '';
    asked.push(q);
    return new Response(JSON.stringify(pages[q] ?? {}), { status: q in pages ? 200 : 404, headers: { 'Content-Type': 'application/json' } });
  });
});
afterEach(() => {
  queryClient.clear();
  vi.unstubAllGlobals();
});

it('reads every page of the open threads; a thread past the first page stays open', async () => {
  const list = await queryClient.fetchQuery(asstThreadsQuery);
  expect(list.map((t) => t.id)).toEqual(['main', 'a', 'b', 'c', 'far']);
  expect(asked).toEqual(['archived=0', 'archived=0&cursor=c1', 'archived=0&cursor=c2']);
  expect(shownThread(list, 'far')).toBe('far');
  // an untitled one reads as the server names it (its first message), else as a new thread
  expect(list.find((t) => t.id === 'b')?.title).toBe('Book the dentist');
  expect(list.find((t) => t.id === 'c')?.title).toBe('New thread');
});

it('stops at a cursor seen before, and after at most MAX_PAGES pages', async () => {
  pages['archived=0&cursor=c2'] = { threads: [th('far')], next_cursor: 'c1' };
  expect((await queryClient.fetchQuery(asstThreadsQuery)).map((t) => t.id)).toEqual(['main', 'a', 'b', 'c', 'far']);
  expect(asked).toHaveLength(3);
  queryClient.clear();
  asked = [];
  vi.stubGlobal('fetch', async (url: string) => {
    asked.push(String(url));
    return new Response(JSON.stringify({ threads: [th(`t${asked.length}`)], next_cursor: `k${asked.length}` }), { status: 200, headers: { 'Content-Type': 'application/json' } });
  });
  expect(await queryClient.fetchQuery(asstThreadsQuery)).toHaveLength(MAX_PAGES);
  expect(asked).toHaveLength(MAX_PAGES);
});

it('reads the archived threads a page at a time', async () => {
  const one = await queryClient.fetchInfiniteQuery(asstArchivedQuery);
  expect(one.pages.flatMap((p) => p.threads.map((t) => t.id))).toEqual(['old1']);
  // More: the next page, from where the first ended
  queryClient.removeQueries({ queryKey: asstArchivedQuery.queryKey });
  const two = await queryClient.fetchInfiniteQuery({ ...asstArchivedQuery, pages: 2 });
  expect(asked.slice(-2)).toEqual(['archived=1', 'archived=1&cursor=k1']);
  expect(two.pages.flatMap((p) => p.threads.map((t) => t.id))).toEqual(['old1', 'old2']);
});

it('reads a list again only for the person’s own threads with Tico, and only for what changes a row', () => {
  queryClient.setQueryData(asstThreadsKey(false), [th('main', { main: true }), th('a')]);
  queryClient.setQueryData(ticoPowerQuery.queryKey, { available: true, bot: 'assistant' } as never);
  const OPEN = asstThreadsKey(false);
  const BOTH = [asstThreadsKey(false), asstThreadsKey(true)];
  expect(keysFor({ thread_id: 'a', kind: 'renamed' })).toEqual([OPEN]);
  expect(keysFor({ thread_id: 'a', kind: 'activity' })).toEqual([OPEN]);
  expect(keysFor({ thread_id: 'a', kind: 'archived' })).toEqual(BOTH);
  // a status or a reaction changes no row
  expect(keysFor({ thread_id: 'a', kind: 'bot_status' })).toEqual([]);
  expect(keysFor({ thread_id: 'a', kind: 'reactions' })).toEqual([]);
  // anyone's new thread: nothing until it is a DM with Tico alone
  expect(keysFor({ thread_id: 'team', kind: 'created' })).toEqual([]);
  expect(keysFor({ thread_id: 'dm', kind: 'activity', thread: { dm_with: [{ actor: 'human:ana' }] } })).toEqual([]);
  expect(keysFor({ thread_id: 'mine', kind: 'activity', thread: { dm_with: [{ actor: 'bot:assistant' }] } })).toEqual([OPEN]);
  expect(keysFor({ thread_id: 'sub', kind: 'activity', thread: { parent_id: 'mine', dm_with: [{ actor: 'bot:assistant' }] } })).toEqual([]);
  // archived or brought back: both lists, for a thread of theirs alone
  expect(keysFor({ thread_id: 'team', kind: 'archived' })).toEqual([]);
  expect(keysFor({ thread_id: 'team', kind: 'unarchived' })).toEqual([]);
  expect(keysFor({ thread_id: 'a', kind: 'unarchived' })).toEqual(BOTH);
});

it('an ask in a thread Tico has not read yet: the list is read, then the thread shows; Main is the room; others stay', async () => {
  queryClient.setQueryData(ticoRoomQuery.queryKey, 'main');
  setOpenNow('a');
  await showChat('main');
  expect(openNow()).toBe(null);
  await showChat('far');
  expect(openNow()).toBe('far');
  await showChat('somebody-elses');
  expect(openNow()).toBe('far');
  setOpenNow(null);
});
