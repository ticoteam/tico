// The person's threads with Tico: the list (open or archived), a new one, rename and archive. A thread's messages are
// the conversation's own (Conversation reads its timeline by id; a message to Tico names its thread, conversation/
// queries.ts post). Kept fresh by the stream's `threads` events, never polled.
import { queryOptions } from '@tanstack/react-query';
import { api, ApiError } from '@/api/client';
import { queryClient, write } from '@/data';
import { onRefetch } from '@/live';
import type { AsstThread } from './model';

const enc = encodeURIComponent;

export const asstThreadsRoot = ['assistant', 'threads'] as const;
export const asstThreadsKey = (archived: boolean) => [...asstThreadsRoot, archived ? 'archived' : 'open'] as const;

type ListBody = AsstThread[] | { threads?: AsstThread[] };
const listOf = (b: ListBody): AsstThread[] => (Array.isArray(b) ? b : (b.threads ?? []));
const threadOf = (b: AsstThread | { thread: AsstThread }): AsstThread => ('thread' in b ? b.thread : b);

/** The caller's Assistant threads, Main among the open ones. A server without threads yet (404) has Main alone, which
    Tico's sheet knows by its room: the list is empty, and the dock shows Main. */
export const asstThreadsQuery = (archived: boolean) =>
  queryOptions({
    queryKey: asstThreadsKey(archived),
    queryFn: async ({ signal }): Promise<AsstThread[]> => {
      try {
        return listOf(await api.get<ListBody>(`/api/v2/assistant/threads?archived=${archived ? 1 : 0}`, { signal }));
      } catch (e) {
        if (e instanceof ApiError && e.status === 404) return [];
        throw e;
      }
    },
  });

/* A thread of the list renamed, archived, posted in; or a new thread anywhere (the person started one on another
   device): the lists read again. Other threads' events read nothing. */
onRefetch<{ thread_id?: string; kind?: string }>('threads', (e) => {
  if (e.kind === 'created') return [asstThreadsRoot];
  const id = e.thread_id;
  if (!id) return [];
  const has = (archived: boolean) => queryClient.getQueryData<AsstThread[]>(asstThreadsKey(archived))?.some((t) => t.id === id);
  return has(false) || has(true) ? [asstThreadsRoot] : [];
});

/** Starts a thread named `title`; resolves with it, already in the open list. */
export async function createThread(title: string): Promise<AsstThread> {
  const made = threadOf(await api.post<AsstThread | { thread: AsstThread }>('/api/v2/assistant/threads', { title }));
  queryClient.setQueryData<AsstThread[]>(asstThreadsKey(false), (d) => [made, ...(d ?? []).filter((t) => t.id !== made.id)]);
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

/** Archives a thread (Main never: the server refuses it), or brings it back. The row stays, busy (the caller's), until
    the server takes it; only then does it move from one list to the other. */
export async function archiveThread(t: AsstThread, archived: boolean): Promise<void> {
  await write({
    key: asstThreadsKey(!archived),
    wait: true,
    optimistic: (d: AsstThread[] | undefined) => d?.filter((x) => x.id !== t.id),
    send: (idempotencyKey) => api.patch(`/api/v2/threads/${enc(t.id)}`, { archived }, { idempotencyKey }),
  });
  const moved = { ...t, archived_at: archived ? new Date().toISOString() : null };
  queryClient.setQueryData<AsstThread[]>(asstThreadsKey(archived), (d) => (d ? [moved, ...d.filter((x) => x.id !== t.id)] : d));
  void queryClient.invalidateQueries({ queryKey: asstThreadsRoot });
}
