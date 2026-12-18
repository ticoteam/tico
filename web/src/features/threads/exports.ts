// Threads, the menu's Threads list, a team's thread, the second chat, Mail, Messaging and Updates. The only file other
// code imports from this feature.
export { ThreadsPage, type ThreadsPageProps } from './ThreadsPage';
export { MailPage, MessagingPage, type MailPageProps, type MessagingPageProps } from './MailPage';
export type { ChatSheetProps } from './ChatSheet';
export { LearnedPage } from './LearnedPage';
export { loadThreads, loadLearned } from './routing';
export { dayLabel, updateRest, updateTitle, type Update } from './model';
export type { MenuThreadsProps } from './MenuThreads';
export type { MessagePickProps } from './MessagePick';

export const ChatSheet = lazyRetry(() => import('./ChatSheet').then((m) => ({ default: m.ChatSheet })));
export const MenuThreads = lazyRetry(() => import('./MenuThreads').then((m) => ({ default: m.MenuThreads })));
export const MessagePick = lazyRetry(() => import('./MessagePick').then((m) => ({ default: m.MessagePick })));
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
  type MissedUpdate,
} from './queries';
import { lazyRetry } from '@/kit/lazyRetry';
