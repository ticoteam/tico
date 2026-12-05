import { infiniteQueryOptions, keepPreviousData, queryOptions, type InfiniteData } from '@tanstack/react-query';
import { answered, api, ApiError, operation, toError } from '@/api/client';
import type {
  AccessAudience,
  EmailPolicyEffective,
  EmailPolicySaved,
  InboundPhoneRequest,
  ApiTool,
  BotFile,
  DocSourceList,
  FileTags,
  InboundCompanyConnection,
  InboundInboxRow,
  InboundMessage,
  InternalDoc,
  InternalDocList,
  InternalDocResult,
  InternalDocRow,
  LetterOutPage,
  LibraryFile,
  MailboxDetail,
  MySignature,
  PolicyUpdate,
  PostalMailGrants,
  SetLettersSettingsBody,
  SkillActor as SkillActorAnswer,
  SkillDetail as SkillDetailAnswer,
  SkillFileText,
  SkillInstallTargets,
  SkillInstallView,
  SkillPropose,
  SkillProposal,
  SkillProposalDetail,
  SkillRow as SkillRowAnswer,
  SkillUsageDetail,
  SkillUsageOverview,
  SkillVersion as SkillVersionAnswer,
  SourceCreate,
  SourceEdit,
  ToolGuide as ToolGuideSaved,
  ToolGuideArchived,
  ToolGuideDetail,
  ToolGuideNeed,
  ToolGuideRow,
  ToolIndex,
  ToolIndexRow,
  WebsiteAccountCreate,
  WebsiteAccountUpdate,
  WebsiteTool,
  WebsiteToolCreate,
  WebhookCreate,
  WebhookSends,
  WebhookShown,
  WebhookUpdate,
} from '@/api/schema';
import { keys, QUIET_STALE_MS, queryClient, quietRoot, write } from '@/data';
import { sessionEpoch } from '@/data/held';
import type { Mark, Signed } from './signing';
import type { DocsSearchResults } from '@/api/schema';

/* Every Library call. Docs, files, skills, tools and contacts have no live topic (backend/events.py): they are read
   again after the person's own writes, on reconnect, and when a page opens on data older than a minute. Letters have
   the `letters` topic; the Tools page follows it while a mailing address is open.
   A call whose route is in the v2 contract goes through `operation` (src/api/client.ts), typed by it. Outside the
   contract, so on `api` and typed here: keys, credentials and their grants, access and access requests (kept internal
   on purpose, test_openapi_v2), API and MCP tool setup, tool templates, the Tools list, contacts (entities), Google and
   Gmail settings, the postal addresses, orders, intake and letters in, the mail list, and the skills helper's device
   codes. A file's bytes and a task's file upload (a form) stay on their own reads too. */
quietRoot('docs');
quietRoot('files');
quietRoot('pages');
quietRoot('skills');
quietRoot('tools');
quietRoot('contacts');

const q = (o: Record<string, string | number | boolean | null | undefined>) => {
  const p = new URLSearchParams();
  for (const [k, v] of Object.entries(o)) if (v !== undefined && v !== null && v !== '') p.set(k, String(v));
  const s = p.toString();
  return s ? `?${s}` : '';
};
const enc = encodeURIComponent;

// ---------------------------------------------------------------- docs

export type DocRow = InternalDocRow;
export type Doc = InternalDoc;
type DocPages = InfiniteData<InternalDocList>;

const docsPage = (archived: boolean) =>
  infiniteQueryOptions({
    queryKey: ['docs', archived ? 'archived' : 'list'],
    queryFn: ({ pageParam, signal }) =>
      operation('GET /api/v2/docs', { query: { archived: archived || undefined, limit: 200, cursor: pageParam || undefined } }, { signal }),
    initialPageParam: '',
    getNextPageParam: (last) => last.next_cursor ?? undefined,
  });

export const docsListQuery = docsPage(false);
export const archivedDocsQuery = docsPage(true);

export const docRows = (data: DocPages | undefined) => data?.pages.flatMap((p) => p.docs) ?? [];

function mapDocRows(cur: DocPages, change: (docs: DocRow[]) => DocRow[]): DocPages {
  return { ...cur, pages: cur.pages.map((p) => ({ ...p, docs: change(p.docs) })) };
}

export const docQuery = (id: string) =>
  queryOptions({
    queryKey: ['docs', 'detail', id],
    queryFn: () => operation('GET /api/v2/docs/{doc_id}', { path: { doc_id: id } }).then((r) => r.doc),
  });

export const docVersionsQuery = (id: string) =>
  queryOptions({
    queryKey: ['docs', 'versions', id],
    queryFn: () => operation('GET /api/v2/docs/{doc_id}/versions', { path: { doc_id: id } }).then((r) => r.versions),
  });

export const docVersionQuery = (id: string, n: number) =>
  queryOptions({
    queryKey: ['docs', 'version', id, n],
    queryFn: () => operation('GET /api/v2/docs/{doc_id}/versions/{number}', { path: { doc_id: id, number: n } }).then((r) => r.version),
    enabled: n > 0,
    // a past version never changes
    staleTime: Infinity,
  });

export const sourcesQuery = queryOptions({
  queryKey: ['docs', 'sources'],
  queryFn: () => operation('GET /api/v2/doc-sources', { query: { limit: 100 } }),
});

export const sourceDocsQuery = (id: string) =>
  infiniteQueryOptions({
    queryKey: ['docs', 'source', id],
    queryFn: ({ pageParam, signal }) => operation('GET /api/v2/doc-sources/{source_id}/documents', { path: { source_id: id }, query: { limit: 200, cursor: pageParam || undefined } }, { signal }),
    initialPageParam: '',
    getNextPageParam: (last) => last.next_cursor ?? undefined,
  });

export const externalDocQuery = (id: string) =>
  queryOptions({
    queryKey: ['docs', 'external', id],
    queryFn: () => operation('GET /api/v2/docs/external/{document_id}', { path: { document_id: id } }).then((r) => r.doc),
  });

export function createDoc(input: { title: string; body: string; path?: string }) {
  const tmp = `tmp:${Date.now()}`;
  return write<InternalDocResult>({
    key: docsListQuery.queryKey,
    optimistic: (cur: DocPages | undefined) =>
      cur && {
        ...cur,
        pages: cur.pages.map((p, i) =>
          i === 0
            ? {
                ...p,
                docs: [
                  { id: tmp, locked: false, path: input.path ?? '', title: input.title, updated_at: new Date().toISOString(), updated_by_id: '', updated_by_name: '', version: 1 },
                  ...p.docs,
                ],
              }
            : p,
        ),
      },
    send: (idempotencyKey) => operation('POST /api/v2/docs', { body: { title: input.title, body: input.body, path: input.path || null } }, { idempotencyKey }),
    settle: (cur: DocPages | undefined, answer) =>
      cur && mapDocRows(cur, (docs) => docs.map((d) => (d.id === tmp ? { ...d, id: answer.doc.id, version: answer.doc.version } : d))),
  });
}

type DocChange = { version: number; body?: string; title?: string; path?: string };

/* Saves of one doc, one at a time (FV-17): `tail` settles when the last save asked has; `moved` maps a version our own
   save went out on to the version the server answered, so a save made on a version only our own saves moved past
   goes on the newest one (someone else's change still makes it stale: 409); `pending` is what is asked and not yet
   answered, in order, so an earlier answer never covers a later edit. It goes once nothing is pending. */
interface DocSaves {
  tail: Promise<unknown>;
  moved: Map<number, number>;
  pending: { n: number; change: DocChange }[];
}
const docSaves = new Map<string, DocSaves>();
let docSaveCount = 0;

const editOf = ({ version: _version, ...rest }: DocChange) => rest;

/** Save a doc's text or title. `version` is the one the person was editing: the server refuses a stale one (409). */
export function saveDoc(id: string, change: DocChange) {
  const at = new Date().toISOString();
  // one queue per doc and session: a save made after a sign-out never waits behind, or goes on a version from, the
  // signed-out person's saves
  const epoch = sessionEpoch();
  const queue = `${epoch}:${id}`;
  const saves = docSaves.get(queue) ?? { tail: Promise.resolve(), moved: new Map<number, number>(), pending: [] };
  docSaves.set(queue, saves);
  const n = ++docSaveCount;
  saves.pending.push({ n, change });
  const before = saves.tail;
  let done!: () => void;
  saves.tail = new Promise<void>((r) => (done = r));
  // The open doc and its row in the list both change at once; the version shown stays the server's.
  const show = (cur: Doc | DocPages | undefined) => {
    if (!cur) return cur;
    if ('pages' in cur)
      return mapDocRows(cur, (docs) => docs.map((d) => (d.id === id ? { ...d, title: change.title ?? d.title, path: change.path ?? d.path, updated_at: at } : d)));
    return { ...cur, ...editOf(change), updated_at: at };
  };
  const send = async (idempotencyKey: string) => {
    await before;
    // signed out (or in as someone else) while it waited: never send it under the session there is now
    if (sessionEpoch() !== epoch) throw new Error('Signed out before this save was sent');
    let version = change.version;
    while (saves.moved.has(version)) version = saves.moved.get(version) as number;
    const answer = await operation('PATCH /api/v2/docs/{doc_id}', { path: { doc_id: id }, body: { ...change, version } }, { idempotencyKey });
    if (answer.doc.version > version) saves.moved.set(version, answer.doc.version);
    return answer;
  };
  const settle = (cur: Doc | DocPages | undefined, answer: InternalDocResult) => {
    if (!cur || 'pages' in cur) return cur;
    // something newer is already here (the stream, a read): keep it
    if (cur.version > answer.doc.version) return cur;
    const later = saves.pending.filter((p) => p.n > n).map((p) => editOf(p.change));
    return Object.assign({ ...answer.doc }, ...later) as Doc;
  };
  return write<InternalDocResult>({ key: [['docs', 'detail', id], docsListQuery.queryKey], optimistic: show, send, settle }).finally(() => {
    saves.pending = saves.pending.filter((p) => p.n !== n);
    // nothing queued: a later save is made on what the doc shows then, and is sent as it is
    if (!saves.pending.length && docSaves.get(queue) === saves) docSaves.delete(queue);
    // a save refused before its turn (offline) still lets the next one go only after the one before it
    void before.then(done);
    if (sessionEpoch() === epoch) void queryClient.invalidateQueries({ queryKey: docVersionsQuery(id).queryKey });
  });
}

export function restoreDoc(id: string, version: number) {
  const epoch = sessionEpoch();
  return write<InternalDocResult>({
    key: ['docs', 'detail', id],
    optimistic: (cur: Doc | undefined) => cur,
    send: (idempotencyKey) => operation('POST /api/v2/docs/{doc_id}/restore', { path: { doc_id: id }, body: { version } }, { idempotencyKey }),
    settle: (_cur: Doc | undefined, answer) => answer.doc,
  }).finally(() => {
    if (sessionEpoch() === epoch) void queryClient.invalidateQueries({ queryKey: docVersionsQuery(id).queryKey });
  });
}

export function refreshSource(id: string) {
  return write<unknown>({
    key: sourcesQuery.queryKey,
    optimistic: (cur: DocSourceList | undefined) =>
      cur && { ...cur, sources: cur.sources.map((s) => (s.id === id ? { ...s, status: 'updating' as const } : s)) },
    send: (idempotencyKey) => operation('POST /api/v2/doc-sources/{source_id}/refresh', { path: { source_id: id }, body: {} }, { idempotencyKey }),
  });
}

/** Archive a doc, or bring one back. `version` is the one shown: the server refuses a stale one. */
export function archiveDoc(id: string, version: number, archived: boolean) {
  const from = archived ? docsListQuery.queryKey : archivedDocsQuery.queryKey;
  return write<InternalDocResult>({
    key: from,
    wait: true,
    optimistic: (cur: DocPages | undefined) => cur && mapDocRows(cur, (docs) => docs.filter((d) => d.id !== id)),
    send: (idempotencyKey) => operation('PATCH /api/v2/docs/{doc_id}', { path: { doc_id: id }, body: { version, archived } }, { idempotencyKey }),
  }).then(async (r) => {
    // the list it moved to shows it on its next read
    await queryClient.invalidateQueries({ queryKey: archived ? archivedDocsQuery.queryKey : docsListQuery.queryKey });
    return r;
  });
}

/** Lock a doc (only owners and agent administrators may change it then), or unlock it. */
export function lockDoc(id: string, version: number, locked: boolean) {
  return write<InternalDocResult>({
    key: ['docs', 'detail', id],
    optimistic: (cur: Doc | undefined) => cur && { ...cur, locked },
    send: (idempotencyKey) => operation('PATCH /api/v2/docs/{doc_id}', { path: { doc_id: id }, body: { version, locked } }, { idempotencyKey }),
    settle: (_cur: Doc | undefined, answer) => answer.doc,
  }).then(async (r) => {
    // the list marks a locked doc
    await queryClient.invalidateQueries({ queryKey: docsListQuery.queryKey });
    return r;
  });
}

/* A doc's star writes, one at a time per doc and session: a star does not move the version, so two sent at once could
   land in either order and the last click would not win. */
const stars = new Map<string, Promise<unknown>>();

/** Star or unstar a doc so it shows in the Library Starred group. */
export function starDoc(id: string, version: number, starred: boolean) {
  const epoch = sessionEpoch();
  const queue = `${epoch}:${id}`;
  return write<InternalDocResult>({
    key: [['docs', 'detail', id], docsListQuery.queryKey],
    optimistic: (cur: Doc | DocPages | undefined) => {
      if (!cur) return cur;
      if ('pages' in cur) return mapDocRows(cur, (docs) => docs.map((d) => (d.id === id ? { ...d, starred } : d)));
      return { ...cur, starred };
    },
    send: (idempotencyKey) => {
      const sent = (stars.get(queue) ?? Promise.resolve())
        .catch(() => undefined)
        .then(() => {
          // signed out (or in as someone else) while it waited: never send it under the session there is now
          if (sessionEpoch() !== epoch) throw new Error('Signed out before this star was sent');
          return operation('PATCH /api/v2/docs/{doc_id}', { path: { doc_id: id }, body: { version, starred } }, { idempotencyKey });
        });
      stars.set(queue, sent);
      void sent.finally(() => stars.get(queue) === sent && stars.delete(queue)).catch(() => undefined);
      return sent;
    },
    // only the star: a body saved meanwhile stays as it is
    settle: (cur: Doc | DocPages | undefined, answer) => {
      if (!cur) return cur;
      if ('pages' in cur) return mapDocRows(cur, (docs) => docs.map((d) => (d.id === id ? { ...d, starred: answer.doc.starred } : d)));
      return { ...cur, starred: answer.doc.starred };
    },
  });
}

/** The types the import reads (backend/docs_import.py), up to 20 MB. */
export const IMPORT_TYPES = '.md,.markdown,.txt,.html,.htm,.docx,.pdf';
export const IMPORT_MAX = 20_000_000;

/** A file becomes a new doc: converted to Markdown by the server. */
export function importDoc(file: File, fields: { title?: string; path?: string } = {}) {
  const fd = new FormData();
  fd.append('file', file, file.name);
  if (fields.title) fd.append('title', fields.title);
  if (fields.path) fd.append('path', fields.path);
  return operation('POST /api/v2/docs/import', { body: fd }, { idempotencyKey: crypto.randomUUID() }).then(async (r) => {
    await queryClient.invalidateQueries({ queryKey: docsListQuery.queryKey });
    return r.doc;
  });
}

/** Link an outside source: an address, and what to call it. The server reads it in the background. */
export const addSource = (body: SourceCreate) =>
  operation('POST /api/v2/doc-sources', { body }, { idempotencyKey: crypto.randomUUID() }).then(async (r) => {
    await queryClient.invalidateQueries({ queryKey: sourcesQuery.queryKey });
    return r.source;
  });

/** Change a source's address, name, description or branch; `archived` takes it off the list. */
export function editSource(id: string, change: SourceEdit) {
  const keep = Object.fromEntries(Object.entries(change).filter(([k, v]) => v != null && k !== 'archived'));
  return write<unknown>({
    key: sourcesQuery.queryKey,
    wait: !!change.archived,
    optimistic: (cur: DocSourceList | undefined) =>
      cur && {
        ...cur,
        sources: change.archived ? cur.sources.filter((x) => x.id !== id) : cur.sources.map((x) => (x.id === id ? { ...x, ...keep } : x)),
      },
    send: (idempotencyKey) => operation('PATCH /api/v2/doc-sources/{source_id}', { path: { source_id: id }, body: change }, { idempotencyKey }),
  });
}

// ---------------------------------------------------------------- files

/** A list row. The server also sends the task that made the file (backend/files.py view), which its schema leaves out. */
export type FileRow = LibraryFile & { task_id?: string | null; task_title?: string | null };
export interface FileVersion {
  version: number;
  current: boolean;
  name: string | null;
  size: number | null;
  mime: string | null;
  actor: string | null;
  created_at: string;
  url: string;
  /** Set on a version a person's signing in Tico made. */
  signed?: Signed | null;
}

export interface FilesListExtra {
  linked?: string;
  writer?: string;
  stale?: boolean;
  archived?: boolean;
}

/** The filters past kind and tag, built one way for the route's loader and the page so both read the same key. */
export const filesExtra = (s: { linked?: string; writer?: string; stale?: unknown; archived?: unknown }): FilesListExtra | undefined =>
  s.linked || s.writer || s.stale || s.archived
    ? { linked: s.linked || undefined, writer: s.writer || undefined, stale: !!s.stale || undefined, archived: !!s.archived || undefined }
    : undefined;

export const filesQuery = (kind: string, tag = '', extra?: FilesListExtra) =>
  infiniteQueryOptions({
    queryKey: extra ? ['files', 'list', kind, tag, extra] : ['files', 'list', kind, tag],
    queryFn: ({ pageParam }) =>
      operation('GET /api/v2/files', {
        query: {
          limit: 100,
          kind: kind || undefined,
          tag: tag || undefined,
          linked: extra?.linked || undefined,
          writer: extra?.writer || undefined,
          stale: extra?.stale || undefined,
          archived: extra?.archived || undefined,
          cursor: pageParam || undefined,
        },
      }),
    initialPageParam: '',
    getNextPageParam: (last) => (last.has_more && last.next_cursor ? last.next_cursor : undefined),
  });

export const fileSearchQuery = (text: string, kind = '', tag = '', extra?: FilesListExtra) =>
  queryOptions({
    queryKey: extra ? ['files', 'search', text, kind, tag, extra] : ['files', 'search', text, kind, tag],
    queryFn: ({ signal }) =>
      operation(
        'GET /api/v2/files/search',
        {
          query: {
            q: text,
            limit: 50,
            kind: kind || undefined,
            tag: tag || undefined,
            linked: extra?.linked || undefined,
            writer: extra?.writer || undefined,
            stale: extra?.stale || undefined,
          },
        },
        { signal },
      ),
    enabled: text.trim().length > 1,
  });

export const fileQuery = (id: string) =>
  queryOptions({
    queryKey: ['files', 'info', id],
    queryFn: () => operation('GET /api/v2/files/{fid}/info', { path: { fid: id } }).then((r) => r.file),
  });

export const fileVersionsQuery = (id: string) =>
  queryOptions({
    queryKey: ['files', 'versions', id],
    queryFn: () => operation('GET /api/v2/files/{fid}/versions', { path: { fid: id } }).then((r): FileVersion[] => r.versions),
  });

/** A text file's words, for the preview. */
export const fileTextQuery = (id: string, version: number) =>
  queryOptions({
    queryKey: ['files', 'text', id, version],
    queryFn: () => api.get<string>(`/api/v2/files/${enc(id)}/versions/${version}`).then((t) => (typeof t === 'string' ? t : JSON.stringify(t, null, 2))),
    staleTime: Infinity,
  });

export const fileUrl = (id: string, version?: number) => (version ? `/api/v2/files/${enc(id)}/versions/${version}` : `/api/v2/files/${enc(id)}`);

/** Put one of the company's tags on a file, or take it off (backend/file_details.py); the details show the server's list. */
export function tagFile(id: string, key: string, on: boolean) {
  const info = fileQuery(id).queryKey;
  return write<FileTags>({
    key: info,
    optimistic: (cur: BotFile | undefined) =>
      cur && { ...cur, tags: on ? [...(cur.tags ?? []), { id: key, key, label: key }] : (cur.tags ?? []).filter((t) => t.key !== key) },
    settle: (cur: BotFile | undefined, answer) => cur && { ...cur, tags: answer.tags },
    send: (idempotencyKey) => operation('POST /api/v2/files/{fid}/tags', { path: { fid: id }, body: on ? { add: [key] } : { remove: [key] } }, { idempotencyKey }),
  }).then(async (r) => {
    await Promise.all([queryClient.invalidateQueries({ queryKey: ['files', 'list'] }), queryClient.invalidateQueries({ queryKey: ['files', 'search'] })]);
    return r;
  });
}

/** A person adds a file to a task (the server takes a person's upload only there). */
export function uploadFile(task: string, file: File) {
  const fd = new FormData();
  fd.append('file', file, file.name);
  return write({
    key: ['files', 'list'],
    optimistic: (cur: unknown) => cur,
    // The route takes a JSON link or a form with the file; this sends the form.
    send: (idempotencyKey) => operation('POST /api/v2/tasks/{tid}/files', { path: { tid: task }, body: fd }, { idempotencyKey }),
  });
}

// ---------------------------------------------------------------- signing (backend/file_signings.py)

const SIGNATURE_KEY = ['me', 'signature'] as const;

export const signatureQuery = queryOptions({
  queryKey: SIGNATURE_KEY,
  queryFn: () => operation('GET /api/v2/me/signature').then((r) => r.signature),
});

/** Save the person's signature (a PNG data URL), in place of any before it. */
export function saveSignature(image: string) {
  return write({
    key: SIGNATURE_KEY,
    optimistic: (cur: unknown) => cur,
    wait: true,
    settle: (_cur: unknown, answer: MySignature) => answer.signature,
    send: (idempotencyKey) => operation('PUT /api/v2/me/signature', { body: { image } }, { idempotencyKey }),
  });
}

/** The bytes of one version, as the server keeps them. */
export async function versionBytes(file: string, version: number): Promise<Uint8Array> {
  const res = await answered(fetch(`/api/v2/files/${enc(file)}/versions/${version}`, { credentials: 'same-origin' }));
  if (!res.ok) throw await toError(res);
  return new Uint8Array(await answered(res.arrayBuffer()));
}

/** Send the signed PDF as the next version of `file`, signed on `version`. The views of the file read it again. */
export async function signFile(file: string, version: number, name: string, signed: Uint8Array, marks: Mark[]) {
  const fd = new FormData();
  fd.append('version', String(version));
  fd.append('marks', JSON.stringify(marks.map((m) => ({ kind: m.kind, page: m.page }))));
  fd.append('file', new Blob([signed as BlobPart], { type: 'application/pdf' }), name);
  const answer = await write({
    // a refusal (409: the file changed meanwhile) reads the file's own view again too
    key: [fileVersionsQuery(file).queryKey, fileQuery(file).queryKey],
    optimistic: (cur: unknown) => cur,
    wait: true,
    send: (idempotencyKey) => operation('POST /api/v2/files/{fid}/signings', { path: { fid: file }, body: fd }, { idempotencyKey }),
  });
  void queryClient.invalidateQueries({ queryKey: ['files'] });
  if (answer.signing.task_id) void queryClient.invalidateQueries({ queryKey: keys.tasks.detail(answer.signing.task_id) });
  return answer;
}

// ---------------------------------------------------------------- skills

/* The Skills answers as the contract declares them (backend/api_schemas/skills.py, from backend/skills.py and
   backend/skill_usage.py). A name of a bot or person is null when its row is gone. */
export type SkillActor = SkillActorAnswer;
/** One approved version. `approved_by_id` is null when Tico approved it (its library's, backend/skill_library.py). */
export type SkillVersion = SkillVersionAnswer;
/** One row per name (backend/skills.py skills_list). A skill only Tico ships has no id (`source: 'tico'`) and is on
   the agents made from its roles: `on_count` counts them, `installs_count` stays 0. A directory skill Tico also ships
   is on its installs and those agents. `from_tico`: Tico's own (its library's, installable). `function`: the job
   function its SKILL.md names (`legal`...); any value, or none. Its `latest` is only the number, hash and date. */
export type SkillRow = SkillRowAnswer;
export type Proposal = SkillProposal;
export type SkillUse = SkillUsageOverview['skills'][number];
export type SkillInstall = SkillInstallView;
export type SkillDetail = SkillDetailAnswer;
export type SkillFile = SkillFileText;
export type ProposalDetail = SkillProposalDetail;
export type SkillRecent = SkillUsageDetail['recent'][number];

export const skillsQuery = queryOptions({
  queryKey: ['skills', 'list'],
  queryFn: () => operation('GET /api/v2/skills').then((r) => r.skills),
});

export const proposalsQuery = queryOptions({
  queryKey: ['skills', 'proposals'],
  queryFn: () => operation('GET /api/v2/skills/proposals', { query: { status: 'pending' } }).then((r) => r.proposals),
});

export const skillUsageQuery = queryOptions({
  queryKey: ['skills', 'usage'],
  queryFn: () => operation('GET /api/v2/skills/usage', { query: { days: 7 } }).then((r) => r.skills),
});

export const skillQuery = (name: string) =>
  queryOptions({
    queryKey: ['skills', 'detail', name],
    queryFn: () => operation('GET /api/v2/skills/{name}', { path: { name } }),
  });

export const skillTextQuery = (name: string, n: number) =>
  queryOptions({
    queryKey: ['skills', 'version', name, n],
    queryFn: () => operation('GET /api/v2/skills/{name}/versions/{number}', { path: { name, number: n } }).then((r) => r.version),
    enabled: n > 0,
    staleTime: Infinity,
  });

/** The reader's company role as Access gives it ('owner', 'admin'); null for anyone Access refuses (a member). */
export const accessRoleQuery = queryOptions({
  queryKey: ['skills', 'access-role'],
  queryFn: async ({ signal }) => {
    try {
      return (await api.get<{ you?: string }>('/api/v2/access', { signal })).you ?? null;
    } catch (e) {
      if ((e as { status?: number }).status === 403) return null;
      throw e;
    }
  },
});

export const proposalQuery = (id: string) =>
  queryOptions({
    queryKey: ['skills', 'proposal', id],
    queryFn: () => operation('GET /api/v2/skills/proposals/{pid}', { path: { pid: id } }),
  });

const dropProposal = (id: string) => (cur: Proposal[] | undefined) => cur?.filter((p) => p.id !== id);

export function approveProposal(id: string, acknowledged = false) {
  return write<unknown>({
    key: proposalsQuery.queryKey,
    wait: true,
    optimistic: dropProposal(id),
    send: (idempotencyKey) => operation('POST /api/v2/skills/proposals/{pid}/approve', { path: { pid: id }, body: acknowledged ? { acknowledged: true } : {} }, { idempotencyKey }),
  });
}

/** Who a skill may go to: the reader, agents, people, and teams (each team as its current members). */
export type InstallTargets = SkillInstallTargets;

/** Who may get this skill: the agents whose role already ships it are left out (they have it as a file). */
export const installTargetsQuery = (skill: string) =>
  queryOptions({
    queryKey: ['skills', 'install-targets', skill],
    queryFn: () => operation('GET /api/v2/skills/install-targets', { query: { skill } }),
  });

export type InstallFor = Array<{ target_type: 'Bot' | 'Human'; target_id: string }>;

/** Install for one teammate, or for several at once (a team). `version` pins one; none follows the latest. */
export function installSkill(name: string, targets: InstallFor, version?: number) {
  const policy = version ? { version_policy: 'pinned' as const, pinned_version: version } : { version_policy: 'latest' as const };
  const one = targets.length === 1 && targets[0];
  const opts = { idempotencyKey: crypto.randomUUID() };
  const sent = one
    ? operation('POST /api/v2/skills/{name}/installs', { path: { name }, body: { ...one, ...policy } }, opts)
    : operation('POST /api/v2/skills/{name}/installs/bulk', { path: { name }, body: { targets, ...policy } }, opts);
  return sent.then(() => queryClient.invalidateQueries({ queryKey: ['skills'] }));
}

/** Connect Claude Code: the computer waiting on the code its skills helper shows (backend/skill_devices.py). Not a
    query: the code is a one-time approval, held in the dialog's state only, never a query key or the cache. */
export const previewDevice = (code: string) =>
  api.get<{ user_code: string; label: string | null; expires_at: string }>(`/api/v2/skills/devices/codes/${enc(code)}`);

export const decideDevice = (code: string, approve: boolean, share: boolean) =>
  api.post(`/api/v2/skills/devices/codes/${enc(code)}/${approve ? 'approve' : 'deny'}`, { reporting_enabled: approve && share });

/** How a skill is named (clients/skills.py NAME, the rule the server checks). */
export const SKILL_NAME = /^[a-z0-9][a-z0-9._-]{0,79}$/;

/** A new skill as its SKILL.md, waiting for an admin's OK after screening (backend/skills.py propose: no
    `base_version`, so nothing it replaces). It waits at the top of the list once the answer is in. */
export function proposeSkill(input: { name: string; text: string; note?: string; task?: string; files?: SkillFile[]; base?: number }) {
  const body: SkillPropose = {
    name: input.name,
    files: input.files ?? [{ path: 'SKILL.md', content: input.text }],
    ...(input.note && { note: input.note }),
    ...(input.task && { task_id: input.task }),
    ...(input.base && { base_version: input.base }),
  };
  return write<{ proposal: Proposal }>({
    key: proposalsQuery.queryKey,
    // nothing to show before the server names it
    optimistic: (cur: Proposal[] | undefined) => cur,
    send: (idempotencyKey) => operation('POST /api/v2/skills/proposals', { body }, { idempotencyKey }),
    // the server withdraws the proposer's earlier pending one for the name
    settle: (cur: Proposal[] | undefined, answer) => cur && [answer.proposal, ...cur.filter((p) => p.name !== answer.proposal.name)],
  }).then((r) => r.proposal);
}

/** The skill's folder with its SKILL.md as `text`: every other file kept, since a proposal is the whole folder. */
export function withMain(files: readonly SkillFile[], text: string): SkillFile[] {
  const at = files.findIndex((f) => /(^|\/)SKILL\.md$/i.test(f.path));
  if (at < 0) return [{ path: 'SKILL.md', content: text }, ...files];
  return files.map((f, i) => (i === at ? { ...f, content: text } : f));
}

export function declineProposal(id: string, reason: string) {
  return write<unknown>({
    key: proposalsQuery.queryKey,
    wait: true,
    optimistic: dropProposal(id),
    send: (idempotencyKey) => operation('POST /api/v2/skills/proposals/{pid}/decline', { path: { pid: id }, body: { reason } }, { idempotencyKey }),
  });
}

// ---------------------------------------------------------------- tools

export type ToolRow = ToolIndexRow;
/** One Tico address or number as the inboxes list reads it. */
export type Inbox = InboundInboxRow;
export interface MailItem {
  id: string;
  kind: string;
  summary: string;
  sender: string;
  status: string;
  received_at: string;
}

/** Every page of the index (its `next` cursor), so the list groups and searches all of it. */
export const toolsQuery = queryOptions({
  queryKey: ['tools', 'index'],
  queryFn: async (): Promise<ToolIndex> => {
    const first = await operation('GET /api/v2/tool-index', { query: { limit: 200 } });
    let rows = first.rows;
    let next = first.next;
    for (let page = 0; next && page < INDEX_PAGES; page++) {
      const more = await operation('GET /api/v2/tool-index', { query: { limit: 200, cursor: String(next) } });
      rows = [...rows, ...more.rows];
      next = more.next;
    }
    return { ...first, rows, next: null };
  },
});
const INDEX_PAGES = 20;

/** After GitHub's return: Tools read again, and the index as the server has it now. */
export async function rereadTools(): Promise<ToolIndex> {
  await queryClient.invalidateQueries({ queryKey: ['tools'] });
  return queryClient.fetchQuery(toolsQuery);
}

/** After GitHub's sign-in return: the App as the server reads it now, whose `authorized` says the sign-in held. */
export const readGithubApp = () => operation('GET /api/v2/github/app');

export const apiToolQuery = (id: string) =>
  queryOptions({
    queryKey: ['tools', 'api', id],
    queryFn: () => operation('GET /api/v2/api-tools/{tool_id}', { path: { tool_id: id } }),
  });

/** A connection on a vendor's page (GET /api/v2/tool-vendors/{vendor}), a summary: an API tool's comes with who can
    use it at which level (the first few, `access_total` all) and whether it is an MCP server; the rest is its own page.
    Under the index's key, so whatever reads Tools again reads the vendors too. */
export type VendorRow = ToolIndexRow & {
  access?: ApiTool['access'];
  access_total?: number;
  mcp?: boolean;
};
export const vendorQuery = (vendor: string) =>
  queryOptions({
    queryKey: ['tools', 'index', 'vendor', vendor],
    queryFn: () => operation('GET /api/v2/tool-vendors/{vendor}', { path: { vendor } }),
  });

/** A service Find or connect offers (backend/tool_services.py `catalog`): how a pasted key goes on a call, the site a
    person signs in to, and the vendor's MCP server where it has one. */
export interface CatalogService {
  id: string;
  name: string;
  auth_scheme: string;
  site: string;
  mcp_url: string;
}
export const catalogQuery = queryOptions({
  queryKey: ['tools', 'catalog'],
  queryFn: () => api.get<{ services?: CatalogService[] }>('/api/v2/tool-templates').then((r) => r.services ?? []),
  staleTime: Infinity,
});

/* The registry (GET /api/v2/tool-guides, backend/tool_guides.py, its answers backend/api_answers/tool_guides.py):
   every tool the company knows, a vendor's (its slug is the vendor's) or one built here, with what it is for, how to
   use it, the company's guidance and who uses it. Under the tools root, so whatever reads Tools again reads it too. */

export type { ToolGuideRow };
export type ToolOrigin = ToolGuideRow['origin'];
export type ToolNeed = ToolGuideNeed;
/** A tool's page: the guide with its access, the agents that use it and what they learned. */
export type ToolGuide = ToolGuideDetail;
/** What a write changes (PUT /api/v2/tool-guides/<slug>, ToolGuideWrite): only what is sent. */
export type ToolGuideChange = Partial<Pick<ToolGuideSaved, 'name' | 'origin' | 'category' | 'summary' | 'instructions' | 'guidance' | 'source' | 'needs' | 'commands'>>;

export const toolGuidesQuery = queryOptions({
  queryKey: ['tools', 'guides'],
  queryFn: async (): Promise<ToolGuideRow[]> => {
    let page = await operation('GET /api/v2/tool-guides');
    let rows = page.tool_guides ?? [];
    for (let n = 0; page.next && n < INDEX_PAGES; n++) {
      page = await operation('GET /api/v2/tool-guides', { query: { cursor: page.next } });
      rows = [...rows, ...(page.tool_guides ?? [])];
    }
    return rows;
  },
});
export const toolGuideQuery = (slug: string) =>
  queryOptions({
    queryKey: ['tools', 'guide', slug],
    queryFn: () => operation('GET /api/v2/tool-guides/{slug}', { path: { slug } }),
  });

/** What a guide's write or archive changes elsewhere: the list, every tool page (one read by an alias, `gh`, holds the
    same guide), and the agents' Tools and their Add tool picker (team/queries.ts agentToolsQuery, findToolsQuery). */
const guideChanged = () =>
  Promise.all([
    queryClient.invalidateQueries({ queryKey: ['tools', 'guides'] }),
    queryClient.invalidateQueries({ queryKey: ['tools', 'guide'] }),
    queryClient.invalidateQueries({ queryKey: ['team', 'tools'] }),
    queryClient.invalidateQueries({ queryKey: ['team', 'tool-find'] }),
  ]);

/** A guide written or changed (any teammate may): shown once the server agrees, then the tool (its answer has no
    access, users or learnings: the page reads them again), the list and the agents' Tools read again. */
export const saveToolGuide = (slug: string, change: ToolGuideChange) =>
  write<ToolGuideSaved>({
    key: ['tools', 'guide', slug],
    wait: true,
    optimistic: (cur: ToolGuideDetail | undefined) => cur && { ...cur, ...change },
    send: (idempotencyKey) => operation('PUT /api/v2/tool-guides/{slug}', { path: { slug }, body: change }, { idempotencyKey }),
  }).then(async (saved) => {
    await guideChanged();
    return saved;
  });

/** Archived (its owner, the Tools Owner or a credential admin): out of the list once the server agrees; a vendor's
    Tools rows stay, with no guide. */
export async function archiveToolGuide(slug: string) {
  await write<ToolGuideArchived>({
    key: toolGuidesQuery.queryKey,
    wait: true,
    optimistic: (cur: ToolGuideRow[] | undefined) => cur?.filter((r) => r.slug !== slug),
    send: (idempotencyKey) => operation('DELETE /api/v2/tool-guides/{slug}', { path: { slug } }, { idempotencyKey }),
  });
  queryClient.removeQueries({ queryKey: toolGuideQuery(slug).queryKey });
  await guideChanged();
}

/** Whether a slug already names a tool in the registry (its guide reads; a 404 is free), so a new built tool never
    writes over one: the PUT would change it in place. */
export async function guideTaken(slug: string): Promise<boolean> {
  try {
    await operation('GET /api/v2/tool-guides/{slug}', { path: { slug } });
    return true;
  } catch (err) {
    if (err instanceof ApiError && err.status === 404) return false;
    throw err;
  }
}

/** A built tool's slug from its name: `Weekly churn report` is `weekly-churn-report`. */
export const slugOf = (name: string) =>
  name
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-+|-+$/g, '')
    .slice(0, 61)
    .replace(/-+$/, '');

/** The job functions skills and tools are filed under (clients/skills.py FUNCTIONS), in the menu's order. */
export const FUNCTIONS = [
  'tico',
  'legal',
  'marketing',
  'growth',
  'sales',
  'customers',
  'finance',
  'product',
  'engineering',
  'people',
  'operations',
  'hardware',
  'data',
  'security',
] as const;
export const functionLabel = (f: string) => f.charAt(0).toUpperCase() + f.slice(1);

/** A person asks for an agent's level on a tool: granted at once when it can be, else a card to whoever can grant it. */
export const requestAccess = (body: { resource: string; level: 'read' | 'read_write'; for_bot: string; why?: string }) =>
  api.post<{ state?: string }>('/api/v2/access-requests', body);

export const websiteToolQuery = (id: string) =>
  queryOptions({
    queryKey: ['tools', 'website', id],
    queryFn: () => operation('GET /api/v2/website-tools/{tool_id}', { path: { tool_id: id } }),
  });

export const mailboxQuery = (id: string) =>
  queryOptions({
    queryKey: ['tools', 'mailbox', id],
    queryFn: () => operation('GET /api/v2/mailboxes/{mid}', { path: { mid: id } }),
  });

export const inboxesQuery = queryOptions({
  queryKey: ['tools', 'inboxes'],
  queryFn: () => operation('GET /api/v2/inbound/inboxes').then((r) => r.inboxes),
});

export const inboxMessagesQuery = (inbox: string) =>
  queryOptions({
    queryKey: ['tools', 'messages', inbox],
    queryFn: () => operation('GET /api/v2/inbound/messages', { query: { inbox_ids: inbox, limit: 20 } }).then((r) => r.messages),
  });

/** Letters out: the `letters` topic feeds this key while the page follows it. */
export const lettersQuery = queryOptions({
  queryKey: ['letters'],
  queryFn: () => operation('GET /api/v2/letters', { query: { limit: 20 } }).then((r) => r.items),
  staleTime: QUIET_STALE_MS,
});

type Key = ApiTool['keys'][number];
const withKeys = (f: (keys: Key[]) => Key[]) => (cur: ApiTool | undefined) => cur && { ...cur, keys: f(cur.keys) };

/** A new key. The value goes to the server once and never comes back: the row shows only a mask. */
export function addKey(tool: string, name: string, value: string) {
  const tmp = `tmp:${Date.now()}`;
  return write<unknown>({
    key: ['tools', 'api', tool],
    optimistic: withKeys((keys) => [...keys, { id: tmp, name, preview: '••••', access_level: 'read_write' }]),
    send: (idempotencyKey) => api.post(`/api/v2/api-tools/${enc(tool)}/keys`, { name, value }, { idempotencyKey }),
  });
}

export function replaceKey(tool: string, key: string, value: string) {
  return write<unknown>({
    key: ['tools', 'api', tool],
    optimistic: withKeys((keys) => keys.map((k) => (k.id === key ? { ...k, preview: '••••' } : k))),
    send: (idempotencyKey) => api.patch(`/api/v2/api-tools/${enc(tool)}/keys/${enc(key)}`, { value }, { idempotencyKey }),
  });
}

export function removeKey(tool: string, key: string) {
  return write<unknown>({
    key: ['tools', 'api', tool],
    wait: true,
    optimistic: withKeys((keys) => keys.filter((k) => k.id !== key)),
    send: (idempotencyKey) => api.delete(`/api/v2/api-tools/${enc(tool)}/keys/${enc(key)}`, { idempotencyKey }),
  });
}

export function checkTool(tool: string) {
  return write<unknown>({
    key: ['tools', 'api', tool],
    optimistic: (cur: ApiTool | undefined) => cur && { ...cur, status: { text: 'Checking', tone: 'run' as const } },
    send: (idempotencyKey) => api.post(`/api/v2/api-tools/${enc(tool)}/check`, {}, { idempotencyKey }),
  });
}

/** One-tap connect: the server gives the provider's sign-in address, and its callback brings the person back. */
export const startSignIn = (tool: string) => api.post<{ authorize_url: string }>(`/api/v2/api-tools/${enc(tool)}/sign-in`, {});

/* Adding a tool: the server makes it and answers its id; the list reads again. */

const made = async (send: Promise<{ id: string }>, keys: readonly unknown[][] = []) => {
  const r = await send;
  await Promise.all([toolsQuery.queryKey, ...keys].map((queryKey) => queryClient.invalidateQueries({ queryKey })));
  return r;
};

/** What an MCP server asks for: a token, its own sign-in (`dcr`: it registers us itself), or nothing. */
export interface McpProbe {
  url: string;
  token: boolean;
  oauth: boolean;
  dcr: boolean;
  open: boolean;
  server?: string | null;
}
export const probeMcp = (url: string) => api.post<McpProbe>('/api/v2/mcp-tools/probe', { url });

export interface McpAdd {
  name: string;
  url: string;
  auth: 'token' | 'oauth';
  token?: string;
  header?: string;
  client_id?: string;
  client_secret?: string;
}
export const addMcp = (body: McpAdd) => made(api.post<{ id: string }>('/api/v2/mcp-tools', body));

export interface ApiAdd {
  name: string;
  service?: string;
  base_url?: string;
  auth_scheme: string;
  check_path?: string;
  /** Its first key, stored with it in one write: a refused key makes no tool. */
  key?: string;
}
/** `idempotencyKey`: one per attempt the person makes, so sending again never makes a second tool. */
export const addApiTool = (body: ApiAdd, idempotencyKey?: string) => made(api.post<{ id: string }>('/api/v2/api-tools', body, { idempotencyKey }));

/** A login: a shared one for every agent, or one person's or agent's own (`holder`). No password: signed in by hand. */
export interface LoginAdd {
  username?: string;
  password?: string;
  totp?: string;
  holder?: string;
  all_bots?: boolean;
}
export const addWebsite = (site: string) => made(operation('POST /api/v2/website-tools', { body: { sites: [site] } satisfies WebsiteToolCreate }));
export const addAccount = (tool: string, login: LoginAdd) =>
  made(operation('POST /api/v2/website-tools/{tool_id}/accounts', { path: { tool_id: tool }, body: login satisfies WebsiteAccountCreate }), [['tools', 'website', tool]]);
/** Only what changed is sent; `totp: null` takes the authenticator off. */
export const replaceLogin = (tool: string, account: string, change: WebsiteAccountUpdate) =>
  made(
    operation('PATCH /api/v2/website-tools/{tool_id}/accounts/{account_id}', { path: { tool_id: tool, account_id: account }, body: change }).then(() => ({ id: account })),
    [['tools', 'website', tool]],
  );

/** Who may use a tool changed: the list's faces and the vendors' access lists (under the index's key) read again. */
const whoChanged = () => void queryClient.invalidateQueries({ queryKey: toolsQuery.queryKey });

export function setAccess(tool: string, subject: string, level: 'read' | 'read_write' | 'none') {
  return write<unknown>({
    key: ['tools', 'api', tool],
    wait: level === 'none',
    optimistic: (cur: ApiTool | undefined) =>
      cur && {
        ...cur,
        access: level === 'none' ? cur.access.filter((a) => a.subject !== subject) : cur.access.map((a) => (a.subject === subject ? { ...a, level } : a)),
      },
    send: (idempotencyKey) => api.put(`/api/v2/api-tools/${enc(tool)}/access/${enc(subject)}`, { level }, { idempotencyKey }),
  }).finally(whoChanged);
}

/* Changing a tool. Each reads the tool (and the list, whose name and status it shows) again once the server agrees. */

const toolChanged = (key: readonly unknown[]) =>
  Promise.all([queryClient.invalidateQueries({ queryKey: key }), queryClient.invalidateQueries({ queryKey: toolsQuery.queryKey })]);
/** After a change the list shows too (a name, a state): the list reads again. */
const andList = async <T,>(sent: Promise<T>) => {
  const r = await sent;
  await queryClient.invalidateQueries({ queryKey: toolsQuery.queryKey });
  return r;
};

export interface ApiToolChange {
  name?: string;
  service?: string;
  base_url?: string;
  auth_scheme?: string;
  check_path?: string;
}
export function editApiTool(tool: string, change: ApiToolChange) {
  return andList(
    write<unknown>({
      key: ['tools', 'api', tool],
      optimistic: (cur: ApiTool | undefined) => cur && { ...cur, tool: { ...cur.tool, ...change } },
      send: (idempotencyKey) => operation('PATCH /api/v2/api-tools/{tool_id}', { path: { tool_id: tool }, body: change }, { idempotencyKey }),
    }),
  );
}

/** Mark (`on`) or unmark one of an MCP tool's tools Only reads: one its server does not mark read-only that a bot at
    Read may then call. Only that name changes, so a page loaded before another administrator's change never undoes
    it. An administrator's to set; the server stores who marked each. */
export function setOnlyReads(tool: string, name: string, on: boolean) {
  return write<unknown>({
    key: ['tools', 'api', tool],
    optimistic: (cur: ApiTool | undefined) => {
      if (!cur?.mcp) return cur;
      const rest = cur.mcp.only_reads.filter((m) => m.name !== name);
      return { ...cur, mcp: { ...cur.mcp, only_reads: on ? [...rest, { name, by: '', at: '', listed: true, active: true }] : rest } };
    },
    send: (idempotencyKey) => operation('PATCH /api/v2/api-tools/{tool_id}', { path: { tool_id: tool }, body: on ? { only_reads_on: [name] } : { only_reads_off: [name] } }, { idempotencyKey }),
  });
}

/** A key's own end date (`''` clears it). A vendor's date is the vendor's: the server refuses a change to it. */
export function setKeyExpiry(tool: string, key: string, expiresOn: string) {
  return write<unknown>({
    key: ['tools', 'api', tool],
    optimistic: withKeys((keys) => keys.map((k) => (k.id === key ? { ...k, expires_on: expiresOn || null } : k))),
    send: (idempotencyKey) => api.patch(`/api/v2/api-tools/${enc(tool)}/keys/${enc(key)}`, { expires_on: expiresOn }, { idempotencyKey }),
  });
}

type Setting = NonNullable<ApiTool['settings']>[number];
const withSettings = (f: (s: Setting[]) => Setting[]) => (cur: ApiTool | undefined) => cur && { ...cur, settings: f(cur.settings ?? []) };

/** A run setting: a plain value a call carries (an account id, a region), never a secret. */
export function saveSetting(tool: string, setting: { id?: string; name: string; value: string }) {
  const { id, name, value } = setting;
  return write<unknown>({
    key: ['tools', 'api', tool],
    optimistic: withSettings((list) =>
      id ? list.map((s) => (s.id === id ? { ...s, name, value } : s)) : [...list, { id: `tmp:${Date.now()}`, name, value, updated_at: new Date().toISOString() }],
    ),
    send: (idempotencyKey) =>
      id
        ? api.patch(`/api/v2/api-tools/${enc(tool)}/settings/${enc(id)}`, { name, value }, { idempotencyKey })
        : api.post(`/api/v2/api-tools/${enc(tool)}/settings`, { name, value }, { idempotencyKey }),
  });
}

export function removeSetting(tool: string, id: string) {
  return write<unknown>({
    key: ['tools', 'api', tool],
    wait: true,
    optimistic: withSettings((list) => list.filter((s) => s.id !== id)),
    send: (idempotencyKey) => api.delete(`/api/v2/api-tools/${enc(tool)}/settings/${enc(id)}`, { idempotencyKey }),
  });
}

/**
 * A stored secret, read once for the person who asked (the server logs it). Deliberately not a query: the value is
 * never cached, and the caller keeps it in its own state only while it is shown.
 */
export const revealSecret = (credential: string) =>
  api.post<{ value?: string; password?: string }>(`/api/v2/credentials/${enc(credential)}/reveal`, {}).then((r) => r.value ?? r.password ?? '');

/** What a paste holds, item by item: names and masked previews, never the values. Nothing is stored. */
export interface PasteItem {
  role: string;
  name: string;
  preview: string;
}
export const classifyPaste = (text: string) => api.post<{ template?: string | null; items: PasteItem[] }>('/api/v2/tool-templates/classify', { text });
/** Stores a paste on a tool in one step: each secret as a key, each plain value as a run setting. */
export const pasteKeys = (tool: string, text: string) =>
  api.post<{ keys: number; settings: number }>(`/api/v2/api-tools/${enc(tool)}/paste`, { text }).then(async (r) => {
    await toolChanged(['tools', 'api', tool]);
    return r;
  });

export interface WebsiteChange {
  name?: string;
  sites?: string[];
}
export function editWebsite(tool: string, change: WebsiteChange) {
  return andList(
    write<unknown>({
      key: ['tools', 'website', tool],
      optimistic: (cur: WebsiteTool | undefined) => cur && { ...cur, tool: { ...cur.tool, ...change } },
      send: (idempotencyKey) => operation('PATCH /api/v2/website-tools/{tool_id}', { path: { tool_id: tool }, body: change }, { idempotencyKey }),
    }),
  );
}

/** The sign-in code the account's authenticator shows now. Not cached: it changes every half minute. */
export const signInCode = (tool: string, account: string) =>
  operation('GET /api/v2/website-tools/{tool_id}/accounts/{account_id}/code', { path: { tool_id: tool, account_id: account } });

/** One message that came in, a page of its text at a time (it is untrusted: shown as text, never as a page). */
export const readMessage = (message: string, offset = 0) =>
  operation('GET /api/v2/inbound/messages/{ident}', { path: { ident: message }, query: { offset: offset || undefined } });

const inboxesChanged = () => toolChanged(inboxesQuery.queryKey);

export const addTicoAddress = (name: string) =>
  operation('POST /api/v2/inbound/inboxes', { body: { kind: 'email', name } }).then(async (r) => {
    await inboxesChanged();
    return r.inbox_id;
  });

/** Asks for a monthly US mobile number. No purchase: a quote comes back for a person to accept. */
export const requestNumber = (name: string) => operation('POST /api/v2/inbound/phone-requests', { body: { name } }).then(inboxesChanged);

export function editInbox(inbox: string, change: { name: string; used_for?: string | null }) {
  return andList(
    write<unknown>({
      key: inboxesQuery.queryKey,
      optimistic: (cur: Inbox[] | undefined) => cur?.map((b) => (b.inbox_id === inbox ? { ...b, ...change } : b)),
      send: (idempotencyKey) => operation('PATCH /api/v2/inbound/inboxes/{ident}', { path: { ident: inbox }, body: change }, { idempotencyKey }),
    }),
  );
}

/** Retires an address, or stops renewing a number. `confirm`: the address typed back when something depends on it. */
export const releaseInbox = (inbox: string, confirm: string) =>
  operation('POST /api/v2/inbound/inboxes/{ident}/release', { path: { ident: inbox }, body: { confirm } }).then(inboxesChanged);

export const connectMailbox = (address: string, shared: boolean) =>
  made(operation('POST /api/v2/mailboxes', { body: { address, shared } }).then((r) => ({ id: r.mailbox.id })));

/** A mailing address, shared or private, in one state. Paid monthly: the person's own order. */
export const orderAddress = (body: { kind: 'shared' | 'private'; state: string; company_name: string }) =>
  andList(api.post<unknown>('/api/v2/postal/orders', body, { idempotencyKey: crypto.randomUUID() }));

/* An outgoing webhook: where it sends, what it sends, how its sends went. */

export const webhookQuery = (id: string) =>
  queryOptions({
    queryKey: ['tools', 'webhook', id],
    queryFn: () => operation('GET /api/v2/webhooks/{hook_id}', { path: { hook_id: id } }),
  });

export const webhookSendsQuery = (id: string) =>
  queryOptions({
    queryKey: ['tools', 'webhook', id, 'sends'],
    queryFn: () => operation('GET /api/v2/webhooks/{hook_id}/sends', { path: { hook_id: id }, query: { limit: 20 } }).then((r) => r.items),
  });

/** Pause or send again. */
export function setWebhookOn(id: string, on: boolean) {
  return andList(
    write<unknown>({
      key: ['tools', 'webhook', id],
      optimistic: (cur: WebhookShown | undefined) => cur && { ...cur, webhook: { ...cur.webhook, paused_reason: on ? '' : 'Paused' } },
      send: (idempotencyKey) =>
        on
          ? operation('POST /api/v2/webhooks/{hook_id}/resume', { path: { hook_id: id }, body: {} }, { idempotencyKey })
          : operation('POST /api/v2/webhooks/{hook_id}/pause', { path: { hook_id: id }, body: {} }, { idempotencyKey }),
    }),
  );
}

/** A made-up event to the endpoint, to see that it answers. */
export const sendTestEvent = (id: string) =>
  operation('POST /api/v2/webhooks/{hook_id}/send', { path: { hook_id: id }, body: { type: 'custom.test', subject: 'Test' } }).then(() =>
    queryClient.invalidateQueries({ queryKey: ['tools', 'webhook', id] }),
  );

export function cancelLetter(id: string) {
  return write<unknown>({
    key: lettersQuery.queryKey,
    optimistic: (cur: LetterOutPage['items'] | undefined) => cur?.map((l) => (l.id === id ? { ...l, status: 'canceled', can_cancel: false } : l)),
    send: (idempotencyKey) => operation('POST /api/v2/letters/{letter_id}/cancel', { path: { letter_id: id } }, { idempotencyKey }),
  });
}

/* Stored keys, a declared tool, a mailbox, who reads an address, a website's accounts, a webhook's sends, letters and
   messages. A secret is only ever sent from here, or handed back to the one caller that asked: nothing caches one. */

export interface KeyGrant {
  id: string;
  /** 'human:<id>', 'bot:<id>', 'computers' or 'computer:<id>'. */
  subject: string;
  can_revoke?: boolean;
}
/** A stored credential as GET /api/v2/credentials lists it (backend/credentials.py): never its value. */
export interface StoredKey {
  id: string;
  name: string;
  username: string;
  kind: string;
  env: string;
  preview?: string;
  source: string;
  revision: number;
  updated_at?: string;
  stored: boolean;
  can_reveal?: boolean;
  can_remove?: boolean;
  /** The API tool that holds it as a key; null for a key no tool holds. */
  tool_id?: string | null;
  last_used_at?: string | null;
  last_used_by?: string;
  remove_only?: boolean;
  grants: KeyGrant[];
}
export interface Vault {
  credentials: StoredKey[];
  can_manage: boolean;
  people: { id: string; name: string; email?: string }[];
  bots: { id: string; slug?: string; name: string }[];
}

/** Whoever may open the vault; anyone else gets a 403 (the page then says so, and Tools lists no keys). */
export const vaultQuery = queryOptions({ queryKey: ['tools', 'credentials'], queryFn: () => api.get<Vault>('/api/v2/credentials'), retry: false });
const onKeys = (f: (keys: StoredKey[]) => StoredKey[]) => (cur: Vault | undefined) => cur && { ...cur, credentials: f(cur.credentials) };
const onKey = (id: string, f: (k: StoredKey) => StoredKey) => onKeys((keys) => keys.map((k) => (k.id === id ? f(k) : k)));

/** A new value for a stored key. The value goes once and never comes back; the rest of the key is sent as it was. */
export function rotateKey(key: StoredKey, value: string) {
  const { name, username, kind, env, source, revision } = key;
  return andList(
    write<unknown>({
      key: vaultQuery.queryKey,
      optimistic: onKey(key.id, (k) => ({ ...k, stored: true })),
      send: (idempotencyKey) => api.post(`/api/v2/credentials/${enc(key.id)}`, { name, username, kind, env, source, secret: value, expected_revision: revision }, { idempotencyKey }),
    }),
  );
}
/** A key a declared tool names but the vault does not hold yet. */
export const storeKey = (body: { name: string; kind: string; env: string; source: string; secret: string }) =>
  made(api.post<{ id: string }>('/api/v2/credentials', { ...body, username: '' }), [vaultQuery.queryKey]);
export const grantKey = (key: string, subject: string) =>
  write<unknown>({
    key: vaultQuery.queryKey,
    optimistic: onKey(key, (k) => ({ ...k, grants: [...k.grants, { id: `tmp:${subject}`, subject }] })),
    send: (idempotencyKey) => api.post(`/api/v2/credentials/${enc(key)}/grants`, { subject }, { idempotencyKey }),
  });
export const revokeKey = (key: string, grant: string) =>
  write<unknown>({
    key: vaultQuery.queryKey,
    wait: true,
    optimistic: onKey(key, (k) => ({ ...k, grants: k.grants.filter((g) => g.id !== grant) })),
    send: (idempotencyKey) => api.post(`/api/v2/credentials/${enc(key)}/grants/${enc(grant)}/revoke`, {}, { idempotencyKey }),
  });
export const deleteKey = (key: string) =>
  andList(
    write<unknown>({
      key: vaultQuery.queryKey,
      wait: true,
      optimistic: onKeys((keys) => keys.filter((k) => k.id !== key)),
      send: (idempotencyKey) => api.delete(`/api/v2/credentials/${enc(key)}`, { idempotencyKey }),
    }),
  );

/** A tool an agent declares (GET /api/v2/tools). */
export interface Service {
  service: string;
  title: string;
  kind: string;
  summary: string;
  credentials: string[];
  aliases?: string[];
  writes: 'never' | 'approval' | 'allowed';
  status?: string;
  bots?: string[];
  connections?: { bot: string; status?: string; write?: 'never' | 'approval' | 'allowed'; problem?: string; env?: string }[];
}
export const servicesQuery = queryOptions({
  queryKey: ['tools', 'services'],
  queryFn: () => api.get<{ integrations?: Service[] }>('/api/v2/tools').then((r) => r.integrations ?? []),
});
/** What its page says (`body`, markdown). */
export const servicePageQuery = (service: string) =>
  queryOptions({ queryKey: ['tools', 'service', service], queryFn: () => api.get<{ body?: string }>(`/api/v2/tools/${enc(service)}`) });

/** Variables a tool names (ACME_API_KEY), from its page and from the entries agents declare. */
export function envsOf(s: Service): string[] {
  const out = new Set<string>();
  for (const t of s.credentials) for (const m of t.match(/\b[A-Z](?:[A-Z0-9_]|<[A-Z]+>){2,}/g) ?? []) out.add(m);
  for (const c of s.connections ?? []) if (c.env) out.add(c.env);
  return [...out].filter((e) => e.includes('_') && !e.includes('<'));
}
/** The stored keys a declared tool uses: by variable, by name, or by where they came from (ui/app/integrations.ts). */
export function keysOf(s: Service, keys: StoredKey[]): StoredKey[] {
  const envs = new Set(envsOf(s));
  const names = new Set([s.service, s.title, ...(s.aliases ?? [])].map((x) => x.toLowerCase()));
  return keys.filter((k) => {
    if (k.env && envs.has(k.env)) return true;
    const source = k.source.toLowerCase();
    return names.has(k.name.toLowerCase()) || names.has(source) || source.startsWith(`${s.service}:`) || source.startsWith(`${s.service}/`);
  });
}

/** The teams Tools narrows by, and an address's readers pick from. */
export const teamsQuery = queryOptions({
  queryKey: ['tools', 'groups'],
  queryFn: () => operation('GET /api/v2/groups'),
});

/* A mailbox: each write answers the mailbox as it is now, which takes the place of what was shown. */

type Access = MailboxDetail['accesses'][number];
const onMailbox = (mailbox: string, f: (d: MailboxDetail) => MailboxDetail, send: (idempotencyKey: string) => Promise<MailboxDetail>) =>
  andList(write<MailboxDetail>({ key: mailboxQuery(mailbox).queryKey, optimistic: (cur?: MailboxDetail) => cur && f(cur), send, settle: (_cur, d) => d }));
const onAccesses = (f: (a: Access[]) => Access[]) => (d: MailboxDetail) => ({ ...d, accesses: f(d.accesses) });

export const addMailboxAccess = (mailbox: string, grantee_type: 'person' | 'bot', grantee_id: string, level: 'read' | 'read_write') =>
  onMailbox(
    mailbox,
    (d) => {
      const name = d.candidates.find((c) => c.id === grantee_id)?.name ?? grantee_id;
      return { ...onAccesses((a) => [...a, { id: `tmp:${grantee_id}`, grantee_type, grantee_id, level, name, implicit: false } as Access])(d), candidates: d.candidates.filter((c) => c.id !== grantee_id) };
    },
    (idempotencyKey) => operation('POST /api/v2/mailboxes/{mid}/accesses', { path: { mid: mailbox }, body: { grantee_type, grantee_id, level } }, { idempotencyKey }),
  );
export const setMailboxLevel = (mailbox: string, access: string, level: 'read' | 'read_write') =>
  onMailbox(mailbox, onAccesses((a) => a.map((x) => (x.id === access ? { ...x, level } : x))), (idempotencyKey) =>
    operation('PATCH /api/v2/mailboxes/{mid}/accesses/{access_id}', { path: { mid: mailbox, access_id: access }, body: { level } }, { idempotencyKey }),
  );
export const removeMailboxAccess = (mailbox: string, access: string) =>
  onMailbox(mailbox, onAccesses((a) => a.filter((x) => x.id !== access)), (idempotencyKey) =>
    operation('DELETE /api/v2/mailboxes/{mid}/accesses/{access_id}', { path: { mid: mailbox, access_id: access } }, { idempotencyKey }),
  );
export const shareMailbox = (mailbox: string) =>
  onMailbox(mailbox, (d) => ({ ...d, mailbox: { ...d.mailbox, kind: 'shared' } }), (idempotencyKey) =>
    operation('POST /api/v2/mailboxes/{mid}/share', { path: { mid: mailbox } }, { idempotencyKey }),
  );
export const stopMailbox = (mailbox: string) => andList(operation('DELETE /api/v2/mailboxes/{mid}', { path: { mid: mailbox } }));

/** Google asked first when the company's key reads it (an admin's check); then the mailbox is read again. */
export async function checkMailbox(mailbox: string): Promise<{ ok: boolean; text: string }> {
  const had = queryClient.getQueryData(mailboxQuery(mailbox).queryKey) ?? (await queryClient.fetchQuery(mailboxQuery(mailbox)));
  let said: { ok?: boolean; message?: string } | null = null;
  if (had.can_manage && had.mailbox.connection === 'workspace')
    said = await api.post<{ ok?: boolean; message?: string }>('/api/v2/google/workspace/check', { mailbox: had.mailbox.address });
  const d = await queryClient.fetchQuery({ ...mailboxQuery(mailbox), staleTime: 0 });
  if (said) return { ok: !!said.ok, text: said.message || (said.ok ? 'Connected' : 'Not connected') };
  const failing = !!d.mailbox.sync && !!d.mailbox.sync_error;
  return { ok: !failing, text: failing ? d.mailbox.sync_error : 'Connected' };
}

/** Its newest mail, from Gmail, for whoever may read it. */
export const mailboxMailQuery = (address: string) =>
  queryOptions({
    queryKey: ['tools', 'mailbox-mail', address],
    queryFn: () =>
      api
        .get<{ messages?: { id?: string; thread_id?: string | null; subject?: string | null; from_header?: string | null; from_addr?: string | null; epoch?: number | null }[] }>(
          `/api/v2/mail/messages?mailbox=${enc(address)}&limit=8`,
        )
        .then((r) => r.messages ?? []),
  });
/** What was sent from it, newest first, a page at a time. */
export const mailboxSendsQuery = (address: string) =>
  infiniteQueryOptions({
    queryKey: ['tools', 'mailbox-sends', address],
    queryFn: ({ pageParam }) => operation('GET /api/v2/email/sends', { query: { mailbox: address, cursor: pageParam || undefined } }),
    initialPageParam: '',
    getNextPageParam: (last) => last.next_cursor || undefined,
  });

/** Who reads a Tico address or number: the company, or one team (and the teams under it). */
export const setInboxReaders = (inbox: string, audience: 'company' | 'team', group: string | null) =>
  write<unknown>({
    key: inboxesQuery.queryKey,
    optimistic: (cur: Inbox[] | undefined) => cur?.map((b) => (b.inbox_id === inbox ? { ...b, audience, group_id: group } : b)),
    send: (idempotencyKey) =>
      operation('PUT /api/v2/inbound/inboxes/{ident}/audience', { path: { ident: inbox }, body: audience === 'team' ? { audience, group_id: group } : { audience } }, { idempotencyKey }),
  });

/** The inbound connection read again: whether it is set up, its last sync and any error. */
export async function checkInboxes(): Promise<{ ok: boolean; text: string }> {
  const r = await operation('GET /api/v2/inbound/inboxes');
  queryClient.setQueryData(inboxesQuery.queryKey, r.inboxes);
  if (!r.configured) return { ok: false, text: 'Not set up' };
  return r.error ? { ok: false, text: r.error } : { ok: true, text: 'Connected' };
}

/* A website's accounts. */

type Account = WebsiteTool['accounts'][number];
const onAccounts = (tool: string, f: (a: Account[]) => Account[], send: (idempotencyKey: string) => Promise<unknown>) =>
  write<unknown>({ key: websiteToolQuery(tool).queryKey, optimistic: (cur?: WebsiteTool) => cur && { ...cur, accounts: f(cur.accounts) }, send });

export const removeAccount = (tool: string, account: string) =>
  onAccounts(tool, (list) => list.filter((a) => a.id !== account), (idempotencyKey) =>
    operation('DELETE /api/v2/website-tools/{tool_id}/accounts/{account_id}', { path: { tool_id: tool, account_id: account } }, { idempotencyKey }),
  );
export const deleteWebsite = (tool: string) => andList(operation('DELETE /api/v2/website-tools/{tool_id}', { path: { tool_id: tool } }));
/** One shared account given to a person, an agent, a team, or every agent (`bots`), or taken away. A grant shows once the
    server names it; a removal at once. */
export const setAccountAccess = (tool: string, account: string, subject: string, on: boolean) =>
  onAccounts(
    tool,
    (list) =>
      list.map((a) =>
        a.id !== account ? a : subject === 'bots' ? { ...a, all_bots: on } : on ? a : { ...a, access: a.access.filter((p) => p.subject !== subject) },
      ),
    (idempotencyKey) =>
      operation(
        'PUT /api/v2/website-tools/{tool_id}/accounts/{account_id}/access/{subject}',
        { path: { tool_id: tool, account_id: account, subject }, body: { on } },
        { idempotencyKey },
      ),
  ).finally(whoChanged);

/* An outgoing webhook. */

/** The events a webhook may send: the catalog less the ones only rules see. */
export const eventTypesQuery = queryOptions({
  queryKey: ['tools', 'event-types'],
  queryFn: () => operation('GET /api/v2/event-types').then((r) => r.items.filter((t) => t.outbound !== false)),
  staleTime: 60 * 60_000,
});
/** A new webhook. Its signing secret is in the answer once and goes back to the caller only (the dialog's state). An
    agent's call files an approval instead. */
export async function addWebhook(body: WebhookCreate): Promise<{ id?: string; secret?: string; approval?: boolean }> {
  const r = await andList(operation('POST /api/v2/webhooks', { body }, { idempotencyKey: crypto.randomUUID() }));
  return r.webhook ? { id: r.webhook.id, secret: r.webhook.secret } : { approval: !!r.approval };
}
/** Its name, address or events; the revision it was read at, so a change made meanwhile is refused, not overwritten. */
export const editWebhook = (id: string, change: WebhookUpdate) =>
  andList(
    write<unknown>({
      key: webhookQuery(id).queryKey,
      optimistic: (cur: WebhookShown | undefined) =>
        cur && { ...cur, webhook: { ...cur.webhook, ...Object.fromEntries(Object.entries({ name: change.name, url: change.url, events: change.events }).filter(([, v]) => v != null)) } },
      send: (idempotencyKey) =>
        operation('POST /api/v2/webhooks/{hook_id}/update', { path: { hook_id: id }, body: { ...change, expected_revision: queryClient.getQueryData(webhookQuery(id).queryKey)?.webhook.revision } }, { idempotencyKey }),
    }),
  );

/** For good: nothing more is sent, and what waits is canceled. */
export async function deleteWebhook(id: string) {
  await andList(operation('POST /api/v2/webhooks/{hook_id}/delete', { path: { hook_id: id }, body: {} }));
  queryClient.removeQueries({ queryKey: webhookQuery(id).queryKey });
}
/** A new signing secret, handed back once (the old one signs beside it for a day). A replay answers without one: refused. */
export async function rotateWebhookSecret(id: string): Promise<string> {
  const r = await operation('POST /api/v2/webhooks/{hook_id}/rotate', { path: { hook_id: id }, body: {} });
  void queryClient.invalidateQueries({ queryKey: webhookQuery(id).queryKey, exact: true });
  const secret = r.webhook?.secret;
  if (!secret) throw new Error('The new secret was lost on the way');
  return secret;
}
export const retryWebhookSend = (id: string, send: string) =>
  write<unknown>({
    key: webhookSendsQuery(id).queryKey,
    optimistic: (cur: WebhookSends['items'] | undefined) => cur?.map((x) => (x.id === send ? { ...x, state: 'ready' } : x)),
    send: (idempotencyKey) => operation('POST /api/v2/webhooks/{hook_id}/sends/{send_id}/retry', { path: { hook_id: id, send_id: send }, body: {} }, { idempotencyKey }),
  });

/* Letters in, and who may read one address's letters. */

/** A letter that came in, as GET /api/v2/postal/items gives it (a redacted one: only when and its status). */
export interface LetterIn extends MailItem {
  provider?: string | null;
  address?: string | null;
  address_id?: string | null;
  file_url?: string | null;
  task_id?: string | null;
}
/** Every letter the reader may see (the old page read 100); each address shows its own. */
export const lettersInQuery = queryOptions({
  queryKey: ['tools', 'postal', 'items', 100],
  queryFn: () => api.get<{ items: LetterIn[] }>('/api/v2/postal/items?limit=100').then((r) => r.items),
});
/** A failed letter tried again now (owner or admin). */
export const retryLetterIn = (item: string) =>
  write<unknown>({
    key: lettersInQuery.queryKey,
    optimistic: (cur: LetterIn[] | undefined) => cur?.map((m) => (m.id === item ? { ...m, status: 'queued' } : m)),
    send: (idempotencyKey) => api.post(`/api/v2/postal/items/${enc(item)}/retry`, {}, { idempotencyKey }),
  });

/** Who may read every letter and scan at one address (a Gateway assignment, or an older address by its text). */
export const addressGrantsQuery = (scope: string) =>
  queryOptions({
    queryKey: ['tools', 'postal', 'grants', 'one', scope],
    queryFn: () => operation('GET /api/v2/postal/addresses/{address_id}/grants', { path: { address_id: scope }, query: { limit: 50 } }).then((r) => r.grants),
  });
export function setAddressGrant(scope: string, type: 'person' | 'bot', who: string, on: boolean) {
  const path = { address_id: scope, grantee_type: type, grantee_id: who };
  return write<unknown>({
    key: addressGrantsQuery(scope).queryKey,
    optimistic: (cur: PostalMailGrants['grants'] | undefined) =>
      on
        ? [...(cur ?? []), { id: `tmp:${who}`, address_id: scope, grantee_type: type, grantee_id: who, level: 'read' }]
        : cur?.filter((g) => !(g.grantee_type === type && g.grantee_id === who)),
    send: (idempotencyKey) =>
      on
        ? operation('PUT /api/v2/postal/addresses/{address_id}/grants/{grantee_type}/{grantee_id}', { path, body: { level: 'read' } }, { idempotencyKey })
        : operation('DELETE /api/v2/postal/addresses/{address_id}/grants/{grantee_type}/{grantee_id}', { path }, { idempotencyKey }),
  });
}
/** The addresses read again now, as the Gateway has them. */
export const checkAddresses = () => queryClient.fetchQuery({ ...postalAddressesQuery, staleTime: 0 });

/** Letters older than the first page (`lettersQuery`), a page at a time. */
export const olderLettersQuery = (before: string) =>
  infiniteQueryOptions({
    queryKey: ['letters', 'older', before],
    queryFn: ({ pageParam }) => operation('GET /api/v2/letters', { query: { limit: 20, before: pageParam } }),
    initialPageParam: before,
    getNextPageParam: (p) => p.next_before ?? undefined,
    staleTime: QUIET_STALE_MS,
  });

/* What came in to every Tico address and number. */

export interface MessageFilter {
  inboxes?: string[];
  kind?: 'email' | 'sms';
  q?: string;
  has_code?: boolean;
  spam?: boolean;
}
/** One message as the list gives it: never its whole text, never its code. Its flags are SQLite's 1 or 0. */
export type InMessage = InboundMessage;
export const allMessagesQuery = (f: MessageFilter) =>
  infiniteQueryOptions({
    queryKey: ['tools', 'messages', 'all', f],
    queryFn: ({ pageParam }) =>
      operation('GET /api/v2/inbound/messages', {
        query: {
          limit: 50,
          inbox_ids: f.inboxes?.length ? f.inboxes.join(',') : undefined,
          kind: f.kind,
          q: f.q?.trim() || undefined,
          has_code: f.has_code || undefined,
          spam: f.spam || undefined,
          before: pageParam || undefined,
        },
      }),
    initialPageParam: 0,
    getNextPageParam: (p) => p.next ?? undefined,
    // a new filter keeps the last list on screen until its own read lands
    placeholderData: keepPreviousData,
  });
/** The code a message carries, read for the person who asked. Not a query: a code is a secret, never cached. */
export const readCode = (message: string) => operation('GET /api/v2/inbound/messages/{ident}/code', { path: { ident: message } }).then((r) => r.code ?? '');

/** From the cache only (the server still decides): what an action's tighten-only check compares with. */
export const was = {
  vault: () => queryClient.getQueryData(vaultQuery.queryKey),
  mailbox: (id: string) => queryClient.getQueryData(mailboxQuery(id).queryKey),
  inbox: (id: string) => queryClient.getQueryData<Inbox[]>(inboxesQuery.queryKey)?.find((b) => b.inbox_id === id),
};

// ---------------------------------------------------------------- contacts

export interface EntityType {
  key: string;
  name: string;
  plural_name: string;
}
export interface Attribute {
  key: string;
  name: string;
  value_type: string;
  multiple: boolean;
  sensitive: boolean;
}
export interface ContactRow {
  id: string;
  type: string;
  name: string;
  status: string;
  primary_email: string | null;
  primary_domain: string | null;
  last_activity_at: string | null;
  /** Its links to us (customer_of, vendor_to...): what it is to the company. */
  links_to_us?: string[];
  organization?: { id: string; name: string; links_to_us?: string[] } | null;
  /** `human:<id>` or `bot:<slug>` (store._owner). */
  owner?: string | null;
  sources?: string[];
}
export interface FactValue {
  value: unknown;
  source_type: string;
  source_id: string | null;
  updated_at: string;
}
export interface Card extends ContactRow {
  summary: string | null;
  values: Record<string, FactValue | FactValue[]>;
  links: Array<{ id: string; link_name: string; other_id: string; other_name: string; other_type: string }>;
  notes: Array<{ id: string; author_type: string; author_id: string; body: string; audience: string; created_at: string }>;
}

export const typesQuery = queryOptions({
  queryKey: ['contacts', 'types'],
  queryFn: () => api.get<{ types: EntityType[] }>('/api/v2/entities/types').then((r) => r.types),
});

export const countsQuery = queryOptions({
  queryKey: ['contacts', 'counts'],
  queryFn: () => api.get<{ counts: Array<{ type: string; count: number }> }>('/api/v2/entities/counts').then((r) => r.counts),
});

export const attributesQuery = (type: string) =>
  queryOptions({
    queryKey: ['contacts', 'type', type],
    queryFn: () => api.get<{ attributes: Attribute[] }>(`/api/v2/entities/types/${enc(type)}`).then((r) => r.attributes),
  });

/** One type's contacts by name, and `link`: only those with that link to us (customer_of...). */
export const contactsQuery = (type: string, name: string, link = '') =>
  infiniteQueryOptions({
    queryKey: ['contacts', 'find', type, name, link],
    queryFn: ({ pageParam }) =>
      api.get<{ rows: ContactRow[]; next: string | null }>(`/api/v2/entities/find/${enc(type)}${q({ name, link, after: pageParam, limit: 100, detail: true })}`),
    initialPageParam: '',
    getNextPageParam: (last) => last.next ?? undefined,
  });

/** Search's contacts: one type's, by name, a few rows without their details. */
export const contactSearchQuery = (type: string, name: string, limit: number) =>
  queryOptions({
    queryKey: ['contacts', 'search', type, name, limit],
    queryFn: ({ signal }) => api.get<{ rows: ContactRow[] }>(`/api/v2/entities/find/${enc(type)}${q({ name, limit })}`, { signal }),
  });

export const cardQuery = (ref: string) =>
  queryOptions({
    queryKey: ['contacts', 'card', ref],
    queryFn: () => api.get<Card>(`/api/v2/entities/card${q({ ref })}`),
  });

/** A field's past value (backend/entities/store.py history): where it came from, and when it held. */
export interface FactPast {
  id: string;
  value: unknown;
  source_type: string;
  source_id: string | null;
  confidence: number | null;
  active_from: string | null;
  active_until: string | null;
}

export const factHistoryQuery = (ref: string, attribute: string) =>
  queryOptions({
    queryKey: ['contacts', 'history', ref, attribute],
    queryFn: () => api.get<{ rows: FactPast[]; next: string | null }>(`/api/v2/entities/history${q({ ref, attribute })}`).then((r) => r.rows),
  });

/* No address lists a contact's threads, so these are the threads whose messages name them (their email when known),
   one line a thread, from the threads search the viewer may read. */
export const contactThreadsQuery = (words: string) =>
  queryOptions({
    queryKey: ['contacts', 'threads', words],
    queryFn: async () => {
      const r = await operation('GET /api/v2/threads/search', { query: { q: words || undefined, limit: 20 } });
      const seen = new Set<string>();
      return r.hits.filter((h) => !seen.has(h.thread_id) && seen.add(h.thread_id));
    },
    enabled: words.trim().length > 0,
  });

/** A fact saves at once: shown first, taken back if the server refuses it. */
export function saveFact(ref: string, type: string, key: string, value: string) {
  return write<unknown>({
    key: ['contacts', 'card', ref],
    optimistic: (cur: Card | undefined) =>
      cur && {
        ...cur,
        ...(key === 'name' ? { name: value } : {}),
        values: { ...cur.values, [key]: { value, source_type: 'hub', source_id: null, updated_at: new Date().toISOString() } },
      },
    send: (idempotencyKey) =>
      api.post('/api/v2/entities', { type, match: { id: ref }, ...(key === 'name' ? { name: value } : { values: { [key]: value } }) }, { idempotencyKey }),
  });
}

/** A new contact by its name (POST /api/v2/entities, which takes one already named so rather than make a twin). The
    list reads again after it (contacts is a quiet root); the answer is its id. */
export function addContact(type: string, name: string) {
  return write<{ id: string; created: boolean }>({
    key: countsQuery.queryKey,
    optimistic: (cur: unknown) => cur,
    send: (idempotencyKey) => api.post<{ id: string; created: boolean }>('/api/v2/entities', { type, match: { name }, name }, { idempotencyKey }),
  });
}

export function addNote(ref: string, body: string, audience: 'company' | 'me') {
  const tmp = `tmp:${Date.now()}`;
  return write<unknown>({
    key: ['contacts', 'card', ref],
    optimistic: (cur: Card | undefined) =>
      cur && { ...cur, notes: [{ id: tmp, author_type: 'human', author_id: '', body, audience, created_at: new Date().toISOString() }, ...cur.notes] },
    send: (idempotencyKey) => api.post('/api/v2/entities/notes', { ref, body, audience }, { idempotencyKey }),
  });
}

/* ---------------------------------------------------------------- company settings for Email, Texts and Letters */

/* The old Tools › Settings (ui/app/inboxes-*.ts). Google's routes, the postal intake and the postal address list are not
   in the generated schema: their shapes are typed here from backend/google_workspace.py, google_connect.py and
   postal_mail.py. A secret sent here (a key, a connection code) is never kept: not in the cache, not in a key. */

/** What the company lets Tico do in Google beyond reading (backend/google_workspace.py permissions). */
export interface MailMay {
  organize_mail: boolean;
  send_mail: boolean;
  change_calendar: boolean;
}
/** A Workspace key as the server shows it: never the key itself. */
export interface GoogleKey {
  status: string;
  domain: string;
  client_id: string;
  delegation_url: string;
  checked_at: string | null;
  last_error: string | null;
}
/** GET /api/v2/google */
export interface GoogleState {
  can_admin: boolean;
  workspace: GoogleKey | null;
  pending: GoogleKey | null;
  me: { mailbox: string; covered_by_workspace: boolean } | null;
  permissions: MailMay;
  /** The OAuth app Connect Google signs in with: the server's environment (`env`, fixed) or one an admin saved here. */
  oauth?: GoogleOAuthApp;
}
export interface GoogleOAuthApp {
  configured: boolean;
  source: 'env' | 'settings' | null;
  redirect_uri: string;
  client_id: string | null;
}
/** GET /api/v2/mail/google: the person's own Google sign-in. */
export interface MyGoogle {
  configured: boolean;
  mailbox: string;
  status: string;
  message: string | null;
}

export const googleQuery = queryOptions({ queryKey: ['tools', 'google'], queryFn: () => api.get<GoogleState>('/api/v2/google') });
export const myGoogleQuery = queryOptions({ queryKey: ['tools', 'google', 'me'], queryFn: () => api.get<MyGoogle>('/api/v2/mail/google') });
const googleChanged = () => toolChanged(googleQuery.queryKey);

export const setMailMay = (may: MailMay) =>
  write<unknown>({
    key: googleQuery.queryKey,
    optimistic: (cur: GoogleState | undefined) => cur && { ...cur, permissions: may },
    send: (idempotencyKey) => api.put('/api/v2/google/permissions', may, { idempotencyKey }),
  });

/** Asks Google whether the key works, for a mailbox the server picks. */
export const checkGoogle = () =>
  api.post<{ ok: boolean; message: string }>('/api/v2/google/workspace/check', {}).then(async (r) => {
    await googleChanged();
    return r;
  });

/** A one-time setup command for a Workspace domain. Its code is a secret: shown once in the dialog, never cached. */
export const googleSetupCommand = (domain: string) => api.post<{ command: string; expires_at: string }>('/api/v2/google/workspace/setup-code', { domain });

/** A service-account key, sealed on the server and kept pending until its check passes. */
export const uploadGoogleKey = (domain: string, key: Record<string, unknown>) =>
  api.post<{ delegation_url: string }>('/api/v2/google/workspace/key', { domain, key }).then(async (r) => {
    await googleChanged();
    return r;
  });

export const disconnectGoogle = () => api.delete<unknown>('/api/v2/google/workspace').then(googleChanged);

/** The OAuth app for Connect Google, its secret sealed on the server. A new app asks people signed in with another to
    sign in again: `googleChanged` reads their own state (`['tools', 'google', 'me']`) again too. */
export const setGoogleOAuthApp = (client_id: string, client_secret: string) =>
  api.put<{ oauth: GoogleOAuthApp }>('/api/v2/google/oauth-client', { client_id, client_secret }).then(async (r) => {
    await googleChanged();
    return r;
  });
export const removeGoogleOAuthApp = () => api.delete<{ oauth: GoogleOAuthApp }>('/api/v2/google/oauth-client').then(googleChanged);

/** The person's own Google sign-in: Google's page to go to. */
export const connectMyGoogle = () => api.post<{ auth_url: string }>('/api/v2/mail/google/connect', {});
export const disconnectMyGoogle = () => api.post<unknown>('/api/v2/mail/google/disconnect', {}).then(() => toolChanged(myGoogleQuery.queryKey));

/** A sending policy as a layer saved it (only what it sets) or as it applies, every setting filled in: what agents may
    send and when they ask first (backend/modules/channels/mail/email_sending.py). */
export type SendPolicy = EmailPolicySaved;
export interface SendPolicies {
  effective: EmailPolicyEffective;
  company: EmailPolicySaved;
}

export const sendingQuery = queryOptions({
  queryKey: ['tools', 'sending'],
  queryFn: () => operation('GET /api/v2/email/sending-policy').then((r): SendPolicies => ({ effective: r.effective, company: r.company })),
});
export const agentSendingQuery = (bot: string) =>
  queryOptions({
    queryKey: ['tools', 'sending', 'agent', bot],
    queryFn: () => operation('GET /api/v2/bots/{bot}/email-sending-policy', { path: { bot } }).then((r) => ({ mode: r.bot.mode ?? null })),
  });

export const setSending = (change: PolicyUpdate) =>
  write<unknown>({
    key: sendingQuery.queryKey,
    optimistic: (cur: SendPolicies | undefined) => cur && { effective: { ...cur.effective, ...change } as SendPolicy, company: { ...cur.company, ...change } as SendPolicy },
    send: (idempotencyKey) => operation('PUT /api/v2/email/sending-policy', { body: change }, { idempotencyKey }),
  });

/** One agent's own mode, or `null`: the company's. */
export const setAgentSending = (bot: string, mode: string | null) =>
  write<unknown>({
    key: agentSendingQuery(bot).queryKey,
    optimistic: () => ({ mode }),
    send: (idempotencyKey) => operation('PUT /api/v2/bots/{bot}/email-sending-policy', { path: { bot }, body: mode ? { mode } : { inherit: true } }, { idempotencyKey }),
  });

/** Joining the company's shared Inbox with a connection code from the customer portal. `preview` names the company. */
export type SharedInbox = InboundCompanyConnection & { company: { name?: string } };
export const sharedInbox = (action: 'preview' | 'connect', code: string) =>
  operation('POST /api/v2/inbound/company-connection', { body: { action, code } }).then(async (r) => {
    if (action === 'connect') await toolChanged(inboxesQuery.queryKey);
    return r;
  });

/** A phone number asked for: priced by Tico, then accepted by a person. */
export type NumberRequest = InboundPhoneRequest;
export const numberRequestsQuery = queryOptions({
  queryKey: ['tools', 'phone-requests'],
  queryFn: () => operation('GET /api/v2/inbound/phone-requests').then((r) => r.phone_requests),
});
const requestsChanged = () => Promise.all([toolChanged(numberRequestsQuery.queryKey), queryClient.invalidateQueries({ queryKey: inboxesQuery.queryKey })]);
export const acceptQuote = (request: string, price_micros: number) =>
  operation('POST /api/v2/inbound/phone-requests/{ident}/accept', { path: { ident: request }, body: { price_micros } }, { idempotencyKey: crypto.randomUUID() }).then(requestsChanged);
export const cancelNumberRequest = (request: string) => operation('POST /api/v2/inbound/phone-requests/{ident}/cancel', { path: { ident: request } }).then(requestsChanged);

/** A mailing address or an open order for one (GET /api/v2/postal/addresses). 409 `gateway` while the Gateway is off. */
export interface PostalAddress {
  id?: string | null;
  assignment_id?: string | null;
  address?: string | null;
  state: string;
  kind: string;
  status: string;
}
export interface PostalOrder {
  order_id?: string | null;
  kind: string;
  state: string;
  status?: string;
}
export const postalAddressesQuery = queryOptions({
  queryKey: ['tools', 'postal', 'addresses'],
  queryFn: () => api.get<{ addresses?: PostalAddress[]; orders?: PostalOrder[] }>('/api/v2/postal/addresses'),
});

/** Letters emailed in: PDFs and images sent to this inbox by these senders become letters. */
export interface LetterIntake {
  inbox_id?: string | null;
  address?: string | null;
  hidden?: boolean;
  senders?: string[] | null;
}
export const intakeQuery = queryOptions({
  queryKey: ['tools', 'postal', 'intake'],
  queryFn: () => api.get<{ intake?: LetterIntake }>('/api/v2/postal/intake').then((r) => r.intake ?? {}),
});
export const setIntake = (inbox_id: string | null, senders: string[]) =>
  write<unknown>({
    key: intakeQuery.queryKey,
    optimistic: (cur: LetterIntake | undefined) => ({ ...cur, inbox_id, senders }),
    send: (idempotencyKey) => api.put('/api/v2/postal/intake', { inbox_id, senders }, { idempotencyKey }),
  });

/** Read on every address: who may read every letter and scan, private ones included. */
export const letterGrantsQuery = queryOptions({
  queryKey: ['tools', 'postal', 'grants'],
  queryFn: () => operation('GET /api/v2/postal/addresses/{address_id}/grants', { path: { address_id: 'all' }, query: { limit: 50 } }).then((r) => r.grants),
});
export const setLetterGrant = (type: 'person' | 'bot', who: string, on: boolean) => {
  const path = { address_id: 'all', grantee_type: type, grantee_id: who };
  return (
    on
      ? operation('PUT /api/v2/postal/addresses/{address_id}/grants/{grantee_type}/{grantee_id}', { path, body: { level: 'read' } })
      : operation('DELETE /api/v2/postal/addresses/{address_id}/grants/{grantee_type}/{grantee_id}', { path })
  ).then(() => toolChanged(letterGrantsQuery.queryKey));
};

export const legalMailQuery = queryOptions({
  queryKey: ['tools', 'postal', 'settings'],
  queryFn: () => operation('GET /api/v2/postal/settings').then((r) => r.settings.legal_bot_id),
});
export const setLegalMail = (legal_bot_id: string | null) =>
  write<unknown>({
    key: legalMailQuery.queryKey,
    optimistic: () => legal_bot_id,
    send: (idempotencyKey) => operation('PUT /api/v2/postal/settings', { body: { legal_bot_id } }, { idempotencyKey }),
  });

export const lettersSettingsQuery = queryOptions({
  queryKey: ['tools', 'letters', 'settings'],
  queryFn: () => operation('GET /api/v2/letters/settings'),
});
export const setLettersOut = (change: SetLettersSettingsBody) =>
  operation('PUT /api/v2/letters/settings', { body: change }).then((r) => queryClient.setQueryData(lettersSettingsQuery.queryKey, r));
/** Asks the Gateway whether letters can go out now; the answer is the settings, checked. */
export const checkLetters = () =>
  operation('GET /api/v2/letters/settings', { query: { check: true } }).then((r) => {
    queryClient.setQueryData(lettersSettingsQuery.queryKey, r);
    return r;
  });

/* ---------------------------------------------------------------- gap wave: Docs search and Research, Files filters, a
   contact's rules and a place */

/** One hit of the server's docs search: a team doc (by its words, with an excerpt), an outside doc, or a linked page. */
export type DocHit = DocsSearchResults['results'][number];

/** The team's docs by their words, best first (GET /api/v2/docs/search; the old Docs page's search box). */
/** Which docs a Files search reads: Docs the team's own, External the outside and linked ones, and the Starred tag
    the starred team docs. */
export const docsScope = (kind: string, starred: boolean) => ({
  only: kind === 'doc' ? ('internal' as const) : kind === 'external' ? ('external' as const) : undefined,
  starred,
});

/** `only` keeps the team's own docs or the outside and linked ones, and `starred` the starred team docs, before the
    server's limit. */
export const docsSearchQuery = (words: string, { only, starred }: { only?: 'internal' | 'external'; starred?: boolean } = {}) =>
  queryOptions({
    queryKey: ['docs', 'search', words, ...(only ? [only] : []), ...(starred ? ['starred'] : [])],
    queryFn: ({ signal }) =>
      operation('GET /api/v2/docs/search', { query: { q: words, limit: 30, only, starred: starred || undefined } }, { signal }).then((r) => r.results),
    enabled: /\w/.test(words),
  });

/** A rule that applies to a contact, with the path it comes by (backend/entities/routes.py contacts_rules). */
export interface ContactRule {
  id?: string;
  text: string;
  cite?: string | null;
  effect?: string | null;
  path?: string[] | null;
  reason?: string | null;
}
export const contactRulesQuery = (ref: string) =>
  queryOptions({
    queryKey: ['contacts', 'rules', ref],
    queryFn: () => api.get<{ rules?: ContactRule[] }>(`/api/v2/entities/rules${q({ ref })}`).then((r) => r.rules ?? []),
  });

/** Our own company in Contacts and the places it operates in; null while it is not in Contacts (a 404). */
export interface Us {
  id: string;
  name: string;
  operates_in: Array<{ id: string; name: string }>;
}
export const usQuery = queryOptions({
  queryKey: ['contacts', 'self'],
  queryFn: () =>
    api.get<Us>('/api/v2/entities/self').catch((e: unknown) => {
      if ((e as { status?: number } | null)?.status === 404) return null;
      throw e;
    }),
});

/** A place's own words on its card (backend/entities/store.py card), and a link as the card sends it in full. */
export interface PlaceInfo {
  kind: string;
  governing_body: string;
  shared: boolean;
}
export type CardLink = Card['links'][number] & { link_key?: string; from_entity_id?: string; inverse_name?: string | null };

// ---------------------------------------------------------------- tier-2 gaps: skills (s781 s782 s783 s804), an outside doc (s778)

/** An install as one skill's usage reads it (backend/skill_usage.py coverage): its uses in 30 days, and whether the
    reader may take it off (`removable`: the rights of installing it). */
export type SkillCoverage = SkillUsageDetail['installs'][number];
/** One skill's last 30 days: its recent runs and its installs' coverage, in one read. */
export const skillDetailUsageQuery = (name: string) =>
  queryOptions({
    queryKey: ['skills', 'skill-usage', name],
    queryFn: () =>
      operation('GET /api/v2/skills/{name}/usage', { path: { name }, query: { days: 30 } }).then((r) => ({ recent: r.recent, installs: r.installs })),
  });

/** Take a skill off a teammate: the same rights as installing it (DELETE /api/v2/skills/installs/<id>). */
export function removeInstall(name: string, install: string) {
  return write<unknown>({
    key: [skillQuery(name).queryKey, skillDetailUsageQuery(name).queryKey],
    wait: true,
    optimistic: (cur: { installs?: Array<{ id: string }> } | undefined) => cur && { ...cur, installs: cur.installs?.filter((i) => i.id !== install) },
    send: (idempotencyKey) => operation('DELETE /api/v2/skills/installs/{iid}', { path: { iid: install } }, { idempotencyKey }),
  });
}

/** A proposal's own end: the proposer withdraws it, or it goes back to screening (an admin or the proposer). */
export function withdrawProposal(id: string) {
  return write<unknown>({
    key: proposalsQuery.queryKey,
    wait: true,
    optimistic: dropProposal(id),
    send: (idempotencyKey) => operation('POST /api/v2/skills/proposals/{pid}/withdraw', { path: { pid: id }, body: {} }, { idempotencyKey }),
  });
}
export function rescreenProposal(id: string) {
  return write<unknown>({
    key: proposalQuery(id).queryKey,
    optimistic: (cur: ProposalDetail | undefined) => cur && { ...cur, proposal: { ...cur.proposal, screen_status: 'pending' } },
    send: (idempotencyKey) => operation('POST /api/v2/skills/proposals/{pid}/rescreen', { path: { pid: id }, body: {} }, { idempotencyKey }),
  });
}

/** An outside doc as it was read at one commit (`revision`), the one a source's list or a search hit saw. */
export const externalDocAtQuery = (id: string, revision: string) =>
  queryOptions({
    queryKey: ['docs', 'external', id, revision],
    queryFn: () => operation('GET /api/v2/docs/external/{document_id}', { path: { document_id: id }, query: { revision: revision || undefined } }).then((r) => r.doc),
    // a commit's text never changes
    staleTime: Infinity,
  });

/* ---------------------------------------------------------------- the file viewer: bytes sent only as a download */


/** How long bytes read for a preview stay held once no viewer shows them. */
const HELD_GC_MS = 5 * 60_000;

/** Bytes the server sends only as a download (an email's frozen attachment), read once and held as `mime` so the
    viewer can show them: the bytes for a picture, a video, a sound or a PDF (each viewer makes its own address for
    them, and lets it go, useBlobUrl), else the words. A frozen file never changes, so what is held is never read
    again while shown, and let go a few minutes after the last viewer closes. */
export const heldFileQuery = (url: string, mime: string, asText: boolean) =>
  queryOptions({
    queryKey: ['files', 'held', url, mime, asText],
    queryFn: async ({ signal }): Promise<{ blob: Blob | null; text: string }> => {
      // failed as `api`'s own reads fail: no answer, a stopped company, the server's Problem
      const res = await answered(fetch(url, { credentials: 'same-origin', signal }), signal);
      if (!res.ok) throw await toError(res);
      const read = await answered(res.blob(), signal);
      // shown as `mime` whatever the download says it is; the same bytes, not a copy
      const blob = read.type === mime ? read : new Blob([read], { type: mime });
      return asText ? { blob: null, text: await blob.text() } : { blob, text: '' };
    },
    staleTime: Infinity,
    gcTime: HELD_GC_MS,
  });

/** Pages share the Files text index and version reads. */
export const pageKinds = ['static', 'live', 'app'] as const;
export type PageKind = typeof pageKinds[number];
export type PageFilters = { q?: string; writer?: string; linked?: string; kind?: PageKind; stale?: boolean; tag?: string; archived?: boolean };
export type PagesSearch = PageFilters & { file?: string; v?: number; vs?: number };

const REFRESH_PAGES_MS = 5 * 60_000;

/** The filters both page reads take, each left out when unset (in this order on the wire). */
const params = (filters: PageFilters) => ({
  writer: filters.writer || undefined,
  linked: filters.linked || undefined,
  page_kind: filters.kind || undefined,
  stale: filters.stale || undefined,
  tag: filters.tag || undefined,
});

export const pagesListQuery = (filters: PageFilters) =>
  infiniteQueryOptions({
    queryKey: ['pages', 'list', filters],
    initialPageParam: '',
    refetchInterval: REFRESH_PAGES_MS,
    queryFn: ({ signal, pageParam }) =>
      operation('GET /api/v2/pages', { query: { ...params(filters), archived: filters.archived || undefined, cursor: pageParam || undefined } }, { signal }),
    getNextPageParam: (last) => last.next_cursor ?? undefined,
  });

export const pagesSearchQuery = (filters: PageFilters) =>
  queryOptions({
    queryKey: ['pages', 'search', filters],
    refetchInterval: REFRESH_PAGES_MS,
    enabled: !filters.archived && !!filters.q && filters.q.trim().length > 1,
    queryFn: async ({ signal }) => {
      const query = { ...params(filters), q: filters.q ?? '', kind: 'page', limit: 50 };
      const { results } = await operation('GET /api/v2/files/search', { query }, { signal });
      return results.map((result) => ({
        file_id: result.id,
        title: result.title,
        writers: result.writers,
        links: result.links,
        stale_days: result.page_marks?.stale_days ?? null,
        live: result.page_marks?.live,
        has_app: result.page_marks?.has_app,
        approved: result.page_marks?.approved,
      }));
    },
  });

export const libraryPageQuery = (id: string) =>
  queryOptions({
    queryKey: ['pages', 'detail', id],
    staleTime: REFRESH_PAGES_MS,
    refetchInterval: REFRESH_PAGES_MS,
    refetchOnWindowFocus: true,
    queryFn: ({ signal }) => operation('GET /api/v2/pages/{fid}', { path: { fid: id } }, { signal }),
  });

/** A page's address under `base`, with whatever filters the list it opened from carries (Pages' or Files'). */
export function pageHref(search: { file?: string; v?: number; vs?: number; [filter: string]: unknown }, base = '/library/pages') {
  const { file, v, vs, ...filters } = search;
  const query = new URLSearchParams();
  for (const [key, value] of Object.entries({ ...filters, file, v, vs })) {
    if (value) query.set(key, String(value));
  }
  return `${base}${query.size ? '?' + query.toString() : ''}`;
}

export function refreshPages(id: string) {
  return Promise.all([
    queryClient.invalidateQueries({ queryKey: ['pages', 'list'] }),
    queryClient.invalidateQueries({ queryKey: ['pages', 'search'] }),
    queryClient.invalidateQueries({ queryKey: ['pages', 'detail', id] }),
    queryClient.invalidateQueries({ queryKey: ['files'] }),
    queryClient.invalidateQueries({ queryKey: ['team', 'pins'] }),
    queryClient.invalidateQueries({ queryKey: ['team', 'tabs'] }),
    queryClient.invalidateQueries({ queryKey: ['task-page', id] }),
  ]);
}

export function duplicatePage(id: string, title: string, idempotencyKey: string) {
  return operation('POST /api/v2/pages/{fid}/duplicate', { path: { fid: id }, body: { title } }, { idempotencyKey });
}

export function changePage(id: string, change: { archived: boolean } | { audience: AccessAudience | null }) {
  return operation('PATCH /api/v2/pages/{fid}', { path: { fid: id }, body: change }, { idempotencyKey: crypto.randomUUID() });
}

export function convertPage(id: string) {
  return operation('POST /api/v2/pages/{fid}/convert', { path: { fid: id } }, { idempotencyKey: crypto.randomUUID() });
}

export function sharePage(id: string, target: string) {
  return operation('POST /api/v2/pages/{fid}/share', { path: { fid: id }, body: { target } }, { idempotencyKey: crypto.randomUUID() });
}

export function requestPageAccess(id: string, body: { target?: string; why?: string } = {}) {
  return operation('POST /api/v2/pages/{fid}/request-access', { path: { fid: id }, body }, { idempotencyKey: crypto.randomUUID() });
}

export function deleteLibraryPage(id: string) {
  return operation('DELETE /api/v2/files/{fid}', { path: { fid: id } }, { idempotencyKey: crypto.randomUUID() });
}

export function changePagePin(id: string, place: string, pinId?: string) {
  const options = { idempotencyKey: crypto.randomUUID() };
  return pinId ? operation('DELETE /api/v2/pins/{pid}', { path: { pid: pinId } }, options) : operation('POST /api/v2/pins', { body: { place, item: `page:${id}`, size: 'small' } }, options);
}
