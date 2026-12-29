/* The laser (tico-tracker-moments i2, laser()): a soft 2px curved line from one thing to another, drawn on, then a
   ring splash where it lands. It says "this went there" (a task card to its dot in Tico's tracker) without moving
   either. Drawn on the one fixed layer (wash.ts layer()), so it crosses sheets. Ease-out only, under 300ms for the
   draw; at motion Off nothing travels: no line, only the splash fading where it lands. */
import { after, now, play } from './clock';
import { motionLevel } from './level';
import { layer } from './wash';

/** The draw (stroke-dashoffset), the splash after it, and the curve's lift above the higher end. */
export const LASER = { drawMs: 240, splashMs: 420, fadeMs: 300, lift: 40, ease: 'cubic-bezier(.23,1,.32,1)' } as const;

const SVG = 'http://www.w3.org/2000/svg';
let made = 0;

export interface LaserOpts {
  /** Called as it lands (at once at motion Off): show what arrived. */
  onHit?: () => void;
  /** The line's and splash's colour: a CSS colour, a token by default. */
  color?: string;
}

/** Where a laser leaves `a` and lands on `b`, in viewport px, and the curve's control point between them. */
export function laserPath(a: DOMRect, b: DOMRect): { x1: number; y1: number; x2: number; y2: number; cx: number; cy: number } {
  const x1 = a.right - Math.min(6, a.width / 2);
  const y1 = a.top + a.height / 2;
  const x2 = b.left + b.width / 2;
  const y2 = b.top + b.height / 2;
  return { x1, y1, x2, y2, cx: (x1 + x2) / 2, cy: Math.min(y1, y2) - LASER.lift };
}

function splash(x: number, y: number, color: string, travel: boolean): void {
  const s = document.createElement('i');
  s.className = 'fx-splash';
  s.style.left = `${x}px`;
  s.style.top = `${y}px`;
  s.style.borderColor = color;
  layer().appendChild(s);
  const ms = travel ? LASER.splashMs : LASER.fadeMs;
  play(
    s,
    travel
      ? [
          { transform: 'scale(.95)', opacity: 1 },
          { transform: 'scale(2.6)', opacity: 0 },
        ]
      : [{ opacity: 1 }, { opacity: 0 }],
    { duration: ms, easing: LASER.ease, fill: 'forwards' },
  );
  after(ms + 30, () => s.remove());
}

/** A laser from `from` to `to`. Nothing when either is gone or not laid out; `onHit` still runs. */
export function laser(from: Element, to: Element, opts: LaserOpts = {}): void {
  const color = opts.color ?? 'var(--st-on)';
  const a = from.getBoundingClientRect();
  const b = to.getBoundingClientRect();
  if (!from.isConnected || !to.isConnected || (!a.width && !a.height) || (!b.width && !b.height)) {
    opts.onHit?.();
    return;
  }
  const p = laserPath(a, b);
  const travel = motionLevel() !== 'off';
  if (!travel) {
    opts.onHit?.();
    splash(p.x2, p.y2, color, false);
    return;
  }
  const id = `fx-laser-${++made}`;
  const svg = document.createElementNS(SVG, 'svg');
  svg.setAttribute('class', 'fx-laser');
  svg.setAttribute('aria-hidden', 'true');
  svg.innerHTML =
    `<defs><linearGradient id="${id}" gradientUnits="userSpaceOnUse" x1="${p.x1}" y1="${p.y1}" x2="${p.x2}" y2="${p.y2}">` +
    `<stop offset="0" style="stop-color:${color};stop-opacity:.15"/><stop offset="1" style="stop-color:${color};stop-opacity:1"/>` +
    `</linearGradient></defs><path d="M${p.x1},${p.y1} Q${p.cx},${p.cy} ${p.x2},${p.y2}" fill="none" stroke="url(#${id})" stroke-width="2" stroke-linecap="round"/>`;
  layer().appendChild(svg);
  const path = svg.querySelector('path')!;
  const length = typeof path.getTotalLength === 'function' ? path.getTotalLength() : Math.hypot(p.x2 - p.x1, p.y2 - p.y1);
  path.style.strokeDasharray = `${length}`;
  const startAt = now();
  play(path, [{ strokeDashoffset: length }, { strokeDashoffset: 0 }], { duration: LASER.drawMs, easing: LASER.ease, fill: 'forwards' }, startAt);
  after(LASER.drawMs, () => {
    // what it aimed at went while it drew: nothing lands
    if (!to.isConnected) {
      svg.remove();
      return;
    }
    opts.onHit?.();
    splash(p.x2, p.y2, color, true);
    play(path, [{ opacity: 1 }, { opacity: 0 }], { duration: 200, easing: LASER.ease, fill: 'forwards' });
    after(LASER.splashMs, () => svg.remove());
  });
}
