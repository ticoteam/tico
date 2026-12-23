import { afterEach, expect, test, vi } from 'vitest';
import { fitText } from './fitText';

/** A box with these words in it. jsdom lays nothing out: here a line is 20 px. */
function box(words: string) {
  const el = document.createElement('textarea');
  el.value = words;
  Object.defineProperty(el, 'scrollHeight', { get: () => 20 * el.value.split('\n').length });
  return el;
}
afterEach(() => vi.unstubAllGlobals());

test('a text box follows its words where the browser cannot size it', () => {
  vi.stubGlobal('CSS', { supports: () => false });
  const el = box('one\ntwo\nthree');
  fitText(el);
  expect(el.style.height).toBe('60px');
  el.value = '';
  fitText(el);
  expect(el.style.height).toBe('20px');
  expect(el.style.marginBottom).toBe('');
});

test('a browser that sizes it is left to', () => {
  vi.stubGlobal('CSS', { supports: () => true });
  const el = box('one\ntwo');
  fitText(el);
  expect(el.style.height).toBe('');
});
