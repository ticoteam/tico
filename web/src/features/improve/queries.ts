import { queryOptions, type QueryClient } from '@tanstack/react-query';
import { operation, type OperationAnswer } from '@/api/client';
import { queryClient, write } from '@/data';

/* Changes' one read and one write (backend/improve.py): the items with where each applies, and a person's undo of an
   applied one. */

export type ImproveGraph = OperationAnswer<'GET /api/v2/improve'>;
export type ImproveNode = ImproveGraph['nodes'][number];
export type ImproveItem = ImproveGraph['items'][number];

export const improveQuery = queryOptions({
  queryKey: ['improve'],
  queryFn: ({ signal }) => operation('GET /api/v2/improve', {}, { signal }),
});

export const loadImprove = (client: QueryClient) => client.ensureQueryData(improveQuery);

/** One undo: the item changes once the server has taken it (a refusal, a 409 when its target changed since, is said
    beside it). What it reverts shows elsewhere, so those reads are read again. */
export function undoItem(item: string) {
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
      const out = await operation('POST /api/v2/improve/items/{item_id}', { path: { item_id: item }, body: { do: 'undo' } }, { idempotencyKey });
      void queryClient.invalidateQueries({ queryKey: improveQuery.queryKey });
      void queryClient.invalidateQueries({ queryKey: ['rules'] });
      void queryClient.invalidateQueries({ queryKey: ['docs'] });
      return out;
    },
  });
}
