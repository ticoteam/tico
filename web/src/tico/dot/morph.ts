/* The Dot as liquid: one body that flows into the shape of what Tico is doing.
   Each shape is a small distance field, so any shape can flow into any other, holes included. Frames run only while a
   shape changes. A held shape is one still path, and dot.css moves it with transforms alone. */
import { after, clamp, eio, f, isFrozen, levelRank, now, onFrame, play, stop } from '@/motion';
import { BLOB } from './shapes';

export type Glyph = 'dot' | 'bean' | 'mug' | 'search' | 'doc' | 'calendar' | 'mail' | 'pencil' | 'send' | 'task' | 'goal' | 'code' | 'bubble' | 'check';

/** One step of a drawing, in a 100 by 100 box: add or cut a line or a filled polygon, grown by `r` into round corners. */
type Step = [op: 'fill' | 'line' | 'cutFill' | 'cutLine', r: number, ...points: number[]];

const turn = (deg: number, ...points: number[]): number[] => {
  const c = Math.cos((deg * Math.PI) / 180);
  const s = Math.sin((deg * Math.PI) / 180);
  return points.map((v, i) => (i % 2 ? 50 + (points[i - 1]! - 50) * s + (v - 50) * c : 50 + (v - 50) * c - (points[i + 1]! - 50) * s));
};

/** The resting Dot's own outline (--r-blob), so the hand-over between the CSS mark and the liquid is not seen. */
function blob(): number[] {
  const [a, b, c, d, e, g, h, i] = BLOB[0];
  const corners = [[100 - b, g, b, g, -90], [100 - c, 100 - h, c, h, 0], [d, 100 - i, d, i, 90], [a, e, a, e, 180]] as const;
  return corners.flatMap(([x, y, rx, ry, from]) =>
    Array.from({ length: 10 }, (_, k) => ((from + k * 9) * Math.PI) / 180).flatMap((t) => [x + rx * Math.cos(t), y + ry * Math.sin(t)]),
  );
}

const box = (x0: number, y0: number, x1: number, y1: number) => [x0, y0, x1, y0, x1, y1, x0, y1];

/** Points along a curve, `n` steps from `a` to `b`. */
const curve = (n: number, a: number, b: number, point: (t: number) => [number, number]) => Array.from({ length: n + 1 }, (_, i) => point(a + ((b - a) * i) / n)).flat();

const DRAWINGS: Record<Glyph, () => Step[]> = {
  dot: () => [['fill', 0, ...blob()]],
  bean: () => [
    ['fill', 6, ...turn(35, ...curve(47, 0, 6.15, (t) => [50 + 25 * Math.cos(t), 50 + 38 * Math.sin(t)]))],
    ['cutLine', 3.5, ...turn(35, ...curve(20, 0, 100, (y) => [50 + 5 * Math.sin((y * Math.PI) / 50), y]))],
  ],
  mug: () => [
    ['line', 5, 62, 38, ...curve(16, -Math.PI / 2, Math.PI / 2, (t) => [71 + 15 * Math.cos(t), 52 + 14 * Math.sin(t)]), 62, 66],
    ['fill', 6, ...box(17, 28, 65, 58)],
    ['fill', 21, ...box(32, 43, 50, 63)],
  ],
  search: () => [['line', 34, 42, 42], ['cutLine', 22, 42, 42], ['line', 7, 66, 66, 86, 86]],
  doc: () => [
    ['fill', 9, 27, 17, 55, 17, 73, 35, 73, 83, 27, 83],
    ['cutLine', 3, 35, 46, 65, 46], ['cutLine', 3, 35, 60, 65, 60], ['cutLine', 3, 35, 74, 51, 74],
  ],
  calendar: () => [
    ['fill', 11, ...box(21, 28, 79, 81)],
    ['cutLine', 9.5, 31, 8, 31, 22], ['cutLine', 9.5, 69, 8, 69, 22],
    ['line', 4.5, 31, 10, 31, 23], ['line', 4.5, 69, 10, 69, 23],
    ['cutLine', 2.5, 0, 41, 100, 41],
    ...[[22, 53], [44, 53], [66, 53], [22, 71], [44, 71]].map(([x, y]): Step => ['cutFill', 1, ...box(x!, y!, x! + 12, y! + 9)]),
  ],
  mail: () => [['fill', 10, ...box(18, 30, 82, 70)], ['cutLine', 3.5, 4, 28, 46, 56, 54, 56, 96, 28]],
  pencil: () => [
    ['fill', 5, ...turn(45, 42, 3, 58, 3, 58, 72, 50, 92, 42, 72)],
    ['cutLine', 3, ...turn(45, 30, 15, 70, 15)], ['cutLine', 2.5, ...turn(45, 30, 74, 70, 74)],
  ],
  send: () => [['fill', 3, 12, 45, 88, 13, 63, 86, 47, 58], ['cutLine', 3, 45, 60, 73, 30]],
  task: () => [['fill', 13, ...box(31, 31, 69, 69)], ['cutLine', 4.5, 34, 51, 45, 62, 67, 38]],
  goal: () => [['line', 5, 27, 14, 27, 88], ['fill', 4, 27, 20, 82, 20, 69, 38, 82, 56, 27, 56]],
  code: () => [['fill', 10, ...box(22, 30, 78, 70)], ['cutLine', 3.5, 28, 38, 41, 50, 28, 62], ['cutLine', 3.5, 50, 63, 69, 63]],
  bubble: () => [['fill', 24, ...box(32, 38, 68, 48)], ['fill', 3, 25, 60, 48, 66, 25, 87]],
  check: () => [['line', 9, 17, 54, 41, 77, 84, 26]],
};

const N = 64;
const LOW = -12;
const CELL = 124 / (N - 1);
const at = (i: number) => LOW + i * CELL;

/** How far a point is from the edge of one step: negative inside. */
function reach(points: number[], closed: boolean, x: number, y: number): number {
  const n = points.length;
  let best = Infinity;
  let inside = false;
  for (let i = 0, j = closed ? n - 2 : 0; i < n; j = i, i += 2) {
    const ax = points[j]!;
    const ay = points[j + 1]!;
    const bx = points[i]! - ax;
    const by = points[i + 1]! - ay;
    const px = x - ax;
    const py = y - ay;
    const k = clamp((px * bx + py * by) / (bx * bx + by * by || 1));
    const dx = px - bx * k;
    const dy = py - by * k;
    best = Math.min(best, dx * dx + dy * dy);
    if (closed && ay > y !== ay + by > y && px < (bx * py) / by) inside = !inside;
  }
  return inside ? -Math.sqrt(best) : Math.sqrt(best);
}

const fields = new Map<Glyph, Float32Array>();

/** A shape's field, worked out the first time it is needed. */
function fieldOf(glyph: Glyph): Float32Array {
  const known = fields.get(glyph);
  if (known) return known;
  const out = new Float32Array(N * N).fill(1e3);
  for (const [op, r, ...points] of DRAWINGS[glyph]()) {
    const closed = op === 'fill' || op === 'cutFill';
    const cut = op === 'cutFill' || op === 'cutLine';
    for (let k = 0; k < out.length; k++) {
      const d = reach(points, closed, at(k % N), at((k / N) | 0)) - r;
      out[k] = cut ? Math.max(out[k]!, -d) : Math.min(out[k]!, d);
    }
  }
  fields.set(glyph, out);
  return out;
}

function read(field: Float32Array, x: number, y: number): number {
  const u = Math.min(N - 1.001, Math.max(0, (x - LOW) / CELL));
  const v = Math.min(N - 1.001, Math.max(0, (y - LOW) / CELL));
  const i = u | 0;
  const j = v | 0;
  const k = j * N + i;
  const top = field[k]! + (field[k + 1]! - field[k]!) * (u - i);
  const low = field[k + N]! + (field[k + N + 1]! - field[k + N]!) * (u - i);
  return top + (low - top) * (v - j);
}

/** Marching squares: for each of the 16 corner patterns, the edges a line enters and leaves by (top, right, bottom, left). */
const LINES = ['', '30', '01', '31', '12', '3012', '02', '32', '23', '20', '0123', '21', '13', '10', '03', ''].map((s) => [...s].map(Number));

/** The outline of everything under zero, as one path. */
export function outline(field: Float32Array): string {
  const next = new Map<number, [to: number, x: number, y: number]>();
  const edge = (i: number, j: number, side: number) => (side === 0 ? j * N + i : side === 2 ? (j + 1) * N + i : side === 3 ? j * N + i : j * N + i + 1) * 2 + (side % 2);
  for (let j = 0; j < N - 1; j++) {
    for (let i = 0; i < N - 1; i++) {
      const k = j * N + i;
      const sides = LINES[+(field[k]! < 0) + 2 * +(field[k + 1]! < 0) + 4 * +(field[k + N + 1]! < 0) + 8 * +(field[k + N]! < 0)]!;
      for (let m = 0; m < sides.length; m += 2) {
        const from = edge(i, j, sides[m]!);
        const p = from >> 1;
        const down = from % 2;
        const a = field[p]!;
        const cut = a / (a - field[p + (down ? N : 1)]!);
        next.set(from, [edge(i, j, sides[m + 1]!), at((p % N) + (down ? 0 : cut)), at(((p / N) | 0) + (down ? cut : 0))]);
      }
    }
  }
  let d = '';
  for (const first of next.keys()) {
    const xs: number[] = [];
    const ys: number[] = [];
    for (let step = next.get(first), k = first; step; step = next.get(k)) {
      next.delete(k);
      xs.push(step[1]);
      ys.push(step[2]);
      k = step[0];
    }
    // Curve from middle to middle of each side, so the grid does not show at large sizes.
    const n = xs.length;
    const mid = (v: number[], i: number) => ((v[i]! + v[(i + 1) % n]!) / 2).toFixed(1);
    d += `M${mid(xs, n - 1)} ${mid(ys, n - 1)}`;
    for (let i = 0; i < n; i++) d += `Q${xs[i]!.toFixed(1)} ${ys[i]!.toFixed(1)} ${mid(xs, i)} ${mid(ys, i)}`;
    d += 'Z';
  }
  return d;
}

const outlines = new Map<Glyph, string>();
export function outlineOf(glyph: Glyph): string {
  let d = outlines.get(glyph);
  if (d === undefined) outlines.set(glyph, (d = outline(fieldOf(glyph))));
  return d;
}

type Move = 'melt' | 'fold' | 'hop';
const MS: Record<Move, number> = { melt: 420, fold: 620, hop: 540 };
/** Steps can change several times a second. Each shape is held this long, then the newest one is drawn. */
const HOLD_MS = 600;
const HINGE = 50;

const span = (p: number, a: number, b: number) => eio(clamp((p - a) / (b - a)));
const rise = (p: number, a = 0, b = 1) => Math.sin(Math.PI * clamp((p - a) / (b - a)));

/** Where the whole body is during a fold or a hop: lifted, squashed, turned. */
type Pose = { y: number; squash: number; turn: number };
const UPRIGHT: Pose = { y: 0, squash: 0, turn: 0 };

export type Liquid = {
  /** Flow into a shape. `at once` skips the wait for the shape on screen. */
  to(glyph: Glyph, atOnce?: boolean): void;
  /** Draw a newly attached Dot as the others are. */
  join(w: HTMLElement): void;
  reset(): void;
};

export function createLiquid(wrappers: Set<HTMLElement>): Liquid {
  let shown: Glyph = 'dot';
  let goal: Glyph = 'dot';
  let from = fieldOf('dot');
  const body = new Float32Array(N * N);
  let flap: Float32Array | null = null;
  let pose = UPRIGHT;
  let left = UPRIGHT;
  let stopFrames: (() => void) | null = null;
  let endMove: (() => void) | null = null;
  let endHold: (() => void) | null = null;
  let asked = false;
  let hurry = false;

  function draw(d: string, over = '', tf = ''): void {
    for (const w of wrappers) {
      const [a, b] = w.querySelectorAll('.morph path');
      a?.setAttribute('d', d);
      b?.setAttribute('d', over);
      if (tf) a?.parentElement?.setAttribute('transform', tf);
      else a?.parentElement?.removeAttribute('transform');
    }
  }

  function mark(w: HTMLElement, held: boolean): void {
    if (!w.querySelector('.morph')) return; // the plain logo is always the Dot
    w.classList.toggle('has-form', !held || shown !== 'dot');
    w.querySelector('.morph')?.setAttribute('class', `morph${held && shown !== 'dot' ? ` is-${shown}` : ''}`);
  }

  function halt(): void {
    for (const end of [stopFrames, endMove, endHold]) end?.();
    stopFrames = endMove = endHold = null;
  }

  function settle(): void {
    halt();
    flap = null;
    pose = UPRIGHT;
    // The Dot's own outline stays under the face while that fades in.
    draw(outlineOf(shown));
    for (const w of wrappers) mark(w, true);
    if (shown === 'dot') return next();
    endHold = after(HOLD_MS, () => {
      endHold = null;
      next();
    });
  }

  function next(): void {
    if (goal !== shown) start(goal);
  }

  function start(target: Glyph): void {
    // Changed midway, it flows on from the body as it is drawn now.
    const over = flap;
    from = stopFrames ? body.map((v, k) => (over ? Math.min(v, over[k]!) : v)) : fieldOf(shown);
    left = { ...pose, turn: pose.turn > 180 ? pose.turn - 360 : pose.turn };
    halt();
    const plain = shown === 'dot' || shown === 'bean';
    shown = target;
    const level = levelRank();
    const seen = [...wrappers].some((w) => !w.classList.contains('is-idle'));
    if (!level || !seen) return settle();
    for (const w of wrappers) {
      // Ease out of the held shape's sway rather than jumping upright.
      const svg = w.querySelector('.morph');
      const tilt = svg && getComputedStyle(svg).transform;
      mark(w, false);
      if (svg && tilt && tilt !== 'none') {
        const back = play(svg, [{ transform: tilt }, { transform: 'none' }], { duration: 160, easing: 'ease-out' });
        after(160, () => stop(back));
      }
    }
    const move: Move = level < 2 ? 'melt' : target === 'mug' && plain ? 'fold' : target === 'check' ? 'hop' : 'melt';
    const t0 = now();
    stopFrames = onFrame((t) => {
      const p = (t - t0) / MS[move];
      if (p < 1) paint(clamp(p), target, move, level);
      else settle();
    });
    // A frozen clock and a hidden tab run no frames, so the end has a timer too.
    endMove = after(MS[move], settle);
  }

  function paint(p: number, target: Glyph, move: Move, level: number): void {
    const A = from;
    const D = fieldOf('dot');
    const B = fieldOf(target);
    const w = move === 'melt' ? eio(p) : move === 'fold' ? span(p, 0.36, 0.64) : span(p, 0.22, 0.7);
    // By way of the Dot, so two detailed shapes never tangle.
    const [ka, kd, kb] = [(1 - w) ** 2, 2 * w * (1 - w), w * w];
    const sway = move === 'melt' && level > 1 ? 4.5 * rise(p) : 0;
    // The top half folds down over the lower one (1 is open, -1 is shut), then opens as the new shape.
    const open = move === 'fold' ? Math.cos(Math.PI * (span(p, 0, 0.45) - span(p, 0.55, 1))) : 1;
    flap = open < 0 ? (flap ?? new Float32Array(N * N)) : null;
    const mixed = (x: number, y: number) => ka * read(A, x, y) + kd * read(D, x, y) + kb * read(B, x, y);
    for (let j = 0, k = 0; j < N; j++) {
      const y = at(j);
      const top = y < HINGE;
      for (let i = 0; i < N; i++, k++) {
        const x = at(i);
        if (move !== 'fold') {
          body[k] = sway
            ? mixed(x + sway * Math.sin(y * 0.075 + p * 7), y + sway * Math.sin(x * 0.07 - p * 6))
            : ka * A[k]! + kd * D[k]! + kb * B[k]!;
        } else if (!flap) {
          body[k] = mixed(x, top ? HINGE - (HINGE - y) / Math.max(open, 0.02) : y);
        } else {
          body[k] = Math.max(mixed(x, y), HINGE - y);
          flap[k] = Math.max(mixed(x, HINGE - (y - HINGE) / Math.max(-open, 0.02)), HINGE - y);
        }
      }
    }
    const rest = 1 - span(p, 0, 0.5);
    pose = { y: left.y * rest, squash: left.squash * rest, turn: left.turn * rest };
    if (move === 'fold') pose.y -= 10 * (1 - open);
    if (move === 'hop') {
      pose.y -= 26 * rise(p, 0.16, 0.82);
      pose.squash += 0.14 * (rise(p, 0, 0.24) + rise(p, 0.76, 1));
      pose.turn += 360 * span(p, 0.16, 0.82);
    }
    const { y: up, squash, turn: deg } = pose;
    const tf = up || squash || deg ? `translate(50 ${f(90 + up)}) scale(${f(1 + squash)} ${f(1 - squash)}) translate(0 -40) rotate(${f(deg)}) translate(-50 -50)` : '';
    draw(outline(body), flap ? outline(flap) : '', tf);
  }

  return {
    to(glyph, atOnce = false) {
      goal = glyph;
      if (!asked && glyph === shown) return;
      hurry ||= atOnce;
      if (asked) return;
      asked = true;
      // A step that ends as the next begins is one change, not a trip back to the Dot.
      const go = () => {
        asked = false;
        if (hurry || (!stopFrames && !endHold)) next();
        hurry = false;
      };
      if (isFrozen()) after(0, go);
      else queueMicrotask(go);
    },
    join(w) {
      const [a] = w.querySelectorAll('.morph path');
      if (!stopFrames) a?.setAttribute('d', shown === 'dot' ? '' : outlineOf(shown));
      mark(w, !stopFrames);
    },
    reset() {
      goal = shown = 'dot';
      settle();
    },
  };
}
