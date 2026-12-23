import { useEffect, useImperativeHandle, useLayoutEffect, useRef, useState, useSyncExternalStore, type ReactNode, type Ref } from 'react';
import { defaultRangeExtractor, elementScroll, useVirtualizer } from '@tanstack/react-virtual';
import './VirtualList.css';

/** Within this many px of its end, a timeline counts as at it: a change in its window's height keeps it there. */
const END_PX = 24;

/** Rows drawn past each edge of the window. */
const OVERSCAN = 6;

/** How long after a wheel, touch, press or key a scroll still counts as the person's own (a flick glides on). */
const HAND_MS = 1000;
/** The keys that scroll up, away from the end; Space does with Shift. */
const UP_KEYS = new Set(['PageUp', 'ArrowUp', 'Home']);

/* Paper has no window to scroll: from the moment the browser prints until it is done, a list draws every row
   (styles/print.css sets them one under the other). */
let printing = false;
const onPrint = (tell: () => void) => {
  const set = (e: Event) => {
    printing = e.type === 'beforeprint';
    tell();
  };
  window.addEventListener('beforeprint', set);
  window.addEventListener('afterprint', set);
  return () => {
    window.removeEventListener('beforeprint', set);
    window.removeEventListener('afterprint', set);
  };
};

/** What a list's owner may do to it: a chat goes to its end when the person sends. */
export type VirtualListHandle = {
  /** `smooth`: glide there (Jump to latest), landing on the true end as rows are measured on the way. */
  scrollToEnd: (smooth?: boolean) => void;
  /** Bring one row to the middle of the window; false when no row has that key. */
  scrollToKey: (key: string) => boolean;
  /** How far the scroller is from its end, in px (0 before it is drawn). */
  fromEnd: () => number;
  /** The window's height in px (0 before it is drawn). */
  height: () => number;
  /** Whether the row with that key is in the window now (not only drawn ahead of it). */
  inView: (key: string) => boolean;
  /** A timeline stops following its end until the person is back at it (their scroll, or `scrollToEnd`): a row they
      open in place grows under its own line instead of carrying it up out of view. */
  unpin: () => void;
  /** Bring a drawn row into the window: all of it when it fits (the nearest edge), else its top at the top. */
  reveal: (key: string) => void;
};

export type VirtualListProps<T> = {
  items: readonly T[];
  /** Rows are keyed by id, never by index, so a live insert does not redraw the rows after it. */
  getKey: (item: T) => string;
  /** A row's height in px, or a guess when `measure` is on. */
  estimateSize: number;
  /** Rows of different heights (messages): each is measured once drawn. Leave off for fixed rows. */
  measure?: boolean;
  renderItem: (item: T, index: number) => ReactNode;
  /** A class for a row's own frame (a row lit for a moment): set on the frame it already has, so the row is never drawn
      afresh, its state kept. */
  itemClassName?: (item: T) => string | undefined;
  /** 'end' for a chat timeline: it opens at the newest, stays there as messages arrive, and keeps its place when
      older pages load above. */
  anchor?: 'start' | 'end';
  /** The first row is drawn: load older pages (a timeline). */
  onReachStart?: () => void;
  /** The last row is drawn: load the next page. */
  onReachEnd?: () => void;
  /** The scroll position changed, even if the same rows are still drawn. */
  onScroll?: () => void;
  /** The scroll container's class from the page (`tl-list`, `tasks-body`); it owns overflow and padding. */
  className?: string;
  /** Use a containing scroller, keeping section heads and neighboring lists in the same scrolling area. */
  scrollParent?: string;
  label?: string;
  role?: 'list' | 'log' | 'feed';
  ref?: Ref<VirtualListHandle>;
};

/** The only wrapper over TanStack Virtual (architecture.md 4): any list that can pass 50 rows. Overscan 6. */
export function VirtualList<T>({
  items,
  getKey,
  estimateSize,
  measure,
  renderItem,
  itemClassName,
  anchor = 'start',
  onReachStart,
  onReachEnd,
  onScroll,
  className,
  scrollParent,
  label,
  role = 'list',
  ref,
}: VirtualListProps<T>) {
  // The virtualizer mutates itself between renders; the React Compiler must not memoize what it returns.
  'use no memo';
  const scrollRef = useRef<HTMLDivElement>(null);
  // A timeline follows its end while the person is at it: the scroller's own check (atEnd) and, for the virtualizer's
  // follow on append and on a row's growth, `pinned` (its end threshold). `unpin` clears both; being at the end again
  // sets both.
  const atEnd = useRef(true); // it opens at its end
  const [pinned, setPinned] = useState(true);
  const pin = (on: boolean) => {
    atEnd.current = on;
    setPinned(on);
  };
  const [scrollMargin, setScrollMargin] = useState(0);
  const whole = useSyncExternalStore(onPrint, () => printing);
  const scroller = () => (scrollParent ? scrollRef.current?.closest<HTMLElement>(scrollParent) ?? null : scrollRef.current);
  useLayoutEffect(() => {
    const list = scrollRef.current;
    const parent = scrollParent && list?.closest<HTMLElement>(scrollParent);
    if (!list || !parent) return;
    const measureOffset = () =>
      setScrollMargin(list.getBoundingClientRect().top - parent.getBoundingClientRect().top - parent.clientTop + parent.scrollTop);
    measureOffset();
    if (typeof ResizeObserver === 'undefined') return;
    const resize = new ResizeObserver(measureOffset);
    const observeChildren = () => {
      resize.disconnect();
      resize.observe(parent);
      for (const child of parent.children) resize.observe(child);
      measureOffset();
    };
    observeChildren();
    const children = new MutationObserver(observeChildren);
    children.observe(parent, { childList: true });
    return () => {
      resize.disconnect();
      children.disconnect();
    };
  }, [scrollParent]);
  // The rows' height when the timeline was last kept at its end, and whether the virtualizer has scrolled it since.
  const spaceWas = useRef(0);
  const moved = useRef(false);
  // eslint-disable-next-line react-hooks/incompatible-library -- 'use no memo' above opts this component out
  const v = useVirtualizer({
    count: items.length,
    getScrollElement: scroller,
    estimateSize: () => estimateSize,
    scrollMargin,
    getItemKey: (i) => getKey(items[i]!),
    overscan: OVERSCAN,
    rangeExtractor: whole ? () => items.map((_, i) => i) : defaultRangeExtractor,
    anchorTo: anchor,
    followOnAppend: anchor === 'end',
    // unpinned, no distance from the end counts as at it: neither an append nor a row's growth follows the end
    scrollEndThreshold: pinned ? 1 : -1,
    // Scrolling moves the rows in the DOM; React draws again only when the rows in view change.
    directDomUpdates: true,
    // Each row is registered so it can be placed; fixed rows keep their given height rather than being measured.
    useCachedMeasurements: !measure,
    scrollToFn: (offset, options, instance) => {
      elementScroll(offset, options, instance);
      if (options.behavior !== 'smooth') moved.current = true;
    },
    onChange: () => keepEnd(),
  });
  /* A timeline at its end stays there in the same paint as its rows change height or are moved under it. The virtualizer
     hears of a scroll a frame after it is made, and rows measured before that would leave the timeline off its end for
     that frame; so would the observer below, told of the new height a frame late too. */
  const keepEnd = () => {
    const el = scrollRef.current;
    const space = v.getTotalSize();
    const changed = moved.current || space !== spaceWas.current;
    moved.current = false;
    spaceWas.current = space;
    if (!changed || anchor !== 'end' || scrollParent || !el || typeof ResizeObserver === 'undefined') return;
    if (atEnd.current && el.scrollHeight - el.scrollTop - el.clientHeight > 0) el.scrollTop = el.scrollHeight;
  };
  useLayoutEffect(keepEnd);
  useImperativeHandle(ref, () => ({
    scrollToEnd: (smooth) => {
      if (anchor === 'end') pin(true);
      if (smooth) v.scrollToEnd({ behavior: 'smooth' });
      else if (scrollParent) v.scrollToIndex(items.length - 1, { align: 'end' });
      else {
        const el = scrollRef.current;
        el?.scrollTo({ top: el.scrollHeight });
      }
    },
    scrollToKey: (key) => {
      const i = items.findIndex((it) => getKey(it) === key);
      if (i < 0) return false;
      // sent to a row, the list no longer follows its end (being at it again sets that back)
      if (anchor === 'end') pin(false);
      v.scrollToIndex(i, { align: 'center' });
      // a row in the last window leaves the list at its end, where it already was: no scroll says so
      const el = scroller();
      if (anchor === 'end' && !scrollParent && el && el.scrollHeight - el.scrollTop - el.clientHeight <= END_PX) pin(true);
      return true;
    },
    fromEnd: () => {
      const el = scroller();
      // following its end: rows still being measured under it are not the person's scroll
      if (anchor === 'end' && !scrollParent && atEnd.current && typeof ResizeObserver !== 'undefined') return 0;
      return el ? (scrollParent ? v.getTotalSize() + scrollMargin : el.scrollHeight) - el.scrollTop - el.clientHeight : 0;
    },
    height: () => scroller()?.clientHeight ?? 0,
    inView: (key) => {
      const i = items.findIndex((it) => getKey(it) === key);
      const range = v.range;
      return i >= 0 && !!range && i >= range.startIndex && i <= range.endIndex;
    },
    unpin: () => pin(false),
    reveal: (key) => {
      const el = scroller();
      const row = el && [...el.querySelectorAll<HTMLElement>('.vl-item')].find((r) => r.dataset['key'] === key);
      if (!el || !row) return;
      const box = el.getBoundingClientRect();
      const r = row.getBoundingClientRect();
      const top = r.top - box.top;
      const bottom = r.bottom - box.top;
      if (top < 0 || r.height > el.clientHeight) el.scrollTop += top;
      else if (bottom > el.clientHeight) el.scrollTop += bottom - el.clientHeight;
    },
  }));
  const rows = v.getVirtualItems();
  const first = rows[0]?.index;
  const last = rows[rows.length - 1]?.index;

  /* A timeline opens at its newest message. To the end, not to a row by its index: an older page that loads above while
     the rows are still being measured moves every index, and a scroll aimed at row N would settle mid-way up. */
  const opened = useRef(false);
  // Unmounted, it opens at the end again when it comes back (StrictMode's second mount, which reattaches at the top).
  useLayoutEffect(
    () => () => {
      opened.current = false;
    },
    [],
  );
  useLayoutEffect(() => {
    if (opened.current || anchor !== 'end' || items.length === 0) return;
    opened.current = true;
    v.scrollToEnd();
  }, [anchor, items.length, v]);

  /* A timeline at its end stays there: when its rows grow (a long last message measured after the first scroll, a
     picture that loads, a new message) and when its window changes height (the box under it grows, the asks over the
     box come or go). Scrolled up, it keeps its place. Read from the scroller itself, not the virtualizer's guesses, so
     however late a row is measured the chat lands on its true end. A window that shrinks keeps its top, so how far it
     was from the end is read with the old height. */
  useLayoutEffect(() => {
    const el = scrollRef.current;
    const space = el?.firstElementChild;
    if (anchor !== 'end' || scrollParent || !el || typeof ResizeObserver === 'undefined') return;
    let was = el.clientHeight;
    /* Rows measured (or an older page loaded) under a pinned list move it off its end for a moment, and that scroll is
       told before the resize below puts it back. Only the person leaves the end: a scroll with the rows' height as it
       was, or one that follows their hand. */
    let tall = el.scrollHeight;
    let hand = -Infinity;
    const onHand = () => {
      hand = performance.now();
    };
    const onScroll = () => {
      const now = el.scrollHeight - el.scrollTop - el.clientHeight <= END_PX;
      const grew = el.scrollHeight !== tall;
      tall = el.scrollHeight;
      if (now === atEnd.current) return;
      if (now || !grew || performance.now() - hand < HAND_MS) pin(now);
    };
    const hands = ['wheel', 'touchmove', 'pointerdown'] as const;
    for (const type of hands) el.addEventListener(type, onHand, { passive: true });
    // Focus is mostly on the page, not in the list, so its keys are heard there; typing in a box scrolls nothing.
    const onKey = (e: KeyboardEvent) => {
      const up = UP_KEYS.has(e.key) || (e.key === ' ' && e.shiftKey);
      if (up && !(e.target as HTMLElement | null)?.closest?.('input, textarea, select, [contenteditable]')) onHand();
    };
    document.addEventListener('keydown', onKey, { passive: true });
    const resize = new ResizeObserver(() => {
      const h = el.clientHeight;
      if (h !== was) {
        const near = (height: number, view: number) => height - el.scrollTop - view <= END_PX;
        // A window that grew is moved to its new end by the browser. And rows can grow in the same frame (a chat's first
        // messages, as the box under it is drawn): a list at its end leaves it only if it was away from their old end too.
        const now = near(el.scrollHeight, was) || near(el.scrollHeight, h) || (atEnd.current && near(tall, was));
        if (now !== atEnd.current) pin(now);
        was = h;
      }
      if (atEnd.current && el.scrollHeight - el.scrollTop - h > 0) el.scrollTop = el.scrollHeight;
      tall = el.scrollHeight;
    });
    // in capture: heard before the owner's `onScroll`, which asks how far from the end the list is
    el.addEventListener('scroll', onScroll, { passive: true, capture: true });
    resize.observe(el);
    if (space) resize.observe(space);
    return () => {
      el.removeEventListener('scroll', onScroll, { capture: true });
      for (const type of hands) el.removeEventListener(type, onHand);
      document.removeEventListener('keydown', onKey);
      resize.disconnect();
    };
  }, [anchor, scrollParent]);

  useEffect(() => {
    if (whole || first !== 0 || items.length === 0) return;
    // A timeline is first drawn from its top, then taken to its end: the row it stands at now says whether its start
    // is really in reach, else opening a chat would load every older page.
    const at = anchor === 'end' && !scrollParent ? v.getVirtualItemForOffset(scrollRef.current?.scrollTop ?? 0) : undefined;
    if (at && at.index > OVERSCAN) return;
    onReachStart?.();
  }, [whole, first, items.length, onReachStart, anchor, scrollParent, v]);
  useEffect(() => {
    if (!whole && last !== undefined && last === items.length - 1) onReachEnd?.();
  }, [whole, last, items.length, onReachEnd]);

  return (
    // Each list keeps its own place for Back (router.tsx). A timeline is named too, though it always opens at its end:
    // unnamed, its place would go to whichever list stands there on the next page.
    <div ref={scrollRef} className={className} role={role} aria-label={label} onScroll={onScroll} data-scroll-restoration-id={!scrollParent && label ? `vl:${label}` : undefined}>
      <div className="vl-space" ref={v.containerRef}>
        {rows.map((r) => (
          <div key={r.key} className={itemClassName?.(items[r.index]!) ? `vl-item ${itemClassName(items[r.index]!)}` : 'vl-item'} role={role === 'list' ? 'listitem' : undefined} data-index={r.index} data-key={String(r.key)} ref={v.measureElement}>
            {renderItem(items[r.index]!, r.index)}
          </div>
        ))}
      </div>
    </div>
  );
}
