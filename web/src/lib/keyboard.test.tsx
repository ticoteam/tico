import { afterEach, describe, expect, it, vi } from 'vitest';
import { hasOpenModal, keepPlace, ringOnceUsed, showField, watchKeyboard } from './keyboard';

/** A scroller `room` high over `all` of content, with a field `at` that far down it. */
function page(room: number, all: number, at: number) {
  document.body.innerHTML = '<main><div data-scroll><input></div></main>';
  const scroller = document.querySelector<HTMLElement>('[data-scroll]')!;
  const field = document.querySelector('input')!;
  let top = 0;
  const size = { room };
  Object.defineProperties(scroller, {
    clientHeight: { get: () => size.room },
    scrollHeight: { get: () => all },
    scrollTop: { get: () => top, set: (v: number) => (top = Math.max(0, Math.min(all - size.room, v))) },
  });
  scroller.getBoundingClientRect = () => new DOMRect(0, 0, 390, size.room);
  field.getBoundingClientRect = () => new DOMRect(0, at - top, 390, 24);
  return { main: document.querySelector('main')!, scroller, field, size };
}

describe('what is typed in, as the keyboard takes room', () => {
  afterEach(() => {
    document.body.innerHTML = '';
  });

  it('a scroller at its end stays there', () => {
    const { main, scroller, size } = page(700, 2000, 0);
    scroller.scrollTop = 1300;
    const settle = keepPlace(main, false);
    size.room = 300;
    settle();
    expect(scroller.scrollTop).toBe(1700);
  });

  it("a short page typed in stays at its field, though it sat at its end", () => {
    const { main, scroller, field, size } = page(700, 720, 40);
    field.focus();
    const settle = keepPlace(main, false);
    size.room = 300;
    settle();
    expect(scroller.scrollTop).toBe(0);
  });

  it('a field the keys would cover comes to the middle of what is left; one in sight does not move', () => {
    const { main, scroller, field, size } = page(700, 2000, 600);
    field.focus();
    const settle = keepPlace(main, false);
    size.room = 300;
    settle();
    expect(scroller.scrollTop).toBe(462);
    showField(scroller);
    expect(scroller.scrollTop).toBe(462);
  });

  it('a pan with the keys as high as before leaves the field where the person scrolled it', async () => {
    const vv = Object.assign(new EventTarget(), { height: window.innerHeight - 336, scale: 1, offsetTop: 0 });
    vi.stubGlobal('visualViewport', vv);
    const { main, scroller, field } = page(300, 2000, 600);
    field.focus();
    const pans: boolean[] = [];
    const stop = watchKeyboard((_, panned) => {
      pans.push(panned);
      keepPlace(main, panned)();
    });
    await vi.waitFor(() => expect(pans).toEqual([false]));
    expect(scroller.scrollTop).toBe(462);
    scroller.scrollTop = 80;
    vv.offsetTop = 40;
    vv.dispatchEvent(new Event('scroll'));
    await vi.waitFor(() => expect(pans).toEqual([false, true]));
    expect(scroller.scrollTop).toBe(80);
    // other keys, taller: the field is brought back
    vv.height -= 40;
    vv.dispatchEvent(new Event('resize'));
    await vi.waitFor(() => expect(pans).toEqual([false, true, false]));
    expect(scroller.scrollTop).toBe(462);
    stop();
    vi.unstubAllGlobals();
  });
});

describe('the focus ring on a page just opened', () => {
  it.each(['keydown', 'pointerdown'])('waits for the first %s', (first) => {
    ringOnceUsed();
    expect(document.documentElement.dataset.untouched).toBe('');
    window.dispatchEvent(new Event(first));
    expect(document.documentElement.dataset.untouched).toBeUndefined();
  });
});

it('gives keyboard priority only to dialogs that can still receive input', () => {
  const layer = document.createElement('div');
  layer.innerHTML = '<div role="dialog"><button>Close</button></div>';
  document.body.append(layer);
  try {
    expect(hasOpenModal()).toBe(true);
    layer.setAttribute('inert', '');
    expect(hasOpenModal()).toBe(false);
    expect(hasOpenModal(layer.querySelector('button'))).toBe(false);
  } finally {
    layer.remove();
  }
});
