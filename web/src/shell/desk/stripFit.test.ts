import { describe, expect, it } from 'vitest';
import { fitTabs, scrollTabFor } from './stripFit';

// Company's strip: ten tabs of 100 with a gap of 2, and More at 70.
const widths = Array.from({ length: 10 }, () => 100);

describe('fitTabs', () => {
  it('shows every tab when the row fits, and no More', () => {
    expect(fitTabs(widths, 2, 1018, 70, 0)).toEqual([0, 1, 2, 3, 4, 5, 6, 7, 8, 9]);
  });

  it('shows the tabs that fit beside More, never a cut one', () => {
    // 700 of room: More and its gap take 72, so six tabs (602) fit and a seventh (704) would not
    expect(fitTabs(widths, 2, 700, 70, 0)).toEqual([0, 1, 2, 3, 4, 5]);
    expect(fitTabs(widths, 2, 600, 70, -1)).toEqual([0, 1, 2, 3, 4]);
  });

  it('keeps the open tab in view when it is past the cut', () => {
    expect(fitTabs(widths, 2, 600, 70, 8)).toEqual([0, 1, 2, 3, 8]);
  });

  it('gives a wide open tab the room of as many as it needs', () => {
    const wide = [...widths.slice(0, 9), 250];
    expect(fitTabs(wide, 2, 600, 70, 9)).toEqual([0, 1, 9]);
  });
});

describe('scrollTabFor', () => {
  it('scrolls the active tab into view near the left edge and clamps within bounds', () => {
    const row = { scrollLeft: 0, clientWidth: 384, scrollWidth: 1102 };
    expect(scrollTabFor(row, { left: 420, right: 500 })).toBe(380);
    expect(scrollTabFor(row, { left: 1020, right: 1102 })).toBe(718);
    expect(scrollTabFor(row, { left: 10, right: 80 })).toBeNull();
    expect(scrollTabFor(row, null)).toBeNull();
  });
});
