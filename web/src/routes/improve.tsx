import { createFileRoute } from '@tanstack/react-router';
import { ImprovePage, loadImprove } from '@/features/improve/exports';

/** Changes: what was applied to how the company runs, newest first, with Undo. An old Suggestions link's `?node=` or
    `?show=` is ignored. */
export const Route = createFileRoute('/improve')({
  loader: ({ context: { queryClient } }) => loadImprove(queryClient),
  component: ImprovePage,
});
