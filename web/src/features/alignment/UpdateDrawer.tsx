import { useQuery } from '@tanstack/react-query';
import { useEffect, useRef } from 'react';
import { useActorIdentity } from '@/data/directory';
import { Ago } from '@/kit/Ago';
import { Avatar } from '@/kit/Avatar';
import { IconButton } from '@/kit/IconButton';
import { Markdown } from '@/kit/Markdown';
import { Pill } from '@/kit/Pill';
import { fmtDate } from '@/lib';
import { SidePanel } from '@/pagekinds';
import type { TreeGoal } from '@/features/company/exports';
import { updateHistoryQuery, updateQuery, updateRest, updateTitle, type Update } from '@/features/threads/exports';
import { authorOf, cadenceLabel, COLOUR_NAME, isColour } from './model';
import { usePress } from './parts';

/* One update beside the chart (`?open=`): its author, date and cadence; read and archive; the whole update, the goal
   check-ins under its author's goals, and the author's past updates. A side panel on a wide screen, a sheet on a
   phone; × or Escape closes it. */

const SLIDES = [
  ['done', 'Done'],
  ['focus', 'Next'],
  ['blockers', 'Blocked'],
] as const;

export function UpdateDrawer({ id, goals, cadence }: { id: string; goals: (author: string) => readonly TreeGoal[]; cadence: (author: string) => number | undefined }) {
  const press = usePress();
  const q = useQuery(updateQuery(id));
  const close = () => void press('updates.close', {});
  const u = q.data;
  if (!u)
    return (
      <SidePanel title={q.isError ? "Couldn't load this update" : 'Update'} target={`update:${id}`} onClose={close} className="al-drawer">
        {q.isError && <p className="al-none">It may have been removed</p>}
      </SidePanel>
    );
  return <Opened u={u} goals={goals(authorOf(u))} every={cadence(authorOf(u))} onClose={close} />;
}

function Opened({ u, goals, every, onClose }: { u: Update; goals: readonly TreeGoal[]; every: number | undefined; onClose: () => void }) {
  const press = usePress();
  const author = authorOf(u);
  const who = useActorIdentity(author);
  const marked = useRef<string | null>(null);
  useEffect(() => {
    // Opening an update reads it; once per update shown.
    if (marked.current === u.id) return;
    marked.current = u.id;
    if (!u.read) void press('updates.markRead', { ids: [u.id] });
  }, [u, press]);
  const rest = updateRest(u);
  const checkins = goals.filter((g) => g.checkin);
  return (
    <SidePanel
      title={updateTitle(u)}
      target={`update:${u.id}`}
      onClose={onClose}
      className="al-drawer"
      actions={
        <>
          <IconButton
            icon="check"
            label={u.read ? 'Mark unread' : 'Mark read'}
            on={!u.read}
            onClick={() => void press('updates.markRead', { ids: [u.id], read: !u.read })}
          />
          <IconButton
            icon="archive"
            label={u.archived ? 'Move back' : 'Archive'}
            on={!!u.archived}
            onClick={() => void press('updates.archive', { ids: [u.id], archived: !u.archived })}
          />
        </>
      }
    >
      <p className="al-by">
        <Avatar kind={who?.kind ?? (author.startsWith('bot:') ? 'agent' : 'person')} name={who?.name ?? ''} hue={who?.hue} size={22} />
        <b>{who?.name ?? ''}</b>
        <time dateTime={u.created_at}>{fmtDate(new Date(u.created_at))}</time>
        {every != null && <Pill>{cadenceLabel(every)}</Pill>}
      </p>
      <div className="al-body">
        {rest && <Markdown text={rest} />}
        {u.slides &&
          SLIDES.map(
            ([k, name]) =>
              u.slides?.[k] && (
                <section key={k}>
                  <h3>{name}</h3>
                  <p>{u.slides[k]}</p>
                </section>
              ),
          )}
      </div>
      {checkins.length > 0 && (
        <section className="al-sec" aria-label="Goal check-ins">
          <h3>Goal check-ins</h3>
          <ul className="al-checkins">
            {checkins.map((g) => (
              <li key={g.id}>
                <span className="al-dot is-still" data-c={isColour(g.status) ? g.status : undefined} aria-label={isColour(g.status) ? COLOUR_NAME[g.status] : 'No colour'} role="img" />
                <span>
                  <b>{g.title}</b> {g.checkin?.body}
                </span>
              </li>
            ))}
          </ul>
        </section>
      )}
      <Past author={u.bot} open={u.id} />
    </SidePanel>
  );
}

/** The author's other updates, newest first, archived ones too: each opens in this panel. */
function Past({ author, open }: { author: string; open: string }) {
  const press = usePress();
  const rows = (useQuery(updateHistoryQuery(author)).data ?? []).filter((u) => u.id !== open);
  if (!rows.length) return null;
  return (
    <section className="al-sec" aria-label="Past updates">
      <h3>Past updates</h3>
      <ul className="al-past">
        {rows.map((u) => (
          <li key={u.id}>
            <button type="button" className="al-past-row" data-target={`update:${u.id}`} onClick={() => void press('updates.open', { update: u.id })}>
              <span className="al-past-title">{updateTitle(u)}</span>
              <Ago at={u.created_at} className="row-age" />
            </button>
          </li>
        ))}
      </ul>
    </section>
  );
}
