import { useEffect, useImperativeHandle, useLayoutEffect, useRef, useState, type ReactNode, type Ref } from 'react';
import { useVirtualizer } from '@tanstack/react-virtual';
import './VirtualList.css';

/** Within this many px of its end, a timeline counts as at it: a change in its window's height keeps it there. */
const END_PX = 24;
/** How long a row opened in place keeps its place (`keepInView`), while it and the rows around it are measured. */
const HOLD_MS = 400;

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
  /** A row the person opens in place (a folded run) is about to grow: for a moment its top stays where it is in the
      window, and a timeline at its end does not follow the growth (which would carry the row up and out of view).
      What comes in later is followed as before once the person is back at the end. */
  keepInView: (key: string) => void;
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

/** A drawn row's top, in px from the top of the scroller's window; null when it is not drawn. */
function rowTop(el: HTMLElement, key: string): number | null {
  const row = [...el.querySelectorAll<HTMLElement>('.vl-item')].find((r) => r.dataset['key'] === key);
  return row ? row.getBoundingClientRect().top - el.getBoundingClientRect().top : null;
}

/** While a row is kept in place, scroll it back to where it was; false once the hold is over (or the row is gone). */
function holdRow(el: HTMLElement, held: { current: { key: string; top: number; until: number } | null }): boolean {
  const h = held.current;
  if (!h || Date.now() > h.until) {
    held.current = null;
    return false;
  }
  const top = rowTop(el, h.key);
  if (top === null) {
    held.current = null;
    return false;
  }
  if (top !== h.top) el.scrollTop += top - h.top;
  return true;
}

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
  // the row being kept in place (keepInView): its key, its top in the window when opened, and until when
  const held = useRef<{ key: string; top: number; until: number } | null>(null);
  const [scrollMargin, setScrollMargin] = useState(0);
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
  // eslint-disable-next-line react-hooks/incompatible-library -- 'use no memo' above opts this component out
  const v = useVirtualizer({
    count: items.length,
    getScrollElement: scroller,
    estimateSize: () => estimateSize,
    scrollMargin,
    getItemKey: (i) => getKey(items[i]!),
    overscan: 6,
    anchorTo: anchor,
    followOnAppend: anchor === 'end',
    // Scrolling moves the rows in the DOM; React draws again only when the rows in view change.
    directDomUpdates: true,
    // Each row is registered so it can be placed; fixed rows keep their given height rather than being measured.
    useCachedMeasurements: !measure,
  });
  useImperativeHandle(ref, () => ({
    scrollToEnd: (smooth) => {
      if (smooth) v.scrollToEnd({ behavior: 'smooth' });
      else if (scrollParent) v.scrollToIndex(items.length - 1, { align: 'end' });
      else {
        const el = scrollRef.current;
        el?.scrollTo({ top: el.scrollHeight });
      }
    },
    scrollToKey: (key) => {
      const i = items.findIndex((it) => getKey(it) === key);
      if (i >= 0) v.scrollToIndex(i, { align: 'center' });
      return i >= 0;
    },
    fromEnd: () => {
      const el = scroller();
      return el ? (scrollParent ? v.getTotalSize() + scrollMargin : el.scrollHeight) - el.scrollTop - el.clientHeight : 0;
    },
    height: () => scroller()?.clientHeight ?? 0,
    inView: (key) => {
      const i = items.findIndex((it) => getKey(it) === key);
      const range = v.range;
      return i >= 0 && !!range && i >= range.startIndex && i <= range.endIndex;
    },
    keepInView: (key) => {
      const el = scrollRef.current;
      const top = el ? rowTop(el, key) : null;
      if (!el || top === null || scrollParent) return;
      held.current = { key, top, until: Date.now() + HOLD_MS };
      // the virtualizer's own follow of the end lands in the frames after the growth: put the row back each frame
      const tick = () => {
        if (holdRow(el, held)) requestAnimationFrame(tick);
      };
      requestAnimationFrame(tick);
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
    let atEnd = true; // it opens at its end
    const onScroll = () => {
      atEnd = el.scrollHeight - el.scrollTop - el.clientHeight <= END_PX;
    };
    const resize = new ResizeObserver(() => {
      const h = el.clientHeight;
      if (h !== was) {
        atEnd = el.scrollHeight - el.scrollTop - was <= END_PX;
        was = h;
      }
      // a row opened in place grows under its own line: keep that line where it was, not the end
      if (holdRow(el, held)) {
        atEnd = el.scrollHeight - el.scrollTop - h <= END_PX;
        return;
      }
      if (atEnd && el.scrollHeight - el.scrollTop - h > 0) el.scrollTop = el.scrollHeight;
    });
    // the person scrolling takes over from a row kept in place
    const release = () => {
      held.current = null;
    };
    el.addEventListener('scroll', onScroll, { passive: true });
    el.addEventListener('wheel', release, { passive: true });
    el.addEventListener('touchmove', release, { passive: true });
    resize.observe(el);
    if (space) resize.observe(space);
    return () => {
      el.removeEventListener('scroll', onScroll);
      el.removeEventListener('wheel', release);
      el.removeEventListener('touchmove', release);
      resize.disconnect();
    };
  }, [anchor, scrollParent]);

  useEffect(() => {
    if (first === 0 && items.length > 0) onReachStart?.();
  }, [first, items.length, onReachStart]);
  useEffect(() => {
    if (last !== undefined && last === items.length - 1) onReachEnd?.();
  }, [last, items.length, onReachEnd]);

  return (
    // A list read from the top keeps its place for Back (router.tsx); a timeline always opens at its end.
    <div ref={scrollRef} className={className} role={role} aria-label={label} onScroll={onScroll} data-scroll-restoration-id={!scrollParent && anchor === 'start' && label ? `vl:${label}` : undefined}>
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
