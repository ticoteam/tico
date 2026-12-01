import { act, render, renderHook, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { setOfflineSlot, useOfflineSlot } from './anchor';
import { OfflineBar } from './OfflineBar';

describe('OfflineBar', () => {
  it('says the app is offline in one line and counts what is held', () => {
    const { rerender } = render(<OfflineBar held={2} />);
    expect(screen.getByRole('status').textContent).toBe('Offline · reconnecting · 2 changes to send');
    rerender(<OfflineBar held={0} />);
    expect(screen.getByRole('status').textContent).toBe('Offline · reconnecting');
  });
});

describe('the offline bar slot', () => {
  it('the box being typed in wins over the bar of icons, and a late blur leaves the newer box its slot', () => {
    const bar = document.createElement('div');
    const boxA = document.createElement('div');
    const boxB = document.createElement('div');
    const { result } = renderHook(() => useOfflineSlot());
    expect(result.current).toBeNull();
    act(() => setOfflineSlot('bar', bar));
    expect(result.current).toBe(bar);
    act(() => setOfflineSlot('typing', boxA));
    expect(result.current).toBe(boxA);
    // focus moves A → B: B names its slot first, then A's blur clears only its own
    act(() => setOfflineSlot('typing', boxB));
    act(() => setOfflineSlot('typing', null, boxA));
    expect(result.current).toBe(boxB);
    act(() => setOfflineSlot('typing', null, boxB));
    expect(result.current).toBe(bar);
    act(() => setOfflineSlot('bar', null, bar));
    expect(result.current).toBeNull();
  });
});
