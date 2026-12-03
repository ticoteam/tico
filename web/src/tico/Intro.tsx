import { useQuery } from '@tanstack/react-query';
import { useLocation, useRouterState } from '@tanstack/react-router';
import { useEffect, useRef, useState, useSyncExternalStore } from 'react';
import { createPortal } from 'react-dom';
import { ticoRoomQuery } from '@/conversation';
import { configQuery, meQuery, useActor } from '@/data';
import { needsSetup } from '@/features/start/routing';
import { useAnswering } from './Chips';
import { chatInView, INTROS, introKey, isPhone, nextBeat, nowBeat, nowSaid, nowShown, play, replayCount, reset, setHere, sheetsNow, stop, subscribe, teamWho } from './intros';
import { introsSeenQuery, markIntroSeen, ticoPowerQuery } from './queries';
import './intro.css';

/* A page's first-visit intro (intros.ts), mounted once beside the frame. It waits for a quiet moment (the address
   settled, setup not owed or open, Tico not answering, and Tico's chat in view: its sheet open on a computer, its card
   up on a phone), then Tico says the page's line as a plain message in its chat (TicoSheet draws `useIntroLines` among
   its messages) and, on a computer, its spotlights point at the page. The page is marked seen as it is said. Nothing
   is drawn over Tico's box or the page, nothing in it is a button, and it never sends anything. Agents never get one. */

/** How long a spotlight stays on its element. */
export const SPOT_MS = 1800;
/** How long a beat waits for its element to draw (a list still reading) before it is skipped. */
const FIND_MS = 1000;

const useShown = () => useSyncExternalStore(subscribe, nowShown, nowShown);
const useBeat = () => useSyncExternalStore(subscribe, nowBeat, nowBeat);
const useReplays = () => useSyncExternalStore(subscribe, replayCount, replayCount);

/** What the intros said on this page's life, as Tico's messages for its chat. */
export const useIntroLines = () => useSyncExternalStore(subscribe, nowSaid, nowSaid);

/* The frame marks a tucked sheet's place `data-shut`, a phone the card that is up (`data-card`), and the window's
   layout on the root: what covers the page, kept current. */
function watchSheets(fn: () => void) {
  const mo = new MutationObserver(fn);
  mo.observe(document.documentElement, { attributes: true, attributeFilter: ['data-layout'] });
  mo.observe(document.body, { subtree: true, attributes: true, attributeFilter: ['data-shut', 'data-card'] });
  return () => mo.disconnect();
}
const useSheets = () => useSyncExternalStore(watchSheets, sheetsNow, () => 'shut');

/** Pages whose intro was said this session: a seen mark the server refused never plays one again and again. */
const played = new Set<string>();

/** For tests: a fresh session. */
export function resetIntros(): void {
  played.clear();
  reset();
}

/** The open page's intro key for this person: a teammate's page is an agent's or a person's (never your own). */
function useIntroKey(me: string | undefined): string | null {
  const path = useLocation({ select: (l) => l.pathname });
  const raw = introKey(path);
  // the directory answers a slug, an actor id and a bare person id alike
  const found = useActor(raw === 'who' ? teamWho(path) : undefined);
  if (raw !== 'who') return raw;
  if (found?.kind === 'agent') return 'agent';
  return found?.kind === 'person' && found.id !== me ? 'teammate' : null;
}

export function PageIntro() {
  const me = useQuery(meQuery).data;
  const person = !!me && me.role !== 'agent' && me.id.startsWith('human:');
  const key = useIntroKey(me?.id);
  const setup = useLocation({ select: (l) => !!(l.search as { setup?: unknown }).setup });
  // `/` passes on to Tasks (and to the first run) only once its read is done: nothing plays on the way
  const settled = useRouterState({ select: (s) => s.status === 'idle' && s.resolvedLocation !== undefined });
  const config = useQuery({ ...configQuery, enabled: person });
  // the owner's setup is done only when the company's config says so: not before it is read
  const owed = me?.role === 'owner' && (!config.isSuccess || needsSetup(config.data));
  const seen = useQuery({ ...introsSeenQuery, enabled: person });
  const room = useQuery({ ...ticoRoomQuery, enabled: person }).data;
  const on = useQuery({ ...ticoPowerQuery, enabled: person }).data?.available !== false;
  const busy = useAnswering(on ? room : null);
  const shown = useShown();
  const replays = useReplays();
  const inView = chatInView(useSheets(), on && !!room);
  const quiet = person && settled && !busy && !setup && !owed;

  useEffect(() => setHere(person ? key : null), [person, key]);

  // leaving the page ends its spotlights (read from the store: this page's own may have started in this commit)
  useEffect(() => {
    const now = nowShown();
    if (now && now.key !== key) stop();
  }, [shown, key]);

  // first visit: once the page and Tico are quiet and Tico's chat is in view
  const fresh = !!key && quiet && inView && !!seen.data && !seen.data[key] && !played.has(key);
  useEffect(() => {
    if (!fresh || !key || played.has(key)) return;
    played.add(key);
    play(key);
    void markIntroSeen(key).catch(() => undefined);
  }, [fresh, key]);

  // "Show me how this works": the open page's again, now
  const asked = useRef(replays);
  useEffect(() => {
    if (replays === asked.current) return;
    asked.current = replays;
    if (!key || !person) return;
    // a replay before the first visit's is the first: said once, and seen
    if (!played.has(key)) void markIntroSeen(key).catch(() => undefined);
    played.add(key);
    play(key);
  }, [replays, key, person]);

  if (!shown || shown.key !== key || isPhone()) return null;
  return <Spotlight key={shown.at} page={shown.key} />;
}

interface Box {
  top: number;
  left: number;
  width: number;
  height: number;
}

/** Where an element shows: nothing inside a tucked sheet (`data-shut`, `inert`) or with no size. */
function boxOf(el: Element): Box | null {
  if (el.closest('[data-shut],[inert]')) return null;
  const r = el.getBoundingClientRect();
  return r.width > 0 && r.height > 0 ? { top: r.top, left: r.left, width: r.width, height: r.height } : null;
}
/** The first match that shows. */
function find(sel: string): Element | null {
  for (const el of document.querySelectorAll(sel)) if (boxOf(el)) return el;
  return null;
}
const same = (a: Box | null, b: Box | null) => a === b || (!!a && !!b && a.top === b.top && a.left === b.left && a.width === b.width && a.height === b.height);

/** The spotlight on the beat now: a ring around its element with the beat's words, over the page, never in the way. */
function Spotlight({ page }: { page: string }) {
  const n = useBeat();
  const beat = n >= 0 ? INTROS[page]?.beats?.[n] : undefined;
  const [box, setBox] = useState<Box | null>(null);
  useEffect(() => {
    if (!beat) return;
    let el: Element | null = null;
    let next: ReturnType<typeof setTimeout> | undefined;
    const measure = () => {
      const b = el ? boxOf(el) : null;
      setBox((was) => (same(was, b) ? was : b));
    };
    const start = (found: Element) => {
      el = found;
      measure();
      next = setTimeout(nextBeat, SPOT_MS);
    };
    // drawn now, or within FIND_MS (a list still reading); else the beat is skipped
    const now = find(beat.sel);
    const mo = new MutationObserver(() => {
      const found = find(beat.sel);
      if (!found) return;
      mo.disconnect();
      clearTimeout(giveUp);
      start(found);
    });
    const giveUp = now ? undefined : setTimeout(() => (mo.disconnect(), nextBeat()), FIND_MS);
    if (now) start(now);
    else mo.observe(document.body, { subtree: true, childList: true, attributes: true });
    window.addEventListener('resize', measure);
    window.addEventListener('scroll', measure, true);
    return () => {
      mo.disconnect();
      clearTimeout(giveUp);
      clearTimeout(next);
      window.removeEventListener('resize', measure);
      window.removeEventListener('scroll', measure, true);
      setBox(null);
    };
  }, [beat]);
  if (!beat || !box) return null;
  const pad = 4;
  // the words stay on screen: inside the ring's foot when there is no room under it, flush right near the right edge
  const inside = box.top + box.height + 44 > window.innerHeight;
  const end = box.left + 280 > window.innerWidth;
  return createPortal(
    <div className="intro-spot" aria-hidden style={{ top: box.top - pad, left: box.left - pad, width: box.width + pad * 2, height: box.height + pad * 2 }}>
      <span className="intro-spot-label" data-in={inside || undefined} data-end={end || undefined}>
        {beat.label}
      </span>
    </div>,
    document.body,
  );
}
