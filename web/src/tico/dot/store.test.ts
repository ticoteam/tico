import { createElement } from 'react';
import { render } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { freeze, now, seek, setMotionChoice, thaw } from '@/motion';
import { createDot, Dot, type DotController } from '@/tico/dot';

const fs = (await import(/* @vite-ignore */ 'node:' + 'fs')) as { readFileSync(file: URL, encoding: 'utf8'): string };
const here = import.meta.url; // not inline: Vite would turn `new URL('…', import.meta.url)` into an asset import

type Call = { el: Element; frames: Keyframe[]; opts: KeyframeAnimationOptions };
let calls: Call[] = [];
const realAnimate = Element.prototype.animate;

// jsdom has no Web Animations: record what would play.
function fakeAnimate() {
  calls = [];
  Element.prototype.animate = function (this: Element, frames, opts) {
    calls.push({ el: this, frames: frames as Keyframe[], opts: opts as KeyframeAnimationOptions });
    return {
      playState: 'running',
      currentTime: 0,
      effect: { target: this, getTiming: () => ({ duration: 0 }) },
      pause() {},
      play() {},
      cancel(this: { playState: string }) {
        this.playState = 'idle';
      },
      updatePlaybackRate() {},
    } as unknown as Animation;
  };
}

let ctl: DotController;
let w: HTMLElement;

function mount() {
  ctl = createDot();
  const { container } = render(createElement(Dot, { of: ctl, size: 72 }));
  w = container.querySelector('.dw') as HTMLElement;
}

const shots = (kind: 'scale' | 'translateX' | 'translateY') =>
  calls.filter((c) => c.el === w && c.opts.composite === 'add' && String(c.frames[10]?.transform).startsWith(kind));

beforeEach(() => {
  fakeAnimate();
  freeze(0);
  setMotionChoice('more');
  mount();
});

afterEach(() => {
  ctl.reset();
  seek(now() + 1e6);
  Element.prototype.animate = realAnimate;
});

describe('shape priority', () => {
  it('shows the highest state that holds: off > cannot > speak > wait > think > write > rest', () => {
    ctl.set('write');
    expect(w.classList.contains('s-busy')).toBe(true);
    ctl.set('think');
    expect(ctl.snapshot().shape).toBe('think');
    ctl.set('wait');
    expect(w.classList.contains('s-flow')).toBe(true);
    ctl.set('speak', () => 0.5);
    expect(w.classList.contains('s-voice')).toBe(true);
    ctl.set('cannot');
    expect(w.classList.contains('s-grey')).toBe(true);
    ctl.set('off');
    expect(w.classList.contains('s-off')).toBe(true);
    expect(w.className.match(/\bs-\w+/g)).toEqual(['s-off']);

    ctl.clear('off');
    expect(ctl.snapshot().shape).toBe('cannot');
  });

  it('lets go of cannot by itself after 2.4s, with one shake', () => {
    ctl.set('think');
    ctl.set('cannot');
    expect(shots('translateX')).toHaveLength(1);
    seek(2399);
    expect(ctl.snapshot().shape).toBe('cannot');
    seek(2400);
    expect(ctl.snapshot().shape).toBe('think');
  });

  it('holds the Flow shape while leaving, then pulses once', () => {
    ctl.set('wait');
    seek(1200);
    const fb = w.querySelector('.fshape .fb')!.getAttribute('d');
    ctl.clear('wait');
    seek(1999);
    expect(ctl.snapshot().shape).toBe('wait');
    expect(w.querySelector('.fshape .fb')!.getAttribute('d')).not.toBe(fb);
    seek(2000);
    expect(ctl.snapshot().shape).toBe('rest');
    const before = shots('scale').length;
    seek(2100);
    expect(shots('scale').length).toBe(before + 1);
  });

  it('nudges a waiting Dot at 2.6s and every 2.4s after', () => {
    ctl.set('wait');
    seek(2599);
    expect(shots('translateX')).toHaveLength(0);
    seek(2600);
    expect(shots('translateX')).toHaveLength(1);
    seek(5000);
    expect(shots('translateX')).toHaveLength(2);
  });
});

describe('droplets and the message', () => {
  it('shows one droplet per thing in progress, five at most', () => {
    const done = Array.from({ length: 7 }, () => ctl.set('work'));
    expect(ctl.snapshot().droplets).toBe(5);
    expect(w.classList.contains('n5')).toBe(true);
    done.slice(0, 5).forEach((d) => d());
    expect(ctl.snapshot().droplets).toBe(2);
    expect(w.classList.contains('n2')).toBe(true);
  });

  it('bumps once, rests the droplet 100ms later, and takes it back 150ms after the sheet opens', () => {
    ctl.set('fold');
    expect(shots('translateY')).toHaveLength(1);
    seek(99);
    expect(w.classList.contains('has-bud')).toBe(false);
    seek(100);
    expect(w.classList.contains('has-bud')).toBe(true);
    ctl.set('fold');
    expect(shots('translateY')).toHaveLength(1);
    ctl.clear('fold');
    seek(249);
    expect(w.classList.contains('has-bud')).toBe(true);
    seek(250);
    expect(w.classList.contains('has-bud')).toBe(false);
  });
});

describe('one-shots and levels', () => {
  it('lets a different one-shot wait for the running one, and restarts the same one', () => {
    ctl.kick();
    ctl.set('done');
    expect(shots('scale')).toHaveLength(1);
    ctl.kick();
    expect(shots('scale')).toHaveLength(2);
    seek(340);
    expect(shots('scale')).toHaveLength(3);
  });

  it('at Off: gray without a shake, no bump, no pulse', () => {
    setMotionChoice('off');
    ctl.set('cannot');
    ctl.set('fold');
    ctl.set('done');
    expect(w.classList.contains('s-grey')).toBe(true);
    expect(calls.filter((c) => c.el === w)).toHaveLength(0);
  });

  it('at Less: no shake and no nudge', () => {
    setMotionChoice('less');
    ctl.set('cannot');
    ctl.clear('cannot');
    ctl.set('wait');
    seek(6000);
    expect(shots('translateX')).toHaveLength(0);
  });
});

describe('lean RAF lifecycle and visibility pause (C1)', () => {
  afterEach(() => {
    Object.defineProperty(document, 'hidden', { configurable: true, value: false });
    document.dispatchEvent(new Event('visibilitychange'));
    vi.restoreAllMocks();
    vi.useRealTimers();
    freeze(0);
  });

  it('stops painting once lean-in completes and re-arms painting on clear("type")', () => {
    vi.useFakeTimers();
    let t = 1000;
    vi.spyOn(performance, 'now').mockImplementation(() => t);
    const rafQueue: FrameRequestCallback[] = [];
    vi.spyOn(globalThis, 'requestAnimationFrame').mockImplementation((cb) => {
      rafQueue.push(cb);
      return rafQueue.length;
    });
    vi.spyOn(globalThis, 'cancelAnimationFrame').mockImplementation(() => {});

    thaw();
    ctl.set('type');
    expect(rafQueue).toHaveLength(1);

    // Mid lean-in (100ms < 200ms): still animating, schedules another frame.
    t = 1100;
    rafQueue.shift()!(t);
    expect(w.style.transform).toContain('translate(');
    expect(rafQueue).toHaveLength(1);

    // Lean-in finished (200ms): reaches resting transform and STOPS scheduling RAF.
    t = 1200;
    rafQueue.shift()!(t);
    expect(w.style.transform).toMatch(/^translate\(0\.8%,\s*3%\)$/);
    expect(rafQueue).toHaveLength(0);

    // Clearing type re-arms painting for the 300ms lean-out.
    t = 2000;
    ctl.clear('type');
    expect(rafQueue).toHaveLength(1);

    // Mid lean-out (150ms): moving back toward rest.
    t = 2150;
    rafQueue.shift()!(t);
    expect(w.style.transform).not.toMatch(/^translate\(0\.8%,\s*3%\)$/);
    expect(w.style.transform).not.toBe('');
    expect(rafQueue).toHaveLength(1);

    // Lean-out finished (300ms): clears transform and stops RAF.
    t = 2300;
    vi.advanceTimersByTime(300);
    while (rafQueue.length) rafQueue.shift()!(t);
    expect(w.style.transform).toBe('');
    expect(rafQueue).toHaveLength(0);
  });

  it('pauses .dw with is-idle when document.hidden is true and resumes when visible', () => {
    expect(w.classList.contains('is-idle')).toBe(false);

    Object.defineProperty(document, 'hidden', { configurable: true, value: true });
    document.dispatchEvent(new Event('visibilitychange'));
    expect(w.classList.contains('is-idle')).toBe(true);

    Object.defineProperty(document, 'hidden', { configurable: true, value: false });
    document.dispatchEvent(new Event('visibilitychange'));
    expect(w.classList.contains('is-idle')).toBe(false);
  });

  it('marks newly attached .dw as is-idle if document is already hidden', () => {
    Object.defineProperty(document, 'hidden', { configurable: true, value: true });
    const other = createDot();
    const { container, unmount } = render(createElement(Dot, { of: other, size: 30 }));
    const dw = container.querySelector('.dw') as HTMLElement;
    expect(dw.classList.contains('is-idle')).toBe(true);
    unmount();
    other.reset();
  });

  it('uses compositor-only animations in styles/dot.css and tico/dot/dot.css', () => {
    const stylesDot = fs.readFileSync(new URL('../../styles/dot.css', here), 'utf8');
    const ticoDot = fs.readFileSync(new URL('./dot.css', here), 'utf8');
    const blobKf = stylesDot.match(/@keyframes\s+blob\s*\{[\s\S]*?\}\s*\}/)?.[0] ?? '';
    expect(blobKf).not.toBe('');
    expect(blobKf).not.toMatch(/border-radius/);
    expect(stylesDot).not.toMatch(/\.dot\s+b\s*\{[^}]*filter\s*:\s*blur\(/);
    expect(stylesDot).toMatch(/\.dot\s+b\s*\{[^}]*radial-gradient\(\s*closest-side\s*,\s*var\(--dot-glint\)\s*,\s*transparent\s*\)/);

    const thinkKf = ticoDot.match(/@keyframes\s+think\s*\{[\s\S]*?\}\s*\}/)?.[0] ?? '';
    expect(thinkKf).not.toBe('');
    expect(thinkKf).not.toMatch(/border-radius/);
    expect(thinkKf).toMatch(/rotate\(/);

    expect(ticoDot).toMatch(/\.motes\s+em\s*\{[^}]*animation\s*:\s*none/);
    expect(ticoDot).toMatch(/\.dw\.n1\s+\.motes\s+em:nth-child\(-n\+1\)[^{]*\{[^}]*animation\s*:/);
  });
});
