import { useQuery } from '@tanstack/react-query';
import { useActorIdentity } from '@/data/directory';
import { Ago } from '@/kit/Ago';
import { Avatar } from '@/kit/Avatar';
import { Button } from '@/kit/Button';
import { Dialog } from '@/kit/Dialog';
import { Markdown } from '@/kit/Markdown';
import { Pill } from '@/kit/Pill';
import { fmtDate } from '@/lib';
import type { TreeGoal } from '@/features/company/exports';
import { updateHistoryQuery, updateQuery, updateRest, updateTitle, type Update } from '@/features/threads/exports';
import { authorOf, cadenceWords, COLOUR_NAME, isColour } from './model';
import { usePress } from './parts';

/* One update over the chart (`?open=`), in a pop-up so the chart never moves under it: its whole headline, its author,
   date and cadence; the whole update, the goal check-ins under its author's goals, and the author's past updates. An
   update is a static snapshot: it takes no replies. Archive or Done at its foot; Escape closes it. A sheet on a phone. */

const SLIDES = [
  ['done', 'Done'],
  ['focus', 'Next'],
  ['blockers', 'Blocked'],
] as const;

/** The cadence as the pill says it: "Every 7 days", "Off". */
const cycleLabel = (hours: number) => {
  const words = cadenceWords(hours);
  return words.charAt(0).toUpperCase() + words.slice(1);
};

export function UpdateDrawer({ id, goals, cadence }: { id: string; goals: (author: string) => readonly TreeGoal[]; cadence: (author: string) => number | undefined }) {
  const press = usePress();
  const q = useQuery(updateQuery(id));
  const close = () => void press('updates.close', {});
  const u = q.data;
  if (!u)
    return (
      <Dialog
        open
        onOpenChange={(o) => !o && close()}
        className="al-drawer"
        title={q.isError ? "Couldn't load this update" : 'Update'}
        actions={
          <Button variant="primary" onClick={close}>
            Done
          </Button>
        }
      >
        <div data-target={`update:${id}`}>{q.isError ? <p className="al-none">It may have been removed</p> : <p className="al-none">Loading</p>}</div>
      </Dialog>
    );
  return <Opened u={u} goals={goals(authorOf(u))} every={cadence(authorOf(u))} onClose={close} />;
}

function Opened({ u, goals, every, onClose }: { u: Update; goals: readonly TreeGoal[]; every: number | undefined; onClose: () => void }) {
  const press = usePress();
  const author = authorOf(u);
  const who = useActorIdentity(author);
  const rest = updateRest(u);
  const checkins = goals.filter((g) => g.checkin);
  return (
    <Dialog
      open
      onOpenChange={(o) => !o && onClose()}
      className="al-drawer"
      title={updateTitle(u)}
      actions={
        <>
          <Button variant="quiet" onClick={() => void press('updates.archive', { ids: [u.id], archived: !u.archived })}>
            {u.archived ? 'Move back' : 'Archive'}
          </Button>
          <Button variant="primary" onClick={onClose}>
            Done
          </Button>
        </>
      }
    >
      <div className="al-by" data-target={`update:${u.id}`}>
        <Avatar kind={who?.kind ?? (author.startsWith('bot:') ? 'agent' : 'person')} name={who?.name ?? ''} hue={who?.hue} size={28} />
        <span className="al-by-who">
          <b>{who?.name ?? ''}</b>
          <time dateTime={u.updated_at ?? u.created_at}>{fmtDate(new Date(u.updated_at ?? u.created_at))}</time>
        </span>
        {every != null && (
          <Pill title={`Update cycle: ${cadenceWords(every)}`}>
            {cycleLabel(every)}
          </Pill>
        )}
      </div>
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
    </Dialog>
  );
}

/** The author's other updates, newest first, archived ones too: each opens in this pop-up. */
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
