import { useInfiniteQuery, useQuery, type QueryClient } from '@tanstack/react-query';
import { CatchBoundary, Outlet, createRootRouteWithContext, useLocation, useMatch, useRouter, useRouterState } from '@tanstack/react-router';
import { Suspense, useEffect, useEffectEvent, useMemo, useRef, useState, type ReactNode } from 'react';
import { createPortal } from 'react-dom';
import { ActionsRoot, run } from '@/actions';
import { reportCallToDesktop, useCallWindow } from '@/desktop';
import { AppActSheet, StatusDots, ticoRoomQuery } from '@/conversation';
import {
  configQuery,
  forgetView,
  meQuery,
  useMyId,
  modulesOff,
  noteView,
  pageKey,
  pageOwnersQuery,
  pageShown,
  recordVisit,
  setRecentHere,
  supportOn,
  useSupportOn,
  useCompanyName,
  faultedPage,
  useFaultedPage,
  useOpenTask,
  useActor,
  useDirectory,
  useDirectoryFault,
  useDirectoryShape,
  useIdentities,
  useHeldCount,
  useInitialReleaseRefresh,
  useWorking,
  type Actor,
} from '@/data';
import { callQuery, isCallActive, ringingQuery, useCall, useDeviceZone } from '@/features/calls/routing';
import { useFileOpen } from '@/features/library/routing';
import { PlanLock, UpdateNotice } from '@/features/notices/exports';
import { StartScreen, useSetupOwed, useStartGate } from '@/features/start/routing';
import { SUPPORT_CHAT, setSupportOpen, supportUnreadQuery, useSupportOpen } from '@/features/support/routing';
import { TaskModal } from '@/features/task/exports';
import { flowCountQuery, flowQuery, pipelinesQuery, useFlowCountRefresh, useFlowListLive } from '@/features/tasks/routing';
import { teammateAccessQuery, validateTeamSearch, whoHref } from '@/features/team/routing';
import { ChatSheet, MessagePick } from '@/features/threads/exports';
import { isDm, othersOf, threadListQuery, threadQuery } from '@/features/threads/routing';
import { countText, inboxCountQuery } from '@/features/inbox/routing';
import { Avatar, Faces } from '@/kit/Avatar';
import { Button } from '@/kit/Button';
import { Icon } from '@/kit/Icon';
import { Dialog } from '@/kit/Dialog';
import { MenuItem } from '@/kit/Menu';
import { OfflineBar, useOfflineSlot } from '@/kit/OfflineBar';
import { useCards } from '@/kit/Popover';
import { Toasts, toast } from '@/kit/Toast';
import { lazyRetry } from '@/kit/lazyRetry';
import { readAgainFailed, startLive, useLiveStatus } from '@/live';
import { useMotionRoot } from '@/motion';
import { List, PanelHost, usePagePanelOpen } from '@/pagekinds';
import { useShownThread, useTheme } from '@/prefs';
import { openSearch } from '@/search';
import {
  DeskRail,
  SectionStrip,
  Frame,
  MateLive,
  MateRecent,
  RailTeam,
  TeamColumn,
  Menu,
  Sheet,
  SheetHead,
  arrangementFor,
  desktop,
  foldSheet,
  fromPage,
  pageAt,
  useBarFold,
  useSheet,
  type AgentBar,
  type PageAt,
  isCallWindow,
  isTeammate,
  reportToDesktop,
  useCompanies,
  useSheetOpen,
  useTabTitle,
  watchCallWindow,
  type Company,
  type MenuMate,
  type MenuNode,
  type MenuTeam,
  orgTree,
  TitleBar,
  TrailWaits,
  trailOf,
  trailWaits,
  type OrgNode,
  type TrailPart,
} from '@/shell';
import { useLeaving } from '@/shell/desk/drawn';
import { noteTeammate } from '@/shell/desk/Team';
import { closedPanel } from '@/shell/panelSearch';
import { usePhoneCards } from '@/shell/phone';
import { PageIntro, TicoDock, TicoSheet, useThreadPings, useTicoPower } from '@/tico';
import { LiveBar } from '@/conversation/voice/LiveVoice';
import { Dot, dot } from '@/tico/dot';
import { pageName, usePageName } from '@/tico/pageName';
import { chatAddress, closeTask, decodePart, hasOpenModal, isComposing, notePlace, OPEN_MODAL_SELECTOR, openOf, pageSearch, watchKeyboard } from '@/lib';

export interface RouterContext {
  queryClient: QueryClient;
}

/** What the shell keeps in every page's address: the second chat, an open side panel (the page reads `panel`),
    `via=thread` when the page was opened from that chat (its head draws ✕, lib besideThread), a team the menu shows
    (`team`, where old team links land) and Add teammate's step (`add`, onto that team). */
export interface RootSearch {
  chat?: string;
  panel?: string;
  via?: 'thread';
  team?: string;
  add?: AddStep;
}
type AddStep = NonNullable<ReturnType<typeof validateTeamSearch>['add']>;
const word = (v: unknown) => (typeof v === 'string' && v ? v : undefined);
const watchOf = (v: unknown) => (typeof v === 'number' && Number.isFinite(v) ? String(v) : word(v));

export const Route = createRootRouteWithContext<RouterContext>()({
  component: Root,
  // Each page's own keys pass through untouched: a child route's search is the address's, plus what it validates.
  validateSearch: (s: Record<string, unknown>): RootSearch => {
    const out: RootSearch = {};
    const chat = word(s.chat);
    const panel = word(s.panel);
    if (chat) out.chat = chat;
    if (panel) out.panel = panel;
    if (s.via === 'thread') out.via = 'thread';
    const team = word(s.team);
    const { add } = validateTeamSearch(s);
    if (team) out.team = team;
    if (add) out.add = add;
    return out;
  },
  notFoundComponent: () => <NotFound />,
});

/** The router's not-found page: an address that names nothing is no recent view. */
function NotFound() {
  const path = useLocation({ select: (l) => l.pathname });
  useEffect(() => forgetView(pageKey(path)), [path]);
  return <List title="Not found" path={path} state="empty" empty={{ title: "There's nothing at this address" }} sections={null} />;
}

/* An open task's chat comes with the task's own code: the first load carries the shell only. So does every part the
   root mounts over a page: each loads the first time it has something to show (Later), never before the first paint. */
const CallBar = lazyRetry(() => import('@/features/calls/pages').then((m) => ({ default: m.CallBar })));
const CallSide = lazyRetry(() => import('@/features/calls/pages').then((m) => ({ default: m.CallSide })));
const RingCard = lazyRetry(() => import('@/features/calls/pages').then((m) => ({ default: m.RingCard })));
const FileViewerHost = lazyRetry(() => import('@/features/library/exports').then((m) => ({ default: m.FileViewerHost })));
const SupportChat = lazyRetry(() => import('@/features/support/exports').then((m) => ({ default: m.SupportChat })));
const TeammateChat = lazyRetry(() => import('@/features/team/exports').then((m) => ({ default: m.TeammateChat })));
const AddTeammate = lazyRetry(() => import('@/features/team/exports').then((m) => ({ default: m.AddTeammate })));
const TeamAccess = lazyRetry(() => import('@/features/team/exports').then((m) => ({ default: m.TeamAccess })));
const StartCall = lazyRetry(() => import('@/features/calls/pages').then((m) => ({ default: m.StartCall })));

function OverlayFailed({ reset }: { reset: () => void }) {
  useEffect(() => {
    toast({
      text: 'Could not load this view. Reload or try again.',
      kind: 'failed',
      action: { label: 'Retry', run: reset },
    });
  }, [reset]);
  return null;
}

/** Mounted from the first time `on` holds, and kept after: its code loads only once it is needed, and what it shows
    can still close in its own way (a dialog's last step stays drawn while it closes). A chunk failure stays inside
    this boundary so it never tears down the shell or drops a live call. */
export function Later({ on, children }: { on: boolean; children: ReactNode }) {
  const [state, setState] = useState({ seen: on, wasOn: on, epoch: 0 });
  if (on !== state.wasOn) {
    setState({
      seen: state.seen || on,
      wasOn: on,
      epoch: on ? state.epoch + 1 : state.epoch,
    });
  }
  return state.seen ? (
    <CatchBoundary getResetKey={() => state.epoch} errorComponent={OverlayFailed}>
      <Suspense fallback={null}>{children}</Suspense>
    </CatchBoundary>
  ) : null;
}

function SafeSuspense({ resetKey, children }: { resetKey: string | number; children: ReactNode }) {
  return (
    <CatchBoundary getResetKey={() => resetKey} errorComponent={OverlayFailed}>
      <Suspense fallback={null}>{children}</Suspense>
    </CatchBoundary>
  );
}

/** A task that fails to draw (its code did not load, say) fails alone: the page under it stays, and Close takes the
    task off the address. Another task opening tries again. */
function TaskCatch({ children }: { children: ReactNode }) {
  const task = useLocation({ select: (l) => openOf(l.search as Record<string, unknown>)?.task });
  return (
    <CatchBoundary getResetKey={() => task} errorComponent={TaskFailed}>
      {children}
    </CatchBoundary>
  );
}

function TaskFailed() {
  const router = useRouter();
  const open = useLocation({ select: (l) => !!openOf(l.search as Record<string, unknown>) });
  const close = () => closeTask(router);
  return <Dialog open={open} onOpenChange={(o) => !o && close()} title="This task did not load" actions={<Button onClick={close}>Close</Button>} />;
}

const dotEl = () => dot.el();
const closeChat = () => void run('shell.closeChat', {}, { via: 'click' });
const bare = (id: string) => id.slice(id.indexOf(':') + 1);
const searchLoadFailed = () =>
  toast({
    text: 'Could not load Search. Reload or try again.',
    kind: 'failed',
    action: { label: 'Reload', run: () => location.reload() },
  });

/* Before the app: sign in, a refusal, a boot failure. The start feature decides; the app opens once it says so. */
function Root() {
  useMotionRoot();
  useTheme();
  const gate = useStartGate();
  const me = useQuery(meQuery);
  useFlowCountRefresh(!gate.screen && me.isSuccess);
  const callWindow = useLocation({ select: (l) => isCallWindow(l.pathname, l.searchStr) });
  useDesktopReports(gate.screen === 'signin' || gate.screen === 'signed-out', callWindow);
  if (gate.screen) return <StartScreen screen={gate.screen} error={gate.error} retry={gate.retry} busy={gate.busy} />;
  return callWindow ? <CallWindow /> : <App />;
}

/* The desktop app's small call window (/call/<id>?window=1): the call page alone, with no Tico, menu or call bar. */
function CallWindow() {
  return (
    <>
      <div className="shell-callwin">
        <Outlet />
      </div>
      <ActionsRoot dot={dotEl} fold={foldSheet} onSearchLoadError={searchLoadFailed} />
      <Toasts />
    </>
  );
}

/* In the desktop app: who is signed in here, this company's Inbox count for the Dock badge, its files origin.
   Nothing is read or sent in a browser, and the small call window sends none of them: the app takes them only from a
   company's main page (its call is known to the app already). */
function useDesktopReports(signedOut: boolean, callWindow: boolean) {
  const on = !!desktop() && !callWindow;
  const callLive = isCallActive(useCall());
  useEffect(() => {
    if (on) reportCallToDesktop(callLive);
  }, [on, callLive]);
  const me = useQuery({ ...meQuery, enabled: on });
  const config = useQuery({ ...configQuery, enabled: on });
  const needs = useQuery({ ...inboxCountQuery, enabled: on && me.isSuccess, select: (d) => d.main }).data;
  const signedIn = me.isSuccess && config.isFetched ? true : signedOut ? false : null;
  const name = config.data?.company_name || config.data?.app_name || '';
  const email = me.data?.email ?? '';
  const files = config.data?.visual_origin;
  useEffect(() => {
    if (on) reportToDesktop({ signedIn, name, email, needs, filesOrigin: files });
  }, [on, signedIn, name, email, needs, files]);
}

function App() {
  useTabTitle();
  const router = useRouter();
  const me = useQuery(meQuery);
  const signedIn = me.isSuccess;
  useInitialReleaseRefresh(signedIn);
  useDeviceZone(me.data && (me.data.role === 'person' || me.data.role === 'owner') ? me.data.id : undefined);
  const status = useLiveStatus();
  const held = useHeldCount();
  // The app's one offline bar: right above the box being typed in, else above the phone's bar of icons, else in the
  // menu's foot. Never one per chat or page.
  const offSlot = useOfflineSlot();
  const offline = status === 'offline';
  const panel = usePagePanelOpen();

  const { path: framePath, tab: teamTab } = useFrameAt();
  const at = {
    path: framePath,
    chat: useLocation({ select: (l) => word((l.search as Record<string, unknown>).chat) }),
    // a watch open on Listening is named on its page (shell/pageOwner): the address parses a numeric id as a number
    watch: useLocation({ select: (l) => watchOf((l.search as Record<string, unknown>).watch) }),
  };
  const [, top, a] = at.path.split('/');
  // A teammate's own page is the `agent` arrangement; a team's old address and your own page are plain pages. Only that
  // one answer is read from the directory, so an agent's status line does not redraw the shell.
  const who = top === 'team' && a ? decodePart(a) : '';
  const myId = useMyId();
  const known = useDirectory((d) => (who ? isTeammate(who, (key) => d.byId[key], myId) : false));
  // a team's old address is a plain page on its way home; a teammate's page is your DM with them
  const isActor = (w: string) => !w.startsWith('team:') && (known ?? isTeammate(w, undefined, myId));
  // Tico support is never the second chat: it floats over the frame (SupportPop), so the frame's chat is any other
  const second = at.chat === SUPPORT_CHAT ? undefined : at.chat;
  const arrangement = arrangementFor(at.path, second ? { chat: second } : {}, isActor);
  // a teammate opened, on a phone too, rises in the rail's Recent list and the phone's sheet of threads; the address is
  // read as the desk reads it (Desk.tsx), so both note the same key
  const matePath = arrangement === 'agent' ? at.path.replace(/^\/next(?=\/|$)/, '') || '/' : '';
  useEffect(() => {
    if (matePath) noteTeammate(matePath);
  }, [matePath]);
  // An agent's page opens on its chat (paradigms P12), unless the address asks for a part of the page (`?tab=`).
  const isAgent = useDirectory((d) => (who ? d.byId[who]?.kind === 'agent' : false));
  const mateName = useDirectory((d) => (who ? (d.byId[who] ?? d.byId[`human:${who}`])?.name : undefined)) ?? '';
  const pagePart = !!teamTab;
  useNotePlaces();
  const { trail, waits } = useTrailParts(at.path, who);
  const pageTrail = usePageTrail(trail);
  useRecentHere(trail, me.data?.id);
  // a task open over the page (`?task=`, lib/taskAddress): the task modal, over whatever page is under it
  const taskOpen = useLocation({ select: (l) => !!openOf(l.search as Record<string, unknown>) });

  // The first run is Tico's (SetupChat, in its sheet): while it is owed, Tico's sheet opens on it (on a phone its card
  // comes up). The sheets are drawn by now: this runs after the frame's own effects.
  const setupOwed = useSetupOwed();
  useEffect(() => {
    if (!setupOwed) return;
    try {
      foldSheet('tico', false);
    } catch {
      // nothing drawn to fold yet
    }
  }, [setupOwed]);

  // One stream, once the person is known and Tico's room is drawn (its follow then rides the first connection).
  const room = useQuery(ticoRoomQuery);
  const ready = signedIn && !room.isPending;
  useEffect(() => {
    if (ready) startLive();
  }, [ready]);
  // a failed read that may pass is read again once the stream is back, rows on screen or not (live/fault.ts)
  useEffect(() => readAgainFailed(), []);

  // Each page the person opens goes to their page history (dev pages do not), named as its head names it.
  useEffect(() => {
    if (!signedIn || at.path.startsWith('/_dev')) return;
    const t = setTimeout(() => recordVisit(at.path, pageName() || undefined), 400);
    return () => clearTimeout(t);
  }, [signedIn, at.path]);

  // the desktop's small call window: 'return' brings the call back here (the room moves, so this window joins it)
  useEffect(
    () =>
      watchCallWindow((id) => {
        void router.navigate({ to: `/call/${encodeURIComponent(id)}` }).then(() => run('calls.join', { id }, { via: 'click' }));
      }),
    [router],
  );

  // an old link's `?chat=support` (and `#/help`) opens Tico support's popover once the person is known (signed out,
  // sign-in takes the address back with the word still on it); the address keeps any other chat
  useEffect(() => {
    if (!signedIn || at.chat !== SUPPORT_CHAT) return;
    setSupportOpen(true);
    void router.navigate({ to: '.', search: ({ chat: _, ...rest }: Record<string, unknown>) => rest, replace: true } as never);
  }, [signedIn, at.chat, router]);
  const supportUp = useSupportOpen();

  // The panel beside a page is its `?panel=`, or on Alignment the update it opened (`?open=`), which closes first.
  const closePanel = () =>
    void router.navigate({ to: '.', search: (prev: Record<string, unknown>) => closedPanel(prev) } as never);

  /* What each place holds in this arrangement (layout.md 6): a teammate's chat stretching, with their page as the
     column beside it; otherwise the page, and a second chat when one is open. */
  let page: ReactNode = <Outlet />;
  let chat: ReactNode = second ? <SecondChat chat={second} /> : undefined;
  let widgets: ReactNode;
  let side: ReactNode;
  if (arrangement === 'call' && a) {
    side = (
      <SafeSuspense resetKey={a}>
        <CallSideBeside room={decodePart(a)} />
      </SafeSuspense>
    );
  } else if (arrangement === 'agent' && a) {
    widgets = page;
    page = <TeammateSheet who={decodePart(a)} />;
    chat = undefined;
  } else if (top === 'team' && !a) {
    // `/team`: the org chart, read here in the root as the menu's Team tab is
    page = <AppTeam />;
  }
  // A call with agents: their chat beside the page while the call bar shows, until it is closed.
  const callNow = useCall();
  const callChat = arrangement === 'page' && !chat && isCallActive(callNow) ? (callNow.chat ?? null) : null;
  if (callChat) chat = <SecondChat chat={callChat} />;
  // On a phone: whose face the Agent icon shows (the page owner's comes with the bar)
  const activeChat = arrangement === 'agent' ? undefined : second ?? callChat;
  const chatWho = activeChat ? bare(activeChat) : who;
  const thread = useMatch({ from: '/threads/$thread', shouldThrow: false, select: (m) => m.params.thread });
  // Every company page's owner, in the Agent bar beside it (master plan P5): the viewer's own DM with them.
  const place = pageAt(at.path, `?watch=${encodeURIComponent(at.watch ?? '')}`);
  // the phone's card is set again on any change of the page's address (path and search; a task opened over it is not
  // the page's); the fold stays per page
  const address = useLocation({ select: (l) => `${l.pathname}${JSON.stringify(pageSearch(l.search as Record<string, unknown>))}` });
  const bar = useOwnerBar(place, me.data?.id, address);
  const barShown = !!bar && arrangement === 'page' && !chat;
  if (barShown) chat = <OwnerBar bar={bar} place={place} />;
  const hideCallChat = () => void run('calls.hideChat', {}, { via: 'click' });
  const callOut = useCallWindow().open;
  const ringing = (useQuery(ringingQuery).data?.calls ?? []).some((c) => c.ring && c.state === 'live');
  const adding = useLocation({ select: (l) => validateTeamSearch(l.search as Record<string, unknown>).add });
  const addTo = useLocation({ select: (l) => word((l.search as Record<string, unknown>).team) });
  const fileOpen = useFileOpen();
  // the menu's foot on a phone, the rail's on a desktop: the offline bar, or the newer desktop app
  const note =
    offline && !offSlot ? (
      <div className="offbar-menu">
        <OfflineBar held={held} />
      </div>
    ) : (
      <UpdateNotice />
    );

  return (
    <>
      {/* a call on another page shows its bar over the frame; the frame takes the rest of the window */}
      <div className="shell-col">
        <LiveBar busy={isCallActive(callNow) || callOut} />
        <Later on={isCallActive(callNow) || callOut}>
          <CallBar />
        </Later>
        <TrailWaits value={waits}>
        <Frame
          arrangement={callChat || barShown ? 'chat' : arrangement}
          tico={
            <MateLive.Provider value={useWorking}>
              <MateRecent value={useDmRecency}>
                <TicoSheet />
              </MateRecent>
            </MateLive.Provider>
          }
          menu={<AppMenu note={note} />}
          desk={{
            dock: <TicoDock />,
            rail: <AppRail note={note} />,
            strip: <AppSection />,
            team: <AppTeam />,
          }}
          chatKey={second ?? callChat ?? undefined}
          page={page}
          chat={chat}
          widgets={widgets}
          chatFirst={arrangement === 'agent' && isAgent && !pagePart}
          pageKey={arrangement === 'agent' ? `${at.path}${pagePart ? '?tab' : ''}` : arrangement === 'call' ? at.path : undefined}
          split={
            arrangement === 'agent' && a
              ? {
                  // the view's one top bar hides the chat's own head: the agent's status dots come with its face
                  face: (
                    <>
                      <ChatFace id={chatWho} />
                      <MateDots who={who} />
                    </>
                  ),
                  name: mateName,
                  settings: teamTab === 'settings',
                  onDetails: () => {
                    if (teamTab) void router.navigate({ to: '.', search: (prev: Record<string, unknown>) => ({ ...prev, tab: undefined }) as never, replace: true });
                  },
                  onSettings: () => {
                    if (teamTab !== 'settings') void router.navigate({ to: '.', search: (prev: Record<string, unknown>) => ({ ...prev, tab: 'settings' }) as never, replace: true });
                  },
                }
              : undefined
          }
          side={side}
          panel={panel ? <PanelHost /> : undefined}
          trail={pageTrail}
          marks={{
            inbox: <InboxCount />,
            chat: activeChat?.startsWith('thread:') ? <ThreadMark id={chatWho} /> : <ChatFace id={chatWho} />,
            thread: thread ? <ThreadMark id={thread} /> : undefined,
            tico: <TicoMark />,
          }}
          onSearch={() => openSearch()}
          inbox={at.path === '/inbox'}
          titleBar={<AppTitleBar />}
          onCloseChat={callChat ? hideCallChat : closeChat}
          onClosePanel={closePanel}
          bar={barShown ? bar : undefined}
        />
        </TrailWaits>
      </div>
      {/* Tico support over any page, until it is closed */}
      <Later on={supportUp}>{supportUp ? <SupportPop /> : null}</Later>
      {/* each page's first-visit intro, in Tico's chat (it waits while the first run is owed) */}
      {signedIn ? <PageIntro /> : null}
      {/* Add teammate over any page (`?add=`), onto the team the address names */}
      <Later on={!!adding}>{adding ? <AddTeammate step={adding} team={addTo ?? ''} /> : null}</Later>
      <ActionsRoot dot={dotEl} fold={foldSheet} onSearchLoadError={searchLoadFailed} />
      <Toasts />
      {offline && offSlot && createPortal(<OfflineBar held={held} />, offSlot)}
      {/* what a page app asks to write, over whatever frame asked */}
      <AppActSheet />
      {/* a task over any page (`?task=`), and over it the file `files.view` opens */}
      <Later on={taskOpen}>
        <TaskCatch>
          <TaskModal />
        </TaskCatch>
      </Later>
      <Later on={fileOpen}>
        <FileViewerHost />
      </Later>
      <Later on={ringing}>
        <RingCard />
      </Later>
      {/* over every page: a locked plan (the app's own files failing: main.tsx) */}
      <PlanLock />
    </>
  );
}

/** A call's side, told whether Tico's chat shows beside it (Tico's sheet open, and Tico on: off, the sheet says so
    instead): in Tico's own room the side then leaves its Chat tab out, so one conversation never shows twice. */
function CallSideBeside({ room }: { room: string }) {
  const open = useSheetOpen('tico');
  const on = useTicoPower()?.available !== false;
  return <CallSide room={room} ticoBeside={open && on} />;
}

/* ---------------------------------------------------------------- the trail */

/** The trail over every page (shell/Trail.tsx), with the names it needs: the company's, as the menu reads it; a
    pipeline's; the teammate `/team/<who>` names; and the open page's own. */
function useTrailParts(path: string, who: string): { trail: TrailPart[]; waits: boolean } {
  const company = useCompanyName();
  const { data: pipelines, isPending } = useQuery(pipelinesQuery);
  const name = useDirectory((d) => (who ? (d.byId[who] ?? d.byId[`human:${who}`])?.name : undefined));
  const head = usePageName();
  // a call's title comes with its data, after the route has drawn: read from the call itself, not its head
  const room = /^\/call\/([^/]+)/.exec(path)?.[1];
  const call = useQuery({ ...callQuery(room ? decodePart(room) : ''), enabled: !!room, select: (c) => c.title });
  const page = room ? call.data || head : head;
  // between two pages the name read is still the last page's
  const between = useRouterState({ select: (s) => s.status !== 'idle' });
  const names = { company, pipelines, who: name, page };
  // a pipeline whose name is not read yet still has its step, so a phone's Back to Tasks is there from the start
  const step = isPending ? decodePart(/^(?:\/next)?\/tasks\/([^/]+)/.exec(path)?.[1] ?? '') : '';
  const steps = step ? [{ id: step, name: '\u00a0' }] : pipelines;
  return { trail: trailOf(path, { ...names, pipelines: steps }), waits: between || trailWaits(path, names) };
}

const isMatePath = (path = '') => /^(\/next)?\/team\/[^/]/.test(path);

/** The address the frame is arranged for, and the part of a teammate's page it names (`?tab=`): the open one. On a phone
    a teammate's chat, which covers their page, stays until the page being gone to is there, another teammate's too: put
    down at the tap, it would show their page in between. */
function useFrameAt(): { path: string; tab: TeamTab } {
  const path = useLocation({ select: (l) => l.pathname });
  const tab = useLocation({ select: (l) => tabOf(l.search) });
  const drawn = useRouterState({ select: (s) => (s.status === 'idle' ? '' : (s.matches.at(-1)?.pathname ?? '')) });
  const drawnTab = useRouterState({ select: (s) => tabOf(s.matches.at(-1)?.search) });
  const phone = useCards();
  return phone && drawn !== path && isMatePath(drawn) ? { path: drawn, tab: drawnTab } : { path, tab };
}

const tabOf = (search: unknown) => validateTeamSearch((search ?? {}) as Record<string, unknown>).tab;
type TeamTab = ReturnType<typeof tabOf>;

/** The trail of the page that is drawn: while the next page loads, the last one still shows, and its head keeps its own
    (a phone's Back would come or go beside a title that is about to leave). */
function usePageTrail(trail: TrailPart[]): TrailPart[] {
  const leaving = useLeaving();
  const [kept, setKept] = useState(trail);
  if (!leaving && JSON.stringify(kept) !== JSON.stringify(trail)) setKept(trail);
  return leaving ? kept : trail;
}

/** Recent views (data/recentViews.ts): whose list it is, which view is open, and each view the person opens, noted as
    soon as the router has settled on it (an address that only passes on never settles) and named again as its trail
    fills in, by its trail without the company, and a task open over the page by its own name and number. Not before
    the company is known: a list read for no company would be written over. Not while the page shows its fault
    (PageFault): drawn again, it is noted then. On a phone as well: no trail is drawn there, Search lists them. */
function useRecentHere(trail: readonly TrailPart[], me: string | undefined) {
  const { data: config, isSuccess: known } = useQuery(configQuery);
  const who = me && known ? `${config?.company_name || config?.app_name || ''}\u0000${me}` : '';
  const settled = useRouterState({ select: (s) => s.status === 'idle' && !s.isLoading });
  const path = useLocation({ select: (l) => l.pathname });
  const href = useLocation({ select: (l) => l.href });
  const task = useLocation({ select: (l) => openOf(l.search as Record<string, unknown>)?.task ?? '' });
  const open = useOpenTask(task);
  const key = task ? `task:${open.as || task}` : pageKey(path);
  useEffect(() => setRecentHere(who, key), [who, key]);
  const named = trail.slice(1).map((p) => p.label);
  if (open.name) named.push(open.name);
  const text = named.join('\u0000');
  const dev = /^\/_dev(?:\/|$)/.test(path);
  const faulted = useFaultedPage();
  useEffect(() => {
    if (!who || !settled || dev || !text || (task && !open.name)) return;
    // the page's own effects ran first: one that has just shown its fault has said so
    if (faultedPage() === pageKey(path)) return;
    noteView({ key, to: href, trail: text.split('\u0000') }, who);
  }, [who, settled, dev, key, href, text, task, open.name, path, faulted]);
}

/* ---------------------------------------------------------------- the menu, from the directory */

const short = (name: string) => {
  const w = name.trim().split(/\s+/).filter(Boolean);
  return (w.length > 1 ? `${w[0]![0]}${w[1]![0]}` : (w[0] ?? '').slice(0, 2)).toUpperCase();
};
const mate = (a: Actor): MenuMate => ({
  id: a.id,
  name: a.name,
  short: short(a.name),
  hue: a.hue ?? 0,
  kind: a.kind,
  to: whoHref(a),
  live: a.working,
});

/* The Team tree (shell/orgTree.ts), its rows as the menu draws them: each person's or agent's view. Built from the
   directory's shape, so an agent's turn changes none of it (each face reads its own live spinner, MateLive). */
function menuOrg(tree: readonly OrgNode[]): MenuNode[] {
  const draw = (n: OrgNode): MenuNode =>
    n.kind === 'team'
      ? { ...n, kids: n.kids.map(draw) }
      : { kind: 'mate', key: n.key, mate: mate(n.actor), team: n.team, label: n.label, kids: n.kids.map(draw), size: n.size };
  return tree.map(draw);
}

/* A team's ⋯ in the menu: Add teammate onto it, its Rules, and its Access for whoever manages it (read when the menu
   opens). */
function TeamRows({ team, onAccess }: { team: MenuTeam; onAccess: () => void }) {
  const router = useRouter();
  const reach = useQuery(teammateAccessQuery('team', team.id)).data;
  return (
    <>
      <MenuItem label="Add teammate" icon="plus" onSelect={press('team.addTeammate', { team: team.id })} />
      <MenuItem label="Rules" icon="rules" onSelect={() => void router.navigate({ to: '/rules', search: { who: `group:${team.id}` } as never })} />
      {reach?.you?.manage ? <MenuItem label="Access" icon="lock" onSelect={onAccess} /> : null}
    </>
  );
}

/** True once the router has resolved its first page. */
const usePageOpened = () => useRouterState({ select: (state) => state.resolvedLocation !== undefined });

/* Counts are what the server already answers (needs-you, catch-up, updates); the stream keeps them current. */
const some = (n: number | undefined) => (n ? n : undefined);
/** A menu row's press: the same action Tico would run. */
const press = (id: string, input: unknown = {}) => () => void run(id, input, { via: 'click' });

/** You, as the menu and the title bar draw you: your directory row, else your email. The face stays blank until the
    directory is read, so it never opens in another colour. */
function useMeMate(): { mate: MenuMate; email: string } {
  const { data: me } = useQuery(meQuery);
  const self = useActor(me?.id);
  const read = useDirectory(() => true);
  const email = me?.email ?? '';
  return {
    email,
    mate: self
      ? mate(self)
      : { id: me?.id ?? 'me', name: email, short: short(email), hue: 0, blank: !read, kind: 'person', to: `/team/${encodeURIComponent(bare(me?.id ?? ''))}` },
  };
}

/* The desktop's title bar (shell/TitleBar), right of the trail: search, every company the app holds with this one's
   settings, Add company (desktop only), and you with your rows. A phone keeps them in the menu's pick. */
function AppTitleBar() {
  const { data: config, isError } = useQuery(configQuery);
  const companies = useCompanies();
  const { mate: meMate, email } = useMeMate();
  const name = useCompanyName();
  const can = pageShown(modulesOff(config));
  // the gear follows the company's name, so it waits until that is known, or its read has failed
  const named = !!name || !!config || isError;
  return (
    <TitleBar
      company={name}
      companies={companies}
      onSearch={(pointer) => openSearch('', { grow: pointer })}
      onSettings={can('settings') && named ? press('shell.goTo', { to: '/settings' }) : undefined}
      onSwitch={(id) => void run('shell.switchCompany', { id }, { via: 'click' })}
      onAdd={companies ? press('shell.addCompany') : undefined}
      me={meMate}
      accountMenu={<AccountRows me={meMate} email={email} />}
    />
  );
}

function AppMenu({ note }: { note: ReactNode }) {
  const { data: me } = useQuery(meQuery);
  const { data: config } = useQuery(configQuery);
  // Support reads a whole feed. Give the first page's loader the connection before warming its cache, and ask only once
  // the config says support is on.
  const badgesEnabled = usePageOpened() && !!me;
  const shape = useDirectoryShape();
  const tree = useMemo(() => (shape && me?.id ? orgTree(shape, me?.id) : undefined), [shape, me?.id]);
  const org = useMemo(() => tree && menuOrg(tree), [tree]);
  const reveal = useLocation({ select: (l) => word((l.search as Record<string, unknown>).team) });
  const [access, setAccess] = useState<MenuTeam | null>(null);
  const { data: pipelines } = useQuery(pipelinesQuery);
  const { data: support } = useQuery({ ...supportUnreadQuery, enabled: badgesEnabled && !!config && supportOn(config) });
  // the Inbox's main list, as its page counts it ("99+" past the cap): a count alone, no sender or subject
  const { data: inbox } = useQuery({ ...inboxCountQuery, enabled: badgesEnabled, select: (d) => (d.main ? countText(d.main, d.capped) : undefined) });
  const companies = useCompanies();
  const [calling, setCalling] = useState(false);
  const [messaging, setMessaging] = useState(false);
  const name = useCompanyName();
  const { mate: meMate } = useMeMate();
  const supportUp = useSupportOpen();
  const help = useSupportOn();
  return (
    <>
      <MateLive.Provider value={useWorking}>
        <MateRecent value={useDmRecency}>
          <Menu
            company={{ name, mark: name.slice(0, 1).toUpperCase() }}
            me={meMate}
            org={org ?? []}
            reveal={reveal}
            teamMenu={(t) => <TeamRows team={t} onAccess={() => setAccess(t)} />}
            pipelines={pipelines?.map((p) => ({ id: p.id, name: p.name, to: `/tasks/${encodeURIComponent(p.id)}` }))}
            counts={{ inbox, support: some(support) }}
            // a module the company runs off has no page in the menu (Company › Finance)
            can={pageShown(modulesOff(config))}
            note={note}
            onHelp={help ? press(supportUp ? 'support.close' : 'support.open') : undefined}
            helpOpen={supportUp}
            onMessage={() => setMessaging(true)}
            onCall={() => setCalling(true)}
            companyMenu={<CompanyRows name={name} all={companies} />}
            accountMenu={<AccountRows me={meMate} email={me?.email ?? ''} />}
            // on a desktop the company and you are in the title bar; a phone's menu card keeps its pick
            titleBar
          />
        </MateRecent>
      </MateLive.Provider>
      <Later on={calling}>
        <StartCall open={calling} onOpenChange={setCalling} sheet />
      </Later>
      <Later on={messaging}>
        <MessagePick open={messaging} onOpenChange={setMessaging} />
      </Later>
      <Later on={!!access}>{access ? <TeamAccess key={access.id} team={access.id} name={access.name} onClose={() => setAccess(null)} /> : null}</Later>
    </>
  );
}

/* The Team page (shell/desk/Team.tsx) at `/team`, behind a teammate opened from it, and the rail's Team section
   (`rail`): the same tree as the menu's Team tab, every row drawn; its "+" starts a new chat (Message), its phone a
   call (Call), and a team's row keeps its Add teammate, Rules and Access (its More, and a right click). An old team
   link (`?team=`) scrolls to its team. */
function AppTeam({ rail = false }: { rail?: boolean }) {
  const { data: me } = useQuery(meQuery);
  const shape = useDirectoryShape();
  const fault = useDirectoryFault();
  const org = useMemo(() => (shape && me?.id ? menuOrg(orgTree(shape, me?.id)) : undefined), [shape, me?.id]);
  const reveal = useLocation({ select: (l) => word((l.search as Record<string, unknown>).team) });
  const [messaging, setMessaging] = useState(false);
  const [calling, setCalling] = useState(false);
  const [access, setAccess] = useState<MenuTeam | null>(null);
  const team = {
    org,
    fault,
    reveal,
    onMessage: () => setMessaging(true),
    onCall: () => setCalling(true),
    teamMenu: (t: MenuTeam) => <TeamRows team={t} onAccess={() => setAccess(t)} />,
  };
  return (
    <MateLive.Provider value={useWorking}>
      {rail ? (
        <MateRecent value={useDmRecency}>
          <RailTeam {...team} />
        </MateRecent>
      ) : (
        <TeamColumn {...team} />
      )}
      <Later on={calling}>
        <StartCall open={calling} onOpenChange={setCalling} sheet />
      </Later>
      <Later on={messaging}>
        <MessagePick open={messaging} onOpenChange={setMessaging} />
      </Later>
      <Later on={!!access}>{access ? <TeamAccess key={access.id} team={access.id} name={access.name} onClose={() => setAccess(null)} /> : null}</Later>
    </MateLive.Provider>
  );
}

/* The rail Team's Recent order: when the person last wrote in a DM with each teammate (GET /api/v2/threads, newest
   first), by the directory's id for them. Read only while that list shows. One line per teammate, so a reread that
   changes no time draws nothing again. */
function useDmRecency(on: boolean): ReadonlyMap<string, number> {
  const me = useQuery(meQuery).data?.id;
  const pages = useInfiniteQuery({ ...threadListQuery, enabled: on }).data?.pages;
  const text = useDirectory((d) => {
    const at = new Map<string, number>();
    for (const t of pages?.flatMap((p) => p.rows) ?? []) {
      const ms = t.last_message_at ? Date.parse(t.last_message_at) : 0;
      if (!isDm(t) || !ms) continue;
      for (const who of othersOf(t, me)) {
        const id = d.byId[who]?.id ?? who;
        if (ms > (at.get(id) ?? 0)) at.set(id, ms);
      }
    }
    return [...at].map(([id, ms]) => `${id}\t${ms}`).sort().join('\n');
  });
  return useMemo(() => new Map(text ? text.split('\n').map((l) => { const [id = '', ms = '0'] = l.split('\t'); return [id, Number(ms)] as const; }) : []), [text]);
}

/* The desk rail's lower half, with support's unread replies on Help, the Team section, and at its foot the offline bar or the newer desktop app. */
function AppRail({ note }: { note: ReactNode }) {
  const { data: me } = useQuery(meQuery);
  const { data: config } = useQuery(configQuery);
  const opened = usePageOpened() && !!me;
  const { data: support } = useQuery({ ...supportUnreadQuery, enabled: opened && !!config && supportOn(config) });
  const supportUp = useSupportOpen();
  const help = useSupportOn();
  return (
    <DeskRail
      can={pageShown(modulesOff(config))}
      counts={{ support: some(support) }}
      onHelp={help ? press(supportUp ? 'support.close' : 'support.open') : undefined}
      helpOpen={supportUp}
      note={note}
      team={<AppTeam rail />}
    />
  );
}

/* The open section's strip of pages. */
function AppSection() {
  const { data: config } = useQuery(configQuery);
  return <SectionStrip can={pageShown(modulesOff(config))} />;
}

/* The pick's companies: every company the desktop app holds, this one checked, then Add company. A browser holds one
   company per address, so it lists this one only. The menu puts them under "Companies", with this one's settings. */
function CompanyRows({ name, all }: { name: string; all: Company[] | null }) {
  const list = all ?? [{ id: '', name, active: true, self: true, needs: 0 }];
  return (
    <>
      {list.map((c) => (
        <MenuItem
          key={c.id || 'here'}
          label={c.name}
          lead={
            <span className="co-mark" aria-hidden="true">
              {c.name.slice(0, 1).toUpperCase()}
            </span>
          }
          meta={c.needs && !c.self ? String(c.needs) : undefined}
          on={c.self}
          onSelect={c.self ? () => undefined : press('shell.switchCompany', { id: c.id })}
        />
      ))}
      {all ? <MenuItem label="Add company" icon="plus" onSelect={press('shell.addCompany')} /> : null}
    </>
  );
}

/* The account row opens personal settings, including Appearance. */
function AccountRows({ me, email }: { me: MenuMate; email: string }) {
  return (
    <>
      <div className="acct-me">
        <MenuItem
          label={me.name}
          sub={email && email !== me.name ? email : undefined}
          lead={<Avatar decorative kind={me.kind} name={me.name} initials={me.short} hue={me.hue} blank={me.blank} size={36} />}
          onSelect={press('shell.goTo', { to: '/settings/account' })}
        />
      </div>
      <MenuItem label="Sign out" onSelect={press('settings.signOut')} />
    </>
  );
}

/* What waits in the Inbox's main list ("99+" past the cap), on the phone's Tico mark: a count alone. */
function InboxCount() {
  const { data: me } = useQuery(meQuery);
  const { data } = useQuery({ ...inboxCountQuery, enabled: usePageOpened() && !!me, select: (d) => (d.main ? countText(d.main, d.capped) : undefined) });
  return data ?? null;
}

/* Only the visible mark subscribes. Shared threads use their members, Tico threads the same
   teammates shown under the title. The main assistant always keeps its own dot. */
function ThreadMark({ id }: { id: string }) {
  const thread = useQuery(threadQuery(id)).data;
  const me = useQuery(meQuery).data?.id;
  return <ConversationFaces ids={thread && me ? othersOf(thread, me) : []} fallback={<Icon name="message" />} />;
}

function TicoMark() {
  const shown = useShownThread();
  return shown ? <PingMark /> : <Dot size={20} />;
}

function PingMark() {
  const pings = useThreadPings();
  return <ConversationFaces ids={[...pings.keys()]} fallback={<Dot size={20} />} />;
}

function ConversationFaces({ ids, fallback }: { ids: string[]; fallback: ReactNode }) {
  const directory = useIdentities();
  const people = ids.flatMap((id) => {
    const a = directory?.byId[id];
    return a && !a.assistant ? [{ kind: a.kind, name: a.name, hue: a.hue }] : [];
  });
  if (!people.length) return fallback;
  return people.length === 1 ? <Avatar {...people[0]!} size={28} /> : <Faces people={people} max={3} />;
}

function ChatFace({ id }: { id: string | null | undefined }) {
  const who = useActor(id);
  return who ? <Avatar decorative kind={who.kind} name={who.name} initials={short(who.name)} hue={who.hue ?? 0} size={28} live={who.working} /> : <Icon name="message" />;
}

/* An agent's status dots in its view's one top bar (the desk's modal, the phone's split bar), drawn after its name
   (statusDots.css orders them there): the chat's own head, which carries them elsewhere, is hidden under that bar. */
function MateDots({ who }: { who: string }) {
  const agent = useDirectory((d) => {
    const a = d.byId[who];
    return a?.kind === 'agent' ? a.id : undefined;
  });
  return agent ? (
    <span className="head-status mate-status">
      <StatusDots who={agent} />
    </span>
  ) : null;
}

/* ---------------------------------------------------------------- the chats */

/* Tico support's popover: a card over the stage beside the rail's Help (on a phone, the whole screen), outside the
   frame's places, so the page, a teammate's view, a call's chat and the Assistant stay as they are under it. Esc closes
   it, unless a dialog, menu or picker is open (Support's own included: that one goes first); a teammate's view under it stays.
   It takes the focus unless the person is typing elsewhere (Tico opened it), and gives it back when it closes. */
// a kit popup (a select, a combobox, a popover) opens over the popover too, and closes first
const POP_BLOCKED = `${OPEN_MODAL_SELECTOR}, [role="menu"], .kit-layer:not([hidden])`;
const closeSupport = () => void run('support.close', {}, { via: 'click' });
function SupportPop() {
  const card = useRef<HTMLElement>(null);
  const onKey = useEffectEvent((e: KeyboardEvent) => {
    if (e.key !== 'Escape' || e.defaultPrevented || isComposing(e) || hasOpenModal(null, POP_BLOCKED)) return;
    e.preventDefault();
    e.stopPropagation();
    closeSupport();
  });
  useEffect(() => {
    // the capture phase: before the teammate view's own Esc, which would close it under the popover
    const on = (e: KeyboardEvent) => onKey(e);
    window.addEventListener('keydown', on, true);
    return () => window.removeEventListener('keydown', on, true);
  }, []);
  useEffect(() => {
    const el = card.current;
    const opener = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    if (!opener?.matches('input, textarea, [contenteditable="true"]')) el?.focus();
    // a phone's keyboard covers the bottom of the screen without shrinking it: the card ends above the keys
    const stop = watchKeyboard(({ kb, top }) => {
      el?.style.setProperty('--kb', `${kb}px`);
      el?.style.setProperty('--vv-top', `${top}px`);
    });
    return () => {
      stop();
      const lost = !document.activeElement || document.activeElement === document.body;
      if (opener?.isConnected && lost && !opener.closest('[inert]')) opener.focus();
    };
  }, []);
  return (
    <aside ref={card} className="pane side chat sup-pop" aria-label="Tico support" tabIndex={-1}>
      <SupportChat />
    </aside>
  );
}

/** A chat beside the page. */
function SecondChat({ chat }: { chat: string }) {
  const who = useActor(bare(chat));
  return (
    <Sheet kind="chat" label={`Chat with ${who?.name ?? 'teammate'}`}>
      <SafeSuspense resetKey={chat}>
        <ChatSheet chat={chat} />
      </SafeSuspense>
    </Sheet>
  );
}

/* ---------------------------------------------------------------- the Agent bar */

type OwnerBarState = AgentBar & { owner: string };

/** The open page's owner for the Agent bar (shell/pageOwner.ts): a pipeline's own agent while one is shown, else the
    page's (backend/page_owners.py, which falls back to the General Manager); none on a personal page (Tico is its chat)
    or a page that is a chat already. Its fold is the person's for this page; an ask from the owner that waits on them
    opens it until they fold it again. */
function useOwnerBar(place: PageAt, me: string | undefined, address: string): OwnerBarState | null {
  const company = place.owner === 'page';
  const { data: owners } = useQuery({ ...pageOwnersQuery, enabled: company && !!me });
  const { data: pipelines } = useQuery({ ...pipelinesQuery, enabled: company && !!me });
  const pipeline = place.item?.kind === 'pipeline' ? pipelines?.find((p) => p.id === place.item!.id) : null;
  // the pipeline's first agent that is set up and on the team (never a planned or archived one), else the page's
  const live = (a: Actor | undefined) => a?.kind === 'agent' && a.lifecycle !== 'planned' && a.lifecycle !== 'archived';
  const mine = useDirectory((d) => (pipeline ? [pipeline.manager, pipeline.owner].find((a) => !!a?.startsWith('bot:') && live(d.byId[a])) : undefined));
  const bot = owners?.pages[place.page]?.bot;
  const owner = !company ? null : (mine ?? (bot ? (bot.includes(':') ? bot : `bot:${bot}`) : null));
  const who = useActor(owner);
  const opened = usePageOpened();
  // an ask from this owner that waits on you for this page (Needs you's own items, already read):
  // one on a task opens its pipeline's page; one with no task opens the pages the agent owns itself, never those where
  // it only stands in (the General Manager for a page with no owner)
  // the agent owns this page itself: the pipeline's own agent while one is shown, else the page's own owner (not the
  // General Manager standing in)
  const ownPage = !!mine || owners?.pages[place.page]?.own === true;
  const pipe = pipeline?.id ?? null;
  // Needs you's whole list only once something waits on you, or while something else keeps it read: a page with
  // nothing waiting reads the count alone (the menu's own read). Whether, not how many, so a new count draws nothing.
  const listLive = useFlowListLive();
  const { data: someWait } = useQuery({ ...flowCountQuery, enabled: opened && !!owner && !listLive, select: (d) => d.count > 0 });
  const { data: asks } = useQuery({ ...flowQuery, enabled: opened && !!owner && (listLive || someWait === true), select: (f) => f.asks });
  // the questions the person folded the bar on, by their Needs you item: a new one opens it again, that one does not
  const [dismissed, setDismissed] = useState<ReadonlySet<string>>(() => new Set());
  const waitingHere = (owner ? asks?.filter((a) => (a.by === owner || a.by === who?.id) && (a.pipeline ? a.pipeline === pipe : ownPage)) : undefined) ?? [];
  // an amber dot in the chat's head; the wait itself is answered on its task, from Needs you
  const fresh = waitingHere.find((a) => !dismissed.has(a.id));
  const [fold, setFold] = useBarFold(me, place.page);
  const fromMenu = useLocation({ select: (l) => l.state.phoneBoard });
  if (!owner) return null;
  const name = who?.name ?? 'Agent';
  return {
    owner,
    name,
    face: <Avatar decorative kind="agent" name={name} initials={short(name)} hue={who?.hue ?? 0} size={28} live={who?.working} />,
    page: place.page,
    boardFirst: place.page === 'tasks' && fromMenu,
    address,
    fold,
    ask: !!fresh,
    onFold: (folded) => {
      setFold(folded);
      if (folded && fresh) setDismissed(new Set([...dismissed, ...waitingHere.map((a) => a.id)]));
    },
  };
}

/* The Agent bar's sheet: the owner's DM, never a shared thread. Opening it sends nothing: its latest messages, or words
   to start with while it is empty. Each message carries the page it was written on. */
function OwnerBar({ bar, place }: { bar: OwnerBarState; place: PageAt }) {
  // drawn only while it shows: a folded bar opens no chat, so it makes no DM and marks nothing read
  const sheet = useSheet();
  const phone = usePhoneCards();
  const shown = phone ? phone.card === 'chat' : sheet.state === 'open';
  // a file open over the page (`?file=`) is what is open there; read alone, so the page's other search draws nothing here
  const file = useLocation({ select: (l) => new URLSearchParams(l.searchStr).get('file') ?? '' });
  const here = file ? pageAt(location.pathname, `?file=${encodeURIComponent(file)}`) : place;
  return (
    <Sheet kind="chat" label={`Chat with ${bar.name}`}>
      {shown && (
        <SafeSuspense resetKey={bar.owner}>
          <ChatSheet
            dm
            chat={chatAddress(bar.owner, 'agent')}
            from={fromPage(here)}
            starters={[`What needs me on ${place.label}?`, `What changed on ${place.label} this week?`]}
          />
        </SafeSuspense>
      )}
    </Sheet>
  );
}

/* A teammate's own page: their chat (or, on your own page, Tico's room) stretching beside the page's column. */
function TeammateSheet({ who }: { who: string }) {
  const actor = useDirectory((d) => d.byId[who] ?? d.byId[`human:${who}`]);
  const name = actor?.name ?? (who.startsWith('bot:') ? 'Agent' : 'Person');
  // On a phone the chat is the card over their page: their name puts it down, showing their tasks, files and settings.
  const phone = usePhoneCards();
  return (
    <Sheet kind="chat" label={`Chat with ${name}`}>
      <SheetHead
        kind="side"
        title={
          phone ? (
            <button type="button" className="head-name" onClick={phone.tuck}>
              {name}
            </button>
          ) : (
            name
          )
        }
        lead={actor ? <Avatar decorative kind={actor.kind} name={actor.name} initials={short(actor.name)} hue={actor.hue ?? 0} size={28} live={actor.working} /> : null}
        status={actor?.kind === 'agent' ? <StatusDots who={actor.id} /> : undefined}
      />
      <SafeSuspense resetKey={who}>
        <TeammateChat who={who} />
      </SafeSuspense>
    </Sheet>
  );
}

/* ---------------------------------------------------------------- where the person came from */

/** Every address shown is noted (lib/places.ts): a board's own words, for its list in the task modal. */
function useNotePlaces() {
  const router = useRouter();
  useEffect(() => {
    const note = (l: { pathname: string; searchStr: string; search: unknown; state: unknown }) =>
      notePlace(l.pathname, l.searchStr, l.search as Record<string, unknown>, l.state);
    note(router.state.location);
    return router.subscribe('onResolved', (ev) => note(ev.toLocation));
  }, [router]);
}
