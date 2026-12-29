import { createElement } from 'react';
import { render } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { after, freeze, now, seek, setMotionChoice, thaw } from '@/motion';
import { createDot, Dot, type DotController } from '@/tico/dot';
import { outlineOf } from './morph';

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
  it('shows the highest state that holds: off > cannot > speak > think > write > wait > listen > rest', () => {
    ctl.set('listen');
    expect(w.classList.contains('s-listen')).toBe(true);
    ctl.set('wait');
    expect(w.classList.contains('s-wait')).toBe(true);
    ctl.set('write');
    expect(ctl.snapshot().shape).toBe('write');
    ctl.set('think');
    expect(ctl.snapshot().shape).toBe('think');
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

  it('keeps Pause still, allows foreground work, then returns to Pause', () => {
    const resume = ctl.set('wait');
    const read = ctl.set('read');
    expect(ctl.snapshot().shape).toBe('read');
    read();
    ctl.set('done');
    expect(ctl.snapshot().shape).toBe('wait');
    seek(6000);
    expect(ctl.snapshot().shape).toBe('wait');
    expect(calls).toHaveLength(0);
    resume();
    expect(ctl.snapshot().shape).toBe('rest');
  });

  it('keeps a shared state until the chat and the call both release it', () => {
    const chat = ctl.set('active');
    const call = ctl.set('active');
    chat();
    expect(ctl.snapshot().shape).toBe('active');
    call();
    expect(ctl.snapshot().shape).toBe('rest');
  });

  it('shows the check briefly, without covering new activity or returning after it', () => {
    const stopListening = ctl.set('listen');
    ctl.set('done');
    seek(899);
    expect(ctl.snapshot().shape).toBe('done');
    seek(900);
    expect(ctl.snapshot().shape).toBe('listen');
    stopListening();
    ctl.set('done');
    const work = ctl.set('active');
    expect(ctl.snapshot().shape).toBe('active');
    work();
    expect(ctl.snapshot().shape).toBe('rest');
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

const path = () => w.querySelector('.morph path')?.getAttribute('d');

describe('the liquid', () => {
  it('goes straight from one step to the next, and skips the ones it had no time for', async () => {
    const think = ctl.set('think');
    await Promise.resolve();
    seek(420);
    expect(path()).toBe(outlineOf('bean'));
    think();
    const find = ctl.set('search');
    await Promise.resolve();
    find();
    ctl.set('read');
    await Promise.resolve();
    seek(1019);
    expect(path()).toBe(outlineOf('bean'));
    seek(1020);
    seek(1440);
    expect(path()).toBe(outlineOf('doc'));
  });

  it('shows the check at once, midway through another shape, then is the Dot again', async () => {
    const write = ctl.set('write');
    await Promise.resolve();
    seek(200);
    write();
    ctl.set('done');
    await Promise.resolve();
    seek(740);
    expect(path()).toBe(outlineOf('check'));
    expect(w.classList.contains('has-form')).toBe(true);
    seek(1200);
    await Promise.resolve();
    seek(1340);
    seek(1760);
    expect(w.classList.contains('has-form')).toBe(false);
  });

  it('draws every shape as closed outlines inside its box, cuts included', () => {
    const rings = (g: Parameters<typeof outlineOf>[0]) => outlineOf(g).split('Z').length - 1;
    expect([rings('dot'), rings('bean'), rings('mug'), rings('search'), rings('doc'), rings('calendar'), rings('mail')]).toEqual([1, 2, 2, 2, 4, 9, 2]);
    for (const g of ['bean', 'mug', 'calendar', 'pencil', 'send', 'task', 'goal', 'code', 'bubble', 'check'] as const) {
      for (const n of outlineOf(g).match(/-?[\d.]+/g)!.map(Number)) expect(Math.abs(n - 50)).toBeLessThan(50);
    }
  });

  it('is the same picture after one long seek as after many short ones', () => {
    ctl.set('search');
    seek(300);
    const midway = path();
    ctl.reset();
    freeze(0);
    after(600, () => ctl.set('search'));
    seek(900);
    expect(path()).toBe(midway);
    seek(3000);
    expect(path()).toBe(outlineOf('search'));
  });

  it('carries the fold and the lift on when it is interrupted, and keeps its outline under the returning face', () => {
    ctl.set('active');
    seek(300);
    const lift = () => Number(/translate\(50 ([\d.]+)/.exec(w.querySelector('.morph g')?.getAttribute('transform') ?? '')?.[1] ?? 90);
    const before = lift();
    expect(before).toBeLessThan(80);
    ctl.set('cannot');
    seek(301);
    expect(Math.abs(lift() - before)).toBeLessThan(1);
    seek(800);
    expect(w.querySelector('.morph g')?.hasAttribute('transform')).toBe(false);
    expect(w.classList.contains('has-form')).toBe(false);
    expect(path()).toBe(outlineOf('dot'));
  });

  it('leaves the logo the Dot while the others change', async () => {
    const { container } = render(createElement(Dot, { of: ctl, plain: true }));
    ctl.set('task');
    seek(420);
    expect(path()).toBe(outlineOf('task'));
    expect(container.querySelector('.morph, .has-form')).toBeNull();
  });

  it('draws a Dot that joins midway as the others are held', async () => {
    ctl.set('read');
    await Promise.resolve();
    seek(420);
    const { container } = render(createElement(Dot, { of: ctl }));
    expect(container.querySelector('.morph path')?.getAttribute('d')).toBe(outlineOf('doc'));
  });
});

describe('one-shots and levels', () => {
  it('lets a different one-shot wait for the running one, and restarts the same one', () => {
    ctl.kick();
    ctl.pulse();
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

  it('schedules no JS frames for a static avatar, a resting Dot or motion off', async () => {
    thaw();
    setMotionChoice('off');
    const raf = vi.spyOn(globalThis, 'requestAnimationFrame');
    const { container } = render(createElement(Dot, { still: true }));
    expect(container.querySelector('.morph, .motes')).toBeNull();
    ctl.set('listen');
    await Promise.resolve();
    ctl.set('active');
    await Promise.resolve();
    expect(path()).toBe(outlineOf('mug'));
    expect(raf).not.toHaveBeenCalled();
  });

  it('runs frames only while a shape changes, and none while it is held', async () => {
    thaw();
    let t = 1000;
    vi.spyOn(performance, 'now').mockImplementation(() => t);
    const rafQueue: FrameRequestCallback[] = [];
    vi.spyOn(globalThis, 'requestAnimationFrame').mockImplementation((cb) => rafQueue.push(cb));
    ctl.set('search');
    await Promise.resolve();
    expect(rafQueue).toHaveLength(1);
    for (t = 1050; t <= 1500; t += 50) rafQueue.shift()?.(t);
    expect(path()).toBe(outlineOf('search'));
    expect(rafQueue).toHaveLength(0);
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
});
