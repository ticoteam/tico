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
/** One past the last column a page from `from` shows whole, at the planned width; a page of folded strips alone would
    show part of the next column, so it takes that column in. */
const pageEnd = (cols: Element[], from: number, avail: number) => {
  let end = from;
  while (end < cols.length && need(cols.slice(from, end + 1), MIN) <= avail + 0.5) end++;
  end = Math.max(end, from + 1);
  while (end < cols.length && !cols.slice(from, end).some(isOpen)) end++;
  return end;
};
const sameEdge = (a: Edge | null, b: Edge | null) => a === b || (!!a && !!b && a.waits === b.waits && a.stages.join() === b.stages.join());
/** How long a scroll stays still before it counts as ended, where the browser sends no `scrollend`. */
const SETTLE_MS = 150;

type Edges = { wrap: HTMLElement; prev: Edge | null; next: Edge | null };
type Step = { to: 'prev' | 'next' };

/**
 * Drawn inside the board; its arrows go into `.board-wrap`, outside the board's clip. `shape` changes whenever columns open, fold
 * or fill, so the fit runs again. The fit moves the board only for an arrow (or the first fit); otherwise it keeps the
 * column at the board's left edge where it is: the one the last fit put there while the board has not moved since, or
 * the one a scroll by hand left there, settled or not.
 */
export function BoardFit({ shape }: { shape: string }) {
  const ref = useRef<HTMLSpanElement>(null);
  // an arrow's press: a new object each time, so pressing the same arrow twice steps twice
  const [step, setStep] = useState<Step | null>(null);
  const taken = useRef<Step | null>(null);
  // the stage the last fit left at the left edge, its offset there and the scroll position it left the board at
  const placed = useRef<{ stage: string; offset: number; x: number } | null>(null);
  // the board's margins with no arrow beside it: the arrows' gutters widen them, and the fit decides on the width without
  // them, or the arrows would come and go with each fit
  const base = useRef<{ left: number; right: number } | null>(null);
  const refit = useRef<() => void>(() => {});
  const [edges, setEdges] = useState<Edges | null>(null);

  useLayoutEffect(() => {
    const inn = ref.current?.parentElement;
    const board = inn?.parentElement;
    const wrap = board?.parentElement;
    if (!inn || !board || !wrap) return;
    const fit = () => {
      const cols = Array.from(inn.querySelectorAll(':scope > .col'));
      if (document.documentElement.dataset.layout === 'cards' || !board.clientWidth) {
        wrap.classList.remove('has-more');
        inn.style.paddingRight = '';
        inn.style.removeProperty('--col-w');
        placed.current = null;
        return setEdges(null);
      }
      const css = getComputedStyle(board);
      const left = parseFloat(css.marginLeft) || 0;
      const right = parseFloat(css.marginRight) || 0;
      if (!wrap.classList.contains('has-more') && !wrap.querySelector(':scope > .board-more')) base.current = { left, right };
      const plain = board.clientWidth + right - (base.current?.right ?? right) + left - (base.current?.left ?? left);
      // read before `.has-more` changes: the board's width changing mid-fit could clamp a scroll the fit means to keep
      const scrolled = board.scrollLeft;
      const more = cols.length > 0 && need(cols, MIN) > plain - EDGE;
      wrap.classList.toggle('has-more', more);
      const avail = board.clientWidth - EDGE;
      const press = step !== taken.current ? step : null;
      taken.current = step;
      let from = 0;
      let offset = 0;
      if (more) {
        const was = placed.current;
        const kept = was && Math.abs(scrolled - was.x) <= 1 ? cols.findIndex((c) => stageOf(c) === was.stage) : -1;
        const here = kept >= 0 ? kept : leftmost(cols, scrolled);
        if (press?.to === 'next') from = Math.min(pageEnd(cols, here, avail), cols.length - 1);
        else if (press) from = Math.max(0, here - Math.max(1, pageEnd(cols, here, avail) - here));
        else if (was) {
          from = here;
          offset = kept >= 0 ? was.offset : scrolled - leftOf(cols, here);
        }
      }
      const end = pageEnd(cols, from, avail);
      const shown = cols.slice(from, end);
      const opens = shown.filter(isOpen).length;
      // capped only when nothing lies past the right edge: a capped column would leave part of the next one showing
      const cap = end < cols.length ? Infinity : MAX;
      const w = opens ? Math.min(cap, (avail - need(shown, 0)) / opens) : MIN;
      inn.style.setProperty('--col-w', `${w}px`);
      // room to bring a late stage to the left edge
      inn.style.paddingRight = more && from ? `${Math.max(0, avail - need(cols.slice(from), w))}px` : '';
      // read after the widths and padding above are written: the column's edge is where they put it
      const at = cols[from];
      const x = at ? leftOf(cols, from) + offset : 0;
      if (Math.abs(board.scrollLeft - x) > 1) board.scrollLeft = x;
      placed.current = at ? { stage: stageOf(at), offset, x: board.scrollLeft } : null;
      const next: Edges | null = more ? { wrap, prev: edge(cols.slice(0, from)), next: edge(cols.slice(end)) } : null;
      setEdges((was) => (was && next && was.wrap === next.wrap && sameEdge(was.prev, next.prev) && sameEdge(was.next, next.next) ? was : next));
    };
    refit.current = fit;
    fit();
  }, [shape, step]);

  // Kept across fits, so a live update in the middle of a scroll by hand does not lose it: once the scroll settles, the
  // fit runs again from where it left the board, and the arrows count from there.
  useLayoutEffect(() => {
    const board = ref.current?.parentElement?.parentElement;
    const wrap = board?.parentElement;
    if (!board || !wrap) return;
    let settle = 0;
    const settled = () => {
      clearTimeout(settle);
      if (wrap.classList.contains('has-more')) refit.current();
    };
    const onScroll = () => {
      clearTimeout(settle);
      settle = window.setTimeout(settled, SETTLE_MS);
    };
    board.addEventListener('scroll', onScroll, { passive: true });
    board.addEventListener('scrollend', settled);
    // The observer only measures; the fit writes layout in the next frame (writing it in the callback is a resize loop
    // WebKit warns about), and only when the board's width changed since the last fit.
    let width = board.clientWidth;
    let frame = 0;
    const ro =
      typeof ResizeObserver === 'undefined'
        ? null
        : new ResizeObserver(() => {
            const w = board.clientWidth;
            if (w === width) return;
            width = w;
            cancelAnimationFrame(frame);
            frame = requestAnimationFrame(() => refit.current());
          });
    ro?.observe(board);
    return () => {
      clearTimeout(settle);
      cancelAnimationFrame(frame);
      ro?.disconnect();
      board.removeEventListener('scroll', onScroll);
      board.removeEventListener('scrollend', settled);
    };
  }, []);

  const arrow = (e: Edge | null, cls: string, label: string, to: Step['to']) =>
    e && (
      <div className={`board-more ${cls}`}>
        <IconButton icon="chevron" label={label} size="sm" className={cls === 'is-prev' ? 'flip' : undefined} onClick={() => setStep({ to })} />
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
            {arrow(edges.prev, 'is-prev', 'Earlier stages', 'prev')}
            {arrow(edges.next, 'is-next', 'Later stages', 'next')}
          </>,
          edges.wrap,
        )}
    </>
  );
}
