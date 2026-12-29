import { useQuery } from '@tanstack/react-query';
import { Link, useNavigate, useSearch } from '@tanstack/react-router';
import { useEffect, useEffectEvent, useRef, useState } from 'react';
import { useIdentities } from '@/data';
import { Button } from '@/kit/Button';
import { Icon } from '@/kit/Icon';
import { IconButton } from '@/kit/IconButton';
import { MenuItem, MenuRule } from '@/kit/Menu';
import { useCards } from '@/kit/Popover';
import { Segmented } from '@/kit/Segmented';
import { hasOpenModal, isComposing, OPEN_DIALOG_SELECTOR } from '@/lib/keyboard';
import { Calendar } from '@/pagekinds';
import { usePref } from '@/prefs';
import { CalendarFilter, NoCalendars } from './CalendarFilter';
import { CalendarFind, matches, useFound } from './CalendarFind';
import { EventDialog } from './EventDialog';
import { EventPanel, MeetingPanel } from './EventPanel';
import { HoursDialog } from './Hours';
import { ListView } from './ListView';
import { MeetingMenu } from './MeetingMenu';
import {
  calendarFeeds,
  calendarSearch,
  dayKey,
  daysShown,
  hasOf,
  offOf,
  panelOf,
  parseDay,
  rangeOf,
  rangeWords,
  step,
  typeOf,
  type At,
  type CalendarSearch,
  type CalView,
  type WorkWeek,
} from './model';
import { MonthGrid } from './MonthGrid';
import { useNow } from './parts';
import { calendarsQuery, liveCallsQuery, meetingsQuery } from './queries';
import { RulesPanel } from './RulesPanel';
import { ShareLinks } from './ShareLinks';
import { StartCall } from './StartCall';
import { dayStart, minuteFor, MORNING, TimeGrid, type Slot } from './TimeGrid';
import { colorsOf, shownOf, useFeed, useRoster, whoOf, type Look, type Shown } from './who';
import './threadCall.css';
import './calls.css';

// 3 days (s977) is planned, not drawn: its address still works, the switch leaves it out.
const VIEW_WORDS: { value: CalView; label: string }[] = [
  { value: 'day', label: 'Day' },
  { value: 'week', label: 'Week' },
  { value: 'month', label: 'Month' },
  { value: 'list', label: 'List' },
];
const UNIT: Record<CalView, string> = { day: 'day', '3day': '3 days', week: 'week', month: 'month', list: 'week' };
const KEYS: Record<string, CalView> = { d: 'day', w: 'week', m: 'month', l: 'list' };
/** Under this the views and Share are in the ⋯ (calls.css hides them in the bar at the same width). */
const NARROW = 780;

/** Calendar: Day, Week, Month and List of any people's and agents' calendars, your own to begin with. One bar: where you
    are, then finding, filtering, the views, sharing, adding and calling. */
export function CalendarPage() {
  const search = calendarSearch(useSearch({ strict: false }) as Record<string, unknown>);
  const navigate = useNavigate();
  const now = useNow(30_000);
  const today = parseDay(dayKey(now)) as Date;
  const cards = useCards();
  const [weekends, setWeekends] = usePref('calendar.weekends.v1', true);
  const [shade, setShade] = usePref('calendar.shade.v1', false);
  const view = search.view ?? 'week';
  const list = view === 'list';
  const day = parseDay(search.date) ?? today;
  const range = rangeOf(view, day);
  const days = daysShown(view, range.days, weekends);
  const feeds = calendarFeeds(search);

  const roster = useRoster();
  const known = !!useIdentities() || search.who === 'none';
  const shown = shownOf(search.who, roster);
  const ids = shown ?? (roster.me ? [roster.me] : []);
  const feed = useFeed(range, shown, roster, feeds.range);
  const weeks = useWeeks(shade);
  const color = colorsOf(ids, roster);
  const nameOf = (id: string) => roster.byId.get(id)?.name ?? id;
  const off = offOf(search.off);
  const kept = (o: Shown) => {
    const t = typeOf(o);
    return !t || !off.includes(t);
  };
  const events = feed.events.filter(kept);

  // The words are the page's until List settles them in its address, so every letter shows at once.
  const q = search.q ?? '';
  const [words, setWords] = useState(q);
  const [settled, setSettled] = useState(q);
  // What this page last put in the address: its arrival is not news, and more may have been typed since.
  const [sent, setSent] = useState<string | null>(null);
  if (q !== settled) {
    setSettled(q);
    setSent(null);
    if (q !== sent) setWords(q);
  }
  const at: At = (patch, drop) => {
    const next = { ...search, ...patch };
    if (drop) delete next[drop];
    return next;
  };
  const go = (patch: CalendarSearch, replace = false) => {
    if ('q' in patch && (patch.q ?? '') !== q) setSent(patch.q ?? '');
    void navigate({ to: '/calendar', search: at(patch), replace });
  };
  const settle = useEffectEvent(() => {
    if (list && words.trim() !== q) go({ q: words.trim() || undefined }, true);
  });
  useEffect(() => {
    const t = setTimeout(() => settle(), 300);
    return () => clearTimeout(t);
  }, [words]);

  const looking = !!words.trim();
  const hit = (o: Shown) => matches(o, words, nameOf);
  const look: Look = {
    ids,
    multi: ids.length > 1,
    color,
    nameOf,
    week: shade
      ? (id) => {
          const link = roster.byId.get(id);
          const of = (link?.kind === 'link' ? (link.hosts ?? []) : [id]).map((x) => weeks.get(roster.canon(x)));
          return of.length && of.every((w) => !!w) ? of : null;
        }
      : undefined,
    // nothing on screen matches: what matches is elsewhere, so nothing here is dimmed for it
    hit: looking && !list && events.some(hit) ? hit : undefined,
  };
  // List asked for past meetings alone wants those and no events.
  const pastOnly = list && (!!search.review || hasOf(search.has).length > 0);
  const asked = useFound(words, look, roster, looking && !pastOnly);
  const found = { ...asked, events: asked.events.filter(kept) };

  const past = useQuery({ ...meetingsQuery(search.review ?? 'live', q), enabled: feeds.list });
  const live = useQuery({ ...liveCallsQuery, enabled: feeds.live });

  const [adding, setAdding] = useState<Partial<Slot> | null>(null);
  const [popup, setPopup] = useState<'share' | 'hours' | null>(null);
  const [calling, setCalling] = useState(false);
  const [finding, setFinding] = useState(false);
  const [goal, setGoal] = useState({ n: 0, m: MORNING });
  const [picked, setPicked] = useState<Shown | null>(null);
  const field = useRef<HTMLInputElement>(null);
  const [tools, narrow] = useNarrow(NARROW);

  const show = (v: CalView) => go({ view: v, q: v === 'list' ? words.trim() || undefined : undefined });
  const showCals = (next: readonly string[]) => go({ who: whoOf(next, roster) }, true);
  const toggle = (id: string) => showCals(ids.includes(id) ? ids.filter((x) => x !== id) : [...ids, id]);
  const add = (slot: Partial<Slot>) => setAdding({ ...slot, cal: slot.cal ?? (ids.length === 1 ? ids[0] : undefined) });
  const openRules = (slug?: string) => {
    setPopup(null);
    go({ panel: slug ? `rules:${slug}` : 'rules' });
  };
  const openFound = (o: Shown) => {
    const d = o.all_day ? (parseDay(o.start.slice(0, 10)) ?? today) : new Date(o.start);
    setWords('');
    setFinding(false);
    setPicked(o);
    if (d.getDay() % 6 === 0) setWeekends(true);
    setGoal({ n: goal.n + 1, m: minuteFor(o) });
    go({ date: dayKey(d), panel: `event:${o.occurrence_id}`, q: undefined });
  };
  const find = () => {
    setFinding(true);
    field.current?.focus();
  };
  // The narrow bar's field is not drawn until it is asked for, so it takes the cursor once it is.
  useEffect(() => {
    if (finding) field.current?.focus();
  }, [finding]);

  const onKey = useEffectEvent((e: KeyboardEvent) => {
    if (e.defaultPrevented || e.metaKey || e.ctrlKey || e.altKey || e.repeat || isComposing(e) || hasOpenModal(null, OPEN_DIALOG_SELECTOR)) return;
    if (e.target instanceof Element && e.target.closest('input, textarea, select, [contenteditable], [role="menu"], [role="dialog"], [role="listbox"]')) return;
    const v = KEYS[e.key];
    if (e.key === '/') find();
    else if (v) show(v);
    else return;
    e.preventDefault();
  });
  useEffect(() => {
    const key = (e: KeyboardEvent) => onKey(e);
    window.addEventListener('keydown', key);
    return () => window.removeEventListener('keydown', key);
  }, []);

  const open = panelOf(search.panel);
  const has = (o: Shown) => open?.kind === 'event' && o.ids.includes(open.id);
  const openEvent = open?.kind === 'event' ? (feed.events.find(has) ?? (picked && has(picked) ? picked : undefined) ?? asked.events.find(has)) : undefined;
  const close = () => void navigate({ to: '/calendar', search: at({}, 'panel') });
  const panel =
    open?.kind === 'event' ? (
      <EventPanel key={open.id} id={open.id} event={openEvent} pending={feed.pending || (feeds.found && asked.pending)} now={now} onClose={close} />
    ) : open?.kind === 'meeting' ? (
      <MeetingPanel key={open.id} id={open.id} onClose={close} />
    ) : open?.kind === 'rules' ? (
      <RulesPanel slug={open.id} roster={roster} look={look} onPick={(slug) => openRules(slug)} onShow={showCals} onClose={close} />
    ) : undefined;

  const views = { list: events, now, today, at, look, onAdd: add };
  const grid = (
    <>
      <Unread unread={feed.unread} reads={feeds.found ? asked.reads : feed.reads} past={list && !pastOnly ? past : null} />
      {view === 'month' ? (
        <MonthGrid {...views} days={days} month={day.getMonth()} counts={off.includes('run') ? NO_COUNTS : feed.counts} />
      ) : list ? (
        <ListView
          {...views}
          days={days}
          search={search}
          words={q}
          found={feeds.found ? found.events : null}
          past={past.data?.meetings ?? []}
          live={live.data?.calls ?? []}
          pending={feeds.found ? asked.pending : feed.pending || (feeds.live && live.isPending)}
        />
      ) : (
        <TimeGrid {...views} view={view} days={days} open={open?.kind === 'event' ? open.id : null} draft={adding?.start ? { start: adding.start, cal: adding.cal } : null} goal={goal} />
      )}
      {shown?.length === 0 && known && <NoCalendars onMine={() => go({ who: undefined }, true)} />}
    </>
  );

  // Only past meetings are asked for: the list waits on those. Else it waits on the calendars, and one that failed is
  // named over the rest; the page has failed when all of them did. The grids never wait: the days and hours are known, and
  // the events are drawn on them as they come, so another week keeps the grid and its place in the day.
  const reads = feeds.found ? asked.reads : feed.reads;
  const failed = pastOnly ? past.isError : reads.length > 0 && reads.every((r) => r.isError);
  const waits = pastOnly ? past.isPending : (list && feed.pending) || (shown?.length === 0 && !known);
  const steps = ([-1, 1] as const).map((dir) => {
    const name = `${dir < 0 ? 'Previous' : 'Next'} ${UNIT[view]}`;
    return (
      <Link key={dir} to="/calendar" search={at({ date: dayKey(step(view, day, dir)) })} className="ib" aria-label={name} title={name}>
        <Icon name="chevron" className={dir < 0 ? 'flip' : undefined} />
      </Link>
    );
  });

  return (
    <>
      <Calendar
        title="Calendar"
        path="/calendar"
        className={finding || (looking && narrow) ? 'cal-page is-finding' : 'cal-page'}
        after={
          <span className="cal-when">
            <button
              type="button"
              className="cal-range"
              title="Back to today"
              onClick={() => {
                setGoal({ n: goal.n + 1, m: MORNING });
                go({ date: undefined });
              }}
            >
              {rangeWords(view, day, weekends, cards)}
            </button>
            {steps}
          </span>
        }
        actions={
          <div className="cal-tools" data-phone ref={tools}>
            <IconButton icon="search" label="Search" className="cal-find-open" onClick={find} />
            <CalendarFind
              ref={field}
              words={words}
              onWords={setWords}
              events={events}
              found={found}
              now={now}
              roster={roster}
              look={look}
              onToggle={toggle}
              onEvent={openFound}
              onDone={() => setFinding(false)}
            />
            <CalendarFilter roster={roster} look={look} onShow={showCals} search={search} onSearch={(patch) => go(patch, true)} />
            <Segmented label="View" className="cal-seg" options={VIEW_WORDS} value={view} onValueChange={show} />
            <IconButton icon="shareOut" label="Share booking links" className="cal-share-open" onClick={() => setPopup('share')} />
            <IconButton icon="plus" label="Add event" onClick={() => add(range.from <= today && today < range.to ? {} : { start: dayStart(view === 'month' ? day : (days[0] ?? day), now, today) })} />
            <StartCall open={calling} onOpenChange={setCalling} />
          </div>
        }
        more={
          <MeetingMenu>
            {(narrow || cards) && (
              <>
                {VIEW_WORDS.map((v) => (
                  <MenuItem key={v.value} label={v.label} on={v.value === view} onSelect={() => show(v.value)} />
                ))}
                <MenuRule />
                <MenuItem label="Share booking links" icon="shareOut" onSelect={() => setPopup('share')} />
              </>
            )}
            <MenuItem label="Booking link rules" icon="rules" onSelect={() => openRules()} />
            <MenuItem label="Working hours & shifts" icon="clock" onSelect={() => setPopup('hours')} />
            <MenuItem label="Show weekends" icon="calendar" on={weekends} onSelect={() => setWeekends(!weekends)} />
            <MenuRule />
          </MeetingMenu>
        }
        state={failed ? 'fault' : waits ? 'loading' : undefined}
        reads={pastOnly ? [past] : reads}
        grid={grid}
        panel={panel}
      />
      <EventDialog open={!!adding} onOpenChange={(o) => !o && setAdding(null)} start={adding?.start} on={adding?.cal} />
      <ShareLinks open={popup === 'share'} onOpenChange={(o) => setPopup(o ? 'share' : null)} onRules={openRules} />
      <HoursDialog open={popup === 'hours'} onOpenChange={(o) => setPopup(o ? 'hours' : null)} color={color} shade={shade} onShade={setShade} />
    </>
  );
}

const NO_COUNTS: ReadonlyMap<string, number> = new Map();

/** Everyone's working week, while time off shift is shaded. */
function useWeeks(on: boolean): ReadonlyMap<string, WorkWeek> {
  const rows = useQuery({ ...calendarsQuery, enabled: on }).data?.calendars ?? [];
  return new Map(
    rows.flatMap((c) =>
      c.type === 'human' && c.work_starts && c.work_ends ? [[c.ref, { days: (c.work_days ?? '').split(','), starts: c.work_starts, ends: c.work_ends, zone: c.time_zone ?? 'UTC' }] as const] : [],
    ),
  );
}

/** Some calendars, or the meetings behind them, could not be read while others could: an empty day there is not a free one. */
function Unread({ unread, reads, past }: Pick<ReturnType<typeof useFeed>, 'unread' | 'reads'> & { past: { isError: boolean; refetch: () => unknown } | null }) {
  const bad = reads.filter((r) => r.isError);
  if (bad.length && bad.length === reads.length) return null;
  const lost = past?.isError ? past : null;
  if (!unread.length && !bad.length && !lost) return null;
  const again = [...bad, ...(lost ? [lost] : [])];
  return (
    <p className="cal-note" role="status">
      {unread.length ? `${unread.length === 1 ? 'Calendar' : 'Calendars'} didn't load: ${unread.join(', ')}` : bad.length ? "Some calendars didn't load" : "Past meetings didn't load"}
      {again.length > 0 && (
        <Button variant="quiet" className="btn-sm" onClick={() => again.forEach((r) => void r.refetch())}>
          Try again
        </Button>
      )}
    </p>
  );
}

/** Whether the page the bar is in is under `px` wide: the ⋯ is drawn outside it, where its container's width is not known. */
function useNarrow(px: number) {
  const bar = useRef<HTMLDivElement>(null);
  const [narrow, setNarrow] = useState(false);
  useEffect(() => {
    const page = bar.current?.closest<HTMLElement>('.pk');
    if (!page || typeof ResizeObserver === 'undefined') return;
    const watch = new ResizeObserver(([e]) => e && setNarrow(e.contentRect.width <= px));
    watch.observe(page);
    return () => watch.disconnect();
  }, [px]);
  return [bar, narrow] as const;
}
