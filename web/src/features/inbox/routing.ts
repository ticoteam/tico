// What the shell reads of the Inbox (its count, for the menu, the Dock badge and Tico's chips) and its address's
// words: no components, so the first load does not carry the page.
import type { Lane } from './queries';

export { inboxCountQuery, countText, type InboxCount } from './queries';

export interface InboxSearch {
  lane?: Exclude<Lane, 'all'>;
  section?: 'snoozed' | 'passed';
}

const LANES: readonly string[] = ['tasks', 'threads', 'mail'];

/** The Inbox's own words in its address: a lane other than All, and Snoozed or With others. Anything else opens All, main. */
export function validateInboxSearch(q: Record<string, unknown>): InboxSearch {
  return {
    ...(typeof q.lane === 'string' && LANES.includes(q.lane) && { lane: q.lane as InboxSearch['lane'] }),
    ...((q.section === 'snoozed' || q.section === 'passed') && { section: q.section }),
  };
}
