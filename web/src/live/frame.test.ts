import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { dropFrame, flushFrame, push, setSink } from './frame';

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'requestAnimationFrame', 'cancelAnimationFrame'] });
});

afterEach(() => {
  dropFrame();
  setSink(() => {});
  expect(vi.getTimerCount()).toBe(0);
  vi.restoreAllMocks();
  vi.useRealTimers();
});

describe('frame batching', () => {
  it('flushes via a 50ms timer when the tab is hidden instead of starving on requestAnimationFrame', () => {
    vi.spyOn(document, 'hidden', 'get').mockReturnValue(true);
    const raf = vi.spyOn(globalThis, 'requestAnimationFrame');
    const seen: [string, unknown[]][] = [];
    setSink((ch, batch) => seen.push([ch, batch]));

    push('needs', { changed: ['a1'] });
    push('needs', { changed: ['a2'] });
    expect(raf).not.toHaveBeenCalled();
    expect(seen).toEqual([]);

    vi.advanceTimersByTime(49);
    expect(seen).toEqual([]);

    vi.advanceTimersByTime(1);
    expect(seen).toEqual([['needs', [{ changed: ['a1'] }, { changed: ['a2'] }]]]);
    expect(vi.getTimerCount()).toBe(0);
  });

  it('moves a pending animation frame to the timer when the tab is hidden, so a later ring is not stuck behind it', () => {
    const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(false);
    // A hidden tab's animation frame never fires.
    vi.spyOn(globalThis, 'requestAnimationFrame').mockImplementation(() => 7);
    const caf = vi.spyOn(globalThis, 'cancelAnimationFrame').mockImplementation(() => undefined);
    const seen: [string, unknown[]][] = [];
    setSink((ch, batch) => seen.push([ch, batch]));

    push('tasks', { id: 't1' });
    hidden.mockReturnValue(true);
    document.dispatchEvent(new Event('visibilitychange'));
    push('calls', { ringing: 'c1' });
    expect(caf).toHaveBeenCalledWith(7);

    vi.advanceTimersByTime(50);
    expect(seen).toEqual([
      ['tasks', [{ id: 't1' }]],
      ['calls', [{ ringing: 'c1' }]],
    ]);
  });

  it('cancels hidden-tab timer cleanly on dropFrame() and flushFrame()', () => {
    vi.spyOn(document, 'hidden', 'get').mockReturnValue(true);
    const seen: [string, unknown[]][] = [];
    setSink((ch, batch) => seen.push([ch, batch]));

    push('needs', { changed: ['a1'] });
    expect(vi.getTimerCount()).toBe(1);
    dropFrame();
    expect(vi.getTimerCount()).toBe(0);
    vi.advanceTimersByTime(100);
    expect(seen).toEqual([]);

    push('needs', { changed: ['a2'] });
    expect(vi.getTimerCount()).toBe(1);
    flushFrame();
    expect(vi.getTimerCount()).toBe(0);
    expect(seen).toEqual([['needs', [{ changed: ['a2'] }]]]);
  });

  it('cancels visible-tab animation frame cleanly on dropFrame()', () => {
    vi.spyOn(document, 'hidden', 'get').mockReturnValue(false);
    const caf = vi.spyOn(globalThis, 'cancelAnimationFrame');
    const seen: [string, unknown[]][] = [];
    setSink((ch, batch) => seen.push([ch, batch]));

    push('tasks', { id: 't1' });
    dropFrame();
    expect(caf).toHaveBeenCalledTimes(1);
    vi.advanceTimersByTime(100);
    expect(seen).toEqual([]);
  });
});
