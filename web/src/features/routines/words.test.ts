import { describe, expect, it } from 'vitest';
import { cronWords, onlyIfWords, parseSchedule, scheduleWords } from './words';

describe('an Only if in words', () => {
  const stage = (id: string) => (id === 'st-ready' ? 'Release ready' : undefined);
  const who = (id: string) => (id === 'bot:quinn' ? 'Quinn' : undefined);
  const words = (read: string, over: { at_least?: number; none?: boolean } = { at_least: 1 }) => onlyIfWords({ read, ...over }, stage, who);

  it('says open tasks by label, search, owner and stage, never the query', () => {
    expect(words('tasks?status=open&label=bug')).toBe('An open task labelled “bug”');
    expect(words('tasks?status=open&q=late refund', { at_least: 3 })).toBe('3 open tasks with “late refund”');
    expect(words('tasks?status=open&owner=bot:quinn&q=refund')).toBe('An open task for Quinn with “refund”');
    expect(words('tasks?status=open&stage=st-ready&q=refund', { none: true })).toBe('No open tasks in Release ready with “refund”');
  });

  it('keeps the read where words would say something else', () => {
    // closed tasks count too, a filter it has no words for, an owner nobody here is
    for (const read of ['tasks?label=bug', 'tasks?status=open&lane=now', 'tasks?status=open&owner=bot:gone']) expect(words(read)).toBe(`${read} has at least 1`);
    expect(words('tasks?stage=st-ready&status=open')).toBe('Release ready has a task');
  });
});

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
