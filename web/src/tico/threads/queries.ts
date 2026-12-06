// The person's threads with Tico: the list (open, every page; archived, a page at a time as it is looked at), a new
// one, rename and archive. A thread's messages are the conversation's own (Conversation reads its timeline by id; a
// message to Tico names its thread, conversation/queries.ts post). Kept fresh by the stream's `threads` events, never
// polled.
import { infiniteQueryOptions, queryOptions, type InfiniteData } from '@tanstack/react-query';
import { api } from '@/api/client';
import { ticoRoomQuery } from '@/conversation/queries';
import { queryClient, write } from '@/data';
import { onRefetch } from '@/live';
import { readPref, writePref } from '@/prefs';
import { ticoPowerQuery } from '@/tico/queries';
import type { AsstThread } from './model';
import { setOpenNow } from './state';

const enc = encodeURIComponent;

export const asstThreadsRoot = ['assistant', 'threads'] as const;
export const asstThreadsKey = (archived: boolean) => [...asstThreadsRoot, archived ? 'archived' : 'open'] as const;

export interface ThreadsPage {
  threads: AsstThread[];
  next_cursor?: string | null;
}
type Archived = InfiniteData<ThreadsPage, string | null>;

const page = (archived: boolean, cursor: string | null, signal?: AbortSignal) =>
  api.get<ThreadsPage>(`/api/v2/assistant/threads?archived=${archived ? 1 : 0}${cursor ? `&cursor=${enc(cursor)}` : ''}`, { signal });

/* A thread is untitled until the server names it: this device names one it started after its first message
   (createThread), and one started elsewhere is a new thread. */
const NAMES = 'tico.names.v1';
const named = (t: AsstThread): AsstThread => (t.title ? t : { ...t, title: readPref<Record<string, string>>(NAMES, {})[t.id] || 'New thread' });

/** The caller's open Assistant threads, Main among them: every page, so a thread is found by its id however many
    there are. */
export const asstThreadsQuery = queryOptions({
  queryKey: asstThreadsKey(false),
  queryFn: async ({ signal }): Promise<AsstThread[]> => {
    const out: AsstThread[] = [];
    let cursor: string | null = null;
    do {
      const p: ThreadsPage = await page(false, cursor, signal);
      out.push(...p.threads);
      cursor = p.next_cursor && p.next_cursor !== cursor ? p.next_cursor : null;
    } while (cursor);
    return out.map(named);
  },
});

/** The archived ones, a page at a time: read only while they are looked at (the dock's Archived, the phone's). */
export const asstArchivedQuery = infiniteQueryOptions({
  queryKey: asstThreadsKey(true),
  queryFn: async ({ pageParam, signal }): Promise<ThreadsPage> => {
    const p = await page(true, pageParam, signal);
    return { ...p, threads: p.threads.map(named) };
  },
  initialPageParam: null as string | null,
  getNextPageParam: (p) => p.next_cursor ?? null,
});

const held = (id: string) => ({
  open: !!queryClient.getQueryData<AsstThread[]>(asstThreadsKey(false))?.some((t) => t.id === id),
  archived: !!queryClient.getQueryData<Archived>(asstThreadsKey(true))?.pages.some((p) => p.threads.some((t) => t.id === id)),
});

/** What changes a thread's row: its name, archived or back, its visibility, a message in it, read. */
const ROW_KINDS = new Set(['renamed', 'archived', 'unarchived', 'audience', 'tainted', 'activity', 'read', 'members']);

export interface ThreadEvent {
  thread_id?: string;
  kind?: string;
  thread?: { parent_id?: string | null; dm_with?: { actor: string }[] };
}

/** The lists a `threads` event reads again. Only the person's own threads with Tico, and only for what changes a row:
    the list that holds the thread (both, as one moves between them). A thread neither holds is theirs once it is a DM
    with Tico alone: one started on another device shows with its first message (its `activity`); one brought back
    there reads the open list. Every other thread's events read nothing. */
export function keysFor(e: ThreadEvent): (readonly string[])[] {
  const id = e.thread_id;
  if (!id || !e.kind || !ROW_KINDS.has(e.kind)) return [];
  const at = held(id);
  if (e.kind === 'archived' || e.kind === 'unarchived') return at.open || at.archived || e.kind === 'unarchived' ? [asstThreadsKey(false), asstThreadsKey(true)] : [];
  if (at.open || at.archived) return [asstThreadsKey(at.archived && !at.open)];
  if (e.kind !== 'activity' || !e.thread || e.thread.parent_id) return [];
  const bot = queryClient.getQueryData(ticoPowerQuery.queryKey)?.bot;
  const dm = e.thread.dm_with ?? [];
  return bot && dm.length === 1 && dm[0]!.actor === `bot:${bot}` ? [asstThreadsKey(false)] : [];
}
onRefetch<ThreadEvent>('threads', keysFor);

/** Starts an untitled thread (`key`, its idempotency key: a retry of the same start makes one thread), named on this
    device `name` until the server names it; resolves with it, already in the open list. */
export async function createThread(key: string, name: string): Promise<AsstThread> {
  const made = await api.post<AsstThread>('/api/v2/assistant/threads', {}, { idempotencyKey: key });
  if (!made.title && name) writePref(NAMES, { ...readPref<Record<string, string>>(NAMES, {}), [made.id]: name });
  queryClient.setQueryData<AsstThread[]>(asstThreadsKey(false), (d) => [named(made), ...(d ?? []).filter((t) => t.id !== made.id)]);
  void queryClient.invalidateQueries({ queryKey: asstThreadsKey(false) });
  return made;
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

/** Shows the person's own thread `chat` in Tico (a question waiting at one of its messages): Main is its room. Any
    other chat is left alone. */
export function showChat(chat: string): void {
  if (chat === queryClient.getQueryData(ticoRoomQuery.queryKey)) setOpenNow(null);
  else if (queryClient.getQueryData<AsstThread[]>(asstThreadsKey(false))?.some((t) => t.id === chat && !t.main)) setOpenNow(chat);
}
