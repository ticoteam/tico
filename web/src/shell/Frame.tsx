import { Fragment, useEffect, useEffectEvent, useLayoutEffect, useRef, useState, type CSSProperties, type KeyboardEvent, type MouseEvent, type PointerEvent, type ReactNode } from 'react';
import { motionLevel } from '@/motion';
import { PhoneCards, foldPhoneCard, type PhoneCard, type PhoneSplit } from '@/shell/phone';
import { hasOpenModal } from '@/lib/keyboard';
import { Dot } from '@/tico/dot';
import { useArrangement } from './arrangement';
import { Icon } from '@/kit/Icon';
import { CardsContext } from '@/kit/Popover';
import { C, foldOf, forwardFor, layout, modeFor, press, specOf, TICO_MARK, type Arrangement, type ArrangementSpec, type Saved, type SheetId, type SheetLayout } from './layout';
import { keepOne, useSheetMemory, withFold, withWidth, withoutWidth } from './memory';
import { barFolded } from './pageOwner';
import { OpenSheetsContext, SheetContext, type SheetControls } from './Sheet';
import { TitleTrail } from './TitleBar';
import { Trail, TrailContext, type TrailPart } from './Trail';
import { Desk, type DeskParts } from './desk/Desk';
import './Frame.css';
import './desktop.css';

/* The ground and the sheets: Tico | the menu | a second chat | the page, plus a panel, an agent's
   widgets or a call's side. Sizes come from layout() (layout.md, then plan/layers.html); under 760 the phone's cards
   take over. The stacking order never changes: the leftmost sheet is on top. Every sheet shares one top and bottom edge
   (J1c: flat, nothing steps back or casts a shadow). A tucked sheet keeps its card under its left neighbour and shows
   its edge, one button that opens it; Tico and the menu show a thin bar instead (Tico's Dot and what waits on you; the
   menu's icons), one bar when both are tucked. Over them all, on the ground, the title bar: the trail back up, then
   what the root puts beside it (search, the companies, you). */

export interface FrameProps {
  /* Tico's open sheet; folded, the frame draws its strip */
  tico: ReactNode;
  /* the menu */
  menu: ReactNode;
  /* the stretching sheet: the page, a call's stage, or an agent's own chat */
  page: ReactNode;
  /* a second chat beside a page */
  chat?: ReactNode;
  /* a record right of the page */
  panel?: ReactNode;
  /* an agent's widgets, right of its chat */
  widgets?: ReactNode;
  /* on a phone, a teammate's own page opens on their chat, not on the page behind it (an agent's: paradigms P12) */
  chatFirst?: boolean;
  /* the teammate's page's own address (no task open over it): another teammate's page sets the phone's card again, as
     its own `chatFirst` says, rather than keeping the last one's. A call's address: each call comes forward over a card */
  pageKey?: string;
  /* a call's chat, transcript and people */
  side?: ReactNode;
  /* on the phone: what waits in the Inbox, on Tico's mark; the open chat's face, at the top of ≡ */
  marks?: { inbox?: ReactNode; chat?: ReactNode; thread?: ReactNode; tico?: ReactNode };
  /* on the phone: search, from the top of ≡ */
  onSearch?: () => void;
  /* the Inbox is the page: on the phone the mark is its tray and its reply box the bar's */
  inbox?: boolean;
  /* the trail (Trail.tsx): on the ground over the sheets; a page's head reads it too (on a phone, only that) */
  trail?: readonly TrailPart[];
  /* on a desktop: the title bar's middle and end, right of the trail (shell/TitleBar: search, the companies, you) */
  titleBar?: ReactNode;
  /* by default the address decides */
  arrangement?: Arrangement;
  onCloseChat?: () => void;
  onClosePanel?: () => void;
  /* `chat` is the page's Agent bar (shell/pageOwner.ts), not a second chat: it folds to an edge with the owner's face
     and name instead of closing. `fold`: the person's choice for this page; `ask`: an ask from the owner waits on them,
     which opens it on a computer; a phone keeps the page up. */
  bar?: AgentBar;
  /* On a desktop, the desk (desk/Desk.tsx) in place of the sheets: the dock of Tico's threads, Tico's chat, one
     Workspace and the rail of pages. The page's Agent bar has no place there. */
  desk?: DeskParts;
  /* the second chat's address (`?chat=`): on the desk a thread's opens in the Workspace */
  chatKey?: string;
  /* phone teammate top bar: name + Chat / Details / Settings icon buttons */
  split?: PhoneSplit;
}

export interface AgentBar {
  /** The page's key, whose fold it keeps (two pipelines' boards are one page, Tasks). */
  page: string;
  /** A pipeline chosen from the phone menu opens on its board without changing the saved fold. */
  boardFirst?: boolean;
  /** The page's address: moving to another one (another pipeline's board too), a phone's card is set again. */
  address: string;
  name: string;
  face: ReactNode;
  fold: boolean | undefined;
  ask: boolean;
  onFold: (folded: boolean) => void;
}

/* How long sheets take to move (motion.md E1-E3, then J1c's rules, Dec 2): everything under 300ms, eased out (never in),
   transform and opacity only. A change of arrangement moves in 280ms; a fold the person clicks in 200ms, its content
   fading in to match. A fold from the keyboard ([, ], Cmd+J, Escape, Enter on a handle, Enter or Space on a fold
   button) is done a hundred times a day: it snaps. Off (and the system's reduced motion) jumps. */
const EASE_OUT = 'cubic-bezier(.23,1,.32,1)';
const SHEET_MOVE = { ms: 280, easing: EASE_OUT, arriveMs: 200, fadeMs: 200, fadeDelayMs: 80 };
const SHEET_FOLD = { ms: 200, easing: EASE_OUT, arriveMs: 120, fadeMs: 100, fadeDelayMs: 70 };
const SHEET_RESET = { ms: 240, easing: EASE_OUT, arriveMs: 200, fadeMs: 200, fadeDelayMs: 80 };
/* a button pressed with Enter or Space clicks with no count (detail 0): the keyboard's, so it snaps */
type Via = 'click' | 'key';
const viaOf = (e?: { detail?: number }): Via => (e && e.detail === 0 ? 'key' : 'click');

/* what a tucked sheet's edge says, under its mark */
/* the resize handle's width to the pointer (Frame.css .shell-handle), and how far it reaches past a gap or a seam */
const HANDLE = 16;
const HANDLE_IN = 4;
const EDGE_NAME: Record<SheetId, string> = { tico: 'Tico', menu: 'Menu', chat: 'Chat', page: 'Page', panel: 'Panel', widgets: 'Page', stage: 'Call', side: 'Chat' };
const EDGE_ICON = { chat: 'message', page: 'file', panel: 'panel', widgets: 'file', stage: 'call', side: 'message' } as const;

const NAME: Record<SheetId, string> = { tico: 'Tico', menu: 'the menu', chat: 'the chat', page: 'the page', panel: 'the panel', widgets: 'widgets', stage: 'the call', side: "the call's chat" };

/* The mounted frame's hand fold, for the `shell.fold` action: fold (true) or open (false) a sheet; undefined flips it. */
let foldHand: ((id: SheetId, folded?: boolean, via?: Via) => void) | null = null;
/* `e`: the press that asked for it, if any: one from the keyboard (Enter or Space) snaps */
export function foldSheet(id: string, folded?: boolean, e?: { detail?: number }): void {
  if (!foldHand) throw new Error('the sheets are not drawn yet');
  foldHand(id as SheetId, folded, e ? viaOf(e) : undefined);
}

export function Frame(p: FrameProps) {
  return <TrailContext value={p.trail ?? []}>{p.arrangement ? <Sheets {...p} arr={p.arrangement} /> : <Routed {...p} />}</TrailContext>;
}
function Routed(p: FrameProps) {
  return <Sheets {...p} arr={useArrangement()} />;
}

function specFor(arr: Arrangement, p: FrameProps, width: number): ArrangementSpec {
  if (arr === 'page') return p.panel ? { name: 'chat', chat: false, panel: true } : 'page';
  if (arr === 'chat') {
    if (!p.chat && !p.panel) return 'page';
    const bar = p.bar && p.chat ? { bar: barFolded(p.bar.fold, p.bar.ask, width >= C.BAR_OPEN_AT) ? ('fold' as const) : ('open' as const) } : {};
    return { name: 'chat', chat: !!p.chat, panel: !!p.panel, ...bar };
  }
  return arr;
}

/* The window's width and cards or sheets, with the hysteresis in layout.md 8. Resizes are never animated. */
function useWindowMode() {
  const [s, setS] = useState(() => ({ width: window.innerWidth, mode: modeFor(window.innerWidth) }));
  useEffect(() => {
    const on = () => setS(prev => ({ width: window.innerWidth, mode: modeFor(window.innerWidth, prev.mode) }));
    window.addEventListener('resize', on);
    return () => window.removeEventListener('resize', on);
  }, []);
  return s;
}

const typing = (t: EventTarget | null) =>
  t instanceof HTMLElement && (t.isContentEditable || t.tagName === 'INPUT' || t.tagName === 'TEXTAREA' || t.tagName === 'SELECT');

interface Drag {
  id: SheetId;
  dir: 1 | -1;
  x0: number;
  w0: number;
  folded: boolean;
  max: number;
  pointer: number;
}
type Cause = 'move' | 'fold' | 'reset' | null;
interface Placed {
  x: number;
  shut: boolean;
}

/* the desk's hold on the frame's fold (`shell.fold`, the first run opening Tico) */
const holdFold = (fn: ((id: string, folded?: boolean) => void) | null) => {
  foldHand = fn ? (id, folded) => fn(id, folded) : null;
};

function Sheets(p: FrameProps & { arr: Arrangement }) {
  const win = useWindowMode();
  if (p.desk && win.mode === 'sheets')
    return (
      <Desk
        arr={p.arr}
        parts={p.desk}
        tico={p.tico}
        page={p.page}
        chat={p.bar ? undefined : p.chat}
        chatKey={p.bar ? undefined : p.chatKey}
        widgets={p.widgets}
        side={p.side}
        panel={p.panel}
        split={p.split}
        trail={p.trail}
        titleBar={p.titleBar}
        onCloseChat={p.onCloseChat}
        onClosePanel={p.onClosePanel}
        holdFold={holdFold}
      />
    );
  return <Drawn {...p} win={win} />;
}

function Drawn(p: FrameProps & { arr: Arrangement; win: ReturnType<typeof useWindowMode> }) {
  const { width, mode } = p.win;
  const [saved, update] = useSheetMemory();
  const [draft, setDraft] = useState<Saved | null>(null);
  /* the sheet opened by its edge, for this arrangement only */
  const [opened, setOpened] = useState<{ arr: Arrangement; id: SheetId } | null>(null);
  const [dragging, setDragging] = useState<SheetId | null>(null);
  /* the phone's card before its last change: the Agent bar's lip keeps the page's fold as the desktop's edge does */
  const card = useRef<PhoneCard>('none');
  const drag = useRef<Drag | null>(null);
  const cause = useRef<Cause>(null);
  const places = useRef(new Map<SheetId, HTMLElement>());
  const before = useRef<{ arr: Arrangement; at: Partial<Record<SheetId, Placed>> } | null>(null);

  const spec = specFor(p.arr, p, width);
  const bar = typeof spec === 'object' && 'bar' in spec && p.bar ? p.bar : null;
  const arr = typeof spec === 'string' ? spec : spec.name; // which memory: a panel alone uses the chat one
  const mem = draft ?? saved;
  // opened by its edge only while it would be tucked without it: once the window has room, the usual layout is back
  const forward = forwardFor(width, spec, mem, opened?.arr === p.arr ? opened.id : null);
  const L = layout(width, spec, mem, forward);
  const sheets = L.mode === 'sheets' ? L.sheets : [];
  const stretch = L.mode === 'sheets' ? L.stretch : null;
  const find = (id: SheetId) => sheets.find(s => s.id === id);
  /* An open Agent bar that would leave the page under its floor (C.FLOOR, at 820 say): the phone's cards instead, the
     bar a card over the page, so opening it never squeezes the page. Only while the page is open: a sheet opened by its
     edge (the menu from its rail, Tico from Cmd+J) tucks the page to its edge, as on any page, and the cards would hide
     the sheet just opened. */
  const cramped = !!bar && !!stretch && find('chat')?.state === 'open' && find(stretch.id)?.state === 'open' && stretch.width < C.FLOOR;
  const cards = mode === 'cards' || L.mode === 'cards' || !stretch || cramped;
  // before the first paint: html[data-layout] stays in lockstep with CardsContext (including narrow-desktop cramped fallback)
  useLayoutEffect(() => {
    document.documentElement.dataset.layout = cards ? 'cards' : 'sheets';
  }, [cards]);
  // never leave body.is-dragging (pointer-events: none) behind on unmount or if the frame switches to cards mid-drag
  useEffect(() => {
    if (!cards) return;
    if (drag.current || dragging) {
      drag.current = null;
      setDraft(null);
      setDragging(null);
    }
    document.body.classList.remove('is-dragging');
  }, [cards, dragging]);
  useEffect(
    () => () => {
      drag.current = null;
      document.body.classList.remove('is-dragging');
    },
    [],
  );

  /* a fold control, a shortcut, or a tucked sheet's edge (layout.md 5; plan/layers.html). From the keyboard it snaps. */
  const onPress = (id: SheetId, via: Via = 'click') => {
    const cur = find(id);
    if (!cur) return;
    const moved: Cause = via === 'key' ? null : 'fold';
    if (id === 'chat' && bar) {
      // the Agent bar: open or folded is the page's own fold, kept by the root, never a state of the moment; open, it
      // keeps its place in the row (layout.ts) and the sheets above it tuck
      cause.current = moved;
      bar.onFold(cur.state === 'open');
      // its edge always opens it: a sheet opened over the row for now (a panel) gives way
      setOpened(null);
      return;
    }
    const r = press(width, spec, saved, id, forward);
    cause.current = moved;
    if (r.saved !== saved) update(now => withFold(now, arr, id, foldOf(r.saved, arr, id) === true));
    setOpened(r.forward ? { arr: p.arr, id: r.forward } : null);
  };
  const resetOne = (id: SheetId) => {
    cause.current = 'reset';
    update(now => withoutWidth(now, arr, id));
  };
  const setW = (id: SheetId, w: number) => update(now => withWidth(now, arr, id, w));

  /* dragging an edge: live with no animation; saved when the drag ends (layout.md 4) */
  const onDown = (e: PointerEvent<HTMLDivElement>, s: SheetLayout, dir: 1 | -1) => {
    if (e.button !== 0) return;
    const sp = specOf(arr, s.id);
    drag.current = { id: s.id, dir, x0: e.clientX, w0: s.width, folded: false, max: s.dragMax ?? sp.max, pointer: e.pointerId };
    e.currentTarget.setPointerCapture(e.pointerId);
    document.body.classList.add('is-dragging');
    cause.current = null;
    setDraft(saved);
    setDragging(s.id);
    e.preventDefault();
  };
  const onMove = (e: PointerEvent<HTMLDivElement>) => {
    const d = drag.current;
    if (!d || !draft) return;
    const sp = specOf(arr, d.id);
    const raw = d.w0 + (e.clientX - d.x0) * d.dir;
    let next = draft;
    if (sp.fold) {
      // past the floor it snaps under; pulled back it opens (with a gap between, so it cannot flutter)
      if (!d.folded && raw < sp.min - C.SNAP) d.folded = true;
      else if (d.folded && raw >= sp.min - C.UNSNAP && press(width, spec, withFold(draft, arr, d.id, true), d.id).forward == null) d.folded = false;
      next = withFold(next, arr, d.id, d.folded);
    }
    if (!d.folded) next = withWidth(next, arr, d.id, Math.round(Math.min(Math.max(raw, sp.min), Math.max(sp.min, d.max))));
    setDraft(next);
  };
  const endDrag = (keep: boolean) => {
    const d = drag.current;
    drag.current = null;
    document.body.classList.remove('is-dragging');
    if (d && keep && draft) update(now => keepOne(now, draft, arr, d.id));
    setDraft(null);
    setDragging(null);
  };

  const onHandleKey = (e: KeyboardEvent<HTMLDivElement>, s: SheetLayout, dir: 1 | -1) => {
    const step = (e.shiftKey ? 64 : 16) * dir;
    const min = s.min ?? 0;
    const max = s.dragMax ?? min;
    const to = { ArrowLeft: s.width - step, ArrowRight: s.width + step, Home: min, End: max }[e.key];
    if (e.key === 'Enter') onPress(s.id, 'key');
    else if (e.key === 'Delete' || e.key === 'Backspace') resetOne(s.id);
    else if (e.key === 'Escape' && drag.current) endDrag(false);
    else if (to != null && s.state === 'open') setW(s.id, Math.round(Math.min(Math.max(to, min), max)));
    else return;
    e.preventDefault();
  };

  /* Tico opened by its edge or Cmd+J: the cursor goes to its box once it has drawn, so one press is ready to type */
  const typeToTico = () =>
    requestAnimationFrame(() => places.current.get('tico')?.querySelector<HTMLElement>('textarea, input, [contenteditable="true"]')?.focus());

  /* shortcuts (layout.md 5.1): Cmd/Ctrl+J Tico, [ the menu, ] widgets or a call's side, Escape */
  const onKey = useEffectEvent((e: globalThis.KeyboardEvent) => {
    if (cards || L.mode !== 'sheets') return;
    // a layer over the sheets (a task, a file, a dialog, search) holds the keys: nothing behind it folds or takes the focus
    if (hasOpenModal(e.target)) return;
    const ticoEl = places.current.get('tico');
    if ((e.metaKey || e.ctrlKey) && !e.altKey && e.key.toLowerCase() === 'j') {
      e.preventDefault();
      const t = find('tico');
      const inside = !!ticoEl && ticoEl.contains(document.activeElement);
      if (t && t.state !== 'open') {
        onPress('tico', 'key');
        typeToTico();
      } else if (!inside) ticoEl?.querySelector<HTMLElement>('textarea, input, [contenteditable="true"]')?.focus();
      else onPress('tico', 'key');
      return;
    }
    if (e.key === 'Escape') {
      if (e.defaultPrevented) return;
      // an Escape the sheets take is marked taken, so a wider way out does not also run
      const t = e.target;
      const inChat = places.current.get('chat')?.contains(t as Node);
      const inPanel = places.current.get('panel')?.contains(t as Node);
      if (drag.current) endDrag(false);
      else if (forward) {
        cause.current = null;
        setOpened(null);
      } else if (inChat && p.arr === 'chat' && !bar && p.onCloseChat && (!typing(t) || !(t as HTMLInputElement).value)) p.onCloseChat();
      else if (inPanel && p.onClosePanel) p.onClosePanel();
      else return;
      e.preventDefault();
      return;
    }
    if (typing(e.target) || e.metaKey || e.ctrlKey || e.altKey) return;
    // handled here, so the action layer's key listener (on window, after this one) does not flip it back
    if (e.key === '[') {
      const two = find('menu');
      if (two) onPress(two.id, 'key');
      e.preventDefault();
    } else if (e.key === ']') {
      const side = find('widgets') ?? find('side');
      if (side) onPress(side.id, 'key');
      e.preventDefault();
    }
  });
  const onFold = useEffectEvent((id: SheetId, folded?: boolean, via?: Via) => {
    // the phone's cards, as drawn (the sheets may be laid out behind them): Tico's card comes up or goes down instead
    if (cards) return foldPhoneCard(id, folded);
    const cur = find(id);
    if (!cur) return;
    const shut = cur.state !== 'open';
    if (folded === undefined || folded !== shut) onPress(id, via);
  });
  useEffect(() => {
    foldHand = (id, folded, via) => onFold(id, folded, via);
    return () => {
      foldHand = null;
    };
  }, []);

  useEffect(() => {
    const on = (e: globalThis.KeyboardEvent) => onKey(e);
    document.addEventListener('keydown', on);
    return () => document.removeEventListener('keydown', on);
  }, []);

  /* tucks and moves (motion.md E1-E3, E9): lay out at the end state, then play each card's old place to its new one
     as a transform (FLIP). Drags and window resizes are not animated; Off (and the system's reduced motion) jumps. */
  useLayoutEffect(() => {
    if (mode === 'cards' || L.mode !== 'sheets' || !stretch) {
      before.current = null;
      return;
    }
    const at: Partial<Record<SheetId, Placed>> = {};
    for (const s of sheets) at[s.id] = { x: s.card?.x ?? s.x ?? 0, shut: s.state !== 'open' };
    const was = before.current;
    const why: Cause = was && was.arr !== p.arr ? 'move' : cause.current;
    before.current = { arr: p.arr, at };
    cause.current = null;
    if (!was || !why || dragging || motionLevel() === 'off' || typeof Element.prototype.animate !== 'function') return;
    const m = why === 'reset' ? SHEET_RESET : why === 'fold' ? SHEET_FOLD : SHEET_MOVE;
    const { ms: dur, easing } = m;
    for (const [id, el] of places.current) {
      const a = was.at[id];
      const b = at[id];
      if (!b) continue;
      if (!a) {
        // a sheet arriving: from 60 to the right for a second chat (E5), and a fade
        el.animate([{ transform: id === 'chat' ? 'translateX(60px)' : 'none' }, { transform: 'none' }], { duration: dur, easing });
        el.animate([{ opacity: 0 }, { opacity: 1 }], { duration: m.arriveMs, easing });
        continue;
      }
      if (a.x !== b.x) {
        el.classList.add('is-moving');
        el.animate([{ transform: `translateX(${a.x - b.x}px)` }, { transform: 'none' }], { duration: dur, easing }).finished.then(
          () => el.classList.remove('is-moving'),
          () => el.classList.remove('is-moving'),
        );
      }
      if (a.shut !== b.shut) {
        // tucking shows the edge; opening fades the sheet's content in at its new form (E2, E3, E4)
        const shown = b.shut ? [el.nextElementSibling].filter(e => e?.classList.contains('shell-edge') || e?.classList.contains('shell-bar')) : [...(el.firstElementChild?.children ?? [])];
        for (const c of shown) c?.animate([{ opacity: 0 }, { opacity: 1 }], { duration: m.fadeMs, delay: b.shut ? 0 : m.fadeDelayMs, easing, fill: 'backwards' });
      }
    }
  });

  if (cards || !stretch) {
    // the phone: no trail (each page's head has its one way back) and a call is the page (phone/notes.md). A teammate's
    // own page: their page at the back, their chat the card over it. An agent's opens on its chat (`chatFirst`); any
    // other's chat waits behind the Agent icon, so the page shows, unless the address asks for the chat.
    const tucked = p.arr === 'agent';
    const bar = { faces: { count: p.marks?.inbox, chat: p.marks?.chat, thread: p.marks?.thread, tico: p.marks?.tico }, onSearch: p.onSearch, inbox: p.inbox, onCloseChat: p.onCloseChat } as const;
    if (p.arr === 'agent' && p.widgets)
      return (
        <CardsContext value={cards}>
          <PhoneCards page={p.widgets} tico={p.tico} menu={p.menu} chat={p.page} tucked={!p.chatFirst} chatKey={p.pageKey} split={p.split} {...bar} />
        </CardsContext>
      );
    // the page's Agent bar waits behind the Agent icon with its owner's face, folded or open as the page's fold says (a
    // phone is never wide). While the window is a phone's (`mode`, held to 800 coming back from one) an ask from them
    // does not raise it: it waits on a task or their Home, and the page stays up. A computer's window here (narrow, the
    // open bar squeezing the page) keeps it up, as its sheets would. Raising it or putting it down is kept as that
    // fold; what the fold or an ask did by itself is not.
    const owner = p.bar && p.chat ? p.bar : null;
    const lip = !!owner && barFolded(owner.fold, mode !== 'cards' && owner.ask, false);
    const onCard = (next: PhoneCard) => {
      const was = card.current;
      card.current = next;
      if (!owner) return;
      if (next === 'chat' && was !== 'chat' && lip) owner.onFold(false);
      // Forward to a menu-selected board can put the chat down automatically.
      else if (next === 'none' && was === 'chat' && !lip && !owner.boardFirst) owner.onFold(true);
    };
    return (
      <CardsContext value={cards}>
        <PhoneCards
          page={
            <>
              {/* the section's strip of pages over each of them, as on a computer (nothing on any other page) */}
              {p.desk?.strip}
              {p.page}
            </>
          }
          tico={p.tico}
          menu={p.menu}
          chat={p.arr === 'call' ? undefined : p.chat}
          tucked={tucked || lip || owner?.boardFirst}
          chatKey={owner?.address}
          onCardChange={onCard}
          front={p.arr === 'call' ? p.pageKey : undefined}
          labels={owner ? { chat: owner.name } : undefined}
          faces={{ ...bar.faces, ...(owner && { chat: owner.face }) }}
          onSearch={p.onSearch}
          inbox={p.inbox}
          onCloseChat={owner ? undefined : p.onCloseChat}
        />
      </CardsContext>
    );
  }

  const content = (s: SheetLayout) => {
    switch (s.id) {
      case 'tico':
        return p.tico;
      case 'menu':
        // tucked, the menu draws once, as the rail in its bar: its place keeps only the card under the bar
        return s.state === 'open' ? p.menu : <div className="pane nav" />;
      case 'chat':
        return s.id === stretch.id ? p.page : p.chat;
      case 'panel':
        return p.panel;
      case 'widgets':
        return p.widgets;
      case 'side':
        return p.side;
      default:
        return p.page;
    }
  };
  const mark = (id: Exclude<SheetId, 'tico' | 'menu'>) => (id === 'chat' && bar ? bar.face : <Icon name={EDGE_ICON[id]} />);
  const top = sheets.length + 1; // the handles sit over every sheet
  const openIds = sheets.filter(s => s.state === 'open').map(s => s.id).join(' ');
  const merged = !!find('menu')?.merged;
  const controlsOf = (s: SheetLayout, folded = false): SheetControls => ({
    id: s.id,
    state: s.state,
    peek: forward === s.id,
    folded,
    canFold: !!s.canFold,
    toggleFold: e => onPress(s.id, viaOf(e)),
    close: s.id === 'chat' && p.arr === 'chat' && !bar ? p.onCloseChat : s.id === 'panel' ? p.onClosePanel : undefined,
    tucked: [],
  });
  const openTico = (e?: MouseEvent) => {
    onPress('tico', viaOf(e));
    typeToTico();
  };
  // a press on Tico's part of the bar that lands on nothing of its own opens Tico, as its edge did
  const onTicoPart = (e: MouseEvent<HTMLDivElement>) => {
    if (e.target === e.currentTarget) openTico(e);
  };
  /* Tico's and the menu's thin bar (J1c): Tico's Dot and what waits on you on top, the menu's folded rail below it,
     after a hairline. Each alone is its own bar in its place; both tucked, one bar on Tico's edge. */
  const barOf = (s: SheetLayout) => {
    const menu = s.id === 'menu' ? s : merged ? find('menu') : undefined;
    return (
      <div className="shell-bar" style={{ left: s.x ?? 0, zIndex: s.z }} data-bar={menu && s.id === 'tico' ? 'tico menu' : s.id}>
        {s.id === 'tico' ? (
          <div className="shell-bar-tico" onClick={onTicoPart}>
            <button className="shell-bar-dot" type="button" data-edge="tico" aria-label="Open Tico" title="Open Tico" onClick={openTico}>
              <Dot size={TICO_MARK} />
            </button>
          </div>
        ) : null}
        {menu && s.id === 'tico' ? <hr className="shell-bar-rule" /> : null}
        {menu ? (
          <div className="shell-bar-menu" data-edge="menu">
            <SheetContext value={controlsOf(menu, true)}>{p.menu}</SheetContext>
          </div>
        ) : null}
      </div>
    );
  };
  const title = p.trail || p.titleBar;

  return (
    <CardsContext value={cards}>
    <OpenSheetsContext value={openIds}>
    <div className={title ? 'app-tico shell-frame has-trail' : 'app-tico shell-frame'} data-arrangement={p.arr}>
      {title ? (
        <header className="shell-title">
          {p.titleBar ? <TitleTrail value={p.trail ? <Trail parts={p.trail} /> : null}>{p.titleBar}</TitleTrail> : p.trail ? <Trail parts={p.trail} /> : <span />}
        </header>
      ) : null}
      {sheets.map((s, i) => {
        const shut = s.state !== 'open';
        const card = s.card ?? { x: s.x ?? 0, width: s.width };
        const x = s.x ?? card.x;
        const under = x - card.x;
        const style = { left: card.x, width: card.width, zIndex: s.z } as CSSProperties & Record<'--under', string>;
        if (under > 0) style['--under'] = `${under}px`;
        const id = s.id;
        return (
          <Fragment key={s.id}>
            <div
              ref={el => {
                if (el) places.current.set(s.id, el);
                else places.current.delete(s.id);
              }}
              className="shell-place"
              style={style}
              inert={shut}
              aria-hidden={shut || undefined}
              data-shut={shut || undefined}
              data-under={under > 0 || undefined}
              data-sheet={s.id}
              data-target={`sheet:${s.id}`}
            >
              <SheetContext value={controlsOf(s)}>{content(s)}</SheetContext>
            </div>
            {!shut || s.merged ? null : id === 'tico' || id === 'menu' ? (
              barOf(s)
            ) : (
              <button
                className="shell-edge"
                type="button"
                style={{ left: x, zIndex: s.z }}
                data-first={i === 0 || undefined}
                data-edge={id}
                aria-label={`Open ${id === 'chat' && bar ? bar.name : NAME[id]}`}
                title={`Open ${id === 'chat' && bar ? bar.name : NAME[id]}`}
                onClick={e => onPress(id, viaOf(e))}
              >
                <span className="shell-edge-mark">{mark(id)}</span>
                <span className="shell-edge-name">{id === 'chat' && bar ? bar.name : EDGE_NAME[id]}</span>
              </button>
            )}
          </Fragment>
        );
      })}
      {sheets
        .map((s, i) => {
          const right = i > sheets.findIndex(o => o.id === stretch.id);
          // In the gap to its open neighbour on the stretching sheet's side. Tico beside the menu's rail has no gap: its
          // handle sits on the seam, mostly over Tico and clear of the rail.
          const seam = s.id === 'tico' && sheets[i + 1]?.state !== 'open';
          const shown = s.canDrag && (seam || sheets[right ? i - 1 : i + 1]?.state === 'open');
          // the handle being dragged stays while the sheet snaps under, so it keeps the pointer and the drag ends
          return { s, right, seam, keep: s.id !== stretch.id && s.x != null && (shown || dragging === s.id) };
        })
        .filter(h => h.keep)
        .map(({ s, right, seam }) => {
          const dir = right ? -1 : 1;
          const x = s.x ?? 0;
          const left = seam ? x + s.width - HANDLE + HANDLE_IN : (right ? x - C.GAP : x + s.width) - HANDLE_IN;
          return (
            <div
              key={`h-${s.id}`}
              className={`shell-handle${dragging === s.id ? ' is-drag' : ''}`}
              data-seam={seam || undefined}
              role="separator"
              tabIndex={0}
              aria-orientation="vertical"
              aria-label={`Resize ${NAME[s.id]}`}
              aria-valuenow={Math.round(s.width)}
              aria-valuemin={s.min}
              aria-valuemax={s.dragMax}
              style={{ left, zIndex: top }}
              onPointerDown={e => onDown(e, s, dir)}
              onPointerMove={onMove}
              onPointerUp={() => endDrag(true)}
              onPointerCancel={() => endDrag(true)}
              onLostPointerCapture={() => drag.current && endDrag(true)}
              onDoubleClick={() => resetOne(s.id)}
              onKeyDown={e => onHandleKey(e, s, dir)}
            />
          );
        })}
    </div>
    </OpenSheetsContext>
    </CardsContext>
  );
}
