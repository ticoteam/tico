import type { QueryClient } from '@tanstack/react-query';
import { timelineQuery } from '@/conversation';
import { queryClient } from '@/data';
import { holdQuery, taskDetailQuery } from '@/features/task/exports';
import { pipelinesQuery } from '@/features/tasks/routing';
import { letterQuery } from '@/features/threads/routing';
import type { InboxItem } from './queries';

/** Warm the queries an Inbox card needs before it opens (mail letters, task detail/pipelines/hold, or thread timeline).
    Never prefetches sign-off preview endpoints that record what a person saw. */
export function prefetchCard(item: InboxItem, client: QueryClient = queryClient) {
  if (item.side?.thread_id) void client.prefetchInfiniteQuery(timelineQuery(item.side.thread_id));
  if (item.lane === 'mail') {
    if (item.mailbox && item.mail_thread_id) void client.prefetchQuery(letterQuery(item.mailbox, item.mail_thread_id));
    return;
  }
  if (item.lane === 'threads') {
    if (item.thread_id) void client.prefetchInfiniteQuery(timelineQuery(item.thread_id));
    return;
  }
  if (item.task_id) void client.prefetchQuery(taskDetailQuery(item.task_id));
  if (item.pipeline_id) void client.prefetchQuery(pipelinesQuery);
  if (item.kind === 'hold' && item.hold_id) void client.prefetchQuery(holdQuery(item.hold_id));
}
