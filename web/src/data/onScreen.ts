import type { InvalidateOptions, InvalidateQueryFilters, QueryFilters, QueryKey } from '@tanstack/react-query';
import { queryClient } from './query-client';

/* A hidden tab reads nothing it cannot show: what goes stale while it is hidden is only marked so, and read once the
   tab shows if it is still on screen (live/patch.ts flushHidden). A page left open in the background used to read
   every change of the company. */

/** Never deferred while hidden: a ring's desktop notice is shown from the ringing list's read (live/notices.ts). */
const LIVE_WHILE_HIDDEN: readonly QueryKey[] = [['calls']];
/** Reads owed by queries marked stale while the tab was hidden, by query hash. */
const owed = new Set<string>();

export const under = (key: QueryKey, root: QueryKey): boolean => root.every((part, i) => key[i] === part);
export const tabHidden = (): boolean => typeof document !== 'undefined' && document.visibilityState === 'hidden';

/** While the tab is hidden, mark what `filters` match stale without reading it, and owe each a read for when it shows.
    True when deferred; false when the tab is in view and the caller reads as it would. */
export function deferWhileHidden(filters: QueryFilters): boolean {
  if (!tabHidden()) return false;
  void queryClient.invalidateQueries({ ...filters, refetchType: 'none' });
  for (const q of queryClient.getQueryCache().findAll(filters)) {
    if (LIVE_WHILE_HIDDEN.some((root) => under(q.queryKey, root)))
      void queryClient.invalidateQueries({ queryKey: q.queryKey, exact: true, refetchType: 'active' }, { cancelRefetch: false });
    else owed.add(q.queryHash);
  }
  return true;
}

/** Invalidate as TanStack would, reading what is on screen now, or once the tab shows when it is hidden. */
export function invalidateOnScreen(filters: InvalidateQueryFilters, options?: InvalidateOptions): void {
  if (!deferWhileHidden(filters)) void queryClient.invalidateQueries(filters, options);
}

/** The reads owed while hidden, handed over once (the tab shows) and forgotten. */
export function takeOwed(): string[] {
  const all = [...owed];
  owed.clear();
  return all;
}
