import { useEffect, useLayoutEffect, useRef, useState, type DragEvent, type MouseEvent, type PointerEvent, type ReactNode } from 'react';
import type { IconName } from '@/kit/Icon';
import { IconButton } from '@/kit/IconButton';
import { motionLevel } from '@/motion';
import { swipeEnd, SWIPE_PX } from './tracker';

/* A row of Tico's tracker list that swipes (tico-tracker-moments i2, pick 4): right is Done, left Tomorrow where the
   row has it. The row follows the pointer (a finger, or a mouse dragging it), over the word letting go does, which
   shows as it nears the threshold; let go past it and the row flies out, and only then is the change sent: its
   optimistic patch drops the row, and the list closes the gap once (its FLIP). Short of it, the row springs back. A
   trackpad's sideways scroll never commits (its momentum could). The same two are buttons on the row while it is
   hovered or holds focus, which do it with no motion: `onStill(true)` as one starts, so the list moves nothing for
   it, and `onStill(false)` if it is refused. A refusal puts the row back (the caller says why); a save calls `onDone`,
   so the list drops the row at once where no patch does (a snooze). */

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
/** The fling out, before the change is sent. */
export const FLING_MS = 160;

type Phase = 'rest' | 'drag' | 'fling';

interface Drag {
  pointer: number;
  x: number;
  y: number;
  on: boolean;
}

export function TrackSwipe({
  right,
  left,
  onStill,
  onDone,
  children,
}: {
  right?: TrackSide;
  left?: TrackSide;
  onStill?: (on: boolean) => void;
  /** Saved: the row may go (also after the list closed mid-fling). */
  onDone?: () => void;
  children: ReactNode;
}) {
  const [dx, setDx] = useState(0);
  const [phase, setPhase] = useState<Phase>('rest');
  const [busy, setBusy] = useState(false);
  const box = useRef<HTMLDivElement>(null);
  const drag = useRef<Drag | null>(null);
  // the click a drag ends in lands on the row's link: it is the swipe's, not an open
  const swiped = useRef(false);
  const live = useRef(true);
  // what a change reads as it runs: the sides as drawn, and whether one already runs
  const now = useRef({ right, left, onDone, busy, phase });
  useLayoutEffect(() => {
    now.current = { right, left, onDone, busy, phase };
  });

  useEffect(() => {
    live.current = true;
    return () => {
      live.current = false;
    };
  }, []);

  const back = () => {
    setDx(0);
    setPhase('rest');
  };
  const go = async (side: 'right' | 'left', fly: boolean) => {
    const s = side === 'right' ? now.current.right : now.current.left;
    if (!s || now.current.busy) return back();
    setBusy(true);
    now.current.busy = true;
    if (fly) {
      // out of sight first (at motion Off it only fades), then sent; the list closing mid-fling still sends it
      const w = (box.current?.offsetWidth || 320) + 40;
      setDx(motionLevel() === 'off' ? 0 : side === 'right' ? w : -w);
      setPhase('fling');
      await new Promise((done) => setTimeout(done, FLING_MS));
    } else onStill?.(true);
    let ok = false;
    try {
      ok = await s.run();
    } catch {
      ok = false;
    }
    if (!ok && !fly) onStill?.(false);
    if (ok) now.current.onDone?.();
    if (!live.current) return;
    setBusy(false);
    // saved: the row stays out as the list drops it; refused: back in its place
    if (!ok) back();
  };

  const down = (e: PointerEvent<HTMLDivElement>) => {
    // another finger while one swipes is not a new swipe; anything else starts afresh (a press let go off the row left
    // no end here, and its start must not count)
    if (drag.current?.on && drag.current.pointer !== e.pointerId) return;
    drag.current = null;
    swiped.current = false;
    if (busy || phase !== 'rest' || !e.isPrimary || e.button > 0) return;
    if (e.pointerType === 'touch' && e.clientX < EDGE) return;
    drag.current = { pointer: e.pointerId, x: e.clientX, y: e.clientY, on: false };
  };
  const move = (e: PointerEvent<HTMLDivElement>) => {
    const d = drag.current;
    if (!d || d.pointer !== e.pointerId) return;
    // a mouse moving with its button up is no drag: the press ended off the row
    if (e.pointerType === 'mouse' && !(e.buttons & 1)) {
      drag.current = null;
      if (d.on) back();
      return;
    }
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

  const showing = dx > 0 ? right : dx < 0 ? left : undefined;
  return (
    <div ref={box} className={['tr', phase !== 'rest' && 'is-moving', busy && 'is-busy'].filter(Boolean).join(' ')} aria-busy={busy || undefined}>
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
