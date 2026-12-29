import { Link, useLocation, useNavigate, useRouter, type LinkProps } from '@tanstack/react-router';
import { useCallback, useEffect, useEffectEvent, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { CardsContext } from '@/kit/Popover';
import { Icon } from '@/kit/Icon';
import { IconButton } from '@/kit/IconButton';
import { hasOpenModal, OPEN_MODAL_SELECTOR } from '@/lib/keyboard';
import type { Arrangement } from '@/shell/layout';
import type { PhoneSplit } from '@/shell/phone';
import { OpenSheetsContext, SheetContext, StripSlotContext, type SheetControls } from '@/shell/Sheet';
import { TitleTrail } from '@/shell/TitleBar';
import { Trail, type TrailPart } from '@/shell/Trail';
import { DeskContext, type DeskControls } from './context';
import { useDrawnPath } from './drawn';
import { isInbox, railPage, sectionOf, sectionPageOf, teammateOf } from './model';
import { noteTeammate } from './Team';
import './desk.css';

/* The desktop: one rail and one stage, on the ground under the title bar.
   1. the rail: the Inbox, the Assistant with its threads under it (Tico's own part, tico/threads), then Tasks and
      Company, then Team as the org chart or the teammates you were last with (it folds), Help at the foot;
   2. the stage, the whole width beside it: the Assistant (Tico's chat) at `/`, a support or team thread there with its
      ×, else the page the address names (the Inbox, Tasks, a Company page under Company's strip, Team, a call,
      Settings). A teammate's view (`/team/<who>`, from the rail's Team) is a modal over the stage it was opened from:
      your chat with them and their page beside it; ×, Esc or a press on the scrim go back. */

export interface DeskParts {
  /** the rail's upper half: the Inbox and the Assistant with its threads (tico TicoDock) */
  dock: ReactNode;
  /** the rail's lower half: Tasks, the sections, the Team section and Help, with its counts (DeskRail) */
  rail: ReactNode;
  /** the open section's strip of pages over each of them (SectionStrip, with its counts) */
  strip: ReactNode;
  /** the org chart (TeamColumn, with what the root reads for it): behind a teammate opened from the Team page */
  team: ReactNode;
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
  split?: PhoneSplit;
  trail?: readonly TrailPart[];
  titleBar?: ReactNode;
  onCloseChat?: () => void;
  onClosePanel?: () => void;
  /** the frame's fold, for `shell.fold` and the first run: Tico opened is Tico back in its place */
  holdFold: (fn: ((id: string, folded?: boolean) => void) | null) => void;
}

/** What the stage holds: the Assistant or a page, or a teammate's view over it. */
export type Center = 'tico' | 'teammate';

const at = (path: string) => path.replace(/^\/next(?=\/|$)/, '') || '/';
const to = (path: string) => path as LinkProps['to'];
// a layer (`.ly`) is a page's own place, as the teammate's view is: only something over it holds the keys
const DESK_BLOCKED = `${OPEN_MODAL_SELECTOR}, [data-state="open"][role="menu"]`;
const blocked = () => hasOpenModal(null, DESK_BLOCKED);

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
  // a support or team thread opens in the stage; a teammate's chat (a call's with its agents too) never stands there,
  // nor does the chat a page was opened from (`via=thread`): the page it opened is what the stage shows, the chat a
  // step back
  const thread = p.chatKey && !teammateOf(p.chatKey) && !(via && top !== '') ? p.chat : null;

  // where a teammate's view goes back to: the last address that was not one (its own tabs are steps within it), else
  // the Assistant
  const [away, setAway] = useState('/');
  if (center !== 'teammate' && away !== href) setAway(href);
  // a teammate opened rises to the top of the rail's Recent list
  useEffect(() => {
    if (center === 'teammate') noteTeammate(path);
  }, [center, path]);
  const leaveMate = () => void navigate({ href: away });
  // behind a teammate's view: Team when it was opened from there, else the Assistant
  const behindTeam = center === 'teammate' && railPage(at(away.split('?')[0] ?? '')) === 'team';
  // Team is drawn anew behind it: its list stands where the page's was left
  const teamAt = useRef(0);
  const teamPage = useCallback((el: HTMLElement | null) => {
    if (el) teamAt.current = 0;
  }, []);
  const teamBehind = useCallback((el: HTMLElement | null) => {
    const list = el?.querySelector('.desk-org');
    if (list) list.scrollTop = teamAt.current;
  }, []);
  const assistant = center === 'tico' ? top === '' && !thread : !behindTeam;
  const toAssistant = () => void navigate({ to: '/' });
  // a page opened from a chat closes back to that chat
  const toChat = () => (router.history.canGoBack() ? router.history.back() : void navigate({ href: `/?chat=${encodeURIComponent(p.chatKey ?? '')}` }));
  const desk: DeskControls = { parked: center === 'teammate' || !assistant, inbox: isInbox(path), home: toAssistant };

  // Cmd/Ctrl+J: to the Assistant's box. Esc leaves a teammate's view.
  const onKey = useEffectEvent((e: KeyboardEvent) => {
    if (e.key === 'Escape' && center === 'teammate' && !e.defaultPrevented && !blocked()) {
      e.preventDefault();
      leaveMate();
      return;
    }
    if (!(e.metaKey || e.ctrlKey) || e.altKey || e.key.toLowerCase() !== 'j' || blocked()) return;
    e.preventDefault();
    void navigate({ to: '/' }).then(() =>
      requestAnimationFrame(() => document.querySelector<HTMLElement>('.desk-tico textarea, .desk-tico [contenteditable="true"]')?.focus()),
    );
  });
  useEffect(() => {
    const on = (e: KeyboardEvent) => onKey(e);
    document.addEventListener('keydown', on);
    return () => document.removeEventListener('keydown', on);
  }, []);
  const onFold = useEffectEvent((id: string, folded?: boolean) => {
    if (id === 'tico' && folded !== true && !assistant) toAssistant();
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
  const mate = center === 'teammate';
  // the view takes the focus as it opens (what opened it goes inert under it), unless something in it has it already,
  // and gives it back as it closes: to that same link, or the one like it if the list was drawn again
  const modal = useRef<HTMLDivElement>(null);
  const opener = useRef<HTMLElement | null>(null);
  useLayoutEffect(() => {
    if (!mate || modal.current?.contains(document.activeElement)) return;
    opener.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    modal.current?.focus({ preventScroll: true });
  }, [mate]);
  useEffect(() => {
    if (!mate) return;
    return () => {
      const el = opener.current;
      if (!el || (document.activeElement && document.activeElement !== document.body)) return;
      opener.current = null;
      const link = el.getAttribute('href');
      const back = el.isConnected ? el : link && document.querySelector<HTMLElement>(`.desk-row a[href="${CSS.escape(link)}"]`);
      if (back && !back.closest('[inert]')) back.focus({ preventScroll: true });
    };
  }, [mate]);
  // the strip and the stage's own box go with the page drawn: the old page keeps its place until the new one is there
  const drawn = useDrawnPath();
  const section = sectionOf(drawn)?.id;
  const openLabel = sectionPageOf(drawn)?.label;
  const [stripHost, setStripHost] = useState<HTMLElement | null>(null);
  const stripSlot = useMemo(() => ({ host: stripHost, openLabel, setHost: setStripHost }), [stripHost, openLabel]);

  return (
    <CardsContext value={false}>
      <OpenSheetsContext value={assistant ? 'tico' : ''}>
        <DeskContext value={desk}>
          <div className="app-tico shell-frame has-trail desk" data-arrangement={p.arr} data-center={center} data-home={assistant || undefined}>
            {/* the companies, search, then the trail and you (TitleBar); with no title bar, the trail alone */}
            <header className="shell-title">
              {p.titleBar ? <TitleTrail value={p.trail ? <Trail parts={p.trail} /> : null}>{p.titleBar}</TitleTrail> : p.trail ? <Trail parts={p.trail} /> : <span />}
            </header>
            <div className="desk-row">
              <nav className="desk-rail" aria-label="Main" inert={mate || undefined}>
                <Link to="/fleet" className={top === 'fleet' ? 'desk-mode is-on' : 'desk-mode'} data-target="nav:fleet">
                  <Icon name="fleet" />
                  <span className="desk-mode-l">Home</span>
                </Link>
                {p.parts.dock}
                {p.parts.rail}
              </nav>
              {/* Tico stays drawn while hidden (its chat keeps its place), folded so its slow reads wait */}
              <div className="desk-tico" hidden={!assistant} inert={mate || undefined} data-target="sheet:tico">
                <SheetContext value={sheet('tico', undefined, !assistant)}>{p.tico}</SheetContext>
              </div>
              {mate ? (
                behindTeam ? (
                  <div className="desk-ws" inert ref={teamBehind}>
                    <SheetContext value={sheet('page')}>{p.parts.team}</SheetContext>
                  </div>
                ) : null
              ) : assistant ? null : (
                <div className="desk-ws" key={thread ? `chat:${p.chatKey ?? ''}` : section ? `section:${section}` : railPage(drawn)}>
                  {thread ? (
                    <SheetContext value={sheet('chat', () => p.onCloseChat?.())}>{thread}</SheetContext>
                  ) : (
                    <>
                      <div
                        ref={top === 'team' ? teamPage : undefined}
                        className="desk-wspage"
                        data-target="sheet:page"
                        onScrollCapture={(e) => {
                          if (top === 'team' && e.target instanceof Element && e.target.matches('.desk-org')) teamAt.current = e.target.scrollTop;
                        }}
                      >
                        <SheetContext value={sheet('page', via && p.chatKey ? toChat : undefined)}>
                          <StripSlotContext value={stripSlot}>
                            {section && p.parts.strip}
                            {p.page}
                          </StripSlotContext>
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
              {mate ? (
                <>
                  <div className="desk-scrim" aria-hidden="true" onClick={leaveMate} />
                  <div ref={modal} tabIndex={-1} className="ly desk-modal" role="dialog" aria-modal="true" aria-label="Teammate" data-split={p.split ? '' : undefined}>
                    {p.split && (
                      <header className="desk-modal-head">
                        <div className="desk-modal-who">
                          {p.split.face}
                          <b className="desk-modal-name">{p.split.name}</b>
                        </div>
                        <div className="desk-modal-acts">
                          {p.widgets && (
                            <div className="desk-mate-seg" role="tablist" aria-label="Sidebar view">
                              <button
                                type="button"
                                role="tab"
                                className={!p.split.settings ? 'desk-mate-tab is-on' : 'desk-mate-tab'}
                                aria-label="Details"
                                title="Details"
                                aria-selected={!p.split.settings}
                                onClick={p.split.onDetails}
                              >
                                <Icon name="panel" />
                              </button>
                              <button
                                type="button"
                                role="tab"
                                className={p.split.settings ? 'desk-mate-tab is-on' : 'desk-mate-tab'}
                                aria-label="Settings"
                                title="Settings"
                                aria-selected={p.split.settings}
                                onClick={p.split.onSettings}
                              >
                                <Icon name="gear" />
                              </button>
                            </div>
                          )}
                          <IconButton icon="close" label="Close" size="sm" quiet onClick={leaveMate} />
                        </div>
                      </header>
                    )}
                    <div className="desk-modal-body">
                      <div className="desk-matechat">
                        <SheetContext value={sheet('chat')}>{p.page}</SheetContext>
                      </div>
                      {p.widgets ? (
                        <div className="desk-matepage">
                          <SheetContext value={sheet('page', p.split ? undefined : leaveMate)}>{p.widgets}</SheetContext>
                        </div>
                      ) : null}
                    </div>
                  </div>
                </>
              ) : null}
            </div>
          </div>
        </DeskContext>
      </OpenSheetsContext>
    </CardsContext>
  );
}
