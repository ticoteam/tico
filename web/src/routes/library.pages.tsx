import { createFileRoute } from '@tanstack/react-router';
import * as z from 'zod/mini';
import { PagesPage } from '@/features/library/exports';
import { libraryPageQuery, pageKinds } from '@/features/library/routing';
import { pageSearch } from '@/lib';

const word = (max: number) => z.catch(z.optional(z.string().check(z.maxLength(max))), undefined);
const version = z.catch(z.optional(z.int().check(z.positive())), undefined);
const flag = z.catch(z.optional(z.boolean()), undefined);
const validateSearch = z.object({
  q: word(500),
  writer: word(200),
  linked: word(200),
  kind: z.catch(z.optional(z.enum(pageKinds)), undefined),
  stale: flag,
  tag: word(200),
  archived: flag,
  file: word(200),
  v: version,
  vs: version,
});

export const Route = createFileRoute('/library/pages')({
  validateSearch,
  loaderDeps: ({ search }) => ({ file: search.file }),
  loader: ({ deps, context: { queryClient } }) => deps.file ? queryClient.ensureQueryData(libraryPageQuery(deps.file)) : undefined,
  component: Pages,
});

function Pages() {
  return <PagesPage search={Route.useSearch({ select: (s) => pageSearch(s), structuralSharing: true })} />;
}
