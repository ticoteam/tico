/* Tico's activity, background work, unread message and one-shot gestures are independent.
   The call voice, the typing lean and a change of shape need the shared motion clock. CSS owns the loops. */
import {
  after,
  BUMP,
  clamp,
  eio,
  f,
  KICK,
  levelRank,
  now,
  onFrame,
  play,
  pulseOf,
  sample,
  SHAKE,
  stop,
} from '@/motion';
import { createLiquid, type Glyph } from './morph';
import { voiceRadius } from './shapes';

export type DotShape = 'rest' | 'think' | 'active' | 'search' | 'read' | 'calendar' | 'mail' | 'send' | 'task' | 'goal' | 'code' | 'write' | 'listen' | 'done' | 'speak' | 'wait' | 'cannot' | 'off';

/** What the app tells the Dot. `done` is a one-shot; the rest hold until cleared (`cannot` lets go by itself). */
export type DotState = Exclude<DotShape, 'rest'> | 'work' | 'type' | 'fold';

/** A level 0..1 at a moment on the motion clock: Tico's voice on a call. */
export type Level = (t: number) => number;

export type DotSnapshot = { shape: DotShape; droplets: number; message: boolean };

export type DotController = {
  /** Holds a state; returns its release. `work` takes a key per thing in progress; `speak` takes the voice level. */
  set(state: DotState, arg?: string | Level): () => void;
  clear(state: DotState, key?: string): void;
  /** The wrapper on screen, to fly from. */
  el(): HTMLElement | null;
  /** Shows exactly this shape and this many things in progress (for a Dot drawn from props). */
  show(shape: DotShape, work?: number, message?: boolean): void;
  kick(): void;
  pulse(top?: number, ms?: number): void;
  /** Lets go of everything at once, with no motion (the gallery's loops). */
  reset(): void;
  attach(w: HTMLElement): () => void;
  subscribe(fn: () => void): () => void;
  snapshot(): DotSnapshot;
};

// A chat step takes precedence over passive listening. A pending confirmation keeps its bubble until answered.
const ORDER = ['off', 'cannot', 'speak', 'think', 'search', 'read', 'calendar', 'mail', 'send', 'task', 'goal', 'code', 'write', 'active', 'wait', 'done', 'listen'] as const;
/** How a state colours or swells the resting Dot. */
const CLASS: Partial<Record<DotShape, string>> = { listen: 's-listen', speak: 's-voice', cannot: 's-grey', off: 's-off', wait: 's-wait' };
const ALL_CLASSES = Object.values(CLASS);
/** What the Dot turns into. Every other state is the Dot itself. */
const GLYPH: Partial<Record<DotShape, Glyph>> = {
  think: 'bean', active: 'mug', search: 'search', read: 'doc', calendar: 'calendar', mail: 'mail', send: 'send', task: 'task', goal: 'goal', code: 'code',
  write: 'pencil', wait: 'bubble', done: 'check',
};
/** Shapes that are brief or answer the person: they do not wait for the one on screen. */
const AT_ONCE = new Set<DotShape>(['done', 'wait', 'listen', 'speak', 'cannot', 'off']);
const CANNOT_MS = 2400;
const BUD_AFTER_MS = 100;
const BUD_OFF_MS = 150;
const BUMP_AGAIN_MS = 2000;
const RAMP_VOICE_MS = 300;
const LEAN_IN_MS = 200;
const LEAN_OUT_MS = 300;

type ShotKind = 'shake' | 'bump' | 'kick' | 'pulse';
type Shot = { kind: ShotKind; ms: number; min: number; at: (k: number) => string };
const RANK: Record<ShotKind, number> = { shake: 5, bump: 4, kick: 3, pulse: 2 };

const SHOTS = {
  kick: (): Shot => ({ kind: 'kick', ms: 340, min: 1, at: (k) => { const v = KICK(k); return `scale(${f(v[0]!)},${f(v[1]!)})`; } }),
  shake: (): Shot => ({ kind: 'shake', ms: 360, min: 2, at: (k) => `translateX(${f(SHAKE(k)[0]!)}%)` }),
  bump: (): Shot => ({ kind: 'bump', ms: 460, min: 1, at: (k) => { const v = BUMP(k); return `translateY(${f(v[0]!)}%) scale(${f(v[1]!)},${f(v[2]!)})`; } }),
  pulse: (top: number, ms: number): Shot => {
    const p = pulseOf(top);
    return { kind: 'pulse', ms, min: 1, at: (k) => `scale(${f(p(k)[0]!)})` };
  },
};

export function createDot(): DotController {
  const wrappers = new Set<HTMLElement>();
  const subs = new Set<() => void>();
  const liquid = createLiquid(wrappers);

  // Calls and the chat can hold the same state at once. Each release belongs to its caller.
  const held = new Map<DotShape, number>();
  const work = new Set<string>();
  let bud = false;
  let snap: DotSnapshot = { shape: 'rest', droplets: 0, message: false };
  let seq = 0;

  // timers that belong to a state, cancelled when it changes
  let cannotCancel = () => {};
  let doneCancel = () => {};
  let folded = false;
  let budCancel = () => {};
  let speakCancel = () => {};
  let leanCancel = () => {};
  let lastBump = -Infinity;

  // continuous motion, painted by one frame function
  let speak: { sig: Level; start: number; end: number } | null = null;
  let lean: { start: number; end: number } | null = null;
  let painting: (() => void) | null = null;

  // one-shots
  let running: { shot: Shot; anims: (Animation | null)[]; end: () => void } | null = null;
  let queue: Shot[] = [];

  const lv = () => levelRank();

  /* ---------- shape and classes ---------- */

  function shape(): DotShape {
    for (const s of ORDER) {
      if (s === 'speak' ? speak !== null : held.has(s)) return s;
    }
    return 'rest';
  }

  function render(): void {
    const s = shape();
    const n = Math.min(5, work.size);
    const cls = CLASS[s];
    for (const w of wrappers) {
      for (const c of ALL_CLASSES) w.classList.toggle(c, c === cls);
      for (let i = 1; i <= 5; i++) w.classList.toggle(`n${i}`, i === n);
      w.classList.toggle('has-bud', bud);
    }
    liquid.to(GLYPH[s] ?? 'dot', AT_ONCE.has(s));
    if (snap.shape !== s || snap.droplets !== n || snap.message !== bud) {
      snap = { shape: s, droplets: n, message: bud };
      for (const fn of [...subs]) fn();
    }
  }

  function frame(t: number): void {
    const level = lv();
    let tf = '';
    let br = '';
    if (speak && level > 0) {
      const g = level === 1 ? 0.5 : 1;
      const s = t / 1000;
      const L = speak.sig(t) * clamp((t - speak.start) / RAMP_VOICE_MS) * clamp((speak.end - t) / RAMP_VOICE_MS);
      const sc = 1 + 0.14 * g * L;
      const sq = 0.014 * g * L * Math.sin(s * 2.3);
      tf = `scale(${f(sc + sq)},${f(sc - sq)})`;
      br = voiceRadius(s, 0.55 * g * L);
    }
    if (lean && level >= 2) {
      const e = eio(clamp(Math.min((t - lean.start) / LEAN_IN_MS, (lean.end - t) / LEAN_OUT_MS)));
      tf += `${tf ? ' ' : ''}translate(${f(0.8 * e)}%,${f(3 * e)}%)`;
    }
    for (const w of wrappers) {
      w.style.transform = tf;
      const i = w.querySelector<HTMLElement>(':scope > .dot > i');
      if (i) i.style.borderRadius = br;
    }
    const leanMoving = lean !== null && level >= 2 && (lean.end !== Infinity || t - lean.start < LEAN_IN_MS);
    if (!speak && !leanMoving && painting) {
      painting();
      painting = null;
    }
  }

  function paint(): void {
    if (painting) return;
    let stopFrame: (() => void) | null = null;
    let done = false;
    painting = () => {
      done = true;
      stopFrame?.();
    };
    stopFrame = onFrame(frame);
    if (done) {
      stopFrame();
      painting = null;
    }
  }

  /* ---------- one-shots ---------- */

  function shot(s: Shot): void {
    if (lv() < s.min || !wrappers.size) return;
    if (running?.shot.kind === s.kind) {
      running.end();
      start(s);
      return;
    }
    if (running) {
      queue = [...queue.filter((q) => q.kind !== s.kind), s].slice(-2);
      return;
    }
    start(s);
  }

  function start(s: Shot): void {
    const t0 = now();
    const anims = [...wrappers].map((w) =>
      play(w, sample((k) => ({ transform: s.at(k) })), { duration: s.ms, easing: 'linear', composite: 'add' }, t0),
    );
    const cancel = after(s.ms, () => {
      finish();
      next();
    });
    const finish = () => {
      cancel();
      anims.forEach(stop);
      running = null;
    };
    running = { shot: s, anims, end: finish };
  }

  function next(): void {
    if (!queue.length) return;
    queue.sort((a, b) => RANK[b.kind] - RANK[a.kind]);
    start(queue.shift()!);
  }

  /* ---------- the app's states ---------- */

  function set(state: DotState, arg?: string | Level): () => void {
    if (state !== 'done' && state !== 'fold' && state !== 'type' && state !== 'listen' && held.delete('done')) doneCancel();
    switch (state) {
      case 'work': {
        const key = typeof arg === 'string' ? arg : `w${++seq}`;
        work.add(key);
        render();
        return () => clear('work', key);
      }
      case 'done':
        if (snap.shape !== 'rest' && snap.shape !== 'done' && snap.shape !== 'listen') return () => {};
        doneCancel();
        held.set('done', 1);
        render();
        doneCancel = after(900, () => clear('done'));
        break;
      case 'speak': {
        speakCancel();
        const sig = typeof arg === 'function' ? arg : () => 0;
        speak = speak && speak.end !== Infinity ? { sig, start: speak.start, end: Infinity } : { sig, start: now(), end: Infinity };
        render();
        paint();
        break;
      }
      case 'type': {
        leanCancel();
        const t = now();
        if (lean && lean.end === Infinity && t - lean.start >= LEAN_IN_MS) break;
        const r = lean ? clamp((lean.end - t) / LEAN_OUT_MS) : 0;
        lean = { start: t - r * LEAN_IN_MS, end: Infinity };
        paint();
        break;
      }
      case 'fold':
        if (now() - lastBump >= BUMP_AGAIN_MS) {
          lastBump = now();
          shot(SHOTS.bump());
        }
        if (!folded) {
          folded = true;
          budCancel();
          budCancel = after(BUD_AFTER_MS, () => {
            bud = folded;
            render();
          });
        }
        break;
      case 'cannot':
        held.set('cannot', 1);
        cannotCancel();
        cannotCancel = after(CANNOT_MS, () => clear('cannot'));
        render();
        shot(SHOTS.shake());
        break;
      default:
        held.set(state, (held.get(state) ?? 0) + 1);
        render();
        return () => {
          const count = held.get(state) ?? 0;
          if (count > 1) held.set(state, count - 1);
          else clear(state);
        };
    }
    return () => clear(state);
  }

  function clear(state: DotState, key?: string): void {
    switch (state) {
      case 'work':
        if (key) work.delete(key);
        else work.clear();
        render();
        return;
      case 'speak': {
        if (!speak || speak.end !== Infinity) return;
        speak.end = now() + RAMP_VOICE_MS;
        speakCancel = after(RAMP_VOICE_MS, () => {
          speak = null;
          render();
        });
        return;
      }
      case 'type':
        if (!lean || lean.end !== Infinity) return;
        lean.end = now() + LEAN_OUT_MS;
        leanCancel = after(LEAN_OUT_MS, () => {
          lean = null;
          frame(now());
        });
        paint();
        return;
      case 'fold':
        if (!folded) return;
        folded = false;
        budCancel();
        budCancel = after(BUD_OFF_MS, () => {
          bud = false;
          render();
        });
        after(400, () => shot(SHOTS.pulse(1.08, 320)));
        return;
      case 'cannot':
        cannotCancel();
        held.delete('cannot');
        render();
        return;
      default:
        if (state === 'done') doneCancel();
        held.delete(state);
        render();
    }
  }

  function show(target: DotShape, n = 0, message = false): void {
    for (const s of ORDER) if (s !== target && (held.has(s) || (s === 'speak' && speak))) clear(s);
    const holding = target === 'speak' ? speak?.end === Infinity : held.has(target);
    if (target !== 'rest' && !holding) set(target);
    const keys = [...work];
    for (let i = keys.length; i < n; i++) work.add(`p${i}`);
    for (const k of keys.slice(n)) work.delete(k);
    if (message) set('fold');
    else clear('fold');
    render();
  }

  function reset(): void {
    for (const c of [cannotCancel, doneCancel, budCancel, speakCancel, leanCancel]) c();
    running?.end();
    queue = [];
    held.clear();
    folded = false;
    work.clear();
    bud = false;
    speak = null;
    lean = null;
    lastBump = -Infinity;
    painting?.();
    painting = null;
    for (const w of wrappers) {
      w.style.transform = '';
      const i = w.querySelector<HTMLElement>(':scope > .dot > i');
      if (i) i.style.borderRadius = '';
    }
    render();
    liquid.reset();
  }

  function attach(w: HTMLElement): () => void {
    wrappers.add(w);
    const onLaunch = () => shot(SHOTS.kick());
    const onLand = () => shot(SHOTS.pulse(1.1, 320));
    w.addEventListener('motion:launch', onLaunch);
    w.addEventListener('motion:land', onLand);
    // A Dot off screen or in a hidden document stands still (motion.md 7).
    let intersecting = true;
    const syncIdle = () => w.classList.toggle('is-idle', !intersecting || (typeof document !== 'undefined' && document.hidden));
    const io =
      typeof IntersectionObserver === 'undefined'
        ? null
        : new IntersectionObserver((es) => {
            for (const e of es) {
              intersecting = e.isIntersecting;
              syncIdle();
            }
          });
    io?.observe(w);
    if (typeof document !== 'undefined') document.addEventListener('visibilitychange', syncIdle);
    syncIdle();
    liquid.join(w);
    render();
    if (lean && !painting) frame(now());
    return () => {
      wrappers.delete(w);
      io?.disconnect();
      if (typeof document !== 'undefined') document.removeEventListener('visibilitychange', syncIdle);
      w.removeEventListener('motion:launch', onLaunch);
      w.removeEventListener('motion:land', onLand);
    };
  }

  function el(): HTMLElement | null {
    let first: HTMLElement | null = null;
    for (const w of wrappers) {
      if (!w.isConnected) continue;
      if (typeof w.checkVisibility !== 'function' || w.checkVisibility()) return w;
      first ??= w;
    }
    return first;
  }

  return {
    set,
    clear,
    el,
    show,
    kick: () => shot(SHOTS.kick()),
    pulse: (top = 1.14, ms = 520) => shot(SHOTS.pulse(top, ms)),
    reset,
    attach,
    subscribe(fn) {
      subs.add(fn);
      return () => {
        subs.delete(fn);
      };
    },
    snapshot: () => snap,
  };
}

/** Tico's Dot: `dot.set('think')`, `dot.clear('think')`, `dot.el()`. */
export const dot: DotController = createDot();
