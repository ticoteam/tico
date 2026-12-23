import { useInfiniteQuery, useQuery, useSuspenseQuery } from '@tanstack/react-query';
import { useEffect, useMemo, useRef, useState } from 'react';
import type { BotFile, DocSource, PageLinkView } from '@/api/schema';
import { meQuery } from '@/data';
import { useIdentities } from '@/data/directory';
import { Ago } from '@/kit/Ago';
import { Button } from '@/kit/Button';
import { Dialog } from '@/kit/Dialog';
import { Empty } from '@/kit/Empty';
import { Field } from '@/kit/Field';
import { Icon } from '@/kit/Icon';
import { IconButton } from '@/kit/IconButton';
import { Facts, LabelValue } from '@/kit/LabelValue';
import { Link } from '@/kit/Link';
import { Menu, MenuItem, MenuSub } from '@/kit/Menu';
import { useCards } from '@/kit/Popover';
import { Row } from '@/kit/Row';
import { SectionHead } from '@/kit/SectionHead';
import { toast } from '@/kit/Toast';
import { VirtualList } from '@/kit/VirtualList';
import { tagsQuery } from '@/features/tasks/exports';
import { Document, faultHides, FilterRow, List, ReadFault, Section } from '@/pagekinds';
import { SourceDialog, SourcePanel } from './SourcePanel';
import { FileGet, linkOf, posterOf, Preview } from './FileViewer';
import { LibraryPage } from './LibraryPage';
import { Face, Find, Foot, KindGlyph, More, press, size, when, Who } from './parts';
import {
  archivedDocsQuery,
  docsListQuery,
  docsSearchQuery,
  fileQuery,
  docsScope,
  fileSearchQuery,
  filesExtra,
  filesQuery,
  fileUrl,
  fileVersionsQuery,
  IMPORT_MAX,
  IMPORT_TYPES,
  sourcesQuery,
  type DocHit,
  type DocRow,
  type FileRow,
} from './queries';
import type { FilesSearch } from './search';
import { signedLine } from './signing';
import './library.css';

/* Unified Library › Files: files, pages, internal docs, and external sources in one place.
   Starred items appear in a Starred group at the top above Today, This week, and Earlier. */

export const KINDS = [
  ['page', 'Pages'],
  ['doc', 'Docs'],
  ['document', 'Documents'],
  ['image', 'Images'],
  ['data', 'Data'],
  ['media', 'Media'],
  ['external', 'External'],
  ['other', 'Other'],
] as const;

const DAY = 86_400_000;
const BAD_SOURCE: Partial<Record<DocSource['status'], string>> = {
  failed: 'Failed',
  access_needed: 'Needs access',
  empty: 'Empty',
};

type UnifiedRow =
  | { kind: 'file'; at: string; starred: boolean; f: FileRow }
  | { kind: 'doc'; at: string; starred: boolean; d: DocRow }
  | { kind: 'source'; at: string; starred: false; s: DocSource };

type Item = { k: 'head'; name: string; n: number | undefined } | { k: 'row'; row: UnifiedRow };

function bucket(at: string, now: number): 'Today' | 'This week' | 'Earlier' {
  const t = new Date(at).getTime();
  if (Number.isNaN(t)) return 'Earlier';
  const age = now - t;
  return age < DAY ? 'Today' : age < 7 * DAY ? 'This week' : 'Earlier';
}

const fileHref = (search: FilesSearch, id: string, v?: number) => {
  const p = new URLSearchParams();
  if (search.kind) p.set('kind', search.kind);
  if (search.tag) p.set('tag', search.tag);
  if (search.q) p.set('q', search.q);
  if (search.linked) p.set('linked', search.linked);
  if (search.writer) p.set('writer', search.writer);
  if (search.stale) p.set('stale', '1');
  if (search.archived) p.set('archived', '1');
  p.set('file', id);
  if (v) p.set('v', String(v));
  return `/library/files?${p.toString()}`;
};

const docHref = (id: string) => `/library/${encodeURIComponent(id)}`;

const sourceHref = (id: string) => `/library/files?kind=external&panel=${encodeURIComponent(id)}`;

function relationHref(target: string): string | undefined {
  const [kind, ident] = target.split(':', 2);
  if (!ident) return undefined;
  if (kind === 'page') return `/library/files?file=${encodeURIComponent(ident)}`;
  if (kind === 'task') return `/task/${encodeURIComponent(ident)}`;
  if (kind === 'entity') return `/library/contacts?panel=${encodeURIComponent(ident)}`;
  if (kind === 'bot') return `/team/${encodeURIComponent(ident)}`;
  if (kind === 'goal') return `/alignment?goal=${encodeURIComponent(ident)}`;
  return undefined;
}

function relationIcon(target: string) {
  if (target.startsWith('task:')) return 'tasks' as const;
  if (target.startsWith('entity:')) return 'people' as const;
  if (target.startsWith('bot:') || target.startsWith('human:')) return 'person' as const;
  if (target.startsWith('page:')) return 'file' as const;
  return 'link' as const;
}

function sortTagsWithStarredFirst<T extends { key: string; label?: string; kind?: string }>(list: readonly T[]): T[] {
  return [...list].sort((a, b) => Number(b.kind === 'builtin') - Number(a.kind === 'builtin') || (a.label || a.key).localeCompare(b.label || b.key));
}

/** The built-in Starred tag's key. It is told by its kind, never its key: a team's own older tag may be keyed `starred`
    (migrations/20261205181910_starred_tag.sql). None until the tags are read. */
function useStarKey() {
  return useQuery({ ...tagsQuery, select: (tags) => tags.find((t) => t.kind === 'builtin')?.key }).data;
}

/** Whether any of `texts` holds `needle` (lower case); no needle holds everywhere. */
const matches = (needle: string, ...texts: string[]) => !needle || texts.some((t) => t.toLowerCase().includes(needle));

const tagDisplay = (t: { key: string; label?: string; kind?: string }) => (t.kind === 'builtin' ? t.label || 'Starred' : t.key);

export function FilesPage({ search }: { search: FilesSearch }) {
  if (search.file) return <FileOrPage id={search.file} search={search} />;
  return <FilesList search={search} />;
}

/** Dispatches `?file=<id>` to LibraryPage for HTML/Live/App pages, or FilePage for binary/uploaded files. */
function FileOrPage({ id, search }: { id: string; search: FilesSearch }) {
  const { data: file } = useSuspenseQuery(fileQuery(id));
  if (file.library_kind === 'page') {
    return (
      <LibraryPage key={id} id={id} search={search} />
    );
  }
  return <FilePage id={id} file={file} search={search} />;
}

function FilesList({ search }: { search: FilesSearch }) {
  const kind = search.kind ?? '';
  const tag = search.tag ?? '';
  const linked = search.linked ?? '';
  const writer = search.writer ?? '';
  const stale = !!search.stale;
  const archived = !!search.archived;
  const query = search.q?.trim() ?? '';
  // Archived items are matched in the list itself: the searches leave them out.
  const searching = query.length > 1 && !archived;
  const matching = query.length > 1 && archived ? query.toLowerCase() : '';
  const isDocKind = kind === 'doc';
  const isExternalKind = kind === 'external';
  const extra = filesExtra(search);
  const starKey = useStarKey();
  const starTag = !!tag && tag === starKey;
  // Docs carry no writer, link or staleness, and of the tags only the star.
  const docsFit = (kind === '' || isDocKind) && !linked && !writer && !stale && (!tag || starTag);

  const filesEnabled = !searching && !isDocKind && !isExternalKind;
  const docsEnabled = !searching && docsFit;
  const sourcesEnabled = !searching && (isExternalKind || (kind === '' && !archived && !tag && !linked && !writer && !stale));
  const fileSearchEnabled = searching && !isDocKind && !isExternalKind;
  const docSearchEnabled = searching && (docsFit || isExternalKind);

  const files = useInfiniteQuery({ ...filesQuery(kind, tag, extra), enabled: filesEnabled });
  const docs = useInfiniteQuery({ ...(archived ? archivedDocsQuery : docsListQuery), enabled: docsEnabled });
  const sources = useQuery({ ...sourcesQuery, enabled: sourcesEnabled });

  const foundFiles = useQuery({ ...fileSearchQuery(search.q ?? '', kind, tag, extra), enabled: fileSearchEnabled });
  const foundDocs = useQuery({ ...docsSearchQuery(query, docsScope(kind, starTag)), enabled: docSearchEnabled });

  const me = useQuery(meQuery).data;
  const owner = me?.role === 'owner';
  const tagsQueryData = useQuery(tagsQuery).data;
  const tags = useMemo(() => sortTagsWithStarredFirst(tagsQueryData ?? []), [tagsQueryData]);
  const identities = useIdentities();

  const [chosen, setChosen] = useState<File[] | null>(null);
  const [linkedOpen, setLinkedOpen] = useState(false);
  const [sourceOpen, setSourceOpen] = useState(false);
  const input = useRef<HTMLInputElement>(null);
  const importInput = useRef<HTMLInputElement>(null);

  const hideFiles = filesEnabled && faultHides(files);
  const hideDocs = isDocKind && faultHides(docs);
  const hideSources = isExternalKind && faultHides(sources);
  const hideSearchFiles = fileSearchEnabled && faultHides(foundFiles);
  const hideSearchDocs = docSearchEnabled && (isDocKind || isExternalKind) && faultHides(foundDocs);

  const fileRows = useMemo(
    () => (filesEnabled && !hideFiles ? (files.data?.pages.flatMap((p) => (Array.isArray(p?.files) ? p.files : [])) ?? []).filter((f) => matches(matching, f.title)) : []),
    [filesEnabled, hideFiles, files.data, matching],
  );
  const allDocRows = useMemo(
    () => (docsEnabled && !faultHides(docs) ? (docs.data?.pages.flatMap((p) => (Array.isArray(p?.docs) ? p.docs : [])) ?? []) : []),
    [docsEnabled, docs],
  );
  const filteredDocRows = useMemo(
    () => allDocRows.filter((d) => (!starTag || d.starred) && matches(matching, d.title, d.path)),
    [starTag, allDocRows, matching],
  );
  const sourceRows = useMemo(
    () => (sourcesEnabled && !faultHides(sources) && Array.isArray(sources.data?.sources) ? sources.data.sources : []),
    [sourcesEnabled, sources],
  );

  const fileSearchResults = fileSearchEnabled && !hideSearchFiles ? foundFiles.data?.results : undefined;
  const docSearchResults = docSearchEnabled && !hideSearchDocs ? foundDocs.data : undefined;

  // Known writers and link targets from directory + loaded rows for filter menus.
  const writersMap = useMemo(() => {
    const map = new Map((identities?.actors ?? []).map((a) => [a.id, a.name]));
    for (const f of fileRows) {
      for (const w of f.writers ?? []) map.set(w.actor, w.name);
    }
    return map;
  }, [identities, fileRows]);

  const linksMap = useMemo(() => {
    const map = new Map<string, string>();
    for (const f of fileRows) {
      for (const l of f.links ?? []) map.set(l.target, l.name);
    }
    return map;
  }, [fileRows]);

  // Grouped against when the page opened, so the groups do not shift while it is read.
  const [now] = useState(() => Date.now());
  const [folded, setFolded] = useState<ReadonlySet<string>>(new Set());

  const items: Item[] = useMemo(() => {
    if (isExternalKind) {
      if (!sourceRows.length) return [];
      return [
        { k: 'head', name: 'External sources', n: sourceRows.length },
        ...(folded.has('External sources') ? [] : sourceRows.map((s) => ({ k: 'row' as const, row: { kind: 'source' as const, at: s.last_checked_at ?? '', starred: false as const, s } }))),
      ];
    }
    const unified: UnifiedRow[] = [
      ...fileRows.map((f): UnifiedRow => ({
        kind: 'file',
        at: f.last_activity_at,
        starred: !!f.tags?.some((t) => t.key === starKey),
        f,
      })),
      ...filteredDocRows.map((d): UnifiedRow => ({
        kind: 'doc',
        at: d.updated_at,
        starred: !!d.starred,
        d,
      })),
    ].sort((a, b) => (b.at || '').localeCompare(a.at || ''));

    const showStarredGroup = !tag || starTag;
    const starredRows = showStarredGroup ? unified.filter((r) => r.starred) : [];
    const restRows = showStarredGroup ? unified.filter((r) => !r.starred) : unified;

    const groups: Array<{ name: string; list: UnifiedRow[]; openEnded?: boolean }> = [];
    if (starredRows.length) groups.push({ name: 'Starred', list: starredRows });
    const timeGroups = (['Today', 'This week', 'Earlier'] as const)
      .map((name) => ({ name, list: restRows.filter((r) => bucket(r.at, now) === name) }))
      .filter((g) => g.list.length);
    for (let i = 0; i < timeGroups.length; i++) {
      const g = timeGroups[i]!;
      groups.push({ name: g.name, list: g.list, openEnded: i === timeGroups.length - 1 && (files.hasNextPage || docs.hasNextPage) });
    }
    if (kind === '' && sourceRows.length) {
      groups.push({
        name: 'External sources',
        list: sourceRows.map((s): UnifiedRow => ({ kind: 'source', at: s.last_checked_at ?? '', starred: false, s })),
      });
    }

    return groups.flatMap(({ name, list, openEnded }) => [
      { k: 'head' as const, name, n: openEnded ? undefined : list.length },
      ...(folded.has(name) ? [] : list.map((row) => ({ k: 'row' as const, row }))),
    ]);
  }, [isExternalKind, sourceRows, fileRows, filteredDocRows, tag, starKey, starTag, now, folded, files.hasNextPage, docs.hasNextPage, kind]);

  const fold = (name: string) => {
    const next = new Set(folded);
    if (!next.delete(name)) next.add(name);
    setFolded(next);
  };

  const take = (list: FileList | null | undefined) => {
    const picked = list ? Array.from(list) : [];
    if (!picked.length) return;
    if (search.upload) void upload(search.upload, picked);
    else setChosen(picked);
  };

  const takeImport = (file: File | undefined) => {
    if (!file) return;
    if (file.size > IMPORT_MAX) toast({ text: 'Over 20 MB', kind: 'failed' });
    else void press('docs.import', { file }, `${file.name} was not imported`);
  };

  // The page sheet itself takes dropped files: the kinds take no DOM props, and a wrapper around the sheet would break
  // the shell's `.shell-place>.pane` layout (the page drew 0 wide).
  useEffect(() => {
    const pane = input.current?.closest('.pane');
    if (!pane) return;
    const over = (e: Event) => {
      if (!(e as DragEvent).dataTransfer?.types.includes('Files')) return;
      e.preventDefault();
      pane.classList.add('is-drop');
    };
    const leave = () => pane.classList.remove('is-drop');
    const drop = (e: Event) => {
      e.preventDefault();
      leave();
      take((e as DragEvent).dataTransfer?.files);
    };
    pane.addEventListener('dragover', over);
    pane.addEventListener('dragleave', leave);
    pane.addEventListener('drop', drop);
    return () => {
      pane.removeEventListener('dragover', over);
      pane.removeEventListener('dragleave', leave);
      pane.removeEventListener('drop', drop);
    };
  });

  const kindName = KINDS.find(([k]) => k === kind)?.[1];
  const hasFilters = !!(kind || tag || linked || writer || stale || archived);
  const totalRows = fileRows.length + filteredDocRows.length + sourceRows.length;
  const primaryPending = isExternalKind ? sources.isPending : isDocKind ? docsEnabled && docs.isPending : files.isPending || (!totalRows && ((docsEnabled && docs.isPending) || (sourcesEnabled && sources.isPending)));
  const primarySuccess = isExternalKind ? sources.isSuccess : isDocKind ? docs.isSuccess : files.isSuccess;
  const primaryFault = hideFiles || hideDocs || hideSources;
  const none = !totalRows && !hasFilters && !searching && primarySuccess && !primaryPending;

  const list = (change: {
    kind?: string;
    tag?: string;
    q?: string;
    linked?: string;
    writer?: string;
    stale?: boolean;
    archived?: boolean;
    panel?: string;
  }) =>
    void press('files.list', {
      kind: search.kind,
      tag: search.tag,
      q: search.q,
      linked: search.linked,
      writer: search.writer,
      stale: archived ? undefined : stale || undefined,
      archived: archived || undefined,
      panel: search.panel,
      ...change,
    });

  const chips = [
    ...(kindName ? [{ label: kindName, onClear: () => list({ kind: undefined, panel: undefined }) }] : []),
    ...(tag ? [{ label: tags.find((t) => t.key === tag)?.label ?? tag, onClear: () => list({ tag: undefined }) }] : []),
    ...(linked ? [{ label: linksMap.get(linked) ?? linked, onClear: () => list({ linked: undefined }) }] : []),
    ...(writer ? [{ label: writersMap.get(writer) ?? writer, onClear: () => list({ writer: undefined }) }] : []),
    ...(stale ? [{ label: 'Stale', onClear: () => list({ stale: undefined }) }] : []),
    ...(archived ? [{ label: 'Archived', onClear: () => list({ archived: undefined }) }] : []),
  ];

  const searchCount = (fileSearchResults?.length ?? 0) + (docSearchResults?.length ?? 0);
  const searchPending = (fileSearchEnabled && foundFiles.isPending) || (docSearchEnabled && !fileSearchEnabled && foundDocs.isPending);
  const moreToLoad = (filesEnabled && files.hasNextPage) || (docsEnabled && docs.hasNextPage);
  const nextFailed = files.isFetchNextPageError || docs.isFetchNextPageError;
  const loadMore = () => {
    if (filesEnabled && files.hasNextPage && !files.isFetchingNextPage) void files.fetchNextPage();
    if (docsEnabled && docs.hasNextPage && !docs.isFetchingNextPage) void docs.fetchNextPage();
  };
  // Reaching the end loads on; after a failed page only Try again does, or the last row in view would ask forever.
  const reachEnd = () => {
    if (!nextFailed) loadMore();
  };

  const addMenu = (
    <Menu trigger={<Button variant="primary" data-target="files:add">Add</Button>}>
      <MenuItem label="Upload file" icon="attach" onSelect={() => input.current?.click()} />
      <MenuItem label="New doc" icon="file" onSelect={() => void press('docs.new', {})} />
      <MenuItem label="Import a file" icon="download" onSelect={() => importInput.current?.click()} />
      <MenuItem label="Connect source" icon="globe" onSelect={() => setSourceOpen(true)} />
    </Menu>
  );

  return (
    <>
      <List
        title="Files"
        path="/library/files"
        className="lib"
        search={!none && <Find label="Search files" value={search.q} onFind={(q) => list({ q })} />}
        actions={
          <>
            {!none && (
              <Menu trigger={<IconButton icon="filter" label="Filter" on={chips.length > 0} data-phone />}>
                <MenuItem label="All files" on={!kind} onSelect={() => list({ kind: undefined, panel: undefined })} />
                {KINDS.map(([k, label]) => (
                  <MenuItem key={k} label={label} on={k === kind} onSelect={() => list({ kind: k, panel: undefined })} />
                ))}
                {!isExternalKind && tags.length > 0 && (
                  <MenuSub label="Tag">
                    {tags.map((t) => (
                      <MenuItem
                        key={t.key}
                        label={tagDisplay(t)}
                        on={t.key === tag}
                        onSelect={() => list({ tag: t.key === tag ? undefined : t.key })}
                      />
                    ))}
                  </MenuSub>
                )}
                {!isExternalKind && (
                <MenuSub label="Linked to">
                  {[...linksMap].map(([target, name]) => (
                    <MenuItem key={target} label={name} on={target === linked} onSelect={() => list({ linked: target === linked ? undefined : target })} />
                  ))}
                  <MenuItem label="Enter a link target" onSelect={() => setLinkedOpen(true)} />
                </MenuSub>
                )}
                {!isExternalKind && writersMap.size > 0 && (
                  <MenuSub label="Writer">
                    {[...writersMap].map(([id, name]) => (
                      <MenuItem key={id} label={name} on={id === writer} onSelect={() => list({ writer: id === writer ? undefined : id })} />
                    ))}
                  </MenuSub>
                )}
                {!isExternalKind && (
                <MenuItem
                  label="Stale"
                  on={stale}
                  onSelect={() => list({ stale: !stale || undefined, kind: !stale && kind && kind !== 'page' ? 'page' : search.kind })}
                />
                )}
              </Menu>
            )}
            {!none && addMenu}
            <input ref={input} type="file" multiple hidden aria-label="Choose files" onChange={(e) => take(e.target.files)} />
            <input
              ref={importInput}
              type="file"
              accept={IMPORT_TYPES}
              hidden
              aria-label="Import a file"
              onChange={(e) => {
                takeImport(e.target.files?.[0]);
                e.target.value = '';
              }}
            />
          </>
        }
        more={
          <Menu trigger={<IconButton icon="more" label="More" />}>
            <MenuItem label="Templates" on={tag === 'template'} onSelect={() => list({ tag: tag === 'template' ? undefined : 'template', archived: undefined })} />
            {!isExternalKind && <MenuItem label="Show archived" on={archived} onSelect={() => list({ archived: !archived || undefined, q: undefined })} />}
            <MenuItem label="Import a file" onSelect={() => importInput.current?.click()} />
            <MenuItem label="Connect source" onSelect={() => setSourceOpen(true)} />
          </Menu>
        }
        filter={chips.length > 0 && <FilterRow filters={chips} />}
        state={searching ? 'ready' : primaryPending ? 'loading' : primaryFault ? 'fault' : totalRows || hasFilters ? 'ready' : 'empty'}
        reads={[...(hideFiles ? [files] : []), ...(hideDocs ? [docs] : []), ...(hideSources ? [sources] : [])]}
        empty={{ title: 'No files yet', action: addMenu }}
        panel={search.panel && !hideSources ? <SourcePanel id={search.panel} onClose={() => list({ panel: undefined })} /> : undefined}
        sections={
          searching ? (
            <Section name="Found" count={searchPending ? undefined : searchCount}>
              {fileSearchResults?.map((f) => {
                const starred = !!f.tags?.some((t) => t.key === starKey);
                return (
                  <div key={`file:${f.id}`} className="star-row">
                    <Row className="lrow frow has-star" title={f.title} href={fileHref(search, f.id)} target={`file:${f.id}`}>
                      <span className="lead" title={f.library_kind}>
                        <KindGlyph kind={f.library_kind} />
                      </span>
                      <span className="row-title">
                        {f.title}
                        {f.excerpt && <span className="row-excerpt">{f.excerpt}</span>}
                      </span>
                      <span className="row-tags">
                        {f.tags
                          ?.filter((t) => t.key !== starKey)
                          .map((t) => (
                            <span key={t.id} className="tag">
                              {t.label || t.key}
                            </span>
                          ))}
                      </span>
                      {f.bot || f.bot_name ? <Face actor={f.bot} name={f.bot_name} /> : <span aria-hidden="true" />}
                      {f.updated_at ? <Ago at={f.updated_at} className="row-age" /> : <span />}
                      <span />
                    </Row>
                    {f.may_write && starKey && <FileStar file={f.id} title={f.title} starKey={starKey} starred={starred} />}
                  </div>
                );
              })}
              {docSearchResults?.map((hit) => (
                <DocHitLine key={`doc:${hit.type}:${hit.id}`} hit={hit} />
              ))}
              {!searchPending && searchCount === 0 && !hideSearchFiles && !hideSearchDocs && <Empty title="Nothing matches" />}
              {hideSearchFiles && <ReadFault what="The search" reads={[foundFiles]} />}
              {hideSearchDocs && <ReadFault what="The docs search" reads={[foundDocs]} />}
            </Section>
          ) : items.length ? (
            <>
            <VirtualList
              className="lib-vl"
              label="Files"
              items={items}
              getKey={(it) => (it.k === 'head' ? `head:${it.name}` : `${it.row.kind}:${it.row.kind === 'file' ? it.row.f.id : it.row.kind === 'doc' ? it.row.d.id : it.row.s.id}`)}
              estimateSize={36}
              measure
              onReachEnd={reachEnd}
              renderItem={(it) => {
                if (it.k === 'head') return <SectionHead name={it.name} count={it.n} open={!folded.has(it.name)} onToggle={() => fold(it.name)} />;
                const { row } = it;
                if (row.kind === 'file') return <FileLine f={row.f} href={fileHref(search, row.f.id)} starred={row.starred} starKey={starKey} />;
                if (row.kind === 'doc') return <DocItemLine d={row.d} archived={archived} canStar={!archived && !row.d.id.startsWith('tmp:') && (owner || !row.d.locked)} />;
                return <SourceItemLine s={row.s} selected={row.s.id === search.panel} />;
              }}
            />
            {nextFailed && <More onClick={loadMore}>Try again</More>}
            </>
          ) : moreToLoad ? (
            // a page can hold no row this person may see and still have more after it
            <More onClick={loadMore}>{nextFailed ? 'Try again' : 'Load more'}</More>
          ) : (
            <Empty title={tag ? `No files tagged ${tag}` : `No ${kindName?.toLowerCase() ?? 'files'}`} />
          )
        }
      />
      {chosen && <UploadDialog files={chosen} onClose={() => setChosen(null)} />}
      {linkedOpen && <LinkedFilter value={linked} onClose={() => setLinkedOpen(false)} onPick={(target) => list({ linked: target })} />}
      {sourceOpen && <SourceDialog source={null} onClose={() => setSourceOpen(false)} />}
    </>
  );
}

function StarToggle({ title, starred, onToggle }: { title: string; starred: boolean; onToggle: () => void }) {
  return (
    <button
      type="button"
      className={starred ? 'star-btn is-on' : 'star-btn'}
      aria-label={starred ? `Unstar ${title}` : `Star ${title}`}
      aria-pressed={starred}
      title={starred ? 'Unstar' : 'Star'}
      onClick={onToggle}
    >
      {starred ? '★' : '☆'}
    </button>
  );
}

/* The star sits beside the row's link, over the row's last (empty) track, never inside the link: two controls, two
   keyboard stops (library.css .star-row). */
/** A file's star: the built-in Starred tag on or off. */
function FileStar({ file, title, starKey, starred }: { file: string; title: string; starKey: string; starred: boolean }) {
  return (
    <StarToggle
      title={title}
      starred={starred}
      onToggle={() => void press('files.tag', { file, tag: starKey, on: !starred }, starred ? 'Not unstarred' : 'Not starred')}
    />
  );
}

function FileLine({ f, href, starred, starKey }: { f: FileRow; href: string; starred: boolean; starKey: string | undefined }) {
  const nonStarTags = (f.tags ?? []).filter((t) => t.key !== starKey);
  // each once, and never what the row already shows: its task, and its maker by their face
  const shown = new Set([`task:${f.task_id}`, `bot:${f.bot}`]);
  const relLinks = (f.links ?? []).filter((l) => !shown.has(l.target) && shown.add(l.target)).slice(0, 2);
  return (
    <div className="star-row">
      <Row className="lrow frow has-star" title={f.title} href={href} target={`file:${f.id}`}>
        <span className="lead" title={f.kind_label ?? f.library_kind}>
          <KindGlyph kind={f.library_kind} />
        </span>
        <span className="row-title">{f.title}</span>
        <span className="row-tags">
          {f.task_title && (
            <span className="tag is-task" title={f.task_title}>
              <Icon name="tasks" />
              <span>{f.task_title}</span>
            </span>
          )}
          {relLinks.map((l) => (
            <span key={`${l.target}:${l.role}`} className="tag" title={`${l.role}: ${l.name}`}>
              <Icon name={relationIcon(l.target)} />
              <span>{l.name}</span>
            </span>
          ))}
          {nonStarTags.slice(0, 3).map((t) => (
            <span key={t.id} className="tag">
              <span>{t.label || t.key}</span>
            </span>
          ))}
        </span>
        {f.bot || f.bot_name ? <Face actor={f.bot} name={f.bot_name} /> : <span aria-hidden="true" />}
        <Ago at={f.last_activity_at} className="row-age" />
        <span />
      </Row>
      {f.may_write && starKey && <FileStar file={f.id} title={f.title} starKey={starKey} starred={starred} />}
    </div>
  );
}

function DocItemLine({ d, archived, canStar }: { d: DocRow; archived: boolean; canStar: boolean }) {
  const pending = d.id.startsWith('tmp:');
  const starred = !!d.starred;
  return (
    <div className="star-row">
      <Row className={archived ? 'lrow frow has-star is-gone' : 'lrow frow has-star'} title={d.title} href={pending || archived ? undefined : docHref(d.id)} target={`doc:${d.id}`}>
        <span className="lead" title="Doc">
          <Icon name="file" />
        </span>
        <span className="row-title">{d.title}</span>
        <span className="row-tags">
          {d.locked && (
            <span className="tag" title="Locked">
              <Icon name="lock" />
              <span>Locked</span>
            </span>
          )}
          <span className="tag">Doc</span>
        </span>
        {d.updated_by_id || d.updated_by_name ? <Face actor={d.updated_by_id || null} name={d.updated_by_name} /> : <span aria-hidden="true" />}
        <Ago at={d.updated_at} className="row-age" />
        {/* an archived row is no link, so its menu goes in the row */}
        {archived ? (
          <Menu trigger={<IconButton icon="more" label="More" />}>
            <MenuItem label="Restore" onSelect={() => void press('docs.archive', { doc: d.id, version: d.version, archived: false }, 'Not restored')} />
          </Menu>
        ) : (
          <span />
        )}
      </Row>
      {canStar && (
        <StarToggle
          title={d.title}
          starred={starred}
          onToggle={() => void press('docs.star', { doc: d.id, version: d.version, starred: !starred }, starred ? 'Not unstarred' : 'Not starred')}
        />
      )}
    </div>
  );
}

function SourceItemLine({ s, selected }: { s: DocSource; selected: boolean }) {
  return (
    <Row className="lrow srow" title={s.title} href={sourceHref(s.id)} selected={selected} target={`source:${s.id}`}>
      <span className="lead" title={s.kind}>
        <KindGlyph kind={s.kind} />
      </span>
      <span className="row-title">{s.title}</span>
      {BAD_SOURCE[s.status] ? (
        <span className="bad">
          <Icon name="alert" />
          {BAD_SOURCE[s.status]}
        </span>
      ) : (
        <span />
      )}
      <span className="row-fig">{s.doc_count.toLocaleString('en-US')} docs</span>
      {s.added_by ? <Face actor={s.added_by} /> : <span className="row-no-av" aria-hidden="true" />}
      {s.last_checked_at ? <Ago at={s.last_checked_at} className="row-age" /> : <span className="row-age" />}
    </Row>
  );
}

function DocHitLine({ hit }: { hit: DocHit }) {
  const href =
    hit.type === 'internal'
      ? docHref(hit.id)
      : hit.type === 'external'
        ? `/library/ext:${encodeURIComponent(hit.id)}${hit.commit ? `?revision=${encodeURIComponent(hit.commit)}` : ''}`
        : hit.url;
  return (
    <Row className="lrow frow" title={hit.title} href={href} target={`doc:${hit.id}`}>
      <span className="lead" title={hit.type === 'external' ? 'External' : 'Doc'}>
        <Icon name={hit.type === 'external' ? 'globe' : 'file'} />
      </span>
      <span className="row-title">{hit.title}</span>
      <span className="row-tags">
        <span className="tag">{hit.type === 'external' ? hit.source_title : 'Doc'}</span>
      </span>
      <span />
      <span />
    </Row>
  );
}

function LinkedFilter({ value, onClose, onPick }: { value: string; onClose: () => void; onPick: (target: string) => void }) {
  const [target, setTarget] = useState(value);
  const ready = /^(task|bot|human|goal|page|entity):\S+$/.test(target.trim());
  return (
    <Dialog
      open
      onOpenChange={(open) => !open && onClose()}
      title="Linked to"
      actions={
        <Foot
          onClose={onClose}
          label="Filter"
          busy={false}
          ready={ready}
          onGo={() => {
            onPick(target.trim());
            onClose();
          }}
        />
      }
    >
      <Field label="Link target" placeholder="task:123" value={target} onValueChange={setTarget} autoFocus />
    </Dialog>
  );
}

async function upload(task: string, files: File[]) {
  for (const file of files) await press('files.upload', { task, file }, `${file.name} was not added`);
}

/** A person's file lands on a task (the server takes a person's upload only there): which one. */
function UploadDialog({ files, onClose }: { files: File[]; onClose: () => void }) {
  const [task, setTask] = useState('');
  const [busy, setBusy] = useState(false);
  const go = async () => {
    setBusy(true);
    await upload(task.trim(), files);
    onClose();
  };
  return (
    <Dialog
      open
      onOpenChange={(o) => !o && onClose()}
      title={files.length === 1 ? `Add ${files[0]?.name ?? 'file'}` : `Add ${files.length} files`}
      actions={
        <>
          <Button onClick={onClose}>Cancel</Button>
          <Button variant="primary" busy={busy} disabled={!task.trim() || busy} onClick={() => go()}>
            Add
          </Button>
        </>
      }
    >
      <Field label="Task number" value={task} onValueChange={setTask} autoFocus />
    </Dialog>
  );
}

/* ---------------------------------------------------------------- one file */

function FilePage({ id, file, search }: { id: string; file: BotFile; search: FilesSearch }) {
  const versions = useQuery(fileVersionsQuery(id));
  const cards = useCards();
  const version = search.v;
  const older = version !== undefined && version !== file.version;
  const shown = versions.data?.find((v) => (version === undefined ? v.current : v.version === version));
  const unavailable = older && !shown;
  const n = version ?? shown?.version ?? file.version;
  const mime = shown?.mime ?? (older ? '' : file.mime ?? '');
  const url = fileUrl(id, n);
  const me = useQuery(meQuery);
  // A task's file at its current version, to a person: a PDF offers Sign (the server checks the rest).
  const signable = !!file.task_id && !older && (me.data?.role === 'person' || me.data?.role === 'owner');
  const starKey = useStarKey();
  const starred = !!file.tags?.some((t) => t.key === starKey);
  const links: readonly PageLinkView[] = file.links ?? [];

  return (
    <Document
      title={file.title}
      path={`/library/files?file=${id}`}
      className="lib"
      state={unavailable ? (versions.isPending ? 'loading' : 'fault') : 'ready'}
      reads={versions.isError ? [versions] : undefined}
      after={
        cards && (versions.data?.length ?? 0) > 1 && (
          <Menu
            align="start"
            trigger={
              <button type="button" className="btn btn-quiet ver-pick" title="Versions" aria-label="Versions">
                v{n}
                <Icon name="chevdown" />
              </button>
            }
          >
            {versions.data?.map((v) => (
              <MenuItem
                key={v.version}
                label={`v${v.version}`}
                meta={when(v.created_at)}
                on={v.version === n}
                onSelect={() => void press('files.open', { file: id, version: v.current ? undefined : v.version })}
              />
            ))}
          </Menu>
        )
      }
      actions={
        <>
          {file.may_edit && starKey && <FileStar file={id} title={file.title} starKey={starKey} starred={starred} />}
          {!unavailable && <FileGet url={url} link={linkOf(file)} />}
          {file.may_edit && <FileMore id={id} on={file.tags ?? []} />}
        </>
      }
      framed
      body={
        <Preview
          id={id}
          version={n ?? 1}
          mime={mime}
          kind={older ? undefined : file.library_kind}
          title={file.title}
          url={url}
          name={shown?.name ?? (older ? '' : file.name)}
          size={shown?.size ?? (older ? undefined : file.size)}
          link={linkOf(file)}
          signable={signable}
          poster={posterOf(file, id, n ?? 1, older)}
        />
      }
      sideFacts
      side={
        file && (
          <div className="fv-side">
            <Facts label="About this file">
              <LabelValue label="Kind">{file.provider_label || file.kind.replace(/^./, (c) => c.toUpperCase())}</LabelValue>
              {shown?.size != null && <LabelValue label="Size">{size(shown.size)}</LabelValue>}
              <LabelValue label="Made by">
                <Who actor={file.actor ?? file.bot} className="fact-who" />
              </LabelValue>
              {file.task_id && file.task_title && (
                <LabelValue label="Task">
                  <Link href={`/task/${encodeURIComponent(file.task_id)}`}>{file.task_title}</Link>
                </LabelValue>
              )}
              <LabelValue label="Changed">{when(file.last_activity_at)}</LabelValue>
              {file.parent && (
                <LabelValue label="Made from">
                  <Link href={fileHref({}, file.parent.id)}>{file.parent.title}</Link>
                </LabelValue>
              )}
              {(file.tags?.length ?? 0) > 0 && (
                <LabelValue label="Tags">
                  <span className="row-tags">
                    {file.tags?.map((t) => (
                      <Link key={t.id} className="tag" href={`/library/files?tag=${encodeURIComponent(t.key)}`}>
                        {tagDisplay(t)}
                      </Link>
                    ))}
                  </span>
                </LabelValue>
              )}
              {links.length > 0 && (
                <LabelValue label="Relations">
                  <span className="row-tags">
                    {links.map((l) => {
                      const to = relationHref(l.target);
                      return to ? (
                        <Link key={`${l.target}:${l.role}`} className="tag" href={to} title={`${l.role}: ${l.name}`}>
                          <Icon name={relationIcon(l.target)} />
                          <span>{l.name}</span>
                        </Link>
                      ) : (
                        <span key={`${l.target}:${l.role}`} className="tag" title={`${l.role}: ${l.name}`}>
                          <Icon name={relationIcon(l.target)} />
                          <span>{l.name}</span>
                        </span>
                      );
                    })}
                  </span>
                </LabelValue>
              )}
            </Facts>
            {Object.keys(file.metadata ?? {}).length > 0 && (
              <Facts label="Metadata">
                {Object.entries(file.metadata ?? {}).map(([k, v]) => (
                  <LabelValue key={k} label={k}>
                    {typeof v === 'string' ? v : JSON.stringify(v)}
                  </LabelValue>
                ))}
              </Facts>
            )}
            {(versions.data?.length ?? 0) > 0 && (
              <>
                <div className="fv-h">
                  <h3 className="t-label">Versions</h3>
                </div>
                {versions.data?.map((v) => (
                  <Link
                    key={v.version}
                    className={v.version === n ? 'fv-ver is-on' : 'fv-ver'}
                    href={fileHref(search, id, v.current ? undefined : v.version)}
                  >
                    <b>v{v.version}</b>
                    {v.signed ? <span title={signedLine(v.signed)}>{signedLine(v.signed)}</span> : <span>{when(v.created_at)}</span>}
                    <Face actor={v.actor} />
                  </Link>
                ))}
              </>
            )}
          </div>
        )
      }
    />
  );
}

/** ⋯ on a file its viewer may write: the company's tags (Starred first), each ticked when the file carries it. */
function FileMore({ id, on }: { id: string; on: ReadonlyArray<{ key: string }> }) {
  const tagsData = useQuery(tagsQuery).data;
  const tags = useMemo(() => sortTagsWithStarredFirst(tagsData ?? []), [tagsData]);
  const has = new Set(on.map((t) => t.key));
  if (!tags.length) return null;
  return (
    <Menu trigger={<IconButton icon="more" label="More" />}>
      <MenuSub label="Tags">
        {tags.map((t) => (
          <MenuItem
            key={t.key}
            label={tagDisplay(t)}
            on={has.has(t.key)}
            onSelect={() => void press('files.tag', { file: id, tag: t.key, on: !has.has(t.key) }, `${t.key} was not changed`)}
          />
        ))}
      </MenuSub>
    </Menu>
  );
}
