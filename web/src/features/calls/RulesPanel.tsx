import { useQuery } from '@tanstack/react-query';
import { useState, type ReactNode } from 'react';
import { Button } from '@/kit/Button';
import { Empty } from '@/kit/Empty';
import { Field } from '@/kit/Field';
import { IconButton } from '@/kit/IconButton';
import { Menu, MenuItem } from '@/kit/Menu';
import { Select } from '@/kit/Select';
import { SkeletonRows } from '@/kit/Skeleton';
import { Switch } from '@/kit/Switch';
import { ReadFault, SidePanel } from '@/pagekinds';
import { DayPick, HoursBar, TimeSpan, ZonePick } from './Hours';
import { CopyLink } from './links';
import { clock, daysWords, lengthWords, zoneWords } from './model';
import { press } from './parts';
import { calendarsQuery, endpointsQuery, type Endpoint } from './queries';
import type { Look, Roster } from './who';

type Policy = NonNullable<Endpoint['policy']>;
type Question = Policy['questions'][number];
type Hours = NonNullable<Policy['hours']>;

const minutesWith = (all: readonly number[], now: number) => [...new Set([...all, now])].sort((a, b) => a - b);
const PER_PERSON = Array.from({ length: 10 }, (_, i) => ({ value: String(i + 1), label: String(i + 1) }));
const OFFICE: Hours = { days: ['mon', 'tue', 'wed', 'thu', 'fri'], starts: '09:00', ends: '17:00', time_zone: 'UTC' };

/** A booking link's rules beside the calendar: when people can book, who takes it, what is asked, and what the decision
    model goes by. Each field saves on its own. Who may not edit it reads the same page. */
export function RulesPanel({
  slug,
  roster,
  look,
  onPick,
  onShow,
  onClose,
}: {
  /** Empty for the first there is. */
  slug: string;
  roster: Roster;
  look: Look;
  onPick: (slug: string) => void;
  onShow: (ids: string[]) => void;
  onClose: () => void;
}) {
  const read = useQuery(endpointsQuery);
  const all = read.data?.endpoints ?? [];
  const ep = slug ? all.find((e) => e.slug === slug) : (all.find((e) => !e.archived_at) ?? all[0]);
  const title = 'Booking link rules';
  if (!ep)
    return (
      <SidePanel title={title} onClose={onClose}>
        {read.isError ? (
          <ReadFault what="Booking link rules" reads={[read]} />
        ) : read.isPending ? (
          <SkeletonRows />
        ) : (
          <Empty title={slug ? 'You do not manage this link' : 'No booking links to manage'} icon="rules" />
        )}
      </SidePanel>
    );
  const linkId = `link:${ep.id ?? ''}`;
  // The title is the event's, with a {name} in it: a link goes by the name it has everywhere else.
  const nameOf = (e: Endpoint) => roster.byId.get(`link:${e.id ?? ''}`)?.name ?? e.title;
  const showing = look.ids.includes(linkId);
  return (
    <SidePanel title={title} target={`rules:${ep.slug}`} onClose={onClose} className="cal-rules">
      <section className="rail-sec">
        {all.length > 1 && (
          <Select
            label="Booking link"
            labelHidden
            options={all.map((e) => ({ value: e.slug, label: nameOf(e), meta: e.archived_at ? 'Off' : undefined }))}
            value={ep.slug}
            onValueChange={onPick}
          />
        )}
        <div className="cal-rules-acts">
          <code>{ep.slug}</code>
          {ep.booking_url && <CopyLink url={ep.booking_url} name={nameOf(ep)} />}
          {roster.byId.has(linkId) && (
            <Button variant="quiet" className="btn-sm" disabled={showing} onClick={() => onShow([...look.ids, linkId])}>
              {showing ? 'Showing' : 'Show on calendar'}
            </Button>
          )}
        </div>
      </section>
      {/* Another link's panel is another form: nothing half typed moves over. */}
      <Rules key={ep.slug} ep={ep} roster={roster} look={look} />
    </SidePanel>
  );
}

const Sec = ({ name, children }: { name: string; children: ReactNode }) => (
  <section className="rail-sec">
    <h3>{name}</h3>
    {children}
  </section>
);

function Rules({ ep, roster, look }: { ep: Endpoint; roster: Roster; look: Look }) {
  const p = ep.policy;
  const locked = !ep.can_edit;
  const timesLocked = !ep.can_set_times;
  const save = (change: Record<string, unknown>) => press('calls.changeLink', { slug: ep.slug, ...change });
  if (!p) return null;
  const step = p.step ?? Math.min(15, p.minutes);
  const hours = p.hours;
  const setHours = (change: Partial<Hours>) => hours && save({ hours: { ...hours, ...change } });
  return (
    <>
      <section className="rail-sec">
        {locked ? <p className="cal-say">{ep.archived_at ? 'Off: no one can book.' : 'On.'} {timesLocked ? 'The owner and admins change these rules.' : 'You can change its times. The owner and admins change the rest.'}</p> : <Switch label="Takes bookings" checked={!ep.archived_at} onCheckedChange={(on) => save({ on })} />}
        <Field
          key={ep.booking_url ?? ''}
          label="Page where guests book"
          type="url"
          placeholder="https://"
          defaultValue={ep.booking_url ?? ''}
          disabled={locked}
          onCommit={(v) => v.trim() !== (ep.booking_url ?? '') && save({ url: v.trim() })}
        />
      </section>

      <Sec name="When people can book">
        <div className="call-f2 is-even">
          <Select
            label="Length"
            options={minutesWith([15, 20, 30, 45, 60, 90], p.minutes).map((m) => ({ value: String(m), label: lengthWords(m) }))}
            value={String(p.minutes)}
            disabled={timesLocked}
            onValueChange={(v) => Number(v) !== p.minutes && save({ minutes: Number(v) })}
          />
          <Select
            label="Starts every"
            options={minutesWith([5, 10, 15, 20, 30, 60], step).map((m) => ({ value: String(m), label: lengthWords(m) }))}
            value={String(step)}
            disabled={timesLocked}
            onValueChange={(v) => Number(v) !== p.step && save({ step: Number(v) })}
          />
          <Select
            label="Shortest notice"
            options={minutesWith([0, 30, 60, 120, 240, 480, 1440, 2880], p.min_notice_minutes).map((m) => ({ value: String(m), label: lengthWords(m) }))}
            value={String(p.min_notice_minutes)}
            disabled={timesLocked}
            onValueChange={(v) => Number(v) !== p.min_notice_minutes && save({ min_notice_minutes: Number(v) })}
          />
          <Select
            label="Time between meetings"
            options={minutesWith([0, 5, 10, 15, 30, 45, 60], p.buffer).map((m) => ({ value: String(m), label: lengthWords(m) }))}
            value={String(p.buffer)}
            disabled={timesLocked}
            onValueChange={(v) => Number(v) !== p.buffer && save({ buffer: Number(v) })}
          />
        </div>
        <Select
          label="Upcoming bookings per person"
          options={PER_PERSON}
          value={String(p.per_person)}
          disabled={locked}
          onValueChange={(v) => Number(v) !== p.per_person && save({ per_person: Number(v) })}
        />
        <Switch
          label="Only at set hours"
          checked={!!hours}
          disabled={timesLocked}
          onCheckedChange={(on) => save({ hours: on ? { ...OFFICE, time_zone: Intl.DateTimeFormat().resolvedOptions().timeZone } : null })}
        />
        {hours ? (
          <>
            <DayPick name="Days" value={hours.days} disabled={timesLocked} onChange={(days) => setHours({ days })} />
            <TimeSpan name="Hours" starts={hours.starts} ends={hours.ends} disabled={timesLocked} onChange={setHours} />
            <ZonePick name="Time zone" value={hours.time_zone} disabled={timesLocked} onChange={(time_zone) => setHours({ time_zone })} />
          </>
        ) : (
          <p className="cal-say">Whenever someone below is working and free.</p>
        )}
      </Sec>

      <Sec name="Who takes the call">
        <Hosts ep={ep} roster={roster} look={look} locked={locked} onChange={(hosts) => save({ hosts })} />
      </Sec>

      <Sec name="Asked before booking">
        <Questions questions={p.questions} locked={locked} onChange={(questions) => save({ questions })} />
      </Sec>

      <Sec name="Then the decision model decides">
        <Field
          key={ep.rules ?? ''}
          label="Rules, in plain English"
          area
          placeholder="Only book when a host is free. Turn away vendors."
          defaultValue={ep.rules ?? ''}
          maxLength={8000}
          disabled={locked}
          onCommit={(v) => v.trim() !== (ep.rules ?? '').trim() && save({ rules: v.trim() })}
        />
        <dl className="cal-out">
          <dt>Book</dt>
          <dd>{p.add_meet ? 'Sends the invite with a Google Meet link' : 'Sends the invite'}</dd>
          <dt>Hold</dt>
          <dd>Unsure: keeps the time and asks a person</dd>
          <dt>Decline</dt>
          <dd>Nothing is booked</dd>
        </dl>
      </Sec>
    </>
  );
}

/** Who the link books, with the hours each works; a person can be added or taken off, never the last one. */
function Hosts({ ep, roster, look, locked, onChange }: { ep: Endpoint; roster: Roster; look: Look; locked: boolean; onChange: (ids: string[]) => void }) {
  const cals = useQuery(calendarsQuery).data?.calendars ?? [];
  const hosts = ep.hosts ?? [];
  const ids = hosts.map((h) => h.id);
  const rest = roster.cals.filter((c) => c.kind === 'person' && !ids.includes(c.id));
  return (
    <div className="cal-hosts">
      {hosts.map((h) => {
        const w = cals.find((c) => c.ref === roster.canon(h.id));
        return (
          <div key={h.id} className="cal-host">
            <b>{h.name}</b>
            {!locked && hosts.length > 1 && <IconButton icon="close" size="sm" quiet label={`Take ${h.name} off`} onClick={() => onChange(ids.filter((i) => i !== h.id))} />}
            {w?.work_starts && w.work_ends && (
              <>
                <HoursBar starts={w.work_starts} ends={w.work_ends} color={look.color(h.id)} />
                <small>
                  {wordsOf(w.work_starts)} to {wordsOf(w.work_ends)}, {daysWords((w.work_days ?? '').split(','))} {zoneWords(w.time_zone ?? 'UTC')}
                </small>
              </>
            )}
          </div>
        );
      })}
      {!locked && rest.length > 0 && (
        <Menu
          trigger={
            <Button className="btn-sm" icon="plus">
              Add person
            </Button>
          }
        >
          {rest.map((c) => (
            <MenuItem key={c.id} label={c.name} meta={c.note} onSelect={() => onChange([...ids, c.id])} />
          ))}
        </Menu>
      )}
    </div>
  );
}
const wordsOf = (hm: string) => clock(Number(hm.slice(0, 2)) * 60 + Number(hm.slice(3, 5)));

/** The name an answer is kept under, from the question's words; numbered when it is taken. */
export function questionId(label: string, taken: readonly string[]): string {
  const base = (label.toLowerCase().replace(/[^a-z0-9]+/g, '_').replace(/^[^a-z]+|_+$/g, '') || 'question').slice(0, 36);
  let id = base;
  for (let n = 2; taken.includes(id); n++) id = `${base}_${n}`;
  return id;
}

/** An answer with a comma in it needs another mark between them. */
const choiceWords = (q: Question) => (q.choices ?? []).join(q.choices?.some((c) => c.includes(',')) ? '; ' : ', ');

function Questions({ questions, locked, onChange }: { questions: readonly Question[]; locked: boolean; onChange: (next: Question[]) => Promise<boolean> }) {
  const [adding, setAdding] = useState('');
  const change = (id: string, patch: Partial<Question>) => onChange(questions.map((q) => (q.id === id ? { ...q, ...patch } : q)));
  const add = async () => {
    const label = adding.trim();
    if (!label) return;
    setAdding('');
    const ok = await onChange([...questions, { id: questionId(label, questions.map((q) => q.id)), label, required: false, choices: null, max: 500 }]);
    if (!ok) setAdding((now) => now || label);
  };
  if (locked)
    return questions.length ? (
      <ul className="cal-asks">
        {questions.map((q) => (
          <li key={q.id}>
            {q.label}
            {q.required && <small> Required</small>}
            {q.choices && <small> {q.choices.join(', ')}</small>}
          </li>
        ))}
      </ul>
    ) : (
      <p className="cal-say">Only a name and an email.</p>
    );
  return (
    <div className="cal-asks">
      {questions.map((q) => (
        <div key={q.id} className="cal-ask">
          <Field
            key={q.label}
            label={`Question ${q.id}`}
            labelHidden
            defaultValue={q.label}
            maxLength={200}
            onCommit={(v) => v.trim() && v.trim() !== q.label && change(q.id, { label: v.trim() })}
          />
          <IconButton icon="close" size="sm" quiet label={`Remove ${q.label}`} onClick={() => onChange(questions.filter((x) => x.id !== q.id))} />
          <Field
            key={`${q.id}:${q.choices?.join(',') ?? ''}`}
            label={`Answers to ${q.label}`}
            labelHidden
            placeholder="Any answer, or choices: a, b, c"
            defaultValue={choiceWords(q)}
            onCommit={(v) => {
              if (v === choiceWords(q)) return;
              const choices = [...new Set(v.split(v.includes(';') || choiceWords(q).includes(';') ? ';' : ',').map((c) => c.trim()).filter(Boolean))];
              if (choices.join() !== (q.choices ?? []).join()) void change(q.id, { choices: choices.length ? choices : null });
            }}
          />
          <Switch label="Required" checked={q.required} onCheckedChange={(required) => change(q.id, { required })} />
        </div>
      ))}
      {questions.length < 20 && (
        <form
          className="cal-ask-new"
          onSubmit={(e) => {
            e.preventDefault();
            void add();
          }}
        >
          <Field label="New question" labelHidden placeholder={questions.length ? 'Another question' : 'A question to ask'} value={adding} onValueChange={setAdding} maxLength={200} />
          <Button type="submit" disabled={!adding.trim()}>
            Add
          </Button>
        </form>
      )}
    </div>
  );
}
