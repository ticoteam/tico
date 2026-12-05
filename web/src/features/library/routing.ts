import type { QueryClient } from '@tanstack/react-query';
import { useSyncExternalStore } from 'react';
import {
  apiToolQuery,
  archivedDocsQuery,
  cardQuery,
  contactsQuery,
  docQuery,
  docsListQuery,
  docsSearchQuery,
  externalDocAtQuery,
  externalDocQuery,
  fileQuery,
  fileSearchQuery,
  filesQuery,
  libraryPageQuery,
  proposalQuery,
  proposalsQuery,
  skillQuery,
  skillsQuery,
  skillUsageQuery,
  sourcesQuery,
  toolsQuery,
  typesQuery,
} from './queries';
import type { ContactsSearch, DocsSearch, FilesSearch, SkillsSearch, ToolsSearch } from './search';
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

/** A picture `files.view` opened is over the page: the root mounts FileViewerHost (and loads its code) from then on. */
export const useFileOpen = (): boolean => useSyncExternalStore(viewing.subscribe, () => viewing.get() !== null, () => false);

// What each page draws first, read before it draws: a read that fails is the router's fault page (no access on a 403).
// A read the first paint can do without, or one with its own fault in its place (an open tool, a card), only starts.

// Both Docs tabs show both counts.
export const loadDocs = (qc: QueryClient, s: Pick<DocsSearch, 'tab' | 'archived'>) => {
  if (s.tab === 'sources') {
    void qc.prefetchInfiniteQuery(docsListQuery);
    return qc.ensureQueryData(sourcesQuery);
  }
  void qc.prefetchQuery(sourcesQuery);
  return qc.ensureInfiniteQueryData(s.archived ? archivedDocsQuery : docsListQuery);
};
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
  if (kind === 'external') return qc.ensureQueryData(sourcesQuery);
  if (kind === 'doc') {
    if (s.q && s.q.trim().length > 1 && !archived) {
      void qc.prefetchQuery(docsSearchQuery(s.q.trim()));
      return;
    }
    return qc.ensureInfiniteQueryData(archived ? archivedDocsQuery : docsListQuery);
  }
  const extra = s.linked || s.writer || s.stale || archived ? { linked: s.linked, writer: s.writer, stale: !!s.stale, archived } : undefined;
  if (s.q && s.q.trim().length > 1) {
    void qc.prefetchQuery(fileSearchQuery(s.q, kind, tag, extra));
    if (!kind && !archived) void qc.prefetchQuery(docsSearchQuery(s.q.trim()));
    return;
  }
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
  return Promise.all([qc.ensureQueryData(skillsQuery), qc.prefetchQuery(proposalsQuery)]);
};
// An open API tool's page starts with the list, unless the list shows it by name alone (`requestable`): that page is
// not the reader's, and reading it would only answer 404.
export const loadTools = (qc: QueryClient, s: Pick<ToolsSearch, 'tool'>) => {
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
// The tabs and an open card come in after the list.
export const loadContacts = (qc: QueryClient, s: Pick<ContactsSearch, 'type' | 'q' | 'panel'> & { link?: string }) => {
  void qc.prefetchQuery(typesQuery);
  if (s.panel) void qc.prefetchQuery(cardQuery(s.panel));
  return qc.ensureInfiniteQueryData(contactsQuery(s.type ?? 'person', s.q ?? '', s.link ?? ''));
};

export { libraryPageQuery, pageKinds } from './queries';
// What the first run reads to know Google or a named tool is connected (start/SetupChat).
export { googleQuery, myGoogleQuery, toolsQuery, type ToolRow } from './queries';
