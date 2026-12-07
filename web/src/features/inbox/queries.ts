import { infiniteQueryOptions, queryOptions } from '@tanstack/react-query';
import { ApiError, operation } from '@/api/client';
import type { Inbox, InboxCount, InboxItem, InboxMark, InboxRuleSections, InboxRules, InboxRulesBody } from '@/api/schema';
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

/** How a triage write goes: `keepalive` lets it outlive the page (sent as the tab hides or closes). */
export interface SendOptions {
  keepalive?: boolean;
}

/** Read the Inbox again; resolves once the fresh read is in, so a card held out of view is let go only then. */
export const rereadInbox = () => queryClient.invalidateQueries({ queryKey: inboxKeys.root });

/** A comment on a task, from the box under a Tasks card, sent under the reply's identity (the same again for a Retry). */
export function commentOnTask(task: string, text: string, id: string) {
  return operation('POST /api/v2/tasks/{tid}/comments', { path: { tid: task }, body: { text } }, { idempotencyKey: id });
}

/** Mark one of the person's own items: snooze, Done (a thread, with its read marks in the same write), clear, pin. */
export function markItem(body: InboxMark, opts: SendOptions = {}) {
  return operation('PUT /api/v2/inbox/marks', { body }, { idempotencyKey: newId(), ...opts });
}

async function putRules(body: InboxRulesBody): Promise<InboxRules> {
  try {
    return await operation('PUT /api/v2/inbox/rules', { body }, { idempotencyKey: newId() });
  } finally {
    void rereadInbox();
  }
}

/** The sections of no rules: what the sheet starts from before the Inbox is read. */
export const NO_SECTIONS: InboxRuleSections = { prioritize: '', deprioritize: '', hide: '', other: '' };

/** Save every section of the person's Inbox Rules as the boxes hold them (`other` too, so clearing it clears it). */
export function saveRuleSections(sections: InboxRuleSections): Promise<InboxRules> {
  return putRules(sections);
}

/** Put the rules' previous text back whole (Revert). */
export function revertRules(rules: string): Promise<InboxRules> {
  return putRules({ rules });
}

/** The mail lane's Gmail change, on the thread's unread letters shown (POST /api/v2/mail/messages/organize): one call,
    so read and archived never land one without the other. */
export function organizeMail(item: InboxItem, action: 'mark_read' | 'read_and_archive', opts: SendOptions = {}) {
  const ids = item.msg_ids ?? [];
  if (!item.mailbox || !ids.length) return Promise.resolve(null);
  return operation('POST /api/v2/mail/messages/organize', { body: { mailbox: item.mailbox, action, ids } }, { idempotencyKey: newId(), ...opts });
}

/** The item changed since the person saw it (409 `version`): the Inbox is read again, and nothing was marked. */
export const isMoved = (e: unknown) => e instanceof ApiError && e.status === 409;
