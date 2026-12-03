import { useEffect, useLayoutEffect, useRef, useState, type DragEvent, type MouseEvent, type PointerEvent, type ReactNode } from 'react';
import type { IconName } from '@/kit/Icon';
import { IconButton } from '@/kit/IconButton';
import { motionLevel } from '@/motion';
import { swipeEnd, SWIPE_PX } from './tracker';

/* A row of Tico's tracker list that swipes (tico-tracker-moments i2, pick 4): right is Done, left Tomorrow where the
   row has it. The row follows the pointer (a finger, a mouse dragging it, or two fingers on a trackpad), over the word
   letting go does, which shows as it nears the threshold; let go past it and the row flies out and its slot closes,
   short of it and it springs back. The same two are buttons on the row while it is hovered or holds focus, which do it
   with no motion. A refusal puts the row back (the caller says why). */

export interface TrackSide {
  /** The word under the row: "Done", "Tomorrow". */
  label: string;
  /** The button's whole name. */
  name: string;
  icon: IconName;
  /** Does it; true once the server saved it. */
  run: () => Promise<boolean>;
}

/** How far a pointer moves before the row follows (a tap or a scroll moves less). */
const SLOP = 8;
/** A side the row does not have still gives a little, then springs back. */
const RESIST = 0.25;
/** Touches this close to the screen's left edge are the phone's own Back. */
const EDGE = 20;
/** The fling out, before the slot closes. */
export const FLING_MS = 160;
/** The slot closing (grid rows 1fr to 0fr). */
export const CLOSE_MS = 220;
/** A trackpad's swipe ends when its wheel events stop this long; its momentum after a release is not a new swipe. */
const WHEEL_IDLE = 140;
const WHEEL_QUIET = 400;

type Phase = 'rest' | 'drag' | 'fling' | 'gone';

interface Drag {
  pointer: number;
  x: number;
  y: number;
  on: boolean;
}

export function TrackSwipe({ right, left, children }: { right?: TrackSide; left?: TrackSide; children: ReactNode }) {
  const [dx, setDx] = useState(0);
  const [phase, setPhase] = useState<Phase>('rest');
  const [busy, setBusy] = useState(false);
  const box = useRef<HTMLDivElement>(null);
  const drag = useRef<Drag | null>(null);
  // the click a drag ends in lands on the row's link: it is the swipe's, not an open
  const swiped = useRef(false);
  const live = useRef(true);
  const timers = useRef<ReturnType<typeof setTimeout>[]>([]);
  // what the wheel handler (bound once) reads
  const now = useRef({ right, left, busy, phase });
  useLayoutEffect(() => {
    now.current = { right, left, busy, phase };
  });

  useEffect(() => {
    live.current = true;
    const pending = timers.current;
    return () => {
      live.current = false;
      pending.forEach(clearTimeout);
    };
  }, []);
  const later = (ms: number, fn: () => void) => void timers.current.push(setTimeout(fn, ms));

  const back = () => {
    setDx(0);
    setPhase('rest');
  };
  const go = async (side: 'right' | 'left', fly: boolean) => {
    const s = side === 'right' ? now.current.right : now.current.left;
    if (!s || now.current.busy) return back();
    setBusy(true);
    now.current.busy = true;
    if (fly && motionLevel() !== 'off') {
      const w = (box.current?.offsetWidth || 320) + 40;
      setDx(side === 'right' ? w : -w);
      setPhase('fling');
      later(FLING_MS, () => setPhase((p) => (p === 'fling' ? 'gone' : p)));
    } else if (fly) {
      // nothing travels: the row fades where it is, then its slot closes
      setDx(0);
      setPhase('gone');
    }
    let ok = false;
    try {
      ok = await s.run();
    } catch {
      ok = false;
    }
    if (!live.current) return;
    setBusy(false);
    // saved: the row stays gone until the list drops it; refused: back in its place
    if (!ok) back();
  };

  const down = (e: PointerEvent<HTMLDivElement>) => {
    if (drag.current) return;
    swiped.current = false;
    if (busy || phase !== 'rest' || !e.isPrimary || e.button > 0) return;
    if (e.pointerType === 'touch' && e.clientX < EDGE) return;
    drag.current = { pointer: e.pointerId, x: e.clientX, y: e.clientY, on: false };
  };
  const move = (e: PointerEvent<HTMLDivElement>) => {
    const d = drag.current;
    if (!d || d.pointer !== e.pointerId) return;
    const mx = e.clientX - d.x;
    if (!d.on) {
      const my = e.clientY - d.y;
      // up or down first: the list scrolls
      if (Math.abs(my) > SLOP && Math.abs(my) >= Math.abs(mx)) {
        drag.current = null;
        return;
      }
      if (Math.abs(mx) < SLOP) return;
      d.on = true;
      e.currentTarget.setPointerCapture?.(e.pointerId);
      setPhase('drag');
    }
    setDx((mx > 0 ? right : left) ? mx : mx * RESIST);
  };
  const up = (e: PointerEvent<HTMLDivElement>) => {
    const d = drag.current;
    if (!d || d.pointer !== e.pointerId) return;
    drag.current = null;
    if (!d.on) return;
    swiped.current = true;
    const end = swipeEnd(e.clientX - d.x, { right: !!right, left: !!left });
    if (end) void go(end, true);
    else back();
  };
  const cancel = (e: PointerEvent<HTMLDivElement>) => {
    if (drag.current?.pointer !== e.pointerId) return;
    const on = drag.current.on;
    drag.current = null;
    if (on) back();
  };
  const click = (e: MouseEvent) => {
    // only a pointer's click (detail 1 and up): Enter has none, and always opens
    if (!swiped.current || e.detail === 0) return;
    swiped.current = false;
    e.preventDefault();
    e.stopPropagation();
  };
  // a mouse dragging the row's link is a swipe, never the browser dragging the link away
  const noDrag = (e: DragEvent) => e.preventDefault();

  // Two fingers across a trackpad: the row follows the wheel's sideways travel, and ends when it stops.
  useEffect(() => {
    const el = box.current;
    if (!el) return;
    let acc = 0;
    let idle: ReturnType<typeof setTimeout> | undefined;
    let quiet = 0;
    const release = () => {
      const end = swipeEnd(acc, { right: !!now.current.right, left: !!now.current.left });
      acc = 0;
      quiet = Date.now() + WHEEL_QUIET;
      if (end) void go(end, true);
      else back();
    };
    const wheel = (e: WheelEvent) => {
      if (Math.abs(e.deltaX) <= Math.abs(e.deltaY)) return;
      e.preventDefault();
      const { busy: b, phase: p, right: r, left: l } = now.current;
      if (b || (p !== 'rest' && p !== 'drag') || Date.now() < quiet) return;
      // fingers moving right scroll left (deltaX < 0): the row goes right
      acc -= e.deltaX;
      setPhase('drag');
      setDx((acc > 0 ? r : l) ? acc : acc * RESIST);
      clearTimeout(idle);
      idle = setTimeout(release, WHEEL_IDLE);
    };
    el.addEventListener('wheel', wheel, { passive: false });
    return () => {
      el.removeEventListener('wheel', wheel);
      clearTimeout(idle);
    };
    // bound once: it reads the row's sides and state through `now`
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const showing = dx > 0 ? right : dx < 0 ? left : undefined;
  return (
    <div ref={box} className={['tr', phase === 'gone' && 'is-gone', busy && 'is-busy'].filter(Boolean).join(' ')} aria-busy={busy || undefined}>
      <div className="tr-in">
        <div className="tr-clip">
          {dx !== 0 && (
            <div className={dx > 0 ? 'tr-under is-right' : 'tr-under is-left'} aria-hidden="true">
              {showing && <span style={{ opacity: Math.min(1, Math.abs(dx) / SWIPE_PX) }}>{showing.label}</span>}
            </div>
          )}
          <div
            className={phase === 'drag' ? 'tr-top is-drag' : phase === 'fling' ? 'tr-top is-fling' : 'tr-top'}
            style={dx !== 0 ? { transform: `translateX(${dx}px)` } : undefined}
            onPointerDown={down}
            onPointerMove={move}
            onPointerUp={up}
            onPointerCancel={cancel}
            onLostPointerCapture={(e) => e.target === e.currentTarget && cancel(e)}
            onClickCapture={click}
            onDragStart={noDrag}
          >
            {children}
          </div>
        </div>
        {(left || right) && (
          <span className="tr-acts">
            {left && <IconButton icon={left.icon} label={left.name} size="sm" className="tr-act" disabled={busy} onClick={() => void go('left', false)} />}
            {right && <IconButton icon={right.icon} label={right.name} size="sm" className="tr-act" disabled={busy} onClick={() => void go('right', false)} />}
          </span>
        )}
      </div>
    </div>
  );
}
