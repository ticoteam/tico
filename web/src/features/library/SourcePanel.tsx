import { useInfiniteQuery, useQuery } from '@tanstack/react-query';
import { Link } from '@tanstack/react-router';
import { useState } from 'react';
import type { DocSource } from '@/api/schema';
import { Button } from '@/kit/Button';
import { Dialog } from '@/kit/Dialog';
import { Empty } from '@/kit/Empty';
import { Field } from '@/kit/Field';
import { Icon } from '@/kit/Icon';
import { IconButton } from '@/kit/IconButton';
import { faultHides, ReadFault, SidePanel } from '@/pagekinds';
import { Foot, More, press, trimmed, useGo } from './parts';
import { sourceDocsQuery, sourcesQuery } from './queries';
import './library.css';

/* An outside source (Library › Files, kind External): its documents beside the list, and the dialog that links one or
   changes it. */

/** One outside source beside the list: its documents, each opening as an outside doc. */
export function SourcePanel({ id, onClose }: { id: string; onClose?: () => void }) {
  const src = useInfiniteQuery(sourceDocsQuery(id));
  const sources = useQuery(sourcesQuery);
  const [editing, setEditing] = useState(false);
  const close = onClose ?? (() => void press('docs.list', { tab: 'sources' }));
  const hide = faultHides(src);
  const data = hide ? undefined : src.data;
  const s = data?.pages[0]?.source;
  const docs = data?.pages.flatMap((page) => page.documents);
  const row = hide || faultHides(sources) ? undefined : sources.data?.sources.find((x) => x.id === id);
  return (
    <SidePanel
      title={s?.title ?? 'Source'}
      target={`source:${id}`}
      onClose={close}
      actions={
        <>
          {s?.url && (
            <a className="ib" href={s.url} target="_blank" rel="noreferrer" aria-label="Open the source" title="Open the source">
              <Icon name="popout" />
            </a>
          )}
          {row && <IconButton icon="edit" label="Edit" onClick={() => setEditing(true)} />}
          {!hide && <Button variant="quiet" icon="refresh" onClick={() => press('docs.refreshSource', { source: id })}>
            Read again
          </Button>}
          {row && editing && <SourceDialog source={row} onClose={() => setEditing(false)} />}
        </>
      }
    >
      {hide && <ReadFault what="This source" reads={[src]} />}
      {docs?.length === 0 && !src.hasNextPage && <Empty title="No documents yet" />}
      {docs?.map((d) => (
        <Link key={d.id} className="row lrow frow" to="/library/$doc" params={{ doc: `ext:${d.id}` }} search={d.commit ? { revision: d.commit } : {}} title={d.title}>
          <span className="lead">
            <Icon name="file" />
          </span>
          <span className="row-title">{d.title}</span>
          <span className="row-ctx">{d.path}</span>
          <span />
          <span />
        </Link>
      ))}
      {!hide && src.hasNextPage && !src.isFetchingNextPage && (
        <More onClick={() => src.fetchNextPage()}>{src.isFetchNextPageError ? 'Try again' : 'Load more'}</More>
      )}
    </SidePanel>
  );
}

/** Link an outside source, or change one (docs-editor.ts linkDialog): its address, a name, what it holds, and for a
   repository the branch or tag it reads. Remove takes it off the list. */
export function SourceDialog({ source, onClose }: { source: DocSource | null; onClose: () => void }) {
  const [url, setUrl] = useState(source?.url ?? '');
  const [title, setTitle] = useState(source?.title ?? '');
  const [about, setAbout] = useState(source?.description ?? '');
  const [ref, setRef] = useState(source?.reference_override ?? '');
  const [busy, go] = useGo(onClose);
  const ready = /^https?:\/\/\S+$/.test(url.trim());
  const save = () =>
    source
      ? go('docs.editSource', { source: source.id, url: url.trim(), title: title.trim() || source.title, description: about.trim(), reference: ref.trim() }, 'Not saved')
      : go('docs.addSource', { url: url.trim(), title: trimmed(title), description: trimmed(about), reference: trimmed(ref) }, 'Not linked');
  return (
    <Dialog
      open
      onOpenChange={(o) => !o && onClose()}
      title={source ? 'Edit source' : 'Connect a source'}
      actions={
        <>
          {source && (
            <>
              <Button variant="quiet" disabled={busy} onClick={() => go('docs.editSource', { source: source.id, archived: true }, 'Not removed')}>
                Remove
              </Button>
              <span className="grow" />
            </>
          )}
          <Foot onClose={onClose} label={source ? 'Save' : 'Connect'} busy={busy} ready={ready} onGo={() => void save()} />
        </>
      }
    >
      <Field label="Address" value={url} onValueChange={setUrl} placeholder="https://github.com/acme/handbook" autoComplete="off" autoFocus />
      <Field label="Name" value={title} onValueChange={setTitle} placeholder="The address" autoComplete="off" />
      <Field label="What it holds" value={about} onValueChange={setAbout} autoComplete="off" />
      <Field label="Branch or tag" value={ref} onValueChange={setRef} placeholder="The default branch" autoComplete="off" />
    </Dialog>
  );
}
