import type { FetchQueryOptions, QueryClient, QueryKey } from '@tanstack/react-query';

/** A page's loader waits this long for a read that only places what the page draws. */
const MOMENT = 600;

/** For a loader: a read that decides where things go (which rows lead a list, a bar above it), waited for beside the
    page's own reads so nothing on the page moves once it is drawn. Only a moment, and a refused one is no wait at all:
    the page opens without it and draws it when it lands. */
export const inTime = (read: Promise<unknown>, ms = MOMENT): Promise<void> =>
  new Promise((go) => {
    const late = setTimeout(go, ms);
    const now = () => {
      clearTimeout(late);
      go();
    };
    read.then(now, now);
  });

/** For a loader: a read waited for only the first time. One already answered (or refused) is read again behind the page,
    which draws what it holds, so going between a page's tabs never waits for what is on screen. */
export function firstRead<T, E, D, K extends QueryKey>(qc: QueryClient, query: FetchQueryOptions<T, E, D, K>): Promise<unknown> {
  const answered = (qc.getQueryState(query.queryKey)?.status ?? 'pending') !== 'pending';
  const read = qc.prefetchQuery(query);
  return answered ? Promise.resolve() : read;
}
