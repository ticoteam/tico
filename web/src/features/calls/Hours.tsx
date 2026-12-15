// Working hours: the pickers the booking rules share with Working hours & shifts, and that dialog itself.
import { useQuery } from '@tanstack/react-query';
import { useState, type CSSProperties } from 'react';
import { Button } from '@/kit/Button';
import { Checkbox } from '@/kit/Checkbox';
import { Combobox } from '@/kit/Combobox';
import { Dialog } from '@/kit/Dialog';
import { Search } from '@/kit/Field';
import { Icon } from '@/kit/Icon';
import { Select } from '@/kit/Select';
import { SkeletonRows } from '@/kit/Skeleton';
import { ReadFault } from '@/pagekinds';
import { clock, daysWords, DOW, WEEKDAYS, zoneWords } from './model';
import { press, useMe } from './parts';
import { calendarsQuery } from './queries';
import type { CalendarView } from '@/api/schema';

const WEEK = [1, 2, 3, 4, 5, 6, 0] as const;
const minsOf = (hm: string) => Number(hm.slice(0, 2)) * 60 + Number(hm.slice(3, 5));
const HALVES = Array.from({ length: 48 }, (_, i) => `${String(Math.floor(i / 2)).padStart(2, '0')}:${i % 2 ? '30' : '00'}`);
/** "09:00" as "9:00 AM", on the half hour, with the time it is now among them and only what `ok` allows. */
const timesWith = (now: string, ok: (hm: string) => boolean) => [...new Set([...HALVES, now])].filter((hm) => hm === now || ok(hm)).sort().map((hm) => ({ value: hm, label: clock(minsOf(hm)) }));

/** "9:00 AM to 5:00 PM": the end always after the start. */
export function TimeSpan({ name, starts, ends, disabled, onChange }: { name: string; starts: string; ends: string; disabled?: boolean; onChange: (next: { starts?: string; ends?: string }) => void }) {
  return (
    <span className="cal-span">
      <Select label={`${name} start`} labelHidden options={timesWith(starts, (t) => t < ends)} value={starts} disabled={disabled} onValueChange={(v) => v !== starts && onChange({ starts: v })} />
      to
      <Select label={`${name} end`} labelHidden options={timesWith(ends, (t) => t > starts)} value={ends} disabled={disabled} onValueChange={(v) => v !== ends && onChange({ ends: v })} />
    </span>
  );
}

/** Monday to Sunday, each on or off; the last one on stays. */
export function DayPick({ name, value, disabled, onChange }: { name: string; value: readonly string[]; disabled?: boolean; onChange: (days: string[]) => void }) {
  return (
    <span className="cal-days" role="group" aria-label={name}>
      {WEEK.map((i) => {
        const d = WEEKDAYS[i] as string;
        const on = value.includes(d);
        return (
          <button
            key={d}
            type="button"
            aria-pressed={on}
            aria-label={DOW[i]}
            disabled={disabled || (on && value.length === 1)}
            onClick={() => onChange(WEEK.map((x) => WEEKDAYS[x] as string).filter((x) => (x === d ? !on : value.includes(x))))}
          >
            {(DOW[i] as string).slice(0, 2)}
          </button>
        );
      })}
    </span>
  );
}

const zones = (now: string) => {
  const all = typeof Intl.supportedValuesOf === 'function' ? Intl.supportedValuesOf('timeZone') : [];
  return [...new Set([...all, 'UTC', now])].filter(Boolean).map((z) => ({ value: z, label: z.replace(/_/g, ' ') }));
};
export function ZonePick({ name, value, disabled, onChange }: { name: string; value: string; disabled?: boolean; onChange: (zone: string) => void }) {
  return <Combobox label={name} labelHidden items={zones(value)} value={value} disabled={disabled} onValueChange={(z) => z && z !== value && onChange(z)} />;
}

const FROM = 6 * 60;
const SPAN = 16 * 60;
/** Where the hours fall between 6 AM and 10 PM. */
export function HoursBar({ starts, ends, color }: { starts: string; ends: string; color: string }) {
  const at = (hm: string) => Math.max(0, Math.min(100, ((minsOf(hm) - FROM) / SPAN) * 100));
  return (
    <span className="cal-track" aria-hidden="true">
      <i style={{ '--acc': color, left: `${at(starts)}%`, width: `${at(ends) - at(starts)}%` } as CSSProperties} />
    </span>
  );
}

/** Everyone's working hours. Your own are yours to change; the owner and admins change anyone's. */
export function HoursDialog({
  open,
  onOpenChange,
  color,
  shade,
  onShade,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  color: (id: string) => string;
  shade: boolean;
  onShade: (on: boolean) => void;
}) {
  return (
    <Dialog
      open={open}
      onOpenChange={onOpenChange}
      title="Working hours & shifts"
      className="cal-hours"
      actions={
        <>
          <span className="grow">
            <Checkbox label="Shade time off shift on the calendar" checked={shade} onCheckedChange={onShade} />
          </span>
          <Button variant="primary" onClick={() => onOpenChange(false)}>
            Done
          </Button>
        </>
      }
    >
      {open && <People color={color} />}
    </Dialog>
  );
}

const MANY = 8;
function People({ color }: { color: (id: string) => string }) {
  const [q, setQ] = useState('');
  const me = useMe();
  const read = useQuery(calendarsQuery);
  if (read.isError) return <ReadFault what="Working hours" reads={[read]} />;
  if (read.isPending) return <SkeletonRows />;
  const people = read.data.calendars.filter((c) => c.type === 'human').sort((a, b) => Number(b.ref === me) - Number(a.ref === me) || a.name.localeCompare(b.name));
  const found = people.filter((p) => p.name.toLowerCase().includes(q.trim().toLowerCase()));
  return (
    <>
      {people.length > MANY && <Search label="Find someone" placeholder="Find someone" value={q} onValueChange={setQ} wide />}
      <div className="cal-hrs">
        {found.map((p) => (
          <Person key={p.ref} p={p} color={color(p.ref)} />
        ))}
        {!found.length && <p className="cal-zero">No one by that name</p>}
      </div>
    </>
  );
}

/** A person's row: their hours; the name opens their days and time zone. */
function Person({ p, color }: { p: CalendarView; color: string }) {
  const [more, setMore] = useState(false);
  const starts = p.work_starts ?? '09:00';
  const ends = p.work_ends ?? '17:00';
  const days = (p.work_days ?? '').split(',').filter(Boolean);
  const zone = p.time_zone ?? 'UTC';
  const locked = !p.can_set_hours;
  const save = (change: { starts?: string; ends?: string; days?: string[]; zone?: string }) => void press('calls.setHours', { person: p.ref, ...change });
  return (
    <section className="cal-hr" aria-label={p.name}>
      <button type="button" className="cal-hr-who" aria-expanded={more} onClick={() => setMore(!more)}>
        <Icon name="chevron" />
        <span>
          <b>{p.name}</b>
          <small>
            {daysWords(days)} {zoneWords(zone)}
          </small>
        </span>
      </button>
      <HoursBar starts={starts} ends={ends} color={color} />
      <TimeSpan name={p.name} starts={starts} ends={ends} disabled={locked} onChange={save} />
      {more && (
        <div className="cal-hr-more">
          <DayPick name={`${p.name}, days`} value={days} disabled={locked} onChange={(next) => save({ days: next })} />
          <ZonePick name={`${p.name}, time zone`} value={zone} disabled={locked} onChange={(next) => save({ zone: next })} />
        </div>
      )}
    </section>
  );
}
