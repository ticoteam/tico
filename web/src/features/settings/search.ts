import { configQuery, meQuery, queryClient, selfHosted } from '@/data';
import { readPref } from '@/prefs';
import { defineSearch } from '@/search/define';
import { HITS } from '@/search/helpers';
import { findPlaces, placeTitle } from './find';
import { BILLING } from './main';
import { accessQuery } from './queries';

/** Whether to offer what only an admin may change. From what this browser has read: nobody is asked while one types, and
    until something else asked, it is offered (its section says who it is for). */
function maybeAdmin(): boolean {
  const access = queryClient.getQueryState(accessQuery.queryKey);
  const you = access?.data?.you;
  return queryClient.getQueryData(meQuery.queryKey)?.role === 'owner' || you === 'owner' || you === 'admin' || (!you && !access?.error);
}

/** Whether to offer Billing: as Settings' own list had it last on this device, and offered before that is known. */
function maybeBilling(): boolean {
  return !selfHosted(queryClient.getQueryData(configQuery.queryKey)) || readPref(BILLING, true);
}

/* Cmd+K: a Settings section or one setting, by name ("billing", or "settings" for all of them) or by what else it is
   called ("dark mode"), shown as "Settings, Billing". */
export const settingsSearch = defineSearch({
  group: 'Settings',
  order: 85,
  find: (q) =>
    findPlaces(q, maybeAdmin(), maybeBilling())
      .slice(0, HITS)
      .map((p) => ({
        key: `settings:${p.section ?? p.to}`,
        title: placeTitle(p),
        name: p.name,
        words: p.words,
        lead: { icon: 'gear' as const },
        run: p.section ? { id: 'settings.open', input: { section: p.section } } : { id: 'shell.openView', input: { to: p.to } },
      })),
});
