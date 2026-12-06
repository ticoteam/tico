import { expect, it } from 'vitest';
import { archivedRows, dockRows, dragRows, iconOf, moveId, NEW, sheetRows, shownThread, titleFrom, type AsstThread } from './model';

const t = (id: string, over: Partial<AsstThread> = {}): AsstThread => ({ id, title: id, created_at: '2026-12-01T00:00:00Z', ...over });
const MAIN = t('main', { main: true, title: 'Main' });
const A = t('a', { created_at: '2026-12-01T10:00:00Z', last_message_at: '2026-12-05T09:00:00Z' });
const B = t('b', { created_at: '2026-12-02T10:00:00Z', last_message_at: '2026-12-03T09:00:00Z' });
const C = t('c', { created_at: '2026-12-03T10:00:00Z', last_message_at: '2026-12-04T09:00:00Z' });
const GONE = t('gone', { archived_at: '2026-12-04T00:00:00Z' });
const LIST = [MAIN, A, B, C, GONE];

it('the dock: newest started first, never Main or an archived thread', () => {
  expect(dockRows(LIST, []).map((x) => x.id)).toEqual(['c', 'b', 'a']);
});

it('the dock keeps a dragged order, a thread new since then on top, a forgotten id dropped', () => {
  expect(dockRows(LIST, ['a', 'x', 'b']).map((x) => x.id)).toEqual(['c', 'a', 'b']);
});

it('moves an id before another, or to the end', () => {
  expect(moveId(['a', 'b', 'c'], 'c', 'a')).toEqual(['c', 'a', 'b']);
  expect(moveId(['a', 'b', 'c'], 'a', null)).toEqual(['b', 'c', 'a']);
  expect(moveId(['a', 'b', 'c'], 'a', 'gone')).toEqual(['b', 'c', 'a']);
});

it('the phone sheet: the other threads, newest activity at the bottom, the open one left out', () => {
  expect(sheetRows(LIST, null).map((x) => x.id)).toEqual(['b', 'c', 'a']);
  expect(sheetRows(LIST, 'a').map((x) => x.id)).toEqual(['b', 'c']);
});

it('the phone sheet searches titles by every word typed', () => {
  const list = [t('1', { title: 'Flights to Austin' }), t('2', { title: 'Austin hotel' }), t('3', { title: 'Dentist' })];
  expect(sheetRows(list, null, 'austin').map((x) => x.id).sort()).toEqual(['1', '2']);
  expect(sheetRows(list, null, 'AUSTIN hot').map((x) => x.id)).toEqual(['2']);
});

it('shows the picked thread while it is open, else Main', () => {
  expect(shownThread(LIST, 'a')).toBe('a');
  expect(shownThread(LIST, 'gone')).toBeNull();
  expect(shownThread(LIST, 'unknown')).toBeNull();
  expect(shownThread(LIST, 'main')).toBeNull();
  expect(shownThread(LIST, NEW)).toBe(NEW);
  // before the list is read, the pick stands
  expect(shownThread(undefined, 'a')).toBe('a');
});

it('a hand-picked icon wins over the words', () => {
  const thread = t('x', { title: 'Find flights' });
  expect(iconOf(thread, {}).glyph).toBe('plane');
  expect(iconOf(thread, { x: { glyph: 'star', hue: 30 } })).toEqual({ glyph: 'star', hue: 30 });
});

it('names a new thread after the first line of its first message, cut at a word', () => {
  expect(titleFrom('  Find flights to Austin\nfor six people')).toBe('Find flights to Austin');
  const long = titleFrom('Draft the Q1 hiring plan from the board notes and the budget we agreed on Monday');
  expect(long.length).toBeLessThanOrEqual(61);
  expect(long.endsWith('…')).toBe(true);
  expect(long).not.toMatch(/\s…$/);
});

it('a drag previews its row in place, and ends once that row is gone (archived elsewhere)', () => {
  expect(dragRows([C, B, A], { id: 'a', before: 'c' }).map((x) => x.id)).toEqual(['a', 'c', 'b']);
  // its row gone, nothing moves and nothing is drawn for it
  expect(dragRows([C, B], { id: 'a', before: 'c' }).map((x) => x.id)).toEqual(['c', 'b']);
  // the row it was to go before gone: it goes to the end
  expect(dragRows([B, A], { id: 'a', before: 'c' }).map((x) => x.id)).toEqual(['b', 'a']);
  expect(dragRows([C, B], null).map((x) => x.id)).toEqual(['c', 'b']);
});

it('the phone sheet\'s archived threads: newest at the bottom, searched by every word', () => {
  const x = t('x', { title: 'Flights to Lisbon' });
  const y = t('y', { title: 'Lisbon hotel' });
  expect(archivedRows([y, x]).map((r) => r.id)).toEqual(['x', 'y']);
  expect(archivedRows([y, x], 'lisbon fli').map((r) => r.id)).toEqual(['x']);
});
