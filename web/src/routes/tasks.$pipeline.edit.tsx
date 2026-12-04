import { createFileRoute, redirect } from '@tanstack/react-router';

/** Legacy `/tasks/<pipeline>/edit` (and `?new=1`): SPA redirect into the inline SidePanel on `/tasks/<pipeline>`. */
export const Route = createFileRoute('/tasks/$pipeline/edit')({
  validateSearch: (raw: Record<string, unknown>): { new?: true } =>
    raw.new === true || raw.new === 'true' || raw.new === 1 || raw.new === '1' ? { new: true } : {},
  beforeLoad: ({ params: { pipeline }, search }) => {
    const { new: fresh, ...shell } = search as Record<string, unknown>;
    const isNew = fresh === true || fresh === 'true' || fresh === 1 || fresh === '1';
    throw redirect({
      to: '/tasks/$pipeline',
      params: { pipeline },
      search: { ...shell, panel: isNew ? 'new-pipeline' : 'pipeline' } as never,
      replace: true,
    });
  },
  component: () => null,
});
