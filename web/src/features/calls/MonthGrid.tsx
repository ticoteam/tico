import { Link } from '@tanstack/react-router';
import type { CSSProperties } from 'react';
import { dayKey, dl, DOW, onDay } from './model';
import { Chip, dayStart, type ViewProps } from './TimeGrid';

const LINES = 4;

/** A month of days. A day holds up to four lines; pressing it adds an event there, and "+3 more" opens the day. */
export function MonthGrid({ days, month, list, now, today, at, look, onAdd, counts }: ViewProps & { days: readonly Date[]; month: number; counts: ReadonlyMap<string, number> }) {
  const across = new Set(days.map((d) => d.getDay())).size;
  const matches = look.hit;
  return (
    <div className="cv-month-scroll" tabIndex={0} role="region" aria-label="Calendar month">
      <div className="cv-month" style={{ '--days': across, gridTemplateRows: `auto repeat(${Math.ceil(days.length / across)},minmax(110px,1fr))` } as CSSProperties}>
        {days.slice(0, across).map((d) => (
          <span key={d.getDay()} className="mh">
            {DOW[d.getDay()]}
          </span>
        ))}
        {days.map((d) => {
          // a run gives its line to a meeting or a due date
          const all = onDay(list, d).sort((a, b) => Number(a.o.kind === 'run') - Number(b.o.kind === 'run'));
          const found = matches ? all.filter((p) => matches(p.o)) : all;
          const evs = found.length ? found : all;
          const runs = counts.get(dayKey(d)) ?? 0;
          const room = LINES - (runs ? 1 : 0);
          const cut = evs.length > room ? room - 1 : room;
          const cls = ['mc', d.getTime() === today.getTime() && 'is-today', d < today && 'is-past', d.getMonth() !== month && 'is-out'];
          return (
            <div key={d.getTime()} className={cls.filter(Boolean).join(' ')}>
              <button type="button" className="mc-add" aria-label={`Add an event on ${dl(d)}`} onClick={() => onAdd({ start: dayStart(d, now, today) })} />
              <span className="mc-n">{d.getDate()}</span>
              {evs.slice(0, cut).map((p) => (
                <Chip key={p.o.occurrence_id} o={p.o} now={now} at={at} look={look} />
              ))}
              {(evs.length > cut || runs > 0) && (
                <Link to="/calendar" search={at({ view: 'day', date: dayKey(d) })} className="mi-more" aria-label={`Open ${dl(d)}`}>
                  {[evs.length > cut && `+${evs.length - cut} more`, runs > 0 && `${runs} ${runs === 1 ? 'run' : 'runs'}`].filter(Boolean).join(', ')}
                </Link>
              )}
            </div>
          );
        })}
      </div>
    </div>
  );
}
