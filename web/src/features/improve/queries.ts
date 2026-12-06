import { queryOptions, type QueryClient } from '@tanstack/react-query';
import { operation, type OperationAnswer } from '@/api/client';
import { queryClient, write } from '@/data';

/* Improve's one read and one write (backend/improve.py): the chart with its items, and a person's accept, dismiss or
   undo of one item. */

export type ImproveGraph = OperationAnswer<'GET /api/v2/improve'>;
export type ImproveNode = ImproveGraph['nodes'][number];
export type ImproveItem = ImproveGraph['items'][number];
export type Decision = 'accept' | 'dismiss' | 'undo';

export const improveQuery = queryOptions({
  queryKey: ['improve'],
  queryFn: ({ signal }) => operation('GET /api/v2/improve', {}, { signal }),
});

/** The pending count on the side rail's Improve row: its own small read, so a page other than Improve never loads
    the chart. Under the chart's key, so a decision that reads the chart again reads this again too. */
export const improvePendingQuery = queryOptions({
  queryKey: ['improve', 'count'],
  queryFn: ({ signal }) => operation('GET /api/v2/improve/count', {}, { signal }),
  select: (answer: { pending: number }) => answer.pending,
});

export const loadImprove = (client: QueryClient) => client.ensureQueryData(improveQuery);

/** One decision: the item changes once the server has taken it (a refusal, a 409 when its target changed, is said
    beside it). What it wrote shows elsewhere, so those reads are read again. */
export function decideItem(item: string, decision: Decision) {
  return write<{ item: ImproveItem }>({
    key: improveQuery.queryKey,
    wait: true,
    optimistic: (g: ImproveGraph | undefined) => g,
    settle: (g: ImproveGraph | undefined, answer) =>
      g && {
        ...g,
        items: g.items.map((i) => (i.id === answer.item.id ? answer.item : i)),
      },
    send: async (idempotencyKey) => {
      const out = await operation('POST /api/v2/improve/items/{item_id}', { path: { item_id: item }, body: { do: decision } }, { idempotencyKey });
      void queryClient.invalidateQueries({ queryKey: improveQuery.queryKey });
      void queryClient.invalidateQueries({ queryKey: ['rules'] });
      void queryClient.invalidateQueries({ queryKey: ['docs'] });
      return out;
    },
  });
}
