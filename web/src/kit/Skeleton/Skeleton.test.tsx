import { act, render } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { SkeletonRows } from './Skeleton';

beforeEach(() => void vi.useFakeTimers());
afterEach(() => void vi.useRealTimers());

const drawn = () => document.querySelectorAll('.sk').length > 0;

it('shows no bars for a read faster than 150 ms, and keeps them when one wait follows another', () => {
  const page = render(<SkeletonRows key="a" />);
  expect(drawn()).toBe(false);
  act(() => void vi.advanceTimersByTime(150));
  expect(drawn()).toBe(true);
  // the page's own wait takes over: no blank between
  page.rerender(<SkeletonRows key="b" />);
  expect(drawn()).toBe(true);
  // once they are gone, the next wait starts from nothing
  page.rerender(<p>Read</p>);
  page.rerender(<SkeletonRows key="c" />);
  expect(drawn()).toBe(false);
});
