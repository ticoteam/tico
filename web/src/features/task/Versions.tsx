import { useQuery } from '@tanstack/react-query';
import { useEffect, useRef, useState } from 'react';
import { run } from '@/actions';
import type { TaskDocument } from '@/api/schema';
import { Icon } from '@/kit/Icon';
import { Menu, MenuItem } from '@/kit/Menu';
import { fmtDate } from '@/lib';
import { ReadFault, type FailedRead } from '@/pagekinds';
import { frameDoc, markChanges, parsePage } from './changes';
import { DocFrame, PageBones, PAGE_SANDBOX } from './FileView';
import { PageMenu } from './Files';
import { pageVersionQuery } from './queries';

/* A page's versions (more.js taskflow): "v2" names the one open and lists the rest; "11 changes" says how it differs
   from the one before and, pressed, marks every difference in the page; the two arrows beside it step through them.
   The address holds the version (`v`) and what it is compared with (`vs`), so Back and a shared link keep them. */

export interface Versions {
  doc: TaskDocument;
  /** Newest first. */
  list: TaskDocument['versions'];
  shown: number;
  newest: boolean;
  /** The version its changes are counted against: the one before, or the one the address names. */
  before: number | undefined;
  /** The changes are marked in the page. */
  on: boolean;
  /** How many changes, once both versions are read. */
  count: number | null;
  /** The page as its frame draws it: marked when `on`, else the version shown when it is not the newest. */
  html: string | null;
  /** The version an ask pinned, the default while the address names none: a version picked is then always named. */
  pin: number | undefined;
  /** The version reads that failed, with nothing to show. */
  failed: FailedRead[];
}

/** A comparison of two versions, made once: how many changes, and the newer page marked (framed when first drawn). */
interface Prepared {
  count: number;
  page: Document | null;
  html: string | null;
}

/** How many prepared versions are kept: a page's comparisons and the versions just looked at. */
const KEPT = 8;
// A version never changes once written, so what is made from its text is kept by its file, number and kind; the texts
// it was made from are checked too (the same strings: one comparison by reference), so another company's file of the
// same id never answers.
const prepared = new Map<string, { texts: readonly string[]; made: Prepared | string }>();

function kept<T extends Prepared | string>(key: string, texts: readonly string[], make: () => T): T {
  const held = prepared.get(key);
  prepared.delete(key);
  if (held && held.texts.length === texts.length && held.texts.every((t, i) => t === texts[i])) {
    prepared.set(key, held);
    return held.made as T;
  }
  const made = make();
  prepared.set(key, { texts, made });
  if (prepared.size > KEPT) prepared.delete(prepared.keys().next().value!);
  return made;
}

/** `newer` marked with what changed since `older`, made once per pair. */
function comparison(file: string, older: number, newer: number, md: boolean, olderText: string, newerText: string): Prepared {
  return kept(`${file}:${older}:${newer}:${md ? 'md' : 'html'}`, [olderText, newerText], () => {
    const page = parsePage(newerText, md);
    return { count: markChanges(parsePage(olderText, md), page), page, html: null };
  });
}

const markedHtml = (p: Prepared): string => {
  if (p.html == null) {
    p.html = frameDoc(p.page!, true);
    p.page = null;
  }
  return p.html;
};

/** A version as its frame draws it, unmarked, made once. */
const plainHtml = (file: string, n: number, md: boolean, text: string): string => kept(`${file}:${n}:${md ? 'md' : 'html'}:plain`, [text], () => frameDoc(parsePage(text, md)));

/** Whether the browser has had an idle moment since `key` was last set: work no one has asked for yet waits for it,
    after the page is drawn. Empty, never. */
function useIdle(key: string): boolean {
  const [idle, setIdle] = useState('');
  useEffect(() => {
    if (!key) return;
    const done = () => setIdle(key);
    if (typeof window.requestIdleCallback === 'function' && typeof window.cancelIdleCallback === 'function') {
      // Bound now: the cleanup runs against the window this effect asked.
      const cancel = window.cancelIdleCallback.bind(window);
      const handle = window.requestIdleCallback(done, { timeout: 2000 });
      return () => cancel(handle);
    }
    // No idle callback (Safari): soon after the page is drawn.
    const handle = window.setTimeout(done, 200);
    return () => window.clearTimeout(handle);
  }, [key]);
  return !!key && idle === key;
}

/** `pinned`, the version an ask is about, opens unless the address names another; it is read by its number even when
    the page's list of versions does not reach back to it. The count on a closed Changes reads both versions and
    compares their words once the page is drawn and the browser is idle; marked, or an older version shown, at once. */
export function useVersions(doc: TaskDocument | undefined, v?: number, vs?: number, pinned?: number): Versions | null {
  const list = [...(doc?.versions ?? [])].sort((a, b) => b.n - a.n);
  // A version the address names opens, read by its number even when the list does not reach it.
  const named = !!doc && !!v;
  const shown = named ? v : (pinned ?? doc?.version ?? 0);
  const marked = !!vs && vs !== shown && list.some((x) => x.n === vs);
  const before = marked ? vs : list.find((x) => x.n < shown)?.n;
  const newest = shown === doc?.version;
  const file = doc?.file_id ?? '';
  const idle = useIdle(doc && before ? `${file}:${before}:${shown}` : '');
  const compare = !!doc && !!before && (marked || !newest || idle);
  const older = useQuery({ ...pageVersionQuery(file, before ?? 0), enabled: compare });
  const newer = useQuery({ ...pageVersionQuery(file, shown), enabled: !!doc && (compare || !newest) });
  const md = doc?.kind === 'markdown';
  let count: number | null = null;
  let html: string | null = null;
  if (compare && older.data != null && newer.data != null) {
    const made = comparison(file, before!, shown, md, older.data, newer.data);
    count = made.count;
    if (marked) html = markedHtml(made);
  }
  if (!marked && !newest && newer.data != null) html = plainHtml(file, shown, md, newer.data);
  if (!doc) return null;
  return {
    doc,
    list,
    shown,
    newest,
    before,
    on: marked,
    count,
    html,
    failed: [...(newer.isError ? [newer] : []), ...(marked && older.isError ? [older] : [])],
    pin: pinned,
  };
}

const clock = new Intl.DateTimeFormat('en-US', { hour: 'numeric', minute: '2-digit' });
const when = (at: string) => `${fmtDate(at)}, ${clock.format(new Date(at))}`;

/** At the tab row's end: for a page with more than one version the version pick, Changes and its two steps; for every
    page its ⋯ (who can see it, archive, download, delete). */
export function VersionBar({ task, vs, at, onAt }: { task: string; vs: Versions; at: number; onAt: (at: number) => void }) {
  if (vs.list.length < 2) return <PageMenu task={task} vs={vs} />;
  const n = vs.count ?? 0;
  const step = (d: number, label: string, flip: boolean) => (
    <button className="ib ib-sm" type="button" aria-label={label} title={label} disabled={!n} onClick={() => onAt(at < 0 ? (d > 0 ? 0 : n - 1) : (at + d + n) % n)}>
      <Icon name="chevdown" className={flip ? 'flip' : undefined} />
    </button>
  );
  return (
    <>
      <Menu
        trigger={
          <button className="tv-ver" type="button" aria-label={`Version ${vs.shown}`} data-target={`task-version:${task}`}>
            v{vs.shown}
            <Icon name="chevdown" />
          </button>
        }
      >
        {vs.list.map((x) => (
          <MenuItem
            key={x.n}
            label={`v${x.n}`}
            meta={[when(x.at), x.note].filter(Boolean).join(', ')}
            on={x.n === vs.shown}
            onSelect={() => void run('task.showVersion', { task, version: x.n === vs.doc.version && vs.pin === undefined ? null : x.n }, { via: 'click' })}
          />
        ))}
      </Menu>
      {vs.before && (
        <button
          className={vs.on ? 'tv-chg is-on' : 'tv-chg'}
          type="button"
          aria-pressed={vs.on}
          title={`Changes since v${vs.before}`}
          data-target={`task-changes:${task}`}
          disabled={!vs.on && vs.count === 0}
          onClick={() => void run('task.compare', { task, against: vs.on ? null : (vs.before ?? null) }, { via: 'click' })}
        >
          {vs.count == null ? 'Changes' : vs.count === 0 ? 'No changes' : `${vs.count} change${vs.count === 1 ? '' : 's'}`}
        </button>
      )}
      {vs.on && step(-1, 'Previous change', true)}
      {vs.on && step(1, 'Next change', false)}
      <PageMenu task={task} vs={vs} />
    </>
  );
}

/** The open page: its newest version as it is framed, else the version picked, marked when Changes is on. */
export function PageView({ task, vs, at }: { task: string; vs: Versions; at: number }) {
  const frame = useRef<HTMLIFrameElement>(null);
  useEffect(() => {
    if (vs.on && at >= 0) frame.current?.contentWindow?.postMessage({ tico_change: at }, '*');
  }, [vs.on, at]);
  const name = vs.doc.title || vs.doc.name;
  if (vs.newest && !vs.on) return <DocFrame task={task} doc={vs.doc} pin={vs.pin === undefined ? undefined : vs.shown} />;
  if (vs.failed.length) return <ReadFault what={name} reads={vs.failed} />;
  return (
    <div className="frame is-inset">
      {vs.html ? (
        <iframe ref={frame} srcDoc={vs.html} title={`${name}, v${vs.shown}`} sandbox={PAGE_SANDBOX} referrerPolicy="no-referrer" />
      ) : (
        <PageBones />
      )}
    </div>
  );
}
