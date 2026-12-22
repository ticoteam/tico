import { afterEach, describe, expect, it } from 'vitest';
import { keepPlace, showField } from './keyboard';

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
    const settle = keepPlace(main);
    size.room = 300;
    settle();
    expect(scroller.scrollTop).toBe(1700);
  });

  it("a short page typed in stays at its field, though it sat at its end", () => {
    const { main, scroller, field, size } = page(700, 720, 40);
    field.focus();
    const settle = keepPlace(main);
    size.room = 300;
    settle();
    expect(scroller.scrollTop).toBe(0);
  });

  it('a field the keys would cover comes to the middle of what is left; one in sight does not move', () => {
    const { main, scroller, field, size } = page(700, 2000, 600);
    field.focus();
    const settle = keepPlace(main);
    size.room = 300;
    settle();
    expect(scroller.scrollTop).toBe(462);
    showField(scroller);
    expect(scroller.scrollTop).toBe(462);
  });
});
