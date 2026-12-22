import { useQuery } from '@tanstack/react-query';
import { useState, type CSSProperties } from 'react';
import { Button } from '@/kit/Button';
import { Search } from '@/kit/Field';
import { Icon } from '@/kit/Icon';
import { Popover } from '@/kit/Popover';
import { isComposing } from '@/lib/keyboard';
import { HAS, hasOf, REVIEWS, toggled, TYPES, type CalendarSearch, type EventType } from './model';
import { meetingsQuery } from './queries';
import type { Cal, Look, Roster } from './who';

const TYPE_WORDS: Record<EventType, string> = { meeting: 'Meetings', booking: 'Bookings', due: 'Due', run: 'Agent runs' };
const HAS_WORDS: Record<(typeof HAS)[number], string> = { summary: 'Has summary', recording: 'Has recording', tasks: 'Has tasks' };
const REVIEW_WORDS: Record<(typeof REVIEWS)[number], string> = { pending: 'Pending', dismissed: 'Dismissed', shared: 'Shared with me' };
const GROUPS: [Cal['kind'], string][] = [
  ['person', 'People'],
  ['bot', 'Agents'],
  ['link', 'Booking links'],
  ['other', 'Other calendars'],
];
/** How many teams get a button of their own; the rest are found by their name. */
const TEAMS = 3;

export interface CalendarFilterProps {
  roster: Roster;
  look: Look;
  onShow: (ids: string[]) => void;
  search: CalendarSearch;
  /** Changes the address: the event types, and List's meetings. */
  onSearch: (patch: CalendarSearch) => void;
}

/** Whose calendars show, and what on them. The button counts what is set, so a filtered calendar never looks whole. */
export function CalendarFilter({ roster, look, onShow, search, onSearch }: CalendarFilterProps) {
  const [open, setOpen] = useState(false);
  const off = search.off?.split(',') ?? [];
  const list = search.view === 'list';
  const own = look.ids.length === 1 && look.ids[0] === roster.me;
  const count = (own ? 0 : look.ids.length) + off.length + (list ? hasOf(search.has).length + (search.review ? 1 : 0) : 0);
  return (
    <Popover
      className="pop cal-filter"
      label="Filter calendars"
      open={open}
      onOpenChange={setOpen}
      align="end"
      trigger={
        <button type="button" className={count ? 'cal-fbtn is-set' : 'cal-fbtn'} aria-label={count ? `Filter calendars, ${count} active` : 'Filter calendars'} title="Filter calendars">
          <Icon name="filter" />
          <span className="cal-fl">Filter</span>
          {count > 0 && <i>{count}</i>}
        </button>
      }
    >
      <Picks roster={roster} look={look} onShow={onShow} />
      <div className="cal-types" role="group" aria-label="Event types">
        {TYPES.map((t) => (
          <Type key={t} label={TYPE_WORDS[t]} on={!off.includes(t)} onToggle={() => onSearch({ off: toggled(TYPES, search.off, t) })} />
        ))}
      </div>
      {list && <Past search={search} onSearch={onSearch} />}
    </Popover>
  );
}

function Picks({ roster, look, onShow }: Pick<CalendarFilterProps, 'roster' | 'look' | 'onShow'>) {
  const [q, setQ] = useState('');
  const words = q.trim().toLowerCase();
  const found = roster.cals.filter((c) => `${c.name} ${c.note}`.toLowerCase().includes(words));
  const on = new Set(look.ids);
  const toggle = (id: string) => onShow(on.has(id) ? look.ids.filter((x) => x !== id) : [...look.ids, id]);
  const idsOf = (...kinds: Cal['kind'][]) => roster.cals.filter((c) => kinds.includes(c.kind)).map((c) => c.id);
  const teams = [...roster.teams].sort((a, b) => b.ids.length - a.ids.length).slice(0, TEAMS);
  const presets = [
    { name: 'My calendar', ids: roster.me ? [roster.me] : [] },
    ...teams.map((t) => ({ ...t, key: `team:${t.name}` })),
    { name: 'Agents', ids: idsOf('bot') },
    { name: 'Everyone', ids: idsOf('person', 'bot') },
  ].filter((p) => p.ids.length);
  const groups = GROUPS.map(([kind, name]) => ({ name, cals: found.filter((c) => c.kind === kind) })).filter((g) => g.cals.length);
  const first = words ? groups[0]?.cals[0]?.id : undefined;
  return (
    <>
      {/* Enter takes the first match, so a name and Enter is all it takes. */}
      <div
        onKeyDown={(e) => {
          if (e.key !== 'Enter' || isComposing(e) || !first || !(e.target instanceof HTMLInputElement)) return;
          e.preventDefault();
          toggle(first);
          e.target.select();
        }}
      >
        <Search label="Find a calendar" placeholder="Find a calendar" value={q} onValueChange={setQ} wide autoFocus />
      </div>
      {!words && (
        <div className="cal-pre">
          {presets.map((p) => (
            <button key={'key' in p ? p.key : p.name} type="button" aria-pressed={p.ids.length === on.size && p.ids.every((i) => on.has(i))} onClick={() => onShow(p.ids)}>
              {p.name}
            </button>
          ))}
        </div>
      )}
      <div className="cal-picks">
        {groups.map((g) => (
          <section key={g.name}>
            <h3 className="cal-grp">{g.name}</h3>
            {g.cals.map((c) => (
              <div key={c.id} className={c.id === first ? 'cal-pick is-cur' : 'cal-pick'}>
                <button type="button" role="checkbox" aria-checked={on.has(c.id)} style={{ '--acc': look.color(c.id) } as CSSProperties} onClick={() => toggle(c.id)}>
                  <span className="cal-box">
                    <Icon name="check" />
                  </span>
                  <span className="cal-who">{c.name}</span>
                  {c.note && <em>{c.note}</em>}
                </button>
                <button type="button" className="cal-only" aria-label={`Show only ${c.name}`} onClick={() => onShow([c.id])}>
                  Only
                </button>
              </div>
            ))}
          </section>
        ))}
        {!groups.length && <p className="cal-zero">No one by that name</p>}
      </div>
    </>
  );
}

const Type = ({ label, on, onToggle }: { label: string; on: boolean; onToggle: () => void }) => (
  <button type="button" role="checkbox" aria-checked={on} onClick={onToggle}>
    {on && <Icon name="check" />}
    {label}
  </button>
);

/** List's past meetings: those that wait on you, were put away or shared, and what they kept. */
function Past({ search, onSearch }: Pick<CalendarFilterProps, 'search' | 'onSearch'>) {
  const pending = useQuery(meetingsQuery('pending')).data?.count;
  const has = hasOf(search.has);
  return (
    <>
      <h3 className="cal-grp">Past meetings</h3>
      <div className="cal-types is-past" role="group" aria-label="Past meetings">
        {REVIEWS.map((r) => (
          <Type
            key={r}
            label={r === 'pending' && pending ? `${REVIEW_WORDS[r]} ${pending}` : REVIEW_WORDS[r]}
            on={search.review === r}
            onToggle={() => onSearch({ review: search.review === r ? undefined : r })}
          />
        ))}
        {HAS.map((h) => (
          <Type key={h} label={HAS_WORDS[h]} on={has.includes(h)} onToggle={() => onSearch({ has: toggled(HAS, search.has, h) })} />
        ))}
      </div>
    </>
  );
}

/** No calendar is on: say so, with the way back. */
export const NoCalendars = ({ onMine }: { onMine: () => void }) => (
  <div className="cal-none" role="status">
    <span>No calendars selected.</span>
    <Button className="btn-sm" onClick={onMine}>
      My calendar
    </Button>
  </div>
);
