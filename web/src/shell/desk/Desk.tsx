import { Link, useLocation, useNavigate, useRouter, type LinkProps } from '@tanstack/react-router';
import { useEffect, useEffectEvent, useLayoutEffect, useState, type ReactNode } from 'react';
import { CardsContext } from '@/kit/Popover';
import { Icon, type IconName } from '@/kit/Icon';
import { usePref } from '@/prefs';
import type { Arrangement } from '@/shell/layout';
import { KIDS } from '@/shell/Menu';
import { OpenSheetsContext, SheetContext, type SheetControls } from '@/shell/Sheet';
import { Trail, type TrailPart } from '@/shell/Trail';
import { DeskContext, useDesk, type DeskControls } from './context';
import { isInbox, railPage, teammateOf } from './model';
import './desk.css';

/* The desktop: Dock | Tico | one Workspace | the rail, on the ground under the title bar.
   1. the dock of Tico's threads (Tico's own part, tico/threads), its Inbox lit while the Inbox is in the Workspace;
   2. Tico's chat, always open, except while the Workspace is maximized (⤢, kept per rail page; ⤡ restores) or on a
      teammate's view;
   3. the Workspace: Team at `/`, else the page the address names (a rail page, the Inbox, Tasks, a call, Settings, a
      thread). A rail icon opens its page here; its icon again, or ×, brings Team back. A teammate's view
      (`/team/<who>`) takes both middle columns: your chat with them, their page beside it, × or Esc back;
   4. the rail of the company's pages, Team first, Help at the foot.
   Under 1280 the Workspace lies over Tico while it holds a page (desk.css); Tico brought back (its fold, Cmd+J, a
   restore) comes in front of it until the person goes back to the page or opens another. */

export interface DeskParts {
  /** the dock of Tico's threads */
  dock: ReactNode;
  /** the Team page (TeamColumn, with what the root reads for it): the Workspace's at `/` */
  team: ReactNode;
  /** the rail of pages (DeskStrip, with its counts) */
  strip: ReactNode;
  /** whether the person may open a page ('tasks', 'company/finance', …): Company's and Library's pills */
  can?: (page: string) => boolean;
}

export interface DeskProps {
  arr: Arrangement;
  parts: DeskParts;
  tico: ReactNode;
  page: ReactNode;
  chat?: ReactNode;
  /** the chat address the address keeps (`?chat=`): a support or team thread opens in the Workspace */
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

/** What stands left of the rail: Tico and the Workspace, or a teammate's view across both. */
export type Center = 'tico' | 'teammate';

/** `tico-next:desk.max.v1`: the rail pages whose Workspace the person maximized. */
const MAX_PREF = 'desk.max.v1';

const at = (path: string) => path.replace(/^\/next(?=\/|$)/, '') || '/';
const to = (path: string) => path as LinkProps['to'];
const blocked = () => !!document.querySelector('.vw, [role="dialog"], [role="alertdialog"], [data-state="open"][role="menu"]');
/** Under this width a Workspace holding a page lies over Tico (desk.css). */
const NARROW = '(max-width: 1280px)';
const narrow = () => typeof window.matchMedia === 'function' && window.matchMedia(NARROW).matches;

export function Desk(p: DeskProps) {
  const navigate = useNavigate();
  const router = useRouter();
  const path = useLocation({ select: (l) => at(l.pathname) });
  const href = useLocation({ select: (l) => l.href });
  // a page opened from a chat (`via=thread`, lib besideThread) names the chat it came from
  const via = useLocation({ select: (l) => (l.search as Record<string, unknown>).via === 'thread' });
  const top = railPage(path);
  const center: Center = p.arr === 'agent' ? 'teammate' : 'tico';
  // a teammate's chat in the address is their view now: `?chat=agent:…` and the like go to `/team/<who>`
  const mateChat = useLocation({ select: (l) => {
    const c = (l.search as Record<string, unknown>).chat;
    return typeof c === 'string' ? teammateOf(c) : null;
  } });
  useEffect(() => {
    if (mateChat) void navigate({ to: to(mateChat), replace: true });
  }, [mateChat, navigate]);
  // a support or team thread opens in the Workspace; a teammate's chat (a call's with its agents too) never stands there,
  // nor does the chat a page was opened from (`via=thread`): the page it opened is what the Workspace shows, the chat
  // a step back
  const thread = p.chatKey && !teammateOf(p.chatKey) && !(via && top !== '') ? p.chat : null;
  const [maxed, setMaxed] = usePref<string[]>(MAX_PREF, []);
  const home = top === '' && !thread;
  const maximized = center === 'tico' && !home && maxed.includes(top);
  const parked = center === 'teammate' || maximized;

  const toTeam = () => void navigate({ to: '/' });
  // where a teammate's view goes back to: the last address that was not one (its own tabs are steps within it), else Team
  const [away, setAway] = useState('/');
  if (center !== 'teammate' && away !== href) setAway(href);
  const leaveMate = () => void navigate({ href: away });
  // Tico in front of the Workspace's page, under 1280 where the page lies over it: until another page opens
  const [front, setFront] = useState<string | null>(null);
  const ticoFront = front === path && !home && center === 'tico';
  const toggleMax = () => setMaxed(maximized ? maxed.filter((x) => x !== top) : [...maxed.filter((x) => x !== top), top]);
  const showTico = () => {
    if (center === 'teammate') return leaveMate();
    if (maximized) toggleMax();
    if (narrow()) setFront(path);
  };
  const max = { on: maximized, toggle: () => (maximized ? showTico() : toggleMax()) };
  // a page opened from a chat closes back to that chat
  const toChat = () => (router.history.canGoBack() ? router.history.back() : void navigate({ href: `/?chat=${encodeURIComponent(p.chatKey ?? '')}` }));
  const closePage = thread ? () => p.onCloseChat?.() : via && p.chatKey ? toChat : toTeam;
  const desk: DeskControls = { parked, inbox: isInbox(path), home: showTico, closePage };

  // Cmd/Ctrl+J: to Tico's box, bringing Tico back first. Esc leaves a teammate's view.
  const onKey = useEffectEvent((e: KeyboardEvent) => {
    if (e.key === 'Escape' && center === 'teammate' && !e.defaultPrevented && !blocked()) {
      e.preventDefault();
      leaveMate();
      return;
    }
    if (!(e.metaKey || e.ctrlKey) || e.altKey || e.key.toLowerCase() !== 'j' || blocked()) return;
    e.preventDefault();
    showTico();
    requestAnimationFrame(() => document.querySelector<HTMLElement>('.desk-tico textarea, .desk-tico [contenteditable="true"]')?.focus());
  });
  useEffect(() => {
    const on = (e: KeyboardEvent) => onKey(e);
    document.addEventListener('keydown', on);
    return () => document.removeEventListener('keydown', on);
  }, []);
  const onFold = useEffectEvent((id: string, folded?: boolean) => {
    if (id === 'tico' && folded !== true) showTico();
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

  const sheet = (id: SheetControls['id'], close?: () => void, shut = false, extra?: Partial<SheetControls>): SheetControls => ({
    id,
    state: shut ? 'fold' : 'open',
    peek: false,
    folded: false,
    canFold: false,
    toggleFold: () => {},
    close,
    tucked: [],
    ...extra,
  });
  const section = top === 'company' || top === 'library' ? top : null;

  return (
    <CardsContext value={false}>
      <OpenSheetsContext value={parked ? '' : 'tico'}>
        <DeskContext value={desk}>
          <div className="app-tico shell-frame has-trail desk" data-arrangement={p.arr} data-center={center} data-home={home || undefined} data-max={maximized || undefined} data-front={ticoFront ? 'tico' : undefined}>
            <header className="shell-title">
              {p.trail ? <Trail parts={p.trail} /> : <span />}
              {p.titleBar}
            </header>
            <div className="desk-row">
              <div className="desk-dock">{p.parts.dock}</div>
              {/* Tico stays drawn while hidden (its chat keeps its place), folded so its slow reads wait */}
              <div className="desk-tico" hidden={parked}>
                <SheetContext value={sheet('tico', undefined, parked)}>{p.tico}</SheetContext>
              </div>
              {center === 'teammate' ? (
                <div className="desk-ws desk-mateview">
                  <div className="desk-matechat">
                    <SheetContext value={sheet('chat')}>{p.page}</SheetContext>
                  </div>
                  {p.widgets ? (
                    <div className="desk-matepage">
                      <SheetContext value={sheet('page', leaveMate)}>{p.widgets}</SheetContext>
                    </div>
                  ) : null}
                </div>
              ) : (
                <div
                  className="desk-ws"
                  key={thread ? `chat:${p.chatKey ?? ''}` : home ? 'team' : (section ?? top)}
                  onPointerDownCapture={ticoFront ? () => setFront(null) : undefined}
                >
                  {thread ? (
                    <SheetContext value={sheet('chat', closePage)}>{thread}</SheetContext>
                  ) : home ? (
                    <SheetContext value={sheet('page')}>{p.parts.team}</SheetContext>
                  ) : (
                    <>
                      <div className="desk-wspage">
                        <SheetContext value={sheet('page', closePage, false, { maximize: max })}>
                          {section && <SectionPills section={section} can={p.parts.can} path={path} />}
                          {p.page}
                        </SheetContext>
                      </div>
                      {p.arr === 'call' && p.side ? <div className="desk-side">{p.side}</div> : null}
                      {p.panel ? (
                        <div className="desk-record">
                          <SheetContext value={sheet('panel', p.onClosePanel)}>{p.panel}</SheetContext>
                        </div>
                      ) : null}
                    </>
                  )}
                </div>
              )}
              {p.parts.strip}
            </div>
          </div>
        </DeskContext>
      </OpenSheetsContext>
    </CardsContext>
  );
}

interface StripItem {
  id: string;
  label: string;
  icon: IconName;
  to: string;
  /** whether the open address is this page */
  on: (path: string) => boolean;
  count?: 'improve';
}
const under = (base: string) => (path: string) => path === base || path.startsWith(`${base}/`);
/* Team (the Workspace's own at `/`), Tasks and Calendar; then the company's pages, in the old menu's order with
   Automations among them. Help sits at the foot. */
const STRIP: (StripItem | 'rule')[] = [
  { id: 'team', label: 'Team', icon: 'people', to: '/', on: (p) => p === '/' || under('/team')(p) },
  { id: 'tasks', label: 'Tasks', icon: 'tasks', to: '/tasks', on: (p) => ['/tasks', '/roadmap', '/tags'].some((b) => under(b)(p)) },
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
];

export interface DeskStripProps {
  can?: (page: string) => boolean;
  counts?: { improve?: number; support?: number };
  onHelp?: () => void;
}

/** The desk's rail: the company's pages as icons, Help at the foot. The open page's icon again puts it away (Team). */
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
              if (!on || !desk || r.to === '/' || e.metaKey || e.ctrlKey || e.shiftKey) return;
              e.preventDefault();
              desk.closePage();
            }}
          >
            <Icon name={r.icon} />
            {n ? <span className="desk-n is-quiet">{n > 99 ? '99+' : n}</span> : null}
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
