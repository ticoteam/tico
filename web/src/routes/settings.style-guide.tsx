import { createFileRoute } from '@tanstack/react-router';
import { Suspense } from 'react';
import { lazyRetry } from '@/kit/lazyRetry';
import { AdminOnly } from '@/features/settings/exports';
import { pageSearch } from '@/lib';

/* `/settings/style-guide`: the target design drawn with the app's own parts, for owners, admins and dev builds.
   `?at=<area>` is the area in view (Color is the bare address). Loaded on its own so it adds nothing to the first load. */
const StyleGuidePage = lazyRetry(() => import('@/features/styleguide/exports').then((m) => ({ default: m.StyleGuidePage })));

export const Route = createFileRoute('/settings/style-guide')({
  validateSearch: (raw: Record<string, unknown>): { at?: string } =>
    typeof raw.at === 'string' && /^[a-z]+$/.test(raw.at) && raw.at !== 'color' ? { at: raw.at } : {},
  component: StyleGuideRoute,
});

function StyleGuideRoute() {
  const { at } = Route.useSearch({ select: (s) => pageSearch(s), structuralSharing: true });
  return (
    <AdminOnly title="Style guide" path="/settings/style-guide">
      <Suspense fallback={null}>
        <StyleGuidePage at={at} />
      </Suspense>
    </AdminOnly>
  );
}
