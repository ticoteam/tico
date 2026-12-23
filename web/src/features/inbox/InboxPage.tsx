import { useInfiniteQuery, useQuery, useQueryClient } from '@tanstack/react-query';
import { Suspense, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { refusalFor } from '@/actions';
import { meQuery, threadLost, useNaming } from '@/data';
import { askOf, decisionShownQuery, emailOf, moveTask as moveTaskApi, stepsOf, taskDetailQuery } from '@/features/task/exports';
import { pipelinesQuery } from '@/features/tasks/routing';
import { MenuThreads } from '@/features/threads/exports';
import { asksOf, catchUpQuery } from '@/features/threads/routing';
import { Button } from '@/kit/Button';
import { Dialog } from '@/kit/Dialog';
import { IconButton } from '@/kit/IconButton';
import { Link } from '@/kit/Link';
import { Menu as Drop, MenuItem, MenuRule, MenuSub } from '@/kit/Menu';
import { useCards } from '@/kit/Popover';
import { SkeletonRows, useHeld } from '@/kit/Skeleton';
import { toast } from '@/kit/Toast';
import { hasOpenModal, OPEN_DIALOG_SELECTOR } from '@/lib/keyboard';
import { motionLevel } from '@/motion';
import { PageHead, ReadFault } from '@/pagekinds';
import { readPref, writePref } from '@/prefs';
import { useCommits } from './commits';
import { HiddenDrawer } from './HiddenDrawer';
import { isDocumentApproval } from './InboxCard';
import { InboxDeck, SnoozeButton } from './InboxDeck';
import { InboxList } from './InboxList';
import { appendRuleLine, ruleCueForItem, RULES_MAX } from './mailFormat';
import { groupMatchingThreads } from './matchingThreads';
import { MobileCloseTaskDialog, MobileDetailsDialog, mobileUsesReplyBar } from './MobileInboxItem';
import { PassMenu } from './PassMenu';
import { prefetchCard } from './prefetch';
import { countText, inboxCountQuery, inboxKeys, inboxQuery, inboxQuickQuery, inboxRulesQuery, inboxTidiedQuery, readRules, refreshInbox, rereadInbox, saveRules, type InboxItem, type Lane, type Section } from './queries';
import { ReplyBar } from './ReplyBar';
import { RulesSheet } from './RulesSheet';
import { collapseSendAsks, SendBatchCard } from './SendBatch';
import { Sources } from './Sources';
import { TidiedDrawer } from './TidiedDrawer';
import { answeredHere, bulkArchiveMail, inlineOf, leftCount, markRead, pendingKey, pin, readAfterReply, snooze, snoozeChoices, snoozeTimes, visible, type Pending, type ReadMark, type Triage } from './triage';
import './inbox.css';

/** The next page is read once the card shown is this close to the last one loaded. */
const READ_AHEAD = 5;

/** What a lane an address names narrows the feed to, said under the head. */
const LANE_VIEW: Record<Exclude<Lane, 'all'>, string> = { tasks: 'Tasks only', threads: 'Threads only', mail: 'Mail only' };

const MAIL_STATUS: Record<string, string> = {
  refused: 'Gmail refused to share your mail.',
  unavailable: "Gmail didn't answer: your mail will show when it does.",
};

/** A key press meant for the page, not for a box being typed in. */
const typing = (e: KeyboardEvent) => {
  const el = e.target as HTMLElement | null;
  return !!el && (el.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(el.tagName));
};

/* The Inbox: one feed of what waits on the person, one card at a time on one flat sheet, each answered, replied to or
   put aside in the sheet's one row of actions (or by swiping on touch) and the next one shown. The head holds the
   rules icon beside the title, where the person is ("‹ 1 of N ›"), the Sources (what feeds it, each turned on or off
   here), and a ⋯ of Snoozed, Hidden and All threads (every thread, newest first, where the old Threads list was); a
   narrowed or filtered view says so under the head with the way back. The box under the row replies on any card
   (ReplyBar), on a phone in the bar at the foot. The next page is read as the cards near the end.
   J and K flip the cards, 1 to 3 press a card's answers, Z undoes pending triage, all with no motion; a card changed
   by a click fades in (160ms). */
export interface InboxProps {
  /** the lane an address narrows it to (`?lane=`: an old Threads link opens All threads) */
  lane?: Lane;
  /** the section it opens on (`?section=snoozed` or `?section=passed`) */
  section?: Extract<Section, 'main' | 'snoozed' | 'passed'>;
}

export function InboxPage({ lane: openLane = 'all', section: openSection = 'main' }: InboxProps = {}) {
  const [lane, setLane] = useState<Lane>(openLane === 'threads' ? 'all' : openLane);
  const [section, setSection] = useState<Extract<Section, 'main' | 'snoozed' | 'passed'>>(openSection);
  const [everyThread, setEveryThread] = useState(openLane === 'threads');
  const [segmentState, setSegmentState] = useState<{ ref: string; value: 'source' | 'team' }>({ ref: '', value: 'source' });
  const [passOpenFor, setPassOpenFor] = useState<string | null>(null);
  const [expandSends, setExpandSends] = useState(false);
  // a new address (a link followed while the Inbox is open) opens its view again
  const [opened, setOpened] = useState(`${openLane}:${openSection}`);
  if (opened !== `${openLane}:${openSection}`) {
    setOpened(`${openLane}:${openSection}`);
    setLane(openLane === 'threads' ? 'all' : openLane);
    setSection(openSection);
    setEveryThread(openLane === 'threads');
    setPassOpenFor(null);
    setExpandSends(false);
  }
  const [rulesOpen, setRulesOpen] = useState(false);
  const [hiddenOpen, setHiddenOpen] = useState(false);
  const [tidiedOpen, setTidiedOpen] = useState(false);
  const [queueOpen, setQueueOpen] = useState(false);
  const [sourcesOpen, setSourcesOpen] = useState(false);
  const [detailsFor, setDetailsFor] = useState<string | null>(null);
  const [closeTaskFor, setCloseTaskFor] = useState<string | null>(null);
  const [movingTask, setMovingTask] = useState(false);
  const [mobileDock, setMobileDock] = useState<HTMLDivElement | null>(null);
  const mobileDockRef = useCallback((el: HTMLDivElement | null) => {
    setMobileDock((prev) => (prev === el ? prev : el));
  }, []);
  const [railOpen, setRailOpen] = useState(() => readPref<boolean>('inbox.queue.rail', true));
  const [externalFill, setExternalFill] = useState<{ key: string; id: number; text: string } | null>(null);
  const fillSeq = useRef(0);
  const mainRef = useRef<HTMLElement>(null);
  const teachQueue = useRef<Promise<void>>(Promise.resolve());
  const latestRules = useRef<{ text: string; seq: number } | null>(null);
  // every thread's row carries its Dot when it asks the person, as the menu's did
  const { data: catchUp } = useQuery({ ...catchUpQuery, enabled: everyThread });
  const [reprioritizing, setReprioritizing] = useState(false);
  const client = useQueryClient();
  const read = useInfiniteQuery({ ...inboxQuery(lane, section), enabled: !everyThread });
  // The quick read's page (queries.ts drawQuick) stands in while the list's first read is still out, never after.
  const { data: quickPage } = useQuery(inboxQuickQuery(lane, section));
  const { data: badge } = useQuery({ ...inboxCountQuery, enabled: false });
  const { data: tidied } = useQuery({ ...inboxTidiedQuery, enabled: !everyThread });
  const rulesDetail = useQuery({ ...inboxRulesQuery, enabled: rulesOpen });
  const drawQuick = read.isPending && read.isFetching && !!quickPage;
  // A card says who it is from: it waits a moment for the names, so none is first drawn as an id.
  const naming = useHeld(useNaming());
  const opening = naming || read.isPending;
  const pages = useMemo(() => (naming ? undefined : (read.data?.pages ?? (drawQuick && quickPage ? [quickPage] : undefined))), [naming, read.data, drawQuick, quickPage]);
  // A page read after Decide's answers moved the order is the list's first page again (`reset`): slice from the latest
  // reset page immediately in render so stale pre-reset pages never flash before the cache trims.
  const resetAt = pages ? pages.findLastIndex((p, n) => n > 0 && p.reset) : -1;
  const activePages = useMemo(() => (resetAt > 0 && pages ? pages.slice(resetAt) : pages ?? []), [pages, resetAt]);
  const first = activePages[0];
  // Every page carries the person's rules: the page whose read started last has the newest (a next page can land after a
  // reread of the first one failed).
  const rulesRead = pages?.reduce((a, p) => ((p.read_seq ?? 0) > (a.read_seq ?? 0) ? p : a));
  useEffect(() => {
    const restart = resetAt > 0 ? pages?.[resetAt] : undefined;
    if (resetAt > 0 && restart) {
      client.setQueryData(inboxKeys.list(lane, section), {
        pages: pages!.slice(resetAt),
        pageParams: [null, ...(read.data?.pageParams.slice(resetAt + 1) ?? [])],
      });
    }
  }, [resetAt, pages, read.data?.pageParams, client, lane, section]);

  // Triaged here with its write pending, by the version the person saw: out of view until it settles (or Undo).
  const [pending, setPending] = useState<ReadonlyMap<string, Pending>>(new Map());
  // `quick`: the card on screen came from the quick read, so it is held over only if the full read lists it.
  const [touched, setTouched] = useState(false);
  const touch = () => setTouched((was) => was || true);
  const [cursor, setCursor] = useState<{ at: string | null; held: InboxItem | null; last: number; quick?: boolean }>({
    at: null,
    held: null,
    last: 0,
  });
  const viewKey = `${lane}:${section}`;
  // Freeze the deck order during active triage so background rereads never jump "3 of 41" to "17 of 41" under the
  // person. Unfreeze automatically when initial Decide scoring finishes (`scoring: true -> false`), on view change,
  // or on Re-sort (saving rules, or the Rules sheet's Re-sort).
  const [order, setOrder] = useState<{ view: string; refs: string[]; wasScoring: boolean; wasQuick: boolean }>({
    view: viewKey,
    refs: [],
    wasScoring: false,
    wasQuick: false,
  });

  // Each item once: pages read across a move of the order may both hold it.
  const loaded = useMemo(() => {
    const seen = new Set<string>();
    return activePages.flatMap((p) => p.items).filter((i) => !seen.has(i.item_ref) && !!seen.add(i.item_ref));
  }, [activePages]);

  const scoringFinished = order.view === viewKey && order.wasScoring && !first?.scoring;
  // The quick read's cards (tasks and mail, drawn while the full read runs) gave way to the full read. A person who has
  // not touched the deck yet (tapped, hovered, focused or stepped through it) gets the full read's order from its top,
  // silently: its first card may be a thread the quick read could not draw. One who has keeps the card on screen first,
  // the full read's order after it; the Rules sheet's Re-sort adopts the new order.
  const isQuick = !!first?.quick;
  const quickEnded = order.view === viewKey && order.wasQuick && !isQuick;
  const fromTop = quickEnded && !touched;
  const ordered = useMemo(() => {
    if (order.view !== viewKey || order.refs.length === 0 || scoringFinished || fromTop) return loaded;
    const byRef = new Map(loaded.map((i) => [i.item_ref, i]));
    const out: InboxItem[] = [];
    const placed = new Set<string>();
    for (const ref of order.refs) {
      const it = byRef.get(ref);
      if (it) {
        out.push(it);
        placed.add(ref);
      }
    }
    for (const it of loaded) {
      if (!placed.has(it.item_ref)) out.push(it);
    }
    return out;
  }, [loaded, order, viewKey, scoringFinished, fromTop]);

  const listed = useMemo(() => visible(ordered, pending, section), [ordered, pending, section]);
  // The card on screen stays on screen when the Inbox is read again (answers about other items landed and moved them):
  // `cursor.at` names it from its first draw. Moved past the pages loaded, it is kept where it was while the list may
  // still hold it; it goes when the whole list is read without it, its thread is lost, or it is triaged, and the card
  // that took its place shows.
  const { held, last } = cursor;
  const at = fromTop ? null : cursor.at;
  const keep =
    !!held &&
    !cursor.quick &&
    held.item_ref === at &&
    !listed.some((i) => i.item_ref === at) &&
    read.hasNextPage &&
    visible([held], pending, section).length > 0 &&
    !(held.lane === 'threads' && held.thread_id && threadLost(held.thread_id));
  // Main folds threads that carry the same verified ask into one card; the member the cursor names is the one shown.
  const { rawItems, items, batches, matchGroups, folded } = useMemo(() => {
    const raw = keep && held ? [...listed.slice(0, last), held, ...listed.slice(last)] : listed;
    const grouped = section === 'main' && !expandSends ? collapseSendAsks(raw) : { items: raw, batches: [] };
    const rows = section === 'main' ? groupMatchingThreads(grouped.items, at) : grouped.items.map((item) => ({ item, members: [item] }));
    const groups = new Map(rows.filter((r) => r.members.length > 1).map((r) => [r.item.item_ref, r.members] as const));
    return { rawItems: raw, items: rows.map((r) => r.item), batches: grouped.batches, matchGroups: groups, folded: raw.length - rows.length };
  }, [keep, held, listed, last, section, expandSends, at]);
  const selectedBatch = at && batches.find((batch) => batch.some((i) => i.item_ref === at));
  const selectedRef = selectedBatch ? selectedBatch[0]!.item_ref : at;
  const found = items.findIndex((i) => i.item_ref === selectedRef);
  const index = fromTop ? 0 : found >= 0 ? found : Math.min(last, Math.max(0, items.length - 1));
  const current = items[index];
  const sendBatch = batches.find((batch) => batch[0]?.item_ref === current?.item_ref);
  const sendAnchorRef = sendBatch?.[0]?.item_ref;
  const isSendBatchAnchor = !!sendBatch;

  // Keep frozen order and cursor synced only when refs, scoring state, or active item ref/version actually change
  // (never firing on object-identity churn from identical refetches).
  const isScoring = !!first?.scoring;
  const nextOrderRefs = (() => {
    if (quickEnded) {
      const shown = !fromTop && cursor.at && loaded.some((i) => i.item_ref === cursor.at) ? [cursor.at] : [];
      return [...shown, ...loaded.map((i) => i.item_ref).filter((r) => !shown.includes(r))];
    }
    if (order.view !== viewKey || order.refs.length === 0 || scoringFinished) return loaded.map((i) => i.item_ref);
    const inLoaded = new Set(loaded.map((i) => i.item_ref));
    const kept = order.refs.filter((r) => inLoaded.has(r));
    const keptSet = new Set(kept);
    return [...kept, ...loaded.filter((i) => !keptSet.has(i.item_ref)).map((i) => i.item_ref)];
  })();
  const orderSame =
    order.view === viewKey &&
    order.wasScoring === isScoring &&
    order.wasQuick === isQuick &&
    order.refs.length === nextOrderRefs.length &&
    order.refs.every((r, idx) => r === nextOrderRefs[idx]);
  if (!orderSame) setOrder({ view: viewKey, refs: nextOrderRefs, wasScoring: isScoring, wasQuick: isQuick });

  const nextAt = current ? current.item_ref : cursor.at;
  const nextHeld = current ? (rawItems.find((i) => i.item_ref === current.item_ref) ?? current) : cursor.held;
  const sameHeld =
    cursor.held === nextHeld ||
    (!!cursor.held && !!nextHeld && cursor.held.item_ref === nextHeld.item_ref && cursor.held.item_version === nextHeld.item_version);
  const nextQuick = current ? isQuick : cursor.quick;
  if (cursor.at !== nextAt || cursor.last !== index || !sameHeld || !!cursor.quick !== !!nextQuick) {
    setCursor({ at: nextAt, held: nextHeld, last: index, quick: nextQuick });
  }

  const setAt = (next: string | null) => setCursor((prev) => (prev.at === next ? prev : { ...prev, at: next }));
  const restart = () => {
    setTouched(false);
    setCursor({ at: null, held: null, last: 0 });
    setOrder({ view: viewKey, refs: [], wasScoring: false, wasQuick: false });
    setExternalFill(null);
    setExpandSends(false);
  };
  const acceptNewOrder = () => {
    setOrder((prev) => ({ ...prev, refs: [], wasScoring: false }));
  };
  // the whole feed again, from a narrowed view
  const everything = () => {
    setLane('all');
    setSection('main');
    setEveryThread(false);
    setPassOpenFor(null);
    restart();
  };
  const showSection = (next: Extract<Section, 'main' | 'snoozed' | 'passed'>) => {
    setSection(next);
    setEveryThread(false);
    setPassOpenFor(null);
    restart();
  };
  const commits = useCommits();
  // A triage settles after its click (an answer, a reply, an Undo): it reads the deck as it is then, never as it was
  // drawn when the click came.
  const live = useRef({ items, current, section, matchGroups });
  useEffect(() => {
    live.current = { items, current, section, matchGroups };
  });
  // each held card's place, by its version: the card that took it, so an Undo opens it again only while the person
  // is still there
  const tookPlace = useRef(new Map<string, string | null>());
  const batchTook = useRef(new Map<string, { focusRef: string; next: string | null }>());
  const triage: Triage = {
    commits,
    hold: (item, kind) => {
      const { items: now, current: on, section: view } = live.current;
      const key = pendingKey(item);
      setPending((m) => new Map(m).set(key, kind));
      // the next card shows in its place, unless the person already moved on from it (a reply that lands late)
      if (!on || pendingKey(on) !== key || (view === 'snoozed' && kind === 'snooze') || (view === 'passed' && kind === 'pass')) return;
      const sibling = live.current.matchGroups.get(on.item_ref)?.find((other) => other.item_ref !== on.item_ref);
      const next = sibling?.item_ref ?? now[now.indexOf(on) + 1]?.item_ref ?? null;
      tookPlace.current.set(key, next);
      setAt(next);
    },
    holdMany: (batch, kind) => {
      if (!batch.length) return;
      const { items: now, current: on, section: view } = live.current;
      const keysToHold = new Set(batch.map((i) => pendingKey(i)));
      setPending((m) => {
        const nextMap = new Map(m);
        for (const k of keysToHold) nextMap.set(k, kind);
        return nextMap;
      });
      if (!on || !keysToHold.has(pendingKey(on)) || (view === 'snoozed' && kind === 'snooze') || (view === 'passed' && kind === 'pass')) return;
      const onIdx = now.indexOf(on);
      const surviving = now.slice(onIdx + 1).find((i) => !keysToHold.has(pendingKey(i))) ?? null;
      const next = surviving?.item_ref ?? null;
      const groupKey = [...keysToHold].join('|');
      batchTook.current.set(groupKey, { focusRef: on.item_ref, next });
      setAt(next);
    },
    release: (item, focus = false) => {
      const key = pendingKey(item);
      setPending((m) => {
        if (!m.has(key)) return m;
        const n = new Map(m);
        n.delete(key);
        return n;
      });
      const took = tookPlace.current.get(key);
      tookPlace.current.delete(key);
      if (!focus || took === undefined) return;
      const on = live.current.current?.item_ref ?? null;
      if (took === null || on === took) setAt(item.item_ref);
    },
    releaseMany: (batch, focus = false) => {
      if (!batch.length) return;
      const keysToRelease = new Set(batch.map((i) => pendingKey(i)));
      setPending((m) => {
        const nextMap = new Map(m);
        let changed = false;
        for (const k of keysToRelease) {
          if (nextMap.delete(k)) changed = true;
        }
        return changed ? nextMap : m;
      });
      const groupKey = [...keysToRelease].join('|');
      const saved = batchTook.current.get(groupKey);
      batchTook.current.delete(groupKey);
      if (!focus || !saved) return;
      const on = live.current.current?.item_ref ?? null;
      if (saved.next === null || on === saved.next) setAt(saved.focusRef);
    },
    focus: (itemRef) => {
      setOrder((prev) => (prev.refs.includes(itemRef) ? prev : { view: viewKey, refs: [], wasScoring: isScoring, wasQuick: isQuick }));
      setAt(itemRef);
    },
  };
  const step = (by: 1 | -1) => {
    if (!current) return;
    touch();
    const next = items[items.indexOf(current) + by];
    if (next) setAt(next.item_ref);
  };
  /* A reply sent from the box: a thread is read up to it (the reply among what is read), with no Done, so the reply
     that moved the item on is no conflict; a letter is marked read; an ask answered by it (changes asked in the
     person's words) leaves as any answer does; a comment on a task leaves the task waiting, so the next card shows. */
  const replied = (item: InboxItem, sent?: ReadMark) => {
    const { triage: t, step: go, current: on } = keys.current;
    if (item.lane === 'threads') void readAfterReply(t, item, sent);
    else if (item.lane === 'mail') markRead(t, item, false);
    else if (inlineOf(item) === 'ask') void answeredHere(t, item, true);
    else if (on?.item_ref === item.item_ref) go(1);
  };

  // The next page, read as the cards near the end of what is loaded: the deck goes on without a More.
  const near = current ? items.length - items.indexOf(current) <= READ_AHEAD : false;
  // A page that failed is not asked for again by itself (the person's Retry does), nor while the list is read again.
  const { hasNextPage, isFetchingNextPage, fetchNextPage, isFetchNextPageError, isRefetching } = read;
  useEffect(() => {
    if (near && hasNextPage && !isFetchingNextPage && !isFetchNextPageError && !isRefetching && !everyThread) void fetchNextPage();
  }, [near, hasNextPage, isFetchingNextPage, isFetchNextPageError, isRefetching, fetchNextPage, everyThread]);

  // Warm current + next 2 + previous 1 cards across all lanes (mail, tasks, threads) so flips don't pop in.
  const curIdx = current ? items.indexOf(current) : -1;
  const toWarm =
    !everyThread && curIdx >= 0
      ? [items[curIdx], items[curIdx + 1], items[curIdx + 2], items[curIdx - 1]].filter((i): i is InboxItem => !!i)
      : [];
  const warmKey = toWarm.map((i) => i.item_ref).join(',');
  useEffect(() => {
    if (everyThread) return;
    for (const i of toWarm) prefetchCard(i, client);
    // eslint-disable-next-line react-hooks/exhaustive-deps -- warmKey names the exact cards; the array is new each draw
  }, [warmKey, everyThread, client]);

  // A card changed by a pointer click fades in; keyboard and completed swipe changes stay instant; scroll always resets to top.
  const by = useRef<'keys' | 'pointer' | 'swipe'>('keys');
  const deck = useRef<HTMLDivElement>(null);
  const shown = current?.item_ref;
  const was = useRef(shown);
  useLayoutEffect(() => {
    if (was.current === shown) return;
    const prev = was.current;
    was.current = shown;
    if (deck.current) deck.current.scrollTop = 0;
    const input = by.current;
    by.current = 'keys';
    const card = deck.current?.querySelector<HTMLElement>('.ibx-card');
    if (!prev || !card || input !== 'pointer' || motionLevel() === 'off' || typeof card.animate !== 'function') return;
    card.animate([{ opacity: 0.35 }, { opacity: 1 }], { duration: 160, easing: 'cubic-bezier(.23,1,.32,1)' });
  }, [shown]);

  const activeSegment: 'source' | 'team' =
    current && current.side?.thread_id && segmentState.ref === current.item_ref ? segmentState.value : 'source';
  const setSegment = (next: 'source' | 'team') => {
    if (current) setSegmentState({ ref: current.item_ref, value: next });
  };
  const passOpen = !!current && passOpenFor === current.item_ref;
  const setPassOpen = (open: boolean) => setPassOpenFor(open && current ? current.item_ref : null);

  // the key handler reads the newest card and handlers, kept after each draw
  const keys = useRef({ current, isSendBatchAnchor, step, triage, everyThread, section, activeSegment, setSegment, setPassOpen });
  useEffect(() => {
    keys.current = { current, isSendBatchAnchor, step, triage, everyThread, section, activeSegment, setSegment, setPassOpen };
  });
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      // All threads is a list, not the deck: the deck's keys are off while it shows
      if (typing(e) || e.metaKey || e.ctrlKey || e.altKey || keys.current.everyThread) return;
      if (hasOpenModal(null, OPEN_DIALOG_SELECTOR)) return;
      // the Inbox under a card or a sheet (a phone's, its page inert) is out of reach of the keys too
      if (!deck.current || deck.current.closest('[inert]')) return;
      const { current: item, isSendBatchAnchor: onBatch, step: go, triage: t, section: sec, activeSegment: seg, setSegment: switchSeg, setPassOpen: openPass } = keys.current;
      const k = e.key;
      by.current = 'keys';
      if (k === 'j') go(1);
      else if (k === 'k') go(-1);
      else if (k === 'h') setHiddenOpen(true);
      else if (k === 'z') {
        if (e.repeat || !t.commits.undoLast()) return;
      } else if (!item || onBatch) return;
      else if (k === 'p' && sec !== 'snoozed') {
        if (e.repeat) return;
        openPass(true);
      } else if (k === 't' && item.side) {
        if (e.repeat) return;
        switchSeg(seg === 'team' ? 'source' : 'team');
      } else if (/^[1-3]$/.test(k)) {
        // a key held down presses the answer once
        if (e.repeat) return;
        // the card's answers, in left-to-right order in the footer slot
        const chip = deck.current?.querySelectorAll<HTMLButtonElement>('.ibx-slot .an-row.is-slotted button:not([aria-hidden])')[Number(k) - 1];
        if (chip && !chip.disabled) {
          chip.click();
        } else if (k === '1') {
          const draftBtn = mainRef.current?.querySelector<HTMLButtonElement>('.ibx-foot button[data-draft-send="1"]');
          if (!draftBtn || draftBtn.disabled) return;
          draftBtn.click();
        } else {
          return;
        }
      } else if ((k === 'e' || k === 'E') && item.lane !== 'tasks') {
        if (e.repeat) return;
        markRead(t, item, k === 'E' && item.lane === 'mail');
      } else if (k === 's' && (item.lane !== 'tasks' || item.snoozable)) {
        if (e.repeat) return;
        void snooze(t, item, snoozeTimes()[1]!.until);
      } else if (k === 'r') document.querySelector<HTMLElement>('.ibx-foot textarea')?.focus();
      else return;
      setTouched(true); // a key the deck acts on is a touch (InboxPage `fromTop`)
      e.preventDefault();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, []);

  // Re-sort: read the Inbox again by the person's rules and take its order. After a save it starts from the top; the
  // Rules sheet's Re-sort keeps the card on screen.
  const reorgSeq = useRef(0);
  const reprioritize = (fromTop: boolean) => {
    const seq = ++reorgSeq.current;
    setReprioritizing(true);
    void refreshInbox(lane, section, client)
      .then(() => {
        if (reorgSeq.current !== seq) return;
        if (fromTop) restart();
        else acceptNewOrder();
      })
      .catch(() => {
        if (reorgSeq.current !== seq) return;
        toast({ text: "Couldn't re-sort your Inbox", kind: 'failed' });
      })
      .finally(() => {
        if (reorgSeq.current === seq) setReprioritizing(false);
      });
  };
  const onRulesSaved = () => {
    latestRules.current = null;
    reprioritize(true);
  };
  const teachRule = (item: InboxItem, kind: 'show' | 'hide'): Promise<void> => {
    const line = ruleCueForItem(item, kind);
    const run = teachQueue.current.then(async () => {
      try {
        let currentText: string;
        const readSeq = rulesRead?.read_seq ?? 0;
        if (latestRules.current && latestRules.current.seq >= readSeq) {
          currentText = latestRules.current.text;
        } else if (rulesRead !== undefined) {
          currentText = rulesRead.rules ?? '';
        } else {
          // When Inbox pages aren't loaded (e.g. All threads view), read server rules first so we never wipe them.
          const fresh = await readRules();
          currentText = fresh.rules ?? '';
        }
        const next = appendRuleLine(currentText, kind === 'show' ? 'prioritize' : 'hide', line);
        if (next === currentText) {
          toast({ text: 'Already in your Inbox filters' });
          return;
        }
        if (next.length > RULES_MAX) {
          toast({ text: 'Inbox filters are at their 4,000-character limit', kind: 'failed' });
          return;
        }
        const saved = await saveRules(next, { reread: false });
        latestRules.current = { text: saved.rules, seq: saved.after_read };
        if (!everyThread) reprioritize(false);
        toast({ text: kind === 'show' ? 'Added to Prioritize filters' : 'Added to Hide filters' });
      } catch (e) {
        toast(refusalFor(e, "Couldn't save filter"));
      }
    });
    teachQueue.current = run.catch(() => undefined);
    return run;
  };
  const useInEmail = (text: string) => {
    if (!current || current.lane !== 'mail') return;
    setExternalFill({ key: current.item_ref, id: ++fillSeq.current, text });
    setSegment('source');
  };
  const toggleRail = () => {
    setRailOpen((prev) => {
      const next = !prev;
      writePref('inbox.queue.rail', next);
      return next;
    });
  };
  const openQueueFromPager = () => {
    const wideDesktop = !cards && typeof window !== 'undefined' && !!window.matchMedia?.('(min-width: 1024px)').matches;
    if (wideDesktop) toggleRail();
    else setQueueOpen(true);
  };
  const selectFromQueue = (itemRef: string) => {
    by.current = 'pointer';
    touch();
    setAt(itemRef);
    setQueueOpen(false);
  };
  const changeLane = (next: Lane) => {
    setLane(next);
    setEveryThread(false);
    setPassOpenFor(null);
    restart();
  };
  // A quick read counts only what it read: until the full read lands, the badge's count stands in for the whole
  // Inbox's, and a lane's own view counts what it has drawn.
  const counts = isQuick ? (lane === 'all' ? badge : undefined) : first?.counts;
  const left = leftCount(counts?.main ?? 0, loaded, pending, section);
  const of = Math.max(section === 'main' ? left - folded : 0, items.length);
  // on a computer the box replies under the sheet's row; on a phone it is the bar's box at the foot
  const cards = useCards();
  const mobileSimple = cards && section === 'main' && !everyThread && !isSendBatchAnchor;
  const mobileReply = mobileSimple ? mobileUsesReplyBar(current, activeSegment) : true;
  const mobileThreadReply =
    mobileSimple &&
    mobileReply &&
    activeSegment === 'source' &&
    !!pages &&
    current?.lane === 'threads' &&
    !!current.thread_id;
  const me = useQuery({ ...meQuery, enabled: mobileThreadReply }).data?.id;
  const showMobileThreadActions = mobileThreadReply && !!me;
  const passedBackThread = showMobileThreadActions && !!current.passed_from?.waiting;
  const threadActsRef = useRef<HTMLDivElement>(null);
  const threadActsKey = showMobileThreadActions && current ? pendingKey(current) : null;
  useLayoutEffect(() => {
    const el = threadActsKey ? threadActsRef.current : null;
    if (!el) return;
    const root = document.documentElement;
    const sync = () => {
      const h = Math.ceil(el.getBoundingClientRect().height);
      if (h > 0) root.style.setProperty('--ibx-mob-acts-h', `${h}px`);
    };
    sync();
    const ro = typeof ResizeObserver !== 'undefined' ? new ResizeObserver(sync) : null;
    ro?.observe(el);
    return () => {
      ro?.disconnect();
      root.style.removeProperty('--ibx-mob-acts-h');
    };
  }, [threadActsKey]);
  const detailsOpen = !!current && detailsFor === current.item_ref;
  const setDetailsOpen = (open: boolean) => setDetailsFor(open && current ? current.item_ref : null);
  const closeTaskOpen = !!current && closeTaskFor === current.item_ref;
  const setCloseTaskOpen = (open: boolean) => setCloseTaskFor(open && current ? current.item_ref : null);

  // Task metadata for mobile More menu actions (Move forward, Mark done, Close task with existing permissions).
  const currentInline = mobileSimple && current ? inlineOf(current) : null;
  const currentAsked = currentInline === 'ask' ? current?.requirement_id : undefined;
  const currentDetail = useQuery({
    ...taskDetailQuery(current?.task_id),
    enabled: mobileSimple && current?.lane === 'tasks' && !!current.task_id,
  }).data;
  const currentAsk = currentAsked && currentDetail ? askOf(currentDetail, currentAsked) : null;
  const currentSend = emailOf(currentAsk);
  const currentDocReview = !!(currentAsk && isDocumentApproval(currentAsk));
  const currentIsOutbound = !!currentAsk?.shows?.some((s) => s.startsWith('outbound:'));
  const currentShown = useQuery({
    ...decisionShownQuery(current?.task_id ?? '', currentAsked ?? '', currentDetail?.version ?? 0, currentSend, currentIsOutbound),
    enabled: mobileSimple && !!currentDetail && !!currentAsk && !currentDocReview,
  });
  const currentPipelineId = current?.pipeline_id ?? currentDetail?.pipeline_id;
  const currentPipelinesResult = useQuery({ ...pipelinesQuery, enabled: mobileSimple && !!currentPipelineId });
  const currentStages = currentPipelineId ? currentPipelinesResult.data?.find((p) => p.id === currentPipelineId)?.stages : undefined;
  const currentPipelinesReady = !currentPipelineId || currentPipelineId === 'general' || !currentPipelinesResult.isPending;
  const currentCanMove =
    mobileSimple &&
    currentInline === 'ask' &&
    !!currentDetail &&
    currentDetail.status === 'open' &&
    !!(currentDetail.can_close || currentDetail.mover) &&
    !!currentAsk &&
    !currentSend &&
    (currentDocReview || (currentShown.data?.complete === true && currentShown.data?.stage === true));
  const currentHasNext =
    !!currentDetail &&
    (currentStages
      ? !!stepsOf(currentStages, currentDetail).next
      : !!currentDetail.next && currentDetail.pipeline_id !== 'general' && currentDetail.next.name.toLowerCase() !== 'done');
  const currentCanClose =
    mobileSimple &&
    !!current &&
    current.lane === 'tasks' &&
    !!currentDetail &&
    currentDetail.status === 'open' &&
    currentDetail.can_close &&
    (currentInline === 'ask'
      ? !currentSend && (currentDocReview || (currentShown.data?.complete === true && currentShown.data?.stage === true))
      : currentInline === null);

  const moveCurrentTask = async (to: 'next' | 'done') => {
    if (!current || !currentDetail || movingTask) return;
    setMovingTask(true);
    const onlyThisAskOrOwner = (currentDetail.to_leave ?? []).every(
      (r) => r.met || r.kind === 'owner_done' || r.requirement_id === currentAsked,
    );
    const why = !onlyThisAskOrOwner
      ? undefined
      : to === 'next'
        ? 'Moved forward from Inbox'
        : 'Marked done from Inbox';
    let res;
    try {
      res = await moveTaskApi(currentDetail.id, to, why);
    } catch (e) {
      toast(refusalFor(e, 'Not saved'));
      return;
    } finally {
      setMovingTask(false);
    }
    if ('held' in res) {
      toast({ text: res.held.text || 'Held by a company rule' });
      return;
    }
    if (!res.moved) {
      void rereadInbox();
      return;
    }
    if (to === 'done') {
      const undoVersion = res.version ?? res.task?.version;
      toast({
        text: 'Marked done',
        action: {
          label: 'Undo',
          run: () =>
            void moveTaskApi(currentDetail.id, 'reopen', 'Undid mark done', true, undoVersion).then(
              () => void rereadInbox(),
              (e) => void toast(refusalFor(e, 'Not saved')),
            ),
        },
      });
    } else {
      toast({ text: 'Moved forward' });
    }
    void answeredHere(triage, current, true);
  };

  // nothing left to answer on a phone: no reply box, so the bar's own box (Message Tico) is back in its place
  const bare = cards && !!pages && !current && !isFetchingNextPage;
  const reply = !everyThread && !isSendBatchAnchor && !bare && (!mobileSimple || mobileReply) && (
    <ReplyBar
      item={pages ? current : undefined}
      segment={activeSegment}
      externalFill={externalFill}
      onExternalFillConsumed={(id) => setExternalFill((prev) => (prev?.id === id ? null : prev))}
      onSent={replied}
    />
  );
  const showDesktopRail = railOpen && !cards && !everyThread;
  // The quick read's few rows are not in the full read's order: the queue is drawn once, unless the full read is slow.
  const queueHeld = useHeld(isQuick || (!pages && opening));
  const queueNode = (
    <InboxList
      items={queueHeld ? [] : items}
      currentRef={current?.item_ref ?? null}
      section={section}
      lane={lane}
      passedCount={counts?.passed ?? 0}
      loading={queueHeld || (!pages && opening)}
      failed={!pages && !opening && read.isError}
      hasMore={hasNextPage}
      loadingMore={isFetchingNextPage}
      onSelect={selectFromQueue}
      onLaneChange={changeLane}
      onSectionChange={(next) => {
        showSection(next);
        setQueueOpen(false);
      }}
      onLoadMore={() => void fetchNextPage()}
      onBulkArchive={(picked) => {
        if (bulkArchiveMail(triage, picked)) setQueueOpen(false);
      }}
    />
  );
  const matchGroup = current && !isSendBatchAnchor && !everyThread && activeSegment === 'source' ? matchGroups.get(current.item_ref) : undefined;
  const status = first ? MAIL_STATUS[first.mail_status] : undefined;
  const view = everyThread
    ? 'All threads'
    : section === 'snoozed'
      ? 'Snoozed'
      : section === 'passed'
        ? 'With others'
        : lane !== 'all'
          ? LANE_VIEW[lane]
          : null;
  const tidiedCount = tidied?.items.length ?? 0;
  const showTidied = tidiedCount > 0 && !everyThread && section === 'main';
  // short notes: beside the pager on a computer, a row over the card on a phone
  const waiting = !current && !everyThread && !cards && !pages && opening;
  const notes = (view || first?.scoring || reprioritizing || showTidied) && (
    <div className={waiting ? 'ibx-notes is-waiting' : 'ibx-notes'}>
      {view && (
        <p className="ibx-view" role="status">
          {view}
          <Button variant="quiet" onClick={everything}>
            Show all
          </Button>
        </p>
      )}
      {(first?.scoring || reprioritizing) && (
        <p className="ibx-status" role="status">
          Sorting by your rules
        </p>
      )}
      {showTidied && (
        <Button variant="quiet" onClick={() => setTidiedOpen(true)}>
          Tidied {tidiedCount} {tidiedCount === 1 ? 'item' : 'items'}
        </Button>
      )}
    </div>
  );
  // what stays until someone acts gets its own row
  const paused = first?.ranked_by === 'rules_off';
  return (
    <main
      ref={mainRef}
      className={mobileSimple ? 'pane page pk ibx is-mob-simple' : 'pane page pk ibx'}
      aria-label="Inbox"
      onPointerDownCapture={() => (by.current = 'pointer')}
    >
      <PageHead
        title="Inbox"
        path="/inbox"
        after={
          <>
            {!cards && <IconButton icon="rules" label="Inbox filters" quiet onClick={() => setRulesOpen(true)} />}
            {!everyThread && !cards && (
              <IconButton
                icon="list"
                label={railOpen ? 'Hide queue' : 'Show queue'}
                quiet
                className="ibx-rail-toggle"
                aria-pressed={railOpen}
                onClick={toggleRail}
              />
            )}
            {/* its place while the list is read: what stands after it does not move as it lands */}
            {waiting && (
              <span className="ibx-pager is-waiting" aria-hidden="true">
                <IconButton icon="chevron" label="Back" size="sm" quiet className="ibx-back" disabled />
                <span className="ibx-pager-btn">10 of 10</span>
                <IconButton icon="chevron" label="Next" size="sm" quiet disabled />
              </span>
            )}
            {current && !everyThread && (
              <span className="ibx-pager">
                <IconButton icon="chevron" label="Back" size="sm" quiet className="ibx-back" disabled={index <= 0} onClick={() => step(-1)} />
                <button
                  type="button"
                  className="ibx-pager-btn"
                  aria-label="Open queue"
                  onClick={openQueueFromPager}
                >
                  {/* its place alone until the whole Inbox is counted, never the few a quick read brought */}
                  <span aria-live="polite" style={{ visibility: isQuick && lane === 'all' && badge === undefined ? 'hidden' : undefined }}>
                    {index + 1} of {of}
                  </span>
                </button>
                <IconButton icon="chevron" label="Next" size="sm" quiet disabled={index >= items.length - 1} onClick={() => step(1)} />
              </span>
            )}
            {!cards && notes}
          </>
        }
        actions={!cards && !everyThread && lane === 'all' ? <Sources onChanged={acceptNewOrder} /> : undefined}
        more={
          <Drop trigger={<IconButton icon="more" label="More" quiet />} side="bottom" align="end">
            {mobileSimple && current && (
              <>
                <MenuItem label="View details" icon="file" onSelect={() => setDetailsOpen(true)} />
                <MenuItem label="Delegate" icon="person" onSelect={() => setPassOpen(true)} />
                {(current.lane !== 'tasks' || current.snoozable) && (
                  <MenuSub label="Snooze" icon="clock">
                    {snoozeChoices().map((s, i) => (
                      // Compute deadline on selection so an idle menu never sends a past timestamp.
                      <MenuItem key={s.label} label={s.label} onSelect={() => void snooze(triage, current, snoozeChoices()[i]!.until)} />
                    ))}
                  </MenuSub>
                )}
                {currentCanMove && currentPipelinesReady && currentHasNext && (
                  <MenuItem label="Move forward" icon="arrow" disabled={movingTask} onSelect={() => void moveCurrentTask('next')} />
                )}
                {currentCanMove && (
                  <MenuItem label="Mark done" icon="check" disabled={movingTask} onSelect={() => void moveCurrentTask('done')} />
                )}
                {current.lane === 'mail' && (
                  <MenuItem label="Archive" icon="archive" onSelect={() => markRead(triage, current, true)} />
                )}
                {current.lane === 'threads' && (
                  <MenuItem label="Mark read" icon="check" onSelect={() => markRead(triage, current, false)} />
                )}
                <MenuItem label="Hide similar" icon="filter" onSelect={() => void teachRule(current, 'hide')} />
                {current.pinned && <MenuItem label="Unpin" icon="close" onSelect={() => void pin(current, false)} />}
                {currentCanClose && (
                  <MenuItem label="Close task" icon="close" onSelect={() => setCloseTaskOpen(true)} />
                )}
                <MenuRule />
              </>
            )}
            {cards && <MenuItem label="Inbox rules" icon="rules" onSelect={() => setRulesOpen(true)} />}
            {cards && !everyThread && lane === 'all' && (
              <MenuItem label="Sources" icon="sliders" onSelect={() => setSourcesOpen(true)} />
            )}
            <MenuItem
              label="With others"
              icon="person"
              on={section === 'passed'}
              meta={counts?.passed ? countText(counts.passed, false) : undefined}
              onSelect={() => showSection(section === 'passed' ? 'main' : 'passed')}
            />
            <MenuItem label="Snoozed" icon="clock" on={section === 'snoozed'} onSelect={() => showSection(section === 'snoozed' ? 'main' : 'snoozed')} />
            <MenuItem label="Hidden" icon="filter" meta={counts?.hidden ? countText(counts.hidden, false) : undefined} onSelect={() => setHiddenOpen(true)} />
            <MenuItem
              label="All threads"
              icon="threads"
              on={everyThread}
              onSelect={() => {
                setEveryThread(!everyThread);
                restart();
              }}
            />
          </Drop>
        }
      />
      {((cards && notes) || status || paused) && (
        <div className="ibx-rail">
          {cards && notes}
          {status && (
            <p className="ibx-status" role="status">
              {status}
              {first?.mail_status === 'refused' && (
                <>
                  {' '}
                  <Link className="lnk" href="/library/tools?tool=mailbox">
                    Reconnect Google
                  </Link>
                </>
              )}
            </p>
          )}
          {paused && (
            <p className="ibx-status" role="status">
              Your filters are paused: Decide is off or at its monthly limit, so nothing is hidden.
            </p>
          )}
        </div>
      )}
      <div className={showDesktopRail ? 'ibx-shell has-rail' : 'ibx-shell'}>
        {showDesktopRail && <div className="ibx-rail-slot">{queueNode}</div>}
        <div className="ibx-main" data-scroll ref={deck}>
          {/* the cards as last read, while they are there: the deck and the box under it show the same card, though a read
              again failed */}
          {everyThread ? (
            <Suspense fallback={<div className="ca-list"><SkeletonRows rows={3} label="Loading your threads" /></div>}>
              <MenuThreads asks={asksOf(catchUp).threads} />
            </Suspense>
          ) : !pages && opening ? (
            <SkeletonRows label="Loading your Inbox" />
          ) : !pages ? (
            <ReadFault what="Your Inbox" reads={[read]} variant="primary" />
          ) : (
            <div
              className="ibx-touch"
              onPointerDown={touch}
              onPointerEnter={(e) => e.pointerType === 'mouse' && touch()}
              onFocus={touch}
            >
              {matchGroup && (
                <details className="ibx-matching" key={matchGroup[0]!.item_ref}>
                  <summary>
                    <span>{matchGroup.length} matching threads</span>{' '}
                    <span className="ibx-matching-to">Replying to {current?.title}</span>
                  </summary>
                  <ul>
                    {matchGroup.map((m) => (
                      <li key={m.item_ref}>
                        <button
                          type="button"
                          aria-current={m.item_ref === current?.item_ref ? 'true' : undefined}
                          onClick={() => selectFromQueue(m.item_ref)}
                        >
                          {m.title}
                        </button>
                      </li>
                    ))}
                  </ul>
                </details>
              )}
              {sendBatch ? (
                <SendBatchCard
                  key={sendAnchorRef}
                  batch={sendBatch}
                  canSkip={index < items.length - 1}
                  onApproved={(approvedRefs) => {
                    const done = new Set(approvedRefs);
                    if (sendAnchorRef && done.has(sendAnchorRef)) {
                      const nextRef =
                        sendBatch.find((i) => !done.has(i.item_ref))?.item_ref ??
                        items[index + 1]?.item_ref ??
                        items[index - 1]?.item_ref ??
                        null;
                      setCursor({ at: nextRef, held: null, last: index });
                    }
                  }}
                  onExpand={() => {
                    setPassOpenFor(null);
                    setExpandSends(true);
                  }}
                  onStep={step}
                />
              ) : (
                <InboxDeck
                  items={items}
                  current={current}
                  triage={triage}
                  onStep={step}
                  section={section}
                  segment={activeSegment}
                  onSegmentChange={setSegment}
                  passOpen={passOpen}
                  onPassOpenChange={setPassOpen}
                  onUseInEmail={useInEmail}
                  onTeachHide={section === 'main' ? (it) => void teachRule(it, 'hide') : undefined}
                  reply={cards ? undefined : reply}
                  mobileSimple={mobileSimple}
                  mobileDock={mobileSimple && !mobileReply ? mobileDock : undefined}
                  onSwipeCommit={() => (by.current = 'swipe')}
                />
              )}
              {isFetchNextPageError && (
                <p className="ibx-status ibx-more" role="status">
                  Couldn't load more ·{' '}
                  <Button variant="quiet" onClick={() => void fetchNextPage()}>
                    Retry
                  </Button>
                </p>
              )}
            </div>
          )}
        </div>
      </div>
      {cards && (
        <div className="ibx-touch" onPointerDown={touch} onFocus={touch}>
          {mobileSimple && !mobileReply ? (
            <div ref={mobileDockRef} className="ibx-mob-dock-host" />
          ) : (
            <>
              {showMobileThreadActions && current && (
                <div
                  key={pendingKey(current)}
                  ref={threadActsRef}
                  className="ibx-mob-thread-acts"
                  role="group"
                  aria-label="Thread actions"
                >
                  <SnoozeButton t={triage} item={current} />
                  <Button
                    variant={passedBackThread ? 'plain' : 'primary'}
                    icon="check"
                    onClick={() => markRead(triage, current, false)}
                  >
                    Mark read
                  </Button>
                </div>
              )}
              {reply}
            </>
          )}
        </div>
      )}
      {mobileSimple && current && (
        <>
          <MobileDetailsDialog item={current} open={detailsOpen} onOpenChange={setDetailsOpen} />
          <MobileCloseTaskDialog
            item={current}
            detail={currentDetail}
            triage={triage}
            open={closeTaskOpen}
            onOpenChange={setCloseTaskOpen}
          />
          <PassMenu
            key={`mob-pass:${current.item_ref}`}
            item={current}
            triage={triage}
            open={passOpen}
            onOpenChange={setPassOpen}
            asDialog
            onPassed={() => setSegment('team')}
          />
        </>
      )}
      {cards && !everyThread && lane === 'all' && (
        <Sources open={sourcesOpen} onOpenChange={setSourcesOpen} asDialog onChanged={acceptNewOrder} />
      )}
      <Dialog open={queueOpen} onOpenChange={setQueueOpen} title="Queue" className="ibx-q-dialog">
        {queueNode}
      </Dialog>
      <RulesSheet
        open={rulesOpen}
        onOpenChange={(open) => {
          if (!open) latestRules.current = null;
          setRulesOpen(open);
        }}
        rules={(rulesDetail.data?.read_seq ?? 0) > (rulesRead?.read_seq ?? 0) ? (rulesDetail.data?.rules ?? '') : (rulesRead?.rules ?? '')}
        readSeq={Math.max(rulesRead?.read_seq ?? 0, rulesDetail.data?.read_seq ?? 0)}
        rewrite={rulesDetail.data?.rewrite}
        rewriteUnset={rulesDetail.data?.rewrite_unset === true}
        rewriteModels={rulesDetail.data?.rewrite_models}
        rewritePools={rulesDetail.data?.rewrite_pools}
        rewriteReadSeq={rulesDetail.data?.read_seq ?? 0}
        rewriteLoading={rulesOpen && rulesDetail.isPending && !rulesDetail.data}
        rewriteError={rulesOpen && rulesDetail.isError && !rulesDetail.data}
        onRetryRewrite={() => void rulesDetail.refetch()}
        onSaved={everyThread ? undefined : onRulesSaved}
        onResort={everyThread ? undefined : () => reprioritize(false)}
      />
      <TidiedDrawer open={tidiedOpen} onOpenChange={setTidiedOpen} />
      <HiddenDrawer
        open={hiddenOpen}
        onOpenChange={setHiddenOpen}
        onTeachShow={(it) => teachRule(it, 'show')}
      />
    </main>
  );
}
