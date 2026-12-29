import { createFileRoute } from '@tanstack/react-router';
import { InboxPage } from '@/features/inbox/exports';
import { validateInboxSearch } from '@/features/inbox/routing';

/* The Inbox: what waits on the person across Tasks, Threads and Mail, one feed of cards. `?lane=` narrows it to one
   kind (`threads`: All threads, where old Threads links land) and `?section=snoozed` opens Snoozed. */
export const Route = createFileRoute('/inbox')({
  validateSearch: validateInboxSearch,
  component: Inbox,
});

function Inbox() {
  const { lane, section } = Route.useSearch();
  return <InboxPage lane={lane} section={section} />;
}
