import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useState } from 'react';
import type { SocialQueueSlots } from '@/api/schema';
import { Button } from '@/kit/Button';
import { Combobox } from '@/kit/Combobox';
import { Dialog } from '@/kit/Dialog';
import { Empty } from '@/kit/Empty';
import { Row } from '@/kit/Row';
import { Select } from '@/kit/Select';
import { toast } from '@/kit/Toast';
import { newId } from '@/lib/ids';
import { zones } from '@/lib/zones';
import { Section } from '@/pagekinds';
import { OutsideLink, ReadBody } from './parts';
import { analyticsQuery, saveSlots, slotsQuery } from './queries';
import { dateLabel, decodeHtmlEntities, errorMessage, obj, platformName, rows, text, timezone } from './values';

const number = new Intl.NumberFormat();
const metric = (value: unknown) => typeof value === 'number' ? number.format(value) : '—';

function Metrics() {
  const read = useQuery(analyticsQuery);
  const posts = rows(read.data?.posts);
  return <Section name="Post analytics">
    <ReadBody read={read} name="analytics">
      {posts.length ? <div className="social-table">
        <table aria-label="Post analytics">
          <thead><tr><th scope="col">Post</th><th scope="col">Platform</th><th scope="col">Impressions / views</th>
            <th scope="col">Likes</th><th scope="col">Comments</th><th scope="col">Shares</th></tr></thead>
          <tbody>{posts.map((post, index) => {
            const analytics = obj(post.analytics ?? post.metrics ?? post);
            const name = decodeHtmlEntities(text(post.content, post.title, post.text)) || 'Post';
            return <tr key={`${text(post.post_id, post.postId, post.id, post._id)}:${index}`}>
              <td className="social-clip" title={name}><OutsideLink url={post.platformPostUrl ?? post.platform_post_url ?? post.url}>{name}</OutsideLink></td>
              <td>{platformName(text(post.platform))}</td>
              <td>{metric(analytics.impressions)} / {metric(analytics.views)}</td>
              <td>{metric(analytics.likes)}</td><td>{metric(analytics.comments)}</td><td>{metric(analytics.shares)}</td>
            </tr>;
          })}</tbody>
        </table>
      </div> : <Empty title="No post metrics yet" />}
    </ReadBody>
  </Section>;
}

const DAYS = ['Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday'].map((label, value) => ({ label, value: String(value) }));
type Slot = { day_of_week: number; time: string };

function weeklySlots(data: SocialQueueSlots | undefined): Slot[] {
  return rows(data?.schedule?.slots).flatMap((row) => {
    const day = row.dayOfWeek ?? row.day_of_week, time = text(row.time);
    return typeof day === 'number' && DAYS[day] && time ? [{ day_of_week: day, time }] : [];
  });
}

function SlotsDialog({ data, onClose }: { data: SocialQueueSlots; onClose: () => void }) {
  const client = useQueryClient();
  const [zone, setZone] = useState(text(data.schedule?.timezone) || timezone());
  const [slots, setSlots] = useState(() => weeklySlots(data).map((slot) => ({ ...slot, id: newId() })));
  const save = useMutation({
    mutationFn: () => saveSlots({
      timezone: zone.trim(), slots: slots.map(({ day_of_week, time }) => ({ day_of_week, time })),
      ...(typeof data.schedule?.active === 'boolean' ? { active: data.schedule.active } : {}),
      ...(typeof data.schedule?.name === 'string' ? { name: data.schedule.name } : {}),
    }),
    onSuccess: (updated) => {
      client.setQueryData(slotsQuery.queryKey, updated);
      toast({ text: 'Weekly schedule saved' });
      onClose();
    },
  });
  const complete = zone.trim() && slots.every((slot) => slot.time) && new Set(slots.map((slot) => `${slot.day_of_week}:${slot.time}`)).size === slots.length;
  return <Dialog open title="Edit weekly slots" onOpenChange={(open) => { if (!open && !save.isPending) onClose(); }}
    actions={<>
      <Button onClick={onClose} disabled={save.isPending}>Cancel</Button>
      <Button variant="primary" busy={save.isPending} disabled={!complete} onClick={() => save.mutate()}>Save slots</Button>
    </>}>
    <fieldset className="social-form" disabled={save.isPending}>
      <Combobox label="Time zone" items={zones(zone)} value={zone} onValueChange={(next) => next && setZone(next)} />
      {slots.map((slot, index) => <div key={slot.id} className="social-inline-field">
        <Select label={`Day for slot ${index + 1}`} options={DAYS} value={String(slot.day_of_week)}
          onValueChange={(day) => setSlots((prev) => prev.map((row) => row.id === slot.id ? { ...row, day_of_week: Number(day) } : row))} />
        <label className="f">
          <span className="f-label">{`Time for slot ${index + 1}`}</span>
          <input type="time" className="field is-wide" value={slot.time}
            onChange={(event) => {
              const time = event.currentTarget.value;
              setSlots((prev) => prev.map((row) => row.id === slot.id ? { ...row, time } : row));
            }} />
        </label>
        <Button variant="quiet" aria-label={`Remove slot ${index + 1}`} onClick={() => setSlots((prev) => prev.filter((row) => row.id !== slot.id))}>Remove</Button>
      </div>)}
      <div><Button icon="plus" disabled={slots.length >= 70} onClick={() => setSlots((prev) => [...prev, { id: newId(), day_of_week: 1, time: '' }])}>Add slot</Button></div>
      {save.isError && <p role="alert">{errorMessage(save.error)}</p>}
    </fieldset>
  </Dialog>;
}

function WeeklySchedule({ admin }: { admin: boolean }) {
  const read = useQuery(slotsQuery);
  const [editing, setEditing] = useState(false);
  const slots = weeklySlots(read.data);
  return <Section name="Weekly queue slots" summary={text(read.data?.schedule?.timezone)}
    actions={admin && read.data && <Button onClick={() => setEditing(true)}>Edit slots</Button>}>
    <ReadBody read={read} name="queue slots">
      {slots.length ? slots.map((slot, index) => <Row key={`${slot.day_of_week}:${slot.time}:${index}`} className="social-row" title={slot.time}>
        <span className="row-title social-grow">{DAYS[slot.day_of_week]?.label}</span>
        <span>{slot.time}</span>
      </Row>) : <Empty title="No weekly slots set" />}
      {!!read.data?.next_slots.length && <p className="social-muted">Next slot {dateLabel(read.data.next_slots[0] ?? '')}</p>}
    </ReadBody>
    {editing && read.data && <SlotsDialog data={read.data} onClose={() => setEditing(false)} />}
  </Section>;
}

export function Analytics({ admin }: { admin: boolean }) {
  return <>
    <Metrics />
    <WeeklySchedule admin={admin} />
  </>;
}
