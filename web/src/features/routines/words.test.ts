import { describe, expect, it } from 'vitest';
import { cronWords, parseSchedule, scheduleWords } from './words';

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

  it('says several minutes of an hour, and some hours of the day, in words', () => {
    expect(cronWords('17,47 * * * *')).toBe('every hour at :17 and :47');
    expect(cronWords('40,0,20 * * * *')).toBe('every hour at :00, :20 and :40');
    expect(cronWords('0 7-23/2 * * *')).toBe('every 2 hours, 7:00 AM to 11:00 PM');
    expect(cronWords('30 9-16/2 * * *')).toBe('every 2 hours, 9:30 AM to 3:30 PM');
    expect(cronWords('5 9-17 * * *')).toBe('every hour, 9:05 AM to 5:05 PM');
    expect(cronWords('*/15 6-21 * * *')).toBe('every 15 minutes, 6:00 AM to 9:45 PM');
    expect(scheduleWords('*/20 8-20 * * 1-5')).toBe('every 20 minutes, 8:00 AM to 8:40 PM, weekdays');
    expect(scheduleWords('17,47 * * * 1,3')).toBe('every hour at :17 and :47, Mon, Wed');
    for (const cron of ['0 20-8 * * *', '*/15 6-21/2 * * *', '1-5 * * * *', '*/0 6-9 * * *']) expect(cronWords(cron)).toBe(cron);
  });

  it('parseSchedule requires numeric minutes so non-numeric minutes never produce 09:NaN', () => {
    expect(parseSchedule('*/15 9 * * *')).toMatchObject({ every: 'custom', at: '09:00' });
    expect(parseSchedule('30 9 * * *')).toMatchObject({ every: 'daily', at: '09:30' });
  });
});
