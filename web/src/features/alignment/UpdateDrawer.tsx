import { useQuery } from '@tanstack/react-query';
import { useActorIdentity } from '@/data/directory';
import { Ago } from '@/kit/Ago';
import { Avatar } from '@/kit/Avatar';
import { Button } from '@/kit/Button';
import { Dialog } from '@/kit/Dialog';
import { Icon } from '@/kit/Icon';
import { Markdown } from '@/kit/Markdown';
import { Menu, MenuItem } from '@/kit/Menu';
import { Pill } from '@/kit/Pill';
import { toast } from '@/kit/Toast';
import { fmtDate } from '@/lib';
import type { TreeGoal } from '@/features/company/exports';
import { updateHistoryQuery, updateQuery, updateRest, updateTitle, type Cadence, type MissedUpdate, type Update } from '@/features/threads/exports';
import { authorOf, CADENCES, cadenceWords, COLOUR_NAME, isColour } from './model';
import { usePress } from './parts';

/* One update over the chart (`?open=`), in a pop-up so the chart never moves under it: its whole headline, its author,
   date and how often it writes (a menu for whoever may change it); the whole update, the goal check-ins under its
   author's goals, and the author's past updates. An agent with no update yet opens here too (`?open=bot:<id>`). An
   update is a static snapshot: it takes no replies. Get update and Done at its foot; Escape closes it. A sheet on a
   phone. */

const SLIDES = [
  ['done', 'Done'],
  ['focus', 'Next'],
  ['blockers', 'Blocked'],
] as const;

/** The cadence as the pop-up says it: "Every 7 days", "Every day", "Off". */
const cycleLabel = (hours: number) => {
  const words = cadenceWords(hours);
  return words.charAt(0).toUpperCase() + words.slice(1);
};

/** An agent's cadence as the pop-up reads it: the key it is set under, and the feed's value. */
export interface CadenceOf {
  bot: string;
  c: Cadence;
}

/** `?open=` naming an agent rather than an update (`bot:<id>`): its pop-up with no update yet. */
const isAuthor = (id: string) => id.startsWith('bot:');

export function UpdateDrawer({ id, goals, cadence, missed }: { id: string; goals: (author: string) => readonly TreeGoal[]; cadence: (author: string) => CadenceOf | undefined; missed: (author: string) => MissedUpdate | undefined }) {
  const press = usePress();
  const author = isAuthor(id);
  const q = useQuery({ ...updateQuery(id), enabled: !author });
  const close = () => void press('updates.close', {});
  if (author) return <NoUpdate author={id} every={cadence(id)} missed={missed(id)} onClose={close} />;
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
  const bot = authorOf(u);
  return <Opened u={u} goals={goals(bot)} every={cadence(bot)} missed={missed(bot)} onClose={close} />;
}

/** How often the agent writes: a menu of the cadences when the viewer may change it, else the cadence as a pill. */
function Frequency({ every }: { every: CadenceOf }) {
  const press = usePress();
  const { bot, c } = every;
  const cycle = `Update cycle: ${cadenceWords(c.every_hours)}`;
  if (!c.may_edit) return <Pill title={cycle}>{cycleLabel(c.every_hours)}</Pill>;
  return (
    <Menu
      trigger={
        <button type="button" className="pill al-freq" aria-label={`Writes ${cadenceWords(c.every_hours)}: change`} title={cycle}>
          {cycleLabel(c.every_hours)}
          <Icon name="chevdown" />
        </button>
      }
    >
      {CADENCES.map((h) => (
        <MenuItem key={h} label={cycleLabel(h)} on={h === c.every_hours} onSelect={() => void press('updates.setCadence', { bot, every_hours: h })} />
      ))}
    </Menu>
  );
}

/** The pop-up's foot: Get update beside Done for a viewer who may change the agent's cadence. */
function Foot({ every, onClose }: { every: CadenceOf | undefined; onClose: () => void }) {
  const press = usePress();
  const ask = async () => {
    if (every && (await press('updates.request', { bot: every.bot }))) toast({ text: 'Update requested' });
  };
  return (
    <>
      {every?.c.may_edit && (
        <Button variant="quiet" icon="refresh" onClick={ask}>
          Get update
        </Button>
      )}
      <Button variant="primary" onClick={onClose}>
        Done
      </Button>
    </>
  );
}

/** An agent with no update yet: who, its schedule to change, and Get update. Its past updates, archived ones too, stay
    reachable underneath. */
function NoUpdate({ author, every, missed, onClose }: { author: string; every: CadenceOf | undefined; missed: MissedUpdate | undefined; onClose: () => void }) {
  const who = useActorIdentity(author);
  return (
    <Dialog open onOpenChange={(o) => !o && onClose()} className="al-drawer" title="Updates" actions={<Foot every={every} onClose={onClose} />}>
      <div className="al-by" data-target={`updates:${author}`}>
        <Avatar kind="agent" name={who?.name ?? ''} hue={who?.hue} size={28} />
        <span className="al-by-who">
          <b>{who?.name ?? ''}</b>
          <span>No updates yet</span>
        </span>
        {every && <Frequency every={every} />}
      </div>
      {missed ? <MissedNotice missed={missed} /> : <p className="al-none al-empty">No updates written yet. Request one now or adjust the schedule above.</p>}
      <Past author={author.slice(4)} open="" />
    </Dialog>
  );
}

function MissedNotice({ missed }: { missed: MissedUpdate }) {
  return (
    <p className="al-none al-empty">
      Missed update for <time dateTime={missed.day}>{fmtDate(new Date(missed.day + 'T12:00:00'))}</time>
      {missed.reason && <> · {missed.reason}</>}
    </p>
  );
}

function Opened({ u, goals, every, missed, onClose }: { u: Update; goals: readonly TreeGoal[]; every: CadenceOf | undefined; missed: MissedUpdate | undefined; onClose: () => void }) {
  const author = authorOf(u);
  const who = useActorIdentity(author);
  const rest = updateRest(u);
  const checkins = goals.filter((g) => g.checkin);
  return (
    <Dialog open onOpenChange={(o) => !o && onClose()} className="al-drawer" title={updateTitle(u)} actions={<Foot every={every} onClose={onClose} />}>
      <div className="al-by" data-target={`update:${u.id}`}>
        <Avatar kind={who?.kind ?? (author.startsWith('bot:') ? 'agent' : 'person')} name={who?.name ?? ''} hue={who?.hue} size={28} />
        <span className="al-by-who">
          <b>{who?.name ?? ''}</b>
          <time dateTime={u.updated_at ?? u.created_at}>{fmtDate(new Date(u.updated_at ?? u.created_at))}</time>
        </span>
        {every && <Frequency every={every} />}
      </div>
      {missed && <MissedNotice missed={missed} />}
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
