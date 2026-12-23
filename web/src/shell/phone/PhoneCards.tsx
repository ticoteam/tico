/* The phone (tico-chat-first-t1.html, pass four): the page, three cards that can stand over it (Tico, the menu, an open
   chat) and one bar at the bottom: Tico's mark, the message box, ≡.
   - The mark brings Tico's card up with the sheet of its threads (tico/threads), where Inbox, Main and search are.
     With the Inbox open (`inbox`) it is the Inbox's tray, amber.
   - The box is the box of what is up: Tico's own (its card reaches down into the bar), an open chat's, the Inbox's
     reply (`.bar-box` on the page); over any other page it stands for Tico's, and a tap brings Tico up typing.
   - ≡ brings the menu up as a sheet over what is up (Search, every page, Team, Threads, Help, the company and you),
     with a way back to the page while a card is up; a tap outside puts it away.
   - A chat that opens over Tico's card (a face under its title) lies over it as a sheet, 45% high; a tap outside or
     its × closes it (`onCloseChat`).
   A task opens over all of it (the task modal). Which card is up is device state: a tap on the bar changes it and adds
   nothing to the history, so Back is navigation only. */
import { useRouter } from '@tanstack/react-router';
import { createContext, use, useEffect, useEffectEvent, useRef, useState } from 'react';
import type { KeyboardEvent, MouseEvent, ReactNode } from 'react';
import { SUPPORT_CHAT } from '@/features/support/routing';
import { DockSlot } from '@/kit/Dock';
import { Icon } from '@/kit/Icon';
import { setOfflineSlot } from '@/kit/OfflineBar';
import { onBack } from '@/kit/Popover';
import { coldOf, keepPlace, openOf, watchKeyboard, type Keys } from '@/lib';
import { Dot } from '@/tico/dot';
import { setThreadSheet, useThreadSheet } from '@/tico/threads/state';
import './phone.css';

/** A link that opens a task over the page (`?task=`, or a task's own address), not a page of its own. */
const opensTask = (a: HTMLAnchorElement): boolean => {
  const search = Object.fromEntries(new URLSearchParams(a.search));
  return !!(openOf(search) ?? coldOf(a.pathname, search));
};

export type PhoneCard = 'none' | 'tico' | 'menu' | 'chat';
type Slot = Exclude<PhoneCard, 'none'>;

export interface PhoneSplit {
  face?: ReactNode;
  name: string;
  settings: boolean;
  onDetails: () => void;
  onSettings: () => void;
}

export interface PhoneCardsProps {
  /** The page that fills the screen above the bar. */
  page: ReactNode;
  /** Tico's card (head with `.tico-head`, chat, `.chat-foot`). */
  tico: ReactNode;
  /** The menu's card. */
  menu: ReactNode;
  /** An open chat: the task's agent, a teammate's DM, a side thread or the page owner's. It turns the Agent icon on only with `chatKey` (the page's own chat). */
  chat?: ReactNode;
  /** The Inbox count, the current chat, a full-page thread and the open Tico conversation. */
  faces?: { count?: ReactNode; chat?: ReactNode; thread?: ReactNode; tico?: ReactNode };
  /** The chat's name, read by screen readers ("Finance Owner"). */
  labels?: { chat?: string };
  /** The chat belongs to the page (an agent's own, the page owner's): it waits behind its icon unless the address names
      a chat (`chat=`) or the person raises it. */
  tucked?: boolean;
  /** Whose chat it is (the Agent bar's page key): when it changes, the chat card is set again from `tucked` and the
      address, even when they are the same as before. A card put down by hand stays down until then. Set only for the
      page's own chat (its owner's, an agent's own page), so it is also what turns the Agent icon on: a chat opened on
      its own (support, a DM by `chat=`) comes up as its card but leaves Agent dimmed, reached again by its own control. */
  chatKey?: string;
  /** Search, from the top of ≡. */
  onSearch?: () => void;
  /** The Inbox is the page: the mark is its tray, and its reply box is the bar's box. */
  inbox?: boolean;
  /** Close the chat the address names (`?chat=`): the × or a tap outside a chat lying over Tico's card. */
  onCloseChat?: () => void;
  onCardChange?: (card: PhoneCard) => void;
  /** A page that comes forward over any card each time this key changes: a call's, by its address (its Leave must show).
      A call is started or joined from a button in Tico's card or the menu's, and only a link puts a card down by itself. */
  front?: string;
  /** Teammate view on a phone: single top bar with name + Chat / Details / Settings icon buttons. */
  split?: PhoneSplit;
}

export interface PhoneCardsControls {
  card: PhoneCard;
  /** The conversation picker lives above the current card so a peek never leaves a DM. */
  picker?: HTMLElement | null;
  raise: (card: Slot) => void;
  tuck: () => void;
  /** A face under Tico's thread title: the chat it opens lies on Tico's card as a sheet. */
  overTico: () => void;
}

/** Tico's mark on the bar (the desktop's is TICO_MARK, 22). */
const PHONE_MARK = 20;

const Ctx = createContext<PhoneCardsControls | null>(null);
/** Inside the phone cards: which card is up, and a way to raise or tuck one (a close button, Tico dropping its card
    before it changes the page). Null on a desktop layout. */
export const usePhoneCards = () => use(Ctx);

/* The shell's fold for a sheet (Frame `foldSheet`, the `shell.fold` action) while the phone's cards are drawn: Tico's
   card comes up or goes down. Other sheets have no card of their own here. */
let foldHand: ((sheet: string, folded?: boolean) => void) | null = null;
export function foldPhoneCard(sheet: string, folded?: boolean): void {
  foldHand?.(sheet, folded);
}

/* A field the keyboard types into. A checkbox, a radio or a select takes focus too, but brings no keys up, so the bar
   stays for them. An input's `type` property is the normalized one: an empty or unknown attribute reads as "text". */
const TEXT_INPUTS = new Set(['text', 'search', 'email', 'url', 'tel', 'password', 'number']);
const typedIn = (f: HTMLElement) =>
  f instanceof HTMLTextAreaElement ||
  (f instanceof HTMLInputElement && TEXT_INPUTS.has(f.type)) ||
  f.matches('[contenteditable]:not([contenteditable="false"])');

/** A chat's scroller to its newest message. A virtual list draws and measures the rows it comes to, and grows as it
    does, so it is put at its end again on each frame until it stays there. */
function toLatest(scrollers: HTMLElement[], frames = 12): void {
  let moved = false;
  for (const s of scrollers)
    if (s.scrollHeight - s.scrollTop - s.clientHeight > 1) {
      s.scrollTop = s.scrollHeight;
      moved = true;
    }
  if (moved && frames > 1) requestAnimationFrame(() => toLatest(scrollers, frames - 1));
}

/** One icon on the bar: no words, its name read by screen readers; the one for what is on screen is marked current. */
function Tab({ name, label, on = false, onClick, children }: { name: string; label: string; on?: boolean; onClick?: () => void; children: ReactNode }) {
  return (
    <button className={`tab tab-${name}`} type="button" aria-label={label} title={label} aria-current={on || undefined} onClick={onClick}>
      {children}
    </button>
  );
}

export function PhoneCards({ page, tico, menu, chat, faces = {}, labels = {}, tucked = false, chatKey, onSearch, inbox = false, onCloseChat, onCardChange, front, split }: PhoneCardsProps) {
  const router = useRouter({ warn: false });
  // a chat that opens comes up and one that ends goes down. An address that already names one (a shared link, a
  // reload) opens on it. A page's own chat (`tucked`) waits behind its icon unless the address names a chat.
  const second = !!chat;
  // Tico support's word is not a chat here: its popover floats over the cards (routes/__root SupportPop)
  const named = () => {
    const c = new URLSearchParams(router ? router.state.location.searchStr : window.location.search).get('chat');
    return !!c && c !== SUPPORT_CHAT;
  };
  const comesUp = () => second && (!tucked || named());
  const [card, setCard] = useState<PhoneCard>(() => (comesUp() ? 'chat' : 'none'));
  // the card left in view under a sheet: Tico's (or a chat's) under the menu, Tico's under a chat opened over it
  const [under, setUnder] = useState<Slot | null>(null);
  const threadsUp = useThreadSheet();
  const root = useRef<HTMLDivElement>(null);
  const [picker, setPicker] = useState<HTMLElement | null>(null);
  const [dock, setDock] = useState<HTMLElement | null>(null);
  // the app's one offline bar stands right above the bar of icons unless a box is being typed in
  const [offSlot, setOffSlot] = useState<HTMLElement | null>(null);
  useEffect(() => {
    if (!offSlot) return;
    setOfflineSlot('bar', offSlot);
    return () => setOfflineSlot('bar', null, offSlot);
  }, [offSlot]);

  const [seen, setSeen] = useState(second);
  const [wasTucked, setWasTucked] = useState(tucked);
  const [wasKey, setWasKey] = useState(chatKey);
  const [wasFront, setWasFront] = useState(front);
  const [stayPage, setStayPage] = useState(false);
  if (seen !== second) {
    setSeen(second);
    if (comesUp()) {
      // a chat opened from Tico's card (a face under its title) lies over it
      setUnder(card === 'tico' ? 'tico' : null);
      setCard('chat');
    } else if (card === 'chat') {
      setCard(under ?? 'none');
      setUnder(null);
    }
  } else if ((wasTucked !== tucked || wasKey !== chatKey) && second) {
    // a page's own chat follows its page both ways, unless the Details toggle just cleared ?tab=settings on this teammate
    if (stayPage) {
      setStayPage(false);
    } else if (comesUp()) {
      setCard('chat');
      // a face's chat taking the place of the one in its sheet stays a sheet over Tico
      setUnder(card === 'chat' && under === 'tico' ? 'tico' : null);
    } else if (card === 'chat') setCard('none');
  }
  if (wasTucked !== tucked) setWasTucked(tucked);
  if (wasKey !== chatKey) setWasKey(chatKey);
  if (wasFront !== front) {
    setWasFront(front);
    if (front && card !== 'none') {
      setCard('none');
      setUnder(null);
    }
  }

  // ---------- focus and the callback: everything that follows a change of card ----------
  const was = useRef<PhoneCard>('none');
  // a card put down with the focus in it gives the focus back to the bar. Decided before it goes: a box in a card turned
  // inert can lose the focus (the browser's fix-up) before the effect below runs.
  const giveBack = useRef(false);
  // the control that raised what is up (≡, the mark, a row in a card): the focus goes back to it
  const opener = useRef<HTMLElement | null>(null);
  const noteOpener = () => {
    const el = document.activeElement as HTMLElement | null;
    // a control in the bar or on the page; a box in a card (Tico's, just focused) is not one to go back to
    if (el && el !== document.body && !el.closest('.phone > .ly')) opener.current = el;
  };
  useEffect(() => {
    const prev = was.current;
    const back = giveBack.current;
    giveBack.current = false;
    if (prev === card) return;
    was.current = card;
    onCardChange?.(card);
    const el = root.current;
    if (!el) return;
    const up = card === 'none' ? null : el.querySelector<HTMLElement>(`:scope > .ly-${card}`);
    // the control that raised it is for this putting down alone, whether or not the focus goes back to it
    const invoker = up ? null : opener.current;
    if (!up) opener.current = null;
    // a card that came up with the cursor already in it (Tico's box, from the bar) keeps it there
    if (up && !up.contains(document.activeElement)) up.focus({ preventScroll: true });
    else if (!up && prev !== 'none' && (back || el.querySelector(`:scope > .ly-${prev}`)?.contains(document.activeElement))) {
      // the control that raised it, while it is still there to take it; else the tab of what is in view now, else the mark
      const tab =
        (invoker?.isConnected && !invoker.closest('[inert]') ? invoker : null) ??
        el.querySelector<HTMLElement>(':scope > .tabbar [aria-current]') ??
        el.querySelector<HTMLElement>(':scope > .tabbar > .tab-tico');
      if (!tab) return;
      // a box typed in kept the bar hidden (data-typing): it is shown first, or the focus does not take. The focusin
      // that follows sets the typing state again from the tab, a field no more.
      delete el.dataset.typing;
      tab.focus({ preventScroll: true });
    }
  }, [card, onCardChange]);

  /* A face's chat (tico/ThreadFaces) as a sheet over Tico's card: at once when a chat is drawn already (the page
     owner's, one named before, this face's again; the address then names the face's), else as it arrives (a chat that
     comes up over Tico's card lies on it). */
  const overTico = () => {
    if (!second) return;
    setUnder('tico');
    setCard('chat');
  };
  const raise = (next: Slot) => {
    if (card === 'none') noteOpener();
    setUnder(next === 'menu' && (card === 'tico' || card === 'chat') ? card : null);
    setCard(next);
  };
  const noteFocus = () => {
    giveBack.current = !!root.current?.querySelector(':scope > .ly.is-up:not([inert])')?.contains(document.activeElement);
  };
  const tuck = () => {
    noteFocus();
    setCard('none');
    setUnder(null);
  };
  // a sheet over a card: the menu goes back to what was under it; a chat over Tico's card closes (it is the address's)
  const sheet = card === 'menu' || (card === 'chat' && under === 'tico');
  const putAway = () => {
    if (card === 'chat' && under === 'tico' && onCloseChat) return onCloseChat();
    if (!sheet) return tuck();
    noteFocus();
    setCard(under ?? 'none');
    setUnder(null);
  };
  /* Back on a phone puts away what the bar raised, one at a time, as Escape does. A chat is the address's: Back closes it
     through the history. */
  const back = useEffectEvent(() => (threadsUp ? setThreadSheet(false) : putAway()));
  const raised = threadsUp ? 'threads' : card === 'tico' || card === 'menu' ? card : null;
  useEffect(() => (raised ? onBack(() => back()) : undefined), [raised]);
  useEffect(() => {
    foldHand = (sheet, folded) => {
      if (sheet !== 'tico') return;
      setUnder(null);
      setCard((now) => {
        const up = folded === undefined ? now !== 'tico' : !folded;
        return up ? 'tico' : now === 'tico' ? 'none' : now;
      });
    };
    return () => {
      foldHand = null;
    };
  }, []);
  // pending focus into Tico's composer when tapped before lazy TicoChat has mounted its textarea
  const focusTicoBox = useRef(false);
  /* Tico from the bar: its card comes up at its latest message with the cursor in its box. iOS raises the keyboard
     only for a focus() inside the tap's own handler, so the box (drawn all along, out of reach while the card is down)
     is let out and focused here, before the card moves; on first open while TicoChat lazy-mounts, focus transfers on mount. */
  const typeToTico = () => {
    noteOpener();
    const ly = root.current?.querySelector<HTMLElement>(':scope > .ly-tico');
    const box = ly?.querySelector<HTMLElement>('.composer textarea, textarea, [contenteditable="true"]');
    if (ly && box) {
      focusTicoBox.current = false;
      ly.inert = false;
      ly.classList.add('is-up'); // seen, or the focus does not take
      box.focus({ preventScroll: true });
    } else {
      focusTicoBox.current = true;
    }
    toLatest([...(ly?.querySelectorAll<HTMLElement>('[data-scroll], .chat-body') ?? [])]);
    raise('tico');
  };
  useEffect(() => {
    if (card !== 'tico') {
      focusTicoBox.current = false;
      return;
    }
    if (!focusTicoBox.current) return;
    const ly = root.current?.querySelector<HTMLElement>(':scope > .ly-tico');
    if (!ly) return;
    const focusBox = () => {
      if (!focusTicoBox.current || ly.inert) return false;
      const box = ly.querySelector<HTMLElement>('.composer textarea, textarea, [contenteditable="true"]');
      if (!box) return false;
      focusTicoBox.current = false;
      box.focus({ preventScroll: true });
      toLatest([...ly.querySelectorAll<HTMLElement>('[data-scroll], .chat-body')]);
      return true;
    };
    if (focusBox()) return;
    const ob = new MutationObserver(() => {
      if (focusBox()) ob.disconnect();
    });
    ob.observe(ly, { childList: true, subtree: true, attributes: true, attributeFilter: ['inert'] });
    return () => ob.disconnect();
  }, [card]);
  /* The picker can open over a conversation without changing it or losing the draft. */
  const toThreads = () => {
    focusTicoBox.current = false;
    if (threadsUp) return setThreadSheet(false);
    setThreadSheet(true);
    if (card !== 'chat' && !(card === 'none' && faces.thread)) raise('tico');
  };
  const toggleMenu = () => {
    setThreadSheet(false);
    if (card === 'menu') putAway();
    else raise('menu');
  };
  // the Inbox is the mode while its page shows: the mark is its tray
  const tray = inbox && card === 'none';

  // ---------- the keyboard: the card being typed in rides it and keeps its last line in view ----------
  useEffect(() => {
    const el = root.current;
    if (!el) return;
    let keys: Keys = { kb: 0, top: 0, up: false };
    // the field a keyboard was measured up for: once those keys go down with the field still focused, typing is over
    let raisedFor: Element | null = null;
    let blur = 0;
    let frame = 0;
    let lastLayout = '';
    const update = (panned: boolean) => {
      const active = document.activeElement;
      const focused = active instanceof HTMLElement && el.contains(active) && typedIn(active);
      if (!focused) raisedFor = null;
      else if (keys.up) raisedFor = active;
      else if (raisedFor !== active) raisedFor = null;
      // typing is the focus alone: some iPhones never report the keyboard through visualViewport (#3562), and the bar
      // must still go. Where the keyboard was measured up for this field, its closing ends typing even though the field
      // keeps the focus. The measurement only lifts what is typed in above the keys.
      const closed = focused && raisedFor === active && !keys.up;
      const inside = focused && !closed;
      const ly = inside ? active.closest<HTMLElement>('.ly[data-slot], .ph-dock') : null;
      const where = inside ? (ly?.dataset.slot ?? 'page') : null;
      const lift = !!(where && keys.up);
      const nextKb = lift ? keys.kb : 0;
      const nextTop = lift ? keys.top : 0;
      const layoutKey = `${where ?? ''}|${nextKb}|${nextTop}`;
      if (layoutKey === lastLayout) return;
      lastLayout = layoutKey;
      const holder = where === 'page' ? el.querySelector(':scope > .pg') : ly;
      const settle = keepPlace(holder, panned);
      if (where) el.dataset.typing = where;
      else delete el.dataset.typing;
      el.style.setProperty('--kb', `${nextKb}px`);
      el.style.setProperty('--vv-top', `${nextTop}px`);
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(settle);
    };
    const stop = watchKeyboard((k, panned) => {
      keys = k;
      update(panned);
    });
    const focusMoved = () => update(false);
    let held = false;
    const settled = () => {
      if (held) blur = window.setTimeout(settled, 50);
      else focusMoved();
    };
    const later = () => {
      raisedFor = null; // a field focused again starts a new session, whatever its last keyboard did
      clearTimeout(blur);
      blur = window.setTimeout(settled, 50);
    };
    const hold = (e: Event) => {
      held = e.type === 'pointerdown';
    };
    // A button takes the focus as the finger or the mouse goes down on it: the bar and the keys' room come back once it
    // is let go, or the button moves from under it and the press is lost.
    const focusCame = (e: FocusEvent) => (typedIn(e.target as HTMLElement) ? focusMoved() : later());
    el.addEventListener('focusin', focusCame);
    el.addEventListener('focusout', later);
    const presses = ['pointerdown', 'pointerup', 'pointercancel'];
    for (const type of presses) window.addEventListener(type, hold, true);
    return () => {
      stop();
      clearTimeout(blur);
      cancelAnimationFrame(frame);
      el.removeEventListener('focusin', focusCame);
      el.removeEventListener('focusout', later);
      for (const type of presses) window.removeEventListener(type, hold, true);
    };
  }, []);

  const onKeyDown = (e: KeyboardEvent<HTMLDivElement>) => {
    if (e.key === 'Escape' && !e.defaultPrevented && (threadsUp || card !== 'none')) {
      e.preventDefault();
      if (threadsUp) setThreadSheet(false);
      else putAway();
    }
  };

  // a page opened from a card (a place in the menu, a page linked in a chat): the card goes down and the page comes
  // forward. A task (an approval card, a tracked task in Tico's) opens over everything, the card left as it is for its
  // Close; a link marked `data-stay` changes what the card holds, so it stays up too.
  const onCardClick = (e: MouseEvent<HTMLElement>) => {
    const a = (e.target as HTMLElement).closest<HTMLAnchorElement>('a[href]');
    if (!a || a.target || a.origin !== location.origin || a.closest('[data-stay]')) return;
    if (opensTask(a)) return;
    tuck();
  };

  const cardOf = (s: Slot, content: ReactNode, label: string) => {
    const up = card === s;
    // the card under a sheet stays in view, out of reach
    const seenUnder = under === s;
    return (
      <section
        className={`ly ly-${s}${up || seenUnder ? ' is-up' : ''}${up && sheet ? ' is-sheet' : ''}`}
        data-slot={s}
        role={up ? 'dialog' : undefined}
        aria-label={label}
        tabIndex={up ? -1 : undefined}
        inert={!up || threadsUp}
        onClickCapture={onCardClick}
      >
        {content}
      </section>
    );
  };

  const showSplit = !!split && !!chat;
  const onChat = card === 'chat' || under === 'chat';
  const onTico = card === 'tico' || under === 'tico';
  const mark = onChat ? faces.chat : onTico ? faces.tico : faces.thread;
  const chatName = onChat && !!mark && (split?.name ?? labels.chat);
  const markLabel = chatName ? `Conversations with ${chatName}` : mark && !onTico ? 'Conversations' : 'Tico';
  const onSettings = !onChat && !!split?.settings;
  const onDetails = !onChat && !split?.settings;
  return (
    <Ctx value={{ card, raise, tuck, overTico, picker }}>
      <DockSlot value={dock}>
        <div ref={root} className="phone" data-card={card} data-under={under ?? undefined} data-sheet={sheet ? '' : undefined} data-tray={tray ? '' : undefined} data-split={showSplit ? '' : undefined} onKeyDown={onKeyDown}>
          {showSplit && split && (
            <header className="ph-split" inert={threadsUp || card === 'tico' || card === 'menu' || undefined}>
              <div className="ph-split-who">
                {split.face}
                <b className="ph-split-name" title={split.name}>
                  {split.name}
                </b>
              </div>
              <div className="ph-split-seg" role="tablist" aria-label="Teammate view">
                <button
                  type="button"
                  role="tab"
                  className={onChat ? 'ph-split-tab is-on' : 'ph-split-tab'}
                  aria-label="Chat"
                  title="Chat"
                  aria-selected={onChat}
                  onClick={() => {
                    setStayPage(false);
                    raise('chat');
                  }}
                >
                  <Icon name="message" />
                </button>
                <button
                  type="button"
                  role="tab"
                  className={onDetails ? 'ph-split-tab is-on' : 'ph-split-tab'}
                  aria-label="Details"
                  title="Details"
                  aria-selected={onDetails}
                  onClick={() => {
                    if (split.settings) {
                      setStayPage(true);
                      split.onDetails();
                    }
                    tuck();
                  }}
                >
                  <Icon name="panel" />
                </button>
                <button
                  type="button"
                  role="tab"
                  className={onSettings ? 'ph-split-tab is-on' : 'ph-split-tab'}
                  aria-label="Settings"
                  title="Settings"
                  aria-selected={onSettings}
                  onClick={() => {
                    setStayPage(false);
                    if (!split.settings) split.onSettings();
                    tuck();
                  }}
                >
                  <Icon name="gear" />
                </button>
              </div>
            </header>
          )}
          <div className="pg" inert={threadsUp || card !== 'none'}>
            {page}
          </div>
          {chat
            ? cardOf(
                'chat',
                <>
                  {chat}
                  {card === 'chat' && under === 'tico' && (
                    <button type="button" className="ib ph-x" aria-label="Close" title="Close" onClick={putAway}>
                      <Icon name="close" />
                    </button>
                  )}
                </>,
                labels.chat ?? 'Agent',
              )
            : null}
          {cardOf('tico', tico, 'Tico')}
          {sheet && <div className="ph-scrim" aria-hidden="true" onClick={putAway} />}
          {cardOf(
            'menu',
            <>
              <span className="ph-grab" aria-hidden="true" />
              <div className="ph-menu-top nav-items">
                {onSearch && (
                  <button
                    type="button"
                    className="nav-item ph-search"
                    onClick={() => {
                      tuck();
                      onSearch();
                    }}
                  >
                    <Icon name="search" />
                    <span className="nav-label">Search</span>
                  </button>
                )}
                {/* the page under Tico's card or a chat: back to it as it was, with no navigation */}
                {under && (
                  <button type="button" className="nav-item" onClick={tuck}>
                    <Icon name="chevron" className="flip" />
                    <span className="nav-label">Back to page</span>
                  </button>
                )}
              </div>
              {menu}
            </>,
            'Menu',
          )}
          {/* what holds the bottom (a task's decision, kit Dock): above the bar, outside the page and the cards, so it is
              in reach with the chat up */}
          <div className="ph-dock" data-slot="dock" ref={setDock} inert={threadsUp} />
          <div className="ph-offline offbar-slot" ref={setOffSlot} />
          <div className="ph-picker" ref={setPicker} />
          <nav className="tabbar" aria-label="Bar">
            {tray ? (
              <Tab name="tico" label="Inbox" on onClick={toThreads}>
                <Icon name="inbox" />
                {faces.count ? <span className="tab-n">{faces.count}</span> : null}
              </Tab>
            ) : (
              <Tab name="tico" label={markLabel} on={threadsUp} onClick={toThreads}>
                {mark ?? <Dot size={PHONE_MARK} />}
              </Tab>
            )}
            {/* Tico's box while what is up has none of its own: a tap brings Tico up, typing */}
            <button type="button" className="tab-box" aria-label="Message Tico" inert={threadsUp} onClick={typeToTico}>
              Message Tico
            </button>
            <Tab name="menu" label="Menu" on={card === 'menu'} onClick={toggleMenu}>
              <Icon name="list" />
            </Tab>
          </nav>
        </div>
      </DockSlot>
    </Ctx>
  );
}
