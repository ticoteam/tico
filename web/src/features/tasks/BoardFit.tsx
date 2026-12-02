import { useLayoutEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { IconButton } from '@/kit/IconButton';
import { FlowMark } from '@/kit/FlowMark';

/* The board's fit (list.js fitBoard): whole columns only. Open columns share one width so the columns on screen end on
   the board's right edge; what does not fit lies past that edge, behind an arrow that says how many stages are there
   and how many of their tasks wait on you. MIN is the width a column is planned at; EDGE leaves room for a card's
   outline at both ends. */
const GAP = 10;
const STRIP = 40;
const MIN = 224;
const MAX = 400;
const EDGE = 4;

interface Edge {
  stages: string[];
  waits: number;
}

const isOpen = (c: Element) => !c.classList.contains('is-fold');
const need = (list: Element[], w: number) => list.reduce((s, c) => s + (isOpen(c) ? w : STRIP), 0) + GAP * Math.max(0, list.length - 1);
const stageOf = (c: Element) => c.getAttribute('data-target')?.slice('stage:'.length) ?? '';
/** The column's own count of tasks that wait on you, from its head: the number beside the mark (the mark has a `b` of
    its own, an empty one). */
const waitsIn = (c: Element) => Number(c.querySelector(':scope > .col-head > .col-flow > b')?.textContent || 0);
const edge = (list: Element[]): Edge | null =>
  list.length ? { stages: list.map(stageOf), waits: list.reduce((n, c) => n + waitsIn(c), 0) } : null;

/** A column's left edge in the board's scroll space. */
const leftOf = (cols: Element[], i: number) => (cols[i] as HTMLElement).offsetLeft - (cols[0] as HTMLElement).offsetLeft;
/** The first column whose left edge is at or past the board's scroll position: the column a scroll left at the left
    edge. */
const leftmost = (cols: Element[], x: number) => {
  for (let i = 0; i < cols.length; i++) if (leftOf(cols, i) >= x - 1) return i;
  return Math.max(0, cols.length - 1);
};
/** How long a scroll stays still before it counts as ended, where the browser sends no `scrollend`. */
const SETTLE_MS = 150;

/**
 * Drawn inside the board; its arrows go into `.board-wrap`, outside the board's clip. `shape` changes whenever columns open, fold
 * or fill, so the fit runs again. The fit moves the board only when the column at its left edge changes (an arrow, or the
 * first fit); a scroll by hand moves that column itself, so a live update that changes `shape` keeps the board where it is.
 */
export function BoardFit({ shape }: { shape: string }) {
  const ref = useRef<HTMLSpanElement>(null);
  const [start, setStart] = useState(0);
  // the column the board was last put at by the fit or left at by a scroll; null before the first fit
  const placed = useRef<number | null>(null);
  const [edges, setEdges] = useState<{ wrap: HTMLElement; prev: Edge | null; next: Edge | null; end: number } | null>(null);

  useLayoutEffect(() => {
    const inn = ref.current?.parentElement;
    const board = inn?.parentElement;
    const wrap = board?.parentElement;
    if (!inn || !board || !wrap) return;
    const cards = () => document.documentElement.dataset.layout === 'cards';
    const fit = () => {
      const cols = Array.from(inn.querySelectorAll(':scope > .col'));
      if (cards() || !board.clientWidth) {
        wrap.classList.remove('has-more');
        inn.style.paddingRight = '';
        inn.style.removeProperty('--col-w');
        placed.current = null;
        return setEdges(null);
      }
      // The board's width without the arrow's gutter, read without taking `.has-more` off: clearing it (or the right
      // padding) mid-fit would shrink the board and clamp a scroll the fit means to keep.
      const gutter = wrap.classList.contains('has-more') ? parseFloat(getComputedStyle(board).marginRight) || 0 : 0;
      const more = need(cols, MIN) > board.clientWidth + gutter - EDGE;
      wrap.classList.toggle('has-more', more);
      const avail = board.clientWidth - EDGE;
      const from = more ? Math.min(start, Math.max(0, cols.length - 1)) : 0;
      const moved = placed.current !== from;
      // where the left column sits against the board's left edge, kept across a fit that does not move it
      const offset = !moved && cols[from] ? board.scrollLeft - leftOf(cols, from) : 0;
      let end = from;
      while (end < cols.length && need(cols.slice(from, end + 1), MIN) <= avail + 0.5) end++;
      end = Math.max(end, from + 1);
      // a page of folded strips alone would show part of the next column: take that column in
      while (end < cols.length && !cols.slice(from, end).some(isOpen)) end++;
      const shown = cols.slice(from, end);
      const opens = shown.filter(isOpen).length;
      // capped only when nothing lies past the right edge: a capped column would leave part of the next one showing
      const cap = end < cols.length ? Infinity : MAX;
      const w = opens ? Math.min(cap, (avail - need(shown, 0)) / opens) : MIN;
      inn.style.setProperty('--col-w', `${w}px`);
      // room to bring a late stage to the left edge
      inn.style.paddingRight = more && from ? `${Math.max(0, avail - need(cols.slice(from), w))}px` : '';
      // read after the widths and padding above are written: the column's edge is where they put it
      const x = cols[from] ? leftOf(cols, from) + offset : 0;
      if (moved || Math.abs(board.scrollLeft - x) > 1) board.scrollLeft = x;
      placed.current = from;
      setEdges(more ? { wrap, prev: edge(cols.slice(0, from)), next: edge(cols.slice(end)), end } : null);
    };
    fit();
    // A scroll by hand moves the left column: once it settles, the arrows and the next fit start from there.
    let settle = 0;
    const settled = () => {
      clearTimeout(settle);
      if (cards() || !wrap.classList.contains('has-more')) return;
      const cols = Array.from(inn.querySelectorAll(':scope > .col'));
      if (!cols.length) return;
      const i = leftmost(cols, board.scrollLeft);
      if (i === placed.current) return;
      placed.current = i;
      setStart(i);
    };
    const onScroll = () => {
      clearTimeout(settle);
      settle = window.setTimeout(settled, SETTLE_MS);
    };
    board.addEventListener('scroll', onScroll, { passive: true });
    board.addEventListener('scrollend', settled);
    const unlisten = () => {
      clearTimeout(settle);
      board.removeEventListener('scroll', onScroll);
      board.removeEventListener('scrollend', settled);
    };
    if (typeof ResizeObserver === 'undefined') return unlisten;
    // The observer only measures; the fit writes layout in the next frame (writing it in the callback is a resize loop
    // WebKit warns about), and only when the board's width changed since the last fit.
    let width = board.clientWidth;
    let frame = 0;
    const ro = new ResizeObserver(() => {
      const w = board.clientWidth;
      if (w === width) return;
      width = w;
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(fit);
    });
    ro.observe(board);
    return () => {
      unlisten();
      cancelAnimationFrame(frame);
      ro.disconnect();
    };
  }, [shape, start]);

  const arrow = (e: Edge | null, cls: string, label: string, to: number) =>
    e && (
      <div className={`board-more ${cls}`}>
        <IconButton icon="chevron" label={label} size="sm" className={cls === 'is-prev' ? 'flip' : undefined} onClick={() => setStart(to)} />
        <span className="more-n">+{e.stages.length}</span>
        {e.waits > 0 && (
          <span className="col-flow" title={`${e.waits} wait${e.waits === 1 ? 's' : ''} on you`}>
            <FlowMark />
            <b>{e.waits}</b>
          </span>
        )}
      </div>
    );

  return (
    <>
      <span ref={ref} hidden />
      {edges &&
        createPortal(
          <>
            {arrow(edges.prev, 'is-prev', 'Earlier stages', Math.max(0, start - Math.max(1, edges.end - start)))}
            {arrow(edges.next, 'is-next', 'Later stages', edges.end)}
          </>,
          edges.wrap,
        )}
    </>
  );
}
