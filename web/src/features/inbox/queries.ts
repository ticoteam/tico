import { infiniteQueryOptions, queryOptions } from '@tanstack/react-query';
import { ApiError, operation } from '@/api/client';
import type { Inbox, InboxCount, InboxItem, InboxMark, InboxRules } from '@/api/schema';
import { queryClient, quietRoot } from '@/data';
import { newId } from '@/lib/ids';

export type { Inbox, InboxCount, InboxItem };
export type Lane = 'all' | 'tasks' | 'threads' | 'mail';
export type Section = 'main' | 'hidden' | 'snoozed';

/* The Inbox is derived on the server from tasks, threads and mail each time it is read: no topic carries it, so it is
   read again after the person's own writes, on reconnect and when the page opens stale. Nothing polls. */
quietRoot('inbox');

export const inboxKeys = {
  root: ['inbox'] as const,
  list: (lane: Lane, section: Section) => ['inbox', 'list', lane, section] as const,
  count: ['inbox', 'count'] as const,
};

/** One page size: the deck draws one card at a time, the list a screenful. */
const PAGE = 30;

export const inboxQuery = (lane: Lane, section: Section) =>
  infiniteQueryOptions({
    queryKey: inboxKeys.list(lane, section),
    queryFn: ({ pageParam, signal }): Promise<Inbox> =>
      operation(
        'GET /api/v2/inbox',
        { query: { lane: lane === 'all' ? undefined : lane, section, cursor: pageParam ?? undefined, limit: PAGE } },
        { signal },
      ),
    initialPageParam: null as string | null,
    getNextPageParam: (last) => last.next_cursor ?? undefined,
  });

/** The badge's count (main, hidden and snoozed, each at most 99): no sender or subject in it. */
export const inboxCountQuery = queryOptions({
  queryKey: inboxKeys.count,
  queryFn: ({ signal }): Promise<InboxCount> => operation('GET /api/v2/inbox/count', {}, { signal }),
});

/** "99+" past the badge's cap. */
export const countText = (n: number, capped: boolean) => (capped || n > 99 ? '99+' : String(n));

/** Read the Inbox again from Gmail and the server (the Refresh button): the mail lane's kept read is dropped. */
export async function refreshInbox(lane: Lane, section: Section) {
  const fresh = await operation('GET /api/v2/inbox', { query: { lane: lane === 'all' ? undefined : lane, section, refresh: true, limit: PAGE } });
  queryClient.setQueryData(inboxKeys.list(lane, section), { pages: [fresh], pageParams: [null] });
  await queryClient.invalidateQueries({ queryKey: inboxKeys.root });
}

/** Mark one of the person's own items: snooze, Done (a thread), clear, pin. */
export async function markItem(body: InboxMark) {
  try {
    return await operation('PUT /api/v2/inbox/marks', { body }, { idempotencyKey: newId() });
  } finally {
    void queryClient.invalidateQueries({ queryKey: inboxKeys.root });
  }
}

export async function saveRules(rules: string): Promise<InboxRules> {
  try {
    return await operation('PUT /api/v2/inbox/rules', { body: { rules } }, { idempotencyKey: newId() });
  } finally {
    void queryClient.invalidateQueries({ queryKey: inboxKeys.root });
  }
}

/** The mail lane's Gmail actions, on the thread's unread letters (POST /api/v2/mail/messages/organize). */
export function organizeMail(item: InboxItem, action: 'mark_read' | 'archive' | 'mark_unread') {
  const ids = item.msg_ids ?? [];
  if (!item.mailbox || !ids.length) return Promise.resolve(null);
  return operation('POST /api/v2/mail/messages/organize', { body: { mailbox: item.mailbox, action, ids } }, { idempotencyKey: newId() });
}

/** Read every message of a thread (POST /api/v2/threads/{id}/read-all). */
export function readThread(id: string) {
  return operation('POST /api/v2/threads/{thread_id}/read-all', { path: { thread_id: id }, body: {} }, { idempotencyKey: newId() });
}

/** The item changed since the person saw it (409 `version`): the Inbox is read again, and nothing was marked. */
export const isMoved = (e: unknown) => e instanceof ApiError && e.status === 409;
