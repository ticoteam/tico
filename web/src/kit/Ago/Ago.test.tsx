import { act, render } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { Ago } from './Ago';

const NINE = new Date(2026, 11, 23, 9, 0, 0);

beforeEach(() => {
  vi.useFakeTimers();
  vi.setSystemTime(NINE);
});
afterEach(() => {
  vi.useRealTimers();
});

it('an age moves on in a page left open, with nothing else drawn again', () => {
  const { container } = render(<Ago at={NINE.toISOString()} />);
  expect(container.textContent).toBe('now');
  act(() => void vi.advanceTimersByTime(5 * 60_000));
  expect(container.textContent).toBe('5m');
});

it('a page the person comes back to is right at once, and one nobody looks at does no work', () => {
  const { container, unmount } = render(<Ago at={NINE.toISOString()} />);
  const look = vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('hidden');
  act(() => void vi.advanceTimersByTime(2 * 3_600_000));
  expect(container.textContent).toBe('now');
  look.mockReturnValue('visible');
  act(() => void document.dispatchEvent(new Event('visibilitychange')));
  expect(container.textContent).toBe('2h');
  look.mockRestore();
  unmount();
  expect(vi.getTimerCount()).toBe(0);
});
