import type { FetchQueryOptions, QueryKey } from '@tanstack/react-query';
import { queryClient, type Actor } from '@/data';
import type { IconName } from '@/kit/Icon';
import { railPage, sectionOf } from '@/shell/desk/model';
import type { Lead } from './define';

/* What the providers share. Features import it as `@/search/helpers` (with `@/search/define` and `@/search/results`),
   not `@/search`: the index is the dialog and its provider loader, which a search.ts must not pull in (and the
   loader imports every search.ts). */

/** Hits a group shows at most. */
export const HITS = 8;

const MARKS: Record<string, IconName> = {
  fleet: 'fleet',
  inbox: 'inbox',
  'needs-you': 'inbox',
  tasks: 'tasks',
  task: 'tasks',
  threads: 'threads',
  updates: 'updates',
  settings: 'gear',
};
/** A page's icon: its section's in the menu; none where the menu has none (a teammate). */
export const pageIcon = (to: string): IconName | undefined => {
  const path = to.split(/[?#]/)[0]!;
  return sectionOf(path)?.icon ?? MARKS[railPage(path)];
};

/** A server search through the one cache. When the person types on, the abort cancels the read. */
export async function fetchFor<T, K extends QueryKey>(options: FetchQueryOptions<T, Error, T, K>, signal: AbortSignal): Promise<T> {
  signal.throwIfAborted();
  const stop = () => void queryClient.cancelQueries({ queryKey: options.queryKey, exact: true });
  signal.addEventListener('abort', stop, { once: true });
  try {
    return await queryClient.fetchQuery(options);
  } finally {
    signal.removeEventListener('abort', stop);
  }
}

const initials = (name: string) => {
  const w = name.trim().split(/\s+/).filter(Boolean);
  return (w.length > 1 ? `${w[0]![0]}${w[1]![0]}` : (w[0] ?? '').slice(0, 2)).toUpperCase();
};

/** A teammate's face for a row's lead. */
export const faceOf = (a: Actor): Lead => ({ face: { initials: initials(a.name), hue: a.hue ?? 0, bot: a.kind === 'agent', name: a.name } });
