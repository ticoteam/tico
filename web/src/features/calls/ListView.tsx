import { Link } from '@tanstack/react-router';
import { useState, type CSSProperties, type ReactNode } from 'react';
import type { CalendarOccurrence, Call } from '@/api/schema';
import { Button } from '@/kit/Button';
import { Empty } from '@/kit/Empty';
import { FlowMark } from '@/kit/FlowMark';
import { Icon } from '@/kit/Icon';
import { FoldButton } from '@/kit/SectionHead';
import {
  clock,
  dayKey,
  dayName,
  dl,
  DOW,
  type HAS,
  hasOf,
  hasSummary,
  isInstant,
  isLive,
  isPast,
  joinOf,
  lengthWords,
  markOf,
  md,
  minIn,
  minutes,
  onDay,
  parseDay,
  type At,
  type CalendarSearch,
} from './model';
import { joinNow, LiveMark, press, refsOf, Who } from './parts';
import type { Meeting, Review } from './queries';
import { dayStart, tipOf, type ViewProps } from './TimeGrid';
import { accent, type Look, type Shown } from './who';

const kept = (m: Meeting, h: (typeof HAS)[number]) =>
  h === 'summary' ? hasSummary(m.outcome?.summary) : h === 'recording' ? !!m.media_url : (m.outcome?.tasks?.length ?? 0) > 0;

const REVIEW_WORDS: Record<Review, string> = { live: 'Past', pending: 'Pending', dismissed: 'Dismissed', shared: 'Shared with me' };

/** The week by day, an event a line; then the meetings that were, with what they kept. */
export function ListView({
  days,
  list,
  now,
  today,
  at,
  look,
  onAdd,
  search,
  words,
  found,
  past,
  live,
  pending,
}: ViewProps & {
  days: readonly Date[];
  search: CalendarSearch;
  words: string;
  /** The server's matches for the words, any day. */
  found: readonly Shown[] | null;
  past: readonly Meeting[];
  live: readonly Call[];
  pending: boolean;
}) {
  const has = hasOf(search.has);
  // Only past meetings are shared, pending or dismissed, and only they keep a summary: those filters show them alone.
  const pastOnly = !!search.review || has.length > 0;
  const [folded, setFolded] = useState<ReadonlySet<string>>(new Set());
  const fold = (k: string) => {
    const next = new Set(folded);
    if (!next.delete(k)) next.add(k);
    setFolded(next);
  };
  const booked = new Set((found ?? list).filter((o) => isLive(o, now)).map(callOf));
  const calls = pastOnly
    ? []
    : live.filter((c) => c.state === 'live' && !booked.has(c.id) && (c.title || 'Call').toLowerCase().includes(words.toLowerCase()));
  const done = past.filter((m) => has.every((h) => kept(m, h)));
  const pastDays = groupBy(done, (m) => dayKey(new Date(m.started ?? m.created ?? 0)));
  // Looking for words goes past the week on screen: the days that have a match, in order.
  const foundDays = found ? groupBy(found, (o) => (o.all_day ? o.start.slice(0, 10) : dayKey(new Date(o.start)))).sort((a, b) => (a[0] < b[0] ? -1 : 1)) : [];
  const shownDays = pastOnly ? [] : found ? foundDays.map(([k, evs]) => ({ d: parseDay(k) as Date, evs })) : days.map((d) => ({ d, evs: onDay(list, d).map((p) => p.o) }));

  if (!shownDays.length && !calls.length && !done.length)
    return pending ? null : (
      <div className="page-body cl-body is-empty">
        <Empty title={search.review === 'shared' && !words && !has.length ? 'Nothing shared with you' : 'Nothing found'} icon="calendar" />
      </div>
    );

  return (
    <div className="page-body cl-body" tabIndex={0} role="region" aria-label="Calendar list">
      {calls.length > 0 && (
        <div className="cl-pin">
          {calls.map((c) => (
            <LiveCallRow key={c.id} call={c} now={now} />
          ))}
        </div>
      )}
      {shownDays.map(({ d, evs }) => (
        <section key={d.getTime()} className={d.getTime() === today.getTime() ? 'cl-d is-today' : 'cl-d'}>
          <button type="button" className="cl-date" title="Add event" aria-label={`Add an event on ${dl(d)}`} onClick={() => onAdd({ start: dayStart(d, now, today) })}>
            {found ? (
              md(d)
            ) : (
              <>
                {DOW[d.getDay()]}
                <b>{d.getDate()}</b>
              </>
            )}
          </button>
          <div>
            {evs.map((o) => (
              <EventRow key={o.occurrence_id} o={o} now={now} at={at} look={look} />
            ))}
            {!evs.length && (
              <button type="button" className="cl-none" onClick={() => onAdd({ start: dayStart(d, now, today) })}>
                Nothing scheduled
              </button>
            )}
          </div>
        </section>
      ))}
      {done.length > 0 && (
        <ListSec name={REVIEW_WORDS[search.review ?? 'live']} count={done.length} open={!folded.has('past')} onToggle={() => fold('past')}>
          {pastDays.map(([key, ms]) => (
            <div key={key}>
              <DayHead d={parseDay(key) as Date} today={today} open={!folded.has(`past:${key}`)} onToggle={() => fold(`past:${key}`)} />
              {!folded.has(`past:${key}`) && ms.map((m) => <PastRow key={m.id} m={m} at={at} />)}
            </div>
          ))}
        </ListSec>
      )}
    </div>
  );
}

function callOf(o: CalendarOccurrence): string | null {
  const way = joinOf(o);
  return way && 'call' in way ? way.call : null;
}

function groupBy<T>(xs: readonly T[], key: (x: T) => string): [string, T[]][] {
  const m = new Map<string, T[]>();
  for (const x of xs) m.set(key(x), [...(m.get(key(x)) ?? []), x]);
  return [...m];
}

function ListSec({ name, count, open, onToggle, children }: { name: string; count: number; open: boolean; onToggle: () => void; children: ReactNode }) {
  return (
    <section className={open ? 'cl-sec' : 'cl-sec is-folded'}>
      <header className="cl-sec-head">
        <h2 className="sec-name">
          <FoldButton name={name} count={count} open={open} onToggle={onToggle} />
        </h2>
      </header>
      {open && children}
    </section>
  );
}

/** A day of past meetings: its name ("Today", "Wed, Nov 18") folds it, the date beside a near one. */
function DayHead({ d, today, open, onToggle }: { d: Date; today: Date; open: boolean; onToggle: () => void }) {
  const name = dayName(d, today);
  return (
    <div className="cl-day">
      <h3 className="sec-name is-2"><FoldButton name={name} open={open} onToggle={onToggle} /></h3>
      {name !== dl(d) && <span className="stage-n">{dl(d)}</span>}
    </div>
  );
}

function EventRow({ o, now, at, look }: { o: Shown; now: Date; at: At; look: Look }) {
  const live = isLive(o, now);
  const s = new Date(o.start);
  const way = joinOf(o);
  const who = look.multi ? o.on.map(look.nameOf).join(', ') : '';
  const cls = ['cl-ev', live && 'is-live', !live && isPast(o, now) && 'is-past'];
  return (
    <div className={cls.filter(Boolean).join(' ')} title={tipOf(o, look)} style={{ '--acc': look.multi ? accent(o.on, look.color) : undefined } as CSSProperties}>
      {live ? <LiveMark /> : <i className={markOf(o) === 'd' ? 'cal-pip is-ring' : 'cal-pip'} />}
      <time dateTime={o.start}>
        {o.all_day ? 'All day' : clock(minutes(s))}
        {!o.all_day && o.end && !isInstant(o) && <span className="cl-until">{` to ${clock(minutes(new Date(o.end)))}`}</span>}
      </time>
      <Link to="/calendar" search={at({ panel: `event:${o.occurrence_id}` })} className="cl-name" data-target={`event:${o.occurrence_id}`}>
        {o.title}
      </Link>
      {live && way ? (
        <Button className="btn-sm cl-join" onClick={(e) => joinNow(o, e)}>
          Join
        </Button>
      ) : who ? (
        <span className="cl-on">{who}</span>
      ) : (
        <Who refs={refsOf(o.attendees)} />
      )}
    </div>
  );
}

/** An unbooked call that is on (no event): "Call with Maya". */
function LiveCallRow({ call, now }: { call: Call; now: Date }) {
  const s = new Date(call.started_at);
  const others = call.participants.filter((p) => p.in_call).map((p) => p.actor);
  return (
    <div className="row cl-row is-live" title={call.title}>
      <span className="er-time">{clock(minutes(s))}</span>
      <span className="cl-mark">
        <LiveMark />
      </span>
      <Link to="/call/$room" params={{ room: call.id }} className="row-title" data-target={`call:${call.id}`}>
        {call.title || 'Call'}
      </Link>
      <span className="row-pills" />
      <span className="cl-kept" />
      <span className="row-age cl-len">{minIn(s, now)}</span>
      <span className="er-who">
        <Who refs={others} />
      </span>
      <span className="cl-act">
        <Button className="btn-sm cl-join" onClick={() => press('calls.join', { id: call.id })}>
          Join
        </Button>
      </span>
    </div>
  );
}

/** A meeting that is over. One that waits on you (Pending: share or dismiss it, in its panel) has the Flow mark. */
function PastRow({ m, at }: { m: Meeting; at: At }) {
  const s = new Date(m.started ?? m.created ?? 0);
  const summary = hasSummary(m.outcome?.summary);
  const tasks = m.outcome?.tasks?.length ?? 0;
  const who = (m.participants ?? []).map((p) => p.person_id ?? p.email ?? p.name ?? '').filter(Boolean);
  return (
    <div className={m.review_state === 'pending' ? 'row cl-row is-past is-unread' : 'row cl-row is-past'} title={m.title}>
      <span className="er-time">{clock(minutes(s))}</span>
      <span className="cl-mark">
        <Icon name="call" />
      </span>
      <Link to="/calendar" search={at({ view: 'list', panel: `meeting:${m.id}` })} className="row-title" data-target={`meeting:${m.id}`}>
        {m.title}
      </Link>
      <span className="row-pills" />
      <span className="cl-kept">
        <span>{summary && <Icon name="file" label="Summary" />}</span>
        <span>{m.media_url && <Icon name="play" label="Recording" />}</span>
        {tasks > 0 ? (
          <span className="cl-k" aria-label={`${tasks} tasks made`}>
            <Icon name="tasks" />
            <i>{tasks}</i>
          </span>
        ) : (
          <span />
        )}
      </span>
      <span className="row-age cl-len">{m.duration_ms ? lengthWords(m.duration_ms / 60_000) : ''}</span>
      <span className="er-who">
        <Who refs={who} />
      </span>
      <span className="cl-act">{m.review_state === 'pending' && <FlowMark />}</span>
    </div>
  );
}
