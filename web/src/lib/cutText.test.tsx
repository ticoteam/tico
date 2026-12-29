import { fireEvent } from '@testing-library/react';
import { beforeAll, beforeEach, expect, test } from 'vitest';
import { showCutText } from './cutText';

beforeAll(() => showCutText());
beforeEach(() => {
  document.body.innerHTML = '';
});

/** jsdom lays nothing out, so a box says its own sizes. */
function box(html: string, size: { scrollWidth?: number; clientWidth?: number; scrollHeight?: number; clientHeight?: number }): HTMLElement {
  document.body.insertAdjacentHTML('beforeend', html);
  const el = document.body.lastElementChild as HTMLElement;
  for (const [k, value] of Object.entries({ scrollWidth: 80, clientWidth: 80, scrollHeight: 20, clientHeight: 20, ...size })) Object.defineProperty(el, k, { value });
  return el;
}
const over = (el: Element, pointerType = 'mouse') => fireEvent.pointerOver(el, { pointerType });

test('a name cut short shows in full while the pointer is on it', () => {
  const name = box('<span style="text-overflow:ellipsis">A long page <b>name</b></span>', { scrollWidth: 200 });
  const next = box('<span style="text-overflow:ellipsis">Short</span>', {});
  over(name.querySelector('b')!);
  expect(name.title).toBe('A long page name');
  over(next);
  expect(name.hasAttribute('title')).toBe(false);
  expect(next.hasAttribute('title')).toBe(false);
});

test('a title cut after its last line shows in full too', () => {
  const title = box('<p style="-webkit-line-clamp:2">Two lines and then some</p>', { scrollHeight: 60, clientHeight: 40 });
  over(title);
  expect(title.title).toBe('Two lines and then some');
});

test('a scroller, a touch and a row with its own title are left alone', () => {
  const scroller = box('<div>Wider than it shows</div>', { scrollWidth: 200 });
  over(scroller);
  expect(scroller.hasAttribute('title')).toBe(false);
  const name = box('<span style="text-overflow:ellipsis">A long page name</span>', { scrollWidth: 200 });
  over(name, 'touch');
  expect(name.hasAttribute('title')).toBe(false);
  const row = document.createElement('a');
  row.title = 'What the page says';
  document.body.append(row);
  row.append(name);
  over(name);
  expect(name.hasAttribute('title')).toBe(false);
});
