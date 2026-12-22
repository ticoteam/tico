import { createFileRoute } from '@tanstack/react-router';
import { MessagingPage } from '@/features/threads/exports';
import { textListQuery } from '@/features/threads/routing';
import { pageSearch } from '@/lib';

interface MessagingSearch {
  /** The open contact: who the texts came from. */
  open?: string;
}

export const Route = createFileRoute('/threads/messaging')({
  validateSearch: (s: Record<string, unknown>): MessagingSearch => ({ open: typeof s.open === 'string' && s.open ? s.open : undefined }),
  // not waited for: the page has its own loading and failed states
  loader: ({ context: { queryClient } }) => void queryClient.prefetchInfiniteQuery(textListQuery),
  component: MessagingRoute,
});

function MessagingRoute() {
  const { open } = Route.useSearch({ select: (s) => pageSearch(s), structuralSharing: true });
  return <MessagingPage open={open} />;
}
