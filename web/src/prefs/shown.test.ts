import { act, renderHook } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';
import { writePref } from './prefs';
import { clearShownThread, OPEN_THREAD_KEY, publishShownThread, useShownThread } from './shown';

afterEach(() => {
  clearShownThread();
  localStorage.clear();
});

describe('the thread Tico shows (This thread, the Team column)', () => {
  it('is what Tico resolved for the pick saved, the saved pick once that changes, and the saved pick again once Tico goes', () => {
    act(() => writePref(OPEN_THREAD_KEY, 'gone'));
    const { result } = renderHook(() => useShownThread());
    expect(result.current).toBe('gone');
    // Tico's sheet: a saved thread since archived is Main
    act(() => publishShownThread('gone', null));
    expect(result.current).toBeNull();
    // another pick, before Tico resolves it: that pick
    act(() => writePref(OPEN_THREAD_KEY, 't2'));
    expect(result.current).toBe('t2');
    act(() => publishShownThread('t2', 't2'));
    expect(result.current).toBe('t2');
    // the sheet gone (a phone's Tasks): the saved pick
    act(() => publishShownThread('t2', null));
    act(() => clearShownThread());
    expect(result.current).toBe('t2');
  });
});
