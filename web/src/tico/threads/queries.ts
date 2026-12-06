// The person's threads with Tico: the list (open and snoozed, every page; archived, a page at a time as it is looked
// at), a new one, rename, snooze and archive. A thread's messages are the conversation's own (Conversation reads its timeline by id; a
// message to Tico names its thread, conversation/queries.ts post). Kept fresh by the stream's `threads` events, never
// polled.
import { infiniteQueryOptions, queryOptions, type InfiniteData } from '@tanstack/react-query';
import { api, operation } from '@/api/client';
import { ticoRoomQuery } from '@/conversation/queries';
import { queryClient, write } from '@/data';
import { onRefetch } from '@/live';
import { ticoPowerQuery } from '@/tico/queries';
import type { AsstThread } from './model';
import { setOpenNow } from './state';

const enc = encodeURIComponent;

export const asstThreadsRoot = ['assistant', 'threads'] as const;
export const asstThreadsKey = (archived: boolean) => [...asstThreadsRoot, archived ? 'archived' : 'open'] as const;
export const asstSnoozedKey = [...asstThreadsRoot, 'snoozed'] as const;

export interface ThreadsPage {
  threads: AsstThread[];
  next_cursor?: string | null;
}
type Archived = InfiniteData<ThreadsPage, string | null>;

const page = (list: 'archived=0' | 'archived=1' | 'snoozed=1', cursor: string | null, signal?: AbortSignal) =>
  api.get<ThreadsPage>(`/api/v2/assistant/threads?${list}${cursor ? `&cursor=${enc(cursor)}` : ''}`, { signal });

/* An untitled thread reads as the server names it: by its first message. */
const named = (t: AsstThread): AsstThread => (t.title ? t : { ...t, title: t.name || 'New thread' });

/** How many pages of open threads are read at most: a server that kept answering with more would stop here. */
export const MAX_PAGES = 40;

/** Every page of one list. A thread that moved to a later page while they were read shows once; a cursor seen before
    ends it. */
async function every(list: 'archived=0' | 'snoozed=1', signal?: AbortSignal): Promise<AsstThread[]> {
  const out = new Map<string, AsstThread>();
  const seen = new Set<string>();
  let cursor: string | null = null;
  for (let n = 0; n < MAX_PAGES; n++) {
    const p: ThreadsPage = await page(list, cursor, signal);
    for (const t of p.threads) if (!out.has(t.id)) out.set(t.id, named(t));
    cursor = p.next_cursor ?? null;
    if (!cursor || seen.has(cursor)) break;
    seen.add(cursor);
  }
  return [...out.values()];
}

/** The caller's open Assistant threads, Main among them (a snoozed one is not): every page, so a thread is found by
    its id however many there are. */
export const asstThreadsQuery = queryOptions({
  queryKey: asstThreadsKey(false),
  queryFn: ({ signal }): Promise<AsstThread[]> => every('archived=0', signal),
});

/** setTimeout's longest wait; a later wake is waited for in steps. */
const LONGEST = 2 ** 31 - 1;
let wake: ReturnType<typeof setTimeout> | undefined;

/** The snoozed ones, every page. A snooze that ends early (a message in its thread) comes with the stream's
    `threads` event; one that ends at its time, with the one timer set here to the soonest end, which reads both lists
    again. */
export const asstSnoozedQuery = queryOptions({
  queryKey: asstSnoozedKey,
  queryFn: async ({ signal }): Promise<AsstThread[]> => {
    const list = await every('snoozed=1', signal);
    clearTimeout(wake);
    const soonest = Math.min(...list.map((t) => Date.parse(t.snoozed_until ?? '') || Infinity));
    if (soonest !== Infinity) wake = setTimeout(() => void queryClient.invalidateQueries({ queryKey: asstThreadsRoot }), Math.min(LONGEST, Math.max(0, soonest - Date.now()) + 1000));
    return list;
  },
});

/** The archived ones, a page at a time: read only while they are looked at (the dock's Archived, the phone's). */
export const asstArchivedQuery = infiniteQueryOptions({
  queryKey: asstThreadsKey(true),
  queryFn: async ({ pageParam, signal }): Promise<ThreadsPage> => {
    const p = await page('archived=1', pageParam, signal);
    return { ...p, threads: p.threads.map(named) };
  },
  initialPageParam: null as string | null,
  getNextPageParam: (p) => p.next_cursor ?? null,
});

const held = (id: string) => ({
  open: !!queryClient.getQueryData<AsstThread[]>(asstThreadsKey(false))?.some((t) => t.id === id),
  snoozed: !!queryClient.getQueryData<AsstThread[]>(asstSnoozedKey)?.some((t) => t.id === id),
  archived: !!queryClient.getQueryData<Archived>(asstThreadsKey(true))?.pages.some((p) => p.threads.some((t) => t.id === id)),
});

/** What changes a thread's row: its name, archived or back, its visibility, a message in it, read. */
const ROW_KINDS = new Set(['renamed', 'archived', 'unarchived', 'audience', 'tainted', 'activity', 'read', 'members']);

export interface ThreadEvent {
  thread_id?: string;
  kind?: string;
  thread?: { parent_id?: string | null; dm_with?: { actor: string }[] };
}

/** Whether an event's thread, held by neither list, is the person's with Tico: a root DM with Tico alone (an
    `activity` event says so; no other kind carries it). */
function mine(e: ThreadEvent): boolean {
  const bot = queryClient.getQueryData(ticoPowerQuery.queryKey)?.bot;
  const dm = e.thread?.dm_with ?? [];
  return !!e.thread && !e.thread.parent_id && !!bot && dm.length === 1 && dm[0]!.actor === `bot:${bot}`;
}

/** The lists a `threads` event reads again. Only the person's own threads with Tico, and only for what changes a row:
    the list that holds the thread (both, as one moves between them). A thread no list holds counts once it is shown
    to be theirs (`mine`): one started on another device shows with its first message. A snoozed one's message ends
    its snooze, so it is read in the open list again too. Every other thread's events read nothing. */
export function keysFor(e: ThreadEvent): (readonly string[])[] {
  const id = e.thread_id;
  if (!id || !e.kind || !ROW_KINDS.has(e.kind)) return [];
  const at = held(id);
  const known = at.open || at.snoozed || at.archived || mine(e);
  if (!known) return [];
  if (e.kind === 'archived' || e.kind === 'unarchived') return [asstThreadsKey(false), asstThreadsKey(true), ...(at.snoozed ? [asstSnoozedKey] : [])];
  if (at.snoozed) return [asstThreadsKey(false), asstSnoozedKey];
  return [asstThreadsKey(at.archived && !at.open)];
}
onRefetch<ThreadEvent>('threads', keysFor);

/** Starts an untitled thread (`key`, its idempotency key: a retry of the same start makes one thread); resolves with
    it, already in the open list, shown as `name` (its first message's start) until the list reads again: the stream
    reads it once that message is in, and the server names it by that message. */
export async function createThread(key: string, name: string): Promise<AsstThread> {
  const made = await api.post<AsstThread>('/api/v2/assistant/threads', {}, { idempotencyKey: key });
  const shown = { ...made, title: made.title || name || 'New thread' };
  queryClient.setQueryData<AsstThread[]>(asstThreadsKey(false), (d) => [shown, ...(d ?? []).filter((t) => t.id !== made.id)]);
  return shown;
}

export function renameThread(id: string, title: string): Promise<unknown> {
  return write({
    key: asstThreadsKey(false),
    optimistic: (d: AsstThread[] | undefined) => d?.map((t) => (t.id === id ? { ...t, title } : t)),
    send: (idempotencyKey) => api.patch(`/api/v2/threads/${enc(id)}`, { title }, { idempotencyKey }),
  });
}

const dropOpen = (d: AsstThread[] | undefined, id: string) => d?.filter((x) => x.id !== id);
const dropArchived = (d: Archived | undefined, id: string) => d && { ...d, pages: d.pages.map((p) => ({ ...p, threads: p.threads.filter((x) => x.id !== id) })) };

/** Archives a thread (Main never: the server refuses it), or brings it back. The row stays, busy (the caller's), until
    the server takes it; only then does it move from one list to the other. */
export async function archiveThread(t: AsstThread, archived: boolean): Promise<void> {
  const send = (idempotencyKey: string) => api.patch(`/api/v2/threads/${enc(t.id)}`, { archived }, { idempotencyKey });
  if (archived) await write({ key: asstThreadsKey(false), wait: true, optimistic: (d: AsstThread[] | undefined) => dropOpen(d, t.id), send });
  else await write({ key: asstThreadsKey(true), wait: true, optimistic: (d: Archived | undefined) => dropArchived(d, t.id), send });
  const moved = { ...t, archived_at: archived ? new Date().toISOString() : null };
  if (archived)
    queryClient.setQueryData<Archived>(asstThreadsKey(true), (d) =>
      d?.pages.length ? { ...d, pages: [{ ...d.pages[0]!, threads: [moved, ...d.pages[0]!.threads] }, ...d.pages.slice(1)] } : d,
    );
  else queryClient.setQueryData<AsstThread[]>(asstThreadsKey(false), (d) => (d ? [moved, ...dropOpen(d, t.id)!] : d));
  void queryClient.invalidateQueries({ queryKey: asstThreadsRoot });
}

/** Snoozes a thread until `until` (Main never: the server refuses it), or with null brings it back. Like archive, the
    row stays, busy (the caller's), until the server takes it; only then does it move from one list to the other. */
export async function snoozeThread(t: AsstThread, until: string | null): Promise<void> {
  const send = (idempotencyKey: string) => operation('POST /api/v2/assistant/threads/{thread_id}/snooze', { path: { thread_id: t.id }, body: { until } }, { idempotencyKey });
  const from = until ? asstThreadsKey(false) : asstSnoozedKey;
  const to = until ? asstSnoozedKey : asstThreadsKey(false);
  const done = await write({ key: from, wait: true, optimistic: (d: AsstThread[] | undefined) => dropOpen(d, t.id), send });
  const moved = { ...t, snoozed_until: done.snoozed_until ?? null };
  queryClient.setQueryData<AsstThread[]>(to, (d) => (d ? [moved, ...dropOpen(d, t.id)!] : d));
  void queryClient.invalidateQueries({ queryKey: asstThreadsRoot });
}

/** Shows the person's own thread `chat` in Tico (a question waiting at one of its messages): Main is its room. The
    list is read if it does not hold `chat` (Tico folded since, or the thread started elsewhere); any other chat is
    left alone. */
export async function showChat(chat: string): Promise<void> {
  if (chat === queryClient.getQueryData(ticoRoomQuery.queryKey)) return setOpenNow(null);
  const has = (l: AsstThread[] | undefined) => !!l?.some((t) => t.id === chat && !t.main);
  if (has(queryClient.getQueryData<AsstThread[]>(asstThreadsKey(false))) || has(await queryClient.fetchQuery({ ...asstThreadsQuery, staleTime: 30_000 }).catch(() => undefined))) setOpenNow(chat);
}
