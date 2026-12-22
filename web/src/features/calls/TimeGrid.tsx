import { Link } from '@tanstack/react-router';
import { useLayoutEffect, useRef, useState, type CSSProperties, type PointerEvent } from 'react';
import { Icon } from '@/kit/Icon';
import { clock, dayKey, dl, DOW, hourWord, isLive, isPast, joinOf, LEAST, markOf, minutes, offShift, onDay, onShift, place, tip, type At, type Block, type CalView, type Placed, type Rest } from './model';
import { joinNow, LiveMark } from './parts';
import { accent, type Look, type Shown } from './who';

export const HOUR = 48;
export const MORNING = 7 * 60;
/** Under this share of a day's width an event keeps its name alone, and widens under the pointer. */
const NARROW = 0.45;
/** How many things stand side by side in a day before the rest become a count. */
const LANES = { week: 4, '3day': 6, day: 10 } as const;

/** What the next event starts from: a slot pressed, or a whole day. */
export interface Slot {
  start: Date;
  /** Whose column it was pressed in. */
  cal?: string;
}

export interface ViewProps {
  list: readonly Shown[];
  now: Date;
  today: Date;
  at: At;
  look: Look;
  onAdd: (slot: Slot) => void;
}

interface Col {
  key: string;
  day: Date;
  /** Day with several calendars gives each its own column. */
  cal?: string;
}

const isSame = (a: Date, b: Date) => a.getTime() === b.getTime();
const atMinute = (day: Date, m: number) => new Date(day.getFullYear(), day.getMonth(), day.getDate(), 0, m);

/** A day's own press: the next half hour today, else nine in the morning. */
export const dayStart = (day: Date, now: Date, today: Date) => atMinute(day, isSame(day, today) ? Math.min(Math.ceil((minutes(now) + 1) / 30) * 30, 1410) : 540);

/** The minute to scroll to for an event: the morning, unless that would leave it off the screen. */
export function minuteFor(o: Shown): number {
  if (o.all_day) return MORNING;
  const s = minutes(new Date(o.start));
  return s < MORNING ? Math.max(0, s - 60) : s > MORNING + 7 * 60 ? s - 4 * 60 : MORNING;
}

/** Day, 3 days and Week: hours down, days across, all in one scroller so the heads and the hours stay put. Things at
    once stand side by side. Pressing an empty slot or a day's head adds an event there. */
export function TimeGrid({
  view,
  days,
  list,
  now,
  today,
  at,
  look,
  onAdd,
  open,
  draft,
  goal,
}: ViewProps & {
  view: Exclude<CalView, 'month' | 'list'>;
  days: readonly Date[];
  /** The event in the panel. */
  open: string | null;
  /** Where the event being written will go. */
  draft: Slot | null;
  /** Scroll to this minute; a new `n` scrolls again. */
  goal: { n: number; m: number };
}) {
  const box = useRef<HTMLDivElement>(null);
  const split = view === 'day' && look.multi;
  const cols: Col[] = split ? look.ids.map((cal) => ({ key: cal, day: days[0] as Date, cal })) : days.map((day) => ({ key: dayKey(day), day }));
  const nowM = minutes(now);
  const hasNow = days.some((d) => isSame(d, today));
  const todayAt = days.findIndex((d) => isSame(d, today));

  useLayoutEffect(() => {
    if (box.current) box.current.scrollTop = (goal.m / 60) * HOUR;
  }, [goal, view]);
  // Keep today visible without leaving part of the first day behind the sticky hours.
  useLayoutEffect(() => {
    const el = box.current;
    if (!el || view === 'day' || todayAt < 0 || el.scrollWidth <= el.clientWidth) return;
    const day = el.querySelector('.cv-dh')?.getBoundingClientRect().width;
    const gutter = el.querySelector('.cv-corner')?.getBoundingClientRect().width;
    if (!day || !gutter) return;
    const visible = Math.max(1, Math.floor((el.clientWidth - gutter + 0.5) / day));
    el.scrollLeft = Math.max(0, todayAt + 1 - visible) * day;
  }, [todayAt, days.length, view]);

  return (
    <div
      ref={box}
      className={['cv', `is-${view}`, split && 'is-split', look.multi && 'is-multi'].filter(Boolean).join(' ')}
      style={{ '--days': cols.length } as CSSProperties}
      tabIndex={0}
      role="region"
      aria-label="Calendar schedule"
    >
      <div className="cv-heads">
        <span className="cv-corner" />
        {cols.map((c) => (
          <Head key={c.key} col={c} evs={onDay(list, c.day).filter((p) => p.s == null && onCol(p.o, c))} today={today} now={now} at={at} look={look} onAdd={onAdd} />
        ))}
      </div>
      <div className="cv-grid" style={{ height: 24 * HOUR }}>
        <div className="cv-hours" aria-hidden="true">
          {Array.from({ length: 24 }, (_, h) =>
            h === 0 || (hasNow && Math.abs(h * 60 - nowM) < 18) ? null : (
              <span key={h} style={{ top: h * HOUR }}>
                {hourWord(h)}
              </span>
            ),
          )}
          {hasNow && <b style={{ top: (nowM / 60) * HOUR }}>{clock(nowM).slice(0, -3)}</b>}
        </div>
        {cols.map((c) => (
          <Column
            key={c.key}
            col={c}
            evs={onDay(list, c.day).filter((p) => onCol(p.o, c))}
            most={split ? 3 : LANES[view]}
            nowM={isSame(c.day, today) ? nowM : null}
            now={now}
            at={at}
            look={look}
            onAdd={onAdd}
            open={open}
            week={view === 'week'}
            draft={draft && dayKey(draft.start) === dayKey(c.day) && (!c.cal || c.cal === (draft.cal ?? look.ids[0])) ? draft.start : null}
          />
        ))}
      </div>
    </div>
  );
}

const onCol = (o: Shown, c: Col) => !c.cal || o.on.includes(c.cal);

/** A day's name and date, which adds an event on it; under them what lasts the day. */
function Head({ col, evs, today, now, at, look, onAdd }: { col: Col; evs: readonly Placed<Shown>[]; today: Date; now: Date; at: At; look: Look; onAdd: ViewProps['onAdd'] }) {
  const { day, cal } = col;
  const cls = ['cv-dh', isSame(day, today) && 'is-today', day < today && 'is-past'];
  const name = cal ? look.nameOf(cal) : '';
  return (
    <div className={cls.filter(Boolean).join(' ')}>
      <button type="button" className="cv-day" aria-label={`Add an event on ${dl(day)}${cal ? `, ${name}` : ''}`} onClick={() => onAdd({ start: dayStart(day, now, today), cal })}>
        {cal ? (
          <>
            <i className="cal-pip" style={{ background: look.color(cal) }} />
            <span className="cv-name">{name}</span>
          </>
        ) : (
          <>
            <span>{DOW[day.getDay()]}</span>
            <b>{day.getDate()}</b>
          </>
        )}
        <Icon name="plus" />
      </button>
      {evs.map(({ o }) => (
        <Chip key={o.occurrence_id} o={o} now={now} at={at} look={look} only={cal} />
      ))}
    </div>
  );
}

const slotAt = (e: { clientY: number; currentTarget: Element }) =>
  Math.max(0, Math.min(1410, Math.floor(((e.clientY - e.currentTarget.getBoundingClientRect().top) / HOUR) * 2) * 30));

function Column({
  col,
  evs,
  most,
  nowM,
  now,
  at,
  look,
  onAdd,
  open,
  week,
  draft,
}: {
  col: Col;
  evs: readonly Placed<Shown>[];
  most: number;
  nowM: number | null;
  now: Date;
  at: At;
  look: Look;
  onAdd: ViewProps['onAdd'];
  open: string | null;
  week: boolean;
  draft: Date | null;
}) {
  const [hover, setHover] = useState<number | null>(null);
  const { blocks, rest } = place(evs, most);
  const move = (e: PointerEvent<HTMLButtonElement>) => {
    if (e.pointerType !== 'touch') setHover(slotAt(e));
  };
  return (
    <div className="cv-col">
      {shade(col, look).map(([a, b]) => (
        <i key={a} className="cv-off" style={{ top: (a / 60) * HOUR, height: ((b - a) / 60) * HOUR }} />
      ))}
      {/* Behind the events, so an empty slot is what is left to press. The day's head adds one from the keyboard. */}
      <button
        type="button"
        className="cv-slots"
        tabIndex={-1}
        aria-label={`Add an event on ${dl(col.day)} at a time`}
        onPointerMove={move}
        onPointerLeave={() => setHover(null)}
        onClick={(e) => onAdd({ start: atMinute(col.day, slotAt(e)), cal: col.cal })}
      />
      {hover !== null && !draft && (
        <span className="cv-slot" style={{ top: (hover / 60) * HOUR + 1 }}>
          {clock(hover)}
        </span>
      )}
      {nowM !== null && <i className="cv-now" style={{ top: (nowM / 60) * HOUR }} />}
      {blocks.map((b) => (
        <EvBlock key={b.p.o.occurrence_id} b={b} now={now} at={at} look={look} only={col.cal} open={open} week={week} />
      ))}
      {rest.map((r) => (
        <More key={r.s} r={r} most={most} day={col.day} only={col.cal} week={week} at={at} look={look} />
      ))}
      {draft && (
        <span className="cv-ghost" style={{ top: (minutes(draft) / 60) * HOUR + 1 }}>
          {clock(minutes(draft))}
        </span>
      )}
    </div>
  );
}

/** What found no room beside the others: how many, and the day on its own to see them, then their own calendar, then List. */
function More({ r, most, day, only, week, at, look }: { r: Rest; most: number; day: Date; only?: string; week: boolean; at: At; look: Look }) {
  const all = `${r.n} more on ${only ? look.nameOf(only) : dl(day)}, ${clock(r.s)} to ${clock(Math.min(r.e, 1439))}`;
  return (
    <Link
      to="/calendar"
      search={at({ view: week || only ? 'day' : 'list', date: dayKey(day), ...(only && { who: only }) }, 'panel')}
      className="ev ev-more"
      style={{ '--c': (most - 1) / most, '--w': 1 / most, top: (r.s / 60) * HOUR + 1, height: Math.max(((Math.min(r.e, 1440) - r.s) / 60) * HOUR - 2, 19) } as CSSProperties}
      title={all}
      aria-label={all}
    >
      <span>+{r.n}</span>
    </Link>
  );
}

/** Time no one shown is on shift. Nothing is shaded while an agent or a shared calendar is among them: those have no hours. */
function shade(col: Col, look: Look): [number, number][] {
  if (!look.week) return [];
  const on: [number, number][] = [];
  for (const id of col.cal ? [col.cal] : look.ids) {
    const weeks = look.week(id);
    if (!weeks) return [];
    for (const w of weeks) on.push(...onShift(w, col.day));
  }
  return offShift(on);
}

function EvBlock({ b, now, at, look, only, open, week }: { b: Block<Shown>; now: Date; at: At; look: Look; only?: string; open: string | null; week: boolean }) {
  const o = b.p.o;
  const live = isLive(o, now);
  const end = Math.max(b.p.e ?? 0, b.s + LEAST);
  const height = Math.max(((Math.min(end, 1440) - b.s) / 60) * HOUR - 2, 19);
  const join = live && joinOf(o);
  const cls = [
    'ev',
    look.multi && 'has-acc',
    live && 'is-live',
    !live && isPast(o, now) && 'is-past',
    week && b.span / b.of < NARROW && 'is-narrow',
    look.hit && !look.hit(o) && 'is-dim',
    open !== null && o.ids.includes(open) && 'is-on',
  ];
  const style = {
    '--c': b.col / b.of,
    '--w': b.span / b.of,
    '--acc': accent(only ? [only] : o.on, look.color),
    top: (b.s / 60) * HOUR + 1,
    height,
  } as CSSProperties;
  return (
    <Link to="/calendar" search={at({ panel: `event:${o.occurrence_id}` })} className={cls.filter(Boolean).join(' ')} style={style} title={tipOf(o, look)} data-target={`event:${o.occurrence_id}`}>
      <span className="ev-top">
        {live ? <LiveMark /> : markOf(o) === 'd' ? <i className="km km-d" /> : null}
        <b>{o.title}</b>
      </span>
      {end - b.s >= 55 && <time dateTime={o.start}>{clock(minutes(new Date(o.start)))}</time>}
      {join && height >= 58 && (
        // The block is the link that opens the event; Join inside it acts on its own press (the panel's Join is the
        // one a keyboard reaches).
        <span className="btn btn-sm ev-join" aria-hidden="true" onClick={(ev) => joinNow(o, ev)}>
          Join
        </span>
      )}
    </Link>
  );
}

/** What it is and when, then whose calendars it is on when several show. */
export const tipOf = (o: Shown, look: Look) => (look.multi && o.on.length ? `${tip(o)} (${o.on.map(look.nameOf).join(', ')})` : tip(o));

/** A thing on one line: under a day's head, and in a month's cell. */
export function Chip({ o, now, at, look, only }: { o: Shown; now: Date; at: At; look: Look; only?: string }) {
  const live = isLive(o, now);
  const day = o.all_day;
  const cls = ['mi', day && 'is-day', !live && isPast(o, now) && 'is-past', look.hit && !look.hit(o) && 'is-dim'];
  return (
    <Link
      to="/calendar"
      search={at({ panel: `event:${o.occurrence_id}` })}
      className={cls.filter(Boolean).join(' ')}
      style={{ '--acc': look.multi ? accent(only ? [only] : o.on, look.color) : undefined } as CSSProperties}
      title={tipOf(o, look)}
      data-target={`event:${o.occurrence_id}`}
    >
      {live ? <LiveMark /> : <i className={markOf(o) === 'd' ? 'cal-pip is-ring' : 'cal-pip'} />}
      <span>{o.title}</span>
    </Link>
  );
}
