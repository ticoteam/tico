import { act, renderHook } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useLanded } from './useLanded';

beforeEach(() => void vi.useFakeTimers());
afterEach(() => void vi.useRealTimers());

const show = (id: string, ready: boolean, more: boolean) =>
  renderHook((p: { id: string; ready: boolean; more: boolean }) => useLanded(p.id, p.ready, p.more), { initialProps: { id, ready, more } });

describe('a chat shows its messages with the cards that go among them', () => {
  it('waits for the cards as it first loads, then stays however often they are read again', () => {
    const { result, rerender } = show('a', false, true);
    expect(result.current).toBe(false);
    rerender({ id: 'a', ready: true, more: true });
    expect(result.current).toBe(false);
    rerender({ id: 'a', ready: true, more: false });
    expect(result.current).toBe(true);
    rerender({ id: 'a', ready: true, more: true });
    expect(result.current).toBe(true);
  });

  it('never waits long for a slow card', () => {
    const { result, rerender } = show('a', false, true);
    rerender({ id: 'a', ready: true, more: true });
    act(() => void vi.advanceTimersByTime(1499));
    expect(result.current).toBe(false);
    act(() => void vi.advanceTimersByTime(1));
    expect(result.current).toBe(true);
  });

  it('shows a chat already read at once, and waits again in the next one', () => {
    const { result, rerender } = show('a', true, true);
    expect(result.current).toBe(true);
    rerender({ id: 'b', ready: false, more: true });
    expect(result.current).toBe(false);
    rerender({ id: 'c', ready: true, more: true });
    expect(result.current).toBe(true);
  });
});
