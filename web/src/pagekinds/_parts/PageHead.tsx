import { Link, useLocation, useRouter, type LinkProps } from '@tanstack/react-router';
import { use, useEffect, useState, type ReactNode } from 'react';
import { createPortal } from 'react-dom';
import { Icon } from '@/kit/Icon';
import { IconButton } from '@/kit/IconButton';
import { useCards } from '@/kit/Popover';
import { InViewer } from '@/kit/Viewer';
import { stepBackIs, watchSteps } from '@/lib';
import { upOf, useSheet, useStripSlot, useTrail, type TrailPart } from '@/shell';
import { showPageName } from '@/tico/pageName';
import type { HeadProps } from '@/pagekinds/types';
import { EditableTitle } from './EditableTitle';

export type PageHeadProps = HeadProps & {
  /** Page class carried onto controls when portaled into a desktop SectionStrip, keeping feature-scoped rules intact. */
  scopeClass?: string;
};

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
export function PageHead({ title, path, lead, after, actions, search, more, onRename, sub, size, onBack, close, crumb, crumbUp, keepHead, scopeClass }: PageHeadProps) {
  const sheet = useSheet();
  const strip = useStripSlot();
  const cards = useCards();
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

  // On desktop inside a matching SectionStrip, collapse the duplicate h1 row and place controls at the strip's right end.
  const collapse = !cards && !over && !keepHead && !!strip?.host && !lead && !sub && !onRename && !crumb && strip.openLabel === title;
  const controls = (
    <>
      {after}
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
        <IconButton icon="close" label="Close" quiet className="pk-close" onClick={leave} />
      ) : (
        <FrameButtons />
      )}
    </>
  );
  const hasControls = !!(after || search || actions || more || sheet.tucked.length > 0 || closes || sheet.close);
  if (collapse && strip?.host) {
    return (
      <>
        <h1 className="sr-only" data-target={`page:${path}`}>
          {title}
        </h1>
        {hasControls
          ? createPortal(<div className={scopeClass ? `desk-kids-acts ${scopeClass}` : 'desk-kids-acts'}>{controls}</div>, strip.host)
          : null}
      </>
    );
  }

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
        <IconButton icon="close" label="Close" quiet className="pk-close" onClick={leave} />
      ) : (
        <FrameButtons />
      )}
    </header>
  );
}

/** The frame's own button on a page's head: the desk's ✕ that puts the page away (shell/desk). None on a page over
    another: the layer's Close is the way out. A page that draws its own head (the Inbox's) puts it at its end. */
export function FrameButtons({ close = true }: { close?: boolean }) {
  const sheet = useSheet();
  const over = use(InViewer);
  if (over || !close || !sheet.close) return null;
  return <IconButton icon="close" label="Close" quiet className="pk-close" onClick={sheet.close} />;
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
