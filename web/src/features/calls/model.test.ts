import { describe, expect, it } from 'vitest';
import type { CalendarOccurrence } from '@/api/schema';
import { calendarSearch, dayKey, daysShown, daysWords, joinOf, kindWords, offShift, onDay, onShift, place, rangeOf, rangeWords, step, tip, toggled, TYPES, type Placed } from './model';

const d = (s: string) => {
  const [y, m, day] = s.split('-').map(Number);
  return new Date(y as number, (m as number) - 1, day);
};
const keys = (ds: Date[]) => ds.map(dayKey);

const occ = (p: Partial<CalendarOccurrence>): CalendarOccurrence => ({
  all_day: false,
  attendees: [],
  busy_only: false,
  calendar: { id: 'c1', name: 'Work', ref: 'cal:1', type: 'tico' },
  can: { edit: true, join: false },
  end: '',
  event_id: null,
  home: 'tico',
  kind: 'event',
  links: { attempt: null, automation: null, meeting: null, task: null, thread: null },
  meeting_url: null,
  occurrence_id: 'o1',
  open_url: null,
  recurring: false,
  response: null,
  start: '',
  status: 'confirmed',
  time_zone: null,
  title: 'Planning',
  ...p,
});
const at = (day: string, h: number, m = 0) => new Date(d(day).getTime() + (h * 60 + m) * 60_000).toISOString();

describe('ranges', () => {
  it('a week runs Sunday to Saturday around the day', () => {
    const r = rangeOf('week', d('2026-11-18'));
    expect(dayKey(r.from)).toBe('2026-11-15');
    expect(dayKey(r.to)).toBe('2026-11-22');
    expect(r.days).toHaveLength(7);
  });

  it('a month draws whole weeks from the Sunday before the first', () => {
    const r = rangeOf('month', d('2026-11-18'));
    expect(dayKey(r.from)).toBe('2026-11-01');
    expect(r.weeks).toBe(5);
    expect(dayKey(r.days.at(-1) as Date)).toBe('2026-12-05');
    const feb = rangeOf('month', d('2026-02-10'));
    expect(dayKey(feb.from)).toBe('2026-02-01');
    expect(feb.weeks).toBe(4);
  });

  it('a day is one day, and List is its week', () => {
    expect(keys(rangeOf('day', d('2026-11-18')).days)).toEqual(['2026-11-18']);
    const list = rangeOf('list', d('2026-11-18'));
    expect(dayKey(list.from)).toBe('2026-11-15');
    expect(dayKey(list.to)).toBe('2026-11-22');
  });

  it('3 days start on the day itself, step by three and cross a month', () => {
    const r = rangeOf('3day', d('2026-11-30'));
    expect(keys(r.days)).toEqual(['2026-11-30', '2026-12-01', '2026-12-02']);
    expect(dayKey(r.to)).toBe('2026-12-03');
    expect(dayKey(step('3day', d('2026-11-30'), 1))).toBe('2026-12-03');
    expect(dayKey(step('3day', d('2026-11-30'), -1))).toBe('2026-11-27');
    expect(rangeWords('3day', d('2026-11-30'))).toBe('Nov 30 to Dec 2');
    expect(calendarSearch({ view: '3day' })).toEqual({ view: '3day' });
  });

  it('steps by the view, a month landing on its first', () => {
    expect(dayKey(step('day', d('2026-11-30'), 1))).toBe('2026-12-01');
    expect(dayKey(step('week', d('2026-11-18'), -1))).toBe('2026-11-11');
    expect(dayKey(step('month', d('2026-01-31'), 1))).toBe('2026-02-01');
    expect(dayKey(step('month', d('2026-01-15'), -1))).toBe('2025-12-01');
  });

  it('names the range in the head', () => {
    expect(rangeWords('week', d('2026-11-18'))).toBe('Nov 15 to Nov 21');
    expect(rangeWords('month', d('2026-11-18'))).toBe('November 2026');
    expect(rangeWords('day', d('2026-11-18'))).toBe('Wed, Nov 18');
    expect(rangeWords('week', d('2026-11-18'), true, true)).toBe('Nov 15 to 21');
    expect(rangeWords('week', d('2026-12-01'), true, true)).toBe('Nov 29 to Dec 5');
  });

  it('without weekends the grids are Monday to Friday, and a day asked for by name still shows', () => {
    expect(keys(daysShown('week', rangeOf('week', d('2026-11-18')).days, false))).toEqual(['2026-11-16', '2026-11-17', '2026-11-18', '2026-11-19', '2026-11-20']);
    expect(keys(daysShown('day', [d('2026-11-21')], false))).toEqual(['2026-11-21']);
  });
});

describe('the address', () => {
  it('keeps a known view, a real day and a panel; drops the rest', () => {
    expect(calendarSearch({ view: 'month', date: '2026-11-18', panel: 'event:o1', x: 1 })).toEqual({
      view: 'month',
      date: '2026-11-18',
      panel: 'event:o1',
    });
    expect(calendarSearch({ view: 'year', date: '2026-02-30', panel: 'task:1' })).toEqual({});
  });
});

describe('placing things in the hours', () => {
  const day = '2026-11-18';
  const p = (id: string, h: number, len: number): Placed => {
    const s = h * 60;
    return { o: occ({ occurrence_id: id, start: at(day, h), end: at(day, h, len) }), s, e: s + len };
  };

  it('clips a thing to the day and keeps all-day things apart', () => {
    const list = [
      occ({ occurrence_id: 'late', start: at(day, 23), end: at('2026-11-19', 1) }),
      occ({ occurrence_id: 'all', all_day: true, start: '2026-11-18', end: '2026-11-19' }),
    ];
    const today = onDay(list, d(day));
    expect(today.map((x) => [x.o.occurrence_id, x.s, x.e])).toEqual([
      ['all', null, null],
      ['late', 1380, 1440],
    ]);
    expect(onDay(list, d('2026-11-19')).map((x) => [x.o.occurrence_id, x.s, x.e])).toEqual([['late', 0, 60]]);
  });

  const where = (evs: readonly Placed[], most?: number) => place(evs, most).blocks.map((b) => [b.p.o.occurrence_id, b.col, b.span, b.of]);

  it('stands overlapping things side by side, and none covers another', () => {
    expect(where([p('a', 9, 60), p('b', 9, 30)])).toEqual([
      ['a', 0, 1, 2],
      ['b', 1, 1, 2],
    ]);
    // c is clear of b, so it takes b's column; nothing is left over
    expect(where([p('a', 9, 120), p('b', 9, 30), p('c', 10, 30)])).toEqual([
      ['a', 0, 1, 2],
      ['b', 1, 1, 2],
      ['c', 1, 1, 2],
    ]);
    expect(where([p('a', 9, 60), p('later', 14, 60)]).map((x) => x[3])).toEqual([1, 1]);
  });

  it('past the most that fit, counts the rest and keeps meetings before runs', () => {
    const run = (id: string) => ({ ...p(id, 9, 60), o: { ...p(id, 9, 60).o, kind: 'run' as const } });
    const { blocks, rest } = place([run('r1'), run('r2'), p('m', 9.25, 30), run('r3')], 3);
    expect(blocks.map((b) => b.p.o.occurrence_id)).toContain('m');
    expect(blocks).toHaveLength(2);
    expect(rest).toEqual([{ s: 540, e: 600, n: 2 }]);
    expect(place([p('a', 9, 60), p('b', 9, 60), p('c', 9, 60)], 3).rest).toEqual([]);
  });
});

describe('working hours', () => {
  const week = { days: ['mon', 'tue', 'wed', 'thu', 'fri'], starts: '09:00', ends: '17:00' };
  const here = Intl.DateTimeFormat().resolvedOptions().timeZone;

  it('are off shift before, after and on days off', () => {
    const on = onShift({ ...week, zone: here }, d('2026-11-18'));
    expect(on).toEqual([[540, 1020]]);
    expect(offShift(on)).toEqual([
      [0, 540],
      [1020, 1440],
    ]);
    expect(offShift(onShift({ ...week, zone: here }, d('2026-11-21')))).toEqual([[0, 1440]]);
  });

  it('of someone in another zone fall at that moment here, on the day it is here', () => {
    const day = d('2026-11-18');
    const total = [-1, 0, 1].flatMap((n) => onShift({ ...week, zone: 'Asia/Tokyo' }, new Date(day.getFullYear(), day.getMonth(), day.getDate() + n)).map(([a, b]) => b - a));
    expect(total.reduce((a, b) => a + b, 0)).toBe(3 * 480);
    const [first] = onShift({ ...week, zone: 'Asia/Tokyo' }, day);
    const start = new Date(day.getTime() + (first?.[0] ?? 0) * 60_000);
    const tokyo = new Intl.DateTimeFormat('en-GB', { timeZone: 'Asia/Tokyo', hour: '2-digit', minute: '2-digit' }).format(start);
    expect(first?.[0] === 0 || tokyo === '09:00').toBe(true);
  });

  it('cover what any one of several covers', () => {
    expect(
      offShift([
        [540, 1020],
        [480, 960],
      ]),
    ).toEqual([
      [0, 480],
      [1020, 1440],
    ]);
  });

  it('are said as a run of days, or each one', () => {
    expect(daysWords(week.days)).toBe('Mon-Fri');
    expect(daysWords(['mon', 'wed', 'fri'])).toBe('Mon, Wed, Fri');
    expect(daysWords(['sat', 'sun', 'fri'])).toBe('Fri-Sun');
  });
});

it('a kind of event turned off and on again leaves the address as it was', () => {
  const off = toggled(TYPES, undefined, 'run');
  expect(off).toBe('run');
  expect(toggled(TYPES, toggled(TYPES, off, 'due'), 'run')).toBe('due');
  expect(toggled(TYPES, off, 'run')).toBeUndefined();
});

describe('joining', () => {
  it('a Tico call by its id, another app by its link, nothing without either', () => {
    const id = '0f8fad5b-d9cb-469f-a165-70867728950e';
    expect(joinOf(occ({ meeting_url: `https://app.example/call/${id}` }))).toEqual({ call: id });
    expect(joinOf(occ({ meeting_url: 'https://meet.google.com/abc-defg-hij' }))).toEqual({ url: 'https://meet.google.com/abc-defg-hij' });
    expect(joinOf(occ({ can: { edit: true, join: true }, event_id: id.replace(/-/g, '') }))).toEqual({ call: id });
    expect(joinOf(occ({}))).toBeNull();
  });
});

describe("a matter's dates", () => {
  const matter = (bound: 'not_before' | 'due_by', p: Partial<CalendarOccurrence>) =>
    occ({ home: 'derived', kind: 'due', bound, occurrence_id: `due:matter:t1:${bound}`, links: { attempt: null, automation: null, meeting: null, task: 't1', thread: null }, ...p });

  it('a not before at a time is a moment on its day, never called a due date', () => {
    const o = matter('not_before', { title: 'Not before: Produce records', start: at('2026-11-19', 10), end: at('2026-11-19', 10) });
    expect(kindWords(o)).toBe('Not before');
    expect(tip(o)).toBe('Not before: Produce records, Thu, Nov 19, 10:00 AM');
    const [placed] = onDay([o], d('2026-11-19'));
    expect(placed?.s).toBe(600);
    expect(onDay([o], d('2026-11-20'))).toHaveLength(0);
  });

  it('a due by on a day is an all-day due date', () => {
    const o = matter('due_by', { title: 'Due: Produce records', all_day: true, start: '2026-11-26', end: '2026-11-27' });
    expect(kindWords(o)).toBe('Due date');
    expect(onDay([o], d('2026-11-26'))).toEqual([{ o, s: null, e: null }]);
  });
});
