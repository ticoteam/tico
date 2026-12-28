import { act, render } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { SkeletonRows, useHeld } from './Skeleton';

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

it('holds a wait until it ends or its time is up, and never holds again', () => {
  function Held({ pending }: { pending: boolean }) {
    return <p>{useHeld(pending) ? 'held' : 'shown'}</p>;
  }
  const page = render(<Held pending />);
  expect(page.container.textContent).toBe('held');
  page.rerender(<Held pending={false} />);
  expect(page.container.textContent).toBe('shown');
  page.rerender(<Held pending />);
  expect(page.container.textContent).toBe('shown');

  const slow = render(<Held key="slow" pending />);
  act(() => void vi.advanceTimersByTime(1499));
  expect(slow.container.textContent).toBe('held');
  act(() => void vi.advanceTimersByTime(1));
  expect(slow.container.textContent).toBe('shown');
});
