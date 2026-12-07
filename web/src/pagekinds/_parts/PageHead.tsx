import { Link, useLocation, useRouter, type LinkProps } from '@tanstack/react-router';
import { use, useEffect, useState, type ReactNode } from 'react';
import { Icon } from '@/kit/Icon';
import { IconButton } from '@/kit/IconButton';
import { InViewer } from '@/kit/Viewer';
import { stepBackIs, watchSteps } from '@/lib';
import { upOf, useSheet, useTrail, type TrailPart } from '@/shell';
import { showPageName } from '@/tico/pageName';
import type { HeadProps } from '@/pagekinds/types';
import { EditableTitle } from './EditableTitle';

export type PageHeadProps = HeadProps;

const to = (path: string) => path as LinkProps['to'];

type AppRouter = ReturnType<typeof useRouter>;

/** Close an artifact opened from a thread (plan/layers.html): back, when the step before is in the app; else the page's
    parent (`up`), the thread still beside it. */
function closeArtifact(router: AppRouter, up: string | undefined) {
  if (router.history.canGoBack()) return router.history.back();
  const chat = (router.state.location.search as Record<string, unknown>).chat;
  const u = new URL(up ?? '/', location.origin);
  const search = { ...router.options.parseSearch(u.search), ...(typeof chat === 'string' && chat ? { chat } : {}) };
  void router.navigate({ to: u.pathname as never, search: search as never });
}

/**
 * The page's head, one height on every page (`--head-h`). The title holds only the name: where it sits is the frame's
 * trail, over every page (shell/Trail.tsx). A task's stage and owner (`sub`) stay in its small where line. Then the
 * controls, "⋯" last, then a button for each sheet the frame tucked behind the page, then ✕ when the page was opened
 * from a thread (`close`) or the frame can put it away (the desk's panel, a page in Tico's place). On a phone, Back goes one step up the trail, or where the page says (`onBack`).
 */
export function PageHead({ title, path, lead, after, actions, search, more, onRename, sub, size, onBack, close, crumb, crumbUp }: PageHeadProps) {
  const sheet = useSheet();
  const router = useRouter();
  // a page over another (a task open over it) leaves that page's name, and its ✕: the layer's Close is the way out
  const over = use(InViewer);
  const opened = useLocation({ select: (l) => (l.search as Record<string, unknown>).via === 'thread' });
  const closes = close ?? (opened && !over);
  const big = size === 'large' ? 't-figure' : undefined;
  const trail = useTrail();
  const back = upOf(trail);
  // the page's own way back (an open task's) also closes it when it was opened from a thread
  const leave = onBack ?? (() => closeArtifact(router, back?.to));
  const headKey = path || title;
  const [renamingFor, setRenamingFor] = useState<string | null>(null);
  const renaming = renamingFor === headKey;
  // a name that arrives after the route drew (its data came later, a rename) reaches the tab title and the page a message to Tico names
  useEffect(() => (over ? undefined : showPageName(title)), [title, over]);
  useEffect(() => watchSteps(router), [router]);
  return (
    <header className="page-head pk-head">
      {/* a phone's back: the page's own way back, else to the thread the page was opened from, else up the trail */}
      {closes || onBack ? (
        <button type="button" className="ib back pk-back" onClick={leave} aria-label="Back" title="Back">
          <Icon name="chevron" className="flip" />
        </button>
      ) : back && !crumb ? (
        <Link
          className="ib back pk-back"
          to={to(back.to)}
          aria-label={`Back to ${back.label}`}
          title={`Back to ${back.label}`}
          onClick={(e) => {
            // the page before is this very page: back to it as it was left (its view, filters and place)
            if (e.metaKey || e.ctrlKey || e.shiftKey || e.button !== 0 || !stepBackIs(router, back.to)) return;
            e.preventDefault();
            router.history.back();
          }}
        >
          <Icon name="chevron" className="flip" />
        </Link>
      ) : null}
      {lead}
      {crumb ? (
        <Crumb up={crumbUp ?? trail.at(-2)} title={title} path={path} current={crumb === true ? title : crumb} />
      ) : (
        <div className="pk-title">
          {sub && <div className="tv-where pk-where">{sub}</div>}
          {onRename && renaming ? (
            <h1 data-target={`page:${path}`} className={big}>
              <EditableTitle
                key={headKey}
                title={title}
                label="Title"
                onDone={(next) => {
                  setRenamingFor(null);
                  if (next && next !== title) onRename(next);
                }}
              />
            </h1>
          ) : onRename ? (
            <h1
              data-target={`page:${path}`}
              title={title}
              className={big ? `is-editable ${big}` : 'is-editable'}
              tabIndex={0}
              onClick={() => setRenamingFor(headKey)}
              onKeyDown={(e) => e.key === 'Enter' && setRenamingFor(headKey)}
            >
              {title}
            </h1>
          ) : (
            <h1 data-target={`page:${path}`} title={title} className={big}>
              {title}
            </h1>
          )}
        </div>
      )}
      {after}
      <span className="grow" />
      {(search || actions) && (
        <div className="pk-acts">
          {search}
          {actions}
        </div>
      )}
      {typeof more === 'function' ? <IconButton icon="more" label="More" onClick={more} /> : more}
      {sheet.tucked.map((t) => (
        <IconButton key={t.id} icon="panel" label={t.label} quiet onClick={t.open} />
      ))}
      {closes ? (
        <>
          <FrameButtons close={false} />
          <IconButton icon="close" label="Close" quiet className="pk-close" onClick={leave} />
        </>
      ) : (
        <FrameButtons />
      )}
    </header>
  );
}

/** The frame's own buttons on a page's head: ⤢ Maximize (⤡ Restore) where the frame keeps it, and the desk's ✕ that
    puts the page away (shell/desk). None on a page over another: the layer's Close is the way out. A page that draws
    its own head (the Inbox's) puts these at its end. */
export function FrameButtons({ close = true }: { close?: boolean }) {
  const sheet = useSheet();
  const over = use(InViewer);
  if (over) return null;
  return (
    <>
      {sheet.maximize ? (
        <IconButton
          icon={sheet.maximize.on ? 'shrink' : 'expand'}
          label={sheet.maximize.on ? 'Restore' : 'Maximize'}
          quiet
          className="pk-max"
          onClick={sheet.maximize.toggle}
        />
      ) : null}
      {close && sheet.close ? <IconButton icon="close" label="Close" quiet className="pk-close" onClick={sheet.close} /> : null}
    </>
  );
}

/** "Tasks › Dev": the step above, then the page, one line at one size. The step above goes back to it as it was left
    when it is the page before in history (its view, filters and place), else to its address. */
function Crumb({ up, title, path, current }: { up: TrailPart | undefined; title: string; path: string; current: ReactNode }) {
  const router = useRouter();
  return (
    <nav className="pk-crumb" aria-label="Breadcrumb">
      {up?.to && (
        <>
          <Link
            className="pk-crumb-up"
            to={to(up.to)}
            title={`Back to ${up.label}`}
            onClick={(e) => {
              if (e.metaKey || e.ctrlKey || e.shiftKey || e.button !== 0 || !stepBackIs(router, up.to!)) return;
              e.preventDefault();
              router.history.back();
            }}
          >
            {up.label}
          </Link>
          <span className="pk-crumb-sep" aria-hidden="true">
            ›
          </span>
        </>
      )}
      <h1 data-target={`page:${path}`} title={title} aria-current="page">
        {current}
      </h1>
    </nav>
  );
}
