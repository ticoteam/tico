import { render } from '@testing-library/react';
import { useRef } from 'react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { readPref, removePref, writePref } from '@/prefs';
import { roomOf, useEndRoom } from './endRoom';

function End({ page, full }: { page: string; full?: boolean }) {
  const end = useRef<HTMLDivElement>(null);
  useEndRoom(end, page);
  return (
    <div data-testid="end" ref={end}>
      <div>{full && <button type="button">Add</button>}</div>
    </div>
  );
}

beforeEach(() => {
  vi.useFakeTimers();
  removePref('strip-room.v2');
});
afterEach(() => vi.useRealTimers());

it('keeps the room a page’s buttons took last while the page is open, until the window changes size', () => {
  writePref('strip-room.v2', { '/rules': 210 });
  const { getByTestId } = render(<End page="/rules" full />);
  const room = () => getByTestId('end').style.getPropertyValue('--room');
  expect(room()).toBe('210px');
  vi.advanceTimersByTime(1600);
  expect(room()).toBe('210px');
  vi.advanceTimersByTime(1500);
  // noted for the next opening, but no tab moves in this one
  expect(readPref('strip-room.v2', {})).toEqual({ '/rules': 0 });
  expect(room()).toBe('210px');
  window.dispatchEvent(new Event('resize'));
  expect(room()).toBe('');
});

it('gives the room back sooner on a page with no buttons', () => {
  const { getByTestId, unmount } = render(<End page="/library/new" />);
  expect(getByTestId('end').style.getPropertyValue('--room')).toBe('320px');
  vi.advanceTimersByTime(1600);
  expect(getByTestId('end').style.getPropertyValue('--room')).toBe('');
  // left before its slow buttons came: what it has is not known, so nothing is noted
  unmount();
  expect(readPref('strip-room.v2', {})).toEqual({});
});

it('keeps no room on a page that never has buttons', () => {
  const { getByTestId } = render(<End page="/company/usage" />);
  expect(getByTestId('end').style.getPropertyValue('--room')).toBe('');
});

it('keeps a page’s own room from its first opening, each tab of Finance its own', () => {
  const { getByTestId, rerender } = render(<End page={roomOf('/company/finance', 'payables', '/company/finance')!} full />);
  const room = () => getByTestId('end').style.getPropertyValue('--room');
  expect(room()).toBe('113px');
  rerender(<End page={roomOf('/company/finance', 'balance', '/company/finance')!} full />);
  expect(room()).toBe('265px');
  // a page by its own id goes by its tab in the strip; a tab with no room of its own, by its page
  expect(roomOf('/library/docs/d1', undefined, '/library/files')).toBe('/library/files');
  expect(roomOf('/company/routines', 'webhooks', '/company/routines')).toBe('/company/routines');
});
