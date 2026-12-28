import { QueryCache, QueryClient, type Query, type QueryKey, type SetDataOptions } from '@tanstack/react-query';
import { ApiError } from '@/api/client';
import { passing } from './readFault';

// These reads share complete lists with writers that only know about individual rows.
function guardedRead([area, kind, view]: QueryKey): boolean {
  return (area === 'thread' && view === 'timeline') ||
    ((area === 'threads' || area === 'tasks' || area === 'mail') && kind === 'list') ||
    (area === 'docs' && (kind === 'list' || kind === 'archived')) ||
    (area === 'flow' && (kind === undefined || kind === 'count'));
}

const refusedReads = new WeakMap<object, Error>();

/** A later page fetched outside Query Core can refuse the same list as its first page. */
export function refuseCachedRead<T>(query: Query<T>, error: Error): void {
  // A read already in flight could restore its pre-refusal state if it were cancelled later.
  void query.cancel({ revert: true });
  refusedReads.set(query, error);
  query.setState({ status: 'error', error, isInvalidated: true });
}

const queryCache = new QueryCache({
  onError(error, query) {
    if (!guardedRead(query.queryKey)) return;
    if (!passing(error)) {
      refusedReads.set(query, error);
      return;
    }
    const refused = refusedReads.get(query);
    // A temporary failure on retry gives us no new permission to show what was read before the refusal.
    if (refused) query.setState({ error: refused });
  },
  onSuccess(_data, query) {
    refusedReads.delete(query);
  },
});

class ReadQueryClient extends QueryClient {
  // The guard only inspects the key. Forward the updater untouched and keep the library's tagged-key signature.
  override setQueryData = ((key: QueryKey, updater: unknown, options?: SetDataOptions) => {
    if (guardedRead(key)) {
      const query = this.getQueryCache().get(this.defaultQueryOptions({ queryKey: key }).queryHash);
      if (query && (refusedReads.has(query) || (query.state.status === 'error' && !passing(query.state.error)))) {
        return undefined;
      }
    }
    return super.setQueryData(key, updater, options);
  }) as QueryClient['setQueryData'];
}

/** One retry, for a failure that may pass: a server error, a gateway's (502, 504) with it. A restart's 503, a drop and a
    429 are not tried again at once. For a read that fetches a file's bytes itself: api/client.ts never sent it again. */
export const retryOnce = (n: number, e: Error): boolean =>
  n < 1 && (!(e instanceof ApiError) || ((e.retryable || e.status >= 500) && e.status !== 503 && e.status !== 429 && e.status !== 0));

/** A gateway error api/client.ts already sent again for RETRY_FOR_MS before giving up (a read is a GET there). */
const resentByClient = (e: Error): boolean => e instanceof ApiError && (e.status === 502 || e.status === 504) && e.retryable;

// staleTime Infinity on purpose: the live stream keeps the cache current, so nothing refetches on a timer or on focus.
// gcTime an hour: a page seen before draws from the cache with no spinner, not only for the ten minutes after.
// One retry, and only when trying again could help: a server error, never a refusal (4xx). A restart's 503, a drop, a
// retryable 502/504 and a 429 are not tried again here: the client already sent them again for a minute (api/client.ts).
// Offline, writes pause (networkMode 'online') and resume on reconnect. Reads try once anyway ('offlineFirst'): a page
// whose loader waits on its read then shows its fault with Try again, not loading bars until the network returns.
// Under vitest the retry comes at once: the same retries, without the library's second between them in every test.
export const queryClient = new ReadQueryClient({
  queryCache,
  defaultOptions: {
    queries: {
      staleTime: Infinity,
      gcTime: 60 * 60_000,
      refetchOnWindowFocus: false,
      retry: (n, e) => retryOnce(n, e) && !resentByClient(e),
      ...(import.meta.env.MODE === 'test' && { retryDelay: 0 }),
      networkMode: 'offlineFirst',
    },
    mutations: { networkMode: 'online' },
  },
});
