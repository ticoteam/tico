import { useEffect, useRef, useState, type MouseEvent, type PointerEvent, type ReactNode } from 'react';
import { Icon, type IconName } from '@/kit/Icon';
import { IconButton } from '@/kit/IconButton';
import './Swipe.css';

/** What a row does when swiped one way, and its ← or → on a desktop's hover. */
export interface SwipeSide {
  /** What the swipe's reveal and the button say: "Bot QA", "Done", "Snooze". */
  label: string;
  /** The button's whole name, read aloud and on hover: "Move to Bot QA". */
  name: string;
  icon: IconName;
  /** Does it. The row stays, muted, until it settles: the server's answer, never a guess. */
  run: () => Promise<unknown>;
}

/** One change at a time for a row: whatever starts it (a swipe, its ← →, a button of the row's own) waits while one
    runs, so nothing sends twice. */
export interface SwipeGuard {
  busy: boolean;
  go: (run: () => Promise<unknown>) => Promise<void>;
}

export function useSwipeGuard(): SwipeGuard {
  const [busy, setBusy] = useState(false);
  // the state draws; the ref refuses a second start in the same moment, before the state has drawn
  const running = useRef(false);
  const live = useRef(true);
  useEffect(() => {
    live.current = true;
    return () => {
      live.current = false;
    };
  }, []);
  const go = async (run: () => Promise<unknown>) => {
    if (running.current) return;
    running.current = true;
    setBusy(true);
    try {
      await run();
    } finally {
      running.current = false;
      if (live.current) setBusy(false);
    }
  };
  return { busy, go };
}

/** How far a finger travels before the row follows it (a scroll or a tap moves less). */
const SLOP = 10;
/** How far a swipe must go to count: this much, or a third of the row on a narrow one. */
const FAR = 96;
/** A side that does nothing still gives a little, then springs back. */
const RESIST = 0.25;
/** Touches this close to the screen's left edge are the phone's own Back. */
const EDGE = 20;

interface Drag {
  pointer: number;
  x: number;
  y: number;
  width: number;
  on: boolean;
  /** The sides as the row was drawn when the finger went down: a redraw mid-swipe (a newer version of the task) never
      changes what letting go sends. */
  left: SwipeSide | undefined;
  right: SwipeSide | undefined;
}

/**
 * A list row that swipes (P10): right does `right`, left does `left`, each once the finger lets go past FAR; a side
 * with nothing springs back. The same two are ← and → beside the row, shown while it is hovered or holds keyboard
 * focus (not with `buttons` false: a row with its own button for it, which shares `guard`). Either way the row stays
 * where it is, muted, until the work answers; what it changed then moves the row.
 */
export function Swipe({
  left,
  right,
  buttons = true,
  guard,
  children,
}: {
  left?: SwipeSide;
  right?: SwipeSide;
  buttons?: boolean;
  guard?: SwipeGuard;
  children: ReactNode;
}) {
  const own = useSwipeGuard();
  const { busy, go } = guard ?? own;
  const [dx, setDx] = useState(0);
  const drag = useRef<Drag | null>(null);
  // the click a finger's swipe ends in lands on the row's link: that click is the swipe's, not an open
  const swiped = useRef(false);

  const down = (e: PointerEvent<HTMLDivElement>) => {
    // a second finger while one swipes is not a new swipe
    if (drag.current) return;
    swiped.current = false;
    // a mouse has the ← → buttons; a finger near the edge is going Back
    if (busy || e.pointerType === 'mouse' || !e.isPrimary || e.clientX < EDGE) return;
    drag.current = { pointer: e.pointerId, x: e.clientX, y: e.clientY, width: e.currentTarget.offsetWidth, on: false, left, right };
  };
  const move = (e: PointerEvent<HTMLDivElement>) => {
    const d = drag.current;
    if (!d || d.pointer !== e.pointerId) return;
    const mx = e.clientX - d.x;
    if (!d.on) {
      const my = e.clientY - d.y;
      // up or down first: the list scrolls, and this touch is not a swipe
      if (Math.abs(my) > SLOP && Math.abs(my) >= Math.abs(mx)) {
        drag.current = null;
        return;
      }
      if (Math.abs(mx) < SLOP) return;
      d.on = true;
      e.currentTarget.setPointerCapture?.(e.pointerId);
    }
    setDx((mx > 0 ? d.right : d.left) ? mx : mx * RESIST);
  };
  const up = (e: PointerEvent<HTMLDivElement>) => {
    const d = drag.current;
    if (!d || d.pointer !== e.pointerId) return;
    drag.current = null;
    if (!d.on) return;
    swiped.current = true;
    setDx(0);
    const mx = e.clientX - d.x;
    const side = mx > 0 ? d.right : d.left;
    if (side && Math.abs(mx) >= Math.min(FAR, d.width / 3 || FAR)) void go(side.run);
  };
  // the swiping finger's own end without a let-go (the browser took it): back in place
  const cancel = (e: PointerEvent<HTMLDivElement>) => {
    if (drag.current?.pointer !== e.pointerId) return;
    drag.current = null;
    setDx(0);
  };
  // the row's own capture lost. A touch is captured first by what it landed on (the row's link); the swipe taking
  // that capture fires the link's lostpointercapture, which bubbles here and is not this row's
  const lost = (e: PointerEvent<HTMLDivElement>) => {
    if (e.target !== e.currentTarget) return;
    cancel(e);
  };
  const click = (e: MouseEvent) => {
    // only a pointer's click (detail 1 and up): Enter and assistive presses have none, and always open
    if (!swiped.current || e.detail === 0) return;
    swiped.current = false;
    e.preventDefault();
    e.stopPropagation();
  };

  const showing = dx > 0 ? right : dx < 0 ? left : undefined;
  return (
    <div className={['sw', busy && 'is-busy', dx !== 0 && 'is-dragging'].filter(Boolean).join(' ')} aria-busy={busy || undefined}>
      <div
        className="sw-clip"
        onPointerDown={down}
        onPointerMove={move}
        onPointerUp={up}
        onPointerCancel={cancel}
        onLostPointerCapture={lost}
        onClickCapture={click}
      >
        {dx !== 0 && (
          <div className={dx > 0 ? 'sw-reveal is-right' : 'sw-reveal is-left'} aria-hidden="true">
            {showing && (
              <>
                <Icon name={showing.icon} className={dx < 0 ? 'sw-flip' : undefined} />
                <span>{showing.label}</span>
              </>
            )}
          </div>
        )}
        <div className="sw-row" style={dx !== 0 ? { transform: `translateX(${dx}px)` } : undefined}>
          {children}
        </div>
      </div>
      {buttons && (left || right) && (
        <span className="sw-acts">
          {left && <IconButton icon={left.icon} label={left.name} size="sm" className="sw-act sw-left" disabled={busy} onClick={() => go(left.run)} />}
          {right && <IconButton icon={right.icon} label={right.name} size="sm" className="sw-act" disabled={busy} onClick={() => go(right.run)} />}
        </span>
      )}
    </div>
  );
}
