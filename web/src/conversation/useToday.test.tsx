import { act, render } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { dayLabel } from './dates';
import { useToday } from './useToday';

beforeEach(() => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date(2026, 11, 23, 23, 58, 0));
});
afterEach(() => {
  vi.useRealTimers();
});

const sent = new Date(2026, 11, 23, 16, 0, 0).toISOString();
let draws = 0;
function Break() {
  const today = useToday();
  draws++;
  return <p>{dayLabel(sent, today)}</p>;
}

it('a day break turns from Today to Yesterday in a chat left open past midnight, and draws no other time', () => {
  const { container } = render(<Break />);
  const first = draws;
  expect(container.textContent).toBe('Today');
  act(() => void vi.advanceTimersByTime(60_000));
  expect(draws).toBe(first);
  act(() => void vi.advanceTimersByTime(120_000));
  expect(container.textContent).toBe('Yesterday');
  expect(draws).toBe(first + 1);
});
