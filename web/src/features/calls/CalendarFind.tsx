import { useQueries, useQuery } from '@tanstack/react-query';
import { useEffect, useRef, useState, type CSSProperties, type ReactNode, type Ref } from 'react';
import { Button } from '@/kit/Button';
import { Search } from '@/kit/Field';
import { isComposing } from '@/lib/keyboard';
import { linkHas, linkWords, useCopied } from './links';
import { clock, dl, isPast, minutes, parseDay } from './model';
import { findEventsQuery, linksQuery, WHO_AT_ONCE } from './queries';
import { merge, type Cal, type Feed, type Look, type Roster, type Shown } from './who';

const MOST = 6;

/** Words the calendar answers to: an event's title, whose it is, and who is in it. */
export function matches(o: Shown, words: string, nameOf: (id: string) => string): boolean {
  const who = o.attendees.map((a) => {
    const x = (a ?? {}) as { ref?: unknown; email?: unknown; name?: unknown };
    return [typeof x.name === 'string' ? x.name : '', typeof x.ref === 'string' ? nameOf(x.ref) : '', typeof x.email === 'string' ? x.email : ''].join(' ');
  });
  return [o.title, ...o.on.map(nameOf), ...who].join(' ').toLowerCase().includes(words.trim().toLowerCase());
}

/** Events to come, soonest first, then those that were, latest first; a repeating one once. */
export function best(events: readonly Shown[], now: Date): Shown[] {
  const seen = new Set<string>();
  const at = (o: Shown) => new Date(o.start).getTime();
  return [...events]
    .sort((a, b) => Number(isPast(a, now)) - Number(isPast(b, now)) || (isPast(a, now) ? at(b) - at(a) : at(a) - at(b)))
    .filter((o) => {
      const key = o.recurring ? `${o.title}|${o.on.join()}` : o.occurrence_id;
      return !seen.has(key) && !!seen.add(key);
    })
    .slice(0, MOST);
}

export interface Found {
  events: Shown[];
  pending: boolean;
  /** They are still the answer to the words before. */
  stale: boolean;
  reads: Feed['reads'];
}

/** The server's matches for some words on the calendars shown, a moment after the last key. */
export function useFound(words: string, look: Look, roster: Roster, on: boolean): Found {
  const [q, setQ] = useState(words);
  useEffect(() => {
    const t = setTimeout(() => setQ(words), 200);
    return () => clearTimeout(t);
  }, [words]);
  const ids = look.ids.filter((id) => !id.startsWith('link:'));
  const own = ids.length === 1 && ids[0] === roster.me;
  const blocks = own ? [undefined] : Array.from({ length: Math.ceil(ids.length / WHO_AT_ONCE) }, (_, i) => ids.slice(i * WHO_AT_ONCE, (i + 1) * WHO_AT_ONCE).join(','));
  const reads = useQueries({ queries: blocks.map((who) => ({ ...findEventsQuery(q.trim(), who), enabled: on && !!q.trim() })) });
  const lists = q.trim() ? reads.map((r) => r.data?.occurrences ?? []) : [];
  return {
    events: own ? lists.flat().map((o) => ({ ...o, on: ids, ids: [o.occurrence_id] })) : merge(lists, ids, roster),
    pending: on && (reads.some((r) => r.isPending) || q !== words),
    stale: q !== words || reads.some((r) => r.isPlaceholderData),
    reads,
  };
}

type Hit = { key: string; group: string; go: () => void; row: ReactNode };

/** The head's search: people and bots to show, links to copy, events to go to, live as it is typed. Arrows and Enter
    work from the field. */
export function CalendarFind({
  words,
  onWords,
  events,
  found,
  now,
  roster,
  look,
  onToggle,
  onEvent,
  onDone,
  ref,
}: {
  words: string;
  onWords: (words: string) => void;
  /** What is on screen. */
  events: readonly Shown[];
  found: Found;
  now: Date;
  roster: Roster;
  look: Look;
  onToggle: (id: string) => void;
  onEvent: (o: Shown) => void;
  /** Left with nothing typed. */
  onDone: () => void;
  ref?: Ref<HTMLInputElement>;
}) {
  const box = useRef<HTMLDivElement>(null);
  const [open, setOpen] = useState(false);
  const [cur, setCur] = useState(0);
  const [copied, copy] = useCopied();
  const links = useQuery(linksQuery).data?.links ?? [];
  const q = words.trim().toLowerCase();
  const showing = open && !!q;

  useEffect(() => {
    if (!open) return;
    const away = (e: globalThis.PointerEvent) => {
      if (!box.current?.contains(e.target as Node)) setOpen(false);
    };
    document.addEventListener('pointerdown', away, true);
    return () => document.removeEventListener('pointerdown', away, true);
  }, [open]);

  const pip = (id: string | undefined) => <i className="cal-pip" style={{ '--acc': id ? look.color(id) : undefined } as CSSProperties} />;
  const cals: Cal[] = q ? roster.cals.filter((c) => c.kind !== 'link' && `${c.name} ${c.note}`.toLowerCase().includes(q)).slice(0, MOST) : [];
  const near = q ? events.filter((o) => matches(o, q, look.nameOf)) : [];
  const known = new Set(near.flatMap((o) => o.ids));
  const far = found.stale ? [] : found.events.filter((o) => !o.ids.some((i) => known.has(i)));
  const lost = found.reads.filter((r) => r.isError);
  const hits: Hit[] = q
    ? [
        ...cals.map((c) => ({
          key: c.id,
          group: 'People and agents',
          go: () => onToggle(c.id),
          row: (
            <>
              {pip(c.id)}
              <span className="cal-res-t">{c.name}</span>
              <em>{look.ids.includes(c.id) ? 'Showing' : 'Show calendar'}</em>
            </>
          ),
        })),
        ...links
          .filter((l) => l.url && linkHas(l, q))
          .slice(0, MOST)
          .map((l) => ({
            key: `link:${l.id}`,
            group: 'Booking links',
            go: () => void copy(l.id, l.url ?? ''),
            row: (
              <>
                <span className="cal-res-t">
                  {l.title}
                  <small>{linkWords(l)}</small>
                </span>
                <em>{copied === l.id ? 'Copied!' : 'Copy link'}</em>
              </>
            ),
          })),
        ...best([...near, ...far], now).map((o) => {
          const s = o.all_day ? (parseDay(o.start.slice(0, 10)) ?? new Date(o.start)) : new Date(o.start);
          return {
            key: o.occurrence_id,
            group: 'Events',
            go: () => {
              setOpen(false);
              onEvent(o);
            },
            row: (
              <>
                {pip(o.on[0])}
                <span className="cal-res-t">
                  {o.title}
                  <small>{[`${dl(s)}${o.all_day ? '' : `, ${clock(minutes(s))}`}`, o.on.map(look.nameOf).join(', ')].filter(Boolean).join(' · ')}</small>
                </span>
              </>
            ),
          };
        }),
      ]
    : [];
  const at = Math.min(cur, hits.length - 1);

  return (
    <div
      ref={box}
      className="cal-find"
      onKeyDown={(e) => {
        if (isComposing(e) || !(e.target instanceof HTMLInputElement)) return;
        if (e.key === 'Escape') {
          // the first clears the words (the kit's Search), the next leaves the field
          setOpen(false);
          if (!words) e.target.blur();
        } else if ((e.key === 'ArrowDown' || e.key === 'ArrowUp') && showing && hits.length) {
          e.preventDefault();
          setCur((at + (e.key === 'ArrowDown' ? 1 : -1) + hits.length) % hits.length);
        } else if (e.key === 'Enter' && showing) {
          e.preventDefault();
          hits[at]?.go();
        }
      }}
      onFocus={() => setOpen(true)}
      onBlur={(e) => {
        if (box.current?.contains(e.relatedTarget)) return;
        setOpen(false);
        if (!words) onDone();
      }}
    >
      <Search
        ref={ref}
        label="Search events, people, agents or booking links"
        placeholder="Search"
        value={words}
        onValueChange={(w) => {
          setCur(0);
          setOpen(true);
          onWords(w);
        }}
      />
      <kbd aria-hidden="true">/</kbd>
      {showing && (
        <div className="cal-results" role="group" aria-label="Search results">
          {hits.map((h, i) => (
            <div key={h.key}>
              {h.group !== hits[i - 1]?.group && <h3 className="cal-grp">{h.group}</h3>}
              <button
                type="button"
                className={i === at ? 'cal-res is-cur' : 'cal-res'}
                ref={i === at ? (el) => el?.scrollIntoView?.({ block: 'nearest' }) : undefined}
                onPointerMove={() => i !== at && setCur(i)}
                onClick={h.go}
              >
                {h.row}
              </button>
            </div>
          ))}
          {lost.length > 0 ? (
            <p className="cal-zero">
              Some calendars couldn't be searched
              <Button variant="quiet" className="btn-sm" onClick={() => lost.forEach((r) => void r.refetch())}>
                Try again
              </Button>
            </p>
          ) : (
            !hits.length && <p className="cal-zero">{found.pending || found.stale ? 'Looking…' : `Nothing matches “${words.trim()}”`}</p>
          )}
        </div>
      )}
    </div>
  );
}
