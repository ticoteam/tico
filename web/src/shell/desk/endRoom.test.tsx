import { render } from '@testing-library/react';
import { useRef } from 'react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { readPref, removePref, writePref } from '@/prefs';
import { useEndRoom } from './endRoom';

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
  removePref('strip-room.v1');
});
afterEach(() => vi.useRealTimers());

it('keeps the room a page’s buttons took last until they have landed', () => {
  writePref('strip-room.v1', { '/rules': 210 });
  const { getByTestId } = render(<End page="/rules" full />);
  const room = () => getByTestId('end').style.getPropertyValue('--room');
  expect(room()).toBe('210px');
  vi.advanceTimersByTime(1600);
  expect(room()).toBe('210px');
  vi.advanceTimersByTime(1500);
  expect(room()).toBe('');
});

it('gives the room back sooner on a page with no buttons', () => {
  const { getByTestId, unmount } = render(<End page="/library/skills" />);
  expect(getByTestId('end').style.getPropertyValue('--room')).toBe('320px');
  vi.advanceTimersByTime(1600);
  expect(getByTestId('end').style.getPropertyValue('--room')).toBe('');
  // left before its slow buttons came: what it has is not known, so nothing is noted
  unmount();
  expect(readPref('strip-room.v1', {})).toEqual({});
});

it('keeps no room on a page that never has buttons', () => {
  const { getByTestId } = render(<End page="/company/usage" />);
  expect(getByTestId('end').style.getPropertyValue('--room')).toBe('');
});
