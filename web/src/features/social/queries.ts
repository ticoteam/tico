import { infiniteQueryOptions, queryOptions, type QueryClient } from '@tanstack/react-query';
import { operation } from '@/api/client';
import type { OutboundActionCreate, QueueSlotsUpdate, SocialInboxPage } from '@/api/schema';
import { newId } from '@/lib/ids';
import { httpsUrl, text } from './values';

const socialKey = ['social'] as const;
export const statusQuery = queryOptions({
  queryKey: [...socialKey, 'status'],
  queryFn: ({ signal }) => operation('GET /api/v2/social/status', {}, { signal }),
});
export const accountsQuery = queryOptions({
  queryKey: [...socialKey, 'accounts'],
  queryFn: ({ signal }) => operation('GET /api/v2/social/accounts', {}, { signal }),
});
export const policyQuery = queryOptions({
  queryKey: [...socialKey, 'policy'],
  queryFn: ({ signal }) => operation('GET /api/v2/outbound-actions/policy', {}, { signal }),
});
export const postsQuery = queryOptions({
  queryKey: [...socialKey, 'posts'],
  queryFn: ({ signal }) => operation('GET /api/v2/social/posts', { query: { limit: 50 } }, { signal }),
});
export const actionsQuery = queryOptions({
  queryKey: [...socialKey, 'actions'],
  queryFn: ({ signal }) => operation('GET /api/v2/outbound-actions', { query: { channel: 'social', limit: 20 } }, { signal }),
  refetchInterval: (query) => query.state.data?.items.some(({ state }) => state === 'queued' || state === 'attempting') ? 3000 : false,
});
export const actionQuery = (oid: string) => queryOptions({
  queryKey: [...actionsQuery.queryKey, oid],
  queryFn: ({ signal }) => operation('GET /api/v2/outbound-actions/{oid}', { path: { oid } }, { signal }),
});
export const analyticsQuery = queryOptions({
  queryKey: [...socialKey, 'analytics'],
  queryFn: ({ signal }) => operation('GET /api/v2/social/analytics', {}, { signal }),
});
export const slotsQuery = queryOptions({
  queryKey: [...socialKey, 'slots'],
  queryFn: ({ signal }) => operation('GET /api/v2/social/queue/slots', {}, { signal }),
});

export type InboxKind = 'comments' | 'reviews' | 'conversations' | 'mentions';
type InboxScope = { accountId: string; id: string };
const inboxKey = [...socialKey, 'inbox'] as const;
export const inboxQuery = (kind: InboxKind, scope?: InboxScope) => infiniteQueryOptions({
  queryKey: [...inboxKey, kind, scope],
  initialPageParam: undefined as string | undefined,
  queryFn: ({ signal, pageParam }): Promise<SocialInboxPage> => {
    const query = { cursor: pageParam };
    if (scope && kind === 'comments') {
      return operation('GET /api/v2/social/comments/{post_id}', { path: { post_id: scope.id }, query: { ...query, account_id: scope.accountId } }, { signal });
    }
    if (scope && kind === 'conversations') {
      return operation('GET /api/v2/social/conversations/{conversation_id}/messages', {
        path: { conversation_id: scope.id }, query: { ...query, account_id: scope.accountId },
      }, { signal });
    }
    switch (kind) {
      case 'comments': return operation('GET /api/v2/social/comments', { query }, { signal });
      case 'reviews': return operation('GET /api/v2/social/reviews', { query }, { signal });
      case 'conversations': return operation('GET /api/v2/social/conversations', { query }, { signal });
      case 'mentions': return operation('GET /api/v2/social/mentions', { query }, { signal });
    }
  },
  getNextPageParam: ({ pagination }) => pagination?.hasMore === false
    ? undefined
    : text(pagination?.nextCursor, pagination?.cursor, pagination?.next_cursor) || undefined,
});

export function refreshAccounts(client: QueryClient) {
  void client.invalidateQueries({ queryKey: statusQuery.queryKey });
  void client.invalidateQueries({ queryKey: accountsQuery.queryKey });
}

export function refreshDelivery(client: QueryClient) {
  void client.invalidateQueries({ queryKey: actionsQuery.queryKey });
  void client.invalidateQueries({ queryKey: postsQuery.queryKey });
  void client.invalidateQueries({ queryKey: inboxKey });
}

export const connectAccount = (platform: string) => operation('POST /api/v2/social/connect', {
  body: { platform, redirect_url: `${window.location.origin}/settings/social` },
}, { once: true });

export function followSignIn(url: string) {
  const safe = httpsUrl(url);
  if (!safe) throw new Error('The Tico Gateway returned an invalid sign-in link');
  window.location.assign(safe);
}

export const disconnectAccount = (account_id: string) => operation('DELETE /api/v2/social/accounts/{account_id}', { path: { account_id } });

export const savePolicy = (value: 'on_their_own' | 'ask_first' | 'never') => operation('PUT /api/v2/outbound-actions/policy', {
  body: { settings: { 'social:external': value } },
}, { idempotencyKey: newId() });

export type MediaItem = { type: 'image' | 'video'; url: string };

export async function uploadMedia(file: File): Promise<MediaItem> {
  const { upload_url, public_url } = await operation('POST /api/v2/social/media/presign', {
    body: { filename: file.name, content_type: file.type, size: file.size },
  }, { once: true });
  const upload = httpsUrl(upload_url), url = httpsUrl(public_url);
  if (!upload || !url) throw new Error('The Tico Gateway returned an invalid media URL');
  const response = await fetch(upload, {
    method: 'PUT', headers: { 'Content-Type': file.type }, body: file, credentials: 'omit', redirect: 'error',
  });
  if (!response.ok) throw new Error(`Media upload failed (${response.status})`);
  return { type: file.type.startsWith('video/') ? 'video' : 'image', url };
}

export const submitSocial = (body: Pick<OutboundActionCreate, 'operation' | 'destination' | 'payload' | 'occurrence_key'>) =>
  operation('POST /api/v2/outbound-actions', { body: { ...body, channel: 'social' } }, { idempotencyKey: body.occurrence_key });

export const cancelAction = (oid: string) =>
  operation('POST /api/v2/outbound-actions/{oid}/cancel', { path: { oid } }, { idempotencyKey: newId() });

export const deletePost = (post_id: string) => operation('DELETE /api/v2/social/posts/{post_id}', { path: { post_id } });

export const reschedulePost = (post_id: string, scheduled_for: string, timezone: string) =>
  operation('PUT /api/v2/social/posts/{post_id}', { path: { post_id }, body: { scheduled_for, timezone } });

export const saveSlots = (body: QueueSlotsUpdate) => operation('PUT /api/v2/social/queue/slots', { body });
