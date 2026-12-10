import { useRef, type ReactNode } from 'react';
import { run } from '@/actions';
import type { Place } from '@/api/schema';
import { LivePage, PageCard } from '@/conversation';
import { useAppSlot } from '@/data';
import { Ago } from '@/kit/Ago';
import { Link } from '@/kit/Link';
import { readable, type SidebarWidget } from './queries';

/* An agent's sidebar as it arranged it (backend/bot_task_tabs.py widgets): its built-ins, and the Library pages it
   pinned (GET /api/v2/places/bot:<slug>), each in its stored order, hidden ones left out, a set height its most. */

/** The built-ins in the order the page drew them before an agent could arrange them: the server's default too
    (backend/bot_task_tabs.py WIDGETS; one added later goes last, and the server adds it to a saved layout). */
export const DEFAULT_WIDGETS: SidebarWidget[] = ['updates', 'tasks', 'files', 'tools'].map((id) => ({ id, hidden: false, height: null }));

/** Its sidebar in order: the stored one, or the default when there is none (a read that has not come, or failed). */
export const sidebarOf = (widgets: SidebarWidget[] | undefined): SidebarWidget[] => (widgets?.length ? widgets : DEFAULT_WIDGETS);

export type Pin = Place['pins'][number];

/** Its pins as this reader may see them now: none once a read of them is refused, else the last read's. */
export const pinsOf = (read: { data?: Place; error: unknown }): Pin[] => readable(read)?.pins ?? [];

/** Whether a pin shows this reader anything: a page they may read (the place leaves the rest out). */
export const pinShows = (pin: Pin | undefined): pin is Pin => !!pin?.page;

/** Live previews drawn at once, as under a message (conversation/Rich.tsx PAGE_REFS); a page past them is its row. */
export const LIVE_PAGES = 3;

/** Its height when it has one set: the most it grows to, then it scrolls. */
export function Sized({ height, children }: { height: number | null; children: ReactNode }) {
  if (!height) return children;
  return (
    <div className="side-sized" style={{ maxHeight: height }}>
      {children}
    </div>
  );
}

const fileHref = (id: string): `/api/${string}` => `/api/v2/files/${encodeURIComponent(id)}`;
/** A file's page in Files (its viewer: a page shown, never downloaded), as Files links it. */
const viewerHref = (id: string) => `/library/files?${new URLSearchParams({ file: id }).toString()}`;

/** A pinned page's row: its title and age. It opens the page in Files in a new tab. */
function PageRow({ title, file, at }: { title: string; file: string; at?: string | null }) {
  return (
    <Link className="row task" title={title} href={viewerHref(file)} target="_blank" rel="noreferrer">
      <span className="row-mark" />
      <span className="row-title">{title}</span>
      <span className="row-pills" />
      <span className="av-gap" />
      {at ? <Ago at={at} className="row-age" /> : <span />}
    </Link>
  );
}

/** A pinned page, drawn for this reader; nothing when it shows them nothing (or has not been read yet): its live
    preview when `live`, else its row. */
export function PinnedItem({ pin, live = true }: { pin: Pin | undefined; live?: boolean }) {
  return pinShows(pin) && pin.page ? <PinnedPage page={pin.page} live={live} /> : null;
}

/** A pinned page live: its card view at the small size, running as written (a widget), as a page shows in a chat
    (LivePage), where this install shows pages live; else its still preview. Past the first few, its row. */
function PinnedPage({ page, live }: { page: NonNullable<Pin['page']>; live: boolean }) {
  const { file_id: id, title, updated_at, version } = page;
  // its address changes with each version, so a new one is read, never the cached last one
  const src: `/api/${string}` = version ? `${fileHref(id)}?v=${version}` : `${fileHref(id)}?at=${encodeURIComponent(updated_at)}`;
  const still = <PageCard src={src} title={title} onOpen={() => void run('files.preview', version ? { file: id, version } : { file: id }, { via: 'click' })} />;
  if (live && page.app && page.src && version) return <PinnedApp id={id} title={title} version={version} live={page.src} still={still} />;
  return (
    <section className="stage pk-sec side-page" aria-label={title} data-target={`page:${id}`}>
      {live ? <LivePage src={page.src} title={title} id={`${id}@${version ?? updated_at}`} size="small" fallback={still} /> : <PageRow title={title} file={id} at={updated_at} />}
    </section>
  );
}

/** A pinned page app: running while in view and one of the few app frames a sidebar runs at once, else its still. */
function PinnedApp({ id, title, version, live, still }: { id: string; title: string; version: number; live: string; still: ReactNode }) {
  const box = useRef<HTMLElement>(null);
  const runs = useAppSlot(box, true);
  return (
    <section ref={box} className="stage pk-sec side-page" aria-label={title} data-target={`page:${id}`}>
      {runs ? <LivePage src={live} title={title} id={`${id}@${version}`} size="small" app={{ page: id, version }} fallback={still} /> : still}
    </section>
  );
}
