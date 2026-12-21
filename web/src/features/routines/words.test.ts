import { describe, expect, it } from 'vitest';
import { cronWords, parseSchedule } from './words';

describe('routines words', () => {
  it('validates day-of-week bounds in cronWords instead of emitting undefined or crashing on huge ranges', () => {
    expect(cronWords('0 9 * * 0-999999999')).toBe('0 9 * * 0-999999999');
    expect(cronWords('0 9 * * 0-5000000000')).toBe('0 9 * * 0-5000000000');
    expect(cronWords('0 9 * * 0-9')).toBe('0 9 * * 0-9');
    expect(cronWords('0 9 * * 5-2')).toBe('0 9 * * 5-2');
    expect(cronWords('0 9 1-7 * 9')).toBe('0 9 1-7 * 9');
    expect(cronWords('0 9 * * 9')).toBe('0 9 * * 9');
    // Valid ranges still work
    expect(cronWords('0 9 * * 1-3,5')).toBe('Mon, Tue, Wed, Fri at 9:00 AM');
    expect(cronWords('0 9 1-7 * 1')).toBe('first Mon of the month at 9:00 AM');
    expect(cronWords('0 9 3 1 *')).toBe('every Jan 3 at 9:00 AM');
    expect(cronWords('0 9 3 13 *')).toBe('0 9 3 13 *');
    expect(cronWords('0 9 * 1 1')).toBe('0 9 * 1 1');
  });

  it('parseSchedule requires numeric minutes so non-numeric minutes never produce 09:NaN', () => {
    expect(parseSchedule('*/15 9 * * *')).toMatchObject({ every: 'custom', at: '09:00' });
    expect(parseSchedule('30 9 * * *')).toMatchObject({ every: 'daily', at: '09:30' });
  });
});
