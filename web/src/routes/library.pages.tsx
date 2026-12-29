import { createFileRoute, redirect } from '@tanstack/react-router';
import * as z from 'zod/mini';
import { pageKinds, type FilesSearch } from '@/features/library/routing';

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

// Pages are now part of Library › Files; keep a 1-hop redirect so bookmarks and links never break. The shell's own words
// (a chat beside it, `via=thread`, a task open over it) come along.
export const Route = createFileRoute('/library/pages')({
  validateSearch,
  beforeLoad: ({ search }) => {
    const { q: _q, writer: _w, linked: _l, kind: _k, stale: _s, tag: _t, archived: _a, file: _f, v: _v, vs: _vs, ...shell } = search as Record<string, unknown>;
    const next: FilesSearch = { ...shell };
    if (search.file) {
      next.file = search.file;
      if (search.v) next.v = search.v;
      if (search.vs) next.vs = search.vs;
    } else {
      next.kind = 'page';
    }
    if (search.q) next.q = search.q;
    if (search.tag) next.tag = search.tag;
    if (search.linked) next.linked = search.linked;
    if (search.writer) next.writer = search.writer;
    if (search.stale) next.stale = 1;
    if (search.archived) next.archived = 1;
    throw redirect({ to: '/library/files', search: next, replace: true });
  },
  component: () => null,
});
