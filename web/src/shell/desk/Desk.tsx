import { Link, useLocation, useNavigate, type LinkProps } from '@tanstack/react-router';
import { useEffect, useEffectEvent, useLayoutEffect, useRef, type ReactNode } from 'react';
import { CardsContext } from '@/kit/Popover';
import { Icon, type IconName } from '@/kit/Icon';
import { motionLevel } from '@/motion';
import type { Arrangement } from '@/shell/layout';
import { KIDS } from '@/shell/Menu';
import { OpenSheetsContext, SheetContext, useSheet, type SheetControls } from '@/shell/Sheet';
import { IconButton } from '@/kit/IconButton';
import { Trail, type TrailPart } from '@/shell/Trail';
import { DeskContext, useDesk, type DeskControls } from './context';
import { deskSlot, isInbox } from './model';
import './desk.css';

/* The chat-first desktop (tico-chat-first-t1.html, pass four; memory: chat-first layout, Dec 5). Four columns on the
   ground under the title bar:
   1. the dock of Tico's threads (Tico's own part, tico/threads);
   2. Tico's chat: the largest column and the one raised card. A wide page (Tasks, a call, Settings), a teammate's chat
      (`?chat=`) or a teammate's own page (`/team/<who>`) takes its place; Tico is parked then, its tile in the dock
      ringed grey, and the thread's tile, × or the dock's Main bring it back. The Inbox (`/inbox`) is a mode: its deck
      takes the place, the dock's Inbox lit, and Main or a thread leaves it;
   3. the Team column, the org chart the open thread lights (Team.tsx). With a teammate's chat in Tico's place it moves
      left of it, next to the dock;
   4. a strip of the company's pages. Each opens as a 400px panel left of the strip (Tasks wide, in Tico's place), and
      a page the address names opens there too.
   Under 1280 the Team column is faces alone and a panel lies over the chat instead of pushing it (desk.css). Nothing
   here is resized or folded by hand. Motion: a panel or a card arriving fades in from a short way right, the Team
   column slides to its new place (under 300ms, eased out, transform and opacity only); none with motion off. */

export interface DeskParts {
  /** the dock of Tico's threads */
  dock: ReactNode;
  /** the Team column (TeamColumn, with what the root reads for it) */
  team: ReactNode;
  /** the strip of pages (DeskStrip, with its counts) */
  strip: ReactNode;
  /** the list of every other conversation, the panel at /threads (the old menu's Threads tab) */
  threads?: ReactNode;
  /** whether the person may open a page ('tasks', 'company/finance', …): Company's and Library's pills */
  can?: (page: string) => boolean;
}

export interface DeskProps {
  arr: Arrangement;
  parts: DeskParts;
  tico: ReactNode;
  page: ReactNode;
  chat?: ReactNode;
  /** the chat address the chat in Tico's place is (`?chat=`), for the Team column's mark */
  chatKey?: string;
  widgets?: ReactNode;
  side?: ReactNode;
  panel?: ReactNode;
  trail?: readonly TrailPart[];
  titleBar?: ReactNode;
  onCloseChat?: () => void;
  onClosePanel?: () => void;
  /** the frame's fold, for `shell.fold` and the first run: Tico opened is Tico back in its place */
  holdFold: (fn: ((id: string, folded?: boolean) => void) | null) => void;
}

type Center = 'tico' | 'chat' | 'agent' | 'wide' | 'inbox';

const at = (path: string) => path.replace(/^\/next(?=\/|$)/, '') || '/';
const to = (path: string) => path as LinkProps['to'];
const EASE_OUT = 'cubic-bezier(.23,1,.32,1)';

export function Desk(p: DeskProps) {
  const navigate = useNavigate();
  const path = useLocation({ select: (l) => at(l.pathname) });
  const slot = deskSlot(path);
  // a wide page wins over a chat the address keeps (`/tasks/eng?chat=…`, opened from it): closing the page shows it again.
  // The Inbox is a mode: its deck stands in Tico's place, the dock's Inbox lit (not Tico's thread parked)
  const center: Center = p.arr === 'agent' ? 'agent' : p.arr === 'call' ? 'wide' : isInbox(path) ? 'inbox' : slot === 'wide' ? 'wide' : p.chat ? 'chat' : 'tico';
  const parked = center !== 'tico';
  // a teammate's chat or page in Tico's place: the Team column moves beside the dock
  const teamFirst = center === 'chat' || center === 'agent';
  const top = path.split('/')[1] ?? '';
  // the panel: a teammate's own page beside their chat; else the page the address names, unless it opens wide
  const threadsList = (path === '/threads' || path === '/threads/') && !!p.parts.threads;
  const panelBody = p.arr === 'agent' ? p.widgets : slot === 'panel' && center !== 'wide' ? (threadsList ? <ThreadsPanel list={p.parts.threads} /> : p.page) : null;

  const home = () => {
    if (!parked) return;
    if (center === 'agent' || center === 'wide' || center === 'inbox') void navigate({ to: '/' });
    else p.onCloseChat?.();
  };
  // a panel's ×: the chat beside it stays
  const closePanel = () => void navigate({ to: '/', search: (prev: Record<string, unknown>) => (typeof prev.chat === 'string' ? { chat: prev.chat } : {}) } as never);
  const desk: DeskControls = { parked, inbox: center === 'inbox', home, closePage: closePanel, chat: p.chatKey, onPage: center === 'agent', wide: center === 'wide' };

  // Cmd/Ctrl+J: to Tico's box, bringing Tico back first, with no motion (a key done many times a day snaps): the Team
  // column does not slide, and the card arriving finishes at once
  const snap = useRef(false);
  const onKey = useEffectEvent((e: KeyboardEvent) => {
    if (!(e.metaKey || e.ctrlKey) || e.altKey || e.key.toLowerCase() !== 'j') return;
    if (document.querySelector('.vw, [role="dialog"], [role="alertdialog"]')) return;
    e.preventDefault();
    snap.current = parked && teamFirst;
    home();
    requestAnimationFrame(() => {
      for (const el of document.querySelectorAll<HTMLElement>('.desk-tico, .desk-card')) for (const a of el.getAnimations?.() ?? []) a.finish();
      document.querySelector<HTMLElement>('.desk-tico textarea, .desk-tico [contenteditable="true"]')?.focus();
    });
  });
  useEffect(() => {
    const on = (e: KeyboardEvent) => onKey(e);
    document.addEventListener('keydown', on);
    return () => document.removeEventListener('keydown', on);
  }, []);
  const onFold = useEffectEvent((id: string, folded?: boolean) => {
    if (id === 'tico' && folded !== true) home();
  });
  const { holdFold } = p;
  useEffect(() => {
    holdFold((id, folded) => onFold(id, folded));
    return () => holdFold(null);
  }, [holdFold]);

  // html[data-layout] says sheets, as the sheets' frame does
  useLayoutEffect(() => {
    document.documentElement.dataset.layout = 'sheets';
  }, []);

  // The Team column moves beside the dock while a teammate's chat is in Tico's place: it slides there (FLIP).
  const teamRef = useRef<HTMLDivElement>(null);
  const teamX = useRef<number | null>(null);
  useLayoutEffect(() => {
    const el = teamRef.current;
    if (!el) return;
    const x = el.getBoundingClientRect().left;
    const was = teamX.current;
    teamX.current = x;
    const snapped = snap.current;
    snap.current = false;
    if (snapped || was == null || was === x || motionLevel() === 'off' || typeof el.animate !== 'function') return;
    el.animate([{ transform: `translateX(${was - x}px)` }, { transform: 'none' }], { duration: 220, easing: EASE_OUT });
  }, [teamFirst]);

  const sheet = (id: SheetControls['id'], close?: () => void, shut = false): SheetControls => ({
    id,
    state: shut ? 'fold' : 'open',
    peek: false,
    folded: false,
    canFold: false,
    toggleFold: () => {},
    close,
    tucked: [],
  });
  const centerNode = center === 'chat' ? p.chat : center === 'agent' || center === 'wide' || center === 'inbox' ? p.page : null;
  const section = top === 'company' || top === 'library' ? top : null;

  return (
    <CardsContext value={false}>
      <OpenSheetsContext value={parked ? '' : 'tico'}>
        <DeskContext value={desk}>
          <div className="app-tico shell-frame has-trail desk" data-arrangement={p.arr} data-center={center} data-panel={panelBody ? '' : undefined}>
            <header className="shell-title">
              {p.trail ? <Trail parts={p.trail} /> : <span />}
              {p.titleBar}
            </header>
            <div className="desk-row">
              <div className="desk-dock">{p.parts.dock}</div>
              <div className="desk-main">
                {/* Tico stays drawn while parked (its chat keeps its place), folded so its slow reads wait */}
                <div className="desk-tico" hidden={parked}>
                  <SheetContext value={sheet('tico', undefined, parked)}>{p.tico}</SheetContext>
                </div>
                {centerNode ? (
                  <div className="desk-card" key={center === 'chat' ? `chat:${p.chatKey ?? ''}` : center}>
                    {/* a wide page's × puts it away keeping the chat it was opened from; a chat's, Tico back */}
                    <SheetContext value={sheet(center === 'chat' || center === 'agent' ? 'chat' : 'page', center === 'wide' ? closePanel : home)}>{centerNode}</SheetContext>
                  </div>
                ) : null}
              </div>
              {p.arr === 'call' && p.side ? <div className="desk-side">{p.side}</div> : null}
              {(center === 'wide' || center === 'inbox') && p.panel ? (
                <div className="desk-record">
                  <SheetContext value={sheet('panel', p.onClosePanel)}>{p.panel}</SheetContext>
                </div>
              ) : null}
              <div className="desk-team-place" ref={teamRef} data-first={teamFirst || undefined}>
                {p.parts.team}
              </div>
              {panelBody ? (
                <div className="desk-panel" key={p.arr === 'agent' ? 'agent' : (section ?? top)}>
                  <SheetContext value={sheet('page', p.arr === 'agent' ? home : closePanel)}>
                    {section && <SectionPills section={section} can={p.parts.can} path={path} />}
                    {panelBody}
                  </SheetContext>
                </div>
              ) : null}
              {p.parts.strip}
            </div>
          </div>
        </DeskContext>
      </OpenSheetsContext>
    </CardsContext>
  );
}

/* ---------------------------------------------------------------- the strip of pages */

interface StripItem {
  id: string;
  label: string;
  icon: IconName;
  to: string;
  /** whether the open address is this page */
  on: (path: string) => boolean;
  count?: 'flow' | 'improve';
}
const under = (base: string) => (path: string) => path === base || path.startsWith(`${base}/`);
/* Tasks and Calendar; then the company's pages, in the old menu's order with Automations among them; then Threads (the
   old menu's Threads tab). Help sits at the foot. */
const STRIP: (StripItem | 'rule')[] = [
  { id: 'tasks', label: 'Tasks', icon: 'tasks', to: '/tasks', on: (p) => ['/tasks', '/needs-you', '/roadmap'].some((b) => under(b)(p)), count: 'flow' },
  { id: 'calendar', label: 'Calendar', icon: 'calendar', to: '/calendar', on: under('/calendar') },
  'rule',
  { id: 'company', label: 'Company', icon: 'company', to: '/company', on: (p) => under('/company')(p) && !under('/company/routines')(p) },
  { id: 'library', label: 'Library', icon: 'library', to: '/library', on: under('/library') },
  { id: 'alignment', label: 'Alignment', icon: 'updates', to: '/alignment', on: under('/alignment') },
  { id: 'improve', label: 'Improve', icon: 'spark', to: '/improve', on: under('/improve'), count: 'improve' },
  { id: 'rules', label: 'Rules', icon: 'rules', to: '/rules', on: under('/rules') },
  { id: 'company/routines', label: 'Automations', icon: 'refresh', to: '/company/routines', on: under('/company/routines') },
  { id: 'permissions', label: 'Permissions', icon: 'lock', to: '/permissions', on: under('/permissions') },
  { id: 'limits', label: 'Limits', icon: 'sliders', to: '/limits', on: under('/limits') },
  'rule',
  { id: 'threads', label: 'Threads', icon: 'threads', to: '/threads', on: under('/threads') },
];

export interface DeskStripProps {
  can?: (page: string) => boolean;
  counts?: { flow?: number; improve?: number; support?: number };
  onHelp?: () => void;
}

/** The desk's fourth column: the company's pages as icons, Help at the foot. The open page's icon again puts it away. */
export function DeskStrip({ can = () => true, counts: c = {}, onHelp }: DeskStripProps) {
  const path = useLocation({ select: (l) => at(l.pathname) });
  const desk = useDesk();
  const items = STRIP.filter((r) => r === 'rule' || can(r.id));
  return (
    <nav className="desk-strip" aria-label="Main">
      {items.map((r, i) => {
        if (r === 'rule') return <hr key={`rule-${i}`} className="desk-rule" />;
        const on = r.on(path);
        const n = r.count ? c[r.count] : undefined;
        return (
          <Link
            key={r.id}
            className={on ? 'desk-page is-on' : 'desk-page'}
            to={to(r.to)}
            aria-label={n ? `${r.label}, ${n}` : r.label}
            aria-current={on ? 'page' : undefined}
            title={r.label}
            onClick={(e) => {
              if (!on || !desk || e.metaKey || e.ctrlKey || e.shiftKey) return;
              e.preventDefault();
              desk.closePage();
            }}
          >
            <Icon name={r.icon} />
            {n ? <span className={r.count === 'flow' ? 'desk-n' : 'desk-n is-quiet'}>{n > 99 ? '99+' : n}</span> : null}
          </Link>
        );
      })}
      <span className="grow" />
      {onHelp && (
        <button type="button" className="desk-page" aria-label={c.support ? `Tico support, ${c.support} unread` : 'Tico support'} title="Help" onClick={onHelp}>
          <Icon name="help" />
          {c.support ? <span className="desk-n is-quiet">{c.support}</span> : null}
        </button>
      )}
    </nav>
  );
}

/* ---------------------------------------------------------------- the panel's parts */

/** Company's and Library's own pages as pills over the panel (the old menu's rows under each). */
function SectionPills({ section, can = () => true, path }: { section: 'company' | 'library'; can?: (page: string) => boolean; path: string }) {
  const kids = (KIDS[section] ?? []).filter((k) => can(`${section}/${k.toLowerCase()}`)).map((k) => ({ label: k, to: `/${section}/${k.toLowerCase()}` }));
  const all = section === 'company' ? [{ label: 'Company', to: '/company' }, ...kids] : kids;
  const onOf = (t: string) => (t === '/company' ? path === '/company' || path === '/company/' : under(t)(path));
  return (
    <nav className="page-tabs pk-tabs desk-kids" aria-label={section === 'company' ? 'Company pages' : 'Library pages'}>
      <div className="docs">
        {all.map((k) => (
          <Link key={k.to} className={onOf(k.to) ? 'doc-tab is-on' : 'doc-tab'} to={to(k.to)} aria-current={onOf(k.to) ? 'page' : undefined}>
            <span data-t={k.label}>{k.label}</span>
          </Link>
        ))}
      </div>
    </nav>
  );
}

/** /threads on the desk: every other conversation, the old menu's Threads tab, as a page. */
function ThreadsPanel({ list }: { list: ReactNode }) {
  const { close } = useSheet();
  return (
    <main className="pane page desk-threads" aria-label="Threads">
      <header className="page-head pk-head">
        <h1>Threads</h1>
        <span className="grow" />
        {close && <IconButton icon="close" label="Close" quiet onClick={close} />}
      </header>
      <div className="desk-threads-list">{list}</div>
    </main>
  );
}
