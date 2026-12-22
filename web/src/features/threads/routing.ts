import type { QueryClient } from '@tanstack/react-query';
import { timelineQuery } from '@/conversation';
import { learnedQuery, threadListQuery, threadQuery } from './queries';

/* What the routes read before they draw, and their search params. The page's main read throws to the router's fault
   page; a side read (the open thread, or the menu's list beside an open thread) never throws: its own part of the
   page says it did not load. */

// The reads the routes and the shell's counts use. No components here: the first load imports this file (through
// the routes and the root), and a page comes through exports.ts with its route.
export {
  threadListQuery,
  threadQuery,
  catchUpQuery,
  chatQuery,
  mailboxesQuery,
  textListQuery,
  updateListQuery,
  updateQuery,
  latestUpdatesQuery,
  updateHistoryQuery,
  type UpdateTab,
  type Cadence,
  type LatestUpdates,
  letterQuery,
  replyMail,
  sendMailDraft,
  discardMailDraft,
} from './queries';
export { isDm, othersOf, senderName, type Letter } from './model';


export { asksOf, type Asks } from './model';

/** Starts an open thread's reads. The route waits for none of them: the page draws its own head and bars meanwhile. */
export function loadThread(qc: QueryClient, thread: string, preload = false) {
  // Only open conversations follow messages. Read the timeline on navigation so a hover cannot cache an old page.
  if (!preload) void qc.ensureInfiniteQueryData(timelineQuery(thread)).catch(() => undefined);
  void qc.ensureInfiniteQueryData(threadListQuery).catch(() => undefined);
  void qc.prefetchQuery(threadQuery(thread));
}

export function loadLearned(qc: QueryClient) {
  return qc.ensureQueryData(learnedQuery);
}
