import { createFileRoute } from '@tanstack/react-router';
import { InboxPage } from '@/features/inbox/exports';

/* The Inbox: what waits on the person across Tasks, Threads and Mail, as a deck of cards or a list. */
export const Route = createFileRoute('/inbox')({
  component: InboxPage,
});
