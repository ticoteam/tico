import type { QueryClient } from '@tanstack/react-query';
import { useSyncExternalStore } from 'react';
import { directoryQuery, firstRead, inTime, meQuery } from '@/data';
import {
  accessRoleQuery,
  apiToolQuery,
  archivedDocsQuery,
  cardQuery,
  contactsQuery,
  countsQuery,
  docQuery,
  docsListQuery,
  docsScope,
  docsSearchQuery,
  externalDocAtQuery,
  externalDocQuery,
  fileQuery,
  fileSearchQuery,
  filesExtra,
  filesQuery,
  libraryPageQuery,
  proposalQuery,
  proposalsQuery,
  skillQuery,
  skillsQuery,
  skillUsageQuery,
  sourcesQuery,
  toolGuidesQuery,
  toolsQuery,
  typesQuery,
} from './queries';
import { tagsQuery } from '@/features/tasks/routing';
import type { ContactsSearch, FilesSearch, SkillsSearch, ToolsSearch } from './search';
import { viewing } from './viewing';

// What the router and the routes use before a page's code loads: the address checks, the first reads and the skills
// helper's code. No components here: the first load imports this file, and a page comes through exports.ts.
export { takeHelperCode } from './helperCode';
export { webhookQuery } from './queries';
export {
  contactsSearch,
  docSearch,
  docsSearch,
  filesSearch,
  skillsSearch,
  toolsSearch,
  type ContactsSearch,
  type DocSearch,
  type DocsSearch,
  type FilesSearch,
  type SkillsSearch,
  type ToolsSearch,
} from './search';

/** A file or doc opened over the page (`files.view`, `files.preview`, `docs.preview`): the root mounts FileViewerHost (and loads its code) from then on. */
export const useFileOpen = (): boolean => useSyncExternalStore(viewing.subscribe, () => viewing.get() !== null, () => false);

// What each page draws first, read before it draws: a read that fails is the router's fault page (no access on a 403).
// A read the first paint can do without, or one with its own fault in its place (an open tool, a card), only starts.

export const loadDoc = (qc: QueryClient, doc: string, revision: string | undefined) => {
  if (doc === 'new') return;
  if (!doc.startsWith('ext:')) return qc.ensureQueryData(docQuery(doc));
  const id = doc.slice(4);
  return qc.ensureQueryData(revision ? externalDocAtQuery(id, revision) : externalDocQuery(id));
};
// The list and the search with the very filters FilesPage reads, its tag included, so a tagged link warms what it draws.
export const loadFiles = (
  qc: QueryClient,
  s: Pick<FilesSearch, 'kind' | 'file' | 'q' | 'tag' | 'linked' | 'writer' | 'stale' | 'archived'>,
) => {
  if (s.file) {
    const id = s.file;
    return qc.ensureQueryData(fileQuery(id)).then((f) => {
      if (f.library_kind === 'page') void qc.prefetchQuery(libraryPageQuery(id));
      return f;
    });
  }
  const kind = s.kind ?? '';
  const tag = s.tag ?? '';
  const archived = !!s.archived;
  const extra = filesExtra(s);
  // Archived items are matched in the list itself: the searches leave them out.
  if (s.q && s.q.trim().length > 1 && !archived) {
    if (kind !== 'doc' && kind !== 'external') void qc.prefetchQuery(fileSearchQuery(s.q, kind, tag, extra));
    // the built-in Starred tag by its kind, as the page tells it (FilesPage useStarKey), from the tags already read
    const starKey = qc.getQueryData(tagsQuery.queryKey)?.find((t) => t.kind === 'builtin')?.key;
    if (kind === '' || kind === 'doc' || kind === 'external') void qc.prefetchQuery(docsSearchQuery(s.q.trim(), docsScope(kind, !!tag && tag === starKey)));
    return;
  }
  if (kind === 'external') return qc.ensureQueryData(sourcesQuery);
  if (kind === 'doc') return qc.ensureInfiniteQueryData(archived ? archivedDocsQuery : docsListQuery);
  if (!kind) {
    void qc.prefetchInfiniteQuery(archived ? archivedDocsQuery : docsListQuery);
    if (!archived) void qc.prefetchQuery(sourcesQuery);
  }
  return qc.ensureInfiniteQueryData(filesQuery(kind, tag, extra));
};
export const loadSkills = (qc: QueryClient, s: Pick<SkillsSearch, 'skill' | 'proposal'>) => {
  if (s.proposal) return qc.ensureQueryData(proposalQuery(s.proposal));
  void qc.prefetchQuery(skillUsageQuery);
  if (s.skill) return qc.ensureQueryData(skillQuery(s.skill));
  // Waiting changes decide the empty state, so they come in with the list (a failure leaves them out).
  // Each says who sent it and whether this reader decides it, so those are read with them.
  const names = () =>
    Promise.all([firstRead(qc, directoryQuery), firstRead(qc, meQuery).then(() => qc.getQueryData(meQuery.queryKey)?.role === 'person' && firstRead(qc, accessRoleQuery))]);
  const asks = qc.prefetchQuery(proposalsQuery).then(() => (qc.getQueryData(proposalsQuery.queryKey)?.length ? inTime(names(), 1500) : undefined));
  return Promise.all([qc.ensureQueryData(skillsQuery), asks]);
};
// An open API tool's page starts with the list, unless the list shows it by name alone (`requestable`): that page is
// not the reader's, and reading it would only answer 404.
export const loadTools = (qc: QueryClient, s: Pick<ToolsSearch, 'tool'>) => {
  void qc.prefetchQuery(toolGuidesQuery);
  const tool = s.tool?.startsWith('api:') ? s.tool : undefined;
  const cached = tool && qc.getQueryData(toolsQuery.queryKey)?.rows.find((r) => r.id === tool);
  if (tool && !cached) {
    return qc.ensureQueryData(toolsQuery).then((index) => {
      if (!index.rows.find((r) => r.id === tool)?.requestable) void qc.prefetchQuery(apiToolQuery(tool.slice(4)));
      return index;
    });
  }
  if (tool && cached && !cached.requestable) void qc.prefetchQuery(apiToolQuery(tool.slice(4)));
  return qc.ensureQueryData(toolsQuery);
};
// The tabs come with the list, so it is not pushed down by them, and their counts with them, so no tab moves along as
// they land; an open card comes in after.
export const loadContacts = (qc: QueryClient, s: Pick<ContactsSearch, 'type' | 'q' | 'panel'> & { link?: string }) => {
  const types = qc.ensureQueryData(typesQuery).catch(() => undefined);
  const counts = inTime(firstRead(qc, countsQuery), 1500);
  if (s.panel) void qc.prefetchQuery(cardQuery(s.panel));
  const list = qc.ensureInfiniteQueryData(contactsQuery(s.type ?? 'person', s.q ?? '', s.link ?? ''));
  return Promise.all([list, types, counts]).then(([rows]) => rows);
};

export { fileQuery, libraryPageQuery, pageKinds } from './queries';
// What the first run reads to know Google or a named tool is connected (start/SetupChat).
export { googleQuery, myGoogleQuery, toolsQuery, type ToolRow } from './queries';
